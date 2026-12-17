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
