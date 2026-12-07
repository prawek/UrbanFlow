"""Двусторонний коридор. prev и next обозначают стороны по порядку узлов."""

from collections import Counter
from dataclasses import dataclass
from math import floor

from .engine.data import validate_number
from .engine.control import Phase, SignalPlan
from .engine.network_config import (
    ExitConfig, JunctionConfig, LinkConfig, MovementConfig, NetworkConfig, SourceConfig,
)


@dataclass(frozen=True)
class Junction:
    """Узел схемы. Порядок подходов задаёт порядок фаз при расчёте плана."""

    # Код узла в обследовании.
    name: str
    # Путь от стоп-линии до выезда, м.
    crossing_m: float
    # Стороны вдоль коридора (prev, next) и боковые примыкания.
    arms: tuple[str, ...]


@dataclass(frozen=True)
class Turn:
    """Одна строка после суммирования классов транспорта по манёвру."""

    # Ссылка на Junction.name из схемы обследования.
    junction: str
    # Стороны въезда и выезда на этом узле.
    from_arm: str
    to_arm: str
    count: int  # Физические ТС за весь интервал наблюдения.


@dataclass(frozen=True)
class Corridor:
    """Схема и подсчёты за один общий интервал наблюдения."""

    # Порядок узлов определяет соседей в обоих направлениях.
    junctions: tuple[Junction, ...]
    # Длины между соседями без проезда самих перекрёстков.
    lengths_m: tuple[float, ...]
    # Подсчёты по направлениям, включая внутренние подходы.
    turns: tuple[Turn, ...]
    # Продолжительность подсчёта, с. При коротком запуске она не меняется.
    period_s: float

    def __post_init__(self):
        validate_number("Длительность обследования", self.period_s)
        arms = {j.name: set(j.arms) for j in self.junctions}
        if not arms or len(arms) != len(self.junctions) or len(self.lengths_m) != len(arms) - 1:
            raise ValueError("Нужны уникальные узлы и длина каждого перегона")
        for length in self.lengths_m:
            validate_number("Длина перегона", length)
        for index, j in enumerate(self.junctions):
            validate_number("Длина проезда", j.crossing_m)
            # В конце коридора может быть Т-образный узел без продолжения.
            if (len(arms[j.name]) != len(j.arms) or len(j.arms) < 2
                    or (index > 0 and "prev" not in arms[j.name])
                    or (index < len(self.lengths_m) and "next" not in arms[j.name])):
                raise ValueError(f"{j.name} — проверьте список подходов")
        seen = set()
        for turn in self.turns:
            pair = turn.junction, turn.from_arm, turn.to_arm
            if (pair in seen or turn.from_arm == turn.to_arm
                    or not {turn.from_arm, turn.to_arm} <= arms.get(turn.junction, set())):
                raise ValueError(f"Неизвестный или повторный манёвр {pair}")
            if type(turn.count) is not int or turn.count < 0:
                raise ValueError(f"Неверное число ТС {pair}")
            seen.add(pair)
        # При пустом подходе доли поворотов не определены.
        totals = self.incoming_counts()
        for j in self.junctions:
            for arm in j.arms:
                if not totals[j.name, arm]:
                    raise ValueError(f"Нет положительных подсчётов для {j.name}/{arm}")

    def incoming_counts(self):
        totals = Counter()
        for turn in self.turns:
            totals[turn.junction, turn.from_arm] += turn.count
        return totals

    def internal_links(self):
        """Пары (выход, вход) и расстояние до стоп-линии в метрах."""
        for left, right, length in zip(self.junctions, self.junctions[1:], self.lengths_m):
            a, b = (left.name, "next"), (right.name, "prev")
            yield a, b, length
            yield b, a, length

    def balances(self):
        """Число выехавших и прибывших по замерам, без подгонки потоков."""
        incoming = self.incoming_counts()
        outgoing = Counter()
        for turn in self.turns:
            outgoing[turn.junction, turn.to_arm] += turn.count
        return {(a[0], b[0]): (outgoing[a], incoming[b]) for a, b, _ in self.internal_links()}


@dataclass(frozen=True)
class Assumptions:
    """Сценарные значения, общие для всех подходов прототипа."""

    # Расстояние от внешнего источника до первой стоп-линии.
    boundary_length_m: float = 100
    # Скорость до стоп-линии и при проезде перекрёстка, м/с.
    speed_mps: float = 12
    crossing_speed_mps: float = 10
    # Длина одного места в очереди с учётом зазора, м.
    space_per_vehicle_m: float = 7.5
    # Предельный выпуск из отдельной очереди, физических ТС в час.
    saturation_vph: float = 1800


def split_cycles(corridor: Corridor, cycles_s: dict[str, float], *, crossing_speed_mps: float):
    """Пробный Fixed. Каждому подходу один проезд и доля остатка цикла по спросу."""
    validate_number("Скорость на перекрёстке", crossing_speed_mps)
    counts = corridor.incoming_counts()
    plans = {}
    if set(cycles_s) != {j.name for j in corridor.junctions}:
        raise ValueError("Проверьте соответствие циклов узлам коридора")
    for j in corridor.junctions:
        validate_number("Цикл", cycles_s[j.name])
        travel = j.crossing_m / crossing_speed_mps
        shared = cycles_s[j.name] - travel * len(j.arms)
        if shared < 0:
            raise ValueError(f"{j.name} — цикл слишком короткий для всех подходов")
        total = sum(counts[j.name, arm] for arm in j.arms)
        plans[j.name] = tuple(
            (arm, travel + shared * counts[j.name, arm] / total) for arm in j.arms
        )
    return plans


def build_network(corridor: Corridor, *, plans, assumptions=Assumptions(), horizon_s=None):
    """Собирает граф для SimPy. Интервал спроса и горизонт запуска задаются в секундах."""
    validate_number("Длина внешнего подхода", assumptions.boundary_length_m)
    validate_number("Место на автомобиль", assumptions.space_per_vehicle_m)
    if set(plans) != {j.name for j in corridor.junctions}:
        raise ValueError("Нужен план для каждого узла коридора")
    nodes = {
        j.name: JunctionConfig(name=j.name, length=j.crossing_m,
                               speed=assumptions.crossing_speed_mps, phases=plans[j.name])
        for j in corridor.junctions
    }
    totals = corridor.incoming_counts()
    sources, exits = [], []
    incoming, outgoing = {}, {}
    upstream = {end: (start, length) for start, end, length in corridor.internal_links()}
    for j in corridor.junctions:
        for arm in j.arms:
            key = j.name, arm
            label = f"{j.name}/{arm}"
            if key in upstream:
                start, length = upstream[key]
                origin = nodes[start[0]]
            else:
                length = assumptions.boundary_length_m
                origin = SourceConfig(name=label, rate=totals[key] * 3600 / corridor.period_s,
                                      seed=len(sources) + 1)
                sources.append(origin)
                outgoing[key] = ExitConfig(name=f"exit/{label}", junction=nodes[j.name])
                exits.append(outgoing[key])
            incoming[key] = LinkConfig(
                name=label, approach_length=length, speed=assumptions.speed_mps,
                capacity=max(1, floor(length / assumptions.space_per_vehicle_m)),
                upstream=origin, downstream=nodes[j.name], downstream_side=arm,
            )
    for end, (start, _) in upstream.items():
        outgoing[start] = incoming[end]

    movements = tuple(
        MovementConfig(incoming=incoming[t.junction, t.from_arm],
                       target=outgoing[t.junction, t.to_arm],
                       saturation_vph=assumptions.saturation_vph, to_arm=t.to_arm,
                       probability=t.count / totals[t.junction, t.from_arm])
        for t in corridor.turns
    )
    config = NetworkConfig(
        segments=tuple(incoming.values()), intersections=tuple(nodes.values()),
        sources=tuple(sources), exits=tuple(exits), movements=movements, movement_seed=0,
        horizon_s=corridor.period_s if horizon_s is None else horizon_s,
    )
    config.validate()
    return config


def movement_plans(network: NetworkConfig, *, yellow_s=3, clearance_s=1, max_vehicle_wait_s=None):
    """Пробный план коридора с общей фазой для встречных прямых потоков.

    Повороты с основной улицы и боковые подходы получают собственные фазы.
    Номинальный цикл сохраняется, включая жёлтый и защитный интервалы.
    """
    plans = {}
    for node in network.intersections:
        weights = dict(node.phases)
        groups = {}
        for move in network.movements:
            if move.incoming.downstream is not node or move.probability == 0:
                continue
            arm = move.incoming.downstream_side
            through = (arm, move.to_arm) in {("prev", "next"), ("next", "prev")}
            groups.setdefault("through" if through else arm, []).append(move)

        # Для встречных прямых потоков нужен больший из двух интервалов.
        loads = {name: max(weights[m.incoming.downstream_side] * m.probability for m in moves)
                 for name, moves in groups.items()}
        available = sum(weights.values()) - len(groups) * (yellow_s + clearance_s + node.travel_time)
        if available < 0:
            raise ValueError(f"{node.name} — цикл не вмещает проезды и защитные интервалы")
        phases = tuple(
            Phase(name=name, movements=tuple(moves),
                  green_s=node.travel_time + available * loads[name] / sum(loads.values()))
            for name, moves in groups.items()
        )
        straight = groups.get("through", [])
        compatible = frozenset([frozenset(straight)]) if len(straight) == 2 else frozenset()
        plans[node] = SignalPlan(phases=phases, compatible=compatible,
                                 yellow_s=yellow_s, clearance_s=clearance_s,
                                 max_vehicle_wait_s=max_vehicle_wait_s)
    return plans
