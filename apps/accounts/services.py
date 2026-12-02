"""
Business logic for authentication and user management.
Views stay thin; everything that changes data lives here.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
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

from apps.audit import services as audit
from apps.audit.models import AuditAction
from apps.common.request import client_ip
from apps.rbac import services as rbac

from .authentication import user_authentication_rule
from .models import Position, User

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


# ---------------------------------------------------------------- tokens
def issue_refresh_token(user: User) -> RefreshToken:
    return RefreshToken.for_user(user)


def revoke_all_tokens(user: User) -> None:
    """Blacklist every live refresh token of the user (all devices) in two queries."""
    live = OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True)
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=t) for t in live], ignore_conflicts=True
    )


_ROTATED_KEY = "auth:rotated:%s"  # old jti -> the jti that replaced it


def rotate_refresh_token(raw_token: str, request) -> tuple[User, RefreshToken]:
    """
    Exchange a refresh token for a NEW one (the old one is blacklisted).

    If an already-used token is presented again, someone may have stolen it:
    we revoke ALL of that user's sessions (refresh-token reuse detection).

    Grace window (REFRESH_REUSE_GRACE_SECONDS, like Auth0 / Okta "reuse interval"):
    a real browser can send the same token twice within seconds (two tabs refreshing
    together, or a page reload cutting off a rotation before the new cookie was saved).
    That is NOT theft, so within the window we issue a fresh token instead - but ONLY
    if the token was replaced by rotation and its replacement is still valid. Tokens
    ended by logout, password change or deactivation never get grace.

    The calling view must be non-atomic, so the reuse revocation is committed
    even though we answer 401 afterwards.
    """
    try:
        old = RefreshToken(raw_token)
    except TokenError:
        user = _recently_rotated_user(raw_token)
        if user is not None:
            security_log.info(
                "refresh_token_grace_reuse user=%s ip=%s", user.pk, client_ip(request)
            )
            return user, issue_refresh_token(user)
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
    grace = settings.REFRESH_REUSE_GRACE_SECONDS
    if grace > 0:
        cache.set(
            _ROTATED_KEY % old[api_settings.JTI_CLAIM], new[api_settings.JTI_CLAIM], timeout=grace
        )
    return user, new


def _recently_rotated_user(raw_token: str):
    """The token's user if it was rotated moments ago and that session is still alive."""
    if settings.REFRESH_REUSE_GRACE_SECONDS <= 0:
        return None
    try:
        payload = token_backend.decode(raw_token, verify=True)  # signature + expiry checked
    except TokenBackendError:
        return None
    successor = cache.get(_ROTATED_KEY % payload.get(api_settings.JTI_CLAIM))
    if not successor:
        return None  # not a recent rotation (or record expired): no grace, fail secure
    for _ in range(10):  # follow normal rotations made since then (e.g. by the other tab)
        nxt = cache.get(_ROTATED_KEY % successor)
        if not nxt:
            break
        successor = nxt
    if BlacklistedToken.objects.filter(token__jti=successor).exists():
        return None  # the session was ended (logout / password change / deactivation)
    user = (
        User.objects.select_related("branch")
        .filter(pk=payload.get(api_settings.USER_ID_CLAIM))
        .first()
    )
    if user is None or not user_authentication_rule(user):
        return None
    return user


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
def change_password(user: User, new_password: str, request=None) -> None:
    user.set_password(new_password)
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password", "updated_at"])
    revoke_all_tokens(user)  # every other device must log in again
    audit.record(
        actor=user,
        action=AuditAction.USER_PASSWORD_CHANGED,
        target=user,
        branch_id=user.branch_id,
        request=request,
    )
    security_log.info("password_changed user=%s", user.pk)


# ---------------------------------------------------------------- users
@transaction.atomic
def create_user(*, actor: User, validated_data: dict, request=None) -> User:
    """`roles` omitted = the standard role of the position (when the actor may give it)."""
    password = validated_data.pop("password")
    roles = validated_data.pop("roles", None)
    user = User.objects.create_user(
        password=password,
        created_by=actor,
        must_change_password=True,  # the admin knows the first password; user must replace it
        **validated_data,
    )
    audit.record(
        actor=actor,
        action=AuditAction.USER_CREATED,
        target=user,
        changes={
            "email": user.email,
            "name": user.name,
            "position": user.position,
            "branch": str(user.branch) if user.branch_id else None,
        },
        branch_id=user.branch_id,
        request=request,
    )
    if roles is None:
        rbac.give_standard_role(actor=actor, user=user, request=request)
    elif roles:
        rbac.require_permissions(actor, ["roles.assign"])
        rbac.set_user_roles(actor=actor, target=user, role_ids=[r.pk for r in roles], request=request)
    security_log.info("user_created user=%s by=%s position=%s", user.pk, actor.pk, user.position)
    return user


@transaction.atomic
def update_user(*, actor: User, target: User, validated_data: dict, request=None) -> User:
    """Only real changes are saved and audited (from -> to)."""
    changes = audit.diff(target, validated_data)
    if not changes:
        return target
    old_branch_id = target.branch_id
    was_branch_head = target.position == Position.BRANCH_HEAD
    moving = "position" in changes or "branch" in changes
    if moving:
        # Rule 9: drop roles that will no longer fit BEFORE the move (a DB trigger insists).
        new_branch = validated_data.get("branch", target.branch)
        rbac.remove_misfit_roles(
            actor=actor,
            user=target,
            new_position=validated_data.get("position", target.position),
            new_branch_id=new_branch.pk if new_branch else None,
            request=request,
        )
    for field, value in validated_data.items():
        setattr(target, field, value)
    target.save(update_fields=[*validated_data.keys(), "updated_at"])
    audit.record(
        actor=actor,
        action=AuditAction.USER_UPDATED,
        target=target,
        changes=changes,
        branch_id=target.branch_id or old_branch_id,
        request=request,
    )
    if moving:
        if was_branch_head:  # a Branch Head left the branch / was demoted -> rule 8
            rbac.enforce_branch_ceiling(
                branch_ids=[old_branch_id], actor=actor, request=request,
                reason=f"Branch Head {target.name} moved or changed position.",
            )
        if not target.user_roles.exists():
            rbac.give_standard_role(actor=actor, user=target, request=request)
        security_log.info("user_access_changed user=%s by=%s %s", target.pk, actor.pk, changes)
    return target


@transaction.atomic
def set_deactivated(*, actor: User, target: User, deactivated: bool, request=None) -> User:
    if actor.pk == target.pk:
        raise PermissionDenied("You cannot deactivate your own account.")
    if target.is_deactivated == deactivated:
        return target  # nothing to do, nothing to audit
    target.is_deactivated = deactivated
    if not deactivated:  # re-activating also clears any lockout
        target.failed_login_attempts = 0
        target.locked_until = None
    target.save(
        update_fields=["is_deactivated", "failed_login_attempts", "locked_until", "updated_at"]
    )
    if deactivated:
        revoke_all_tokens(target)  # logged out everywhere immediately
        if target.position == Position.BRANCH_HEAD:  # rule 8 (a branch without heads is left as is)
            rbac.enforce_branch_ceiling(
                branch_ids=[target.branch_id], actor=actor, request=request,
                reason=f"Branch Head {target.name} was deactivated.",
            )
    audit.record(
        actor=actor,
        action=AuditAction.USER_DEACTIVATED if deactivated else AuditAction.USER_ACTIVATED,
        target=target,
        branch_id=target.branch_id,
        request=request,
    )
    security_log.info(
        "user_%s user=%s by=%s",
        "deactivated" if deactivated else "activated",
        target.pk,
        actor.pk,
    )
    return target
