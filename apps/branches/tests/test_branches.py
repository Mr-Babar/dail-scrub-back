from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.accounts.models import Position
from apps.accounts.tests.factories import make_branch, make_user

URL = "/api/v1/branches/"


class BranchApiTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.lahore = make_branch("Lahore")
        self.karachi = make_branch("Karachi")
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        self.head = make_user("head@x.com", position=Position.BRANCH_HEAD, branch=self.lahore)
        self.emp = make_user("emp@x.com", branch=self.lahore)

    def test_company_admin_lists_all(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(URL).data["count"], 2)

    def test_branch_users_see_only_own_branch(self):
        for user in (self.head, self.emp):
            self.client.force_authenticate(user)
            res = self.client.get(URL)
            self.assertEqual([b["id"] for b in res.data["results"]], [str(self.lahore.pk)])
            self.assertEqual(self.client.get(f"{URL}{self.karachi.pk}/").status_code, 404)

    def test_only_company_admin_writes(self):
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.post(URL, {"name": "Quetta"}, format="json").status_code, 403)
        self.assertEqual(
            self.client.patch(f"{URL}{self.lahore.pk}/", {"name": "X"}, format="json").status_code, 403
        )
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(URL, {"name": "Quetta"}, format="json").status_code, 201)

    def test_duplicate_name_case_insensitive(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post(URL, {"name": "  LAHORE "}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("name", res.data["error"]["details"])

    def test_no_delete(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(f"{URL}{self.karachi.pk}/").status_code, 405)

    def test_anonymous_rejected(self):
        self.assertEqual(self.client.get(URL).status_code, 401)
