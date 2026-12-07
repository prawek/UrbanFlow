import csv
import unittest
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from urbanflow import SourceArrival, simulate_traffic
from urbanflow.corridor import Assumptions, build_network, split_cycles
from urbanflow.shakhty import DATA, load_shakhty


class SurveyTests(unittest.TestCase):
    def setUp(self):
        self.survey = load_shakhty()
        self.corridor = self.survey.corridor

    def test_counts_are_physical_and_preserve_discrepancies(self):
        self.assertEqual(len(self.corridor.turns), 42)
        self.assertEqual(self.corridor.lengths_m, (810, 171, 151))
        self.assertEqual(
            [(d.junction, d.direction, d.column, d.reported, d.calculated)
             for d in self.survey.discrepancies],
            [("B", 5, "reported_total", 445, 335), ("B", 10, "reported_total", 64, 74),
             ("V", 7, "reported_pcu", 100, 108)],
        )
        self.assertEqual(self.corridor.balances(), {
            ("A", "B"): (536, 541), ("B", "A"): (715, 690),
            ("B", "V"): (482, 690), ("V", "B"): (717, 687),
            ("V", "G"): (1087, 1057), ("G", "V"): (982, 840),
        })

    def test_sources_only_at_boundaries(self):
        config = self.survey.network(horizon_s=60)
        self.assertEqual(len(config.segments), 15)
        self.assertEqual(len(config.sources), 9)
        self.assertEqual(sum(s.rate for s in config.sources), 4653)
        self.assertEqual(config.horizon_s, 60)
        links = {s.name: s for s in config.segments}
        self.assertIs(links["B/prev"].upstream, config.intersections[0])
        self.assertEqual(links["B/prev"].approach_length, 810)
        through = next(m for m in config.movements if m.incoming is links["B/prev"]
                       and m.target is links["V/prev"])
        self.assertAlmostEqual(through.probability, 335 / 541)
        shorter = load_shakhty(include_ionova=False).network()
        self.assertEqual(len(shorter.movements), 36)
        self.assertEqual(next(s.rate for s in shorter.sources if s.name == "B/prev"), 541)
        for j, cycle in zip(shorter.intersections, (75, 76, 57), strict=True):
            self.assertAlmostEqual(sum(t for _, t in j.phases), cycle)

    def test_interval_conversion_and_link_capacity(self):
        corridor = replace(self.corridor, period_s=1800)
        assumptions = Assumptions(space_per_vehicle_m=8)
        plans = split_cycles(corridor, self.survey.cycles_s,
                             crossing_speed_mps=assumptions.crossing_speed_mps)
        config = build_network(corridor, plans=plans, assumptions=assumptions)
        self.assertEqual(config.horizon_s, 1800)
        self.assertEqual(sum(s.rate for s in config.sources), 9306)
        self.assertEqual(next(s.capacity for s in config.segments if s.name == "G/prev"), 18)

    def test_invalid_csv_is_rejected_before_launch(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "intersections.csv").write_bytes((DATA / "intersections.csv").read_bytes())
            with (DATA / "traffic.csv").open(encoding="utf-8") as stream:
                header, *rows = csv.reader(stream)
            for invalid in [rows[:-1], rows + [rows[0]], [["X", *rows[0][1:]], *rows[1:]],
                            [[*rows[0][:2], "-1", *rows[0][3:]], *rows[1:]]]:
                with (path / "traffic.csv").open("w", newline="", encoding="utf-8") as stream:
                    csv.writer(stream).writerows([header, *invalid])
                with self.assertRaises(ValueError):
                    load_shakhty(directory=path)

    def test_invalid_references_and_cycles(self):
        first, *rest = self.corridor.turns
        with self.assertRaises(ValueError):
            replace(self.corridor, turns=(replace(first, to_arm="missing"), *rest))
        with self.assertRaises(ValueError):
            split_cycles(self.corridor, dict(self.survey.cycles_s, V=2), crossing_speed_mps=10)


class SimulationTests(unittest.TestCase):
    def test_passage_on_exact_horizon_is_outside_observation(self):
        config = load_shakhty().network(horizon_s=2)
        config = config.with_topology(links={
            link: replace(link, approach_length=8, speed=10)
            for link in config.segments if link.name == "A/s1"
        })
        result = simulate_traffic(seed=42, config=config,
                                  car_arrivals=[SourceArrival(time=0, source="A/s1")])
        self.assertEqual(result.visits[0].crossing_finished_at, 2)
        self.assertEqual(result.observation()["intersection_passages"]["A"], 0)
        self.assertEqual(result.summary()["intersection_passages"]["A"], 1)

    def test_control_trip_follows_all_four_links(self):
        config = load_shakhty().network(horizon_s=1)
        path = ["A/s1", "B/prev", "V/prev", "G/prev", "exit/G/next"]
        targets = dict(zip(path, path[1:]))

        def follow_path(car, link, movements):
            return [int(m.target.name == targets[link.name]) for m in movements]

        result = simulate_traffic(
            seed=1, config=config, movement_weights=follow_path,
            car_arrivals=[SourceArrival(time=t, source="A/s1") for t in (0, 1)],
        )
        car, = result.participants
        self.assertEqual([v.segment for v in result.visits] + [car.exit], path)
        self.assertEqual(result.observation()["arrived"], 0)
        self.assertEqual(result.states[-1].arrived, 1)
        for previous, following in zip(result.visits, result.visits[1:]):
            self.assertEqual(previous.crossing_started_at, following.reserved_at)
            self.assertEqual(previous.exited_at, following.entered_at)

    def test_cycles_preserve_arrivals_and_driven_paths(self):
        survey = load_shakhty()
        runs = []
        for webster in (False, True):
            config = survey.network(horizon_s=180, use_webster_cycles=webster)
            expected = survey.webster_cycles_s if webster else survey.cycles_s
            for j in config.intersections:
                self.assertAlmostEqual(sum(t for _, t in j.phases), expected[j.name])
            result = simulate_traffic(seed=42, config=config)
            paths = defaultdict(list)
            for v in result.visits:
                paths[v.participant_id].append(v.segment)
            runs.append([(c.id, c.appeared_at, paths[c.id], c.exit) for c in result.participants])
            window = result.summary()["observation"]
            self.assertEqual(window["created"], window["arrived"] + window["in_network"]
                             + window["external_waiting"])
            self.assertEqual(window["arrived"], sum(c.arrived_at < 180 for c in result.participants))
            self.assertEqual(sum(window["intersection_passages"].values()),
                             sum(v.crossing_finished_at < 180 for v in result.visits))
            self.assertTrue(all(c.appeared_at < 180 for c in result.participants))
            self.assertFalse(any(result.final_external_queues.values()))
            self.assertTrue(all(r.free_count + r.occupied_count + r.reserved_count == r.capacity
                                for r in result.monitoring))
            self.assertTrue(all(r["capacity"] == r["free_count"] and not r["pending_requests"]
                                for r in result.final_segments.values()))
        self.assertEqual(runs[0], runs[1])
