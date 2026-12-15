"""What a pile of lifted kilograms weighs as much as, for the yearly Wrapped.

A ladder of things, lightest first. A total is measured against the heaviest
thing it fully reaches, so the comparison climbs as the year goes on: one
elephant, two elephants... until the total tips over into a T-rex, then a
school bus, and so on. Weights are rough real-world figures: close enough to
be fun, not a physics citation.
"""

import math
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Comparable:
    code: str
    name: str
    plural: str
    emoji: str
    weight_kg: float
    quip: str

    def to_dict(self) -> dict:
        return asdict(self)


LADDER: tuple[Comparable, ...] = (
    Comparable(
        "pineapple", "pineapple", "pineapples", "🍍", 1,
        "Spiky, sweet, and honestly a decent start.",
    ),
    Comparable(
        "house_cat", "house cat", "house cats", "🐈", 4.5,
        "It did not consent to being lifted. Cats never do.",
    ),
    Comparable(
        "golden_retriever", "golden retriever", "golden retrievers", "🐕", 30,
        "Who's a strong human? You are! Yes you are!",
    ),
    Comparable(
        "fridge", "fully stocked fridge", "fully stocked fridges", "🧊", 100,
        "Ironically, the thing standing between you and your macros.",
    ),
    Comparable(
        "vending_machine", "vending machine", "vending machines", "🥤", 300,
        "You finally won a fight with the snack machine.",
    ),
    Comparable(
        "grand_piano", "grand piano", "grand pianos", "🎹", 450,
        "Your muscles are playing a symphony, mostly in the key of ouch.",
    ),
    Comparable(
        "cow", "cow", "cows", "🐄", 700,
        "Udderly impressive.",
    ),
    Comparable(
        "family_car", "family car", "family cars", "🚗", 1_500,
        "Pushing the car out of a parking spot now counts as cardio.",
    ),
    Comparable(
        "hippo", "hippo", "hippos", "🦛", 3_000,
        "Hungry, hungry gains.",
    ),
    Comparable(
        "elephant", "elephant", "elephants", "🐘", 6_000,
        "An elephant never forgets. Neither will your hamstrings.",
    ),
    Comparable(
        "t_rex", "T-rex", "T-rexes", "🦖", 8_000,
        "Tiny arms? Can't relate.",
    ),
    Comparable(
        "school_bus", "school bus", "school buses", "🚌", 12_000,
        "The wheels on the bus go clank, clank, clank.",
    ),
    Comparable(
        "semi_truck", "fully loaded semi truck", "fully loaded semi trucks", "🚛", 36_000,
        "Breaker breaker, there's a beast in the weight room.",
    ),
    Comparable(
        "battle_tank", "battle tank", "battle tanks", "🪖", 60_000,
        "You are now, officially, a tank.",
    ),
    Comparable(
        "blue_whale", "blue whale", "blue whales", "🐋", 150_000,
        "The biggest animal that ever lived. Second biggest lifter: you.",
    ),
    Comparable(
        "statue_of_liberty", "Statue of Liberty", "Statues of Liberty", "🗽", 204_000,
        "Give me your tired, your sore, your huddled plates.",
    ),
    Comparable(
        "space_station", "International Space Station", "International Space Stations",
        "🛰️", 420_000,
        "Houston, we have a PR.",
    ),
    Comparable(
        "space_shuttle", "space shuttle at liftoff", "space shuttles at liftoff", "🚀", 2_000_000,
        "3, 2, 1... liftoff. Literally.",
    ),
    Comparable(
        "eiffel_tower", "Eiffel Tower", "Eiffel Towers", "🗼", 10_100_000,
        "It took them two years to build it. You lifted it in one.",
    ),
    Comparable(
        "titanic", "Titanic", "Titanics", "🚢", 52_000_000,
        "The ship sank. Your numbers didn't.",
    ),
    Comparable(
        "aircraft_carrier", "aircraft carrier", "aircraft carriers", "⚓", 100_000_000,
        "You don't need a navy. You are the navy.",
    ),
    Comparable(
        "great_pyramid", "Great Pyramid of Giza", "Great Pyramids of Giza", "🔺", 6_000_000_000,
        "The pharaohs needed 20 years and thousands of workers. You needed a gym membership.",
    ),
)


def _round_count(count: float) -> float | int:
    """One decimal while the number is small (2.4 elephants), whole above that."""
    if count < 10:
        rounded = round(count, 1)
        return int(rounded) if rounded.is_integer() else rounded
    return round(count)


def _format_count(count: float | int) -> str:
    return f"{count:,}" if isinstance(count, int) else f"{count:,.1f}"


def compare_weight(kg: float | None) -> dict | None:
    """The `kg` total measured in the heaviest ladder item it reaches.

    Returns None for nothing lifted. Below the lightest item the count is a
    fraction of it (0.4 pineapples). `next` is the item one rung up and how
    many more kilograms it takes to reach one of it; None at the top.
    """
    if kg is None or kg <= 0:
        return None

    reached = [i for i, item in enumerate(LADDER) if item.weight_kg <= kg]
    if reached:
        index = reached[-1]
        next_item = LADDER[index + 1] if index + 1 < len(LADDER) else None
    else:
        # Not even one of the lightest item yet: that is also the next goal.
        index = 0
        next_item = LADDER[0]

    item = LADDER[index]
    count = _round_count(kg / item.weight_kg)
    noun = item.name if count == 1 else item.plural

    return {
        "kg": round(kg),
        "item": item.to_dict(),
        "count": count,
        "phrase": f"{_format_count(count)} {noun}",
        "next": None if next_item is None else {
            **next_item.to_dict(),
            "remaining_kg": math.ceil(next_item.weight_kg - kg),
        },
    }
