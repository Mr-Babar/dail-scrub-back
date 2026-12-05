"""
TCPA result columns on the engine's per-number table scrub_jobnumber (plan 04, section 5).

    tcpa_status      0 pending / 1 clean / 2 flagged / 3 error  (TCPA Litigator)
    tcpa_reason_id   "Federal DNC | State DNC" ...   -> tcpa_tcpacode
    tcpa_from_cache  true = database (free), false = paid API
    tcpab_status     TCPA Blacklist (waiting for its new API key)

Adding a column with a constant default is instant in PostgreSQL 11+ (no table rewrite).
"""
from django.db import migrations

from apps.common.partitions import require_postgresql

STATUS = "smallint NOT NULL DEFAULT 0 CHECK ({} BETWEEN 0 AND 3)"

FORWARD = f"""
ALTER TABLE scrub_jobnumber
    ADD COLUMN tcpa_status     {STATUS.format("tcpa_status")},
    ADD COLUMN tcpa_reason_id  smallint NULL REFERENCES tcpa_tcpacode (id),
    ADD COLUMN tcpa_from_cache boolean  NULL,
    ADD COLUMN tcpab_status    {STATUS.format("tcpab_status")};
"""

BACKWARD = """
ALTER TABLE scrub_jobnumber
    DROP COLUMN IF EXISTS tcpab_status,
    DROP COLUMN IF EXISTS tcpa_from_cache,
    DROP COLUMN IF EXISTS tcpa_reason_id,
    DROP COLUMN IF EXISTS tcpa_status;
"""


def forwards(apps, schema_editor):
    require_postgresql(schema_editor)
    schema_editor.execute(FORWARD, params=None)


def backwards(apps, schema_editor):
    schema_editor.execute(BACKWARD, params=None)


class Migration(migrations.Migration):
    dependencies = [
        ("tcpa", "0002_partitioned_tables"),
        ("scrub", "0003_contact_name_and_tcpa_features"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
