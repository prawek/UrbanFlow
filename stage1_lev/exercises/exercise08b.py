"""Задание 8b: прямоугольная сеть с местными сигналами и зелёной волной."""

from dataclasses import replace

from ..common.data import validate_number
from ..common.network_config import ExitConfig, JunctionConfig, LinkConfig, MovementConfig, NetworkConfig, SourceConfig
from ..common.reporting import display, export
from ..common.road_network import simulate_traffic


WAVE_LINKS = ("I1_I2", "I3_I4")


def _with_offset(junction, first_phase_at):
    """Задаёт начало первой фазы относительно t=0, в секундах."""
    cycle = sum(duration for _, duration in junction.phases)
    elapsed = -first_phase_at % cycle
    for index, (_, duration) in enumerate(junction.phases):
        if elapsed < duration:
            return replace(junction, initial_phase=index, initial_elapsed=elapsed)
        elapsed -= duration
    # Остаток, округлившийся до длины цикла, попадает в начало нового цикла.
    return replace(junction, initial_phase=0, initial_elapsed=0)


def _junction(*, name, vehicle_phases, length, speed, green_duration, offset,
              pedestrian_crossing=False):
    # Четыре интервала одинаковой длины на всех узлах. На переходе
    # один из свободных интервалов отдан пешеходному сигналу.
    inactive = {"west": "pedestrian"} if pedestrian_crossing else {}
    phases = tuple(
        (approach if approach in vehicle_phases else inactive.get(approach, f"red_{approach}"),
         green_duration)
        for approach in ("west", "north", "east", "south")
    )
    junction = JunctionConfig(
        name=name, length=length, speed=speed, phases=phases,
        non_vehicle_phases=tuple(name for name, _ in phases if name not in vehicle_phases),
    )
    return _with_offset(junction, offset)


def configuration(*, s1_rate=320, s2_rate=270, s3_rate=220, horizon=600, green_duration=20, south_probability=0.2):
    """Задаёт независимый план сигналов, геометрию и спрос по схеме 8b.

    Интенсивности указаны в авт./ч, horizon и green_duration — в секундах.
    У каждого подхода один зелёный интервал и три красных за цикл.
    """
    validate_number("Длительность зелёного сигнала", green_duration)
    validate_number("south_probability", south_probability, allow_zero=True)
    if south_probability > 1:
        raise ValueError("south_probability должна находиться в [0, 1]")
    horizontal_length = 180
    vertical_length = 150
    crossing_width = 6
    half_vertical_link = (vertical_length - crossing_width) / 2
    s1 = SourceConfig(name="S1", rate=s1_rate, seed=0)
    s2 = SourceConfig(name="S2", rate=s2_rate, seed=1)
    s3 = SourceConfig(name="S3", rate=s3_rate, seed=2)

    i1 = _junction(name="I1", vehicle_phases=("west", "north", "east", "south"),
                   length=30, speed=15, green_duration=green_duration, offset=0)
    i2 = _junction(name="I2", vehicle_phases=("west", "south"),
                   length=30, speed=15, green_duration=green_duration, offset=34)
    i3 = _junction(name="I3", vehicle_phases=("west", "north", "east"),
                   length=30, speed=15, green_duration=green_duration, offset=8)
    i4 = _junction(name="I4", vehicle_phases=("west", "north"),
                   length=30, speed=15, green_duration=green_duration, offset=49)
    p1 = _junction(name="P1", vehicle_phases=("north", "south"), length=crossing_width,
                   speed=12, green_duration=green_duration, offset=12, pedestrian_crossing=True)
    p2 = _junction(name="P2", vehicle_phases=("north", "south"), length=crossing_width,
                   speed=12, green_duration=green_duration, offset=31, pedestrian_crossing=True)

    s1_i1 = LinkConfig(name="S1_I1", approach_length=150, speed=15, capacity=6,
                       upstream=s1, downstream=i1, downstream_side="west")
    s2_i3 = LinkConfig(name="S2_I3", approach_length=120, speed=15, capacity=5,
                       upstream=s2, downstream=i3, downstream_side="west")
    s3_i1 = LinkConfig(name="S3_I1", approach_length=90, speed=12, capacity=4,
                       upstream=s3, downstream=i1, downstream_side="north")
    i1_i2 = LinkConfig(name="I1_I2", approach_length=horizontal_length, speed=15, capacity=8,
                       upstream=i1, downstream=i2, downstream_side="west")
    i2_i1 = LinkConfig(name="I2_I1", approach_length=horizontal_length, speed=15, capacity=8,
                       upstream=i2, downstream=i1, downstream_side="east")
    i3_i4 = LinkConfig(name="I3_I4", approach_length=horizontal_length, speed=15, capacity=7,
                       upstream=i3, downstream=i4, downstream_side="west")
    i4_i3 = LinkConfig(name="I4_I3", approach_length=horizontal_length, speed=15, capacity=7,
                       upstream=i4, downstream=i3, downstream_side="east")
    i1_p1 = LinkConfig(name="I1_P1", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=i1, downstream=p1, downstream_side="north")
    p1_i1 = LinkConfig(name="P1_I1", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=p1, downstream=i1, downstream_side="south")
    p1_i3 = LinkConfig(name="P1_I3", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=p1, downstream=i3, downstream_side="north")
    i3_p1 = LinkConfig(name="I3_P1", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=i3, downstream=p1, downstream_side="south")
    i2_p2 = LinkConfig(name="I2_P2", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=i2, downstream=p2, downstream_side="north")
    p2_i2 = LinkConfig(name="P2_I2", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=p2, downstream=i2, downstream_side="south")
    p2_i4 = LinkConfig(name="P2_I4", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=p2, downstream=i4, downstream_side="north")
    i4_p2 = LinkConfig(name="I4_P2", approach_length=half_vertical_link, speed=12, capacity=4,
                       upstream=i4, downstream=p2, downstream_side="south")

    east_i2 = ExitConfig(name="east_I2", junction=i2)
    east_i4 = ExitConfig(name="east_I4", junction=i4)
    south_i4 = ExitConfig(name="south_I4", junction=i4)
    return NetworkConfig(
        segments=(s1_i1, s2_i3, s3_i1, i1_i2, i2_i1, i3_i4, i4_i3, i1_p1,
                  p1_i1, p1_i3, i3_p1, i2_p2, p2_i2, p2_i4, i4_p2),
        intersections=(i1, i2, i3, i4, p1, p2),
        sources=(s1, s2, s3),
        exits=(ExitConfig(name="west_I1", junction=i1), ExitConfig(name="north_I1", junction=i1),
               east_i2, ExitConfig(name="west_I3", junction=i3), east_i4, south_i4),
        movements=(
            MovementConfig(incoming=s1_i1, target=i1_i2, probability=1),
            MovementConfig(incoming=s2_i3, target=i3_i4, probability=1),
            MovementConfig(incoming=s3_i1, target=i1_p1, probability=1),
            MovementConfig(incoming=i1_i2, target=east_i2, probability=1 - south_probability),
            MovementConfig(incoming=i1_i2, target=i2_p2, probability=south_probability),
            MovementConfig(incoming=i2_p2, target=p2_i4, probability=1),
            MovementConfig(incoming=p2_i4, target=south_i4, probability=1),
            MovementConfig(incoming=i1_p1, target=p1_i3, probability=1),
            MovementConfig(incoming=p1_i3, target=i3_i4, probability=1),
            MovementConfig(incoming=i3_i4, target=east_i4, probability=1),
        ),
        horizon_s=horizon,
    )


CONFIG = configuration()


def _green_start(junction, approach):
    """Возвращает положение начала зелёного подхода внутри цикла."""
    start = 0
    for name, duration in junction.phases:
        if name == approach:
            return start
        start += duration
    raise ValueError(f"Нет фазы для подхода {approach} на {junction.name}")


def green_wave(config=CONFIG):
    """Сдвигает начало зелёного на время движения между стоп-линиями."""
    offsets = {}
    for link_name in WAVE_LINKS:
        outgoing = next(link for link in config.segments if link.name == link_name)
        incoming = next(link for link in config.segments
                        if link.downstream is outgoing.upstream and link.downstream_side == "west")
        before = offsets.get(incoming.downstream, incoming.downstream)
        after = offsets.get(outgoing.downstream, outgoing.downstream)
        elapsed = sum(duration for _, duration in before.phases[:before.initial_phase])
        elapsed += before.initial_elapsed
        travel = before.travel_time + outgoing.travel_time
        first_phase_at = (_green_start(before, incoming.downstream_side) - elapsed + travel
                          - _green_start(after, outgoing.downstream_side))
        offsets[outgoing.downstream] = _with_offset(after, first_phase_at)
    return config.with_topology(junctions=offsets)


def run(seed=42, *, config=CONFIG, car_arrivals=None, release_blocked_until=None):
    """Запускает заданный план. SourceArrival заменяет случайные появления."""
    return simulate_traffic(seed, config, exercise="8b", car_arrivals=car_arrivals,
                            release_blocked_until=release_blocked_until)


def compare(seed=42, *, config=CONFIG):
    """Оба запуска используют одинаковые seed источников и выбора манёвров."""
    return run(seed, config=config), run(seed, config=green_wave(config))


def display_comparison(seed=42, *, show_log=False, output=None):
    results = compare(seed)
    print("Green wave links: " + ", ".join(WAVE_LINKS))
    for scenario, result in zip(("independent", "green_wave"), results):
        print(f"Scenario: {scenario}")
        display(result, show_log)
        if output:
            print(f"Saved: {export(result, output, scenario=scenario)}")

    before, after = (result.summary() for result in results)
    print("Mean travel time (s) | Independent | Green wave | Change")
    for name in ("All", *before["sources"]):
        base = before["car"] if name == "All" else before["sources"][name]
        wave = after["car"] if name == "All" else after["sources"][name]
        first, second = base["mean_travel_time"], wave["mean_travel_time"]
        if first is None or second is None:
            print(f"{name} | — | — | —")
        else:
            print(f"{name} | {first:.6f} | {second:.6f} | {second - first:+.6f}")


if __name__ == "__main__":
    display_comparison()
