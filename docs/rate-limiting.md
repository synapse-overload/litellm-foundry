# Rate limiting, diagnostics and telemetry

What the proxy does when a deployment runs out of capacity, how to see it, and
which settings change it. For setup and daily use, the [README](../README.md) is
enough. New to LiteLLM? Read [just enough LiteLLM](litellm-primer.md) first. The
design and its reasons are in [admission-control.md](admission-control.md).

## How rate limiting works

An [admission controller](../foundry_local_proxy/foundry_admission.py) decides when
each Responses or Chat Completions request may go to Azure. Each deployment has its
own budget, queue and counters, so one full queue never holds up another.

- **Budget.** Starts from the TPM and RPM limits in the deployment snapshot, lowered
  by any local cap. Usage is counted in sliding windows of 61 seconds (a minute plus
  a second), so capacity returns about 61 seconds after it was used, not at a UTC
  minute boundary. Input counts from the request and output from the response; that
  timing is a model, because Azure documents which tokens count, not when. Requests
  are also paced over 1 and 10 seconds (RPM/60 and RPM/6, at least one), the window
  lengths over which Azure evaluates RPM.
- **Estimate.** Input is estimated from the whole body: instructions, history, tool
  definitions and schemas, tool calls and outputs, images at a fixed cost and inline
  files at a rough rate. Text is counted offline with LiteLLM's bundled `o200k_base`
  tokenizer. The deployed models' own tokenizer is not published, so the count is
  calibrated per deployment from the usage Azure reports for plain text requests.
  A request with `previous_response_id` is also charged that response's remembered
  context, less its instructions. Large requests are counted in worker threads, as
  part of their waiting time.
- **Output.** By default a high percentile of recently observed outputs is reserved
  (4,096 tokens until there are enough), not `max_output_tokens`, because Azure
  counts the tokens actually generated.
- **Reservation.** The estimate is reserved atomically, so concurrent requests cannot
  claim the same capacity, and replaced by Azure's reported usage when the response
  completes. The whole reservation is kept for a response without usage, a client
  that disconnects mid-stream, a timeout or a server error, because Azure may have
  used it. It still stops counting after 61 seconds, although `proxy status` lists it
  as active until the request ends, or for 30 minutes if nothing reports its end.
- **Azure's headers.** The `x-ratelimit-*` headers of a response adjust the budget
  before any capacity it frees goes to a waiting request; an older response never
  overrides a newer one.
  - Usage beyond what this proxy sent, such as other clients' traffic, is checked
    against Azure's own limit, so it does not reduce a local cap. It is assumed to
    continue until Azure's reset time, or for a minute, unless a newer response says
    otherwise.
  - A reported limit below the configured one is a temporary reduction, for two
    minutes unless Azure confirms or restores it.
  - Without a configured limit, the highest one Azure has reported is used.
- **Queue.** A request that does not fit waits in its deployment's queue (64 requests
  by default) for up to three minutes, waits for retries included. This does not limit
  how long LiteLLM or Azure may then take.
  - Conversations, identified by `prompt_cache_key`, share capacity by fair queueing
    and keep their own arrival order. Requests without a key count as one conversation.
  - Priority grows with waiting time, so later requests cannot keep overtaking a
    large one. How long it waits still depends on what was queued before it.
  - Smaller requests do not pass a waiting one if they would probably delay it, even
    when running requests are about to free capacity.
  - A client that disconnects leaves the queue at once, and a request whose time is
    up is never sent.

### Refusals

The README lists [the errors and what to do about them](../README.md#rate-limits).
The code is in the JSON body's `error.code`, where OpenAI-compatible clients look for
it; how Copilot reacts to each has not been verified. The proxy's own 429s carry
`Retry-After` and `retry-after-ms`, and the retry time on a final Azure 429 also
covers the proxy's queue.

`deployment_cooling_down`, `request_exceeds_tpm_budget` and `context_length_exceeded`
are returned at once. The last two are deliberately cautious:

- They count only text the model certainly reads in this request: instructions,
  messages, and tool calls with their results, less a 10% tolerance for tokenizer
  differences. Images, files, tool schemas, reasoning, search results, citations and
  the context behind `previous_response_id` are reserved for but never cause a
  refusal. Nor does text when no tokenizer is available.
- A wrong refusal is therefore unlikely, not impossible: Azure publishes neither its
  tokenizer nor how it assembles a request.
- They report the estimated input and the part relied on, output reservation,
  admission cost, effective TPM, context limit and reason, never request text.
- The context limit comes from LiteLLM's model map or `context_tokens` in the policy
  file. With `truncation: "auto"` a request is not refused for its size, because Azure
  shortens it. The proxy itself never shortens a conversation.

### Retries

The controller is the only owner of retries
([why, in two diagrams](litellm-primer.md#5-retries-and-fallbacks)). LiteLLM's own retries, stream replay and
fallbacks are off, a request's `num_retries`, fallbacks and router-settings overrides
are dropped, and the proxy refuses to start if the policy configures any.

| Failure | Sent again? |
| --- | --- |
| Azure 429 (TPM, RPM, temporarily reduced limit, backend capacity or other) | Yes |
| 503 that Azure itself returned before any stream started | Yes, at most twice per request. It is a capacity signal (`upstream_503`), never counted as token exhaustion |
| Timeout, dropped connection, 500, 502, 504, any error after a stream began | Never, because the request may have run. The client sees the failure |

- **Bounds.** A request is sent again at most `max_retries` times (five by default, so
  six sends in all), counting refusals that never reached Azure, and never beyond the
  wait limit. When retries run out, the client gets Azure's last error at once, with
  `Retry-After` and `retry-after-ms` as its only retry hints.
- **Delay.** The longest valid hint among `Retry-After`, `retry-after-ms` and
  `x-ms-retry-after-ms` (both in milliseconds) wins, plus up to a second of jitter.
  An unreadable hint is ignored. Without one, the delay is a jittered exponential
  backoff, from one or two seconds up to a minute; failures from one burst count as one
  step. The deployment's requests share the cooldown, and a retried request keeps the
  priority it earned by waiting.
- **Exceptions.** A same-origin redirect and connection recovery in LiteLLM's HTTP
  layer cannot be switched off, and resend
  [without a new admission](litellm-contract.md#what-the-trace-disproved). A redirect
  to another origin is followed [without any credential
  header](../README.md#credentials-and-configuration); the proxy refuses to start if
  the installed httpx no longer allows that guard.

An exported config run with the stock `litellm` command has none of this behavior.

### Settings

The optional `foundry_admission` section in
[`litellm.policy.yaml`](../foundry_local_proxy/data/litellm.policy.yaml) sets the wait
limit, `max_retries` (0 to 100), queue size, output reservation policy (`observed`,
`maximum` or `none`), safety margin, short RPM windows and per-deployment context
limits. It is validated at startup. `max_wait_seconds: 0` sends what fits at once and
refuses the rest; large requests are then estimated from their size instead of counted.

The accounting lives in one process, and the proxy refuses to start with more than one
worker. Two proxies that share a deployment see each other only through Azure's
headers, as external traffic.

## Diagnostics

`uv run proxy status` prints each deployment's configured and effective limits, local
and Azure-reported remaining capacity, queue depth and wait times, active reservations,
estimator accuracy, and counters such as 429 kinds, cancellations and continuations. It
takes the same `--port` and `--existing-proxy-key` options as `check`. Local usage
covers `window_seconds` (61).

| Counter | Meaning |
| --- | --- |
| `retries` | the controller's resends, not every send to Azure: the sum of the next two |
| `retries_azure` | followed an Azure 429 or 503; `retries_503` is the part after a 503 |
| `retries_unsent` | followed a refusal that never left the proxy and cost Azure nothing |
| `retries_exhausted` | requests that used up `max_retries` or their two 503 retries |
| `client_retry_controls_removed` | requests whose own retry or fallback keys were dropped |
| `client_retry_controls_removed_unadmitted` | those of them the router did not serve with one deployment |
| `rejected_unsupported_model_list` (top level) | requests whose `model` contained a comma, which LiteLLM would send to every listed deployment at once. Refused with 400 `unsupported_model_list` before anything is sent; send one request per model |

A refusal by LiteLLM's own [limit on parallel Chat calls](litellm-primer.md#6-rate-limits) can
also appear as an upstream 429.

`proxy start` logs refusals and 429s as JSON on stderr. Set
`FOUNDRY_ADMISSION_LOG_LEVEL` before starting it to log more: `INFO` adds requests that
had to queue and their admission, `DEBUG` also those admitted at once and every
settlement. Logs and diagnostics contain counts and codes only, never prompts or keys.

### A proxy started by `proxy launch`

`launch` discards its proxy's output, so there is no log at any level. To read one, use
`proxy start` with your
[regular Copilot home](../README.md#use-an-existing-deployment-with-your-regular-copilot-home).
`proxy status` works from another terminal while Copilot is running. It needs the port
that `launch` prints as `LiteLLM ready at 127.0.0.1:PORT`, and the session's temporary
key, in the `foundry-session-ID` directory of its home (`.copilot-local`, or the
`--home` directory):

```text
uv run proxy status --port PORT --existing-proxy-key .copilot-local/foundry-session-ID/proxy.key
```

## Local performance telemetry

Telemetry is off by default. To record a run, set the variable in the shell that starts
the proxy, with `proxy start` or `proxy launch`. On Linux or macOS:

```sh
export FOUNDRY_TELEMETRY=1
uv run proxy start
```

In PowerShell:

```powershell
$env:FOUNDRY_TELEMETRY = '1'
uv run proxy start
```

To stop recording, remove it before starting the next proxy: `unset FOUNDRY_TELEMETRY`,
or `Remove-Item Env:FOUNDRY_TELEMETRY` in PowerShell.

Read the data from another terminal, without credentials or Azure calls:

```text
uv run proxy watch --by-deployment --last 15m
uv run proxy stats --last 24h --by-deployment --compare-runs
uv run proxy report --last 7d --by-deployment --compare-runs
uv run proxy replay --margin 0.10 --output-scale 0.5
```

`watch` refreshes every five seconds until interrupted. `report` writes a standalone
filterable page to `.local/telemetry/report.html` (override with `--output`). All four
accept `--directory` for a separate recording. A run is one proxy process, not
necessarily one development session, and covers only admitted routes through it, not
direct Azure calls.

- **Contents:** deployment names, random correlation identifiers, numeric observations
  and categorical outcomes; never prompts, response text, client identifiers, keys or
  raw headers. Keep the files private all the same.
- **Files:** each run has a private directory of versioned JSONL (JavaScript Object
  Notation Lines) segments, rotated at 8 MiB (mebibytes). While telemetry is on,
  segments older than 14 days (`FOUNDRY_TELEMETRY_DAYS` accepts 1–365) are deleted at
  startup and daily. Exported reports are not.
- **Losses:** a full queue or disk error drops events rather than blocking requests;
  `proxy status` counts them in `telemetry.dropped`. A forced shutdown may lose pending
  events.

Start with **queued utilization**, the blocking reason and reservation pressure. Low
usage with an empty queue is not a missed opportunity. Read the
[measurement and replay limits](admission-control.md#interpreting-telemetry) before
changing policy.

## Response outcomes

The proxy also names what each response was. This is observation only: it never changes
what a client receives, a retry or a charge. The counters are always in `proxy status`;
with telemetry on, each completed request also gets `result`, `failure` and
`partial_output` fields, and `proxy stats` and `proxy report` add a `Results` line.
Records from earlier versions have no result and are left out of it.

- **`result`** (counter `outcome_<result>`): `completed`, `empty`, `truncated` (a token
  limit), `filtered` (a content filter), `refused`, `tool_call`, `incomplete_other`,
  `failed`, `disconnected` (the client left, which is not a failure), `cancelled` and
  `unknown`. `empty` means a definitive ending with nothing usable; text, a refusal, a
  tool call and other valid output all count as usable. Anything that cannot be read is
  `unknown`, never `empty`.
- **`failure`** (counter `failure_<class>`, only with `failed`): `blocked_prompt`,
  `unsupported_tools`, `validation`, `auth`, `not_found`, `conflict`, `too_large`,
  `throttled`, `timeout`, `connection`, `server` (the provider's own 5xx), `adapter` (a
  5xx LiteLLM raised itself, with no provider answer) or `other`. It comes from the
  provider's codes and the HTTP status, never the message. A mid-stream failure is
  classified by the error LiteLLM wrapped.
- **`failed_after_output`** counts failures after text, a refusal or a tool call was
  relayed, so the client may have partial output. A content filter that ends a response
  after output is `filtered`, not `blocked_prompt`, and counts here too. Responses and
  converted Chat are covered completely. For a native Chat stream the signal is relayed
  text or a tool call, audio, image or reasoning delta, so one that fails after only a
  refusal delta is not counted.

Each request has one result: after a retry it is the last attempt's, and late or
repeated reports from LiteLLM add nothing. Prompts, responses, error messages and the
provider's correlation identifiers are never recorded.

Known limits:

- A stream that no [callback](litellm-primer.md#7-callbacks-and-usage) ever ends, such as when a client leaves before the first
  chunk, is `unknown` when its lease expires.
- A converted, non-streamed Chat reply to a refusal lacks the refusal text and is
  reported `empty`; the same refusal streamed is `refused`.
- With message logging off (the shipped policy), LiteLLM replaces the final object's
  text by a constant. The proxy then decides from the ending and from what was relayed,
  so a native Chat stream with nothing relayed is `unknown` rather than `empty`.
- A server-run tool (`web_search_call` and the like) is output, not a `tool_call`.

[admission-control.md](admission-control.md#response-outcomes) records how each label is
derived, and the evidence.
