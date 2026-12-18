"""
Authentication and Authorization Module
Handles JWT token verification and role-based access control
"""
from fastapi import HTTPException, Request, Security, Depends, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt
from jwt import PyJWTError as JWTError
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, List
from pydantic import BaseModel
from app.core.config import settings
from app.core.database import db_exec, get_db_client
from app.core.features import is_feature_visible_to
from app.core.client_app import enforce_client_app_role
import logging
import uuid

logger = logging.getLogger(__name__)

# Security scheme (auto_error=False to allow optional auth)
security = HTTPBearer(auto_error=False)


# =====================================================
# PYDANTIC MODELS
# =====================================================

class TokenData(BaseModel):
    """Token payload data"""
    user_id: str
    email: str
    user_role: str
    # Internal staff (developer/agency). Read from the profiles row on every
    # request, NOT from a JWT claim, so flipping it takes effect immediately
    # instead of waiting for existing tokens to expire.
    is_internal: bool = False
    jti: Optional[str] = None  # JWT ID for revocation (optional for backward compatibility)
    exp: Optional[datetime] = None


class TokenPayload(BaseModel):
    """JWT token payload"""
    sub: str  # user_id
    email: str
    user_role: str
    jti: str  # JWT ID for token revocation
    exp: int
    # The profile row verify_token() already had to read, passed on so callers
    # do not read the same row again (payment audit M-1). None when the caller
    # did not go through verify_token.
    profile: Optional[Dict[str, Any]] = None


# =====================================================
# JWT TOKEN FUNCTIONS
# =====================================================

# `type` claim distinguishing session tokens. Access and refresh tokens used to
# carry identical claims, so each verifier accepted the other kind: an access
# token could be traded at /auth/refresh for fresh tokens (outliving its 30-min
# life), and a 7-day refresh token worked as a Bearer token. Other token kinds
# (registration, phone_verification, review_feedback) already set `type`.
ACCESS_TOKEN_TYPE = "access"
REFRESH_TOKEN_TYPE = "refresh"


def _reject_wrong_token_type(payload: dict, expected: str, detail: str) -> None:
    """
    401 if the token declares a `type` other than `expected`.

    LEGACY ALLOWANCE: a token with NO `type` claim is still accepted by both
    verifiers, because every session issued before this change has none and
    rejecting them would log everyone out on deploy. Untyped tokens stop
    existing REFRESH_TOKEN_EXPIRE_DAYS after this deploys (access tokens much
    sooner); after that, make `type` mandatory here (treat None as invalid).
    """
    token_type = payload.get("type")
    if token_type is not None and token_type != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """
    Create JWT access token with JTI (JWT ID) for revocation support
    
    Args:
        data: Dictionary containing user data (user_id, email, role)
        expires_delta: Optional expiration time delta
    
    Returns:
        Encoded JWT token string with jti and iat claims
    """
    to_encode = data.copy()
    now = datetime.utcnow()
    
    # Generate unique JWT ID (jti) for token revocation
    jti = str(uuid.uuid4())
    
    # Calculate expiration
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    
    # Add all claims including explicit iat (issued at) for token_valid_after checking
    to_encode.update({
        "jti": jti,
        "iat": now,
        "exp": expire,
        "type": ACCESS_TOKEN_TYPE,
    })
    
    encoded_jwt = jwt.encode(
        to_encode,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )
    
    return encoded_jwt


def create_refresh_token(data: dict) -> str:
    """
    Create JWT refresh token with longer expiration and JTI for revocation
    
    Args:
        data: Dictionary containing user data
    
    Returns:
        Encoded JWT refresh token string with jti claim
    """
    to_encode = data.copy()
    
    # Generate unique JWT ID (jti) for token revocation
    jti = str(uuid.uuid4())
    to_encode.update({"jti": jti, "type": REFRESH_TOKEN_TYPE})
    
    expire = datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire})
    
    encoded_jwt = jwt.encode(
        to_encode,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )
    
    return encoded_jwt


async def verify_token(token: str, db) -> TokenPayload:
    """
    Verify and decode JWT token, checking against blacklist and token_valid_after

    Async because it makes two database round trips (profile + blacklist) on
    every authenticated request; running them through `db_exec` keeps them off
    the event loop (payment audit C-4).

    Args:
        token: JWT token string

    Returns:
        TokenPayload with user data
    
    Raises:
        HTTPException: If token is invalid, expired, blacklisted, or issued before token_valid_after
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )
        
        user_id: str = payload.get("sub")
        email: str = payload.get("email")
        user_role: str = payload.get("user_role")
        jti: str = payload.get("jti")
        iat: int = payload.get("iat")  # Issued-at timestamp (Unix timestamp)

        _reject_wrong_token_type(payload, ACCESS_TOKEN_TYPE, "Invalid token type")
        
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token: missing user_id",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        if not jti:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token: missing jti",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        # Load the user's profile to validate account state and logout_all timestamp.
        # Use maybe_single() so a deleted profile returns empty data instead of raising
        # PGRST116 ("Cannot coerce the result to a single JSON object") -> 500 crash.
        #
        # Selects the union of what this function checks and what get_current_user /
        # get_optional_user need, and returns it on the TokenPayload, so the same
        # profiles row is read once per request instead of twice (payment audit M-1).
        profile_response = await db_exec(db.table("profiles").select(
            "id, email, user_role, token_valid_after, is_active, is_internal"
        ).eq("id", user_id).maybe_single())

        profile = getattr(profile_response, "data", None)

        # Account was deleted from the system (e.g. RM removed from admin panel) - force logout
        if not profile:
            logger.warning(f"Token presented for missing profile {user_id} (deleted account)")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account no longer exists",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Account deactivated - force logout (401 so the client clears the session)
        if profile.get("is_active") is False:
            logger.warning(f"Token presented for inactive account {user_id}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account is inactive",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Check if token was issued before user's token_valid_after timestamp (logout_all)
        if iat and profile.get("token_valid_after"):
            token_valid_after_str = profile.get("token_valid_after")
            # Convert iat (Unix timestamp) to datetime
            token_issued_at = datetime.utcfromtimestamp(iat)
            # Parse token_valid_after timestamp
            # Handle both ISO format with and without 'Z'
            if token_valid_after_str.endswith('Z'):
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str.replace('Z', '+00:00')).replace(tzinfo=None)
            elif '+' in token_valid_after_str:
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str).replace(tzinfo=None)
            else:
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str)

            # Reject token if it was issued before the logout_all timestamp
            if token_issued_at < token_valid_after_dt:
                logger.warning(f"Token issued before logout_all timestamp for user {user_id}")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked (logged out from all devices)",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        
        # Check if token is blacklisted (for single logout)
        if jti:
            blacklist_check = await db_exec(db.table("token_blacklist").select("id").eq("token_jti", jti))
            if blacklist_check.data:
                logger.warning("Blocked attempt to use blacklisted token")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        
        return TokenPayload(
            sub=user_id, email=email, user_role=user_role, jti=jti,
            exp=payload.get("exp"), profile=profile,
        )
    
    except JWTError as e:
        logger.error(f"JWT verification failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def verify_refresh_token(token: str, db) -> dict:
    """
    Verify and decode JWT refresh token, checking against blacklist and token_valid_after

    Args:
        token: JWT refresh token string
    
    Returns:
        Dictionary with token data
    
    Raises:
        HTTPException: If token is invalid, expired, blacklisted, or issued before token_valid_after
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )
        
        user_id: str = payload.get("sub")
        email: str = payload.get("email")
        user_role: str = payload.get("user_role")
        jti: str = payload.get("jti")
        iat: int = payload.get("iat")  # Issued-at timestamp

        _reject_wrong_token_type(payload, REFRESH_TOKEN_TYPE, "Invalid refresh token")
        
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        # Load the user's profile (maybe_single avoids a PGRST116 crash if it was deleted).
        profile_response = await db_exec(db.table("profiles").select(
            "token_valid_after, is_active"
        ).eq("id", user_id).maybe_single())

        profile = getattr(profile_response, "data", None)

        # Account deleted - refuse to refresh so the client is forced to log out
        if not profile:
            logger.warning(f"Refresh token presented for missing profile {user_id} (deleted account)")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account no longer exists",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Account deactivated - refuse to refresh
        if profile.get("is_active") is False:
            logger.warning(f"Refresh token presented for inactive account {user_id}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account is inactive",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Check if refresh token was issued before user's token_valid_after timestamp (logout_all)
        if iat and profile.get("token_valid_after"):
            token_valid_after_str = profile.get("token_valid_after")
            # Convert iat (Unix timestamp) to datetime
            token_issued_at = datetime.utcfromtimestamp(iat)
            # Parse token_valid_after timestamp
            if token_valid_after_str.endswith('Z'):
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str.replace('Z', '+00:00')).replace(tzinfo=None)
            elif '+' in token_valid_after_str:
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str).replace(tzinfo=None)
            else:
                token_valid_after_dt = datetime.fromisoformat(token_valid_after_str)

            # Reject refresh token if it was issued before the logout_all timestamp
            if token_issued_at < token_valid_after_dt:
                logger.warning(f"Refresh token issued before logout_all timestamp for user {user_id}")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Refresh token has been revoked (logged out from all devices)",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        
        # Check if refresh token is blacklisted (for single logout)
        if jti:
            blacklist_check = await db_exec(db.table("token_blacklist").select("id").eq("token_jti", jti))
            if blacklist_check.data:
                logger.warning(f"Attempt to use blacklisted refresh token: {jti}")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Refresh token has been revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        
        return {
            "sub": user_id,
            "email": email,
            "user_role": user_role,
            "jti": jti
        }
    
    except JWTError as e:
        logger.error(f"Refresh token verification failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# =====================================================
# PHONE VERIFICATION TOKEN FUNCTIONS
# =====================================================

def create_phone_verification_token(phone: str) -> str:
    """
    Create a short-lived JWT token verifying a phone number
    
    Args:
        phone: Verified phone number
        
    Returns:
        Encoded JWT token
    """
    to_encode = {
        "sub": phone,
        "type": "phone_verification"
    }
    
    # 15 minute expiry is plenty for signup flow
    expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    
    encoded_jwt = jwt.encode(
        to_encode,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )
    
    return encoded_jwt


def verify_phone_verification_token(token: str) -> str:
    """
    Verify the phone verification token and return the phone number
    
    Args:
        token: JWT verification token
        
    Returns:
        Verified phone number (str)
        
    Raises:
        HTTPException: If token is invalid or expired
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )
        
        if payload.get("type") != "phone_verification":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid token type"
            )
            
        phone = payload.get("sub")
        if not phone:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid token payload"
            )
            
        return phone
        
    except JWTError as e:
        logger.error(f"Phone verification token validation failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token"
        )


# =====================================================
# TOKEN REVOCATION FUNCTIONS
# =====================================================

async def revoke_token(db, token_jti: str, user_id: str, token_type: str, expires_at: datetime, reason: str = "logout") -> bool:
    """
    Add token to blacklist to revoke it
    
    Args:
        token_jti: JWT ID (jti claim) of the token to revoke
        user_id: User ID who owns the token
        token_type: 'access' or 'refresh' (unused, for backward compatibility)
        expires_at: Token expiration timestamp
        reason: Reason for revocation (unused, for backward compatibility)
    
    Returns:
        True if successfully blacklisted
    
    Raises:
        HTTPException: If blacklist insertion fails
    """
    try:
        logger.info(f"Attempting to revoke token for user {user_id}")
        
        # Note: token_blacklist table only has: id, user_id, token_jti, expires_at, created_at
        result = await db_exec(db.table("token_blacklist").insert({
            "token_jti": token_jti,
            "user_id": user_id,
            "expires_at": expires_at.isoformat()
        }))
        
        if result.data:
            logger.info(f" Token successfully revoked: {token_jti}")
            return True
        
        logger.warning(f"Token revocation returned no data: {token_jti}")
        return False
    except Exception as e:
        logger.error(f"Failed to revoke token: {str(e)}")
        logger.error(f"Exception type: {type(e).__name__}")
        logger.error(f"Exception details: {repr(e)}")
        if hasattr(e, 'message'):
            logger.error(f"Exception message: {e.message}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to revoke token"
        )


# revoke_all_user_tokens removed - now properly implemented via token_valid_after in auth_service.logout_all_devices()


async def cleanup_expired_tokens(db) -> int:
    """
    Remove expired tokens from blacklist (can be run as periodic job)
    
    Returns:
        Number of expired tokens removed
    """
    try:
        now = datetime.utcnow().isoformat()
        result = await db_exec(db.table("token_blacklist").delete().lt("expires_at", now))
        count = len(result.data) if result.data else 0
        logger.info(f"Cleaned up {count} expired tokens from blacklist")
        return count
    except Exception as e:
        logger.error(f"Failed to cleanup expired tokens: {str(e)}")
        return 0


# =====================================================
# AUTHENTICATION DEPENDENCIES
# =====================================================

async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db = Depends(get_db_client),
    request: Request = None,
) -> TokenData:
    """
    Dependency to get current authenticated user from JWT token

    Also applies the client-app role rules (app/core/client_app.py): with the
    vendor split switched on, a vendor session restored in the customer app is
    refused here even though its token is valid. `request` defaults to None so
    direct calls (tests, scripts) skip that check.

    Args:
        credentials: Bearer token from Authorization header
    
    Returns:
        TokenData object with user information
    
    Raises:
        HTTPException: If authentication fails
    """
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    token_data = await verify_token(token, db)

    # Verify user exists and is active
    try:
        # verify_token already read this row (and already rejected a missing or
        # inactive profile); reuse it rather than reading it again. The fallback
        # read keeps this working for any caller that hands us a TokenPayload
        # built elsewhere.
        user = token_data.profile
        if user is None:
            user_response = await db_exec(db.table("profiles").select(
                "id, email, user_role, is_active, is_internal"
            ).eq("id", token_data.sub).maybe_single())
            user = getattr(user_response, "data", None)

        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account no longer exists",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not user.get("is_active", False):
            # 401 (not 403) so the client clears the session and forces re-login
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account is inactive",
                headers={"WWW-Authenticate": "Bearer"},
            )

        await enforce_client_app_role(request, user.get("user_role"), db)

        return TokenData(
            user_id=user["id"],
            email=user["email"],
            user_role=user["user_role"],
            is_internal=bool(user.get("is_internal", False)),
            jti=token_data.jti,
            exp=datetime.utcfromtimestamp(token_data.exp) if token_data.exp else None
        )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get user: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication failed"
        )


async def get_optional_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security),
    db=Depends(get_db_client)
) -> Optional[TokenData]:
    """
    Dependency to get current user if authenticated, otherwise return None.
    Useful for public endpoints that have extra features for logged-in users.
    """
    if not credentials or not credentials.credentials:
        return None

    try:
        token = credentials.credentials
        token_data = await verify_token(token, db)

        # Reuse the profile verify_token already read (payment audit M-1).
        user = token_data.profile
        if user is None:
            user_response = await db_exec(db.table("profiles").select(
                "id, email, user_role, is_active, is_internal"
            ).eq("id", token_data.sub).maybe_single())
            user = getattr(user_response, "data", None)

        if not user:
            return None

        if not user.get("is_active", False):
            return None

        return TokenData(
            user_id=user["id"],
            email=user["email"],
            user_role=user["user_role"],
            is_internal=bool(user.get("is_internal", False)),
            jti=token_data.jti,
            exp=datetime.utcfromtimestamp(token_data.exp) if token_data.exp else None
        )
    except Exception:
        # Silently fail for optional auth
        return None


async def get_current_user_id(
    current_user: TokenData = Depends(get_current_user)
) -> str:
    """
    Dependency to get only the user ID
    
    Args:
        current_user: Current authenticated user
    
    Returns:
        User ID string
    """
    return current_user.user_id


# =====================================================
# ROLE-BASED AUTHORIZATION
# =====================================================

class RoleChecker:
    """
    Dependency class to check if user has required role(s)
    
    Usage:
        @router.get("/admin-only", dependencies=[Depends(RoleChecker(["admin"]))])
        async def admin_endpoint():
            pass
    """
    
    def __init__(self, allowed_roles: List[str]):
        self.allowed_roles = allowed_roles
    
    async def __call__(self, current_user: TokenData = Depends(get_current_user)):
        if current_user.user_role not in self.allowed_roles:
            logger.warning(
                f"User {current_user.user_id} with role '{current_user.user_role}' "
                f"attempted to access resource requiring roles: {self.allowed_roles}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient permissions. Required role: {', '.join(self.allowed_roles)}"
            )
        return current_user


# =====================================================
# SPECIFIC ROLE DEPENDENCIES
# =====================================================

async def require_admin(current_user: TokenData = Depends(get_current_user)) -> TokenData:
    """
    Dependency to require admin role
    
    Args:
        current_user: Current authenticated user
    
    Returns:
        TokenData if user is admin
    
    Raises:
        HTTPException: If user is not admin
    """
    if current_user.user_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


async def require_rm(current_user: TokenData = Depends(get_current_user)) -> TokenData:
    """
    Dependency to require RM (Relationship Manager) role or admin
    
    Args:
        current_user: Current authenticated user
    
    Returns:
        TokenData if user is RM or admin
    
    Raises:
        HTTPException: If user is not RM or admin
    """
    if current_user.user_role not in ["relationship_manager", "admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Relationship Manager access required"
        )
    return current_user


async def require_vendor(current_user: TokenData = Depends(get_current_user)) -> TokenData:
    """
    Dependency to require vendor or regular_buyer role
    
    Args:
        current_user: Current authenticated user
    
    Returns:
        TokenData if user is vendor or regular_buyer
    
    Raises:
        HTTPException: If user is not authorized
    """
    allowed_roles = ["vendor", "regular_buyer"]
    if current_user.user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Vendor or Business Partner access required"
        )
    return current_user


async def require_customer(current_user: TokenData = Depends(get_current_user)) -> TokenData:
    """
    Dependency to require customer role
    
    Args:
        current_user: Current authenticated user
    
    Returns:
        TokenData if user is customer
    
    Raises:
        HTTPException: If user is not customer
    """
    if current_user.user_role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Customer access required"
        )
    return current_user


# =====================================================
# FEATURE ENTITLEMENT GATES
# =====================================================

async def require_internal(current_user: TokenData = Depends(get_current_user)) -> TokenData:
    """
    Dependency to require an internal staff account.

    Guards things the client must never see at all — chiefly the feature-flag
    management endpoints themselves. Those cannot be gated by a feature flag
    without handing the client a screen that lists every unsold feature.

    404s rather than 403s: a 403 confirms the endpoint exists.
    """
    if not current_user.is_internal:
        logger.warning(
            f"Non-internal user {current_user.user_id} attempted to reach an internal-only endpoint"
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not Found"
        )
    return current_user


class RequireFeature:
    """
    Dependency factory gating a route behind a feature entitlement.

    Composes on top of a role dependency rather than replacing it: the caller
    must still hold the required role AND the feature must be available to them.

    Usage:
        @router.post("", dependencies=[Depends(RequireFeature("blog"))])

        # Or to also receive the user:
        current_user: TokenData = Depends(RequireFeature("blog"))

        # Non-admin roles:
        Depends(RequireFeature("analytics", role_dependency=require_vendor))

    Returns 404, NOT 403. A 403 tells the client "this feature exists and you
    are not entitled to it", which is exactly the disclosure the gate is meant
    to avoid. A 404 is indistinguishable from the feature not being deployed.
    """

    def __init__(self, feature_key: str, role_dependency=require_admin):
        self.feature_key = feature_key
        # Applied by direct call below rather than via Depends(), because
        # default arguments are bound at class-definition time and cannot see
        # per-instance state. Every role dependency in this module takes a
        # TokenData and returns it, so calling one directly is equivalent.
        self.role_dependency = role_dependency

    async def __call__(
        self,
        current_user: TokenData = Depends(get_current_user),
        db=Depends(get_db_client),
    ) -> TokenData:
        # Role check first: an unauthorised caller should get the normal 403,
        # not a feature-shaped 404 that leaks which features are gated.
        current_user = await self.role_dependency(current_user)

        if not is_feature_visible_to(db, self.feature_key, current_user.is_internal):
            logger.info(
                f"User {current_user.user_id} blocked from feature "
                f"'{self.feature_key}' (internal={current_user.is_internal})"
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not Found"
            )
        return current_user


# =====================================================
# SPECIAL TOKEN GENERATION
# =====================================================

def create_registration_token(request_id: str, salon_id: str, owner_email: str, request_type: str = "salon") -> str:
    """
    Create special JWT token for vendor registration link
    Shorter expiration time (7 days)
    
    Args:
        request_id: Vendor join request ID
        salon_id: Salon ID
        owner_email: Vendor owner email
        request_type: Type of request (salon, regular_buyer)
    
    Returns:
        Encoded JWT token for registration
    """
    data = {
        "sub": "registration",
        "request_id": request_id,
        "salon_id": salon_id,
        "email": owner_email,
        "request_type": request_type,
        "type": "registration"
    }
    
    expire = datetime.utcnow() + timedelta(days=7)
    data.update({"exp": expire})
    
    token = jwt.encode(
        data,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )
    
    return token


def verify_registration_token(token: str) -> dict:
    """
    Verify registration token and extract data
    
    Args:
        token: Registration JWT token
    
    Returns:
        Dictionary with request_id, salon_id, email
    
    Raises:
        HTTPException: If token is invalid or expired
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )
        
        if payload.get("type") != "registration":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid token type"
            )
        
        return {
            "request_id": payload.get("request_id"),
            "salon_id": payload.get("salon_id"),
            "email": payload.get("email"),
            "request_type": payload.get("request_type", "salon")
        }
    
    except JWTError as e:
        logger.error(f"Registration token verification failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired registration token"
        )


def create_review_feedback_token(
    booking_id: str,
    salon_id: str,
    customer_id: str,
    customer_email: str
) -> str:
    """Create a signed feedback token for post-service review links."""
    data = {
        "sub": "review_feedback",
        "booking_id": booking_id,
        "salon_id": salon_id,
        "customer_id": customer_id,
        "email": customer_email,
        "type": "review_feedback"
    }

    expire = datetime.utcnow() + timedelta(days=30)
    data.update({"exp": expire})

    return jwt.encode(
        data,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )


def verify_review_feedback_token(token: str) -> dict:
    """Verify a review feedback token and return its booking context."""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM]
        )

        if payload.get("type") != "review_feedback":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid token type"
            )

        return {
            "booking_id": payload.get("booking_id"),
            "salon_id": payload.get("salon_id"),
            "customer_id": payload.get("customer_id"),
            "email": payload.get("email")
        }

    except JWTError as e:
        logger.error(f"Review feedback token verification failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired feedback token"
        )


# =====================================================
# UTILITY FUNCTIONS
# =====================================================

async def get_user_salon_id(user_id: str, db = Depends(get_db_client)) -> Optional[str]:
    """
    Get salon ID for vendor user
    
    Args:
        user_id: User ID
    
    Returns:
        Salon ID if user is vendor owner, None otherwise
    """
    try:
        response = await db_exec(db.table("salons").select("id").eq(
            "owner_id", user_id
        ).eq("is_active", True).single())
        
        return response.data.get("id") if response.data else None
    
    except Exception:
        return None


async def verify_salon_access(user: TokenData, salon_id: str, db = Depends(get_db_client)) -> bool:
    """
    Verify if user has access to specific salon
    
    Args:
        user: Current user token data
        salon_id: Salon ID to check access
    
    Returns:
        True if user has access, False otherwise
    """
    # Admins have access to all salons
    if user.user_role == "admin":
        return True
    
    # Vendors and Regular Buyers can only access their own salon
    if user.user_role in ["vendor", "regular_buyer"]:
        user_salon_id = await get_user_salon_id(user.user_id, db)
        return user_salon_id == salon_id
    
    return False
