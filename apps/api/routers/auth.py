import logging
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
import uuid
import secrets
from datetime import datetime, timedelta, timezone
from ..database import get_db
from ..schemas.auth import (
    LoginRequest, TokenResponse,
    RefreshRequest, UserResponse, InviteRequest,
    SendMagicCodeRequest, SendMagicCodeResponse,
    VerifyMagicCodeRequest, SetPasswordRequest,
    AcceptInviteRequest, InviteInfoResponse,
    ChangePasswordRequest,
    PreferencesUpdate,
)
from ..services.auth_service import (
    hash_password, verify_password, check_password,
    create_access_token, create_refresh_token, decode_token,
    get_user_by_email, get_user_by_id, AUTH_METHOD_CODE,
)
from ..services.session_cookies import (
    clear_refresh_cookie, expire_host_refresh_cookie, read_refresh_token,
    refresh_token_for_body, require_same_origin_for_web, wants_cookie,
)
from ..services.redis_service import (
    generate_magic_code, store_magic_code, verify_magic_code as redis_verify_magic_code,
    reserve_magic_code_send, clear_magic_code_sends, MAGIC_CODE_EXPIRY_SECONDS,
)
from ..tasks.email_tasks import send_magic_code_email, send_invite_email
from ..tasks.celery_app import send_task_safe
from ..models.user import User, UserStatus
from ..models.instance_branding import InstanceBranding
from ..middleware.auth import bearer_scheme, get_current_user
from ..middleware.rate_limit import rate_limit
from ..services.botid import require_human

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger(__name__)

# One message for every magic-code failure. Reporting "too many attempts"
# separately would tell a caller which addresses are registered (only a real
# account ever gets a code issued, so only a real account can exhaust its
# attempts), so the wording covers the one recoverable case without revealing
# which case actually occurred.
MAGIC_CODE_FAILURE_DETAIL = (
    "Invalid or expired code. Request a new code if you've tried several times."
)
INVITE_NOT_ACCEPTED_DETAIL = (
    "You have a pending invite. Open the invite link from your email to accept it, "
    "or ask an admin for a new link."
)

MAGIC_CODE_EXPIRY_MINUTES = MAGIC_CODE_EXPIRY_SECONDS // 60


def _issue_tokens(
    request: Request, response: Response, user: User, *,
    needs_password: bool = False, auth_method: "str | None" = None,
) -> TokenResponse:
    access = create_access_token(str(user.id), token_version=user.token_version, auth_method=auth_method)
    refresh = create_refresh_token(str(user.id), token_version=user.token_version)
    return TokenResponse(
        access_token=access, needs_password=needs_password,
        **refresh_token_for_body(request, response, refresh),
    )


def _generate_invite_token() -> str:
    """Generate a secure invite token."""
    return secrets.token_urlsafe(48)


def _mask_email(email: str) -> str:
    """`pe***@example.com`: enough to recognise an address in the logs, not to harvest it."""
    local, _, domain = email.partition("@")
    return f"{local[:2]}***@{domain}"


@router.post("/send-magic-code", response_model=SendMagicCodeResponse, dependencies=[Depends(rate_limit("send_magic_code", 5, 600)), Depends(require_human)])
def send_magic_code(body: SendMagicCodeRequest, db: Session = Depends(get_db)):
    """
    Send magic code to an existing user's email, for login.

    Does not create accounts: only an admin invite (/users/invite) or
    /setup/create-superadmin may provision a new user. An unrecognized email
    gets the same response as a known one, so this endpoint can't be used to
    enumerate registered emails.
    """
    user = get_user_by_email(db, body.email)

    if not user:
        return SendMagicCodeResponse(
            message="Magic code sent to your email",
            email=body.email,
        )

    # Per-address limit. Over it, answer as usual but send nothing, so the
    # limit neither floods the inbox nor shows which addresses have accounts.
    # The code already sent stays valid: it is not replaced. Counted against
    # the stored address, the inbox the email goes to.
    if not reserve_magic_code_send(user.email):
        log.warning("Sign-in code not sent: %s is over its per-address limit", _mask_email(user.email))
        return SendMagicCodeResponse(
            message="Magic code sent to your email",
            email=body.email,
        )

    # Generate and store magic code in Redis, keyed by the account rather than
    # the typed address. An instance can hold two accounts differing only by
    # case, and an address key (lowercased) would let one of them verify the
    # other's code.
    code = generate_magic_code()
    store_magic_code(str(user.id), code)

    # Queue email via Celery (async)
    try:
        branding = db.query(InstanceBranding).first()
        org_name = branding.org_name if branding else None
        # To the stored address, not the typed one: the lookup ignores case. The
        # response below still echoes what was typed, as it does for an unknown
        # address, so the stored spelling never leaks.
        send_task_safe(send_magic_code_email, user.email, code, MAGIC_CODE_EXPIRY_MINUTES, org_name)
    except Exception:
        pass  # Email delivery is best-effort; code is already in Redis

    return SendMagicCodeResponse(
        message="Magic code sent to your email",
        email=body.email,
    )


@router.post("/verify-magic-code", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(require_same_origin_for_web), Depends(rate_limit("verify_magic_code", 10, 600)), Depends(require_human)])
def verify_magic_code(body: VerifyMagicCodeRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """
    Verify magic code and return tokens.
    Returns needs_password=True if user hasn't set a password yet.
    """
    user = get_user_by_email(db, body.email)

    # "No such user" and "deactivated" get the same generic failure as a wrong/expired code —
    # distinguishing them would let a caller enumerate registered or deactivated emails.
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=401, detail=MAGIC_CODE_FAILURE_DETAIL)

    # Verify magic code from Redis
    success, error = redis_verify_magic_code(str(user.id), body.code)
    if not success:
        raise HTTPException(status_code=401, detail=MAGIC_CODE_FAILURE_DETAIL)
    # Signed in: their next code request starts back at the shortest wait.
    clear_magic_code_sends(user.email)
    
    # An invite is accepted on the invite screen, not by signing in. Without
    # this an invitee who used the login page got tokens and used the app while
    # still listed as pending, and Revoke Invite deleted a working account.
    # Checked after the code, so only the mailbox's owner learns of the invite.
    # A pending row whose email is already verified is an invitee an earlier
    # release let in by code: a working account, still signed in that way, or
    # they would be locked out with no invite left to resend or revoke.
    if user.status == UserStatus.pending_invite and not user.email_verified:
        raise HTTPException(status_code=403, detail=INVITE_NOT_ACCEPTED_DETAIL)

    # Mark email as verified
    user.email_verified = True
    
    # If user was pending verification, activate them
    if user.status == UserStatus.pending_verification:
        user.status = UserStatus.active
    
    db.commit()
    
    # Check if user needs to set password
    needs_password = user.password_hash is None
    
    # Marked as a code sign-in: /auth/set-password accepts only such a
    # token when the account already has a password.
    return _issue_tokens(request, response, user, needs_password=needs_password, auth_method=AUTH_METHOD_CODE)


@router.post("/set-password", response_model=UserResponse)
def set_password(
    body: SetPasswordRequest,
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    """Set a password without giving the current one.

    For an account that has none yet (first sign-in by code). An account that
    already has a password can replace it here only with the access token a
    sign-in code just returned, which is how a forgotten password is reset:
    the caller has shown they read the account's mailbox within the last few
    minutes. Any other token must use /auth/change-password, which asks for
    the current password. Without that rule, whoever got hold of an access
    token for a moment could set a password of their own and keep the account.
    """
    replacing = current_user.password_hash is not None
    if replacing:
        payload = decode_token(credentials.credentials) or {}
        if payload.get("amr") != AUTH_METHOD_CODE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "This account already has a password. Change it with your current "
                    "password, or sign in with an emailed code to reset it."
                ),
            )
    current_user.password_hash = hash_password(body.password)
    if replacing:
        # As /auth/change-password does: every session signed before the reset
        # ends, this one included, so the caller signs in with the new password.
        current_user.token_version += 1
    db.commit()
    db.refresh(current_user)
    return current_user


@router.get("/invite/{token}", response_model=InviteInfoResponse)
def get_invite_info(token: str, db: Session = Depends(get_db)):
    """Get info about an invite token (for the set-password screen)."""
    user = db.query(User).filter(
        User.invite_token == token,
        User.deleted_at.is_(None),
    ).first()
    
    # A deactivated invitee gets the same 404 as an unknown token: deactivating
    # withdraws the invite, and a different answer would reveal the account.
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=404, detail="Invalid invite link")
    
    if user.invite_token_expires_at and user.invite_token_expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Invite link expired")
    
    return InviteInfoResponse(
        email=user.email,
        name=user.name,
    )


@router.post("/accept-invite", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(require_same_origin_for_web)])
def accept_invite(body: AcceptInviteRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Accept invite and set password. Email is already verified via invite."""
    user = db.query(User).filter(
        User.invite_token == body.token,
        User.deleted_at.is_(None),
    ).first()
    
    # Without the status check a deactivated invitee walked past the
    # deactivation: everything below sets status=active and hands out tokens.
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=404, detail="Invalid invite link")
    
    if user.invite_token_expires_at and user.invite_token_expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Invite link expired")
    
    # Set password, name and activate user. The name is the one the invitee
    # typed; until now it was discarded and they kept whatever the invite
    # dialog derived from their email address (issue #320). Already trimmed and
    # checked non-blank by DisplayName.
    user.name = body.name
    user.password_hash = hash_password(body.password)
    user.email_verified = True  # Invited users are pre-verified
    user.status = UserStatus.active
    user.invite_token = None
    user.invite_token_expires_at = None
    db.commit()
    
    return _issue_tokens(request, response, user)


@router.post("/login", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(require_same_origin_for_web), Depends(rate_limit("login", 10, 600)), Depends(require_human)])
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Login with email + password."""
    user = get_user_by_email(db, body.email)
    # Always one bcrypt check, whether or not the address has an account with
    # a password, so the response time does not say which.
    if user and user.password_hash:
        password_ok = verify_password(body.password, user.password_hash)
    else:
        password_ok = check_password(body.password, None)
    if not user or not password_ok or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    clear_magic_code_sends(user.email)
    return _issue_tokens(request, response, user)


_limit_body_refresh = rate_limit("refresh_token", 30, 60)
_limit_web_refresh = rate_limit("refresh_token_web", 120, 60)


def _limit_refresh(request: Request) -> None:
    (_limit_web_refresh if wants_cookie(request) else _limit_body_refresh)(request)


def _refresh_user(db: Session, token: str) -> User:
    payload = decode_token(token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    try:
        user_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid refresh token") from None
    user = get_user_by_id(db, user_id)
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=401, detail="User not found")
    if payload.get("ver", 1) != user.token_version:
        raise HTTPException(status_code=401, detail="Session expired, please log in again")
    return user


@router.post("/refresh", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(_limit_refresh)])
def refresh_token(request: Request, response: Response, body: RefreshRequest | None = None, db: Session = Depends(get_db)):
    web = wants_cookie(request)
    if not web and body is None:
        # The body is optional only for clients that opt into cookie transport.
        raise HTTPException(status_code=422, detail=[{"loc": ["body"], "msg": "Field required", "type": "missing", "input": None}])
    body_token = body.refresh_token if body is not None else None
    cookie_token = read_refresh_token(request) if web else None
    failure = None
    for token in (body_token, cookie_token):
        if not token:
            continue
        try:
            user = _refresh_user(db, token)
        except HTTPException as exc:
            failure = failure or exc
        else:
            return _issue_tokens(request, response, user, needs_password=user.password_hash is None)
    failure = failure or HTTPException(status_code=401, detail="Invalid refresh token")
    if cookie_token is not None:
        # The exception handler does not use headers on the injected response.
        expired = Response()
        expire_host_refresh_cookie(expired)
        failure.headers = {**(failure.headers or {}), "Set-Cookie": expired.headers["set-cookie"]}
    raise failure


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response):
    """Clear the browser cookie; this does not revoke already-issued tokens."""
    if wants_cookie(request):
        clear_refresh_cookie(request, response)


@router.get("/me", response_model=UserResponse)
def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@router.patch("/me/preferences", response_model=UserResponse)
def update_preferences(
    body: PreferencesUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update user preferences (theme, etc). Merges with existing preferences."""
    current_prefs = current_user.preferences or {}
    # Only known keys are accepted by PreferencesUpdate; merge them onto
    # existing prefs so unspecified keys are preserved.
    update_data = body.model_dump(exclude_unset=True)
    current_prefs.update(update_data)
    current_user.preferences = current_prefs
    # Force SQLAlchemy to detect the JSON change
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(current_user, "preferences")
    db.commit()
    db.refresh(current_user)
    return current_user

@router.patch("/change-password", response_model=TokenResponse, response_model_exclude_none=True, status_code=status.HTTP_200_OK, dependencies=[Depends(require_same_origin_for_web)])
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change password for authenticated user."""
    if current_user.password_hash is None:
        raise HTTPException(status_code=400, detail="No password set for this account; use set-password instead")
    if not verify_password(body.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    current_user.password_hash = hash_password(body.new_password)
    current_user.token_version += 1
    db.commit()
    db.refresh(current_user)
    return _issue_tokens(request, response, current_user)
