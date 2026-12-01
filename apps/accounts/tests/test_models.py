from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from apps.accounts.models import Role, User

from .factories import make_branch, make_user


class UserConstraintTests(TestCase):
    """These rules are enforced by the DATABASE, even if Python code is bypassed."""

    def setUp(self):
        self.branch = make_branch()

    def test_company_admin_cannot_have_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("a@x.com", role=Role.COMPANY_ADMIN, branch=self.branch)

    def test_branch_head_requires_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("h@x.com", role=Role.BRANCH_HEAD, branch=None)

    def test_employee_requires_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("e@x.com", role=Role.EMPLOYEE, branch=None)

    def test_invalid_role_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=make_user("e@x.com", branch=self.branch).pk).update(role="king")

    def test_email_is_lowercased_and_unique(self):
        user = make_user("Mixed@Case.COM", branch=self.branch)
        self.assertEqual(user.email, "mixed@case.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("MIXED@case.com", branch=self.branch)

    def test_branch_with_users_cannot_be_deleted(self):
        make_user("e@x.com", branch=self.branch)
        with self.assertRaises(ProtectedError):
            self.branch.delete()

    def test_branch_name_case_insensitive_unique(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_branch(name="LAHORE")

    def test_deactivated_means_inactive(self):
        user = make_user("e@x.com", branch=self.branch, is_deactivated=True)
        self.assertFalse(user.is_active)

    def test_password_is_hashed_with_argon2(self):
        user = make_user("e@x.com", branch=self.branch)
        self.assertTrue(user.password.startswith("argon2"))
