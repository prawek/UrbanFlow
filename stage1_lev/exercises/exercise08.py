"""Задание 8: четыре источника, три местных светофора и шесть маршрутов."""

from dataclasses import replace
from enum import Enum

from ..common.data import validate_number
from ..common.network_config import (
    ExitConfig, JunctionConfig, LinkConfig, NetworkConfig, RouteArrival, RouteConfig, SourceConfig,
)
from ..common.road_network import simulate_traffic

class Route(str, Enum):
    S1_STRAIGHT = "S1_straight"
    S1_LEFT = "S1_left"
    S2_TO_I3 = "S2_to_I3"
    S3_TO_I3 = "S3_to_I3"
    S3_TO_I1 = "S3_to_I1"
    S4_TO_EXIT = "S4_to_exit"


def configuration(*, s1_rate=480, s2_rate=120, s3_rate=180, s4_rate=120,
                  p1_left=0.25, p3_to_I3=0.6, horizon=600):
    """Создаёт параметры дорожной схемы и входящего спроса задания 8.

    s1_rate–s4_rate — интенсивности источников S1–S4, авт./ч; ноль отключает
    соответствующий источник. p1_left — вероятность северного выхода S1 на I2,
    p3_to_I3 — вероятность восточного маршрута S3. horizon задаёт конец
    поступления, с. Смещения seed источников и выбора маршрутов заданы ниже.

    L12 и L23 не включают длины перекрёстков. На каждом перекрёстке все подходы
    используют одну длину и скорость проезда, заданные в JunctionConfig.
    """
    for name, probability in (("p1_left", p1_left), ("p3_to_I3", p3_to_I3)):
        validate_number(name, probability, allow_zero=True)
        if probability > 1:
            raise ValueError(f"{name} должна находиться в [0, 1]")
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
        routes=(
            RouteConfig(name=Route.S1_STRAIGHT, source=s1, segments=(s1_i1, i1_i2, i2_i3),
                        exit=east, probability=1 - p1_left),
            RouteConfig(name=Route.S1_LEFT, source=s1, segments=(s1_i1, i1_i2),
                        exit=north, probability=p1_left),
            RouteConfig(name=Route.S2_TO_I3, source=s2, segments=(s2_i1, i1_i2, i2_i3),
                        exit=east, probability=1),
            RouteConfig(name=Route.S3_TO_I3, source=s3, segments=(s3_i2, i2_i3),
                        exit=east, probability=p3_to_I3),
            RouteConfig(name=Route.S3_TO_I1, source=s3, segments=(s3_i2, i2_i1),
                        exit=west, probability=1 - p3_to_I3),
            RouteConfig(name=Route.S4_TO_EXIT, source=s4, segments=(s4_i3,),
                        exit=east, probability=1),
        ),
        horizon_s=horizon,
    )


CONFIG = configuration()


def run(seed=42, *, config=CONFIG, car_arrivals=None, release_blocked_until=None):
    """None включает четыре случайных источника; список RouteArrival заменяет их все."""
    return simulate_traffic(seed, config, exercise=8, car_arrivals=car_arrivals,
                            release_blocked_until=release_blocked_until)


def compare(seed=42, *, config=CONFIG):
    """Меняет только длительности I2: west/north 25/15 → 35/5 с."""
    junction = next(junction for junction in config.intersections if junction.name == "I2")
    changed = config.with_topology(junctions={
        junction: replace(junction, phases=(("west", 35), ("north", 5))),
    })
    return run(seed, config=config), run(seed, config=changed)


def demo():
    """По одному автомобилю каждого маршрута, каждый в собственной симуляции."""
    config = replace(CONFIG, horizon_s=1)
    return tuple(run(config=config, car_arrivals=[RouteArrival(time=0, route=route)]) for route in Route)


def spillback_demo(seed=42):
    return run(seed, release_blocked_until={"I3": 240})


if __name__ == "__main__":
    from ..common.reporting import display

    display(run(), show_log=True)
