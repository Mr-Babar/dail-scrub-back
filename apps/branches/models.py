from django.db import models
from django.db.models.functions import Lower

from apps.common.models import TimeStampedModel, UUIDModel


class BranchQuerySet(models.QuerySet):
    def for_user(self, user):
        if user.can_access_all_branches:
            return self
        return self.filter(pk=user.branch_id)


class Branch(UUIDModel, TimeStampedModel):
    """A branch of the (single) company. Owns its own users and data."""

    name = models.CharField(max_length=120)
    address = models.CharField(max_length=255, blank=True, default="")
    phone = models.CharField(max_length=30, blank=True, default="")
    is_active = models.BooleanField(default=True)

    objects = BranchQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        constraints = [
            # "Lahore" and "lahore" are the same branch.
            models.UniqueConstraint(Lower("name"), name="branch_name_ci_unique"),
            models.CheckConstraint(condition=~models.Q(name=""), name="branch_name_not_blank"),
        ]
        indexes = [models.Index(fields=["is_active"], name="branch_is_active_idx")]

    def __str__(self):
        return self.name
