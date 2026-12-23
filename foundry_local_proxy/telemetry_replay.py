"""Compare reservation policies on a fixed arrival trace, without provider calls."""

import argparse
from collections import defaultdict
import heapq
import math
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING or __package__:
    from .foundry_budget import Charge, DeploymentBudget
    from .telemetry_report import DEFAULT_DIRECTORY, Event, _load, _number, _percentiles
else:
    from foundry_budget import Charge, DeploymentBudget
    from telemetry_report import DEFAULT_DIRECTORY, Event, _load, _number, _percentiles


class Request(NamedTuple):
    arrival: float
    duration: float
    cost: float
    estimate: float
    reserved: float
    inputs: float
    outputs: float


def _requests(events: list[Event]) -> list[Request]:
    requests = []
    for e in events:
        row = e.data
        if (
            row.get("source") != "azure"
            or row.get("outcome") != "success"
            or row.get("attempt") != 1
        ):
            continue
        total = _number(row, "total_ms")
        dispatch = _number(row, "dispatch_ms")
        if total is None or dispatch is None or dispatch > total:
            continue
        values = [
            _number(row, k)
            for k in (
                "cost",
                "estimated_input",
                "reserved_output",
                "actual_input",
                "actual_output",
            )
        ]
        if any(v is None for v in values):
            continue
        cost, estimate, reserved, inputs, outputs = (v for v in values if v is not None)
        requests.append(
            Request(
                e.at - total / 1000,
                (total - dispatch) / 1000,
                cost,
                estimate,
                reserved,
                inputs,
                outputs,
            )
        )
    return sorted(requests)


def simulate(
    requests: list[Request],
    tpm: int,
    rpm: int | None,
    margin: float | None = None,
    output_scale: float = 1,
) -> tuple[list[float], float, int]:
    """Use the real rolling windows but a single first-in, first-out queue."""
    budget = DeploymentBudget(
        tpm=tpm, rpm=rpm, rpm_intervals=(1.0, 10.0), reduction_hold=120
    )
    pending: list[tuple[float, int, Charge, Request]] = []
    waits = []
    now = requests[0].arrival
    over = 0

    def settle() -> float:
        nonlocal over
        end, _, charge, finished = heapq.heappop(pending)
        charge.tokens = finished.inputs
        charge.settled = True
        budget.charge(finished.outputs, end, "-", request=False).settled = True
        if budget.tokens_used(end) > tpm:
            over += 1
        return end

    for index, req in enumerate(requests):
        now = max(now, req.arrival)
        cost = (
            req.cost
            if margin is None
            else min(
                tpm,
                math.ceil(req.estimate * (1 + margin))
                + math.ceil(req.reserved * output_scale),
            )
        )
        while True:
            while pending and pending[0][0] <= now:
                settle()
            budget.prune(now)
            fit = budget.next_fit_time(cost, now)
            if fit <= now:
                break
            now = min(fit, pending[0][0]) if pending else fit
            if not math.isfinite(now):
                raise ValueError("Trace cannot fit the recorded limits")
        waits.append(now - req.arrival)
        charge = budget.charge(cost, now, "-")
        heapq.heappush(pending, (now + req.duration, index, charge, req))
    while pending:
        now = settle()
    return waits, now - requests[0].arrival, over


def replay(args: argparse.Namespace) -> int:
    if not 0 <= args.margin <= 1 or not 0 <= args.output_scale <= 10:
        raise ValueError("Use margin 0-1 and output scale 0-10")
    events, skipped = _load(args.directory, -math.inf)
    groups: dict[tuple[str, str, int, int | None], list[Event]] = defaultdict(list)
    for e in events:
        if (
            e.kind != "request_completed"
            or (args.run and e.run != args.run)
            or (args.deployment and e.deployment != args.deployment)
        ):
            continue
        tpm = _number(e.data, "configured_tpm")
        rpm = _number(e.data, "configured_rpm")
        if tpm and tpm >= 1:
            groups[e.run, e.deployment, int(tpm), int(rpm) if rpm else None].append(e)
    print(
        "Offline fixed arrivals, single queue; not predicted Azure throttles. "
        f"Skipped records/files: {skipped}"
    )
    found = False
    for (run, deployment, tpm, rpm), group in groups.items():
        requests = _requests(group)
        if not requests:
            continue
        found = True
        print(f"{run} / {deployment}: {len(requests)}/{len(group)} requests")
        for name, margin in [("recorded", None), ("alternative", args.margin)]:
            waits, elapsed, over = simulate(
                requests, tpm, rpm, margin, args.output_scale
            )
            print(
                f"{name}: wait seconds p50/p95/p99 {_percentiles(waits)}, "
                f"elapsed {elapsed:.2f}s, settlements over limit {over}"
            )
    if not found:
        raise ValueError(
            "No successful single-attempt Azure records with configured limits"
        )
    return 0


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser("replay", help="compare token reservations offline")
    parser.set_defaults(func=replay)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    parser.add_argument("--run")
    parser.add_argument("--deployment")
    parser.add_argument(
        "--margin",
        type=float,
        default=0.1,
        help="alternative input margin (default 0.1)",
    )
    parser.add_argument(
        "--output-scale",
        type=float,
        default=0.5,
        help="multiply recorded output reserve (default 0.5)",
    )
