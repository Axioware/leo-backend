"""
Stage 7.2: the six company-scoped composite foreign keys, structurally and by
behaviour. Rows are inserted with ``save_base()``, which skips the models' own
checks, so it is the DATABASE that refuses. Everything rolls back.
"""

import pytest
from django.db import IntegrityError, transaction

from apps.access.models import AccessChangeLog, MembershipPermission
from apps.accounts.models import MembershipJobRole

from .pg_schema import rows

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

MEMBERSHIP = "accounts_companymembership"
JOBROLE = "accounts_jobrole"

# name -> (table, columns, referenced table)
COMPOSITE = {
    "accounts_mjr_company_membership_fk": ("accounts_membershipjobrole", ["company_id", "membership_id"], MEMBERSHIP),
    "accounts_mjr_company_jobrole_fk": ("accounts_membershipjobrole", ["company_id", "job_role_id"], JOBROLE),
    "access_mp_company_membership_fk": ("access_membershippermission", ["company_id", "membership_id"], MEMBERSHIP),
    "access_mp_company_granted_by_fk": ("access_membershippermission", ["company_id", "granted_by_id"], MEMBERSHIP),
    "access_log_company_actor_fk": ("access_accesschangelog", ["company_id", "actor_id"], MEMBERSHIP),
    "access_log_company_target_fk": ("access_accesschangelog", ["company_id", "target_id"], MEMBERSHIP),
}


@pytest.mark.parametrize("name", list(COMPOSITE))
def test_structure(name):
    table, columns, parent = COMPOSITE[name]
    found = rows(
        """
        SELECT k.contype::text, c.relname, r.relname, k.confmatchtype::text, k.condeferrable,
               k.convalidated, k.confdeltype::text, k.confupdtype::text,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_class r ON r.oid = k.confrelid WHERE k.conname = %s
        """,
        [name],
    )
    assert found == [("f", table, parent, "s", False, True, "a", "a", columns, ["company_id", "id"])]


def refused_by(constraint, instance):
    with pytest.raises(IntegrityError) as err:
        with transaction.atomic():
            instance.save_base(force_insert=True)
    assert err.value.__cause__.sqlstate == "23503"  # foreign_key_violation
    assert err.value.__cause__.diag.constraint_name == constraint


def accepted(instance):
    with transaction.atomic():
        instance.save_base(force_insert=True)
    assert type(instance)._default_manager.filter(pk=instance.pk).exists()


# --- job-role assignments ------------------------------------------------------


def test_assignment_within_a_company_is_accepted(world, roles):
    accepted(MembershipJobRole(company=world["c1"], membership=world["user"], job_role=roles["a_sales"]))


def test_assignment_with_another_companys_membership_is_refused(world, roles):
    refused_by(
        "accounts_mjr_company_membership_fk",
        MembershipJobRole(company=world["c1"], membership=world["other"], job_role=roles["a_sales"]),
    )


def test_assignment_with_another_companys_job_role_is_refused(world, roles):
    refused_by(
        "accounts_mjr_company_jobrole_fk",
        MembershipJobRole(company=world["c1"], membership=world["user"], job_role=roles["b_sales"]),
    )


# --- permission overrides --------------------------------------------------------


def override(world, **kw):
    values = dict(
        company=world["c1"], membership=world["user"],
        permission=world["catalog"]["leads.delete"], effect="grant",
    )
    values.update(kw)
    return MembershipPermission(**values)


def test_override_within_a_company_is_accepted_with_and_without_granted_by(world):
    accepted(override(world, granted_by=world["admin"]))
    accepted(override(world, permission=world["catalog"]["leads.create"], granted_by=None))


def test_override_for_another_companys_membership_is_refused(world):
    refused_by("access_mp_company_membership_fk", override(world, membership=world["other"]))


def test_override_granted_by_another_companys_membership_is_refused(world):
    refused_by("access_mp_company_granted_by_fk", override(world, granted_by=world["other"]))


# --- audit rows --------------------------------------------------------------------


def log_row(world, **kw):
    values = dict(
        company=world["c1"], source="api", actor=world["admin"], target=world["user"],
        kind="access_level", old_value="user", new_value="read_only",
    )
    values.update(kw)
    return AccessChangeLog(**values)


def test_audit_row_within_a_company_is_accepted_and_null_actor_is_allowed(world):
    accepted(log_row(world))
    accepted(log_row(world, source="system", actor=None))  # MATCH SIMPLE


def test_audit_row_with_another_companys_actor_is_refused(world):
    refused_by("access_log_company_actor_fk", log_row(world, actor=world["other"]))


def test_audit_row_with_another_companys_target_is_refused(world):
    refused_by("access_log_company_target_fk", log_row(world, target=world["other"]))


def test_the_referenced_row_cannot_move_to_another_company(world, roles):
    accepted(MembershipJobRole(company=world["c1"], membership=world["user"], job_role=roles["a_sales"]))
    with pytest.raises(IntegrityError) as err:
        with transaction.atomic():
            from django.db import connection

            with connection.cursor() as cur:
                cur.execute(
                    "UPDATE accounts_jobrole SET company_id = %s WHERE id = %s",
                    [world["c2"].pk, roles["a_sales"].pk],
                )
    assert err.value.__cause__.sqlstate in {"23503", "23505"}
