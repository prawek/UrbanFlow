"""Задание 8: четыре источника, три местных светофора и шесть маршрутов."""

from collections import Counter
from dataclasses import replace
from enum import Enum

from ..common.data import validate_number
from ..common.flows import SourceArrival
from ..common.network_config import (
    ExitConfig, JunctionConfig, LinkConfig, MovementConfig, NetworkConfig, SourceConfig,
)
from ..common.road_network import simulate_traffic

DEFAULT_LEFT_PROBABILITY = 0.25


class TripOutcome(str, Enum):
    """Метки состоявшихся поездок для отчёта упражнения."""

    S1_STRAIGHT = "S1_straight"
    S1_LEFT = "S1_left"
    S2_TO_I3 = "S2_to_I3"
    S3_TO_I3 = "S3_to_I3"
    S3_TO_I1 = "S3_to_I1"
    S4_TO_EXIT = "S4_to_exit"


def configuration(*, s1_rate=480, s2_rate=120, s3_rate=180, s4_rate=120,
                  p3_to_I3=0.6, horizon=600):
    """Создаёт параметры дорожной схемы и входящего спроса задания 8.

    s1_rate–s4_rate — интенсивности источников S1–S4, авт./ч; ноль отключает
    соответствующий источник. p3_to_I3 — вероятность восточного манёвра S3.
    horizon задаёт конец
    поступления, с. Смещения seed источников и выбора маршрутов заданы ниже.

    L12 и L23 не включают длины перекрёстков. На каждом перекрёстке все подходы
    используют одну длину и скорость проезда, заданные в JunctionConfig.
    """
    validate_number("p3_to_I3", p3_to_I3, allow_zero=True)
    if p3_to_I3 > 1:
        raise ValueError("p3_to_I3 должна находиться в [0, 1]")
    s1 = SourceConfig(name="S1", rate=s1_rate, seed=0)
    s2 = SourceConfig(name="S2", rate=s2_rate, seed=1)
    s3 = SourceConfig(name="S3", rate=s3_rate, seed=2)
    s4 = SourceConfig(name="S4", rate=s4_rate, seed=3)

    i1 = JunctionConfig(name="I1", length=30, speed=15, phases=(("west", 20), ("north", 10), ("east", 10)))
    i2 = JunctionConfig(name="I2", length=40, speed=10, phases=(("west", 25), ("north", 15)))
    i3 = JunctionConfig(name="I3", length=30, speed=15, phases=(("west", 18), ("north", 12)))

    s1_i1 = LinkConfig(name="S1_I1", approach_length=150, speed=15, capacity=6,
                       upstream=s1, downstream=i1, downstream_side="west")
    s2_i1 = LinkConfig(name="S2_I1", approach_length=80, speed=10, capacity=3,
                       upstream=s2, downstream=i1, downstream_side="north")
    s3_i2 = LinkConfig(name="S3_I2", approach_length=60, speed=10, capacity=3,
                       upstream=s3, downstream=i2, downstream_side="north")
    s4_i3 = LinkConfig(name="S4_I3", approach_length=70, speed=10, capacity=3,
                       upstream=s4, downstream=i3, downstream_side="north")
    i1_i2 = LinkConfig(name="I1_I2", approach_length=120, speed=12, capacity=5,
                       upstream=i1, downstream=i2, downstream_side="west")
    i2_i3 = LinkConfig(name="I2_I3", approach_length=150, speed=15, capacity=4,
                       upstream=i2, downstream=i3, downstream_side="west")
    i2_i1 = LinkConfig(name="I2_I1", approach_length=120, speed=12, capacity=3,
                       upstream=i2, downstream=i1, downstream_side="east")

    west = ExitConfig(name="west_I1", junction=i1)
    north = ExitConfig(name="north_I2", junction=i2)
    east = ExitConfig(name="east_I3", junction=i3)
    return NetworkConfig(
        segments=(s1_i1, s2_i1, s3_i2, s4_i3, i1_i2, i2_i3, i2_i1),
        intersections=(i1, i2, i3),
        sources=(s1, s2, s3, s4),
        exits=(west, north, east),
        movements=(
            MovementConfig(incoming=s1_i1, target=i1_i2, probability=1),
            MovementConfig(incoming=s2_i1, target=i1_i2, probability=1),
            MovementConfig(incoming=i1_i2, target=i2_i3, probability=1 - DEFAULT_LEFT_PROBABILITY),
            MovementConfig(incoming=i1_i2, target=north, probability=DEFAULT_LEFT_PROBABILITY),
            MovementConfig(incoming=s3_i2, target=i2_i3, probability=p3_to_I3),
            MovementConfig(incoming=s3_i2, target=i2_i1, probability=1 - p3_to_I3),
            MovementConfig(incoming=i2_i1, target=west, probability=1),
            MovementConfig(incoming=i2_i3, target=east, probability=1),
            MovementConfig(incoming=s4_i3, target=east, probability=1),
        ),
        horizon_s=horizon,
    )


CONFIG = configuration()


def _movement_weights(config, p1_left):
    """На общем подходе I2 поворачивать на север могут только машины S1."""
    validate_number("p1_left", p1_left, allow_zero=True)
    if p1_left > 1:
        raise ValueError("p1_left должна находиться в [0, 1]")
    north = next(exit for exit in config.exits if exit.name == "north_I2")

    def weights(car, _link, movements):
        if all(move.target is not north for move in movements):
            return None
        probability = p1_left if car.source == "S1" else 0
        return [probability if move.target is north else 1 - probability for move in movements]

    return weights


def run(seed=42, *, config=CONFIG, p1_left=DEFAULT_LEFT_PROBABILITY, car_arrivals=None,
        release_blocked_until=None):
    """Запускает случайные потоки или воспроизводит появления SourceArrival."""
    result = simulate_traffic(seed, config, exercise=8, car_arrivals=car_arrivals,
                              release_blocked_until=release_blocked_until,
                              movement_weights=_movement_weights(config, p1_left))
    result.parameters[0]["p1_left"] = p1_left
    return result


def compare(seed=42, *, config=CONFIG, p1_left=DEFAULT_LEFT_PROBABILITY):
    """Меняет только длительности I2: west/north 25/15 → 35/5 с."""
    junction = next(junction for junction in config.intersections if junction.name == "I2")
    changed = config.with_topology(junctions={
        junction: replace(junction, phases=(("west", 35), ("north", 5))),
    })
    return run(seed, config=config, p1_left=p1_left), run(seed, config=changed, p1_left=p1_left)


def classify_trip(car):
    """Имя фактически завершённой поездки для отчёта упражнения."""
    return {
        ("S1", "east_I3"): TripOutcome.S1_STRAIGHT,
        ("S1", "north_I2"): TripOutcome.S1_LEFT,
        ("S2", "east_I3"): TripOutcome.S2_TO_I3,
        ("S3", "east_I3"): TripOutcome.S3_TO_I3,
        ("S3", "west_I1"): TripOutcome.S3_TO_I1,
        ("S4", "east_I3"): TripOutcome.S4_TO_EXIT,
    }[car.source, car.exit]


def trip_counts(result):
    counts = Counter(classify_trip(car) for car in result.participants)
    return {trip.value: counts[trip] for trip in TripOutcome}


def demo():
    """Проверяет все ветви по одной машине с детерминированными манёврами."""
    cases = (("S1", 0, 0.6), ("S1", 1, 0.6), ("S2", 0.25, 0.6),
             ("S3", 0.25, 1), ("S3", 0.25, 0), ("S4", 0.25, 0.6))
    return tuple(
        run(config=configuration(horizon=1, p3_to_I3=p3_to_I3), p1_left=p1_left,
            car_arrivals=[SourceArrival(time=0, source=source)])
        for source, p1_left, p3_to_I3 in cases
    )


def spillback_demo(seed=42):
    return run(seed, release_blocked_until={"I3": 240})


if __name__ == "__main__":
    from ..common.reporting import display

    display(run(), show_log=True)
