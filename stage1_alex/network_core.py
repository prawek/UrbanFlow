from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Iterable

import simpy


_EPS = 1e-9


@dataclass(frozen=True)
class RoadSegment:
    name: str
    length: float
    speed: float
    capacity: int

    def __post_init__(self):
        if not self.name or not all(math.isfinite(v) and v > 0 for v in (self.length, self.speed)):
            raise ValueError("У участка должны быть имя, положительная длина и скорость")
        if type(self.capacity) is not int or self.capacity < 1:
            raise ValueError("Вместимость участка должна быть положительным целым числом")

    @property
    def travel_time(self) -> float:
        return self.length / self.speed


@dataclass(frozen=True)
class SignalPlan:
    """Repeating exclusive green phases; offset is elapsed cycle time at t=0."""
    phases: tuple[tuple[str, float], ...]
    offset: float = 0.0

    def __post_init__(self):
        if not self.phases or any(not name or not math.isfinite(duration) or duration <= 0
                                  for name, duration in self.phases):
            raise ValueError("Светофору нужны именованные фазы положительной длительности")
        if not math.isfinite(self.offset):
            raise ValueError("Смещение светофора должно быть конечным")


@dataclass(frozen=True)
class IntersectionSpec:
    name: str
    crossing_times: dict[str, float]
    signal: SignalPlan

    def __post_init__(self):
        if not self.name or not self.crossing_times:
            raise ValueError("У перекрёстка должны быть имя и подходы")
        if any(not key or not math.isfinite(value) or value <= 0
               for key, value in self.crossing_times.items()):
            raise ValueError("Время проезда каждого подхода должно быть положительным")
        phases = {name for name, _ in self.signal.phases}
        if not set(self.crossing_times).issubset(phases):
            raise ValueError(f"План светофора {self.name} не обслуживает все подходы")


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
    crossing_starts: list[tuple[str, str, float]] = field(default_factory=list)
    crossing_finishes: list[tuple[str, float]] = field(default_factory=list)
    exited_at: float | None = None
    segment_history: list[str] = field(default_factory=list)
    signal_wait_by_intersection: dict[str, float] = field(default_factory=dict)
    capacity_wait_by_segment: dict[str, float] = field(default_factory=dict)
    conflict_wait_by_intersection: dict[str, float] = field(default_factory=dict)
    current_segment: str | None = None
    reserved_segment: str | None = None
    current_intersection: str | None = None
    state: str = "scheduled"
    appeared: bool = False

    @property
    def system_time(self) -> float | None:
        return None if self.exited_at is None else self.exited_at - self.appeared_at


class SignalController:
    """Independent repeating controller with explicit phase-change events."""
    def __init__(self, env: simpy.Environment, plan: SignalPlan):
        self.env, self.plan = env, plan
        self.cycle = sum(duration for _, duration in plan.phases)
        position = plan.offset % self.cycle
        self.index = 0
        while position >= self.plan.phases[self.index][1] - _EPS:
            position -= self.plan.phases[self.index][1]
            self.index = (self.index + 1) % len(self.plan.phases)
            if position < _EPS:
                position = 0.0
                break
        self.green = self.plan.phases[self.index][0]
        self.ends_at = float(env.now) + self.plan.phases[self.index][1] - position
        self.changed = env.event()
        self.transitions: list[tuple[float, str]] = [(float(env.now), self.green)]

    @property
    def phase_started_at(self) -> float:
        return self.transitions[-1][0]

    def allows(self, approach: str, duration: float) -> bool:
        return (self.green == approach
                and self.env.now + duration <= self.ends_at + _EPS)

    def run(self):
        while True:
            yield self.env.timeout(max(0.0, self.ends_at - self.env.now))
            self.index = (self.index + 1) % len(self.plan.phases)
            self.green = self.plan.phases[self.index][0]
            self.ends_at = float(self.env.now) + self.plan.phases[self.index][1]
            self.transitions.append((float(self.env.now), self.green))
            previous = self.changed
            self.changed = self.env.event()
            if not previous.triggered:
                previous.succeed(self.green)


class SegmentState:
    """Capacity token plus an auditable split of vehicles and reservations."""
    def __init__(self, env: simpy.Environment, spec: RoadSegment):
        self.spec = spec
        self.free = simpy.Container(env, init=spec.capacity, capacity=spec.capacity)
        self.occupants: set[str] = set()
        self.reservations: set[str] = set()
        self.peak_occupancy = 0
        self.history: list[tuple[float, int, int, int]] = []

    @property
    def occupancy(self) -> int:
        return self.spec.capacity - int(self.free.level)

    def _snapshot(self, now: float):
        occupied = self.occupancy
        self.peak_occupancy = max(self.peak_occupancy, occupied)
        assert 0 <= occupied <= self.spec.capacity
        assert occupied == len(self.occupants) + len(self.reservations)
        self.history.append((float(now), occupied, len(self.occupants), len(self.reservations)))

    def add_occupant(self, car_id: str, now: float):
        assert car_id not in self.occupants and car_id not in self.reservations
        self.occupants.add(car_id)
        self._snapshot(now)

    def add_reservation(self, car_id: str, now: float):
        assert car_id not in self.occupants and car_id not in self.reservations
        self.reservations.add(car_id)
        self._snapshot(now)

    def cancel_reservation(self, car_id: str, now: float):
        assert car_id in self.reservations
        self.reservations.remove(car_id)
        self.free.put(1)
        self._snapshot(now)

    def promote(self, car_id: str, now: float):
        assert car_id in self.reservations
        self.reservations.remove(car_id)
        self.occupants.add(car_id)
        self._snapshot(now)

    def release(self, car_id: str, now: float):
        assert car_id in self.occupants
        self.occupants.remove(car_id)
        self.free.put(1)
        self._snapshot(now)


class NetworkSimulation:
    """Road graph with FIFO approaches, single-car intersections, and reservations."""
    def __init__(self, segments: dict[str, RoadSegment], intersections: dict[str, IntersectionSpec],
                 demand: Iterable[DemandCar], *, label: str = "experiment",
                 closed_until: dict[str, float] | None = None):
        self._validate_config(segments, intersections)
        self.segments = dict(segments)
        self.intersections = dict(intersections)
        self.closed_until = dict(closed_until or {})
        if set(self.closed_until) - set(self.intersections):
            raise ValueError("Закрытие задано для неизвестного перекрёстка")
        if any(not math.isfinite(value) or value < 0 for value in self.closed_until.values()):
            raise ValueError("Время открытия должно быть конечным и неотрицательным")
        self.demand = tuple(sorted(demand, key=lambda car: car.appeared_at))
        self._validate_demand()
        self.label = label
        self.env = simpy.Environment()
        self.segment_states = {name: SegmentState(self.env, spec) for name, spec in self.segments.items()}
        # Compatibility view used by experiment scripts and tests.
        self.segment_free = {name: state.free for name, state in self.segment_states.items()}
        self.queues: dict[tuple[str, str], simpy.Store] = {}
        self.locks = {name: simpy.Resource(self.env, capacity=1) for name in self.intersections}
        self.signals = {name: SignalController(self.env, spec.signal)
                        for name, spec in self.intersections.items()}
        self.active_crossings = {name: 0 for name in self.intersections}
        self.peak_concurrent_crossings = {name: 0 for name in self.intersections}
        self.records: list[CarRecord] = []
        self._record_by_id: dict[str, CarRecord] = {}
        self._remaining = len(self.demand)
        self._done = self.env.event()
        self._started = False
        self._finished = False
        self.crossing_log: list[tuple[float, str, str, str, str]] = []
        self.cancelled_reservations: list[tuple[float, str, str]] = []

    @staticmethod
    def _validate_config(segments, intersections):
        if not segments or not intersections:
            raise ValueError("Сеть должна содержать дороги и перекрёстки")
        for key, segment in segments.items():
            if key != segment.name:
                raise ValueError("Ключ сегмента должен совпадать с его именем")
        for key, intersection in intersections.items():
            if key != intersection.name:
                raise ValueError("Ключ перекрёстка должен совпадать с его именем")

    def _validate_demand(self):
        for car in self.demand:
            if (not math.isfinite(car.appeared_at) or car.appeared_at < 0
                    or not car.source or not car.route_name or car.start_segment not in self.segments
                    or not car.steps):
                raise ValueError("Некорректная заявка автомобиля")
            for index, step in enumerate(car.steps):
                if step.intersection not in self.intersections:
                    raise ValueError(f"Неизвестный перекрёсток в маршруте: {step.intersection}")
                spec = self.intersections[step.intersection]
                if step.approach not in spec.crossing_times:
                    raise ValueError(f"Неизвестный подход {step.approach} на {step.intersection}")
                if index < len(car.steps) - 1 and step.next_segment is None:
                    raise ValueError("До последнего перекрёстка маршрут должен иметь следующий сегмент")
                if step.next_segment is not None and step.next_segment not in self.segments:
                    raise ValueError(f"Неизвестный следующий сегмент: {step.next_segment}")
            if car.steps[-1].next_segment is not None:
                raise ValueError("Последний шаг должен вести к свободному выходу")

    def _queue(self, intersection: str, approach: str) -> simpy.Store:
        key = (intersection, approach)
        if key not in self.queues:
            self.queues[key] = simpy.Store(self.env)
            self.env.process(self._approach_worker(*key))
        return self.queues[key]

    def _cancel_reserved(self, record: CarRecord, segment_name: str):
        self.segment_states[segment_name].cancel_reservation(record.id, self.env.now)
        record.reserved_segment = None
        self.cancelled_reservations.append((float(self.env.now), record.id, segment_name))

    def _reserve_receiving_segment(self, record: CarRecord, segment_name: str,
                                   controller: SignalController, approach: str,
                                   crossing: float) -> bool:
        """Cancel a pending Container.get if this approach loses green first."""
        state = self.segment_states[segment_name]
        started = float(self.env.now)
        request = state.free.get(1)
        if not request.triggered:
            changed = controller.changed
            result = yield request | changed
            record.capacity_wait_by_segment[segment_name] = (
                record.capacity_wait_by_segment.get(segment_name, 0.0)
                + float(self.env.now) - started
            )
            if not request.triggered:
                request.cancel()
                self.cancelled_reservations.append((float(self.env.now), record.id, segment_name))
                return False
        if not controller.allows(approach, crossing):
            # A release and phase change can be scheduled at the same instant.
            # Restore a token if SimPy granted the request in that race.
            if record.capacity_wait_by_segment.get(segment_name, 0.0) == 0.0 and self.env.now > started:
                record.capacity_wait_by_segment[segment_name] = float(self.env.now) - started
            state.free.put(1)
            self.cancelled_reservations.append((float(self.env.now), record.id, segment_name))
            return False
        state.add_reservation(record.id, self.env.now)
        record.reserved_segment = segment_name
        return True

    def _approach_worker(self, intersection: str, approach: str):
        spec = self.intersections[intersection]
        controller = self.signals[intersection]
        crossing = spec.crossing_times[approach]
        queue = self.queues[(intersection, approach)]
        while True:
            record, step_index = yield queue.get()
            step = self.demand_step(record.id, step_index)
            next_name = step.next_segment
            record.current_intersection = intersection
            while True:
                opening = self.closed_until.get(intersection, 0.0)
                if self.env.now < opening:
                    yield self.env.timeout(opening - self.env.now)
                    continue
                if not controller.allows(approach, crossing):
                    waiting = float(self.env.now)
                    changed = controller.changed
                    yield changed
                    record.signal_wait_by_intersection[intersection] = (
                        record.signal_wait_by_intersection.get(intersection, 0.0)
                        + float(self.env.now) - waiting
                    )
                    continue

                if next_name is not None:
                    reserved = yield from self._reserve_receiving_segment(
                        record, next_name, controller, approach, crossing,
                    )
                    if not reserved:
                        continue

                lock = self.locks[intersection]
                lock_started = float(self.env.now)
                lock_request = lock.request()
                if not lock_request.triggered:
                    changed = controller.changed
                    result = yield lock_request | changed
                    record.conflict_wait_by_intersection[intersection] = (
                        record.conflict_wait_by_intersection.get(intersection, 0.0)
                        + float(self.env.now) - lock_started
                    )
                    if not lock_request.triggered:
                        lock_request.cancel()
                        if next_name is not None:
                            self._cancel_reserved(record, next_name)
                        continue

                if not controller.allows(approach, crossing):
                    lock.release(lock_request)
                    if next_name is not None:
                        self._cancel_reserved(record, next_name)
                    continue

                source_segment = record.current_segment
                assert source_segment is not None
                self.active_crossings[intersection] += 1
                self.peak_concurrent_crossings[intersection] = max(
                    self.peak_concurrent_crossings[intersection],
                    self.active_crossings[intersection],
                )
                assert self.active_crossings[intersection] == 1
                record.state = "crossing"
                record.crossing_starts.append((intersection, approach, float(self.env.now)))
                self.crossing_log.append((float(self.env.now), intersection, approach, "start", record.id))
                yield self.env.timeout(crossing)
                self.crossing_log.append((float(self.env.now), intersection, approach, "finish", record.id))
                record.crossing_finishes.append((intersection, float(self.env.now)))
                self.active_crossings[intersection] -= 1
                lock.release(lock_request)
                self.segment_states[source_segment].release(record.id, self.env.now)
                record.current_segment = None
                if next_name is None:
                    record.state = "exited"
                    record.current_intersection = None
                    record.exited_at = float(self.env.now)
                    self._remaining -= 1
                    if self._remaining == 0 and not self._done.triggered:
                        self._done.succeed()
                    break

                self.segment_states[next_name].promote(record.id, self.env.now)
                record.current_segment = next_name
                record.reserved_segment = None
                record.segment_history.append(next_name)
                record.state = "on_segment"
                record.current_intersection = None
                self.env.process(self._travel_to_next_intersection(record, next_name, step_index + 1))
                break

    def _travel_to_next_intersection(self, record: CarRecord, segment_name: str, step_index: int):
        yield self.env.timeout(self.segments[segment_name].travel_time)
        step = self.demand_step(record.id, step_index)
        record.stop_line_arrivals.append((step.intersection, float(self.env.now)))
        record.state = "at_stop_line"
        record.current_intersection = step.intersection
        yield self._queue(step.intersection, step.approach).put((record, step_index))

    def demand_step(self, record_id: str, step_index: int) -> RouteStep:
        # Record ids are assigned in the same stable order as demand in run().
        return self._steps_by_id[record_id][step_index]

    def _vehicle(self, demand: DemandCar, record: CarRecord):
        delay = demand.appeared_at - self.env.now
        if delay > 0:
            yield self.env.timeout(delay)
        record.appeared = True
        record.state = "external_queue"
        state = self.segment_states[demand.start_segment]
        request = state.free.get(1)
        if not request.triggered:
            yield request
        record.admitted_at = float(self.env.now)
        record.current_segment = demand.start_segment
        record.segment_history.append(demand.start_segment)
        state.add_occupant(record.id, self.env.now)
        record.state = "on_segment"
        first = demand.steps[0]
        yield self.env.timeout(state.spec.travel_time)
        record.stop_line_arrivals.append((first.intersection, float(self.env.now)))
        record.current_intersection = first.intersection
        record.state = "at_stop_line"
        yield self._queue(first.intersection, first.approach).put((record, 0))

    def _start(self):
        if self._started:
            return
        self._started = True
        self.records = []
        self._steps_by_id = {}
        for controller in self.signals.values():
            self.env.process(controller.run())
        for index, demand in enumerate(self.demand, 1):
            record = CarRecord(
                f"{self.label}-{index:05d}", demand.source, demand.route_name, demand.appeared_at,
            )
            self.records.append(record)
            self._record_by_id[record.id] = record
            self._steps_by_id[record.id] = demand.steps
            self.env.process(self._vehicle(demand, record))
        if not self.demand:
            self._finished = True

    def run(self, *, until: float | None = None) -> list[CarRecord]:
        self._start()
        if self._finished:
            return self.records
        if until is not None:
            if not math.isfinite(until) or until < self.env.now:
                raise ValueError("Время частичного запуска должно быть не меньше текущего")
            if until > self.env.now:
                self.env.run(until=until)
            return self.records
        if self._remaining:
            self.env.run(until=self._done)
        self._finished = True
        return self.records

    def inventory(self) -> dict:
        appeared = [record for record in self.records if record.appeared]
        exited = [record for record in appeared if record.exited_at is not None]
        states: dict[str, int] = {}
        for record in appeared:
            states[record.state] = states.get(record.state, 0) + 1
        segment_occupancy = {name: state.occupancy for name, state in self.segment_states.items()}
        reserved = {name: len(state.reservations) for name, state in self.segment_states.items()}
        return {
            "created": len(appeared),
            "exited": len(exited),
            "in_system": len(appeared) - len(exited),
            "states": states,
            "segment_occupancy": segment_occupancy,
            "segment_reservations": reserved,
            "external_queue": states.get("external_queue", 0),
        }


def poisson_demand(rates_per_hour: dict[str, float], horizon: float,
                   source_seeds: dict[str, int], route_rng_seed: int,
                   route_selector, route_builder) -> list[DemandCar]:
    """Prebuild identical paired demand from independent seeded arrivals/routes."""
    if not math.isfinite(horizon) or horizon < 0:
        raise ValueError("Горизонт T должен быть конечным и неотрицательным")
    route_rng = random.Random(route_rng_seed)
    result: list[DemandCar] = []
    for source, rate in rates_per_hour.items():
        if not math.isfinite(rate) or rate < 0:
            raise ValueError("Интенсивность потока должна быть конечной и неотрицательной")
        if rate == 0:
            continue
        if source not in source_seeds:
            raise ValueError(f"Не задан seed источника {source}")
        arrival_rng = random.Random(source_seeds[source])
        time = 0.0
        while True:
            time += arrival_rng.expovariate(rate / 3600.0)
            if time >= horizon:
                break
            route_name, start_segment, steps = route_builder(
                source, route_selector(source, route_rng),
            )
            result.append(DemandCar(
                time, source, route_name, start_segment, tuple(steps),
            ))
    return sorted(result, key=lambda item: item.appeared_at)


def summarize(records: list[CarRecord]) -> dict[str, dict[str, float]]:
    result: dict[str, dict[str, float]] = {}
    for source in sorted({record.source for record in records}):
        values = [record.system_time for record in records
                  if record.source == source and record.system_time is not None]
        result[source] = {
            "count": float(len(values)),
            "mean_system_time": sum(values) / len(values) if values else 0.0,
        }
    values = [record.system_time for record in records if record.system_time is not None]
    result["ALL"] = {
        "count": float(len(values)),
        "mean_system_time": sum(values) / len(values) if values else 0.0,
    }
    return result
