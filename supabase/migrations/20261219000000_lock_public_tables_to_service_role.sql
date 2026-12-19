-- ============================================================================
-- Lock every public table to the backend (service_role) only
-- ============================================================================
--
-- Found 2026-12-19: 20251123000000_disable_rls_for_service_role_architecture
-- turned RLS off on the core tables, but Supabase's default grants still give
-- `anon` and `authenticated` ALL on every public table. The anon key ships in
-- the admin panel's public JavaScript, so anyone could read (and very likely
-- write) profiles, bookings, payments, salons, vendor requests and coupons
-- through the REST API. A count-only probe with the deployed key confirmed
-- prod rows were readable.
--
-- The backend reaches tables only with the service_role key, which bypasses
-- RLS and keeps its own grants, so nothing it does changes. No frontend reads
-- tables directly; the admin panel's realtime "new submission" toasts on
-- vendor_join_requests stop (the pending list still refreshes on its own).
--
-- Safe to re-run.
-- ============================================================================

-- 1. RLS on for every table this migration's role owns (extension tables such
--    as PostGIS's spatial_ref_sys belong to another role and are skipped).
--    With RLS on and no policies, anon/authenticated see nothing even if a
--    grant comes back later.
DO $$
DECLARE
    t record;
BEGIN
    FOR t IN
        SELECT schemaname, tablename
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tableowner = current_user
    LOOP
        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', t.schemaname, t.tablename);
    END LOOP;
END
$$;

-- 2. No table, view or sequence privileges for the client-facing roles.
--    (ALL TABLES includes views, e.g. bookings_with_payments, which would
--    otherwise read through to the locked tables with the owner's rights.)
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;

-- 3. Tables and sequences created later start locked too.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated;

-- 4. The two SECURITY DEFINER functions that were still callable by anyone.
--    (Every other definer function already revokes these in its migration.)
DO $$
DECLARE
    f record;
BEGIN
    FOR f IN
        SELECT p.oid::regprocedure AS sig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname IN ('verify_payment_and_confirm_booking', 'cleanup_old_otp_attempts')
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC, anon, authenticated', f.sig);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO service_role', f.sig);
    END LOOP;
END
$$;
