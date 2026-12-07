"""Проверка кнопки, границ фаз и ограничений на ожидание."""

import csv
import json
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory

from urbanflow import BinaryActuated, Demand, Fixed, QueueAware, SourceArrival
from urbanflow.engine.reporting import export
from urbanflow.experiments import CONTROLLERS, LOADS, compare, scenario


def requests(*times):
    return Demand(seed=1, arrivals=(), pedestrians=tuple(
        SourceArrival(time=t, source="walk/A") for t in times
    ))


class CrossingTests(unittest.TestCase):
    def test_group_late_call_and_drain(self):
        # Зелёный [46, 56). Для перехода нужны 2 + 10,5 / 1,5 = 9 с.
        sim = scenario("low", horizon_s=48)
        result = replace(sim, demand=requests(1, 4, 47, 47.1, 48)).run()
        self.assertEqual([p.started_at for p in result.pedestrians], [46, 46, 47, 105])
        self.assertEqual([p.arrived_at for p in result.pedestrians], [55, 55, 56, 114])
        self.assertEqual(result.finished_at, 114)
        self.assertEqual(result.observation()["created"], 0)
        window = result.observation()["pedestrian"]
        self.assertEqual((window["waiting"], window["crossing"], window["arrived"]), (1, 3, 0))
        final = result.summary()["pedestrian"]
        self.assertEqual(final["arrived"], 4)
        self.assertAlmostEqual(final["max_wait_s"], 57.9)
        self.assertEqual(final["p95_wait_s"], final["max_wait_s"])
        self.assertEqual(final["long_wait_share"], 0.75)
        with TemporaryDirectory() as output:
            path = export(result, output)
            with (path / "pedestrians.csv").open(encoding="utf-8-sig") as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 4)
            self.assertEqual(json.loads((path / "summary.json").read_text("utf8"))["pedestrian"], final)

    def test_empty_button_only_skipped_by_actuated_controllers(self):
        sim = scenario("low", horizon_s=120)
        for controller in CONTROLLERS:
            result = replace(sim, controller=controller, demand=requests()).run()
            self.assertEqual(any(e.action == "walk" for e in result.events),
                             isinstance(controller, Fixed))
            self.assertIsNone(result.pedestrian_metrics()["max_wait_s"])

    def test_request_after_skipped_phase_is_not_lost(self):
        for controller in (BinaryActuated(), QueueAware()):
            sim = scenario("low", horizon_s=32)
            # У пустого узла первая возможность вызова наступает в 30 с.
            result = replace(sim, controller=controller, demand=requests(30.1, 31.9)).run()
            first, second = result.pedestrians
            self.assertEqual(first.started_at, 60)
            self.assertEqual(first.started_at, second.started_at)
            self.assertEqual([e.action for e in result.events if e.actor == first.id],
                             ["requested:walk/A", "started:walk/A", "finished:walk/A"])

    def test_invalid_plans_and_unknown_sources(self):
        sim = scenario("low")
        a, b = sim.network.intersections
        plan = sim.plans[a]
        main, side, walk = plan.phases
        for invalid in (
            replace(plan, phases=(main, side)),
            replace(plan, phases=(main, side, replace(walk, green_s=8))),
            replace(plan, phases=(main, side, replace(walk, movements=main.movements))),
            replace(plan, phases=(main, side, replace(walk, crossings=sim.network.crossings))),
            replace(plan, max_pedestrian_wait_s=57),
            replace(plan, max_vehicle_wait_s=40),
        ):
            with self.assertRaises(ValueError):
                replace(sim, plans={a: invalid, b: sim.plans[b]}).run()
        missing = Demand(seed=1, arrivals=(), pedestrians=(SourceArrival(time=0, source="unknown"),))
        with self.assertRaises(ValueError):
            replace(sim, demand=missing).run()

    def test_signal_deadlines_on_busy_approaches(self):
        sim = scenario("saturated", seed=7, horizon_s=300)
        for controller in CONTROLLERS:
            result = replace(sim, controller=controller).run()
            self.assertTrue(result.pedestrians)
            self.assertLessEqual(result.pedestrian_metrics()["max_wait_s"], 60 + 1e-9)
            # В насыщении очередь может требовать нескольких разрешений.
            self.assertGreater(result.observation()["stop_line_waits_over_limit"], 0)
            for node, plan in sim.plans.items():
                events = [e for e in result.events if e.actor == f"traffic_light:{node.name}"]
                for phase in ("main", "side"):
                    previous_end = None
                    for event in events:
                        if event.action == f"yellow/{phase}":
                            previous_end = event.time
                        if event.action == phase and previous_end is not None:
                            self.assertLessEqual(event.time - previous_end + node.travel_time,
                                                 plan.max_vehicle_wait_s + 1e-9)
                for person in result.pedestrians:
                    if person.crossing != f"walk/{node.name}":
                        continue
                    self.assertTrue(any(start.action == "walk" and start.time <= person.started_at
                                        and person.arrived_at <= end.time + 1e-9
                                        for start, end in zip(events, events[1:])))


class LoadTests(unittest.TestCase):
    def test_each_scenario_uses_the_same_demand_for_all_policies(self):
        for name in LOADS:
            with self.subTest(scenario=name):
                rows = compare(name, horizon_s=120)
                self.assertEqual([r["controller"] for r in rows],
                                 ["Fixed", "BinaryActuated", "QueueAware"])
                self.assertEqual(len({(r["cars"], r["pedestrians"]) for r in rows}), 1)
                for row in rows:
                    self.assertEqual(row["cars"], row["arrived"] + row["unfinished"])
                    if name == "downstream-block":
                        self.assertGreater(row["capacity_wait_s"], 0)

    def test_profile_only_changes_cars(self):
        sim = scenario("balanced", horizon_s=90)
        demand = Demand.sample(sim.network, seed=42, vehicle_profile=((30, 0), (60, 2), (90, 0)))
        self.assertEqual(demand.pedestrians, sim.demand.pedestrians)
        self.assertTrue(demand.arrivals)
        self.assertTrue(all(30 <= a.time < 60 for a in demand.arrivals))
        for bad in ((), ((90, -1),), ((40, 1),), ((30, 1), (20, 1), (90, 1))):
            with self.assertRaises(ValueError):
                Demand.sample(sim.network, seed=42, vehicle_profile=bad)

    def test_pedestrian_flow_does_not_change_car_arrivals_or_turns(self):
        sim = scenario("balanced", seed=7, horizon_s=120)
        without = replace(sim, demand=replace(sim.demand, pedestrians=())).run()
        with_walks = sim.run()
        self.assertTrue(with_walks.pedestrians)
        self.assertEqual([(c.id, c.appeared_at, c.exit) for c in without.participants],
                         [(c.id, c.appeared_at, c.exit) for c in with_walks.participants])
