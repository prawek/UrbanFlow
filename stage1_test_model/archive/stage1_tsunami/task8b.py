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
                'finished_by_route':dict(Counter(c.route for c in self.cars if c.finished_at is not None)),
                'finished_by_exit':dict(Counter(EXITS_8B[c.route] for c in self.cars
                                                if c.finished_at is not None and c.route in EXITS_8B))}

# -------- Exercise 8b: rectangle, independent signals vs green wave --------
from argparse import ArgumentParser

# XW and XE are the two mid-block pedestrian signals on the vertical roads.
# Each 120 m corridor includes the 7 m crosswalk, with two 56.5 m approaches.
VERTICAL_HALF = RoadSpec(56.5, 12, 2)
VERTICAL_CROSSING = CrossingSpec(7, 12)
ROADS_8B={
    'S1_in':RoadSpec(120,15,5),
    'S2_in':RoadSpec(120,15,5),
    'S3_in':RoadSpec(100,10,5),
    'UL_UR':RoadSpec(150,15,6),
    'UL_XW':VERTICAL_HALF,
    'XW_LL':VERTICAL_HALF,
    'LL_LR':RoadSpec(150,15,6),
    'UR_XE':VERTICAL_HALF,
    'XE_LR':VERTICAL_HALF,
}
SOURCES_8B={'S1':'S1_in','S2':'S2_in','S3':'S3_in'}
UPPER_RIGHT_LINK = [('UL','W','S1_in','UL_UR'), ('UR','W','UL_UR','UR_XE'),
                    ('XE','N','UR_XE','XE_LR')]
ROUTES_8B={
    'S1_upper':[('UL','W','S1_in','UL_UR'),('UR','W','UL_UR',None)],
    'S1_lower':[*UPPER_RIGHT_LINK, ('LR','N','XE_LR',None)],
    'S1_south':[*UPPER_RIGHT_LINK, ('LR','N','XE_LR',None)],
    'S2_lower':[('LL','W','S2_in','LL_LR'),('LR','W','LL_LR',None)],
    'S3_upper':[('UL','N','S3_in','UL_UR'),('UR','W','UL_UR',None)],
    'S3_lower':[('UL','N','S3_in','UL_XW'),('XW','N','UL_XW','XW_LL'),
                ('LL','N','XW_LL','LL_LR'),('LR','W','LL_LR',None)],
}
EXITS_8B={
    'S1_upper':'upper_east', 'S1_lower':'lower_east', 'S1_south':'south',
    'S2_lower':'lower_east', 'S3_upper':'upper_east', 'S3_lower':'lower_east',
}
CROSSINGS_8B={
    'UL':{'W':CrossingSpec(30,15),'N':CrossingSpec(30,15)},
    'UR':{'W':CrossingSpec(30,15)},
    'LL':{'W':CrossingSpec(30,15),'N':CrossingSpec(30,15)},
    'LR':{'W':CrossingSpec(30,15),'N':CrossingSpec(30,15)},
    'XW':{'N':VERTICAL_CROSSING},
    'XE':{'N':VERTICAL_CROSSING},
}
RATES_8B={'S1':230,'S2':180,'S3':130}
GREEN_SEC=20
RED_SEC=20
OFFSETS_INDEPENDENT={'UL':0,'UR':0,'LL':5,'LR':27,'XW':9,'XE':23}
# Horizontal stop-line spacing is 2 s of crossing plus 150 m / 15 m/s.
HORIZONTAL_OFFSET = CROSSINGS_8B['UL']['W'].duration + exact(ROADS_8B['UL_UR'].length) / ROADS_8B['UL_UR'].speed
OFFSETS_GREEN_WAVE={'UL':0,'UR':HORIZONTAL_OFFSET,'LL':0,'LR':HORIZONTAL_OFFSET,
                    'XW':OFFSETS_INDEPENDENT['XW'],'XE':OFFSETS_INDEPENDENT['XE']}


def make_demand_8b(rates=None, horizon=600, seed=2018):
    rates=RATES_8B if rates is None else rates
    rng=random.Random(seed+100)
    arr=[]
    for i,source in enumerate(('S1','S2','S3')):
        for at in poisson_times(rates[source],horizon,seed+i):
            if source=='S1':
                route='S1_upper' if rng.random()<.75 else 'S1_lower'
            elif source=='S2':
                route='S2_lower'
            else:
                route='S3_upper' if rng.random()<.5 else 'S3_lower'
            arr.append(CarDemand(at,source,route))
    return sorted(arr,key=lambda d:(d.at,d.source))


def make_simulation_8b(*, coordinated, block_until=None):
    offsets=OFFSETS_GREEN_WAVE if coordinated else OFFSETS_INDEPENDENT
    signals = {
        name: ([('N', GREEN_SEC), (None, RED_SEC)] if name in ('XW', 'XE')
               else [('W', GREEN_SEC), ('N', RED_SEC)], offset)
        for name, offset in offsets.items()
    }
    return NetworkSimulation(ROADS_8B,signals,CROSSINGS_8B,ROUTES_8B,
                             block_until=block_until)


def run_task8b(demand=None, *, coordinated=False, block_until=None, horizon=600):
    if demand is None:
        demand=make_demand_8b(horizon=horizon)
    model=make_simulation_8b(coordinated=coordinated,block_until=block_until)
    return model.run(demand,SOURCES_8B,horizon=horizon)


def compare_green_wave(demand=None, *, horizon=600):
    demand=make_demand_8b(horizon=horizon) if demand is None else tuple(demand)
    independent=run_task8b(demand,coordinated=False,horizon=horizon)
    wave=run_task8b(demand,coordinated=True,horizon=horizon)
    assert Counter((c.source,c.route,c.created_at) for c in independent.cars)==Counter(
        (c.source,c.route,c.created_at) for c in wave.cars)
    for name in independent.junctions:
        assert independent.junctions[name].clock.phases == wave.junctions[name].clock.phases
    return independent,wave


def main():
    parser=ArgumentParser(description='UrbanFlow standalone exercise 8b')
    parser.add_argument('--check-wave',action='store_true',help='control cars on top and lower routes')
    p=parser.parse_args()
    if p.check_wave:
        controlled=[CarDemand(0,'S1','S1_upper',True),CarDemand(0,'S2','S2_lower',True)]
        sim=run_task8b(controlled,coordinated=True)
        for c in sim.cars:
            print(c.id,c.route,[(v['node'],v['cross_start'],v['cross_end']) for v in c.visits])
        return
    a,b=compare_green_wave()
    print('Independent:',a.summary())
    print('Coordinated green wave:',b.summary())
    print('Wave minus independent (mean full trip, seconds):',
          round(b.summary()['mean_trip_seconds']-a.summary()['mean_trip_seconds'],3))
    print('Wave minus independent by source (seconds):', {
        src: round(row['mean_trip_s'] - a.summary()['per_source'][src]['mean_trip_s'], 3)
        for src, row in b.summary()['per_source'].items()
    })
    print('Offsets independent:', {name: float(offset) for name, offset in OFFSETS_INDEPENDENT.items()})
    print('Offsets green wave:', {name: float(offset) for name, offset in OFFSETS_GREEN_WAVE.items()})


if __name__=='__main__':
    main()
