# Azure Foundry models in GitHub Copilot CLI and Codex CLI

Use one Copilot login and one `/model` picker. GitHub-hosted models use your
Copilot plan; routes such as `litellm/astra` and `litellm/terra` use your Azure
deployments through an authenticated loopback proxy. A synced proxy only serves
routes whose deployments are available. Selecting a Foundry model does not
change your default model or subscription.

For Codex CLI, use a [separate Foundry profile](#use-a-foundry-profile-in-codex-cli)
with the same proxy and deployments. Plain `codex` keeps its usual provider.

This page is all you need to use the proxy:

- **No Azure account yet, or no models in it:** [bootstrap a fresh subscription](#bootstrap-a-fresh-subscription).
- **Deployments already exist:** [use them in Copilot CLI](#use-an-existing-deployment-with-your-regular-copilot-home)
  or [in Codex CLI](#use-a-foundry-profile-in-codex-cli).
- **Requests wait or fail with 429:** [rate limits](#rate-limits).
- **Manage the Azure account:** [keys, firewall, quota and deployments](#optional-azure-operations).
- **What LiteLLM does underneath:** [just enough LiteLLM](docs/litellm-primer.md).

To change the code instead, start with [CONTRIBUTING.md](CONTRIBUTING.md).

## Bootstrap a fresh subscription

Clone this repository and work from its root. Install [uv](https://docs.astral.sh/uv/)
(0.13.15+), and GitHub Copilot CLI or Codex CLI. Azure CLI is not needed.

Replace the placeholders below. The second command [signs in](#sign-in-to-azure). The first
deployment in a subscription also registers two resource providers, `Microsoft.CognitiveServices`
and `Microsoft.Network`. That takes subscription-level permission; without it, ask a subscription
owner to register them under **Resource providers** in the Azure portal.

```sh
uv sync --locked
uv run foundry login
uv run foundry deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral
```

The default deploys **no models**. It creates an `AIServices` account whose public
endpoint only allows one public IPv4 (`--public-ip IP`, or detected via ipify). The
separate VNet/NSG does not protect that endpoint. The account name must be globally
unique. The equivalent using Azure CLI directly:

```sh
az group create --subscription SUB --name RG --location francecentral
az bicep build --file foundry_local_proxy/data/main.bicep --stdout
az deployment group create --subscription SUB --resource-group RG --mode Incremental --template-file foundry_local_proxy/data/main.bicep --parameters foundryName=ACCOUNT allowedPublicIp=IP location=francecentral
```

To include models, add one of these to `uv run foundry deploy`:

- `--max-quota` deploys the four pinned `GlobalStandard` model versions in
  [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json) at their largest
  possible capacity. Before any Azure write it checks the versions, unallocated
  subscription quota, regional capacity and SKU constraints. If a model cannot be
  deployed or an alias already exists, it stops rather than skipping or resizing it.
- `--capacity N` uses a fixed capacity.

Azure can still reject a deployment if availability changes after the check, and ARM
deployments are not atomic. With direct Bicep, set `modelCapacity=N`, or the per-alias
`modelCapacities` object in a parameters file. An account-only deployment in incremental
mode leaves existing models in place.

Once the account has a healthy Azure OpenAI deployment with Responses API support, select
it, sync its catalog and launch Copilot. For Codex, replace the last command with
[configuring the profile](#use-a-foundry-profile-in-codex-cli).

```sh
uv run foundry target --subscription SUB --resource-group RG --name ACCOUNT
uv run foundry sync-deployments
uv run proxy launch
```

`proxy launch` uses a separate Copilot home, `.copilot-local` (or `--home PATH`), which may
prompt for GitHub sign-in, and a temporary provider file, proxy key and loopback port. It
checks the model list without inference before starting Copilot. When Copilot exits, it
stops only its own proxy and removes its temporary files. On Windows it supports native
Copilot CLI and standard npm installations. Pass Copilot options after `--`:
`uv run proxy launch -- --model litellm/astra`.

To export a standalone **key-free** LiteLLM YAML file, which the launcher does not need,
use `render-config` (create `.local` first if needed). It also syncs the snapshot; warnings
and progress go to stderr. The file references `FOUNDRY_BASE_URL`, `AZURE_API_KEY` and
`LITELLM_MASTER_KEY` instead of containing their values.

```sh
uv run foundry render-config --subscription SUB --resource-group RG --name ACCOUNT > .local/litellm.yaml
```

## Use an existing deployment with your regular Copilot home

Install [uv](https://docs.astral.sh/uv/) (0.13.15 or newer) and GitHub Copilot CLI with
saved-provider support (tested with 1.0.125). On Windows or Linux, run these commands from
the checkout root in your usual signed-in terminal, without old `COPILOT_HOME`,
`COPILOT_OFFLINE` or provider environment overrides. Use separate checkouts on Windows and
Linux/WSL: a `.venv` is not portable between operating systems.

```text
uv sync --locked
uv run foundry setup
uv run proxy configure
uv run proxy
```

[`foundry setup`](#set-up-a-machine) signs in to Azure, selects the account and saves what the
proxy needs. After that, configuration and startup work offline. When a deployment changes, run
[`foundry sync-deployments`](#sync-deployments-from-azure).

`configure` adds the available proxy models to your normal `~/.copilot/providers.json`,
without any keys. It does not sign in, deploy, change defaults or rewrite an active session.
It preserves existing entries, does nothing on a repeat run, and refuses conflicting
entries. It never prunes or replaces one either: if a sync retires a model or changes its
underlying model ID, remove just that `litellm` model entry and rerun `configure`. Don't
edit the provider list concurrently.

`uv run proxy` is short for `uv run proxy start` and stays in the foreground; stop it with
Ctrl+C. In a **second terminal**, optionally check the model list (no billable inference),
then launch Copilot:

```text
uv run proxy check
copilot
```

In `/model`, pick a Foundry model or any GitHub model your plan offers. Only Foundry models
need the proxy. To start one session on a specific deployment, use
`copilot --model litellm/terra`.

**Running alongside another proxy:** use `--port 4001` (or another free port)
on every `proxy` subcommand that talks to it or points a client at it:
`configure`, `start`, `check` and `status`. The default is the port saved by `foundry setup`,
or else `127.0.0.1:4000`.

**Reusing an existing local key:** `--existing-proxy-key FILE` makes `start` serve with the
key that an already-open session's provider reads, without creating or replacing it.
`check`, `status` and `configure` accept it too. While that session is open, do **not** rerun
`configure` without it, or replace the key.

## Use a Foundry profile in Codex CLI

Install Codex CLI (tested with 0.179.0) on `PATH`. With a
[selected account](#optional-azure-operations) and a synced deployment
snapshot, run from the checkout root:

```sh
uv run proxy configure --client codex
uv run proxy start
```

In a second terminal, run `codex --profile foundry`. Codex may report that profiles use
embedded mode rather than its shared background server; this does not affect the proxy.

If the proxy is already running, skip `start`. For a non-default port, use
the same `--port` on `configure`, `start` and `check`. For example, to use
an existing proxy on `127.0.0.1:55555` and start on the `astra` deployment:

```sh
uv run proxy configure --client codex --port 55555 --default-model astra
uv run proxy check --port 55555
codex --profile foundry
```

Use `/model` to switch deployments, or `codex --profile foundry --model terra`
to pick one for a session. Use the deployment alias, not `litellm/terra`.
Without `--default-model`, configuration keeps the previous profile default
if still available, otherwise it picks the first alias alphabetically.

`configure` writes `foundry.config.toml` and `foundry.models.json` under `CODEX_HOME`
(default `~/.codex`) and leaves `config.toml` and sign-in alone:

- **Separate profile:** Codex loads a custom model catalog **instead of** its built-in
  list, so the change is opt-in.
- **Key:** the [provider's auth command](https://developers.openai.com/codex/config-advanced/#custom-model-providers)
  reads the local `.secrets/proxy.key` created by `start`, or the file passed to
  `configure --existing-proxy-key`. Neither key is copied into the profile.
- **Links:** `CODEX_HOME` may be a symbolic link, but the two generated files may not.
- **Model metadata:** works offline, from `codex debug models --bundled` for matching base
  models. Unrecognized models get basic settings and a warning.
- **Web search:** a new profile turns it off (`web_search = "disabled"`). You can change that
  line in `foundry.config.toml`.

After a deployment sync, restart the proxy, rerun `configure --client codex` with your port,
and reopen Codex; this also removes retired aliases. Rerun it after moving the checkout or
updating Codex, too. A refresh preserves your saved model choices and other settings. If the
generated provider or catalog was edited, or one file is missing, move both files aside
first. `proxy launch` is Copilot-only.

## Rate limits

The proxy knows each deployment's TPM (tokens per minute) and RPM (requests per
minute) limits from the [deployment snapshot](#sync-deployments-from-azure). A
request that does not fit waits in a queue for up to three minutes instead of
failing, and a 429 from Azure is retried after the time Azure asks for. When that
is not enough, the client sees one of these:

| Situation | Response | What you can do |
| --- | --- | --- |
| No capacity within the wait limit, or the queue is full | HTTP 429 `queue_timeout` or `queue_full` | Wait for the time in `Retry-After`, run fewer sessions at once, or use another deployment |
| Azure asked for a pause longer than the wait limit | HTTP 429 `deployment_cooling_down` | The same |
| Azure refused the request and it cannot be retried in time | Azure's own 429 | The same |
| The text alone exceeds the deployment's whole TPM | HTTP 413 `request_exceeds_tpm_budget` | Shorten the conversation, or use a deployment with more capacity |
| The text alone exceeds the model's context window | HTTP 400 `context_length_exceeded` | Shorten the conversation; the proxy never does that itself |

While the proxy runs, `uv run proxy status` shows each deployment's limits, usage,
queue and counters. The wait limit, retries, queue size and more can be set in
[`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml), which lists
the defaults. [Rate limiting, diagnostics and telemetry](docs/rate-limiting.md)
explains the behavior, the counters, and how to record local performance data. If 429s start
right after a key change, check the key first: LiteLLM
[briefly blocks a deployment](docs/litellm-primer.md#4-router-choosing-a-deployment) that
rejected it.

## Credentials and configuration

**Upstream (Azure) key**

- The proxy uses the first of these that is set:
  1. the file given with `--credentials FILE`. Use the same one on `start`, `configure` and
     `check`, so they share a catalog;
  2. `AZURE_OPENAI_BASE_URL` and `AZURE_OPENAI_API_KEY`, **as a pair** if either is set;
  3. `foundry.json`, `foundry.env.ps1`, then `foundry.env.sh` in `.secrets`. The two old
     script files are read as data, never executed.
- The [Foundry CLI](#optional-azure-operations) saves the selected account, endpoint and key
  together in a private `foundry.json`; it never rewrites an explicit file or environment
  override. Older JSON files with just `endpoint` and `api_key` still work. Restart the proxy
  after switching accounts or refreshing a key.
- A symbolic link is followed only when named with `--credentials`; the proxy and `foundry`
  refuse one in place of a saved credentials file.
- The key is sent only to the endpoint's own origin: when an HTTP redirect leads to another
  scheme, host or port, the proxy removes `api-key`, `Authorization`, `x-api-key` and
  `Ocp-Apim-Subscription-Key`. It does not follow a redirect of a WebSocket connection at all.

**Local proxy key**

- The first start generates a **separate local** `.secrets/proxy.key`, reused on restart.
  Copilot's provider configuration contains a command that reads only this key, not the
  Azure key.
- Keep the checkout somewhere only trusted users can write. If you move it, remove the old
  `litellm` provider entries and rerun `configure` so the key path is correct.

**Behavior**

- The proxy serves HTTP only and answers every WebSocket connection with 403, because
  admission control does not cover WebSockets. Do not turn them on in the generated Copilot
  and Codex profiles.
- [`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml) holds router, retry and
  admission settings and optional local caps, not a model list. The proxy
  [generates its LiteLLM configuration](docs/litellm-primer.md#2-configuration-file) from this
  file and the [deployment snapshot](#sync-deployments-from-azure).
- Unsupported request parameters are not dropped: Responses API parameters such as reasoning
  effort go to Azure, which can reject the request if the deployment does not support one.
- For the models pinned in [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json),
  the generated Copilot entries advertise its values for vision, tool calls, thinking, token
  limits and reasoning effort levels. Other model IDs get Copilot's own defaults rather than
  guesses. Rerunning `configure` adds the values to entries that lack them.

**Optional per-launch provider file:** `configure --providers-file PATH` writes to another
file. Set `COPILOT_PROVIDERS_CONFIG` to its absolute path only for the Copilot process that
should use it. This selects another BYOK list, not another login or session store. Without the
flag, `configure` uses `COPILOT_PROVIDERS_CONFIG`, then `COPILOT_HOME`, then the normal home
directory. `copilot help providers` explains saved providers. `COPILOT_PROVIDER_BASE_URL`
alone is legacy routing, and `COPILOT_OFFLINE=true` disables GitHub features rather than
enabling this setup.

## Optional Azure operations

`uv run foundry` manages the Azure account used by this checkout. It does not change VS Code,
Azure CLI's default subscription, or the proxy's local key. To select an existing account,
[sign in](#sign-in-to-azure) and run the first command below. This **reads** the account's keys; it
does not deploy, rename or regenerate anything.

```sh
uv run foundry target --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE
uv run foundry target
```

The second command shows the saved subscription, group and account without contacting Azure
or revealing a key. To switch accounts in the same group, `--name NEW_RESOURCE` is enough;
otherwise pass the full target. Then restart the proxy. With the same model aliases, clients
need no reconfiguration.

### Set up a machine

`uv run foundry setup` asks for what it cannot find out itself, usually only the port:

1. how to [sign in to Azure](#sign-in-to-azure), if you are not signed in;
2. the subscription and the account, if there is more than one;
3. the port on which the proxy listens;
4. whether to admit this machine in the account's firewall, if it is not admitted yet.

Messages name the command `foundry-local-proxy`, which offers every subcommand of `foundry` and
`proxy`; in a checkout, all three work.

It shows a summary before it changes anything. Then it saves the account's key, its deployments
and limits, the port and a new local proxy key in the [state directory](#where-files-are-kept).
You can run it again at any time; an existing local proxy key is kept.

**Without questions**, for scripts, containers and images, after `foundry login` or with a service
principal. Every flag is required, and all missing ones are listed at once:

```sh
uv run foundry setup --non-interactive --subscription SUB --resource-group RG --name ACCOUNT --port 4000 --firewall update
```

`--firewall update` adds this machine's public address and leaves other rules alone; with
`--old-ip IP` it replaces that address. `--firewall keep` changes nothing in Azure.

**Without an Azure sign-in on that machine**, copy the snapshot from the
`.local/foundry-deployments` directory of a machine that has synced the account:

```sh
uv run foundry setup --endpoint https://ACCOUNT.openai.azure.com --key-file FILE --snapshot SNAPSHOT.json --port 4000
```

`--key-file -` reads the Azure key from standard input. There is no flag for the key itself,
because other users of the machine could see it. The account's firewall must already admit the
machine.

### Sign in to Azure

The `foundry` commands that contact Azure need a sign-in; the proxy itself does not, because it
only uses the saved model key.

| Situation | Command |
| --- | --- |
| Any machine, also over SSH: enter a code in a browser on another device | `uv run foundry login` |
| This machine has a browser; also for security keys and single sign-on | `uv run foundry login --method browser` |
| An Azure virtual machine with a managed identity | `uv run foundry login --method managed-identity` |
| A guest account, or an account in several organizations | add `--tenant TENANT_ID` |
| Sign out | `uv run foundry logout` |

Your organization may block device codes; use the browser then. The sign-in is saved in the
private `.secrets/azure-login.json`. It can manage everything that your Azure account can, so
sign out on a machine that you do not keep.

Two others work without `foundry login`: a service principal in `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID` and `AZURE_CLIENT_SECRET` (or `AZURE_CLIENT_CERTIFICATE_PATH`), which takes
precedence, and an existing `az login`, which is used when nothing was saved.

### Operations

| Operation on the selected account | Command |
| --- | --- |
| Refresh the local upstream key **without rotating** | `uv run foundry credentials` |
| Switch the local credential to an existing slot | `uv run foundry credentials --slot key2` |
| **Regenerate** one Azure key and refresh the local copy | `uv run foundry rotate-key --slot key1 --yes` |
| Update the firewall to this machine's current public IPv4 | `uv run foundry firewall` |
| Adopt an existing firewall rule on first use | `uv run foundry firewall --old-ip PREVIOUS_PUBLIC_IPV4` |
| Allow this machine too, next to the rules of others | `uv run foundry firewall --keep-existing` |
| Read deployment models, versions, and rate limits into the local proxy snapshot | `uv run foundry sync-deployments` |
| Report unallocated quota (not remaining TPM this minute) | `uv run foundry quotas --region francecentral --deployment-type GlobalStandard --json` |
| **Deploy an account without models** | `uv run foundry deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral` |
| **Deploy an account and four models at their largest preflighted capacity** | `uv run foundry deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral --max-quota` |
| Export key-free LiteLLM YAML from the current Azure deployments | `uv run foundry render-config` |

**Quotas:** omit `--region` for discovery, or repeat `--region` or `--model` to filter. Without
a selected account, pass `--subscription`.

**Key rotation affects every client using that Azure slot.** For a planned rotation of `key1`:

1. Run `credentials --slot key2`, restart the proxy, and move other clients off `key1`.
2. Run `rotate-key --slot key1 --yes`. It leaves `key2` valid and saves the new `key1` privately.
3. Restart the proxy when ready to use it.

After an interrupted or ambiguous rotation, run `uv run foundry credentials --slot key1` to
refresh from Azure; do **not** regenerate again just to recover. Without `--slot`,
`credentials` keeps a matching local key, otherwise it uses `key1`.

**Firewall:** `firewall` adds and verifies the new host rule before removing only the previous
managed one. Other IP ranges, VNet rules and network access settings are preserved.

- `--public-ip NEW_PUBLIC_IPV4` skips IP discovery. If an update is interrupted, repeat it with
  the same new IP.
- If other rules exist but there is no ownership record, identify the previous rule with
  `--old-ip`. Older records need the same confirmation before a rule is removed.
- If the new IP already has an exact host rule, it is used without taking ownership, so a later
  update leaves it alone. To adopt it when no IP is managed, pass the same IP to `--old-ip` and
  `--public-ip`.
- The command stops if public network access is disabled, because an IP rule cannot grant
  access in that state.
- Ownership is stored per account under `.local/foundry-firewall`. Avoid simultaneous firewall
  edits from other tools or checkouts.

**Deployment is different from a firewall update.** [`main.bicep`](foundry_local_proxy/data/main.bicep)
replaces the account's allow-list with the supplied egress IP and enables public network
access and key authentication.

- **Target:** `deploy` never reuses the selected account implicitly; if one is selected, it
  requires `--name`. With none selected, pass `--subscription` and optionally
  `--resource-group` and `--name`; without `--name` it generates a new account name.
  Redeploying an existing account requires `--name ACCOUNT` and `--allow-existing-account`.
  `deploy` does not switch the local proxy.
- **Recovery:** `deploy` journals the ARM request before submitting it. After a failed or
  interrupted deployment, `firewall` checks ARM and the live ACL before replacing a rule. A
  successful account write is tracked even if a model failed.
  - ARM is still running: retry after it finishes.
  - There is no ARM record: retry the deployment with the same IP.
  - A completed deployment leaves ownership unclear: redeploy with that IP, or confirm the
    existing rule with `--old-ip`.

### Troubleshooting a failed deployment

When `deploy` or its `--max-quota` preflight fails for a cause Azure reports with a stable
service code, the command prints `Deployment failed: Azure reported CODE (reason).` and what
to do, instead of Azure's own text. The code comes from the structured error, including a
cause nested in a wrapper such as `DeploymentFailed`, never from a message's wording. Other
failures print a general message.

| Reason | Codes | What to do |
| --- | --- | --- |
| Quota exhausted | `InsufficientQuota`, `QuotaExceeded` | Free quota by lowering other deployments, or request an increase in the Azure AI Foundry portal under **Management center > Quota** for the subscription and region. `uv run foundry quotas --deployment-type GlobalStandard` shows what is unallocated. |
| Model or capacity not available here | `SkuNotAvailable`, `DeploymentModelNotSupported`; preflight: version not listed, or no regional capacity | Deploy in another region with `--location`, or choose another model or version in [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json). |
| Capacity not allowed | `InvalidResourceProperties` when its message names a capacity; preflight: no valid size fits | Use a capacity within the model's minimum, maximum and step. `--max-quota` picks the largest valid one; with `--capacity N`, N must satisfy those limits. |
| Azure data missing or inconsistent | preflight only | Check that the [Azure sign-in](#sign-in-to-azure) has access to the subscription and that the region name is right, then rerun. |

Once the cause is fixed, rerun the same command. The output names the portal location because
the quota page's address cannot be built and verified offline. It never includes keys,
Azure's raw messages or request details, and nothing about the failure is saved.

### Sync deployments from Azure

```sh
uv run foundry sync-deployments
uv run proxy
```

The sync reads the selected account and changes neither Azure resources nor
local credentials. It reports what Azure returned and which routes changed since the previous
sync. With a legacy credentials file, pass `--subscription`, `--resource-group` and `--name`;
there is no need to switch credentials first. The key-free snapshot is saved under
`.local/foundry-deployments` and applied when the proxy restarts. Then rerun `proxy configure`
to add new routes to Copilot CLI, or `proxy configure --client codex` to refresh the Foundry
profile.

- **Snapshot:** startup never contacts Azure's management plane, but needs a snapshot for the
  effective upstream endpoint. An explicit HTTPS port `443` matches the default; different
  hosts or nondefault ports do not match. Rerun the sync after deployment or quota changes,
  and once when upgrading from a snapshot that did not record paused deployments. The proxy
  warns about a snapshot over 24 hours old but uses it. A failed sync leaves the last one intact.
- **Routes:** each unpaused Azure OpenAI deployment that has succeeded and advertises Responses
  API support becomes a [route](docs/litellm-primer.md#3-routes-and-adapters) under its deployment name, even when several use the same base
  model. Paused, deleted, unhealthy and unsupported ones are omitted. Startup fails if no route
  is left.
- **Limits:** routes use Azure's base model and reported per-deployment limits, from
  deployment-wide 60-second `token` and `request` rules only. A missing or unrecognized limit is
  reported, never inferred from SKU capacity, subscription quota or the other metric. These are
  not live remaining capacity and do not prevent all 429s.
- **Local caps:** to stay below Azure's allocation, set `foundry_sync.local_caps` in
  [`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml), keyed by Azure deployment
  name with `tpm` and/or `rpm`. A cap never raises an Azure limit, and works even if Azure omits
  that limit. The proxy warns at startup about a name here, or under
  `foundry_admission.deployments`, that matches no synced deployment.

## Where files are kept

| What | Flag | Environment variable | Default |
| --- | --- | --- | --- |
| **State:** keys, the Azure sign-in, the selected account, the port, snapshots, firewall journals, telemetry | `--state-dir DIR` on every command | `FOUNDRY_PROXY_STATE_DIR` | see below |
| **Runtime:** the generated LiteLLM configuration, deleted on exit | `--runtime-dir DIR` on `proxy start` | `FOUNDRY_PROXY_RUNTIME_DIR` | the system's temporary directory |
| **Copilot's provider list** | `proxy configure --providers-file FILE` | `COPILOT_PROVIDERS_CONFIG`, `COPILOT_HOME` | `~/.copilot` |
| **Codex profile and catalog** | | `CODEX_HOME` | `~/.codex` |
| **`proxy launch` session** | `--home DIR` | | `.copilot-local` in the state directory |

A flag wins over its variable. The two `FOUNDRY_PROXY_` variables must hold absolute paths. Every
command, including `proxy configure`, must use the same state directory, which the variable makes
easy. Keep it on storage that survives a restart. The runtime directory can be a `tmpfs`.

By default, a checkout keeps its state in its own directories: keys are in
`.secrets`, and snapshots, firewall journals and telemetry are in `.local`. A copy
installed from the wheel never writes next to its code, which an upgrade replaces.
It keeps the same two directories under:

- Linux and macOS: `$XDG_STATE_HOME/foundry-local-proxy`, by default
  `~/.local/state/foundry-local-proxy`.
- Windows: `%LOCALAPPDATA%\foundry-local-proxy`.

Nothing is moved from one place to the other.
