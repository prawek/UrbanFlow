"""Публичные настройки сети с несколькими источниками и фиксированными маршрутами.

Сначала задаются участки LinkConfig, затем их выходные перекрёстки
JunctionConfig, источники SourceConfig и маршруты RouteConfig. Связи между
объектами задаются именами; NetworkConfig.validate() проверяет весь граф.
Длины измеряются в метрах, скорости — в м/с, времена — в секундах от начала
симуляции. Интенсивности источников задаются в автомобилях в час.
"""

from dataclasses import asdict, dataclass
from math import isclose

from .data import Route, validate_number


@dataclass(frozen=True)
class LinkConfig:
    """Направленный участок дороги от входа в сеть или выхода перекрёстка.

    Участок заканчивается стоп-линией следующего перекрёстка. Его длина
    не включает проезд самих перекрёстков. Вместимость учитывает не только
    движение и очередь, но и резервы въезжающих машин; выезжающая машина
    освобождает место после полного проезда выходного перекрёстка.
    """

    # Уникальное имя участка, на которое ссылаются подходы, источники и маршруты.
    name: str
    # Длина до стоп-линии, м; у I1_I2 это L12, у I2_I3 — L23.
    approach_length: float
    # Скорость движения по участку, м/с; время движения = approach_length / speed.
    speed: float
    # Положительное целое число мест, включая занятые машины и резервы.
    capacity: int
    # Имя перекрёстка в начале участка; None означает внешний вход в сеть.
    upstream: str | None = None

    def validate(self):
        """Проверяет имя, длину, скорость и конечную положительную вместимость."""
        if not self.name:
            raise ValueError("У участка должно быть имя")
        validate_number("Длина участка", self.approach_length, allow_zero=True)
        validate_number("Скорость на участке", self.speed)
        if type(self.capacity) is not int or self.capacity <= 0:
            raise ValueError("Вместимость должна быть положительным целым числом")


@dataclass(frozen=True)
class JunctionConfig:
    """Подходы, геометрия и независимый светофор одного перекрёстка.

    Все подходы используют общие length и speed: в этой учебной модели
    время проезда одинаково для всех поворотов и направлений. Каждому
    подходу соответствует одна фаза; зелёный одновременно только у него.
    Через перекрёсток одновременно проезжает не более одной машины.
    """

    # Уникальное имя перекрёстка; используется в LinkConfig.upstream и журнале.
    name: str
    # Имя подхода -> имя входящего участка. Например, {"west": "I1_I2"}:
    # машина подходит с запада и едет на восток; повороты делят очередь участка.
    approaches: dict[str, str]
    # Расстояние от стоп-линии до полного выхода с перекрёстка, м.
    length: float
    # Скорость проезда перекрёстка, м/с, общая для всех подходов.
    speed: float
    # Повторяемый цикл (имя подхода, длительность зелёного в секундах).
    # Порядок пар задаёт порядок фаз; каждая должна вмещать полный проезд.
    phases: tuple[tuple[str, float], ...]
    # Имена свободных выходов из сети на этом перекрёстке, например north_I2.
    # RouteConfig.exit должен указывать один из выходов последнего перекрёстка.
    exits: tuple[str, ...] = ()
    # Индекс фазы из phases, активной в t=0; нумерация с нуля.
    initial_phase: int = 0
    # Уже прошедшее к t=0 время начальной фазы, с, строго меньше её длительности.
    # Её первый остаток равен duration - initial_elapsed; далее фазы идут целиком.
    initial_elapsed: float = 0

    @property
    def travel_time(self):
        """Время проезда от стоп-линии до выхода, с, для любого подхода."""
        return self.length / self.speed

    def validate(self):
        """Проверяет геометрию, соответствие фаз подходам и начальное состояние."""
        if not self.name or not self.approaches:
            raise ValueError("Перекрёстку нужны имя и входные подходы")
        validate_number("Длина проезда перекрёстка", self.length)
        validate_number("Скорость проезда перекрёстка", self.speed)
        names = [name for name, _ in self.phases]
        if len(set(names)) != len(names) or set(names) != set(self.approaches):
            raise ValueError("Каждому подходу нужна ровно одна собственная фаза")
        for name, duration in self.phases:
            validate_number("Длительность фазы", duration)
            if duration < self.travel_time:
                raise ValueError("Фаза должна вмещать полный проезд перекрёстка")
        if type(self.initial_phase) is not int or not 0 <= self.initial_phase < len(self.phases):
            raise ValueError("Неверный индекс начальной фазы")
        validate_number("Прошедшее время начальной фазы", self.initial_elapsed, allow_zero=True)
        if self.initial_elapsed >= self.phases[self.initial_phase][1]:
            raise ValueError("Начальная фаза ещё не должна закончиться")


@dataclass(frozen=True)
class SourceConfig:
    """Независимый пуассоновский источник и его внешняя FIFO-очередь.

    Генератор создаёт автомобили в интервале 0 <= t < horizon, выдерживая
    экспоненциальный интервал перед каждым появлением, включая первое.
    Полный входной участок задерживает допуск, но не создание автомобилей.
    """

    # Уникальный идентификатор источника, например S1; сохраняется у автомобиля.
    name: str
    # Имя первого участка, на который выпускает источник; у него upstream=None.
    segment: str
    # Интенсивность, авт./ч; rate=0 отключает случайные появления этого источника.
    rate: float
    # Целочисленное смещение от seed запуска: RNG = Random(run_seed + seed).
    # Смещения всех источников и NetworkConfig.route_seed должны различаться.
    seed: int


@dataclass(frozen=True)
class RouteConfig:
    """Полный путь автомобиля от источника до свободного выхода из сети.

    Путь выбирается один раз при появлении автомобиля и не меняется в заторе.
    Порядок перекрёстков определяется выходными подходами перечисленных участков.
    Вероятности всех маршрутов одного источника должны суммироваться в 1.
    """

    # Уникальная константа Route, например Route.S1_STRAIGHT.
    name: Route
    # Имя SourceConfig, чьи автомобили могут выбрать этот маршрут.
    source: str
    # Имена участков по порядку движения; первый совпадает с SourceConfig.segment.
    # Каждый следующий начинается на выходном перекрёстке предыдущего участка.
    segments: tuple[str, ...]
    # Имя выхода из сети, объявленного в JunctionConfig.exits последнего перекрёстка.
    exit: str
    # Вероятность выбора для автомобиля этого источника, в диапазоне [0, 1].
    probability: float


@dataclass(frozen=True)
class RouteArrival:
    """Одно заданное появление вместо случайной генерации.

    Источник определяется конфигурацией маршрута. Явный выбор разрешён
    и при нулевой вероятности; run() исключает записи в time >= horizon.
    """

    # Время создания автомобиля до внешней очереди, с от начала симуляции.
    time: float
    # Маршрут задаётся константой Route и остаётся неизменным до выхода.
    route: Route

    def __post_init__(self):
        """Сразу отклоняет отрицательное/неконечное время и строку вместо Route."""
        validate_number("Время появления", self.time, allow_zero=True)
        if not isinstance(self.route, Route):
            raise ValueError("Маршрут должен быть константой Route")


@dataclass(frozen=True)
class NetworkConfig:
    """Полная конфигурация графа и случайного спроса для одного эксперимента.

    Конфигурация хранит параметры без SimPy-процессов. TrafficNetwork создаёт
    по ней RoadSegment, NetworkIntersection, SignalController и внешние очереди;
    функция запуска эксперимента создаёт генераторы по набору sources.
    Имена уникальны внутри каждого набора объектов. Перед запуском validate()
    проверяет численные параметры, связи участков и связность маршрутов.
    """

    # Все входные подходы и направленные участки между перекрёстками.
    segments: tuple[LinkConfig, ...]
    # Перекрёстки: каждый участок должен входить ровно в один их подход.
    intersections: tuple[JunctionConfig, ...]
    # Источники с отдельными RNG и разными первыми участками.
    sources: tuple[SourceConfig, ...]
    # Все возможные маршруты, включая ветви с probability=0 для явных сценариев.
    routes: tuple[RouteConfig, ...]
    # Конец поступления новых машин, с; после него ждём полного выхода всех,
    # включая внешние очереди. Граница t=horizon в поступление не входит.
    horizon: float = 600
    # Смещение seed отдельного RNG выбора маршрутов: Random(run_seed + route_seed).
    route_seed: int = 4

    def validate(self):
        """Проверяет граф и спрос; при нарушении условий поднимает ValueError."""
        validate_number("Горизонт генерации", self.horizon)
        for entries in (self.segments, self.intersections, self.sources, self.routes):
            if (not entries or any(not entry.name for entry in entries)
                    or len({entry.name for entry in entries}) != len(entries)):
                raise ValueError("Имена объектов одного типа должны быть непустыми и различаться")
        segments = {segment.name: segment for segment in self.segments}
        junctions = {junction.name: junction for junction in self.intersections}
        sources = {source.name: source for source in self.sources}
        destinations = {}
        for segment in self.segments:
            segment.validate()
            if segment.upstream is not None and segment.upstream not in junctions:
                raise ValueError("Неизвестный исходящий перекрёсток участка")
        for junction in self.intersections:
            junction.validate()
            for segment in junction.approaches.values():
                if segment not in segments or segment in destinations:
                    raise ValueError("Каждому участку нужен один известный выходной перекрёсток")
                destinations[segment] = junction.name
        if destinations.keys() != segments.keys():
            raise ValueError("Для каждого участка нужен подход к перекрёстку")
        seeds = [source.seed for source in self.sources] + [self.route_seed]
        if any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds):
            raise ValueError("Источникам и выбору маршрутов нужны отдельные целочисленные seed")
        if len({source.segment for source in self.sources}) != len(self.sources):
            raise ValueError("Каждому источнику нужен отдельный входной участок")
        for source in self.sources:
            validate_number("Интенсивность источника", source.rate, allow_zero=True)
            if source.segment not in segments or segments[source.segment].upstream is not None:
                raise ValueError("Источник должен вести на входной участок сети")
            choices = [route for route in self.routes if route.source == source.name]
            if not choices or not isclose(sum(route.probability for route in choices), 1,
                                         rel_tol=0, abs_tol=1e-12):
                raise ValueError("Вероятности маршрутов каждого источника должны давать 1")
        for route in self.routes:
            validate_number("Вероятность маршрута", route.probability, allow_zero=True)
            if route.probability > 1 or not isinstance(route.name, Route):
                raise ValueError("Неверное имя маршрута или вероятность вне [0, 1]")
            if (route.source not in sources or not route.segments
                    or any(name not in segments for name in route.segments)
                    or len(set(route.segments)) != len(route.segments)):
                raise ValueError("Маршруту нужны известный источник и путь без повторов участков")
            if route.segments[0] != sources[route.source].segment:
                raise ValueError("Маршрут должен начинаться на участке своего источника")
            for previous, following in zip(route.segments, route.segments[1:]):
                if segments[following].upstream != destinations[previous]:
                    raise ValueError("Маршрут содержит несвязанные участки")
            if route.exit not in junctions[destinations[route.segments[-1]]].exits:
                raise ValueError("Маршрут должен заканчиваться доступным выходом")

    def parameters(self, seed):
        """Возвращает JSON-совместимые настройки для summary.json.

        seed — базовое целое число из run(seed=...). В результате поля seed
        источников и route_seed содержат фактические seed RNG вместо смещений.
        """
        return {
            "horizon": self.horizon, "route_seed": seed + self.route_seed,
            "segments": [asdict(segment) for segment in self.segments],
            "intersections": [
                {**asdict(junction), "phases": [list(phase) for phase in junction.phases],
                 "exits": list(junction.exits)} for junction in self.intersections
            ],
            "sources": [{**asdict(source), "seed": seed + source.seed} for source in self.sources],
            "routes": [{**asdict(route), "name": route.name.value,
                        "segments": list(route.segments)} for route in self.routes],
        }
