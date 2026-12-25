# Just enough LiteLLM

LiteLLM is the server underneath this proxy. This page covers only the parts of it that
matter here, for the pinned version 1.113.3.

- **Using the proxy?** Read parts 1 to 4.
- **Changing it?** Read everything, then the [integration contract](litellm-contract.md).

Each part has the same shape: **why** the concept exists, the **knobs** that configure it,
and what happens to it **here**. In the diagrams, a thick teal border marks this project's
code; everything else is LiteLLM or an external service.

## The whole picture

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28}}}%%
flowchart TB
    client["Copilot or Codex"]
    server["Proxy server"]
    admission["Admission controller"]
    router["Router"]
    adapter["Azure adapter"]
    azure["Azure deployment"]

    client --> server --> admission --> router --> adapter --> azure

    classDef ours stroke:#2a9d8f,stroke-width:3px
    class admission ours
```

| Layer | Job | Part |
| --- | --- | --- |
| Proxy server | accepts the request, checks the key | 1, 2 |
| Admission controller | waits for capacity, sends, resends | 5, 6, 7 |
| Router | finds the deployment behind a name | 4 |
| Azure adapter | translates the request and sends it | 3 |

The idea to remember: **LiteLLM connects, this project decides when to send.** The
controller sits between two LiteLLM layers and sees every Responses and Chat request before
the router does.

## 1. Proxy server

**Why:** clients speak one OpenAI-style API to one address, and never see the provider's key.

| Knob | Meaning |
| --- | --- |
| `--host`, `--port`, `--num_workers` | where it listens, and with how many processes |
| `general_settings.master_key` | the key that clients must send |
| `general_settings.cancel_on_disconnect` | stop the upstream call when the client leaves |

**Here:**

- `foundry-local-proxy start` runs it on `127.0.0.1` with a local key. Your Azure key stays on its far side.
- Always one worker: the rate-limit accounting lives in that process's memory.
- `cancel_on_disconnect` is on, so a closed session leaves the queue.
- Added: `/foundry/admission`, which `foundry-local-proxy status` reads. Blocked: WebSockets, which would
  bypass the controller.

## 2. Configuration file

**Why:** one YAML file describes the models and the behavior, so neither lives in code.

| Section | Holds |
| --- | --- |
| `model_list` | the routes: which names exist and where they lead |
| `router_settings` | selection, retries, fallbacks, cooldowns |
| `litellm_settings` | library-wide behavior: callbacks, logging, parameters |
| `general_settings` | the server: keys, disconnects |

**Here:** you never write the whole file. It is generated at each start and deleted on exit.

```mermaid
flowchart TB
    policy["litellm.policy.yaml<br/>behavior, local caps"]
    snapshot["Azure snapshot<br/>deployments, limits"]
    generate["foundry-local-proxy start<br/>combines both"]
    config["litellm.yaml<br/>temporary, no keys"]
    server["Proxy server"]

    policy --> generate
    snapshot --> generate
    generate --> config --> server

    classDef ours stroke:#2a9d8f,stroke-width:3px
    class policy,snapshot,generate ours
```

- Change behavior in the [policy](../foundry_local_proxy/data/litellm.policy.yaml); change
  models with `foundry-local-proxy sync-deployments`. Restart the proxy after either.
- `foundry_sync` and `foundry_admission` are this project's sections, not LiteLLM's. The
  LiteLLM documentation does not mention them.

## 3. Routes and adapters

**Why:** a route gives a deployment a friendly name. An adapter turns the common API into
what that provider expects.

A generated route looks like this:

```yaml
- model_name: terra                  # the name clients ask for
  litellm_params:
    model: azure/terra               # adapter / Azure deployment name
    api_base: os.environ/FOUNDRY_BASE_URL
    api_key: os.environ/AZURE_API_KEY
    num_retries: 0
    tpm: 250000                      # Azure's limit, or your lower cap
    rpm: 250
  model_info:
    mode: responses                  # use Azure's Responses API
    base_model: azure/MODEL          # the real model, for its known limits
```

| Knob | Meaning |
| --- | --- |
| `model` prefix | picks the adapter: `azure/`, `openai/` and so on |
| `os.environ/NAME` | read the value from the environment, not the file |
| `model_info.mode` | which upstream API to use |
| `litellm_settings.drop_params` | silently remove parameters the model does not support |

```mermaid
flowchart TB
    responses["/v1/responses<br/>Copilot and Codex"]
    chat["/v1/chat/completions<br/>other clients"]
    same["Sent as Responses"]
    convert["Converted<br/>to Responses"]
    azure["Azure Responses API"]

    responses --> same --> azure
    chat --> convert --> azure
```

**Here:**

- There is one route per healthy deployment, named after it. In Copilot, `litellm/terra`
  means provider `litellm`, route `terra`. Codex uses just `terra`.
- `drop_params` is off: Azure rejects an unsupported parameter, so you see the problem.
- Conversion can lose detail. For example, a non-streamed refusal reaches a Chat client
  without its text.

## 4. Router: choosing a deployment

**Why:** in a large setup, several deployments share one name. The router spreads the load
and avoids the broken ones.

| Knob (`router_settings`) | Meaning | Default |
| --- | --- | --- |
| `routing_strategy` | how to pick among deployments | `simple-shuffle` |
| `allowed_fails`, `cooldown_time` | when to stop using a failing one, and for how long | 3, 5 seconds |
| `enable_pre_call_checks` | skip deployments that cannot take the request, such as a too small context | off |

**Here:** each name has exactly one deployment, so there is nothing to choose. Two effects remain:

- **Cooldown:** a 401 can block the only deployment for a few seconds. The next request then
  gets a *local* 429 that never reached Azure. If you see 429s after a key change, check the
  key first.
- **Pre-call checks** are on.

## 5. Retries and fallbacks

**Why:** providers fail briefly. LiteLLM hides that by sending again, or by trying another
model.

```mermaid
flowchart TB
    send["Router sends"]
    result{"Result?"}
    again["Retry"]
    reply["Reply"]
    fallback["Fallback model"]

    send --> result
    result -->|success| reply
    result -->|no retries left| fallback
    result -->|failed| again
    again --> send
```

*Stock LiteLLM.*

| Knob | Meaning |
| --- | --- |
| `num_retries` | the budget. A request's value beats the route's, which beats the router's (default 2) |
| `retry_policy` | a budget per error class. It beats `num_retries`, unless the request asks for 0 |
| `fallbacks` and its variants | other models to try next |

**Here: all switched off.** Each hidden resend would spend Azure capacity that the controller
never counted, and resending after a timeout could run a request twice. The controller
resends instead, and only when Azure clearly refused the request for lack of capacity:

```mermaid
flowchart TB
    wait["Wait for capacity"]
    send["Router sends once"]
    result{"Result?"}
    cool["Cool down"]
    reply["Reply"]
    error["Error to client"]

    wait --> send --> result
    result -->|success| reply
    result -->|other error| error
    result -->|429, early 503| cool
    cool --> wait

    classDef ours stroke:#2a9d8f,stroke-width:3px
    class wait,cool ours
```

*This project. "Early" means before any stream started. Limits on time and resends are left out.*

- Your knob is `foundry_admission.max_retries`, not `num_retries`.
- The policy sets LiteLLM's budgets to 0. The wrapper also strips retry and fallback keys from
  each request, because a client could otherwise turn them back on.
- Startup fails if the policy configures a LiteLLM retry or fallback.

## 6. Rate limits

**Why:** stopping at your own limit is cheaper than being refused by the provider.

| Knob | Meaning |
| --- | --- |
| `tpm`, `rpm` on a route | tokens and requests allowed per minute |
| `enforce_model_rate_limits` | LiteLLM's optional limiter, which counts per clock minute |

**Here:**

- LiteLLM's limiter is not used. It checks only what has already finished, so parallel
  requests all pass, and it frees everyone at the same minute boundary.
- The controller reads the same `tpm` and `rpm`, but *reserves* capacity before sending. See
  [rate limiting](rate-limiting.md).
- One leftover: LiteLLM limits parallel Chat calls per deployment, and derives that number from
  `rpm`. Its refusal looks like an Azure 429.

## 7. Callbacks and usage

**Why:** a stream's token count is known only at its end, long after the call returned.
Callbacks let other code react at that point.

| Knob (`litellm_settings`) | Meaning |
| --- | --- |
| `callbacks` | objects whose hooks LiteLLM calls |
| `turn_off_message_logging` | hide prompts and responses from callbacks |

**Here:** the controller is itself registered as a callback. That is how a reservation (a
guess) becomes a charge (the real usage):

```mermaid
flowchart TB
    start{"Streamed?"}
    direct["Settle at once"]
    ended{"Ended well?"}
    success["Success callback<br/>charge the real usage"]
    failure["Failure callback<br/>keep the reservation"]

    start -->|no| direct
    start -->|yes| ended
    ended -->|yes| success
    ended -->|no| failure

    classDef ours stroke:#2a9d8f,stroke-width:3px
    class direct,success,failure ours
```

- **Estimates look real.** If a stream reports no usage, LiteLLM fills in its own count. The
  proxy marks these, and keeps the reservation when Azure's count is missing.
- **Callbacks can be late, repeated or absent.** Each attempt carries a private token, so a
  callback settles its own attempt or nothing.
- **Message logging is off**, so callbacks see a response's structure but not its text.

## Where this project hooks in

For developers. Everything is installed by
[`foundry_proxy_server.py`](../foundry_local_proxy/foundry_proxy_server.py) before the server starts.

| LiteLLM part | Method | Why |
| --- | --- | --- |
| `route_request` | wrapped | admission must surround every send |
| Callbacks | supported extension point | settle usage, name the outcome |
| Usage estimator | wrapped, private | tell estimates from Azure's counts |
| HTTP redirects (httpx) | wrapped, private | keep keys from following a redirect elsewhere |
| WebSockets | refused | admission covers HTTP only |

Private parts can change in any release. That is why the version is pinned, and why an upgrade
goes through the [upgrade gate](litellm-contract.md#upgrade-gate).

## Check yourself

<details>
<summary>You set <code>num_retries: 3</code> in the policy to survive 429s. What happens?</summary>

The proxy refuses to start. Set `foundry_admission.max_retries` instead (part 5).
</details>

<details>
<summary>You created a deployment in Azure, but it is not in <code>/model</code>. Why?</summary>

Routes come from the snapshot. Run `foundry-local-proxy sync-deployments`, restart the proxy, then run
`foundry-local-proxy configure` (part 2).
</details>

<details>
<summary>Azure times out. Why does the proxy not try again?</summary>

The request may have run, so sending it again could run it twice. A 429 or an early 503 is
safe to resend, because Azure refused it (part 5).
</details>

<details>
<summary>Why not run four workers for more speed?</summary>

Each would spend the whole budget on its own, so Azure would see up to four times the limit
(part 1).
</details>

## Further reading

LiteLLM's own documentation: [configuration](https://docs.litellm.ai/docs/proxy/configs),
[routing](https://docs.litellm.ai/docs/routing),
[retries and fallbacks](https://docs.litellm.ai/docs/proxy/reliability),
[callbacks](https://docs.litellm.ai/docs/observability/custom_callback). It describes the latest
version, not the pinned one.
