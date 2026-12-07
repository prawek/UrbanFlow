"""Комиссаровский переулок, Шахты. Часовые подсчёты с 09:00 до 10:00."""

import csv
from dataclasses import asdict, dataclass
from pathlib import Path

from .corridor import Assumptions, Corridor, Junction, Turn, build_network, split_cycles
from .engine.network_config import NetworkConfig

DATA = Path(__file__).parent / "datasets" / "shakhty"

# Рис. 1–7 обследования. Снизу на схеме s1 (СЗ), сверху s2 (ЮВ).
# На Ионова переулок заканчивается. Ветвь справа ведёт к Ленина.
_T_JUNCTION = (
    ("s1", "next"), ("s1", "s2"),
    ("s2", "s1"), ("s2", "next"),
    ("next", "s2"), ("next", "s1"),
)
# Для воспроизведения архивной серии этапа 2.
_LEGACY_T_JUNCTION = (
    ("prev", "s1"), ("prev", "next"),
    ("next", "prev"), ("next", "s1"),
    ("s1", "next"), ("s1", "prev"),
)
_CROSSROADS = (
    ("s1", "next"), ("s1", "s2"), ("s1", "prev"),
    ("prev", "s1"), ("prev", "next"), ("prev", "s2"),
    ("s2", "prev"), ("s2", "s1"), ("s2", "next"),
    ("next", "s2"), ("next", "prev"), ("next", "s1"),
)
_DIRECTIONS = {"A": _T_JUNCTION, "B": _CROSSROADS, "V": _CROSSROADS, "G": _CROSSROADS}


@dataclass(frozen=True)
class Discrepancy:
    """Расхождение итоговой колонки с суммой классов в строке публикации."""
    junction: str
    direction: int
    column: str
    reported: int
    calculated: int


@dataclass(frozen=True)
class Survey:
    """Наблюдаемый спрос и два набора длин циклов. Разбиение на фазы модельное."""
    corridor: Corridor
    # Циклы из описания действовавшего регулирования, с.
    cycles_s: dict[str, int]
    # Длительности по расчёту авторов методом Вебстера, с.
    webster_cycles_s: dict[str, int]
    # Обе итоговые колонки проверяются независимо.
    discrepancies: tuple[Discrepancy, ...]
    legacy_ionova: bool = False

    def metadata(self, cycles="existing"):
        """Параметры обследования и контрольные суммы для журнала запуска."""
        return {
            "period": ["09:00", "10:00"], "cycles": cycles,
            "phase_split": "modelled",
            "arm_mapping": "legacy_ionova" if self.legacy_ionova else "survey_figures",
            "discrepancies": [asdict(d) for d in self.discrepancies],
            "link_counts": [
                {"from": a, "to": b, "departed": departed, "reached": reached}
                for (a, b), (departed, reached) in self.corridor.balances().items()
            ],
        }

    def network(self, *, use_webster_cycles=False, assumptions=Assumptions(),
                horizon_s=None) -> NetworkConfig:
        """Готовит пробный план с отдельной фазой на подход. По умолчанию запуск на час."""
        plans = split_cycles(
            self.corridor, self.webster_cycles_s if use_webster_cycles else self.cycles_s,
            crossing_speed_mps=assumptions.crossing_speed_mps,
        )
        return build_network(self.corridor, plans=plans, assumptions=assumptions, horizon_s=horizon_s)


def _rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def load_shakhty(*, directory=DATA, include_ionova=True, legacy_ionova=False) -> Survey:
    """Читает все четыре узла или только Ленина, Советскую и Шевченко."""
    directory = Path(directory)
    nodes = list(_rows(directory / "intersections.csv"))
    if [r["intersection_id"] for r in nodes] != list(_DIRECTIONS) or nodes[-1]["to_next_m"]:
        raise ValueError("Ожидается коридор A, B, V, G с тремя перегонами")
    counts = {}
    discrepancies = []
    for row in _rows(directory / "traffic.csv"):
        key = name, number = row["intersection_id"], int(row["direction"])
        if key in counts or not 1 <= number <= len(_DIRECTIONS.get(name, ())):
            raise ValueError(f"Повтор или неизвестное направление {key}")
        cars, trucks, buses = (int(row[k]) for k in ("passenger_car", "truck", "bus"))
        if min(cars, trucks, buses) < 0:
            raise ValueError(f"Отрицательный подсчёт {key}")
        counts[key] = cars + trucks + buses
        pcu = cars + 2 * trucks + 3 * buses
        for column, value in (("reported_total", counts[key]), ("reported_pcu", pcu)):
            reported = int(row[column])
            if reported != value:
                discrepancies.append(Discrepancy(
                    junction=name, direction=number, column=column,
                    reported=reported, calculated=value,
                ))

    if not include_ionova:
        nodes = nodes[1:]
    junctions, turns = [], []
    cycles, webster = {}, {}
    for row in nodes:
        name = row["intersection_id"]
        directions = _LEGACY_T_JUNCTION if name == "A" and legacy_ionova else _DIRECTIONS[name]
        arms = ("prev", "next", "s1", "s2")
        if name == "A":
            arms = ("prev", "next", "s1") if legacy_ionova else ("s1", "s2", "next")
        junctions.append(Junction(
            name=name, crossing_m=float(row["crossing_m"]),
            arms=arms,
        ))
        cycles[name] = int(row["cycle_s"])
        webster[name] = int(row["webster_cycle_s"])
        if min(cycles[name], webster[name]) <= 0:
            raise ValueError(f"Неположительная длина цикла {name}")
        for number, (start, end) in enumerate(directions, 1):
            if (name, number) not in counts:
                raise ValueError(f"Пропущено направление {name}/{number}")
            turns.append(Turn(junction=name, from_arm=start, to_arm=end, count=counts[name, number]))

    corridor = Corridor(
        junctions=tuple(junctions), turns=tuple(turns), period_s=3600,
        lengths_m=tuple(float(row["to_next_m"]) for row in nodes[:-1]),
    )
    return Survey(corridor=corridor, cycles_s=cycles, webster_cycles_s=webster,
                  legacy_ionova=include_ionova and legacy_ionova,
                  discrepancies=tuple(d for d in discrepancies if d.junction in cycles))
