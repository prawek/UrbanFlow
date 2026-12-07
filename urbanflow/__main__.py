"""Пробный запуск по данным Шахт из командной строки."""

import argparse
import json
from pathlib import Path

from .engine.reporting import export
from .corridor import movement_plans
from .engine.control import BinaryActuated, Fixed, QueueAware
from .network_io import network_from_dict
from .simulation import Demand, Simulation
from .shakhty import load_shakhty


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", type=Path, help="готовая сеть коридора в формате JSON")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-vehicle-wait", type=float, default=90, metavar="SECONDS",
                        help="предельная пауза между возможностями проезда, с")
    policies = {"fixed": Fixed, "binary": BinaryActuated, "queue": QueueAware}
    parser.add_argument("--controller", choices=policies, default="fixed")
    parser.add_argument("--without-ionova", action="store_true", help="начать коридор с Ленина")
    parser.add_argument("--cycles", choices=("existing", "webster"),
                        help="источник длительностей циклов для модельного плана")
    parser.add_argument("--output", type=Path, help="каталог для экспорта журналов и сводки")
    args = parser.parse_args()
    if args.network:
        if args.without_ionova or args.cycles:
            parser.error("В режиме --network состав узлов и циклы задаёт файл")
        try:
            document = json.loads(args.network.read_text(encoding="utf-8-sig"))
            network = network_from_dict(document)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        metadata = document.get("survey", {})
        metadata.update(network=args.network.name, osm=document.get("osm"))
        scenario = args.network.stem
        print(f"{args.network} — {len(network.intersections)} узла, "
              f"{len(network.segments)} участков, {len(network.movements)} манёвра.")
    else:
        survey = load_shakhty(include_ionova=not args.without_ionova)
        network = survey.network(use_webster_cycles=args.cycles == "webster")
        scenario = f"shakhty-{network.intersections[0].name}-{args.cycles or 'existing'}"
        metadata = survey.metadata(args.cycles or "existing")
        print("Шахты, 09:00–10:00. Привязка по рисункам обследования, модельные фазы.")
    metadata["controller"] = args.controller
    for d in metadata.get("discrepancies", []):
        print(f"{d['junction']}/{d['direction']}  {d['column']}  "
              f"в статье {d['reported']}, по классам {d['calculated']}")
    print("Подсчёты на перегонах (выезд / въезд, ТС за час)")
    for link in metadata.get("link_counts", []):
        departed, reached = link["departed"], link["reached"]
        print(f"  {link['from']} → {link['to']}  {departed} / {reached}  разность {reached - departed:+d}")

    simulation = Simulation(
        network=network, demand=Demand.sample(network, seed=args.seed),
        controller=policies[args.controller](),
        plans=movement_plans(network, max_vehicle_wait_s=args.max_vehicle_wait),
    )
    result = simulation.run()
    window = result.observation()
    print(f"За {network.horizon_s:g} с появились {window['created']}, доехали {window['arrived']}, "
          f"в сети {window['in_network']}, ждут допуска {window['external_waiting']}.")
    print(f"Все {result.states[-1].arrived} поездок завершены к t = {result.finished_at:.1f} с.")
    print(f"Ожиданий у стоп-линии дольше {args.max_vehicle_wait:g} с за окно "
          f"{window['stop_line_waits_over_limit']}.")
    if args.output:
        destination = export(result, args.output, scenario=f"{scenario}-{args.controller}-{args.seed}")
        (destination / "survey.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        print(destination)


if __name__ == "__main__":
    main()
