"""
Big BLA tables (plan 03, sections 5.2 and 5A). PostgreSQL only.

    bla_flaggednumber  bad numbers, forever       HASH(phone) x32
    bla_cleannumber    good numbers, 7 days       RANGE(checked_on) one partition per day
    bla_databank       ONE combined Data Bank     HASH(phone) x32, fillfactor 90
    bla_branchnumber   branch <-> number          HASH(phone) x32, fillfactor 90
    bla_bankcounter    counts (small)

Phone = BIGINT (10 digits as a number). Status / reason / country = SMALLINT.
"""
import datetime as dt

from django.db import migrations
from django.utils import timezone

from apps.common.partitions import create_day_partitions, hash_partitions_sql, require_postgresql

PARTS = 32
HOT = "fillfactor=90, autovacuum_vacuum_scale_factor=0.02, autovacuum_analyze_scale_factor=0.01"
COLD = "autovacuum_vacuum_scale_factor=0.05, autovacuum_analyze_scale_factor=0.02"
PHONE_CHECK = "CHECK (phone BETWEEN 0 AND 9999999999)"

CREATE = f"""
CREATE TABLE bla_flaggednumber (
    phone       bigint      NOT NULL {PHONE_CHECK},
    reason_id   smallint    NULL REFERENCES bla_blareason (id),
    country_id  smallint    NULL REFERENCES bla_blacountry (id),
    is_wireless boolean     NOT NULL DEFAULT false,
    checked_at  timestamptz NOT NULL,
    PRIMARY KEY (phone)
) PARTITION BY HASH (phone);
{hash_partitions_sql("bla_flaggednumber", PARTS, COLD)}

CREATE TABLE bla_cleannumber (
    checked_on  date        NOT NULL,
    phone       bigint      NOT NULL {PHONE_CHECK},
    reason_id   smallint    NULL REFERENCES bla_blareason (id),
    country_id  smallint    NULL REFERENCES bla_blacountry (id),
    is_wireless boolean     NOT NULL DEFAULT false,
    checked_at  timestamptz NOT NULL,
    PRIMARY KEY (phone, checked_on)
) PARTITION BY RANGE (checked_on);

CREATE TABLE bla_databank (
    phone            bigint      NOT NULL {PHONE_CHECK},
    status           smallint    NOT NULL CHECK (status IN (1, 2)),
    reason_id        smallint    NULL REFERENCES bla_blareason (id),
    country_id       smallint    NULL REFERENCES bla_blacountry (id),
    first_checked_at timestamptz NOT NULL,
    last_checked_at  timestamptz NOT NULL,
    times_checked    integer     NOT NULL DEFAULT 1 CHECK (times_checked >= 1),
    CHECK (last_checked_at >= first_checked_at),
    PRIMARY KEY (phone)
) PARTITION BY HASH (phone);
{hash_partitions_sql("bla_databank", PARTS, HOT)}

CREATE TABLE bla_branchnumber (
    branch_id          uuid        NOT NULL REFERENCES branches_branch (id),
    phone              bigint      NOT NULL REFERENCES bla_databank (phone),
    status             smallint    NOT NULL CHECK (status IN (1, 2)),
    first_checked_at   timestamptz NOT NULL,
    last_checked_at    timestamptz NOT NULL,
    last_checked_by_id uuid        NULL REFERENCES accounts_user (id),
    CHECK (last_checked_at >= first_checked_at),
    PRIMARY KEY (branch_id, phone)
) PARTITION BY HASH (phone);
{hash_partitions_sql("bla_branchnumber", PARTS, HOT)}
-- status filter of a branch list (clean / flagged) in phone order
CREATE INDEX bla_branchnumber_status_idx ON bla_branchnumber (branch_id, status, phone);
-- "which branches have this number" when its status changes (option A)
CREATE INDEX bla_branchnumber_phone_idx ON bla_branchnumber (phone);

CREATE TABLE bla_bankcounter (
    scope_id  uuid     NOT NULL,
    area_code smallint NOT NULL CHECK (area_code BETWEEN 0 AND 999),
    status    smallint NOT NULL CHECK (status IN (1, 2)),
    total     bigint   NOT NULL DEFAULT 0 CHECK (total >= 0),
    PRIMARY KEY (scope_id, area_code, status)
);
"""

DROP = """
DROP TABLE IF EXISTS bla_bankcounter;
DROP TABLE IF EXISTS bla_branchnumber;
DROP TABLE IF EXISTS bla_databank;
DROP TABLE IF EXISTS bla_cleannumber;
DROP TABLE IF EXISTS bla_flaggednumber;
"""


def forwards(apps, schema_editor):
    require_postgresql(schema_editor)
    schema_editor.execute(CREATE, params=None)
    create_day_partitions("bla_cleannumber", timezone.localdate() - dt.timedelta(days=8), 17)


def backwards(apps, schema_editor):
    schema_editor.execute(DROP, params=None)


class Migration(migrations.Migration):
    dependencies = [
        ("bla", "0002_apicall_relations"),
        ("branches", "0001_initial"),
        ("accounts", "0002_rename_role_to_position"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
