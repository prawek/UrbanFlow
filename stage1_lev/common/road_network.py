"""Дорожная сеть: сборка графа, создание участников и завершение симуляции."""

from collections import defaultdict
from random import Random

import simpy

from .data import NetworkVehicle, validate_number
from .flows import SourceArrival, source
from .monitoring import NetworkResult, NetworkState
from .network_config import ExitConfig
from .roads import NetworkIntersection, RoadSegment


class RoadSimulation:
    """Общий жизненный цикл: регистрация, остановка источников и полный слив."""

    def __init__(self, result):
        self.env = simpy.Environment()
        self.result = result
        self.active_count = 0
        self.has_sources_finished = False
        self.done = self.env.event()

    def register(self, participant):
        self.result.participants.append(participant)
        self.result.record(self.env.now, participant.id, participant.kind, "appeared")
        self.active_count += 1

    def finish(self, participant):
        participant.current_segment = None
        participant.reserved_segment = None
        participant.arrived_at = float(self.env.now)
        self.result.record(self.env.now, participant.id, participant.kind, "arrived")
        self.active_count -= 1
        self.finish_if_empty()

    def finish_if_empty(self):
        if self.has_sources_finished and self.active_count == 0 and not self.done.triggered:
            self.done.succeed()

    def run(self, sources):
        self.env.run(until=self.env.all_of(sources))
        self.has_sources_finished = True
        self.finish_if_empty()
        self.env.run(until=self.done)
        self.result.finished_at = float(self.env.now)
        self.result.capture_final_segments(self.road_segments)
        return self.result


def _choose_weighted(choices, weights, rng):
    if len(choices) == 1:
        return choices[0]
    return rng.choices(choices, weights=weights, k=1)[0]


class TrafficNetwork(RoadSimulation):
    """Граф с несколькими входами, слияниями и очередями по подходам."""

    def __init__(self, seed, config, *, exercise=None, release_blocked_until=None,
                 movement_weights=None):
        config.validate()
        super().__init__(NetworkResult(
            exercise=exercise, seed=seed, parameters=[config.parameters(seed)],
        ))
        self.config = config
        self.movement_weights = movement_weights
        self.sources = {source.name: source for source in config.sources}
        self.movement_rng = Random(seed + config.movement_seed)
        self.movements = defaultdict(list)
        for movement in config.movements:
            if movement.probability > 0:
                self.movements[movement.incoming].append(movement)
        self.counts = {name: 0 for name in self.sources}
        self.completed_count = 0
        self.roads = {link: RoadSegment(self.env, self.result, link, lanes=("inbound",))
                      for link in config.segments}
        self.segments = {link.name: road for link, road in self.roads.items()}
        self.road_segments = list(self.roads.values())
        self.entry_roads = {link.upstream: road for link, road in self.roads.items()
                            if link.upstream in config.sources}
        approaches = defaultdict(dict)
        for link, road in self.roads.items():
            approaches[link.downstream][link.downstream_side] = road
        self.external_queues = {name: simpy.Store(self.env) for name in self.sources}
        self.source_arrived = {name: self.env.event() for name in self.sources}
        closures = release_blocked_until or {}
        if set(closures) - {junction.name for junction in config.intersections}:
            raise ValueError("Запрет задан для неизвестного перекрёстка")
        self.intersections = {
            junction.name: NetworkIntersection(
                self.env, self.result, junction, approaches[junction], finish=self.finish,
                destination=self.destination,
                release_blocked_until=closures.get(junction.name, 0),
            ) for junction in config.intersections
        }
        self.result.closures = {
            name: {"release_blocked_until": value} for name, value in closures.items()
        }
        for segment in self.road_segments:
            segment.snapshot()
        for intersection in self.intersections.values():
            intersection.start()
        for name in self.sources:
            self.env.process(self.admit_source(name))
        self.snapshot()

    def spawn_car(self, source):
        self.counts[source] += 1
        car = NetworkVehicle(
            f"{source}-{self.counts[source]}", "car", float(self.env.now), source=source,
            # Привязка RNG к машине сохраняет выбор при изменении порядка проезда.
            movement_rng=Random(self.movement_rng.getrandbits(128)),
        )
        self.register(car)
        self.external_queues[source].put(car)
        self.result.record(self.env.now, car.id, "car", f"external_queued:{source}")
        previous = self.source_arrived[source]
        self.source_arrived[source] = self.env.event()
        previous.succeed()
        self.snapshot()
        return car

    def admit_source(self, source):
        queue = self.external_queues[source]
        road = self.entry_roads[self.sources[source]]
        while True:
            while not queue.items:
                yield self.source_arrived[source]
            car = queue.items[0]
            yield road.free_slots.get(1)
            queue.get()
            car.admitted_at = float(self.env.now)
            self.result.record(self.env.now, car.id, "car", "admitted")
            road.enter(car)
            self.env.process(road.approach(car, "inbound"))
            self.snapshot()

    def destination(self, car, road):
        """Выбирает следующий участок или выход один раз, до ожидания допуска."""
        link = road.config
        car.free_flow_time += road.travel_time + link.downstream.travel_time
        movements = self.movements[link]
        weights = None
        if self.movement_weights is not None:
            weights = self.movement_weights(car, link, tuple(movements))
        if weights is None:
            weights = [movement.probability for movement in movements]
        else:
            weights = tuple(weights)
            if len(weights) != len(movements):
                raise ValueError("На каждый разрешённый манёвр нужен один вес")
            for weight in weights:
                validate_number("Вес манёвра", weight, allow_zero=True)
            if not any(weights):
                raise ValueError("Хотя бы один разрешённый манёвр должен иметь положительный вес")
        target = _choose_weighted(movements, weights, car.movement_rng).target
        return target if isinstance(target, ExitConfig) else self.roads[target]

    def finish(self, car, exit):
        car.exit = exit.name
        super().finish(car)
        self.completed_count += 1
        self.snapshot()

    def snapshot(self):
        external = sum(len(queue.items) for queue in self.external_queues.values())
        self.result.states.append(NetworkState(
            float(self.env.now), len(self.result.participants), self.completed_count,
            self.active_count - external, external,
        ))

    def run(self, sources):
        result = super().run([*sources, self.env.timeout(max(0, self.config.horizon_s - self.env.now))])
        result.final_external_queues = {name: len(queue.items)
                                        for name, queue in self.external_queues.items()}
        return result


def simulate_traffic(seed, config, *, exercise=None, car_arrivals=None, release_blocked_until=None,
                     movement_weights=None):
    """Запускает независимые источники или воспроизводит SourceArrival до horizon_s.

    Если передана функция movement_weights(car, link, movements), её вызывают
    один раз при выборе на стоп-линии. Она может вернуть веса по порядку
    доступных манёвров или None, чтобы использовать вероятности конфигурации.
    """
    network = TrafficNetwork(seed, config, exercise=exercise,
                             release_blocked_until=release_blocked_until,
                             movement_weights=movement_weights)
    prepared = None
    if car_arrivals is not None:
        arrivals = list(car_arrivals)
        if any(not isinstance(arrival, SourceArrival) or arrival.source not in network.sources
               for arrival in arrivals):
            raise ValueError("Расписание должно содержать SourceArrival с известными источниками")
        prepared = {entry.name: [] for entry in config.sources}
        for arrival in sorted(arrivals, key=lambda entry: entry.time):
            if arrival.time < config.horizon_s:
                prepared[arrival.source].append(arrival)

    sources = [network.env.process(source(
        network.env, entry.rate, config.horizon_s, Random(seed + entry.seed),
        None if prepared is None else prepared[entry.name],
        spawn=lambda _, name=entry.name: network.spawn_car(name),
    )) for entry in config.sources]
    return network.run(sources)
