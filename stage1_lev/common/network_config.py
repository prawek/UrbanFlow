"""Конфигурация направленной дорожной сети и входящего спроса.

Связи задаются объектами. Имена служат идентификаторами для журналов и
обмена данными. Длины измеряются в метрах, скорости в м/с, время в секундах.
"""

from collections import defaultdict, deque
from dataclasses import asdict, dataclass, replace
from math import isclose

from .data import validate_number


@dataclass(frozen=True, eq=False)
class SourceConfig:
    """Параметры независимого пуассоновского источника участников."""

    # Идентификатор источника для журнала и группировки результатов.
    name: str
    # Участники в час. Ноль отключает случайные поступления.
    rate: float
    # Смещение seed запуска. Разные фактические seed разделяют потоки:
    # одинаковый seed воспроизвёл бы одну и ту же последовательность случайных чисел.
    seed: int


@dataclass(frozen=True, eq=False)
class JunctionConfig:
    """Геометрия перекрёстка и план местного светофора.

    Длина и скорость проезда общие для подходов. Каждая автомобильная фаза
    обслуживает один подход, а фазы из non_vehicle_phases закрывают все подходы.
    """

    # Идентификатор перекрёстка.
    name: str
    # Расстояние от стоп-линии до выхода, м.
    length: float
    # Скорость на перекрёстке, м/с.
    speed: float
    # Цикл из пар (имя фазы, длительность в секундах).
    phases: tuple[tuple[str, float], ...]
    # Индекс фазы, активной при t=0.
    initial_phase: int = 0
    # Время, уже прошедшее в начальной фазе к t=0, с.
    initial_elapsed: float = 0
    # Имена интервалов без разрешённых автомобильных подходов.
    non_vehicle_phases: tuple[str, ...] = ()

    @property
    def travel_time(self):
        """Время от стоп-линии до выхода в секундах (длина / скорость)."""
        return self.length / self.speed

    def validate(self, approaches):
        """Сверяет фазы с подходами, выделенными входящими участками."""
        validate_number("Длина проезда перекрёстка", self.length)
        validate_number("Скорость проезда перекрёстка", self.speed)
        names = [name for name, _ in self.phases]
        inactive = set(self.non_vehicle_phases)
        if (not approaches or len(set(names)) != len(names) or inactive & approaches
                or set(names) != approaches | inactive):
            raise ValueError("Каждому подходу нужна ровно одна собственная фаза")
        for name, duration in self.phases:
            validate_number("Длительность фазы", duration)
            if name in approaches and duration < self.travel_time:
                raise ValueError("Фаза должна вмещать полный проезд перекрёстка")
        if type(self.initial_phase) is not int or not 0 <= self.initial_phase < len(self.phases):
            raise ValueError("Неверный индекс начальной фазы")
        validate_number("Прошедшее время начальной фазы", self.initial_elapsed, allow_zero=True)
        if self.initial_elapsed >= self.phases[self.initial_phase][1]:
            raise ValueError("Начальная фаза ещё не должна закончиться")


@dataclass(frozen=True, eq=False)
class LinkConfig:
    """Направленный участок до стоп-линии выходного перекрёстка."""

    # Идентификатор участка.
    name: str
    # Длина до стоп-линии, м. Проезд выходного перекрёстка учитывается отдельно.
    approach_length: float
    # Свободная скорость на участке, м/с.
    speed: float
    # Число мест для автомобилей и резервов.
    capacity: int
    # Перекрёсток в начале участка или источник на границе сети.
    upstream: SourceConfig | JunctionConfig
    # Перекрёсток, у стоп-линии которого заканчивается участок.
    downstream: JunctionConfig
    # Имя подхода и соответствующей автомобильной фазы на downstream.
    downstream_side: str

    @property
    def travel_time(self):
        """Время движения до стоп-линии в секундах (длина / скорость)."""
        return self.approach_length / self.speed

    def validate(self):
        validate_number("Длина участка", self.approach_length, allow_zero=True)
        validate_number("Скорость на участке", self.speed)
        if type(self.capacity) is not int or self.capacity <= 0:
            raise ValueError("Вместимость должна быть положительным целым числом")


@dataclass(frozen=True, eq=False)
class ExitConfig:
    """Свободный выход из сети: идентификатор и перекрёсток, с которого он доступен."""

    name: str
    junction: JunctionConfig


@dataclass(frozen=True)
class MovementConfig:
    """Один манёвр от входящего участка к следующему участку или выходу.

    Вероятность условна на входящий участок. Для каждого используемого входа
    сумма равна единице. Нулевая вероятность исключает манёвр из выбора.
    Связи вынесены в сеть, чтобы граф мог содержать циклы без взаимных ссылок
    между объектами LinkConfig.
    """

    # Участок, с которого автомобиль подходит к стоп-линии.
    incoming: LinkConfig
    # Следующий участок, начинающийся на том же перекрёстке, или его свободный выход.
    target: LinkConfig | ExitConfig
    # Вероятность выбора для автомобиля с incoming.
    probability: float


def _validate_probabilities(choices):
    if not isclose(sum(choice.probability for choice in choices), 1, rel_tol=0, abs_tol=1e-12):
        raise ValueError("Сумма вероятностей выбора должна равняться 1")


@dataclass(frozen=True)
class NetworkConfig:
    """Граф, источники и допустимые манёвры.

    Ссылки должны вести к тем же экземплярам объектов в коллекциях сети.
    """

    # Направленные участки, включая поступления с границы сети.
    segments: tuple[LinkConfig, ...]
    # Перекрёстки с планами светофоров.
    intersections: tuple[JunctionConfig, ...]
    # Источники спроса. У автомобильного источника один входящий участок.
    sources: tuple[SourceConfig, ...]
    # Свободные выходы.
    exits: tuple[ExitConfig, ...]
    # Локальные манёвры с вероятностями по входящему участку.
    movements: tuple[MovementConfig, ...]
    # Исключительная верхняя граница поступления участников в секундах.
    horizon_s: float = 600
    # Смещение seed, из которого создаются генераторы выбора манёвров для машин.
    movement_seed: int = 4

    def validate(self):
        """Проверяет параметры, ссылки графа и правила маршрутизации."""
        validate_number("Горизонт генерации", self.horizon_s)
        for entries in (self.segments, self.intersections, self.sources, self.exits):
            names = [entry.name for entry in entries]
            if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
                raise ValueError("Имена объектов одного типа должны быть непустыми и различаться")
        if not self.sources or not self.segments or not self.intersections or not self.exits:
            raise ValueError("Нужны источники, участки, перекрёстки и выходы")
        segments = set(self.segments)
        junctions = set(self.intersections)
        sources = set(self.sources)
        exits = set(self.exits)
        approaches = defaultdict(set)
        entry_links = {}
        for link in self.segments:
            link.validate()
            if link.upstream not in sources | junctions or link.downstream not in junctions:
                raise ValueError("Конец участка ссылается на незарегистрированный объект сети")
            if link.downstream_side in approaches[link.downstream]:
                raise ValueError("У подхода должен быть один входящий участок")
            approaches[link.downstream].add(link.downstream_side)
            if link.upstream in sources:
                if link.upstream in entry_links:
                    raise ValueError("У источника должен быть один входящий участок")
                entry_links[link.upstream] = link
        for junction in self.intersections:
            junction.validate(approaches[junction])
        if entry_links.keys() != sources:
            raise ValueError("У источника должен быть входящий участок")
        if any(exit.junction not in junctions for exit in self.exits):
            raise ValueError("Выход ссылается на незарегистрированный перекрёсток")
        seeds = [source.seed for source in self.sources] + [self.movement_seed]
        if any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds):
            raise ValueError("Источникам и выбору пути нужны разные целочисленные seed")
        for source in self.sources:
            validate_number("Интенсивность источника", source.rate, allow_zero=True)

        self._validate_movements(segments, exits, entry_links.values())

    def _validate_movements(self, segments, exits, entry_links):
        choices = defaultdict(list)
        predecessors = defaultdict(set)
        can_exit = set()
        pairs = set()
        for movement in self.movements:
            incoming, target = movement.incoming, movement.target
            validate_number("Вероятность манёвра", movement.probability, allow_zero=True)
            if incoming not in segments or target not in segments | exits or target is incoming:
                raise ValueError("Манёвр должен соединять разные известные участки или вести к выходу")
            origin = target.junction if target in exits else target.upstream
            if incoming.downstream is not origin or (incoming, target) in pairs or movement.probability > 1:
                raise ValueError("Неверная связь, повтор манёвра или вероятность вне [0, 1]")
            pairs.add((incoming, target))
            choices[incoming].append(movement)
            if movement.probability > 0:
                if target in exits:
                    can_exit.add(incoming)
                else:
                    predecessors[target].add(incoming)

        for options in choices.values():
            _validate_probabilities(options)

        queue = deque(can_exit)
        while queue:
            for previous in predecessors[queue.popleft()] - can_exit:
                can_exit.add(previous)
                queue.append(previous)

        reachable = set(entry_links)
        queue = deque(reachable)
        while queue:
            link = queue.popleft()
            for movement in choices[link]:
                target = movement.target
                if movement.probability > 0 and target in segments and target not in reachable:
                    reachable.add(target)
                    queue.append(target)
        if not reachable <= can_exit:
            raise ValueError("Из каждого достижимого участка должен существовать путь к выходу")

    def with_topology(self, *, junctions=None, links=None):
        """Заменяет объекты и перепривязывает все ссылки в копии графа."""
        junctions = junctions or {}
        links = links or {}
        updated_links = {}
        for previous in self.segments:
            link = links.get(previous, previous)
            updated_links[previous] = replace(
                link, upstream=junctions.get(link.upstream, link.upstream),
                downstream=junctions.get(link.downstream, link.downstream),
            )
        updated_exits = {exit: replace(exit, junction=junctions.get(exit.junction, exit.junction))
                         for exit in self.exits}
        targets = {**updated_links, **updated_exits}
        return replace(
            self, segments=tuple(updated_links.values()), exits=tuple(updated_exits.values()),
            intersections=tuple(junctions.get(junction, junction) for junction in self.intersections),
            movements=tuple(replace(movement, incoming=updated_links[movement.incoming],
                                    target=targets[movement.target]) for movement in self.movements),
        )

    def parameters(self, seed):
        """Сериализует связи по именам и записывает фактические seed запуска."""
        return {
            "horizon_s": self.horizon_s, "movement_seed": seed + self.movement_seed,
            "segments": [
                {"name": link.name, "approach_length": link.approach_length, "speed": link.speed,
                 "capacity": link.capacity, "upstream": link.upstream.name,
                 "downstream": link.downstream.name, "downstream_side": link.downstream_side}
                for link in self.segments
            ],
            "intersections": [
                {**asdict(junction), "phases": [list(phase) for phase in junction.phases],
                 "approaches": {link.downstream_side: link.name for link in self.segments
                                if link.downstream is junction},
                 "exits": [exit.name for exit in self.exits if exit.junction is junction],
                 "non_vehicle_phases": list(junction.non_vehicle_phases)}
                for junction in self.intersections
            ],
            "sources": [
                {**asdict(source), "seed": seed + source.seed,
                 "segment": next(link.name for link in self.segments if link.upstream is source)}
                for source in self.sources
            ],
            "movements": [
                {"incoming": move.incoming.name, "target": move.target.name,
                 "target_type": "exit" if isinstance(move.target, ExitConfig) else "segment",
                 "probability": move.probability} for move in self.movements
            ],
        }
