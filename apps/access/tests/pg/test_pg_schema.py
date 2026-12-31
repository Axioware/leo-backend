"""
Stage 7.2: the real PostgreSQL schema against Django's migration state, in both
directions, plus the objects Django cannot know about (RunSQL).
"""

import re

import pytest
from django.db import connection, models
from django.db.migrations.executor import MigrationExecutor

from .pg_schema import rows, table_names

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

# Created by RunSQL, so invisible to Django's state.
RAW_FOREIGN_KEYS = {
    "accounts_mjr_company_membership_fk", "accounts_mjr_company_jobrole_fk",
    "access_mp_company_membership_fk", "access_mp_company_granted_by_fk",
    "access_log_company_actor_fk", "access_log_company_target_fk",
    "teams_team_company_created_by_fk", "teams_tm_company_team_fk",
    "teams_tm_company_membership_fk", "teams_tm_company_added_by_fk",
    "teams_log_company_actor_fk", "teams_log_company_membership_fk",
    "invitations_company_invited_by_fk", "invitations_company_membership_fk",
    "invitations_company_revoked_by_fk", "invitations_ijr_company_invitation_fk",
    "invitations_ijr_company_job_role_fk",
    # Stage 11.1: the job-role change log
    "accounts_jrlog_company_target_fk", "accounts_jrlog_company_actor_fk",
    "accounts_jrlog_company_job_role_fk",
    # Stage 11.4: availability
    "availability_ma_company_membership_fk", "availability_wh_company_membership_fk",
    "availability_to_company_membership_fk", "availability_log_company_target_fk",
    "availability_log_company_actor_fk", "availability_log_company_time_off_fk",
    # Stage L1a: pipelines, sources, contacts and leads (company keys; the last two also carry the board)
    "pipelines_stage_company_board_fk", "sources_vendor_company_channel_fk",
    "sources_source_company_vendor_fk", "contacts_point_company_contact_fk",
    "leads_lead_company_board_fk", "leads_lead_company_channel_fk", "leads_lead_company_vendor_fk",
    "leads_lead_company_source_fk", "leads_lien_company_property_fk", "leads_lc_company_lead_fk",
    "leads_lc_company_contact_fk", "leads_lp_company_lead_fk", "leads_lp_company_property_fk",
    "leads_seat_company_lead_fk", "leads_seat_company_membership_fk",
    "leads_history_company_lead_fk", "leads_history_company_from_stage_fk",
    "leads_history_company_actor_fk", "leads_event_company_lead_fk", "leads_event_company_actor_fk",
    "leads_note_company_lead_fk", "leads_note_company_author_fk", "leads_leadtag_company_lead_fk",
    "leads_leadtag_company_tag_fk", "leads_attribution_company_lead_fk",
    "leads_lead_company_board_stage_fk", "leads_history_company_board_to_stage_fk",
    "leads_lead_company_created_by_fk",  # leads.0002
    # D2.2c-1: a cancellation reason's category is in its company
    "deal_settings_creason_company_category_fk",
    # D2.2c-2 Phase 1: a deal's lead, type (with its key) and opener are in the deal's company
    "deals_deal_company_lead_fk", "deals_deal_company_type_key_fk", "deals_deal_company_opened_by_fk",
    "deals_expense_company_deal_fk",  # D2.3b-2: an expense's deal is in its company
    # D2.2c-2 Phase 2: a gate record's lead, history and note (with their lead), option (with its kind or
    # category), deal and actor are in the record's company
    "leads_gaterecord_company_lead_fk", "leads_gaterecord_company_history_fk", "leads_gaterecord_company_note_fk",
    "leads_gaterecord_company_reason_kind_fk", "leads_gaterecord_company_category_fk",
    "leads_gaterecord_company_creason_fk", "leads_gaterecord_company_deal_fk", "leads_gaterecord_company_actor_fk",
    # D2.2c-3 H5: a company's default Dispo and TC are members of that company
    "deal_settings_handoffdefaults_company_dispo_fk", "deal_settings_handoffdefaults_company_tc_fk",
}
EXPECTED_CHECKS = {
    "accounts_membership_access_level_valid", "accounts_jobrole_slug_lowercase",
    "access_permission_code_lowercase", "access_permission_kind_valid",
    "access_permission_action_valid", "access_membershippermission_effect_valid",
    "access_membershippermission_deny_no_value", "access_changelog_kind_valid",
    "access_changelog_source_valid", "access_changelog_permission_matches_kind",
    "access_changelog_identity_valid",
    # Stage 11.4: availability
    "availability_ma_timezone_trimmed", "availability_wh_weekday_valid",
    "availability_wh_enabled_needs_times", "availability_wh_start_before_end",
    "availability_to_dates_ordered", "availability_to_effect_valid",
    "availability_to_cancelled_after_created", "availability_log_kind_valid",
    "availability_log_source_valid", "availability_log_identity_valid",
    "availability_log_time_off_matches_kind",
    # D2.2c-2 Phase 1: deal types and deals
    "deal_settings_dealtype_builtin_not_removed", "deals_deal_status_timestamps",
    "deals_deal_cancelled_after_opened", "deals_deal_closed_after_opened", "deals_deal_fields_by_type",
    "deals_deal_buyer_price_non_negative", "deals_deal_revenue_non_negative",  # D2.3b-1
    "deals_expense_category_valid", "deals_expense_amount_non_negative", "deals_expense_version_positive",  # D2.3b-2
    # D2.2c-2 Phase 2: gate records
    "leads_gaterecord_gate_valid", "leads_gaterecord_fields_by_gate", "leads_gaterecord_option_snapshot",
    "leads_gaterecord_category_snapshot", "leads_gaterecord_fingerprint_length",
}
EXPECTED_UNIQUE = {
    "accounts_membership_company_id_unique", "accounts_jobrole_company_id_unique",
    "access_membershippermission_unique",
    "availability_wh_membership_weekday_unique", "availability_to_company_id_unique",  # Stage 11.4
    "deal_settings_dealtype_id_key_unique", "deals_deal_company_id_unique",  # D2.2c-2 Phase 1
    # D2.2c-2 Phase 2: the targets of the gate record's composite keys
    "deal_settings_reason_id_kind_unique", "deal_settings_creason_category_id_unique",
    "leads_note_company_lead_id_unique", "leads_history_company_lead_id_unique",
}
EXPECTED_INDEXES = {
    "access_mp_company_perm_idx", "access_log_company_time_idx", "access_log_target_time_idx",
    # Stage 11.4: availability
    "avail_to_member_start_idx", "avail_to_active_idx", "avail_log_company_idx", "avail_log_target_idx",
    # D2.2c-2 Phase 2: gate records (the request key is a partial unique index)
    "leads_gaterecord_lead_idx", "leads_gaterecord_company_request_unique",
    "deals_expense_deal_idx",  # D2.3b-2
}


def state_models():
    apps = MigrationExecutor(connection).loader.project_state().apps
    return [
        m for m in apps.get_models(include_auto_created=True)
        if m._meta.managed and not m._meta.swapped and not m._meta.proxy
    ]


def pg_type(db_type):
    db_type = re.sub(r"^varchar", "character varying", db_type)
    db_type = re.sub(r"^time$", "time without time zone", db_type)  # Stage 11.4: first TimeField
    return re.sub(r"^numeric\((\d+), (\d+)\)$", r"numeric(\1,\2)", db_type)  # Stage L1a: first DecimalField


def test_the_tables_are_exactly_those_of_the_migration_state():
    expected = {m._meta.db_table for m in state_models()} | {"django_migrations"}
    assert set(table_names()) == expected


def test_columns_types_and_nullability_match_the_state():
    actual = {
        (t, c): (typ, not notnull)
        for t, c, typ, notnull in rows(
            "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.attnum > 0 "
            "AND NOT a.attisdropped AND c.relname <> 'django_migrations'"
        )
    }
    expected = {
        (m._meta.db_table, f.column): (pg_type(f.db_type(connection)), f.null)
        for m in state_models() for f in m._meta.local_concrete_fields
    }
    assert actual == expected


def actual_constraints():
    """[(table, name, type, columns, ref_table, ref_columns, deferrable, deferred)]"""
    found = rows(
        """
        SELECT c.relname, k.conname, k.contype::text,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          r.relname,
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i),
          k.condeferrable, k.condeferred
        FROM pg_constraint k
        JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_class r ON r.oid = k.confrelid
        WHERE n.nspname = 'public' AND c.relname <> 'django_migrations'
          AND k.contype IN ('p', 'u', 'c', 'f')
        """
    )
    return [(t, n, k, tuple(cols), ref, tuple(rc or ()), d, i) for t, n, k, cols, ref, rc, d, i in found]


def test_primary_keys_match_the_state():
    actual = {(t, cols) for t, _, k, cols, *_ in actual_constraints() if k == "p"}
    assert actual == {(m._meta.db_table, (m._meta.pk.column,)) for m in state_models()}


def test_foreign_keys_match_the_state_plus_the_composite_ones():
    actual = [c for c in actual_constraints() if c[2] == "f"]
    raw = {c[1] for c in actual if c[1] in RAW_FOREIGN_KEYS}
    assert raw == RAW_FOREIGN_KEYS
    derived = {(t, cols, ref, rc, d, i) for t, n, _, cols, ref, rc, d, i in actual if n not in raw}
    expected = {
        (m._meta.db_table, (f.column,), f.related_model._meta.db_table, (f.target_field.column,), True, True)
        for m in state_models() for f in m._meta.local_concrete_fields
        if f.is_relation and f.db_constraint
    }
    assert derived == expected


def test_unique_constraints_match_the_state():
    actual = {(t, frozenset(cols)) for t, _, k, cols, *_ in actual_constraints() if k == "u"}
    expected = set()
    for m in state_models():
        meta, t = m._meta, m._meta.db_table
        expected |= {(t, frozenset([f.column])) for f in meta.local_concrete_fields
                     if f.unique and not f.primary_key}
        expected |= {(t, frozenset(meta.get_field(n).column for n in group))
                     for group in meta.unique_together}
        expected |= {(t, frozenset(meta.get_field(n).column for n in c.fields))
                     for c in meta.constraints
                     if isinstance(c, models.UniqueConstraint) and c.fields and c.condition is None}
    assert actual == expected
    assert EXPECTED_UNIQUE <= {n for _, n, k, *_ in actual_constraints() if k == "u"}


def test_check_constraints_match_the_state():
    actual = {(t, n) for t, n, k, *_ in actual_constraints() if k == "c"}
    named = {(m._meta.db_table, c.name) for m in state_models() for c in m._meta.constraints
             if isinstance(c, models.CheckConstraint)}
    field_checks = {
        (m._meta.db_table, f.column) for m in state_models() for f in m._meta.local_concrete_fields
        if f.db_check(connection)
    }
    by_column = {(t, cols[0]) for t, n, k, cols, *_ in actual_constraints()
                 if k == "c" and (t, n) not in named}
    assert named <= actual
    assert by_column == field_checks
    assert len(actual) == len(named) + len(field_checks)
    assert EXPECTED_CHECKS <= {n for _, n in actual}


def test_indexes_match_the_state():
    """Every index not backing a constraint must be explained by a model, and vice versa."""
    found = rows(
        """
        SELECT t.relname, i.relname, x.indisunique,
          ARRAY(SELECT a.attname::text FROM unnest(x.indkey) WITH ORDINALITY k(n, o)
                JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.n ORDER BY k.o),
          pg_get_indexdef(x.indexrelid)
        FROM pg_index x
        JOIN pg_class i ON i.oid = x.indexrelid
        JOIN pg_class t ON t.oid = x.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public' AND t.relname <> 'django_migrations'
          AND NOT EXISTS (SELECT 1 FROM pg_constraint k
                          WHERE k.conindid = x.indexrelid AND k.contype IN ('p', 'u'))
        """
    )
    plain, like, named = set(), set(), set()
    meta_names = set()
    for m in state_models():
        meta = m._meta
        meta_names |= {i.name for i in meta.indexes}
        meta_names |= {c.name for c in meta.constraints
                       if isinstance(c, models.UniqueConstraint) and (c.expressions or c.condition)}
    for table, name, unique, cols, definition in found:
        if name in meta_names:
            named.add(name)
        elif "varchar_pattern_ops" in definition or "text_pattern_ops" in definition:
            like.add((table, tuple(cols)))
        else:
            assert not unique, f"unexplained unique index {name}"
            plain.add((table, tuple(cols)))
    expected_plain, expected_like = set(), set()
    for m in state_models():
        meta = m._meta
        for f in meta.local_concrete_fields:
            if f.db_index and not f.unique:
                expected_plain.add((meta.db_table, (f.column,)))
            if (f.db_index or f.unique) and f.db_type(connection).startswith(("varchar", "text")):
                expected_like.add((meta.db_table, (f.column,)))
    assert named == meta_names
    assert plain == expected_plain
    assert like == expected_like
    assert EXPECTED_INDEXES <= named


def test_only_the_expected_trigger_and_function_exist():
    triggers = rows(
        "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND NOT t.tgisinternal"
    )
    functions = rows(
        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public'"
    )
    assert sorted(triggers) == [
        ("access_accesschangelog", "access_accesschangelog_append_only_trg"),
        ("accounts_membershipjobrolechangelog", "accounts_membershipjobrolechangelog_append_only_trg"),
        ("availability_availabilitychangelog", "availability_availabilitychangelog_append_only_trg"),
        ("deal_settings_dealtype", "deal_settings_dealtype_guard_trg"),  # D2.2c-2 Phase 1
        ("deals_deal", "deals_deal_guard_trg"),  # D2.2c-2 Phase 1
        ("deals_expense", "deals_expense_guard_trg"),  # D2.3b-2
        ("leads_leadevent", "leads_leadevent_append_only_trg"),  # Stage L1a
        ("leads_leadgaterecord", "leads_leadgaterecord_append_only_trg"),  # D2.2c-2 Phase 2
        ("leads_leadstagehistory", "leads_leadstagehistory_append_only_trg"),  # Stage L1a
        ("teams_teamchangelog", "teams_teamchangelog_append_only_trg"),
    ]
    assert sorted(functions) == [
        ("access_accesschangelog_append_only",), ("accounts_membershipjobrolechangelog_append_only",),
        ("availability_availabilitychangelog_append_only",),
        ("deal_settings_dealtype_guard",), ("deals_deal_guard",),  # D2.2c-2 Phase 1
        ("deals_expense_guard",),  # D2.3b-2
        ("leads_append_only",),  # Stage L1a: one for both tables (+ gate records, D2.2c-2 Phase 2)
        ("teams_teamchangelog_append_only",),
    ]
