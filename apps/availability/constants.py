"""
Stage 11.4: the three time-off effects LEO's User Manual lists ("No leads and no appointments;
no appointments only; or no new leads only"), and what each one blocks in ``availability_at``.

They are stored as three separate values on purpose. What LEO's "no leads" covers beyond new
leads (for example calls about leads the person already owns) is not known yet, so later
modules may need to treat ``no_leads_no_appointments`` and ``no_new_leads`` differently.
"""

NO_LEADS_NO_APPOINTMENTS = "no_leads_no_appointments"
NO_APPOINTMENTS = "no_appointments"
NO_NEW_LEADS = "no_new_leads"

TIME_OFF_EFFECTS = (NO_LEADS_NO_APPOINTMENTS, NO_APPOINTMENTS, NO_NEW_LEADS)

# What each effect blocks. Working hours never affect new leads, and "Go unavailable" never
# affects appointments (unconfirmed LEO behaviour, our implementation choice).
BLOCKS_NEW_LEADS = frozenset({NO_LEADS_NO_APPOINTMENTS, NO_NEW_LEADS})
BLOCKS_APPOINTMENTS = frozenset({NO_LEADS_NO_APPOINTMENTS, NO_APPOINTMENTS})

NOTE_MAX_LENGTH = 500
WEEKDAYS = range(7)  # Python numbering: Monday = 0 ... Sunday = 6
