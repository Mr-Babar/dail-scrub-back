"""
Shared abstract models.

Every model that belongs to a branch (Tickets, Mail, Announcements, ...) must
inherit from `BranchScopedModel`. That gives it a `branch` foreign key and a
manager with `.for_user(user)`, which is the ONE place where branch data
isolation is decided.
"""
import uuid

from django.db import models


class UUIDModel(models.Model):
    """UUID primary key: ids cannot be guessed or counted by outsiders."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class BranchScopedQuerySet(models.QuerySet):
    """Queryset that knows how to hide other branches' rows."""

    def for_user(self, user):
        # Super user and Company Admin see every branch.
        if user.can_access_all_branches:
            return self
        # Everyone else is locked to their own branch.
        return self.filter(branch_id=user.branch_id)


class BranchScopedModel(UUIDModel, TimeStampedModel):
    # PROTECT: a branch that still owns data can never be deleted by accident.
    branch = models.ForeignKey(
        "branches.Branch",
        on_delete=models.PROTECT,
        related_name="%(app_label)s_%(class)s_set",
    )

    objects = BranchScopedQuerySet.as_manager()

    class Meta:
        abstract = True
