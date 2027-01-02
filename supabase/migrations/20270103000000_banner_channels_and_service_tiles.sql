-- ============================================================================
-- Appearance control, phase 1: where a banner shows, and the service tiles
-- ============================================================================
--
-- 1. banners.channels: which clients show it (the X-Client-App values).
--    Existing rows keep showing everywhere they show today: home banners on the
--    website and the customer app, shop banners on all three.
-- 2. banners.mobile_image_url: optional image for phones.
-- 3. Two placements: vendor_home and buyer_home (the salon owner's and the
--    business buyer's home screen).
-- 4. service_tiles: the "Our services" tiles on the home page, one list for the
--    website and the customer app. A tile opens the salons of its business types
--    (vendor_join_requests.business_type). Seeded with the types that have salons.
-- ============================================================================

ALTER TABLE public.banners
    ADD COLUMN IF NOT EXISTS mobile_image_url text,
    ADD COLUMN IF NOT EXISTS channels text[] NOT NULL DEFAULT '{web,customer-app}';

UPDATE public.banners SET channels = '{web,customer-app,partner-app}' WHERE placement = 'shop';

ALTER TABLE public.banners DROP CONSTRAINT IF EXISTS banners_channels_check;
ALTER TABLE public.banners
    ADD CONSTRAINT banners_channels_check
    CHECK (cardinality(channels) > 0 AND channels <@ '{web,customer-app,partner-app}'::text[]);

ALTER TABLE public.banners DROP CONSTRAINT IF EXISTS banners_placement_check;
ALTER TABLE public.banners
    ADD CONSTRAINT banners_placement_check CHECK (placement IN ('home', 'shop', 'vendor_home', 'buyer_home'));

CREATE TABLE IF NOT EXISTS public.service_tiles (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE CHECK (char_length(btrim(name)) BETWEEN 1 AND 40),
    image_url text,
    business_types text[] NOT NULL CHECK (cardinality(business_types) > 0),
    sort_order integer NOT NULL DEFAULT 0 CHECK (sort_order >= 0),
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

DROP TRIGGER IF EXISTS set_updated_at ON public.service_tiles;
CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.service_tiles
    FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

INSERT INTO public.service_tiles (name, business_types, sort_order) VALUES
    ('Spa & Wellness', '{spa}', 0),
    ('Salons', '{salon}', 1),
    ('Unisex Salons', '{unisex_salon}', 2)
ON CONFLICT (name) DO NOTHING;

-- Lock it like every other public table: the API serves it.
ALTER TABLE public.service_tiles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.service_tiles FROM anon, authenticated;
