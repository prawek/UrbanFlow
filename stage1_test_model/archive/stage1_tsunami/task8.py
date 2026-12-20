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

# -------- Exercise 8: four inputs, six routes, independent junctions --------
from argparse import ArgumentParser

# Explicit educational assumptions (metres, metres/s, cars, seconds).
# Internal L12 and L23 exclude intersection traversal distance.
ROADS_8 = {
    'S1_in': RoadSpec(150, 15, 6),
    'S2_in': RoadSpec(100, 10, 4),
    'S3_in': RoadSpec(100, 10, 4),
    'S4_in': RoadSpec(100, 10, 4),
    'I1_I2': RoadSpec(150, 15, 8),  # L12 = 150
    'I2_I3': RoadSpec(150, 15, 8),  # L23 = 150; merged S1/S2/S3
    'I2_I1': RoadSpec(150, 15, 5),  # opposite direction, separated road
}
SOURCES_8 = {'S1':'S1_in','S2':'S2_in','S3':'S3_in','S4':'S4_in'}
ROUTES_8 = {
    'S1_straight': [('I1','W','S1_in','I1_I2'),('I2','W','I1_I2','I2_I3'),('I3','W','I2_I3',None)],
    'S1_left': [('I1','W','S1_in','I1_I2'),('I2','W','I1_I2',None)],
    'S2_to_I3': [('I1','N','S2_in','I1_I2'),('I2','W','I1_I2','I2_I3'),('I3','W','I2_I3',None)],
    'S3_to_I3': [('I2','N','S3_in','I2_I3'),('I3','W','I2_I3',None)],
    'S3_to_I1': [('I2','N','S3_in','I2_I1'),('I1','E','I2_I1',None)],
    'S4_to_exit': [('I3','N','S4_in',None)],
}
CROSSINGS_8 = {
    'I1': {'W':CrossingSpec(30,15),'N':CrossingSpec(30,10),'E':CrossingSpec(30,15)},
    'I2': {'W':CrossingSpec(30,15),'N':CrossingSpec(30,10)},
    'I3': {'W':CrossingSpec(30,15),'N':CrossingSpec(30,10)},
}
BASE_RATES_8 = {'S1':260,'S2':145,'S3':120,'S4':100}


def make_demand_8(rates=None, horizon=600, seed=2026, p1_left=.25, p3_to_I3=.65):
    if not (0 <= p1_left <= 1 and 0 <= p3_to_I3 <= 1):
        raise ValueError('route probabilities must be in [0, 1]')
    rates = BASE_RATES_8 if rates is None else rates
    rng = random.Random(seed+1000)  # route RNG independent from source streams
    demand=[]
    for i,source in enumerate(('S1','S2','S3','S4')):
        for at in poisson_times(rates[source],horizon,seed+i):
            if source=='S1':
                route='S1_left' if rng.random()<p1_left else 'S1_straight'
            elif source=='S2':
                route='S2_to_I3'
            elif source=='S3':
                route='S3_to_I3' if rng.random()<p3_to_I3 else 'S3_to_I1'
            else:
                route='S4_to_exit'
            demand.append(CarDemand(at,source,route))
    return sorted(demand,key=lambda d:(d.at,d.source))


def make_simulation_8(*, i2_main_green=28, block_I3_until=0):
    require_positive(i2_main_green,'I2 main green')
    if not 3 <= i2_main_green <= 37:
        raise ValueError('I2 phase must leave enough time for both approaches')
    signals = {
        'I1': ([('W',20),('N',12),('E',12)],0),
        'I2': ([('W',i2_main_green),('N',40-exact(i2_main_green))],0),
        'I3': ([('W',28),('N',12)],0),
    }
    return NetworkSimulation(ROADS_8,signals,CROSSINGS_8,ROUTES_8,
                              block_until={'I3':block_I3_until})


def run_task8(demand=None, *, i2_main_green=28, block_I3_until=0, horizon=600):
    if demand is None:
        demand=make_demand_8(horizon=horizon)
    sim=make_simulation_8(i2_main_green=i2_main_green,block_I3_until=block_I3_until)
    sim.run(demand,SOURCES_8,horizon=horizon)
    return sim


def route_invariants_8(sim):
    n=Counter(c.route for c in sim.cars)
    counted=Counter(v['node'] for c in sim.cars for v in c.visits)
    expected={
        'I1':n['S1_straight']+n['S1_left']+n['S2_to_I3']+n['S3_to_I1'],
        'I2':n['S1_straight']+n['S1_left']+n['S2_to_I3']+n['S3_to_I3']+n['S3_to_I1'],
        'I3':n['S1_straight']+n['S2_to_I3']+n['S3_to_I3']+n['S4_to_exit'],
    }
    # Count I2→I3 merges without counting reservation as a separate car.
    merges=len(sim.roads['I2_I3'].entries)
    expected_merges=n['S1_straight']+n['S2_to_I3']+n['S3_to_I3']
    assert all(counted[k]==expected[k] for k in expected), (counted,expected)
    assert merges == expected_merges, (merges,expected_merges)
    return {'routes':dict(n),'junction_passes':dict(counted),
            'I2_I3_entries':merges}


def compare_plans_8(demand=None, *, horizon=600):
    demand=make_demand_8(horizon=horizon) if demand is None else tuple(demand)
    base=run_task8(demand,i2_main_green=28,horizon=horizon)
    changed=run_task8(demand,i2_main_green=20,horizon=horizon)
    for node in ('I1','I3'):
        # Runs may finish at different times; compare only the shared timeline.
        cutoff = min(base.env.now, changed.env.now)
        ha=[x for x in base.junctions[node].clock.history if x[0]<cutoff]
        hb=[x for x in changed.junctions[node].clock.history if x[0]<cutoff]
        assert ha==hb, (node,ha,hb)
    assert Counter((c.source,c.route,c.created_at) for c in base.cars)==Counter(
        (c.source,c.route,c.created_at) for c in changed.cars)
    route_invariants_8(base)
    route_invariants_8(changed)
    return base,changed


def main():
    p=ArgumentParser(description='UrbanFlow standalone exercise 8')
    p.add_argument('--check-routes', action='store_true')
    p.add_argument('--block-I3', action='store_true')
    args=p.parse_args()
    if args.check_routes:
        for route,visits in ROUTES_8.items():
            src=route.split('_')[0]
            sim=run_task8([CarDemand(0,src,route)])
            actual=[v['node'] for v in sim.cars[0].visits]
            print(route,actual,'trip',round(sim.cars[0].finished_at,2),'s')
        return
    if args.block_I3:
        sim=run_task8(block_I3_until=180)
        print('Blocked I3:',sim.summary(),route_invariants_8(sim))
        return
    a,b=compare_plans_8()
    print('Fixed demand, I2 green W/N 28/12:',a.summary())
    print('Same demand, I2 green W/N 20/20:',b.summary())
    print('Conservation:',route_invariants_8(a))
    print('Mean trip delta B minus A:',round(b.summary()['mean_trip_seconds']-a.summary()['mean_trip_seconds'],3))


if __name__=='__main__':
    main()
