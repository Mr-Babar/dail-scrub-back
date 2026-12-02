"""
User.role -> User.position (plan 01 section 11).

Written by hand so the column is RENAMED (data kept), not dropped and re-added.
Constraints and indexes are renamed to match.
"""
from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("branches", "0001_initial"),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="user", name="user_role_valid"),
        migrations.RemoveConstraint(model_name="user", name="user_branch_matches_role"),
        migrations.RemoveIndex(model_name="user", name="user_branch_role_idx"),
        migrations.RemoveIndex(model_name="user", name="user_role_idx"),
        migrations.RenameField(model_name="user", old_name="role", new_name="position"),
        migrations.AddIndex(
            model_name="user",
            index=models.Index(fields=["branch", "position"], name="user_branch_position_idx"),
        ),
        migrations.AddIndex(
            model_name="user",
            index=models.Index(fields=["position"], name="user_position_idx"),
        ),
        migrations.AddConstraint(
            model_name="user",
            constraint=models.CheckConstraint(
                condition=Q(position__in=["company_admin", "branch_head", "employee"]),
                name="user_position_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="user",
            constraint=models.CheckConstraint(
                condition=Q(position="company_admin", branch__isnull=True)
                | Q(position__in=["branch_head", "employee"], branch__isnull=False),
                name="user_branch_matches_position",
            ),
        ),
    ]
