"""
Big scrub engine tables (plan 03, sections 5.1 and 5A). PostgreSQL only.

    scrub_jobnumber   every clean number of a job + results   RANGE(created_on) per day
    scrub_rejectedrow rows removed while cleaning             RANGE(created_on) per day

Both are temporary (SCRUB_FILE_KEEP_DAYS): cleanup drops whole day partitions.
"""
import datetime as dt

from django.db import migrations
from django.utils import timezone

from apps.common.partitions import create_day_partitions, require_postgresql

STATUS = "smallint NOT NULL DEFAULT 0 CHECK ({} BETWEEN 0 AND 3)"

CREATE = f"""
CREATE TABLE scrub_jobnumber (
    created_on         date     NOT NULL,
    job_id             uuid     NOT NULL REFERENCES scrub_scrubjob (id),
    phone              bigint   NOT NULL CHECK (phone BETWEEN 0 AND 9999999999),
    row_number         integer  NOT NULL CHECK (row_number >= 1),
    bla_status         {STATUS.format("bla_status")},
    bla_reason_id      smallint NULL REFERENCES bla_blareason (id),
    bla_country_id     smallint NULL REFERENCES bla_blacountry (id),
    bla_from_cache     boolean  NULL,
    suppression_status {STATUS.format("suppression_status")},
    voip_status        {STATUS.format("voip_status")},
    final_status       {STATUS.format("final_status")},
    PRIMARY KEY (created_on, job_id, phone)
) PARTITION BY RANGE (created_on);
-- downloads by type in file order (clean / flagged / error), and "all" = the three in turn
CREATE INDEX scrub_jobnumber_job_final_row_idx ON scrub_jobnumber (job_id, final_status, row_number);

CREATE TABLE scrub_rejectedrow (
    created_on date        NOT NULL,
    job_id     uuid        NOT NULL REFERENCES scrub_scrubjob (id),
    row_number integer     NOT NULL CHECK (row_number >= 1),
    raw_value  varchar(64) NOT NULL,
    reason     smallint    NOT NULL CHECK (reason BETWEEN 1 AND 3),
    PRIMARY KEY (created_on, job_id, row_number)
) PARTITION BY RANGE (created_on);
"""

DROP = """
DROP TABLE IF EXISTS scrub_rejectedrow;
DROP TABLE IF EXISTS scrub_jobnumber;
"""


def forwards(apps, schema_editor):
    require_postgresql(schema_editor)
    schema_editor.execute(CREATE, params=None)
    start = timezone.localdate() - dt.timedelta(days=1)
    for table in ("scrub_jobnumber", "scrub_rejectedrow"):
        create_day_partitions(table, start, 9)


def backwards(apps, schema_editor):
    schema_editor.execute(DROP, params=None)


class Migration(migrations.Migration):
    dependencies = [
        ("scrub", "0001_initial"),
        ("bla", "0003_partitioned_tables"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
