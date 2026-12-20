"""
Create or update the production log alerts in Better Stack.

    python scripts/betterstack_alerts.py            # show what exists, change nothing
    python scripts/betterstack_alerts.py --apply    # create / update the alerts below
    python scripts/betterstack_alerts.py --replay   # incidents each would have opened in the kept logs

Needs BETTERSTACK_TELEMETRY_TOKEN in .betterstack.env. Each alert is an
exploration (the saved query) plus one alert on it, matched by name, so
re-running updates them in place. See docs/OBSERVABILITY.md.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://telemetry.betterstack.com"
SOURCE = "source:1751804:logs"
ENV_FILE = Path(__file__).resolve().parent.parent / ".betterstack.env"

# Better Stack keeps the app's own JSON under `message_json`. The top level only
# has the syslog wrapper, so JSONExtractString(raw, 'logger') is always empty.
LEVEL = "JSONExtractString(raw, 'message_json', 'level')"
LOGGER = "JSONExtractString(raw, 'message_json', 'logger')"
PATH = "JSONExtractString(raw, 'message_json', 'path')"
STATUS = "JSONExtractInt(raw, 'message_json', 'status_code')"
# One line per failed request: a 5xx response, or an exception that escaped.
FAILED_REQUEST = (
    f"{LOGGER} = 'app.core.middleware' AND "
    f"({STATUS} >= 500 OR {LEVEL} = 'ERROR')"
)
MESSAGE = "JSONExtractString(raw, 'message_json', 'message')"
DURATION_MS = "JSONExtractFloat(raw, 'message_json', 'duration_ms')"
IS_ERROR = f"{LEVEL} IN ('ERROR', 'CRITICAL')"
PHONE_LOGIN = f"{PATH} LIKE '/api/v1/auth/login/phone%'"
PAYMENT_LOGGERS = ", ".join(f"'{name}'" for name in (
    "app.api.payments", "app.api.webhooks", "app.services.payment",
    "app.services.payment_intent_service", "app.services.payment_reconciliation",
    "app.services.payment_service", "app.services.product_order_service",
    "app.services.webhook_service",
))

# `above`: fires when more than this many matching lines land in `window` seconds.
# `silent`: fires when no line at all lands in `window` seconds.
ALERTS = [
    {
        # The uptime monitor's /health checks log a line every few minutes, so a
        # quiet half hour means the logs stopped, and the alerts below are blind.
        "name": "Lubist: no logs arriving",
        "where": "1 = 1",
        "silent": True, "window": 1800, "paused": False,
        "cause": "No production logs for 30 minutes, so the payment and server error alerts cannot fire. "
                 "Check that the API is up, then the log forwarding on DigitalOcean. A redeploy restored "
                 "it on 19 Dec 2026.",
    },
    {
        "name": "Lubist: payment error",
        "where": f"{IS_ERROR} AND {LOGGER} IN ({PAYMENT_LOGGERS})",
        "above": 0, "window": 300, "paused": False,
        "cause": "The backend logged a payment error. A customer may have paid without getting "
                 "a booking or order. Search the logs for level ERROR and logger payment or webhook.",
    },
    {
        "name": "Lubist: server errors",
        "where": f"{FAILED_REQUEST} AND NOT ({PHONE_LOGIN})",
        "above": 2, "window": 600, "paused": False,
        "cause": "More than 2 API requests failed with a server error within 10 minutes. "
                 "Run: python scripts/betterstack_query.py --endpoints --hours 1",
    },
    {
        "name": "Lubist: salon onboarding failure",
        "where": f"{IS_ERROR} AND ({LOGGER} = 'app.services.vendor_approval_service' "
                 f"OR ({LOGGER} = 'app.services.rm_service' AND {MESSAGE} LIKE 'Failed to create vendor request%') "
                 # The owner's own step: opening the emailed link and setting a password.
                 f"OR ({LOGGER} = 'app.services.vendor_service' AND ({MESSAGE} LIKE 'Auth user creation failed%' "
                 f"OR {MESSAGE} LIKE 'Vendor profile creation failed%' OR {MESSAGE} LIKE 'Vendor-salon linking failed%')))",
        "above": 0, "window": 300, "paused": False,
        "cause": "An RM submission, a salon or buyer approval, or an owner's registration failed. The salon may be missing, "
                 "have no map location, or not have received its registration email. Check the request in "
                 "the admin panel, then search the logs for vendor_approval_service.",
    },
    {
        # "Failed to send" is logged once the retries are used up, so a send that
        # works on the second try stays quiet.
        "name": "Lubist: email not sent",
        "where": f"{IS_ERROR} AND (({LOGGER} = 'app.services.email' AND {MESSAGE} LIKE 'Failed to send%') "
                 f"OR {LOGGER} = 'app.services.email_webhook_service')",
        "above": 0, "window": 300, "paused": False,
        "cause": "An email was given up on after retries, or it bounced. Search the logs for 'Failed to send' or "
                 "'Email bounced' to see who missed what. If several fail, check the Resend account and API key.",
    },
    {
        # The sweep logs recovered payments, and missing Razorpay credentials, as
        # WARNING. What it could not complete is ERROR: the payment error alert.
        "name": "Lubist: payment rescued by the sweep",
        "where": f"{LEVEL} = 'WARNING' AND {LOGGER} = 'app.services.payment_reconciliation'",
        "above": 0, "window": 300, "paused": False,
        "cause": "The payment sweep had to step in. Either it completed a payment that the browser and the "
                 "Razorpay webhook both missed (the customer is fine; check webhook deliveries in Razorpay), "
                 "or it has no Razorpay credentials. Search the logs for 'Payment sweep'.",
    },
    {
        "name": "Lubist: background job failure",
        "where": f"{IS_ERROR} AND {LOGGER} IN ('app.core.tasks', 'app.services.notification_service')",
        "above": 0, "window": 300, "paused": False,
        "cause": "A background job failed: booking reminders, push campaigns, the payment sweep or token "
                 "cleanup. Search the logs for logger app.core.tasks or notification_service.",
    },
    {
        "name": "Lubist: app crash",
        "where": f"{IS_ERROR} AND {LOGGER} = 'app.api.client_errors'",
        "above": 0, "window": 300, "paused": False,
        "cause": "The website, admin panel or a mobile app crashed for a user. Search the logs for logger "
                 "app.api.client_errors: the message names the app and page, client_stack has the details.",
    },
    {
        "name": "Lubist: slow app",
        "where": f"{LOGGER} = 'app.core.middleware' AND {DURATION_MS} >= 2000",
        "above": 5, "window": 600, "paused": False,
        "cause": "More than 5 API requests took 2 seconds or longer within 10 minutes. Check DigitalOcean CPU "
                 "and memory, then Supabase, and look for one slow endpoint in the logs (duration_ms).",
    },
    {
        # Paused: the MessageCentral subscription is lapsed, so this would fire
        # on every attempt. Set paused to False once phone login works again.
        "name": "Lubist: phone login failing",
        "where": f"{FAILED_REQUEST} AND {PHONE_LOGIN}",
        "above": 2, "window": 600, "paused": True,
        "cause": "Phone OTP login is failing. Check the MessageCentral subscription and credentials.",
    },
]


def token() -> str:
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "BETTERSTACK_TELEMETRY_TOKEN" and value.strip():
            return value.strip().strip("\"'")
    sys.exit(f"BETTERSTACK_TELEMETRY_TOKEN is missing from {ENV_FILE}")


def call(method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token()}", "Content-Type": "application/json",
                 "User-Agent": "betterstack-alerts"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:600]
        if exc.code == 422 and "returned no data" in detail:  # a replay with no matching lines
            return {"totals": {"incidents": 0}, "incidents": [], "series": []}
        sys.exit(f"{method} {path} -> HTTP {exc.code}: {detail}")


def by_name(path: str) -> dict[str, dict]:
    found, page = {}, 1
    while True:
        data = call("GET", f"{path}?page={page}")
        found.update({row["attributes"]["name"]: row for row in data["data"]})
        if not data.get("pagination", {}).get("next"):
            return found
        page += 1


def exploration_body(spec: dict) -> dict:
    return {
        "name": spec["name"],
        "chart": {"chart_type": "line_chart", "settings": {"treat_missing_values": "zero"}},
        "queries": [{
            "query_type": "sql_expression",
            "source_variable": SOURCE,
            "sql_query": (
                # Distinct, because most lines are stored twice. `raw` holds the
                # microsecond timestamp, so separate events never look the same.
                "SELECT {{time}} AS time, uniqExact(raw) AS value FROM {{source}} "
                "WHERE dt BETWEEN {{start_time}} AND {{end_time}} "
                f"AND {spec['where']} GROUP BY time"
            ),
        }],
    }


def rule(spec: dict) -> dict:
    silent = spec.get("silent", False)
    return {
        "alert_type": "threshold",
        "operator": "lower_than" if silent else "higher_than",
        "value": 1 if silent else spec["above"],
        "query_period": spec["window"], "aggregation_interval": spec["window"],
        # Better Stack refuses a 30-minute window checked more often than this.
        "check_period": 300 if silent else 60, "confirmation_period": 0, "recovery_period": 600,
        # A query with no rows never fires under treat_as_zero, not even "below 1".
        "on_missing_data": "start_incident" if silent else "treat_as_zero",
    }


def replay(exploration_id: str, spec: dict, days: int = 3) -> dict:
    now = datetime.now(timezone.utc)
    return call("POST", "/api/v6/alerts/preview", {
        "exploration_id": exploration_id, **rule(spec),
        "start_time": (now - timedelta(days=days)).isoformat(timespec="seconds"),
        "end_time": now.isoformat(timespec="seconds"),
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="create or update the alerts")
    parser.add_argument("--replay", action="store_true", help="replay each alert over the last 3 days")
    args = parser.parse_args()

    explorations, alerts = by_name("/api/v5/explorations"), by_name("/api/v6/alerts")
    for spec in ALERTS:
        name = spec["name"]
        exploration, alert = explorations.get(name), alerts.get(name)
        if args.apply:
            body = exploration_body(spec)
            exploration = (
                call("PATCH", f"/api/v5/explorations/{exploration['id']}", body) if exploration
                else call("POST", "/api/v5/explorations", body)
            )["data"]
            body = {**rule(spec), "name": name, "paused": spec["paused"], "source_variable": SOURCE,
                    "email": True, "incident_name": name, "incident_cause": spec["cause"]}
            alert = (
                call("PATCH", f"/api/v6/alerts/{alert['id']}", body) if alert
                else call("POST", "/api/v6/alerts", {**body, "exploration_id": exploration["id"]})
            )["data"]
        if not alert:
            print(f"{name}: not set up (run with --apply)")
            continue
        info = alert["attributes"]
        print(f"{name}: {'paused' if info['paused'] else 'active'}, "
              f"{info['operator'].replace('_', ' ')} {info['value']:g} "
              f"in {info['query_period'] // 60} min, email {'on' if info.get('email') else 'off'}")
        if args.replay and exploration:
            report = replay(exploration["id"], spec)
            print(f"  last 3 days: {report['totals']['incidents']} incident(s) "
                  f"{[i['started_at'] for i in report['incidents'][:5]]}")


if __name__ == "__main__":
    main()
