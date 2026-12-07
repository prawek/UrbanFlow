"""UrbanFlow exercise 4. Standalone self-contained SimPy solution."""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Optional, TypedDict

import simpy


def exact(value: int | float | Fraction) -> Fraction:
    # Interpret decimal inputs as written, including floats next to a boundary.
    return Fraction(value if isinstance(value, (int, Fraction)) else str(value))


def arrival_schedule(arrivals: Iterable[float] | None) -> tuple[Fraction, ...] | None:
    if arrivals is None:
        return None
    times = tuple(arrivals)
    if any(not math.isfinite(time) or time < 0 for time in times):
        raise ValueError('Arrival times must be finite and nonnegative')
    return tuple(sorted(exact(time) for time in times))


class Visit(TypedDict):
    segment: str
    entered: float
    queued: float | None
    cross_start: float | None
    cross_end: float | None


@dataclass
class Person:
    id: str
    kind: str
    created_at: float
    segment: Optional[str]
    queue_entered_at: Optional[float] = None
    queue_left_at: Optional[float] = None
    crossing_start: Optional[float] = None
    crossing_end: Optional[float] = None
    finished_at: Optional[float] = None
    visits: list[Visit] = field(default_factory=list)
    done: simpy.Event = field(kw_only=True)

    @property
    def trip_time(self) -> float | None:
        return None if self.finished_at is None else self.finished_at - self.created_at


@dataclass(frozen=True)
class Parameters:
    name: str
    approach_length: float
    crossing_length: float
    speed: float
    capacity: Optional[int]
    green: float
    red: float

    def __post_init__(self):
        values = (self.approach_length, self.crossing_length, self.speed, self.green, self.red)
        if any(not math.isfinite(x) or x <= 0 for x in values):
            raise ValueError('Road lengths, speed and signal durations must be positive finite numbers')
        if self.capacity is not None and (type(self.capacity) is not int or self.capacity <= 0):
            raise ValueError('Road capacity must be a positive integer or None')
        if exact(self.crossing_length) / exact(self.speed) > exact(self.green) or self.red < 5:
            raise ValueError('Phase lengths must accommodate car crossing and pedestrians')


class Road:
    def __init__(self, env: simpy.Environment, params: Parameters):
        self.env = env
        self.p = params
        self.car_queue = simpy.Store(env)
        self.ped_queue = simpy.Store(env)
        self.free = (simpy.Container(env, capacity=params.capacity, init=params.capacity)
                     if params.capacity is not None else None)
        self.approach_duration = exact(params.approach_length) / exact(params.speed)
        self.crossing_duration = exact(params.crossing_length) / exact(params.speed)
        self.green_duration = exact(params.green)
        self.red_duration = exact(params.red)
        self.green = True
        self.phase_end = env.now + self.green_duration
        self.phase_change = env.event()
        self.space_changed = env.event()
        self.phase_log = [(float(env.now), 'cars')]
        self.occupancy_log = [(float(env.now), 0)]
        self.next: Optional[Road] = None

    @property
    def crossing_seconds(self) -> float:
        return float(self.crossing_duration)

    def can_start_car(self) -> bool:
        return self.green and self.env.now + self.crossing_duration <= self.phase_end

    def controller(self):
        # Cars and pedestrians see the same phase on the exact model clock.
        while True:
            yield self.env.timeout(self.phase_end - self.env.now)
            self.green = not self.green
            duration = self.green_duration if self.green else self.red_duration
            self.phase_end = self.env.now + duration
            self.phase_log.append((float(self.env.now), 'cars' if self.green else 'pedestrians'))
            previous = self.phase_change
            self.phase_change = self.env.event()
            previous.succeed()

    def record_occupancy(self):
        if self.free is not None:
            self.occupancy_log.append((float(self.env.now), self.p.capacity - self.free.level))

    def release_space(self):
        if self.free is None:
            return
        yield self.free.put(1)
        self.record_occupancy()
        prior = self.space_changed
        self.space_changed = self.env.event()
        prior.succeed()


class Simulation:
    def __init__(self, task='4', *, seed=42, horizon=600, car_arrivals=None,
                 pedestrian_arrivals=None, cars_at_stop_line=False,
                 exit_blocked_until=0, block_c_until=0, overrides=None,
                 car_rate=360, pedestrian_rate=180, verbose=False,
                 max_sim_time=None):
        if task != '4':
            raise ValueError('This self-contained script handles task 4 only')
        if not math.isfinite(horizon) or horizon <= 0:
            raise ValueError('horizon must be a positive finite number')
        if not math.isfinite(exit_blocked_until) or exit_blocked_until < 0:
            raise ValueError('exit_blocked_until must be nonnegative and finite')
        if not math.isfinite(block_c_until) or block_c_until < 0:
            raise ValueError('block_c_until must be nonnegative and finite')
        if any(not math.isfinite(rate) or rate < 0 for rate in (car_rate, pedestrian_rate)):
            raise ValueError('Traffic rates must be finite and nonnegative')
        if max_sim_time is not None and (not math.isfinite(max_sim_time) or max_sim_time <= 0):
            raise ValueError('max_sim_time must be positive and finite')
        self.task = task
        self.env = simpy.Environment(initial_time=Fraction(0))
        self.seed, self.horizon = seed, exact(horizon)
        self.car_arrivals = arrival_schedule(car_arrivals)
        self.cars_at_stop_line = cars_at_stop_line
        self.exit_blocked_until, self.block_c_until = exact(exit_blocked_until), exact(block_c_until)
        self.car_rate, self.pedestrian_rate = car_rate, pedestrian_rate
        self.verbose = verbose
        self.max_sim_time = None if max_sim_time is None else exact(max_sim_time)
        self.people: list[Person] = []
        self.jobs, self.sources, self.events = [], [], []
        self.counters = {}
        defaults = {
            'A': Parameters('A', 150, 30, 15, None, 20, 10),
        }
        for name, params in (overrides or {}).items():
            if name not in defaults or not isinstance(params, Parameters) or params.name != name:
                raise ValueError(f'Invalid road override for {name!r}')
            defaults[name] = params
        names = ('A',)
        self.roads = {name: Road(self.env, defaults[name]) for name in names}
        for left, right in zip(names, names[1:]):
            self.roads[left].next = self.roads[right]
        self.signal_names = ('A',)
        if isinstance(pedestrian_arrivals, Mapping):
            self.pedestrian_arrivals = {
                name: arrival_schedule(pedestrian_arrivals.get(name, ())) for name in self.signal_names
            }
        else:
            schedule = arrival_schedule(pedestrian_arrivals)
            self.pedestrian_arrivals = dict.fromkeys(self.signal_names, schedule)

    def log(self, p, label, name):
        item = (float(self.env.now), p.id, name, label)
        self.events.append(item)
        if self.verbose:
            print(f'{item[0]:10.6f} {p.id:16s} {name} {label}')

    def spawn(self, kind, name='A'):
        key = (kind, name)
        self.counters[key] = self.counters.get(key, 0) + 1
        p = Person(f'{kind}-{name}-{self.counters[key]:03d}', kind,
                   float(self.env.now), name, done=self.env.event())
        self.people.append(p)
        self.log(p, 'created', name)
        proc = self.car_process(p) if kind == 'car' else self.ped_process(p, self.roads[name])
        self.jobs.append(self.env.process(proc))

    def source(self, kind, name, rate, seed, arrivals):
        if arrivals is not None:
            for time in arrivals:
                if time >= self.horizon:
                    break
                yield self.env.timeout(time - self.env.now)
                self.spawn(kind, name)
            return
        if rate == 0:
            return
        rng = random.Random(seed)
        rate_per_second = rate / 3600.0
        while rate_per_second:
            interval = rng.expovariate(rate_per_second)
            if not math.isfinite(interval):
                break
            delay = exact(interval)
            if self.env.now + delay >= self.horizon:
                break
            yield self.env.timeout(delay)
            self.spawn(kind, name)
        yield self.env.timeout(self.horizon - self.env.now)

    def ped_process(self, p, road):
        # In exercises 4/6/6a pedestrians spawn directly at the crossing.
        p.queue_entered_at = float(self.env.now)
        yield road.ped_queue.put((p, self.env.now))
        self.log(p, 'ped_queued', road.p.name)
        yield p.done
        p.finished_at = float(self.env.now)
        p.segment = None
        self.log(p, 'finished', road.p.name)

    def pedestrian_server(self, road):
        while True:
            change = road.phase_change
            yield change
            if road.green:
                continue
            # The store is in arrival order. Only its earlier arrivals belong to this group.
            group_size = sum(queued_at < self.env.now for _, queued_at in road.ped_queue.items)
            group = []
            for _ in range(group_size):
                p, _ = yield road.ped_queue.get()
                p.queue_left_at = float(self.env.now)
                p.crossing_start = float(self.env.now)
                self.log(p, 'ped_cross_start', road.p.name)
                group.append(p)
            if group:
                yield self.env.timeout(5)
                for p in group:
                    p.crossing_end = float(self.env.now)
                    self.log(p, 'ped_cross_end', road.p.name)
                    p.done.succeed()

    def car_process(self, p):
        road = self.roads['A']
        if road.free is not None:
            yield road.free.get(1)
            road.record_occupancy()
        while True:
            p.segment = road.p.name
            visit: Visit = {'segment': road.p.name, 'entered': float(self.env.now),
                            'queued': None, 'cross_start': None, 'cross_end': None}
            p.visits.append(visit)
            travel = 0 if road.p.name == 'A' and self.cars_at_stop_line else road.approach_duration
            yield self.env.timeout(travel)
            p.queue_entered_at = float(self.env.now)
            visit['queued'] = float(self.env.now)
            self.log(p, 'car_queued', road.p.name)
            departure = self.env.event()
            yield road.car_queue.put((p, departure))
            yield departure
            if road.next is None:
                # The last road releases its own slot in car_server, ONCE.
                p.finished_at = float(self.env.now)
                p.segment = None
                self.log(p, 'finished', road.p.name)
                return
            road = road.next

    def car_server(self, road):
        while True:
            p, departure = yield road.car_queue.get()
            next_road = road.next
            while True:
                if not road.can_start_car():
                    # Wait for the NEXT event of THIS controller. Cars and
                    # pedestrians see one shared signal state and clock.
                    yield road.phase_change
                    continue
                if next_road is not None and next_road.free is not None:
                    if next_road.free.level < 1:
                        # Stay before the stop line, respond to either a
                        # downstream release OR the signal's next transition.
                        yield next_road.space_changed | road.phase_change
                        continue
                    reservation = next_road.free.get(1)
                    yield reservation
                    next_road.record_occupancy()
                    # Re-evaluate conditions after reservation, without eps.
                    if not road.can_start_car():
                        yield from next_road.release_space()
                        continue
                break
            p.queue_left_at = float(self.env.now)
            p.crossing_start = float(self.env.now)
            p.visits[-1]['cross_start'] = float(self.env.now)
            self.log(p, 'car_cross_start', road.p.name)
            yield self.env.timeout(road.crossing_duration)
            p.crossing_end = float(self.env.now)
            p.visits[-1]['cross_end'] = float(self.env.now)
            self.log(p, 'car_cross_end', road.p.name)
            if road.free is not None:
                yield from road.release_space()
            departure.succeed()

    def wait_for_completion(self):
        yield simpy.AllOf(self.env, self.sources)
        yield simpy.AllOf(self.env, self.jobs)

    def run(self):
        for name in self.signal_names:
            road = self.roads[name]
            self.env.process(road.controller())
            self.env.process(self.car_server(road))
            self.env.process(self.pedestrian_server(road))
        self.sources.append(self.env.process(self.source('car', 'A', self.car_rate,
                                                         self.seed, self.car_arrivals)))
        for idx, name in enumerate(self.signal_names):
            self.sources.append(self.env.process(self.source('pedestrian', name,
                                               self.pedestrian_rate, self.seed + 100 + idx,
                                               self.pedestrian_arrivals[name])))
        completed = self.env.process(self.wait_for_completion())
        if self.max_sim_time is None:
            self.env.run(until=completed)
        else:
            deadline = self.env.timeout(self.max_sim_time - self.env.now)
            self.env.run(until=completed | deadline)
            # Finish events at the deadline, including callbacks scheduled at that same time.
            while not completed.processed and self.env.peek() == self.max_sim_time:
                self.env.step()
            if not completed.processed:
                unfinished = [(p.id, p.segment) for p in self.people if p.finished_at is None]
                active_sources = sum(source.is_alive for source in self.sources)
                raise RuntimeError(f'max_sim_time={float(self.max_sim_time)} reached; '
                                   f'active_sources={active_sources}; unfinished={unfinished}')
        self.finished_at = float(self.env.now)
        return self

    def summary(self):
        cars = [p for p in self.people if p.kind == 'car']
        pedestrians = [p for p in self.people if p.kind == 'pedestrian']
        return {'task': self.task,
                'simulated_seconds': round(self.finished_at, 6),
                'cars_created': len(cars),
                'cars_finished': sum(p.finished_at is not None for p in cars),
                'pedestrians_created': len(pedestrians),
                'pedestrians_finished': sum(p.finished_at is not None for p in pedestrians),
                'mean_car_trip_seconds': round(sum(p.trip_time for p in cars) / len(cars), 3) if cars else None,
                'max_occupancy': {n: max((k for _, k in r.occupancy_log), default=0)
                                  for n, r in self.roads.items() if r.free is not None}}

import argparse
import csv
from pathlib import Path


def graph(output='task4_pedestrian_sensitivity.png', rates=(0, 90, 180, 360, 720), repeats=5):
    # Fixed traffic signal: identical car arrivals for all pedestrian intensities.
    baseline = Simulation('4', seed=42, horizon=600, pedestrian_rate=0).run()
    arrivals = [p.created_at for p in baseline.people if p.kind == 'car']
    points = []
    for rate in rates:
        values = []
        for repeat in range(repeats):
            model = Simulation('4', seed=100 + repeat, horizon=600, car_arrivals=arrivals,
                               pedestrian_rate=rate).run()
            values.append(model.summary()['mean_car_trip_seconds'])
        points.append((rate, sum(values) / len(values)))
    csv_path = Path(output).with_suffix('.csv')
    with csv_path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['pedestrians_per_hour', 'mean_car_trip_seconds'])
        writer.writerows(points)
    try:
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise RuntimeError('Install requirements.txt to generate the plot') from exc
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.plot([row[0] for row in points], [row[1] for row in points], marker='o')
    ax.set(title='Fixed signal: mean car travel time vs pedestrian demand',
           xlabel='Pedestrians per hour', ylabel='Mean car trip time (s)')
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(output, dpi=150)
    plt.close(fig)
    print('Saved:', output, 'and', csv_path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plot', action='store_true')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    if args.plot:
        graph()
    else:
        sim = Simulation('4', car_arrivals=[0, 0, 0],
                         pedestrian_arrivals=[1, 1], cars_at_stop_line=True,
                         verbose=args.verbose).run()
        print(sim.summary())
        for p in sim.people:
            print(p.id, p.crossing_start, p.crossing_end)


if __name__ == '__main__':
    main()
