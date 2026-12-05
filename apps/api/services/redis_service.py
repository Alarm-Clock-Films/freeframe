import hmac
import logging
import redis
import secrets
import time
from typing import Optional
from ..config import settings

logger = logging.getLogger(__name__)

# Redis client
_redis_client: Optional[redis.Redis] = None

# A Redis that accepts the connection but never answers (a paused container, a
# network blackhole) would otherwise hold a request for good. Every command here
# takes well under a millisecond on a live Redis.
REDIS_TIMEOUT_SECONDS = 2.0


def get_redis() -> redis.Redis:
    """Get Redis client singleton."""
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        )
    return _redis_client


# The global rate limiter fails open, and it runs on almost every request. After it
# has waited out the timeout once, it skips Redis for a moment instead of making
# each request wait too. A refused connection costs nothing, so it does not pause it.
# check_rate_limit below does not use this: it guards sign-in and share passwords,
# and has to count again as soon as Redis answers.
LIMITER_PAUSE_SECONDS = 10.0
_limiter_paused_until = 0.0


def limiter_paused() -> bool:
    return time.monotonic() < _limiter_paused_until


def pause_limiter_after(exc: Exception) -> None:
    """Note what the global rate limiter failed on; a timeout pauses it for a moment."""
    global _limiter_paused_until
    if isinstance(exc, redis.exceptions.TimeoutError):
        _limiter_paused_until = time.monotonic() + LIMITER_PAUSE_SECONDS
        logger.warning(
            "Redis did not answer in time; the global rate limit is off for %.0f s",
            LIMITER_PAUSE_SECONDS,
        )


# Magic code keys
MAGIC_CODE_PREFIX = "magic_code:"
MAGIC_CODE_ATTEMPTS_PREFIX = "magic_code_attempts:"
MAGIC_CODE_EXPIRY_SECONDS = 600  # 10 minutes
MAX_MAGIC_CODE_ATTEMPTS = 5


def generate_magic_code() -> str:
    """Generate a 6-digit magic code."""
    return str(secrets.randbelow(900000) + 100000)


def store_magic_code(key: str, code: str) -> None:
    """Store magic code in Redis with expiry.

    `key` names the account the code is for. The auth routes pass the user id,
    not the address: two accounts can differ only by case, and an address key
    would let one verify the other's code.
    """
    r = get_redis()
    code_key = f"{MAGIC_CODE_PREFIX}{key.lower()}"
    r.setex(code_key, MAGIC_CODE_EXPIRY_SECONDS, code)
    # Reset attempts counter
    attempts_key = f"{MAGIC_CODE_ATTEMPTS_PREFIX}{key.lower()}"
    r.delete(attempts_key)


def verify_magic_code(key: str, code: str) -> tuple[bool, str]:
    """
    Verify magic code from Redis.
    Returns (success, error_message).

    The attempt is counted before the code is compared, in one atomic step.
    Reading the count first and adding to it only after a wrong guess let
    requests sent together all read a count under the cap, so a burst got
    many more than MAX_MAGIC_CODE_ATTEMPTS guesses at one code.
    """
    r = get_redis()
    code_key = f"{MAGIC_CODE_PREFIX}{key.lower()}"
    attempts_key = f"{MAGIC_CODE_ATTEMPTS_PREFIX}{key.lower()}"

    attempts = count_in_window(r, attempts_key, MAGIC_CODE_EXPIRY_SECONDS)
    if attempts > MAX_MAGIC_CODE_ATTEMPTS:
        return False, "Too many attempts. Request a new code."

    # Get stored code
    stored_code = r.get(code_key)
    if not stored_code:
        return False, "Code expired or not found"

    if not hmac.compare_digest(str(stored_code).encode(), code.encode()):
        return False, "Invalid code"

    # Success - delete the code
    r.delete(code_key)
    r.delete(attempts_key)
    return True, ""


def delete_magic_code(key: str) -> None:
    """Delete magic code from Redis."""
    r = get_redis()
    code_key = f"{MAGIC_CODE_PREFIX}{key.lower()}"
    attempts_key = f"{MAGIC_CODE_ATTEMPTS_PREFIX}{key.lower()}"
    r.delete(code_key)
    r.delete(attempts_key)


# Invite token keys (also in Redis for faster lookup)
INVITE_TOKEN_PREFIX = "invite_token:"
INVITE_TOKEN_EXPIRY_SECONDS = 7 * 24 * 60 * 60  # 7 days


def store_invite_token(token: str, user_id: str) -> None:
    """Store invite token -> user_id mapping in Redis."""
    r = get_redis()
    key = f"{INVITE_TOKEN_PREFIX}{token}"
    r.setex(key, INVITE_TOKEN_EXPIRY_SECONDS, user_id)


def get_user_id_from_invite_token(token: str) -> Optional[str]:
    """Get user_id from invite token."""
    r = get_redis()
    key = f"{INVITE_TOKEN_PREFIX}{token}"
    return r.get(key)


def delete_invite_token(token: str) -> None:
    """Delete invite token from Redis."""
    r = get_redis()
    key = f"{INVITE_TOKEN_PREFIX}{token}"
    r.delete(key)


# ── IP-based rate limiting ────────────────────────────────────────────────────

RATE_LIMIT_PREFIX = "rl:"


def count_in_window(r, key: str, window_seconds: int) -> int:
    """Add one to a counter that expires `window_seconds` after its first count.

    SET NX EX creates the key with its expiry, and INCR keeps the expiry of a
    key that already has one. They go in one MULTI/EXEC, so the key cannot
    expire between the two and come back without a TTL (a counter that would
    then never reset). Only commands every Redis has, Upstash included; the
    `EXPIRE ... NX` used before needs Redis 7.
    """
    pipe = r.pipeline(transaction=True)
    pipe.set(key, 0, nx=True, ex=window_seconds)
    pipe.incr(key)
    return int(pipe.execute()[1])


def check_rate_limit(
    ip: str,
    action: str,
    max_requests: int,
    window_seconds: int,
) -> tuple[bool, int]:
    """
    Check if an IP has exceeded the rate limit for a given action.
    Returns (allowed, remaining_seconds_until_reset).
    Uses a simple counter with TTL in Redis. Fails open if Redis is unavailable.
    """
    try:
        r = get_redis()
        key = f"{RATE_LIMIT_PREFIX}{action}:{ip}"
        # Count first, then compare. Reading the count and adding to it
        # afterwards let requests sent together all pass on the same reading.
        if count_in_window(r, key, window_seconds) > max_requests:
            return False, max(r.ttl(key), 1)
        return True, 0
    except Exception:
        # Fail open — allow the request if Redis is unavailable
        return True, 0


# ── Per-address limit on sign-in code emails ──────────────────────────────────

MAGIC_CODE_SEND_PREFIX = "magic_code_sends:"
# The wait grows back to the shortest once this long passes with no code sent.
MAGIC_CODE_SEND_RESET_SECONDS = 24 * 60 * 60


def _send_keys(email: str) -> tuple[str, str]:
    address = email.strip().lower()
    return f"{MAGIC_CODE_SEND_PREFIX}wait:{address}", f"{MAGIC_CODE_SEND_PREFIX}count:{address}"


def magic_code_wait_seconds(sent: int) -> int:
    """How long `email` must wait after its `sent`-th code before the next.

    Doubles from MAGIC_CODE_MIN_INTERVAL_SECONDS up to
    MAGIC_CODE_MAX_INTERVAL_SECONDS: with the defaults 1, 2, 4, ... 32 minutes,
    then an hour.
    """
    first = settings.magic_code_min_interval_seconds
    longest = max(settings.magic_code_max_interval_seconds, first)
    return min(first * 2 ** min(max(sent, 1) - 1, 30), longest)


def reserve_magic_code_send(email: str) -> bool:
    """Count one sign-in code email to `email`; False means send nothing.

    The per-IP limit does not stop someone who knows an address and keeps
    changing networks. This holds wherever the requests come from: after each
    code the address must wait before the next, and the wait doubles each
    time, up to MAGIC_CODE_MAX_INTERVAL_SECONDS. That bounds a flood (about 30
    emails a day per address with the defaults) without a hard daily cap, which
    would let anyone lock a person out of code sign-in for a day: the longest
    anyone waits is one interval. The count goes back to zero 24 hours after
    the last code, or when the person signs in (clear_magic_code_sends).

    The SET NX claims the send, so of requests that arrive together only one
    passes. Plain commands only, so this works on any Redis, Upstash included.

    Fails open, as check_rate_limit does: without Redis no code can be stored
    either, and the request fails there with an error rather than silently
    sending nothing.
    """
    first = settings.magic_code_min_interval_seconds
    if first <= 0:
        return True
    wait_key, count_key = _send_keys(email)
    try:
        r = get_redis()
        if not r.set(wait_key, "1", nx=True, ex=first):
            return False
        pipe = r.pipeline(transaction=True)
        pipe.incr(count_key)
        pipe.expire(count_key, MAGIC_CODE_SEND_RESET_SECONDS)
        sent = int(pipe.execute()[0])
        wait = magic_code_wait_seconds(sent)
        if wait > first:
            r.expire(wait_key, wait)
        return True
    except Exception:  # noqa: BLE001 - fail open; see the docstring
        return True


def clear_magic_code_sends(email: str) -> None:
    """Start `email` over at the shortest wait: called once its owner signs in."""
    try:
        get_redis().delete(*_send_keys(email))
    except Exception:  # noqa: BLE001 - best effort; the count expires anyway
        pass


# ── Share link password sessions ──────────────────────────────────────────────

SHARE_SESSION_PREFIX = "share_session:"
SHARE_SESSION_EXPIRY_SECONDS = 3600  # 1 hour


def create_share_session(token: str, session_id: str) -> None:
    """Store a session after successful password verification."""
    r = get_redis()
    key = f"{SHARE_SESSION_PREFIX}{token}:{session_id}"
    r.setex(key, SHARE_SESSION_EXPIRY_SECONDS, "1")


def verify_share_session(token: str, session_id: str) -> bool:
    """Check if a valid password session exists for this share link."""
    r = get_redis()
    key = f"{SHARE_SESSION_PREFIX}{token}:{session_id}"
    return r.exists(key) > 0


def _redis_glob_escape(value: str) -> str:
    """Escape the characters a redis MATCH pattern treats specially."""
    return "".join("\\" + c if c in "\\*?[]" else c for c in value)


def delete_share_sessions(token: str) -> None:
    """End every password session opened on this share link.

    Called when what a session was granted under goes away: the password
    changes or is cleared, the link is disabled, or it is deleted. Without
    this a guest who verified the old password keeps access for the rest of
    the session's hour, and across a disable and re-enable.

    A redis outage is logged and swallowed, like the rate limiter's: the change
    to the link itself has already been saved and must not fail on this.
    """
    try:
        r = get_redis()
        pattern = f"{SHARE_SESSION_PREFIX}{_redis_glob_escape(token)}:*"
        keys = list(r.scan_iter(match=pattern, count=500))
        if keys:
            r.delete(*keys)
    except Exception as exc:
        logger.warning(
            "Could not end the share sessions of a share link: %s", type(exc).__name__,
        )
