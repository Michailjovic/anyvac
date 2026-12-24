"""Field 2026-12-21: S8 mopped the Living room on 2 passes; its mop reaches
~83 % of the floor, pass 1 waited for 85 % and the room read 44 % for the
whole second pass. "A full pass" is now scaled to the robot's usual floor %
of that room and kind (typical.py, docs/55 §9)."""
from __future__ import annotations

from custom_components.anyvac import coverage as cov
from custom_components.anyvac import typical

# A 3 x 2 m room; the robot covers only the lower ~78 % of it (the rest it
# cannot reach — a mop on carpet, under a sofa).
REACH = frozenset(cov.key(ix, iy) for ix in range(60) for iy in range(40))


def _sweep(kr: cov.KindRun, full: float, rows: int | None = None) -> None:
    last = None
    for i, y in enumerate(range(150, 1500, 300)):
        if rows is not None and i >= rows:
            break
        xs = range(0, 3001, 25) if i % 2 == 0 else range(3000, -1, -25)
        for x in xs:
            s = 0.0 if last is None else ((x - last[0]) ** 2 + (y - last[1]) ** 2) ** 0.5
            kr.add(x, y, s, REACH, 2, full)
            last = (x, y)


def test_without_a_usual_floor_pass_one_never_ends() -> None:
    kr = cov.KindRun()
    _sweep(kr, cov.FULL_FRACTION)
    _sweep(kr, cov.FULL_FRACTION)
    assert round(kr.floor_fraction(REACH), 2) == 0.78
    assert kr.current_pass(2) == 1 and round(kr.progress(REACH, 2), 2) == 0.41  # the field symptom


def test_scaled_to_the_usual_floor_the_second_pass_counts() -> None:
    full = cov.full_fraction(83)
    kr = cov.KindRun()
    _sweep(kr, full)
    assert kr.l1 is None or kr.progress(REACH, 2, full) <= 0.55   # end of pass 1 ≈ half
    _sweep(kr, full, rows=2)
    assert kr.current_pass(2) == 2 and 0.55 < kr.progress(REACH, 2, full) < 1.0
    _sweep(kr, full, rows=None)
    assert kr.progress(REACH, 2, full) == 1.0


def test_full_fraction_bounds() -> None:
    assert cov.full_fraction(None) == cov.FULL_FRACTION
    assert cov.full_fraction(100) == cov.FULL_FRACTION
    assert cov.full_fraction(120) == cov.FULL_FRACTION          # never above the default
    assert cov.full_fraction(10) == cov.FULL_FRACTION * cov.MIN_USUAL_SCALE


def test_the_tracker_asks_for_the_robots_usual_floor() -> None:
    run = cov.RunTracker()
    asked: list[tuple[str, str]] = []
    run.usual = lambda room, kind: asked.append((room, kind)) or 83.0
    assert run._full("Living room", "wet") == cov.full_fraction(83)
    # Read once per run: the sample this run adds when it ends must not grade it.
    run.usual = lambda room, kind: 40.0
    assert run._full("Living room", "wet") == cov.full_fraction(83)
    assert asked == [("Living room", "wet")]
    other = cov.RunTracker()
    other.usual = lambda room, kind: 1 / 0                      # a failing lookup is the default
    assert other._full("Living room", "wet") == cov.FULL_FRACTION


def test_one_sample_is_enough_for_the_pass_scale() -> None:
    assert typical.usual([83.0]) is None                         # error rules keep 3 samples
    assert typical.usual([83.0], min_samples=1) == 83.0
    assert typical.usual([], min_samples=1) is None
