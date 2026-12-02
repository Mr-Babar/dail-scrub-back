from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.accounts.models import Position, User
from apps.rbac.models import UserRole

from .factories import PASSWORD, make_branch, make_user

XHR = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
COOKIE = settings.REFRESH_COOKIE_NAME


class AuthFlowTests(APITestCase):
    def setUp(self):
        cache.clear()  # throttle counters
        self.branch = make_branch()
        self.user = make_user("emp@x.com", branch=self.branch)

    def login(self, email="emp@x.com", password=PASSWORD):
        return self.client.post("/api/v1/auth/login/", {"email": email, "password": password}, format="json")

    def test_login_returns_access_and_sets_httponly_cookie(self):
        res = self.login()
        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.data)
        self.assertEqual(res.data["user"]["email"], "emp@x.com")
        self.assertNotIn("refresh", res.data)  # never in the body
        cookie = res.cookies[COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["path"], "/api/v1/auth/")

    def test_login_email_is_case_insensitive(self):
        self.assertEqual(self.login(email="EMP@X.com").status_code, 200)

    def test_wrong_password_and_unknown_email_give_same_error(self):
        a, b = self.login(password="wrong"), self.login(email="nobody@x.com")
        self.assertEqual(a.status_code, 401)
        self.assertEqual(a.data, b.data)
        self.assertEqual(a.data["error"]["code"], "invalid_credentials")

    @override_settings(AUTH_MAX_FAILED_LOGINS=3)
    def test_account_locks_after_repeated_failures(self):
        for _ in range(3):
            self.login(password="wrong")
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.locked_until)
        self.assertEqual(self.login().status_code, 401)  # even the right password

    def test_deactivated_user_cannot_login(self):
        User.objects.filter(pk=self.user.pk).update(is_deactivated=True)
        self.assertEqual(self.login().status_code, 401)

    def test_inactive_branch_blocks_login_and_existing_tokens(self):
        access = self.login().data["access"]
        self.branch.is_active = False
        self.branch.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v1/auth/me/").status_code, 401)
        self.client.credentials()
        self.assertEqual(self.login().status_code, 401)

    def test_me_requires_token(self):
        self.assertEqual(self.client.get("/api/v1/auth/me/").status_code, 401)

    def test_refresh_requires_xhr_header(self):
        self.login()
        self.assertEqual(self.client.post("/api/v1/auth/refresh/").status_code, 403)

    @override_settings(REFRESH_REUSE_GRACE_SECONDS=0)  # no grace: pure theft detection
    def test_refresh_rotates_and_old_token_reuse_revokes_everything(self):
        self.login()
        old = self.client.cookies[COOKIE].value
        res = self.client.post("/api/v1/auth/refresh/", **XHR)
        self.assertEqual(res.status_code, 200)
        new = res.cookies[COOKIE].value
        self.assertNotEqual(old, new)

        # Attacker replays the old token -> 401 AND the new token is revoked too.
        self.client.cookies[COOKIE] = old
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)
        self.client.cookies[COOKIE] = new
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def _rotate(self):
        """Login, then one normal refresh. Returns (old token, its replacement)."""
        self.login()
        old = self.client.cookies[COOKIE].value
        new = self.client.post("/api/v1/auth/refresh/", **XHR).cookies[COOKIE].value
        return old, new

    def test_grace_two_tabs_same_token_keeps_everyone_logged_in(self):
        old, new = self._rotate()
        self.client.cookies[COOKIE] = old  # the second tab sent the old cookie a moment later
        res = self.client.post("/api/v1/auth/refresh/", **XHR)
        self.assertEqual(res.status_code, 200)
        self.client.cookies[COOKIE] = new  # the first tab's session is NOT revoked
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 200)

    def test_grace_follows_later_rotations(self):
        old, new = self._rotate()
        self.client.cookies[COOKIE] = new
        self.client.post("/api/v1/auth/refresh/", **XHR)  # the other tab refreshed again
        self.client.cookies[COOKIE] = old
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 200)

    def test_no_grace_after_logout(self):
        old, new = self._rotate()
        self.client.cookies[COOKIE] = new
        self.client.post("/api/v1/auth/logout/", **XHR)
        self.client.cookies[COOKIE] = old
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def test_no_grace_after_password_change(self):
        old, _ = self._rotate()
        # revoke every session, exactly what a password change does
        from apps.accounts.services import revoke_all_tokens

        revoke_all_tokens(self.user)
        self.client.cookies[COOKIE] = old
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def test_no_grace_for_deactivated_user(self):
        old, _ = self._rotate()
        User.objects.filter(pk=self.user.pk).update(is_deactivated=True)
        self.client.cookies[COOKIE] = old
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def test_logout_blacklists_refresh(self):
        self.login()
        token = self.client.cookies[COOKIE].value
        self.assertEqual(self.client.post("/api/v1/auth/logout/", **XHR).status_code, 204)
        self.client.cookies[COOKIE] = token
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def test_deactivation_kills_existing_access_token(self):
        access = self.login().data["access"]
        User.objects.filter(pk=self.user.pk).update(is_deactivated=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v1/auth/me/").status_code, 401)

    def test_change_password_revokes_other_sessions(self):
        access = self.login().data["access"]
        other_device = self.client.cookies[COOKIE].value
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        res = self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": PASSWORD, "new_password": "Another-Str0ng-Pass!"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["user"]["must_change_password"])
        self.client.credentials()
        self.client.cookies[COOKIE] = other_device
        self.assertEqual(self.client.post("/api/v1/auth/refresh/", **XHR).status_code, 401)

    def test_weak_new_password_rejected(self):
        access = self.login().data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        res = self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": PASSWORD, "new_password": "12345"},
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("new_password", res.data["error"]["details"])

    def test_health_is_public(self):
        self.assertEqual(self.client.get("/api/v1/health/").json(), {"status": "ok"})


class RoleOnTokenTests(APITestCase):
    def test_role_change_applies_immediately(self):
        """Permissions come from the DB, not the token."""
        cache.clear()
        branch = make_branch()
        head = make_user("head@x.com", position=Position.BRANCH_HEAD, branch=branch)
        access = self.client.post(
            "/api/v1/auth/login/", {"email": "head@x.com", "password": PASSWORD}, format="json"
        ).data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v1/users/").status_code, 200)
        UserRole.objects.filter(user=head).delete()  # loses his only role
        self.assertEqual(self.client.get("/api/v1/users/").status_code, 403)
