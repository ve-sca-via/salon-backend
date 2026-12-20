"""
Crash reports from the website, admin panel and mobile apps.

Public, because a crash can happen before login. Nothing is stored: each report
becomes one log line, and the "app crash" alert (scripts/betterstack_alerts.py)
watches for it. Everything in it is written by the caller, so treat it as a hint.
"""
import logging
import re
from typing import Literal, Optional

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, Field

from app.core.rate_limit import limiter

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Client Errors"])

# A tab left open across a deploy asks for files that no longer exist. Reloading
# fixes it, so it is not worth an alert.
STALE_BUILD = re.compile(
    r"ChunkLoadError|Loading (CSS )?chunk|dynamically imported module|Importing a module script failed", re.I
)


class ClientErrorReport(BaseModel):
    app: Literal["website", "admin", "customer-app", "partner-app"]
    message: str = Field(..., min_length=1, max_length=1000)
    stack: Optional[str] = Field(None, max_length=6000)
    path: Optional[str] = Field(None, max_length=500, description="Page or screen; any query string is dropped")
    version: Optional[str] = Field(None, max_length=50)


def _one_line(value: str) -> str:
    return " ".join(value.split())


@router.post("/client-errors", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
async def report_client_error(request: Request, report: ClientErrorReport) -> None:
    """Log one crash seen by a user."""
    # Query strings can carry reset and registration tokens.
    path = re.split(r"[?#]", report.path or "", maxsplit=1)[0]
    message = _one_line(report.message)
    level = logging.WARNING if STALE_BUILD.search(message) else logging.ERROR
    logger.log(
        level,
        f"{report.app} crash on {_one_line(path) or 'unknown page'}: {message}",
        extra={"client_app": report.app, "client_version": report.version, "client_stack": report.stack},
    )
