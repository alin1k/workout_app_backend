"""Warm-up sets: built from a scheme, given a count and a working-set goal.

The client sends `{"count": 1-4, "goal_weight": kg}`; the server turns that into
warm-up rows so the formulas live in one place. The frontend keeps a copy of
WARMUP_SCHEMES (frontend/src/lib/warmup.js) only to preview them live.
"""

import logging
import math

from app.extensions import db
from app.models.exercise import Exercise
from app.models.warmup_set import WarmupSet
from app.services.errors import ValidationError

logger = logging.getLogger(__name__)

# count -> [(percent of goal, reps_min, reps_max), ...]
WARMUP_SCHEMES: dict[int, list[tuple[int, int, int]]] = {
    1: [(60, 6, 10)],
    2: [(50, 6, 10), (70, 4, 6)],
    3: [(45, 6, 10), (65, 4, 6), (85, 3, 4)],
    4: [(45, 6, 10), (60, 4, 6), (75, 3, 5), (85, 2, 4)],
}

def _round_weight(value: float) -> float:
    # The exact weight to 2 decimals, as a reference: the user picks the closest
    # load they have. Half rounds up (not Python's round-half-to-even) to match
    # the client preview.
    return math.floor(value * 100 + 0.5) / 100


def parse_warmup(data) -> tuple[int, float]:
    """Validate a `{"count", "goal_weight"}` payload; returns (count, goal_weight)."""
    if not isinstance(data, dict):
        raise ValidationError("warmup must be an object", field="warmup")

    count = data.get("count")
    if isinstance(count, bool):
        count = None
    try:
        count = int(count)
    except (TypeError, ValueError) as exc:
        raise ValidationError("warmup count must be an integer", field="warmup.count") from exc
    if count not in WARMUP_SCHEMES:
        raise ValidationError(
            f"warmup count must be one of {sorted(WARMUP_SCHEMES)}", field="warmup.count"
        )

    goal = data.get("goal_weight")
    if isinstance(goal, bool):
        goal = None
    try:
        goal = float(goal)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "warmup goal_weight must be a number", field="warmup.goal_weight"
        ) from exc
    if not goal > 0 or goal > 10000:
        raise ValidationError(
            "warmup goal_weight must be between 0 and 10000", field="warmup.goal_weight"
        )
    return count, goal


def apply_warmup(exercise: Exercise, count: int, goal_weight: float) -> None:
    """Replace the exercise's warm-ups. No commit — the caller owns the transaction."""
    exercise.warmup_sets.clear()
    exercise.warmup_goal_weight = goal_weight
    for number, (percent, reps_min, reps_max) in enumerate(WARMUP_SCHEMES[count], start=1):
        exercise.warmup_sets.append(
            WarmupSet(
                set_number=number,
                percent=percent,
                reps_min=reps_min,
                reps_max=reps_max,
                weight=_round_weight(goal_weight * percent / 100),
            )
        )
    # Flush so the cleared rows are deleted before the new ones go in.
    db.session.flush()


def clear_warmup(exercise: Exercise) -> None:
    exercise.warmup_sets.clear()
    exercise.warmup_goal_weight = None
