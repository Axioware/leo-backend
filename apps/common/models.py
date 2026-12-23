"""
Abstract building blocks for NEW models. They create no table of their own and
are not applied to the existing accounts models (which declare these fields
explicitly and must not change).

Company ownership is deliberately NOT part of a base class: every tenant-owned
model declares its ``company`` foreign key explicitly, together with the
composite foreign keys that keep its relations inside one company.
"""

import uuid

from django.db import models


class UUIDModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


def check_same_company(instance, *names):
    """
    Fill ``instance.company_id`` from its first named relation when unset, and refuse any named
    relation that belongs to another company. Called from ``save()`` of tenant-owned models
    (Stage L1a onward), so a cross-company row is refused before PostgreSQL's composite foreign
    keys would refuse it anyway. A relation that is unset (None) is skipped.
    """
    from django.core.exceptions import ValidationError

    if instance.company_id is None:
        for name in names:
            related = getattr(instance, name)
            if related is not None:
                instance.company_id = related.company_id
                break
    for name in names:
        if getattr(instance, f"{name}_id") is not None and getattr(instance, name).company_id != instance.company_id:
            raise ValidationError(f"{name} belongs to a different company.", code="cross_company")
