"""
Permission registry: the SINGLE SOURCE OF TRUTH for which permissions exist and
what each access level gets by default.

* Defaults live here, in code. Company-specific changes are stored separately,
  per membership, as MembershipPermission overrides (see models.py).
* Job roles never appear here. They grant nothing.
* Entries flagged ``provisional`` are unverified defaults (not observed LEO
  behaviour) and need confirmation before they are treated as final.
* The database table ``access_permission`` mirrors this list so overrides can
  reference it; ``manage.py sync_permissions`` keeps it in step.

Values: a boolean permission is True/False. A choice permission holds one of an
ordered tuple of choices, lowest first (for example ("own", "all")); "deny"
means the lowest choice.

This module deliberately imports no models, so it is safe to import anywhere.
"""

import re
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

# Mirror CompanyMembership.AccessLevel values (a test asserts they match).
ADMIN, USER, READ_ONLY = "admin", "user", "read_only"
ACCESS_LEVELS = (ADMIN, USER, READ_ONLY)

BOOLEAN, CHOICE = "boolean", "choice"
KINDS = (BOOLEAN, CHOICE)

VIEW, CREATE, EDIT, DELETE, EXPORT, USE, MANAGE, SCOPE, LEVEL = (
    "view", "create", "edit", "delete", "export", "use", "manage", "scope", "level",
)
ACTIONS = (VIEW, CREATE, EDIT, DELETE, EXPORT, USE, MANAGE, SCOPE, LEVEL)

CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")


class UnknownPermission(LookupError):
    """A permission code that is not in the registry (a bug, never a denial)."""


@dataclass(frozen=True)
class PermissionDef:
    code: str
    module: str
    action: str
    name: str
    kind: str = BOOLEAN
    choices: tuple = ()
    admin_only: bool = False  # can never be granted to a non-Admin
    read_only_safe: bool = False  # Read Only members may hold it
    provisional: bool = False  # unverified default
    # Only an Admin (or a trusted operator/system actor) may grant it, even if a
    # non-Admin manager holds it. Code-only: not stored in the catalog table.
    admin_grant_only: bool = False
    description: str = ""
    admin: object = None
    user: object = None
    read_only: object = None

    # -- values -----------------------------------------------------------
    @property
    def lowest(self):
        return False if self.kind == BOOLEAN else self.choices[0]

    @property
    def highest(self):
        return True if self.kind == BOOLEAN else self.choices[-1]

    def rank(self, value):
        if self.kind == BOOLEAN:
            return int(bool(value))
        return self.choices.index(value)

    def is_valid_value(self, value):
        if self.kind == BOOLEAN:
            return isinstance(value, bool)
        return value in self.choices

    def baseline(self, access_level):
        try:
            return {ADMIN: self.admin, USER: self.user, READ_ONLY: self.read_only}[access_level]
        except KeyError:
            raise ValueError(f"Unknown access level: {access_level!r}") from None

    def validate_override(self, effect, value):
        """Raise ValueError unless (effect, value) is a legal override."""
        if effect not in ("grant", "deny"):
            raise ValueError(f"Unknown effect: {effect!r}")
        if effect == "deny" or self.kind == BOOLEAN:
            if value != "":
                raise ValueError("This override must not carry a value.")
        else:
            if value not in self.choices:
                raise ValueError(f"Value must be one of {list(self.choices)}.")


def _bool(code, module, action, name, *, user=False, ro=False, **kw):
    return PermissionDef(code, module, action, name, admin=True, user=user, read_only=ro, **kw)


def _choice(code, module, action, name, choices, *, user, ro, **kw):
    return PermissionDef(
        code, module, action, name, kind=CHOICE, choices=tuple(choices),
        admin=choices[-1], user=user, read_only=ro, **kw,
    )


# Terminology: Acquisitions -> Sales, Dispositions -> Operations.
# [V] = in LEO's invite matrix, [P] = proposed, † = provisional default.
_CATALOG = (
    # Records
    _choice("leads.scope", "leads", SCOPE, "Lead visibility", ("own", "all"),
            user="own", ro="all", read_only_safe=True,
            description="Which leads the member can see. User defaults to own leads."),
    _bool("leads.view", "leads", VIEW, "View leads", user=True, ro=True, read_only_safe=True),
    _bool("leads.create", "leads", CREATE, "Create leads", user=True),
    _bool("leads.edit", "leads", EDIT, "Edit leads", user=True),
    _bool("leads.delete", "leads", DELETE, "Delete a lead"),
    # Pages
    _bool("pipeline_sales.view", "pipeline_sales", VIEW, "Sales pipeline",
          user=True, ro=True, read_only_safe=True, provisional=True),
    _bool("pipeline_operations.view", "pipeline_operations", VIEW, "Operations pipeline",
          user=True, ro=True, read_only_safe=True, provisional=True),
    _bool("seller_contacts.view", "seller_contacts", VIEW, "Seller contacts",
          user=True, ro=True, read_only_safe=True, provisional=True),
    _bool("seller_contacts.export", "seller_contacts", EXPORT, "Export seller contacts"),
    _bool("operations_database.view", "operations_database", VIEW, "Operations database",
          user=True, ro=True, read_only_safe=True, provisional=True),
    _bool("operations_database.export", "operations_database", EXPORT, "Export operations database"),
    _bool("dialer.use", "dialer", USE, "Dialer"),
    _bool("activity.view", "activity", VIEW, "Activity",
          user=True, ro=True, read_only_safe=True, provisional=True),
    # Reports
    _choice("reports.level", "reports", LEVEL, "Reports level", ("off", "overview", "detailed"),
            user="off", ro="off", read_only_safe=True, provisional=True),
    _bool("reports.active_deals", "reports", VIEW, "Active deals report", read_only_safe=True),
    _bool("reports.manager_analysis", "reports", VIEW, "Manager analysis report", read_only_safe=True),
    # Settings pages (grantable to a User individually)
    _bool("settings.business", "settings", MANAGE, "Settings: Business"),
    _bool("settings.pipelines", "settings", MANAGE, "Settings: Pipelines"),
    _bool("settings.deals", "settings", MANAGE, "Settings: Deals"),
    _bool("settings.phone_system", "settings", MANAGE, "Settings: Phone system"),
    _bool("settings.compliance", "settings", MANAGE, "Settings: Compliance"),
    _bool("settings.billing", "settings", MANAGE, "Settings: Billing"),
    # Everybody's
    _bool("billing.view", "billing", VIEW, "View billing", user=True, ro=True, read_only_safe=True),
    _bool("support.use", "support", USE, "Support", user=True, ro=True, read_only_safe=True),
    # Team tabs. LEO: only an Admin grants any Team page (admin_grant_only), whatever a
    # manager holds; who may open the Team page itself is a separate, open question.
    _bool("team.invites", "team", MANAGE, "Team: Invites", admin_grant_only=True),
    _bool("team.teams", "team", MANAGE, "Team: Teams", admin_grant_only=True),
    _bool("team.lead_distribution", "team", MANAGE, "Team: Lead distribution", admin_grant_only=True),
    _bool("team.default_seats", "team", MANAGE, "Team: Default seats", admin_grant_only=True),
    _bool("team.manage_access", "team", MANAGE, "Manage other members' access",
          description="[P] derived from 'admins and managers set access for others'."),
    # Stage 11.4 (Decision 4): only an Admin grants it. That restricts who may GRANT it, not who
    # may hold it: a User an Admin granted it to uses it like any other permission.
    _bool("team.manage_availability", "team", MANAGE, "Manage other members' availability",
          description="[P] derived from 'admins and managers can change availability'.",
          admin_grant_only=True),
    # AI and automations
    _bool("ai.bot", "ai", MANAGE, "AI: Bot"),
    _bool("ai.notes", "ai", MANAGE, "AI: Notes"),
    _bool("ai.settings", "ai", MANAGE, "AI: Settings"),
    _bool("automations.drip_campaigns", "automations", MANAGE, "Automations: Drip campaigns"),
    _bool("automations.pipeline_automations", "automations", MANAGE, "Automations: Pipeline automations"),
    _bool("automations.lead_filtering", "automations", MANAGE, "Automations: Lead filtering"),
    # Contracts
    _bool("contract_templates.edit", "contract_templates", EDIT, "Edit contract templates"),
    _bool("contract_templates.switch", "contract_templates", MANAGE, "Switch contract templates",
          admin_only=True),
    _bool("contracts.send", "contracts", USE, "Send contracts", user=True),
)

_BY_CODE = {d.code: d for d in _CATALOG}


def validate_definitions(definitions):
    """
    Raise ImproperlyConfigured on the first invalid or duplicate definition.
    Public so that ``sync_permissions`` and tests can validate any list; the
    registry itself is still validated at import time (below).
    """
    seen = set()
    for d in definitions:
        where = f"Permission registry entry {d.code!r}"
        if d.code in seen:
            raise ImproperlyConfigured(f"{where}: duplicate code")
        seen.add(d.code)
        if not CODE_PATTERN.match(d.code) or d.code.split(".")[0] != d.module:
            raise ImproperlyConfigured(f"{where}: code must be '<module>.<name>', lowercase")
        if d.action not in ACTIONS or d.kind not in KINDS:
            raise ImproperlyConfigured(f"{where}: invalid action or kind")
        if d.kind == BOOLEAN and d.choices:
            raise ImproperlyConfigured(f"{where}: boolean permission cannot have choices")
        if d.kind == CHOICE and (len(d.choices) < 2 or len(set(d.choices)) != len(d.choices)):
            raise ImproperlyConfigured(f"{where}: choice permission needs 2+ distinct choices")
        for level in ACCESS_LEVELS:
            if not d.is_valid_value(d.baseline(level)):
                raise ImproperlyConfigured(f"{where}: invalid baseline for {level}")
        if d.admin != d.highest:
            raise ImproperlyConfigured(f"{where}: Admin must get the highest value")
        if not d.read_only_safe and d.read_only != d.lowest:
            raise ImproperlyConfigured(f"{where}: Read Only baseline must be lowest (not read-only safe)")
        if d.admin_only and (d.user != d.lowest or d.read_only != d.lowest):
            raise ImproperlyConfigured(f"{where}: admin-only permission cannot default to User/Read Only")


def _validate_registry():
    validate_definitions(_CATALOG)


_validate_registry()


def all_definitions():
    return _CATALOG


def get_definition(code):
    try:
        return _BY_CODE[code]
    except KeyError:
        raise UnknownPermission(code) from None
