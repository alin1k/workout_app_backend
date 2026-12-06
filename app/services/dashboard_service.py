import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.exercise import Exercise
from app.models.exercise_set import ExerciseSet
from app.models.exercise_type import ExerciseType
from app.models.workout import Workout
from app.services.errors import NotFoundError

logger = logging.getLogger(__name__)

ACTIVITY_DEFAULT_DAYS = 53 * 7 + 1
ACTIVITY_MAX_DAYS = 2 * 366


def _effective_date(workout: Workout) -> datetime:
    """A workout's effective date: performed_at, falling back to created_at.

    `performed_at` is nullable and stored values may come back naive depending on
    the driver; treat any naive datetime as UTC so comparisons against an aware
    `now` never raise.
    """
    value = workout.performed_at or workout.created_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def get_summary(user_id: int) -> dict:
    """This-week stats + the exercise types that have logged sets."""
    logger.info("Building dashboard summary for user_id=%s", user_id)

    workouts = (
        Workout.query.filter(Workout.user_id == user_id)
        .options(
            selectinload(Workout.exercises).selectinload(Exercise.sets),
            selectinload(Workout.exercises).selectinload(Exercise.exercise_type),
        )
        .all()
    )

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)

    volume = 0.0
    sessions = 0
    set_count = 0
    type_counts: dict[int, dict] = {}

    for workout in workouts:
        in_window = cutoff <= _effective_date(workout) <= now
        if in_window:
            sessions += 1

        for exercise in workout.exercises:
            sets = exercise.sets
            if sets and exercise.exercise_type is not None:
                entry = type_counts.setdefault(
                    exercise.exercise_type_id,
                    {
                        "id": exercise.exercise_type.id,
                        "name": exercise.exercise_type.name,
                        "muscle_group": exercise.exercise_type.muscle_group,
                        "times_logged": 0,
                    },
                )
                entry["times_logged"] += 1

            if in_window:
                set_count += len(sets)
                for s in sets:
                    if s.weight is not None:
                        volume += s.reps * s.weight

    exercise_types = sorted(
        type_counts.values(), key=lambda t: (-t["times_logged"], t["name"])
    )

    return {
        "week": {
            "volume_kg": round(volume),
            "sessions": sessions,
            "sets": set_count,
        },
        "exercise_types": exercise_types,
    }


def _get_exercise_type(exercise_type_id: int) -> ExerciseType:
    # ExerciseType is global — no user filter (same as workout_service.add_exercise).
    exercise_type = db.session.get(ExerciseType, exercise_type_id)
    if exercise_type is None:
        logger.warning("ExerciseType id=%s not found", exercise_type_id)
        raise NotFoundError("exercise type not found")
    return exercise_type


def get_progress(exercise_type_id: int, user_id: int) -> dict:
    """Per-workout 'heaviest set' series + PR for one exercise type."""
    logger.info(
        "Building progress for exercise_type_id=%s user_id=%s",
        exercise_type_id, user_id,
    )
    exercise_type = _get_exercise_type(exercise_type_id)

    # Only this user's workouts that contain an exercise of this type, sets eager-loaded.
    workouts = (
        Workout.query.join(Exercise, Exercise.workout_id == Workout.id)
        .filter(
            Workout.user_id == user_id,
            Exercise.exercise_type_id == exercise_type_id,
        )
        .options(selectinload(Workout.exercises).selectinload(Exercise.sets))
        .distinct()
        .all()
    )

    # Gather, per workout, every set belonging to an exercise instance of this type
    # (a type appearing as two entries in one workout → sets merged into one point).
    workout_sets: list[tuple[Workout, list]] = []
    for workout in workouts:
        sets = [
            s
            for exercise in workout.exercises
            if exercise.exercise_type_id == exercise_type_id
            for s in exercise.sets
        ]
        if sets:
            workout_sets.append((workout, sets))

    workout_sets.sort(key=lambda ws: (_effective_date(ws[0]), ws[0].id))

    # unit: "kg" if any set of this type across the whole history has a weight.
    unit = "kg" if any(
        s.weight is not None for _, sets in workout_sets for s in sets
    ) else "reps"

    series = []
    for workout, sets in workout_sets:
        if unit == "kg":
            weighted = [s for s in sets if s.weight is not None]
            if not weighted:
                # Only bodyweight sets of a weighted type → skip (never mix units).
                continue
            value = max(s.weight for s in weighted)
            volume = round(sum(s.reps * s.weight for s in weighted))
        else:
            value = max(s.reps for s in sets)
            volume = 0

        series.append({
            "workout_id": workout.id,
            "workout_name": workout.name,
            "date": _effective_date(workout).isoformat(),
            "value": value,
            "sets": len(sets),
            "volume_kg": volume,
        })

    pr = None
    if series:
        # First workout (in chart order) that achieves the max value.
        best = max(p["value"] for p in series)
        pr_point = next(p for p in series if p["value"] == best)
        pr = {"value": best, "date": pr_point["date"]}

    return {
        "exercise_type": {
            "id": exercise_type.id,
            "name": exercise_type.name,
            "muscle_group": exercise_type.muscle_group,
        },
        "unit": unit,
        "series": series,
        "pr": pr,
    }


def get_activity(user_id: int, days: int) -> dict:
    """One entry per workout in the last `days` days, oldest first, with its
    set count — the raw material for the activity grid.

    Deliberately not bucketed per day: which calendar day a workout falls on
    depends on the viewer's timezone, so the client does the grouping.
    """
    logger.info("Building activity feed for user_id=%s days=%s", user_id, days)

    since = datetime.now(timezone.utc) - timedelta(days=days)
    effective = func.coalesce(Workout.performed_at, Workout.created_at)
    rows = (
        db.session.query(Workout, func.count(ExerciseSet.id))
        .outerjoin(Exercise, Exercise.workout_id == Workout.id)
        .outerjoin(ExerciseSet, ExerciseSet.exercise_id == Exercise.id)
        .filter(Workout.user_id == user_id, effective >= since)
        .group_by(Workout.id)
        .order_by(effective, Workout.id)
        .all()
    )

    return {
        "days": days,
        "sessions": [
            {
                "workout_id": workout.id,
                "date": _effective_date(workout).isoformat(),
                "sets": set_count,
            }
            for workout, set_count in rows
        ],
    }


def list_sessions(
    exercise_type_id: int,
    user_id: int,
    limit: int,
    offset: int,
    exclude_workout_id: int | None = None,
) -> tuple[list[dict], int]:
    """Past sessions of one exercise type, newest first, with every set logged.

    A session is one workout that has at least one set of this type (a type
    appearing as two entries in one workout → sets merged into one session, same
    as the chart). `exclude_workout_id` leaves out the workout being logged right
    now: its sets are already on screen, so history starts at the one before.
    """
    logger.info(
        "Listing sessions for exercise_type_id=%s user_id=%s limit=%s offset=%s "
        "exclude_workout_id=%s",
        exercise_type_id, user_id, limit, offset, exclude_workout_id,
    )
    _get_exercise_type(exercise_type_id)

    # Filter on sets (not just exercises) so a workout where the exercise was
    # added but nothing logged doesn't show up as an empty page entry.
    has_sets = (
        select(ExerciseSet.id)
        .join(Exercise, Exercise.id == ExerciseSet.exercise_id)
        .where(
            Exercise.workout_id == Workout.id,
            Exercise.exercise_type_id == exercise_type_id,
        )
        .exists()
    )
    query = Workout.query.filter(Workout.user_id == user_id, has_sets)
    if exclude_workout_id is not None:
        query = query.filter(Workout.id != exclude_workout_id)

    total = query.count()
    # Same ordering as _effective_date, done in SQL so limit/offset page correctly.
    workouts = (
        query.order_by(
            func.coalesce(Workout.performed_at, Workout.created_at).desc(),
            Workout.id.desc(),
        )
        .options(
            selectinload(Workout.exercises).selectinload(Exercise.sets),
            selectinload(Workout.exercises).selectinload(Exercise.warmup_sets),
        )
        .limit(limit)
        .offset(offset)
        .all()
    )

    sessions = []
    for workout in workouts:
        entries = [e for e in workout.exercises if e.exercise_type_id == exercise_type_id]
        sets = [s for exercise in entries for s in exercise.sets]
        # If the type appears twice in one workout, the first entry's warm-ups
        # stand for the session (you only warm up for a movement once).
        warmup = next((e.warmup_dict() for e in entries if e.warmup_sets), None)
        sessions.append({
            "workout_id": workout.id,
            "workout_name": workout.name,
            "date": _effective_date(workout).isoformat(),
            "sets": [
                {"reps": s.reps, "weight": s.weight, "rir": s.rir}
                for s in sorted(sets, key=lambda s: (s.set_number, s.id))
            ],
            "warmup": warmup,
        })
    return sessions, total
