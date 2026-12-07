from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

import simpy
from network_core import RoadSegment, SegmentState, SignalController, SignalPlan


CYCLE = 60.0
GENERATION_END = 600.0
CAR_RATE = 360.0 / 3600.0
PEDESTRIAN_RATE = 180.0 / 3600.0
A_TRAVEL = 10.0
CENTER_CROSSING = 2.0
ROAD_TO_LOCAL = 10.0
LOCAL_CROSSING = 2.0
PEDESTRIAN_CROSSING = 5.0

CENTER_PHASES = ((0.0, 24.0, "through"), (24.0, 36.0, "left"),
                 (36.0, 48.0, "right"), (48.0, 60.0, "pedestrian"))
MOVEMENTS = {
    "through": {"probability": 0.5, "receiving": "B_T", "capacity": 5,
                "local_green": (12.0, 36.0)},
    "left": {"probability": 0.3, "receiving": "B_L", "capacity": 3,
             "local_green": (36.0, 48.0)},
    "right": {"probability": 0.2, "receiving": "B_R", "capacity": 2,
              "local_green": (48.0, 60.0)},
}


@dataclass
class Vehicle:
    id: int
    direction: str
    created_at: float
    is_initial: bool = False
    current_segment: str | None = "A"
    center_queue_at: float | None = None
    center_started_at: float | None = None
    center_finished_at: float | None = None
    local_queue_at: float | None = None
    local_started_at: float | None = None
    finished_at: float | None = None
    downstream_block_wait: float = 0.0
    occupancy_log: list[tuple[float, int]] = field(default_factory=list)


@dataclass
class Pedestrian:
    id: int
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None


class CentralController:
    """Exercise-specific schedule backed by the shared SignalController."""
    def __init__(self, env):
        phases = tuple((name, end - start) for start, end, name in CENTER_PHASES)
        self.clock = SignalController(env, SignalPlan(phases))
        env.process(self.clock.run())

    @property
    def changed(self):
        return self.clock.changed

    @property
    def phase(self):
        return self.clock.green

    @property
    def phase_started_at(self):
        return self.clock.phase_started_at

    @property
    def phase_ends_at(self):
        return self.clock.ends_at

    @staticmethod
    def phase_at(now):
        position = now % CYCLE
        for start, end, name in CENTER_PHASES:
            if start <= position < end:
                return name, now - position + end
        raise RuntimeError(f"Нет центральной фазы при t={now}")

    def allows(self, movement: str, duration: float):
        return self.clock.allows(movement, duration)


def local_signal_plan(green_start: float, green_end: float) -> SignalPlan:
    if not (0 <= green_start < green_end <= CYCLE):
        raise ValueError("Зелёный интервал должен лежать внутри цикла")
    phases = []
    if green_start > 0:
        phases.append(("red", green_start))
    phases.append(("green", green_end - green_start))
    if green_end < CYCLE:
        phases.append(("red", CYCLE - green_end))
    return SignalPlan(tuple(phases))


class Exercise7:
    def __init__(self, seed=42, generation_end=GENERATION_END, *, car_rate=360.0,
                 pedestrian_rate=180.0, car_arrivals=None, pedestrian_arrivals=None,
                 cars_at_crossing=False, prefilled=None, release_blocked_until=None):
        if not math.isfinite(generation_end) or generation_end < 0:
            raise ValueError("Горизонт генерации должен быть неотрицательным")
        if any(not math.isfinite(rate) or rate < 0 for rate in (car_rate, pedestrian_rate)):
            raise ValueError("Интенсивности должны быть неотрицательными")
        self.env = simpy.Environment()
        self.rng_arrivals = random.Random(seed)
        self.rng_directions = random.Random(seed + 1)
        self.rng_pedestrians = random.Random(seed + 2)
        self.seed = seed
        self.generation_end = generation_end
        self.car_rate = car_rate / 3600.0
        self.pedestrian_rate = pedestrian_rate / 3600.0
        self.fixed_car_arrivals = self._prepare_car_arrivals(car_arrivals, generation_end)
        self.fixed_pedestrian_arrivals = self._prepare_pedestrian_arrivals(
            pedestrian_arrivals, generation_end,
        )
        self.cars_at_crossing = cars_at_crossing
        self.central = CentralController(self.env)
        self.local_signals = {
            name: SignalController(self.env, local_signal_plan(*config["local_green"]))
            for name, config in MOVEMENTS.items()
        }
        for signal in self.local_signals.values():
            self.env.process(signal.run())
        self.center_queues = {name: simpy.Store(self.env) for name in MOVEMENTS}
        self.local_queues = {name: simpy.Store(self.env) for name in MOVEMENTS}
        self.receiving_segments = {
            name: RoadSegment(config["receiving"], 150, 15, config["capacity"])
            for name, config in MOVEMENTS.items()
        }
        self.receivers = {name: SegmentState(self.env, segment)
                          for name, segment in self.receiving_segments.items()}
        self.free_places = {name: receiver.free for name, receiver in self.receivers.items()}
        self.vehicles: list[Vehicle] = []
        self.pedestrians: list[Pedestrian] = []
        self.completed_by_direction = {name: 0 for name in MOVEMENTS}
        self.reservation_log: list[tuple[float, int, str, str]] = []
        self.crossing_log: list[tuple[float, float, str, str]] = []
        self.max_concurrent_center = 0
        self._center_in_service = 0
        self._next_vehicle_id = 1
        self._next_pedestrian_id = 1
        self._vehicle_generator_done = False
        self._ped_generator_done = False
        self._done = self.env.event()
        self._active_vehicles = 0
        self._active_pedestrians = 0
        blocked = release_blocked_until or {}
        if set(blocked) - set(MOVEMENTS):
            raise ValueError("Блокировка задана для неизвестного направления")
        self.release_blocked_until = {name: float(blocked.get(name, 0.0)) for name in MOVEMENTS}
        if any(not math.isfinite(value) or value < 0 for value in self.release_blocked_until.values()):
            raise ValueError("Время снятия блокировки должно быть неотрицательным")
        for direction in MOVEMENTS:
            self.env.process(self._central_lane_worker(direction))
            self.env.process(self._local_lane_worker(direction))
        self.pedestrian_queue = simpy.Store(self.env)
        self.env.process(self._pedestrian_worker())
        self._prefill(prefilled or {})

    @staticmethod
    def _prepare_car_arrivals(arrivals, horizon):
        if arrivals is None:
            return None
        prepared = []
        for moment, direction in arrivals:
            if (not math.isfinite(moment) or moment < 0 or moment >= horizon
                    or (direction is not None and direction not in MOVEMENTS)):
                raise ValueError("Некорректное расписание автомобилей")
            prepared.append((float(moment), direction))
        return sorted(prepared, key=lambda item: item[0])

    @staticmethod
    def _prepare_pedestrian_arrivals(arrivals, horizon):
        if arrivals is None:
            return None
        prepared = [float(moment) for moment in arrivals]
        if any(not math.isfinite(moment) or moment < 0 or moment >= horizon for moment in prepared):
            raise ValueError("Некорректное расписание пешеходов")
        return sorted(prepared)

    def _prefill(self, counts):
        if set(counts) - set(MOVEMENTS):
            raise ValueError("Предзаполнение задано для неизвестного направления")
        for direction, count in counts.items():
            if type(count) is not int or not 0 <= count <= MOVEMENTS[direction]["capacity"]:
                raise ValueError("Предзаполнение должно помещаться на приёмном участке")
            for _ in range(count):
                receiver = self.receivers[direction]
                receiver.free.get(1)
                vehicle = Vehicle(self._next_vehicle_id, direction, 0.0, is_initial=True,
                                  current_segment=receiver.spec.name,
                                  local_queue_at=0.0)
                receiver.add_occupant(str(vehicle.id), self.env.now)
                self._next_vehicle_id += 1
                self.vehicles.append(vehicle)
                self._active_vehicles += 1
                self.local_queues[direction].put(vehicle)

    def _maybe_finish(self):
        if (self._vehicle_generator_done and self._ped_generator_done
                and self._active_vehicles == 0 and self._active_pedestrians == 0
                and not self._done.triggered):
            self._done.succeed()

    def _choose_direction(self):
        value = self.rng_directions.random()
        cumulative = 0.0
        for direction, config in MOVEMENTS.items():
            cumulative += config["probability"]
            if value < cumulative:
                return direction
        return "right"

    def _spawn_vehicle(self, direction=None, *, at_crossing=False):
        selected = direction if direction is not None else self._choose_direction()
        vehicle = Vehicle(self._next_vehicle_id, selected, float(self.env.now))
        self._next_vehicle_id += 1
        self.vehicles.append(vehicle)
        self._active_vehicles += 1
        if at_crossing:
            vehicle.center_queue_at = float(self.env.now)
            self.center_queues[selected].put(vehicle)
        else:
            self.env.process(self._vehicle_journey(vehicle))
        return vehicle

    def _vehicle_generator(self):
        if self.fixed_car_arrivals is not None:
            for moment, direction in self.fixed_car_arrivals:
                yield self.env.timeout(max(0.0, moment - self.env.now))
                self._spawn_vehicle(direction, at_crossing=self.cars_at_crossing)
        elif self.car_rate > 0:
            while True:
                delay = self.rng_arrivals.expovariate(self.car_rate)
                if self.env.now + delay >= self.generation_end:
                    break
                yield self.env.timeout(delay)
                self._spawn_vehicle(at_crossing=self.cars_at_crossing)
        self._vehicle_generator_done = True
        self._maybe_finish()

    def _pedestrian_generator(self):
        if self.fixed_pedestrian_arrivals is not None:
            moments = self.fixed_pedestrian_arrivals
        elif self.pedestrian_rate > 0:
            moments = None
        else:
            moments = []
        if moments is not None:
            for moment in moments:
                yield self.env.timeout(max(0.0, moment - self.env.now))
                self._spawn_pedestrian()
        else:
            while True:
                delay = self.rng_pedestrians.expovariate(self.pedestrian_rate)
                if self.env.now + delay >= self.generation_end:
                    break
                yield self.env.timeout(delay)
                self._spawn_pedestrian()
        self._ped_generator_done = True
        self._maybe_finish()

    def _spawn_pedestrian(self):
        pedestrian = Pedestrian(self._next_pedestrian_id, float(self.env.now))
        self._next_pedestrian_id += 1
        self.pedestrians.append(pedestrian)
        self._active_pedestrians += 1
        self.pedestrian_queue.put(pedestrian)
        return pedestrian

    def _vehicle_journey(self, vehicle):
        yield self.env.timeout(A_TRAVEL)
        vehicle.center_queue_at = float(self.env.now)
        yield self.center_queues[vehicle.direction].put(vehicle)

    def _reserve_for_central_crossing(self, vehicle):
        direction = vehicle.direction
        receiver = self.receivers[direction]
        container = receiver.free
        while True:
            while not self.central.allows(direction, CENTER_CROSSING):
                changed = self.central.changed
                yield changed
            started = float(self.env.now)
            request = container.get(1)
            if not request.triggered:
                changed = self.central.changed
                yield request | changed
            vehicle.downstream_block_wait += float(self.env.now) - started
            if request.triggered and self.central.allows(direction, CENTER_CROSSING):
                receiver.add_reservation(str(vehicle.id), self.env.now)
                self.reservation_log.append((float(self.env.now), vehicle.id, direction, "reserved"))
                vehicle.occupancy_log.append((float(self.env.now),
                    MOVEMENTS[direction]["capacity"] - container.level))
                return
            if request.triggered:
                container.put(1)
                self.reservation_log.append((float(self.env.now), vehicle.id, direction, "cancelled"))
            else:
                request.cancel()
                self.reservation_log.append((float(self.env.now), vehicle.id, direction, "cancelled"))

    def _central_lane_worker(self, direction):
        queue = self.center_queues[direction]
        while True:
            vehicle = yield queue.get()
            yield from self._reserve_for_central_crossing(vehicle)
            vehicle.center_started_at = float(self.env.now)
            self._center_in_service += 1
            self.max_concurrent_center = max(self.max_concurrent_center, self._center_in_service)
            assert self.max_concurrent_center == 1
            self.crossing_log.append((float(self.env.now), float(self.env.now) + CENTER_CROSSING,
                                      direction, vehicle.direction))
            yield self.env.timeout(CENTER_CROSSING)
            self._center_in_service -= 1
            vehicle.center_finished_at = float(self.env.now)
            vehicle.current_segment = self.receivers[direction].spec.name
            self.env.process(self._drive_to_local(vehicle, direction))

    def _drive_to_local(self, vehicle, direction):
        receiver = self.receivers[direction]
        yield self.env.timeout(receiver.spec.travel_time)
        receiver.promote(str(vehicle.id), self.env.now)
        vehicle.local_queue_at = float(self.env.now)
        yield self.local_queues[direction].put(vehicle)

    def _wait_local_green(self, direction):
        signal = self.local_signals[direction]
        while not signal.allows("green", LOCAL_CROSSING):
            changed = signal.changed
            yield changed

    def _local_lane_worker(self, direction):
        queue = self.local_queues[direction]
        receiver = self.receivers[direction]
        while True:
            vehicle = yield queue.get()
            if self.env.now < self.release_blocked_until[direction]:
                yield self.env.timeout(self.release_blocked_until[direction] - self.env.now)
            yield from self._wait_local_green(direction)
            vehicle.local_started_at = float(self.env.now)
            yield self.env.timeout(LOCAL_CROSSING)
            vehicle.finished_at = float(self.env.now)
            vehicle.current_segment = None
            receiver.release(str(vehicle.id), self.env.now)
            vehicle.occupancy_log.append((float(self.env.now),
                MOVEMENTS[direction]["capacity"] - receiver.free.level))
            self.reservation_log.append((float(self.env.now), vehicle.id, direction, "released"))
            self.completed_by_direction[direction] += 1
            self._active_vehicles -= 1
            self._maybe_finish()

    def _pedestrian_worker(self):
        while True:
            while self.central.phase != "pedestrian":
                changed = self.central.changed
                yield changed
            phase_start = self.central.phase_started_at
            group = [pedestrian for pedestrian in list(self.pedestrian_queue.items)
                     if pedestrian.created_at < phase_start]
            for pedestrian in group:
                self.pedestrian_queue.items.remove(pedestrian)
                pedestrian.started_at = float(self.env.now)
            if group:
                yield self.env.timeout(PEDESTRIAN_CROSSING)
                for pedestrian in group:
                    pedestrian.finished_at = float(self.env.now)
                    self._active_pedestrians -= 1
                self._maybe_finish()
            if self.central.phase == "pedestrian":
                changed = self.central.changed
                yield changed

    def run(self):
        self.env.process(self._vehicle_generator())
        self.env.process(self._pedestrian_generator())
        self.env.run(until=self._done)
        return self.report()

    def report(self):
        completed = sum(self.completed_by_direction.values())
        assert len(self.vehicles) == completed
        assert all(vehicle.finished_at is not None for vehicle in self.vehicles)
        assert all(pedestrian.finished_at is not None for pedestrian in self.pedestrians)
        for direction, config in MOVEMENTS.items():
            occupied = config["capacity"] - self.free_places[direction].level
            assert 0 <= occupied <= config["capacity"]
        return {
            "vehicles_created": len(self.vehicles),
            "vehicles_completed": completed,
            "completed_by_direction": dict(self.completed_by_direction),
            "pedestrians_created": len(self.pedestrians),
            "pedestrians_completed": sum(p.finished_at is not None for p in self.pedestrians),
            "finished_at": float(self.env.now),
        }


def check_central_schedule():
    expected = [(0, "through"), (23.999, "through"), (24, "left"),
                (35.999, "left"), (36, "right"), (47.999, "right"),
                (48, "pedestrian"), (59.999, "pedestrian"), (60, "through")]
    for moment, name in expected:
        actual, _ = CentralController.phase_at(float(moment))
        assert actual == name, (moment, actual, name)


if __name__ == "__main__":
    check_central_schedule()
    simulation = Exercise7(seed=42)
    print(simulation.run())
