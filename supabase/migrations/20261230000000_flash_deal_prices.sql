-- ============================================================================
-- Flash deals lower the price while they run
-- ============================================================================
--
-- product_collections.discount_percent is taken off what the caller already
-- pays (retail sale price, or the wholesale price for B2B callers). The charge
-- is computed in app/services/product_service.py; shop_unit_price() mirrors it
-- so the listing sorts and filters by the same price.
-- ============================================================================

ALTER TABLE public.product_collections ADD COLUMN IF NOT EXISTS discount_percent numeric(4, 2);

-- Flash deals made before prices could change were countdown only, and exist
-- only as demo data on local and staging.
UPDATE public.product_collections SET discount_percent = 10
WHERE kind = 'flash_deal' AND discount_percent IS NULL;

ALTER TABLE public.product_collections DROP CONSTRAINT IF EXISTS product_collections_discount_percent;
ALTER TABLE public.product_collections
    ADD CONSTRAINT product_collections_discount_percent CHECK (
        (discount_percent IS NULL OR discount_percent BETWEEN 1 AND 90)
        AND (kind <> 'flash_deal' OR discount_percent IS NOT NULL)
    );

-- STABLE, not IMMUTABLE: the price now depends on the time and on other tables.
CREATE OR REPLACE FUNCTION public.shop_unit_price(p public.products, p_b2b boolean)
RETURNS numeric
LANGUAGE sql STABLE
AS $$
    SELECT round(
        CASE
            WHEN p_b2b AND p.b2b_discount_price IS NOT NULL THEN p.b2b_discount_price
            ELSE COALESCE(NULLIF(p.discount_price, 0), p.price)
        END
        * (100 - COALESCE((
            SELECT max(c.discount_percent)
            FROM public.product_collection_items i
            JOIN public.product_collections c ON c.id = i.collection_id
            WHERE i.product_id = p.id
              AND c.kind = 'flash_deal'
              AND c.is_active
              AND c.audience IN ('all', CASE WHEN p_b2b THEN 'b2b' ELSE 'retail' END)
              AND (c.starts_at IS NULL OR c.starts_at <= now())
              AND c.ends_at >= now()
        ), 0)) / 100, 2)
$$;
