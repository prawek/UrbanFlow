"""Задание 8: четыре источника, три местных светофора и шесть маршрутов."""

from dataclasses import replace
from random import Random

from ..common.data import Route, validate_number
from ..common.flows import source
from ..common.network_config import (
    JunctionConfig, LinkConfig, NetworkConfig, RouteArrival, RouteConfig, SourceConfig,
)
from ..common.road_network import TrafficNetwork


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
    return NetworkConfig(
        segments=(
            LinkConfig(name="S1_I1", approach_length=150, speed=15, capacity=6),
            LinkConfig(name="S2_I1", approach_length=80, speed=10, capacity=3),
            LinkConfig(name="S3_I2", approach_length=60, speed=10, capacity=3),
            LinkConfig(name="S4_I3", approach_length=70, speed=10, capacity=3),
            LinkConfig(name="I1_I2", approach_length=120, speed=12, capacity=5, upstream="I1"),
            LinkConfig(name="I2_I3", approach_length=150, speed=15, capacity=4, upstream="I2"),
            LinkConfig(name="I2_I1", approach_length=120, speed=12, capacity=3, upstream="I2"),
        ),
        intersections=(
            JunctionConfig(
                name="I1",
                approaches={"west": "S1_I1", "north": "S2_I1", "east": "I2_I1"},
                length=30, speed=15,
                phases=(("west", 20), ("north", 10), ("east", 10)),
                exits=("west_I1",),
            ),
            JunctionConfig(
                name="I2",
                approaches={"west": "I1_I2", "north": "S3_I2"},
                length=40, speed=10,
                phases=(("west", 25), ("north", 15)),
                exits=("north_I2",),
            ),
            JunctionConfig(
                name="I3",
                approaches={"west": "I2_I3", "north": "S4_I3"},
                length=30, speed=15,
                phases=(("west", 18), ("north", 12)),
                exits=("east_I3",),
            ),
        ),
        sources=(
            SourceConfig(name="S1", segment="S1_I1", rate=s1_rate, seed=0),
            SourceConfig(name="S2", segment="S2_I1", rate=s2_rate, seed=1),
            SourceConfig(name="S3", segment="S3_I2", rate=s3_rate, seed=2),
            SourceConfig(name="S4", segment="S4_I3", rate=s4_rate, seed=3),
        ),
        routes=(
            RouteConfig(name=Route.S1_STRAIGHT, source="S1", segments=("S1_I1", "I1_I2", "I2_I3"),
                        exit="east_I3", probability=1 - p1_left),
            RouteConfig(name=Route.S1_LEFT, source="S1", segments=("S1_I1", "I1_I2"),
                        exit="north_I2", probability=p1_left),
            RouteConfig(name=Route.S2_TO_I3, source="S2", segments=("S2_I1", "I1_I2", "I2_I3"),
                        exit="east_I3", probability=1),
            RouteConfig(name=Route.S3_TO_I3, source="S3", segments=("S3_I2", "I2_I3"),
                        exit="east_I3", probability=p3_to_I3),
            RouteConfig(name=Route.S3_TO_I1, source="S3", segments=("S3_I2", "I2_I1"),
                        exit="west_I1", probability=1 - p3_to_I3),
            RouteConfig(name=Route.S4_TO_EXIT, source="S4", segments=("S4_I3",),
                        exit="east_I3", probability=1),
        ),
        horizon=horizon,
    )


CONFIG = configuration()


def run(seed=42, *, config=CONFIG, car_arrivals=None, release_blocked_until=None):
    """None включает четыре случайных источника; список RouteArrival заменяет их все."""
    config.validate()
    routes = {route.name: route for route in config.routes}
    prepared = None
    if car_arrivals is not None:
        arrivals = list(car_arrivals)
        if any(not isinstance(arrival, RouteArrival) or arrival.route not in routes
               for arrival in arrivals):
            raise ValueError("Расписание должно содержать RouteArrival с известными маршрутами")
        prepared = {entry.name: [] for entry in config.sources}
        for arrival in sorted(arrivals, key=lambda entry: entry.time):
            if arrival.time < config.horizon:
                prepared[routes[arrival.route].source].append(arrival)
    network = TrafficNetwork(seed, config, release_blocked_until=release_blocked_until)
    sources = [network.env.process(source(
        network.env, entry.rate, config.horizon, Random(seed + entry.seed),
        None if prepared is None else prepared[entry.name],
        spawn=lambda arrival, name=entry.name: network.spawn_car(
            name, arrival.route if arrival is not None else None,
        ),
    )) for entry in config.sources]
    return network.run(sources)


def compare(seed=42, *, config=CONFIG):
    """Меняет только длительности I2: west/north 25/15 → 35/5 с."""
    changed = replace(config, intersections=tuple(
        replace(junction, phases=(("west", 35), ("north", 5))) if junction.name == "I2"
        else junction for junction in config.intersections
    ))
    return run(seed, config=config), run(seed, config=changed)


def demo():
    """По одному автомобилю каждого маршрута, каждый в собственной симуляции."""
    config = replace(CONFIG, horizon=1)
    return tuple(run(config=config, car_arrivals=[RouteArrival(time=0, route=route)]) for route in Route)


def spillback_demo(seed=42):
    return run(seed, release_blocked_until={"I3": 240})


if __name__ == "__main__":
    from ..common.reporting import display

    display(run(), show_log=True)
