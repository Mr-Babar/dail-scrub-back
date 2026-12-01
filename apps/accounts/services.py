"""
Business logic for authentication and user management.
Views stay thin; everything that changes data lives here.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework_simplejwt.exceptions import TokenBackendError, TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from .authentication import user_authentication_rule
from .models import User

security_log = logging.getLogger("security")

INVALID_LOGIN = "Invalid email or password, or the account is temporarily locked."
SESSION_EXPIRED = "Session expired. Please log in again."

_dummy_hash = None


def _burn_password_check(password: str) -> None:
    """Spend the same CPU time when the email does not exist (stops timing attacks)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = make_password("dummy-password-for-timing")
    check_password(password, _dummy_hash)


def client_ip(request) -> str:
    # Behind a trusted proxy, configure it to set X-Forwarded-For correctly.
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


# ---------------------------------------------------------------- tokens
def issue_refresh_token(user: User) -> RefreshToken:
    return RefreshToken.for_user(user)


def revoke_all_tokens(user: User) -> None:
    """Blacklist every live refresh token of the user (all devices) in two queries."""
    live = OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True)
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=t) for t in live], ignore_conflicts=True
    )


def rotate_refresh_token(raw_token: str, request) -> tuple[User, RefreshToken]:
    """
    Exchange a refresh token for a NEW one (the old one is blacklisted).
    If an already-used token is presented again, someone may have stolen it:
    we revoke ALL of that user's sessions (refresh-token reuse detection).

    The calling view must be non-atomic, so the reuse revocation is committed
    even though we answer 401 afterwards.
    """
    try:
        old = RefreshToken(raw_token)
    except TokenError:
        _detect_reuse(raw_token, request)
        raise AuthenticationFailed(SESSION_EXPIRED, code="token_not_valid")

    user = (
        User.objects.select_related("branch")
        .filter(pk=old.payload.get(api_settings.USER_ID_CLAIM))
        .first()
    )
    if user is None or not user_authentication_rule(user):
        raise AuthenticationFailed(SESSION_EXPIRED, code="token_not_valid")

    with transaction.atomic():
        old.blacklist()
        new = issue_refresh_token(user)
    return user, new


def _detect_reuse(raw_token: str, request) -> None:
    try:
        payload = token_backend.decode(raw_token, verify=True)  # signature + expiry checked
    except TokenBackendError:
        return
    jti = payload.get(api_settings.JTI_CLAIM)
    if jti and BlacklistedToken.objects.filter(token__jti=jti).exists():
        user = User.objects.filter(pk=payload.get(api_settings.USER_ID_CLAIM)).first()
        if user:
            revoke_all_tokens(user)
            security_log.warning(
                "refresh_token_reuse user=%s ip=%s -> all sessions revoked",
                user.pk,
                client_ip(request),
            )


def blacklist_quietly(raw_token: str) -> None:
    try:
        RefreshToken(raw_token).blacklist()
    except TokenError:
        pass


# ---------------------------------------------------------------- login
def login(*, email: str, password: str, request) -> User:
    """Check credentials with lockout. ALWAYS raises the same error on failure."""
    ip = client_ip(request)
    now = timezone.now()
    user = User.objects.select_related("branch").filter(email=email.strip().lower()).first()

    if user is None:
        _burn_password_check(password)
        security_log.warning("login_failed reason=unknown_email ip=%s", ip)
        raise AuthenticationFailed(INVALID_LOGIN, code="invalid_credentials")

    if user.is_locked(now):
        security_log.warning("login_blocked reason=locked user=%s ip=%s", user.pk, ip)
        raise AuthenticationFailed(INVALID_LOGIN, code="invalid_credentials")

    if not user.check_password(password):
        _register_failure(user, now, ip)
        raise AuthenticationFailed(INVALID_LOGIN, code="invalid_credentials")

    if not user_authentication_rule(user):
        security_log.warning("login_failed reason=inactive user=%s ip=%s", user.pk, ip)
        raise AuthenticationFailed(INVALID_LOGIN, code="invalid_credentials")

    User.objects.filter(pk=user.pk).update(
        failed_login_attempts=0, locked_until=None, last_login=now
    )
    user.failed_login_attempts, user.locked_until, user.last_login = 0, None, now
    security_log.info("login_ok user=%s ip=%s", user.pk, ip)
    return user


def _register_failure(user: User, now, ip: str) -> None:
    # The login view is NON-atomic on purpose: DRF rolls back the request
    # transaction on any API error, which would otherwise undo this counter.
    User.objects.filter(pk=user.pk).update(
        failed_login_attempts=F("failed_login_attempts") + 1  # atomic under concurrency
    )
    user.refresh_from_db(fields=["failed_login_attempts"])
    if user.failed_login_attempts >= settings.AUTH_MAX_FAILED_LOGINS:
        User.objects.filter(pk=user.pk).update(
            locked_until=now + timedelta(minutes=settings.AUTH_LOCKOUT_MINUTES),
            failed_login_attempts=0,
        )
        security_log.warning("account_locked user=%s ip=%s", user.pk, ip)
    else:
        security_log.warning("login_failed reason=bad_password user=%s ip=%s", user.pk, ip)


# ---------------------------------------------------------------- password
@transaction.atomic
def change_password(user: User, new_password: str) -> None:
    user.set_password(new_password)
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password", "updated_at"])
    revoke_all_tokens(user)  # every other device must log in again
    security_log.info("password_changed user=%s", user.pk)


# ---------------------------------------------------------------- users
@transaction.atomic
def create_user(*, actor: User, validated_data: dict) -> User:
    password = validated_data.pop("password")
    user = User.objects.create_user(
        password=password,
        created_by=actor,
        must_change_password=True,  # the admin knows the first password; user must replace it
        **validated_data,
    )
    security_log.info("user_created user=%s by=%s role=%s", user.pk, actor.pk, user.role)
    return user


@transaction.atomic
def set_deactivated(*, actor: User, target: User, deactivated: bool) -> User:
    if actor.pk == target.pk:
        raise PermissionDenied("You cannot deactivate your own account.")
    target.is_deactivated = deactivated
    if not deactivated:  # re-activating also clears any lockout
        target.failed_login_attempts = 0
        target.locked_until = None
    target.save(
        update_fields=["is_deactivated", "failed_login_attempts", "locked_until", "updated_at"]
    )
    if deactivated:
        revoke_all_tokens(target)  # logged out everywhere immediately
    security_log.info(
        "user_%s user=%s by=%s",
        "deactivated" if deactivated else "activated",
        target.pk,
        actor.pk,
    )
    return target
