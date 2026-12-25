# Azure Foundry models in GitHub Copilot CLI and Codex CLI

Use one Copilot login and one `/model` picker. GitHub-hosted models use your
Copilot plan; routes such as `litellm/astra` and `litellm/terra` use your Azure
deployments through an authenticated loopback proxy. A synced proxy only serves
routes whose deployments are available. Selecting a Foundry model does not
change your default model or subscription.

For Codex CLI, use a [separate Foundry profile](#use-a-foundry-profile-in-codex-cli)
with the same proxy and deployments. Plain `codex` keeps its usual provider.

## Bootstrap a fresh subscription

From the checkout root, install Azure CLI with Bicep, [uv](https://docs.astral.sh/uv/)
(0.13.15+), and either GitHub Copilot CLI or Codex CLI. Sign in to Azure CLI and
replace the placeholders below. Register the resource providers once if they are
not already registered; this needs subscription-level permission.

```sh
az login
az provider register --namespace Microsoft.CognitiveServices --subscription SUB --wait
az provider register --namespace Microsoft.Network --subscription SUB --wait
uv sync --locked
uv run foundry deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral
```

The commands are `foundry` and `proxy`, and their messages use those names. From a
checkout, run them through `uv run`, as shown here.

The default deploys **no models**. It creates an `AIServices` account whose public
endpoint only allows the supplied public IPv4 (`--public-ip IP`, or detected via
ipify). The separate VNet/NSG does not protect the account endpoint. Use a globally
unique account name. The equivalent account-only deployment using Azure CLI directly:

```sh
az group create --subscription SUB --name RG --location francecentral
az bicep build --file foundry_local_proxy/data/main.bicep --stdout
az deployment group create --subscription SUB --resource-group RG --mode Incremental --template-file foundry_local_proxy/data/main.bicep --parameters foundryName=ACCOUNT allowedPublicIp=IP location=francecentral
```

To include models on that run, add `--max-quota` to `uv run foundry deploy`. It
checks the exact four pinned `GlobalStandard` model versions in
[`foundry-models.json`](foundry_local_proxy/data/foundry-models.json), unallocated subscription quota,
regional capacity, and SKU constraints before any Azure writes. If any model
cannot be deployed or an alias already exists, it stops rather than skipping or
resizing it. Azure can still reject a deployment if availability changes after
preflight; ARM deployments are not atomic. For an explicitly chosen fixed capacity,
use `--capacity N` instead. With direct Bicep, set `modelCapacity=N` for a fixed
capacity or supply the per-alias `modelCapacities` object in a parameters file.
Account-only deployments in incremental mode leave existing models in place.

Once the account has at least one healthy Azure OpenAI deployment with Responses
API support, select it, then sync its catalog. The last command launches Copilot;
for Codex, skip that command and [configure the profile](#use-a-foundry-profile-in-codex-cli).

```sh
uv run foundry target --subscription SUB --resource-group RG --name ACCOUNT
uv run foundry sync-deployments
uv run proxy launch
```

To generate a standalone **key-free** LiteLLM YAML file instead of only syncing,
use `render-config` in place of `sync-deployments` (create `.local` first if
needed). It syncs the snapshot too; warnings and progress go to stderr. The file
references `FOUNDRY_BASE_URL`, `AZURE_API_KEY`, and `LITELLM_MASTER_KEY` rather than
embedding their values. The launcher does not need this export.

```sh
uv run foundry render-config --subscription SUB --resource-group RG --name ACCOUNT > .local/litellm.yaml
```

`proxy launch` creates `.copilot-local` (or `--home PATH`), sets `COPILOT_HOME`
for the Copilot child, and uses a temporary provider file, proxy key, and loopback
port. It checks the model list without inference before starting Copilot, then
stops only its own proxy and removes its temporary files when Copilot exits.
An isolated home may prompt for GitHub sign-in. On Windows, the launcher supports
both native Copilot CLI and standard npm installations. To pass CLI options, use
`uv run proxy launch -- --model litellm/astra`.

## Use an existing deployment with your regular Copilot home

Run these commands from the checkout root on Windows or Linux. Install
[uv](https://docs.astral.sh/uv/) (0.13.15 or newer) and GitHub Copilot CLI
with saved-provider support (tested with 1.0.125). Use your usual signed-in
terminal, without the old `COPILOT_HOME`, `COPILOT_OFFLINE`, or provider
environment overrides. There is no need to source a script or set a variable.
Use separate checkouts on Windows and Linux/WSL: a `.venv` is not portable
between operating systems.

```text
uv sync --locked
uv run foundry sync-deployments
uv run proxy configure
uv run proxy
```

The first sync needs an Azure CLI login and a [selected account](#optional-azure-operations)
(or explicit target flags for legacy credentials). The proxy works offline for
configuration and startup once it has a snapshot for the upstream endpoint.

`configure` adds the available proxy models to your normal
`~/.copilot/providers.json` without writing any keys there. It preserves existing
entries, does nothing on a repeat run, and refuses conflicting entries. If a
sync retires a model or changes its underlying model ID, remove just the affected
`litellm` model entry and rerun `configure`; it will not prune or replace it for
an existing session. Don't edit the provider list concurrently. It does not
sign in, deploy anything, change defaults, or rewrite an active session.

`uv run proxy` is shorthand for `uv run proxy start` and stays in the foreground.
In a **second terminal**, optionally check the local model list without making
a billable inference request, then launch Copilot:

```text
uv run proxy check
copilot
```

In `/model`, select a Foundry model or switch back to any GitHub model your
plan offers. To start a single session on a specific deployment, use
`copilot --model litellm/terra`. GitHub-hosted models do not need the proxy;
Foundry models do. Stop your proxy with Ctrl+C.

**Running alongside another proxy:** use `--port 4001` (or another free port)
on **all three** `proxy` subcommands (`configure`, `start`, and `check`). The
default is `127.0.0.1:4000`.

**Reusing an existing local key:** `start --existing-proxy-key FILE` serves with
the key that an already-open session's provider reads, without creating or
replacing it. `check` and `configure` accept the same option. Do **not**
rerun `configure` without it, or replace the key, while that session is open.

## Use a Foundry profile in Codex CLI

Install Codex CLI (tested with 0.179.0) on `PATH`. With a
[selected account](#optional-azure-operations) and a synced deployment
snapshot, run from the checkout root:

```sh
uv run proxy configure --client codex
uv run proxy start
```

In a second terminal, run `codex --profile foundry`. Codex may report that
profiles use embedded mode rather than its shared background server. This
does not affect the LiteLLM proxy.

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

Codex loads a custom model catalog **instead of** its built-in list. To keep
this change opt-in, `configure` writes `foundry.config.toml` and
`foundry.models.json` under `CODEX_HOME` (default `~/.codex`), leaving
`config.toml` and sign-in alone. The [provider's auth command](https://developers.openai.com/codex/config-advanced/#custom-model-providers)
reads the local `.secrets/proxy.key` created by `start`, or the file passed
to `configure --existing-proxy-key` if the proxy serves another key. Neither
key is copied into the profile. `CODEX_HOME` may be a symbolic link, but the
two generated files may not. Configuration works offline:
`codex debug models --bundled` supplies metadata for matching base models.
Unrecognized models get basic settings and a warning.

After a deployment sync, restart the proxy, rerun `configure --client codex`
with your port, and reopen Codex. This refreshes the catalog, including
removing retired aliases. Rerun configuration after moving the checkout or
updating Codex, too. Refreshes preserve Codex's saved model choices and other
settings. If the generated provider or catalog was edited or one file is
missing, move both files aside before regenerating. `proxy launch` remains
Copilot-only.

## How rate limiting works

With `uv run proxy start` or `uv run proxy launch`, an
[admission controller](foundry_local_proxy/foundry_admission.py) decides when each
Responses or Chat Completions request may be sent to Azure. Each deployment has
its own budget, queue and counters, so one full queue never holds up another.
[docs/admission-control.md](docs/admission-control.md) records the design, the
facts it relies on, and its limitations. For these routes the controller is the
only owner of retries: LiteLLM's own retries, stream replay and request-chosen
fallbacks are switched off, so an admission is one send to Azure, except for
transport-level resends such as a redirect (which never carries your key to
another origin). See the
[integration contract and upgrade checks](docs/litellm-contract.md).

- **Budget.** The TPM and RPM limits in the deployment snapshot, lowered by any
  local cap, are the starting estimate. Usage is counted in sliding windows of
  a minute plus a second, so capacity returns about 61 seconds after it was
  used rather than at a UTC minute boundary. The proxy counts input from the
  request and output from the response; Azure documents which tokens count, not
  when, so that timing is a model. Requests are also paced over
  1 and 10 seconds (RPM/60 and RPM/6, at least one), because Azure evaluates
  RPM over windows of that length.
- **Estimate.** Before admission the proxy estimates the request's tokens from
  its whole body: instructions, conversation history, tool definitions and
  schemas, tool calls and outputs, images at a fixed cost and inline files at
  a rough rate. Text is counted with the `o200k_base` tokenizer that LiteLLM
  bundles, which works offline; the count is calibrated per deployment from
  the usage Azure reports for plain text requests, because the deployed
  models' own tokenizer is not published. A request that continues an earlier
  response with `previous_response_id` is charged that response's remembered
  context as well, less its instructions. Large requests are counted in worker
  threads, which is part of their waiting time.
  By default, output is reserved as a high percentile of recently observed
  outputs (4,096 tokens until there are enough), not as `max_output_tokens`,
  because Azure counts the tokens actually generated.
- **Reservation.** Admission reserves the estimate atomically, so concurrent
  requests cannot all claim the same capacity. When the response completes, the
  reservation is replaced by Azure's reported usage. A response without usage, a
  stream whose client disconnects, and a request that times out or meets a
  server error keep the whole reservation, because Azure may have used it. Like
  any other usage it stops counting after 61 seconds, although `proxy status`
  lists the reservation as active until the request ends, or for 30 minutes if
  nothing ever reports its end.
- **Azure's headers.** The `x-ratelimit-*` headers of a response adjust the
  budget before any capacity it frees is given to a waiting request. Usage that
  Azure counted beyond what this proxy sent, such as traffic from other
  clients, is checked against Azure's own limit, so a local cap is not reduced
  by it. It is assumed to continue until Azure's reset time, or for a minute,
  unless a newer response says otherwise. A reported limit below the configured
  one is treated as a temporary reduction for two minutes unless Azure confirms
  or restores it. Without a configured limit, the highest one Azure has
  reported takes its place. An older response never overrides a newer one.
- **Queue.** A request that does not fit waits in its deployment's queue (64
  requests by default) for up to three minutes, including waits for proxy retries.
  This is not an end-to-end timeout on LiteLLM or the upstream service. The queue
  shares capacity between conversations by fair queueing, identified by the
  request's `prompt_cache_key`, and keeps arrival order within a conversation.
  Requests without a key count as one conversation. Priority grows with waiting
  time, so later requests cannot keep overtaking a large one; how long it waits
  still depends on what was queued before it. A request that does not fit yet is
  not passed by smaller ones that would probably delay it, also when running
  requests are about to free capacity for it. A client that disconnects leaves
  the queue at once, and a request whose time is up is never sent.

| Situation | Response |
| --- | --- |
| The request fits now, or within the wait limit | Dispatched to LiteLLM for routing and translation |
| No capacity within the wait limit, or the queue is full | HTTP 429 `queue_timeout` or `queue_full`, with `Retry-After` and `retry-after-ms` |
| A cooldown after an Azure 429 outlasts the wait limit | HTTP 429 `deployment_cooling_down`, at once, with the same headers |
| Azure refused the request and it cannot be retried in time | Azure's own 429, with a retry time that also covers the proxy's queue |
| The text alone exceeds the deployment's whole configured TPM | HTTP 413 `request_exceeds_tpm_budget`, at once |
| The text alone exceeds the model's context window | HTTP 400 `context_length_exceeded`, at once |

The code is in the JSON body's `error.code`, where OpenAI-compatible clients
look for it. How Copilot reacts to each code has not been verified.

The two immediate refusals count only text the model certainly reads in this
request: instructions, messages, and tool calls with their results, less a 10%
tolerance for tokenizer differences. Images, files, tool schemas, reasoning,
search results, citations and the context behind `previous_response_id` are
reserved for but never cause a refusal, and neither does text when no tokenizer
is available. That makes a wrong refusal unlikely, not impossible, because Azure
publishes neither its tokenizer nor how it assembles a request. The refusals
include diagnostics (estimated input and the part relied on, output reservation,
admission cost, effective TPM, context limit and reason), and never contain
request text. The proxy never shortens a conversation. The context limit comes
from LiteLLM's model map or from `context_tokens` in the policy file. A request
with `truncation: "auto"` is not refused for its size, because Azure then
shortens it instead.

**Azure 429s.** A 429 from Azure is classified as TPM, RPM, temporarily
reduced limit, backend capacity, or other. The proxy honors `Retry-After` and
`retry-after-ms`, and Azure's `x-ms-retry-after-ms`, which counts milliseconds
(the longest valid hint wins, plus up to one second of jitter). A hint that
cannot be read is ignored. Without a hint it backs off exponentially with
jitter, from one or two seconds up to a minute; 429s from one burst count as one
step. The cooldown is shared by the deployment's requests, and the retried
request keeps the priority it had earned by waiting.

**Azure 503s.** A 503 that Azure itself returned before any stream started is
sent again, after the same hints and cooldown as a 429 (without a hint, a short
jittered backoff), at most twice per request and within `max_retries` and the
wait limit. It is a capacity signal, never counted as token exhaustion
(`upstream_503`). A timeout, a dropped connection, a 500, 502 or 504 and any
error after a stream began are never resent, because the request may have run:
the client sees the failure. LiteLLM used to resend those silently.

A request is sent again at most `max_retries` times (five by default, so six
sends in all), counting refusals that never reached Azure too, and never beyond
the wait limit. When it runs out of retries, the client gets Azure's last error
at once, after the cooldown was set and the attempt settled; `Retry-After` and
`retry-after-ms` are the only retry hints it carries. The controller stops
retrying when dispatch returns, because LiteLLM no longer replays a stream
itself. Each generated route and the router policy set LiteLLM's retry budget
to zero, the controller drops a request's `num_retries`, fallbacks and
router-settings overrides, and the proxy refuses to start if the policy
configures fallbacks or retries of its own. A same-origin redirect and
connection recovery in LiteLLM's HTTP layer cannot be switched off and still
resend [without a new admission](docs/litellm-contract.md#what-the-trace-disproved).
A redirect to another origin is followed without any credential header
(`api-key`, `Authorization`, `x-api-key`, `Ocp-Apim-Subscription-Key`), and the
proxy refuses to start if the installed httpx no longer allows that guard.
Launching an exported config with the stock `litellm` command does not install
any of this behavior.

**Diagnostics.** While the proxy runs, `uv run proxy status` prints each
deployment's configured and effective limits, local and Azure-reported
remaining capacity, queue depth and wait times, active reservations, estimator
accuracy, and counters such as 429 kinds, cancellations and continuations. It
accepts the same `--port` and `--existing-proxy-key` options as `check`. Local
usage covers `window_seconds` (61), and `retries` counts controller redispatches,
not every send to Azure: `retries_azure` follow an Azure 429 or 503 (`retries_503`
is the part that followed a 503) and `retries_unsent` follow a refusal that never
left the proxy, which cost Azure nothing. `retries_exhausted` counts requests
that used up `max_retries` or their two 503 retries, and
`client_retry_controls_removed` counts requests whose own retry or fallback keys
were dropped (`client_retry_controls_removed_unadmitted` counts those the router
did not serve with one deployment). A `model` with a comma in it, which LiteLLM
would send to every listed deployment at once, is refused with 400
`unsupported_model_list` before anything is sent and counted in the status'
top-level `rejected_unsupported_model_list`; send one request per model. A local Chat
slot refusal can also appear as an upstream 429. The proxy logs refusals and
429s as JSON on stderr. Set
`FOUNDRY_ADMISSION_LOG_LEVEL` before starting it to log more: `INFO` adds
requests that had to queue and their admission, `DEBUG` also those admitted at
once and every settlement. Logs and diagnostics contain counts and codes only,
never prompts or keys.

### Local performance telemetry

Telemetry is off by default. To record a run, set the variable in the shell
that starts the proxy (also works with `proxy launch`):

```powershell
$env:FOUNDRY_TELEMETRY = '1'
uv run proxy start
```

Use another terminal to read local data, without credentials or Azure calls:

```powershell
uv run proxy watch --by-deployment --last 15m
uv run proxy stats --last 24h --by-deployment --compare-runs
uv run proxy report --last 7d --by-deployment --compare-runs
uv run proxy replay --margin 0.10 --output-scale 0.5
```

`watch` refreshes every five seconds until interrupted. `report` writes a
standalone filterable page to `.local/telemetry/report.html` (override with
`--output`). All four commands accept `--directory` for a separate recording.
Each run is one proxy process, not necessarily one development session. Only
admitted routes through that process are instrumented, not direct Azure calls.

Each private run directory holds versioned JSONL (JavaScript Object Notation
Lines) segments rotated at 8 MiB (mebibytes). Records include deployment names,
random correlation identifiers, numeric observations and categorical outcomes,
not prompts, response text, client identifiers, keys or raw headers. Keep these
files private. While enabled, cleanup runs at startup and daily; segments older
than 14 days expire (`FOUNDRY_TELEMETRY_DAYS` accepts 1–365). Exported reports
are not pruned. A full queue or disk error drops events rather than blocking
requests; check `proxy status` for `telemetry.dropped`. Forced shutdown may lose
pending events. Remove the setting with `Remove-Item Env:FOUNDRY_TELEMETRY`
before starting the next proxy to stop recording.

Start with **queued utilization**, the blocking reason and reservation pressure.
Low usage with an empty queue is not a missed opportunity. See the
[measurement and replay limits](docs/admission-control.md#interpreting-telemetry)
before changing policy.

**Settings.** The optional `foundry_admission` section in
[`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml) changes the wait limit, the retries
after a 429 or 503 (`max_retries`, 0 to 100, default 5), queue size, output reservation
policy (`observed`, `maximum` or `none`), safety margin, short RPM windows, and
per-deployment context limits. The proxy validates it at
startup. `max_wait_seconds: 0` sends what fits at once and refuses the rest;
large requests are then estimated from their size instead of being counted.

**One process.** The accounting lives in the proxy process, which refuses to
start with more than one worker. Two proxies that share a deployment see each other only
through Azure's headers, as external traffic.

**Azure API versions:** the pinned adapter sends
`/openai/v1/responses?api-version=preview` for this catalog.
[Microsoft's API lifecycle](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle)
also documents versionless v1 GA and the introduction of Responses in
`2025-03-01-preview`. The [v1](https://github.com/Azure/azure-rest-api-specs/blob/a6943a926f76b3a2f90371b3466157eddf760e25/specification/ai/data-plane/OpenAI.v1/azure-v1-v1-generated.json),
[March](https://github.com/Azure/azure-rest-api-specs/blob/803d936c40c409ca5bb0106f3155ddb50fdb5408/specification/cognitiveservices/data-plane/AzureOpenAI/inference/preview/2025-03-01-preview/inference.json)
and [April](https://github.com/Azure/azure-rest-api-specs/blob/803d936c40c409ca5bb0106f3155ddb50fdb5408/specification/cognitiveservices/data-plane/AzureOpenAI/inference/preview/2025-04-01-preview/inference.json)
Responses specs list a default error, not guaranteed per-version 429 headers.
Microsoft's [quota guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota)
documents `retry-after-ms` in **milliseconds**; its [provisioned throughput guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/provisioned-get-started)
documents both `retry-after-ms` and `Retry-After`. This setup uses
GlobalStandard, so it handles either header or neither rather than switching
API versions on the assumption that a different version guarantees one.

### Response outcomes

Besides how a request was charged, the proxy names what the response was. This
is observation only: it never changes what a client receives, retries anything or
alters a charge. The counters are in `proxy status` for every deployment whether
or not telemetry is on, and with telemetry on each completed request also gets
`result`, `failure` and `partial_output` fields.

- **`result`** (counter `outcome_<result>`): `completed`, `empty`, `truncated`
  (a token limit), `filtered` (a content filter), `refused`, `tool_call`,
  `incomplete_other`, `failed`, `disconnected` (the client left, which is not a
  failure), `cancelled` and `unknown`. Empty means a definitive ending with
  nothing usable; text, a refusal, a tool call and other valid output all count.
  Anything that cannot be read is `unknown`, never `empty`.
- **`failure`** (counter `failure_<class>`, only with `failed`): `blocked_prompt`,
  `unsupported_tools`, `validation`, `auth`, `not_found`, `conflict`,
  `too_large`, `throttled`, `timeout`, `connection`, `server` (the provider's
  own 5xx), `adapter` (a 5xx LiteLLM raised itself, with no provider answer) or
  `other`. It is taken from the provider's codes and the HTTP status, never from
  the message. A mid-stream failure is classified by the error LiteLLM wrapped.
- **`failed_after_output`** counts failures after text, a refusal or a tool call
  had already been relayed, so partial output may be all a client has. A content
  filter that ends a response after output is `filtered`, not `blocked_prompt`,
  and counts here too. For a native Chat stream the signal is the text LiteLLM's
  wrapper relayed or a tool call, audio, image or reasoning delta; a stream that
  fails after only a refusal delta is not counted. Responses and converted Chat
  are covered completely.
- A stream no callback ever ends (a client leaving before the first chunk is one)
  is `unknown` when its lease expires.
- One result per request. A request retried after a 429 reports its last attempt,
  and late or repeated reports from LiteLLM do not add another.
- Correlation identifiers from the provider are not recorded: nothing here is an
  approved private channel for them. Prompts, responses and error messages are
  never recorded either.
- `proxy stats` and `proxy report` add a `Results` line. Records from earlier
  versions have no result and are left out of it.

Known limits: a converted Chat reply to a refusal is empty without the refusal
text (reported `empty`, though the same refusal streamed is `refused`). With
message logging off (the shipped policy) LiteLLM replaces the text of the final
object by a constant, so the proxy never judges text there: it decides from the
ending and from what was relayed, and a native Chat stream with nothing relayed
is `unknown` rather than `empty`. A server-run tool (`web_search_call` and the
like) is output, not a `tool_call`. See
[Response outcomes](docs/admission-control.md#response-outcomes) for how each
label is derived and what the evidence was.

### Credentials and configuration

- The proxy accepts `start --credentials FILE` for an explicit credentials
  file. Otherwise it uses `AZURE_OPENAI_BASE_URL` and `AZURE_OPENAI_API_KEY`
  **as a pair** if either is set. With neither set, it looks in `.secrets` for
  `foundry.json`, then `foundry.env.ps1`, then `foundry.env.sh`. The old files
  are read as data, never executed. An existing working key needs no lookup.
  A symbolic link is followed only when named with `--credentials`; the proxy and
  `foundry` both refuse one in place of a saved credentials file.
- The [Foundry CLI](#optional-azure-operations) saves the selected account, endpoint,
  and upstream key together in a private `foundry.json`. Older JSON files with just
  `endpoint` and `api_key` still work. After switching accounts or refreshing a key,
  restart the proxy. An explicit credentials file or environment override is not rewritten.
- The upstream key is sent only to the endpoint's own origin: the proxy removes
  `api-key`, `Authorization`, `x-api-key` and `Ocp-Apim-Subscription-Key` from a
  request that an HTTP redirect would send to another scheme, host or port. A
  redirect of a WebSocket connection is not followed at all.
- The proxy serves HTTP only and answers every WebSocket connection with 403,
  because admission control does not cover WebSockets. The generated Copilot and
  Codex profiles use HTTP; do not turn WebSockets on in them.
- On first start the proxy generates a **separate local** `.secrets/proxy.key`.
  It reuses that key on restart. Copilot's provider configuration contains a
  command that reads only the local key, not the Azure key. Keep the checkout
  somewhere only trusted users can write. If you move it, remove the old
  `litellm` provider entries and rerun `configure` so the key path is correct.
- [`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml) contains router, retry and
  admission settings and optional local caps, not a model list. The proxy
  generates its own LiteLLM configuration from the [Azure deployment
  snapshot](#sync-deployments-from-azure). Use the same `--credentials FILE` on
  `start`, `configure`, and `check` when overriding the upstream so they use the
  same catalog.
- LiteLLM does not drop unsupported request parameters. Responses API parameters
  such as reasoning effort are forwarded to Azure; if the deployment does not
  support one, Azure can reject the request. The generated Copilot CLI model
  entries advertise vision, tool calls, thinking, token limits, and reasoning
  effort levels for the models pinned in
  [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json), which
  holds those values. Other model IDs are left to Copilot's own capability
  defaults rather than guessed. Running `configure` again adds the values to
  entries that lack them.

**Optional per-launch provider file:** `configure --providers-file PATH` writes
to an alternate file. Set `COPILOT_PROVIDERS_CONFIG` to its absolute path only
for the Copilot process that should use it. This selects an alternative BYOK
list, not an alternative login or session store. Without `--providers-file`,
`configure` respects `COPILOT_PROVIDERS_CONFIG`, then `COPILOT_HOME`, then the
normal home directory. The CLI's `copilot help providers` explains saved
providers; `COPILOT_PROVIDER_BASE_URL` alone is legacy routing, and
`COPILOT_OFFLINE=true` disables GitHub features rather than enabling this setup.

## Optional Azure operations

`uv run foundry` manages the Azure account used by this checkout. It does not
change VS Code, the Azure CLI's default subscription, or the proxy's local client
key. To select an existing account, sign in with Azure CLI and replace the
uppercase placeholders below. Selecting an account **reads** its keys; it does
not deploy, rename an Azure resource, or regenerate credentials.

```sh
uv run foundry target --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE
uv run foundry target
```

The second command shows the saved subscription, group, and account without
contacting Azure or revealing a key. To switch accounts in the same group, use
`uv run foundry target --name NEW_RESOURCE` and restart the proxy. For a different
subscription or group, pass the full target. With the same model aliases, no
provider reconfiguration is needed.

| Operation on the selected account | Command |
| --- | --- |
| Refresh the local upstream key **without rotating** | `uv run foundry credentials` |
| Switch the local credential to an existing slot | `uv run foundry credentials --slot key2` |
| **Regenerate** one Azure key and refresh the local copy | `uv run foundry rotate-key --slot key1 --yes` |
| Update the firewall to this machine's current public IPv4 | `uv run foundry firewall` |
| Adopt an existing firewall rule on first use | `uv run foundry firewall --old-ip PREVIOUS_PUBLIC_IPV4` |
| Read deployment models, versions, and rate limits into the local proxy snapshot | `uv run foundry sync-deployments` |
| Report unallocated quota (not remaining TPM this minute) | `uv run foundry quotas --region francecentral --deployment-type GlobalStandard --json` |
| **Deploy an account without models** | `uv run foundry deploy --location francecentral` |
| **Deploy an account and four models at their largest preflighted capacity** | `uv run foundry deploy --location francecentral --max-quota` |
| Export key-free LiteLLM YAML from the current Azure deployments | `uv run foundry render-config` |

**Key rotation affects every client using the specified Azure slot.** For a
planned rotation of `key1`, first use `credentials --slot key2`, restart the
proxy, and move other clients off `key1`. Then run `rotate-key --slot key1 --yes`.
It leaves `key2` valid and saves the new `key1` privately. Restart the proxy when
ready to use it. On an interrupted or ambiguous rotation, run
`uv run foundry credentials --slot key1` to refresh from Azure; do **not**
regenerate again just to recover. Without
`--slot`, `credentials` keeps a matching local key, otherwise it uses `key1`.

**Firewall:** `firewall` adds and verifies the new host rule before removing
only the previous managed host. Other IP ranges, VNet rules, and network access
settings are preserved. The command stops if public network access is disabled;
an IP rule cannot grant public access in that state. If the new IP already has
an exact host rule, the command uses it without taking ownership, so a later
update leaves it alone. To explicitly adopt that rule when no IP is managed,
pass the same IP to `--old-ip` and `--public-ip`. If there is no ownership record
and other rules already exist, use `--old-ip` to identify the previous rule.
Older records require the same
confirmation before removing a rule. Use `--public-ip NEW_PUBLIC_IPV4` to skip
IP discovery. If an update is interrupted, repeat it with the same new IP.
Allow-list ownership is stored per account under `.local/foundry-firewall`;
avoid simultaneous firewall edits from other tools or checkouts.

**Deployment is different from a firewall update.** [`main.bicep`](foundry_local_proxy/data/main.bicep)
replaces the account's allow-list with the supplied egress IP and enables public
network access and key authentication. Redeploying an existing account requires
both `--name ACCOUNT` and `--allow-existing-account`. `deploy` journals the ARM
request before submitting it. If deployment fails or is interrupted,
`firewall` checks ARM and the live ACL before replacing a rule. A successful
account write is tracked even if a model failed. If ARM is still running, retry
after it finishes. If there is no ARM record, retry the deployment with the same
IP. If a completed deployment leaves ownership unclear, redeploy with that IP or
explicitly confirm the existing rule with `--old-ip`. With no selected target,
pass `--subscription` and optionally `--resource-group` and `--name`; omitting
`--name` generates a new account name. If an account is selected, `deploy`
requires `--name` rather than implicitly reusing that account. `deploy` does
not switch the local proxy. Without
a target, `quotas` accepts `--subscription`; omit `--region` for discovery, or
repeat `--region` or `--model` to filter. Azure commands other than
`render-config` also run with plain Python 3.13+ (`python -m foundry_local_proxy.foundry`).

### Troubleshooting a failed deployment

When `deploy` (or its `--max-quota` preflight) fails for a cause Azure reports with
a stable service code, the command names that code and what to do, instead of
repeating Azure CLI's output. It reads the code from the structured error, including
a cause nested inside a wrapper such as `DeploymentFailed`; wording in a message
never selects a reason. The failure is shown as `Deployment failed: Azure reported
CODE (reason).` Any other failure prints the same message as before.

| Reason | Codes | What to do |
| --- | --- | --- |
| Quota exhausted | `InsufficientQuota`, `QuotaExceeded` | Free quota by lowering other deployments, or request an increase in the Azure AI Foundry portal under **Management center > Quota** for the subscription and region. `uv run foundry quotas --deployment-type GlobalStandard` shows what is unallocated. |
| Model or capacity not available here | `SkuNotAvailable`, `DeploymentModelNotSupported`; preflight: version not listed, or no regional capacity | Deploy in another region with `--location`, or choose another model or version in [`foundry-models.json`](foundry_local_proxy/data/foundry-models.json). |
| Capacity not allowed | `InvalidResourceProperties` when its message names a capacity; preflight: no valid size fits | Use a capacity within the model's minimum, maximum and step. `--max-quota` picks the largest valid one; with `--capacity N`, N must satisfy those limits. |
| Azure data missing or inconsistent | preflight only | Check that Azure CLI is signed in with access to the subscription and that the region name is right, then rerun. |

No Foundry quota link is printed. The portal's quota address cannot be built from the
saved subscription, group and account in a way that can be verified offline, so the
steps above name the portal location instead. The output never includes keys,
Azure's raw messages or request details, and nothing about the failure is saved.
After a failed deployment, rerun the same command once the cause is fixed. The
journal and `firewall` recovery described above are unchanged.

### Sync deployments from Azure

```sh
uv run foundry sync-deployments
uv run proxy
```

The sync reads the selected account via Azure CLI. If you still use a legacy
credentials file, pass `--subscription`, `--resource-group`, and `--name` to
`sync-deployments`; there is no need to switch credentials first. The command
reports what Azure returned and which routes changed since the previous sync.
It changes neither Azure resources nor local credentials. The key-free snapshot
is saved under `.local/foundry-deployments` and applied when the proxy restarts.

- Only a snapshot for the effective upstream endpoint is used. An explicit
  HTTPS port `443` matches the default; different hosts or nondefault ports
  do not. Startup never requires Azure CLI or a management-plane request, but
  it needs a matching snapshot. Rerun the sync once when upgrading from a
  snapshot that did not record paused deployments. The proxy warns but keeps
  using snapshots over 24 hours old; rerun the sync after deployment or quota
  changes. A failed sync leaves the last snapshot intact.
- Synced routes use Azure's base model and reported per-deployment limits. Only
  deployment-wide 60-second `token` and `request` rules are used; if a limit is
  missing or unrecognized, it is reported and no limit is inferred from SKU
  capacity, subscription quota, or the other metric. These values are not live
  remaining capacity and do not prevent all 429s.
- To deliberately cap traffic below Azure's allocation, set
  `foundry_sync.local_caps` in [`litellm.policy.yaml`](foundry_local_proxy/data/litellm.policy.yaml),
  keyed by Azure deployment name with `tpm` and/or `rpm`. A local cap never
  raises an Azure-reported limit and works even if Azure omits that limit. The
  proxy warns at startup about a name here, or under
  `foundry_admission.deployments`, that matches no synced deployment.
- Each unpaused Azure OpenAI deployment that has succeeded and advertises
  Responses API support becomes a route under its Azure deployment name, even
  when multiple deployments use the same base model. Paused, deleted, unhealthy,
  and unsupported deployments are omitted. If no routes are available, startup
  fails. After syncing, restart the proxy and rerun `proxy configure` to add
  newly discovered routes to Copilot CLI or `proxy configure --client codex`
  to refresh the Foundry profile.

## Where files are kept

| What | Flag | Environment variable | Default |
| --- | --- | --- | --- |
| **State:** keys, the selected account, snapshots, firewall journals, telemetry | `--state-dir DIR` on every command | `FOUNDRY_PROXY_STATE_DIR` | see below |
| **Runtime:** the generated LiteLLM configuration and deployment parameters, deleted on exit | `--runtime-dir DIR` on `proxy start` and `foundry deploy` | `FOUNDRY_PROXY_RUNTIME_DIR` | the system's temporary directory |
| **Copilot's provider list** | `proxy configure --providers-file FILE` | `COPILOT_PROVIDERS_CONFIG`, `COPILOT_HOME` | `~/.copilot` |
| **Codex profile and catalog** | | `CODEX_HOME` | `~/.codex` |
| **`proxy launch` session** | `--home DIR` | | `.copilot-local` in the state directory |

A flag wins over its variable. The two `FOUNDRY_PROXY_` variables must hold absolute
paths. Use the same state directory for every command, including `proxy configure`,
which tells the client where the proxy key is; the variable is the easy way to do
that. Keep the state directory on storage that survives a restart. The runtime
directory can be a `tmpfs`.

By default, a checkout keeps its state in its own directories: keys are in
`.secrets`, and snapshots, firewall journals and telemetry are in `.local`. A copy
installed from the wheel never writes next to its code, which an upgrade replaces.
It keeps the same two directories under:

- Linux and macOS: `$XDG_STATE_HOME/foundry-local-proxy`, by default
  `~/.local/state/foundry-local-proxy`.
- Windows: `%LOCALAPPDATA%\foundry-local-proxy`.

Nothing is moved from one place to the other.

## Source control and local checks

Commit the Bicep template, Python package, LiteLLM configuration, and `uv.lock`.
Credentials, virtual environments, session histories, quota exports, and
generated ARM templates stay local.

```text
uv run pytest --cov
uv run ruff check
uv run ruff format --diff
uv run mypy --platform linux
uv run mypy --platform win32
```

`pytest --cov` runs the whole suite under branch
[coverage](https://coverage.readthedocs.io/), child processes included, and fails
when coverage drops below the `fail_under` floor in `pyproject.toml`. Python
reports a broken call only when that line runs, so a path that no test reaches is
one a dependency upgrade can break unnoticed. Raise the floor as tests are added.
`uv run pytest tests/test_proxy.py` runs one module, without coverage.
After a full run, `uv run coverage html` writes a line-by-line report to
`htmlcov/index.html`. In CI the test job shows the coverage table on its
summary page and keeps the same report as the `coverage-html` artifact.

The two [ruff](https://docs.astral.sh/ruff/) commands check the lint rules and the
formatting without changing files. `uv run ruff check --fix` applies the safe fixes,
and `uv run ruff format` reformats. [mypy](https://mypy.readthedocs.io/) runs once
for Linux and once for Windows. All the tools are configured in
[`pyproject.toml`](pyproject.toml). Ruff and mypy target Python 3.13 rather than
the project's Python 3.15 (3.15.2 or newer in that series), so that the Azure
commands keep running on plain 3.13. CI also runs their tests on a bare Python 3.13,
with no packages installed.
