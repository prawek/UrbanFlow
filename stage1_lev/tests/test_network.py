"""Проверки дорожной схемы задания 8, спроса, резервов и локальных сигналов."""

import csv
import io
import json
import random
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stage1_lev import __main__
from stage1_lev.common.network_config import (
    ExitConfig, JunctionConfig, LinkConfig, MovementConfig, NetworkConfig, RouteArrival, SourceConfig,
)
from stage1_lev.common.reporting import export
from stage1_lev.common.road_network import TrafficNetwork, simulate_traffic
from stage1_lev.exercises import exercise08, exercise08b
from stage1_lev.exercises.exercise08 import Route
from stage1_lev.exercises.exercise08b import Route08b


def itinerary(result, car):
    return sorted((visit for visit in result.visits if visit.participant_id == car.id),
                  key=lambda visit: visit.entered_at)


def demand(result):
    return [(car.id, car.source, car.route, car.appeared_at) for car in result.participants]


def with_capacity(config, name, capacity):
    link = next(link for link in config.segments if link.name == name)
    return config.with_topology(links={link: replace(link, capacity=capacity)})


class NetworkTestCase(unittest.TestCase):
    def assert_safe_and_finished(self, result, config=exercise08.CONFIG):
        self.assertTrue(all(car.arrived_at is not None for car in result.participants))
        self.assertTrue(all(car.current_segment is None and car.reserved_segment is None
                            for car in result.participants))
        self.assertEqual(len({car.id for car in result.participants}), len(result.participants))
        self.assertEqual([event.time for event in result.events], sorted(event.time for event in result.events))
        links = {link.name: link for link in config.segments}
        routes = {route.name: route for route in config.routes}
        for car in result.participants:
            visits = itinerary(result, car)
            if car.route is not None:
                route = routes[car.route]
                self.assertEqual([visit.segment for visit in visits], [link.name for link in route.segments])
                self.assertEqual(car.exit, route.exit.name)
            self.assertEqual(car.admitted_at, visits[0].entered_at)
            self.assertEqual(car.arrived_at, visits[-1].exited_at)
            self.assertAlmostEqual(car.travel_time, car.free_flow_time + car.queue_wait + car.external_wait)
            self.assertAlmostEqual(car.delay, car.queue_wait + car.external_wait)
            self.assertGreaterEqual(car.external_wait, 0)
            for index, visit in enumerate(visits):
                link = links[visit.segment]
                junction, approach = link.downstream, link.downstream_side
                self.assertEqual((visit.intersection, visit.approach), (junction.name, approach))
                self.assertAlmostEqual(visit.queue_entered_at - visit.entered_at,
                                       link.approach_length / link.speed)
                self.assertAlmostEqual(visit.crossing_finished_at - visit.crossing_started_at,
                                       junction.length / junction.speed)
                self.assertGreaterEqual(visit.crossing_started_at, visit.queue_entered_at)
                self.assertEqual(visit.exited_at, visit.crossing_finished_at)
                cycle = sum(duration for _, duration in junction.phases)
                offset = sum(duration for _, duration in junction.phases[:junction.initial_phase])
                moment = (visit.crossing_started_at + offset + junction.initial_elapsed) % cycle
                start = 0
                for name, duration in junction.phases:
                    if name == approach:
                        self.assertGreaterEqual(moment + 1e-9, start)
                        self.assertLessEqual(moment + junction.travel_time, start + duration + 1e-9)
                    start += duration
                if index:
                    self.assertEqual(visit.reserved_at, visits[index - 1].crossing_started_at)
                    self.assertEqual(visit.entered_at, visits[index - 1].crossing_finished_at)

        for link in config.segments:
            visits = [visit for visit in result.visits if visit.segment == link.name]
            self.assertEqual(
                [visit.participant_id for visit in sorted(visits, key=lambda visit: visit.queue_entered_at)],
                [visit.participant_id for visit in sorted(visits, key=lambda visit: visit.crossing_started_at)],
            )
            # Восстанавливаем занятость по интервалам жизни мест, независимо
            # от счётчиков monitoring. Резерв и машина занимают одно место.
            changes = []
            for visit in visits:
                start = visit.reserved_at if visit.reserved_at is not None else visit.entered_at
                changes.extend(((start, 1), (visit.exited_at, -1)))
            occupied = 0
            for _, change in sorted(changes):
                occupied += change
                self.assertGreaterEqual(occupied, 0)
                self.assertLessEqual(occupied, link.capacity)
            self.assertEqual(occupied, 0)
            state = result.final_segments[link.name]
            self.assertEqual(state["free_count"], link.capacity)
            for key in ("occupied_count", "reserved_count", "car_queue_len", "pending_requests"):
                self.assertEqual(state[key], 0)

        for junction in config.intersections:
            visits = sorted((visit for visit in result.visits if visit.intersection == junction.name),
                            key=lambda visit: visit.crossing_started_at)
            for previous, current in zip(visits, visits[1:]):
                self.assertLessEqual(previous.crossing_finished_at, current.crossing_started_at)
        for row in result.monitoring:
            self.assertGreaterEqual(min(row.occupied_count, row.reserved_count, row.free_count), 0)
            self.assertEqual(row.occupied_count + row.reserved_count + row.free_count, row.capacity)
        for state in result.states:
            self.assertEqual(state.created, state.arrived + state.in_network + state.external_waiting)
            self.assertGreaterEqual(min(state.arrived, state.in_network, state.external_waiting), 0)
        self.assertEqual(result.states[-1].in_network, 0)
        self.assertEqual(result.states[-1].external_waiting, 0)
        self.assertTrue(all(count == 0 for count in result.final_external_queues.values()))
        created, exited = set(), set()
        for event in result.events:
            if event.action == "appeared":
                self.assertNotIn(event.actor, created)
                created.add(event.actor)
            if event.action == "arrived":
                self.assertIn(event.actor, created - exited)
                exited.add(event.actor)
        self.assertEqual(created, exited)
        for counts in result.summary()["sources"].values():
            self.assertEqual(counts["created"], counts["arrived"])
        for source in config.sources:
            members = [car for car in result.participants if car.source == source.name]
            self.assertEqual([car.id for car in members],
                             [car.id for car in sorted(members, key=lambda car: car.admitted_at)])


class NetworkTests(NetworkTestCase):
    def test_six_routes_in_separate_runs_have_exact_times(self):
        expected = (
            (["I1", "I2", "I3"], [10, 22, 54], [10, 40, 60], 62, 38, "east_I3"),
            (["I1", "I2"], [10, 22], [10, 40], 44, 26, "north_I2"),
            (["I1", "I2", "I3"], [8, 32, 54], [20, 40, 60], 62, 36, "east_I3"),
            (["I2", "I3"], [6, 39], [25, 39], 41, 22, "east_I3"),
            (["I2", "I1"], [6, 39], [25, 70], 72, 22, "west_I1"),
            (["I3"], [7], [18], 20, 9, "east_I3"),
        )
        for result, values in zip(exercise08.demo(), expected):
            car = result.participants[0]
            visits = itinerary(result, car)
            with self.subTest(route=car.route):
                intersections, stops, starts, exit_time, free_time, exit_name = values
                self.assertEqual([visit.intersection for visit in visits], intersections)
                self.assertEqual([visit.queue_entered_at for visit in visits], stops)
                self.assertEqual([visit.crossing_started_at for visit in visits], starts)
                self.assertEqual((car.arrived_at, car.free_flow_time, car.exit), (exit_time, free_time, exit_name))
                self.assert_safe_and_finished(result)

    def test_free_motion_has_no_double_counting_of_intersection_lengths(self):
        for route in exercise08.CONFIG.routes:
            phases = {"I1": "east" if route.name == Route.S3_TO_I1 else
                      "north" if route.source.name == "S2" else "west",
                      "I2": "north" if route.source.name == "S3" else "west",
                      "I3": "north" if route.source.name == "S4" else "west"}
            config = replace(exercise08.CONFIG, horizon_s=1).with_topology(junctions={
                junction: replace(junction, phases=tuple((name, 1000) for name, _ in junction.phases),
                        initial_phase=[name for name, _ in junction.phases].index(phases[junction.name]))
                for junction in exercise08.CONFIG.intersections
            })
            with self.subTest(route=route.name):
                result = exercise08.run(config=config, car_arrivals=[RouteArrival(0, route.name)])
                car = result.participants[0]
                self.assertEqual(car.travel_time, car.free_flow_time)
                self.assertEqual(car.delay, 0)
                self.assert_safe_and_finished(result, config)

    def test_junction_geometry_controls_every_approach_and_route_free_time(self):
        for length, speed, duration, free_times in (
            (50, 10, 5, [39, 27, 37, 23, 23, 9]),
            (50, 20, 2.5, [36.5, 24.5, 34.5, 20.5, 20.5, 9]),
        ):
            config = exercise08.CONFIG.with_topology(junctions={
                junction: replace(junction, length=length, speed=speed)
                for junction in exercise08.CONFIG.intersections if junction.name == "I2"
            })
            with self.subTest(length=length, speed=speed):
                result = exercise08.run(config=config, car_arrivals=[
                    RouteArrival(time=0, route=route) for route in Route
                ])
                visits = [visit for visit in result.visits if visit.intersection == "I2"]
                self.assertEqual({visit.approach for visit in visits}, {"west", "north"})
                self.assertTrue(all(visit.crossing_finished_at - visit.crossing_started_at == duration
                                    for visit in visits))
                expected = dict(zip(Route, free_times))
                self.assertEqual({car.route: car.free_flow_time for car in result.participants}, expected)
                self.assert_safe_and_finished(result, config)

    def test_source_rate_parameters_preserve_separate_random_seeds(self):
        config = exercise08.configuration(s1_rate=60, s2_rate=120, s3_rate=240, s4_rate=480)
        self.assertEqual([source.rate for source in config.sources], [60, 120, 240, 480])
        self.assertEqual([source.seed for source in config.sources], [0, 1, 2, 3])
        self.assertEqual(config.route_seed, 4)
        baseline = exercise08.run()
        changed = exercise08.run(config=config)
        self.assertEqual([car.appeared_at for car in baseline.participants if car.source == "S2"],
                         [car.appeared_at for car in changed.participants if car.source == "S2"])

    def test_each_source_and_probability_endpoints(self):
        scenarios = (("S1", {"p1_left": 0}, Route.S1_STRAIGHT),
                     ("S1", {"p1_left": 1}, Route.S1_LEFT),
                     ("S2", {}, Route.S2_TO_I3), ("S3", {"p3_to_I3": 1}, Route.S3_TO_I3),
                     ("S3", {"p3_to_I3": 0}, Route.S3_TO_I1), ("S4", {}, Route.S4_TO_EXIT))
        for source, probabilities, route in scenarios:
            rates = {f"{name.lower()}_rate": 360 if name == source else 0
                     for name in ("S1", "S2", "S3", "S4")}
            config = exercise08.configuration(**rates, **probabilities, horizon=120)
            with self.subTest(source=source, route=route):
                result = exercise08.run(config=config)
                self.assertTrue(result.participants)
                self.assertEqual({car.route for car in result.participants}, {route})
                self.assert_safe_and_finished(result, config)
                if route in (Route.S1_LEFT, Route.S3_TO_I1, Route.S4_TO_EXIT):
                    self.assertEqual(result.summary()["segment_entries"]["I2_I3"], 0)

    def test_zero_sources_and_explicit_empty_schedule(self):
        for config, arrivals in ((exercise08.configuration(s1_rate=0, s2_rate=0, s3_rate=0, s4_rate=0), None),
                                  (exercise08.CONFIG, [])):
            result = exercise08.run(config=config, car_arrivals=arrivals)
            self.assertEqual(result.participants, [])
            self.assertEqual(result.finished_at, 600)
            self.assert_safe_and_finished(result, config)

    def test_shared_fifo_conflicts_and_merges(self):
        arrivals = [RouteArrival(time, route) for time in (0, 1, 2, 3) for route in Route]
        result = exercise08.run(car_arrivals=arrivals)
        self.assert_safe_and_finished(result)
        for link in ("I1_I2", "I2_I3"):
            transfers = [(itinerary(result, car)[index - 1].crossing_finished_at, car.id)
                         for car in result.participants for index, visit in enumerate(itinerary(result, car))
                         if visit.segment == link]
            entries = [(visit.entered_at, visit.participant_id)
                       for visit in result.visits if visit.segment == link]
            self.assertEqual(sorted(transfers), sorted(entries))

    def test_turn_with_free_exit_cannot_overtake_blocked_head_of_approach(self):
        config = with_capacity(exercise08.CONFIG, "I2_I3", 1)
        result = exercise08.run(config=config, release_blocked_until={"I3": 120}, car_arrivals=[
            RouteArrival(0, Route.S1_STRAIGHT), RouteArrival(1, Route.S1_STRAIGHT),
            RouteArrival(2, Route.S1_LEFT), RouteArrival(0, Route.S3_TO_I1),
        ])
        s1 = [car for car in result.participants if car.source == "S1"]
        first, blocked, left = (itinerary(result, car)[1] for car in s1)
        self.assertEqual(first.crossing_started_at, 40)
        self.assertEqual(blocked.crossing_started_at, 122)
        self.assertEqual(left.crossing_started_at, 126)
        s3 = next(car for car in result.participants if car.source == "S3")
        self.assertEqual(itinerary(result, s3)[0].crossing_started_at, 25)
        self.assert_safe_and_finished(result, config)

    def test_closure_fills_upstream_segments_and_external_queue_then_drains(self):
        config = replace(exercise08.CONFIG, horizon_s=1)
        network = TrafficNetwork(42, config, release_blocked_until={"I3": 240})
        for _ in range(30):
            network.spawn_car("S1", Route.S1_STRAIGHT)
        network.env.run(until=200)
        for name in ("I2_I3", "I1_I2", "S1_I1"):
            road = network.segments[name]
            self.assertEqual(road.free_slots.level, 0)
            self.assertEqual(len(road.occupied), road.capacity)
        self.assertEqual(len(network.external_queues["S1"].items), 15)
        self.assertTrue(all(intersection.crossing.count == 0
                            for intersection in network.intersections.values()))
        self.assertFalse(any(visit.crossing_started_at is not None and visit.intersection == "I3"
                             for visit in network.result.visits))
        self.assertGreater(sum(event.kind == "signal" and event.actor == "traffic_light:I3"
                               for event in network.result.events), 10)
        result = network.run([])
        self.assertGreater(result.finished_at, 240)
        self.assertTrue(any(car.external_wait > 200 for car in result.participants))
        self.assert_safe_and_finished(result, config)

    def test_reservation_rechecks_green_at_last_start_and_phase_boundary(self):
        config = with_capacity(exercise08.CONFIG, "I2_I3", 1)
        config = config.with_topology(junctions={
            junction: replace(junction, phases=(("west", 100), ("north", 10)))
            for junction in config.intersections if junction.name == "I3"
        })
        for opening, expected in ((59, 61), (60, 80), (63, 80)):
            with self.subTest(opening=opening):
                result = exercise08.run(config=config, release_blocked_until={"I3": opening},
                                        car_arrivals=[RouteArrival(0, Route.S1_STRAIGHT),
                                                      RouteArrival(1, Route.S1_STRAIGHT)])
                second = itinerary(result, result.participants[1])
                self.assertEqual(second[1].crossing_started_at, expected)
                self.assertEqual(second[2].reserved_at, expected)
                self.assert_safe_and_finished(result, config)

    def test_capacity_release_on_red_does_not_reserve_until_next_green(self):
        config = with_capacity(exercise08.CONFIG, "I2_I3", 1)
        result = exercise08.run(config=config, release_blocked_until={"I3": 106},
                                car_arrivals=[RouteArrival(0, Route.S1_STRAIGHT),
                                              RouteArrival(1, Route.S1_STRAIGHT)])
        second = itinerary(result, result.participants[1])
        self.assertEqual(second[1].crossing_started_at, 120)
        self.assertEqual(second[2].reserved_at, 120)
        self.assert_safe_and_finished(result, config)

    def test_initial_phase_and_elapsed_time_are_local(self):
        baseline_config = replace(exercise08.CONFIG, horizon_s=120)
        junction = baseline_config.intersections[0]
        config = baseline_config.with_topology(junctions={
            junction: replace(junction, initial_phase=1, initial_elapsed=7),
        })
        baseline = exercise08.run(config=baseline_config, car_arrivals=[])
        result = exercise08.run(config=config, car_arrivals=[RouteArrival(0, Route.S1_LEFT)])
        switches = [(event.time, event.action) for event in result.events if event.actor == "traffic_light:I1"]
        self.assertEqual(switches[:4], [(0, "north"), (3, "east"), (13, "west"), (33, "north")])
        for name in ("I2", "I3"):
            self.assertEqual([event for event in baseline.events if event.actor == f"traffic_light:{name}"],
                             [event for event in result.events if event.actor == f"traffic_light:{name}"])
        self.assert_safe_and_finished(result, config)

    def test_generation_clocks_are_independent_and_not_slowed_by_spillback(self):
        baseline = exercise08.run()
        blocked = exercise08.run(release_blocked_until={"I3": 800})
        self.assertEqual(demand(baseline), demand(blocked))
        self.assertTrue(any(car.admitted_at > 600 for car in blocked.participants))
        for source in exercise08.CONFIG.sources:
            rng = random.Random(42 + source.seed)
            expected = []
            moment = rng.expovariate(source.rate / 3600)
            while moment < 600:
                expected.append(moment)
                moment += rng.expovariate(source.rate / 3600)
            actual = [car.appeared_at for car in baseline.participants if car.source == source.name]
            self.assertEqual(actual, expected)
            self.assertGreater(actual[0], 0)
        self.assert_safe_and_finished(blocked)

    def test_reproducibility_and_paired_experiments(self):
        state = random.getstate()
        baseline, changed = exercise08.compare()
        self.assertEqual(baseline, exercise08.run())
        self.assertEqual(demand(baseline), demand(changed))
        self.assertNotEqual(demand(baseline), demand(exercise08.run(43)))
        self.assertEqual(random.getstate(), state)
        first, second = (result.parameters[0] for result in (baseline, changed))
        for key in ("sources", "segments", "routes", "route_seed", "horizon_s"):
            self.assertEqual(first[key], second[key])
        self.assertEqual(first["intersections"][0], second["intersections"][0])
        self.assertEqual(first["intersections"][2], second["intersections"][2])
        self.assertEqual(first["intersections"][1]["phases"], [["west", 25], ["north", 15]])
        self.assertEqual(second["intersections"][1]["phases"], [["west", 35], ["north", 5]])
        self.assertLess(changed.summary()["sources"]["S1"]["mean_delay"],
                        baseline.summary()["sources"]["S1"]["mean_delay"])
        self.assertGreater(changed.summary()["sources"]["S3"]["mean_delay"],
                           baseline.summary()["sources"]["S3"]["mean_delay"])
        for result in (baseline, changed):
            for source in ("S1", "S2", "S3", "S4"):
                members = [car for car in result.participants if car.source == source]
                self.assertEqual(result.summary()["sources"][source]["mean_travel_time"],
                                 sum(car.arrived_at - car.appeared_at for car in members) / len(members))

    def test_route_and_segment_count_identities(self):
        result = exercise08.run()
        summary = result.summary()
        n1, n2, n3, n4 = (summary["sources"][source]["created"] for source in ("S1", "S2", "S3", "S4"))
        counts = summary["routes"]
        self.assertEqual(n1, counts["S1_straight"] + counts["S1_left"])
        self.assertEqual(n3, counts["S3_to_I3"] + counts["S3_to_I1"])
        self.assertEqual(summary["intersection_passages"], {
            "I1": n1 + n2 + counts["S3_to_I1"], "I2": n1 + n2 + n3,
            "I3": counts["S1_straight"] + n2 + counts["S3_to_I3"] + n4,
        })
        self.assertEqual(summary["segment_entries"]["I2_I3"],
                         counts["S1_straight"] + n2 + counts["S3_to_I3"])
        self.assert_safe_and_finished(result)

    def test_explicit_schedule_uses_routes_even_with_zero_probability_and_excludes_T(self):
        config = exercise08.configuration(p1_left=0, horizon=30)
        result = exercise08.run(config=config, car_arrivals=[RouteArrival(30, Route.S1_LEFT),
                                                            RouteArrival(29, Route.S1_LEFT)])
        self.assertEqual(len(result.participants), 1)
        self.assertEqual(result.participants[0].appeared_at, 29)
        self.assertEqual(result.participants[0].route, Route.S1_LEFT)
        self.assertGreater(result.finished_at, 30)
        self.assert_safe_and_finished(result, config)

    def test_names_do_not_determine_service_or_statistics(self):
        config = exercise08.CONFIG
        renamed = config.with_topology(
            links={link: replace(link, name=f"road-{index}") for index, link in enumerate(config.segments)},
            junctions={junction: replace(junction, name=f"junction-{index}")
                       for index, junction in enumerate(config.intersections)},
        )
        original, result = exercise08.run(), exercise08.run(config=renamed)
        self.assertEqual(original.participants, result.participants)
        self.assertEqual(original.summary()["sources"], result.summary()["sources"])
        self.assert_safe_and_finished(result, renamed)

    def test_export_keeps_times_sources_routes_and_flat_tables(self):
        result = exercise08.run()
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as temporary:
            path = export(result, temporary)
            self.assertEqual(json.loads((path / "summary.json").read_text(encoding="utf-8")), result.summary())
            for filename, count in (("participants.csv", len(result.participants)),
                                     ("visits.csv", len(result.visits)), ("states.csv", len(result.states)),
                                     ("monitoring.csv", len(result.monitoring))):
                with (path / filename).open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    self.assertFalse({"current_segment", "reserved_segment", "path", "path_index"}
                                     & set(reader.fieldnames))
                    rows = list(reader)
                    self.assertEqual(len(rows), count)
                    if filename == "participants.csv":
                        for row, car in zip(rows, result.participants):
                            self.assertEqual(row["route"], car.route.value)
                            for name in ("appeared_at", "admitted_at", "arrived_at"):
                                self.assertEqual(float(row[name]), getattr(car, name))

    def test_cli_comparison_and_six_separate_demo_exports(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as temporary:
            for option in ("--compare", "--demo", "--spillback"):
                with self.subTest(option=option), patch("sys.argv", ["stage1_lev", "--exercise", "8",
                                                                    option, "--output", temporary]), \
                        patch("sys.stdout", new_callable=io.StringIO) as output:
                    __main__.main()
                    if option == "--compare":
                        self.assertIn("S1 mean_delay:", output.getvalue())
                        self.assertIn("S3 mean_delay:", output.getvalue())
            for label in ("baseline", "long_main", *(route.value for route in Route)):
                self.assertTrue((Path(temporary) / "exercise08" / label / "summary.json").exists())

    def test_invalid_parameters_configs_and_schedules(self):
        for kwargs in ({"s1_rate": -1}, {"s2_rate": float("nan")}, {"s3_rate": float("inf")}, {"horizon": 0},
                       {"p1_left": -0.1}, {"p1_left": 1.1}, {"p3_to_I3": float("nan")},
                       {"p3_to_I3": 1.01}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                exercise08.run(config=exercise08.configuration(**kwargs), car_arrivals=[])
        config = exercise08.CONFIG
        junction = config.intersections[0]
        route = config.routes[0]
        first, _, last = route.segments
        for bad in (
            with_capacity(config, "I2_I3", 0), with_capacity(config, "S1_I1", 1.5),
            replace(config, route_seed=0), replace(config, segments=(*config.segments, config.segments[0])),
            # A separate object with the same name does not belong to this graph.
            replace(config, intersections=(replace(junction), *config.intersections[1:])),
            *(config.with_topology(junctions={junction: replace(junction, **changes)}) for changes in (
                {"initial_phase": 3}, {"initial_elapsed": 20},
                {"phases": (("west", 1), ("north", 10), ("east", 10))},
                {"length": 0}, {"length": -1}, {"length": float("nan")},
                {"speed": 0}, {"speed": -1}, {"speed": float("inf")},
                {"length": 151, "speed": 15},
            )),
            config.with_topology(links={first: replace(first, downstream_side="unknown")}),
            replace(config, routes=(replace(route, segments=(first, last)), *config.routes[1:])),
            replace(config, routes=(replace(route, exit=config.exits[1]), *config.routes[1:])),
        ):
            with self.subTest(config=bad), self.assertRaises(ValueError):
                exercise08.run(config=bad, car_arrivals=[])
        for kwargs in ({"release_blocked_until": {"unknown": 10}},
                       {"release_blocked_until": {"I3": float("nan")}}, {"car_arrivals": [0]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                exercise08.run(**kwargs)
        for time, route in ((-1, Route.S1_LEFT), (float("inf"), Route.S1_LEFT), (0, "")):
            with self.subTest(time=time, route=route), self.assertRaises(ValueError):
                RouteArrival(time, route)

    def test_8b_graph_matches_the_diagram(self):
        config = exercise08b.CONFIG
        expected_links = {
            ("S1", "I1", "S1_I1"), ("S2", "I3", "S2_I3"), ("S3", "I1", "S3_I1"),
            ("I1", "I2", "I1_I2"), ("I2", "I1", "I2_I1"),
            ("I3", "I4", "I3_I4"), ("I4", "I3", "I4_I3"),
            ("I1", "P1", "I1_P1"), ("P1", "I1", "P1_I1"),
            ("P1", "I3", "P1_I3"), ("I3", "P1", "I3_P1"),
            ("I2", "P2", "I2_P2"), ("P2", "I2", "P2_I2"),
            ("P2", "I4", "P2_I4"), ("I4", "P2", "I4_P2"),
        }
        self.assertEqual({(link.upstream.name, link.downstream.name, link.name)
                          for link in config.segments}, expected_links)
        junctions = {junction.name: junction for junction in config.intersections}
        for crossing in ("P1", "P2"):
            self.assertEqual({link.downstream_side for link in config.segments
                              if link.downstream is junctions[crossing]}, {"north", "south"})
            self.assertIn("pedestrian", junctions[crossing].non_vehicle_phases)

    def test_8b_comparison_changes_only_offsets_and_reuses_demand(self):
        config = exercise08b.CONFIG
        wave_config = exercise08b.green_wave(config)
        before, after = config.parameters(42), wave_config.parameters(42)
        for key in before.keys() - {"intersections"}:
            self.assertEqual(before[key], after[key])
        changed = set()
        for original, shifted in zip(before["intersections"], after["intersections"]):
            phases = dict(original["phases"])
            cycle = sum(phases.values())
            for approach in original["approaches"]:
                green = phases[approach]
                self.assertEqual((green, cycle - green), (20, 60))
            if original != shifted:
                changed.add(original["name"])
            self.assertEqual(original, {**shifted, "initial_phase": original["initial_phase"],
                                        "initial_elapsed": original["initial_elapsed"]})
        self.assertEqual(changed, {"I2", "I4"})
        baseline, wave = exercise08b.compare()
        self.assertEqual(demand(baseline), demand(wave))
        self.assertEqual({car.route for car in wave.participants}, set(Route08b))
        for result, plan in ((baseline, config), (wave, wave_config)):
            self.assert_safe_and_finished(result, plan)
            summary = result.summary()
            self.assertGreater(result.finished_at, config.horizon_s)
            self.assertEqual(summary["car"]["created"], summary["car"]["arrived"])
            for source in plan.sources:
                trips = [car.arrived_at - car.appeared_at for car in result.participants
                         if car.source == source.name]
                self.assertAlmostEqual(summary["sources"][source.name]["mean_travel_time"],
                                       sum(trips) / len(trips))

    def test_8b_single_cars_pass_both_wave_routes_without_waiting(self):
        for route, departure, start, expected in (
            (Route08b.S1_UPPER, 70, 80, ["I1", "I2"]),
            (Route08b.S2_LOWER, 80, 88, ["I3", "I4"]),
        ):
            for length, stop_line_time in ((180, 14), (225, 17)):
                with self.subTest(route=route, length=length):
                    config = exercise08b.CONFIG
                    target = next(entry for entry in config.routes if entry.name == route).segments[-1]
                    config = config.with_topology(links={
                        target: replace(target, approach_length=length),
                    })
                    baseline = exercise08b.run(config=config, car_arrivals=[RouteArrival(departure, route)])
                    config = exercise08b.green_wave(config)
                    result = exercise08b.run(config=config, car_arrivals=[RouteArrival(departure, route)])
                    car, = result.participants
                    visits = itinerary(result, car)
                    self.assertEqual([visit.intersection for visit in visits], expected)
                    self.assertEqual([visit.crossing_started_at for visit in visits],
                                     [start, start + stop_line_time])
                    self.assertEqual(car.delay, 0)
                    self.assertGreater(baseline.participants[0].queue_wait, 0)
                    self.assert_safe_and_finished(result, config)

    def test_8b_spillback_preserves_fifo_and_counts_external_wait(self):
        config = replace(exercise08b.CONFIG, horizon_s=5)
        config = with_capacity(with_capacity(config, "I1_I2", 1), "S1_I1", 1)
        result = exercise08b.run(config=config, release_blocked_until={"I2": 160}, car_arrivals=[
            RouteArrival(moment, Route08b.S1_UPPER) for moment in range(5)
        ])
        self.assert_safe_and_finished(result, config)
        self.assertEqual([car.appeared_at for car in result.participants], list(range(5)))
        self.assertTrue(any(state.external_waiting == 4 for state in result.states))
        self.assertTrue(any(visit.capacity_wait > 0 for visit in result.visits))
        car = result.participants[-1]
        self.assertGreater(car.external_wait, 0)
        self.assertEqual(car.travel_time, car.external_wait + (car.arrived_at - car.admitted_at))
        expected = sum(car.arrived_at - car.appeared_at for car in result.participants) / 5
        self.assertEqual(result.summary()["car"]["mean_travel_time"], expected)

    def test_8b_cli_displays_comparison_and_exports_both_plans(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as temporary, \
                patch("sys.argv", ["stage1_lev", "--exercise", "8b", "--output", temporary]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            __main__.main()
            for label in ("All", "S1", "S2", "S3"):
                self.assertIn(f"\n{label} | ", output.getvalue())
            for scenario in ("independent", "green_wave"):
                folder = Path(temporary) / "exercise8b" / scenario
                self.assertTrue((folder / "states.csv").exists())
                summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["exercise"], "8b")
                self.assertEqual(summary["car"]["created"], summary["car"]["arrived"])


class LocalMovementTests(NetworkTestCase):
    def setUp(self):
        entry = SourceConfig(name="entry", rate=900, seed=0)
        fork = JunctionConfig(name="fork", length=10, speed=10, phases=(("in", 8), ("red", 4)),
                              non_vehicle_phases=("red",))
        end = JunctionConfig(name="end", length=10, speed=10, phases=(("in", 8), ("red", 4)),
                             non_vehicle_phases=("red",))
        start = LinkConfig(name="start", approach_length=20, speed=10, capacity=3,
                           upstream=entry, downstream=fork, downstream_side="in")
        continuation = LinkConfig(name="continuation", approach_length=30, speed=10, capacity=1,
                                  upstream=fork, downstream=end, downstream_side="in")
        direct_exit = ExitConfig(name="direct", junction=fork)
        closed_exit = ExitConfig(name="closed", junction=fork)
        far_exit = ExitConfig(name="far", junction=end)
        self.config = NetworkConfig(
            segments=(start, continuation), intersections=(fork, end), sources=(entry,),
            exits=(direct_exit, closed_exit, far_exit), horizon_s=180,
            movements=(MovementConfig(incoming=start, target=direct_exit, probability=0.5),
                       MovementConfig(incoming=start, target=closed_exit, probability=0),
                       MovementConfig(incoming=start, target=continuation, probability=0.5),
                       MovementConfig(incoming=continuation, target=far_exit, probability=1)),
        )

    def test_local_choices_stay_with_each_vehicle_during_spillback(self):
        baseline = simulate_traffic(42, self.config)
        blocked = simulate_traffic(42, self.config, release_blocked_until={"end": 150})
        self.assertEqual(demand(baseline), demand(blocked))
        self.assertEqual([car.exit for car in baseline.participants], [car.exit for car in blocked.participants])
        self.assertEqual({car.exit for car in blocked.participants}, {"direct", "far"})
        self.assertTrue(any(visit.capacity_wait > 0 for visit in blocked.visits))
        for result in (baseline, blocked):
            for car in result.participants:
                expected = ["start", "continuation"] if car.exit == "far" else ["start"]
                self.assertEqual([visit.segment for visit in itinerary(result, car)], expected)
                self.assertEqual(car.free_flow_time, 7 if car.exit == "far" else 3)
            self.assert_safe_and_finished(result, self.config)

    def test_reachable_approach_without_exit_is_rejected(self):
        config = replace(self.config, movements=self.config.movements[:-1])
        with self.assertRaisesRegex(ValueError, "путь к выходу"):
            config.validate()


if __name__ == "__main__":
    unittest.main()
