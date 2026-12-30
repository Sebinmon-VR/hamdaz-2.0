"""Who opens the Zoho module: "only for CEO and the super users"."""

from __future__ import annotations

from typing import Final

from app.roles.catalogue import SUPER_ADMIN

BOOKS_ROLES: Final[frozenset[str]] = frozenset({SUPER_ADMIN, "ceo"})
