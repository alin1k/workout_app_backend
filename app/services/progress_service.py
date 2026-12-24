"""The Progress screen: is the training working, and what should change?

Four sections, each with its own endpoint, answered from logged working sets
(warm-ups are left out):
  * lifts     - is each current exercise improving, holding or stalled?
  * muscles   - how do the last 7 days compare with a usual week, per muscle group?
  * wins      - which records fell recently?
  * attention - the few things worth acting on out of lifts and muscles.

Each one loads only the sets it needs, so the screen doesn't get slower with
every workout logged:
  * lifts     - the lifts on the requested page, over HISTORY_DAYS
  * muscles   - counts per muscle group over the last few weeks
  * wins      - the last WINS_DAYS. A record has to beat everything before it, so
                older sets come along too, but summarised by the database
  * attention - every current lift, over HISTORY_DAYS

About RIR (reps in reserve). It's optional and newer than most of the data, so a
set without it is "unknown", never "to failure". RIR therefore only ever compares
rated sets with rated sets: otherwise the first session with RIR filled in would
look like a jump in strength.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, distinct, func

from app.extensions import db
from app.models.exercise import Exercise
from app.models.exercise_set import MAX_RIR, ExerciseSet
from app.models.exercise_type import ExerciseType
from app.models.workout import Workout

logger = logging.getLogger(__name__)

# A lift not trained for this long is no longer part of the current routine.
CURRENT_LIFT_DAYS = 42
# How far back a lift's status and trend look. Shared by lifts and attention, so
# the two sections always agree.
HISTORY_DAYS = 182
# Fewer sessions than this say nothing about a trend yet.
MIN_SESSIONS = 3
# A session is progress when it beats the best of this many sessions before it.
# Not the all-time best: coming back from a break should count as improving.
LOOKBACK_SESSIONS = 4
# Sessions in a row without progress before a lift counts as stalled.
STALLED_AFTER = 3
# Gains smaller than this are formula noise (e.g. 80x8 against 82.5x7).
MIN_GAIN = 1.005
TREND_POINTS = 8

WEEK = timedelta(days=7)
# "Usual" is the weekly average over up to this many weeks before the current one.
USUAL_WEEKS = 4
MIN_USUAL_WEEKS = 2
# A muscle group is low when it got under this share of a usual week. Groups that
# normally get only a few sets are ignored, their numbers swing too much.
LOW_MUSCLE_SHARE = 0.5
LOW_MUSCLE_MIN_USUAL = 4

WINS_DAYS = 30
MAX_WINS = 5
MAX_ATTENTION = 3
MAX_STALLED_ATTENTION = 2

# Average RIR over the stalled sessions: at or above EASY there's room to push,
# at or below MAXED nearly every set goes to failure.
EASY_AVG_RIR = 2.0
MAXED_AVG_RIR = 0.5
MIN_RATED_SETS = 3


@dataclass(frozen=True)
class SetRow:
    """One logged working set, with the workout and exercise it belongs to."""

    workout_id: int
    when: datetime
    exercise_type_id: int
    exercise_name: str
    muscle_group: str | None
    reps: int
    weight: float | None
    rir: int | None

    @property
    def load(self) -> float:
        """Weight on the bar; 0 for bodyweight sets."""
        return self.weight or 0.0

    def strength(self, use_rir: bool) -> float:
        """Estimated one-rep max (Epley), or plain reps for a bodyweight set.

        With `use_rir` the reps left in the tank count as if they'd been done.
        """
        reps = self.reps + (self.rir or 0 if use_rir else 0)
        return self.load * (1 + reps / 30) if self.load else float(reps)

    def to_dict(self) -> dict:
        return {"reps": self.reps, "weight": self.weight, "rir": self.rir}


@dataclass(frozen=True)
class _Session:
    """All sets of one lift in one workout, boiled down to what gets compared."""

    when: datetime
    sets: list[SetRow]
    top: SetRow
    # Best estimate from weight and reps alone.
    plain: float
    # Best estimate counting RIR; None unless the top set was rated.
    rated: float | None


@dataclass(frozen=True)
class _PastSets:
    """All older sets of one lift with the same weight and reps, as one row.

    Keeping only the best RIR (None if none were rated) loses nothing: records
    are only ever compared with the best set at a given weight and reps.
    """

    reps: int
    load: float
    rir: int | None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def get_lifts(user_id: int, limit: int, offset: int) -> tuple[list[dict], int]:
    """One page of current lifts, most trained first, and how many there are."""
    logger.info(
        "Building progress lifts for user_id=%s limit=%s offset=%s", user_id, limit, offset
    )
    now = datetime.now(timezone.utc)
    query = _recent_types(user_id, now, CURRENT_LIFT_DAYS)
    total = query.count()
    type_ids = [row.id for row in query.limit(limit).offset(offset)]
    return _load_lifts(user_id, type_ids, now), total


def get_muscles(user_id: int) -> list[dict]:
    logger.info("Building progress muscles for user_id=%s", user_id)
    now = datetime.now(timezone.utc)
    first, _ = _training_span(user_id, now)
    return _muscles(user_id, first, now) if first else []


def get_wins(user_id: int) -> list[dict]:
    """The newest record of each lift, for the lifts that set one recently."""
    logger.info("Building progress wins for user_id=%s", user_id)
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=WINS_DAYS)
    type_ids = [row.id for row in _recent_types(user_id, now, WINS_DAYS)]
    sessions = _load_sessions(user_id, type_ids, now, since)
    older = _load_past_sets(user_id, type_ids, since)
    wins = [
        win
        for type_id in type_ids
        if (win := _latest_win(sessions[type_id], older.get(type_id, [])))
    ]
    wins.sort(key=lambda win: win["date"], reverse=True)
    return wins[:MAX_WINS]


def get_attention(user_id: int) -> dict:
    """The few things worth acting on, most important first.

    `days_since_last_workout` is None for a user who hasn't logged anything yet;
    `has_trends` says whether any lift has enough sessions to be judged, which
    tells "nothing is wrong" apart from "can't tell yet".
    """
    logger.info("Building progress attention for user_id=%s", user_id)
    now = datetime.now(timezone.utc)
    first, last = _training_span(user_id, now)
    if first is None:
        return {"days_since_last_workout": None, "has_trends": False, "items": []}

    days_since = (now - last).days
    # After a week off every muscle is low. Say that once instead.
    if days_since >= WEEK.days:
        return {
            "days_since_last_workout": days_since,
            "has_trends": False,
            "items": [{"kind": "inactive", "days": days_since}],
        }

    type_ids = [row.id for row in _recent_types(user_id, now, CURRENT_LIFT_DAYS)]
    lifts = _load_lifts(user_id, type_ids, now)
    return {
        "days_since_last_workout": days_since,
        "has_trends": any(lift["status"] != "new" for lift in lifts),
        "items": _attention_items(lifts, _muscles(user_id, first, now)),
    }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _effective_column():
    return func.coalesce(Workout.performed_at, Workout.created_at)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _user_sets(user_id: int, now: datetime, *columns):
    """Query over the user's logged sets, joined with everything around them.
    Workouts planned for later haven't happened yet, so they're left out."""
    return (
        db.session.query(*columns)
        .select_from(Workout)
        .join(Exercise, Exercise.workout_id == Workout.id)
        .join(ExerciseType, ExerciseType.id == Exercise.exercise_type_id)
        .join(ExerciseSet, ExerciseSet.exercise_id == Exercise.id)
        .filter(Workout.user_id == user_id, _effective_column() <= now)
    )


def _training_span(
    user_id: int, now: datetime
) -> tuple[datetime, datetime] | tuple[None, None]:
    """When the user's first and latest workouts were."""
    effective = _effective_column()
    first, last = _user_sets(user_id, now, func.min(effective), func.max(effective)).one()
    return (_aware(first), _aware(last)) if first else (None, None)


def _recent_types(user_id: int, now: datetime, days: int):
    """Ids of the lifts trained in the last `days` days. The ones trained most
    often come first: those are the ones the user cares about."""
    return (
        _user_sets(user_id, now, ExerciseType.id)
        .filter(_effective_column() >= now - timedelta(days=days))
        .group_by(ExerciseType.id, ExerciseType.name)
        .order_by(
            func.count(distinct(Workout.id)).desc(), ExerciseType.name, ExerciseType.id
        )
    )


def _load_sessions(
    user_id: int, type_ids: list[int], now: datetime, since: datetime
) -> dict[int, list[_Session]]:
    """Sessions of the given lifts from `since` on, oldest first, by exercise type id."""
    if not type_ids:
        return {}
    effective = _effective_column()
    query = _user_sets(
        user_id,
        now,
        Workout.id,
        effective,
        ExerciseType.id,
        ExerciseType.name,
        ExerciseType.muscle_group,
        ExerciseSet.reps,
        ExerciseSet.weight,
        ExerciseSet.rir,
    ).filter(ExerciseType.id.in_(type_ids), effective >= since)
    query = query.order_by(
        effective, Workout.id, Exercise.order, ExerciseSet.set_number, ExerciseSet.id
    )

    by_type: dict[int, list[SetRow]] = defaultdict(list)
    for row in query:
        by_type[row[2]].append(SetRow(row[0], _aware(row[1]), *row[2:]))
    return {type_id: _sessions(rows) for type_id, rows in by_type.items()}


def _load_past_sets(
    user_id: int, type_ids: list[int], before: datetime
) -> dict[int, list[_PastSets]]:
    """What the given lifts had been done with before `before`, by exercise type
    id. One row per weight and reps, so years of training stay a short list."""
    if not type_ids:
        return {}
    rows = (
        _user_sets(
            user_id,
            before,
            ExerciseType.id,
            ExerciseSet.reps,
            ExerciseSet.weight,
            func.max(ExerciseSet.rir),
        )
        .filter(ExerciseType.id.in_(type_ids), _effective_column() < before)
        .group_by(ExerciseType.id, ExerciseSet.reps, ExerciseSet.weight)
    )
    by_type: dict[int, list[_PastSets]] = defaultdict(list)
    for type_id, reps, weight, rir in rows:
        by_type[type_id].append(_PastSets(reps, weight or 0.0, rir))
    return by_type


def _load_lifts(user_id: int, type_ids: list[int], now: datetime) -> list[dict]:
    """Status of the given lifts, in the given order."""
    sessions = _load_sessions(user_id, type_ids, now, now - timedelta(days=HISTORY_DAYS))
    return [_lift(sessions[type_id]) for type_id in type_ids]


# ---------------------------------------------------------------------------
# Lifts
# ---------------------------------------------------------------------------

def _sessions(rows: list[SetRow]) -> list[_Session]:
    # Once a lift has been loaded, its bodyweight sets aren't comparable.
    if any(r.load for r in rows):
        rows = [r for r in rows if r.load]

    by_workout: dict[int, list[SetRow]] = {}
    for r in rows:
        by_workout.setdefault(r.workout_id, []).append(r)

    sessions = []
    for sets in by_workout.values():
        # Equal sets: prefer a rated one, then the one with more left in the tank.
        top = max(sets, key=lambda s: (s.strength(False), -1 if s.rir is None else s.rir))
        rated = None
        if top.rir is not None:
            rated = max(s.strength(True) for s in sets if s.rir is not None)
        sessions.append(_Session(sets[0].when, sets, top, top.strength(False), rated))
    return sessions


def _progress_kind(session: _Session, before: list[_Session]) -> str | None:
    """How `session` beats the ones before it: "load" (more weight or reps),
    "rir" (same work with more left in the tank), or None when it doesn't."""
    if session.plain > max(s.plain for s in before) * MIN_GAIN:
        return "load"

    rated = [s.rated for s in before if s.rated is not None]
    if session.rated is None or not rated or session.rated <= max(rated) * MIN_GAIN:
        return None
    # Unrated sessions can only be compared on weight and reps: don't call it
    # progress if one of them was plainly better.
    if any(s.rated is None and s.plain > session.plain for s in before):
        return None
    return "rir"


def _lift(sessions: list[_Session]) -> dict:
    # The first session is the baseline, so it counts as the last progress made.
    last_index, kind = 0, None
    for i in range(1, len(sessions)):
        found = _progress_kind(sessions[i], sessions[max(0, i - LOOKBACK_SESSIONS):i])
        if found:
            last_index, kind = i, found
    since = len(sessions) - 1 - last_index

    if len(sessions) < MIN_SESSIONS:
        status = "new"
    elif since >= STALLED_AFTER:
        status = "stalled"
    elif kind and since <= 1:
        status = "improving"
    else:
        status = "holding"

    # Like the comparisons, the trend line never mixes rated and unrated sessions.
    # When RIR is where the progress shows, leave out the sessions without it.
    showing_rir = status == "improving" and kind == "rir"
    trend = [s for s in sessions if s.rated is not None] if showing_rir else sessions
    trend = trend[-TREND_POINTS:]
    use_rir = all(s.rated is not None for s in trend)
    first, latest = sessions[0].top, sessions[-1]

    return {
        "exercise_type": _exercise_type(first),
        "status": status,
        "progress_kind": kind if status == "improving" else None,
        "sessions_since_progress": since,
        "effort": _effort(sessions[last_index + 1:]) if status == "stalled" else None,
        "last_date": latest.when.isoformat(),
        "top_set": latest.top.to_dict(),
        "trend": [round(s.rated if use_rir else s.plain, 1) for s in trend],
    }


def _effort(sessions: list[_Session]) -> str:
    """How hard the sets of a stalled stretch were, going by RIR."""
    rated = [s.rir for session in sessions for s in session.sets if s.rir is not None]
    if len(rated) < MIN_RATED_SETS:
        return "unknown"
    average = sum(rated) / len(rated)
    if average >= EASY_AVG_RIR:
        return "easy"
    if average <= MAXED_AVG_RIR:
        return "maxed"
    return "solid"


def _exercise_type(row: SetRow) -> dict:
    return {
        "id": row.exercise_type_id,
        "name": row.exercise_name,
        "muscle_group": row.muscle_group,
    }


# ---------------------------------------------------------------------------
# Wins
# ---------------------------------------------------------------------------

def _latest_win(sessions: list[_Session], older: list[_PastSets]) -> dict | None:
    """The newest record of one lift among its recent `sessions`. The first
    session ever only sets the bar, so it can't be a win."""
    # Same rule as in _sessions, across recent and older sets: once a lift has
    # been loaded, its bodyweight sets aren't comparable.
    if any(s.load for session in sessions for s in session.sets):
        older = [p for p in older if p.load]
    elif any(p.load for p in older):
        return None

    for i in range(len(sessions) - 1, -1, -1):
        past = older + [s for before in sessions[:i] for s in before.sets]
        if not past:
            return None
        win = _session_win(sessions[i], past)
        if win:
            return win
    return None


def _session_win(session: _Session, past: list[SetRow | _PastSets]) -> dict | None:
    heaviest_before = max(p.load for p in past)
    # Heaviest first, so the most impressive set of the session is the one shown.
    sets = sorted(session.sets, key=lambda s: (s.load, s.reps, s.rir or 0), reverse=True)

    def win(kind: str, row: SetRow, previous: float) -> dict:
        return {
            "kind": kind,
            "exercise_type": _exercise_type(row),
            "date": session.when.isoformat(),
            "set": row.to_dict(),
            "previous": previous,
        }

    if sets[0].load > heaviest_before:
        return win("weight", sets[0], heaviest_before)

    for s in sets:
        # Only at a weight used before, and only if nothing heavier matched it.
        if any(p.load == s.load for p in past):
            best = max(p.reps for p in past if p.load >= s.load)
            if s.reps > best:
                return win("reps", s, best)

    for s in sets:
        if s.rir is None:
            continue
        same = [
            p.rir for p in past
            if p.load == s.load and p.reps == s.reps and p.rir is not None
        ]
        best_total = max(
            (p.reps + (p.rir or 0) for p in past if p.load >= s.load), default=0
        )
        if same and s.reps + s.rir > best_total:
            return win("rir", s, max(same))
    return None


# ---------------------------------------------------------------------------
# Muscle groups
# ---------------------------------------------------------------------------

def _muscles(user_id: int, first: datetime, now: datetime) -> list[dict]:
    """Sets per muscle group over the last 7 days, next to a usual week.

    Rolling days rather than a calendar week, which would look low every Monday.
    `first` is when the user started training: `usual` is None until there are
    enough full weeks to average.
    """
    week_start = now - WEEK
    weeks = max(0, min(USUAL_WEEKS, (week_start - first) // WEEK))

    effective = _effective_column()
    this_week = effective >= week_start
    # The top RIR value means "more than 2 left": too light to be a hard set.
    easy = this_week & (ExerciseSet.rir == MAX_RIR)
    rows = (
        _user_sets(
            user_id,
            now,
            ExerciseType.muscle_group,
            func.count(case((this_week, 1))),
            func.count(case((easy, 1))),
            func.count(),
        )
        .filter(effective >= week_start - weeks * WEEK)
        .group_by(ExerciseType.muscle_group)
    )

    # Merged here because muscle_group is free text: "Legs" and "legs " are one group.
    groups: dict[str, dict] = defaultdict(lambda: {"sets": 0, "easy_sets": 0, "before": 0})
    for muscle_group, sets, easy_sets, total in rows:
        group = groups[(muscle_group or "").strip().lower() or "other"]
        group["sets"] += sets
        group["easy_sets"] += easy_sets
        group["before"] += total - sets

    has_usual = weeks >= MIN_USUAL_WEEKS
    result = []
    for name, group in groups.items():
        usual = round(group["before"] / weeks, 1) if has_usual else None
        result.append({
            "muscle_group": name,
            "sets": group["sets"],
            "easy_sets": group["easy_sets"],
            "usual": usual,
            "low": (
                usual is not None
                and usual >= LOW_MUSCLE_MIN_USUAL
                and group["sets"] < usual * LOW_MUSCLE_SHARE
            ),
        })
    result.sort(key=lambda m: (-m["sets"], -(m["usual"] or 0), m["muscle_group"]))
    return result


# ---------------------------------------------------------------------------
# Attention
# ---------------------------------------------------------------------------

def _attention_items(lifts: list[dict], muscles: list[dict]) -> list[dict]:
    stalled = [
        {
            "kind": "stalled",
            "exercise_type": lift["exercise_type"],
            "sessions": lift["sessions_since_progress"],
            "effort": lift["effort"],
        }
        for lift in lifts
        if lift["status"] == "stalled"
    ]
    low = [
        {
            "kind": "low_muscle",
            "muscle_group": m["muscle_group"],
            "sets": m["sets"],
            "usual": m["usual"],
        }
        for m in sorted(muscles, key=lambda m: m["sets"] / m["usual"] if m["usual"] else 1)
        if m["low"]
    ]
    # Lifts first, but leave room for a neglected muscle when there is one.
    room = MAX_STALLED_ATTENTION if low else MAX_ATTENTION
    return (stalled[:room] + low)[:MAX_ATTENTION]
