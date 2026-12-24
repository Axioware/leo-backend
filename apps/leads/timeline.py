"""
Stage L1b-1: a lead's activity timeline = its ``LeadEvent`` rows AND its ``LeadStageHistory`` rows.

The two tables are combined in the database (``UNION ALL`` of the same column list), ordered newest
first by ``created_at``, then by record type ("stage_history" before "event" at an equal instant),
then by id, so the order is total and pages are stable. The page is then completed in a fixed
number of queries (the stages, boards and actors it mentions), so there is no N+1.

Each item: ``type`` ("event" | "stage_history"), ``id`` (of that row), ``kind`` (the event kind, or
"stage_changed" / "stage_entered" for history), ``created_at``, ``source`` (api / django_admin /
system), ``actor`` ({membership_id, name} or null) and ``data``. History items carry ``board``,
``from_stage``, ``to_stage`` ({id, key, name}) and ``reason``.

A creation and a move each write BOTH a history row and an event (``lead_created`` /
``stage_changed``); both appear, one as the record of the stage, one as the activity entry. Notes,
calls, texts, tasks and appointments join this timeline when those modules exist.

Visibility is the caller's: pass a lead obtained through ``scope.get_visible_lead``. Reading never
writes; the append-only protections are untouched.
"""

from django.db.models import CharField, JSONField, UUIDField, Value

from apps.accounts.models import CompanyMembership
from apps.pipelines.models import Board, Stage

from .models import LeadEvent, LeadStageHistory

EVENT, HISTORY = "event", "stage_history"
COLUMNS = ("record_type", "id", "created_at", "kind", "source", "actor_id", "data",
           "board_id", "from_stage_id", "to_stage_id", "reason")


def activity(lead):
    """An ordered queryset of dicts (COLUMNS) for ``lead``; slice or paginate it."""
    null_uuid = Value(None, output_field=UUIDField())
    events = LeadEvent.objects.filter(lead=lead).order_by().annotate(
        record_type=Value(EVENT, output_field=CharField()),
        r_board=null_uuid, r_from=null_uuid, r_to=null_uuid,
        r_reason=Value("", output_field=CharField()),
    ).values_list("record_type", "id", "created_at", "kind", "source", "actor_id", "data",
                  "r_board", "r_from", "r_to", "r_reason")
    history = LeadStageHistory.objects.filter(lead=lead).order_by().annotate(
        record_type=Value(HISTORY, output_field=CharField()),
        r_kind=Value("stage_changed", output_field=CharField()),
        r_data=Value(None, output_field=JSONField()),
    ).values_list("record_type", "id", "created_at", "r_kind", "source", "actor_id", "r_data",
                  "board_id", "from_stage_id", "to_stage_id", "reason")
    # Positional ordering of the union: created_at (3) desc, record_type (1) desc, id (2) desc.
    return events.union(history, all=True).order_by("-created_at", "-record_type", "-id")


def render(rows):
    """Turn a page of union rows into API items: three queries at most, whatever the page size."""
    rows = [dict(zip(COLUMNS, row)) for row in rows]
    stage_ids = {r[k] for r in rows for k in ("from_stage_id", "to_stage_id") if r[k]}
    board_ids = {r["board_id"] for r in rows if r["board_id"]}
    actor_ids = {r["actor_id"] for r in rows if r["actor_id"]}
    stages = {s.pk: s for s in Stage.objects.filter(pk__in=stage_ids)} if stage_ids else {}
    boards = {b.pk: b for b in Board.objects.filter(pk__in=board_ids)} if board_ids else {}
    actors = (
        {m.pk: m for m in CompanyMembership.objects.select_related("user").filter(pk__in=actor_ids)}
        if actor_ids else {}
    )

    def ref(obj):
        return {"id": str(obj.pk), "key": obj.key, "name": obj.name} if obj is not None else None

    def who(actor_id):
        member = actors.get(actor_id)
        if member is None:
            return None
        name = f"{member.user.first_name} {member.user.last_name}".strip()
        return {"membership_id": str(member.pk), "name": name}

    items = []
    for r in rows:
        if r["record_type"] == HISTORY:
            kind = "stage_changed" if r["from_stage_id"] else "stage_entered"
            data = {
                "board": ref(boards.get(r["board_id"])), "from_stage": ref(stages.get(r["from_stage_id"])),
                "to_stage": ref(stages.get(r["to_stage_id"])), "reason": r["reason"],
            }
        else:
            kind, data = r["kind"], r["data"] or {}
        items.append({
            "type": r["record_type"], "id": str(r["id"]), "kind": kind, "created_at": r["created_at"],
            "source": r["source"], "actor": who(r["actor_id"]), "data": data,
        })
    return items
