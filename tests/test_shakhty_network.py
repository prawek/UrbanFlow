import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from urbanflow import Fixed, SourceArrival, load_network, simulate_traffic
from urbanflow.corridor import movement_plans
from urbanflow.network_io import network_from_dict
from urbanflow.shakhty_network import OSM_FILE, build_document


ROOT = Path(__file__).resolve().parents[1]
NETWORK = ROOT / "network.json"


class ShakhtyNetworkTests(unittest.TestCase):
    def test_rebuild_from_snapshot(self):
        data = build_document(ROOT / OSM_FILE)
        self.assertEqual(data, json.loads(NETWORK.read_text(encoding="utf-8")))
        self.assertEqual([len(j["osm_nodes"]) for j in data["intersections"]], [1, 4, 4, 2])
        self.assertEqual(len({p["osm_node"] for p in data["pedestrian_crossings"]}), 22)
        self.assertEqual(data["crossings"], [])
        links = {s["name"]: s for s in data["segments"]}
        self.assertEqual(len(links), 15)
        self.assertEqual({name for name, s in links.items() if s["lanes_source"] ==
                          "phase_diagram_estimate"}, {"A/s1", "A/s2", "G/s1", "G/s2"})
        self.assertEqual([links[n]["capacity"] for n in ("B/prev", "V/prev", "G/prev")],
                         [216, 45, 40])
        self.assertEqual(links["V/s1"]["capacity"], 28)
        self.assertEqual([m["lane_group"] for m in data["movements"] if m["incoming"] == "V/s2"],
                         [[3], [2, 3], [1]])
        self.assertEqual(len(data["movements"]), 42)
        self.assertEqual([(m["survey_direction"], m["target"]) for m in data["movements"]
                          if m["incoming"] == "A/next"], [(5, "exit/A/s2"), (6, "exit/A/s1")])

    def test_changed_osm_requires_review(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "osm.json"
            for condition in ("oneway", "turn:lanes", "restriction", "exit", "internal"):
                with self.subTest(condition=condition):
                    osm = json.loads((ROOT / OSM_FILE).read_text(encoding="utf-8"))
                    ways = {w["id"]: w for w in osm["elements"] if w["type"] == "way"}
                    if condition == "restriction":
                        osm["elements"].append(dict(type="relation", id=1,
                            members=[dict(type="node", role="via", ref=472726986)]))
                    elif condition == "oneway":
                        ways[84724494]["tags"]["oneway"] = "yes"
                    elif condition == "exit":
                        ways[84085616]["tags"]["access"] = "no"
                    elif condition == "internal":
                        ways[404609806]["tags"]["access"] = "no"
                    else:
                        ways[378718425]["tags"]["turn:lanes"] = "left|through|through"
                    path.write_text(json.dumps(osm), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        build_document(path)

    def test_invalid_network_is_rejected(self):
        for entity, field, bad in [
            ("segments", "lanes", 0), ("segments", "free_flow_time_s", 999),
            ("movements", "target", "missing"), ("movements", "to_arm", "s2"),
            ("sources", "segment", "B/prev"),
            ("pedestrian_crossings", "junction", "X"), ("intersections", "name", "B"),
        ]:
            with self.subTest(field=field):
                data = json.loads(NETWORK.read_text(encoding="utf-8"))
                data[entity][0][field] = bad
                with self.assertRaises(ValueError):
                    network_from_dict(data)

    def test_driven_routes_both_ways(self):
        config = load_network(NETWORK)
        self.assertEqual(len(config.sources), 9)
        self.assertEqual(sum(s.rate for s in config.sources), 4653)
        for path in [
            ["A/s1", "B/prev", "V/prev", "G/prev", "exit/G/next"],
            ["G/next", "V/next", "B/next", "A/next", "exit/A/s2"],
        ]:
            targets = dict(zip(path, path[1:]))

            def follow_path(car, link, movements):
                return [int(m.target.name == targets[link.name]) for m in movements]

            result = simulate_traffic(
                seed=1, config=config, movement_weights=follow_path, controller=Fixed(),
                plans=movement_plans(config, max_vehicle_wait_s=90),
                car_arrivals=[SourceArrival(time=0, source=path[0])],
            )
            car, = result.participants
            self.assertEqual([v.segment for v in result.visits] + [car.exit], path)
            self.assertTrue(all(r.free_count + r.occupied_count + r.reserved_count == r.capacity
                                for r in result.monitoring))
            self.assertEqual(result.states[-1].arrived, 1)
