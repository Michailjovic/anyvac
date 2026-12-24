"""docs/54 B3 (1.72.0) — how far a learned room time can be trusted, and the
"±N min" band of a plan and of a running job."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.planner import CleanPlanner, confidence_of, worst_confidence


def test_levels() -> None:
    assert confidence_of(None, False) == ("none", 0.5)
    assert confidence_of({"n": 1}, True) == ("low", 0.3)
    assert confidence_of({"n": 3, "err": 0.08}, True) == ("high", 0.08)
    assert confidence_of({"n": 2, "err": 0.08}, True) == ("medium", 0.08)  # too few samples
    assert confidence_of({"n": 5, "err": 0.2}, True) == ("medium", 0.2)
    assert confidence_of({"n": 5, "err": 0.4}, True) == ("low", 0.4)
    assert confidence_of({"n": 9, "err": 0.0}, True) == ("high", 0.05)  # floor
    assert worst_confidence(["high", "low", "medium"]) == "low"
    assert worst_confidence([]) is None


def _coord() -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c._pending_saves = {}
    c._estimates = {}
    c._est_legacy = set()
    c._est_store = object()
    c._room_coverage = {}
    c.async_update_listeners = lambda: None  # type: ignore[method-assign]
    c._delay_save = lambda *a, **k: None  # type: ignore[method-assign]
    return c


def test_learning_tracks_the_prediction_error() -> None:
    c = _coord()
    c._learn_task_time("d1", "Kitchen", "dry", 10.0)
    assert c.estimate_stats("d1", "Kitchen", "dry") == {"n": 1}
    c._learn_task_time("d1", "Kitchen", "dry", 12.0)  # predicted 10 → 20 % off
    st = c.estimate_stats("d1", "Kitchen", "dry")
    assert st["n"] == 2 and st["err"] == pytest.approx(0.2)
    est = c._estimates["d1"]["Kitchen"]["dry"]  # the median, 11
    c._learn_task_time("d1", "Kitchen", "dry", est)  # spot on
    st = c.estimate_stats("d1", "Kitchen", "dry")
    assert st["n"] == 3 and st["err"] == pytest.approx(0.12)
    table = c.estimate_confidence_table("d1")
    assert table["Kitchen"]["dry"] == {"n": 3, "err": 0.12, "level": "high"}
    # The stats travel with the estimates and are pruned with them.
    assert c._est_payload()["__stats"]["d1"]["Kitchen"]["dry"]["n"] == 3
    c.reset_learning(duid="d1", room="Kitchen", baselines=False)
    assert c.estimate_stats("d1", "Kitchen", "dry") is None


def _planner(est: dict, stats: dict) -> CleanPlanner:
    p = object.__new__(CleanPlanner)
    p.coord = SimpleNamespace(
        rooms_estimate=est,
        estimate_stats=lambda d, r, k: ((stats.get(d) or {}).get(r) or {}).get(k),
    )
    p.devices = {}
    p.entity_of = {}
    return p


def test_plan_band_is_the_last_robots_uncertainty() -> None:
    est = {"s6": {"Living": {"dry": 30}}, "s7": {"Hall": {"dry": 5}, "Bath": {"dry": 4}}}
    stats = {"s6": {"Living": {"dry": {"n": 4, "err": 0.1}}}, "s7": {"Hall": {"dry": {"n": 1}}}}
    res = _planner(est, stats)._estimate_timeline({"s6": ["Living"], "s7": ["Hall", "Bath"]}, {})
    assert res["eta_band_min"] == 3  # S6 ends last: 30 × 0.10
    assert res["confidence"] == "low"  # S7's Hall has one sample
    rows = {r["room"]: r["confidence"] for q in res["queues"].values() for r in q}
    assert rows == {"Living": "high", "Hall": "low", "Bath": "low"}


def test_no_estimate_is_a_wide_band() -> None:
    res = _planner({}, {})._estimate_timeline({"s6": ["Living", "Hall"]}, {})
    assert res["confidence"] == "none"
    assert res["eta_band_min"] == round(((15 * 0.5) ** 2 * 2) ** 0.5)  # default 15 min each
