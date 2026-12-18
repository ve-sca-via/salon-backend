---
title: Backend tech debt & open loose ends
area: backend
type: tracker
status: current
updated: 2026-12-18
read_when: Looking for something small to clean up, or before starting an audit — so you don't re-discover what is already known.
related:
  - backend/docs/COUPONS.md
  - backend/docs/PAYMENT_FLOW_AUDIT.md
  - backend/docs/OBSERVABILITY.md
  - backend/docs/rate-limiting-guide.md
  - salon_management_next/docs/BACKLOG.md
tags: [backend, tracker, current, tech-debt]
---

# Backend tech debt & open loose ends

The one list of **known, unfixed** backend issues. When you fix one, delete its line —
history lives in git, not here. Last refreshed against the code on 2026-12-18 (360° audit; F-numbers refer to its backlog).

Feature work and product decisions live in their own docs (linked); this is only debt.

## Open

| Item | Where | Why it's not done |
|---|---|---|
| **Payment incident:** a real payment with the browser closed never reached the `payment.captured` handler — leading theory is Razorpay auto-capture being off (H-4) | [PAYMENT_FLOW_AUDIT.md](PAYMENT_FLOW_AUDIT.md) → *Current status* | Needs the Razorpay dashboard checked |
| Nothing alerts when an expected webhook never arrives: no sweep for `payment_intents` stuck at `created` (F-01) | same; `app/core/tasks.py` | The scheduler loop now exists, so a 10-minute sweep can run there; not built yet |
| CI runs Python **3.13.4**, `runtime.txt` pins **3.11.9** — confirm what DigitalOcean actually runs, then align | `.github/workflows/*.yml`, `runtime.txt` | Unknown which one prod uses |
| Dependabot: `main` shows 23 open alerts until the 2026-12-18 upgrade (python-jose → PyJWT, python-multipart, Jinja2, setuptools, razorpay 2.x) is promoted from `dev`; after it only `pytest < 9.0.3` remains (test-only) | GitHub → Security, `requirements.txt` | pytest 9 needs a pytest-asyncio bump too; separate change |
| `supabase-py` pinned to **2.0.3**; bump to ≥ 2.5.0 then delete the `_isolated_options()` workaround | `requirements.txt`, `app/core/database.py` | Scheduled; see [incident](incidents/2026-09-21_admin_user_not_allowed.md) |
| `RateLimits.FILE_UPLOAD`, `PAYMENT_CREATE`, `READ_HEAVY`, `READ_LIGHT`, `PUBLIC_API` are defined but **applied to no route** | `app/core/rate_limit.py` | Apply or delete |
| Rate limits key on `get_remote_address`. Checked on prod 2026-12-18: app traffic arrives with each user's real IP, but website traffic goes through the Next BFF, so it is keyed on Vercel's server IP and web users who share one share a login/OTP bucket (F-07) | `app/core/rate_limit.py`, Next `api/backend/[...path]/route.ts`, `api/auth/*` | Fix: BFF sends the browser IP in a header signed with a shared secret; key on it when the secret matches |
| Rate-limit storage is in-memory — per-process, resets on deploy | `app/core/rate_limit.py` | Fine at one instance; needs Redis if scaled out |
| `STORAGE_CLIENT_TTL` comment says "before 1-hour token expiry" — the service-role client doesn't expire hourly | `app/core/database.py:162` | Cosmetic |
| Pydantic v2 deprecations: 7× `.dict()`, 36× class-based `Config` | `app/` | Pre-existing; warnings only |
| Unused `GeocodeRequest` / `GeocodeResponse` schema classes | `app/schemas/` | Low value; forward-geocode may come back |
| Two cart subsystems: `/customers/cart` (services) and `/customers/product-cart` (products) | `app/api/customers.py` | Intentional — different checkout flows. Don't merge without a reason |
| Coupon gaps: RLS off on coupon tables, GST-on-discounted-fee unconfirmed, float money math, three missing race/TOCTOU tests | [COUPONS.md](COUPONS.md) → *Still open* | Need product answers / hard to test against live stack |
| Better Stack has no alert on error-rate spikes (only the `/health` uptime monitor) | [OBSERVABILITY.md](OBSERVABILITY.md) | Not set up |
| `GET /vendors/bookings` pages with `.range(offset, offset + limit)` — Supabase ranges are inclusive, so each page returns **limit + 1** rows. The Partner app advances by rows received, so nothing breaks; any client that steps `offset += limit` gets a duplicate per page | `VendorService.get_salon_bookings` (`app/services/vendor_service.py`) | Found 2026-11-12; fix is `offset + limit - 1` plus a client re-check |
| `cancellation_window_hours` and `max_booking_advance_days` are admin-editable and returned by the public salon config, but **no booking or cancel path enforces them** (F-05) | `app/api/salons.py`, `BookingService` | Enforce or remove — needs a product answer |
| Vendor analytics `total_revenue` sums `total_amount` of completed bookings, which includes the convenience fee the platform keeps; admin revenue excludes product sales and still counts fees of cancelled bookings (F-14) | `VendorService.get_analytics`, `AdminService._calculate_revenue` | Needs agreed revenue definitions per stream |
| ~200 synchronous `.execute()` calls still run on the event loop outside `db_exec` (F-22) | `app/services/` | Convert module by module |
| The web vendor Bookings page calls `GET /vendors/bookings` with no `limit`, so it shows only the **50** bookings with the latest `booking_date`; older ones are unreachable there (the Partner app pages through all of them) | `salon_management_next` `bookings-shell.tsx` | Web change, not backend; needs paging or a date-range filter |

## Deliberately not "fixed" (client decisions)

- **Double booking is allowed** — slots are never consumed by existing bookings.
- **Phone auth is India-only** — international numbers are out of scope.
- **Email confirmation is required** — never auto-confirm signups; fix messages, not the rule.

<!-- BEGIN RELATED: generated by backend/scripts/build_docs_hub.py from the header's `related:` -->

---

**Related:** [Coupons & discounts](COUPONS.md) · [Payment flow audit & open payment incident](PAYMENT_FLOW_AUDIT.md) · [Observability (Better Stack logs & uptime)](OBSERVABILITY.md) · [Rate limiting](rate-limiting-guide.md) · [Lubist Web — open work](../../salon_management_next/docs/BACKLOG.md)

**Referenced by:** [Lubist docs hub](DOCS_HUB.md) · [Incident: admin "User not allowed" creating users](incidents/2026-09-21_admin_user_not_allowed.md)

[↑ All docs](DOCS_HUB.md)

<!-- END RELATED -->
