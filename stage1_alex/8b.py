"""Задание 8b. Прямоугольная сеть из четырёх перекрёстков: независимые сигналы / зелёная волна."""
from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path

from network_core import (
    DemandCar, IntersectionSpec, NetworkSimulation, RoadSegment, RouteStep,
    SignalPlan, poisson_demand, summarize,
)

# Схема: I1 (верхний левый), I2 (верхний правый),
# I3 (нижний левый), I4 (нижний правый). Потоки S1/S2 входят слева,
# S3 входит сверху в I1. Маршруты фиксируются при создании автомобиля.
T = 1800.0
RATES = {"S1": 300.0, "S2": 240.0, "S3": 180.0}  # авт./ч
SEEDS = {"S1": 71, "S2": 72, "S3": 73}
ROUTE_SEED = 74
GREEN = 30.0
RED = 30.0
CROSSING_TIME = 2.0

SEGMENTS = {
    "S1_in": RoadSegment("S1_in", 100, 15, 10),
    "S2_in": RoadSegment("S2_in", 100, 15, 10),
    "S3_in": RoadSegment("S3_in", 80, 12, 8),
    "I1_I2": RoadSegment("I1_I2", 180, 15, 8),
    "I1_I3": RoadSegment("I1_I3", 160, 12, 8),
    "I3_I4": RoadSegment("I3_I4", 180, 15, 8),
}


def make_intersections(offsets: dict[str, float]):
    return {
        "I1": IntersectionSpec("I1", {"H": CROSSING_TIME, "V": CROSSING_TIME},
                                SignalPlan((("H", GREEN), ("V", RED)), offsets["I1"])),
        "I2": IntersectionSpec("I2", {"H": CROSSING_TIME, "V": CROSSING_TIME},
                                SignalPlan((("H", GREEN), ("V", RED)), offsets["I2"])),
        "I3": IntersectionSpec("I3", {"H": CROSSING_TIME, "V": CROSSING_TIME},
                                SignalPlan((("H", GREEN), ("V", RED)), offsets["I3"])),
        "I4": IntersectionSpec("I4", {"H": CROSSING_TIME, "V": CROSSING_TIME},
                                SignalPlan((("H", GREEN), ("V", RED)), offsets["I4"])),
    }


def route_selector(source: str, rng) -> str:
    return {"S1": "S1_east", "S2": "S2_east", "S3": "S3_south_east"}[source]


def route_builder(source: str, route: str):
    routes = {
        "S1_east": ("S1_in", (RouteStep("I1", "H", "I1_I2"), RouteStep("I2", "H", None))),
        "S2_east": ("S2_in", (RouteStep("I3", "H", "I3_I4"), RouteStep("I4", "H", None))),
        "S3_south_east": ("S3_in", (RouteStep("I1", "V", "I1_I3"),
                                      RouteStep("I3", "V", "I3_I4"),
                                      RouteStep("I4", "H", None))),
    }
    start, steps = routes[route]
    return route, start, steps


def build_demand():
    return poisson_demand(RATES, T, SEEDS, ROUTE_SEED, route_selector, route_builder)


def run_experiment(demand: list[DemandCar], offsets: dict[str, float], label: str):
    sim = NetworkSimulation(SEGMENTS, make_intersections(offsets), demand, label=label)
    records = sim.run()
    return records, summarize(records)


def main():
    demand = build_demand()
    # Эксперимент 1: каждый контроллер имеет собственное фиксированное смещение.
    independent_offsets = {"I1": 0.0, "I2": 11.0, "I3": 23.0, "I4": 37.0}

    # Эксперимент 2: зелёная волна для выбранного маршрута S1: I1 -> I2.
    # H-фаза на I2 начинается в момент прибытия к нему автомобиля,
    # стартовавшего в начале H-фазы I1. S3/I1->I3->I4 также получает
    # рассчитанные смещения для вертикального проезда I3 и горизонтального I4.
    cycle = GREEN + RED
    # Между стоп-линиями учитываем проезд предыдущего перекрёстка и сегмента.
    t_i1_i2 = CROSSING_TIME + SEGMENTS["I1_I2"].travel_time
    t_i1_i3 = CROSSING_TIME + SEGMENTS["I1_I3"].travel_time
    t_i3_i4 = CROSSING_TIME + SEGMENTS["I3_I4"].travel_time
    wave_offsets = {
        "I1": 0.0,
        "I2": (-t_i1_i2) % cycle,
        "I3": (-t_i1_i3) % cycle,
        "I4": (-(GREEN + t_i1_i3 + t_i3_i4)) % cycle,
    }

    records_a, summary_a = run_experiment(demand, independent_offsets, "independent")
    records_b, summary_b = run_experiment(demand, wave_offsets, "green_wave")
    output = Path(__file__).with_name("task8b_results.csv")
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["source", "cars", "mean_system_time_independent_s", "mean_system_time_wave_s", "difference_wave_minus_independent_s"])
        for source in ("S1", "S2", "S3", "ALL"):
            a = summary_a.get(source, {"count": 0, "mean_system_time": 0})
            b = summary_b.get(source, {"count": 0, "mean_system_time": 0})
            writer.writerow([source, int(a["count"]), f"{a['mean_system_time']:.3f}", f"{b['mean_system_time']:.3f}", f"{b['mean_system_time']-a['mean_system_time']:.3f}"])
    print("Задание 8b: результаты сохранены в", output)
    print("Параметры: T=", T, "S1-S3=", RATES, "green/red=", GREEN, RED)
    print("Сегменты (длина, скорость, вместимость):", {k: (v.length, v.speed, v.capacity) for k, v in SEGMENTS.items()})
    print("Смещения независимых контроллеров:", independent_offsets)
    print("Смещения зелёной волны:", wave_offsets)
    print("Эксперимент 1:", summary_a)
    print("Эксперимент 2:", summary_b)
    assert len(records_a) == len(records_b) == len(demand)
    assert all(r.exited_at is not None for r in records_a + records_b)


if __name__ == "__main__":
    main()
