from __future__ import annotations

import importlib.util
import math
import random
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor"))

from network_core import (  
    DemandCar, IntersectionSpec, NetworkSimulation, RoadSegment, RouteStep, SignalPlan,
)


def load_script(name: str, file_name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / file_name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


task7 = load_script("exercise7", "7.py")
task8 = load_script("exercise8", "8.py")
task8b = load_script("exercise8b", "8b.py")


def tiny_two_intersection_network(*, capacity=1, closed_until=None):
    segments = {
        "source": RoadSegment("source", 1, 1, 8),
        "link": RoadSegment("link", 1, 1, capacity),
    }
    intersections = {
        "I1": IntersectionSpec("I1", {"W": 1, "N": 1},
                               SignalPlan((("W", 10), ("N", 10)))),
        # W returns at t=50, so the first car holds "link" while the next
        # I1 approach loses its green with a Container.get still pending.
        "I2": IntersectionSpec("I2", {"W": 1, "N": 1},
                               SignalPlan((("N", 50), ("W", 10)))),
    }
    route = (RouteStep("I1", "W", "link"), RouteStep("I2", "W", None))
    demand = [DemandCar(0, "S1", "through", "source", route),
              DemandCar(2, "S1", "through", "source", route)]
    return NetworkSimulation(segments, intersections, demand, label="reserve", closed_until=closed_until)


class Assignment7Tests(unittest.TestCase):
    def test_exact_central_and_receiving_schedules(self):
        model = task7.Exercise7(
            seed=1, generation_end=60, car_rate=0, pedestrian_rate=0,
            car_arrivals=[(0, "through"), (0, "left"), (0, "right")],
            pedestrian_arrivals=[], cars_at_crossing=True,
        )
        summary = model.run()
        cars = {car.direction: car for car in model.vehicles}
        self.assertEqual((cars["through"].center_started_at, cars["through"].center_finished_at,
                          cars["through"].local_started_at, cars["through"].finished_at),
                         (0.0, 2.0, 12.0, 14.0))
        self.assertEqual((cars["left"].center_started_at, cars["left"].finished_at), (24.0, 38.0))
        self.assertEqual((cars["right"].center_started_at, cars["right"].finished_at), (36.0, 50.0))
        self.assertEqual(summary["vehicles_created"], summary["vehicles_completed"])
        self.assertEqual(model.max_concurrent_center, 1)

    def test_fifo_for_each_direction_and_capacity(self):
        model = task7.Exercise7(
            generation_end=60, car_rate=0, pedestrian_rate=0,
            car_arrivals=[(0, "through")] * 8, pedestrian_arrivals=[], cars_at_crossing=True,
        )
        model.run()
        starts = [vehicle for vehicle in model.vehicles if not vehicle.is_initial]
        self.assertEqual([vehicle.center_started_at for vehicle in starts],
                         sorted(vehicle.center_started_at for vehicle in starts))
        for direction, config in task7.MOVEMENTS.items():
            free = model.free_places[direction].level
            self.assertGreaterEqual(free, 0)
            self.assertLessEqual(config["capacity"] - free, config["capacity"])
        self.assertEqual(len(model.vehicles), sum(model.completed_by_direction.values()))

    def test_prefilled_bl_branch_waits_and_releases_capacity(self):
        model = task7.Exercise7(
            seed=2, generation_end=60, car_rate=0, pedestrian_rate=0,
            car_arrivals=[(0, "through"), (0, "left"), (0, "right")],
            pedestrian_arrivals=[], cars_at_crossing=True, prefilled={"left": 3},
            release_blocked_until={"left": 120},
        )
        summary = model.run()
        generated_left = next(v for v in model.vehicles if not v.is_initial and v.direction == "left")
        self.assertGreaterEqual(generated_left.center_started_at, 204.0)
        self.assertGreater(generated_left.downstream_block_wait, 0)
        self.assertIn((36.0, generated_left.id, "left", "cancelled"), model.reservation_log)
        self.assertEqual(summary["vehicles_created"], 6)  # includes the three initial B_L cars
        self.assertEqual(summary["vehicles_created"], summary["vehicles_completed"])
        self.assertTrue(all(v.finished_at is not None for v in model.vehicles))

    def test_pedestrian_at_phase_start_waits_for_next_phase(self):
        model = task7.Exercise7(
            generation_end=120, car_rate=0, pedestrian_rate=0,
            car_arrivals=[], pedestrian_arrivals=[48],
        )
        model.run()
        person = model.pedestrians[0]
        self.assertEqual(person.started_at, 108.0)
        self.assertEqual(person.finished_at, 113.0)

    def test_fixed_seed_direction_mix(self):
        model = task7.Exercise7(generation_end=0, car_rate=0, pedestrian_rate=0,
                                car_arrivals=[], pedestrian_arrivals=[])
        counts = {name: 0 for name in task7.MOVEMENTS}
        for _ in range(10_000):
            counts[model._choose_direction()] += 1
        for name, probability in (("through", 0.5), ("left", 0.3), ("right", 0.2)):
            self.assertLess(abs(counts[name] / 10_000 - probability), 0.02)


class NetworkCoreTests(unittest.TestCase):
    def assert_crossings_respected(self, simulation):
        for record in simulation.records:
            for (name, approach, start), (finish_name, finish) in zip(
                    record.crossing_starts, record.crossing_finishes):
                self.assertEqual(name, finish_name)
                spec = simulation.intersections[name]
                controller = simulation.signals[name]
                position = (start + spec.signal.offset) % controller.cycle
                phase_start = 0.0
                selected = None
                for phase, duration in spec.signal.phases:
                    if phase_start <= position < phase_start + duration:
                        selected = (phase, phase_start + duration - position)
                        break
                    phase_start += duration
                self.assertIsNotNone(selected)
                self.assertEqual(selected[0], approach)
                self.assertLessEqual(finish - start, selected[1] + 1e-8)
                self.assertLessEqual(finish - start, spec.crossing_times[approach] + 1e-8)
        self.assertTrue(all(count <= 1 for count in simulation.peak_concurrent_crossings.values()))

    def test_pending_reservation_is_cancelled_at_red_and_released(self):
        simulation = tiny_two_intersection_network()
        simulation.run(until=11)
        self.assertIn((10.0, "reserve-00002", "link"), simulation.cancelled_reservations)
        self.assertEqual(len(simulation.segment_free["link"].get_queue), 0)
        self.assertEqual(simulation.segment_states["link"].occupancy, 1)
        records = simulation.run()
        self.assertEqual(len(records), 2)
        self.assertTrue(all(record.exited_at is not None for record in records))
        self.assertEqual(simulation.segment_states["link"].occupancy, 0)
        self.assert_crossings_respected(simulation)

    def test_capacity_reservation_counts_as_occupied_during_crossing(self):
        simulation = tiny_two_intersection_network(capacity=4)
        simulation.run(until=1.5)
        inventory = simulation.inventory()
        self.assertEqual(inventory["created"], inventory["exited"] + inventory["in_system"])
        self.assertEqual(inventory["segment_reservations"]["link"], 1)
        self.assertEqual(inventory["segment_occupancy"]["link"], 1)
        for name, state in simulation.segment_states.items():
            self.assertLessEqual(state.occupancy, state.spec.capacity)

    def test_closure_at_i3_spills_back_to_external_queue_then_clears(self):
        segments = {
            "S1_in": RoadSegment("S1_in", 1, 1, 3),
            "I1_I2": RoadSegment("I1_I2", 1, 1, 2),
            "I2_I3": RoadSegment("I2_I3", 1, 1, 1),
        }
        signals = SignalPlan((("W", 10), ("N", 1)))
        intersections = {
            name: IntersectionSpec(name, {"W": 1, "N": 1}, signals)
            for name in ("I1", "I2", "I3")
        }
        route = (RouteStep("I1", "W", "I1_I2"), RouteStep("I2", "W", "I2_I3"),
                 RouteStep("I3", "W", None))
        demand = [DemandCar(float(i), "S1", "S1_straight", "S1_in", route) for i in range(30)]
        simulation = NetworkSimulation(segments, intersections, demand, closed_until={"I3": 100})
        simulation.run(until=30)
        blocked = simulation.inventory()
        self.assertEqual(blocked["created"], blocked["exited"] + blocked["in_system"])
        self.assertGreater(blocked["external_queue"], 0)
        self.assertEqual(blocked["segment_occupancy"]["I2_I3"], 1)
        self.assertEqual(blocked["segment_occupancy"]["I1_I2"], 2)
        self.assertLessEqual(blocked["segment_occupancy"]["S1_in"], 3)
        records = simulation.run()
        self.assertEqual(len(records), 30)
        self.assertTrue(all(record.exited_at is not None for record in records))
        delayed = [record for record in records if record.admitted_at > record.appeared_at]
        self.assertTrue(delayed)
        for record in delayed:
            self.assertAlmostEqual(record.system_time,
                                   record.exited_at - record.appeared_at)
            self.assertGreater(record.system_time,
                               record.exited_at - record.admitted_at)
        self.assertEqual(simulation.inventory()["in_system"], 0)
        for name, state in simulation.segment_states.items():
            self.assertLessEqual(state.peak_occupancy, state.spec.capacity)
            self.assertEqual(len(state.reservations), 0)
        self.assert_crossings_respected(simulation)

    def test_same_approach_is_fifo_and_intersection_never_conflicts(self):
        segments = {"source": RoadSegment("source", 1, 1, 20),
                    "link": RoadSegment("link", 1, 1, 20)}
        plan = SignalPlan((("W", 20), ("N", 1)))
        intersections = {name: IntersectionSpec(name, {"W": 1, "N": 1}, plan)
                         for name in ("I1", "I2")}
        route = (RouteStep("I1", "W", "link"), RouteStep("I2", "W", None))
        demand = [DemandCar(0, "S1", f"car{i}", "source", route) for i in range(10)]
        simulation = NetworkSimulation(segments, intersections, demand)
        records = simulation.run()
        arrival_order = sorted(records, key=lambda car: car.stop_line_arrivals[0][1])
        start_order = sorted(records, key=lambda car: car.crossing_starts[0][2])
        self.assertEqual([car.id for car in start_order], [car.id for car in arrival_order])
        self.assertTrue(all(car.exited_at is not None for car in records))
        self.assert_crossings_respected(simulation)

    def test_invalid_probability_and_zero_sources(self):
        with self.assertRaises(ValueError):
            task8.route_selector("S1", random.Random(1), p1_left=1.1)
        for p1, p3, source, expected in (
                (0, 0.5, "S1", "S1_straight"), (1, 0.5, "S1", "S1_left"),
                (0.5, 0, "S3", "S3_to_I1"), (0.5, 1, "S3", "S3_to_I3")):
            self.assertEqual(task8.route_selector(source, random.Random(3),
                                                  p1_left=p1, p3_to_I3=p3), expected)
        self.assertEqual(task8.build_demand(rates={"S1": 0, "S2": 0, "S3": 0, "S4": 0}), [])
        empty = NetworkSimulation(task8.SEGMENTS, task8.BASE_INTERSECTIONS, [])
        self.assertEqual(empty.run(), [])

    def test_all_six_exercise8_routes_exit_at_expected_intersections(self):
        expected = {
            "S1_straight": ["I1", "I2", "I3"],
            "S1_left": ["I1", "I2"],
            "S2_to_I3": ["I1", "I2", "I3"],
            "S3_to_I3": ["I2", "I3"],
            "S3_to_I1": ["I2", "I1"],
            "S4_to_exit": ["I3"],
        }
        for route_name, visits in expected.items():
            source = route_name.split("_")[0]
            name, start, steps = task8.route_builder(source, route_name)
            demand = [DemandCar(0, source, name, start, steps)]
            _, records, _ = task8.run_experiment(demand, label=route_name)
            self.assertEqual([entry[0] for entry in records[0].crossing_starts], visits)
            self.assertIsNotNone(records[0].exited_at)

    def test_paired_exercise8_demands_are_identical_and_only_i2_changes(self):
        demand, exp_a, exp_b = task8.run_paired_experiments()
        sim_a, records_a, summary_a = exp_a
        sim_b, records_b, summary_b = exp_b
        self.assertEqual(task8.demand_signature(demand), task8.demand_signature(task8.build_demand()))
        self.assertEqual([(r.appeared_at, r.source, r.route) for r in records_a],
                         [(r.appeared_at, r.source, r.route) for r in records_b])
        self.assertEqual(sim_a.intersections["I1"], sim_b.intersections["I1"])
        self.assertEqual(sim_a.intersections["I3"], sim_b.intersections["I3"])
        self.assertNotEqual(sim_a.intersections["I2"].signal, sim_b.intersections["I2"].signal)
        self.assertEqual(len(records_a), len(records_b))
        self.assertTrue(all(math.isfinite(row["mean_system_time"])
                            for row in (*summary_a.values(), *summary_b.values())))


class Exercise8bTests(unittest.TestCase):
    def test_green_wave_passes_selected_routes_without_signal_wait(self):
        top_green = task8b.FIRST_TOP_GREEN
        s1_start = top_green - task8b.SEGMENTS["S1_in"].travel_time
        s3_v_start = top_green + task8b.GREEN
        s3_start = s3_v_start - task8b.SEGMENTS["S3_in"].travel_time
        s1 = task8b.route_builder("S1", "S1_east")
        s3 = task8b.route_builder("S3", "S3_south_east")
        demand = [DemandCar(s1_start, "S1", s1[0], s1[1], s1[2]),
                  DemandCar(s3_start, "S3", s3[0], s3[1], s3[2])]
        _, records, _ = task8b.run_experiment(demand, task8b.green_wave_offsets(), "wave-check")
        by_route = {record.route: record for record in records}
        self.assertEqual(by_route["S1_east"].signal_wait_by_intersection, {})
        self.assertEqual(by_route["S3_south_east"].signal_wait_by_intersection, {})
        self.assertTrue(all(record.exited_at is not None for record in records))

    def test_paired_exercise8b_routes_and_arrivals_match(self):
        demand, exp_a, exp_b, _ = task8b.run_paired_experiments()
        _, records_a, summary_a = exp_a
        _, records_b, summary_b = exp_b
        self.assertEqual(task8b.demand_signature(demand), task8b.demand_signature(task8b.build_demand()))
        self.assertEqual([(r.appeared_at, r.source, r.route) for r in records_a],
                         [(r.appeared_at, r.source, r.route) for r in records_b])
        self.assertEqual(len(records_a), len(records_b))
        self.assertTrue(all(math.isfinite(row["mean_system_time"])
                            for row in (*summary_a.values(), *summary_b.values())))


if __name__ == "__main__":
    unittest.main(verbosity=2)
