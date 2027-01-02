-- ============================================================================
-- get_popular_cities: add a centre point per city
-- ============================================================================
--
-- The location picker lists these cities, and picking one searches around its
-- centre. The centre is the median of the salons' pins, so one badly placed pin
-- doesn't drag it. (0, 0) is what approval stores when geocoding fails.
--
-- Also stops counting deleted salons and regular_buyer accounts, which the
-- public listing never shows.
--
-- Adding output columns needs DROP + CREATE. Backward compatible: the argument
-- is unchanged and the running backend ignores the extra columns.
-- ============================================================================

DROP FUNCTION IF EXISTS public.get_popular_cities(integer);

CREATE FUNCTION public.get_popular_cities(result_limit integer DEFAULT 8)
RETURNS TABLE (
    city text,
    salon_count bigint,
    latitude double precision,
    longitude double precision
)
LANGUAGE sql STABLE
AS $$
    SELECT
        lower(trim(s.city)),
        count(*),
        percentile_cont(0.5) WITHIN GROUP (ORDER BY s.latitude::double precision)
            FILTER (WHERE s.latitude <> 0 AND s.longitude <> 0),
        percentile_cont(0.5) WITHIN GROUP (ORDER BY s.longitude::double precision)
            FILTER (WHERE s.latitude <> 0 AND s.longitude <> 0)
    FROM public.salons s
    WHERE s.is_active
      AND s.is_verified
      AND s.registration_fee_paid
      AND s.deleted_at IS NULL
      AND s.salon_type IS DISTINCT FROM 'regular_buyer'
      AND trim(s.city) <> ''
    GROUP BY lower(trim(s.city))
    ORDER BY 2 DESC, 1
    LIMIT result_limit;
$$;

COMMENT ON FUNCTION public.get_popular_cities(integer) IS
    'Top cities by publicly listed salon count, with the median salon position as the centre.';

-- Only the backend calls it.
REVOKE EXECUTE ON FUNCTION public.get_popular_cities(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_popular_cities(integer) TO service_role;
