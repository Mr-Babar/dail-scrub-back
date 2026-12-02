"""Custom roles (plan 01 section 11): positions + company roles + branch roles."""
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, APITestCase, force_authenticate
from rest_framework.views import APIView

from apps.accounts.models import Position, User
from apps.accounts.tests.factories import (
    PASSWORD, give_role, make_branch, make_role, make_user, standard_role_for,
)
from apps.audit.models import AuditAction, AuditLog
from apps.rbac import services
from apps.rbac.catalog import ALL_CODES, default_codes
from apps.rbac.models import Permission, Role, RolePermission, UserRole
from apps.rbac.sync import sync_catalog

BH, EMP = Position.BRANCH_HEAD, Position.EMPLOYEE
ROLES = "/api/v1/roles/"


def codes_of(role):
    return set(RolePermission.objects.filter(role=role).values_list("permission__code", flat=True))


class Base(APITestCase):
    def setUp(self):
        cache.clear()
        self.lahore = make_branch("Lahore")
        self.karachi = make_branch("Karachi")
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        # Ali: Branch Head of Lahore with BLA + Suppression on top of the standard role.
        self.ali = make_user("ali@x.com", position=BH, branch=self.lahore)
        self.ali_features = make_role(
            "Senior Branch Head", ["roles.manage", "scrub.bla", "scrub.suppression"], position=BH
        )
        give_role(self.ali, self.ali_features)
        self.head2 = make_user("head2@x.com", position=BH, branch=self.lahore)
        self.sara = make_user("sara@x.com", branch=self.lahore)
        self.usman = make_user("usman@x.com", branch=self.karachi)

    def as_user(self, user):
        self.client.force_authenticate(user)

    def create_role(self, **body):
        body.setdefault("position", EMP)
        body.setdefault("permissions", [])
        return self.client.post(ROLES, body, format="json")

    def set_roles(self, user, roles):
        return self.client.put(
            f"/api/v1/users/{user.pk}/roles/", {"roles": [str(r.pk) for r in roles]}, format="json"
        )


# ====================================================================== effective permissions
class EffectivePermissionTests(Base):
    def test_standard_roles_match_catalog_defaults(self):
        for position in (BH, EMP):
            self.assertEqual(codes_of(standard_role_for(position)), set(default_codes(position)))
        self.assertEqual(services.effective_permissions(self.sara), set(default_codes(EMP)))

    def test_company_admin_has_everything_without_roles_or_queries(self):
        self.assertFalse(UserRole.objects.filter(user=self.admin).exists())
        root = User.objects.create_superuser(email="root@x.com", password=PASSWORD)
        for user in (self.admin, root):
            with self.assertNumQueries(0):
                self.assertEqual(services.effective_permissions(user), ALL_CODES)

    def test_union_of_several_roles_and_removal_on_next_request(self):
        scrub = make_role("Scrub Team", ["scrub.bla"], branch=self.lahore)
        reports = make_role("Report Viewer", ["scrub.jobs.download"])
        give_role(self.sara, scrub)
        give_role(self.sara, reports)
        self.as_user(self.sara)
        perms = set(self.client.get("/api/v1/auth/me/").data["permissions"])
        self.assertIn("scrub.bla", perms)
        UserRole.objects.filter(user=self.sara, role=scrub).delete()
        perms = set(self.client.get("/api/v1/auth/me/").data["permissions"])
        self.assertNotIn("scrub.bla", perms)
        self.assertIn("scrub.jobs.download", perms)  # still there from the other roles

    def test_effective_permissions_is_one_query_then_cached(self):
        with self.assertNumQueries(1):
            services.effective_permissions(self.ali)
            services.effective_permissions(self.ali)

    def test_me_shows_position_roles_and_permissions(self):
        self.as_user(self.ali)
        res = self.client.get("/api/v1/auth/me/")
        self.assertEqual(res.data["position"], BH)
        self.assertEqual(
            [r["name"] for r in res.data["roles"]], ["Branch Head — Standard", "Senior Branch Head"]
        )
        self.assertIn("scrub.suppression", res.data["permissions"])


# ====================================================================== secure by default
class _UndeclaredView(APIView):
    def get(self, request):  # pragma: no cover - must never run
        raise AssertionError("should be blocked")


class SecureByDefaultTests(TestCase):
    def test_undeclared_action_is_denied(self):
        user = make_user("a@x.com", position=Position.COMPANY_ADMIN)
        request = APIRequestFactory().get("/x/")
        force_authenticate(request, user=user)
        response = _UndeclaredView.as_view()(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["error"]["code"], "permission_denied")

    def test_anonymous_gets_401(self):
        self.assertEqual(self.client.get("/api/v1/permissions/").status_code, 401)


# ====================================================================== creating roles
class CreateRoleTests(Base):
    def test_branch_head_creates_branch_role_with_his_permissions(self):
        self.as_user(self.ali)
        res = self.create_role(name="Lahore Scrub Team", permissions=["scrub.bla", "scrub.suppression"])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["scope"], "branch")
        self.assertEqual(res.data["branch"]["id"], str(self.lahore.pk))
        self.assertEqual(res.data["position"], EMP)
        self.assertEqual(res.data["abilities"], {"edit": True, "delete": True, "assign": True})
        row = AuditLog.objects.get(action=AuditAction.ROLE_CREATED)
        self.assertEqual(row.changes["permissions"], ["scrub.bla", "scrub.suppression"])
        self.assertEqual(row.branch_id, self.lahore.pk)

    def test_branch_head_cannot_add_permission_he_lacks(self):
        self.as_user(self.ali)
        res = self.create_role(name="VoIP Team", permissions=["scrub.bla", "scrub.voip"])
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error"]["details"]["missing"], ["scrub.voip"])
        self.assertFalse(Role.objects.filter(name="VoIP Team").exists())

    def test_branch_head_cannot_create_for_other_branch_or_branch_heads(self):
        self.as_user(self.ali)
        self.assertEqual(self.create_role(name="X", branch=str(self.karachi.pk)).status_code, 400)
        self.assertEqual(self.create_role(name="Y", position=BH).status_code, 400)

    def test_branch_head_needs_roles_manage(self):
        self.as_user(self.head2)  # standard role only: no roles.manage
        self.assertEqual(self.create_role(name="X").status_code, 403)

    def test_position_limits(self):
        self.as_user(self.admin)
        res = self.create_role(name="Bad", permissions=["users.create"])  # employee role
        self.assertEqual(res.status_code, 400)
        self.assertIn("permissions", res.data["error"]["details"])
        res = self.create_role(name="Bad2", position=BH, permissions=["branches.manage"])
        self.assertEqual(res.status_code, 400)

    def test_company_admin_creates_company_and_branch_roles(self):
        self.as_user(self.admin)
        res = self.create_role(name="Senior", position=BH, permissions=["users.view", "scrub.voip"])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["scope"], "company")
        res = self.create_role(name="Team", branch=str(self.lahore.pk), permissions=["scrub.bla"])
        self.assertEqual(res.status_code, 201, res.data)
        res = self.create_role(name="Bad", branch=str(self.lahore.pk), position=BH)
        self.assertEqual(res.status_code, 400)  # branch roles are for employees

    def test_company_admin_branch_role_respects_branch_ceiling(self):
        """No active Lahore Branch Head has VoIP -> a Lahore role cannot contain it."""
        self.as_user(self.admin)
        res = self.create_role(name="Team", branch=str(self.lahore.pk), permissions=["scrub.voip"])
        self.assertEqual(res.status_code, 400)

    def test_names_unique_per_scope_case_insensitive(self):
        self.as_user(self.admin)
        self.assertEqual(self.create_role(name="Team", branch=str(self.lahore.pk)).status_code, 201)
        self.assertEqual(self.create_role(name="TEAM", branch=str(self.lahore.pk)).status_code, 400)
        self.assertEqual(self.create_role(name="team", branch=str(self.karachi.pk)).status_code, 201)
        self.assertEqual(self.create_role(name="team").status_code, 201)  # company scope

    def test_database_constraints(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Role.objects.create(name="X", position=BH, branch=self.lahore)  # branch role for BH
        with self.assertRaises(IntegrityError), transaction.atomic():
            Role.objects.create(name="Y", position=EMP, is_system=True)  # 2nd system role
        make_role("Dup", [], branch=self.lahore)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Role.objects.create(name="dup", position=EMP, branch=self.lahore)


# ====================================================================== seeing / editing roles
class RoleScopeTests(Base):
    def setUp(self):
        super().setUp()
        self.lahore_team = make_role("Lahore Team", ["scrub.bla"], branch=self.lahore)
        self.karachi_team = make_role("Karachi Team", [], branch=self.karachi)

    def names(self, **params):
        return {r["name"] for r in self.client.get(ROLES, params).data["results"]}

    def test_branch_head_sees_only_his_own_branch_roles(self):
        """Company roles are Company Admin business: a Branch Head never sees them."""
        self.as_user(self.ali)
        self.assertEqual(self.names(), {"Lahore Team"})
        self.assertEqual(self.names(scope="company"), set())
        self.assertEqual(self.client.get(f"{ROLES}{self.karachi_team.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"{ROLES}{self.ali_features.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"{ROLES}{standard_role_for(EMP).pk}/").status_code, 404)

    def test_filters(self):
        self.as_user(self.admin)
        self.assertEqual(self.names(scope="branch"), {"Lahore Team", "Karachi Team"})
        self.assertEqual(self.names(scope="branch", branch=str(self.karachi.pk)), {"Karachi Team"})
        self.assertEqual(self.names(assignable_to=str(self.usman.pk)), {"Employee — Standard", "Karachi Team"})

    def test_branch_head_cannot_edit_company_or_system_roles(self):
        self.as_user(self.ali)
        std = standard_role_for(EMP)
        res = self.client.patch(f"{ROLES}{std.pk}/", {"name": "Hacked"}, format="json")
        self.assertEqual(res.status_code, 404)  # not even visible
        self.assertEqual(self.client.delete(f"{ROLES}{std.pk}/").status_code, 404)

    def test_edit_branch_role_only_with_held_permissions(self):
        self.as_user(self.ali)
        url = f"{ROLES}{self.lahore_team.pk}/"
        res = self.client.patch(url, {"permissions": ["scrub.bla", "scrub.suppression"]}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        res = self.client.patch(url, {"permissions": ["scrub.bla", "scrub.voip"]}, format="json")
        self.assertEqual(res.status_code, 403)
        row = AuditLog.objects.get(action=AuditAction.ROLE_UPDATED)
        self.assertEqual(row.changes, {"permissions_added": ["scrub.suppression"]})

    def test_position_and_branch_are_immutable(self):
        self.as_user(self.admin)
        url = f"{ROLES}{self.lahore_team.pk}/"
        self.client.patch(url, {"position": BH, "branch": str(self.karachi.pk)}, format="json")
        self.lahore_team.refresh_from_db()
        self.assertEqual((self.lahore_team.position, self.lahore_team.branch_id), (EMP, self.lahore.pk))

    def test_delete_rules(self):
        self.as_user(self.admin)
        give_role(self.sara, self.lahore_team)
        res = self.client.delete(f"{ROLES}{self.lahore_team.pk}/")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data["error"]["code"], "role_in_use")
        self.assertEqual(res.data["error"]["details"], {"user_count": 1})
        self.assertEqual(self.client.delete(f"{ROLES}{standard_role_for(EMP).pk}/").status_code, 400)
        self.assertEqual(self.client.delete(f"{ROLES}{self.karachi_team.pk}/").status_code, 204)
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.ROLE_DELETED).exists())

    def test_roles_list_query_count_is_fixed(self):
        for i in range(8):
            make_role(f"R{i}", ["scrub.bla"], branch=self.lahore)
        self.as_user(self.ali)
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(ROLES, {"page_size": 100})
        self.assertEqual(res.status_code, 200)
        data = [q for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
        # caller permissions + count + page (with user_count) + permissions of all roles
        self.assertEqual(len(data), 4, [q["sql"] for q in data])


# ====================================================================== giving roles
class AssignRoleTests(Base):
    def setUp(self):
        super().setUp()
        self.scrub_team = make_role("Lahore Scrub Team", ["scrub.bla", "scrub.suppression"], branch=self.lahore)
        self.voip_team = make_role("VoIP Team", ["scrub.voip"])  # company role for employees

    def test_branch_head_gives_role_to_own_employee(self):
        self.as_user(self.ali)
        res = self.set_roles(self.sara, [standard_role_for(EMP), self.scrub_team])
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("scrub.suppression", res.data["effective"])
        self.assertEqual(
            AuditLog.objects.get(action=AuditAction.ROLE_ASSIGNED).changes["role"], "Lahore Scrub Team"
        )

    def test_can_change_lists_only_roles_he_may_give(self):
        self.as_user(self.ali)
        res = self.client.get(f"/api/v1/users/{self.sara.pk}/roles/")
        self.assertIn(str(self.scrub_team.pk), res.data["can_change"])
        self.assertNotIn(str(self.voip_team.pk), res.data["can_change"])

    def test_branch_head_cannot_give_company_roles(self):
        self.as_user(self.ali)
        res = self.set_roles(self.sara, [self.voip_team])
        self.assertEqual(res.status_code, 400)  # he cannot even see it
        self.assertIn("roles", res.data["error"]["details"])

    def test_branch_head_cannot_give_branch_role_with_permission_he_lacks(self):
        # head2 (same branch) has VoIP, so a Lahore role may contain it - but Ali has no VoIP.
        give_role(self.head2, make_role("VoIP Head", ["scrub.voip"], position=BH))
        lahore_voip = make_role("Lahore VoIP", ["scrub.voip"], branch=self.lahore)
        self.as_user(self.ali)
        res = self.set_roles(self.sara, [lahore_voip])
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error"]["details"]["missing"], ["scrub.voip"])

    def test_company_roles_of_employee_are_kept_untouched(self):
        give_role(self.sara, self.voip_team)  # given by the Company Admin
        self.as_user(self.ali)
        # Ali sends only his branch role; Sara's company roles must NOT be removed.
        res = self.set_roles(self.sara, [self.scrub_team])
        self.assertEqual(res.status_code, 200, res.data)
        held = {r["name"] for r in res.data["roles"]}
        self.assertEqual(held, {"Employee — Standard", "VoIP Team", "Lahore Scrub Team"})
        self.assertFalse(AuditLog.objects.filter(action=AuditAction.ROLE_UNASSIGNED).exists())
        # held company roles are shown read-only and are never in can_change
        self.assertNotIn(str(self.voip_team.pk), res.data["can_change"])

    def test_scope_and_hierarchy(self):
        self.as_user(self.ali)
        self.assertEqual(self.set_roles(self.usman, []).status_code, 404)  # other branch
        self.assertEqual(self.set_roles(self.head2, []).status_code, 403)  # another Branch Head
        self.as_user(self.sara)
        self.assertEqual(self.client.get(f"/api/v1/users/{self.sara.pk}/roles/").status_code, 403)

    def test_role_must_fit_user(self):
        self.as_user(self.admin)
        self.assertEqual(self.set_roles(self.usman, [self.scrub_team]).status_code, 400)  # Lahore role
        self.assertEqual(self.set_roles(self.ali, [self.voip_team]).status_code, 400)  # employee role

    def test_database_trigger_rejects_misfit_assignment(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserRole.objects.create(user=self.usman, role=self.scrub_team)
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserRole.objects.create(user=self.ali, role=self.voip_team)

    def test_users_list_shows_role_chips_and_abilities(self):
        give_role(self.sara, self.scrub_team)
        self.as_user(self.ali)
        rows = {r["email"]: r for r in self.client.get("/api/v1/users/").data["results"]}
        self.assertEqual(
            [r["name"] for r in rows["sara@x.com"]["roles"]], ["Employee — Standard", "Lahore Scrub Team"]
        )
        self.assertTrue(rows["sara@x.com"]["abilities"]["manage_roles"])
        self.assertFalse(rows["head2@x.com"]["abilities"]["manage_roles"])

    def test_create_user_with_roles_or_standard(self):
        self.as_user(self.ali)
        body = {"name": "N", "email": "n@x.com", "position": EMP, "password": "Very-Str0ng-Password!"}
        res = self.client.post("/api/v1/users/", body, format="json")
        self.assertEqual([r["name"] for r in res.data["roles"]], ["Employee — Standard"])
        body.update(email="m@x.com", roles=[str(self.scrub_team.pk)])
        res = self.client.post("/api/v1/users/", body, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual([r["name"] for r in res.data["roles"]], ["Lahore Scrub Team"])
        body.update(email="k@x.com", roles=[str(self.voip_team.pk)])  # a company role
        self.assertEqual(self.client.post("/api/v1/users/", body, format="json").status_code, 400)
        self.assertFalse(User.objects.filter(email="k@x.com").exists())  # all or nothing


# ====================================================================== ceiling (rule 8) + moves (rule 9)
class CeilingTests(Base):
    def setUp(self):
        super().setUp()
        self.scrub_team = make_role("Lahore Scrub Team", ["scrub.bla", "scrub.suppression"], branch=self.lahore)
        give_role(self.sara, self.scrub_team)

    def test_admin_removes_permission_from_head_role_cascades(self):
        self.as_user(self.admin)
        res = self.client.patch(
            f"{ROLES}{self.ali_features.pk}/",
            {"permissions": ["roles.manage", "scrub.bla"]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(codes_of(self.scrub_team), {"scrub.bla"})
        self.assertNotIn("scrub.suppression", services.effective_permissions(self.sara))
        row = AuditLog.objects.get(action=AuditAction.ROLE_PERMISSION_AUTO_REMOVED)
        self.assertEqual(row.changes["permission"], "scrub.suppression")
        self.assertEqual(row.branch_id, self.lahore.pk)

    def test_permission_stays_while_another_head_has_it(self):
        give_role(self.head2, make_role("Suppression Head", ["scrub.suppression"], position=BH))
        self.as_user(self.admin)
        self.set_roles(self.ali, [standard_role_for(BH)])  # Ali loses his feature role
        self.assertEqual(codes_of(self.scrub_team), {"scrub.suppression"})  # head2 still has it

    def test_deactivating_head_applies_ceiling(self):
        lone = make_branch("Quetta")
        head = make_user("q.head@x.com", position=BH, branch=lone)
        give_role(head, self.ali_features)
        team = make_role("Quetta Team", ["scrub.bla"], branch=lone)
        other = make_user("q.head2@x.com", position=BH, branch=lone)
        self.as_user(self.admin)
        self.client.post(f"/api/v1/users/{head.pk}/deactivate/")
        self.assertEqual(codes_of(team), set())  # the remaining head (other) has no BLA
        self.assertTrue(other.pk)

    def test_branch_without_active_head_is_left_alone(self):
        """Decision E: deactivating the only head must not wipe the team's roles."""
        lone = make_branch("Quetta")
        head = make_user("q.head@x.com", position=BH, branch=lone)
        give_role(head, self.ali_features)
        team = make_role("Quetta Team", ["scrub.bla"], branch=lone)
        self.as_user(self.admin)
        self.client.post(f"/api/v1/users/{head.pk}/deactivate/")
        self.assertEqual(codes_of(team), {"scrub.bla"})

    def test_moving_user_removes_misfit_roles_and_gives_standard(self):
        self.as_user(self.admin)
        res = self.client.patch(
            f"/api/v1/users/{self.sara.pk}/", {"branch": str(self.karachi.pk)}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([r["name"] for r in res.data["roles"]], ["Employee — Standard"])
        row = AuditLog.objects.get(action=AuditAction.ROLE_UNASSIGNED)
        self.assertEqual(row.changes["role"], "Lahore Scrub Team")

    def test_promoting_employee_to_branch_head(self):
        self.as_user(self.admin)
        res = self.client.patch(f"/api/v1/users/{self.sara.pk}/", {"position": BH}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([r["name"] for r in res.data["roles"]], ["Branch Head — Standard"])


# ====================================================================== catalog sync
class SyncTests(TestCase):
    def test_sync_is_idempotent_and_keeps_admin_edits(self):
        std = standard_role_for(BH)
        RolePermission.objects.filter(role=std, permission__code="users.view").delete()
        self.assertEqual(sync_catalog(), {"created": [], "updated": [], "deactivated": []})
        self.assertNotIn("users.view", codes_of(std))

    def test_removed_code_is_switched_off_not_deleted(self):
        Permission.objects.create(code="old.thing", name="Old", category="users")
        sync_catalog()
        self.assertFalse(Permission.objects.get(code="old.thing").is_active)

    def test_new_code_goes_into_standard_roles_of_default_positions(self):
        Permission.objects.filter(code="scrub.jobs.view").update(code="tmp.renamed")
        RolePermission.objects.filter(permission__code="tmp.renamed").delete()
        sync_catalog()
        self.assertIn("scrub.jobs.view", codes_of(standard_role_for(BH)))
        self.assertIn("scrub.jobs.view", codes_of(standard_role_for(EMP)))

    def test_safety_net_removes_disallowed_permissions(self):
        std = standard_role_for(EMP)
        RolePermission.objects.create(role=std, permission=Permission.objects.get(code="users.create"))
        sync_catalog()
        self.assertNotIn("users.create", codes_of(std))

    def test_code_format_enforced_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Permission.objects.create(code="Bad Code", name="x", category="users")
