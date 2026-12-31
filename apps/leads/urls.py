"""Company routes of the leads app, under /api/v1/companies/{company_id}/ (Stages L1a to L1b-4a.1, D2.0, D2.2c-1, D2.3b-1, D2.3b-2)."""

from django.urls import path

from .board_views import BoardColumnCardsView, BoardHandoffCardsView, BoardOverviewView, MoveFormsView
from .views import (
    LeadAcquisitionsView,
    LeadActivityView,
    LeadArchiveView,
    LeadContactDetailView,
    LeadContactListView,
    LeadContactPersonView,
    LeadDealExpenseView,
    LeadDealExpensesView,
    LeadDealView,
    LeadDetailView,
    LeadListView,
    LeadMoveView,
    LeadNoteDetailView,
    LeadNoteListView,
    LeadSeatView,
    LeadTagView,
    LeadUnarchiveView,
    TagDetailView,
    TagListView,
)

urlpatterns = [
    path("leads/", LeadListView.as_view(), name="lead-list"),
    path("leads/<uuid:lead_id>/", LeadDetailView.as_view(), name="lead-detail"),
    path("leads/<uuid:lead_id>/move/", LeadMoveView.as_view(), name="lead-move"),
    path("leads/<uuid:lead_id>/archive/", LeadArchiveView.as_view(), name="lead-archive"),
    path("leads/<uuid:lead_id>/unarchive/", LeadUnarchiveView.as_view(), name="lead-unarchive"),
    path("leads/<uuid:lead_id>/activity/", LeadActivityView.as_view(), name="lead-activity"),
    # D2.3b-1: deal editing
    path("leads/<uuid:lead_id>/acquisitions/", LeadAcquisitionsView.as_view(), name="lead-acquisitions"),
    path("leads/<uuid:lead_id>/deals/<uuid:deal_id>/", LeadDealView.as_view(), name="lead-deal"),
    # D2.3b-2: deal expenses
    path("leads/<uuid:lead_id>/deals/<uuid:deal_id>/expenses/", LeadDealExpensesView.as_view(), name="lead-deal-expenses"),
    path(
        "leads/<uuid:lead_id>/deals/<uuid:deal_id>/expenses/<uuid:expense_id>/",
        LeadDealExpenseView.as_view(), name="lead-deal-expense",
    ),
    path("leads/<uuid:lead_id>/seats/<str:role>/", LeadSeatView.as_view(), name="lead-seat"),
    path("leads/<uuid:lead_id>/contacts/", LeadContactListView.as_view(), name="lead-contacts"),
    path("leads/<uuid:lead_id>/contacts/<uuid:link_id>/", LeadContactDetailView.as_view(), name="lead-contact"),
    path("leads/<uuid:lead_id>/contacts/<uuid:link_id>/person/", LeadContactPersonView.as_view(),
         name="lead-contact-person"),
    path("leads/<uuid:lead_id>/notes/", LeadNoteListView.as_view(), name="lead-notes"),
    path("leads/<uuid:lead_id>/notes/<uuid:note_id>/", LeadNoteDetailView.as_view(), name="lead-note"),
    path("leads/<uuid:lead_id>/tags/<uuid:tag_id>/", LeadTagView.as_view(), name="lead-tag"),
    path("tags/", TagListView.as_view(), name="tag-list"),
    path("tags/<uuid:tag_id>/", TagDetailView.as_view(), name="tag-detail"),
    # D2.0 Kanban board reads (the literal "handoff" route first)
    path("boards/<uuid:board_id>/view/", BoardOverviewView.as_view(), name="board-view"),
    path("boards/<uuid:board_id>/columns/handoff/cards/", BoardHandoffCardsView.as_view(), name="board-handoff-cards"),
    path("boards/<uuid:board_id>/columns/<uuid:stage_id>/cards/", BoardColumnCardsView.as_view(),
         name="board-column-cards"),
    # D2.2c-1 move-form definitions (read only)
    path("move-forms/", MoveFormsView.as_view(), name="move-forms"),
]
