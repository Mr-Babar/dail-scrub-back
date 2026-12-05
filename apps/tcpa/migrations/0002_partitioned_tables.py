"""
Big TCPA Litigator tables (plan 04, section 5). PostgreSQL only. Same design as BLA:

    tcpa_litigatorflagged  bad numbers, forever     HASH(phone) x32
    tcpa_litigatorclean    good numbers, 7 days     RANGE(checked_on) one partition per day
                                                    (cleanup drops whole days = instant delete)

Phone = BIGINT (10 digits as a number). Reason = SMALLINT id of tcpa_tcpacode
("Federal DNC | State DNC": the reason text holds every status code of the answer).
Only status + reason are kept (decision 2026-12-05): 18 bytes of data per row.
No Data Bank for TCPA (decision 2026-12-05).
"""
import datetime as dt

from django.db import migrations
from django.utils import timezone

from apps.common.partitions import create_day_partitions, hash_partitions_sql, require_postgresql

PARTS = 32
COLD = "autovacuum_vacuum_scale_factor=0.05, autovacuum_analyze_scale_factor=0.02"
PHONE_CHECK = "CHECK (phone BETWEEN 0 AND 9999999999)"
REASON = "smallint NULL REFERENCES tcpa_tcpacode (id)"

CREATE = f"""
CREATE TABLE tcpa_litigatorflagged (
    phone       bigint      NOT NULL {PHONE_CHECK},
    reason_id   {REASON},
    checked_at  timestamptz NOT NULL,
    PRIMARY KEY (phone)
) PARTITION BY HASH (phone);
{hash_partitions_sql("tcpa_litigatorflagged", PARTS, COLD)}

CREATE TABLE tcpa_litigatorclean (
    checked_on  date        NOT NULL,
    phone       bigint      NOT NULL {PHONE_CHECK},
    reason_id   {REASON},
    checked_at  timestamptz NOT NULL,
    PRIMARY KEY (phone, checked_on)
) PARTITION BY RANGE (checked_on);
"""

DROP = """
DROP TABLE IF EXISTS tcpa_litigatorclean;
DROP TABLE IF EXISTS tcpa_litigatorflagged;
"""


def forwards(apps, schema_editor):
    require_postgresql(schema_editor)
    schema_editor.execute(CREATE, params=None)
    create_day_partitions("tcpa_litigatorclean", timezone.localdate() - dt.timedelta(days=8), 17)


def backwards(apps, schema_editor):
    schema_editor.execute(DROP, params=None)


class Migration(migrations.Migration):
    dependencies = [("tcpa", "0001_initial")]

    operations = [migrations.RunPython(forwards, backwards)]
