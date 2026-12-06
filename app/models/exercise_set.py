from sqlalchemy import CheckConstraint
from sqlalchemy.orm import validates

from app.extensions import db
from app.services.errors import ValidationError

# Highest stored RIR value; it stands for "2+" (more than 2 reps left).
MAX_RIR = 3


class ExerciseSet(db.Model):
    """A single set within an exercise. Table is named `sets`."""

    __tablename__ = "sets"
    __table_args__ = (
        CheckConstraint("reps > 0", name="ck_sets_reps_positive"),
        CheckConstraint("set_number > 0", name="ck_sets_set_number_positive"),
        CheckConstraint("weight IS NULL OR weight >= 0", name="ck_sets_weight_non_negative"),
        CheckConstraint("rir IS NULL OR (rir >= 0 AND rir <= 3)", name="ck_sets_rir_range"),
    )

    id = db.Column(db.Integer, primary_key=True)
    exercise_id = db.Column(
        db.Integer,
        db.ForeignKey("exercises.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    set_number = db.Column(db.Integer, nullable=False)
    reps = db.Column(db.Integer, nullable=False)
    weight = db.Column(db.Float, nullable=True)
    # Reps in reserve, optional. 0, 1, 2, or 3 meaning "more than 2" (shown as "2+").
    rir = db.Column(db.SmallInteger, nullable=True)

    exercise = db.relationship("Exercise", back_populates="sets")

    @validates("reps")
    def _validate_reps(self, key, value):
        if value is None:
            raise ValidationError("reps is required", field=key)
        try:
            ivalue = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError("reps must be an integer", field=key) from exc
        if ivalue <= 0:
            raise ValidationError("reps must be positive", field=key)
        return ivalue

    @validates("set_number")
    def _validate_set_number(self, key, value):
        if value is None:
            raise ValidationError("set_number is required", field=key)
        try:
            ivalue = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError("set_number must be an integer", field=key) from exc
        if ivalue <= 0:
            raise ValidationError("set_number must be positive", field=key)
        return ivalue

    @validates("weight")
    def _validate_weight(self, key, value):
        if value is None:
            return None
        try:
            fvalue = float(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError("weight must be a number", field=key) from exc
        if fvalue < 0:
            raise ValidationError("weight cannot be negative", field=key)
        return fvalue

    @validates("rir")
    def _validate_rir(self, key, value):
        if value is None:
            return None
        # Whole numbers only: 1.5 or True would otherwise slip through int().
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValidationError("rir must be an integer", field=key)
        try:
            ivalue = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError("rir must be an integer", field=key) from exc
        if not 0 <= ivalue <= MAX_RIR:
            raise ValidationError(f"rir must be between 0 and {MAX_RIR}", field=key)
        return ivalue

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "exercise_id": self.exercise_id,
            "set_number": self.set_number,
            "reps": self.reps,
            "weight": self.weight,
            "rir": self.rir,
        }
