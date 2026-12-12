# Azure Foundry models in GitHub Copilot CLI

Use one Copilot login and one `/model` picker. GitHub-hosted models use your
Copilot plan; `litellm/astra`, `litellm/sol`, `litellm/terra`, and `litellm/luna`
use your Azure deployments through an authenticated loopback proxy. Selecting
a Foundry model does not change your default model or subscription.

## Use an existing deployment

Run these commands from the checkout root on Windows or Linux. Install
[uv](https://docs.astral.sh/uv/) (0.13.15 or newer) and GitHub Copilot CLI
with saved-provider support (tested with 1.0.125). Use your usual signed-in
terminal, without the old `COPILOT_HOME`, `COPILOT_OFFLINE`, or provider
environment overrides. There is no need to source a script or set a variable.
Use separate checkouts on Windows and Linux/WSL: a `.venv` is not portable
between operating systems.

```text
uv sync --locked
uv run --locked python -m scripts.proxy configure
uv run --locked python -m scripts.proxy start
```

`configure` adds the four models to your normal `~/.copilot/providers.json`
without writing any keys there. It preserves unrelated providers, models, and
settings, does nothing on a repeat run, and refuses conflicting entries. Don't
edit the provider list concurrently. It does not sign in, deploy anything,
change defaults, or rewrite an active session.

`start` stays in the foreground. In a **second terminal**, optionally check the
local model list without making a billable inference request, then launch Copilot:

```text
uv run --locked python -m scripts.proxy check
copilot
```

In `/model`, select a Foundry model or switch back to any GitHub model your
plan offers. To start a single session on a specific deployment, use
`copilot --model litellm/terra`. GitHub-hosted models do not need the proxy;
Foundry models do. Stop your proxy with Ctrl+C.

**Running alongside another proxy:** use `--port 4001` (or another free port)
on **all three** `proxy` subcommands (`configure`, `start`, and `check`). The
default is `127.0.0.1:4000`.

### Credentials and configuration

- The proxy accepts `start --credentials FILE` for an explicit credentials
  file. Otherwise it uses `AZURE_OPENAI_BASE_URL` and `AZURE_OPENAI_API_KEY`
  **as a pair** if either is set. With neither set, it looks in `.secrets` for
  `foundry.json`, then `foundry.env.ps1`, then `foundry.env.sh`. The old files
  are read as data, never executed. An existing working key needs no lookup.
- A new `foundry.json` uses `{"endpoint":"https://RESOURCE.openai.azure.com","api_key":"..."}`.
  The endpoint may already end in `/openai/v1`. Keep the file private; the
  [credential helper](#optional-azure-operations) writes it with restricted
  permissions. After you rotate the upstream key yourself, refresh this local
  file or the environment pair before restarting the proxy.
- On first start the proxy generates a **separate local** `.secrets/proxy.key`.
  It reuses that key on restart. Copilot's provider configuration contains a
  command that reads only the local key, not the Azure key. Keep the checkout
  somewhere only trusted users can write. If you move it, remove the old
  `litellm` provider entries and rerun `configure` so the key path is correct.
- [`litellm.yaml`](litellm.yaml) is the model catalog for both tools. Azure
  receives deployment aliases, not base model IDs. The TPM/RPM entries are
  local routing limits, **not** Azure quota allocations. Match them to your
  deployments, especially after a fresh deployment. After editing the catalog,
  restart the proxy and rerun `configure`; resolve any conflicting or retired
  entries explicitly rather than overwriting other providers.

**Optional per-launch provider file:** `configure --providers-file PATH` writes
to an alternate file. Set `COPILOT_PROVIDERS_CONFIG` to its absolute path only
for the Copilot process that should use it. This selects an alternative BYOK
list, not an alternative login or session store. Without `--providers-file`,
`configure` respects `COPILOT_PROVIDERS_CONFIG`, then `COPILOT_HOME`, then the
normal home directory. The CLI's `copilot help providers` explains saved
providers; `COPILOT_PROVIDER_BASE_URL` alone is legacy routing, and
`COPILOT_OFFLINE=true` disables GitHub features rather than enabling this setup.

## Optional Azure operations

Only these commands require a signed-in Azure CLI. They target an explicit
subscription without changing the CLI's default. Replace the uppercase values:

| Purpose | Command |
| --- | --- |
| Read the existing `key1` into `.secrets/foundry.json` without printing or rotating it | `uv run --locked python -m scripts.foundry credentials --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE` |
| Report unallocated quota (not remaining TPM in the current minute) | `uv run --locked python -m scripts.foundry quotas --subscription SUBSCRIPTION_ID --region francecentral --deployment-type GlobalStandard --json` |
| **Create or update Azure resources** | `uv run --locked python -m scripts.foundry deploy --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE --location francecentral --capacity 10` |

The Azure helpers also run with plain Python 3.13+ (`python -m scripts.foundry`
or `python3 -m scripts.foundry`); they do not import LiteLLM or need `uv`.
For quotas, omit `--region` for discovery; repeat `--region` or `--model` to
include several. For deployment, reuse the **same name and group** on reruns:
omitting `--name` generates a new resource name. The deploy helper looks up
your public IPv4 via ipify unless you pass `--public-ip`.

[`main.bicep`](main.bicep) provisions the Foundry account and four
GlobalStandard deployments. The account firewall denies access except from
the supplied egress IP; rerunning deployment replaces that allow-list entry.
The NSG protects a separate future-client subnet, not the public Foundry
endpoint. Local key authentication is enabled. Model availability and capacity
depend on the subscription and region.

## Source control and local checks

Commit the Bicep template, scripts, LiteLLM configuration, and `uv.lock`.
Credentials, virtual environments, session histories, quota exports, and
generated ARM templates stay local.

```text
uv run --locked python -m unittest discover -s tests
```
