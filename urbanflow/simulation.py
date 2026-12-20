"""Повторяемые опыты на одной сети с одинаковыми появлениями и выбором пути."""

from dataclasses import dataclass
from random import Random

from .engine.control import BinaryActuated, Fixed, Phase, QueueAware, SignalPlan
from .engine.data import validate_number
from .engine.flows import SourceArrival, poisson_times
from .engine.monitoring import NetworkResult
from .engine.network_config import JunctionConfig, NetworkConfig
from .engine.road_network import simulate_traffic


@dataclass(frozen=True)
class Demand:
    """Расписание внешнего спроса и начальное значение для выбора манёвров."""
    # Моменты поступления в секундах от начала моделирования.
    arrivals: tuple[SourceArrival, ...]
    # Вместе с movement_seed сети определяет последовательность выборов.
    seed: int
    # В расписании пешеходов source обозначает имя перехода.
    pedestrians: tuple[SourceArrival, ...] = ()

    @classmethod
    def sample(cls, network: NetworkConfig, *, seed: int, vehicle_profile=None):
        """Пуассоновские появления. Профиль автомобилей задают пары (конец в с, множитель)."""
        network.validate()
        constant = ((network.horizon_s, 1),)
        profile = constant if vehicle_profile is None else tuple(vehicle_profile)
        previous = 0
        for end, factor in profile:
            validate_number("Конец интервала", end)
            validate_number("Множитель потока", factor, allow_zero=True)
            if end <= previous:
                raise ValueError("Концы интервалов должны возрастать")
            previous = end
        if previous != network.horizon_s:
            raise ValueError("Профиль должен охватывать весь горизонт генерации")

        def schedule(sources, intervals):
            arrivals = []
            for source in sources:
                rng = Random(seed + source.seed)
                start = 0
                for end, factor in intervals:
                    times = poisson_times(source.rate * factor, end, rng, start_s=start)
                    arrivals.extend(SourceArrival(time=t, source=source.name) for t in times)
                    start = end
            return tuple(sorted(arrivals, key=lambda a: a.time))

        return cls(arrivals=schedule(network.sources, profile), seed=seed,
                   pedestrians=schedule(network.crossings, constant))


@dataclass(frozen=True)
class Simulation:
    """Один запуск. Повторный run создаёт новое окружение SimPy."""
    # Участки, перекрёстки и правила выбора пути.
    network: NetworkConfig
    # Можно повторно передавать один и тот же спрос при сравнении контроллеров.
    demand: Demand
    # Правило управления получает показания датчиков своего узла.
    controller: Fixed | BinaryActuated | QueueAware
    # Разрешённые совместные движения и длительности фаз по узлам.
    plans: dict[JunctionConfig, SignalPlan] | None = None

    def _approach_plans(self):
        """Переводит поочерёдные разрешения подходов в фазы манёвров."""
        plans = {}
        for node in self.network.intersections:
            groups = {arm: [] for arm, _ in node.phases}
            for move in self.network.movements:
                if move.incoming.downstream is node and move.probability > 0:
                    groups[move.incoming.downstream_side].append(move)
            plans[node] = SignalPlan(
                phases=tuple(Phase(name=arm, movements=tuple(groups[arm]), green_s=duration,
                                   crossings=tuple(c for c in self.network.crossings
                                                   if c.junction is node and c.name == arm))
                             for arm, duration in node.phases),
                yellow_s=0, clearance_s=0,
            )
        return plans

    def run(self) -> NetworkResult:
        """Возвращает журналы, показатели окна наблюдения и итоги обслуживания."""
        return simulate_traffic(
            seed=self.demand.seed, config=self.network, car_arrivals=self.demand.arrivals,
            pedestrian_arrivals=self.demand.pedestrians,
            plans=self.plans if self.plans is not None else self._approach_plans(),
            controller=self.controller,
        )
