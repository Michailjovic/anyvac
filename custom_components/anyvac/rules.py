"""Room rules (docs/54 B1): a room is skipped while a Home Assistant entity is
in a given state — e.g. the bedroom door closed, someone in the living room.

Rules belong to the room name (like the history), so they hold for every
vacuum. Pure helpers, no Home Assistant here; the coordinator keeps and
publishes them, services.py filters jobs with them and the job runner follows
their entities while a job runs.
"""

from __future__ import annotations

from typing import Any, Callable

RULES_PER_ROOM = 4
ACTIONS = ("skip", "stop")


def make_rule(entity_id: str, state: Any, action: str = "skip", resume: bool = True) -> dict[str, Any]:
    entity_id = str(entity_id).strip()
    if "." not in entity_id:
        raise ValueError(f"'{entity_id}' is not an entity id")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    state = str(state).strip()
    if not state:
        raise ValueError("a rule needs the state it matches")
    return {"entity_id": entity_id, "state": state, "action": action, "resume": bool(resume)}


def parse(stored: Any) -> dict[str, list[dict[str, Any]]]:
    """Load `{room: [rule]}` defensively — a bad rule is dropped, never the store."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(stored, dict):
        return out
    for room, rules in stored.items():
        if not isinstance(rules, list):
            continue
        kept: list[dict[str, Any]] = []
        for r in rules:
            try:
                rule = make_rule(r["entity_id"], r["state"], r.get("action", "skip"), r.get("resume", True))
            except (KeyError, TypeError, ValueError):
                continue
            if any(k["entity_id"] == rule["entity_id"] for k in kept) or len(kept) >= RULES_PER_ROOM:
                continue
            kept.append(rule)
        if kept:
            out[str(room)] = kept
    return out


def put(rules: list[dict[str, Any]], rule: dict[str, Any]) -> None:
    """Add a rule, or replace the room's rule on the same entity."""
    for i, r in enumerate(rules):
        if r["entity_id"] == rule["entity_id"]:
            rules[i] = rule
            return
    if len(rules) >= RULES_PER_ROOM:
        raise ValueError(f"a room can hold at most {RULES_PER_ROOM} rules")
    rules.append(rule)


def is_active(rule: dict[str, Any], state_of: Callable[[str], Any]) -> bool:
    """The rule's entity is in its state now (an unknown entity never is)."""
    return holds(rule, state_of) == "match"


def holds(rule: dict[str, Any], state_of: Callable[[str], Any]) -> str | None:
    """How the rule keeps robots out now: ``match`` (its entity is in the
    state), ``unknown`` (the entity is missing, unavailable or unknown — nobody
    can say the room is free, so it is held; docs/58 A9) or None."""
    st = state_of(rule["entity_id"])
    if st is not None and str(st) == str(rule["state"]):
        return "match"
    return "unknown" if st is None or str(st) in ("unavailable", "unknown") else None


def blocking(
    table: dict[str, list[dict[str, Any]]], rooms: list[str], state_of: Callable[[str], Any]
) -> list[dict[str, Any]]:
    """The rooms of `rooms` an active rule keeps out of a job, with why."""
    out: list[dict[str, Any]] = []
    for room in rooms:
        found = [(rule, how) for rule in table.get(room) or [] if (how := holds(rule, state_of))]
        if found:
            rule, how = next((x for x in found if x[1] == "match"), found[0])
            row = {"room": room, "entity_id": rule["entity_id"], "state": rule["state"], "action": rule["action"]}
            if how == "unknown":
                row.update(state="unavailable", unknown=True)
            out.append(row)
    return out
