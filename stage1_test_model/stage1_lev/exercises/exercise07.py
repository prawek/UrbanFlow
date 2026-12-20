"""Задание 7: три направления и согласованные светофоры принимающих участков."""

from dataclasses import asdict
from random import Random

from ..common.monitoring import CorridorResult
from ..common.road_network import RoadSimulation
from ..common.data import CorridorParticipant, Direction, validate_number
from ..common.flows import prepare_arrivals, source
from ..common.roads import CarArrival, Intersection, IntersectionConfig, SegmentConfig


class CorridorNetwork(RoadSimulation):
    """Разветвлённая сеть с очередями по направлениям и пешеходными фазами."""

    def __init__(self, seed, config, *, exercise=None, release_blocked_until=None):
        if config.incoming.capacity is not None:
            raise ValueError("Вместимость входного участка не ограничена")
        super().__init__(CorridorResult(exercise=exercise, seed=seed))
        self.counts = {"car": 0, "pedestrian": 0}
        self.intersections = []
        self.by_name = {}
        closures = release_blocked_until or {}

        def build(intersection_config):
            name = intersection_config.incoming.name
            if name in self.by_name:
                if self.by_name[name].config is intersection_config:
                    return self.by_name[name]
                raise ValueError("Имена участков должны различаться")
            intersection = Intersection(
                self.env, self.result, intersection_config,
                rng=Random(seed + 2 + len(self.intersections)), finish=self.finish,
                release_blocked_until=closures.get(name, 0),
            )
            self.by_name[name] = intersection
            self.intersections.append(intersection)
            for direction, receiver_config in intersection_config.outgoing.items():
                intersection.outgoing[direction] = build(receiver_config)
            return intersection

        self.central = build(config)
        if set(closures) - self.by_name.keys():
            raise ValueError("Запрет задан для неизвестного перекрёстка")
        for intersection in self.intersections:
            intersection.start()
            parameters = asdict(intersection.config.incoming)
            parameters["phases"] = [list(phase) for phase in intersection.config.phases_duration]
            parameters["car_phases"] = {
                direction.value: phase for direction, phase in intersection.config.car_phases.items()
            }
            parameters["left_probability"] = intersection.config.left_probability
            parameters["right_probability"] = intersection.config.right_probability
            parameters["pedestrian_crossing_time"] = intersection.config.pedestrian_crossing_time
            parameters["outgoing"] = {
                direction.value: receiver.incoming.name
                for direction, receiver in intersection.outgoing.items()
            }
            self.result.parameters.append(parameters)
        self.result.closures = {
            name: {"release_blocked_until": value} for name, value in closures.items()
        }
        self.road_segments = [intersection.incoming for intersection in self.intersections]

    def prefill(self, intersection, count, *, entry_direction=None):
        road = intersection.incoming
        if (type(count) is not int or count < 0
                or road.capacity is None or count > road.free_slots.level):
            raise ValueError("Предзаполнение должно быть целым числом в пределах свободных мест")
        for number in range(1, count + 1):
            road.free_slots.get(1)
            car = CorridorParticipant(
                f"initial-{road.name}-{number}", "car", float(self.env.now),
                entry_direction=entry_direction, is_initial=True,
            )
            self.register(car)
            intersection.enter(car, at_stop=True)

    def spawn_car(self, direction=None, *, at_stop=False):
        self.counts["car"] += 1
        car = CorridorParticipant(f"car-{self.counts['car']}", "car", float(self.env.now))
        self.register(car)
        self.central.enter(car, direction=direction, at_stop=at_stop)

    def spawn_pedestrian(self):
        self.counts["pedestrian"] += 1
        pedestrian = CorridorParticipant(
            f"pedestrian-{self.counts['pedestrian']}", "pedestrian", float(self.env.now), velocity=1.4,
        )
        self.register(pedestrian)
        self.central.enqueue_pedestrian(pedestrian)


CONFIG = IntersectionConfig(
    incoming=SegmentConfig("A", 150, 30, 15),
    phases_duration=((Direction.STRAIGHT.value, 24), (Direction.LEFT.value, 12),
                     (Direction.RIGHT.value, 12), ("pedestrian", 12)),
    left_probability=0.3,
    right_probability=0.2,
    outgoing={
        Direction.STRAIGHT: IntersectionConfig(
            incoming=SegmentConfig("B_T", 150, 30, 15, capacity=5),
            phases_duration=(("red", 12), ("green", 24), ("red", 24)),
            car_phases={Direction.STRAIGHT: "green"},
            left_probability=0, right_probability=0,
        ),
        Direction.LEFT: IntersectionConfig(
            incoming=SegmentConfig("B_L", 150, 30, 15, capacity=3),
            phases_duration=(("red", 36), ("green", 12), ("red", 12)),
            car_phases={Direction.STRAIGHT: "green"},
            left_probability=0, right_probability=0,
        ),
        Direction.RIGHT: IntersectionConfig(
            incoming=SegmentConfig("B_R", 150, 30, 15, capacity=2),
            phases_duration=(("red", 48), ("green", 12)),
            car_phases={Direction.STRAIGHT: "green"},
            left_probability=0, right_probability=0,
        ),
    },
)


def run(seed=42, *, config=CONFIG, horizon=600, car_rate=360, pedestrian_rate=180,
        car_arrivals=None, pedestrian_arrivals=None, cars_at_crossing=False,
        prefilled_left_count=0, left_release_blocked_until=0):
    validate_number("Горизонт генерации", horizon)
    validate_number("Интенсивность автомобилей", car_rate, allow_zero=True)
    validate_number("Интенсивность пешеходов", pedestrian_rate, allow_zero=True)
    validate_number("Время открытия левого принимающего перекрёстка",
                    left_release_blocked_until, allow_zero=True)
    if type(prefilled_left_count) is not int or prefilled_left_count < 0:
        raise ValueError("Предзаполнение должно быть неотрицательным целым числом")
    if car_arrivals is not None:
        car_arrivals = list(car_arrivals)
        if any(not isinstance(arrival, CarArrival) for arrival in car_arrivals):
            raise ValueError("Автомобильное расписание должно содержать CarArrival(time, direction)")
        car_arrivals = sorted((arrival for arrival in car_arrivals if arrival.time < horizon),
                              key=lambda arrival: arrival.time)
    pedestrian_arrivals = prepare_arrivals(pedestrian_arrivals)
    if pedestrian_arrivals is not None:
        pedestrian_arrivals = [moment for moment in pedestrian_arrivals if moment < horizon]

    left = config.outgoing.get(Direction.LEFT)
    if left is None and (prefilled_left_count or left_release_blocked_until):
        raise ValueError("Для сценария затора нужен левый принимающий перекрёсток")
    closures = ({left.incoming.name: left_release_blocked_until} if left is not None else {})
    network = CorridorNetwork(seed, config, exercise=7, release_blocked_until=closures)
    if prefilled_left_count:
        network.prefill(network.central.outgoing[Direction.LEFT], prefilled_left_count,
                        entry_direction=Direction.LEFT)

    sources = [
        network.env.process(source(
            network.env, car_rate, horizon, Random(seed), car_arrivals,
            spawn=lambda arrival: network.spawn_car(
                arrival.direction if arrival is not None else None, at_stop=cars_at_crossing,
            ),
        )),
        network.env.process(source(
            network.env, pedestrian_rate, horizon, Random(seed + 1), pedestrian_arrivals,
            spawn=lambda _: network.spawn_pedestrian(),
        )),
    ]
    return network.run(sources)


def demo():
    return run(car_arrivals=[CarArrival(0, direction) for direction in Direction],
               pedestrian_arrivals=[], cars_at_crossing=True)


def spillback_demo():
    return run(car_arrivals=[CarArrival(0, direction) for direction in Direction],
               pedestrian_arrivals=[1], cars_at_crossing=True,
               prefilled_left_count=3, left_release_blocked_until=120)


if __name__ == "__main__":
    from ..common.reporting import display

    display(run(), show_log=True)
