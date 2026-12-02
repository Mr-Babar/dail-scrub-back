from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.accounts.models import Position, User

from .factories import PASSWORD, make_branch, make_user

URL = "/api/v1/users/"


class UserApiTestBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.lahore = make_branch("Lahore")
        self.karachi = make_branch("Karachi")
        self.superuser = User.objects.create_superuser(email="root@x.com", password=PASSWORD)
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        self.head_lhr = make_user("head.lhr@x.com", position=Position.BRANCH_HEAD, branch=self.lahore)
        self.head2_lhr = make_user("head2.lhr@x.com", position=Position.BRANCH_HEAD, branch=self.lahore)
        self.emp_lhr = make_user("emp.lhr@x.com", branch=self.lahore)
        self.head_khi = make_user("head.khi@x.com", position=Position.BRANCH_HEAD, branch=self.karachi)
        self.emp_khi = make_user("emp.khi@x.com", branch=self.karachi)

    def as_user(self, user):
        self.client.force_authenticate(user)

    def emails(self, response):
        return {u["email"] for u in response.data["results"]}


class BranchIsolationTests(UserApiTestBase):
    def test_branch_head_sees_only_own_branch(self):
        self.as_user(self.head_lhr)
        res = self.client.get(URL)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.emails(res), {"head.lhr@x.com", "head2.lhr@x.com", "emp.lhr@x.com"})

    def test_branch_head_cannot_open_other_branch_user(self):
        self.as_user(self.head_lhr)
        self.assertEqual(self.client.get(f"{URL}{self.emp_khi.pk}/").status_code, 404)
        self.assertEqual(
            self.client.patch(f"{URL}{self.emp_khi.pk}/", {"name": "x"}, format="json").status_code, 404
        )
        self.assertEqual(self.client.post(f"{URL}{self.emp_khi.pk}/deactivate/").status_code, 404)

    def test_branch_head_cannot_filter_into_other_branch(self):
        self.as_user(self.head_lhr)
        res = self.client.get(URL, {"branch": str(self.karachi.pk)})
        self.assertEqual(res.data["count"], 0)

    def test_company_admin_sees_all_branches_but_not_superuser(self):
        self.as_user(self.admin)
        res = self.client.get(URL, {"page_size": 100})
        self.assertIn("emp.khi@x.com", self.emails(res))
        self.assertIn("emp.lhr@x.com", self.emails(res))
        self.assertNotIn("root@x.com", self.emails(res))

    def test_company_admin_branch_filter(self):
        self.as_user(self.admin)
        res = self.client.get(URL, {"branch": str(self.karachi.pk)})
        self.assertEqual(self.emails(res), {"head.khi@x.com", "emp.khi@x.com"})

    def test_employee_gets_403(self):
        self.as_user(self.emp_lhr)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_list_has_no_n_plus_one(self):
        for i in range(15):
            make_user(f"extra{i}@x.com", branch=self.lahore if i % 2 else self.karachi)
        self.as_user(self.admin)
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(URL, {"page_size": 100})
        self.assertEqual(res.status_code, 200)
        # count + page + ONE query for all role chips, nothing per row (force_authenticate skips
        # the auth query; SAVEPOINTs come from ATOMIC_REQUESTS and are not data queries)
        data_queries = [q for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
        self.assertEqual(len(data_queries), 3, [q["sql"] for q in data_queries])


class CreateUserTests(UserApiTestBase):
    def payload(self, **extra):
        data = {
            "name": "New Person",
            "email": "new@x.com",
            "position": Position.EMPLOYEE,
            "password": "Very-Str0ng-Password!",
        }
        data.update(extra)
        return data

    def test_branch_head_creates_employee_in_own_branch_even_if_branch_omitted(self):
        self.as_user(self.head_lhr)
        res = self.client.post(URL, self.payload(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["branch"]["id"], str(self.lahore.pk))
        self.assertTrue(res.data["must_change_password"])
        self.assertEqual(User.objects.get(email="new@x.com").created_by, self.head_lhr)

    def test_branch_head_cannot_create_in_other_branch(self):
        self.as_user(self.head_lhr)
        res = self.client.post(URL, self.payload(branch=str(self.karachi.pk)), format="json")
        self.assertEqual(res.status_code, 400)

    def test_branch_head_cannot_create_branch_head_or_admin(self):
        self.as_user(self.head_lhr)
        for role in (Position.BRANCH_HEAD, Position.COMPANY_ADMIN):
            res = self.client.post(URL, self.payload(position=role), format="json")
            self.assertEqual(res.status_code, 400)
            self.assertIn("position", res.data["error"]["details"])

    def test_company_admin_creates_branch_head(self):
        self.as_user(self.admin)
        res = self.client.post(
            URL, self.payload(position=Position.BRANCH_HEAD, branch=str(self.karachi.pk)), format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)

    def test_company_admin_must_pick_branch(self):
        self.as_user(self.admin)
        res = self.client.post(URL, self.payload(), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("branch", res.data["error"]["details"])

    def test_company_admin_cannot_create_company_admin(self):
        self.as_user(self.admin)
        res = self.client.post(URL, self.payload(position=Position.COMPANY_ADMIN), format="json")
        self.assertEqual(res.status_code, 400)

    def test_superuser_can_create_company_admin(self):
        self.as_user(self.superuser)
        res = self.client.post(URL, self.payload(position=Position.COMPANY_ADMIN), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["branch"])

    def test_cannot_create_in_inactive_branch(self):
        self.karachi.is_active = False
        self.karachi.save()
        self.as_user(self.admin)
        res = self.client.post(URL, self.payload(branch=str(self.karachi.pk)), format="json")
        self.assertEqual(res.status_code, 400)

    def test_duplicate_email_case_insensitive(self):
        self.as_user(self.admin)
        res = self.client.post(
            URL, self.payload(email="EMP.LHR@x.com", branch=str(self.lahore.pk)), format="json"
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("email", res.data["error"]["details"])

    def test_weak_password_rejected(self):
        self.as_user(self.admin)
        res = self.client.post(URL, self.payload(password="123", branch=str(self.lahore.pk)), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("password", res.data["error"]["details"])


class UpdateAndDeactivateTests(UserApiTestBase):
    def test_branch_head_can_rename_employee(self):
        self.as_user(self.head_lhr)
        res = self.client.patch(f"{URL}{self.emp_lhr.pk}/", {"name": "Renamed"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["name"], "Renamed")

    def test_branch_head_cannot_change_role(self):
        self.as_user(self.head_lhr)
        res = self.client.patch(f"{URL}{self.emp_lhr.pk}/", {"position": Position.BRANCH_HEAD}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_branch_head_cannot_edit_another_branch_head(self):
        self.as_user(self.head_lhr)
        res = self.client.patch(f"{URL}{self.head2_lhr.pk}/", {"name": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.client.post(f"{URL}{self.head2_lhr.pk}/deactivate/").status_code, 403)

    def test_email_cannot_change(self):
        self.as_user(self.admin)
        self.client.patch(f"{URL}{self.emp_lhr.pk}/", {"email": "hacked@x.com"}, format="json")
        self.emp_lhr.refresh_from_db()
        self.assertEqual(self.emp_lhr.email, "emp.lhr@x.com")

    def test_company_admin_moves_user_to_other_branch_and_promotes(self):
        self.as_user(self.admin)
        res = self.client.patch(
            f"{URL}{self.emp_lhr.pk}/",
            {"branch": str(self.karachi.pk), "position": Position.BRANCH_HEAD},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["branch"]["id"], str(self.karachi.pk))
        self.assertEqual(res.data["position"], Position.BRANCH_HEAD)

    def test_cannot_deactivate_yourself(self):
        self.as_user(self.superuser)
        self.assertEqual(self.client.post(f"{URL}{self.superuser.pk}/deactivate/").status_code, 403)

    def test_deactivate_and_activate(self):
        self.as_user(self.head_lhr)
        res = self.client.post(f"{URL}{self.emp_lhr.pk}/deactivate/")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["is_deactivated"])
        res = self.client.post(f"{URL}{self.emp_lhr.pk}/activate/")
        self.assertFalse(res.data["is_deactivated"])

    def test_delete_not_allowed(self):
        self.as_user(self.admin)
        self.assertEqual(self.client.delete(f"{URL}{self.emp_lhr.pk}/").status_code, 405)
