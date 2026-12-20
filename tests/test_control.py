"""Соответствие сигналов, резервов и обслуживания очередей."""

import unittest
from collections import defaultdict
from dataclasses import replace

from urbanflow import (
    BinaryActuated, Demand, ExitConfig, Fixed, JunctionConfig, LinkConfig, MovementConfig,
    NetworkConfig, Phase, QueueAware, SignalPlan, Simulation, SourceArrival, SourceConfig,
)
from urbanflow.corridor import movement_plans
from urbanflow.shakhty import load_shakhty


def two_junctions(*, capacity=4, green_s=8):
    a = JunctionConfig(name="A", length=30, speed=10, phases=(("west", 6), ("east", 6)))
    b = JunctionConfig(name="B", length=20, speed=10, phases=(("west", 8),))
    west = SourceConfig(name="west", seed=1, rate=0)
    east = SourceConfig(name="east", seed=2, rate=0)
    inbound = LinkConfig(name="in", approach_length=0, speed=10, capacity=5,
                         upstream=west, downstream=a, downstream_side="west")
    reverse = LinkConfig(name="reverse", approach_length=0, speed=10, capacity=5,
                         upstream=east, downstream=a, downstream_side="east")
    link = LinkConfig(name="AB", approach_length=40, speed=10, capacity=capacity,
                      upstream=a, downstream=b, downstream_side="west")
    out_a = ExitConfig(name="out_a", junction=a)
    out_b = ExitConfig(name="out_b", junction=b)
    first = MovementConfig(incoming=inbound, target=link, probability=1, saturation_vph=1800)
    opposite = MovementConfig(incoming=reverse, target=out_a, probability=1)
    last = MovementConfig(incoming=link, target=out_b, probability=1)
    network = NetworkConfig(
        segments=(inbound, reverse, link), intersections=(a, b), sources=(west, east),
        exits=(out_a, out_b), movements=(first, opposite, last), horizon_s=12,
    )
    pair = (first, opposite)
    plans = {
        a: SignalPlan(phases=(Phase(name="main", movements=pair, green_s=green_s),),
                      compatible=frozenset([frozenset(pair)]), yellow_s=2, clearance_s=1),
        b: SignalPlan(phases=(Phase(name="main", movements=(last,), green_s=8),),
                      yellow_s=0, clearance_s=0),
    }
    demand = Demand(seed=42, arrivals=tuple(SourceArrival(time=0, source=source)
                                            for source in ("west", "west", "east")))
    return Simulation(network=network, demand=demand, plans=plans, controller=Fixed())


class ControlTests(unittest.TestCase):
    def test_saturation_is_independent_of_crossing_time(self):
        result = two_junctions().run()
        starts = {v.participant_id: v.crossing_started_at for v in result.visits
                  if v.intersection == "A"}
        self.assertEqual(starts, {"west-1": 0, "east-1": 0, "west-2": 2})
        self.assertTrue(any(r.segment == "AB" and r.reserved_count == 2 for r in result.monitoring))
        self.assertEqual(result.observation()["intersection_passages"]["A"], 3)
        # На A вторая машина ждёт 2 с, на B обе машины ждут по 1 с.
        self.assertEqual(result.observation()["mean_queued_vehicles"], (2 + 1 + 1) / 12)
        self.assertEqual(result.observation()["max_queued_vehicles"], 1)
        self.assertEqual(result.observation()["mean_travel_time_s"], (3 + 10) / 2)
        self.assertEqual(result.observation()["stops"], 3)
        self.assertEqual(result.observation()["p95_delay_s"], 1)
        self.assertEqual(result.observation()["unfinished"], 1)
        self.assertEqual([(r.time, r.incoming, r.target, r.queue_length)
                          for r in result.movement_queues() if r.intersection == "A"],
                         [(0, "in", "AB", 1), (2, "in", "AB", 0)])

    def test_no_start_during_yellow_clearance_or_short_green(self):
        result = two_junctions(green_s=4).run()
        starts = [v.crossing_started_at for v in result.visits if v.segment == "in"]
        self.assertEqual(starts, [0, 7])
        signals = [(e.time, e.action) for e in result.events if e.actor == "traffic_light:A"]
        self.assertEqual(signals[:4], [(0, "main"), (4, "yellow/main"), (6, "clearance/main"), (7, "main")])

    def test_full_link_requires_new_green_and_never_loses_space(self):
        for controller in (Fixed(), BinaryActuated(), QueueAware()):
            simulation = replace(two_junctions(capacity=1), controller=controller)
            result = simulation.run()
            first, second = [v for v in result.visits if v.segment == "AB"]
            self.assertGreaterEqual(second.reserved_at, first.exited_at)
            if isinstance(controller, Fixed):
                self.assertEqual(second.reserved_at, 11)
            for row in result.monitoring:
                self.assertEqual(row.capacity, row.occupied_count + row.reserved_count + row.free_count)
                self.assertGreaterEqual(min(row.occupied_count, row.reserved_count, row.free_count), 0)
            self.assertEqual(result.final_segments["AB"]["pending_requests"], 0)
            self.assertEqual(result.final_segments["AB"]["free_count"], 1)

    def test_conflicts_and_missing_permissions_rejected(self):
        sim = two_junctions()
        a, b = sim.network.intersections
        invalid = replace(sim.plans[a], compatible=frozenset())
        with self.assertRaisesRegex(ValueError, "конфликт"):
            replace(sim, plans={a: invalid, b: sim.plans[b]}).run()
        with self.assertRaises(ValueError):
            replace(sim, plans={a: sim.plans[a]}).run()
        with self.assertRaises(ValueError):
            two_junctions(green_s=2).run()

    def test_three_argument_interface(self):
        sim = two_junctions()
        result = Simulation(network=sim.network, demand=sim.demand, controller=Fixed()).run()
        self.assertEqual(result.states[-1].arrived, 3)
        self.assertEqual(next(v.crossing_started_at for v in result.visits if v.segment == "reverse"), 6)

    def test_controllers_replay_identical_arrivals_and_turns(self):
        network = load_shakhty().network(horizon_s=240)
        demand = Demand.sample(network, seed=3)
        plans = movement_plans(network)
        for node, plan in plans.items():
            total = sum(p.green_s + plan.yellow_s + plan.clearance_s for p in plan.phases)
            self.assertAlmostEqual(total, sum(t for _, t in node.phases))
        paths, timings = [], []
        for policy in (Fixed(), BinaryActuated(), QueueAware()):
            result = Simulation(network=network, demand=demand, controller=policy, plans=plans).run()
            by_car = defaultdict(list)
            for v in result.visits:
                by_car[v.participant_id].append((v.segment, v.target))
            paths.append([(car.id, car.appeared_at, by_car[car.id]) for car in result.participants])
            timings.append(tuple(e.time for e in result.events if e.kind == "signal"))
            self.assertEqual(len(result.participants), len(demand.arrivals))
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(paths[1], paths[2])
        self.assertEqual(len(set(timings)), 3)
