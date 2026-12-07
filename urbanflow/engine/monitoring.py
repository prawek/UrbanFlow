"""Журналы событий, посещения участков и статистика симуляций."""

from collections import Counter
from dataclasses import dataclass, field
from math import ceil

from .data import (
    CorridorParticipant, CrossingParticipant, Direction, NetworkVehicle, Participant, RoadParticipant,
)


@dataclass(frozen=True)
class Event:
    time: float
    actor: str
    kind: str
    action: str


@dataclass
class Result:
    exercise: int | str | None = None
    seed: int | None = None
    events: list[Event] = field(default_factory=list)
    participants: list[Participant] = field(default_factory=list)
    finished_at: float = 0.0

    @property
    def participant_type(self):
        return Participant

    def record(self, time: float, actor: str, kind: str, action: str) -> None:
        self.events.append(Event(float(time), actor, kind, action))

    def extra_tables(self):
        return ()

    def summary(self) -> dict:
        counts = {}
        for kind in ("car", "pedestrian"):
            members = [p for p in self.participants if p.kind == kind]
            counts[kind] = {
                "created": len(members),
                "arrived": sum(p.arrived_at is not None for p in members),
            }
        return {
            "exercise": self.exercise, "seed": self.seed,
            "finished_at": self.finished_at, "event_count": len(self.events), **counts,
        }


@dataclass
class CrossingResult(Result):
    @property
    def participant_type(self):
        return CrossingParticipant

    def summary(self) -> dict:
        summary = super().summary()
        for kind in ("car", "pedestrian"):
            finished = [p for p in self.participants
                        if p.kind == kind and p.arrived_at is not None]
            summary[kind]["mean_travel_time"] = (
                sum(p.travel_time for p in finished) / len(finished) if finished else None
            )
            summary[kind]["mean_queue_wait"] = (
                sum(p.queue_wait for p in finished) / len(finished) if finished else None
            )
        return summary


@dataclass
class SegmentVisit:
    participant_id: str
    segment: str
    entered_at: float
    queue_entered_at: float | None = None
    crossing_started_at: float | None = None
    crossing_finished_at: float | None = None
    exited_at: float | None = None
    capacity_wait: float = 0.0


@dataclass
class Occupancy:
    time: float
    segment: str
    capacity: int | None
    occupied_count: int
    reserved_count: int
    free_count: int | None
    car_queue_len: int
    pedestrian_queue_len: int


@dataclass
class RoadResult(CrossingResult):
    visits: list[SegmentVisit] = field(default_factory=list)
    monitoring: list[Occupancy] = field(default_factory=list)
    parameters: list[dict] = field(default_factory=list)
    closures: dict = field(default_factory=dict)
    final_segments: dict = field(default_factory=dict)

    @property
    def participant_type(self):
        return RoadParticipant

    @property
    def visit_type(self):
        return SegmentVisit

    @property
    def occupancy_type(self):
        return Occupancy

    def new_visit(self, participant_id, segment, entered_at, **details):
        visit = self.visit_type(participant_id, segment, entered_at, **details)
        self.visits.append(visit)
        return visit

    def record_occupancy(self, time, segment, capacity, occupied, free,
                         car_queue_len, pedestrian_queue_len, **details):
        # Container.get уже резервирует место до возобновления ожидающего процесса.
        reserved = capacity - free - occupied if free is not None else 0
        row = self.occupancy_type(float(time), segment, capacity, occupied, reserved,
                                  free, car_queue_len, pedestrian_queue_len, **details)
        self.monitoring.append(row)
        return row

    def capture_final_segments(self, segments):
        for segment in segments:
            row = segment.snapshot()
            self.final_segments[segment.name] = {
                "capacity": row.capacity, "free_count": row.free_count,
                "occupied_count": row.occupied_count, "reserved_count": row.reserved_count,
                "car_queue_len": row.car_queue_len,
                "pedestrian_queue_len": row.pedestrian_queue_len,
                "pending_requests": (len(segment.free_slots.get_queue)
                                     if segment.free_slots is not None else 0),
            }

    def extra_tables(self):
        return (("visits.csv", self.visit_type, self.visits),
                ("monitoring.csv", self.occupancy_type, self.monitoring))

    def summary(self):
        result = super().summary()
        result["car"]["capacity_wait_total"] = sum(v.capacity_wait for v in self.visits)
        result["segments"] = self.final_segments
        result["parameters"] = self.parameters
        result["closures"] = self.closures
        return result


@dataclass
class CorridorVisit(SegmentVisit):
    entered_at: float | None
    direction: str = ""
    reserved_at: float | None = None


@dataclass
class CorridorOccupancy(Occupancy):
    straight_queue_len: int = 0
    left_queue_len: int = 0
    right_queue_len: int = 0


@dataclass
class CorridorResult(RoadResult):
    @property
    def participant_type(self):
        return CorridorParticipant

    @property
    def visit_type(self):
        return CorridorVisit

    @property
    def occupancy_type(self):
        return CorridorOccupancy

    def completed_by_direction(self):
        return {
            direction.value: sum(p.kind == "car" and p.entry_direction == direction
                                 and p.arrived_at is not None for p in self.participants)
            for direction in Direction
        }

    def summary(self):
        result = super().summary()
        result["completed_by_direction"] = self.completed_by_direction()
        result["directions"] = {}
        for direction in Direction:
            members = [p for p in self.participants if p.kind == "car" and p.entry_direction == direction]
            result["directions"][direction.value] = {
                "created": len(members),
                "initial": sum(p.is_initial for p in members),
                "generated": sum(not p.is_initial for p in members),
                "arrived": result["completed_by_direction"][direction.value],
            }
        return result


@dataclass
class NetworkVisit(SegmentVisit):
    entered_at: float | None
    reserved_at: float | None = None
    intersection: str = ""
    approach: str = ""
    target: str = ""


@dataclass(frozen=True)
class MovementQueue:
    """Длина очереди после всех событий в указанную секунду модельного времени."""
    time: float
    intersection: str
    incoming: str
    target: str
    queue_length: int


@dataclass
class PedestrianTrip:
    """Запрос на переход, начало движения и прибытие на другую сторону, с."""
    id: str
    crossing: str
    appeared_at: float
    started_at: float | None = None
    arrived_at: float | None = None

    @property
    def wait_s(self):
        return self.started_at - self.appeared_at if self.started_at is not None else None


@dataclass(frozen=True)
class NetworkState:
    time: float
    created: int
    arrived: int
    in_network: int
    external_waiting: int


@dataclass
class NetworkResult(RoadResult):
    states: list[NetworkState] = field(default_factory=list)
    final_external_queues: dict = field(default_factory=dict)
    pedestrians: list[PedestrianTrip] = field(default_factory=list)

    @property
    def participant_type(self):
        return NetworkVehicle

    @property
    def visit_type(self):
        return NetworkVisit

    def extra_tables(self):
        tables = (*super().extra_tables(), ("states.csv", NetworkState, self.states))
        if self.parameters[0].get("crossings"):
            tables += (("pedestrians.csv", PedestrianTrip, self.pedestrians),)
        if "control" in self.parameters[0]:
            return (*tables, ("movement_queues.csv", MovementQueue, self.movement_queues()))
        return tables

    def movement_queues(self):
        """Изменения раздельных очередей. До первой записи длина равна нулю."""
        if "control" not in self.parameters[0]:
            raise ValueError("Для общей FIFO доступны только очереди подходов")
        changes = Counter()
        for visit in self.visits:
            movement = visit.intersection, visit.segment, visit.target
            changes[visit.queue_entered_at, movement] += 1
            changes[visit.crossing_started_at, movement] -= 1
        sizes = Counter()
        for (time, movement), delta in sorted(changes.items()):
            if delta:
                sizes[movement] += delta
                yield MovementQueue(time, *movement, sizes[movement])

    def pedestrian_metrics(self, *, until_s=None, threshold_s=30):
        """Ожидание до старта. Незавершённые ожидания учитываются отдельно."""
        end = float("inf") if until_s is None else until_s
        people = [p for p in self.pedestrians if p.appeared_at < end]
        waits = sorted(p.wait_s for p in people if p.started_at is not None and p.started_at < end)
        finished = [p for p in people if p.arrived_at is not None and p.arrived_at < end]
        return {
            "created": len(people), "arrived": len(finished), "waiting": len(people) - len(waits),
            "crossing": len(waits) - len(finished),
            "mean_wait_s": sum(waits) / len(waits) if waits else None,
            "max_wait_s": max(waits, default=None),
            "p95_wait_s": waits[ceil(0.95 * len(waits)) - 1] if waits else None,
            "threshold_s": threshold_s,
            "long_wait_share": sum(w > threshold_s for w in waits) / len(waits) if waits else None,
            "mean_travel_time": (sum(p.arrived_at - p.appeared_at for p in finished) / len(finished)
                                 if finished else None),
        }

    def observation(self):
        """Состояние перед концом [0, horizon_s) и число полных проездов за этот интервал."""
        horizon_s = self.parameters[0]["horizon_s"]
        state = next(s for s in reversed(self.states) if s.time < horizon_s)
        passages = {j["name"]: 0 for j in self.parameters[0]["intersections"]}
        finished = [car for car in self.participants
                    if car.arrived_at is not None and car.arrived_at < horizon_s]
        delays = sorted(car.delay for car in finished)
        changes = Counter()
        queue_seconds = 0.0
        stops = 0
        limits = self.parameters[0].get("control", {}).get("plans", {})
        over_limit = 0
        max_wait = 0
        for visit in self.visits:
            if visit.crossing_finished_at is not None and visit.crossing_finished_at < horizon_s:
                passages[visit.intersection] += 1
            if visit.queue_entered_at is not None and visit.queue_entered_at < horizon_s:
                start = visit.crossing_started_at
                end = min(horizon_s, start if start is not None else horizon_s)
                wait = end - visit.queue_entered_at
                changes[visit.queue_entered_at] += 1
                changes[end] -= 1
                queue_seconds += wait
                stops += int(wait > 1e-9)
                max_wait = max(max_wait, wait)
                limit = limits.get(visit.intersection, {}).get("max_vehicle_wait_s")
                if limit is not None and wait > limit + 1e-9:
                    over_limit += 1
        queued = peak = 0
        for time in sorted(changes):
            queued += changes[time]
            peak = max(peak, queued)
        return {
            "horizon_s": horizon_s, "created": state.created, "arrived": state.arrived,
            "in_network": state.in_network, "external_waiting": state.external_waiting,
            "unfinished": state.created - state.arrived,
            "throughput_vph": state.arrived * 3600 / horizon_s,
            "mean_travel_time_s": sum(c.travel_time for c in finished) / len(finished) if finished else None,
            "mean_delay_s": sum(delays) / len(delays) if delays else None,
            "p95_delay_s": delays[ceil(0.95 * len(delays)) - 1] if delays else None,
            "mean_queued_vehicles": queue_seconds / horizon_s, "max_queued_vehicles": peak,
            "stops": stops,
            "max_stop_line_wait_s": max_wait, "stop_line_waits_over_limit": over_limit,
            "pedestrian": self.pedestrian_metrics(until_s=horizon_s),
            "intersection_passages": passages,
        }

    def summary(self):
        result = super().summary()
        result["observation"] = self.observation()
        if self.parameters[0].get("crossings"):
            result["pedestrian"] = self.pedestrian_metrics()
            result["pedestrian"]["mean_queue_wait"] = result["pedestrian"]["mean_wait_s"]
        parameters = self.parameters[0]
        result["sources"] = {}
        for source in parameters["sources"]:
            members = [car for car in self.participants if car.source == source["name"]]
            finished = [car for car in members if car.arrived_at is not None]
            result["sources"][source["name"]] = {
                "created": len(members), "arrived": len(finished),
                **{f"mean_{name}": sum(getattr(car, name) for car in finished) / len(finished)
                   if finished else None
                   for name in ("travel_time", "external_wait", "queue_wait", "delay")},
            }
        result["intersection_passages"] = {
            junction["name"]: sum(visit.intersection == junction["name"]
                                  and visit.crossing_finished_at is not None for visit in self.visits)
            for junction in parameters["intersections"]
        }
        result["segment_entries"] = {
            segment["name"]: sum(visit.segment == segment["name"] and visit.entered_at is not None
                                  for visit in self.visits)
            for segment in parameters["segments"]
        }
        result["external_queues"] = self.final_external_queues
        return result
