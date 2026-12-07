"""Заполненный downstream-участок блокирует выпуск перед переходом."""
from __future__ import annotations
import math
import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable

import simpy


class Kind(str, Enum):
    CAR = "car"
    PEDESTRIAN = "pedestrian"


class LightPhase(str, Enum):
    VEHICLES = "vehicles"
    PEDESTRIANS = "pedestrians"


@dataclass(eq=False)
class RoadSegment:
    """Участок дороги A или B с явной связью со следующим участком."""

    env: simpy.Environment
    name: str
    capacity: int | None
    next_segment: RoadSegment | None = None
    vehicles: list[Participant] = field(default_factory=list)
    free_places: simpy.Container | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        if self.capacity is not None:
            if type(self.capacity) is not int or self.capacity <= 0:
                raise ValueError("Вместимость участка должна быть положительным целым числом или None")
            self.free_places = simpy.Container(
                self.env, capacity=self.capacity, init=self.capacity
            )

    def enter(self, vehicle: Participant) -> None:
        if any(item is vehicle for item in self.vehicles):
            raise RuntimeError(f"Автомобиль уже находится на участке {self.name}")
        if self.capacity is not None and len(self.vehicles) >= self.capacity:
            raise RuntimeError(f"Превышена вместимость участка {self.name}")
        self.vehicles.append(vehicle)
        vehicle.current_segment = self
        vehicle.segment_history.append(self.name)

    def leave(self, vehicle: Participant) -> None:
        index = next(
            (i for i, item in enumerate(self.vehicles) if item is vehicle),
            None,
        )
        if index is None:
            raise RuntimeError(f"Автомобиль отсутствует на участке {self.name}")
        self.vehicles.pop(index)

    @property
    def occupied_or_reserved_count(self) -> int:
        if self.capacity is None or self.free_places is None:
            return len(self.vehicles)
        return self.capacity - int(self.free_places.level)



@dataclass(init=False, eq=False)
class Participant:
    env: simpy.Environment
    queue: simpy.Store
    id: str
    kind: Kind
    speed: float
    appeared_at: float
    route_finished_event: simpy.Event
    queue_entered_at: float | None = None
    crossing_started_at: float | None = None
    crossing_finished_at: float | None = None
    finished_at: float | None = None
    downstream_blocked_time: float = 0.0
    current_segment: RoadSegment | None = None
    reserved_segment: RoadSegment | None = None
    segment_history: list[str | None] = field(default_factory=list)

    def __init__(
        self,
        env: simpy.Environment,
        queue: simpy.Store,
        id: int,
        kind: Kind,
        appeared_at: float,
    ) -> None:
        self.env = env
        self.queue = queue
        self.id = f"{kind.value}-{id:03d}"
        self.kind = kind
        self.appeared_at = appeared_at
        self.queue_entered_at = None
        self.crossing_started_at = None
        self.crossing_finished_at = None
        self.finished_at = None
        self.route_finished_event = env.event()
        self.downstream_blocked_time = 0.0
        self.current_segment = None
        self.reserved_segment = None
        self.segment_history = []

    def travel(self, distance: float):
        yield self.env.timeout(self.duration(distance))

    def travel_downstream(
        self,
        distance: float,
        exit_blocked_until: float,
        downstream_segment: RoadSegment,
        notify_capacity: Callable[[], None],
    ):
        yield from self.travel(distance)
        if self.env.now < exit_blocked_until:
            yield self.env.timeout(exit_blocked_until - self.env.now)
        downstream_segment.leave(self)
        self.current_segment = None
        self.segment_history.append(None)
        assert downstream_segment.free_places is not None
        yield downstream_segment.free_places.put(1)
        notify_capacity()
        self.route_finished_event.succeed()

    def approach_crossing(self, distance: float):
        yield from self.travel(distance)
        self.queue_entered_at = float(self.env.now)
        print(f"time={self.env.now:.3f}, id={self.id}, kind={self.kind.value}, queued")
        yield self.queue.put(self)

    def duration(self, distance: float) -> float:
        return distance / self.speed

    def run(self, distance: float | None):
        if distance is not None:
            yield from self.approach_crossing(distance)
        yield self.route_finished_event
        self.finished_at = float(self.env.now)
        print(f"time={self.env.now:.3f}, id={self.id}, kind={self.kind.value}, finished")


class Car(Participant):
    def __init__(self, env: simpy.Environment, queue: simpy.Store, id: int, appeared_at: float) -> None:
        super().__init__(env, queue, id, Kind.CAR, appeared_at)
        self.speed = 15.0

    def serve_crossing(
        self,
        light_phase_controller,
        crossing_length: float,
        downstream_segment: RoadSegment,
        capacity_changed: Callable[[], simpy.Event],
        downstream_length: float,
        exit_blocked_until: float,
        notify_capacity: Callable[[], None],
    ):
        if downstream_segment.free_places is None:
            raise RuntimeError("У downstream-участка должна быть ограниченная вместимость")

        while True:
            car = yield self.queue.get()
            crossing_duration = car.duration(crossing_length)

            # Сначала проверяем сигнал и остаток зелёного. Если B заполнен,
            # после каждого события повторяем обе проверки.
            while True:
                if (
                    light_phase_controller.phase is not LightPhase.VEHICLES
                    or self.env.now + crossing_duration > light_phase_controller.phase_ends_at
                ):
                    yield light_phase_controller.phase_changed_event
                    continue

                if downstream_segment.free_places.level < 1:
                    wait_started = float(self.env.now)
                    yield simpy.AnyOf(
                        self.env,
                        [capacity_changed(), light_phase_controller.phase_changed_event],
                    )
                    car.downstream_blocked_time += float(self.env.now) - wait_started
                    continue

                # Резервируем место на B до въезда на переход.
                yield downstream_segment.free_places.get(1)
                car.reserved_segment = downstream_segment

                # Повторная проверка закрывает граничный случай, когда фаза
                # сменилась в момент выдачи события резервирования.
                if (
                    light_phase_controller.phase is not LightPhase.VEHICLES
                    or self.env.now + crossing_duration > light_phase_controller.phase_ends_at
                ):
                    car.reserved_segment = None
                    yield downstream_segment.free_places.put(1)
                    notify_capacity()
                    if light_phase_controller.phase is not LightPhase.VEHICLES:
                        yield light_phase_controller.phase_changed_event
                    continue
                break

            car.crossing_started_at = float(self.env.now)
            print(f"time={self.env.now:.3f}, id={car.id}, kind={car.kind.value}, crossing_started")
            yield self.env.timeout(crossing_duration)
            car.crossing_finished_at = float(self.env.now)

            # Только после полного проезда перехода происходит A -> B.
            if car.current_segment is not None:
                car.current_segment.leave(car)
            downstream_segment.enter(car)
            car.reserved_segment = None
            print(f"time={self.env.now:.3f}, id={car.id}, kind={car.kind.value}, downstream_entered")
            self.env.process(car.travel_downstream(
                downstream_length,
                exit_blocked_until,
                downstream_segment,
                notify_capacity,
            ))



class Pedestrian(Participant):
    def __init__(self, env: simpy.Environment, queue: simpy.Store, id: int, appeared_at: float) -> None:
        super().__init__(env, queue, id, Kind.PEDESTRIAN, appeared_at)
        self.speed = 1.4

    def serve_crossing(self, light_phase_controller, crossing_length: float):
        while True:
            phase = yield light_phase_controller.phase_changed_event
            if phase is not LightPhase.PEDESTRIANS:
                continue
            ready = [
                participant for participant in self.queue.items 
                if participant.queue_entered_at is not None and participant.queue_entered_at < self.env.now
            ]
            if not ready:
                continue
            group = []
            for _ in ready:
                group.append((yield self.queue.get()))
            for pedestrian in group:
                pedestrian.crossing_started_at = float(self.env.now)
                print(f"time={self.env.now:.3f}, id={pedestrian.id}, kind={pedestrian.kind.value}, crossing_started")
            yield self.env.timeout(group[0].duration(crossing_length))
            for pedestrian in group:
                pedestrian.crossing_finished_at = float(self.env.now)
                pedestrian.route_finished_event.succeed()


# Термин из спецификации задания: Vehicle — автомобильная модель Car.
Vehicle = Car


@dataclass
class Journal:
    participants: list[Participant] = field(default_factory=list)
    finished_at: float = 0.0

    def count(self, kind: Kind) -> int:
        return sum(p.kind == kind for p in self.participants)

    def count_finished(self) -> int:
        return sum(p.finished_at is not None for p in self.participants)

    def cars(self) -> list[Participant]:
        return [p for p in self.participants if p.kind is Kind.CAR]


def poisson_source(
    env: simpy.Environment,
    kind: Kind,
    rate_per_hour: float,
    horizon_s: float,
    rng: random.Random,
    spawn: Callable[[Kind], None],
):
    rate_per_second = rate_per_hour / 3600.0
    while True:
        interval = rng.expovariate(rate_per_second)
        if env.now + interval >= horizon_s:
            yield env.timeout(horizon_s - env.now)
            return
        yield env.timeout(interval)
        spawn(kind)


def scheduled_source(
    env: simpy.Environment,
    kind: Kind,
    arrivals: tuple[float, ...],
    spawn: Callable[[Kind], None],
):
    for arrival in sorted(arrivals):
        yield env.timeout(arrival - env.now)
        spawn(kind)


class PhaseController:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.phase = LightPhase.VEHICLES
        self.phase_ends_at = float(env.now) + 20.0
        self.phase_changed_event = env.event()

    def run(self):
        phases = ((LightPhase.VEHICLES, 20.0), (LightPhase.PEDESTRIANS, 10.0))
        index = 0
        print(f"time={self.env.now:.3f}, phase change, allowed={self.phase.value}")
        while True:
            yield self.env.timeout(phases[index][1])
            index = (index + 1) % len(phases)
            self.phase = phases[index][0]
            self.phase_ends_at = float(self.env.now) + phases[index][1]
            previous_event = self.phase_changed_event
            self.phase_changed_event = self.env.event()
            print(f"time={self.env.now:.3f}, phase change, allowed={self.phase.value}")
            previous_event.succeed(self.phase)


class DownstreamSpillbackSimulation:
    def __init__(
        self,
        *,
        env: simpy.Environment,
        seed: int = 42,
        horizon_s: float = 600.0,
        intersection_approach_length: float = 150.0,
        car_crossing_length: float = 30.0,
        pedestrian_crossing_length: float = 7.0,
        downstream_length: float = 150.0,
        car_arrivals: Iterable[float] | None = None,
        pedestrian_arrivals: Iterable[float] | None = None,
        is_car_at_stop_line: bool = False,
        is_pedestrian_at_crossing: bool = False,
        downstream_capacity_count: int = 5,
        exit_blocked_until: float = 0.0,
    ) -> None:
        if not math.isfinite(horizon_s) or horizon_s <= 0:
            raise ValueError("Горизонт генерации должен быть конечным положительным числом")
            
        lengths = (
            intersection_approach_length,
            car_crossing_length,
            pedestrian_crossing_length,
            downstream_length,
        )
        if any(not math.isfinite(length) or length <= 0 for length in lengths):
            raise ValueError("Длины должны быть конечными положительными числами")
            
        if type(downstream_capacity_count) is not int or downstream_capacity_count <= 0:
            raise ValueError("Вместимость должна быть положительным целым числом")
        if not math.isfinite(exit_blocked_until) or exit_blocked_until < 0:
            raise ValueError("Время блокировки должно быть конечным и неотрицательным")

        self.env = env
        self.journal = Journal()
        self.seed = seed
        self.horizon_s = horizon_s
        self.car_intersection_approach_length = intersection_approach_length
        self.car_crossing_length = car_crossing_length
        self.pedestrian_crossing_length = pedestrian_crossing_length
        self.downstream_length = downstream_length
        
        self.car_arrivals = None if car_arrivals is None else tuple(car_arrivals)
        self.pedestrian_arrivals = None if pedestrian_arrivals is None else tuple(pedestrian_arrivals)
        
        for arrivals in (self.car_arrivals, self.pedestrian_arrivals):
            if arrivals is not None and any(not math.isfinite(time) or time < 0 for time in arrivals):
                raise ValueError("Время появления должно быть конечным и неотрицательным")
                
        self.is_car_at_stop_line = is_car_at_stop_line
        self.is_pedestrian_at_crossing = is_pedestrian_at_crossing
        self.downstream_capacity_count = downstream_capacity_count
        self.exit_blocked_until = exit_blocked_until
        self.free_places_at_end_count: float | None = None

    def now(self) -> float:
        return float(self.env.now)

    def source(
        self,
        kind: Kind,
        arrivals: tuple[float, ...] | None,
        rate_per_hour: float,
        stream_seed: int,
        spawn: Callable[[Kind], None],
    ):
        if arrivals is not None:
            return scheduled_source(self.env, kind, arrivals, spawn)
        return poisson_source(self.env, kind, rate_per_hour, self.horizon_s, random.Random(stream_seed), spawn)

    def run(self) -> Journal:
        car_queue = simpy.Store(self.env)
        pedestrian_queue = simpy.Store(self.env)
        segment_a = RoadSegment(self.env, "A", capacity=None)
        segment_b = RoadSegment(self.env, "B", capacity=self.downstream_capacity_count)
        segment_a.next_segment = segment_b
        self.segments = {"A": segment_a, "B": segment_b}
        assert segment_b.free_places is not None
        free_downstream = segment_b.free_places
        light_phase_controller = PhaseController(self.env)
        capacity_changed_event = self.env.event()
        participant_processes: list[simpy.Process] = []

        def notify_capacity() -> None:
            nonlocal capacity_changed_event
            previous_event = capacity_changed_event
            capacity_changed_event = self.env.event()
            if not previous_event.triggered:
                previous_event.succeed()

        def spawn(kind: Kind) -> None:
            participant_id = self.journal.count(kind) + 1
            if kind is Kind.CAR:
                queue = car_queue
                distance = 0.0 if self.is_car_at_stop_line else self.car_intersection_approach_length
            else:
                queue = pedestrian_queue
                distance = 0.0
                
            participant_type = Car if kind is Kind.CAR else Pedestrian
            participant = participant_type(self.env, queue, participant_id, self.now())
            self.journal.participants.append(participant)
            if kind is Kind.CAR:
                segment_a.enter(participant)

            if participant_id == 1:
                if kind is Kind.CAR:
                    self.env.process(participant.serve_crossing(
                        light_phase_controller,
                        self.car_crossing_length,
                        segment_b,
                        lambda: capacity_changed_event,
                        self.downstream_length,
                        self.exit_blocked_until,
                        notify_capacity,
                    ))
                else:
                    self.env.process(participant.serve_crossing(light_phase_controller, self.pedestrian_crossing_length))
                    
            print(f"time={self.now():.3f}, id={participant.id}, kind={participant.kind.value}, appeared")
            participant_processes.append(self.env.process(participant.run(distance)))

        sources = []
        for kind, arrivals, rate, stream_seed in (
            (Kind.CAR, self.car_arrivals, 360.0, self.seed),
            (Kind.PEDESTRIAN, self.pedestrian_arrivals, 180.0, self.seed + 1),
        ):
            sources.append(self.env.process(self.source(kind, arrivals, rate, stream_seed, spawn)))

        self.env.process(light_phase_controller.run())
        self.env.run(until=simpy.AllOf(self.env, sources))
        self.env.run(until=simpy.AllOf(self.env, participant_processes))
        self.free_places_at_end_count = float(free_downstream.level)
        self.journal.finished_at = self.now()
        return self.journal


def compare_open_and_blocked(seed: int = 42) -> tuple:
    opened = DownstreamSpillbackSimulation(env=simpy.Environment(), seed=seed).run()
    blocked = DownstreamSpillbackSimulation(env=simpy.Environment(), seed=seed, exit_blocked_until=60.0).run()
    return opened, blocked


def main() -> None:
    result = DownstreamSpillbackSimulation(
        env=simpy.Environment(),
        car_arrivals=[0] * 8,
        pedestrian_arrivals=[1, 1],
        is_car_at_stop_line=True,
        is_pedestrian_at_crossing=True,
        exit_blocked_until=60.0
    ).run()
    for participant in result.participants:
        print(f"id={participant.id}, kind={participant.kind.value}, "
              f"crossing_started_at={participant.crossing_started_at}, crossing_finished_at={participant.crossing_finished_at}, "
              f"finished_at={participant.finished_at}, downstream_blocked_time={participant.downstream_blocked_time}")


if __name__ == "__main__":
    main()
