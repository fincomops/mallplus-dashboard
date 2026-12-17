"""Reconciliation Portal API — importable module for the MallPlus Dashboard server"""
import json, csv, io, os, re
import psycopg2.extras
from datetime import datetime

# ═══════════════════════════════════════════════════════════════════════════
# TRANSACTION FEE: read from order.metadata->>'transaction_fee' (authoritative engine snapshot).
#                  Fallback lookup defaults to 2.5% (global GCash MDR).
# WITHHOLDING TAX: stored per-escrow in escrow_record.withholding_tax_rate
#                  (percentage, e.g. 0.50 = 0.5%). Default 0.5% if NULL.
# ═══════════════════════════════════════════════════════════════════════════
TXN_FEE_RATE     = 2.5   # percent
WHT_DEFAULT_RATE = 0.5   # percent

from recon_db import get_db
import gateway_fees

_BASE_SQL_TEMPLATE = """
SELECT
    COALESCE(oe.order_sn, o.id) AS order_id,
    o.created_at AT TIME ZONE 'Asia/Manila' AS order_date,
    o.status AS order_status,
    COALESCE(oe.purchase_status, '—') AS fe_status,
    (COALESCE(oal.last_status_at, o.updated_at) AT TIME ZONE 'Asia/Manila') AS status_updated_at,
    COALESCE(o.metadata->>'cancellation_reason', '') AS cancellation_reason,
    COALESCE(s.name, 'Unknown') AS merchant,
    COALESCE(oli.product_title, '—') AS product,
    COALESCE(c.email, '—') AS buyer_username,
    COALESCE(
        NULLIF(TRIM(COALESCE(oa.first_name, '') || ' ' || COALESCE(oa.last_name, '')), ''),
        NULLIF(TRIM(COALESCE(fa.first_name, '') || ' ' || COALESCE(fa.last_name, '')), ''),
        TRIM(COALESCE(c.first_name, '') || ' ' || COALESCE(c.last_name, ''))
    ) AS buyer_name,
    COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0) AS estimated_shipping_fee,
    COALESCE(osm.amount, 0) AS actual_shipping_fee,
    COALESCE(oi_subtotal.line_items_sum, 0)::numeric(14,2) AS item_price,
    COALESCE(oi_subtotal.line_items_sum, 0) + COALESCE(osm.amount, 0) AS total_price,
    COALESCE(pc.amount, COALESCE(oi_subtotal.line_items_sum, 0) + COALESCE(osm.amount, 0), 0) AS payment_amount,
    GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0)) AS refund_amount,
    (ref_sum.last_refund_at AT TIME ZONE 'Asia/Manila')::date AS refund_date,
    COALESCE(ref_sum.refund_count, 0) AS refund_count,
    CASE
        WHEN COALESCE(oalc.order_cancel_at, oalc.pkg_cancel_at, ful.canceled_at) IS NULL AND o.status <> 'canceled' THEN ''
        WHEN COALESCE(
                (oalc.order_cancel_at AT TIME ZONE 'Asia/Manila')::date,
                (oalc.pkg_cancel_at   AT TIME ZONE 'Asia/Manila')::date,
                (ful.canceled_at      AT TIME ZONE 'Asia/Manila')::date,
                (COALESCE(oal.last_status_at, o.updated_at) AT TIME ZONE 'Asia/Manila')::date
             ) = COALESCE((pc.completed_at AT TIME ZONE 'Asia/Manila')::date,
                          (o.created_at   AT TIME ZONE 'Asia/Manila')::date)
        THEN 'Same-day'
        ELSE 'Subsequent-day'
    END AS cancellation_timing,
    -- Voucher Applied: exact discount amount applied to the order, numeric only
    -- (platform vouchers' discount_amount + seller voucher + legacy free-shipping key).
    -- Shaun approved 2026-12-10; replaces the old voucher-name text cell.
    (COALESCE((SELECT SUM(COALESCE((v->>'discount_amount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v), 0)
     + COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
     + COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0))::numeric(14,2) AS voucher_applied,
    (COALESCE((SELECT SUM(COALESCE((v->>'items_discount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v), 0))::numeric(14,2) AS item_voucher,
    (COALESCE((o.metadata->>'seller_discount')::numeric, 0)
     + COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0))::numeric(14,2) AS other_discount,
    (COALESCE((SELECT SUM(COALESCE((v->>'shipping_discount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v), 0)
     + COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0))::numeric(14,2) AS shipping_voucher,
    -- Voucher funding split (approved by Shaun 2026-12-17, requested by Mary Rose).
    -- Platform-funded = platform_vouchers with funding_source PLATFORM + legacy free_shipping_voucher.
    -- Seller-funded = platform_vouchers with funding_source SELLER + seller_voucher + seller_discount.
    -- platform_funded_voucher + seller_funded_voucher = voucher_applied.
    (COALESCE((SELECT SUM(COALESCE((v->>'discount_amount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v
               WHERE UPPER(COALESCE(v->>'funding_source', 'PLATFORM')) <> 'SELLER'), 0)
     + COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0))::numeric(14,2) AS platform_funded_voucher,
    (COALESCE((SELECT SUM(COALESCE((v->>'discount_amount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v
               WHERE UPPER(COALESCE(v->>'funding_source', 'PLATFORM')) = 'SELLER'), 0)
     + COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
     + COALESCE((o.metadata->>'seller_discount')::numeric, 0))::numeric(14,2) AS seller_funded_voucher,
    (COALESCE(oi_subtotal.line_items_sum, 0)
     - COALESCE((SELECT SUM(COALESCE((v->>'items_discount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v), 0)
     + COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)
     - (COALESCE((SELECT SUM(COALESCE((v->>'shipping_discount')::numeric, 0))
               FROM jsonb_array_elements(COALESCE(o.metadata->'platform_vouchers', '[]'::jsonb)) v), 0)
        + COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0))
     - (COALESCE((o.metadata->>'seller_discount')::numeric, 0)
        + COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)))::numeric(14,2) AS total_amount,
    COALESCE(pc.amount, 0) - GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0)) AS net_payment,
    CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE COALESCE((o.metadata->>'commission_fee')::numeric, 0) END AS commission_fee,
    CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE COALESCE((o.metadata->'service_fees'->>'total_fees')::numeric, 0) END AS service_fee,
    CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE COALESCE((o.metadata->>'transaction_fee')::numeric, ROUND((COALESCE(pc.amount, 0) * COALESCE(tfr.rate, 2.5) / 100)::numeric, 2)) END AS transaction_fee,
    COALESCE(er.withholding_tax_rate, {wht_rate}) AS withholding_tax_rate,
    ({gateway_mdr}) AS gateway_mdr,
    CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE GREATEST(COALESCE((o.metadata->>'withholding_tax')::numeric,
        ROUND((
            (COALESCE(oi_subtotal.line_items_sum, 0)
             - COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
             - COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0)
             - (COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)
                - COALESCE((o.metadata->>'actual_3pl_shipping_cost')::numeric, COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)))
             - COALESCE(ref_sum.total_refunds, 0)
            ) * COALESCE(er.withholding_tax_rate, {wht_rate}) / 100
        )::numeric, 2)), 0) END AS withholding_tax,
    CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN (COALESCE(oi_subtotal.line_items_sum, 0) - GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0))) ELSE (COALESCE(oi_subtotal.line_items_sum, 0))
        - COALESCE((o.metadata->>'commission_fee')::numeric, 0)
        - COALESCE((o.metadata->'service_fees'->>'total_fees')::numeric, 0)
        - COALESCE((o.metadata->>'transaction_fee')::numeric, ROUND((COALESCE(pc.amount, 0) * COALESCE(tfr.rate, 2.5) / 100)::numeric, 2))
        - GREATEST(COALESCE((o.metadata->>'withholding_tax')::numeric,
            ROUND((
                (COALESCE(oi_subtotal.line_items_sum, 0)
                 - COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
                 - COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0)
                 - (COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)
                   - COALESCE((o.metadata->>'actual_3pl_shipping_cost')::numeric, COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)))
                 - COALESCE(ref_sum.total_refunds, 0)
                ) * COALESCE(er.withholding_tax_rate, {wht_rate}) / 100
            )::numeric, 2)), 0)
        - GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0)) END AS net_escrow,
    COALESCE(pc.status, 'N/A') AS payment_status,
    COALESCE(er.status, '—') AS escrow_status,
    COALESCE(er.amount, 0) AS escrow_amount,
    (er.released_at AT TIME ZONE 'Asia/Manila')::timestamp AS escrow_released_at,
    CASE
        WHEN ps.provider_id IN ('pp_gcash_webpay', 'pp_gcashmp_glife') THEN 'GCash'
        WHEN ps.provider_id = 'pp_xendit' THEN 'Xendit'
        WHEN ps.provider_id = 'pp_card_stripe-connect' THEN 'Stripe'
        WHEN ps.provider_id = 'pp_system_default' THEN 'System'
        ELSE COALESCE(ps.provider_id, 'Unknown')
    END AS payment_provider,
    CASE
        WHEN ps.provider_id IN ('pp_gcash_webpay', 'pp_gcashmp_glife') THEN 'GCash'
        WHEN ps.provider_id = 'pp_xendit' THEN
            CASE COALESCE(pmt.data->>'method', '')
                WHEN 'GCASH' THEN 'GCash'
                WHEN 'MAYA' THEN 'Maya'
                WHEN 'CARD' THEN 'Credit Card'
                ELSE COALESCE(pmt.data->>'method', 'Xendit')
            END
        WHEN ps.provider_id = 'pp_card_stripe-connect' THEN 'Card'
        ELSE '—'
    END AS payment_method,
    COALESCE(pmt.data->>'payment_reference', '—') AS xendit_reference,
    CASE
        WHEN ful.canceled_at IS NOT NULL THEN 'canceled'
        WHEN ful.delivered_at IS NOT NULL THEN 'delivered'
        WHEN ful.shipped_at IS NOT NULL THEN 'shipped'
        WHEN ful.packed_at IS NOT NULL THEN 'packed'
        ELSE 'pending'
    END AS logistics_status,
    COALESCE(pc.captured_amount, 0) AS captured_amount,
    (ful.delivered_at AT TIME ZONE 'Asia/Manila')::date AS delivered_date,
    (pc.completed_at AT TIME ZONE 'Asia/Manila')::date AS paid_date,
    CASE
        WHEN COALESCE(oalc.order_cancel_at, oalc.pkg_cancel_at, ful.canceled_at) IS NOT NULL
            THEN COALESCE((oalc.order_cancel_at AT TIME ZONE 'Asia/Manila')::date,
                          (oalc.pkg_cancel_at   AT TIME ZONE 'Asia/Manila')::date,
                          (ful.canceled_at      AT TIME ZONE 'Asia/Manila')::date)
        WHEN o.status = 'canceled'
            THEN (COALESCE(oal.last_status_at, o.updated_at) AT TIME ZONE 'Asia/Manila')::date
        ELSE NULL
    END AS cancelled_date,
    COALESCE(pc.refunded_amount, 0) AS refunded_amount,
    COALESCE(pmt.data->>'paymentId', '') AS gcash_reference,
    COALESCE(rf.id, rps.medusa_refund_id, '') AS refund_id
FROM public.order o
LEFT JOIN public.order_extension oe ON oe.order_id = o.id
LEFT JOIN LATERAL (
    SELECT MAX(oal2.created_at) AS last_status_at
    FROM public.order_audit_log oal2
    WHERE oal2.order_id = o.id AND oal2.deleted_at IS NULL
) oal ON true
LEFT JOIN LATERAL (
    SELECT MIN(oal3.created_at) FILTER (WHERE oal3.new_status = 'canceled') AS order_cancel_at,
           MIN(oal3.created_at) FILTER (WHERE oal3.new_status = 'PACKAGE_CANCELLED') AS pkg_cancel_at
    FROM public.order_audit_log oal3
    WHERE oal3.order_id = o.id AND oal3.deleted_at IS NULL
) oalc ON true
LEFT JOIN public.seller s ON s.id = (o.metadata->>'seller_id')
LEFT JOIN public.customer c ON c.id = o.customer_id AND c.deleted_at IS NULL
LEFT JOIN public.order_address oa ON oa.id = o.shipping_address_id AND oa.deleted_at IS NULL
LEFT JOIN LATERAL (
    SELECT fa2.first_name, fa2.last_name
    FROM public.jt_shipment js2
    LEFT JOIN public.fulfillment f2 ON f2.id = js2.fulfillment_id AND f2.deleted_at IS NULL
    LEFT JOIN public.fulfillment_address fa2 ON fa2.id = f2.delivery_address_id AND fa2.deleted_at IS NULL
    WHERE js2.order_id = o.id
    ORDER BY js2.created_at DESC
    LIMIT 1
) fa ON true
LEFT JOIN LATERAL (
    SELECT oi2.item_id
    FROM public.order_item oi2
    WHERE oi2.order_id = o.id AND oi2.deleted_at IS NULL
    LIMIT 1
) oi ON true
LEFT JOIN public.order_line_item oli ON oli.id = oi.item_id AND oli.deleted_at IS NULL
LEFT JOIN LATERAL (
    SELECT COALESCE(SUM(oi_latest.quantity * COALESCE(oi_latest.unit_price, oli_sum.unit_price, 0)), 0) AS line_items_sum
    FROM (
        SELECT DISTINCT ON (oi_sum.item_id) oi_sum.quantity, oi_sum.unit_price, oi_sum.item_id
        FROM public.order_item oi_sum
        WHERE oi_sum.order_id = o.id AND oi_sum.deleted_at IS NULL
        ORDER BY oi_sum.item_id, oi_sum.version DESC
    ) oi_latest
    LEFT JOIN public.order_line_item oli_sum ON oli_sum.id = oi_latest.item_id AND oli_sum.deleted_at IS NULL
) oi_subtotal ON true
LEFT JOIN LATERAL (
    SELECT osm2.amount
    FROM public.order_shipping os2
    JOIN public.order_shipping_method osm2 ON osm2.id = os2.shipping_method_id AND osm2.deleted_at IS NULL
    WHERE os2.order_id = o.id AND os2.deleted_at IS NULL
    LIMIT 1
) osm ON true
LEFT JOIN LATERAL (
    SELECT pc2.status, pc2.amount, pc2.captured_amount, pc2.completed_at, pc2.refunded_amount, pc2.id AS collection_id
    FROM public.order_payment_collection opc2
    JOIN public.payment_collection pc2 ON pc2.id = opc2.payment_collection_id AND pc2.deleted_at IS NULL
    WHERE opc2.order_id = o.id AND opc2.deleted_at IS NULL
    LIMIT 1
) pc ON true
LEFT JOIN LATERAL (
    SELECT COALESCE(SUM(ref.amount), 0) AS total_refunds,
           MAX(ref.created_at) AS last_refund_at,
           COUNT(ref.id) AS refund_count
    FROM refund ref
    JOIN payment p ON p.id = ref.payment_id
    WHERE p.payment_session_id IN (
        SELECT ps.id FROM payment_session ps
        WHERE ps.payment_collection_id = pc.collection_id AND ps.deleted_at IS NULL
    ) AND ref.deleted_at IS NULL
) ref_sum ON true
LEFT JOIN LATERAL (
    SELECT ps2.provider_id, ps2.id AS session_id
    FROM public.payment_session ps2
    WHERE ps2.payment_collection_id = pc.collection_id AND ps2.deleted_at IS NULL
    ORDER BY ps2.created_at DESC
    LIMIT 1
) ps ON true
LEFT JOIN LATERAL (
    SELECT gcl2.data
    FROM public.payment_gcash_logs gcl2
    WHERE gcl2.payment_session_id = ps.session_id AND gcl2.deleted_at IS NULL
    LIMIT 1
) gcl ON true
LEFT JOIN LATERAL (
    SELECT p2.data
    FROM public.payment p2
    WHERE p2.payment_session_id = ps.session_id AND p2.deleted_at IS NULL
    LIMIT 1
) pmt ON true
LEFT JOIN LATERAL (
    SELECT r2.id
    FROM public.refund r2
    JOIN public.payment p3 ON p3.id = r2.payment_id AND p3.deleted_at IS NULL
    WHERE p3.payment_session_id = ps.session_id AND r2.deleted_at IS NULL
    ORDER BY r2.created_at DESC
    LIMIT 1
) rf ON true
LEFT JOIN LATERAL (
    SELECT rps2.medusa_refund_id
    FROM public.refund_payment_status rps2
    WHERE rps2.order_id = o.id
    ORDER BY rps2.created_at DESC
    LIMIT 1
) rps ON true
LEFT JOIN LATERAL (
    SELECT COALESCE(
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         JOIN public.payment_channel pch ON pch.id = tf.payment_channel AND pch.deleted_at IS NULL
         WHERE tf.deleted_at IS NULL AND tf.status = 1
           AND tf.created_at <= o.created_at
           AND pch.provider_code = ps.provider_id
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         WHERE tf.deleted_at IS NULL AND tf.status = 1
           AND tf.created_at <= o.created_at
           AND tf.is_global = 1 AND COALESCE(tf.payment_channel,'') = ''
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        -- Tier 3: channel-specific, existed at order time (now inactive)
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         JOIN public.payment_channel pch ON pch.id = tf.payment_channel AND pch.deleted_at IS NULL
         WHERE tf.deleted_at IS NULL
           AND tf.created_at <= o.created_at
           AND pch.provider_code = ps.provider_id
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        -- Tier 4: global, existed at order time (now inactive)
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         WHERE tf.deleted_at IS NULL
           AND tf.created_at <= o.created_at
           AND tf.is_global = 1 AND COALESCE(tf.payment_channel,'') = ''
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        5.0
    ) AS rate
) tfr ON true
LEFT JOIN LATERAL (
    SELECT er2.status, er2.amount, er2.withholding_tax_rate, er2.refunded_amount, er2.released_at
    FROM public.escrow_record er2
    WHERE er2.order_id = o.id AND er2.deleted_at IS NULL
    LIMIT 1
) er ON true
LEFT JOIN LATERAL (
    SELECT ful2.packed_at, ful2.shipped_at, ful2.delivered_at, ful2.canceled_at
    FROM public.order_fulfillment oful2
    JOIN public.fulfillment ful2 ON ful2.id = oful2.fulfillment_id AND ful2.deleted_at IS NULL
    WHERE oful2.order_id = o.id
    LIMIT 1
) ful ON true
WHERE o.deleted_at IS NULL
"""

_STATS_SQL_TEMPLATE = """
SELECT
    COUNT(*) AS total_orders,
    COALESCE(SUM(COALESCE(oi_subtotal.line_items_sum, 0) + COALESCE(osm.amount, 0)), 0) AS total_revenue,
    COALESCE(SUM(GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0))), 0) AS total_refunds,
    COALESCE(SUM(er.amount), 0) AS total_escrow,
    COALESCE(SUM(CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE (o.metadata->>'commission_fee')::numeric END), 0) AS total_commission,
    COALESCE(SUM(CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE (o.metadata->'service_fees'->>'total_fees')::numeric END), 0) AS total_service_fee,
    COALESCE(SUM(CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE COALESCE((o.metadata->>'transaction_fee')::numeric, ROUND((COALESCE(pc.amount, 0) * COALESCE(tfr.rate, 2.5) / 100)::numeric, 2)) END), 0) AS total_transaction_fee,
    COALESCE(SUM(CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN 0 ELSE GREATEST(COALESCE((o.metadata->>'withholding_tax')::numeric,
        ROUND((
            (COALESCE(oi_subtotal.line_items_sum, 0)
             - COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
             - COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0)
             - (COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)
               - COALESCE((o.metadata->>'actual_3pl_shipping_cost')::numeric, COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)))
             - COALESCE(ref_sum.total_refunds, 0)
            ) * COALESCE(er.withholding_tax_rate, {wht_rate}) / 100
        )::numeric, 2)), 0) END), 0) AS total_withholding_tax,
    COALESCE(SUM(
        CASE WHEN o.status = 'canceled' OR er.status = 'refunded' THEN (COALESCE(oi_subtotal.line_items_sum, 0) - GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0))) ELSE (COALESCE(oi_subtotal.line_items_sum, 0))
        - COALESCE((o.metadata->>'commission_fee')::numeric, 0)
        - COALESCE((o.metadata->'service_fees'->>'total_fees')::numeric, 0)
        - COALESCE((o.metadata->>'transaction_fee')::numeric, ROUND((COALESCE(pc.amount, 0) * COALESCE(tfr.rate, 2.5) / 100)::numeric, 2))
        - GREATEST(COALESCE((o.metadata->>'withholding_tax')::numeric,
            ROUND((
                (COALESCE(oi_subtotal.line_items_sum, 0)
                 - COALESCE((o.metadata->'seller_voucher'->>'discount_amount')::numeric, 0)
                 - COALESCE((o.metadata->>'free_shipping_voucher')::numeric, 0)
                 - (COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)
                   - COALESCE((o.metadata->>'actual_3pl_shipping_cost')::numeric, COALESCE((o.metadata->>'estimated_shipping_amount')::numeric, 0)))
                 - COALESCE(ref_sum.total_refunds, 0)
                ) * COALESCE(er.withholding_tax_rate, {wht_rate}) / 100
            )::numeric, 2)), 0)
        - GREATEST(COALESCE(ref_sum.total_refunds, 0), COALESCE(er.refunded_amount, 0)) END
    ), 0) AS net_escrow,
    COALESCE(SUM({gateway_mdr}), 0) AS total_gateway_mdr
FROM public.order o
LEFT JOIN public.order_extension oe ON oe.order_id = o.id
LEFT JOIN public.seller s ON s.id = (o.metadata->>'seller_id')
LEFT JOIN public.customer c ON c.id = o.customer_id AND c.deleted_at IS NULL
LEFT JOIN LATERAL (
    SELECT oi2.item_id
    FROM public.order_item oi2
    WHERE oi2.order_id = o.id AND oi2.deleted_at IS NULL
    LIMIT 1
) oi ON true
LEFT JOIN public.order_line_item oli2 ON oli2.id = oi.item_id AND oli2.deleted_at IS NULL
LEFT JOIN LATERAL (
    SELECT COALESCE(SUM(oi_latest.quantity * COALESCE(oi_latest.unit_price, oli_sum.unit_price, 0)), 0) AS line_items_sum
    FROM (
        SELECT DISTINCT ON (oi_sum.item_id) oi_sum.quantity, oi_sum.unit_price, oi_sum.item_id
        FROM public.order_item oi_sum
        WHERE oi_sum.order_id = o.id AND oi_sum.deleted_at IS NULL
        ORDER BY oi_sum.item_id, oi_sum.version DESC
    ) oi_latest
    LEFT JOIN public.order_line_item oli_sum ON oli_sum.id = oi_latest.item_id AND oli_sum.deleted_at IS NULL
) oi_subtotal ON true
LEFT JOIN LATERAL (
    SELECT osm2.amount
    FROM public.order_shipping os2
    JOIN public.order_shipping_method osm2 ON osm2.id = os2.shipping_method_id AND osm2.deleted_at IS NULL
    WHERE os2.order_id = o.id AND os2.deleted_at IS NULL
    LIMIT 1
) osm ON true
LEFT JOIN LATERAL (
    SELECT pc2.amount, pc2.status, pc2.captured_amount, pc2.completed_at, pc2.refunded_amount, pc2.id AS collection_id
    FROM public.order_payment_collection opc2
    JOIN public.payment_collection pc2 ON pc2.id = opc2.payment_collection_id AND pc2.deleted_at IS NULL
    WHERE opc2.order_id = o.id AND opc2.deleted_at IS NULL
    LIMIT 1
) pc ON true
LEFT JOIN LATERAL (
    SELECT COALESCE(SUM(ref.amount), 0) AS total_refunds
    FROM refund ref
    JOIN payment p ON p.id = ref.payment_id
    WHERE p.payment_session_id IN (
        SELECT ps.id FROM payment_session ps
        WHERE ps.payment_collection_id = pc.collection_id AND ps.deleted_at IS NULL
    ) AND ref.deleted_at IS NULL
) ref_sum ON true
LEFT JOIN LATERAL (
    SELECT ps2.provider_id, ps2.id AS session_id
    FROM public.payment_session ps2
    WHERE ps2.payment_collection_id = pc.collection_id AND ps2.deleted_at IS NULL
    ORDER BY ps2.created_at DESC
    LIMIT 1
) ps ON true
LEFT JOIN LATERAL (
    SELECT gcl2.data
    FROM public.payment_gcash_logs gcl2
    WHERE gcl2.payment_session_id = ps.session_id AND gcl2.deleted_at IS NULL
    LIMIT 1
) gcl ON true
LEFT JOIN LATERAL (
    SELECT p2.data
    FROM public.payment p2
    WHERE p2.payment_session_id = ps.session_id AND p2.deleted_at IS NULL
    LIMIT 1
) pmt ON true
LEFT JOIN LATERAL (
    SELECT COALESCE(
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         JOIN public.payment_channel pch ON pch.id = tf.payment_channel AND pch.deleted_at IS NULL
         WHERE tf.deleted_at IS NULL AND tf.status = 1
           AND tf.created_at <= o.created_at
           AND pch.provider_code = ps.provider_id
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         WHERE tf.deleted_at IS NULL AND tf.status = 1
           AND tf.created_at <= o.created_at
           AND tf.is_global = 1 AND COALESCE(tf.payment_channel,'') = ''
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        -- Tier 3: channel-specific, existed at order time (now inactive)
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         JOIN public.payment_channel pch ON pch.id = tf.payment_channel AND pch.deleted_at IS NULL
         WHERE tf.deleted_at IS NULL
           AND tf.created_at <= o.created_at
           AND pch.provider_code = ps.provider_id
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        -- Tier 4: global, existed at order time (now inactive)
        (SELECT tf.rate_percentage
         FROM public.transaction_fee tf
         WHERE tf.deleted_at IS NULL
           AND tf.created_at <= o.created_at
           AND tf.is_global = 1 AND COALESCE(tf.payment_channel,'') = ''
           AND tf.start_date <= o.created_at::date::text
           AND tf.end_date >= o.created_at::date::text
         ORDER BY tf.created_at DESC
         LIMIT 1),
        5.0
    ) AS rate
) tfr ON true
LEFT JOIN LATERAL (
    SELECT er2.amount, er2.withholding_tax_rate, er2.status, er2.refunded_amount
    FROM public.escrow_record er2
    WHERE er2.order_id = o.id AND er2.deleted_at IS NULL
    LIMIT 1
) er ON true
LEFT JOIN LATERAL (
    SELECT ful2.packed_at, ful2.shipped_at, ful2.delivered_at, ful2.canceled_at
    FROM public.order_fulfillment oful2
    JOIN public.fulfillment ful2 ON ful2.id = oful2.fulfillment_id AND ful2.deleted_at IS NULL
    WHERE oful2.order_id = o.id
    LIMIT 1
) ful ON true
WHERE o.deleted_at IS NULL
"""

# Format templates with constant rate values (safe: hardcoded, not user input)
# gateway_mdr CASE is regenerated per request from gateway_fees.json so config edits apply live.
BASE_SELECT  = _BASE_SQL_TEMPLATE.format(wht_rate=WHT_DEFAULT_RATE, gateway_mdr=gateway_fees.sql_case_expr())
STATS_SELECT = _STATS_SQL_TEMPLATE.format(wht_rate=WHT_DEFAULT_RATE, gateway_mdr=gateway_fees.sql_case_expr())

def _daily_summary_csv(base_select, extra_where, params, date_from, date_to):
    """Day-level recon summary: paid / same-day cancels / subsequent-day cancels / refunds.

    Kept as its own CSV because repeating day totals on per-order rows would
    double-count when the per-order export is summed.
    """
    conn = get_db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    lo = date_from or '1900-01-01'
    hi = date_to or '2999-12-31'
    paid_sql = f"""
        WITH b AS ({base_select} AND {extra_where})
        SELECT paid_date AS day,
               COUNT(*) FILTER (WHERE captured_amount > 0) AS paid_orders,
               COALESCE(SUM(captured_amount) FILTER (WHERE captured_amount > 0), 0) AS paid_amount,
               COUNT(*) FILTER (WHERE cancellation_timing = 'Same-day') AS same_day_cancels,
               COALESCE(SUM(payment_amount) FILTER (WHERE cancellation_timing = 'Same-day'), 0) AS same_day_amount,
               COUNT(*) FILTER (WHERE cancellation_timing = 'Subsequent-day') AS subsequent_cancels,
               COALESCE(SUM(payment_amount) FILTER (WHERE cancellation_timing = 'Subsequent-day'), 0) AS subsequent_amount
        FROM b
        WHERE paid_date BETWEEN %s AND %s
        GROUP BY 1 ORDER BY 1
    """
    cur.execute(paid_sql, list(params) + [lo, hi])
    paid = {r['day']: r for r in cur.fetchall()}

    ref_sql = f"""
        WITH b AS ({base_select} AND {extra_where})
        SELECT refund_date AS day,
               COUNT(*) AS refund_orders,
               COALESCE(SUM(refund_amount), 0) AS refund_amount
        FROM b
        WHERE refund_date BETWEEN %s AND %s
        GROUP BY 1 ORDER BY 1
    """
    cur.execute(ref_sql, list(params) + [lo, hi])
    refunds = {r['day']: r for r in cur.fetchall()}

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Paid Orders", "Paid Amount",
                     "Same-day Cancellations", "Same-day Amount",
                     "Subsequent-day Cancellations", "Subsequent-day Amount",
                     "Refunded Orders", "Refund Amount"])
    for day in sorted(set(paid) | set(refunds)):
        p = paid.get(day) or {}
        r = refunds.get(day) or {}
        writer.writerow([day,
                         p.get('paid_orders', 0), p.get('paid_amount', 0),
                         p.get('same_day_cancels', 0), p.get('same_day_amount', 0),
                         p.get('subsequent_cancels', 0), p.get('subsequent_amount', 0),
                         r.get('refund_orders', 0), r.get('refund_amount', 0)])
    return 200, "text/csv", output.getvalue().encode(), True


def handle_recon_api(path, query_params):
    """Handle reconciliation portal API requests. Returns (status, content_type, body_bytes)"""
    try:
        date_from = query_params.get("date_from", [""])[0]
        date_to = query_params.get("date_to", [""])[0]
        order_status = query_params.get("order_status", [""])[0]
        payment_status = query_params.get("payment_status", [""])[0]
        escrow_status = query_params.get("escrow_status", [""])[0]
        search = query_params.get("search", [""])[0].strip()
        page = int(query_params.get("page", ["1"])[0])
        page_size = int(query_params.get("page_size", ["50"])[0])
        export_csv = query_params.get("export", [""])[0] == "csv"

        # Gateway MDR (platform cost) — regenerated from config each request.
        gm_expr = gateway_fees.sql_case_expr()
        base_select = _BASE_SQL_TEMPLATE.format(wht_rate=WHT_DEFAULT_RATE, gateway_mdr=gm_expr)
        stats_select = _STATS_SQL_TEMPLATE.format(wht_rate=WHT_DEFAULT_RATE, gateway_mdr=gm_expr)

        conditions = []
        params = []

        # Filter on the MANILA date of created_at — the board displays order_date
        # in Asia/Manila, so UTC-based bounds leak Sep 3 00:00-08:00 Manila rows
        # into a Sep 1-2 filter (order 260902XP3NIZD6, Sep 3, 2026). Matches the
        # refunds/claims/return-shipping boards + all anchor endpoints.
        # Date BASIS (Shaun, Sep 30 2026): the Date From/To applies to a chosen
        # lifecycle event, not only creation. Lets Shaun ask for orders
        # "delivered on the selected dates" (basis=delivered) instead of orders
        # created in the window that happen to be delivered now.
        date_basis = query_params.get("date_basis", ["created"])[0] or "created"
        BASIS_EXPRS = {
            "created":   "(o.created_at AT TIME ZONE 'Asia/Manila')::date",
            "paid":      "(pc.completed_at AT TIME ZONE 'Asia/Manila')::date",
            "delivered": "(ful.delivered_at AT TIME ZONE 'Asia/Manila')::date",
            "shipped":   "(ful.shipped_at AT TIME ZONE 'Asia/Manila')::date",
        }
        basis_expr = BASIS_EXPRS.get(date_basis, BASIS_EXPRS["created"])
        order_by = f"{basis_expr} DESC NULLS LAST, o.created_at DESC"
        date_conditions = []
        date_params = []
        if date_from:
            date_conditions.append(f"{basis_expr} >= %s")
            date_params.append(date_from)
        if date_to:
            date_conditions.append(f"{basis_expr} <= %s")
            date_params.append(date_to)
        if order_status:
            conditions.append("o.status = %s")
            params.append(order_status)
        if payment_status:
            conditions.append("pc.status = %s")
            params.append(payment_status)
        # Payment EVENT (Shaun, Sep 30 2026): keyed on the captured fact, which
        # survives cancellation. pc.status is overwritten to 'canceled' when an
        # order is cancelled after payment, so a "Completed" status filter misses
        # paid-then-cancelled orders (83 in Sep 2026; only 20 still 'completed').
        PAID_EVER = "(pc.status = 'completed' OR COALESCE(pc.captured_amount, 0) > 0 OR pc.completed_at IS NOT NULL)"
        payment_event = query_params.get("payment_event", [""])[0]
        if payment_event == "completed_ever":
            conditions.append(PAID_EVER)
        elif payment_event == "never_paid":
            conditions.append(f"NOT {PAID_EVER}")
        elif payment_event == "refunded":
            conditions.append("COALESCE(pc.refunded_amount, 0) > 0")
        if escrow_status:
            conditions.append("er.status = %s")
            params.append(escrow_status)
        logistics_status = query_params.get("logistics_status", [""])[0]
        if logistics_status:
            conditions.append("CASE WHEN ful.canceled_at IS NOT NULL THEN 'canceled' WHEN ful.delivered_at IS NOT NULL THEN 'delivered' WHEN ful.shipped_at IS NOT NULL THEN 'shipped' WHEN ful.packed_at IS NOT NULL THEN 'packed' ELSE 'pending' END = %s")
            params.append(logistics_status)
        fe_status = query_params.get("fe_status", [""])[0]
        if fe_status:
            conditions.append("oe.purchase_status = %s")
            params.append(fe_status)
        cancel_reason = query_params.get("cancel_reason", [""])[0]
        if cancel_reason == "__none__":
            conditions.append("COALESCE(o.metadata->>'cancellation_reason', '') = ''")
        elif cancel_reason:
            conditions.append("o.metadata->>'cancellation_reason' = %s")
            params.append(cancel_reason)
        payment_provider = query_params.get("payment_provider", [""])[0]
        if payment_provider:
            if payment_provider == "GCash":
                conditions.append("ps.provider_id IN ('pp_gcash_webpay', 'pp_gcashmp_glife')")
            elif payment_provider == "Xendit":
                conditions.append("ps.provider_id = 'pp_xendit'")
            elif payment_provider == "Stripe":
                conditions.append("ps.provider_id = 'pp_card_stripe-connect'")
            elif payment_provider == "System":
                conditions.append("ps.provider_id = 'pp_system_default'")
        payment_method = query_params.get("payment_method", [""])[0]
        if payment_method:
            # Payment Method options are grouped by PAYMENT PROVIDER (Shaun, Sep 29 2026):
            #   GCash  -> GCash            (GCash mini-program rail: pp_gcashmp_glife + pp_gcash_webpay)
            #   Xendit -> GCash / Maya / Credit Card
            #   Stripe -> Card
            # GCash mini-program and Xendit are SEPARATE payment flows.
            # NOTE: GCredit/GGives removed (Shaun, Sep 29 2026) — the mini-program logs
            # expose no payMethod, so the gap between them cannot be distinguished.
            GCASH_RAIL = "ps.provider_id IN ('pp_gcashmp_glife', 'pp_gcash_webpay')"
            if payment_method == "GCash":
                conditions.append(GCASH_RAIL)
            elif payment_method == "GCash (Xendit)":
                conditions.append("ps.provider_id = 'pp_xendit' AND pmt.data->>'method' = 'GCASH'")
            elif payment_method == "Maya":
                conditions.append("ps.provider_id = 'pp_xendit' AND pmt.data->>'method' = 'MAYA'")
            elif payment_method == "Credit Card":
                conditions.append("ps.provider_id = 'pp_xendit' AND pmt.data->>'method' = 'CARD'")
            elif payment_method == "Card (Stripe)":
                conditions.append("ps.provider_id = 'pp_card_stripe-connect'")
            elif payment_method in ("GCash (Mini Program)", "GCash Wallet"):
                # Legacy labels — whole GCash mini-program rail.
                conditions.append(GCASH_RAIL)
            elif payment_method in ("GCredit", "GGives", "Wallet"):
                # Retired labels — harmless so stale bookmarks return empty.
                conditions.append("false")
        if search:
            conditions.append("(oe.order_sn ILIKE %s OR o.id ILIKE %s OR s.name ILIKE %s OR c.email ILIKE %s OR c.first_name ILIKE %s OR c.last_name ILIKE %s)")
            params.extend([f"%{search}%", f"%{search}%", f"%{search}%", f"%{search}%", f"%{search}%", f"%{search}%"])

        non_date_conditions = list(conditions)
        non_date_params = list(params)
        conditions.extend(date_conditions)
        params.extend(date_params)
        non_date_where = " AND ".join(non_date_conditions) if non_date_conditions else "true"
        extra_where = " AND ".join(conditions) if conditions else "true"

        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        if query_params.get("export", [""])[0] == "daily":
            return _daily_summary_csv(base_select, non_date_where, non_date_params, date_from, date_to)

        if export_csv:
            data_sql = f"{base_select} AND {extra_where} ORDER BY {order_by} LIMIT 5000"
            cur.execute(data_sql, params)
            rows = cur.fetchall()

            output = io.StringIO()
            writer = csv.writer(output)
            headers = [d[0] for d in cur.description]
            # Buyer column = full name (first + last); email kept as its own
            # "Buyer Email" column placed right after Buyer. Matches the
            # shipping board behavior (Shaun, Sep 2, 2026).
            if "buyer_name" in headers and "buyer_username" in headers:
                headers.remove("buyer_username")
                headers.insert(headers.index("buyer_name") + 1, "buyer_username")
            # CSV cleanup (Shaun approved 2026-12-17, requested by Mary Rose):
            # drop the overstating "Refund Amount" column; keep payment_collection
            # refunded_amount as "Refunded Amount".
            if "refund_amount" in headers:
                headers.remove("refund_amount")
            header_map = {
                "order_id": "Order #",
                "buyer_name": "Buyer",
                "buyer_username": "Buyer Email",
                "order_status": "BE Status",
                "fe_status": "FE Status",
                "status_updated_at": "Status Updated",
                "cancelled_date": "Cancelled Date",
                "cancellation_reason": "Cancel Reason",
                "gateway_mdr": "Gateway MDR",
                "escrow_released_at": "Escrow Released",
                "gcash_reference": "GCash Reference No.",
                "refund_id": "Refund ID",
                "refunded_amount": "Refunded Amount",
                "refund_date": "Refund Date",
                "refund_count": "Refund Count",
                "cancellation_timing": "Cancellation Timing",
                "voucher_applied": "Voucher Applied",
                "item_price": "Item Price",
                "item_voucher": "Item Voucher",
                "other_discount": "Other Discount",
                "shipping_voucher": "Shipping Voucher",
                "platform_funded_voucher": "Platform-funded voucher",
                "seller_funded_voucher": "Seller-funded voucher",
                "total_amount": "Total Amount",
                "estimated_shipping_fee": "ESF (Estimated Shipping Fee)",
                "actual_shipping_fee": "Actual Shipping Fee",
                "paid_date": "Paid Date",
            }
            writer.writerow([header_map.get(h, h) for h in headers])
            for r in rows:
                writer.writerow([str(r[h]) if r.get(h) is not None else '' for h in headers])
            return 200, "text/csv", output.getvalue().encode(), True

        # Count
        count_sql = f"SELECT COUNT(*) AS total FROM ({base_select} AND {extra_where}) sub"
        cur.execute(count_sql, params)
        total = cur.fetchone()["total"]

        # Data
        data_sql = f"{base_select} AND {extra_where} ORDER BY {order_by} LIMIT %s OFFSET %s"
        offset = (page - 1) * page_size
        cur.execute(data_sql, params + [page_size, offset])
        rows = _serialize(cur.fetchall())

        # Stats
        stats_sql = f"{stats_select} AND {extra_where}"
        cur.execute(stats_sql, params)
        stats = _serialize([cur.fetchone()])[0]

        body = json.dumps({"rows": rows, "total": total, "page": page, "page_size": page_size, "stats": stats})
        return 200, "application/json", body.encode(), True

    except Exception as e:
        return 500, "application/json", json.dumps({"error": str(e)}).encode(), True

def handle_order_reconcile_api(body_json):
    """Handle order reconciliation: match uploaded CSV references against DB.
    Returns (status, content_type, body_bytes, allow_cors)"""
    try:
        references = body_json.get("references", [])
        if not references or not isinstance(references, list):
            return 400, "application/json", json.dumps({"error": "references array required"}).encode(), True
        if len(references) > 20000:
            return 400, "application/json", json.dumps({"error": "max 20,000 references"}).encode(), True

        # Channel rail: scope matching to one provider (Xendit vs GCash).
        channel = str(body_json.get('channel', 'all') or 'all').strip().lower()
        _provs = _CHANNEL_PROVIDERS.get(channel)
        chan_clause = ""
        chan_params = []
        if _provs:
            chan_clause = " AND ps.provider_id = ANY(%s)"
            chan_params = [list(_provs)]

        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        # Batch query: match payment_session.id against CSV References
        cur.execute("""
            SELECT
                ps.id AS session_id,
                ps.status AS payment_status,
                ps.provider_id,
                COALESCE(pc.amount, 0) AS payment_amount,
                COALESCE(pc.id,'') AS collection_id,
                COALESCE(oe.order_sn, o.id) AS order_id,
                s.name AS merchant,
                p.data->>'payment_reference' AS xendit_reference,
                p.data->>'method' AS xendit_method,
                gcl.data->'response'->'paymentViews'->0->'payOptionInfos'->0->>'payMethod' AS gcash_method,
                COALESCE(ref_sum.total_refunds, 0) AS refund_amount,
                er_data.escrow_status,
                COALESCE(er_data.escrow_refunded, 0) AS escrow_refunded
            FROM payment_session ps
            LEFT JOIN payment_collection pc ON pc.id = ps.payment_collection_id
            LEFT JOIN order_payment_collection opc ON opc.payment_collection_id = pc.id
            LEFT JOIN "order" o ON o.id = opc.order_id
            LEFT JOIN order_extension oe ON oe.order_id = o.id
            LEFT JOIN seller s ON s.id = (o.metadata->>'seller_id')
            LEFT JOIN payment p ON p.payment_session_id = ps.id
            LEFT JOIN payment_gcash_logs gcl ON gcl.payment_session_id = ps.id
            LEFT JOIN (
                SELECT payment_id, SUM(amount) AS total_refunds
                FROM refund
                WHERE deleted_at IS NULL
                GROUP BY payment_id
            ) ref_sum ON ref_sum.payment_id = ps.id
            LEFT JOIN (
                SELECT DISTINCT ON (er.order_id)
                    er.order_id,
                    er.status AS escrow_status,
                    COALESCE(er.refunded_amount, 0) AS escrow_refunded
                FROM escrow_record er
                WHERE er.deleted_at IS NULL
                ORDER BY er.order_id, er.created_at DESC
            ) er_data ON er_data.order_id = o.id
            WHERE ps.id = ANY(%s)""" + chan_clause, tuple([references] + chan_params))

        db_rows = cur.fetchall()
        db_map = {}
        for r in db_rows:
            db_map[r['session_id']] = r

        # Also resolve references that have suffixes (e.g. "payses_XYZ_abc-def")
        # Try root matching for refs not found
        remaining_refs = [ref for ref in references if ref not in db_map]
        if remaining_refs:
            # Strip suffixes: everything after the second underscore might be a suffix
            suffix_map = {}
            for ref in remaining_refs:
                # Split on underscore, take first 2 parts as root
                parts = ref.rsplit('_', 2)
                if len(parts) >= 2 and parts[0].startswith('payses_'):
                    root = parts[0] + '_' + parts[1]
                    suffix_map[ref] = root
            if suffix_map:
                roots = list(set(suffix_map.values()))
                cur.execute("""
                    SELECT
                        ps.id AS session_id,
                        ps.status AS payment_status,
                        ps.provider_id,
                        COALESCE(pc.amount, 0) AS payment_amount,
                        COALESCE(pc.id,'') AS collection_id,
                        COALESCE(oe.order_sn, o.id) AS order_id,
                        s.name AS merchant,
                        p.data->>'payment_reference' AS xendit_reference,
                        COALESCE(ref_sum.total_refunds, 0) AS refund_amount,
                        er_data.escrow_status,
                        COALESCE(er_data.escrow_refunded, 0) AS escrow_refunded
                    FROM payment_session ps
                    LEFT JOIN payment_collection pc ON pc.id = ps.payment_collection_id
                    LEFT JOIN order_payment_collection opc ON opc.payment_collection_id = pc.id
                    LEFT JOIN "order" o ON o.id = opc.order_id
                    LEFT JOIN order_extension oe ON oe.order_id = o.id
                    LEFT JOIN seller s ON s.id = (o.metadata->>'seller_id')
                    LEFT JOIN payment p ON p.payment_session_id = ps.id
                    LEFT JOIN (
                        SELECT payment_id, SUM(amount) AS total_refunds
                        FROM refund WHERE deleted_at IS NULL GROUP BY payment_id
                    ) ref_sum ON ref_sum.payment_id = ps.id
                    LEFT JOIN (
                        SELECT DISTINCT ON (er.order_id)
                            er.order_id,
                            er.status AS escrow_status,
                            COALESCE(er.refunded_amount, 0) AS escrow_refunded
                        FROM escrow_record er
                        WHERE er.deleted_at IS NULL
                        ORDER BY er.order_id, er.created_at DESC
                    ) er_data ON er_data.order_id = o.id
                    WHERE ps.id = ANY(%s)""" + chan_clause, tuple([roots] + chan_params))
                for r in cur.fetchall():
                    if r['session_id'] not in db_map:
                        db_map[r['session_id']] = r
                # Map suffix refs to root results
                for ref in remaining_refs:
                    if ref in suffix_map and suffix_map[ref] in db_map and ref not in db_map:
                        db_map[ref] = dict(db_map[suffix_map[ref]])
                        db_map[ref]['_suffix_match'] = True

        cur.close()
        conn.close()

        return 200, "application/json", json.dumps({"db_map": {k: _serialize_one(v) for k, v in db_map.items()}}).encode(), True

    except Exception as e:
        return 500, "application/json", json.dumps({"error": str(e)}).encode(), True


_ANCHOR_LINE_TYPES = ('PAYMENT', 'REFUND')

# MDR transparency (GCash statements): contracted rate + tolerance band.
# Contractual baseline = 2.50% VAT-inclusive MDR (pricing policy §7).
_MDR_CONTRACT_PCT = float(os.environ.get('RECON_MDR_CONTRACT_PCT', '2.50') or 2.50)
_MDR_TOLERANCE_BPS = float(os.environ.get('RECON_MDR_TOL_BPS', '5') or 5)

_PROVIDER_CASE = """CASE WHEN ps.provider_id IN ('pp_gcash_webpay', 'pp_gcashmp_glife') THEN 'GCash'
                WHEN ps.provider_id = 'pp_xendit' THEN 'Xendit'
                WHEN ps.provider_id = 'pp_card_stripe-connect' THEN 'Stripe'
                WHEN ps.provider_id = 'pp_system_default' THEN 'System'
                ELSE COALESCE(ps.provider_id, 'Unknown') END"""

# Channel rails: each settlement file matches ONLY its own channel's sessions.
_CHANNEL_PROVIDERS = {
    'xendit': ('pp_xendit',),
    'gcash': ('pp_gcashmp_glife', 'pp_gcash_webpay'),
}


def _channel_filter_sql(channel):
    """SQL fragment scoping a query to one provider rail. '' => all channels."""
    provs = _CHANNEL_PROVIDERS.get((channel or '').strip().lower())
    if not provs:
        return ''
    return " AND ps.provider_id IN (" + ",".join("'%s'" % p for p in provs) + ")"


# Ledger-anchored order recon as Xendit-style LINES: one PAYMENT line per captured
# charge (dated by capture) + one REFUND line per refund row (dated by refund time).
_ANCHOR_LINES_SQL = """
WITH pay_lines AS (
    SELECT
        'PAYMENT'::text AS line_type,
        COALESCE(p.id, ps.id) AS line_id,
        ps.id AS session_id,
        COALESCE(oe.order_sn, o.id) AS order_id,
        (COALESCE(p.captured_at, p.created_at, pc.created_at) AT TIME ZONE 'Asia/Manila')::timestamp AS line_date,
        (o.created_at AT TIME ZONE 'Asia/Manila')::timestamp AS order_date,
        COALESCE(s.name, 'Unknown') AS merchant,
        COALESCE(pc.amount, 0) AS amount,
        COALESCE((os.totals->>'original_order_total')::numeric, 0)::numeric AS order_total,
        COALESCE(NULLIF(p.data->>'paymentId', ''), ps.id) AS parent_key,
        COALESCE(p.data->>'payment_reference', ps.id) AS ref,
        COALESCE(p.data->>'payment_reference', ps.id) AS pair_ref,
        COALESCE(p.data->>'paymentId', '') AS alt_ref,
        NULL::text AS refund_id,
        NULL::text AS refund_reason,
        NULL::text AS refund_status,
        {provider} AS provider,
        COALESCE(pc.status, 'N/A') AS payment_status,
        o.status AS order_status,
        COALESCE(er.status, '') AS escrow_status
    FROM public.payment_session ps
    JOIN public.order_payment_collection opc ON opc.payment_collection_id = ps.payment_collection_id AND opc.deleted_at IS NULL
    JOIN public."order" o ON o.id = opc.order_id AND o.deleted_at IS NULL
    LEFT JOIN public.payment_collection pc ON pc.id = ps.payment_collection_id AND pc.deleted_at IS NULL
    LEFT JOIN public.order_extension oe ON oe.order_id = o.id
    LEFT JOIN public.seller s ON s.id = (o.metadata->>'seller_id')
    LEFT JOIN public.payment p ON p.payment_session_id = ps.id AND p.deleted_at IS NULL
    LEFT JOIN LATERAL (
        SELECT os.totals FROM public.order_summary os
        WHERE os.order_id = o.id AND os.deleted_at IS NULL
        ORDER BY os.version DESC NULLS LAST LIMIT 1
    ) os ON true
    LEFT JOIN LATERAL (
        SELECT er.status FROM public.escrow_record er
        WHERE er.order_id = o.id AND er.deleted_at IS NULL LIMIT 1
    ) er ON true
    WHERE ps.deleted_at IS NULL AND p.captured_at IS NOT NULL{channel_filter}
),
ref_lines AS (
    SELECT
        'REFUND'::text AS line_type,
        r.id AS line_id,
        ps.id AS session_id,
        COALESCE(oe.order_sn, o.id) AS order_id,
        (r.created_at AT TIME ZONE 'Asia/Manila')::timestamp AS line_date,
        (o.created_at AT TIME ZONE 'Asia/Manila')::timestamp AS order_date,
        COALESCE(s.name, 'Unknown') AS merchant,
        r.amount AS amount,
        COALESCE((os.totals->>'original_order_total')::numeric, 0)::numeric AS order_total,
        r.id AS parent_key,
        COALESCE(p.data->'refunds'->(r.id)->>'refund_reference', r.metadata->>'xendit_refund_id', r.id) AS ref,
        COALESCE(p.data->>'payment_reference', ps.id) AS pair_ref,
        COALESCE(p.data->>'paymentId', '') AS alt_ref,
        r.id AS refund_id,
        COALESCE(rr.label, 'N/A') AS refund_reason,
        COALESCE(r.metadata->>'gcash_refund_status', p.data->'refunds'->(r.id)->>'refund_status', '') AS refund_status,
        {provider} AS provider,
        COALESCE(pc.status, 'N/A') AS payment_status,
        o.status AS order_status,
        COALESCE(er.status, '') AS escrow_status
    FROM public.refund r
    JOIN public.payment p ON p.id = r.payment_id AND p.deleted_at IS NULL
    JOIN public.payment_session ps ON ps.id = p.payment_session_id AND ps.deleted_at IS NULL
    LEFT JOIN public.payment_collection pc ON pc.id = ps.payment_collection_id AND pc.deleted_at IS NULL
    LEFT JOIN public.order_payment_collection opc ON opc.payment_collection_id = ps.payment_collection_id AND opc.deleted_at IS NULL
    LEFT JOIN public."order" o ON o.id = opc.order_id AND o.deleted_at IS NULL
    LEFT JOIN public.order_extension oe ON oe.order_id = o.id
    LEFT JOIN public.seller s ON s.id = (o.metadata->>'seller_id')
    LEFT JOIN LATERAL (
        SELECT os.totals FROM public.order_summary os
        WHERE os.order_id = o.id AND os.deleted_at IS NULL
        ORDER BY os.version DESC NULLS LAST LIMIT 1
    ) os ON true
    LEFT JOIN public.refund_reason rr ON rr.id = r.refund_reason_id AND rr.deleted_at IS NULL
    LEFT JOIN LATERAL (
        SELECT er.status FROM public.escrow_record er
        WHERE er.order_id = o.id AND er.deleted_at IS NULL LIMIT 1
    ) er ON true
    WHERE r.deleted_at IS NULL{channel_filter}
)
SELECT * FROM pay_lines WHERE line_date::date BETWEEN %s AND %s
UNION ALL
SELECT * FROM ref_lines WHERE line_date::date BETWEEN %s AND %s
ORDER BY session_id, line_date
"""


def _normalize_line_types(raw):
    """Normalize the lineTypes filter. '' / 'ALL' / None -> both PAYMENT + REFUND;
    a subset is allowed; unknown values -> None (invalid)."""
    if raw is None:
        return list(_ANCHOR_LINE_TYPES)
    if isinstance(raw, str):
        raw = raw.strip()
        if raw in ('', 'ALL'):
            return list(_ANCHOR_LINE_TYPES)
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return list(_ANCHOR_LINE_TYPES)
    out = [str(s).strip().upper() for s in raw if str(s).strip()]
    if not out:
        return list(_ANCHOR_LINE_TYPES)
    if any(s not in _ANCHOR_LINE_TYPES for s in out):
        return None
    return out


def _csv_num(v):
    """Parse a statement numeric cell: strips ₱ / commas / %, '-' placeholders."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace('₱', '').replace(',', '').replace('%', '')
    t = t.strip()
    if t in ('', '-', '--', 'n/a', 'N/A'):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _csv_kind(v):
    """Classify a CSV 'type' cell into PAYMENT / REFUND ('' = unknown)."""
    v = str(v or '').strip().upper()
    if not v:
        return ''
    if any(k in v for k in ('REFUND', 'REVERSAL', 'DISBURS', 'RETURN', 'CREDIT')):
        return 'REFUND'
    if any(k in v for k in ('CHARGE', 'PAYMENT', 'COLLECT', 'SALE', 'DEBIT')):
        return 'PAYMENT'
    return ''


def handle_order_reconcile_anchor_api(body_json):
    """Ledger-anchored order recon — Xendit-style LINES.

    Anchor = ledger lines settled in the date range (Manila):
      * PAYMENT (+gross)  — captured charges (payment.captured_at not null), dated by capture
      * REFUND  (-amount) — every refund row, dated by refund.created_at
    Never-paid / abandoned checkouts are excluded by construction (no settled charge).

    Optional CSV rows (reference [+ amount] [+ type]) are evidence, matched LINE-TO-LINE:
      verdicts = matched / amount_mismatch / missing (ledger line absent from the file);
      CSV references with no ledger key -> not_in_ledger extras. A refund with no provider
      reference falls back to its parent charge reference (matched_via_parent).
    """
    try:
        date_from = str(body_json.get('dateFrom', '') or '').strip()
        date_to = str(body_json.get('dateTo', '') or '').strip()
        channel = str(body_json.get('channel', 'all') or 'all').strip().lower()
        line_types = _normalize_line_types(body_json.get('lineTypes', 'ALL'))
        rows = body_json.get('rows') or []

        if not date_from or not date_to:
            return 400, "application/json", json.dumps({"error": "dateFrom and dateTo required"}).encode(), True
        try:
            datetime.strptime(date_from, '%Y-%m-%d')
            datetime.strptime(date_to, '%Y-%m-%d')
        except ValueError:
            return 400, "application/json", json.dumps({"error": "dates must be YYYY-MM-DD"}).encode(), True
        if line_types is None:
            return 400, "application/json", json.dumps({"error": "invalid lineTypes"}).encode(), True

        conn = get_db()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            _ANCHOR_LINES_SQL.format(provider=_PROVIDER_CASE, channel_filter=_channel_filter_sql(channel)),
            (date_from, date_to, date_from, date_to))

        db_rows = cur.fetchall()
        cur.close()
        conn.close()

        # ---- CSV evidence index: reference -> collected amount / kinds ----
        # GCash settlement statements list one row per Trans ID: a payment (positive)
        # and, when refunded, a second row for the refund (negative) on the SAME id.
        # Track the sides separately so a refund never nets its parent charge to zero.
        csv_by_ref = {}
        has_amounts = False
        for r in rows:
            ref = str(r.get('reference', '') or '').strip()
            if not ref:
                continue
            amt = r.get('amount')
            kind = _csv_kind(r.get('type'))
            val = _csv_num(amt)
            if val:
                has_amounts = True
            entry = csv_by_ref.setdefault(
                ref, {'total': 0.0, 'pos': 0.0, 'neg': 0.0, 'n': 0, 'kinds': set(),
                      'mdr': None, 'mdr_pct': None, 'tax': None, 'net': None,
                      'trans_amount': None})
            # MDR / tax / net columns (GCash settlement detail) — keep the first
            # non-empty value seen for this reference.
            for fld in ('mdr', 'mdr_pct', 'tax', 'net', 'trans_amount'):
                if entry.get(fld) is None:
                    v = _csv_num(r.get(fld))
                    if v is not None:
                        entry[fld] = v
            if val:
                entry['total'] += val
                if val > 0:
                    entry['pos'] += val
                elif val < 0:
                    entry['neg'] += val
            if kind:
                entry['kinds'].add(kind)
            elif val is not None and val < 0:
                # unambiguous: money out of the account = refund
                entry['kinds'].add('REFUND')
            entry['n'] += 1

        ledger_refs = set()
        for row in db_rows:
            for k in (row['ref'], row['pair_ref'], row['refund_id'], row['session_id'],
                      row['order_id'], row.get('alt_ref')):
                if k:
                    ledger_refs.add(k)

        # ---- parent / child grouping -----------------------------------------
        # A GCash mini-program Trans ID can settle SEVERAL orders: the ledger joins
        # one payment_collection to N order lines, so the collection amount repeats
        # on every order (₱1,320 payment across 2 orders used to show ₱2,640).
        # Group by parent_key -> show the payment ONCE, with per-order allocations
        # beneath it, and a tie-out of allocations vs the payment gross.
        parent_groups = {}
        parent_order = []
        for row in db_rows:
            if row['line_type'] not in line_types:
                continue
            pk = str(row.get('parent_key') or row['session_id'] or row['line_id'])
            gkey = (row['line_type'], pk)
            if gkey not in parent_groups:
                parent_groups[gkey] = []
                parent_order.append(gkey)
            parent_groups[gkey].append(row)

        out_rows = []
        matched = mismatch = missing = 0
        matched_amt = mismatch_amt = missing_amt = 0.0
        tieout_breaks = 0
        mdr_flagged = 0
        order_line_count = 0

        for gkey in parent_order:
            grow = parent_groups[gkey]
            line_type, parent_key = gkey
            rows_all = sorted(grow, key=lambda r: (r['order_date'] or r['line_date']))
            head = rows_all[0]
            amt = round(float(head['amount'] or 0), 2)
            signed = round(amt if line_type == 'PAYMENT' else -amt, 2)

            # per-order allocation: proportional to the order total; even split when
            # the order summary is unavailable. Last child absorbs rounding.
            totals = [float(r.get('order_total') or 0) for r in rows_all]
            order_total_sum = round(sum(totals), 2)
            n = len(rows_all)
            base = order_total_sum if order_total_sum > 0 else 0.0
            allocs = []
            running = 0.0
            for i, t in enumerate(totals):
                if i == n - 1:
                    alloc = round(amt - running, 2)
                elif base > 0:
                    alloc = round(amt * (t / base), 2)
                else:
                    alloc = round(amt / n, 2)
                running = round(running + alloc, 2)
                allocs.append(alloc)

            children = []
            for i, r in enumerate(rows_all):
                children.append({
                    'order_sn': r['order_id'],
                    'alloc': allocs[i],
                    'order_total': round(totals[i], 2),
                    'order_status': r['order_status'],
                    'escrow_status': r['escrow_status'],
                    'line_date': r['line_date'].strftime('%Y-%m-%d %H:%M:%S') if r['line_date'] else '',
                    'order_date': r['order_date'].strftime('%Y-%m-%d %H:%M:%S') if r['order_date'] else '',
                    'merchant': r['merchant'],
                    'ref': r['ref'],
                    'payment_status': r['payment_status'],
                })
            order_line_count += len(children)

            # tie-out: do the order totals add back to the payment gross?
            # (payments only — a partial refund is legitimately < order total)
            if line_type == 'PAYMENT' and order_total_sum > 0:
                tieout_diff = round(amt - order_total_sum, 2)
                tieout_ok = abs(tieout_diff) < 0.01
                if not tieout_ok:
                    tieout_breaks += 1
            else:
                tieout_diff = None
                tieout_ok = True

            d = {
                'line_type': line_type,
                'line_id': parent_key,
                'parent_key': parent_key,
                'session_id': head['session_id'],
                'order_id': children[0]['order_sn'] if children else '',
                'line_date': head['line_date'].strftime('%Y-%m-%d %H:%M:%S') if head['line_date'] else '',
                'order_date': head['order_date'].strftime('%Y-%m-%d %H:%M:%S') if head['order_date'] else '',
                'merchant': head['merchant'],
                'amount': amt,
                'signed_amount': signed,
                'ref': head['ref'],
                'alt_ref': head.get('alt_ref') or '',
                'pair_ref': head['pair_ref'],
                'refund_id': head['refund_id'],
                'refund_reason': head['refund_reason'],
                'refund_status': head['refund_status'],
                'provider': head['provider'],
                'payment_status': head['payment_status'],
                'order_status': head['order_status'],
                'escrow_status': head['escrow_status'],
                'orders': len(children),
                'children': children,
                'order_total_sum': order_total_sum,
                'tieout_diff': tieout_diff,
                'tieout_ok': tieout_ok,
            }

            # match this PARENT against the statement (one GCash row per Trans ID)
            hit = csv_by_ref.get(head['ref'])
            used_key = head['ref']
            via_parent = False
            if hit is None and head.get('alt_ref'):
                hit = csv_by_ref.get(head['alt_ref'])
                used_key = head['alt_ref']
            if hit is None and line_type == 'REFUND' and head['pair_ref']:
                cand = csv_by_ref.get(head['pair_ref'])
                if cand:
                    parent_amt_hit = abs(round(cand['neg'], 2)) if cand['neg'] else round(cand['pos'], 2)
                    if 'REFUND' in cand['kinds'] or abs(parent_amt_hit - amt) < 0.01:
                        hit = cand
                        used_key = head['pair_ref']
                        via_parent = True

            cand_amt = None
            if hit is not None:
                if line_type == 'PAYMENT':
                    cand_amt = round(hit['pos'], 2) if hit['pos'] else None
                    if cand_amt is None and 'PAYMENT' in hit['kinds']:
                        cand_amt = abs(round(hit['neg'], 2))
                else:
                    cand_amt = abs(round(hit['neg'], 2)) if hit['neg'] else None
                    if cand_amt is None and 'REFUND' in hit['kinds']:
                        cand_amt = round(hit['pos'], 2)

            # ---- MDR transparency (GCash statements carry fee + effective rate) --
            gross = None
            mdr = None
            mdr_pct_declared = None
            tax = None
            net_settlement = None
            if hit is not None:
                gross = hit.get('trans_amount')
                mdr = hit.get('mdr')
                mdr_pct_declared = hit.get('mdr_pct')
                tax = hit.get('tax')
                net_settlement = hit.get('net')
            mdr_base = round(gross, 2) if gross else amt
            mdr_pct_eff = None
            mdr_var_bps = None
            mdr_flag = False
            if mdr is not None and mdr_base:
                mdr_pct_eff = round(float(mdr) / float(mdr_base) * 100, 4)
                mdr_var_bps = round((mdr_pct_eff - _MDR_CONTRACT_PCT) * 100, 1)
                mdr_flag = abs(mdr_var_bps) > _MDR_TOLERANCE_BPS
            d.update({
                'csv_trans_amount': round(gross, 2) if gross else None,
                'mdr': round(float(mdr), 2) if mdr is not None else None,
                'mdr_pct_declared': mdr_pct_declared,
                'mdr_pct_effective': mdr_pct_eff,
                'mdr_base': mdr_base,
                'contract_pct': _MDR_CONTRACT_PCT,
                'mdr_var_bps': mdr_var_bps,
                'mdr_flag': mdr_flag,
                'tax_withheld': round(float(tax), 2) if tax is not None else None,
                'net_settlement': round(float(net_settlement), 2) if net_settlement is not None else None,
            })
            if mdr_flag:
                mdr_flagged += 1

            if hit is None or cand_amt is None:
                d['verdict'] = 'missing'
                d['csv_amount'] = None
                d['diff'] = None
                missing += 1
                missing_amt += abs(signed)
                out_rows.append(d)
                continue

            d['csv_amount'] = cand_amt
            if via_parent:
                d['matched_via_parent'] = True
            kinds = hit['kinds']
            side_ok = ((line_type == 'PAYMENT' and hit['pos'] != 0) or
                       (line_type == 'REFUND' and hit['neg'] != 0))
            type_ok = (not kinds) or (line_type in kinds) or side_ok
            if not has_amounts:
                d['verdict'] = 'matched'
                d['diff'] = None
                matched += 1
                matched_amt += signed
            elif type_ok and abs(cand_amt - amt) < 0.01:
                d['verdict'] = 'matched'
                d['diff'] = round(cand_amt - amt, 2)
                matched += 1
                matched_amt += signed
            else:
                d['diff'] = round(cand_amt - amt, 2)
                d['verdict'] = 'amount_mismatch'
                mismatch += 1
                mismatch_amt += abs(signed)
            out_rows.append(d)

        extras = []
        for ref, info in csv_by_ref.items():
            if ref not in ledger_refs:
                extras.append({'reference': ref, 'csv_amount': round(info['total'], 2), 'csv_count': info['n']})

        pay_lines = [r for r in out_rows if r['line_type'] == 'PAYMENT']
        ref_lines = [r for r in out_rows if r['line_type'] == 'REFUND']
        anchor_total = len(out_rows)
        payment_amount = round(sum(r['amount'] for r in pay_lines), 2)
        refund_amount = round(sum(r['amount'] for r in ref_lines), 2)
        stats = {
            'channel': channel,
            'anchor_lines': anchor_total,
            'anchor_order_lines': order_line_count,
            'anchor_sessions': len({r['session_id'] for r in out_rows if r['session_id']}),
            'payment_lines': len(pay_lines),
            'payment_amount': payment_amount,
            'refund_lines': len(ref_lines),
            'refund_amount': refund_amount,
            'net_amount': round(payment_amount - refund_amount, 2),
            'matched': matched,
            'matched_amount': round(matched_amt, 2),
            'mismatch': mismatch,
            'mismatch_amount': round(mismatch_amt, 2),
            'missing': missing,
            'missing_amount': round(missing_amt, 2),
            'extras': len(extras),
            'extras_amount': round(sum(e['csv_amount'] for e in extras), 2),
            'tieout_breaks': tieout_breaks,
            'mdr_flagged': mdr_flagged,
            'mdr_contract_pct': _MDR_CONTRACT_PCT,
            'mdr_tolerance_bps': _MDR_TOLERANCE_BPS,
            'completeness_pct': round(matched / anchor_total * 100, 2) if anchor_total else 100.0,
            'csv_evidence': bool(rows),
        }
        return 200, "application/json", json.dumps({"stats": stats, "rows": out_rows, "extras": extras}).encode(), True
    except Exception as e:
        import traceback; traceback.print_exc()
        return 500, "application/json", json.dumps({"error": str(e)}).encode(), True


def _serialize_one(r):
    """Serialize a single dict row"""
    if r is None:
        return None
    result = {}
    for k, v in r.items():
        if v is None:
            result[k] = None
        elif type(v).__name__ == 'Decimal':
            result[k] = float(v)
        elif hasattr(v, 'isoformat'):
            result[k] = v.strftime("%Y-%m-%d %H:%M")
        else:
            result[k] = v
    return result


def serve_recon_portal():
    """Return the reconciliation portal HTML"""
    import os
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recon_portal.html")
    if os.path.exists(html_path):
        with open(html_path, "rb") as f:
            return f.read()
    return _RECON_HTML.encode()

_RECON_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Order Reconciliation — MallPlus</title>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@300;400;500;600;700&family=Quicksand:wght@500;600;700&display=swap" rel="stylesheet"/>
<link href="https://fonts.cdnfonts.com/css/garet" rel="stylesheet"/>
<style>
  :root { --bg: #E0F7F5; --card: #FFFFFF; --border: rgba(0,175,160,.25); --text: #1A1035; --dim: #6B7280; --accent: #00AFA0; --green: #00AFA0; --red: #EF4444; --amber: #C4880A; }
  * { margin:0; padding:0; box-sizing:border-box; }
  body { font-family: 'Space Grotesk',system-ui,sans-serif; background: linear-gradient(135deg,#3724ED 0%,#1A9FD8 45%,#00AFA0 100%); background-attachment: fixed; color: var(--text); font-size: 13px; min-height: 100vh; }
  header { background: rgba(255,255,255,.9); backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px); border-bottom: 1px solid var(--border); padding: 12px 24px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
  header h1 { font-family: 'Garet','Space Grotesk',sans-serif; font-size: 18px; font-weight: 600; }
  header .nav { display: flex; gap: 8px; }
  header .badge { font-size: 11px; color: var(--accent); }
  .container { max-width: 1900px; margin: 0 auto; padding: 16px 24px; }
  .filters { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 16px; display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; }
  .filter-group { display: flex; flex-direction: column; gap: 4px; }
  .filter-group label { font-size: 11px; color: var(--dim); text-transform: uppercase; letter-spacing: .5px; }
  .filter-group input, .filter-group select { background: var(--bg); border: 1px solid var(--border); color: var(--text); padding: 8px 12px; border-radius: 6px; font-size: 13px; min-width: 150px; }
  .filter-group input:focus, .filter-group select:focus { outline: none; border-color: var(--accent); }
  .btn { padding: 8px 20px; border-radius: 6px; font-size: 13px; font-weight: 500; cursor: pointer; border: none; transition: all .15s; }
  .btn-primary { background: var(--accent); color: #fff; border-radius: 999px; } .btn-primary:hover { background: #007A73; }
  .btn-secondary { background: rgba(0,175,160,.08); color: var(--text); } .btn-secondary:hover { background: #E0F5F3; }
  .btn-sm { padding: 4px 10px; font-size: 11px; }
  .stats { display: flex; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 18px; min-width: 140px; }
  .stat-card .value { font-size: 22px; font-weight: 700; } .stat-card .value.red { color: var(--red); } .stat-card .label { font-size: 11px; color: var(--dim); }
  .table-wrap { overflow: auto; max-height: 70vh; background: var(--card); border: 1px solid var(--border); border-radius: 12px; }
  table { width: 100%; border-collapse: collapse; }
  th { background: var(--bg); padding: 10px 12px; font-size: 11px; text-transform: uppercase; letter-spacing: .4px; color: var(--dim); text-align: left; white-space: nowrap; position: sticky; top: 0; z-index: 1; }
  td { padding: 8px 12px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  tr:hover td { background: rgba(0,175,160,.05); }
  .status { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 500; }
  .status-pending { background: rgba(196,136,10,.12); color: var(--amber); }
  .status-completed { background: rgba(0,175,160,.15); color: var(--green); }
  .status-canceled { background: rgba(239,68,68,.15); color: var(--red); }
  .status-processing { background: rgba(0,175,160,.15); color: var(--accent); }
  .status-held { background: rgba(196,136,10,.12); color: var(--amber); }
  .status-released { background: rgba(0,175,160,.15); color: var(--green); }
  .status-captured { background: rgba(0,175,160,.15); color: var(--green); }
  .status-authorized { background: rgba(0,175,160,.15); color: var(--accent); }
  .status-requires_action { background: rgba(239,68,68,.15); color: var(--red); }
  .status-refunded { background: rgba(239,68,68,.15); color: var(--red); }
  .refund-badge { display: inline-block; padding: 2px 6px; border-radius: 10px; font-size: 10px; font-weight: 600; background: rgba(239,68,68,.2); color: var(--red); margin-right: 4px; }
  .lifec-badge { display: inline-block; padding: 2px 6px; border-radius: 10px; font-size: 10px; font-weight: 600; background: rgba(245,158,11,.22); color: var(--amber); margin-left: 6px; white-space: nowrap; }
  .amount { text-align: right; font-variant-numeric: tabular-nums; }
  .loading { text-align: center; padding: 40px; color: var(--dim); }
  .empty { text-align: center; padding: 40px; color: var(--dim); font-size: 14px; }
  .pagination { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; border-top: 1px solid var(--border); }
  .pagination .info { color: var(--dim); font-size: 12px; }
  .pagination .btns { display: flex; gap: 6px; }
  .error { color: var(--red); padding: 12px; background: rgba(239,68,68,.1); border-radius: 6px; margin-bottom: 12px; }
  code { font-size: 11px; color: var(--accent); }
  .calc-badge { font-size: 9px; color: var(--accent); font-weight: 400; text-transform: none; letter-spacing: 0; }
  .db-badge { font-size: 9px; color: var(--dim); font-weight: 400; text-transform: none; letter-spacing: 0; }
  .copy-btn { cursor: pointer; font-size: 12px; opacity: 0.5; transition: opacity .15s; user-select: none; }
  .copy-btn:hover { opacity: 1; }
  .legend { display: flex; gap: 16px; margin-bottom: 8px; font-size: 11px; color: var(--dim); }
  .tabs { display: flex; gap: 0; margin-bottom: 16px; border-bottom: 2px solid var(--border); }
  .tab-btn { padding: 10px 24px; font-size: 14px; font-weight: 500; cursor: pointer; border: none; background: none; color: var(--dim); border-bottom: 2px solid transparent; margin-bottom: -2px; transition: all .15s; }
  .tab-btn:hover { color: var(--text); }
  .tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); }
  .tab-content { display: none; }
  .tab-content.active { display: block; }
  .status-SUCCESSFUL { background: rgba(0,175,160,.15); color: var(--green); }
  .status-REFUNDED, .status-PARTIALLY_REFUNDED { background: rgba(239,68,68,.15); color: var(--red); }
  .match-badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 600; }
  .match-matched { background: rgba(0,175,160,.2); color: var(--green); }
  .match-mismatch { background: rgba(196,136,10,.15); color: var(--amber); }
  .match-not-found { background: rgba(239,68,68,.2); color: var(--red); }
  .match-refunded { background: rgba(0,175,160,.2); color: var(--accent); }
  .type-badge { display:inline-block; padding:2px 7px; border-radius:9px; font-size:10px; font-weight:600; }
  .type-pay { background: rgba(34,197,94,.18); color: var(--green); }
  .type-refund { background: rgba(239,68,68,.18); color: var(--red); }
  .success { color: var(--green); padding: 12px; background: rgba(0,175,160,.1); border-radius: 6px; margin-bottom: 12px; }
  .upload-zone { border: 2px dashed var(--border); border-radius: 12px; padding: 40px; text-align: center; cursor: pointer; transition: all .15s; margin-bottom: 16px; }
  .upload-zone:hover, .upload-zone.dragover { border-color: var(--accent); background: rgba(0,175,160,.05); }
  .upload-zone .upload-icon { font-size: 32px; margin-bottom: 8px; }
  .upload-zone .upload-title { font-size: 14px; font-weight: 500; margin-bottom: 4px; }
  .upload-zone .upload-hint { font-size: 11px; color: var(--dim); }
  .upload-zone input[type=file] { display: none; }
  .preview-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 16px; }
  .preview-box h3 { font-size: 13px; font-weight: 600; margin-bottom: 8px; }
  .mappings { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
  .mapping { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; font-size: 12px; }
  .mapping .mfield { color: var(--dim); font-size: 10px; }
  .mapping .col { color: var(--text); font-weight: 500; }
  .mapping .check { color: var(--green); margin-left: 4px; }
  .mapping .warn { color: var(--amber); margin-left: 4px; }
  .preview-table-wrap { font-size: 11px; max-height: 200px; overflow: auto; }
  .preview-table-wrap table { font-size: 11px; }
  .preview-table-wrap th { font-size: 10px; padding: 6px 10px; }
  .preview-table-wrap td { padding: 4px 10px; font-size: 11px; }
</style>
</head>
<body>
<header>
  <h1>💰 Order Reconciliation</h1>
  <div class="nav"><a href="/recon/" class="btn btn-secondary btn-sm">← Portal Home</a><span class="badge">Production DB</span></div>
</header>
<div class="container">
  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('download')" id="tab-download">📋 Download Board</button>
    <button class="tab-btn" onclick="switchTab('reconcile')" id="tab-reconcile">🔄 Reconcile</button>
    <button class="tab-btn" onclick="switchTab('gateway')" id="tab-gateway">⚙️ Gateway MDR</button>
    <button class="tab-btn" onclick="switchTab('orderlevel')" id="tab-orderlevel">📦 Order Level</button>
  </div>
  <div class="tab-content active" id="download-tab">
  <div class="filters">
    <div class="filter-group"><label>Date From</label><input type="date" id="dateFrom"></div>
    <div class="filter-group"><label>Date To</label><input type="date" id="dateTo"></div>
    <div class="filter-group"><label>Date Basis</label><select id="dateBasis" title="Which lifecycle date the Date From/To applies to"><option value="created">Order created</option><option value="paid">Payment completed</option><option value="delivered">Delivered</option><option value="shipped">Shipped</option></select></div>
    <div class="filter-group"><label>BE Status</label><select id="orderStatus"><option value="">All</option><option value="pending">Pending</option><option value="completed">Completed</option><option value="canceled">Canceled</option><option value="draft">Draft</option><option value="archived">Archived</option><option value="requires_action">Requires Action</option></select></div>
    <div class="filter-group"><label>FE Status</label><select id="feStatus"><option value="">All</option><option value="to-pay">To pay</option><option value="to-ship">To ship</option><option value="to-receive">To receive</option><option value="delivered">Delivered</option><option value="completed">Completed</option><option value="cancelled">Cancelled</option><option value="return-or-refund">Return / Refund</option><option value="failed-delivery">Failed delivery</option></select></div>
    <div class="filter-group"><label>Payment Status</label><select id="paymentStatus"><option value="">All</option><option value="completed">Completed</option><option value="authorized">Authorized</option><option value="canceled">Canceled</option><option value="not_paid">Not Paid</option><option value="requires_action">Requires Action</option></select></div>
    <div class="filter-group"><label>Payment Event</label><select id="paymentEvent" title="Whether payment was ever captured (survives cancellation)"><option value="">All</option><option value="completed_ever">Completed (ever, incl. cancelled)</option><option value="never_paid">Never paid</option><option value="refunded">Refunded</option></select></div>
    <div class="filter-group"><label>Escrow Status</label><select id="escrowStatus"><option value="">All</option><option value="held">Held</option><option value="released">Released</option><option value="refunded">Refunded</option></select></div>
    <div class="filter-group"><label>Logistics Status</label><select id="logisticsStatus"><option value="">All</option><option value="pending">Pending</option><option value="packed">Packed</option><option value="shipped">Shipped</option><option value="delivered">Delivered</option><option value="canceled">Canceled</option></select></div>
    <div class="filter-group"><label>Cancel Reason</label><select id="cancelReason"><option value="">All</option><option value="unpaid_auto_cancel">Auto-cancel — Unpaid</option><option value="acl1_no_fulfillment">Auto-cancel — No fulfillment</option><option value="acl2_not_shipped">Auto-cancel — Not shipped</option><option value="buyer_requested">Buyer requested</option><option value="out_of_stock">Out of stock</option><option value="other">Other</option><option value="__none__">Unspecified</option></select></div>
    <div class="filter-group"><label>Payment Provider</label><select id="paymentProvider"><option value="">All</option><option value="GCash">GCash</option><option value="Xendit">Xendit</option><option value="Stripe">Stripe</option><option value="System">System</option></select></div>
    <div class="filter-group"><label>Payment Method</label><select id="paymentMethod"><option value="">All</option><optgroup label="GCash"><option value="GCash">GCash</option></optgroup><optgroup label="Xendit"><option value="GCash (Xendit)">GCash</option><option value="Maya">Maya</option><option value="Credit Card">Credit Card</option></optgroup><optgroup label="Stripe"><option value="Card (Stripe)">Card</option></optgroup></select></div>
    <div class="filter-group"><label>Search (Order / Merchant / Buyer)</label><input type="text" id="search" placeholder="e.g. order ID, merchant, email, name"></div>
    <button class="btn btn-primary" onclick="fetchData()">🔍 Filter</button>
    <button class="btn btn-secondary" onclick="resetFilters()">↺ Reset</button>
    <button class="btn btn-secondary btn-sm" onclick="exportCSV()">📥 Export CSV</button>
    <button class="btn btn-secondary btn-sm" onclick="exportDailyCSV()">📥 Daily Summary CSV</button>
  </div>
  <div class="stats" id="stats"></div>
  <div class="legend">
    <span><span class="calc-badge">⚡ calc</span> = computed</span>
    <span><span class="db-badge">📋 DB</span> = from database</span>
  </div>
  <div id="error" style="display:none"></div>
  <div class="table-wrap">
    <div id="loading" class="loading">Loading data...</div>
    <table id="results" style="display:none">
      <thead><tr><th>Order # <span class="db-badge">📋</span></th><th>Date <span class="db-badge">📋</span></th><th>Merchant <span class="db-badge">📋</span></th><th>Buyer <span class="db-badge">📋</span></th><th>Product <span class="db-badge">📋</span></th><th>BE Status <span class="db-badge">📋</span></th><th>FE Status <span class="db-badge">📋</span></th><th>Status Updated <span class="db-badge">📋</span></th><th>Payment <span class="db-badge">📋</span></th><th>Provider <span class="db-badge">📋</span></th><th>Method <span class="db-badge">📋</span></th><th>Xendit Ref <span class="db-badge">📋</span></th><th>Escrow <span class="db-badge">📋</span></th><th>Escrow Released <span class="db-badge">📋</span></th><th>Logistics <span class="db-badge">📋</span></th><th>Cancel Reason <span class="db-badge">📋</span></th><th class="amount">Est. Ship <span class="db-badge">📋</span></th><th class="amount">Total <span class="calc-badge">⚡</span></th><th class="amount">Actual Ship <span class="db-badge">📋</span></th><th class="amount">Payment <span class="db-badge">📋</span></th><th class="amount">Refund <span class="db-badge">📋</span></th><th class="amount">Net Payment <span class="calc-badge">⚡</span></th><th class="amount">Commission <span class="db-badge">📋</span></th><th class="amount">Service Fee <span class="db-badge">📋</span></th><th class="amount">Txn Fee <span class="db-badge">📋</span></th><th class="amount">WHT <span class="calc-badge">⚡</span></th><th class="amount">Net Escrow <span class="calc-badge">⚡</span></th><th class="amount">Gateway MDR <span class="calc-badge">⚡</span></th></tr></thead>
      <tbody id="tbody"></tbody>
    </table>
    <div class="pagination" id="pagination" style="display:none"></div>
  </div>
  </div><!-- /download-tab -->

  <!-- RECONCILE TAB -->
  <div class="tab-content" id="reconcile-tab">
    <div style="margin-bottom:14px;display:flex;gap:8px;flex-wrap:wrap;">
      <button class="btn btn-primary" id="modeAnchorBtn" onclick="switchReconMode('anchor')">📒 Ledger Anchor Recon</button>
      <button class="btn btn-secondary" id="modeCsvBtn" onclick="switchReconMode('csv')">📄 CSV-Based Recon</button>
      <button class="btn btn-secondary" id="modeGuideBtn" onclick="switchReconMode('guide')">📖 Guide</button>
    </div>
    <div id="reconChannelBar" style="margin-bottom:14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <span style="font-size:12px;color:var(--dim);font-weight:600;">Channel rail:</span>
      <label class="chip"><input type="radio" name="reconChannel" value="all" checked onchange="setReconChannel('all')">All channels</label>
      <label class="chip"><input type="radio" name="reconChannel" value="xendit" onchange="setReconChannel('xendit')">🟦 Xendit</label>
      <label class="chip"><input type="radio" name="reconChannel" value="gcash" onchange="setReconChannel('gcash')">🟩 GCash</label>
      <span id="reconChannelNote" style="font-size:11px;color:var(--dim);"></span>
    </div>
    <div id="anchorPanel" style="display:none;margin-bottom:14px;padding:14px;background:#F8FAFC;border:1px solid rgba(0,175,160,.25);border-radius:10px;">
      <style>.chip{display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border:1px solid rgba(0,175,160,.25);border-radius:14px;font-size:12px;cursor:pointer;background:#E0F5F3;color:var(--text);user-select:none}.chip:hover{border-color:var(--accent)}.chip input{accent-color:var(--accent);margin:0}</style>
      <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;">
        <div class="filter-group"><label>Date From</label><input type="date" id="anchorDateFrom"></div>
        <div class="filter-group"><label>Date To</label><input type="date" id="anchorDateTo"></div>
        <div class="filter-group"><label>Ledger Lines</label>
          <div id="anchorStatusChips" style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
            <label class="chip"><input type="checkbox" value="PAYMENT" checked>▲ Payments (charges)</label>
            <label class="chip"><input type="checkbox" value="REFUND" checked>▼ Refunds</label>
            <span onclick="setAnchorStatuses(true)" style="font-size:11px;color:var(--accent);cursor:pointer;text-decoration:underline;">All</span>
            <span onclick="setAnchorStatuses(false)" style="font-size:11px;color:var(--accent);cursor:pointer;text-decoration:underline;margin-left:4px;">None</span>
          </div></div>
        <button class="btn btn-primary" id="runAnchorBtn" onclick="runAnchorRecon()">📒 Run Anchor Recon</button>
      </div>
      <div style="margin-top:10px;font-size:12px;color:var(--dim);line-height:1.6;">
        <b>Anchor</b> = every settled ledger <b>line</b> in the date range, Xendit-style: one <b>▲ PAYMENT</b> (+) per captured charge (dated by capture) and one <b>▼ REFUND</b> (−) per refund (dated by refund). Completeness basis, not the CSV.<br>
        CSV upload above is <b>optional evidence</b>, matched <b>line-to-line</b> on Reference: ledger lines absent from the CSV are flagged ❌, amount differences ⚠️, CSV refs with no ledger line ➕. Refunds pair to their parent charge via <b>Reference ↔ Paired Ref</b>.<br>
        Never-paid / abandoned checkouts are excluded automatically (no captured payment).
      </div>
    </div>

    <div id="guidePanel" style="display:none;margin-bottom:14px;padding:14px;background:#F8FAFC;border:1px solid rgba(0,175,160,.25);border-radius:10px;font-size:13px;line-height:1.7;color:#1A1035;">
      <b>📖 How to use this recon tool</b>
      <div style="margin-top:8px;">
        <b style="color:var(--accent)">📒 Ledger Anchor mode (recommended):</b>
        <ol style="margin:6px 0 10px 18px;padding:0;">
          <li>Set <b>Date From / To</b> (Manila) and tick the <b>line types</b> to cover — the anchor = every settled ledger line in the range.</li>
          <li>(Optional) Upload the 3rd-party file (CSV) as evidence.</li>
          <li>Click <b>📒 Run Anchor Recon</b>.</li>
        </ol>
        <b>Reading the results:</b>
        <ul style="margin:6px 0 10px 18px;padding:0;">
          <li>✅ <b>Matched</b> — in our ledger and the file agrees.</li>
          <li>⚠️ <b>Amount Mismatch</b> — amounts differ (see Diff column).</li>
          <li>❌ <b>Missing from CSV</b> — in our ledger but absent from the 3rd-party file = <b>completeness gap</b>.</li>
          <li>➕ <b>Not in Ledger</b> — in the file but no match in our records.</li>
        </ul>
        <b>Completeness %</b> = matched share of the anchor. Use <b>📥 Export</b> to pull the exceptions for follow-up.<br>
        <b style="color:var(--accent)">📄 CSV-Based mode:</b> upload the file and match it against our ledger (per-row matched / mismatch / not found).<br>
        <span style="color:var(--dim);font-size:12px;">Anchor lines are Xendit-style: charges (+) and refunds (−) matched <b>one-to-one</b> on Reference; refunds pair to their parent charge via Paired Ref.</span>
        <div style="margin-top:8px;color:var(--dim);font-size:12px;">Tip: anchor on <b>our</b> data first — a 3rd-party file can be silently incomplete.</div>
      </div>
    </div>
    <div class="upload-zone" id="uploadZone" onclick="document.getElementById('csvUpload').click()">
      <div class="upload-icon">📁</div>
      <div class="upload-title">Upload Xendit / GCash Settlement CSV</div>
      <div class="upload-hint">Drag & drop or click to browse. Matches on Reference column against payment sessions.</div>
      <input type="file" id="csvUpload" accept=".csv" onchange="handleCSVUpload(event)">
    </div>

    <div class="preview-box" id="previewBox" style="display:none">
      <h3>📊 CSV Preview & Column Mapping</h3>
      <div class="mappings" id="mappings"></div>
      <div class="preview-table-wrap" id="previewTable"></div>
      <div style="margin-top:12px;display:flex;gap:8px;">
        <button class="btn btn-primary" id="runReconcileBtn" onclick="runReconcile()">🔄 Run Reconciliation</button>
        <button class="btn btn-secondary" onclick="resetReconcile()">↺ Clear</button>
      </div>
    </div>

    <div id="reconcile-status" style="display:none"></div>

    <div class="stats" id="reconcileStats" style="display:none"></div>

    <div class="filters" id="reconcileFilters" style="display:none">
      <div class="filter-group"><label>Search</label><input type="text" id="reconSearch" placeholder="Reference, Order #, Merchant" oninput="filterReconcileResults()"></div>
      <div class="filter-group"><label>Match Type</label><select id="reconMatchType" onchange="filterReconcileResults()"><option value="">All</option><option value="matched">✅ Matched</option><option value="refunded">↩ Refunded</option><option value="mismatch">⚠ Amount Mismatch</option><option value="not-found">❌ Not in System</option></select></div>
      <div class="filter-group" id="reconOrderLinesWrap"><label>Order lines</label><label style="display:flex;align-items:center;gap:6px;font-weight:400;color:var(--text)"><input type="checkbox" id="reconShowOrderLines" checked onchange="showOrderLines=this.checked;filterReconcileResults()" style="width:auto"> show split allocations</label></div>
      <span id="reconFilterCount" style="color:var(--dim);font-size:12px;align-self:flex-end;padding-bottom:8px;"></span>
      <button class="btn btn-secondary btn-sm" onclick="document.getElementById('reconSearch').value='';document.getElementById('reconMatchType').value='';filterReconcileResults();">↺ Clear</button>
    </div>

    <div class="table-wrap" id="reconcileTableWrap" style="display:none">
      <table id="reconcileResults">
        <thead id="reconcileHead"><tr>
          <th>Match</th><th>CSV Reference</th><th class="amount">CSV Amount</th><th class="amount">DB Amount</th><th class="amount">Diff</th>
          <th>CSV Status</th><th>DB Status / Refund</th><th>CSV Channel</th><th>Order #</th><th>Merchant</th>
        </tr></thead>
        <tbody id="reconcileTbody"></tbody>
      </table>
    </div>
    <div id="reconcileExport" style="display:none;margin-top:12px;">
      <button class="btn btn-secondary btn-sm" onclick="exportReconcileCSV()">📥 Export Reconciliation Report</button>
    </div>
  </div><!-- /reconcile-tab -->

  <div class="tab-content" id="orderlevel-tab">
    <div class="filters">
      <div class="filter-group"><label>Date From</label><input type="date" id="olDateFrom"></div>
      <div class="filter-group"><label>Date To</label><input type="date" id="olDateTo"></div>
      <div class="filter-group"><label>Overall Status</label><select id="olStatus">
        <option value="">All</option><option>Matched</option><option>Cancelled (Reversed)</option>
        <option>Cancelled (No Reversal)</option><option>Full Refund</option>
        <option>Full Refund (Pending Reversal)</option><option>Partial Refund</option>
        <option>Partial Refund (Pending Reversal)</option><option>Reversal Failed</option><option>Unmatched</option>
      </select></div>
      <div class="filter-group"><label>Provider</label><select id="olProvider"><option value="">All</option><option>GCash</option><option>Xendit</option><option>Stripe</option></select></div>
      <div class="filter-group"><label>Settlement statement</label><div style="display:flex;gap:6px;align-items:center">
        <button class="btn btn-secondary btn-sm" onclick="document.getElementById('olGcashFile').click()">Upload GCash</button>
        <button class="btn btn-secondary btn-sm" onclick="document.getElementById('olXenditFile').click()">Upload Xendit</button>
      </div>
      <input type="file" id="olGcashFile" accept=".csv" style="display:none" onchange="uploadStatement('gcash',this.files[0])">
      <input type="file" id="olXenditFile" accept=".csv" style="display:none" onchange="uploadStatement('xendit',this.files[0])">
      </div>
      <div class="filter-group"><label>Statement status</label><select id="olStmtStatus" onchange="loadOrderLevel(1)">
        <option value="">All</option><option>Matched</option><option>Cancelled (Reversed)</option>
        <option>Cancelled (No Reversal)</option><option>Full Refund</option>
        <option>Full Refund (Pending Reversal)</option><option>Partial Refund</option>
        <option>Partial Refund (Pending Reversal)</option><option>Reversal Failed</option>
        <option>Unmatched (no statement)</option>
      </select></div>
      <div class="filter-group"><label>Search</label><input type="text" id="olSearch" placeholder="Order ID / display id" onkeydown="if(event.key==='Enter')loadOrderLevel(1)"></div>
      <button class="btn btn-primary" onclick="loadOrderLevel(1)">Load</button>
      <button class="btn btn-secondary" onclick="exportOrderLevelCSV()">📥 Export CSV</button>
    </div>
    <div class="sub" id="olStmtBadge" style="margin:-4px 0 10px">Statement snapshot — not loaded</div>
    <div class="stats" id="olStats"></div>
    <div class="table-wrap" style="max-height:66vh">
      <table><thead id="olHead"></thead>
        <tbody id="olBody"><tr><td class="loading" colspan="30">Open the tab to load paid orders.</td></tr></tbody>
      </table>
    </div>
    <div class="pagination">
      <div class="info" id="olInfo"></div>
      <div class="btns">
        <button class="btn btn-secondary btn-sm" id="olPrev" onclick="loadOrderLevel(olPage-1)">← Prev</button>
        <button class="btn btn-secondary btn-sm" id="olNext" onclick="loadOrderLevel(olPage+1)">Next →</button>
      </div>
    </div>
    <p style="color:var(--dim);font-size:11px;margin-top:8px">Paid orders only (captured payment). Upload the GCash/Xendit settlement report above to classify from statement lines as of the stamped time; without a snapshot the tab falls back to DB reference status. Statement Status is the statement-backed result; DB Status is the reference-only view.</p>
  </div>
  <div class="tab-content" id="gateway-tab">
    <p style="color:var(--dim);font-size:13px;margin:0 0 10px">Gateway MDR — platform-cost gateway fees (Xendit / GCash) charged to Fincom, separate from seller fees. Edit any cell below, then click <b>Save changes</b>. Feeds the <b>Gateway MDR</b> column in the Download Board.</p>
    <iframe id="gatewayFrame" title="Gateway MDR Config" loading="lazy" style="width:100%;border:1px solid var(--border);border-radius:12px;background:#0f1115;min-height:680px;height:80vh;display:block"></iframe>
  </div><!-- /gateway-tab -->

</div>
<script>
var currentPage=1,PAGE_SIZE=50;
function f(n){return n||'0.00';}
function getFilters(){return{date_from:document.getElementById('dateFrom').value,date_to:document.getElementById('dateTo').value,order_status:document.getElementById('orderStatus').value,payment_status:document.getElementById('paymentStatus').value,escrow_status:document.getElementById('escrowStatus').value,logistics_status:document.getElementById('logisticsStatus').value,fe_status:document.getElementById('feStatus').value,cancel_reason:document.getElementById('cancelReason').value,payment_provider:document.getElementById('paymentProvider').value,payment_method:document.getElementById('paymentMethod').value,search:document.getElementById('search').value,date_basis:document.getElementById('dateBasis').value,payment_event:document.getElementById('paymentEvent').value,page:currentPage,page_size:PAGE_SIZE};}
function fetchData(){currentPage=1;loadData();}
function loadData(){
  document.getElementById('loading').style.display='block';
  document.getElementById('results').style.display='none';
  document.getElementById('error').style.display='none';
  var p=new URLSearchParams(getFilters());
  fetch('/recon/api/orders?'+p).then(function(r){return r.json();}).then(function(d){
    if(d.error){document.getElementById('error').innerHTML='<div class="error">'+d.error+'</div>';document.getElementById('error').style.display='block';document.getElementById('loading').style.display='none';return;}
    renderStats(d.stats);renderTable(d.rows);renderPagination(d.total,d.page,d.page_size);
    document.getElementById('loading').style.display='none';document.getElementById('results').style.display='table';document.getElementById('pagination').style.display='flex';
  }).catch(function(e){document.getElementById('error').innerHTML='<div class="error">Error: '+e.message+'</div>';document.getElementById('error').style.display='block';document.getElementById('loading').style.display='none';});
}
function renderStats(s){if(!s)return;document.getElementById('stats').innerHTML='<div class="stat-card"><div class="value">'+(s.total_orders||0)+'</div><div class="label">Orders</div></div><div class="stat-card"><div class="value green">₱'+fmtNum(s.total_revenue||0)+'</div><div class="label">GMV</div></div><div class="stat-card"><div class="value amber">₱'+fmtNum(s.total_escrow||0)+'</div><div class="label">Escrow</div></div><div class="stat-card"><div class="value red">₱'+fmtNum(s.total_refunds||0)+'</div><div class="label">Refunds</div></div><div class="stat-card"><div class="value">₱'+fmtNum(s.total_commission||0)+'</div><div class="label">Commission</div></div><div class="stat-card"><div class="value">₱'+fmtNum(s.total_service_fee||0)+'</div><div class="label">Service Fee</div></div><div class="stat-card"><div class="value">₱'+fmtNum(s.total_transaction_fee||0)+'</div><div class="label">Txn Fee</div></div><div class="stat-card"><div class="value">₱'+fmtNum(s.total_withholding_tax||0)+'</div><div class="label">WHT</div></div><div class="stat-card"><div class="value green">₱'+fmtNum(s.net_escrow||0)+'</div><div class="label">Net Escrow</div></div>'+'<div class="stat-card"><div class="value amber">₱'+fmtNum(s.total_gateway_mdr||0)+'</div><div class="label">Gateway MDR</div></div>';}
function renderTable(rows){
  var tb=document.getElementById('tbody');
  if(!rows||rows.length===0){tb.innerHTML='<tr><td colspan="28" class="empty">No orders found</td></tr>';return;}
  tb.innerHTML=rows.map(function(r){var buyer=r.buyer_name&&r.buyer_name.trim()?r.buyer_name+' ('+esc(r.buyer_username||'—')+')':esc(r.buyer_username||'—');var refundBadge=r.refund_amount>0?'<span class="refund-badge">Refunded</span>':'';return'<tr><td><code>'+esc(r.order_id)+'</code> <span class="copy-btn" data-copy="'+esc(r.order_id)+'" onclick="copyToClipboard(this)" title="Copy">📋</span></td><td>'+esc(r.order_date)+'</td><td>'+esc(r.merchant)+'</td><td style="max-width:200px;overflow:hidden;text-overflow:ellipsis" title="'+buyer.replace(/"/g,'&quot;')+'">'+buyer+'</td><td>'+esc(r.product)+'</td><td><span class="status status-'+esc(r.order_status)+'">'+esc(r.order_status)+'</span></td><td><span class="status status-'+esc(r.fe_status)+'">'+esc(r.fe_status||'—')+'</span></td><td><span class="ref">'+esc(r.status_updated_at||'—')+'</span></td><td><span class="status status-'+(r.payment_status||'na')+'">'+esc(r.payment_status||'N/A')+'</span>'+(Number(r.captured_amount||0)>0&&r.order_status==='canceled'?'<span class="lifec-badge" title="Payment was captured before cancellation">💰 Paid→Cancelled</span>':(Number(r.captured_amount||0)>0&&r.payment_status!=='completed'?'<span class="lifec-badge" title="Payment was captured">💰 Paid</span>':''))+'</td><td>'+esc(r.payment_provider||'—')+'</td><td>'+esc(r.payment_method||'—')+'</td><td><code>'+esc(r.xendit_reference||'—')+'</code></td><td><span class="status status-'+(r.escrow_status||'')+'">'+esc(r.escrow_status||'—')+'</span><br><span class="ref">₱'+fmtNum(r.escrow_amount)+'</span></td><td><span class="ref">'+esc(r.escrow_released_at||'—')+'</span></td><td><span class="status status-'+(r.logistics_status||'pending')+'">'+esc(r.logistics_status||'pending')+'</span></td><td><span class="ref">'+cancelLabel(r.cancellation_reason)+'</span></td><td class="amount">₱'+fmtNum(r.estimated_shipping_fee)+'</td><td class="amount"><b>₱'+fmtNum(r.total_price)+'</b></td><td class="amount">₱'+fmtNum(r.actual_shipping_fee)+'</td><td class="amount">₱'+fmtNum(r.payment_amount)+'</td><td class="amount">'+refundBadge+'₱'+fmtNum(r.refund_amount)+'</td><td class="amount"><b>₱'+fmtNum(r.net_payment)+'</b></td><td class="amount">₱'+fmtNum(r.commission_fee)+'</td><td class="amount">₱'+fmtNum(r.service_fee)+'</td><td class="amount">₱'+fmtNum(r.transaction_fee)+'</td><td class="amount">₱'+fmtNum(r.withholding_tax)+'</td><td class="amount"><b>₱'+fmtNum(r.net_escrow)+'</b></td><td class="amount">₱'+fmtNum(r.gateway_mdr)+'</td></tr>';}).join('');}
function renderPagination(t,p,ps){var tp=Math.ceil(t/ps);document.getElementById('pagination').innerHTML='<div class="info">Showing '+((p-1)*ps+1)+'–'+Math.min(p*ps,t)+' of '+t+' orders</div><div class="btns"><button class="btn btn-secondary btn-sm" onclick="goPage(1)" '+(p<=1?'disabled':'')+'>««</button><button class="btn btn-secondary btn-sm" onclick="goPage('+(p-1)+')" '+(p<=1?'disabled':'')+'>« Prev</button><span style="padding:4px 12px;color:var(--dim)">Page '+p+' / '+tp+'</span><button class="btn btn-secondary btn-sm" onclick="goPage('+(p+1)+')" '+(p>=tp?'disabled':'')+'>Next »</button><button class="btn btn-secondary btn-sm" onclick="goPage('+tp+')" '+(p>=tp?'disabled':'')+'>»»</button></div>';}
function goPage(p){currentPage=p;loadData();}
function resetFilters(){document.getElementById('dateFrom').value='';document.getElementById('dateTo').value='';document.getElementById('orderStatus').value='';document.getElementById('paymentStatus').value='';document.getElementById('escrowStatus').value='';document.getElementById('logisticsStatus').value='';document.getElementById('feStatus').value='';document.getElementById('cancelReason').value='';document.getElementById('paymentProvider').value='';document.getElementById('paymentMethod').value='';document.getElementById('search').value='';document.getElementById('dateBasis').value='created';document.getElementById('paymentEvent').value='';currentPage=1;loadData();}
function exportCSV(){var p=new URLSearchParams(getFilters());p.delete('page');p.delete('page_size');p.set('export','csv');window.open('/recon/api/orders?'+p,'_blank');}
function exportDailyCSV(){var p=new URLSearchParams(getFilters());p.delete('page');p.delete('page_size');p.set('export','daily');window.open('/recon/api/orders?'+p,'_blank');}
function fmtNum(n){if(n===null||n===undefined)return'0.00';return Number(n).toLocaleString('en-PH',{minimumFractionDigits:2,maximumFractionDigits:2});}
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function cancelLabel(v){var m={unpaid_auto_cancel:'Auto-cancel — Unpaid',acl1_no_fulfillment:'Auto-cancel — No fulfillment',acl2_not_shipped:'Auto-cancel — Not shipped',buyer_requested:'Buyer requested',out_of_stock:'Out of stock',other:'Other'};return v?(m[v]||v):'—';}
function copyToClipboard(el){var text=el.getAttribute('data-copy');navigator.clipboard.writeText(text).then(function(){el.textContent='✅';setTimeout(function(){el.textContent='📋';},1500);}).catch(function(){prompt('Copy:',text);});}
function getTodayDate(){var today=new Date();var y=today.getFullYear();var m=String(today.getMonth()+1).padStart(2,'0');var d=String(today.getDate()).padStart(2,'0');return y+'-'+m+'-'+d;}
setTimeout(function(){switchReconMode('anchor');setReconChannel(reconChannel);var today=getTodayDate();document.getElementById('dateFrom').value=today;document.getElementById('dateTo').value=today;loadData();},100);

// ─── Tab Switching ────────────────────────────────────────
function gatewayUrl(){
  var p=location.pathname;
  if(p.indexOf('/recon-staging')===0) return '/recon-staging/gateway-fees/';
  return '/recon/gateway-fees/';
}
function switchTab(tab){
  document.querySelectorAll('.tab-btn').forEach(function(b){b.classList.remove('active');});
  document.querySelectorAll('.tab-content').forEach(function(c){c.classList.remove('active');});
  document.getElementById('tab-'+tab).classList.add('active');
  document.getElementById(tab+'-tab').classList.add('active');
  if(tab==='gateway'){
    var f=document.getElementById('gatewayFrame');
    if(f && !f.getAttribute('src')) f.setAttribute('src',gatewayUrl());
  }
  if(tab==='orderlevel' && !olLoaded){ loadOrderLevel(1); }
}

// ─── Reconcile ────────────────────────────────────────────
var csvData=[],csvHeaders=[],colMap={},reconcileResults=[],reconMode='anchor',anchorStats=null,reconChannel='all',showOrderLines=true;

function setReconChannel(v){
  reconChannel=v||'all';
  var rs=document.querySelectorAll('input[name="reconChannel"]');
  for(var i=0;i<rs.length;i++){rs[i].checked=(rs[i].value===reconChannel);}
  var n=document.getElementById('reconChannelNote');
  if(n){n.textContent=reconChannel==='all'?'matches every channel':'scoped to '+reconChannel.toUpperCase()+' sessions only';}
}

function handleCSVUpload(e){
  var file=e.target.files[0];if(!file)return;
  if(reconChannel==='all'){
    if(/gcash/i.test(file.name)){setReconChannel('gcash');}
    else if(/xendit|website|web\b/i.test(file.name)){setReconChannel('xendit');}
  }
  var reader=new FileReader();
  reader.onload=function(ev){parseCSV(ev.target.result);};
  reader.readAsText(file);
}

var uzone=document.getElementById('uploadZone');
uzone.addEventListener('dragover',function(e){e.preventDefault();uzone.classList.add('dragover');});
uzone.addEventListener('dragleave',function(e){e.preventDefault();uzone.classList.remove('dragover');});
uzone.addEventListener('drop',function(e){e.preventDefault();uzone.classList.remove('dragover');var f=e.dataTransfer.files[0];if(f){var r=new FileReader();r.onload=function(ev){parseCSV(ev.target.result);};r.readAsText(f);}});

function parseCSVLine(l){var r=[],c='',q=false;for(var i=0;i<l.length;i++){var ch=l[i];if(q){if(ch==='"'){if(i+1<l.length&&l[i+1]==='"'){c+='"';i++;}else{q=false;}}else{c+=ch;}}else if(ch==='"'){q=true;}else if(ch===','){r.push(c);c='';}else{c+=ch;}}r.push(c);return r;}

function findCol(rx){for(var i=0;i<csvHeaders.length;i++){if(rx.test(csvHeaders[i]))return csvHeaders[i];}return null;}

function parseNum(v){if(v==null)return null;var t=String(v).replace(/[₱,\s%]/g,'').trim();if(t===''||t==='-'||t==='--')return null;var n=parseFloat(t);return isNaN(n)?null:n;}

function detectCSVHeader(lines){
  var best=0,bestScore=-1,lim=Math.min(lines.length,40);
  for(var i=0;i<lim;i++){
    var cells=parseCSVLine(lines[i]);
    if(!cells.length)continue;
    var j=cells.join('|').toLowerCase(),score=0;
    if(/trans[\s_]*id|reference|checkout|gcash[\s_]*id/.test(j))score+=2;
    if(/amount/.test(j))score+=2;
    if(/mdr/.test(j))score+=1;
    if(/date/.test(j))score+=1;
    var filled=cells.filter(function(c){return String(c).trim()!=='';}).length;
    if(filled<3)score-=6;
    if(score>bestScore){bestScore=score;best=i;}
  }
  return bestScore>=4?best:0;
}

function parseCSV(text){
  var lines=text.replace(/\r/g,'').split('\n');
  var hi=detectCSVHeader(lines);
  csvHeaders=parseCSVLine(lines[hi]||'').map(function(h){return String(h).trim();});
  csvData=[];
  for(var i=hi+1;i<lines.length;i++){
    if(!lines[i].trim())continue;
    var vals=parseCSVLine(lines[i]);
    var filled=vals.filter(function(v){return String(v).trim()!=='';}).length;
    if(filled<2)continue;
    if(/^(total|grand total)/i.test(String(vals[0]||'').trim()))continue;
    while(vals.length<csvHeaders.length)vals.push('');
    var row={};csvHeaders.forEach(function(h,j){row[h]=vals[j]===undefined?'':vals[j];});csvData.push(row);
  }
  if(!csvData.length){alert('No data rows found in the CSV');return;}
  colMap={};
  colMap.ref=findCol(/trans(?:action)?[\s_]*id|^reference$|^ref$|gcash[\s_]*id|txn[\s_]*id|checkout[\s_]*id/i);
  colMap.amount=findCol(/^amount$|trans(?:action)?[\s_]*amount|^gross[\s_]*amount$|amount/i);
  colMap.type=findCol(/^type$|transaction.*type|^kind$|^txn.*type$/i);
  colMap.status=findCol(/^status$/i);colMap.channel=findCol(/payment.*channel/i);
  colMap.method=findCol(/payment.*method/i);colMap.fee=findCol(/total.*fee/i);
  colMap.mdrPct=findCol(/mdr\s*%|mdr.*rate|fee\s*%/i);
  colMap.mdr=findCol(/mdr.*(collected|amount|fee)/i);
  colMap.tax=findCol(/tax/i);
  colMap.net=findCol(/net\s*settle|^net\s*amount$|net\s*amount/i);
  colMap.transAmount=findCol(/trans(?:action)?\s*amount|gross\s*amount/i);

  var mapHtml='';
  var flds=[{k:'ref',l:'Reference'},{k:'amount',l:'Amount'},{k:'type',l:'Type'},{k:'status',l:'Status'},
            {k:'channel',l:'Channel',opt:1},{k:'mdr',l:'MDR Collected',opt:1},{k:'mdrPct',l:'MDR %',opt:1},
            {k:'tax',l:'Tax Withheld',opt:1},{k:'net',l:'Net Settlement',opt:1}];
  flds.forEach(function(f){
    var v=colMap[f.k];
    var miss=f.opt?'<span style="color:var(--dim)">— optional</span>':'<span class="warn">⚠ not found</span>';
    mapHtml+='<div class="mapping"><div class="mfield">'+f.l+'</div><div class="col">'+(v||miss)+'</div>'+(v?'<span class="check">✅</span>':'')+'</div>';
  });
  document.getElementById('mappings').innerHTML=mapHtml;

  var previewRows=csvData.slice(0,5);
  var thHtml='<tr>'+csvHeaders.map(function(h){return'<th>'+esc(h)+'</th>';}).join('')+'</tr>';
  var trHtml=previewRows.map(function(r){return'<tr>'+csvHeaders.map(function(h){return'<td>'+esc(String(r[h]||''))+'</td>';}).join('')+'</tr>';}).join('');
  document.getElementById('previewTable').innerHTML='<table>'+thHtml+trHtml+'</table>';
  document.getElementById('previewBox').style.display='block';
  document.getElementById('uploadZone').style.display='none';
}

function resetReconcile(){
  csvData=[];csvHeaders=[];colMap={};reconcileResults=[];
  document.getElementById('previewBox').style.display='none';
  document.getElementById('uploadZone').style.display='block';
  document.getElementById('reconcileStats').style.display='none';
  document.getElementById('reconcileFilters').style.display='none';
  document.getElementById('reconcileTableWrap').style.display='none';
  document.getElementById('reconcileExport').style.display='none';
  document.getElementById('reconcile-status').style.display='none';
  document.getElementById('csvUpload').value='';
}

function runReconcile(){
  if(reconMode==='anchor'){runAnchorRecon();return;}
  var refCol=colMap.ref;
  if(!refCol){alert('No Reference column found in CSV');return;}
  var btn=document.getElementById('runReconcileBtn');
  btn.disabled=true;btn.textContent='⏳ Matching...';
  document.getElementById('reconcile-status').style.display='none';

  var refs=csvData.map(function(r){return r[refCol];}).filter(function(r){return r&&r.trim()!=='';});
  var uniqueRefs=[];var seen={};
  refs.forEach(function(r){if(!seen[r]){seen[r]=true;uniqueRefs.push(r);}});

  fetch('/recon/order/api/reconcile',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({references:uniqueRefs,channel:reconChannel})})
  .then(function(r){return r.json();})
  .then(function(d){
    if(d.error){showReconcileError(d.error);btn.disabled=false;btn.textContent='🔄 Run Reconciliation';return;}
    buildReconcileResults(d.db_map,uniqueRefs);
    btn.disabled=false;btn.textContent='🔄 Run Reconciliation';
  })
  .catch(function(e){showReconcileError(e.message);btn.disabled=false;btn.textContent='🔄 Run Reconciliation';});
}

function showReconcileError(msg){document.getElementById('reconcile-status').innerHTML='<div class="error">'+esc(msg)+'</div>';document.getElementById('reconcile-status').style.display='block';}

function switchReconMode(mode){
  reconMode=mode;
  document.getElementById('modeAnchorBtn').className='btn '+(mode==='anchor'?'btn-primary':'btn-secondary');
  document.getElementById('modeCsvBtn').className='btn '+(mode==='csv'?'btn-primary':'btn-secondary');
  document.getElementById('modeGuideBtn').className='btn '+(mode==='guide'?'btn-primary':'btn-secondary');
  if(mode==='anchor'){
    var t=getTodayDate();
    if(!document.getElementById('anchorDateFrom').value){document.getElementById('anchorDateFrom').value=t;document.getElementById('anchorDateTo').value=t;}
  }
  resetReconcile();
  var isAnchor=mode==='anchor', isGuide=mode==='guide';
  document.getElementById('anchorPanel').style.display=isAnchor?'block':'none';
  document.getElementById('guidePanel').style.display=isGuide?'block':'none';
  document.getElementById('uploadZone').style.display=(isAnchor||mode==='csv')?'block':'none';
  if(!isGuide){document.getElementById('runReconcileBtn').textContent=isAnchor?'📒 Run Anchor Recon':'🔄 Run Reconciliation';}
}
function getAnchorStatuses(def){
  var boxes=document.querySelectorAll('#anchorStatusChips input:checked');
  var vals=[];for(var i=0;i<boxes.length;i++){vals.push(boxes[i].value);}
  return vals.length?vals:def;
}
function setAnchorStatuses(on){
  var boxes=document.querySelectorAll('#anchorStatusChips input');
  for(var i=0;i<boxes.length;i++){boxes[i].checked=on;}
}
function runAnchorRecon(){
  var df=document.getElementById('anchorDateFrom').value,dt=document.getElementById('anchorDateTo').value;
  if(!df||!dt){alert('Set Date From and Date To for the anchor');return;}
  var btn=document.getElementById('runAnchorBtn');
  btn.disabled=true;btn.textContent='⏳ Anchoring...';
  document.getElementById('reconcile-status').style.display='none';
  var payload={dateFrom:df,dateTo:dt,channel:reconChannel,lineTypes:getAnchorStatuses(['PAYMENT','REFUND']),rows:[]};
  if(csvData.length&&colMap.ref){
    var amtCol=colMap.amount,typCol=colMap.type;
    payload.rows=csvData.map(function(r){
      return {reference:String(r[colMap.ref]||'').trim(),
        amount:amtCol?parseNum(r[amtCol]):null,
        type:typCol?String(r[typCol]||''):'',
        trans_amount:colMap.transAmount?parseNum(r[colMap.transAmount]):(amtCol?parseNum(r[amtCol]):null),
        mdr:colMap.mdr?parseNum(r[colMap.mdr]):null,
        mdr_pct:colMap.mdrPct?parseNum(r[colMap.mdrPct]):null,
        tax:colMap.tax?parseNum(r[colMap.tax]):null,
        net:colMap.net?parseNum(r[colMap.net]):null};
    }).filter(function(r){return r.reference!=='';});
  }
  fetch('/recon/order/api/reconcile-anchor',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})
  .then(function(r){return r.json();})
  .then(function(d){
    btn.disabled=false;btn.textContent='📒 Run Anchor Recon';
    if(d.error){showReconcileError(d.error);return;}
    anchorStats=d.stats||null;
    reconcileResults=(d.rows||[]).map(function(x){return {matchType:x.verdict,lineType:x.line_type||'',lineId:x.line_id||'',ref:x.ref||'',altRef:x.alt_ref||'',pairRef:x.pair_ref||'',sessionId:x.session_id||'',csvAmt:x.csv_amount==null?null:x.csv_amount,amt:x.signed_amount,diff:x.diff==null?null:x.diff,date:x.line_date||'',provider:x.provider||'',orderId:x.order_id||'',dbStatus:x.payment_status||'',orderStatus:x.order_status||'',escrowStatus:x.escrow_status||'',refundId:x.refund_id||'',refundReason:x.refund_reason||'',refundStatus:x.refund_status||'',viaParent:!!x.matched_via_parent,merchant:x.merchant||'',orders:x.orders||1,children:x.children||[],orderTotalSum:x.order_total_sum==null?null:x.order_total_sum,tieoutDiff:x.tieout_diff==null?null:x.tieout_diff,tieoutOk:x.tieout_ok!==false,orderLines:x.children?x.children.length:0,mdr:x.mdr==null?null:x.mdr,mdrPctDecl:x.mdr_pct_declared==null?null:x.mdr_pct_declared,mdrPctEff:x.mdr_pct_effective==null?null:x.mdr_pct_effective,mdrBase:x.mdr_base==null?null:x.mdr_base,mdrVar:x.mdr_var_bps==null?null:x.mdr_var_bps,mdrFlag:!!x.mdr_flag,tax:x.tax_withheld==null?null:x.tax_withheld,net:x.net_settlement==null?null:x.net_settlement,contractPct:x.contract_pct==null?2.5:x.contract_pct,tolBps:(d.stats&&d.stats.mdr_tolerance_bps)||5,csvTransAmount:x.csv_trans_amount==null?null:x.csv_trans_amount};})
      .concat((d.extras||[]).map(function(x){return {matchType:'not_in_ledger',lineType:'EXTRA',lineId:'',ref:x.reference||'',pairRef:'',sessionId:'',csvAmt:x.csv_amount||0,amt:null,diff:null,date:'',provider:'',orderId:'',dbStatus:'',orderStatus:'',escrowStatus:'',refundId:'',refundReason:'',refundStatus:'',viaParent:false,merchant:''};}));
    document.getElementById('reconcileFilters').style.display='flex';
    filterReconcileResults();
  })
  .catch(function(e){btn.disabled=false;btn.textContent='📒 Run Anchor Recon';showReconcileError(e.message);});
}

function buildReconcileResults(dbMap,csvRefs){
  var results=[];
  var refCol=colMap.ref,amtCol=colMap.amount,statusCol=colMap.status,channelCol=colMap.channel;

  csvData.forEach(function(row){
    var ref=row[refCol];
    if(!ref||!ref.trim())return;
    var db=dbMap[ref];
    var csvAmt=parseFloat(row[amtCol])||0;
    var dbGrossAmt=db?parseFloat(db.payment_amount)||0:0;
    var dbRefund=db?parseFloat(db.refund_amount)||0:0;
    var dbEscrowRefund=db?parseFloat(db.escrow_refunded)||0:0;
    var dbTotalRefund=Math.max(dbRefund,dbEscrowRefund);
    var dbNetAmt=dbGrossAmt-dbTotalRefund;
    var diff=csvAmt-dbNetAmt;
    var matchType;
    if(!db){matchType='not-found';}
    else if(dbEscrowRefund>0&&dbNetAmt<0.01){matchType='refunded';}
    else if(Math.abs(diff)<0.01){matchType='matched';}
    else{matchType='mismatch';}

    results.push({
      ref:ref,csvAmt:csvAmt,dbGrossAmt:dbGrossAmt,dbTotalRefund:dbTotalRefund,
      dbNetAmt:dbNetAmt,diff:diff,
      matchType:matchType,
      csvStatus:statusCol?row[statusCol]:'',
      dbStatus:db?db.payment_status:'',
      escrowStatus:db?db.escrow_status||'':'',
      csvChannel:channelCol?row[channelCol]:'',
      dbProvider:db?db.provider_id:'',
      orderId:db?db.order_id:'',
      merchant:db?db.merchant:'',
      xenditRef:db?db.xendit_reference||'':'',
      dbRefund:dbRefund
    });
  });

  reconcileResults=results;
  document.getElementById('reconcileFilters').style.display='flex';
  filterReconcileResults();
}

function renderReconcileStats(r){
  if(reconMode==='anchor'&&anchorStats){
    var s=anchorStats;
    var csvTxt=s.csv_evidence?'':' <span style="font-size:11px;color:var(--dim)">(no CSV uploaded)</span>';
    var pctColor=s.completeness_pct>=100?'green':(s.completeness_pct>=90?'amber':'red');
    document.getElementById('reconcileStats').innerHTML=
      '<div class="stat-card"><div class="value">'+s.anchor_lines+'</div><div class="label">Payments · '+(s.anchor_order_lines||s.anchor_lines)+' order lines'+((s.channel&&s.channel!=='all')?' · '+s.channel.toUpperCase():'')+'</div></div>'+
      '<div class="stat-card"><div class="value green">+₱'+fmtNum(s.payment_amount)+'</div><div class="label">▲ Charges ('+s.payment_lines+')</div></div>'+
      '<div class="stat-card"><div class="value red">−₱'+fmtNum(s.refund_amount)+'</div><div class="label">▼ Refunds ('+s.refund_lines+')</div></div>'+
      '<div class="stat-card"><div class="value">₱'+fmtNum(s.net_amount)+'</div><div class="label">Net</div></div>'+
      '<div class="stat-card"><div class="value green">'+s.matched+'</div><div class="label">✅ Matched Payments</div></div>'+
      '<div class="stat-card"><div class="value amber">'+s.mismatch+'</div><div class="label">⚠ Amount Mismatch (₱'+fmtNum(s.mismatch_amount)+')</div></div>'+
      '<div class="stat-card"><div class="value red">'+s.missing+'</div><div class="label">❌ Missing from CSV (₱'+fmtNum(s.missing_amount)+')</div></div>'+
      '<div class="stat-card"><div class="value blue">'+s.extras+'</div><div class="label">➕ Not in Ledger (₱'+fmtNum(s.extras_amount)+')</div></div>'+
      '<div class="stat-card"><div class="value '+pctColor+'">'+s.completeness_pct+'%</div><div class="label">Completeness'+csvTxt+'</div></div>'+
      '<div class="stat-card"><div class="value '+((s.tieout_breaks||0)===0?'green':'amber')+'">'+((s.tieout_breaks||0)===0?'✅ 0':('⚠ '+s.tieout_breaks))+'</div><div class="label">Tie-out breaks (orders vs payment)</div></div>'+
      '<div class="stat-card"><div class="value '+((s.mdr_flagged||0)===0?'green':'red')+'">'+(s.mdr_flagged||0)+'</div><div class="label">MDR outside ±'+(s.mdr_tolerance_bps||5)+' bps of '+(s.mdr_contract_pct||2.5)+'%</div></div>';
    return;
  }
  var matched=r.filter(function(x){return x.matchType==='matched';}).length;
  var refunded=r.filter(function(x){return x.matchType==='refunded';}).length;
  var mismatch=r.filter(function(x){return x.matchType==='mismatch';}).length;
  var notFound=r.filter(function(x){return x.matchType==='not-found';}).length;
  var tAmt=r.reduce(function(s,x){return s+x.csvAmt;},0);
  var tDiff=r.reduce(function(s,x){return s+Math.abs(x.diff);},0);
  document.getElementById('reconcileStats').innerHTML=
    '<div class="stat-card"><div class="value">'+r.length+'</div><div class="label">CSV Rows</div></div>'+
    '<div class="stat-card"><div class="value green">'+matched+'</div><div class="label">✅ Matched</div></div>'+
    '<div class="stat-card"><div class="value blue">'+refunded+'</div><div class="label">↩ Refunded</div></div>'+
    '<div class="stat-card"><div class="value amber">'+mismatch+'</div><div class="label">⚠ Amount Mismatch</div></div>'+
    '<div class="stat-card"><div class="value red">'+notFound+'</div><div class="label">❌ Not in System</div></div>'+
    '<div class="stat-card"><div class="value blue">₱'+fmtNum(tAmt)+'</div><div class="label">Total CSV Amount</div></div>'+
    '<div class="stat-card"><div class="value red">₱'+fmtNum(tDiff)+'</div><div class="label">Total Variance</div></div>';
}

function renderAnchorRows(results){
  var head=document.getElementById('reconcileHead');
  var tb=document.getElementById('reconcileTbody');
  head.innerHTML='<tr><th>Match</th><th>Type</th><th>Reference</th><th>Order #</th><th>Line Date</th>'+
    '<th class="amount">Amount</th><th class="amount">CSV Amt</th><th class="amount">Diff</th>'+
    '<th class="amount">MDR</th><th class="amount">MDR %</th><th class="amount">MDR Base</th>'+
    '<th class="amount">Var (bps)</th><th class="amount">Net Settled</th><th>Status</th></tr>';
  if(results.length===0){tb.innerHTML='<tr><td colspan="14" class="empty">No results</td></tr>';return;}
  tb.innerHTML=results.map(function(r){
    var badge=r.matchType==='matched'?'<span class="match-badge match-matched">✅ Matched</span>'
      :r.matchType==='amount_mismatch'?'<span class="match-badge match-mismatch">⚠ Mismatch</span>'
      :r.matchType==='missing'?'<span class="match-badge match-not-found">❌ Missing from CSV</span>'
      :'<span class="match-badge match-escrow">➕ Not in Ledger</span>';
    var typeCell=r.lineType==='PAYMENT'?'<span class="type-badge type-pay">▲ Payment</span>'
      :(r.lineType==='REFUND'?'<span class="type-badge type-refund">▼ Refund</span>':'<span class="type-badge">—</span>');
    var amt=r.amt==null?'<span style="color:var(--dim)">—</span>':((r.amt>=0?'+':'−')+'₱'+fmtNum(Math.abs(r.amt)));
    var amtColor=r.amt==null?'var(--dim)':(r.amt<0?'var(--red)':'var(--green)');
    var diffColor=Math.abs(r.diff||0)<0.01?'var(--green)':'var(--red)';
    var via=r.viaParent?' <span style="font-size:10px;color:var(--accent)" title="Refund matched via parent charge ref">↔parent</span>':'';
    var kidNote=r.orders>1?' <span style="font-size:10px;color:var(--accent)" title="'+(r.orders)+' orders settled under this payment">'+r.orders+' orders</span>':'';
    var tieWarn=(r.orders>1&&!r.tieoutOk)?' <span style="font-size:10px;color:var(--amber)" title="Order totals ₱'+fmtNum(r.orderTotalSum)+' vs payment ₱'+fmtNum(Math.abs(r.amt||0))+'">⚠ tie-out</span>':'';
    var mdrCell=r.mdr==null?'<span style="color:var(--dim)">—</span>':'₱'+fmtNum(r.mdr);
    var pctCell=r.mdrPctEff==null?'<span style="color:var(--dim)">—</span>':(r.mdrPctEff.toFixed(3)+'%');
    var varColor=r.mdrVar==null?'var(--dim)':(r.mdrFlag?'var(--red)':(Math.abs(r.mdrVar)>3?'var(--amber)':'var(--green)'));
    var varCell=r.mdrVar==null?'<span style="color:var(--dim)">—</span>':((r.mdrVar>0?'+':'')+r.mdrVar.toFixed(1));
    var netCell=r.net==null?'<span style="color:var(--dim)">—</span>':'₱'+fmtNum(r.net);
    var main='<tr'+(r.mdrFlag?' style="box-shadow:inset 3px 0 0 var(--red)"':'')+'><td>'+badge+'</td><td>'+typeCell+
      '</td><td><code>'+esc(r.ref||'—')+'</code>'+via+kidNote+tieWarn+'</td>'+
      '<td><code>'+esc(r.orderId||'—')+'</code></td><td>'+esc((r.date||'').slice(0,16)||'—')+'</td>'+
      '<td class="amount" style="color:'+amtColor+';font-weight:600">'+amt+'</td>'+
      '<td class="amount">'+(r.csvAmt==null?'<span style="color:var(--dim)">—</span>':'₱'+fmtNum(r.csvAmt))+'</td>'+
      '<td class="amount" style="color:'+diffColor+'">'+(r.diff==null?'—':((r.diff>=0?'+':'')+fmtNum(r.diff)))+'</td>'+
      '<td class="amount">'+mdrCell+'</td>'+
      '<td class="amount" title="'+(r.mdrPctDecl!=null?('declared '+r.mdrPctDecl+'%'):'')+'" style="color:'+(r.mdrFlag?'var(--red)':'inherit')+'">'+pctCell+'</td>'+
      '<td class="amount">'+(r.mdrBase==null?'—':'₱'+fmtNum(r.mdrBase))+'</td>'+
      '<td class="amount" style="color:'+varColor+';font-weight:600" title="vs contract '+r.contractPct+'% ±'+r.tolBps+' bps">'+varCell+'</td>'+
      '<td class="amount">'+netCell+'</td>'+
      '<td>'+esc(r.dbStatus||'—')+'</td></tr>';
    var kids=(r.orders>1&&showOrderLines)?(r.children||[]).map(function(c){
      var ot=(c.order_total&&Math.abs(c.order_total-Math.abs(c.alloc))>0.01)?(' <span style="color:var(--dim);font-size:10px">(order ₱'+fmtNum(c.order_total)+')</span>'):'';
      return '<tr style="background:rgba(127,127,127,0.06)"><td></td><td></td>'+
        '<td style="color:var(--dim);font-size:11px;padding-left:18px">↳ allocation</td>'+
        '<td><code style="color:var(--dim)">'+esc(c.order_sn||'—')+'</code></td>'+
        '<td style="color:var(--dim);font-size:11px">'+esc((c.order_date||c.line_date||'').slice(0,10))+'</td>'+
        '<td class="amount" style="color:var(--dim)">'+fmtNum(Math.abs(c.alloc))+ot+'</td>'+
        '<td colspan="7"></td><td style="color:var(--dim);font-size:11px">'+esc(c.order_status||'—')+'</td></tr>';
    }).join(''):'';
    return main+kids;
  }).join('');
}

function renderReconcileTable(results){
  var tb=document.getElementById('reconcileTbody');
  var head=document.getElementById('reconcileHead');
  if(reconMode==='anchor'){ renderAnchorRows(results);
    return;
  }
  head.innerHTML='<tr><th>Match</th><th>CSV Reference</th><th class="amount">CSV Amount</th><th class="amount">DB Amount</th><th class="amount">Diff</th><th>CSV Status</th><th>DB Status / Refund</th><th>CSV Channel</th><th>Order #</th><th>Merchant</th></tr>';
  if(results.length===0){tb.innerHTML='<tr><td colspan="10" class="empty">No results</td></tr>';return;}
  tb.innerHTML=results.map(function(r){
    var badge='';
    if(r.matchType==='matched')badge='<span class="match-badge match-matched">✅ Matched</span>';
    else if(r.matchType==='refunded')badge='<span class="match-badge match-refunded">↩ Refunded</span>';
    else if(r.matchType==='mismatch')badge='<span class="match-badge match-mismatch">⚠ Mismatch</span>';
    else badge='<span class="match-badge match-not-found">❌ Not Found</span>';
    var dbStatus=r.dbStatus||'—';
    var escrowNote=r.escrowStatus==='refunded'?' <span style="font-size:10px;color:var(--red)">(escrow refunded ₱'+fmtNum(r.dbTotalRefund)+')</span>':'';
    var dbAmtCell=r.dbTotalRefund>0?'<span style="text-decoration:line-through;color:var(--dim)">₱'+fmtNum(r.dbGrossAmt)+'</span> <span style="color:var(--red)">₱'+fmtNum(r.dbNetAmt)+'</span>':'₱'+fmtNum(r.dbGrossAmt);
    var csvStatus=r.csvStatus||'—';
    var diffColor=Math.abs(r.diff)<0.01?'var(--green)':'var(--red)';
    return'<tr><td>'+badge+'</td><td><code>'+esc(r.ref)+'</code></td><td class="amount">₱'+fmtNum(r.csvAmt)+'</td><td class="amount">'+dbAmtCell+'</td><td class="amount" style="color:'+diffColor+'">'+(r.diff>=0?'+':'')+fmtNum(r.diff)+'</td><td><span class="status status-'+(csvStatus.replace(/[^a-zA-Z0-9_]/g,'_'))+'">'+esc(csvStatus)+'</span></td><td><span class="status status-'+(dbStatus.replace(/[^a-zA-Z0-9_]/g,'_'))+'">'+esc(dbStatus)+'</span>'+escrowNote+'</td><td>'+esc(r.csvChannel)+'</td><td><code>'+esc(r.orderId||'—')+'</code></td><td>'+esc(r.merchant||'—')+'</td></tr>';
  }).join('');
}

function filterReconcileResults(){
  var opts=reconMode==='anchor'
    ?[['','All'],['matched','✅ Matched'],['amount_mismatch','⚠ Amount Mismatch'],['missing','❌ Missing from CSV'],['not_in_ledger','➕ Not in Ledger']]
    :[['','All'],['matched','✅ Matched'],['refunded','↩ Refunded'],['mismatch','⚠ Amount Mismatch'],['not-found','❌ Not in System']];
  var sel=document.getElementById('reconMatchType');
  var cur=sel.value;
  sel.innerHTML=opts.map(function(o){return'<option value="'+o[0]+'">'+o[1]+'</option>';}).join('');
  if(opts.some(function(o){return o[0]===cur;}))sel.value=cur;else sel.value='';
  var search=(document.getElementById('reconSearch').value||'').toLowerCase();
  var matchType=sel.value;
  var filtered=reconcileResults.filter(function(r){
    if(matchType&&r.matchType!==matchType)return false;
    if(search){
      var ref=(r.ref||'').toLowerCase();
      var oid=(r.orderId||'').toLowerCase();
      var mer=(r.merchant||'').toLowerCase();
      var pre=(r.pairRef||'').toLowerCase();
      var lty=(r.lineType||'').toLowerCase();
      if(ref.indexOf(search)===-1&&oid.indexOf(search)===-1&&mer.indexOf(search)===-1&&pre.indexOf(search)===-1&&lty.indexOf(search)===-1)return false;
    }
    return true;
  });
  renderReconcileStats(filtered);
  renderReconcileTable(filtered);
  document.getElementById('reconFilterCount').textContent='Showing '+filtered.length+' of '+reconcileResults.length;
  document.getElementById('reconcileStats').style.display='flex';
  document.getElementById('reconcileTableWrap').style.display='block';
  document.getElementById('reconcileExport').style.display='block';
}

function exportReconcileCSV(){
  if(reconMode==='anchor'){
    var rows=[['Match','Type','Reference','Paired Ref','Order #','Orders','Line Date','Amount','CSV Amount','Diff','MDR','MDR % (declared)','MDR % (effective)','MDR Base','Var (bps)','Contract %','Net Settled','Tie-out Diff','Provider','Pay Status','Order Status','Escrow','Refund Reason','Refund Status','Child Order','Child Allocation']];
    reconcileResults.forEach(function(r){
      var base=[r.matchType,r.lineType||'',r.ref||'',r.pairRef||'',r.orderId||'',r.orders||1,r.date||'',r.amt==null?'':r.amt,r.csvAmt==null?'':r.csvAmt,r.diff==null?'':r.diff,r.mdr==null?'':r.mdr,r.mdrPctDecl==null?'':r.mdrPctDecl,r.mdrPctEff==null?'':r.mdrPctEff,r.mdrBase==null?'':r.mdrBase,r.mdrVar==null?'':r.mdrVar,r.contractPct==null?'':r.contractPct,r.net==null?'':r.net,r.tieoutDiff==null?'':r.tieoutDiff,r.provider||'',r.dbStatus||'',r.orderStatus||'',r.escrowStatus||'',r.refundReason||'',r.refundStatus||''];
      if(r.children&&r.children.length>1){r.children.forEach(function(c){rows.push(base.concat([c.order_sn||'',c.alloc==null?'':c.alloc]));});}
      else{rows.push(base.concat(['','']));}
    });
    var csv=rows.map(function(r){return r.map(function(c){return'"'+String(c==null?'':c).replace(/"/g,'""')+'"';}).join(',');}).join('\n');
    var a=document.createElement('a');a.href='data:text/csv;charset=utf-8,'+encodeURIComponent(csv);a.download='orders-anchor-lines-recon.csv';a.click();
    return;
  }
  var h='Match,Reference,CSV Amount,DB Gross Amount,DB Refund,DB Net Amount,Diff,CSV Status,DB Status,Escrow Status,CSV Channel,Order #,Merchant\n';
  var rows=reconcileResults.map(function(r){
    return [r.matchType,r.ref,r.csvAmt,r.dbGrossAmt,r.dbTotalRefund,r.dbNetAmt,r.diff,r.csvStatus,r.dbStatus,r.escrowStatus,r.csvChannel,r.orderId,r.merchant].map(function(v){return'"'+String(v||'').replace(/"/g,'""')+'"';}).join(',');
  }).join('\n');
  var blob=new Blob(['\uFEFF'+h+rows],{type:'text/csv;charset=utf-8'});
  var url=URL.createObjectURL(blob);
  var a=document.createElement('a');a.href=url;a.download='recon_order_'+new Date().toISOString().slice(0,10)+'.csv';
  a.click();URL.revokeObjectURL(url);
}

var olRows=[], olPage=1, olPageSize=50, olTotal=0, olLoaded=false;
var OL_COLS=[
 ['display_id','Order ID'],['order_date','Order Date'],['paid_date','Paid Date'],
 ['be_status','BE Status'],['fe_status','FE Status'],
 ['paid_amount','Master Paid'],['refund_amount','Refund/Cancel'],['net_expected','Net Expected'],
 ['cancel_timing','Cancel Timing'],['refund_type','Refund Type'],['reason','Reason'],
 ['gcash_match','GCash Match'],['provider_ref','GCash Ref'],['gcash_paid','GCash Paid'],
 ['gcash_refund','GCash Refund'],['gcash_net','GCash Net'],['gcash_variance','GCash Var'],
 ['provider','Provider'],['xendit_ref','Xendit Ref'],['xendit_match','Xendit Match'],
 ['xendit_paid','Xendit Paid'],['xendit_refund','Xendit Refund'],['xendit_net','Xendit Net'],
 ['xendit_variance','Xendit Var'],['stmt_status','Statement Status'],['overall_status','DB Status'],
 ['stmt_amount','Stmt Allocated'],['stmt_variance','Stmt Variance'],['stmt_as_of','Stmt As Of'],['rev_statuses','Reversal Status']
];
var OL_MONEY={paid_amount:1,refund_amount:1,net_expected:1,gcash_paid:1,gcash_refund:1,gcash_net:1,gcash_variance:1,xendit_paid:1,xendit_refund:1,xendit_net:1,xendit_variance:1,stmt_amount:1,stmt_variance:1};
function olFmt(v){ if(v===null||v===undefined||v==='') return '—'; return Number(v).toLocaleString('en-PH',{minimumFractionDigits:2,maximumFractionDigits:2}); }
function olParams(page){
  var p=new URLSearchParams();
  var df=document.getElementById('olDateFrom').value; if(df)p.set('date_from',df);
  var dt=document.getElementById('olDateTo').value; if(dt)p.set('date_to',dt);
  var st=document.getElementById('olStatus').value; if(st)p.set('status',st);
  var ss=document.getElementById('olStmtStatus').value; if(ss)p.set('stmt_status',ss);
  var pr=document.getElementById('olProvider').value; if(pr)p.set('provider',pr);
  var se=document.getElementById('olSearch').value.trim(); if(se)p.set('search',se);
  p.set('page',page||1); p.set('page_size',olPageSize); return p;
}
function loadOrderLevel(page){
  page=Math.max(1,page||1);
  fetch('/recon/order/api/order-level?'+olParams(page).toString())
   .then(function(r){return r.json();})
   .then(function(d){
     if(d.error){document.getElementById('olBody').innerHTML='<tr><td colspan="30" class="error">'+esc(d.error)+'</td></tr>';return;}
     olRows=d.rows||[]; olTotal=d.total||0; olPage=d.page||page; olLoaded=true;
     renderOLStats(d.stats||{}); renderOLTable(); renderStmtBadge(d.statements||{});
     document.getElementById('olInfo').textContent='Showing '+((olPage-1)*olPageSize+1)+'–'+Math.min(olPage*olPageSize,olTotal)+' of '+olTotal;
     document.getElementById('olPrev').disabled=olPage<=1;
     document.getElementById('olNext').disabled=olPage*olPageSize>=olTotal;
   })
   .catch(function(e){document.getElementById('olBody').innerHTML='<tr><td colspan="30" class="error">'+esc(e.message)+'</td></tr>';});
}
function renderOLStats(s){
  var cards=[['Total Orders',s.total_orders||0],['Payments','₱'+fmtNum(s.payments||0)],['Full Refunds',s.full_refunds||0],['Partial Refunds',s.partial_refunds||0],['Cancellations',s.cancellations||0],['Matched in GCash',s.matched_gcash||0],['Not in GCash',s.not_gcash||0],['Xendit Matched',s.xendit_matched||0],['No statement',s.no_statement||0],['Unmatched Amount','₱'+fmtNum(s.unmatched_amount||0)]];
  document.getElementById('olStats').innerHTML=cards.map(function(c){return '<div class="stat-card"><div class="value">'+c[1]+'</div><div class="label">'+c[0]+'</div></div>';}).join('');
}
function olBadge(v){
  var s=String(v||''); var cls='';
  if(s==='Matched')cls='match-matched'; else if(s==='Unmatched')cls='match-not-found';
  else if(s.indexOf('Cancelled')===0)cls='status-canceled';
  else if(s.indexOf('Full Refund')===0)cls='status-refunded';
  else if(s.indexOf('Partial Refund')===0)cls='match-mismatch';
  else if(s==='Reversal Failed')cls='status-requires_action';
  return cls?'<span class="match-badge '+cls+'">'+esc(s)+'</span>':esc(s||'—');
}
function renderOLTable(){
  document.getElementById('olHead').innerHTML='<tr>'+OL_COLS.map(function(c){return '<th>'+c[1]+'</th>';}).join('')+'</tr>';
  document.getElementById('olBody').innerHTML=olRows.map(function(r){
    return '<tr>'+OL_COLS.map(function(c){
      var k=c[0], v=r[k];
      if(k==='overall_status'||k==='gcash_match'||k==='xendit_match') return '<td>'+olBadge(v)+'</td>';
      if(k==='display_id') return '<td><code>'+esc(v||'')+'</code></td>';
      if(OL_MONEY[k]) return '<td class="amount">'+(v===null?'—':'₱'+olFmt(v))+'</td>';
      return '<td>'+esc(v==null?'—':v)+'</td>';
    }).join('')+'</tr>';
  }).join('') || '<tr><td colspan="30" class="empty">No paid orders in range.</td></tr>';
}
function renderStmtBadge(st){
  var parts=[];
  ['gcash','xendit'].forEach(function(p){
    var s=st[p];
    parts.push((p==='gcash'?'GCash':'Xendit')+': '+(s?(s.uploaded_at+' · '+Number(s.row_count).toLocaleString()+' rows'):'not loaded'));
  });
  document.getElementById('olStmtBadge').textContent='Statement snapshot — '+parts.join('   |   ');
}
function uploadStatement(provider,file){
  if(!file) return;
  var r=new FileReader();
  r.onload=function(ev){
    var lines=String(ev.target.result||'').replace(/\r/g,'').split('\n').filter(function(l){return l.trim()!=='';});
    if(lines.length<2){alert('CSV has no data rows');return;}
    var hi=0;
    for(var i=0;i<Math.min(5,lines.length);i++){if(parseCSVLine(lines[i]).length>=2){hi=i;break;}}
    var headers=parseCSVLine(lines[hi]);
    var rows=[];
    for(var j=hi+1;j<lines.length;j++){var c=parseCSVLine(lines[j]);if(c.length)rows.push(c);}
    fetch('/recon/order/api/order-level/statement',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({provider:provider,headers:headers,rows:rows,uploaded_by:'recon'})})
      .then(function(r){return r.json();})
      .then(function(d){ if(d.error){alert('Upload failed: '+d.error);return;} alert('Uploaded '+d.row_count+' rows · '+d.uploaded_at); loadOrderLevel(1); })
      .catch(function(e){alert('Upload failed: '+e.message);});
  };
  r.readAsText(file);
}
function exportOrderLevelCSV(){
  var p=olParams(1); p.delete('page'); p.delete('page_size'); p.set('export','csv');
  window.location='/recon/order/api/order-level?'+p.toString();
}
</script>
</body>
</html>"""

def _serialize(rows):
    result = []
    for r in rows:
        row = {}
        for k, v in dict(r).items():
            if v is None:
                row[k] = None
            elif type(v).__name__ == 'Decimal':
                row[k] = float(v)
            elif hasattr(v, 'isoformat'):
                row[k] = v.strftime("%Y-%m-%d %H:%M")
            else:
                row[k] = v
        result.append(row)
    return result
# ═══════════════════════════════════════════════════════════════════════════
# Order Level Recon — one row per paid order (captured payment)
# ═══════════════════════════════════════════════════════════════════════════
_ORDER_LEVEL_BASE = """
WITH paid AS (
    SELECT opc.order_id,
           SUM(pc.captured_amount) AS paid_amount,
           MAX(pc.completed_at) AS paid_at
    FROM order_payment_collection opc
    JOIN payment_collection pc ON pc.id = opc.payment_collection_id AND pc.deleted_at IS NULL
    WHERE opc.deleted_at IS NULL AND pc.captured_amount > 0
    GROUP BY 1
), pinfo AS (
    SELECT opc.order_id,
           MAX(CASE WHEN ps.provider_id IN ('pp_gcash_webpay','pp_gcashmp_glife') THEN 'GCash'
                    WHEN ps.provider_id = 'pp_xendit' THEN 'Xendit'
                    WHEN ps.provider_id = 'pp_card_stripe-connect' THEN 'Stripe'
                    ELSE ps.provider_id END) AS provider,
           MAX(pmt.data->>'payment_reference') AS xendit_ref,
           MAX(pmt.data->>'referenceId') AS provider_ref,
           MAX(pmt.data->>'method') AS method,
           MAX(pmt.data->>'paymentId') AS gcash_payment_id,
           MAX(gcl.data->'response'->>'transactionId') AS gcash_tx
    FROM order_payment_collection opc
    JOIN payment_collection pc ON pc.id = opc.payment_collection_id AND pc.deleted_at IS NULL
    LEFT JOIN payment_session ps ON ps.payment_collection_id = pc.id AND ps.deleted_at IS NULL
    LEFT JOIN payment pmt ON pmt.payment_collection_id = pc.id AND pmt.deleted_at IS NULL
    LEFT JOIN payment_gcash_logs gcl ON gcl.payment_session_id = ps.id
    WHERE opc.deleted_at IS NULL AND pc.captured_amount > 0
    GROUP BY 1
), rfs AS (
    SELECT order_id,
           SUM(refund_amount) AS refund_amount,
           BOOL_OR(status = 'REFUND_SUCCESS') AS rev_ok,
           BOOL_OR(status = 'REFUND_FAILED') AS rev_failed,
           BOOL_OR(succeeded_at IS NOT NULL) AS exec_paid,
           BOOL_OR(status IN ('MANUAL_REQUIRED','REFUND_FAILED') OR permanently_failed_at IS NOT NULL) AS rev_failed_hard,
           MAX(succeeded_at) AS succeeded_at,
           STRING_AGG(DISTINCT COALESCE(status,''), ',') AS rev_statuses
    FROM refund_payment_status WHERE deleted_at IS NULL GROUP BY 1
)
SELECT o.id AS order_id, o.display_id,
       (o.created_at AT TIME ZONE 'Asia/Manila')::date AS order_date,
       (p.paid_at AT TIME ZONE 'Asia/Manila')::date AS paid_date,
       o.status AS be_status, COALESCE(oe.purchase_status,'—') AS fe_status,
       p.paid_amount, COALESCE(r.refund_amount,0) AS refund_amount,
       p.paid_amount - COALESCE(r.refund_amount,0) AS net_expected,
       CASE WHEN o.canceled_at IS NULL THEN NULL
            WHEN p.paid_at IS NULL OR o.canceled_at >= p.paid_at THEN 'After paid'
            ELSE 'Before paid' END AS cancel_timing,
       CASE WHEN o.status = 'canceled' THEN 'Cancellation'
            WHEN COALESCE(r.refund_amount,0) >= p.paid_amount THEN 'Full refund'
            WHEN COALESCE(r.refund_amount,0) > 0 THEN 'Partial refund'
            ELSE NULL END AS refund_type,
       COALESCE(o.metadata->>'cancellation_reason','') AS reason,
       i.provider, i.xendit_ref, COALESCE(i.gcash_payment_id, i.provider_ref) AS provider_ref, i.gcash_payment_id, i.gcash_tx, i.method,
       CASE WHEN i.provider='GCash' THEN CASE WHEN COALESCE(i.gcash_payment_id,i.provider_ref,i.gcash_tx) IS NOT NULL THEN 'Matched' ELSE 'Missing ref' END END AS gcash_match,
       CASE WHEN i.provider='Xendit' THEN CASE WHEN i.xendit_ref IS NOT NULL THEN 'Matched' ELSE 'Missing ref' END END AS xendit_match,
       CASE WHEN i.provider='GCash' THEN p.paid_amount END AS gcash_paid,
       CASE WHEN i.provider='GCash' THEN COALESCE(r.refund_amount,0) END AS gcash_refund,
       CASE WHEN i.provider='GCash' THEN p.paid_amount - COALESCE(r.refund_amount,0) END AS gcash_net,
       CASE WHEN i.provider='GCash' THEN 0 END AS gcash_variance,
       CASE WHEN i.provider='Xendit' THEN p.paid_amount END AS xendit_paid,
       CASE WHEN i.provider='Xendit' THEN COALESCE(r.refund_amount,0) END AS xendit_refund,
       CASE WHEN i.provider='Xendit' THEN p.paid_amount - COALESCE(r.refund_amount,0) END AS xendit_net,
       CASE WHEN i.provider='Xendit' THEN 0 END AS xendit_variance,
       CASE
         WHEN o.status='canceled' AND COALESCE(r.rev_ok,r.exec_paid) THEN 'Cancelled (Reversed)'
         WHEN o.status='canceled' THEN 'Cancelled (No Reversal)'
         WHEN COALESCE(r.refund_amount,0) >= p.paid_amount AND COALESCE(r.rev_ok,r.exec_paid) THEN 'Full Refund'
         WHEN COALESCE(r.refund_amount,0) >= p.paid_amount THEN 'Full Refund (Pending Reversal)'
         WHEN COALESCE(r.refund_amount,0) > 0 AND COALESCE(r.rev_failed) THEN 'Reversal Failed'
         WHEN COALESCE(r.refund_amount,0) > 0 AND COALESCE(r.rev_ok,r.exec_paid) THEN 'Partial Refund'
         WHEN COALESCE(r.refund_amount,0) > 0 THEN 'Partial Refund (Pending Reversal)'
         WHEN i.provider='GCash' AND COALESCE(i.gcash_payment_id,i.provider_ref,i.gcash_tx) IS NOT NULL THEN 'Matched'
         WHEN i.provider='Xendit' AND i.xendit_ref IS NOT NULL THEN 'Matched'
         ELSE 'Unmatched'
       END AS overall_status,
       r.rev_statuses, r.rev_failed_hard
FROM paid p
JOIN public.order o ON o.id = p.order_id AND o.deleted_at IS NULL
LEFT JOIN order_extension oe ON oe.order_id = o.id
LEFT JOIN rfs r ON r.order_id = o.id
LEFT JOIN pinfo i ON i.order_id = o.id
"""

_ORDER_LEVEL_HEADERS = [
    ("order_id", "Order ID"), ("order_date", "Order Date"), ("paid_date", "Paid Date"),
    ("be_status", "BE Status"), ("fe_status", "FE Status"),
    ("paid_amount", "Master Gross Paid"), ("refund_amount", "Master Refund/Cancel"),
    ("net_expected", "Master Net Expected"), ("cancel_timing", "Cancellation Timing"),
    ("refund_type", "Refund/Cancel Type"), ("reason", "Refund/Cancel Reason"),
    ("gcash_match", "GCash Match Status"), ("provider_ref", "GCash Reference"),
    ("gcash_paid", "GCash Paid Amount"), ("gcash_refund", "GCash Refund/Cancel"),
    ("gcash_net", "GCash Net Amount"), ("gcash_variance", "GCash Variance"),
    ("provider", "Payment Provider"), ("xendit_ref", "Xendit Reference"),
    ("xendit_match", "Xendit Match Status"), ("xendit_paid", "Xendit Paid Amount"),
    ("xendit_refund", "Xendit Refund Amount"), ("xendit_net", "Xendit Balance Net"),
    ("xendit_variance", "Xendit Variance"), ("overall_status", "Overall Recon Status"),
    ("rev_statuses", "Reversal Status"),
]


STATEMENT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recon_statements")

_STMT_CANDIDATES = {
    "gcash": {"ref": ["transactionid", "transid", "referenceno", "reference", "gcashid", "checkoutid", "transactionref"],
              "type": ["transactiontype", "type"],
              "amount": ["amount", "paidamount", "credit", "transactionamount", "transamount", "netamount", "netsettlementamountactual"],
              "refund": ["refundamount", "refund", "debitamount", "debit"],
              "date": ["transdate", "transactiondate", "date", "datetime", "posteddate"]},
    "xendit": {"ref": ["reference", "transactionid", "paymentreference", "id", "checkoutid", "externalid"],
               "type": ["type", "status", "transactionstatus"],
               "amount": ["amount", "paidamount", "transactionamount", "totalamount"],
               "refund": ["refundamount", "refund", "amountrefunded"],
               "date": ["date", "transactiondate", "createdat", "created", "datetime"]},
}


def _norm_header(h):
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def _parse_amount(v):
    t = re.sub(r"[^0-9.\-]", "", str(v or ""))
    try:
        return float(t)
    except Exception:
        return None


def _map_statement(provider, headers, rows):
    provider = str(provider or "").lower()
    if provider not in _STMT_CANDIDATES:
        return None, "provider must be gcash or xendit"
    if not isinstance(headers, list) or not isinstance(rows, list) or not headers:
        return None, "headers and rows are required"
    nh = [_norm_header(h) for h in headers]
    cand = _STMT_CANDIDATES[provider]

    def idx(key):
        for i, h in enumerate(nh):
            if h in cand[key]:
                return i
        return None

    ri, ai = idx("ref"), idx("amount")
    if ri is None or ai is None:
        return None, "missing required headers: reference and amount (got: %s)" % ", ".join(str(h) for h in headers)
    ti, fi, di = idx("type"), idx("refund"), idx("date")
    lines = []
    for row in rows:
        if not isinstance(row, list) or ri >= len(row):
            continue
        ref = str(row[ri] or "").strip()
        if not ref:
            continue
        typ = str(row[ti] or "").strip().lower() if ti is not None and ti < len(row) else ""
        amt = _parse_amount(row[ai]) if ai < len(row) else None
        refnd = _parse_amount(row[fi]) if fi is not None and fi < len(row) else None
        if refnd is None and ("refund" in typ or "cancel" in typ):
            refnd = amt
        lines.append({"ref": ref, "type": typ, "amount": amt or 0.0,
                      "refund": refnd or 0.0,
                      "date": str(row[di] or "") if di is not None and di < len(row) else ""})
    if not lines:
        return None, "no usable statement rows"
    return lines, None


def _statement_path(provider):
    return os.path.join(STATEMENT_DIR, provider + ".json")


def _write_statement(provider, snap):
    os.makedirs(STATEMENT_DIR, exist_ok=True)
    path = _statement_path(provider)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f)
    os.replace(tmp, path)


def _load_statements():
    out = {}
    for p in ("gcash", "xendit"):
        path = _statement_path(p)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                snap = json.load(f)
            by_ref = {}
            for ln in snap.get("lines") or []:
                by_ref.setdefault(str(ln.get("ref")), []).append(ln)
            snap["by_ref"] = by_ref
            out[p] = snap
        except Exception:
            pass
    return out


def handle_order_level_statement_upload(body_json):
    try:
        provider = str(body_json.get("provider") or "").lower()
        lines, err = _map_statement(provider, body_json.get("headers") or [], body_json.get("rows") or [])
        if err:
            return 400, "application/json", json.dumps({"error": err}).encode(), True
        now = datetime.now().astimezone()
        snap = {"provider": provider, "uploaded_at": now.isoformat(timespec="minutes"),
                "uploaded_by": body_json.get("uploaded_by") or "recon",
                "row_count": len(lines), "headers": body_json.get("headers"), "lines": lines}
        _write_statement(provider, snap)
        return 200, "application/json", json.dumps({"ok": True, "provider": provider,
                                                     "row_count": len(lines),
                                                     "uploaded_at": snap["uploaded_at"]}).encode(), True
    except Exception as e:
        return 500, "application/json", json.dumps({"error": str(e)}).encode(), True


def _full_partial(amount, paid):
    if amount is None or amount <= 0:
        return None
    return "Full Refund" if amount >= (paid or 0) - 0.005 else "Partial Refund"


def _annotate_order_level(rows, statements):
    groups = {}
    for r in rows:
        prov = (r.get("provider") or "").lower()
        ref = r.get("provider_ref") if prov == "gcash" else r.get("xendit_ref") if prov == "xendit" else None
        if prov in ("gcash", "xendit") and ref:
            groups.setdefault((prov, str(ref)), []).append(r)
    for r in rows:
        prov = (r.get("provider") or "").lower()
        snap = statements.get(prov)
        r["stmt_status"] = None
        r["stmt_as_of"] = snap.get("uploaded_at") if snap else None
        r["stmt_amount"] = None
        r["stmt_variance"] = None
        if not snap:
            continue
        ref = r.get("provider_ref") if prov == "gcash" else r.get("xendit_ref")
        lines = snap["by_ref"].get(str(ref)) if ref else None
        if not lines:
            r["stmt_status"] = "Unmatched (no statement)"
            continue
        paid = float(r.get("paid_amount") or 0)
        grp = groups.get((prov, str(ref)), [r])
        grp_paid = sum(float(x.get("paid_amount") or 0) for x in grp) or 1.0
        pay_lines = [l for l in lines if "refund" not in (l.get("type") or "")
                     and "cancel" not in (l.get("type") or "")]
        sum_paid = sum(float(l.get("amount") or 0) for l in pay_lines)
        sum_ref = sum(float(l.get("refund") or 0) for l in lines)
        if sum_paid:
            alloc = sum_paid * paid / grp_paid
            r["stmt_amount"] = round(alloc, 2)
            r["stmt_variance"] = round(alloc - paid, 2)
        has_cancel = any("cancel" in (l.get("type") or "") for l in lines)
        has_refund = any("refund" in (l.get("type") or "") or float(l.get("refund") or 0) > 0 for l in lines)
        dbref = float(r.get("refund_amount") or 0)
        ref_alloc = sum_ref * paid / grp_paid if sum_ref else 0
        if r.get("rev_failed_hard"):
            st = "Reversal Failed"
        elif prov == "gcash":
            if has_cancel and (sum_ref > 0 or ref_alloc > 0):
                st = "Cancelled (Reversed)"
            elif has_refund:
                st = _full_partial(ref_alloc or sum_ref, paid) or "Partial Refund"
            elif dbref > 0 or (r.get("rev_statuses") or "").strip():
                if (r.get("be_status") or "") == "canceled":
                    st = "Cancelled (No Reversal)"
                else:
                    st = (_full_partial(dbref, paid) or "Partial Refund") + " (Pending Reversal)"
            else:
                st = "Matched"
        else:  # xendit
            amt = ref_alloc or sum_ref or dbref
            st = _full_partial(amt, paid) if amt > 0 else "Matched"
        r["stmt_status"] = st
    return rows


def handle_order_level_api(query_params):
    """Order-level reconciliation: one row per paid order; statement-backed when snapshots exist."""
    try:
        date_from = query_params.get("date_from", [""])[0]
        date_to = query_params.get("date_to", [""])[0]
        status = query_params.get("status", [""])[0]
        stmt_status = query_params.get("stmt_status", [""])[0]
        provider = query_params.get("provider", [""])[0]
        search = query_params.get("search", [""])[0].strip()
        page = max(1, int(query_params.get("page", ["1"])[0]))
        page_size = min(500, max(10, int(query_params.get("page_size", ["50"])[0])))
        export_csv = query_params.get("export", [""])[0] == "csv"

        statements = _load_statements()
        where = ["1=1"]
        params = []
        if date_from:
            where.append("order_date >= %s"); params.append(date_from)
        if date_to:
            where.append("order_date <= %s"); params.append(date_to)
        if provider:
            where.append("provider = %s"); params.append(provider)
        if search:
            where.append("(order_id ILIKE %s OR display_id::text ILIKE %s)")
            params.extend([f"%{search}%", f"%{search}%"])
        where_sql = " AND ".join(where)
        base = f"SELECT * FROM ({_ORDER_LEVEL_BASE}) q WHERE {where_sql}"

        conn = get_db()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(base + " ORDER BY order_date DESC, order_id", params)
                rows = _serialize(cur.fetchall())
        finally:
            conn.close()

        rows = _annotate_order_level(rows, statements)
        if status:
            rows = [r for r in rows if (r.get("overall_status") or "") == status]
        if stmt_status:
            rows = [r for r in rows if (r.get("stmt_status") or "No statement") == stmt_status]

        def bucket(r):
            return r.get("stmt_status") or r.get("overall_status")

        total = len(rows)
        stats = {
            "total_orders": total,
            "payments": round(sum(float(r.get("paid_amount") or 0) for r in rows), 2),
            "full_refunds": sum(1 for r in rows if (bucket(r) or "").startswith("Full Refund")),
            "partial_refunds": sum(1 for r in rows if (bucket(r) or "").startswith("Partial Refund")),
            "cancellations": sum(1 for r in rows if (bucket(r) or "").startswith("Cancelled")),
            "matched_gcash": sum(1 for r in rows if (r.get("provider") or "") == "GCash" and bucket(r) == "Matched"),
            "not_gcash": sum(1 for r in rows if (r.get("provider") or "") == "GCash" and bucket(r) != "Matched"),
            "xendit_matched": sum(1 for r in rows if (r.get("provider") or "") == "Xendit" and bucket(r) == "Matched"),
            "no_statement": sum(1 for r in rows if bucket(r) == "Unmatched (no statement)"),
            "unmatched_amount": round(sum(float(r.get("paid_amount") or 0) for r in rows
                                          if bucket(r) in ("Unmatched", "Unmatched (no statement)")), 2),
        }

        headers = _ORDER_LEVEL_HEADERS + [("stmt_status", "Statement Status"),
                                          ("db_status", "DB Status"),
                                          ("stmt_amount", "Statement Allocated"),
                                          ("stmt_variance", "Statement Variance"),
                                          ("stmt_as_of", "Statement As Of")]
        for r in rows:
            r["db_status"] = r.get("overall_status")

        if export_csv:
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([label for _, label in headers])
            for r in rows:
                writer.writerow(["" if r.get(k) is None else r.get(k) for k, _ in headers])
            return 200, "text/csv", output.getvalue().encode(), True

        start = (page - 1) * page_size
        page_rows = rows[start:start + page_size]
        body = json.dumps({"rows": page_rows, "total": total, "page": page,
                           "page_size": page_size, "stats": stats,
                           "statements": {p: {"uploaded_at": s.get("uploaded_at"),
                                              "row_count": s.get("row_count")}
                                          for p, s in statements.items()}})
        return 200, "application/json", body.encode(), True
    except Exception as e:
        return 500, "application/json", json.dumps({"error": str(e)}).encode(), True
