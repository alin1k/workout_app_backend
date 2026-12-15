"""The yearly Wrapped: a user's year of training turned into fun facts.

Everything is computed from logged working sets (reps and weight). RIR and
warm-up sets are deliberately left out: both are optional and newer than most
of the data, so they would say more about when a feature shipped than about
the lifter.

Calendar questions (which year, month, weekday or hour a workout falls in) are
answered in the viewer's timezone, passed in as an IANA name. A workout counts
once it has at least one logged set.

`get_wrapped` loads the data; `build_wrapped` is the pure computation over it,
so the numbers can be tested without a database.
"""

import logging
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import distinct, func

from app.extensions import db
from app.models.exercise import Exercise
from app.models.exercise_set import ExerciseSet
from app.models.exercise_type import ExerciseType
from app.models.workout import Workout
from app.services.errors import ValidationError
from app.services.wrapped_comparisons import compare_weight

logger = logging.getLogger(__name__)

# Fewer workouts than this and the year is too thin for a Wrapped.
MIN_WORKOUTS = 5
EARLIEST_YEAR = 2000
TOP_EXERCISES = 5
# A break has to be at least this long to count as a comeback story.
COMEBACK_MIN_GAP_DAYS = 14
# Estimated one-rep maxes get silly at high reps, so those sets are left out.
E1RM_MAX_REPS = 15
# Below this many active lifters a "top X%" says too much about too few people.
PERCENTILE_MIN_USERS = 10
LEG_GROUPS = frozenset({
    "legs", "leg", "quads", "quadriceps", "hamstrings", "glutes", "calves",
})
# Legs under this share of all sets and leg day was, let's say, optional.
LEG_DAY_SKIPPED_SHARE = 10.0

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)
WEEKDAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)

# (code, label, first hour, end hour) in local time; night_owl wraps past midnight.
TIME_OF_DAY = (
    ("early_bird", "Early bird", 4, 8),
    ("morning", "Morning lifter", 8, 12),
    ("afternoon", "Afternoon lifter", 12, 17),
    ("evening", "After-work lifter", 17, 21),
    ("night_owl", "Night owl", 21, 4),
)

# (code, label, min reps, max reps or None for no limit)
REP_RANGES = (
    ("strength", "Strength (1–5 reps)", 1, 5),
    ("hypertrophy", "Hypertrophy (6–12 reps)", 6, 12),
    ("endurance", "Endurance (13+ reps)", 13, None),
)


@dataclass(frozen=True)
class SetRow:
    """One logged working set, with the workout and exercise it belongs to.

    `when` is the workout's effective time already converted to the viewer's
    timezone.
    """

    workout_id: int
    workout_name: str
    when: datetime
    exercise_type_id: int
    exercise_name: str
    muscle_group: str | None
    reps: int
    weight: float | None

    @property
    def volume(self) -> float:
        return self.reps * self.weight if self.weight else 0.0

    @property
    def weighted(self) -> bool:
        return self.weight is not None and self.weight > 0

    def exercise_type(self) -> dict:
        return {
            "id": self.exercise_type_id,
            "name": self.exercise_name,
            "muscle_group": self.muscle_group,
        }


@dataclass
class _WorkoutStats:
    id: int
    name: str
    when: datetime
    sets: int = 0
    reps: int = 0
    volume: float = 0.0
    exercise_type_ids: set[int] = field(default_factory=set)

    @property
    def day(self) -> date:
        return self.when.date()

    def to_dict(self) -> dict:
        return {
            "workout_id": self.id,
            "name": self.name,
            "date": self.when.isoformat(),
            "sets": self.sets,
            "reps": self.reps,
            "volume_kg": round(self.volume),
            "exercises": len(self.exercise_type_ids),
        }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def resolve_timezone(name: str | None) -> ZoneInfo:
    """The viewer's timezone from an IANA name; UTC when none is given."""
    if name is None or not str(name).strip():
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(str(name).strip())
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValidationError(
            "tz must be an IANA timezone name, e.g. Europe/Bucharest", field="tz"
        ) from exc


def current_year(tz: tzinfo) -> int:
    return datetime.now(timezone.utc).astimezone(tz).year


def _aware(value: datetime) -> datetime:
    # Same rule as dashboard_service._effective_date: naive means UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _effective_column():
    return func.coalesce(Workout.performed_at, Workout.created_at)


def get_wrapped(user_id: int, year: int, tz: ZoneInfo) -> dict:
    logger.info("Building wrapped for user_id=%s year=%s tz=%s", user_id, year, tz.key)

    now = datetime.now(timezone.utc)
    this_year = now.astimezone(tz).year
    if not EARLIEST_YEAR <= year <= this_year:
        raise ValidationError(
            f"year must be between {EARLIEST_YEAR} and {this_year}", field="year"
        )

    start = datetime(year, 1, 1, tzinfo=tz)
    end = datetime(year + 1, 1, 1, tzinfo=tz)

    return build_wrapped(
        _load_sets(user_id, start, end, tz),
        _load_prior_best(user_id, start),
        year=year,
        tz=tz,
        now=now,
        peers=_load_peer_totals(start, end),
        user_id=user_id,
    )


def _load_sets(user_id: int, start: datetime, end: datetime, tz: tzinfo) -> list[SetRow]:
    effective = _effective_column()
    rows = (
        db.session.query(
            Workout.id,
            Workout.name,
            effective,
            Exercise.exercise_type_id,
            ExerciseType.name,
            ExerciseType.muscle_group,
            ExerciseSet.reps,
            ExerciseSet.weight,
        )
        .join(Exercise, Exercise.workout_id == Workout.id)
        .join(ExerciseSet, ExerciseSet.exercise_id == Exercise.id)
        .join(ExerciseType, ExerciseType.id == Exercise.exercise_type_id)
        .filter(Workout.user_id == user_id, effective >= start, effective < end)
        .order_by(effective, Workout.id, Exercise.order, ExerciseSet.set_number)
        .all()
    )
    return [
        SetRow(
            workout_id=workout_id,
            workout_name=workout_name,
            when=_aware(when).astimezone(tz),
            exercise_type_id=type_id,
            exercise_name=type_name,
            muscle_group=muscle_group,
            reps=reps,
            weight=weight,
        )
        for workout_id, workout_name, when, type_id, type_name, muscle_group, reps, weight
        in rows
    ]


def _load_prior_best(user_id: int, start: datetime) -> dict[int, float]:
    """Heaviest weight per exercise type from before the year: the bar a set
    has to clear to count as a personal record."""
    effective = _effective_column()
    rows = (
        db.session.query(Exercise.exercise_type_id, func.max(ExerciseSet.weight))
        .join(Workout, Workout.id == Exercise.workout_id)
        .join(ExerciseSet, ExerciseSet.exercise_id == Exercise.id)
        .filter(
            Workout.user_id == user_id,
            effective < start,
            ExerciseSet.weight.isnot(None),
        )
        .group_by(Exercise.exercise_type_id)
        .all()
    )
    return {type_id: best for type_id, best in rows if best is not None}


def _load_peer_totals(start: datetime, end: datetime) -> list[dict]:
    """Workouts, sets and volume for every user who trained in the year."""
    effective = _effective_column()
    rows = (
        db.session.query(
            Workout.user_id,
            func.count(distinct(Workout.id)),
            func.count(ExerciseSet.id),
            func.coalesce(func.sum(ExerciseSet.reps * ExerciseSet.weight), 0.0),
        )
        .join(Exercise, Exercise.workout_id == Workout.id)
        .join(ExerciseSet, ExerciseSet.exercise_id == Exercise.id)
        .filter(effective >= start, effective < end)
        .group_by(Workout.user_id)
        .all()
    )
    return [
        {"user_id": uid, "workouts": workouts, "sets": sets, "volume_kg": float(volume)}
        for uid, workouts, sets, volume in rows
    ]


# ---------------------------------------------------------------------------
# Computation
# ---------------------------------------------------------------------------

def build_wrapped(
    rows: list[SetRow],
    prior_best: dict[int, float],
    *,
    year: int,
    tz: ZoneInfo,
    now: datetime,
    peers: list[dict] | None = None,
    user_id: int | None = None,
) -> dict:
    """Every Wrapped section from one user's sets for one year.

    `rows` must all fall inside `year` in `tz`. Sections without enough data
    come back as None (or an empty list), so the client can skip that slide.
    """
    # Stable sort: sets keep their logged order inside a workout.
    rows = sorted(rows, key=lambda r: (r.when, r.workout_id))
    workouts = _workouts(rows)
    totals = _totals(rows, workouts)
    exercise_stats = _exercise_stats(rows)
    top_exercises = _top_exercises(exercise_stats, len(rows))
    muscle_groups = _muscle_groups(rows)
    rep_ranges = _rep_ranges(rows)
    months, busiest_month = _months(workouts)
    weekdays, favorite_weekday = _weekdays(workouts)
    longest_streak = _longest_streak(workouts)
    local_now = now.astimezone(tz)

    return {
        "year": year,
        "timezone": tz.key,
        "generated_at": now.isoformat(),
        "year_complete": local_now.year > year,
        "eligible": totals["workouts"] >= MIN_WORKOUTS,
        "min_workouts": MIN_WORKOUTS,
        "totals": totals,
        "volume_comparison": compare_weight(totals["volume_kg"]),
        "months": months,
        "busiest_month": busiest_month,
        "top_exercises": top_exercises,
        "muscle_groups": muscle_groups,
        "top_muscle_group": muscle_groups[0] if muscle_groups else None,
        "leg_day": _leg_day(rows),
        "heaviest_lift": _heaviest_lift(rows),
        "personal_records": _personal_records(rows, prior_best),
        "most_improved": _most_improved(rows),
        "first_and_latest": _first_and_latest(workouts),
        "biggest_session": _biggest_session(workouts),
        "longest_streak": longest_streak,
        "weekdays": weekdays,
        "favorite_weekday": favorite_weekday,
        "time_of_day": _time_of_day(workouts),
        "comeback": _comeback(workouts),
        "rep_ranges": rep_ranges,
        "personality": _personality(
            workouts=workouts,
            totals=totals,
            top_exercises=top_exercises,
            muscle_groups=muscle_groups,
            rep_ranges=rep_ranges,
            today=local_now.date(),
            year=year,
        ),
        "percentiles": _percentiles(user_id, peers),
    }


def _pct(part: float, whole: float) -> float:
    return round(part * 100 / whole, 1) if whole else 0.0


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _e1rm(weight: float, reps: int) -> float:
    """Estimated one-rep max, Epley formula."""
    return weight if reps == 1 else weight * (1 + reps / 30)


def _normalize_group(group: str | None) -> str:
    cleaned = (group or "").strip().lower()
    return cleaned or "other"


def _workouts(rows: list[SetRow]) -> list[_WorkoutStats]:
    by_id: dict[int, _WorkoutStats] = {}
    for r in rows:
        stats = by_id.get(r.workout_id)
        if stats is None:
            stats = by_id[r.workout_id] = _WorkoutStats(r.workout_id, r.workout_name, r.when)
        stats.sets += 1
        stats.reps += r.reps
        stats.volume += r.volume
        stats.exercise_type_ids.add(r.exercise_type_id)
    return list(by_id.values())  # chronological: rows are sorted


def _totals(rows: list[SetRow], workouts: list[_WorkoutStats]) -> dict:
    days = {w.day for w in workouts}
    return {
        "workouts": len(workouts),
        "sets": len(rows),
        "reps": sum(r.reps for r in rows),
        "volume_kg": round(sum(r.volume for r in rows)),
        "exercises": len({r.exercise_type_id for r in rows}),
        "active_days": len(days),
        "active_weeks": len({_monday(d) for d in days}),
    }


def _months(workouts: list[_WorkoutStats]) -> tuple[list[dict], dict | None]:
    counts = [0] * 12
    volumes = [0.0] * 12
    for w in workouts:
        counts[w.when.month - 1] += 1
        volumes[w.when.month - 1] += w.volume

    months = [
        {
            "month": i + 1,
            "name": MONTH_NAMES[i],
            "workouts": counts[i],
            "volume_kg": round(volumes[i]),
        }
        for i in range(12)
    ]
    if not workouts:
        return months, None
    # max() keeps the first of equals, so a tie goes to the earlier month.
    busiest = max(months, key=lambda m: (m["workouts"], m["volume_kg"]))
    return months, busiest


def _exercise_stats(rows: list[SetRow]) -> dict[int, dict]:
    stats: dict[int, dict] = {}
    for r in rows:
        entry = stats.setdefault(r.exercise_type_id, {
            "exercise_type": r.exercise_type(),
            "sets": 0,
            "reps": 0,
            "volume": 0.0,
            "workouts": set(),
            "best_weight": None,
        })
        entry["sets"] += 1
        entry["reps"] += r.reps
        entry["volume"] += r.volume
        entry["workouts"].add(r.workout_id)
        if r.weighted and (entry["best_weight"] is None or r.weight > entry["best_weight"]):
            entry["best_weight"] = r.weight
    return stats


def _top_exercises(stats: dict[int, dict], total_sets: int) -> list[dict]:
    ranked = sorted(
        stats.values(),
        key=lambda e: (-e["sets"], -e["volume"], e["exercise_type"]["name"]),
    )
    return [
        {
            "rank": i + 1,
            "exercise_type": e["exercise_type"],
            "sets": e["sets"],
            "reps": e["reps"],
            "workouts": len(e["workouts"]),
            "volume_kg": round(e["volume"]),
            "best_weight": e["best_weight"],
            "share_pct": _pct(e["sets"], total_sets),
        }
        for i, e in enumerate(ranked[:TOP_EXERCISES])
    ]


def _muscle_groups(rows: list[SetRow]) -> list[dict]:
    counts = Counter(_normalize_group(r.muscle_group) for r in rows)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [
        {"muscle_group": group, "sets": sets, "share_pct": _pct(sets, len(rows))}
        for group, sets in ranked
    ]


def _leg_day(rows: list[SetRow]) -> dict | None:
    if not rows:
        return None
    leg_sets = sum(1 for r in rows if _normalize_group(r.muscle_group) in LEG_GROUPS)
    share = _pct(leg_sets, len(rows))
    return {"sets": leg_sets, "share_pct": share, "skipped": share < LEG_DAY_SKIPPED_SHARE}


def _heaviest_lift(rows: list[SetRow]) -> dict | None:
    weighted = [r for r in rows if r.weighted]
    if not weighted:
        return None
    # First of equals wins, i.e. the earliest time that weight went up.
    best = max(weighted, key=lambda r: (r.weight, r.reps))
    return {
        "exercise_type": best.exercise_type(),
        "weight": best.weight,
        "reps": best.reps,
        "workout_id": best.workout_id,
        "workout_name": best.workout_name,
        "date": best.when.isoformat(),
        "comparison": compare_weight(best.weight),
    }


def _personal_records(rows: list[SetRow], prior_best: dict[int, float]) -> dict:
    """Workouts where an exercise's heaviest set beat everything before it.

    The first time an exercise is ever logged only sets the bar; it is not a
    record. Weights from earlier years count as the bar to beat.
    """
    session_best: dict[tuple[int, int], SetRow] = {}
    for r in rows:
        if not r.weighted:
            continue
        key = (r.workout_id, r.exercise_type_id)
        if key not in session_best or r.weight > session_best[key].weight:
            session_best[key] = r

    running = dict(prior_best)
    per_type: Counter[int] = Counter()
    types: dict[int, dict] = {}
    for (_, type_id), r in session_best.items():  # chronological insertion order
        bar = running.get(type_id)
        if bar is not None and r.weight > bar:
            per_type[type_id] += 1
            types[type_id] = r.exercise_type()
        if bar is None or r.weight > bar:
            running[type_id] = r.weight

    top = None
    if per_type:
        type_id, count = min(
            per_type.items(), key=lambda kv: (-kv[1], types[kv[0]]["name"])
        )
        top = {"exercise_type": types[type_id], "count": count}

    return {
        "count": sum(per_type.values()),
        "exercise_types": len(per_type),
        "top": top,
    }


def _most_improved(rows: list[SetRow]) -> dict | None:
    """Biggest jump in estimated one-rep max, from the first month an exercise
    was done in the year to the last."""
    monthly: dict[int, dict[int, float]] = defaultdict(dict)
    types: dict[int, dict] = {}
    for r in rows:
        if not r.weighted or r.reps > E1RM_MAX_REPS:
            continue
        estimate = _e1rm(r.weight, r.reps)
        months = monthly[r.exercise_type_id]
        months[r.when.month] = max(months.get(r.when.month, 0.0), estimate)
        types[r.exercise_type_id] = r.exercise_type()

    candidates = []
    for type_id, months in monthly.items():
        if len(months) < 2:
            continue
        first, last = min(months), max(months)
        before, after = months[first], months[last]
        gain = (after - before) * 100 / before
        if gain <= 0:
            continue
        candidates.append({
            "exercise_type": types[type_id],
            "from": {"month": first, "name": MONTH_NAMES[first - 1], "e1rm": round(before, 1)},
            "to": {"month": last, "name": MONTH_NAMES[last - 1], "e1rm": round(after, 1)},
            "gain_kg": round(after - before, 1),
            "gain_pct": round(gain, 1),
        })
    if not candidates:
        return None
    return min(candidates, key=lambda c: (-c["gain_pct"], c["exercise_type"]["name"]))


def _first_and_latest(workouts: list[_WorkoutStats]) -> dict | None:
    if len(workouts) < 2:
        return None
    return {"first": workouts[0].to_dict(), "latest": workouts[-1].to_dict()}


def _biggest_session(workouts: list[_WorkoutStats]) -> dict | None:
    if not workouts:
        return None
    best = max(workouts, key=lambda w: (w.volume, w.sets))
    return {**best.to_dict(), "comparison": compare_weight(best.volume)}


def _longest_streak(workouts: list[_WorkoutStats]) -> dict | None:
    """Most calendar weeks (Monday to Sunday) in a row with a workout."""
    mondays = sorted({_monday(w.day) for w in workouts})
    if not mondays:
        return None

    best_start = run_start = mondays[0]
    best_len = run_len = 1
    for prev, current in zip(mondays, mondays[1:]):
        if current - prev == timedelta(weeks=1):
            run_len += 1
        else:
            run_start, run_len = current, 1
        if run_len > best_len:
            best_start, best_len = run_start, run_len

    return {
        "weeks": best_len,
        "start": best_start.isoformat(),
        "end": (best_start + timedelta(weeks=best_len, days=-1)).isoformat(),
    }


def _weekdays(workouts: list[_WorkoutStats]) -> tuple[list[dict], dict | None]:
    counts = Counter(w.when.weekday() for w in workouts)
    weekdays = [
        {
            "weekday": i,
            "name": WEEKDAY_NAMES[i],
            "workouts": counts[i],
            "share_pct": _pct(counts[i], len(workouts)),
        }
        for i in range(7)
    ]
    if not workouts:
        return weekdays, None
    return weekdays, max(weekdays, key=lambda d: d["workouts"])


def _time_bucket(hour: int) -> int:
    for i, (_, _, first, end) in enumerate(TIME_OF_DAY):
        inside = first <= hour < end if first < end else (hour >= first or hour < end)
        if inside:
            return i
    raise AssertionError(f"hour {hour} falls in no bucket")


def _time_of_day(workouts: list[_WorkoutStats]) -> dict | None:
    if not workouts:
        return None
    hours = Counter(w.when.hour for w in workouts)
    buckets = Counter(_time_bucket(w.when.hour) for w in workouts)
    index = max(range(len(TIME_OF_DAY)), key=lambda i: buckets[i])
    code, label, _, _ = TIME_OF_DAY[index]
    return {
        "code": code,
        "label": label,
        "workouts": buckets[index],
        "share_pct": _pct(buckets[index], len(workouts)),
        "favorite_hour": max(range(24), key=lambda h: hours[h]),
        "hours": [hours[h] for h in range(24)],
    }


def _comeback(workouts: list[_WorkoutStats]) -> dict | None:
    """The longest break of the year, if long enough to call the return a comeback."""
    days = sorted({w.day for w in workouts})
    best = None
    for left, returned in zip(days, days[1:]):
        gap = (returned - left).days
        if best is None or gap > best[0]:
            best = (gap, left, returned)
    if best is None or best[0] < COMEBACK_MIN_GAP_DAYS:
        return None

    gap, left, returned = best
    return {
        "gap_days": gap,
        "left_on": left.isoformat(),
        "returned_on": returned.isoformat(),
        "workouts_after": sum(1 for w in workouts if w.day >= returned),
    }


def _rep_ranges(rows: list[SetRow]) -> dict | None:
    if not rows:
        return None
    counts = [0] * len(REP_RANGES)
    for r in rows:
        for i, (_, _, low, high) in enumerate(REP_RANGES):
            if r.reps >= low and (high is None or r.reps <= high):
                counts[i] += 1
                break
    buckets = [
        {"code": code, "label": label, "sets": counts[i], "share_pct": _pct(counts[i], len(rows))}
        for i, (code, label, _, _) in enumerate(REP_RANGES)
    ]
    return {"favorite": max(buckets, key=lambda b: b["sets"])["code"], "buckets": buckets}


def _personality(
    *,
    workouts: list[_WorkoutStats],
    totals: dict,
    top_exercises: list[dict],
    muscle_groups: list[dict],
    rep_ranges: dict | None,
    today: date,
    year: int,
) -> dict | None:
    """The lifter archetype the year fits best.

    Each archetype has one measure and the threshold it has to reach; the one
    that clears its threshold by the widest margin wins. Nobody clears any →
    The Grinder, which is a compliment.
    """
    if not workouts:
        return None

    share = {b["code"]: b["share_pct"] for b in rep_ranges["buckets"]} if rep_ranges else {}
    top = top_exercises[0] if top_exercises else None

    # Consistency is measured from the first workout's week, so someone who
    # started in June isn't punished for January.
    # A workout dated ahead of today still counts, so the span reaches it too.
    last_day = max(min(today, date(year, 12, 31)), workouts[-1].day)
    span_weeks = (_monday(last_day) - _monday(workouts[0].day)).days // 7 + 1
    consistency = _pct(totals["active_weeks"], span_weeks)

    groups = [g["share_pct"] / 100 for g in muscle_groups if g["share_pct"] > 0]
    evenness = 0.0
    if len(groups) >= 4:
        entropy = -sum(p * math.log(p) for p in groups)
        evenness = entropy / math.log(len(groups))

    avg_sets = totals["sets"] / totals["workouts"]

    candidates = [
        (
            "the_metronome", "The Metronome", "⏱️",
            "Week in, week out. Your consistency is frankly suspicious.",
            consistency / 80 if span_weeks >= 8 else 0,
            f"You trained in {consistency:g}% of the weeks since your first workout.",
        ),
        (
            "the_specialist", "The Specialist", "🎯",
            f"You found the one. {top['exercise_type']['name'] if top else ''} found you too.",
            top["share_pct"] / 30 if top else 0,
            f"{top['share_pct']:g}% of your sets were {top['exercise_type']['name']}." if top else "",
        ),
        (
            "the_heavy_hitter", "The Heavy Hitter", "🔨",
            "Low reps, big plates, loud noises.",
            share.get("strength", 0) / 40,
            f"{share.get('strength', 0):g}% of your sets were 5 reps or fewer.",
        ),
        (
            "the_pump_chaser", "The Pump Chaser", "💪",
            "Why do 5 reps when you could do 15 and feel everything?",
            share.get("endurance", 0) / 35,
            f"{share.get('endurance', 0):g}% of your sets were 13 reps or more.",
        ),
        (
            "the_well_rounded", "The Well-Rounded", "⚖️",
            "No muscle left behind. Not even calves.",
            evenness / 0.85,
            f"Your sets were spread evenly across {len(groups)} muscle groups.",
        ),
        (
            "the_volume_junkie", "The Volume Junkie", "📈",
            "One more set? Always one more set.",
            avg_sets / 22,
            f"You averaged {avg_sets:.1f} sets per workout.",
        ),
    ]

    qualified = [c for c in candidates if c[4] >= 1]
    if qualified:
        # max() keeps the first of equals: list order breaks ties.
        code, title, emoji, tagline, _, reason = max(qualified, key=lambda c: c[4])
    else:
        code, title, emoji, tagline, reason = (
            "the_grinder", "The Grinder", "⚙️",
            "No gimmicks, no excuses. You just kept showing up.",
            f"{totals['workouts']} workouts, {totals['sets']:,} sets, zero shortcuts.",
        )
    return {"code": code, "title": title, "emoji": emoji, "tagline": tagline, "reason": reason}


def _percentiles(user_id: int | None, peers: list[dict] | None) -> dict | None:
    """Where the user ranks among everyone who trained that year, as "top X%".

    Only percentages leave the server, never anyone else's numbers, and only
    when enough people trained for a percentage to stay anonymous.
    """
    if user_id is None or not peers or len(peers) < PERCENTILE_MIN_USERS:
        return None
    mine = next((p for p in peers if p["user_id"] == user_id), None)
    if mine is None:
        return None

    def top_pct(metric: str) -> int:
        rank = 1 + sum(1 for p in peers if p[metric] > mine[metric])
        return max(1, math.ceil(rank * 100 / len(peers)))

    return {
        "users": len(peers),
        "workouts_top_pct": top_pct("workouts"),
        "sets_top_pct": top_pct("sets"),
        "volume_top_pct": top_pct("volume_kg"),
    }
