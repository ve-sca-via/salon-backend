-- Customer appointment reminders (docs/NOTIFICATIONS_FEATURE_PLAN.md, phase 4).
--
-- The notification scheduler reminds the customer BOOKING_REMINDER_LEAD_MINUTES
-- (120) before a confirmed booking's earliest slot. It claims each booking by
-- setting reminder_sent_at in one conditional UPDATE (WHERE reminder_sent_at IS
-- NULL), so a booking is reminded once even with several server instances.
--
-- Additive and nullable: existing rows stay NULL. Past bookings are never
-- reminded because the sweep only reads today's and tomorrow's dates.

ALTER TABLE bookings
    ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ;

-- The sweep's read: confirmed, not yet reminded, today or tomorrow.
CREATE INDEX IF NOT EXISTS idx_bookings_reminder_due
    ON bookings(booking_date)
    WHERE status = 'confirmed' AND reminder_sent_at IS NULL;
