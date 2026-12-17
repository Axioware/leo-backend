import unicodedata

from django.contrib.auth.base_user import BaseUserManager


def normalize_email(email):
    """
    Canonical form of an email address: NFKC-normalised (the same Unicode
    normalisation Django applies to usernames), stripped, and lowercased.

    Used by the model (clean/save) and the manager (creation and login lookup)
    so every path stores and queries the same value. None becomes "".
    """
    return unicodedata.normalize("NFKC", (email or "").strip()).lower()


class UserManager(BaseUserManager):
    """Manager for the email-based global User model."""

    use_in_migrations = True

    def _create_user(self, email, password, **extra_fields):
        email = normalize_email(email)
        if not email:
            raise ValueError("An email address is required.")
        user = self.model(email=email, **extra_fields)
        user.set_password(password)  # None -> unusable password
        # User.save() normalises the email again; that is idempotent.
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        if extra_fields["is_staff"] is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields["is_superuser"] is not True:
            raise ValueError("Superuser must have is_superuser=True.")
        return self._create_user(email, password, **extra_fields)

    def get_by_natural_key(self, email):
        """
        Used by Django's ModelBackend for login. Emails are always stored in
        normalised form, so an exact match on the normalised input is enough
        and can use the unique index on ``email`` (``iexact`` cannot: on
        PostgreSQL it compiles to UPPER(email) = UPPER(...)).
        """
        return self.get(**{self.model.USERNAME_FIELD: normalize_email(email)})
