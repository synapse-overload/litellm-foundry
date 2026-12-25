# Azure Foundry models in GitHub Copilot CLI and Codex CLI

Use one Copilot login and one `/model` picker. GitHub-hosted models use your
Copilot plan; routes such as `litellm/astra` and `litellm/terra` use your Azure
deployments through an authenticated loopback proxy. A synced proxy only serves
routes whose deployments are available. Selecting a Foundry model does not
change your default model or subscription.

For Codex CLI, use a [separate Foundry profile](#use-a-foundry-profile-in-codex-cli)
with the same proxy and deployments. Plain `codex` keeps its usual provider.

This page is all you need to use the proxy:

1. [Install](#install) the packages.
2. **No Azure account yet, or no models in it:** [bootstrap a fresh subscription](#bootstrap-a-fresh-subscription).
3. [Set up the machine](#set-up-a-machine).
4. Use the models [in Copilot CLI](#use-the-models-in-copilot-cli) or
   [in Codex CLI](#use-a-foundry-profile-in-codex-cli).

Later:

- **Requests wait or fail with 429:** [rate limits](#rate-limits).
- **Manage the Azure account:** [keys, firewall, quota and deployments](#optional-azure-operations).
- **What LiteLLM does underneath:** [just enough LiteLLM](docs/litellm-primer.md).

To change the code instead, start with [CONTRIBUTING.md](CONTRIBUTING.md).

## Install

Packages exist for Debian 13, Ubuntu 24.04 and 26.04, Fedora 45 and openSUSE Leap 16.1, on x86-64
and arm64 (such as a Raspberry Pi with a 64-bit system). They contain everything, including Python.
On Windows, macOS and other systems, [run the proxy from its source code](docs/run-from-source.md).

Download two files from the [latest release](https://github.com/synapse-overload/litellm-foundry/releases/latest)
into an empty directory, `foundry-local-proxy` and `foundry-local-proxy-runtime`, both for your system:

| System | x86-64 | arm64 |
| --- | --- | --- |
| Debian, Ubuntu | `…_amd64.deb` | `…_arm64.deb` |
| Fedora, openSUSE | `….x86_64.rpm` | `….aarch64.rpm` |

Then install both from that directory:

```sh
sudo apt install ./foundry-local-proxy*.deb                              # Debian, Ubuntu
sudo dnf install ./foundry-local-proxy*.rpm                              # Fedora
sudo zypper install --allow-unsigned-rpm ./foundry-local-proxy*.rpm      # openSUSE
```

The packages are not signed. To check a download, run `sha256sum --check --ignore-missing SHA256SUMS`
with the `SHA256SUMS` file of the same release.

This adds the `foundry-local-proxy` command and a system service, which starts with the machine once
it is [set up](#set-up-a-machine).

- **Upgrade:** install the files of a newer release the same way. Settings and keys stay, and a
  running service restarts. If the release still needs the runtime you have, only the small
  `foundry-local-proxy` file is needed.
- **Remove:** remove both packages with `apt`, `dnf` or `zypper`. The keys and settings stay in
  `/var/lib/foundry-local-proxy` until you delete that directory; `apt purge` deletes it for you.

## Bootstrap a fresh subscription

Skip this if you have a Foundry account with models.

Replace the placeholders below. The first command [signs in](#sign-in-to-azure). The first
deployment in a subscription also registers two resource providers, `Microsoft.CognitiveServices`
and `Microsoft.Network`. That takes subscription-level permission; without it, ask a subscription
owner to register them under **Resource providers** in the Azure portal.

```sh
sudo foundry-local-proxy login
sudo foundry-local-proxy deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral
```

The default deploys **no models**. It creates an `AIServices` account whose public
endpoint only allows one public IPv4 (`--public-ip IP`, or detected via ipify). The
separate VNet/NSG does not protect that endpoint. The account name must be globally
unique.

To include models, add one of these to `deploy`:

- `--max-quota` deploys the four pinned `GlobalStandard` model versions in
  [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json) at their largest
  possible capacity. Before any Azure write it checks the versions, unallocated
  subscription quota, regional capacity and SKU constraints. If a model cannot be
  deployed or an alias already exists, it stops rather than skipping or resizing it.
- `--capacity N` uses a fixed capacity.

Azure can still reject a deployment if availability changes after the check, and ARM
deployments are not atomic. An account-only deployment leaves existing models in place.

Once the account has a healthy Azure OpenAI deployment with Responses API support,
[set up the machine](#set-up-a-machine).

## Set up a machine

```sh
sudo foundry-local-proxy setup
```

It asks for what it cannot find out itself, usually only the port:

1. how to [sign in to Azure](#sign-in-to-azure), if you are not signed in;
2. the subscription and the account, if there is more than one;
3. the port on which the proxy listens;
4. whether to admit this machine in the account's firewall, if it is not admitted yet.

It shows a summary before it changes anything. Then it saves the account's key, its deployments
and limits, the port and a new local proxy key in the [state directory](#where-files-are-kept), and
starts the service. You can run it again at any time; an existing local proxy key is kept.

**Then admit each person who uses the proxy**, including yourself, and have them sign in again:

```sh
sudo usermod -aG foundry-proxy-users "$USER"
```

Members of this group can use the proxy, but cannot read the Azure key or change the configuration.
Check the model list, which runs no billable inference:

```sh
foundry-local-proxy check
```

The service is an ordinary systemd service: `sudo systemctl restart foundry-local-proxy` restarts
it, and `sudo journalctl -u foundry-local-proxy` shows its log.

### Without questions

For scripts, containers and images, after `login` or with a
[service principal](#sign-in-to-azure). Every flag is required, and all missing ones are listed at
once:

```sh
sudo foundry-local-proxy setup --non-interactive --subscription SUB --resource-group RG --name ACCOUNT --port 4000 --firewall update
```

`--firewall update` adds this machine's public address and leaves other rules alone; with
`--old-ip IP` it replaces that address. `--firewall keep` changes nothing in Azure.

**Without an Azure sign-in on that machine**, copy the snapshot from the `foundry-deployments`
directory of a machine that has synced the account, `/var/lib/foundry-local-proxy/.local/foundry-deployments`:

```sh
sudo foundry-local-proxy setup --endpoint https://ACCOUNT.openai.azure.com --key-file FILE --snapshot SNAPSHOT.json --port 4000
```

`--key-file -` reads the Azure key from standard input. There is no flag for the key itself,
because other users of the machine could see it. The account's firewall must already admit the
machine.

**In a container without systemd**, run the proxy in the foreground with `foundry-local-proxy start`
after the setup. It only listens on `127.0.0.1`, so the clients must run in the same container.

## Use the models in Copilot CLI

Install GitHub Copilot CLI with saved-provider support (tested with 1.0.125). Run these commands in
your usual signed-in terminal, without `sudo`, and without old `COPILOT_HOME`, `COPILOT_OFFLINE` or
provider environment overrides:

```sh
foundry-local-proxy configure
copilot
```

In `/model`, pick a Foundry model or any GitHub model your plan offers. Only Foundry models
need the proxy. To start one session on a specific deployment, use
`copilot --model litellm/terra`.

`configure` adds the available proxy models to your normal `~/.copilot/providers.json`,
without any keys. It does not sign in, deploy, change defaults or rewrite an active session.
It preserves existing entries, does nothing on a repeat run, and refuses conflicting
entries. It never prunes or replaces one either: if a sync retires a model or changes its
underlying model ID, remove just that `litellm` model entry and rerun `configure`. Don't
edit the provider list concurrently.

When a deployment changes in Azure, [sync the deployments](#sync-deployments-from-azure).

**Another port:** the commands use the port saved by `setup`, or else `4000`. To talk to another
proxy, add `--port` to `configure`, `check` and `status`.

**Reusing an existing local key:** `--existing-proxy-key FILE` makes `start` serve with the
key that an already-open session's provider reads, without creating or replacing it.
`check`, `status` and `configure` accept it too. While that session is open, do **not** rerun
`configure` without it, or replace the key.

## Use a Foundry profile in Codex CLI

Install Codex CLI (tested with 0.179.0) on `PATH`. Then, without `sudo`:

```sh
foundry-local-proxy configure --client codex
codex --profile foundry
```

Codex may report that profiles use embedded mode rather than its shared background server; this
does not affect the proxy.

To start on a certain deployment, add `--default-model astra` to `configure`. Use `/model` to switch
deployments, or `codex --profile foundry --model terra` to pick one for a session. Use the
deployment alias, not `litellm/terra`. Without `--default-model`, configuration keeps the previous
profile default if still available, otherwise it picks the first alias alphabetically.

`configure` writes `foundry.config.toml` and `foundry.models.json` under `CODEX_HOME`
(default `~/.codex`) and leaves `config.toml` and sign-in alone:

- **Separate profile:** Codex loads a custom model catalog **instead of** its built-in
  list, so the change is opt-in.
- **Key:** the [provider's auth command](https://developers.openai.com/codex/config-advanced/#custom-model-providers)
  reads the [local proxy key](#credentials-and-configuration), or the file passed to
  `configure --existing-proxy-key`. Neither key is copied into the profile.
- **Links:** `CODEX_HOME` may be a symbolic link, but the two generated files may not.
- **Model metadata:** works offline, from `codex debug models --bundled` for matching base
  models. Unrecognized models get basic settings and a warning.
- **Web search:** a new profile turns it off (`web_search = "disabled"`). You can change that
  line in `foundry.config.toml`.

After a deployment sync, rerun `configure --client codex` and reopen Codex; this also removes
retired aliases. Rerun it after updating Codex, too. A refresh preserves your saved model choices
and other settings. If the generated provider or catalog was edited, or one file is missing, move
both files aside first.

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

While the proxy runs, `foundry-local-proxy status` shows each deployment's limits, usage,
queue and counters. The wait limit, retries, queue size and more can be set in
[`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml), which lists
the defaults. The packages install it in
`/usr/lib/foundry-local-proxy/lib/python3.15/site-packages/foundry_local_proxy/data`; restart the
service after a change, and keep a copy, because an upgrade replaces the file.
[Rate limiting, diagnostics and telemetry](docs/rate-limiting.md)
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
- [`setup` and the Azure commands](#optional-azure-operations) save the selected account, endpoint and key
  together in a private `foundry.json`; they never rewrite an explicit file or environment
  override. Older JSON files with just `endpoint` and `api_key` still work. Restart the proxy
  after switching accounts or refreshing a key.
- A symbolic link is followed only when named with `--credentials`; the proxy and the Azure
  commands refuse one in place of a saved credentials file.
- The key is sent only to the endpoint's own origin: when an HTTP redirect leads to another
  scheme, host or port, the proxy removes `api-key`, `Authorization`, `x-api-key` and
  `Ocp-Apim-Subscription-Key`. It does not follow a redirect of a WebSocket connection at all.

**Local proxy key**

- `setup`, or the first start, generates a **separate local** `.secrets/proxy.key`, reused on restart.
  Copilot's provider configuration contains a command that reads only this key, not the
  Azure key.
- Only members of `foundry-proxy-users` can read it.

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

`foundry-local-proxy` also manages the Azure account behind the proxy. It does not change VS Code,
Azure CLI's default subscription, or the proxy's local key. To switch to another existing account,
[sign in](#sign-in-to-azure) and run the first command below. This **reads** the account's keys; it
does not deploy, rename or regenerate anything.

```sh
sudo foundry-local-proxy target --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE
sudo foundry-local-proxy target
```

The second command shows the saved subscription, group and account without contacting Azure
or revealing a key. To switch accounts in the same group, `--name NEW_RESOURCE` is enough;
otherwise pass the full target. Then [sync the deployments](#sync-deployments-from-azure) and restart
the service. With the same model aliases, clients need no reconfiguration.

These commands change the configuration of the whole machine, so they need `sudo`.

### Sign in to Azure

The commands that contact Azure need a sign-in, and `setup` offers one. The proxy itself does not,
because it only uses the saved model key.

| Situation | Command |
| --- | --- |
| Any machine, also over SSH: enter a code in a browser on another device | `sudo foundry-local-proxy login` |
| This machine has a browser; also for security keys and single sign-on | `sudo foundry-local-proxy login --method browser` |
| An Azure virtual machine with a managed identity | `sudo foundry-local-proxy login --method managed-identity` |
| A guest account, or an account in several organizations | add `--tenant TENANT_ID` |
| Sign out | `sudo foundry-local-proxy logout` |

Your organization may block device codes; use the browser then. The sign-in is saved in the
private `.secrets/azure-login.json`. It can manage everything that your Azure account can, so
sign out on a machine that you do not keep.

Two others work without `login`: a service principal in `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID` and `AZURE_CLIENT_SECRET` (or `AZURE_CLIENT_CERTIFICATE_PATH`), which takes
precedence, and an existing `az login`, which is used when nothing was saved. `sudo` passes on
neither: name the variables in `sudo --preserve-env=AZURE_CLIENT_ID,AZURE_TENANT_ID,AZURE_CLIENT_SECRET`,
and run `az login` as root.

### Operations

| Operation on the selected account | Command |
| --- | --- |
| Refresh the local upstream key **without rotating** | `sudo foundry-local-proxy credentials` |
| Switch the local credential to an existing slot | `sudo foundry-local-proxy credentials --slot key2` |
| **Regenerate** one Azure key and refresh the local copy | `sudo foundry-local-proxy rotate-key --slot key1 --yes` |
| Update the firewall to this machine's current public IPv4 | `sudo foundry-local-proxy firewall` |
| Adopt an existing firewall rule on first use | `sudo foundry-local-proxy firewall --old-ip PREVIOUS_PUBLIC_IPV4` |
| Allow this machine too, next to the rules of others | `sudo foundry-local-proxy firewall --keep-existing` |
| Read deployment models, versions, and rate limits into the local proxy snapshot | `sudo foundry-local-proxy sync-deployments` |
| Report unallocated quota (not remaining TPM this minute) | `sudo foundry-local-proxy quotas --region francecentral --deployment-type GlobalStandard --json` |
| **Deploy an account without models** | `sudo foundry-local-proxy deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral` |
| **Deploy an account and four models at their largest preflighted capacity** | `sudo foundry-local-proxy deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral --max-quota` |
| Export key-free LiteLLM YAML from the current Azure deployments | `sudo foundry-local-proxy render-config` |

**Quotas:** omit `--region` for discovery, or repeat `--region` or `--model` to filter. Without
a selected account, pass `--subscription`.

**Key rotation affects every client using that Azure slot.** For a planned rotation of `key1`:

1. Run `credentials --slot key2`, restart the proxy, and move other clients off `key1`.
2. Run `rotate-key --slot key1 --yes`. It leaves `key2` valid and saves the new `key1` privately.
3. Restart the proxy when ready to use it.

After an interrupted or ambiguous rotation, run `sudo foundry-local-proxy credentials --slot key1` to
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
| Quota exhausted | `InsufficientQuota`, `QuotaExceeded` | Free quota by lowering other deployments, or request an increase in the Azure AI Foundry portal under **Management center > Quota** for the subscription and region. `sudo foundry-local-proxy quotas --deployment-type GlobalStandard` shows what is unallocated. |
| Model or capacity not available here | `SkuNotAvailable`, `DeploymentModelNotSupported`; preflight: version not listed, or no regional capacity | Deploy in another region with `--location`, or choose another model or version in [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json). |
| Capacity not allowed | `InvalidResourceProperties` when its message names a capacity; preflight: no valid size fits | Use a capacity within the model's minimum, maximum and step. `--max-quota` picks the largest valid one; with `--capacity N`, N must satisfy those limits. |
| Azure data missing or inconsistent | preflight only | Check that the [Azure sign-in](#sign-in-to-azure) has access to the subscription and that the region name is right, then rerun. |

Once the cause is fixed, rerun the same command. The output names the portal location because
the quota page's address cannot be built and verified offline. It never includes keys,
Azure's raw messages or request details, and nothing about the failure is saved.

### Sync deployments from Azure

```sh
sudo foundry-local-proxy sync-deployments
sudo systemctl restart foundry-local-proxy
```

The sync reads the selected account and changes neither Azure resources nor
local credentials. It reports what Azure returned and which routes changed since the previous
sync. With a legacy credentials file, pass `--subscription`, `--resource-group` and `--name`;
there is no need to switch credentials first. The key-free snapshot is saved under
`.local/foundry-deployments` and applied when the proxy restarts. Then rerun `configure`
to add new routes to Copilot CLI, or `configure --client codex` to refresh the Foundry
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
| **Runtime:** the generated LiteLLM configuration, deleted on exit | `--runtime-dir DIR` on `start` | `FOUNDRY_PROXY_RUNTIME_DIR` | the system's temporary directory |
| **Copilot's provider list** | `configure --providers-file FILE` | `COPILOT_PROVIDERS_CONFIG`, `COPILOT_HOME` | `~/.copilot` |
| **Codex profile and catalog** | | `CODEX_HOME` | `~/.codex` |

A flag wins over its variable. The two `FOUNDRY_PROXY_` variables must hold absolute paths. Every
command, including `configure`, must use the same state directory, which the variable makes
easy. Keep it on storage that survives a restart. The runtime directory can be a `tmpfs`.

The packages keep the state in `/var/lib/foundry-local-proxy`, shared by the service and everyone who
uses it: keys are in `.secrets`, and snapshots, firewall journals and telemetry are in `.local`.
[Running from the source code](docs/run-from-source.md) uses the same two directories in the
checkout. A copy installed from the Python wheel keeps them under:

- Linux and macOS: `$XDG_STATE_HOME/foundry-local-proxy`, by default
  `~/.local/state/foundry-local-proxy`.
- Windows: `%LOCALAPPDATA%\foundry-local-proxy`.

Nothing is moved from one place to the other.
