-- ============================================================================
-- Shop merchandising: everything the shop shows is set in the admin panel
-- ============================================================================
--
-- 1. banners: placement (home | shop) and audience (all | retail | b2b).
--    Existing rows become home/all, so the apps' home carousel is unchanged.
-- 2. product_categories: admin-ordered categories with an image. Backfilled
--    from products.category, which then references the name ON UPDATE CASCADE
--    so a rename in the admin panel renames it on every product.
-- 3. product_collections + product_collection_items: admin-curated product
--    rows and flash deals. A flash deal must have an end (it drives the
--    countdown).
-- 4. products.badge_label: an admin-set badge ("New", "Salon favourite").
-- 5. coupons.show_in_shop: only product coupons with this on are advertised.
--    Hidden codes keep working at checkout.
-- 6. search_products() / product_facets(): sort and price filters need the
--    price the caller actually pays (retail or B2B), which PostgREST can't
--    order or filter by.
--
-- New tables follow 20261219000000_lock_public_tables_to_service_role: RLS on,
-- no policies, nothing granted to anon/authenticated. The API serves them.
-- ============================================================================

-- 1. banners ------------------------------------------------------------------
ALTER TABLE public.banners
    ADD COLUMN IF NOT EXISTS placement text NOT NULL DEFAULT 'home',
    ADD COLUMN IF NOT EXISTS audience text NOT NULL DEFAULT 'all';

ALTER TABLE public.banners DROP CONSTRAINT IF EXISTS banners_placement_check;
ALTER TABLE public.banners
    ADD CONSTRAINT banners_placement_check CHECK (placement IN ('home', 'shop'));
ALTER TABLE public.banners DROP CONSTRAINT IF EXISTS banners_audience_check;
ALTER TABLE public.banners
    ADD CONSTRAINT banners_audience_check CHECK (audience IN ('all', 'retail', 'b2b'));

CREATE INDEX IF NOT EXISTS idx_banners_placement ON public.banners (placement);

-- 2. product_categories -------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.product_categories (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE CHECK (char_length(btrim(name)) BETWEEN 1 AND 100),
    slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
    image_url text,
    sort_order integer NOT NULL DEFAULT 0 CHECK (sort_order >= 0),
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Two names can slugify alike ("Hair Care" / "hair-care"): suffix the later ones.
INSERT INTO public.product_categories (name, slug, sort_order)
SELECT name,
       base || CASE WHEN rn > 1 THEN '-' || rn ELSE '' END,
       (row_number() OVER (ORDER BY name))::int - 1
FROM (
    SELECT name, base, row_number() OVER (PARTITION BY base ORDER BY name) AS rn
    FROM (
        SELECT DISTINCT category AS name,
               COALESCE(NULLIF(btrim(regexp_replace(lower(category), '[^a-z0-9]+', '-', 'g'), '-'), ''), 'category') AS base
        FROM public.products
    ) d
) s
ON CONFLICT (name) DO NOTHING;

ALTER TABLE public.products DROP CONSTRAINT IF EXISTS products_category_fkey;
ALTER TABLE public.products
    ADD CONSTRAINT products_category_fkey FOREIGN KEY (category)
    REFERENCES public.product_categories (name) ON UPDATE CASCADE;

DROP TRIGGER IF EXISTS set_updated_at ON public.product_categories;
CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.product_categories
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

-- 3. product_collections ------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.product_collections (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    title text NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 80),
    subtitle text CHECK (subtitle IS NULL OR char_length(subtitle) <= 160),
    slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
    kind text NOT NULL DEFAULT 'row' CHECK (kind IN ('row', 'flash_deal')),
    image_url text,
    audience text NOT NULL DEFAULT 'all' CHECK (audience IN ('all', 'retail', 'b2b')),
    sort_order integer NOT NULL DEFAULT 0 CHECK (sort_order >= 0),
    is_active boolean NOT NULL DEFAULT true,
    starts_at timestamptz,
    ends_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT product_collections_flash_deal_needs_end CHECK (kind <> 'flash_deal' OR ends_at IS NOT NULL),
    CONSTRAINT product_collections_window CHECK (starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at)
);

CREATE TABLE IF NOT EXISTS public.product_collection_items (
    collection_id uuid NOT NULL REFERENCES public.product_collections (id) ON DELETE CASCADE,
    product_id uuid NOT NULL REFERENCES public.products (id) ON DELETE CASCADE,
    sort_order integer NOT NULL DEFAULT 0 CHECK (sort_order >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_id, product_id)
);

CREATE INDEX IF NOT EXISTS idx_product_collection_items_product ON public.product_collection_items (product_id);

DROP TRIGGER IF EXISTS set_updated_at ON public.product_collections;
CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.product_collections
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

-- 4. products.badge_label -----------------------------------------------------
ALTER TABLE public.products ADD COLUMN IF NOT EXISTS badge_label text;
ALTER TABLE public.products DROP CONSTRAINT IF EXISTS products_badge_label_check;
ALTER TABLE public.products
    ADD CONSTRAINT products_badge_label_check
    CHECK (badge_label IS NULL OR char_length(btrim(badge_label)) BETWEEN 1 AND 20);

-- 5. coupons.show_in_shop -----------------------------------------------------
ALTER TABLE public.coupons ADD COLUMN IF NOT EXISTS show_in_shop boolean NOT NULL DEFAULT false;
ALTER TABLE public.coupons DROP CONSTRAINT IF EXISTS coupons_show_in_shop_product_only;
ALTER TABLE public.coupons
    ADD CONSTRAINT coupons_show_in_shop_product_only CHECK (NOT show_in_shop OR applies_to = 'product');

-- Lock the new tables like every other public table.
ALTER TABLE public.product_categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.product_collections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.product_collection_items ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.product_categories, public.product_collections, public.product_collection_items
    FROM anon, authenticated;

-- 6. Listing at the caller's price --------------------------------------------
-- Mirrors effective_unit_price() in app/services/product_service.py, which is
-- what checkout charges: `discount_price or price`, replaced by
-- b2b_discount_price for B2B callers when one is set. Used only to sort and
-- filter, never to charge.
CREATE OR REPLACE FUNCTION public.shop_unit_price(p public.products, p_b2b boolean)
RETURNS numeric
LANGUAGE sql IMMUTABLE
AS $$
    SELECT CASE
        WHEN p_b2b AND p.b2b_discount_price IS NOT NULL THEN p.b2b_discount_price
        ELSE COALESCE(NULLIF(p.discount_price, 0), p.price)
    END
$$;

CREATE OR REPLACE FUNCTION public.search_products(
    p_b2b boolean DEFAULT false,
    p_category text DEFAULT NULL,
    p_brands text[] DEFAULT NULL,
    p_min_price numeric DEFAULT NULL,
    p_max_price numeric DEFAULT NULL,
    p_in_stock boolean DEFAULT false,
    p_featured boolean DEFAULT NULL,
    p_search text DEFAULT NULL,
    p_sort text DEFAULT 'relevance',
    p_limit integer DEFAULT 50,
    p_offset integer DEFAULT 0
)
RETURNS jsonb
LANGUAGE sql STABLE
SET search_path = public
AS $$
    WITH filtered AS (
        SELECT p.*,
               public.shop_unit_price(p, p_b2b) AS _price,
               -- From prices, not the stored *_percentage columns, which admins often leave blank.
               (p.price - public.shop_unit_price(p, p_b2b)) / NULLIF(p.price, 0) AS _pct
        FROM public.products p
        WHERE p.is_active
          AND (p_category IS NULL OR p.category = p_category)
          AND (p_brands IS NULL OR p.brand = ANY (p_brands))
          AND (p_featured IS NULL OR p.is_featured = p_featured)
          AND (NOT p_in_stock OR p.stock_quantity > 0)
          AND (p_search IS NULL OR p.name ILIKE '%' || p_search || '%')
          AND (p_min_price IS NULL OR public.shop_unit_price(p, p_b2b) >= p_min_price)
          AND (p_max_price IS NULL OR public.shop_unit_price(p, p_b2b) <= p_max_price)
    ),
    ranked AS (
        SELECT *, row_number() OVER (ORDER BY
            CASE WHEN p_sort = 'price_asc' THEN _price END ASC NULLS LAST,
            CASE WHEN p_sort = 'price_desc' THEN _price END DESC NULLS LAST,
            CASE WHEN p_sort = 'discount' THEN COALESCE(_pct, 0) END DESC NULLS LAST,
            CASE WHEN p_sort = 'relevance' THEN is_featured END DESC NULLS LAST,
            created_at DESC,
            id) AS _rn
        FROM filtered
    )
    SELECT jsonb_build_object(
        'total', (SELECT count(*) FROM filtered),
        'products', COALESCE(
            (SELECT jsonb_agg(to_jsonb(r) - '_price' - '_pct' - '_rn' ORDER BY _rn)
             FROM ranked r
             WHERE _rn > p_offset AND _rn <= p_offset + p_limit),
            '[]'::jsonb)
    )
$$;

-- Each facet counts with every filter except its own, so ticking one brand
-- still shows how many products the other brands have.
CREATE OR REPLACE FUNCTION public.product_facets(
    p_b2b boolean DEFAULT false,
    p_category text DEFAULT NULL,
    p_brands text[] DEFAULT NULL,
    p_min_price numeric DEFAULT NULL,
    p_max_price numeric DEFAULT NULL,
    p_in_stock boolean DEFAULT false,
    p_featured boolean DEFAULT NULL,
    p_search text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE sql STABLE
SET search_path = public
AS $$
    WITH base AS (
        SELECT p.category, p.brand, public.shop_unit_price(p, p_b2b) AS price
        FROM public.products p
        WHERE p.is_active
          AND (p_featured IS NULL OR p.is_featured = p_featured)
          AND (NOT p_in_stock OR p.stock_quantity > 0)
          AND (p_search IS NULL OR p.name ILIKE '%' || p_search || '%')
    ),
    f AS (
        SELECT *,
               (p_category IS NULL OR category = p_category) AS cat_ok,
               (p_brands IS NULL OR brand = ANY (p_brands)) AS brand_ok,
               ((p_min_price IS NULL OR price >= p_min_price)
                AND (p_max_price IS NULL OR price <= p_max_price)) AS price_ok
        FROM base
    )
    SELECT jsonb_build_object(
        'brands', COALESCE((
            SELECT jsonb_agg(jsonb_build_object('name', brand, 'count', n) ORDER BY brand)
            FROM (SELECT brand, count(*) AS n FROM f
                  WHERE brand IS NOT NULL AND cat_ok AND price_ok GROUP BY brand) b
        ), '[]'::jsonb),
        'categories', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'name', c.name, 'slug', c.slug, 'image_url', c.image_url, 'count', x.n)
                   ORDER BY c.sort_order, c.name)
            FROM (SELECT category, count(*) AS n FROM f
                  WHERE brand_ok AND price_ok GROUP BY category) x
            JOIN public.product_categories c ON c.name = x.category AND c.is_active
        ), '[]'::jsonb),
        'price_min', (SELECT min(price) FROM f WHERE cat_ok AND brand_ok),
        'price_max', (SELECT max(price) FROM f WHERE cat_ok AND brand_ok)
    )
$$;

REVOKE ALL ON FUNCTION public.shop_unit_price(public.products, boolean) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.search_products(boolean, text, text[], numeric, numeric, boolean, boolean, text, text, integer, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.product_facets(boolean, text, text[], numeric, numeric, boolean, boolean, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.shop_unit_price(public.products, boolean) TO service_role;
GRANT EXECUTE ON FUNCTION public.search_products(boolean, text, text[], numeric, numeric, boolean, boolean, text, text, integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.product_facets(boolean, text, text[], numeric, numeric, boolean, boolean, text) TO service_role;
