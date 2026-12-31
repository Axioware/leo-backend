"""
Stage L1a: boards and their stages (LEO "Settings, Pipelines, Boards & Stages").

LEO (spec-confirmed): a board is a Sales board or an Operations board, each a tab with its own
ordered stages. Anything can be renamed and "analytics track the stage identity, not the label",
so every board and stage has a stable ``key`` that never changes and a ``name`` that may. Built-in
boards cannot be deleted, and the New and Dead stages can only be renamed (``is_protected``).

A lead points at a board AND a stage. The stage's ``(company_id, board_id, id)`` key is the target
of the lead's composite foreign key, so PostgreSQL refuses a lead whose stage is on another board
or in another company. A stage never moves to another board: nothing writes ``board`` after
creation, and while any lead references the stage the composite key forbids it anyway.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Trim

from apps.accounts.models import Company
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company

from .automation import manual_move_allowed


class Board(UUIDModel, TimeStampedModel):
    class Kind(models.TextChoices):
        SALES = "sales", "Sales board"
        OPERATIONS = "operations", "Operations board"

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    key = models.SlugField(max_length=64)  # stable identity; never changes
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    built_in = models.BooleanField(default=False)  # cannot be deleted (LEO)
    position = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "key"], name="pipelines_board_company_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="pipelines_board_company_id_unique"),
            models.CheckConstraint(condition=Q(kind__in=["sales", "operations"]), name="pipelines_board_kind_valid"),
            models.CheckConstraint(
                condition=Q(name=Trim("name")) & Q(name__gt=""), name="pipelines_board_name_trimmed",
            ),
        ]
        indexes = [models.Index(fields=["company", "kind", "position"], name="pipelines_board_kind_idx")]

    def __str__(self):
        return self.name


class Stage(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    board = models.ForeignKey(Board, on_delete=models.PROTECT, related_name="stages", db_index=False)
    key = models.SlugField(max_length=64)  # stable identity within the board; never changes
    name = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)
    color = models.CharField(max_length=16, blank=True, default="")  # unverified format; free text
    built_in = models.BooleanField(default=False)
    is_protected = models.BooleanField(default=False)  # the New and Dead stages: rename only (LEO)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["board", "position", "name"]
        constraints = [
            models.UniqueConstraint(fields=["board", "key"], name="pipelines_stage_board_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="pipelines_stage_company_id_unique"),
            # Target of leads_lead's (company_id, board_id, stage_id) composite foreign key.
            models.UniqueConstraint(fields=["company", "board", "id"], name="pipelines_stage_company_board_id_unique"),
            models.CheckConstraint(
                condition=Q(name=Trim("name")) & Q(name__gt=""), name="pipelines_stage_name_trimmed",
            ),
        ]
        indexes = [models.Index(fields=["board", "position"], name="pipelines_stage_board_pos_idx")]

    def __str__(self):
        return self.name

    @property
    def manual_move(self):
        """False for an automation-only stage (``automation``); reads ``board`` (select or prefetch it)."""
        return manual_move_allowed(self.board.key, self.key)

    def save(self, *args, **kwargs):
        check_same_company(self, "board")
        super().save(*args, **kwargs)
