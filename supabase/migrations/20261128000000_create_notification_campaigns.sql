-- =====================================================
-- Migration: Notification campaigns + in-app inbox
-- Purpose: Admin-composed push campaigns for the customer app, targeted by
--          audience filters, plus a per-user inbox that every notification
--          (campaign or transactional) lands in. Push delivery reuses
--          device_tokens (20261113000000). See docs/NOTIFICATIONS_FEATURE_PLAN.md.
-- Additive only: two new tables, one new defaulted column, new functions.
-- =====================================================

-- ---------- profiles.marketing_push_opt_in ----------
-- The in-app "Offers & promotions" switch. Transactional pushes ignore it.
ALTER TABLE profiles
    ADD COLUMN IF NOT EXISTS marketing_push_opt_in BOOLEAN NOT NULL DEFAULT true;

-- ---------- notification_campaigns ----------
CREATE TABLE IF NOT EXISTS notification_campaigns (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title               VARCHAR(65)  NOT NULL,
    body                VARCHAR(240) NOT NULL,
    image_url           TEXT,
    action              JSONB NOT NULL DEFAULT '{"type": "home"}'::jsonb,  -- where a tap goes
    filters             JSONB NOT NULL DEFAULT '{}'::jsonb,                -- see notification_audience()
    status              VARCHAR(12) NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft', 'scheduled', 'sending', 'sent', 'failed')),
    scheduled_at        TIMESTAMPTZ,
    sending_started_at  TIMESTAMPTZ,
    sent_at             TIMESTAMPTZ,
    targeted_count      INTEGER NOT NULL DEFAULT 0,   -- inbox rows written
    pushed_count        INTEGER NOT NULL DEFAULT 0,   -- inbox rows Expo accepted >= 1 push for
    failed_count        INTEGER NOT NULL DEFAULT 0,   -- push messages Expo rejected
    opened_count        INTEGER NOT NULL DEFAULT 0,   -- recipients who tapped it
    last_error          TEXT,
    created_by          UUID REFERENCES profiles(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT scheduled_needs_time CHECK (status <> 'scheduled' OR scheduled_at IS NOT NULL)
);

-- The scheduler's sweep: "scheduled and due".
CREATE INDEX IF NOT EXISTS idx_notification_campaigns_due
    ON notification_campaigns(scheduled_at) WHERE status = 'scheduled';
CREATE INDEX IF NOT EXISTS idx_notification_campaigns_created
    ON notification_campaigns(created_at DESC);

-- ---------- notification_inbox ----------
-- One row per notification per user. Campaign rows carry campaign_id; a
-- transactional row (booking confirmed, ...) has campaign_id NULL.
CREATE TABLE IF NOT EXISTS notification_inbox (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    campaign_id  UUID REFERENCES notification_campaigns(id) ON DELETE CASCADE,
    kind         VARCHAR(15) NOT NULL CHECK (kind IN ('marketing', 'transactional')),
    type         VARCHAR(40) NOT NULL,           -- 'campaign', 'booking_confirmed', ...
    title        TEXT NOT NULL,                  -- already personalised
    body         TEXT NOT NULL,
    image_url    TEXT,
    action       JSONB NOT NULL DEFAULT '{"type": "home"}'::jsonb,
    pushed_at    TIMESTAMPTZ,                    -- NULL = no push accepted (opted out, no phone, capped)
    read_at      TIMESTAMPTZ,
    opened_at    TIMESTAMPTZ,                    -- tapped (push or inbox)
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT one_inbox_row_per_campaign_user UNIQUE (campaign_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_notification_inbox_user_created
    ON notification_inbox(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notification_inbox_user_unread
    ON notification_inbox(user_id) WHERE read_at IS NULL;
-- Paging a campaign's recipients during the send (keyset on id).
CREATE INDEX IF NOT EXISTS idx_notification_inbox_campaign
    ON notification_inbox(campaign_id, id) WHERE campaign_id IS NOT NULL;
-- Daily marketing cap: "marketing pushes this user got today".
CREATE INDEX IF NOT EXISTS idx_notification_inbox_marketing_pushed
    ON notification_inbox(user_id, pushed_at) WHERE kind = 'marketing' AND pushed_at IS NOT NULL;

CREATE OR REPLACE FUNCTION update_notification_campaigns_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trigger_notification_campaigns_updated_at ON notification_campaigns;
CREATE TRIGGER trigger_notification_campaigns_updated_at
    BEFORE UPDATE ON notification_campaigns
    FOR EACH ROW
    EXECUTE FUNCTION update_notification_campaigns_updated_at();

-- service_role architecture, same as banners/device_tokens: the backend is the only client.
ALTER TABLE notification_campaigns ENABLE ROW LEVEL SECURITY;
ALTER TABLE notification_inbox ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Service role has full access to notification_campaigns"
    ON notification_campaigns FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "Service role has full access to notification_inbox"
    ON notification_inbox FOR ALL TO service_role USING (true) WITH CHECK (true);

-- =====================================================
-- notification_audience(filters) -> user ids
-- Every key is optional; a missing key means "don't filter on it". All keys
-- are ANDed. Only active, non-deleted customers are ever returned.
--   cities[]              profiles.city, case-insensitive
--   genders[]             'male' | 'female' | 'other'
--   age_min, age_max      inclusive
--   signed_up_after/before  dates (IST-agnostic, compared to created_at)
--   booking_activity      'any' | 'never_booked' | 'has_booked'
--   inactive_days         last confirmed/completed booking is older than N days
--                         (customers who never booked do NOT match)
--   booked_salon_ids[]    has a confirmed/completed booking at one of these salons
--   booked_category_ids[] ... that included a service in one of these categories
--   favorited_salon_ids[] has favourited one of these salons
--   has_cart_items        true = something in the service cart
--   has_product_orders    true = at least one paid product order
--   user_ids[] / emails[] / phones[]  explicit list (ORed with each other)
-- =====================================================
CREATE OR REPLACE FUNCTION notification_audience(p_filters JSONB)
RETURNS TABLE(user_id UUID)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    WITH f AS (SELECT COALESCE(p_filters, '{}'::jsonb) AS j),
    booked AS (
        SELECT customer_id, max(created_at) AS last_at
        FROM bookings
        WHERE deleted_at IS NULL AND status IN ('confirmed', 'completed')
        GROUP BY customer_id
    )
    SELECT p.id
    FROM profiles p
    CROSS JOIN f
    LEFT JOIN booked b ON b.customer_id = p.id
    WHERE p.user_role = 'customer'
      AND p.is_active
      AND p.deleted_at IS NULL
      AND (NOT (f.j ? 'cities') OR lower(trim(p.city)) IN (
            SELECT lower(trim(x)) FROM jsonb_array_elements_text(f.j->'cities') x))
      AND (NOT (f.j ? 'genders') OR p.gender IN (
            SELECT jsonb_array_elements_text(f.j->'genders')))
      AND (NOT (f.j ? 'age_min') OR p.age >= (f.j->>'age_min')::int)
      AND (NOT (f.j ? 'age_max') OR p.age <= (f.j->>'age_max')::int)
      AND (NOT (f.j ? 'signed_up_after') OR p.created_at >= (f.j->>'signed_up_after')::date)
      AND (NOT (f.j ? 'signed_up_before') OR p.created_at < (f.j->>'signed_up_before')::date + 1)
      AND (COALESCE(f.j->>'booking_activity', 'any') = 'any'
           OR (f.j->>'booking_activity' = 'never_booked' AND b.customer_id IS NULL)
           OR (f.j->>'booking_activity' = 'has_booked' AND b.customer_id IS NOT NULL))
      AND (NOT (f.j ? 'inactive_days')
           OR b.last_at < now() - make_interval(days => (f.j->>'inactive_days')::int))
      AND (NOT (f.j ? 'booked_salon_ids') OR EXISTS (
            SELECT 1 FROM bookings bk
            WHERE bk.customer_id = p.id AND bk.deleted_at IS NULL
              AND bk.status IN ('confirmed', 'completed')
              AND bk.salon_id::text IN (SELECT jsonb_array_elements_text(f.j->'booked_salon_ids'))))
      AND (NOT (f.j ? 'booked_category_ids') OR EXISTS (
            SELECT 1 FROM bookings bk
            CROSS JOIN LATERAL jsonb_array_elements(COALESCE(bk.services, '[]'::jsonb)) s
            JOIN services sv ON sv.id::text = s->>'service_id'
            WHERE bk.customer_id = p.id AND bk.deleted_at IS NULL
              AND bk.status IN ('confirmed', 'completed')
              AND sv.category_id::text IN (SELECT jsonb_array_elements_text(f.j->'booked_category_ids'))))
      AND (NOT (f.j ? 'favorited_salon_ids') OR EXISTS (
            SELECT 1 FROM favorites fv
            WHERE fv.user_id = p.id
              AND fv.salon_id::text IN (SELECT jsonb_array_elements_text(f.j->'favorited_salon_ids'))))
      AND (NOT COALESCE((f.j->>'has_cart_items')::boolean, false) OR EXISTS (
            SELECT 1 FROM cart_items c WHERE c.user_id = p.id))
      AND (NOT COALESCE((f.j->>'has_product_orders')::boolean, false) OR EXISTS (
            SELECT 1 FROM product_orders o WHERE o.user_id = p.id AND o.payment_status = 'completed'))
      AND (NOT (f.j ? 'user_ids' OR f.j ? 'emails' OR f.j ? 'phones')
           OR p.id::text IN (SELECT jsonb_array_elements_text(COALESCE(f.j->'user_ids', '[]'::jsonb)))
           OR lower(p.email) IN (SELECT lower(x) FROM jsonb_array_elements_text(COALESCE(f.j->'emails', '[]'::jsonb)) x)
           OR p.phone IN (SELECT jsonb_array_elements_text(COALESCE(f.j->'phones', '[]'::jsonb))));
$$;

-- ---------- notification_audience_stats ----------
-- matched = inbox rows a send would write; reachable = of those, how many
-- have an active customer-app phone and haven't opted out (push banner).
CREATE OR REPLACE FUNCTION notification_audience_stats(p_filters JSONB)
RETURNS JSONB
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT jsonb_build_object(
        'matched', count(*),
        'reachable', count(*) FILTER (
            WHERE p.marketing_push_opt_in AND EXISTS (
                SELECT 1 FROM device_tokens d
                WHERE d.user_id = p.id AND d.is_active AND d.app = 'customer-app'))
    )
    FROM notification_audience(p_filters) a
    JOIN profiles p ON p.id = a.user_id;
$$;

-- ---------- render_notification_text ----------
-- {first_name} -> first word of full_name; {city} -> city or 'your city'.
CREATE OR REPLACE FUNCTION render_notification_text(p_text TEXT, p_full_name TEXT, p_city TEXT)
RETURNS TEXT
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT replace(
        replace(p_text, '{first_name}',
                COALESCE(NULLIF(split_part(trim(COALESCE(p_full_name, '')), ' ', 1), ''), 'there')),
        '{city}', COALESCE(NULLIF(trim(COALESCE(p_city, '')), ''), 'your city'));
$$;

-- ---------- enqueue_notification_campaign ----------
-- Writes one personalised inbox row per audience member (idempotent: re-running
-- skips existing rows) and records targeted_count. Returns targeted_count.
CREATE OR REPLACE FUNCTION enqueue_notification_campaign(p_campaign_id UUID)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_c notification_campaigns%ROWTYPE;
    v_total INTEGER;
BEGIN
    SELECT * INTO v_c FROM notification_campaigns WHERE id = p_campaign_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'campaign_not_found_%', p_campaign_id;
    END IF;

    INSERT INTO notification_inbox (user_id, campaign_id, kind, type, title, body, image_url, action)
    SELECT p.id, v_c.id, 'marketing', 'campaign',
           render_notification_text(v_c.title, p.full_name, p.city),
           render_notification_text(v_c.body, p.full_name, p.city),
           v_c.image_url, v_c.action
    FROM notification_audience(v_c.filters) a
    JOIN profiles p ON p.id = a.user_id
    ON CONFLICT (campaign_id, user_id) DO NOTHING;

    SELECT count(*) INTO v_total FROM notification_inbox WHERE campaign_id = p_campaign_id;
    UPDATE notification_campaigns SET targeted_count = v_total WHERE id = p_campaign_id;
    RETURN v_total;
END;
$$;

-- ---------- notification_campaign_push_targets ----------
-- One page of a campaign's not-yet-pushed recipients, keyset-paged on inbox id
-- (p_after = last inbox id of the previous page). Recipients who opted out or
-- already hit today's marketing cap (IST day) are skipped. A row per active
-- customer-app phone; a recipient with no phone comes back once with a NULL
-- token so the caller can still advance its cursor. Stop on an empty page.
CREATE OR REPLACE FUNCTION notification_campaign_push_targets(
    p_campaign_id UUID,
    p_after       UUID,
    p_limit       INTEGER,
    p_daily_cap   INTEGER
)
RETURNS TABLE(inbox_id UUID, expo_push_token TEXT, title TEXT, body TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    WITH page AS (
        SELECT i.id, i.user_id, i.title, i.body
        FROM notification_inbox i
        JOIN profiles p ON p.id = i.user_id
        WHERE i.campaign_id = p_campaign_id
          AND i.pushed_at IS NULL
          AND (p_after IS NULL OR i.id > p_after)
          AND p.marketing_push_opt_in
          AND (SELECT count(*) FROM notification_inbox x
               WHERE x.user_id = i.user_id AND x.kind = 'marketing'
                 AND x.pushed_at >= (date_trunc('day', now() AT TIME ZONE 'Asia/Kolkata')
                                     AT TIME ZONE 'Asia/Kolkata')) < p_daily_cap
        ORDER BY i.id
        LIMIT p_limit
    )
    SELECT page.id, d.expo_push_token, page.title, page.body
    FROM page
    LEFT JOIN device_tokens d
           ON d.user_id = page.user_id AND d.is_active AND d.app = 'customer-app'
    ORDER BY page.id;
$$;

-- ---------- mark_notification_opened ----------
-- First tap only: sets opened_at (+ read_at) and bumps the campaign's
-- opened_count in the same transaction. Returns whether this call counted.
CREATE OR REPLACE FUNCTION mark_notification_opened(p_inbox_id UUID, p_user_id UUID)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_campaign UUID;
    v_hit BOOLEAN;
BEGIN
    UPDATE notification_inbox
    SET opened_at = now(), read_at = COALESCE(read_at, now())
    WHERE id = p_inbox_id AND user_id = p_user_id AND opened_at IS NULL
    RETURNING campaign_id INTO v_campaign;
    v_hit := FOUND;

    IF v_hit AND v_campaign IS NOT NULL THEN
        UPDATE notification_campaigns SET opened_count = opened_count + 1 WHERE id = v_campaign;
    END IF;
    RETURN v_hit;
END;
$$;

REVOKE EXECUTE ON FUNCTION notification_audience(JSONB) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION notification_audience(JSONB) TO service_role;
REVOKE EXECUTE ON FUNCTION notification_audience_stats(JSONB) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION notification_audience_stats(JSONB) TO service_role;
REVOKE EXECUTE ON FUNCTION enqueue_notification_campaign(UUID) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION enqueue_notification_campaign(UUID) TO service_role;
REVOKE EXECUTE ON FUNCTION notification_campaign_push_targets(UUID, UUID, INTEGER, INTEGER) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION notification_campaign_push_targets(UUID, UUID, INTEGER, INTEGER) TO service_role;
REVOKE EXECUTE ON FUNCTION mark_notification_opened(UUID, UUID) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION mark_notification_opened(UUID, UUID) TO service_role;

-- ---------- feature flag ----------
-- Admin campaign endpoints + the admin page are gated (docs/FEATURE_FLAGS.md).
-- Starts 'internal': staff can use it, the client's admin sees nothing until
-- it is switched to 'enabled'. The customer inbox/devices/preferences endpoints
-- are NOT gated - booking notifications use them too. ON CONFLICT DO NOTHING so
-- a re-run never turns a paid-for feature back off.
INSERT INTO feature_flags (key, name, description, status) VALUES
    ('push_notifications', 'Push Notifications',
     'Admin-composed push campaigns to the customer app: audience targeting, scheduling, in-app inbox.',
     'internal')
ON CONFLICT (key) DO NOTHING;
