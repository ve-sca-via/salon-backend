"""
Rate Limiting Configuration

Provides rate limiting for API endpoints to prevent brute-force attacks
and abuse. Uses SlowAPI (a rate-limiting library for FastAPI).

Usage:
    from app.core.rate_limit import limiter
    
    @router.post("/login")
    @limiter.limit("5/minute")  # Max 5 requests per minute
    async def login(...):
        pass
"""
import hmac
import ipaddress
import logging

from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.config import settings

logger = logging.getLogger(__name__)

WEB_CLIENT_IP_HEADER = "X-Lubist-Client-IP"
PROXY_KEY_HEADER = "X-Lubist-Proxy-Key"


def _valid_ip(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """
    The end user's IP address, used as the rate-limit key and in request logs.

    1. The Next web app's server calls us for its browsers, so the connection
       is Vercel's, shared by unrelated users. It sends the browser's IP in
       X-Lubist-Client-IP, believed only alongside the shared secret.
    2. Otherwise the header the platform sets (settings.CLIENT_IP_HEADER),
       once it has been verified that the platform overwrites it.
    3. Otherwise X-Forwarded-For as ProxyHeadersMiddleware resolved it. With
       its trusted_hosts="*" that is the leftmost entry, which the caller
       controls -- hence 2. (audit F-07).
    """
    secret = settings.TRUSTED_PROXY_SECRET
    if secret:
        key = request.headers.get(PROXY_KEY_HEADER, "")
        if key and hmac.compare_digest(key.encode(), secret.encode()):
            ip = _valid_ip(request.headers.get(WEB_CLIENT_IP_HEADER))
            if ip:
                return ip
    if settings.CLIENT_IP_HEADER:
        ip = _valid_ip(request.headers.get(settings.CLIENT_IP_HEADER))
        if ip:
            return ip
    return get_remote_address(request)


# Initialize limiter, keyed on the end user's IP (see client_ip)
limiter = Limiter(
    key_func=client_ip,
    default_limits=["100/minute"],  # Global default: 100 requests/minute
    storage_uri="memory://",  # In-memory storage (use Redis in production for distributed systems)
    strategy="fixed-window"  # Fixed time window strategy
)


def _rate_limit_user_message(path: str) -> str:
    """User-facing message for auth rate limits (login/signup)."""
    path_lower = path.lower()
    if "signup" in path_lower:
        return "Too many signup attempts. Please wait a minute and try again."
    if "login" in path_lower:
        return "Too many login attempts. Please wait a minute and try again."
    if "password" in path_lower or "reset" in path_lower:
        return "Too many password reset attempts. Please try again later."
    return "Too many requests. Please wait a moment and try again."


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """
    Custom handler for rate limit exceeded errors
    
    Returns a JSON response with 429 status code
    """
    logger.warning(
        f"Rate limit exceeded for {client_ip(request)} "
        f"on {request.method} {request.url.path}: {exc.detail}"
    )

    user_message = _rate_limit_user_message(request.url.path)

    return JSONResponse(
        status_code=429,
        content={
            "success": False,
            "error": "rate_limit_exceeded",
            "message": user_message,
            "detail": user_message,
        }
    )


# Rate limit configurations for different endpoint types
class RateLimits:
    """Predefined rate limits for common endpoint types"""
    
    # Authentication endpoints (prevent brute-force)
    AUTH_LOGIN = "5/minute"           # Max 5 login attempts per minute
    AUTH_SIGNUP = "3/minute"          # Max 3 signups per minute
    AUTH_PASSWORD_RESET = "3/hour"    # Max 3 password resets per hour
    AUTH_REFRESH = "10/minute"        # Max 10 token refreshes per minute
    AUTH_ACCOUNT_DELETE = "5/hour"    # Max 5 self-deletion attempts per hour
    
    # Sensitive operations
    PAYMENT_CREATE = "10/minute"      # Max 10 payment creations per minute
    BOOKING_CREATE = "20/minute"      # Max 20 bookings per minute
    FILE_UPLOAD = "30/minute"         # Per IP, per upload route: room for a gallery batch, stops floods
    COUPON_VALIDATE = "15/minute"     # Prevent coupon-code enumeration / brute force
    
    PLACE_SEARCH = "60/minute"        # One call per typing pause; each one can cost money
    PLACE_DETAILS = "20/minute"       # One call per place picked

    # Read operations (more lenient)
    READ_HEAVY = "60/minute"          # For list/search endpoints
    READ_LIGHT = "100/minute"         # For single item fetches
    
    # Public endpoints
    PUBLIC_API = "30/minute"          # For unauthenticated public access


# Example usage decorators
"""
# In your route file:
from app.core.rate_limit import limiter, RateLimits

@router.post("/auth/login")
@limiter.limit(RateLimits.AUTH_LOGIN)
async def login(credentials: LoginRequest):
    # Login logic here
    pass

@router.post("/bookings")
@limiter.limit(RateLimits.BOOKING_CREATE)
async def create_booking(booking: BookingCreate):
    # Booking logic here
    pass

# Or use custom limits:
@router.get("/expensive-operation")
@limiter.limit("5/hour")  # Very restrictive
async def expensive_operation():
    pass
"""
