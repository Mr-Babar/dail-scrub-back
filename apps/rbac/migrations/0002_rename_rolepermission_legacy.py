"""Step 1 of section 11: keep the old per-position table (data kept) under a legacy name."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("rbac", "0001_initial"),
        ("accounts", "0002_rename_role_to_position"),
    ]

    operations = [
        migrations.RenameModel(old_name="RolePermission", new_name="LegacyPositionPermission"),
    ]
