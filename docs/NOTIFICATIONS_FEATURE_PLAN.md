---
title: Push notifications — plan
area: backend
type: plan
status: current
updated: 2026-11-28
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

**Where things stand (2026-11-28)**

| Piece | State |
|---|---|
| Vendor new-booking / cancellation push (Partner app) | Built, device-tested |
| Campaigns, audience targeting, scheduler, inbox API (backend) | Built on `dev`, 1155 tests pass; migration `20261128000000` **not applied anywhere** |
| Customer app push + inbox screen | Planned (phase 2) |
| Admin panel Notifications page | Planned (phase 3) |
| Customer transactional pushes | Planned (phase 4); `NotificationService.notify_user` is ready for it |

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

Admin (`require_admin`):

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

### Code

| | |
|---|---|
| Service | `app/services/notification_service.py` (`NotificationService`: campaigns, `run_send`, `notify_user`, inbox, preferences) |
| Scheduler | `notification_scheduler_task` in `app/core/tasks.py`, started by the app lifespan; sweeps every `NOTIFICATION_SCHEDULER_INTERVAL_SECONDS` (60) |
| Schemas | `app/schemas/request/notification.py`, `app/schemas/response/notification.py` |
| Config | `NOTIFICATION_SCHEDULER_ENABLED`, `..._INTERVAL_SECONDS`, `NOTIFICATION_DAILY_MARKETING_CAP`, `NOTIFICATION_QUIET_HOURS_START/END` (all defaulted) |
| Tests | `tests/test_notification_campaigns_mocked.py`, `tests/test_push_mocked.py` |

### Known limits

- A server crash mid-send leaves the campaign `sending`. Nothing resumes it yet; the
  enqueue and the `pushed_at` filter make a re-run safe, so a "resume" action is cheap to add.
- `reachable` in the preview doesn't apply the daily cap, so the actual push count can be lower.
- No delivery-receipt polling: "pushed" means Expo accepted it, not that the phone showed it.
- Sends run in the web process (a background task / the scheduler loop). Fine for our
  audience size; a very large list would want a worker.

---

## Planned

### Phase 2 — Customer app (`lubist_mobile_application`)

- Firebase: a separate **Lubist** project with the customer Android app → `google-services.json`
  (committed) + FCM V1 service-account key uploaded to the customer EAS project (secret).
- `expo-notifications` + `expo-device`, plugin in `app.json`, Android channels `offers`
  ("Offers & promotions") and `bookings` ("Bookings & orders").
- Ask for notification permission after the first booking (or from the inbox screen), not
  on first launch; Android 13+ needs the runtime prompt.
- Register the token with `app: "customer-app"` on sign-in; unregister on sign-out (copy the
  Partner app's `pushService.ts` / `usePushNotifications.ts`).
- Tap handling from foreground, background and killed state → route `data.action`; call
  `/inbox/{id}/opened`.
- Inbox screen + bell with unread badge on the home header; "Offers & promotions" switch in
  profile settings.
- Regenerate the OpenAPI types. **Native change → new build (version bump to 1.1.0) and a
  Play update; not OTA-able.**

### Phase 3 — Admin panel (`salon-admin-panel`)

- `src/services/api/notificationApi.js` (RTK Query, like `bannerApi.js`), page
  `src/pages/Notifications.jsx` (like `Banners.jsx`), route + Sidebar entry.
- Campaign list with status badges and targeted / pushed / opened counts.
- Composer: title, body (with `{first_name}` / `{city}` hints and character limits), image
  upload (Cloudinary), tap action picker, live phone preview.
- Audience builder with the live matched / reachable count; salon and category pickers.
- Send now / schedule (blocked in quiet hours), test send to an email, confirm dialog with
  the count, duplicate, unschedule.

### Phase 4 — Customer transactional notifications

Via `NotificationService.notify_user` (inbox row + push on `bookings` channel, never raises):
booking confirmed, booking cancelled by the salon, appointment reminder 2 h before (needs
a reminder sweep in the scheduler), product order shipped / delivered (delivery webhook),
refund processed.

### Phase 5 — Later

Saved segments, receipt polling, "resume stuck send", A/B variants, admin-editable
transactional templates, iOS (Apple Developer account + APNs key).

### Go-live order

1. Apply `20261128000000` to staging, then prod with the backend promotion (MIGRATION_SAFETY.md).
   Check first that `20261113000000` (device_tokens) is on prod — this migration's
   functions reference it.
2. Deploy the backend (scheduler starts with it).
3. Ship the admin page; send test campaigns to staff phones on staging.
4. Customer app build with push → Play.

<!-- BEGIN RELATED: generated by backend/scripts/build_docs_hub.py from the header's `related:` -->

---

**Related:** [Database migrations — workflow & safety](MIGRATION_SAFETY.md) · [Partial updates (edit forms)](PARTIAL_UPDATES.md) · [Home banner (carousel) API](BANNER_API.md) · [Lubist Partner (vendor app) — README](../../lubist_vendor_application/README.md)

**Referenced by:** [Insylo AI WhatsApp API (vendor reference)](insyloai_api_docs.md)

[↑ All docs](DOCS_HUB.md)

<!-- END RELATED -->
