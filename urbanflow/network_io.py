"""Загрузка сети из JSON без обращения к OSM и городским таблицам."""

import json
from math import isclose
from pathlib import Path

from .engine.network_config import (
    CrossingConfig, ExitConfig, JunctionConfig, LinkConfig, MovementConfig, NetworkConfig, SourceConfig,
)


def load_network(path) -> NetworkConfig:
    """Разрешает имена объектов, проверяет связи и вероятности до создания SimPy."""
    return network_from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def network_from_dict(data) -> NetworkConfig:
    """Загружает уже прочитанный документ, включая проверку производных полей."""
    try:
        if data["format"] != "urbanflow.network.v1":
            raise ValueError("Неизвестный формат сети")
        network = _resolve(data)
        network.validate()
        return network
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"Ошибка поля или ссылки в сети: {error}") from error


def _index(objects):
    index = {}
    for obj in objects:
        if not isinstance(obj.name, str) or not obj.name.strip() or obj.name in index:
            raise ValueError(f"Неверное или повторное имя: {obj.name}")
        index[obj.name] = obj
    return index


def _resolve(data):
    nodes = _index(JunctionConfig(
        name=row["name"], length=row["length"], speed=row["speed"],
        phases=tuple((name, duration) for name, duration in row["phases"]),
        initial_phase=row.get("initial_phase", 0), initial_elapsed=row.get("initial_elapsed", 0),
        non_vehicle_phases=tuple(row.get("non_vehicle_phases", ())),
    ) for row in data["intersections"])
    sources = _index(SourceConfig(name=row["name"], rate=row["rate"], seed=row["seed"])
                     for row in data["sources"])
    origins = {"junction": nodes, "source": sources}
    links = _index(LinkConfig(
        name=row["name"], approach_length=row["approach_length"], speed=row["speed"],
        capacity=row["capacity"], upstream=origins[row["upstream_type"]][row["upstream"]],
        downstream=nodes[row["downstream"]], downstream_side=row["downstream_side"],
    ) for row in data["segments"])
    exits = _index(ExitConfig(name=row["name"], junction=nodes[row["junction"]])
                   for row in data["exits"])
    for row in data["segments"]:
        link = links[row["name"]]
        if type(row["lanes"]) is not int or row["lanes"] < 1:
            raise ValueError(f"{link.name} — неверное число полос")
        link.validate()
        if not isclose(link.travel_time, row["free_flow_time_s"]):
            raise ValueError(f"{link.name} — проверьте длину, скорость и время движения")
    for row in data["sources"]:
        if links[row["segment"]].upstream is not sources[row["name"]]:
            raise ValueError("Источник не соответствует участку")
    for row in data["intersections"]:
        node = nodes[row["name"]]
        approaches = {s.downstream_side: s.name for s in links.values() if s.downstream is node}
        if row["approaches"] != approaches or set(row["exits"]) != {
                e.name for e in exits.values() if e.junction is node}:
            raise ValueError(f"{node.name} — проверьте подходы и выходы")
    for point in data.get("pedestrian_crossings", []):
        if point["junction"] not in nodes:
            raise ValueError("Переход ссылается на неизвестный перекрёсток")
    targets = {"segment": links, "exit": exits}
    movements = tuple(MovementConfig(
        incoming=links[row["incoming"]], target=targets[row["target_type"]][row["target"]],
        probability=row["probability"], saturation_vph=row["saturation_vph"], to_arm=row["to_arm"],
    ) for row in data["movements"])
    departures = {row["name"]: row["departures"] for row in data["intersections"]}
    for move in movements:
        junction = move.incoming.downstream.name
        if (move.to_arm == move.incoming.downstream_side or
                departures[junction][move.to_arm] != move.target.name):
            raise ValueError(f"{move.incoming.name} — проверьте направление выезда")
    crossings = tuple(CrossingConfig(**{**row, "junction": nodes[row["junction"]]})
                      for row in data["crossings"])
    return NetworkConfig(
        intersections=tuple(nodes.values()), segments=tuple(links.values()),
        sources=tuple(sources.values()), exits=tuple(exits.values()), movements=movements,
        crossings=crossings, horizon_s=data["horizon_s"], movement_seed=data["movement_seed"],
    )
