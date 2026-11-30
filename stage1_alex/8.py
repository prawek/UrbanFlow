"""Задание 8. Сеть I1-I3, четыре входящих потока и сравнение фаз I2."""
from __future__ import annotations

import csv
import math
from dataclasses import replace
from pathlib import Path

from network_core import (
    DemandCar, IntersectionSpec, NetworkSimulation, RoadSegment, RouteStep,
    SignalPlan, poisson_demand, summarize,
)


T = 1800.0
RATES = {"S1": 360.0, "S2": 180.0, "S3": 240.0, "S4": 120.0}  # vehicles/hour
P1_LEFT = 0.25
P3_TO_I3 = 0.60
SEEDS = {"S1": 101, "S2": 202, "S3": 303, "S4": 404}
ROUTE_SEED = 505

SEGMENTS = {
    "S1_in": RoadSegment("S1_in", 120, 15, 12),
    "S2_in": RoadSegment("S2_in", 90, 12, 8),
    "S3_in": RoadSegment("S3_in", 90, 12, 8),
    "S4_in": RoadSegment("S4_in", 90, 12, 8),
    "I1_I2": RoadSegment("I1_I2", 180, 15, 10),
    "I2_I3": RoadSegment("I2_I3", 240, 15, 10),
    "I2_I1": RoadSegment("I2_I1", 180, 15, 8),
}

BASE_INTERSECTIONS = {
    "I1": IntersectionSpec("I1", {"W": 2.0, "N": 2.5, "E": 2.0},
                           SignalPlan((("W", 24), ("N", 18), ("E", 18)))),
    "I2": IntersectionSpec("I2", {"W": 2.0, "N": 2.5},
                           SignalPlan((("W", 30), ("N", 30)))),
    "I3": IntersectionSpec("I3", {"W": 2.0, "N": 2.5},
                           SignalPlan((("W", 30), ("N", 30)))),
}


def route_selector(source: str, rng, *, p1_left=P1_LEFT, p3_to_I3=P3_TO_I3) -> str:
    for name, probability in (("p1_left", p1_left), ("p3_to_I3", p3_to_I3)):
        if not math.isfinite(probability) or not 0 <= probability <= 1:
            raise ValueError(f"{name} должна быть от 0 до 1")
    if source == "S1":
        return "S1_left" if rng.random() < p1_left else "S1_straight"
    if source == "S3":
        return "S3_to_I3" if rng.random() < p3_to_I3 else "S3_to_I1"
    if source == "S2":
        return "S2_to_I3"
    if source == "S4":
        return "S4_to_exit"
    raise ValueError(f"Неизвестный источник: {source}")


ROUTES = {
    "S1_straight": ("S1_in", (RouteStep("I1", "W", "I1_I2"),
                                RouteStep("I2", "W", "I2_I3"),
                                RouteStep("I3", "W", None))),
    "S1_left": ("S1_in", (RouteStep("I1", "W", "I1_I2"),
                           RouteStep("I2", "W", None))),
    "S2_to_I3": ("S2_in", (RouteStep("I1", "N", "I1_I2"),
                            RouteStep("I2", "W", "I2_I3"),
                            RouteStep("I3", "W", None))),
    "S3_to_I3": ("S3_in", (RouteStep("I2", "N", "I2_I3"),
                            RouteStep("I3", "W", None))),
    "S3_to_I1": ("S3_in", (RouteStep("I2", "N", "I2_I1"),
                            RouteStep("I1", "E", None))),
    "S4_to_exit": ("S4_in", (RouteStep("I3", "N", None),)),
}


def route_builder(source: str, route: str):
    try:
        start, steps = ROUTES[route]
    except KeyError as error:
        raise ValueError(f"Неизвестный маршрут: {route}") from error
    expected_source = route.split("_")[0]
    if expected_source != source:
        raise ValueError(f"Маршрут {route} не относится к источнику {source}")
    return route, start, steps


def build_demand(*, rates=None, horizon=T, seeds=None, route_seed=ROUTE_SEED,
                 p1_left=P1_LEFT, p3_to_I3=P3_TO_I3):
    rates = RATES if rates is None else rates
    seeds = SEEDS if seeds is None else seeds
    selector = lambda source, rng: route_selector(
        source, rng, p1_left=p1_left, p3_to_I3=p3_to_I3,
    )
    return poisson_demand(rates, horizon, seeds, route_seed, selector, route_builder)


def run_experiment(demand: list[DemandCar], intersections=None, label="baseline"):
    simulation = NetworkSimulation(SEGMENTS, intersections or BASE_INTERSECTIONS,
                                   demand, label=label)
    records = simulation.run()
    assert len(records) == len(demand)
    assert all(record.exited_at is not None for record in records)
    assert all(value <= simulation.segments[name].capacity
               for name, value in simulation.inventory()["segment_occupancy"].items())
    return simulation, records, summarize(records)


def demand_signature(demand):
    return tuple((car.appeared_at, car.source, car.route_name, car.start_segment, car.steps)
                 for car in demand)


def run_paired_experiments(demand=None):
    paired_demand = build_demand() if demand is None else tuple(demand)
    exp1 = dict(BASE_INTERSECTIONS)
    exp2 = dict(BASE_INTERSECTIONS)
    exp2["I2"] = replace(BASE_INTERSECTIONS["I2"], signal=SignalPlan((("W", 40), ("N", 20))))
    assert exp1["I1"] == exp2["I1"] and exp1["I3"] == exp2["I3"]
    sim_a, records_a, summary_a = run_experiment(paired_demand, exp1, "I2_30_30")
    sim_b, records_b, summary_b = run_experiment(paired_demand, exp2, "I2_40_20")
    realized_a = tuple((r.appeared_at, r.source, r.route, tuple(r.segment_history)) for r in records_a)
    realized_b = tuple((r.appeared_at, r.source, r.route, tuple(r.segment_history)) for r in records_b)
    assert realized_a == realized_b
    return paired_demand, (sim_a, records_a, summary_a), (sim_b, records_b, summary_b)


def main():
    demand, exp_a, exp_b = run_paired_experiments()
    _, records_a, summary_a = exp_a
    _, records_b, summary_b = exp_b
    output = Path(__file__).with_name("task8_results.csv")
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["source", "cars", "mean_system_time_exp1_s", "mean_system_time_exp2_s",
                         "difference_exp2_minus_exp1_s"])
        for source in (*RATES.keys(), "ALL"):
            a = summary_a.get(source, {"count": 0, "mean_system_time": 0})
            b = summary_b.get(source, {"count": 0, "mean_system_time": 0})
            writer.writerow([source, int(a["count"]), f"{a['mean_system_time']:.3f}",
                             f"{b['mean_system_time']:.3f}",
                             f"{b['mean_system_time'] - a['mean_system_time']:.3f}"])
    route_counts = {name: sum(car.route_name == name for car in demand)
                    for name in sorted(ROUTES)}
    print(f"Exercise 8; T={T:g}s; rates={RATES}; p1_left={P1_LEFT}; p3_to_I3={P3_TO_I3}")
    print("Segments (length m, speed m/s, capacity):",
          {name: (road.length, road.speed, road.capacity) for name, road in SEGMENTS.items()})
    print("Routes:", route_counts)
    print("I2 30/30:", summary_a)
    print("I2 40/20:", summary_b)
    print(f"Created/exited: {len(demand)}/{len(records_a)} and {len(demand)}/{len(records_b)}")
    print("Results:", output)


if __name__ == "__main__":
    main()

