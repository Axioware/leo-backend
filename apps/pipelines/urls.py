"""Company routes of the pipelines app, under /api/v1/companies/{company_id}/ (Stage L1a)."""

from django.urls import path

from .views import BoardDetailView, BoardListView

urlpatterns = [
    path("boards/", BoardListView.as_view(), name="board-list"),
    path("boards/<uuid:board_id>/", BoardDetailView.as_view(), name="board-detail"),
]
