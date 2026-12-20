"""Сборка четырёх перекрёстков из локального среза Overpass и таблиц обследования."""

import argparse
import json
from dataclasses import replace
from math import atan2, cos, degrees, floor, hypot, radians
from pathlib import Path
from statistics import mean

from .corridor import Assumptions
from .engine.network_config import SourceConfig
from .network_io import network_from_dict
from .shakhty import load_shakhty

OSM_FILE = Path("data/shakhty/osm.json")
# Входящие цепочки в порядке движения. Минус означает обратный порядок точек
# двусторонней линии. На раздельных проезжих частях берём разные OSM way.
APPROACHES = {
    "A/s1": (-66040350,), "A/s2": (-130794446,), "A/next": (84085598, 84724494),
    "B/prev": (-84724494, 84085600, 84085624), "B/next": (84085598,),
    "B/s1": (66040361,), "B/s2": (130794380,),
    "V/prev": (84085624,), "V/next": (84085622,),
    "V/s1": (-378718412, 98820495), "V/s2": (378718425,),
    "G/prev": (378718415,), "G/next": (84085622,),
    "G/s1": (84085611,), "G/s2": (355926372,),
}
EXIT_WAYS = {
    "exit/A/s1": 66040350, "exit/A/s2": 130794446,
    "exit/B/s1": 66040001, "exit/B/s2": 84085630,
    "exit/V/s1": 404609805, "exit/V/s2": 98820495,
    "exit/G/s1": 84085611, "exit/G/s2": 355926372, "exit/G/next": 84085616,
}
STREETS = {"A": "улица Ионова", "B": "улица Ленина",
           "V": "Советская улица", "G": "улица Шевченко"}
MAIN = "Комиссаровский переулок"
# Оценка по схемам фаз (рис. 1 и 4), где в OSM пропущено lanes.
ESTIMATED_LANES = {66040350: 2, 130794446: 2, 84085611: 2, 355926372: 2}


def _point(item):
    return item["lon"], item["lat"]


def _vector(start, end):
    """Местные восток и север в метрах для коротких отрезков в Шахтах."""
    return ((end[0] - start[0]) * 111320 * cos(radians((start[1] + end[1]) / 2)),
            (end[1] - start[1]) * 111180)


def _distance(start, end):
    return hypot(*_vector(start, end))


def _junctions(ways, nodes):
    def road_nodes(street):
        return {n for way in ways.values() if way["tags"]["name"] == street for n in way["nodes"]}

    main = road_nodes(MAIN)
    groups = {}
    for code, street in STREETS.items():
        ids = main & road_nodes(street)
        if not ids or any(nodes[n]["tags"]["highway"] != "traffic_signals" for n in ids):
            raise ValueError(f"{street} — проверьте светофорные узлы")
        groups[code] = ids
    return groups


def _lanes(way):
    tags = way["tags"]
    if "lanes" not in tags:
        return ESTIMATED_LANES[way["id"]], "phase_diagram_estimate"
    if tags.get("oneway") == "yes":
        return int(tags["lanes"]), "osm"
    if int(tags["lanes"]) % 2:
        raise ValueError(f"Нужно уточнить распределение полос на {way['id']}")
    return int(tags["lanes"]) // 2, "osm_equal_split"


def _trace(link, ways, groups):
    """От последней точки предыдущего узла до первой точки следующего."""
    chain = APPROACHES[link.name]
    edges = []
    for signed_id in chain:
        way = ways[abs(signed_id)]
        tags = way["tags"]
        if tags.get("oneway", "no") not in ("no", "yes") or (
                signed_id < 0 and tags.get("oneway") == "yes"):
            raise ValueError(f"{link.name} — неверное направление way {signed_id}")
        if any(tags.get(k) in ("no", "private") for k in ("access", "vehicle", "motor_vehicle")):
            raise ValueError(f"{link.name} — ограничен доступ на way {signed_id}")
        ids = way["nodes"] if signed_id > 0 else way["nodes"][::-1]
        if edges and ids[0] != edges[-1][1]:
            raise ValueError(f"{link.name} — разрыв между линиями OSM")
        edges.extend((a, b, way) for a, b in zip(ids, ids[1:]))
    start = 0
    if not isinstance(link.upstream, SourceConfig):
        upstream = groups[link.upstream.name]
        start = max(i for i, (a, _, _) in enumerate(edges) if a in upstream)
    target = groups[link.downstream.name]
    for i, (_, b, _) in enumerate(edges[start:], start):
        if b in target:
            return edges[start:i + 1]
    raise ValueError(f"{link.name} — линия не доходит до перекрёстка")


def _geometry(link, edges, points, assumptions):
    # Внешний подход отсекаем на заданном расстоянии от перекрёстка.
    external = isinstance(link.upstream, SourceConfig)
    coords = [points[edges[-1][1]]]
    length = lane_metres = 0
    speed = link.speed
    for a, b, way in reversed(edges):
        first, last = points[a], points[b]
        distance = _distance(first, last)
        if external and length + distance > link.approach_length:
            fraction = (link.approach_length - length) / distance
            first = tuple(y + fraction * (x - y) for x, y in zip(first, last))
            distance = link.approach_length - length
        coords.append(first)
        length += distance
        lane_metres += distance * _lanes(way)[0]
        if "maxspeed" in way["tags"]:
            speed = min(speed, int(way["tags"]["maxspeed"]) / 3.6)
        if external and length >= link.approach_length:
            break
    if external and length < link.approach_length - 1e-6:
        raise ValueError(f"{link.name} — не хватает геометрии внешнего подхода")
    # Для внутренних перегонов есть опубликованное расстояние между границами
    # пересечений. Осевая линия OSM задаёт пропорции участков разной полосности.
    capacity = floor(link.approach_length * lane_metres / length / assumptions.space_per_vehicle_m)
    lanes, evidence = _lanes(edges[-1][2])
    tags = edges[-1][2]["tags"]
    way_info = []
    for _, _, way in edges:
        if not way_info or way_info[-1]["id"] != way["id"]:
            way_info.append(dict(id=way["id"], reverse=-way["id"] in APPROACHES[link.name],
                                 oneway=way["tags"].get("oneway") == "yes", lanes=_lanes(way)[0]))
    return replace(link, capacity=capacity, speed=speed), dict(
        road_name=tags["name"], lanes=lanes, lanes_source=evidence,
        osm_ways=way_info,
        turn_lanes=tags.get("turn:lanes"), osm_length_m=round(length, 2),
        geometry=[[round(x, 7), round(y, 7)] for x, y in reversed(coords)],
    )


def _junction_edges(ways, groups, exits):
    """Проверяем проезд между светофорными точками до их объединения."""
    adjacent = {i: set() for ids in groups.values() for i in ids}
    departures = {}
    for way in ways.values():
        tags = way["tags"]
        if any(tags.get(k) in ("no", "private") for k in ("access", "vehicle", "motor_vehicle")):
            continue
        ids = way["nodes"]
        directions = {"yes": [ids], "no": [ids, ids[::-1]], "-1": [ids[::-1]]}
        for path in directions[tags.get("oneway", "no")]:
            for a, b in zip(path, path[1:]):
                if a not in adjacent:
                    continue
                if b in adjacent:
                    adjacent[a].add(b)
                else:
                    departures[way["id"], a] = b
    outgoing = {}
    for e in exits:
        way = EXIT_WAYS[e.name]
        candidates = [(a, departures[way, a]) for a in groups[e.junction.name]
                      if (way, a) in departures]
        if len(candidates) != 1:
            raise ValueError(f"{e.name} — проверьте выезд по way {way}")
        outgoing[e.name] = candidates[0]
    return adjacent, outgoing


def _check_path(start, end, group, adjacent):
    seen = {start}
    pending = [start]
    while pending:
        node = pending.pop()
        if node == end:
            return
        new = (adjacent[node] & group) - seen
        pending.extend(new)
        seen.update(new)
    raise ValueError(f"Нет пути внутри перекрёстка от {start} к {end}")


def _turn(incoming, outgoing, points):
    x, y = _vector(*(points[i] for i in incoming))
    u, v = _vector(*(points[i] for i in outgoing))
    angle = degrees(atan2(x * v - y * u, x * u + y * v))
    if abs(angle) < 45:
        return "through"
    if abs(angle) > 140:
        raise ValueError("Разворот отсутствует в обследовании")
    return "left" if angle > 0 else "right"


def build_document(osm_path=OSM_FILE):
    osm = json.loads(Path(osm_path).read_text(encoding="utf-8"))
    ways = {w["id"]: w for w in osm["elements"] if w["type"] == "way"}
    nodes = {n["id"]: n for n in osm["elements"] if n["type"] == "node"}
    groups = _junctions(ways, nodes)
    points = {n: _point(p) for w in ways.values()
              for n, p in zip(w["nodes"], w["geometry"], strict=True)}
    junction_ids = set.union(*groups.values())
    restrictions = []
    for rel in osm["elements"]:
        if rel["type"] != "relation":
            continue
        via = [m for m in rel["members"] if m["role"] == "via"]
        if not via or any(m["type"] != "node" or m["ref"] in junction_ids for m in via):
            raise ValueError(f"Проверьте ограничение OSM {rel['id']} перед сборкой")
        restrictions.append(rel["id"])

    survey = load_shakhty()
    assumptions = Assumptions()
    network = survey.network(assumptions=assumptions)
    adjacent, outgoing = _junction_edges(ways, groups, network.exits)
    updates, geometry, incoming = {}, {}, {}
    for link in network.segments:
        edges = _trace(link, ways, groups)
        incoming[link.name] = edges[-1][:2]
        if not isinstance(link.upstream, SourceConfig):
            outgoing[link.name] = edges[0][:2]
        updates[link], geometry[link.name] = _geometry(link, edges, points, assumptions)
    network = network.with_topology(links=updates)
    network.validate()
    data = network.parameters(seed=0)
    data.update(format="urbanflow.network.v1", crs="OGC:CRS84",
                space_per_vehicle_m=assumptions.space_per_vehicle_m,
                osm={k: osm[k] for k in ("as_of", "attribution", "license")},
                outside_restrictions=restrictions, pedestrian_crossings=[],
                exits=[dict(name=e.name, junction=e.junction.name, osm_way=EXIT_WAYS[e.name])
                       for e in network.exits],
                survey=survey.metadata())
    for row in data["intersections"]:
        name = row["name"]
        ids = sorted(groups[name])
        center = [round(mean(points[i][axis] for i in ids), 7) for axis in (0, 1)]
        row.update(street=STREETS[name], osm_nodes=ids, coordinates=center, has_traffic_signal=True)
        row["departures"] = {m.to_arm: m.target.name for m in network.movements
                             if m.incoming.downstream.name == name}
        for node in nodes.values():
            if node["tags"]["highway"] == "crossing" and _distance(center, _point(node)) < 40:
                data["pedestrian_crossings"].append(dict(junction=name, osm_node=node["id"],
                                                         coordinates=list(_point(node))))
    for row, link in zip(data["segments"], network.segments, strict=True):
        row.update(geometry[link.name], free_flow_time_s=link.travel_time,
                   upstream_type="source" if isinstance(link.upstream, SourceConfig) else "junction")

    numbers = dict.fromkeys(groups, 0)
    for row, move in zip(data["movements"], network.movements, strict=True):
        junction = move.incoming.downstream.name
        numbers[junction] += 1
        entry = geometry[row["incoming"]]
        arrival, departure = incoming[row["incoming"]], outgoing[row["target"]]
        _check_path(arrival[1], departure[0], groups[junction], adjacent)
        turn = _turn(arrival, departure, points)
        expected = (("right", "through", "through", "left", "right", "left") if junction == "A"
                    else ("right", "through", "left") * 4)
        if turn != expected[numbers[junction] - 1]:
            raise ValueError(f"{junction}/{numbers[junction]} — манёвр расходится с картограммой")
        row.update(type=turn, survey_direction=numbers[junction])
        if entry["turn_lanes"]:
            if len(entry["turn_lanes"].split("|")) != entry["lanes"]:
                raise ValueError(f"Проверьте число полос для {move.incoming.name}")
            row["lane_group"] = [i for i, lane in enumerate(entry["turn_lanes"].split("|"), 1)
                                 if turn in lane.split(";")]
            if not row["lane_group"]:
                raise ValueError(f"Проверьте turn:lanes для {move.incoming.name}")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--osm", type=Path, default=OSM_FILE)
    parser.add_argument("--output", type=Path, default=Path("network.json"))
    args = parser.parse_args()
    data = build_document(args.osm)
    network_from_dict(data)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
