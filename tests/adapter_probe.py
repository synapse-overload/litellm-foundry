"""Offline upgrade observations, not expectations. Run as tests.adapter_probe."""

import argparse
from importlib.metadata import version
import json
from pathlib import Path
import unittest

from tests.fakes import until
from tests.test_foundry_routes import ROUTES, ProxyRouteCase


class Probe(ProxyRouteCase):
    """One isolated loopback exchange per row, including real failure callbacks."""

    def __init__(self, route: str, scenario: str, control: bool):
        super().__init__("measure")
        self.route_kind = route
        self.scenario = scenario
        self.control = control
        self.row: dict[str, object] = {}

    async def measure(self):
        route, case = self.route_kind, self.scenario
        name = f"{route}-{case}-{int(self.control)}"
        if case == "group":
            self.settings["model_group_retry_policy"] = {name: {"DefaultRetries": 1}}
        elif case == "deployment":
            self.deployment_params["num_retries"] = 1
        deployment = self.configure(
            name,
            route,
            control=self.control,
            timeout=0.3 if case == "timeout" else None,
        )
        params = {}
        stream = case in ("early", "partial", "success", "throttle")
        if case == "early":
            self.fail_before_content(name, route)
        elif case == "partial":
            self.azure.events[name] = self.azure.terminal(name, "error")
        elif case == "throttle":
            self.azure.failures[name] = [429]
            self.azure.headers[name] = {"retry-after": "1"}
        elif case in ("timeout", "forbidden", "server", "unavailable"):
            status = {
                "timeout": 0,
                "forbidden": 403,
                "server": 500,
                "unavailable": 503,
            }[case]
            self.azure.failures[name] = [status] * (1 + self.settings["num_retries"])
        elif case == "redirect":
            self.azure.failures[name] = [307]
            path = (
                f"/openai/deployments/{name}/chat/completions"
                if route == "native"
                else "/openai/v1/responses"
            )
            self.azure.headers[name] = {"Location": self.azure.url + path}
        elif case in ("group", "deployment", "client"):
            self.azure.failures[name] = [500]
            if case == "client":
                params["max_retries"] = 1
        elif case in ("seconds", "millis", "override"):
            self.azure.failures[name] = [503]
            if case == "override":
                params["num_retries"] = 1
            elif case == "seconds":
                self.azure.headers[name] = {"retry-after": "3"}
            else:
                self.azure.headers[name] = {"retry-after-ms": "3000"}
        elif case in ("empty", "failed", "refusal"):
            self.azure.events[name] = self.azure.terminal(name, case)
        if route == "native" and not stream:
            self.azure.events[name] = self.azure.finished_chat(name, "stop", False)

        response = await self.post(name, route, stream=stream, **params)
        await self.active(0)
        await until(lambda: any(e.startswith("callback:") for e in self.trace))
        if (
            response.status_code == 200
            and case != "partial"
            and (case != "early" or self.attempts > 1)
        ):
            await until(lambda: "callback:success" in self.trace)
        sends = [i for i, event in enumerate(self.trace) if event.startswith("send:")]
        self.assertTrue(sends)
        self.assertEqual(len(sends), len(self.azure.bodies))
        self.assertIn("client:end", self.trace)
        self.row = {
            "route": route,
            "scenario": case,
            "zero_router_default": self.control,
            "status": response.status_code,
            "sends": len(sends),
            "admissions": deployment.counters["admitted"],
            "router_calls": self.trace.count("router"),
            "adapter_calls": self.attempts,
            "settlements": self.trace.count("settled"),
            "charged_tokens": self.used(name),
            "callbacks": [
                [kind, list(usage) if usage is not None else None]
                for kind, usage in self.handler.events
                if kind != "handoff"
            ],
            "sends_after": {
                boundary: sum(i > self.trace.index(boundary) for i in sends)
                for boundary in ("handoff", "settled", "client:first-body")
                if boundary in self.trace
            },
            "first_wait_at_least_three_seconds": self.delays[0] >= 3
            if self.delays
            else None,
            "trace": self.trace.copy(),
        }
        if case == "refusal":
            self.row["refusal_visible"] = "declined" in response.text


def differences(previous, current):
    """Compare decisions without treating background scheduling as policy."""

    def index(rows):
        return {
            (row["route"], row["scenario"], row["zero_router_default"]): row
            for row in rows
        }

    before, after = index(previous), index(current)
    for key in sorted(before.keys() | after.keys()):
        if key not in before or key not in after:
            yield f"{key}: scenario added or removed"
            continue
        left, right = before[key], after[key]
        for field in sorted((left.keys() | right.keys()) - {"trace"}):
            if field not in left or field not in right or left[field] != right[field]:
                yield f"{key}: {field} changed"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="New local report; never overwrite a baseline"
    )
    parser.add_argument(
        "--compare", type=Path, help="Exit 2 on changes to measured behavior"
    )
    args = parser.parse_args()
    previous = None
    if args.compare:
        previous = json.loads(args.compare.read_text(encoding="utf-8"))["observations"]
    if args.output.exists():
        parser.error("Choose a new output path")
    probes = []
    for route in ROUTES:
        cases = [
            "success",
            "throttle",
            "early",
            "seconds",
            "millis",
            "override",
            "deployment",
            "group",
            "client",
            "redirect",
            "timeout",
            "forbidden",
            "server",
            "unavailable",
        ]
        if route != "native":
            cases.extend(["partial", "empty", "failed", "refusal"])
        for scenario in cases:
            for control in (True, False):
                probes.append(Probe(route, scenario, control))
    result = unittest.TextTestRunner().run(unittest.TestSuite(probes))
    if not result.wasSuccessful():
        raise SystemExit(1)
    packages = (
        "litellm",
        "litellm-proxy",
        "openai",
        "httpx",
        "httpcore",
        "aiohttp",
        "fastapi",
        "starlette",
    )
    report = {
        "versions": {package: version(package) for package in packages},
        "observations": [probe.row for probe in probes],
    }
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, sort_keys=True)
        output.write("\n")
    if previous is not None:
        changes = list(differences(previous, report["observations"]))
        if changes:
            print(*changes, sep="\n")
            raise SystemExit(2)


if __name__ == "__main__":
    main()
