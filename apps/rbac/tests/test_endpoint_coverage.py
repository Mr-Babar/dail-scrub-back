"""
Secure by default: EVERY endpoint protected by RBACPermission must declare the
permission for EVERY action/method it serves. A new endpoint that forgets
fails this test instead of silently being open (or silently broken).
"""
from django.test import SimpleTestCase
from django.urls import URLPattern, URLResolver, get_resolver

from apps.rbac.drf import RBACPermission

IGNORED_METHODS = {"options", "head"}


def _walk(patterns, prefix=""):
    for p in patterns:
        if isinstance(p, URLResolver):
            yield from _walk(p.url_patterns, prefix + str(p.pattern))
        elif isinstance(p, URLPattern):
            yield prefix + str(p.pattern), p.callback


class EndpointCoverageTests(SimpleTestCase):
    def test_every_api_action_declares_permissions(self):
        problems, checked = [], 0
        for route, callback in _walk(get_resolver().url_patterns):
            cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
            if cls is None or not route.startswith("api/v1/"):
                continue
            perms = getattr(cls, "permission_classes", [])
            if RBACPermission not in perms:
                continue  # public endpoints (login, refresh, logout, health) opt out explicitly
            declared = getattr(cls, "required_permissions", {}) or {}
            actions = getattr(callback, "actions", None)
            if actions:  # ViewSet route: method -> action name
                keys = {a for m, a in actions.items() if m in cls.http_method_names}
            else:  # plain APIView: its HTTP handlers
                keys = {m for m in cls.http_method_names if hasattr(cls, m)} - IGNORED_METHODS
            for key in keys:
                checked += 1
                if key not in declared:
                    problems.append(f"{route} -> {cls.__name__}.{key}")
        self.assertGreater(checked, 10)
        self.assertEqual(problems, [], "Endpoints without required_permissions")

    def test_public_endpoints_are_exactly_the_expected_ones(self):
        public = set()
        for route, callback in _walk(get_resolver().url_patterns):
            cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
            if cls is None or not route.startswith("api/v1/"):
                continue
            if RBACPermission not in getattr(cls, "permission_classes", []):
                public.add(cls.__name__)
        # DownloadView: one-time download links (plan 03) - the random single-use token is the
        # permission, and the owner's access is checked again when the link is opened.
        # PublicConfigView: the company name for the login page (display-only, no secrets).
        self.assertEqual(
            public, {"HealthView", "LoginView", "RefreshView", "LogoutView", "DownloadView", "PublicConfigView",
                     "LogoView", "FaviconView", "TcpaWebhookView"}
        )
