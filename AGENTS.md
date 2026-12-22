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
| `scripts/proxy.py` | `proxy` command: configure clients, run and check the proxy, launch Copilot |
| `scripts/proxy_codex.py` | opt-in Codex profile and deployment catalog |
| `scripts/foundry.py` | `foundry` command line: argument parsing and dispatch |
| `scripts/foundry_account.py` | selected account and Azure identity, shared by the commands |
| `scripts/foundry_{deploy,keys,quotas,sync}.py` | one command group each |
| `scripts/foundry_firewall.py` | IP rule replacement and the deployment journal |
| `scripts/foundry_azure.py` | the only place that runs Azure CLI |
| `scripts/foundry_diagnostics.py` | reasons and recovery steps for deploy and preflight failures |
| `scripts/foundry_deployments.py`, `scripts/foundry_capacity.py` | deployment snapshot and capacity preflight |
| `scripts/foundry_proxy_server.py` | proxy entry point: one worker, status route, request wrapper |
| `scripts/foundry_redirects.py` | keeps Azure credentials from following a redirect to another origin (wraps httpx; fails at startup if httpx changed) |
| `scripts/foundry_backoff.py` | LiteLLM integration of admission: dispatch, retries, callbacks |
| `scripts/foundry_response.py` | typed decisions: retry actions, response outcomes and failure classes |
| `scripts/foundry_outcomes.py` | bounded outcome and failure labels, the once-per-request observation; no LiteLLM imports |
| `scripts/foundry_response.py` | typed decisions on dispatch failures: what may be resent (429, a proven pre-stream 503) and what never is |
| `scripts/foundry_admission.py` | per-deployment queue, reservations, settings and diagnostics |
| `scripts/foundry_counting.py` | bounded worker threads that count large request bodies |
| `scripts/foundry_budget.py`, `scripts/foundry_estimate.py`, `scripts/foundry_ratelimit.py` | window accounting, token estimates, rate-limit headers; no LiteLLM imports |
| `main.bicep`, `foundry-models.json` | infrastructure and the pinned models |
| `docs/admission-control.md` | why admission control works the way it does |
| `.agents/skills/` | skills shared by Copilot CLI, Codex and Claude Code; see its `README.md` |
| `.agents/vendor/` | the vendored Microsoft Foundry skill, which no agent loads on its own |

## Commands

```sh
uv sync --locked
uv run test          # or: uv run test tests.test_proxy
uv run lint          # add --fix to repair and reformat
uv run typecheck
```

Run `test`, `lint` and `typecheck` before every commit. The full `test` run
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
  (`python -m scripts.foundry`), although the project itself uses 3.15. Ruff and
  mypy target 3.13, and `tests/test_python_compatibility.py` checks the syntax.
- Modules that can also run as plain files guard their imports with
  `if TYPE_CHECKING or __package__:`.
- Tests never call Azure. Patch `scripts.foundry_azure.az`, and patch
  `scripts.foundry_account.ROOT` to redirect files to a temporary directory.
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
