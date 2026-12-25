# Agent instructions

Guidance for AI (artificial intelligence) coding agents and human contributors.
`CLAUDE.md` only imports this file, so edit this one.

## What this is

A local, authenticated LiteLLM proxy that makes Azure AI Foundry model
deployments selectable in GitHub Copilot CLI and Codex CLI, plus
commands that manage the Azure account behind it. See [README.md](README.md).

## Layout

| Path | Contents |
| --- | --- |
| `foundry_local_proxy/proxy.py` | `proxy` command: configure clients, run and check the proxy, launch Copilot |
| `foundry_local_proxy/proxy_codex.py` | opt-in Codex profile and deployment catalog |
| `foundry_local_proxy/foundry.py` | `foundry` command line: argument parsing and dispatch |
| `foundry_local_proxy/foundry_account.py` | selected account and Azure identity, shared by the commands |
| `foundry_local_proxy/foundry_{deploy,keys,quotas,sync}.py` | one command group each |
| `foundry_local_proxy/foundry_firewall.py` | IP rule replacement and the deployment journal |
| `foundry_local_proxy/foundry_azure.py` | the only place that runs Azure CLI |
| `foundry_local_proxy/foundry_diagnostics.py` | reasons and recovery steps for deploy and preflight failures |
| `foundry_local_proxy/foundry_deployments.py`, `foundry_local_proxy/foundry_capacity.py` | deployment snapshot and capacity preflight |
| `foundry_local_proxy/foundry_models.py` | reads the pinned models and what each can do |
| `foundry_local_proxy/foundry_proxy_server.py` | proxy entry point: one worker, status route, request wrapper |
| `foundry_local_proxy/foundry_redirects.py` | keeps Azure credentials from following a redirect to another origin (wraps httpx; fails at startup if httpx changed) |
| `foundry_local_proxy/foundry_websockets.py` | refuses WebSocket clients, and WebSocket redirects on LiteLLM's own connections to Azure (fails at startup if websockets changed) |
| `foundry_local_proxy/foundry_backoff.py` | LiteLLM integration of admission: dispatch, retries, callbacks |
| `foundry_local_proxy/foundry_response.py` | typed decisions: retry actions, response outcomes and failure classes; what may be resent (429, a proven pre-stream 503) and what never is |
| `foundry_local_proxy/foundry_outcomes.py` | bounded outcome and failure labels, the once-per-request observation; no LiteLLM imports |
| `foundry_local_proxy/foundry_admission.py` | per-deployment queue, reservations, settings and diagnostics |
| `foundry_local_proxy/foundry_counting.py` | bounded worker threads that count large request bodies |
| `foundry_local_proxy/foundry_budget.py`, `foundry_local_proxy/foundry_estimate.py`, `foundry_local_proxy/foundry_ratelimit.py` | window accounting, token estimates, rate-limit headers; no LiteLLM imports |
| `foundry_local_proxy/upstream_credentials.py` | which files hold the upstream credentials and what makes them usable, for the proxy and the commands |
| `foundry_local_proxy/private_files.py` | atomic private writes, link checks and file locks, for keys and other state |
| `foundry_local_proxy/telemetry.py`, `foundry_local_proxy/telemetry_writer.py` | opt-in observations of requests, and the background writer of their private files |
| `foundry_local_proxy/telemetry_report.py`, `foundry_local_proxy/telemetry_replay.py` | the `stats`, `watch`, `report` and `replay` commands |
| `foundry_local_proxy/paths.py` | where the bundled files are and where state is kept; no other module builds these paths |
| `foundry_local_proxy/data/` | files shipped in the wheel: `main.bicep` and the pinned `foundry-models.json`, and the LiteLLM policy |
| `README.md`, `docs/rate-limiting.md` | for users: setup and daily use; limits, counters, settings and telemetry |
| `docs/litellm-primer.md` | for both: the LiteLLM concepts used here, and what the proxy overrides |
| `CONTRIBUTING.md` | for developers: where things are documented, and the local checks |
| `docs/admission-control.md` | for developers: why admission control works the way it does |
| `docs/litellm-contract.md` | for developers: assumptions about the pinned LiteLLM, and the upgrade gate |
| `.agents/skills/` | skills shared by Copilot CLI, Codex and Claude Code; see its `README.md` |
| `.agents/vendor/` | the vendored Microsoft Foundry skill, which no agent loads on its own |

## Commands

```sh
uv sync --locked
uv run pytest --cov              # one module: uv run pytest tests/test_proxy.py
uv run ruff check                # add --fix to repair
uv run ruff format               # add --diff to check without rewriting
uv run mypy --platform linux
uv run mypy --platform win32
```

Run all of them before every commit. `pytest --cov` runs the whole suite and
enforces a branch-coverage floor (`fail_under` in `pyproject.toml`): cover new
code rather than lowering it, and raise it when coverage grows.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):
`type(scope): summary`.

- Types: `feat`, `fix`, `docs`, `refactor`, `test`, `build`, `ci`, `perf`,
  `style`, `chore`.
- The scope is optional, for example `foundry`, `proxy`, `firewall` or `bicep`.
- Write the summary in the imperative, without a trailing period, and keep the
  first line within 72 characters.
- Mark a breaking change with `!` before the colon and a `BREAKING CHANGE:` footer.
- Keep one logical change per commit, and explain why in the body.

The earliest commits predate this rule.

## Code conventions

- Prefer readable over compact: blank lines between steps, named intermediate
  values, small functions, and docstrings that say why.
- The Azure commands must keep running on plain Python 3.13
  (`python -m foundry_local_proxy.foundry`), although the project itself uses 3.15. Ruff and
  mypy target 3.13, and `tests/test_python_compatibility.py` checks the syntax.
- Modules that can also run as plain files guard their imports with
  `if TYPE_CHECKING or __package__:`.
- Tests never call Azure. Patch `foundry_local_proxy.foundry_azure.az`, and patch
  `foundry_local_proxy.paths.state_root` to redirect files to a temporary directory.
- Never print or log keys, or the output of Azure CLI credential commands.

## Agent skills and prompts

Keep project-specific skills, agents and prompts in this repository, never
in the home directory. Write skills in `.agents/skills/`, which Copilot CLI and
Codex read; Claude Code finds each through an entry in `.claude/skills/` with
the same name and description. `tests/test_agent_skills.py` checks that they
agree. The one role, a read-only `failure-path-reviewer`, has a file for each
agent in `.claude/agents/`, `.github/agents/` and `.codex/agents/`. See
`.agents/skills/README.md`.

## Never commit

Keys, endpoints, subscription IDs, real account or resource group names, personal
IP addresses, user names or local paths. Use placeholders such as `my-foundry`
and the documentation address `203.0.113.4`. Local state belongs in `.secrets/`
and `.local/`, which Git ignores.
