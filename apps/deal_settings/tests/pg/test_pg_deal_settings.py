"""
Stage D2.2c-1 on PostgreSQL: what the DATABASE refuses, independently of the models.

Rows are written with ``bulk_create`` (which skips ``save()`` and its ``check_same_company``), so a
refusal here comes from the composite foreign key or a unique / check constraint. Each statement
runs in a savepoint; everything rolls back. Written in D2.2c-1; NOT run until a PostgreSQL run is
separately approved.
"""

import pytest
from django.db import IntegrityError, transaction

from apps.accounts.models import Company
from apps.access.tests.pg.pg_schema import rows
from apps.deal_settings.defaults import ensure_default_move_options
from apps.deal_settings.models import CancellationCategory, CancellationReason, MoveReason

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

FOREIGN_KEY, UNIQUE, CHECK = "23503", "23505", "23514"


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    assert cause.diag.constraint_name == constraint, cause


@pytest.fixture
def two():
    a = Company.objects.create(name="Alpha", slug="alpha")
    b = Company.objects.create(name="Beta", slug="beta")
    ensure_default_move_options(a)
    ensure_default_move_options(b)
    return a, b


def test_the_composite_category_key_structure():
    """The pattern of ``apps/access/tests/pg/test_pg_composite_fks.py``: name, tables, ordered columns,
    MATCH SIMPLE, not deferrable, validated, ON DELETE / ON UPDATE NO ACTION."""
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
        ["deal_settings_creason_company_category_fk"],
    )
    assert found == [(
        "f", "deal_settings_cancellationreason", "deal_settings_cancellationcategory", "s", False, True, "a", "a",
        ["company_id", "category_id"], ["company_id", "id"],
    )]


def test_a_reason_under_another_companys_category_is_refused(two):
    a, b = two
    theirs = CancellationCategory.objects.get(company=a, key="underwriting")
    refused(FOREIGN_KEY, "deal_settings_creason_company_category_fk", lambda: CancellationReason.objects.bulk_create(
        [CancellationReason(company=b, category=theirs, key="x", label="X")]
    ))


def test_unique_and_check_constraints(two):
    a, _ = two
    refused(UNIQUE, "deal_settings_reason_kind_key_unique", lambda: MoveReason.objects.bulk_create(
        [MoveReason(company=a, kind="cold", key="low_equity", label="Again")]
    ))
    refused(CHECK, "deal_settings_reason_kind_valid", lambda: MoveReason.objects.bulk_create(
        [MoveReason(company=a, kind="warm", key="x", label="X")]
    ))
    refused(CHECK, "deal_settings_reason_label_trimmed", lambda: MoveReason.objects.bulk_create(
        [MoveReason(company=a, kind="cold", key="y", label=" Y")]
    ))
    cat = CancellationCategory.objects.get(company=a, key="seller_issues")
    refused(UNIQUE, "deal_settings_creason_category_key_unique", lambda: CancellationReason.objects.bulk_create(
        [CancellationReason(company=a, category=cat, key="other", label="Other again")]
    ))


def test_seeding_is_idempotent_on_postgresql(two):
    a, _ = two
    before = MoveReason.objects.filter(company=a).count()
    assert ensure_default_move_options(a) == []
    assert MoveReason.objects.filter(company=a).count() == before == 21  # 3 cold + 18 dead (D2.2c-1a)
