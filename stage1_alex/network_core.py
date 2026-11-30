"""Общее ядро моделей дорожных сетей для 8 и 8b."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Iterable

import simpy


@dataclass(frozen=True)
class RoadSegment:
    name: str
    length: float
    speed: float
    capacity: int

    def __post_init__(self):
        if not self.name or not all(math.isfinite(x) and x > 0 for x in (self.length, self.speed)):
            raise ValueError("Участок должен иметь имя, положительную длину и скорость")
        if type(self.capacity) is not int or self.capacity <= 0:
            raise ValueError("Вместимость участка должна быть положительным целым числом")

    @property
    def travel_time(self) -> float:
        return self.length / self.speed


@dataclass(frozen=True)
class SignalPlan:
    """Циклический план: (название разрешённого подхода, длительность), offset — сдвиг цикла."""
    phases: tuple[tuple[str, float], ...]
    offset: float = 0.0

    def __post_init__(self):
        if not self.phases or any(not name or not math.isfinite(duration) or duration <= 0 for name, duration in self.phases):
            raise ValueError("Фазы светофора должны иметь имя и положительную длительность")
        if not math.isfinite(self.offset):
            raise ValueError("Смещение светофора должно быть конечным")


@dataclass(frozen=True)
class IntersectionSpec:
    name: str
    crossing_times: dict[str, float]
    signal: SignalPlan

    def __post_init__(self):
        if not self.name or not self.crossing_times:
            raise ValueError("У перекрёстка должны быть имя и времена проезда подходов")
        if any(not math.isfinite(t) or t <= 0 for t in self.crossing_times.values()):
            raise ValueError("Время проезда перекрёстка должно быть положительным")


@dataclass(frozen=True)
class RouteStep:
    intersection: str
    approach: str
    next_segment: str | None


@dataclass(frozen=True)
class DemandCar:
    appeared_at: float
    source: str
    route_name: str
    start_segment: str
    steps: tuple[RouteStep, ...]


@dataclass
class CarRecord:
    id: str
    source: str
    route: str
    appeared_at: float
    admitted_at: float | None = None
    stop_line_arrivals: list[tuple[str, float]] = field(default_factory=list)
    exited_at: float | None = None
    segment_history: list[str] = field(default_factory=list)

    @property
    def system_time(self) -> float | None:
        return None if self.exited_at is None else self.exited_at - self.appeared_at


class SignalController:
    def __init__(self, env: simpy.Environment, spec: SignalPlan):
        self.env, self.spec = env, spec
        self.cycle = sum(duration for _, duration in spec.phases)
        position = spec.offset % self.cycle
        self.index = 0
        while position >= spec.phases[self.index][1]:
            position -= spec.phases[self.index][1]
            self.index = (self.index + 1) % len(spec.phases)
        self.elapsed = position
        self.green = spec.phases[self.index][0]
        self.ends_at = float(env.now) + spec.phases[self.index][1] - position
        self.changed = env.event()

    def run(self):
        while True:
            yield self.env.timeout(self.ends_at - self.env.now)
            self.index = (self.index + 1) % len(self.spec.phases)
            self.green = self.spec.phases[self.index][0]
            self.ends_at = float(self.env.now) + self.spec.phases[self.index][1]
            old = self.changed
            self.changed = self.env.event()
            if not old.triggered:
                old.succeed(self.green)


class NetworkSimulation:
    """Общая сеть с FIFO по подходам, локальными сигналами и резервированием сегментов."""
    def __init__(self, segments: dict[str, RoadSegment], intersections: dict[str, IntersectionSpec],
                 demand: Iterable[DemandCar], *, label: str = "experiment"):
        self.segments = segments
        self.intersections = intersections
        self.demand = tuple(sorted(demand, key=lambda car: car.appeared_at))
        self.label = label
        self.env = simpy.Environment()
        self.segment_free = {name: simpy.Container(self.env, init=seg.capacity, capacity=seg.capacity)
                             for name, seg in segments.items()}
        self.queues: dict[tuple[str, str], simpy.Store] = {}
        self.locks = {name: simpy.Resource(self.env, capacity=1) for name in intersections}
        self.signals = {name: SignalController(self.env, spec.signal) for name, spec in intersections.items()}
        self.records: list[CarRecord] = []
        self._counter = 0
        self._remaining = len(self.demand)
        self._done = self.env.event()

    def _queue(self, intersection: str, approach: str) -> simpy.Store:
        key = (intersection, approach)
        if key not in self.queues:
            self.queues[key] = simpy.Store(self.env)
            self.env.process(self._approach_worker(*key))
        return self.queues[key]

    def _approach_worker(self, intersection: str, approach: str):
        spec = self.intersections[intersection]
        controller = self.signals[intersection]
        queue = self.queues[(intersection, approach)]
        crossing = spec.crossing_times[approach]
        while True:
            car, step_index, current_segment = yield queue.get()
            next_name = car.steps[step_index].next_segment
            reserved = False
            while True:
                # Сначала проверяем сигнал и возможность завершить проезд в текущую фазу.
                if controller.green != approach or self.env.now + crossing > controller.ends_at + 1e-9:
                    yield controller.changed
                    continue
                if next_name is not None:
                    yield self.segment_free[next_name].get(1)
                    reserved = True
                request = self.locks[intersection].request()
                yield request
                if controller.green != approach or self.env.now + crossing > controller.ends_at + 1e-9:
                    self.locks[intersection].release(request)
                    if reserved:
                        yield self.segment_free[next_name].put(1)
                        reserved = False
                    # Wait for the next controller transition, not for an obsolete event.
                    event = controller.changed
                    yield event
                    continue
                break
            yield self.env.timeout(crossing)
            self.locks[intersection].release(request)
            # Текущий сегмент занят до полного выезда с перекрёстка.
            yield self.segment_free[current_segment].put(1)
            if next_name is None:
                car.exited_at = float(self.env.now)
                self._mark_finished()
                continue
            car.segment_history.append(next_name)
            next_step_index = step_index + 1
            if next_step_index >= len(car.steps):
                # Конечный сегмент после последнего перекрёстка считается свободным выходом.
                yield self.segment_free[next_name].put(1)
                car.exited_at = float(self.env.now)
                self._mark_finished()
                continue
            next_step = car.steps[next_step_index]
            yield self.env.timeout(self.segments[next_name].travel_time)
            car.stop_line_arrivals.append((next_step.intersection, float(self.env.now)))
            yield self._queue(next_step.intersection, next_step.approach).put((car, next_step_index, next_name))

    def _mark_finished(self):
        self._remaining -= 1
        if self._remaining == 0 and not self._done.triggered:
            self._done.succeed()

    def _vehicle(self, demand: DemandCar, record: CarRecord):
        yield self.env.timeout(demand.appeared_at - self.env.now)
        # Внешняя FIFO-очередь: автомобиль уже создан, ожидание допуска входит в system_time.
        yield self.segment_free[demand.start_segment].get(1)
        record.admitted_at = float(self.env.now)
        record.segment_history.append(demand.start_segment)
        first = demand.steps[0]
        yield self.env.timeout(self.segments[demand.start_segment].travel_time)
        record.stop_line_arrivals.append((first.intersection, float(self.env.now)))
        yield self._queue(first.intersection, first.approach).put((record, 0, demand.start_segment))

    def run(self) -> list[CarRecord]:
        for controller in self.signals.values():
            self.env.process(controller.run())
        for demand in self.demand:
            self._counter += 1
            record = CarRecord(f"{self.label}-{self._counter:05d}", demand.source, demand.route_name, demand.appeared_at)
            self.records.append(record)
            self.env.process(self._vehicle(demand, record))
        if self.records:
            self.env.run(until=self._done)
        return self.records


def poisson_demand(rates_per_hour: dict[str, float], horizon: float, source_seeds: dict[str, int],
                   route_rng_seed: int, route_selector, route_builder) -> list[DemandCar]:
    """Генерирует спрос заранее: парные эксперименты получают идентичные появления и маршруты."""
    if horizon <= 0 or not math.isfinite(horizon):
        raise ValueError("Горизонт T должен быть конечным и положительным")
    rng_routes = random.Random(route_rng_seed)
    result: list[DemandCar] = []
    for source, rate in rates_per_hour.items():
        if rate < 0 or not math.isfinite(rate):
            raise ValueError("Интенсивность потока должна быть конечной и неотрицательной")
        if rate == 0:
            continue
        rng = random.Random(source_seeds[source])
        t = 0.0
        while True:
            t += rng.expovariate(rate / 3600.0)
            if t >= horizon:
                break
            route_name, start_segment, steps = route_builder(source, route_selector(source, rng_routes))
            result.append(DemandCar(t, source, route_name, start_segment, tuple(steps)))
    return sorted(result, key=lambda item: item.appeared_at)


def summarize(records: list[CarRecord]) -> dict[str, dict[str, float]]:
    result = {}
    for source in sorted({record.source for record in records}):
        values = [record.system_time for record in records if record.source == source and record.system_time is not None]
        result[source] = {"count": float(len(values)), "mean_system_time": sum(values) / len(values) if values else 0.0}
    values = [record.system_time for record in records if record.system_time is not None]
    result["ALL"] = {"count": float(len(values)), "mean_system_time": sum(values) / len(values) if values else 0.0}
    return result
