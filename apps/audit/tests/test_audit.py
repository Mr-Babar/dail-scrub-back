from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.accounts.models import Position
from apps.accounts.tests.factories import PASSWORD, make_branch, make_user
from apps.audit.models import AuditAction, AuditLog

URL = "/api/v1/audit/"


class AuditTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.lahore = make_branch("Lahore")
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        self.head = make_user("head@x.com", position=Position.BRANCH_HEAD, branch=self.lahore)
        self.emp = make_user("emp@x.com", branch=self.lahore)
        self.client.force_authenticate(self.admin)

    def actions(self):
        return list(AuditLog.objects.order_by("created_at").values_list("action", flat=True))

    def test_user_lifecycle_is_audited(self):
        res = self.client.post(
            "/api/v1/users/",
            {"name": "New", "email": "new@x.com", "position": "employee",
             "branch": str(self.lahore.pk), "password": "Very-Str0ng-Password!"},
            format="json",
        )
        uid = res.data["id"]
        self.client.patch(f"/api/v1/users/{uid}/", {"name": "Renamed"}, format="json")
        self.client.post(f"/api/v1/users/{uid}/deactivate/")
        self.client.post(f"/api/v1/users/{uid}/activate/")
        self.assertEqual(
            self.actions(),
            [AuditAction.USER_CREATED, AuditAction.ROLE_ASSIGNED, AuditAction.USER_UPDATED,
             AuditAction.USER_DEACTIVATED, AuditAction.USER_ACTIVATED],
        )
        update = AuditLog.objects.get(action=AuditAction.USER_UPDATED)
        self.assertEqual(update.changes, {"name": {"from": "New", "to": "Renamed"}})
        self.assertEqual(update.actor_email, "admin@x.com")
        self.assertEqual(update.branch_id, self.lahore.pk)
        self.assertEqual(update.ip, "127.0.0.1")

    def test_no_op_changes_are_not_audited(self):
        self.client.patch(f"/api/v1/users/{self.emp.pk}/", {"name": self.emp.name}, format="json")
        self.client.post(f"/api/v1/users/{self.emp.pk}/activate/")  # already active
        self.assertEqual(self.actions(), [])

    def test_branch_changes_are_audited(self):
        res = self.client.post("/api/v1/branches/", {"name": "Quetta"}, format="json")
        self.client.patch(f"/api/v1/branches/{res.data['id']}/", {"is_active": False}, format="json")
        row = AuditLog.objects.get(action=AuditAction.BRANCH_UPDATED)
        self.assertEqual(row.changes, {"is_active": {"from": True, "to": False}})

    def test_password_change_is_audited(self):
        self.client.force_authenticate(self.emp)
        self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": PASSWORD, "new_password": "Brand-New-Str0ng-Pass!"},
            format="json",
        )
        self.assertEqual(self.actions(), [AuditAction.USER_PASSWORD_CHANGED])

    def test_failed_change_leaves_no_audit_row(self):
        self.client.patch(f"/api/v1/users/{self.emp.pk}/", {"position": "king"}, format="json")
        self.assertEqual(self.actions(), [])

    def test_audit_log_is_append_only_in_database(self):
        self.client.patch(f"/api/v1/users/{self.emp.pk}/", {"name": "X"}, format="json")
        row = AuditLog.objects.get()
        with self.assertRaises(DatabaseError), transaction.atomic():
            AuditLog.objects.filter(pk=row.pk).update(action=AuditAction.USER_CREATED)
        with self.assertRaises(DatabaseError), transaction.atomic():
            AuditLog.objects.filter(pk=row.pk).delete()
        self.assertTrue(AuditLog.objects.filter(pk=row.pk).exists())

    def test_audit_endpoint_access(self):
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.get(URL).status_code, 403)  # not in default bundle
        self.client.force_authenticate(self.emp)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_audit_filters_and_query_count(self):
        for i in range(5):
            self.client.patch(f"/api/v1/users/{self.emp.pk}/", {"name": f"Name {i}"}, format="json")
        self.client.post(f"/api/v1/users/{self.emp.pk}/deactivate/")
        res = self.client.get(URL, {"action": "user.deactivated"})
        self.assertEqual(res.data["count"], 1)
        res = self.client.get(URL, {"target_id": str(self.emp.pk)})
        self.assertEqual(res.data["count"], 6)
        first = res.data["results"][0]
        self.assertEqual(first["actor"], {"id": str(self.admin.pk), "email": "admin@x.com"})
        self.assertEqual(first["branch"]["name"], "Lahore")
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(URL, {"page_size": 100})
        data = [q for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
        self.assertEqual(len(data), 2)  # count + page (actor email is a snapshot, no join)
