"""The name an agency gives its direct sales (``agencies.direct_label``, migration 0027).

A direct sale (the agency selling to its own client, not through a partner agency) is stored
with this label in ``sale_versions.ag_label``: the AG column of the lists, the day page and the
TJQ APRES export. A pasted Amadeus booking whose AP agency text is this label is read as a direct
sale, and no partner may take the name. NULL means ``AG_LABEL_DIRECT`` (BRUGE, the pilot agency).

The label is read with the signed-in user (``app.auth.sessions.lookup_session`` selects it in
the statement that loads the user) and kept in ``Session.info``, so a page never sends one more
statement for it. Outside a request (the CLI, a service test) ``direct_label`` reads it once.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AG_LABEL_DIRECT, MAX_DIRECT_LABEL, Agency

INFO_KEY = "lyam.direct_labels"
LABEL_RE = re.compile(r"[A-Z0-9]+(?: [A-Z0-9]+)*", re.ASCII)
BAD_LABEL = (
    "Le nom pour les ventes directes est obligatoire : de 1 à "
    f"{MAX_DIRECT_LABEL} lettres (sans accent), chiffres ou espaces."
)


def label_of(value: str | None) -> str:
    """The label an agency's ``direct_label`` stands for (NULL: ``AG_LABEL_DIRECT``)."""
    return value or AG_LABEL_DIRECT


def direct_key(label: str) -> str:
    """The key an agency text is compared on: case ignored, spaces ignored."""
    return "".join(label.split()).casefold()


def clean_label(raw: str | None) -> str | None:
    """The label as stored (upper case, single spaces), or None when it is not acceptable:
    empty, longer than ``MAX_DIRECT_LABEL``, or anything but ASCII letters, digits and spaces."""
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split()).upper()
    if not text or len(text) > MAX_DIRECT_LABEL or LABEL_RE.fullmatch(text) is None:
        return None
    return text


def remember(db: Session, agency_id: int, value: str | None) -> str:
    """Keep the agency's label for the rest of this session (no statement); returns it."""
    label = label_of(value)
    known = db.info.setdefault(INFO_KEY, {})
    known[agency_id] = label
    return label


def direct_label(db: Session, agency_id: int) -> str:
    """The direct-sale label of the agency: from the session when the request already read it,
    else one indexed read of the agency row (row-level security: the session's own agency)."""
    known = db.info.get(INFO_KEY)
    if isinstance(known, dict) and agency_id in known:
        return str(known[agency_id])
    value = db.scalar(select(Agency.direct_label).where(Agency.id == agency_id))
    return remember(db, agency_id, value)
