"""Задание 8. Сеть I1-I3, четыре входящих потока и сравнение фаз I2."""
from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path

from network_core import (
    DemandCar, IntersectionSpec, NetworkSimulation, RoadSegment, RouteStep,
    SignalPlan, poisson_demand, summarize,
)


T = 1800.0                         
RATES = {"S1": 360.0, "S2": 180.0, "S3": 240.0, "S4": 120.0}  # авт./ч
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


def route_selector(source: str, rng) -> str:
    if source == "S1":
        return "S1_left" if rng.random() < P1_LEFT else "S1_straight"
    if source == "S3":
        return "S3_to_I3" if rng.random() < P3_TO_I3 else "S3_to_I1"
    return {"S2": "S2_to_I3", "S4": "S4_to_exit"}[source]


def route_builder(source: str, route: str):
    routes = {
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
    start, steps = routes[route]
    return route, start, steps


def build_demand():
    return poisson_demand(RATES, T, SEEDS, ROUTE_SEED, route_selector, route_builder)


def run_experiment(demand: list[DemandCar], intersections=None, label="baseline"):
    sim = NetworkSimulation(SEGMENTS, intersections or BASE_INTERSECTIONS, demand, label=label)
    records = sim.run()
    return records, summarize(records)


def main():
    demand = build_demand()  # один и тот же список спроса для парных экспериментов
    exp1 = dict(BASE_INTERSECTIONS)
    exp2 = dict(BASE_INTERSECTIONS)
    # Меняется только длительность фаз I2; суммарный цикл остаётся 60 с.
    exp1["I2"] = replace(BASE_INTERSECTIONS["I2"], signal=SignalPlan((("W", 30), ("N", 30))))
    exp2["I2"] = replace(BASE_INTERSECTIONS["I2"], signal=SignalPlan((("W", 40), ("N", 20))))
    records_a, summary_a = run_experiment(demand, exp1, "I2_30_30")
    records_b, summary_b = run_experiment(demand, exp2, "I2_40_20")

    output = Path(__file__).with_name("task8_results.csv")
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["source", "cars", "mean_system_time_exp1_s", "mean_system_time_exp2_s", "difference_exp2_minus_exp1_s"])
        for source in ("S1", "S2", "S3", "S4", "ALL"):
            a, b = summary_a.get(source, {"count": 0, "mean_system_time": 0}), summary_b.get(source, {"count": 0, "mean_system_time": 0})
            writer.writerow([source, int(a["count"]), f"{a['mean_system_time']:.3f}", f"{b['mean_system_time']:.3f}", f"{b['mean_system_time']-a['mean_system_time']:.3f}"])
    print("Задание 8: результаты сохранены в", output)
    print("Конфигурация: T=", T, "S1-S4=", RATES, "p1_left=", P1_LEFT, "p3_to_I3=", P3_TO_I3)
    print("Сегменты (длина, скорость, вместимость):", {k: (v.length, v.speed, v.capacity) for k, v in SEGMENTS.items()})
    print("Эксперимент 1:", summary_a)
    print("Эксперимент 2:", summary_b)
    print("Число выбранных маршрутов:", {name: sum(car.route_name == name for car in demand) for name in sorted({car.route_name for car in demand})})
    print("Создано автомобилей:", len(demand), "; завершено:", len(records_a), len(records_b))
    assert len(records_a) == len(records_b) == len(demand)
    assert all(r.exited_at is not None for r in records_a + records_b)


if __name__ == "__main__":
    main()
