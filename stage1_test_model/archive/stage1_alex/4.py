"""Автомобильная и пешеходная FIFO-очереди у регулируемого перехода."""
import csv
import math
import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Any, Callable, Generator
import simpy
from simpy import Timeout


class Kind(str, Enum):
    CAR = "car"
    PEDESTRIAN = "pedestrian"


class LightPhase(str, Enum):
    VEHICLES = "vehicles"
    PEDESTRIANS = "pedestrians"


@dataclass(init=False)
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
        self.route_finished_event = env.event()

    @property
    def travel_time(self) -> float | None:
        if self.crossing_finished_at is None:
            return None
        return self.crossing_finished_at - self.appeared_at

    def duration(self, distance: float) -> float:
        return distance / self.speed

    def approach_crossing(self, distance: float):
        if distance > 0:
            yield self.env.timeout(self.duration(distance))
        self.queue_entered_at = float(self.env.now)
        print(f"time={self.env.now:.3f}, id={self.id}, kind={self.kind.value}, queued")
        yield self.queue.put(self)

    def run(self, distance: float):
        yield from self.approach_crossing(distance)
        yield self.route_finished_event
        self.crossing_finished_at = float(self.env.now)
        print(f"time={self.env.now:.3f}, id={self.id}, kind={self.kind.value}, finished")


class Car(Participant):
    def __init__(self, env: simpy.Environment, queue: simpy.Store, id: int, appeared_at: float) -> None:
        super().__init__(env, queue, id, Kind.CAR, appeared_at)
        self.speed = 15.0

    def serve_crossing(self, light_phase_controller, crossing_length):
        while True:
            car = yield self.queue.get()
            crossing_duration = car.duration(crossing_length)
            while (
                light_phase_controller.phase is not LightPhase.VEHICLES
                or self.env.now + crossing_duration > light_phase_controller.phase_ends_at
            ):
                yield light_phase_controller.phase_changed_event
            car.crossing_started_at = float(self.env.now)
            print(f"time={self.env.now:.3f}, id={car.id}, kind={car.kind.value}, crossing_started")
            yield self.env.timeout(crossing_duration)
            car.route_finished_event.succeed()


class Pedestrian(Participant):
    def __init__(self, env: simpy.Environment, queue: simpy.Store, id: int, appeared_at: float) -> None:
        super().__init__(env, queue, id, Kind.PEDESTRIAN, appeared_at)
        self.speed = 1.4

    def serve_crossing(self, light_phase_controller, crossing_length):
        while True:
            light_phase = yield light_phase_controller.phase_changed_event
            if light_phase is not LightPhase.PEDESTRIANS:
                continue
            ready = [
                p for p in self.queue.items
                if p.queue_entered_at is not None and p.queue_entered_at < self.env.now
            ]
            if not ready:
                continue
            group = []
            for _ in ready:
                group.append((yield self.queue.get()))
            for pedestrian in group:
                pedestrian.crossing_started_at = float(self.env.now)
                print(f"time={self.env.now:.3f}, id={pedestrian.id}, kind={pedestrian.kind.value}, event=crossing_started")
            yield self.env.timeout(group[0].duration(crossing_length))
            for pedestrian in group:
                pedestrian.route_finished_event.succeed()


@dataclass
class Journal:
    participants: list[Participant] = field(default_factory=list)
    finished_at: float = 0.0

    def count(self, kind: Kind) -> int:
        return sum(p.kind == kind for p in self.participants)

    def count_finished(self) -> int:
        return sum(p.crossing_finished_at is not None for p in self.participants)

    def car_travel_times(self) -> list[float]:
        return [
            p.travel_time for p in self.participants
            if p.kind is Kind.CAR and p.travel_time is not None
        ]

    def average_car_travel_time(self) -> float:
        times = self.car_travel_times()
        if not times:
            raise ValueError("Нельзя вычислить среднее время: в модели нет завершивших маршрут автомобилей")
        return sum(times) / len(times)


def poisson_source(
    env: simpy.Environment,
    kind: Kind,
    rate_per_hour: float,
    horizon_s: float,
    rng: random.Random,
    spawn: Callable[..., None],
):
    if not math.isfinite(rate_per_hour) or rate_per_hour < 0:
        raise ValueError("Интенсивность потока должна быть конечной и неотрицательной")
    if rate_per_hour == 0:
        yield env.timeout(max(0.0, horizon_s - env.now))
        return
    rate_per_second = rate_per_hour / 3600.0
    while True:
        interval = rng.expovariate(rate_per_second)
        if env.now + interval >= horizon_s:
            yield env.timeout(horizon_s - env.now)
            return
        yield env.timeout(interval)
        spawn(kind)


def scheduled_source(env: simpy.Environment, kind: Kind, arrivals: tuple[float, ...], spawn: Callable[..., None]):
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


class SignalizedCrossingSimulation:
    def __init__(
        self,
        *,
        env,
        seed: int = 42,
        horizon_s: float = 600.0,
        intersection_approach_length: float = 150.0,
        car_crossing_length: float = 30.0,
        pedestrian_crossing_length: float = 7.0,
        car_arrivals: Iterable[float] | None = None,
        pedestrian_arrivals: Iterable[float] | None = None,
        car_rate_per_hour: float = 360.0,
        pedestrian_rate_per_hour: float = 180.0,
        is_car_at_stop_line: bool = False,
    ) -> None:
        self.env = env
        self.journal = Journal()
        self.seed = seed
        
        if not math.isfinite(horizon_s) or horizon_s <= 0:
            raise ValueError("Горизонт генерации должен быть конечным положительным числом")
        if not math.isfinite(intersection_approach_length) or intersection_approach_length <= 0:
            raise ValueError("Длина подъезда к перекрёстку должна быть конечным положительным числом")
        if not math.isfinite(car_crossing_length) or car_crossing_length <= 0:
            raise ValueError("Длина проезда автомобиля должна быть конечным положительным числом")
        if not math.isfinite(pedestrian_crossing_length) or pedestrian_crossing_length <= 0:
            raise ValueError("Длина пешеходного перехода должна быть конечным положительным числом")
            
        if not math.isfinite(car_rate_per_hour) or car_rate_per_hour < 0:
            raise ValueError("Интенсивность автомобилей должна быть конечной и неотрицательной")
        if not math.isfinite(pedestrian_rate_per_hour) or pedestrian_rate_per_hour < 0:
            raise ValueError("Интенсивность пешеходов должна быть конечной и неотрицательной")

        self.horizon_s = horizon_s
        self.car_rate_per_hour = car_rate_per_hour
        self.pedestrian_rate_per_hour = pedestrian_rate_per_hour
        self.is_car_at_stop_line = is_car_at_stop_line
        self.car_intersection_approach_length = intersection_approach_length
        self.car_crossing_length = car_crossing_length
        self.pedestrian_crossing_length = pedestrian_crossing_length
        
        self.car_arrivals = None if car_arrivals is None else tuple(car_arrivals)
        self.pedestrian_arrivals = None if pedestrian_arrivals is None else tuple(pedestrian_arrivals)
        
        for arrivals in (self.car_arrivals, self.pedestrian_arrivals):
            if arrivals is not None and any(not math.isfinite(time) or time < 0 for time in arrivals):
                raise ValueError("Время появления должно быть конечным и неотрицательным")

    def now(self) -> float:
        return float(self.env.now)

    def run(self) -> Journal:
        car_queue = simpy.Store(self.env)
        pedestrian_queue = simpy.Store(self.env)
        light_phase_controller = PhaseController(self.env)
        participant_processes: list[simpy.Process] = []

        def spawn(kind: Kind) -> None:
            participant_id = self.journal.count(kind) + 1
            if kind == Kind.CAR:
                participant = Car(self.env, car_queue, participant_id, self.now())
                distance = 0.0 if self.is_car_at_stop_line else self.car_intersection_approach_length
                crossing_length = self.car_crossing_length
            else:
                participant = Pedestrian(self.env, pedestrian_queue, participant_id, self.now())
                distance = 0.0
                crossing_length = self.pedestrian_crossing_length
                
            self.journal.participants.append(participant)
            print(f"time={self.now():.3f}, id={participant.id}, kind={participant.kind.value}, appeared")
            
            if participant_id == 1:
                self.env.process(participant.serve_crossing(light_phase_controller, crossing_length))
            participant_processes.append(self.env.process(participant.run(distance)))

        sources = []
        for kind, arrivals, rate, stream_seed in (
            (Kind.CAR, self.car_arrivals, self.car_rate_per_hour, self.seed),
            (Kind.PEDESTRIAN, self.pedestrian_arrivals, self.pedestrian_rate_per_hour, self.seed + 1),
        ):
            process = self.env.process(self.source(kind, arrivals, rate, stream_seed, spawn))
            sources.append(process)

        self.env.process(light_phase_controller.run())
        self.env.run(until=simpy.AllOf(self.env, sources))
        self.env.run(until=simpy.AllOf(self.env, participant_processes))
        self.journal.finished_at = self.now()
        return self.journal

    def source(self, kind, arrivals, rate, stream_seed, spawn: Callable[..., None]) -> Generator[Timeout, Any, None]:
        if arrivals is not None:
            return scheduled_source(self.env, kind, arrivals, spawn)
        return poisson_source(self.env, kind, rate, self.horizon_s, random.Random(stream_seed), spawn)



@dataclass(frozen=True)
class ExperimentPoint:
    pedestrian_rate_per_hour: float
    average_car_travel_time_s: float
    car_count: int
    replications: int


def run_pedestrian_intensity_experiment(
    pedestrian_rates: Iterable[float] = (0, 60, 120, 180, 240, 300, 360),
    *,
    car_rate_per_hour: float = 360.0,
    replications: int = 5,
    seed: int = 42,
    horizon_s: float = 600.0,
) -> list[ExperimentPoint]:
    """Проводит серию независимых запусков при фиксированном потоке автомобилей.

    Для каждой интенсивности используются отдельные Environment. В пределах
    одного номера повторения seed автомобилей одинаков, поэтому автомобильный
    поток не меняется при сравнении интенсивностей пешеходов.
    Среднее считается по времени проезда всех автомобилей во всех повторах.
    """
    rates = tuple(float(rate) for rate in pedestrian_rates)
    if not rates:
        raise ValueError("Нужно задать хотя бы одну интенсивность пешеходов")
    if any(not math.isfinite(rate) or rate < 0 for rate in rates):
        raise ValueError("Интенсивности пешеходов должны быть конечными и неотрицательными")
    if type(replications) is not int or replications < 1:
        raise ValueError("Число повторений должно быть положительным целым числом")
    if not math.isfinite(car_rate_per_hour) or car_rate_per_hour <= 0:
        raise ValueError("Интенсивность автомобилей должна быть положительной")

    points: list[ExperimentPoint] = []
    for pedestrian_rate in rates:
        all_car_times: list[float] = []
        total_cars = 0
        for repetition in range(replications):
            simulation = SignalizedCrossingSimulation(
                env=simpy.Environment(),
                seed=seed + repetition,
                horizon_s=horizon_s,
                car_rate_per_hour=car_rate_per_hour,
                pedestrian_rate_per_hour=pedestrian_rate,
            )
            journal = simulation.run()
            car_times = journal.car_travel_times()
            all_car_times.extend(car_times)
            total_cars += len(car_times)
        if not all_car_times:
            raise RuntimeError(
                f"Нет завершивших маршрут автомобилей для интенсивности {pedestrian_rate:g} пеш./ч"
            )
        points.append(ExperimentPoint(
            pedestrian_rate_per_hour=pedestrian_rate,
            average_car_travel_time_s=sum(all_car_times) / len(all_car_times),
            car_count=total_cars,
            replications=replications,
        ))
    return points


def save_experiment_csv(
    results: Iterable[ExperimentPoint],
    output_path: str = "task4_experiment.csv",
) -> None:
    with open(output_path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow((
            "Интенсивность пешеходов, чел/ч",
            "Среднее время проезда автомобилей, с",
            "Количество автомобилей",
            "Количество повторений",
        ))
        for point in results:
            writer.writerow((
                point.pedestrian_rate_per_hour,
                point.average_car_travel_time_s,
                point.car_count,
                point.replications,
            ))


def plot_experiment_results(
    results: Iterable[ExperimentPoint],
    output_path: str = "task4_pedestrian_intensity.png",
) -> None:
    """Строит обязательный график зависимости среднего времени от потока пешеходов."""
    points = tuple(results)
    if not points:
        raise ValueError("Нет результатов для построения графика")
    try:
        import matplotlib.pyplot as plt
    except ImportError as error:
        raise RuntimeError(
            "Для построения графика установите matplotlib: pip install matplotlib"
        ) from error

    x = [point.pedestrian_rate_per_hour for point in points]
    y = [point.average_car_travel_time_s for point in points]
    figure, axis = plt.subplots(figsize=(9, 5))
    axis.plot(x, y, marker="o", linewidth=2)
    axis.set_title("Зависимость среднего времени проезда от интенсивности пешеходов")
    axis.set_xlabel("Интенсивность потока пешеходов, чел./ч")
    axis.set_ylabel("Среднее время проезда автомобиля, с")
    axis.grid(True, alpha=0.3)
    figure.tight_layout()
    figure.savefig(output_path, dpi=160)
    plt.close(figure)


def main() -> None:
    results = run_pedestrian_intensity_experiment()
    save_experiment_csv(results)
    plot_experiment_results(results)
    print("Интенсивность пешеходов | Среднее время проезда, с | Автомобилей")
    for point in results:
        print(
            f"{point.pedestrian_rate_per_hour:8.1f} | "
            f"{point.average_car_travel_time_s:24.3f} | {point.car_count}"
        )
    print("Сохранены task4_experiment.csv и task4_pedestrian_intensity.png")


if __name__ == "__main__":
    main()
