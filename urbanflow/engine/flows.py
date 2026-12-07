"""Случайные появления участников и проверка заданных расписаний"""

from dataclasses import dataclass

from .data import validate_number
from .roads import CarArrival


@dataclass(frozen=True)
class SourceArrival:
    """Момент появления (с) у указанного источника, до допуска в сеть."""

    time: float
    source: str

    def __post_init__(self):
        validate_number("Время появления", self.time, allow_zero=True)
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("Нужно непустое имя источника")


def poisson_times(rate_per_hour, horizon, rng, *, start_s=0):
    """Моменты появления в [start_s, horizon), с. Нулевой поток не расходует RNG."""
    if rate_per_hour == 0:
        return
    time = start_s
    while time < horizon:
        time += rng.expovariate(rate_per_hour / 3600)
        if time < horizon:
            yield time


def _arrival_clock(env, rate_per_hour, horizon, rng):
    """Планирует пуассоновский поток с интенсивностью rate_per_hour участников в час.

    Каждая пара содержит SimPy timeout и флаг: создавать ли участника после
    ожидания. Перед первым появлением тоже выбирается экспоненциальный интервал.
    Последний timeout доводит часы до horizon и имеет флаг False: новый участник
    уже не создаётся. При нулевой интенсивности выдаётся только это ожидание.
    """
    for time in poisson_times(rate_per_hour, horizon, rng, start_s=env.now):
        yield env.timeout(time - env.now), True
    yield env.timeout(horizon - env.now), False


def prepare_arrivals(arrivals):
    if arrivals is None:
        return None
    arrivals = list(arrivals)
    for moment in arrivals:
        validate_number("Время появления", moment, allow_zero=True)
    return sorted(arrivals)


def source(env, rate, horizon, rng, arrivals, *, spawn):
    """Вызывает spawn для каждого появления, не ожидая завершения его поездки.

    Расписание содержит времена или записи CarArrival / SourceArrival; spawn получает запись расписания.
    При arrivals=None моменты выбирает _arrival_clock, а spawn получает None.
    Явное расписание воспроизводится целиком; horizon ограничивает случайный поток.
    При необходимости вызывающий код заранее отбирает записи в нужном интервале.
    Завершение поездок ждёт сама модель.
    """
    if arrivals is None:
        for waiting, is_arrival in _arrival_clock(env, rate, horizon, rng):
            yield waiting
            if is_arrival:
                spawn(None)
    else:
        for arrival in arrivals:
            moment = arrival.time if isinstance(arrival, (CarArrival, SourceArrival)) else arrival
            yield env.timeout(moment - env.now)
            spawn(arrival)
