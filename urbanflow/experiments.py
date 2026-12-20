"""Парные нагрузочные прогоны двух связанных перекрёстков."""

import argparse
import csv
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

from .corridor import Corridor, Junction, Turn, build_network
from .engine.control import BinaryActuated, Fixed, Phase, QueueAware, SignalPlan
from .engine.network_config import CrossingConfig
from .simulation import Demand, Simulation


@dataclass(frozen=True)
class Load:
    """Часовые интенсивности на одном внешнем подходе и одном переходе."""
    main: int
    side: int
    pedestrians: int
    # Ограничение числа доступных мест в каждом направлении перегона.
    capacity: int | None = None
    peak_factor: float = 1


LOADS = {
    "low": Load(main=120, side=60, pedestrians=40),
    "main-heavy": Load(main=720, side=80, pedestrians=90),
    "balanced": Load(main=360, side=360, pedestrians=180),
    "saturated": Load(main=1100, side=950, pedestrians=360),
    "burst": Load(main=300, side=160, pedestrians=120, peak_factor=4),
    "downstream-block": Load(main=720, side=80, pedestrians=90, capacity=2),
}
CONTROLLERS = (Fixed(), BinaryActuated(), QueueAware())


def scenario(name, *, seed=42, horizon_s=900):
    """Два Т-образных узла. Боковые потоки поровну расходятся вдоль коридора."""
    load = LOADS[name]
    nodes = tuple(Junction(name=label, crossing_m=15, arms=("prev", "next", "side"))
                  for label in ("A", "B"))
    turns = tuple(
        Turn(junction=j.name, from_arm=start, to_arm=end, count=count)
        for j in nodes
        for start, end, count in (
            ("prev", "next", load.main), ("next", "prev", load.main),
            ("side", "prev", load.side // 2), ("side", "next", load.side // 2),
        )
    )
    corridor = Corridor(junctions=nodes, lengths_m=(120,), turns=turns, period_s=3600)
    network = build_network(
        corridor, plans={j.name: (("prev", 13), ("next", 13), ("side", 14)) for j in nodes},
        horizon_s=horizon_s,
    )
    if load.capacity is not None:
        network = network.with_topology(links={
            link: replace(link, capacity=load.capacity) for link in network.segments
            if link.upstream in network.intersections
        })

    crossings = tuple(
        CrossingConfig(name=f"walk/{node.name}", junction=node, width_m=10.5, speed_mps=1.5,
                       startup_s=2, rate=load.pedestrians, seed=100 + index)
        for index, node in enumerate(network.intersections)
    )
    network = replace(network, crossings=crossings)
    plans = {}
    for crossing in crossings:
        node = crossing.junction
        moves = [m for m in network.movements if m.incoming.downstream is node]
        main = tuple(m for m in moves if m.incoming.downstream_side != "side")
        side = tuple(m for m in moves if m.incoming.downstream_side == "side")
        plans[node] = SignalPlan(
            phases=(
                Phase(name="main", movements=main, green_s=26),
                Phase(name="side", movements=side, green_s=14),
                Phase(name="walk", movements=(), green_s=10, crossings=(crossing,)),
            ),
            compatible=frozenset([frozenset(main)]), yellow_s=2, clearance_s=1,
            max_vehicle_wait_s=50, max_pedestrian_wait_s=60,
        )
    profile = None
    if load.peak_factor != 1:
        profile = ((horizon_s / 3, 1), (2 * horizon_s / 3, load.peak_factor), (horizon_s, 1))
    demand = Demand.sample(network, seed=seed, vehicle_profile=profile)
    return Simulation(network=network, demand=demand, controller=Fixed(), plans=plans)


def _trips(result):
    routes = defaultdict(list)
    for visit in result.visits:
        routes[visit.participant_id].append(visit.segment)
    return (
        [(c.id, c.appeared_at, routes[c.id], c.exit) for c in result.participants],
        [(p.id, p.crossing, p.appeared_at) for p in result.pedestrians],
    )


def compare(name, *, seed=42, horizon_s=900):
    """Одно расписание для трёх контроллеров. Несовпадение поездок прерывает сравнение."""
    base = scenario(name, seed=seed, horizon_s=horizon_s)
    baseline = None
    rows = []
    for policy in CONTROLLERS:
        result = replace(base, controller=policy).run()
        trips = _trips(result)
        if baseline is None:
            baseline = trips
        elif trips != baseline:
            raise RuntimeError(f"{name} — изменились появления или пути участников")
        window = result.observation()
        pedestrians = result.pedestrian_metrics()
        if (len(trips[0]) != len(base.demand.arrivals) or result.states[-1].arrived != len(trips[0])
                or pedestrians["arrived"] != len(base.demand.pedestrians)):
            raise RuntimeError(f"{name} — после остановки источников остались незавершённые поездки")
        limits = {c.name: base.plans[c.junction].max_pedestrian_wait_s for c in base.network.crossings}
        if any(p.wait_s > limits[p.crossing] + 1e-9 for p in result.pedestrians):
            raise RuntimeError(f"{name} — превышено время ожидания пешехода")
        rows.append({
            "scenario": name, "controller": type(policy).__name__, "seed": seed,
            "horizon_s": horizon_s, "cars": window["created"], "arrived": window["arrived"],
            "unfinished": window["unfinished"], "mean_delay_s": window["mean_delay_s"],
            "p95_delay_s": window["p95_delay_s"], "mean_queued": window["mean_queued_vehicles"],
            "waits_over_limit": window["stop_line_waits_over_limit"],
            "pedestrians": pedestrians["created"], "ped_mean_s": pedestrians["mean_wait_s"],
            "ped_p95_s": pedestrians["p95_wait_s"], "ped_max_s": pedestrians["max_wait_s"],
            "ped_over_30_share": pedestrians["long_wait_share"],
            "capacity_wait_s": sum(v.capacity_wait for v in result.visits),
            "finished_at_s": result.finished_at,
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*LOADS, "all"), default="all")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--horizon", type=float, default=900, help="интервал генерации, с")
    parser.add_argument("--repeats", type=int, default=1, help="число последовательных seed")
    parser.add_argument("--output", type=Path, default=Path("results/load_tests.csv"))
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Нужен хотя бы один повтор")
    names = LOADS if args.scenario == "all" else (args.scenario,)
    rows = []
    for name in names:
        for seed in range(args.seed, args.seed + args.repeats):
            rows.extend(compare(name, seed=seed, horizon_s=args.horizon))
        print(f"{name} — проверено парных серий {args.repeats}")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with args.output.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(args.output)


if __name__ == "__main__":
    main()
