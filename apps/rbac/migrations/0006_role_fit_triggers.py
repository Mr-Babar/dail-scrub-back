"""
Database-level guarantee (PostgreSQL): a role can only be held by a user it FITS.

  fits = role.position == user.position
         AND (role is a company role OR role.branch == user.branch)

1. rbac_userrole INSERT/UPDATE: a wrong assignment is rejected.
2. accounts_user UPDATE of position/branch: rejected while the user still holds roles that
   would stop fitting. The service removes those roles first (audited), so this only fires
   on a bug or a manual SQL change.
3. rbac_role UPDATE of position/branch: rejected while the role is assigned to users it
   would stop fitting (the API never changes them; this protects against everything else).
"""
from django.db import migrations

CREATE_SQL = r"""
CREATE OR REPLACE FUNCTION rbac_userrole_must_fit() RETURNS trigger AS $$
DECLARE
    r_position varchar; r_branch uuid; u_position varchar; u_branch uuid;
BEGIN
    SELECT position, branch_id INTO r_position, r_branch FROM rbac_role WHERE id = NEW.role_id;
    SELECT position, branch_id INTO u_position, u_branch FROM accounts_user WHERE id = NEW.user_id;
    IF r_position IS DISTINCT FROM u_position
       OR (r_branch IS NOT NULL AND r_branch IS DISTINCT FROM u_branch) THEN
        RAISE EXCEPTION 'role % does not fit user %', NEW.role_id, NEW.user_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS rbac_userrole_fit ON rbac_userrole;
CREATE TRIGGER rbac_userrole_fit
    BEFORE INSERT OR UPDATE ON rbac_userrole
    FOR EACH ROW EXECUTE FUNCTION rbac_userrole_must_fit();


CREATE OR REPLACE FUNCTION rbac_user_roles_still_fit() RETURNS trigger AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM rbac_userrole ur JOIN rbac_role r ON r.id = ur.role_id
        WHERE ur.user_id = NEW.id
          AND (r.position <> NEW.position
               OR (r.branch_id IS NOT NULL AND r.branch_id IS DISTINCT FROM NEW.branch_id))
    ) THEN
        RAISE EXCEPTION 'user % still holds roles that do not fit the new position/branch', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS accounts_user_roles_fit ON accounts_user;
CREATE TRIGGER accounts_user_roles_fit
    BEFORE UPDATE OF position, branch_id ON accounts_user
    FOR EACH ROW
    WHEN (OLD.position IS DISTINCT FROM NEW.position OR OLD.branch_id IS DISTINCT FROM NEW.branch_id)
    EXECUTE FUNCTION rbac_user_roles_still_fit();


CREATE OR REPLACE FUNCTION rbac_role_holders_still_fit() RETURNS trigger AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM rbac_userrole ur JOIN accounts_user u ON u.id = ur.user_id
        WHERE ur.role_id = NEW.id
          AND (u.position <> NEW.position
               OR (NEW.branch_id IS NOT NULL AND NEW.branch_id IS DISTINCT FROM u.branch_id))
    ) THEN
        RAISE EXCEPTION 'role % is held by users it would no longer fit', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS rbac_role_holders_fit ON rbac_role;
CREATE TRIGGER rbac_role_holders_fit
    BEFORE UPDATE OF position, branch_id ON rbac_role
    FOR EACH ROW
    WHEN (OLD.position IS DISTINCT FROM NEW.position OR OLD.branch_id IS DISTINCT FROM NEW.branch_id)
    EXECUTE FUNCTION rbac_role_holders_still_fit();
"""

DROP_SQL = r"""
DROP TRIGGER IF EXISTS rbac_role_holders_fit ON rbac_role;
DROP FUNCTION IF EXISTS rbac_role_holders_still_fit();
DROP TRIGGER IF EXISTS accounts_user_roles_fit ON accounts_user;
DROP FUNCTION IF EXISTS rbac_user_roles_still_fit();
DROP TRIGGER IF EXISTS rbac_userrole_fit ON rbac_userrole;
DROP FUNCTION IF EXISTS rbac_userrole_must_fit();
"""


def forwards(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(CREATE_SQL, params=None)


def backwards(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(DROP_SQL, params=None)


class Migration(migrations.Migration):
    dependencies = [("rbac", "0005_drop_section10_tables")]

    operations = [migrations.RunPython(forwards, backwards)]
