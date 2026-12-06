-- "Your salon is live" push to the relationship manager (Lubist Partner app).
--
-- A salon is publicly listed once it is active, verified (owner finished
-- registration) and fee-paid. Those three flags flip in different places and in
-- different orders (registration link, Razorpay verify, payment webhook, admin
-- toggle), so app/services/rm_notifications.py checks after each of them and
-- claims the salon by setting rm_live_notified_at in one conditional UPDATE
-- (WHERE rm_live_notified_at IS NULL). The RM is told exactly once, even when
-- the verify call and the webhook race, or an admin toggles a salon off and on.
--
-- Backfill: salons that are already live are marked as notified, so the first
-- admin toggle after this ships doesn't announce an old salon as new.

ALTER TABLE salons
    ADD COLUMN IF NOT EXISTS rm_live_notified_at TIMESTAMPTZ;

UPDATE salons
SET rm_live_notified_at = now()
WHERE rm_live_notified_at IS NULL
  AND is_active = true
  AND is_verified = true
  AND registration_fee_paid = true;
