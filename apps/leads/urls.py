"""Company routes of the leads app, under /api/v1/companies/{company_id}/ (Stages L1a to L1b-3)."""

from django.urls import path

from .views import (
    LeadActivityView,
    LeadArchiveView,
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
    path("leads/<uuid:lead_id>/seats/<str:role>/", LeadSeatView.as_view(), name="lead-seat"),
    path("leads/<uuid:lead_id>/notes/", LeadNoteListView.as_view(), name="lead-notes"),
    path("leads/<uuid:lead_id>/notes/<uuid:note_id>/", LeadNoteDetailView.as_view(), name="lead-note"),
    path("leads/<uuid:lead_id>/tags/<uuid:tag_id>/", LeadTagView.as_view(), name="lead-tag"),
    path("tags/", TagListView.as_view(), name="tag-list"),
    path("tags/<uuid:tag_id>/", TagDetailView.as_view(), name="tag-detail"),
]
