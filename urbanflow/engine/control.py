"""Фазы совместимых манёвров и правила продления зелёного."""

from dataclasses import dataclass
from itertools import combinations
from typing import ClassVar

from .data import validate_number
from .network_config import CrossingConfig, MovementConfig
from .signals import PhaseController


@dataclass(frozen=True)
class Phase:
    """Разрешённые манёвры и номинальная длительность зелёного в секундах."""
    name: str
    movements: tuple[MovementConfig, ...]
    green_s: float
    # Выделенная пешеходная фаза закрывает все автомобильные манёвры.
    crossings: tuple[CrossingConfig, ...] = ()


@dataclass(frozen=True)
class SignalPlan:
    """Цикл одного узла. Интервалы в секундах следуют за каждой фазой."""
    phases: tuple[Phase, ...]
    # Разрешённые пары с разных подходов. Неизвестная пара считается конфликтной.
    compatible: frozenset[frozenset[MovementConfig]] = frozenset()
    yellow_s: float = 3
    clearance_s: float = 1
    # Максимальная пауза между возможностями начать полный проезд или переход.
    # Свободное место на следующем участке и позиция в FIFO проверяются отдельно.
    max_vehicle_wait_s: float | None = None
    max_pedestrian_wait_s: float | None = None

    def validate(self, junction, movements, crossings=()):
        validate_number("Жёлтый сигнал", self.yellow_s, allow_zero=True)
        validate_number("Защитный интервал", self.clearance_s, allow_zero=True)
        for limit in (self.max_vehicle_wait_s, self.max_pedestrian_wait_s):
            if limit is not None:
                validate_number("Предел ожидания", limit)
        allowed = set(movements)
        served = set()
        pedestrians = set()
        names = set()
        for pair in self.compatible:
            if len(pair) != 2 or not pair <= allowed:
                raise ValueError(f"{junction.name} — неизвестная пара манёвров")
        for phase in self.phases:
            validate_number("Длительность зелёного", phase.green_s)
            if (not phase.name or phase.name in names
                    or (not phase.movements and not phase.crossings
                        and phase.name not in junction.non_vehicle_phases)
                    or (phase.movements and phase.green_s < junction.travel_time)):
                raise ValueError(f"{junction.name} — проверьте фазу {phase.name}")
            for crossing in phase.crossings:
                if (phase.movements or crossing in pedestrians or crossing.junction is not junction
                        or phase.green_s < crossing.crossing_s):
                    raise ValueError(f"{junction.name} — проверьте пешеходную фазу {phase.name}")
                pedestrians.add(crossing)
            names.add(phase.name)
            for a, b in combinations(phase.movements, 2):
                if a.target is b.target or (a.incoming is not b.incoming
                                            and frozenset((a, b)) not in self.compatible):
                    raise ValueError(f"{junction.name} — конфликт манёвров в фазе {phase.name}")
            served.update(phase.movements)
        if served != allowed or not served:
            raise ValueError(f"{junction.name} — фазы должны обслуживать все активные манёвры узла")
        if pedestrians != set(crossings):
            raise ValueError(f"{junction.name} — каждый переход требует своей разрешающей фазы")

    def parameters(self):
        return {
            "yellow_s": self.yellow_s, "clearance_s": self.clearance_s,
            "max_vehicle_wait_s": self.max_vehicle_wait_s,
            "max_pedestrian_wait_s": self.max_pedestrian_wait_s,
            "phases": [
                {"name": p.name, "green_s": p.green_s,
                 "crossings": [c.name for c in p.crossings],
                 "movements": [(m.incoming.name, m.target.name) for m in p.movements]}
                for p in self.phases
            ],
        }


class Fixed:
    """Номинальная длительность каждой фазы без чтения датчиков."""
    actuated = False

    def bounds(self, green_s, travel_s):
        return green_s, green_s


@dataclass(frozen=True)
class BinaryActuated:
    """Продлевает зелёный при наличии запроса до верхней границы."""
    count_vehicles: ClassVar[bool] = False
    actuated: ClassVar[bool] = True
    # Границы относительно номинала. Минимум вмещает хотя бы один проезд.
    minimum_ratio: float = 0.6
    maximum_ratio: float = 1.4

    def bounds(self, green_s, travel_s):
        validate_number("Минимальная доля зелёного", self.minimum_ratio)
        validate_number("Максимальная доля зелёного", self.maximum_ratio)
        if self.minimum_ratio > 1 or self.maximum_ratio < 1:
            raise ValueError("Номинальное зелёное должно лежать между границами")
        return max(travel_s, green_s * self.minimum_ratio), green_s * self.maximum_ratio

    def extend(self, *, current: bool, competing: bool):
        return current


@dataclass(frozen=True)
class QueueAware(BinaryActuated):
    """Сравнивает число запросов с учётом самого долгого ожидания."""
    count_vehicles: ClassVar[bool] = True
    # Дополнительный вес одной секунды ожидания относительно одного участника.
    wait_weight: float = 1 / 30

    def __post_init__(self):
        validate_number("Вес ожидания", self.wait_weight, allow_zero=True)

    def score(self, count, oldest_wait_s):
        return count + self.wait_weight * oldest_wait_s

    def extend(self, *, current: float, competing: float):
        return current > competing


class MovementSignal(PhaseController):
    """Процесс светофора. Контроллер видит только показания датчиков."""
    def __init__(self, env, result, junction, plan, policy, roads):
        super().__init__(env, result, f"traffic_light:{junction.name}",
                         [(p.name, p.green_s) for p in plan.phases])
        self.plan = plan
        self.policy = policy
        self.active = ()
        self.travel_s = junction.travel_time
        self.bounds = {p: policy.bounds(p.green_s, self.travel_s) if p.movements
                       else (p.green_s, p.green_s) for p in plan.phases}
        self.queues = {m: roads[m.incoming].queues[m] for p in plan.phases for m in p.movements}
        self.roads = roads
        self.waiting = {c: {} for p in plan.phases for c in p.crossings}
        self.open_crossings = ()
        self.gap_s = plan.yellow_s + plan.clearance_s
        self.deadlines = {}
        self.required_s = {}
        minimum_cycle = sum(low + self.gap_s for low, _ in self.bounds.values())
        for phase in plan.phases:
            if not phase.movements and not phase.crossings:
                continue
            limit = plan.max_pedestrian_wait_s if phase.crossings else plan.max_vehicle_wait_s
            if limit is None:
                continue
            required = max((c.crossing_s for c in phase.crossings), default=self.travel_s)
            # Опоздавший на конец зелёного ждёт остаток фазы и весь красный.
            if minimum_cycle - self.bounds[phase][0] + required > limit + 1e-9:
                raise ValueError(f"{junction.name}/{phase.name} — предел ожидания недостижим")
            self.required_s[phase] = required
            self.deadlines[phase] = limit

    def allows(self, movement, duration):
        return movement in self.active and super().allows(self.phase, duration)

    def walk(self, crossing, person):
        """Запрос остаётся на кнопке до фактического начала перехода."""
        requests = self.waiting[crossing]
        requests[person.id] = self.env.now
        self.result.record(self.env.now, person.id, "pedestrian", f"requested:{crossing.name}")
        while (crossing not in self.open_crossings
               or not super().allows(self.phase, crossing.crossing_s)):
            yield self.changed
        del requests[person.id]
        person.started_at = float(self.env.now)
        self.result.record(self.env.now, person.id, "pedestrian", f"started:{crossing.name}")
        yield self.env.timeout(crossing.crossing_s)
        person.arrived_at = float(self.env.now)
        self.result.record(self.env.now, person.id, "pedestrian", f"finished:{crossing.name}")

    def extension_budget(self, index):
        """Сколько можно продлить фазу, сохранив сроки всех следующих фаз."""
        phases = self.plan.phases
        earliest = self.env.now + self.gap_s
        budget = float("inf")
        for other in phases[index + 1:] + phases[:index]:
            if other in self.deadlines:
                budget = min(budget, self.deadlines[other] - earliest)
            earliest += self.bounds[other][0] + self.gap_s
        return max(0, budget)

    def should_extend(self, phase):
        def reading(p):
            if not self.policy.count_vehicles:
                return (any(self.queues[m].items for m in p.movements)
                        or any(self.waiting[c] for c in p.crossings))
            count = 0
            oldest = self.env.now
            for m in p.movements:
                items = self.queues[m].items
                if items:
                    count += len(items)
                    oldest = min(oldest, self.roads[m.incoming].visits[items[0].id].queue_entered_at)
            for crossing in p.crossings:
                requests = self.waiting[crossing]
                if requests:
                    count += len(requests)
                    oldest = min(oldest, next(iter(requests.values())))
            return self.policy.score(count, self.env.now - oldest)

        competing = max((reading(p) for p in self.plan.phases if p is not phase), default=False)
        return self.policy.extend(current=reading(phase), competing=competing)

    def run(self):
        while True:
            for index, phase in enumerate(self.plan.phases):
                if (phase.crossings and self.policy.actuated
                        and not any(self.waiting[c] for c in phase.crossings)):
                    if phase in self.deadlines:
                        self.deadlines[phase] = self.env.now + self.plan.max_pedestrian_wait_s
                    continue
                minimum, maximum = self.bounds[phase]
                self.active = phase.movements
                self.open_crossings = phase.crossings
                self.switch(phase.name, minimum)
                yield self.env.timeout(minimum)
                remaining = min(maximum - minimum, self.extension_budget(index))
                while remaining >= self.travel_s and self.should_extend(phase):
                    step = min(remaining, max(3.0, self.travel_s))
                    if remaining - step < self.travel_s:
                        step = remaining
                    remaining -= step
                    self.phase_ends_at = self.env.now + step
                    previous = self.changed
                    self.changed = self.env.event()
                    previous.succeed(phase.name)
                    yield self.env.timeout(step)
                self.active = ()
                self.open_crossings = ()
                if phase in self.deadlines:
                    limit = (self.plan.max_pedestrian_wait_s if phase.crossings
                             else self.plan.max_vehicle_wait_s)
                    self.deadlines[phase] = self.env.now + limit - self.required_s[phase]
                for label, duration in (("yellow", self.plan.yellow_s),
                                        ("clearance", self.plan.clearance_s)):
                    if duration:
                        self.switch(f"{label}/{phase.name}", duration)
                        yield self.env.timeout(duration)
