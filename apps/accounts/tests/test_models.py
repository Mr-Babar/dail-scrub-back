from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from apps.accounts.models import Position, User

from .factories import make_branch, make_user


class UserConstraintTests(TestCase):
    """These rules are enforced by the DATABASE, even if Python code is bypassed."""

    def setUp(self):
        self.branch = make_branch()

    def test_company_admin_cannot_have_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("a@x.com", position=Position.COMPANY_ADMIN, branch=self.branch)

    def test_branch_head_requires_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("h@x.com", position=Position.BRANCH_HEAD, branch=None)

    def test_employee_requires_branch(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("e@x.com", position=Position.EMPLOYEE, branch=None)

    def test_invalid_position_rejected(self):
        user = make_user("e@x.com", branch=self.branch, standard_role=False)
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=user.pk).update(position="king")

    def test_position_change_blocked_while_roles_do_not_fit(self):
        """DB trigger: the service must remove misfit roles first (rule 9)."""
        user = make_user("e@x.com", branch=self.branch)  # holds "Employee — Standard"
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=user.pk).update(position=Position.BRANCH_HEAD)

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
