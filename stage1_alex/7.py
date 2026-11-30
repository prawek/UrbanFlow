from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Optional

import simpy

CYCLE = 60.0
GENERATION_END = 600.0
CAR_RATE = 360.0 / 3600.0
PEDESTRIAN_RATE = 180.0 / 3600.0
A_TRAVEL = 10.0
CENTER_CROSSING = 2.0
ROAD_TO_LOCAL = 10.0
LOCAL_CROSSING = 2.0
PEDESTRIAN_CROSSING = 5.0

# [start, end) intervals within the common 60-second cycle.
CENTER_PHASES = ((0.0, 24.0, "through"),
                 (24.0, 36.0, "left"),
                 (36.0, 48.0, "right"),
                 (48.0, 60.0, "pedestrian"))
MOVEMENTS = {
    "through": {"probability": 0.5, "receiving": "B_T", "capacity": 5,
                "local_green": (12.0, 36.0)},
    "left":    {"probability": 0.3, "receiving": "B_L", "capacity": 3,
                "local_green": (36.0, 48.0)},
    "right":   {"probability": 0.2, "receiving": "B_R", "capacity": 2,
                "local_green": (48.0, 60.0)},
}

@dataclass
class Vehicle:
    id: int
    direction: str
    created_at: float
    current_segment: Optional[str] = "A"
    center_queue_at: Optional[float] = None
    center_started_at: Optional[float] = None
    center_finished_at: Optional[float] = None
    local_queue_at: Optional[float] = None
    local_started_at: Optional[float] = None
    finished_at: Optional[float] = None
    downstream_block_wait: float = 0.0
    occupancy_log: list[tuple[float, int]] = field(default_factory=list)

@dataclass
class Pedestrian:
    id: int
    created_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

class CyclicSignal:
    """One-phase signal over a repeating cycle; transitions notify waiters."""
    def __init__(self, env, green_start: float, green_end: float,
                 cycle: float = CYCLE, green_name: str = "green"):
        self.env = env
        self.green_start = green_start
        self.green_end = green_end
        self.cycle = cycle
        self.green_name = green_name
        self.changed = env.event()
        self.phase = None
        self.phase_started_at = 0.0
        self.phase_ends_at = 0.0
        self._set_phase(0.0, notify=False)
        env.process(self._run())

    def _phase_at(self, now: float):
        pos = now % self.cycle
        if self.green_start <= pos < self.green_end:
            return self.green_name, now - pos + self.green_end
        # Red interval may wrap over the cycle boundary.
        if pos < self.green_start:
            end = now - pos + self.green_start
        else:
            end = now - pos + self.cycle + self.green_start
        return "red", end

    def _set_phase(self, now: float, notify: bool = True):
        name, end = self._phase_at(now)
        self.phase = name
        self.phase_started_at = now
        self.phase_ends_at = end
        if notify:
            old = self.changed
            self.changed = self.env.event()
            if not old.triggered:
                old.succeed(name)

    def _run(self):
        while True:
            yield self.env.timeout(max(0.0, self.phase_ends_at - self.env.now))
            self._set_phase(self.env.now)

    def is_green(self, name: Optional[str] = None):
        return self.phase == (name or self.green_name)

    def remaining(self):
        return max(0.0, self.phase_ends_at - self.env.now)

class CentralController:
    """Single controller: exactly one vehicle movement or pedestrians green."""
    def __init__(self, env):
        self.env = env
        self.changed = env.event()
        self.phase = None
        self.phase_started_at = 0.0
        self.phase_ends_at = 0.0
        self._update(0.0, notify=False)
        env.process(self._run())

    @staticmethod
    def phase_at(now):
        pos = now % CYCLE
        for start, end, name in CENTER_PHASES:
            if start <= pos < end:
                return name, now - pos + end
        raise RuntimeError(f"No central phase at t={now}")

    def _update(self, now, notify=True):
        self.phase, self.phase_ends_at = self.phase_at(now)
        self.phase_started_at = now
        if notify:
            old = self.changed
            self.changed = self.env.event()
            if not old.triggered:
                old.succeed(self.phase)

    def _run(self):
        while True:
            yield self.env.timeout(max(0.0, self.phase_ends_at - self.env.now))
            self._update(self.env.now)

    def is_green(self, movement):
        return self.phase == movement

    def remaining(self):
        return max(0.0, self.phase_ends_at - self.env.now)

class Exercise7:
    def __init__(self, seed=42, generation_end=GENERATION_END):
        self.env = simpy.Environment()
        self.rng = random.Random(seed)
        self.seed = seed
        self.generation_end = generation_end
        self.central = CentralController(self.env)
        self.local_signals = {
            key: CyclicSignal(self.env, *cfg["local_green"])
            for key, cfg in MOVEMENTS.items()
        }
        self.center_queues = {key: simpy.Store(self.env) for key in MOVEMENTS}
        self.local_queues = {key: simpy.Store(self.env) for key in MOVEMENTS}
        self.free_places = {
            key: simpy.Container(self.env, capacity=cfg["capacity"],
                                 init=cfg["capacity"])
            for key, cfg in MOVEMENTS.items()
        }
        self.vehicles: list[Vehicle] = []
        self.pedestrians: list[Pedestrian] = []
        self.completed_by_direction = {key: 0 for key in MOVEMENTS}
        self._next_vehicle_id = 1
        self._next_pedestrian_id = 1
        self._vehicle_generator_done = False
        self._ped_generator_done = False
        self._done = self.env.event()
        self._active_vehicles = 0
        self._active_pedestrians = 0
        for direction in MOVEMENTS:
            self.env.process(self._central_lane_worker(direction))
            self.env.process(self._local_lane_worker(direction))
        self.env.process(self._pedestrian_worker())

    def _maybe_finish(self):
        if (self._vehicle_generator_done and self._ped_generator_done
                and self._active_vehicles == 0 and self._active_pedestrians == 0
                and not self._done.triggered):
            self._done.succeed()

    def _choose_direction(self):
        x = self.rng.random()
        if x < 0.5:
            return "through"
        if x < 0.8:
            return "left"
        return "right"

    def _vehicle_generator(self):
        while True:
            delay = self.rng.expovariate(CAR_RATE)
            if self.env.now + delay >= self.generation_end:
                break
            yield self.env.timeout(delay)
            v = Vehicle(self._next_vehicle_id, self._choose_direction(), self.env.now)
            self._next_vehicle_id += 1
            self.vehicles.append(v)
            self._active_vehicles += 1
            self.env.process(self._vehicle_journey(v))
        self._vehicle_generator_done = True
        self._maybe_finish()

    def _pedestrian_generator(self):
        while True:
            delay = self.rng.expovariate(PEDESTRIAN_RATE)
            if self.env.now + delay >= self.generation_end:
                break
            yield self.env.timeout(delay)
            p = Pedestrian(self._next_pedestrian_id, self.env.now)
            self._next_pedestrian_id += 1
            self.pedestrians.append(p)
            self._active_pedestrians += 1
            # Immediate arrival at the central crossing queue.
            yield self.pedestrian_queue.put(p)
        self._ped_generator_done = True
        self._maybe_finish()

    def _vehicle_journey(self, vehicle):
        yield self.env.timeout(A_TRAVEL)
        vehicle.center_queue_at = self.env.now
        yield self.center_queues[vehicle.direction].put(vehicle)

    def _wait_central_green(self, direction):
        while not (self.central.is_green(direction)
                   and self.central.remaining() >= CENTER_CROSSING):
            event = self.central.changed
            yield event

    def _reserve_for_central_crossing(self, vehicle):
        """Reserve downstream capacity only after green; recheck after every wait."""
        direction = vehicle.direction
        container = self.free_places[direction]
        while True:
            yield from self._wait_central_green(direction)
            request_started = self.env.now
            request = container.get(1)
            phase_event = self.central.changed
            result = yield request | phase_event
            if request in result:

                if (self.central.is_green(direction)
                        and self.central.remaining() >= CENTER_CROSSING):
                    vehicle.downstream_block_wait += max(
                        0.0, self.env.now - request_started)
                    vehicle.occupancy_log.append(
                        (self.env.now, MOVEMENTS[direction]["capacity"] - container.level))
                    return
                yield container.put(1)
            else:

                vehicle.downstream_block_wait += max(
                    0.0, self.env.now - request_started)
                if not request.triggered:
                    request.cancel()
                else:
                    yield container.put(1)

    def _central_lane_worker(self, direction):
        queue = self.center_queues[direction]
        while True:
            vehicle = yield queue.get()
            yield from self._reserve_for_central_crossing(vehicle)
            vehicle.center_started_at = self.env.now
            yield self.env.timeout(CENTER_CROSSING)
            vehicle.center_finished_at = self.env.now
            vehicle.current_segment = MOVEMENTS[direction]["receiving"]
            yield self.env.timeout(ROAD_TO_LOCAL)
            vehicle.local_queue_at = self.env.now
            yield self.local_queues[direction].put(vehicle)

    def _wait_local_green(self, direction):
        signal = self.local_signals[direction]
        while not (signal.is_green() and signal.remaining() >= LOCAL_CROSSING):
            event = signal.changed
            yield event

    def _local_lane_worker(self, direction):
        queue = self.local_queues[direction]
        container = self.free_places[direction]
        while True:
            vehicle = yield queue.get()
            while True:
                yield from self._wait_local_green(direction)
                signal = self.local_signals[direction]
                if signal.is_green() and signal.remaining() >= LOCAL_CROSSING:
                    break
            vehicle.local_started_at = self.env.now
            yield self.env.timeout(LOCAL_CROSSING)
            vehicle.finished_at = self.env.now
            vehicle.current_segment = None
            container.put(1)
            vehicle.occupancy_log.append((self.env.now,
                MOVEMENTS[direction]["capacity"] - container.level))
            self.completed_by_direction[direction] += 1
            self._active_vehicles -= 1
            self._maybe_finish()

    @property
    def pedestrian_queue(self):
        # Store created lazily here to keep one named queue per crossing.
        if not hasattr(self, "_pedestrian_queue"):
            self._pedestrian_queue = simpy.Store(self.env)
        return self._pedestrian_queue

    def _pedestrian_worker(self):
        while True:
            while self.central.phase != "pedestrian":
                event = self.central.changed
                yield event
            phase_start = self.central.phase_started_at
            # Strictly earlier arrivals only. Arrivals exactly at phase_start
            # remain queued for the next pedestrian interval.
            group = [p for p in list(self.pedestrian_queue.items)
                     if p.created_at < phase_start]
            for p in group:
                self.pedestrian_queue.items.remove(p)
                p.started_at = self.env.now
            if group:
                yield self.env.timeout(PEDESTRIAN_CROSSING)
                for p in group:
                    p.finished_at = self.env.now
                    self._active_pedestrians -= 1
                self._maybe_finish()
            # If no group, wait for the next central phase change.
            if self.central.phase == "pedestrian":
                event = self.central.changed
                yield event

    def run(self):
        self.env.process(self._vehicle_generator())
        self.env.process(self._pedestrian_generator())
        self.env.run(until=self._done)
        return self.report()

    def report(self):
        print("\nURBANFLOW — EXERCISE 7")
        print(f"Seed: {self.seed}; generation interval: 0..{self.generation_end:g} s")
        print(f"Vehicles: created={len(self.vehicles)}, completed={sum(self.completed_by_direction.values())}")
        print(f"Pedestrians: created={len(self.pedestrians)}, completed={sum(p.finished_at is not None for p in self.pedestrians)}")
        print("\nDirection | created | completed | center wait avg | local wait avg | downstream-block avg")
        for direction in MOVEMENTS:
            rows = [v for v in self.vehicles if v.direction == direction]
            center = [v.center_started_at - v.center_queue_at for v in rows]
            local = [v.local_started_at - v.local_queue_at for v in rows]
            blocked = [v.downstream_block_wait for v in rows]
            avg = lambda values: sum(values) / len(values) if values else 0.0
            print(f"{direction:8s} | {len(rows):7d} | {self.completed_by_direction[direction]:9d} | "
                  f"{avg(center):15.2f} | {avg(local):13.2f} | {avg(blocked):21.2f}")
        for direction, cfg in MOVEMENTS.items():
            container = self.free_places[direction]
            occupied = cfg["capacity"] - container.level
            assert 0 <= occupied <= cfg["capacity"]
        assert len(self.vehicles) == sum(self.completed_by_direction.values())
        assert all(v.finished_at is not None for v in self.vehicles)
        assert all(p.finished_at is not None for p in self.pedestrians)
        return {
            "vehicles_created": len(self.vehicles),
            "vehicles_completed": sum(self.completed_by_direction.values()),
            "completed_by_direction": dict(self.completed_by_direction),
            "pedestrians_created": len(self.pedestrians),
            "pedestrians_completed": sum(p.finished_at is not None for p in self.pedestrians),
        }


def check_central_schedule():
    expected = [(0, "through"), (23.999, "through"), (24, "left"),
                (35.999, "left"), (36, "right"), (47.999, "right"),
                (48, "pedestrian"), (59.999, "pedestrian"), (60, "through")]
    for t, name in expected:
        actual, _ = CentralController.phase_at(float(t))
        assert actual == name, (t, actual, name)

if __name__ == "__main__":
    check_central_schedule()
    model = Exercise7(seed=42)
    model.run()
