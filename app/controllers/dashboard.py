from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from app.api_version import API_PREFIX
from app.pagination import paginated_response, parse_pagination
from app.services import dashboard_service, progress_service, wrapped_service
from app.services.errors import ValidationError

dashboard_bp = Blueprint("dashboard", __name__, url_prefix=f"{API_PREFIX}/dashboard")


def _user_id() -> int:
    return int(get_jwt_identity())


@dashboard_bp.get("/summary")
@jwt_required()
def summary():
    return jsonify(dashboard_service.get_summary(_user_id()))


@dashboard_bp.get("/activity")
@jwt_required()
def activity():
    return jsonify(dashboard_service.get_activity(_user_id(), _activity_days()))


@dashboard_bp.get("/wrapped")
@jwt_required()
def wrapped():
    """The year in review. `tz` (IANA name, default UTC) decides which year,
    month, weekday and hour each workout falls in; `year` defaults to the
    current one in that timezone."""
    tz = wrapped_service.resolve_timezone(request.args.get("tz"))
    return jsonify(wrapped_service.get_wrapped(_user_id(), _wrapped_year(tz), tz))


# The Progress screen, one endpoint per section.

@dashboard_bp.get("/progress/attention")
@jwt_required()
def progress_attention():
    return jsonify(progress_service.get_attention(_user_id()))


@dashboard_bp.get("/progress/lifts")
@jwt_required()
def progress_lifts():
    pagination = parse_pagination(request.args)
    items, total = progress_service.get_lifts(
        _user_id(), pagination.limit, pagination.offset
    )
    return jsonify(paginated_response(items, total, pagination))


@dashboard_bp.get("/progress/muscles")
@jwt_required()
def progress_muscles():
    return jsonify({"muscles": progress_service.get_muscles(_user_id())})


@dashboard_bp.get("/progress/wins")
@jwt_required()
def progress_wins():
    return jsonify({"wins": progress_service.get_wins(_user_id())})


@dashboard_bp.get("/progress/<int:exercise_type_id>")
@jwt_required()
def progress(exercise_type_id: int):
    return jsonify(dashboard_service.get_progress(exercise_type_id, _user_id()))


@dashboard_bp.get("/progress/<int:exercise_type_id>/sessions")
@jwt_required()
def sessions(exercise_type_id: int):
    pagination = parse_pagination(request.args)
    items, total = dashboard_service.list_sessions(
        exercise_type_id,
        _user_id(),
        pagination.limit,
        pagination.offset,
        _exclude_workout_id(),
    )
    return jsonify(paginated_response(items, total, pagination))


def _exclude_workout_id() -> int | None:
    """Workout to leave out of the session history (the one being logged right now)."""
    raw = request.args.get("exclude_workout_id")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (ValueError, TypeError) as exc:
        raise ValidationError(
            "exclude_workout_id must be an integer", field="exclude_workout_id"
        ) from exc


def _activity_days() -> int:
    """How far back the activity feed reaches. Defaults to a 53-week grid plus
    a day of slack for the client's timezone."""
    raw = request.args.get("days")
    if raw is None or raw == "":
        return dashboard_service.ACTIVITY_DEFAULT_DAYS
    try:
        days = int(raw)
    except (ValueError, TypeError) as exc:
        raise ValidationError("days must be an integer", field="days") from exc
    if not 1 <= days <= dashboard_service.ACTIVITY_MAX_DAYS:
        raise ValidationError(
            f"days must be between 1 and {dashboard_service.ACTIVITY_MAX_DAYS}",
            field="days",
        )
    return days


def _wrapped_year(tz) -> int:
    raw = request.args.get("year")
    if raw is None or raw == "":
        return wrapped_service.current_year(tz)
    try:
        return int(raw)
    except (ValueError, TypeError) as exc:
        raise ValidationError("year must be an integer", field="year") from exc
