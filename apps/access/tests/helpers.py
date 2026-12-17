"""Test helpers."""

from apps.access import catalog_sync
from apps.access.models import Permission


def mirror_catalog():
    """Fill the catalog with the real sync (what ``manage.py sync_permissions`` does)."""
    catalog_sync.sync()
    return {p.code: p for p in Permission.objects.all()}
