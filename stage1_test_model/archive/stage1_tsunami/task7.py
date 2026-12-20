"""Standalone SimPy discrete-event road model; seconds and metres.

This common *source text* is embedded into each task file (no shared module at runtime).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from collections import Counter, defaultdict
from fractions import Fraction
import random
import math
from typing import Optional
import simpy


def exact(value):
    """Interpret decimal inputs without binary rounding on the model clock."""
    return Fraction(str(value)) if isinstance(value, float) else Fraction(value)


def require_positive(value, name):
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f'{name} must be finite and positive')


@dataclass(frozen=True)
class RoadSpec:
    length: float
    speed: float
    capacity: Optional[int]

    def __post_init__(self):
        require_positive(self.length, 'road length')
        require_positive(self.speed, 'road speed')
        if self.capacity is not None and (type(self.capacity) is not int or self.capacity < 1):
            raise ValueError('capacity must be a positive integer or None')


@dataclass(frozen=True)
class CrossingSpec:
    length: float
    speed: float

    def __post_init__(self):
        require_positive(self.length, 'crossing length')
        require_positive(self.speed, 'crossing speed')

    @property
    def duration(self):
        return exact(self.length) / exact(self.speed)


@dataclass(frozen=True)
class CarDemand:
    at: float | Fraction
    source: str
    route: str
    at_stop_line: bool = False

    def __post_init__(self):
        if not math.isfinite(self.at) or self.at < 0:
            raise ValueError('arrival time must be finite and nonnegative')


def poisson_times(rate_hour, horizon, seed):
    if rate_hour < 0 or not math.isfinite(rate_hour):
        raise ValueError('rate must be nonnegative and finite')
    require_positive(horizon, 'horizon')
    rate = rate_hour / 3600.0
    if rate == 0:
        return []
    rng = random.Random(seed)
    now = Fraction(0)
    cutoff = exact(horizon)
    times = []
    while True:
        interval = rng.expovariate(rate)
        if not math.isfinite(interval):
            break
        now += exact(interval)
        if now >= cutoff:
            break
        times.append(now)
    return times


class Road:
    def __init__(self, env, name, spec):
        self.env, self.name, self.spec = env, name, spec
        self.free = (simpy.Container(env, capacity=spec.capacity, init=spec.capacity)
                     if spec.capacity is not None else None)
        self.space_changed = env.event()
        self.active = 0
        self.max_occupied = 0
        self.entries = []
        self.exits = []

    @property
    def travel_time(self):
        return exact(self.spec.length) / exact(self.spec.speed)

    @property
    def occupied(self):
        return self.active

    def record_reservation(self, car):
        self.active += 1
        self.max_occupied = max(self.max_occupied, self.active)
        if self.spec.capacity is not None and self.occupied > self.spec.capacity:
            raise AssertionError('road capacity exceeded')
        self.entries.append((self.env.now, car.id))

    def release(self, car):
        # Update physical occupancy BEFORE container.put can wake a waiting
        # admission process at the exact same simulation timestamp.
        self.active -= 1
        assert self.active >= 0
        if self.free is not None:
            yield self.free.put(1)
        self.exits.append((self.env.now, car.id))
        old = self.space_changed
        self.space_changed = self.env.event()
        old.succeed()


class Clock:
    """One authoritative phase process, including independent cycle offsets.

    phases = [(approach_or_None, duration), ...]; offset moves first phase's
    cycle origin to t=offset; no modulo calculations in vehicle admission.
    """
    def __init__(self, env, name, phases, offset=0):
        if not phases:
            raise ValueError('at least one signal phase required')
        self.env, self.name = env, name
        for _, duration in phases:
            require_positive(duration, 'signal duration')
        self.phases = tuple((approach, exact(duration)) for approach, duration in phases)
        self.cycle = sum(dur for _, dur in self.phases)
        if not math.isfinite(offset):
            raise ValueError('offset must be finite')
        position = (-exact(offset)) % self.cycle
        index = 0
        for i, (_, dur) in enumerate(self.phases):
            if position < dur:
                index = i
                break
            position -= dur
        self.index = index
        self.phase = self.phases[index][0]
        self.started_at = -position
        self.ends_at = dur - position
        self.changed = env.event()
        self.history = [(0.0, self.phase)]
        env.process(self.run())

    def permits(self, approach, duration):
        return self.phase == approach and self.env.now + exact(duration) <= self.ends_at

    def run(self):
        while True:
            yield self.env.timeout(self.ends_at - self.env.now)
            self.index = (self.index + 1) % len(self.phases)
            self.phase, dur = self.phases[self.index]
            self.started_at = self.env.now
            self.ends_at = self.env.now + dur
            self.history.append((float(self.env.now), self.phase))
            old = self.changed
            self.changed = self.env.event()
            old.succeed()


@dataclass
class Car:
    id: str
    source: str
    route: str
    created_at: float
    at_stop_line: bool
    admission: object
    finished_at: Optional[float] = None
    entered_network_at: Optional[float] = None
    current_road: Optional[str] = None
    visits: list = field(default_factory=list)
    position: int = 0
    pass_event: object = None
    downstream_wait: float = 0.0


class Junction:
    def __init__(self, sim, name, signal_phases, crossing_by_approach, offset=0, block_until=0):
        self.sim, self.env, self.name = sim, sim.env, name
        self.clock = Clock(sim.env, name, signal_phases, offset)
        self.crossings = crossing_by_approach
        if not math.isfinite(block_until) or block_until < 0:
            raise ValueError('block_until must be finite and nonnegative')
        self.block_until = exact(block_until)
        self.unblocked = self.env.timeout(self.block_until) if self.block_until else None
        for approach, crossing in self.crossings.items():
            if not any(key == approach and duration >= crossing.duration
                       for key, duration in self.clock.phases):
                raise ValueError(f'No phase at {name} can serve approach {approach}')
        self.queues = {key: simpy.Store(sim.env) for key in crossing_by_approach}
        self.new_arrival = sim.env.event()
        self.crossings_log = []
        sim.env.process(self.serve())

    def enqueue(self, approach, car):
        if approach not in self.queues:
            raise ValueError(f'wrong approach {approach} at {self.name}')
        yield self.queues[approach].put(car)
        old = self.new_arrival
        self.new_arrival = self.env.event()
        old.succeed()

    def serve(self):
        while True:
            approach = self.clock.phase
            queue = self.queues.get(approach)
            if queue is not None and queue.items:
                car = queue.items[0]  # never remove head until downstream reservation secured
                duration = self.crossings[approach].duration
                step = self.sim.routes[car.route][car.position]
                out = self.sim.roads.get(step[3]) if step[3] else None
                blocked = self.env.now < self.block_until
                permitted = self.clock.permits(approach, duration)
                capacity_ok = out is None or out.free is None or out.free.level >= 1
                if not blocked and permitted and capacity_ok:
                    if out is not None:
                        if out.free is not None:
                            yield out.free.get(1)  # only request if free; no pending get
                        out.record_reservation(car)
                    # No epsilon: crossing can finish exactly at phase end.
                    if not self.clock.permits(approach, duration):
                        if out is not None:
                            yield from out.release(car)
                        continue
                    head = yield queue.get()
                    assert head is car
                    visit = car.visits[-1]
                    visit['cross_start'] = float(self.env.now)
                    self.crossings_log.append((car.id, approach, float(self.env.now), float(self.env.now + duration)))
                    yield self.env.timeout(duration)
                    visit['cross_end'] = float(self.env.now)
                    previous = self.sim.roads[step[2]]
                    car.current_road = out.name if out else None
                    yield from previous.release(car)
                    car.pass_event.succeed()
                    continue
            waits = [self.clock.changed, self.new_arrival]
            downstream_blocked_car = None
            latest_start = None
            if queue is not None and queue.items:
                head = queue.items[0]
                step = self.sim.routes[head.route][head.position]
                nxt = self.sim.roads.get(step[3]) if step[3] else None
                if nxt is not None and nxt.free is not None and nxt.free.level == 0:
                    waits.append(nxt.space_changed)
                    if self.clock.permits(approach, self.crossings[approach].duration) and self.env.now >= self.block_until:
                        downstream_blocked_car = head
                        latest_start = self.clock.ends_at - self.crossings[approach].duration
                if self.env.now < self.block_until:
                    waits.append(self.unblocked)
            before = self.env.now
            yield simpy.AnyOf(self.env, waits)
            if downstream_blocked_car is not None:
                downstream_blocked_car.downstream_wait += float(min(self.env.now, latest_start) - before)


class NetworkSimulation:
    """Single-server junctions, FIFO per approach and source; capacity includes reserves."""
    def __init__(self, road_specs, signal_specs, crossing_specs, routes, *, block_until=None):
        self.env = simpy.Environment(initial_time=Fraction(0))
        self.routes = routes  # route -> [(node, approach, incoming road, next road or None), ...]
        self.roads = {k: Road(self.env,k,v) for k,v in road_specs.items()}
        self.junctions = {}
        for name, phases in signal_specs.items():
            options = crossing_specs[name]
            self.junctions[name] = Junction(self, name, phases[0], options,
                                            offset=phases[1],
                                            block_until=(block_until or {}).get(name, 0))
        self.cars = []
        self.source_queues = {}
        self.jobs = []
        self.network_events = []
        self.source_processes = []
        self.queued_external = Counter()
        self.max_external_waiting = Counter()
        self.pending_admissions = set()

    def setup_demand(self, demand, source_road_map, *, horizon=600):
        require_positive(horizon, 'horizon')
        cutoff = exact(horizon)
        for source, road in source_road_map.items():
            self.source_queues[source] = simpy.Store(self.env)
            self.env.process(self.admit(source, road))
        for source, entries in self._group_demand(demand).items():
            if source not in source_road_map:
                raise ValueError(f'unknown source {source}')
            self.source_processes.append(self.env.process(self.create_at_times(entries, cutoff)))

    @staticmethod
    def _group_demand(demand):
        by_source = defaultdict(list)
        for d in demand:
            by_source[d.source].append(d)
        return {source: sorted(cars, key=lambda x:x.at) for source,cars in by_source.items()}

    def create_at_times(self, entries, horizon):
        for spec in entries:
            at = exact(spec.at)
            if at >= horizon:
                break
            yield self.env.timeout(at - self.env.now)
            self.create_car(spec)

    def create_car(self, spec):
        if spec.route not in self.routes:
            raise ValueError(f'unknown route {spec.route}')
        if spec.source not in self.source_queues:
            raise ValueError(f'unknown source {spec.source}')
        route = self.routes[spec.route]
        if route[0][2] not in self.roads:
            raise ValueError('missing first road')
        car = Car(id=f'{spec.source}-{len(self.cars)+1:04d}', source=spec.source,
                  route=spec.route, created_at=float(self.env.now),
                  at_stop_line=spec.at_stop_line, admission=self.env.event())
        self.cars.append(car)
        self.jobs.append(self.env.process(self.drive(car)))
        self.queued_external[spec.source] += 1
        if spec.source in self.pending_admissions:
            self.record_external_waiting(spec.source)
        self.source_queues[spec.source].put(car)

    def record_external_waiting(self, source):
        self.max_external_waiting[source] = max(
            self.max_external_waiting[source], self.queued_external[source])

    def admit(self, source, road_name):
        road = self.roads[road_name]
        while True:
            car = yield self.source_queues[source].get()
            if road.free is not None:
                request = road.free.get(1)
                if not request.triggered:
                    self.pending_admissions.add(source)
                    self.record_external_waiting(source)
                yield request
                self.pending_admissions.discard(source)
            road.record_reservation(car)
            self.queued_external[source] -= 1
            car.current_road = road_name
            car.entered_network_at = float(self.env.now)
            car.admission.succeed()

    def drive(self, car):
        yield car.admission
        while car.position < len(self.routes[car.route]):
            node_name, approach, road_name, out = self.routes[car.route][car.position]
            assert car.current_road == road_name, (car.id, car.current_road, road_name)
            road = self.roads[road_name]
            if not car.at_stop_line or car.position > 0:
                yield self.env.timeout(road.travel_time)
            visit = {'node': node_name, 'approach': approach, 'road': road_name,
                     'queue_at': float(self.env.now), 'cross_start': None,
                     'cross_end': None}
            car.visits.append(visit)
            car.pass_event = self.env.event()
            yield from self.junctions[node_name].enqueue(approach, car)
            yield car.pass_event
            car.position += 1
        car.finished_at = float(self.env.now)

    def run(self, demand, source_road_map, *, horizon=600):
        self.setup_demand(demand, source_road_map, horizon=horizon)
        if self.source_processes:
            self.env.run(until=simpy.AllOf(self.env,self.source_processes))
        if self.jobs:
            self.env.run(until=simpy.AllOf(self.env,self.jobs))
        # No fixed watchdog: a long but valid queue may run for >3000 simulated seconds.
        for car in self.cars:
            assert car.finished_at is not None and car.current_road is None
        assert all(value == 0 for value in self.queued_external.values())
        for road in self.roads.values():
            assert road.active == 0, (road.name,road.active)
            if road.free is not None:
                assert road.free.level == road.spec.capacity
        return self

    def summary(self):
        trips = [c.finished_at-c.created_at for c in self.cars]
        per_source = {}
        for src in sorted({c.source for c in self.cars}):
            values = [c.finished_at-c.created_at for c in self.cars if c.source==src]
            per_source[src] = {'created':len(values),'mean_trip_s':round(sum(values)/len(values),3)}
        return {'created':len(self.cars), 'finished':sum(c.finished_at is not None for c in self.cars),
                'simulated_seconds':round(float(self.env.now),3),
                'mean_trip_seconds':round(sum(trips)/len(trips),3) if trips else None,
                'per_source':per_source,
                'max_occupancy':{r.name:r.max_occupied for r in self.roads.values()},
                'max_external_waiting':{source:self.max_external_waiting[source] for source in self.source_queues},
                'finished_by_route':dict(Counter(c.route for c in self.cars if c.finished_at is not None))}

# -------- Exercise 7: three turns, coordinated downstream intersections --------
from argparse import ArgumentParser

ROADS_7 = {
    'A_in': RoadSpec(150, 15, None),  # exercise 7: A is unbounded
    'B_T': RoadSpec(150, 15, 5),
    'B_L': RoadSpec(150, 15, 3),
    'B_R': RoadSpec(150, 15, 2),
}
ROUTES_7 = {
    'through': [('A','through','A_in','B_T'), ('B_T','IN','B_T',None)],
    'left':    [('A','left','A_in','B_L'), ('B_L','IN','B_L',None)],
    'right':   [('A','right','A_in','B_R'), ('B_R','IN','B_R',None)],
    'prefill_left': [('B_L','IN','B_L',None)],
}
SIGNALS_7 = {
    'A': ( [('through',24),('left',12),('right',12),('PED',12)], 0),
    'B_T': ( [(None,12),('IN',24),(None,24)], 0),
    'B_L': ( [(None,36),('IN',12),(None,12)], 0),
    'B_R': ( [(None,48),('IN',12)], 0),
}
CROSSINGS_7 = {
    'A': {'through':CrossingSpec(30,15), 'left':CrossingSpec(30,15), 'right':CrossingSpec(30,15)},
    'B_T': {'IN':CrossingSpec(30,15)},
    'B_L': {'IN':CrossingSpec(30,15)},
    'B_R': {'IN':CrossingSpec(30,15)},
}
SOURCES_7 = {'A':'A_in','prefill':'B_L'}


def make_demand_7(horizon=600, seed=42, rate_hour=360):
    choice = random.Random(seed+100)
    out = []
    for t in poisson_times(rate_hour, horizon, seed):
        x=choice.random()
        turn='through' if x < .5 else ('left' if x < .8 else 'right')
        out.append(CarDemand(t,'A',turn))
    return out


def make_simulation_7(*, block_left_until=0):
    return NetworkSimulation(ROADS_7, SIGNALS_7, CROSSINGS_7, ROUTES_7,
                             block_until={'B_L':block_left_until})


@dataclass
class Pedestrian:
    id: str
    arrival_time: Fraction
    done: object
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

    @property
    def arrived_at(self) -> float:
        return float(self.arrival_time)


class CentralPedestrians:
    def __init__(self, simulation):
        self.sim, self.env = simulation, simulation.env
        self.queue = simpy.Store(self.env)
        self.people = []
        self.clock = simulation.junctions['A'].clock
        self.env.process(self.serve())

    def generate(self, arrivals, horizon):
        for at in arrivals:
            if at >= horizon:
                break
            yield self.env.timeout(at - self.env.now)
            person = Pedestrian(f'ped-{len(self.people)+1:04d}', self.env.now, self.env.event())
            self.people.append(person)
            self.queue.put(person)
            self.sim.jobs.append(self.env.process(self.wait_for_finish(person)))

    def wait_for_finish(self, person):
        yield person.done

    def serve(self):
        while True:
            yield self.clock.changed
            if self.clock.phase != 'PED':
                continue
            # Only pedestrians who arrived strictly BEFORE the phase boundary.
            ready = [p for p in list(self.queue.items) if p.arrival_time < self.clock.started_at]
            if not ready:
                continue
            group = []
            for _ in ready:
                group.append((yield self.queue.get()))
            for p in group:
                p.started_at = float(self.env.now)
            yield self.env.timeout(5)
            for p in group:
                p.finished_at = float(self.env.now)
                p.done.succeed()


def run_task7(demand=None, ped_times=None, *, block_left_until=0, horizon=600):
    sim = make_simulation_7(block_left_until=block_left_until)
    pedestrians = CentralPedestrians(sim)
    require_positive(horizon, 'horizon')
    if ped_times is None:
        ped_times = poisson_times(180, horizon, 145)
    else:
        ped_times = tuple(ped_times)
        if any(not math.isfinite(at) or at < 0 for at in ped_times):
            raise ValueError('pedestrian arrivals must be finite and nonnegative')
        ped_times = sorted(exact(at) for at in ped_times)
    sim.source_processes.append(sim.env.process(pedestrians.generate(ped_times, exact(horizon))))
    if demand is None:
        demand = make_demand_7(horizon=horizon)
    sim.run(demand, SOURCES_7, horizon=horizon)
    assert len(pedestrians.people) == sum(p.finished_at is not None for p in pedestrians.people)
    return sim, pedestrians


def main():
    parser=ArgumentParser(description='UrbanFlow standalone exercise 7')
    parser.add_argument('--demo', choices=['random','schedule','blocked'],default='random')
    args=parser.parse_args()
    if args.demo == 'schedule':
        demand=[CarDemand(0,'A',r,True) for r in ('through','left','right')]
        sim, peds=run_task7(demand, [])
    elif args.demo == 'blocked':
        demand=[CarDemand(0,'prefill','prefill_left',True) for _ in range(3)]
        demand += [CarDemand(0,'A',r,True) for r in ('through','left','right')]
        sim,peds=run_task7(demand, [], block_left_until=120)
    else:
        sim,peds=run_task7()
    print('Task 7:',sim.summary())
    print('Directions:',dict(Counter(car.route for car in sim.cars if car.source=='A')))
    print('Pedestrians:',len(peds.people),'finished',sum(p.finished_at is not None for p in peds.people))
    if args.demo != 'random':
        for c in sim.cars:
            print(c.id,c.route,[(v['node'],v['cross_start'],v['cross_end']) for v in c.visits])


if __name__ == '__main__':
    main()
