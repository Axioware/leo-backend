"""A cheap PBKDF2 for tests that need a hasher upgrade (MD5 -> this) without a slow hash."""

from django.contrib.auth.hashers import PBKDF2PasswordHasher


class FastPBKDF2(PBKDF2PasswordHasher):
    algorithm = "fast_pbkdf2"
    iterations = 1000
