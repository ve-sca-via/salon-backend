---
title: Push notifications — plan
area: backend
type: plan
status: current
updated: 2026-12-06
read_when: Working on push notifications, notification campaigns, the in-app inbox, or booking/order notifications in either mobile app.
related:
  - backend/docs/MIGRATION_SAFETY.md
  - backend/docs/PARTIAL_UPDATES.md
  - backend/docs/BANNER_API.md
  - lubist_vendor_application/README.md
tags: [backend, mobile, partner, admin, plan, current, notifications]
---

# Push notifications

Two things share one pipeline:

- **Campaigns** — the client writes a notification in the admin panel, picks an audience
  with filters, and sends it now or schedules it. It reaches **customer-app** users.
- **Transactional** — fired by backend events (booking confirmed, order shipped, ...).

Every notification is written to the user's **in-app inbox**; the push banner is on top
of that. A user with push off, or with no phone registered, still sees it in the app.

```
Admin panel ──► notification_campaigns (draft / scheduled)
                       │  send now, or the scheduler when due
                       ▼
        notification_audience(filters) ──► customer ids
                       │
          ┌────────────┴─────────────┐
          ▼                          ▼
 notification_inbox rows       Expo Push API ─► FCM ─► 📱 banner
 (bell badge, history)         (customer-app phones, opted in, under the daily cap)
```

Delivery is **Expo Push** (one HTTP API over FCM/APNs, free). No third-party dashboard:
compose, targeting, storage and sending all live in our stack.

**Where things stand (2026-11-29)**

| Piece | State |
|---|---|
| Vendor new-booking / cancellation push (Partner app) | Built, device-tested |
| Campaigns, audience targeting, scheduler, inbox API (backend) | Built on `dev`, 1189 tests pass; migration `20261128000000` **not applied anywhere** |
| Customer app push, inbox, bell, opt-out (phase 2) | Built on customer-app branch `feat/push-notifications` (version 1.1.0); Firebase + FCM key in place; never run on a device |
| Admin panel Notifications page (phase 3) | Built on admin `dev`, gated by `push_notifications`; 202 admin tests pass |
| Customer transactional pushes | Built (phase 4): booking confirmed / cancelled / reminder, order shipped / delivered / cancelled / refunded; reminder migration not applied |
| RM pushes (Partner app): request approved / rejected / salon live | Built on `dev` 2026-12-06, mocked tests pass; migration `20261206000000` **not applied anywhere**; never run on a device |

---

## Built: vendor booking push (Partner app)

Banner on the vendor's phone when a customer books (or cancels) at their salon.

**Flow:** customer books -> `BookingService.create_booking` queues
`_send_booking_created_emails` (after the response) -> `_push_new_booking_to_vendor` ->
`PushService.send_to_user(salon.vendor_id)` -> Expo -> FCM -> banner. Cancellation goes
through `_send_cancellation_emails`. Payload `data`: `{ type: "booking", booking_id,
booking_number }`. A push failure is logged and swallowed; it can never fail a booking.

| Piece | Where |
|---|---|
| Table | `supabase/migrations/20261113000000_create_device_tokens.sql` — `device_tokens` (user_id, unique expo_push_token, platform, `app` = `partner-app` / `customer-app`, is_active) |
| Endpoints | `POST /notifications/devices` (register / move token to the signed-in user), `DELETE /notifications/devices` (own token only) |
| Sending | `app/services/push_service.py`: `send_to_user` and `send_messages` (chunks of 100, `priority: high`); a `DeviceNotRegistered` token is set inactive. Receipts are not polled. Optional `EXPO_ACCESS_TOKEN`. |
| Account deletion | `auth_service` deletes the user's tokens and inbox rows when it anonymises the profile |
| Partner app | `src/services/notifications/pushService.ts`, `usePushNotifications.ts`, `navigation/navigationRef.ts`; channel `bookings`; Firebase project `lubist-partner`, FCM V1 key in EAS |

Device check without a booking: `python scripts/send_test_push.py` (`--list` shows
registered phones).

---

## Built: relationship-manager pushes (Partner app)

RMs use the Partner app (`relationship_manager` is in `PARTNER_APP_ROLES`). They get a
banner for three events on their own join requests. Code: `app/services/rm_notifications.py`
(`RMNotifications`); every method logs and swallows errors, so a push never breaks the
approval, rejection or payment that triggered it.

| Event | Fired from | Copy |
|---|---|---|
| Approved | `VendorApprovalService.send_approval_notifications` (not for `vendor_only` re-sends) | "Approved: <name>" + points earned (`rm_score`) and next step |
| Rejected | `VendorApprovalService.reject_vendor_request`, after the email | "Sent back: <name>" + reason (cut to 140 chars) |
| Salon live | `salon_live_if_ready(salon_id)` | "<name> is live on Lubist" (buyer requests get different wording) |

**Salon live** means `is_active`, `is_verified` and `registration_fee_paid` are all true. Those
flags flip in several places (`link_vendor_to_salon`, `process_vendor_payment`, the payment
service's `_finish_vendor_registration`, and admin `update_salon` when it touches one of
`LIVE_FLAGS`), so each calls `salon_live_if_ready`. It claims the push with one conditional
UPDATE that sets `salons.rm_live_notified_at` only where all three flags are true and the
column is still null; only the caller that wins the claim sends. Webhook and verify racing,
or an admin toggling flags off and on, can't send it twice. Salons with no RM join request
are skipped.

**Migration** `20261206000000_add_salon_rm_live_notified_at.sql` adds the column and stamps
salons that are already live, so turning this on doesn't notify about old salons. Apply
before deploying the code (the claim UPDATE fails without the column, and the push is
skipped - logged, not raised).

**Payload:** `{type: "vendor_request", request_id, status: "approved" | "rejected" | "live"}`,
Android channel `submissions`. The app opens the submission on tap and refetches every `['rm']`
query when one arrives. Tests: `tests/test_rm_notifications_mocked.py`.

---

## Built: campaigns, targeting, inbox (backend, phase 1)

### Data — `supabase/migrations/20261128000000_create_notification_campaigns.sql`

Additive only (two tables, one defaulted column, functions), so safe to ship with the code.

- **`notification_campaigns`** — title (≤65), body (≤240), image_url, `action` jsonb (tap
  target), `filters` jsonb, `status` (`draft` → `scheduled` → `sending` → `sent` / `failed`),
  scheduled_at, sent_at, `targeted_count`, `pushed_count`, `failed_count`, `opened_count`,
  last_error, created_by.
- **`notification_inbox`** — one row per notification per user: user_id, campaign_id (NULL
  for transactional), kind (`marketing` / `transactional`), type, title/body (already
  personalised), image_url, action, `pushed_at`, `read_at`, `opened_at`. Unique on
  (campaign_id, user_id), so enqueueing twice can't double-write.
- **`profiles.marketing_push_opt_in`** (default true) — the app's "Offers & promotions"
  switch. Transactional pushes ignore it.

SQL functions (service_role only, revoked from anon/authenticated):

| Function | Does |
|---|---|
| `notification_audience(filters)` | the audience → user ids (see filters below) |
| `notification_audience_stats(filters)` | `{matched, reachable}` for the admin's live count |
| `enqueue_notification_campaign(id)` | writes personalised inbox rows, sets targeted_count |
| `notification_campaign_push_targets(id, after, limit, cap)` | one keyset page of recipients × customer-app phones, skipping opted-out and capped users |
| `mark_notification_opened(inbox_id, user_id)` | first tap only: opened_at + read_at, bumps opened_count |
| `render_notification_text` | `{first_name}` → first word of full_name (or "there"), `{city}` → city (or "your city") |

These were run against a scratch Postgres 18 with seeded data: every filter, the
personalisation, idempotent enqueue, opt-out, daily cap, partner-app tokens excluded,
open counted once, and the grants. Mocked Python tests replace them with Python stand-ins.

### Audience filters (`AudienceFilters` ↔ `notification_audience`)

Always: active, non-deleted **customers** only. Every filter is optional; set filters are ANDed.
Empty lists and `false` booleans are dropped (they mean "don't filter").

| Key | Matches |
|---|---|
| `cities[]` | `profiles.city`, case/space-insensitive |
| `genders[]` | male / female / other |
| `age_min`, `age_max` | inclusive |
| `signed_up_after`, `signed_up_before` | dates |
| `booking_activity` | `never_booked` / `has_booked` (confirmed or completed bookings) |
| `inactive_days` | last booking older than N days — never-bookers don't match (win-back) |
| `booked_salon_ids[]` | booked at one of these salons |
| `booked_category_ids[]` | booked a service in one of these categories (via `bookings.services[].service_id`) |
| `favorited_salon_ids[]` | favourited one of these salons |
| `has_cart_items` | something in the service cart (abandoned cart) |
| `has_product_orders` | at least one paid (`payment_status = 'completed'`) product order |
| `user_ids[]`, `emails[]`, `phones[]` | explicit list; ORed with each other. Phones accept 10-digit / +91 / 0-prefixed and are stored as +91… |

### Rules

- **Feature-gated.** The admin campaign routes and page sit behind the `push_notifications`
  flag (docs/FEATURE_FLAGS.md), registered by the same migration at `internal`: staff with
  `is_internal` can use it; the client's admin gets 404 until the flag is set to `enabled`.
  Customer routes (devices, inbox, preferences) are never gated.
- **Claiming is atomic.** Send-now and the scheduler both move a campaign to `sending` with
  one conditional UPDATE (`WHERE status IN (...)`), so a double-click or two server
  instances can't send it twice. Wrong-status actions return **409** `CAMPAIGN_STATE`.
- **Quiet hours:** no marketing send or schedule time between 22:00 and 08:00 IST (400).
- **Daily cap:** at most `NOTIFICATION_DAILY_MARKETING_CAP` (2) marketing pushes per user per
  IST day. A capped user still gets the inbox row, just no banner.
- **Scheduling:** at least 1 minute and at most 90 days ahead; timezone-aware timestamps only.
- **Editing / deleting:** only `draft` and `scheduled` can be edited; only `draft` deleted
  (unschedule first). `PUT` follows the partial-update contract (blank = untouched,
  `image_url: null` clears).
- **Test send** pushes the campaign, personalised for one account (by email), to that
  account's customer-app phones. It writes no inbox row and doesn't change status.
- **Failures** never raise out of `run_send`; the campaign ends `failed` with `last_error`.
- **Android channels:** campaigns use `offers`, transactional uses `bookings`. The customer
  app must create both (phase 2).

### Push payload `data` (what the app reads on tap)

```json
{ "type": "campaign" | "campaign_test" | "<transactional type>",
  "inbox_id": "uuid | null",
  "campaign_id": "uuid | null",
  "action": { "type": "home|offers|salon|product|booking|order|search|url",
              "id": "uuid|null", "url": "https://...|null", "query": "text|null" } }
```

A campaign's `image_url` goes out as Expo `richContent: {"image": url}` (send and test send).
Android shows it as the expanded big picture with no app change; iOS would need a
Notification Service Extension. Transactional pushes carry no image.

`action.id` is required for salon/product/booking/order, `query` for search, and `url` must
be https. Only types the customer app can route are allowed (there is no public lookup that
turns a service or category id into a screen). An app build that doesn't know a type opens
the inbox instead.

### Endpoints — `app/api/notifications.py`

Customer (own rows only):

| Method | Path | |
|---|---|---|
| GET | `/notifications/inbox?limit=&before=` | newest first + `unread_count`; pass `next_before` for the next page |
| GET | `/notifications/inbox/unread-count` | bell badge |
| POST | `/notifications/inbox/read-all` | |
| POST | `/notifications/inbox/{id}/read` | idempotent |
| POST | `/notifications/inbox/{id}/opened` | on tap (push or list); counts once, also marks read |
| GET / PUT | `/notifications/preferences` | `marketing_push_opt_in` |

Admin (`require_admin` + `push_notifications` flag, else 404):

| Method | Path | |
|---|---|---|
| POST | `/notifications/admin/audience/preview` | `{filters}` → `{matched, reachable}` |
| GET | `/notifications/admin/campaigns?page=&page_size=&status=` | |
| POST | `/notifications/admin/campaigns` | create draft |
| GET / PUT / DELETE | `/notifications/admin/campaigns/{id}` | |
| POST | `/notifications/admin/campaigns/{id}/send` | 202 `sending`; work runs after the response — poll for `sent` / `failed` |
| POST | `/notifications/admin/campaigns/{id}/schedule` | `{scheduled_at}` |
| POST | `/notifications/admin/campaigns/{id}/unschedule` | back to draft |
| POST | `/notifications/admin/campaigns/{id}/test` | `{email}` |
| POST | `/upload/cloudinary-notification-image` | campaign image (Cloudinary `notifications/`), same gate |

### Code

| | |
|---|---|
| Service | `app/services/notification_service.py` (`NotificationService`: campaigns, `run_send`, `notify_user`, inbox, preferences) |
| Scheduler | `notification_scheduler_task` in `app/core/tasks.py`, started by the app lifespan; sweeps every `NOTIFICATION_SCHEDULER_INTERVAL_SECONDS` (60) |
| Schemas | `app/schemas/request/notification.py`, `app/schemas/response/notification.py` |
| Config | `NOTIFICATION_SCHEDULER_ENABLED`, `..._INTERVAL_SECONDS`, `NOTIFICATION_DAILY_MARKETING_CAP`, `NOTIFICATION_QUIET_HOURS_START/END`, `BOOKING_REMINDER_LEAD_MINUTES` (all defaulted) |
| Tests | `tests/test_notification_campaigns_mocked.py`, `tests/test_push_mocked.py` |

### Known limits

- A server crash mid-send leaves the campaign `sending`. Nothing resumes it yet; the
  enqueue and the `pushed_at` filter make a re-run safe, so a "resume" action is cheap to add.
- `reachable` in the preview doesn't apply the daily cap, so the actual push count can be lower.
- No delivery-receipt polling: "pushed" means Expo accepted it, not that the phone showed it.
- Sends run in the web process (a background task / the scheduler loop). Fine for our
  audience size; a very large list would want a worker.

## Built: customer transactional notifications (phase 4)

All wording and triggers live in `app/services/customer_notifications.py`
(`CustomerNotifications`). Each event writes a `transactional` inbox row and pushes on the
`bookings` channel via `notify_user`, ignoring the marketing opt-out and quiet hours. A
failure is logged and never fails the change that triggered it.

| type | when | tap |
|---|---|---|
| `booking_confirmed` | a paid booking is created (`BookingService.create_booking`, after the response), or a vendor moves a booking `pending` → `confirmed` | Bookings tab |
| `booking_cancelled` | the booking is cancelled by someone other than its customer (an admin; vendors can't cancel). A customer's own cancel sends nothing | Bookings tab |
| `booking_reminder` | `BOOKING_REMINDER_LEAD_MINUTES` (120) before the earliest slot of a confirmed booking | Bookings tab |
| `order_shipped` / `order_delivered` | the order changes to that status (`ProductOrderService.update_order_status`: admin panel or courier webhook). Repeats of the same status are no-ops, so in_transit / out_for_delivery don't re-notify | Order detail |
| `order_cancelled` | a **paid** order is cancelled (says a refund follows). Unpaid cancellations send nothing | Order detail |
| `order_refunded` | admin marks the order refunded (`mark_refunded`), once | Order detail |

**Reminders** run in the same scheduler loop as campaigns (their own try, so one can't stop
the other). Each sweep reads confirmed, not-yet-reminded bookings dated today or tomorrow
(IST) and claims each one with a conditional UPDATE on `bookings.reminder_sent_at IS NULL`
(migration `20261129000000_add_booking_reminder_sent_at.sql`). That makes it once-only even
with several instances. A booking made inside the 2-hour window gets no reminder because its
confirmation just arrived. Several slots → the earliest counts.

Order notifications go to the order's `user_id`. Only customers have an inbox screen. A
vendor or regular buyer ordering from the Partner app gets an inbox row but no push (the
lookup is customer-app tokens only).

Tests: `tests/test_customer_notifications_mocked.py`, plus hook checks in
`test_product_order_mocked.py`, `test_booking_mocked.py`, `test_vendor_mocked.py`, and the
checkout round-trip budget in `test_customer_mocked.py`.

---

## Planned

### Phase 2 — Customer app (`lubist_mobile_application`, branch `feat/push-notifications`)

Built; how it works is in that repo's README ("Push notifications") and the one-time release
steps in its docs/RELEASING.md. Still needed before it can run on a phone:

- Firebase project `lubist-b3f11` is set up: `google-services.json` is in the repo and the
  FCM V1 key is on the customer EAS project.
- Preview build → device test (open / background / killed; tap routing; bell; opt-out).
- Merge to `main`, then a store build. Native change: Play update, not OTA.

### Phase 3 — Admin panel (`salon-admin-panel`) — built

Sidebar **Notifications** (`/notifications`), hidden and 404 until the `push_notifications`
flag is `enabled` (internal staff see it while it's `internal`).

| | |
|---|---|
| Page | `src/pages/Notifications.jsx` — list with status filter, per-status actions (edit, test, schedule, send now, unschedule, duplicate, delete), inbox / pushed / opened counts, polls while a send runs |
| Editor | `src/components/notifications/CampaignEditor.jsx` — title/message with `{first_name}` `{city}` buttons and limits, image upload, tap target (home, offers, salon, product, search, https link), live phone preview |
| Audience | `AudienceBuilder.jsx` + `audienceFilters.js` (form ⇄ API filters, plain-words summary) with the live matched / reachable count |
| API | `src/services/api/notificationApi.js` (RTK Query, not persisted) |
| Tests | `notificationApi.test.jsx`, `audienceFilters.test.js`, `Notifications.test.jsx` |

Send now asks for confirmation with the audience count and is disabled in quiet hours (the
page computes IST itself, independent of the browser timezone). Test send goes to a
customer account's phones by email.

### Phase 5 — Later

Saved segments, receipt polling, "resume stuck send", A/B variants, admin-editable
transactional templates, iOS (Apple Developer account + APNs key).

### Go-live order

0. Decide when the client gets campaigns: the flag starts `internal`; flip it to `enabled`
   on the Feature Flags page when they should see the Notifications page.
1. Apply `20261128000000` and `20261129000000` (booking reminders) to staging, then prod
   with the backend promotion (MIGRATION_SAFETY.md). Check first that `20261113000000`
   (device_tokens) is on prod — the first one's functions reference it. Without them
   the scheduler logs an error every sweep.
2. Deploy the backend (scheduler starts with it).
3. Ship the admin page; send test campaigns to staff phones on staging.
4. Customer app build with push → Play.

<!-- BEGIN RELATED: generated by backend/scripts/build_docs_hub.py from the header's `related:` -->

---

**Related:** [Database migrations — workflow & safety](MIGRATION_SAFETY.md) · [Partial updates (edit forms)](PARTIAL_UPDATES.md) · [Banners and service tiles API](BANNER_API.md) · [Lubist Partner (vendor app) — README](../../lubist_vendor_application/README.md)

**Referenced by:** [Insylo AI WhatsApp API (vendor reference)](insyloai_api_docs.md)

[↑ All docs](DOCS_HUB.md)

<!-- END RELATED -->
