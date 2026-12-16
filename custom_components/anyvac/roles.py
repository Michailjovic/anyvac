"""Vacuum roles: which passes the planner may give a vacuum by default.

The role is the user's choice (``dry`` / ``wet`` / ``both``), stored by the
integration so every caller — the AnyVac card, another card, an automation,
a voice assistant — gets the same plan from ``anyvac.clean`` / ``anyvac.plan``
without passing ``vacuums``. ``auto`` (the default) keeps the behaviour from
before roles existed: the pass the hardware can do.

``ignored`` (1.79.0) is not a pass choice: the vacuum is not managed by AnyVac
at all — no map sensor, no reach images, no home frame, no live position, no
error recorder, never planned. Its learned data stays, so setting another role
brings it back as it was. Changing to or from it reloads the integration.

A role never makes a vacuum do a pass its hardware cannot: the effective
passes are the role's passes AND the capability. An explicit ``vacuums``
restriction or a ``pin`` on the call still wins over the role.
"""

from __future__ import annotations

from typing import Any

ROLES: tuple[str, ...] = ("auto", "dry", "wet", "both", "ignored")
DEFAULT_ROLE = "auto"
IGNORED = "ignored"


def capable(data: dict[str, Any] | None, kind: str) -> bool:
    """Hardware capability: everyone vacuums; wet needs an electronic water box."""
    if kind == "dry":
        return True
    sig = ((data or {}).get("mop_signal")) or {}
    return sig.get("water_box_mode") is not None or bool(sig.get("water_mode_name"))


def role_allows(role: str | None, kind: str) -> bool:
    """Does the role itself permit the pass (before the hardware check)?"""
    if role == "dry":
        return kind == "dry"
    if role == "wet":
        return kind == "wet"
    if role == IGNORED:
        return False
    return True  # auto, both, unknown


def effective(role: str | None, data: dict[str, Any] | None) -> dict[str, bool]:
    """The passes the planner will give the vacuum when a call has no ``vacuums``."""
    return {k: role_allows(role, k) and capable(data, k) for k in ("dry", "wet")}
