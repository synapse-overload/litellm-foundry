"""Offline summaries of proxy telemetry. Never copy raw records into reports."""

import argparse
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from html import escape
import itertools
import json
import math
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING or __package__:
    from . import paths
    from .foundry_outcomes import FailureClass, Outcome, known_label
    from .private_files import atomic_write
else:
    from foundry_outcomes import FailureClass, Outcome, known_label
    import paths
    from private_files import atomic_write

DEFAULT_DIRECTORY = paths.STATE_ROOT / ".local" / "telemetry"
type Record = dict[str, object]


class Event(NamedTuple):
    at: float
    run: str
    deployment: str
    kind: str
    data: Record


def _label(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value):
        return value
    return "unknown"


def _number(data: Record, key: str) -> float | None:
    value = data.get(key)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 1e18
    ):
        return float(value)
    return None


def _load(directory: Path, since: float) -> tuple[list[Event], int]:
    events = []
    skipped = 0
    for path in directory.rglob("*.jsonl"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open("rb") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or row.get("schema_version") != 1:
                            raise ValueError
                        stamp = datetime.fromisoformat(row["timestamp"])
                        if stamp.tzinfo is None:
                            raise ValueError
                        at = stamp.timestamp()
                        kind = row["event"]
                        if kind not in (
                            "request_completed",
                            "budget_snapshot",
                            "throttled",
                        ):
                            continue
                        if at >= since:
                            events.append(
                                Event(
                                    at,
                                    _label(row.get("run_id")),
                                    _label(row.get("deployment")),
                                    kind,
                                    row,
                                )
                            )
                    except (
                        ValueError,
                        TypeError,
                        KeyError,
                        OverflowError,
                        RecursionError,
                    ):
                        skipped += 1
        except OSError:
            skipped += 1
    events.sort(key=lambda e: e.at)
    return events, skipped


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".")


def _counts(values: list[str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in Counter(values).most_common()) or "-"


def _percentiles(values: list[float]) -> str:
    values.sort()
    if not values:
        return "-"
    return (
        "/".join(
            _fmt(values[math.ceil(len(values) * p / 100) - 1]) for p in (50, 95, 99)
        )
        + f" (n={len(values)})"
    )


def _actual(row: Record, key: str) -> float | None:
    if row.get("source") != "azure":
        return None
    return _number(row, key)


def _results(rows: list[Record]) -> list[str]:
    """What the responses were, apart from settlement and usage source.

    Records from before results were observed lack the field and are left out
    of the count, not counted as unknown. Labels outside the fixed sets read
    as ``unknown``, so a damaged or edited file cannot add text to a report.
    """
    seen = [r for r in rows if "result" in r]
    if not seen:
        return []
    results = _counts([known_label(r["result"], Outcome) for r in seen])
    line = f"Results {len(seen)}/{len(rows)}: {results}"
    failures = [
        known_label(r["failure"], FailureClass) for r in seen if r.get("failure")
    ]
    if failures:
        line += f" | failure classes: {_counts(failures)}"
    partial = sum(r.get("partial_output") is True for r in seen)
    if partial:
        line += f" | failed after output {partial}"
    return [line]


def _summary(events: list[Event]) -> list[str]:
    rows = [e.data for e in events if e.kind == "request_completed"]
    outcomes = _counts([_label(r.get("outcome")) for r in rows])
    sources = _counts(
        [
            s if (s := _label(r.get("source"))) in ("azure", "litellm") else "unknown"
            for r in rows
        ]
    )
    retries = sum((_number(r, "attempt") or 0) > 1 for r in rows)
    throttles = sum(e.kind == "throttled" for e in events)
    lines = [
        f"Completed {len(rows)}: {outcomes} | retried {retries} "
        f"| throttled {throttles}",
        f"Usage sources: {sources}",
    ]
    lines += _results(rows)
    for keys, reader in (
        (
            ("actual_input", "actual_output", "cached_input", "reasoning_tokens"),
            _actual,
        ),
        (("estimated_input", "reserved_output", "cost"), _number),
    ):
        totals = []
        for key in keys:
            values = [v for row in rows if (v := reader(row, key)) is not None]
            totals.append(
                f"{key}={_fmt(sum(values) if values else None)} "
                f"({len(values)}/{len(rows)})"
            )
        lines.append(" | ".join(totals))
    paired = [
        (reserved, output)
        for r in rows
        if (reserved := _number(r, "reserved_output")) is not None
        and (output := _actual(r, "actual_output")) is not None
    ]
    if paired:
        lines.append(
            f"Reserved minus output: {_fmt(sum(a - b for a, b in paired))} "
            f"({sum(b > a for a, b in paired)}/{len(paired)} over reservation)"
        )
    errors = [
        estimate - actual
        for r in rows
        if (estimate := _number(r, "estimated_input")) is not None
        and (actual := _actual(r, "actual_input")) is not None
    ]
    if errors:
        lines.append(
            "Input error (estimate - actual), p50/p95/p99: " + _percentiles(errors)
        )
    pressure = [
        max(0, cost - inputs - outputs) * overlap
        for r in rows
        if (cost := _number(r, "cost")) is not None
        and (inputs := _actual(r, "actual_input")) is not None
        and (outputs := _actual(r, "actual_output")) is not None
        and (overlap := _number(r, "queued_overlap_s")) is not None
    ]
    if pressure:
        lines.append(
            f"Excess reservation under demand: {_fmt(sum(pressure))} token-seconds"
        )
    speeds = [
        output * 1000 / duration
        for r in rows
        if (duration := _number(r, "generation_ms"))
        and (output := _actual(r, "actual_output")) is not None
    ]
    lines.append("p50/p95/p99 | output tokens/s: " + _percentiles(speeds))
    for key in (
        "total_ms",
        "queue_ms",
        "retry_wait_ms",
        "worker_wait_ms",
        "worker_count_ms",
        "counting_ms",
        "estimation_ms",
        "first_content_ms",
        "upstream_headers_ms",
        "generation_ms",
    ):
        samples = [v for r in rows if (v := _number(r, key)) is not None]
        lines.append(f"{key}: {_percentiles(samples)}")
    return lines


class Sample(NamedTuple):
    at: float
    actual: float | None
    local: float | None
    effective: float | None
    configured: float | None
    depth: float | None
    headroom: float | None
    smallest: float | None
    blocker: str
    remaining: float | None
    age: float | None
    active: float | None


def _timeline(
    events: list[Event], since: float
) -> tuple[list[Sample], float | None, int]:
    # Completion records can arrive in a different order from dispatch.
    charges: list[tuple[float, float]] = []
    missing = 0
    for event in events:
        if event.kind != "request_completed":
            continue
        row = event.data
        total = _number(row, "total_ms")
        offset = _number(row, "dispatch_ms")
        tokens = _actual(row, "actual_input")
        if (
            tokens is not None
            and total is not None
            and offset is not None
            and offset <= total
        ):
            charges.append((event.at - (total - offset) / 1000, tokens))
        elif event.at >= since:
            missing += 1
        if (output := _actual(row, "actual_output")) is not None:
            charges.append((event.at, output))
    pending = deque(sorted(charges))
    window: deque[tuple[float, float]] = deque()
    used = 0.0
    peak: float | None = None
    samples = []
    times = {
        e.at: e.data for e in events if e.kind == "budget_snapshot" and e.at >= since
    }
    for at in sorted(times.keys() | {t for t, _ in charges if t >= since}):
        while pending and pending[0][0] <= at:
            charge = pending.popleft()
            used += charge[1]
            window.append(charge)
        while window and window[0][0] <= at - 60:
            used -= window.popleft()[1]
        actual = used if window else None
        if actual is not None:
            peak = max(peak or 0, actual)
        if at not in times:
            continue
        row = times[at]
        effective = _number(row, "effective_tpm")
        local = _number(row, "local_used")
        headroom = (
            effective - local if effective is not None and local is not None else None
        )
        blocker = (
            "none"
            if row.get("blocker", "unknown") is None
            else _label(row.get("blocker"))
        )
        samples.append(
            Sample(
                at,
                actual,
                local,
                effective,
                _number(row, "configured_tpm"),
                _number(row, "queue_depth"),
                headroom,
                _number(row, "smallest_cost"),
                blocker,
                _number(row, "azure_remaining"),
                _number(row, "azure_age_s"),
                _number(row, "in_flight"),
            )
        )
    return samples, peak, missing


def _budget(samples: list[Sample], peak: float | None, missing: int) -> list[str]:
    lines = [
        f"Peak known actual (60s): {_fmt(peak)} | unplaced or unknown inputs: {missing}"
    ]
    if not samples:
        return [*lines, "No budget snapshots"]
    last = samples[-1]
    queued = [s for s in samples if s.depth]
    headrooms = [s.headroom for s in queued if s.headroom is not None]
    blocked: dict[str, float] = defaultdict(float)
    weighted = observed = opportunities = 0.0
    for s, following in itertools.pairwise(samples):
        if not s.depth:
            continue
        seconds = min(following.at - s.at, 5.0)
        blocked[s.blocker] += seconds
        if s.actual is not None and s.effective:
            weighted += seconds * s.actual / s.effective
            observed += seconds
        if (
            s.blocker == "protection"
            and s.headroom is not None
            and s.smallest is not None
            and s.headroom >= s.smallest
        ):
            opportunities += seconds
    utilization = _fmt(100 * weighted / observed if observed else None)
    lines.append(
        f"Queued utilization {utilization}% over {_fmt(observed)}s of known usage"
    )
    lines.append(
        "Blocked seconds: "
        + (", ".join(f"{k}={_fmt(v)}" for k, v in blocked.items()) or "-")
    )
    lines.append(
        f"Protected backfill opportunity: {_fmt(opportunities)}s (not guaranteed)"
    )
    comparable = [
        s for s in queued if s.headroom is not None and s.smallest is not None
    ]
    fits = sum(
        s.headroom >= s.smallest
        for s in comparable
        if s.headroom is not None and s.smallest is not None
    )
    lines.extend(
        [
            f"Last actual (60s) / local (61s) / effective / configured: "
            f"{_fmt(last.actual)} / {_fmt(last.local)} / "
            f"{_fmt(last.effective)} / {_fmt(last.configured)}",
            f"Azure remaining {_fmt(last.remaining)} (age {_fmt(last.age)}s) | "
            f"in flight {_fmt(last.active)} | queue {_fmt(last.depth)} "
            f"| blocker {last.blocker}",
            f"Queued snapshots {len(queued)}/{len(samples)} | "
            f"blockers: {_counts([s.blocker for s in queued])}",
            f"Queued local headroom p50/p95/p99: {_percentiles(headrooms)} "
            f"| smallest fits local tokens {fits}/{len(comparable)}",
        ]
    )
    for key in ("actual", "local"):
        for limit in ("effective", "configured"):
            ratios = [
                100 * getattr(s, key) / getattr(s, limit)
                for s in queued
                if getattr(s, key) is not None and getattr(s, limit)
            ]
            lines.append(f"Queued {key}/{limit} %: {_percentiles(ratios)}")
    return lines


_PAGE = """<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';
 style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Proxy telemetry</title>
<style>
body{font:16px system-ui;margin:2rem auto;padding:0 1rem;max-width:80rem;
background:#10202b;color:#e4edf5}h1,h2,summary{color:#6de3ce}
section{background:#192f40;padding:1rem;margin:1rem 0;border-radius:.7rem;
overflow:auto}pre,table{font:14px/1.6 monospace}td,th{text-align:right;
padding:.3rem .5rem;white-space:nowrap}tr:hover{background:#285069}
summary{cursor:pointer}input{padding:.6rem}meter{width:6rem}
</style><h1>Proxy telemetry</h1>
<label>Filter run or deployment <input type="search" id="filter"></label>
<script>
document.querySelector('#filter').oninput = function(){
 for(const section of document.querySelectorAll('section')){
  const name=section.querySelector('h2').textContent.toLowerCase();
  section.hidden=!name.includes(this.value.toLowerCase());
 }
};
</script>"""


def _chart(samples: list[Sample]) -> str:
    if len(samples) < 2:
        return ""
    start = samples[0].at
    span = max(samples[-1].at - start, 0.001)
    ceiling = max(
        1,
        *(
            max(s.actual or 0, s.configured or 0, s.effective or 0, s.local or 0)
            for s in samples
        ),
    )
    depth = max(1, *(s.depth or 0 for s in samples))
    legend = []
    paths = []
    for key, color in [
        ("configured", "#cdb5ff"),
        ("effective", "#ffb454"),
        ("local", "#64bcff"),
        ("actual", "#61eeaf"),
        ("depth", "#ff8181"),
    ]:
        legend.append(f'<span style="color:{color}">{key}</span>')
        points = []
        move = True
        for s in samples:
            value = getattr(s, key)
            if value is None:
                move = True
                continue
            x = 1000 * (s.at - start) / span
            y = (
                290 - 60 * value / depth
                if key == "depth"
                else 205 - 200 * value / ceiling
            )
            points.append(f"{'M' if move else 'L'}{x:.1f},{y:.1f}")
            move = False
        paths.append(f'<path stroke="{color}" d="{" ".join(points)}"/>')
    return (
        f"<p>{' · '.join(legend)} | tokens 0-{_fmt(ceiling)} | queue 0-{depth:g}</p>"
        '<svg viewBox="0 0 1000 300" fill="none" stroke-width="2">'
        + "".join(paths)
        + f"</svg><p>{_stamp(start)} — {_stamp(samples[-1].at)}</p>"
    )


def _table(samples: list[Sample]) -> str:
    if not samples:
        return ""
    parts = [
        "<details><summary>Budget history (latest 1,000 snapshots)</summary>",
        "<table><thead><tr><th>Time (UTC)</th><th>Actual 60s</th><th>Local 61s</th>",
        "<th>Effective</th><th>Configured</th><th>Queue</th><th>Headroom</th>",
        "<th>Smallest</th><th>Blocker</th><th>Azure left</th><th>Age (s)</th>",
        "<th>In flight</th><th>Local / effective</th></tr></thead><tbody>",
    ]
    for s in reversed(samples[-1000:]):
        parts.append("<tr><td>" + _stamp(s.at) + "</td>")
        for value in s[1:]:
            text = value if isinstance(value, str) else _fmt(value)
            parts.append(f"<td>{escape(text)}</td>")
        meter = ""
        if s.effective and s.local is not None:
            meter = f'<meter max="{s.effective}" value="{s.local}"></meter>'
        parts.append(f"<td>{meter}</td></tr>")
    return "".join(parts) + "</tbody></table></details>"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S")


def render(args: argparse.Namespace, *, html: bool = False) -> str:
    since = time.time() - args.last if args.last else -math.inf
    events, skipped = _load(args.directory, since - 60)
    groups: dict[tuple[str, str], list[Event]] = defaultdict(list)
    budgets: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for e in events:
        budgets[e.run, e.deployment].append(e)
        if e.at >= since:
            groups[
                e.run if args.compare_runs else "all runs",
                e.deployment if args.by_deployment else "all deployments",
            ].append(e)
    notice = f"Skipped records/files: {skipped}. - = unavailable. Known usage only; "
    notice += (
        "Azure usage only, input at dispatch, output at settlement. "
        "Queued durations capped at 5s per sample. Local fit ignores other limits. "
        "Times in UTC (Coordinated Universal Time)."
    )
    drops: dict[str, float] = defaultdict(float)
    for event in events:
        drops[event.run] = max(drops[event.run], _number(event.data, "dropped") or 0)
    if sum(drops.values()):
        notice += (
            f" Incomplete: at least {sum(drops.values()):g} events dropped across runs."
        )
    if not groups:
        notice += " No telemetry in range."
    parts = [_PAGE + "<p>" + notice + "</p>" if html else notice]

    def section(title: str, lines: list[str], samples: list[Sample]) -> None:
        text = "\n".join(lines)
        if html:
            parts.append(
                f"<section><h2>{escape(title)}</h2><pre>{escape(text)}</pre>"
                f"{_chart(samples)}{_table(samples)}</section>"
            )
        else:
            parts.append(f"\n{title}\n{text}")

    for (run, deployment), group in sorted(groups.items()):
        section(
            f"{run} / {deployment} through {_stamp(group[-1].at)} UTC",
            _summary(group),
            [],
        )
    for (run, deployment), group in sorted(budgets.items()):
        if group[-1].at >= since:
            samples, peak, missing = _timeline(group, since)
            section(
                f"Budget: {run} / {deployment}",
                _budget(samples, peak, missing),
                samples,
            )
    return "\n".join(parts)


def _stats(args: argparse.Namespace) -> int:
    print(render(args), flush=True)
    return 0


def _watch(args: argparse.Namespace) -> int:
    try:
        while True:
            _stats(args)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130


def _report(args: argparse.Namespace) -> int:
    path: Path = args.output
    if path.suffix.lower() != ".html" or path.is_symlink():
        raise ValueError("Choose a regular .html output path")
    page = render(args, html=True)
    atomic_write(path, page)
    print(f"Wrote {path}")
    return 0


def _duration(text: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", text)
    if not match:
        raise argparse.ArgumentTypeError("expected a duration like 30s, 15m, 2h or 1d")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for name, func, help_text in (
        ("stats", _stats, "summarize local proxy telemetry"),
        ("watch", _watch, "refresh local telemetry until interrupted"),
        ("report", _report, "write a standalone interactive telemetry report"),
    ):
        parser = subparsers.add_parser(name, help=help_text)
        parser.set_defaults(func=func)
        parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
        parser.add_argument(
            "--last",
            type=_duration,
            default=900 if name == "watch" else None,
            help="look back from now (30s, 15m, 2h, 1d; watch defaults to 15m)",
        )
        parser.add_argument(
            "--by-deployment",
            action="store_true",
            help="split request summaries by deployment",
        )
        parser.add_argument(
            "--compare-runs", action="store_true", help="split request summaries by run"
        )
        if name == "watch":
            parser.add_argument(
                "--interval",
                type=_duration,
                default=5,
                help="refresh period (default 5s)",
            )
        if name == "report":
            parser.add_argument(
                "--output", "-o", type=Path, default=DEFAULT_DIRECTORY / "report.html"
            )
