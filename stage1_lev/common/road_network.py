"""Дорожная сеть: сборка графа, создание участников и завершение симуляции."""

from collections import defaultdict
from dataclasses import asdict
from random import Random

import simpy

from .data import CorridorParticipant, NetworkVehicle
from .flows import source
from .monitoring import CorridorResult, NetworkResult, NetworkState
from .network_config import ExitConfig, RouteArrival
from .roads import Intersection, NetworkIntersection, RoadSegment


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


class RoadNetwork(RoadSimulation):
    """Разветвлённая сеть с очередями по направлениям и пешеходными фазами."""

    def __init__(self, seed, config, *, exercise=None, release_blocked_until=None):
        if config.incoming.capacity is not None:
            raise ValueError("Вместимость входного участка не ограничена")
        super().__init__(CorridorResult(exercise=exercise, seed=seed))
        self.counts = {"car": 0, "pedestrian": 0}
        self.intersections = []
        self.by_name = {}
        closures = release_blocked_until or {}

        def build(intersection_config):
            name = intersection_config.incoming.name
            if name in self.by_name:
                if self.by_name[name].config is intersection_config:
                    return self.by_name[name]
                raise ValueError("Имена участков должны различаться")
            intersection = Intersection(
                self.env, self.result, intersection_config,
                rng=Random(seed + 2 + len(self.intersections)), finish=self.finish,
                release_blocked_until=closures.get(name, 0),
            )
            self.by_name[name] = intersection
            self.intersections.append(intersection)
            for direction, receiver_config in intersection_config.outgoing.items():
                intersection.outgoing[direction] = build(receiver_config)
            return intersection

        self.central = build(config)
        if set(closures) - self.by_name.keys():
            raise ValueError("Запрет задан для неизвестного перекрёстка")
        for intersection in self.intersections:
            intersection.start()
            parameters = asdict(intersection.config.incoming)
            parameters["phases"] = [list(phase) for phase in intersection.config.phases_duration]
            parameters["car_phases"] = {
                direction.value: phase for direction, phase in intersection.config.car_phases.items()
            }
            parameters["left_probability"] = intersection.config.left_probability
            parameters["right_probability"] = intersection.config.right_probability
            parameters["pedestrian_crossing_time"] = intersection.config.pedestrian_crossing_time
            parameters["outgoing"] = {
                direction.value: receiver.incoming.name
                for direction, receiver in intersection.outgoing.items()
            }
            self.result.parameters.append(parameters)
        self.result.closures = {
            name: {"release_blocked_until": value} for name, value in closures.items()
        }
        self.road_segments = [intersection.incoming for intersection in self.intersections]

    def prefill(self, intersection, count, *, entry_direction=None):
        road = intersection.incoming
        if (type(count) is not int or count < 0
                or road.capacity is None or count > road.free_slots.level):
            raise ValueError("Предзаполнение должно быть целым числом в пределах свободных мест")
        for number in range(1, count + 1):
            road.free_slots.get(1)
            car = CorridorParticipant(
                f"initial-{road.name}-{number}", "car", float(self.env.now),
                entry_direction=entry_direction, is_initial=True,
            )
            self.register(car)
            intersection.enter(car, at_stop=True)

    def spawn_car(self, direction=None, *, at_stop=False):
        self.counts["car"] += 1
        car = CorridorParticipant(f"car-{self.counts['car']}", "car", float(self.env.now))
        self.register(car)
        self.central.enter(car, direction=direction, at_stop=at_stop)

    def spawn_pedestrian(self):
        self.counts["pedestrian"] += 1
        pedestrian = CorridorParticipant(
            f"pedestrian-{self.counts['pedestrian']}", "pedestrian", float(self.env.now), velocity=1.4,
        )
        self.register(pedestrian)
        self.central.enqueue_pedestrian(pedestrian)


class TrafficNetwork(RoadSimulation):
    """Граф с несколькими входами, слияниями и очередями по подходам."""

    def __init__(self, seed, config, *, exercise=None, release_blocked_until=None):
        config.validate()
        super().__init__(NetworkResult(
            exercise=exercise, seed=seed, parameters=[config.parameters(seed)],
        ))
        self.config = config
        self.routes = {route.name: route for route in config.routes}
        self.free_flow_times = {
            route.name: sum(link.travel_time + link.downstream.travel_time for link in route.segments)
            for route in config.routes
        }
        self.sources = {source.name: source for source in config.sources}
        self.route_rng = Random(seed + config.route_seed)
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

    @staticmethod
    def choose(choices, rng):
        if len(choices) == 1:
            return choices[0]
        value = rng.random()
        cumulative = 0.0
        for choice in choices:
            cumulative += choice.probability
            if value < cumulative:
                return choice
        return choices[-1]

    def spawn_car(self, source, route=None):
        entry = self.sources[source]
        if route is None and self.routes:
            choices = [option for option in self.routes.values()
                       if option.source is entry and option.probability > 0]
            route = self.choose(choices, self.route_rng).name
        plan = self.routes.get(route)
        if route is not None and (plan is None or plan.source is not entry):
            raise ValueError("Маршрут не принадлежит источнику")
        self.counts[source] += 1
        car = NetworkVehicle(
            f"{source}-{self.counts[source]}", "car", float(self.env.now), source=source,
            route=route, free_flow_time=self.free_flow_times.get(route, 0.0),
            path=tuple(self.roads[link] for link in plan.segments) if plan else (),
            # Порядок обслуживания зависит от сигналов, порядок создания стабилен.
            movement_rng=Random(self.route_rng.getrandbits(128)) if plan is None else None,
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
        if car.route is not None:
            target = car.next_segment
            return target if target is not None else self.routes[car.route].exit
        link = road.config
        car.free_flow_time += road.travel_time + link.downstream.travel_time
        target = self.choose(self.movements[link], car.movement_rng).target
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


def simulate_traffic(seed, config, *, exercise=None, car_arrivals=None, release_blocked_until=None):
    """Запускает независимые источники или воспроизводит расписание до horizon_s."""
    network = TrafficNetwork(seed, config, exercise=exercise,
                             release_blocked_until=release_blocked_until)
    prepared = None
    if car_arrivals is not None:
        arrivals = list(car_arrivals)
        if any(not isinstance(arrival, RouteArrival) or arrival.route not in network.routes
               for arrival in arrivals):
            raise ValueError("Расписание должно содержать RouteArrival с известными маршрутами")
        prepared = {entry.name: [] for entry in config.sources}
        for arrival in sorted(arrivals, key=lambda entry: entry.time):
            if arrival.time < config.horizon_s:
                prepared[network.routes[arrival.route].source.name].append(arrival)

    sources = [network.env.process(source(
        network.env, entry.rate, config.horizon_s, Random(seed + entry.seed),
        None if prepared is None else prepared[entry.name],
        spawn=lambda arrival, name=entry.name: network.spawn_car(
            name, arrival.route if arrival is not None else None,
        ),
    )) for entry in config.sources]
    return network.run(sources)
