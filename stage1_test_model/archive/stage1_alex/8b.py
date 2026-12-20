"""Задание 8b. Прямоугольная сеть из четырёх перекрёстков: независимые сигналы / зелёная волна."""
from __future__ import annotations

import csv
from pathlib import Path

from network_core import (
    DemandCar, IntersectionSpec, NetworkSimulation, RoadSegment, RouteStep,
    SignalPlan, poisson_demand, summarize,
)


T = 1800.0
RATES = {"S1": 300.0, "S2": 240.0, "S3": 180.0}  
SEEDS = {"S1": 71, "S2": 72, "S3": 73}
ROUTE_SEED = 74
GREEN = 30.0
RED = 30.0
CYCLE = GREEN + RED
CROSSING_TIME = 2.0
FIRST_TOP_GREEN = 12.0

SEGMENTS = {
    "S1_in": RoadSegment("S1_in", 100, 15, 10),
    "S2_in": RoadSegment("S2_in", 100, 15, 10),
    "S3_in": RoadSegment("S3_in", 80, 12, 8),
    "I1_I2": RoadSegment("I1_I2", 180, 15, 8),
    "I1_I3": RoadSegment("I1_I3", 160, 12, 8),
    "I3_I4": RoadSegment("I3_I4", 180, 15, 8),
}


def route_selector(source: str, rng) -> str:
    try:
        return {"S1": "S1_east", "S2": "S2_east", "S3": "S3_south_east"}[source]
    except KeyError as error:
        raise ValueError(f"Неизвестный источник: {source}") from error


ROUTES = {
    "S1_east": ("S1_in", (RouteStep("I1", "H", "I1_I2"),
                            RouteStep("I2", "H", None))),
    "S2_east": ("S2_in", (RouteStep("I3", "H", "I3_I4"),
                            RouteStep("I4", "H", None))),
    "S3_south_east": ("S3_in", (RouteStep("I1", "V", "I1_I3"),
                                  RouteStep("I3", "V", "I3_I4"),
                                  RouteStep("I4", "H", None))),
}


def route_builder(source: str, route: str):
    try:
        start, steps = ROUTES[route]
    except KeyError as error:
        raise ValueError(f"Неизвестный маршрут: {route}") from error
    if route.split("_")[0] != source:
        raise ValueError(f"Маршрут {route} не относится к источнику {source}")
    return route, start, steps


def make_intersections(offsets: dict[str, float]):
    if set(offsets) != {"I1", "I2", "I3", "I4"}:
        raise ValueError("Нужны смещения для I1, I2, I3 и I4")
    return {
        name: IntersectionSpec(
            name, {"H": CROSSING_TIME, "V": CROSSING_TIME},
            SignalPlan((("H", GREEN), ("V", RED)), offsets[name]),
        )
        for name in ("I1", "I2", "I3", "I4")
    }


def green_wave_offsets(first_top_green=FIRST_TOP_GREEN):
    """Align H route I1->I2 and V/H route I1->I3->I4 at their stop lines."""
    i1_to_i2 = CROSSING_TIME + SEGMENTS["I1_I2"].travel_time
    i1_to_i3 = CROSSING_TIME + SEGMENTS["I1_I3"].travel_time
    i3_to_i4 = CROSSING_TIME + SEGMENTS["I3_I4"].travel_time
    i1_vertical_start = first_top_green + GREEN
    i3_vertical_start = i1_vertical_start + i1_to_i3
    i3_horizontal_start = i3_vertical_start - GREEN
    i4_horizontal_start = i3_vertical_start + i3_to_i4
    return {
        "I1": (-first_top_green) % CYCLE,
        "I2": (-(first_top_green + i1_to_i2)) % CYCLE,
        # I3's phase order is H then V; place V after its H interval.
        "I3": (-i3_horizontal_start) % CYCLE,
        "I4": (-i4_horizontal_start) % CYCLE,
    }


def build_demand():
    return poisson_demand(RATES, T, SEEDS, ROUTE_SEED, route_selector, route_builder)


def run_experiment(demand: list[DemandCar], offsets: dict[str, float], label: str):
    simulation = NetworkSimulation(SEGMENTS, make_intersections(offsets), demand, label=label)
    records = simulation.run()
    assert len(records) == len(demand)
    assert all(record.exited_at is not None for record in records)
    return simulation, records, summarize(records)


def demand_signature(demand):
    return tuple((car.appeared_at, car.source, car.route_name, car.start_segment, car.steps)
                 for car in demand)


def run_paired_experiments(demand=None):
    paired_demand = build_demand() if demand is None else tuple(demand)
    independent_offsets = {"I1": 0.0, "I2": 11.0, "I3": 23.0, "I4": 37.0}
    offsets = green_wave_offsets()
    sim_a, records_a, summary_a = run_experiment(
        paired_demand, independent_offsets, "independent",
    )
    sim_b, records_b, summary_b = run_experiment(paired_demand, offsets, "green_wave")
    realized_a = tuple((r.appeared_at, r.source, r.route, tuple(r.segment_history)) for r in records_a)
    realized_b = tuple((r.appeared_at, r.source, r.route, tuple(r.segment_history)) for r in records_b)
    assert realized_a == realized_b
    return paired_demand, (sim_a, records_a, summary_a), (sim_b, records_b, summary_b), offsets


def main():
    demand, exp_a, exp_b, wave = run_paired_experiments()
    _, records_a, summary_a = exp_a
    _, records_b, summary_b = exp_b
    output = Path(__file__).with_name("task8b_results.csv")
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["source", "cars", "mean_system_time_independent_s", "mean_system_time_wave_s",
                         "difference_wave_minus_independent_s"])
        for source in (*RATES.keys(), "ALL"):
            a = summary_a.get(source, {"count": 0, "mean_system_time": 0})
            b = summary_b.get(source, {"count": 0, "mean_system_time": 0})
            writer.writerow([source, int(a["count"]), f"{a['mean_system_time']:.3f}",
                             f"{b['mean_system_time']:.3f}",
                             f"{b['mean_system_time'] - a['mean_system_time']:.3f}"])
    route_counts = {route: sum(car.route_name == route for car in demand) for route in ROUTES}
    print(f"Exercise 8b; T={T:g}s; rates={RATES}; green/red={GREEN}/{RED}s")
    print("Segments (length m, speed m/s, capacity):",
          {name: (road.length, road.speed, road.capacity) for name, road in SEGMENTS.items()})
    print("Independent offsets:", {"I1": 0.0, "I2": 11.0, "I3": 23.0, "I4": 37.0})
    print("Green-wave offsets:", wave, "; coordinated routes: S1_east, S3_south_east")
    print("Routes:", route_counts)
    print("Independent:", summary_a)
    print("Green wave:", summary_b)
    print(f"Created/exited: {len(demand)}/{len(records_a)} and {len(demand)}/{len(records_b)}")
    print("Results:", output)


if __name__ == "__main__":
    main()
