"""
Stage L1a: which boards a member may see.

LEO (spec-confirmed): the "Sales pipeline" and "Operations pipeline" pages are separate per-member
permissions (registry ``pipeline_sales.view`` / ``pipeline_operations.view``). A member sees the
Sales boards with the first and the Operations boards with the second. Board configuration
(``settings.pipelines``) is a later phase.
"""

from .models import Board

KIND_PERMISSIONS = {Board.Kind.SALES: "pipeline_sales.view", Board.Kind.OPERATIONS: "pipeline_operations.view"}


def visible_kinds(effective):
    return [kind for kind, code in KIND_PERMISSIONS.items() if effective.allows(code)]


def visible_boards(company_id, effective):
    return Board.objects.filter(company_id=company_id, kind__in=visible_kinds(effective))
