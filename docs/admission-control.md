# Admission control for Azure Foundry deployments

This note records the audit of the proxy's original rate-limit handling and the
design that replaced it. The README describes the behaviour from a user's point
of view; this file explains why it is built the way it is.

## Audit of the original implementation

The proxy combined two independent mechanisms.

1. **LiteLLM's `enforce_model_rate_limits` pre-call check** compared a counter
   keyed by the UTC minute (`%H-%M`) with the deployment's TPM (tokens per
   minute) and RPM (requests per minute). Tokens were added to the counter only
   after a request succeeded, and the check only asked whether the counter had
   already reached the limit. Concurrent requests therefore all passed while the
   counter was below the limit, and their combined cost was discovered
   afterwards. The size of the incoming request was never considered, so a
   400,000-token agent turn passed the check as easily as a 50-token one.
2. **`FoundryBackoff.run`** wrapped LiteLLM's `route_request` and retried any
   429. A 429 from the local check produced a wait until the next UTC minute
   boundary, which released every waiting request at the same instant. A 429
   from Azure produced a shared per-deployment cooldown from `retry-after-ms` or
   `Retry-After`, or 31 seconds without a hint.

The bottlenecks that followed from this were:

- **No reservation.** Capacity was checked, not claimed, so N concurrent
  requests could all observe the same free budget.
- **Minute-boundary bursts.** Both the local counter and the retry delay assumed
  that capacity returns at the UTC minute boundary, which Azure does not promise.
- **Blind to Azure's view.** Successful responses carry `x-ratelimit-*` headers,
  but nothing read them, so traffic from other clients and Azure's temporary
  limit reductions were only discovered through 429s.
- **No size awareness.** A request that could never fit was retried until the
  three-minute window expired.

Several properties of the original design were sound and are kept: the wrapper
waits inside the request before any stream byte is sent, LiteLLM's
`cancel_on_disconnect` cancels that wait when the client goes away, the router
does not retry 429s (`RateLimitErrorRetries: 0`), and a single-deployment model
group is cooled down by LiteLLM's router only when every request in a minute
failed and there were at least `SINGLE_DEPLOYMENT_TRAFFIC_FAILURE_THRESHOLD`
(1,000) of them [Verified, `router_utils/cooldown_handlers.py` of the pinned
LiteLLM], which this workload does not reach. If it ever happens, the router's
`RouterRateLimitError` is treated as a refusal that never reached Azure and its
cooldown is honored.

## Facts the design rests on

- [Verified, Microsoft Learn quota page, "Manage Azure OpenAI in Microsoft
  Foundry Models quota", updated 2026-08-13] "Token rate-limit calculations use
  actual input and generated tokens rather than the maximum output-token value
  configured in the request".
  A higher `max_output_tokens` "doesn't reserve that number of tokens against the
  TPM limit". Reserving `max_output_tokens` per request is therefore not required
  to match Azure, and with Copilot's 128,000-token output ceiling it would admit
  roughly one request per minute on a 250,000 TPM deployment.
- [Verified, same page] RPM is evaluated "over a small period of time, typically
  1 or 10 seconds"; a 600 RPM deployment is limited when "more than 10 requests
  are received during each 1-second period".
- [Verified, same page] "Unsuccessful requests still count toward your
  per-minute rate limit."
- [Verified, same page] Azure documents `x-ratelimit-limit-*`,
  `x-ratelimit-remaining-*`, `x-ratelimit-reset-*` and `retry-after-ms`, and
  suggests detecting a temporary reduction of the effective limit by comparing
  `x-ratelimit-limit-tokens` with the configured TPM; such an adjustment
  "typically resolves within a few hours". It names "System is experiencing
  high demand" and "The service is temporarily unable to process your request"
  as backend-capacity 429s, and "Rate limit is exceeded" as the generic quota
  429, which says nothing about tokens versus requests.
- [Unverified] Earlier versions of Azure's documentation described an
  estimate-based accounting that counted the requested maximum output when a
  request arrived. I could not retrieve that text from a primary source. The
  `output_reservation: maximum` policy exists for a deployment that behaves
  that way.
- [Unverified] The unit of `x-ratelimit-reset-*` is not stated; the documented
  examples are bare numbers. The proxy reads bare numbers as seconds, accepts
  OpenAI-style durations such as `6m0s` or `20ms`, and caps the value at 60
  seconds.
- [Verified, by running the pinned LiteLLM against a local fake Azure server]
  At dispatch time the request dictionary holds the complete Responses body
  (`input`, `instructions`, `tools`, `max_output_tokens`, `reasoning`,
  `prompt_cache_key`) and a `litellm_call_id`. Both the non-streamed response
  and the stream wrapper expose Azure's `x-ratelimit-*` headers in
  `_hidden_params` before the first stream byte. `async_log_success_event`
  fires with the same `litellm_call_id` and usage.
- [Verified, same method] A stream whose client disconnects also reaches
  `async_log_success_event`, with `status: "incomplete"`, usage that LiteLLM
  counted itself from the part it relayed (8 input and 1 output token in the
  test, where Azure would have reported 1,234 and 56), and
  `standard_logging_object.error_information` set to `ClientDisconnected` /
  `499`. Treating that as Azure's usage would release capacity Azure may still
  be consuming, so the proxy keeps the reservation instead.
- [Verified, same method, and `proxy/hooks/responses_id_security.py`] The
  proxy encrypts response ids with a fresh nonce on each encoding, so the id
  the client receives differs from the id the logging callback sees for the
  same response. Both decode with `decrypted_response_id` and
  `decode_previous_response_id_to_original_previous_response_id` to the
  upstream Azure id, which is what continuations are matched on.
- [Verified, `llms/custom_httpx/http_handler.py`] LiteLLM's HTTP handler for
  the Responses API retries only connection errors, never a 429, so there is no
  hidden retry layer below the proxy's own.
- [Unverified] Whether Copilot CLI resends the whole conversation or uses
  `previous_response_id`. The npm package `@github/copilot-linux-x64` 1.0.127
  embeds its application as a gzipped tar inside the Node single-executable
  blob; once extracted, the model client turns out to live in a native module
  (`prebuilds/linux-x64/runtime.node`). Its strings contain
  `previous_response_id` exactly once, inside a list of request-option field
  names, and `prompt_cache_key` once, with no surrounding request-building code
  to read. That is too weak to settle the question either way. The design
  handles both, and the `continuation_known` and `continuation_unknown`
  counters in `proxy status` show what a real session sends.
- [Verified, measured] tiktoken is installed as a LiteLLM dependency, but its
  `o200k_base` vocabulary is not bundled: first use downloads about 5 MB from
  `openaipublic.blob.core.windows.net`. That would break the proxy's offline
  start, and the tokenizer of these deployments is not published anyway.

## Design

The new code is split by responsibility so that the accounting can be tested
with a fake clock and without LiteLLM.

| Module | Responsibility |
| --- | --- |
| `foundry_ratelimit.py` | Parse rate-limit headers and retry hints; classify 429s; compute backoff. |
| `foundry_budget.py` | One deployment's sliding-window accounting. Synchronous and clock-free: every method takes the time as an argument. |
| `foundry_estimate.py` | Estimate a request's token cost and calibrate the estimate against reported usage. |
| `foundry_admission.py` | Clock, settings, the per-deployment fair queue, reservations and diagnostics. |
| `foundry_backoff.py` | LiteLLM integration: the `route_request` wrapper, retry loop and callbacks. |

### Accounting model

Each deployment keeps a log of charges, ordered by admission sequence number.
A charge records its time, its token cost, whether it counts as a request, and
the fairness flow it belongs to. Admission requires all of the following at the
same instant:

- Tokens charged in the last 60 seconds plus the new cost stay within the
  effective TPM. A sliding 60-second window that never exceeds the limit also
  never exceeds it in any fixed minute, whatever that minute's alignment, so the
  model does not need to know when Azure's window starts [Inferred].
- Requests in the last 60 seconds stay below the effective RPM, and requests in
  the last 1 and 10 seconds stay below RPM/60 and RPM/6 (at least one). These
  short windows pace bursts the way Azure's documented enforcement does.
- Azure's most recent `remaining` value, minus what this proxy charged after
  the observed request, covers the cost (see below).
- No 429 cooldown is active.

Because every charge ages out of the window after 60 seconds, a reservation
that is never settled cannot hold capacity for longer than that. This bounds
the damage of any accounting leak.

A sliding window that never exceeds the limit is also safe if Azure uses a
token bucket that refills at TPM/60 per second instead of a window [Inferred]:
a bucket only runs dry when usage over some interval exceeds TPM plus the
refill over that interval, and over any interval of up to 60 seconds the
window already caps usage at TPM.

To find when a waiting request can start, the budget uses the fact that every
constraint only loosens while no new request is admitted: charges leave the
windows, external usage decays, and reductions expire. The earliest start is
therefore the latest of the times at which each constraint (cooldown, local
TPM, Azure-adjusted TPM, and each RPM window) is first satisfied. Each of those
times comes from one sweep over the charge expiries, with the decay of external
usage solved exactly. Because fitting is also monotone in cost, the timer only
needs that answer for the head of the queue and for the cheapest other waiter.
On a saturated 1,500 RPM deployment with 64 waiters, one scheduling pass takes
about 3 ms [Measured, Python 3.15.3 on this container's CPU]; an earlier
version that searched over candidate times took 138 ms, which would have
stalled every stream on the event loop.

### Azure observations

A response's headers describe Azure's counter at the moment it processed that
request. Requests this proxy admitted afterwards were not yet included, so the
controller stores the observation together with the sequence number of the
observed request and subtracts the charges with a higher sequence number. An
observation with a lower sequence number than the stored one is older and does
not replace it, which keeps out-of-order responses from rolling the estimate
back. With a reset time the bound holds until the reset; without one it refills
linearly at the effective rate. Admission uses the smaller of the local and the
Azure-derived budget, so traffic from other clients lowers what this proxy
admits.

A `x-ratelimit-limit-*` value below the configured limit is recorded as a
temporary reduction. Newer observations refresh or clear it, and it expires
after `reduction_hold_seconds` without confirmation. Limits are never raised
above the configured value (the Azure deployment limit, lowered by any local
cap).

### Estimation

The estimator walks the request body and counts UTF-8 bytes of every text
field: instructions, messages, tool definitions and their JSON schemas, tool
calls and outputs, and reasoning items. It divides by 3 bytes per token, which
overestimates English prose and is close for JSON and code [Inferred from a
tiktoken measurement of a JSON tool schema at 3.33 characters per token].
Images and files are not counted by their base64 size; each image costs a
configurable fixed amount. Per deployment, an exponentially weighted ratio of
reported `input_tokens` to the raw estimate corrects the systematic error after
a few responses.

For `previous_response_id`, the controller remembers the context size of each
response it served, in a bounded map keyed by the upstream response id. The
size is the reported input plus the output without its reasoning tokens,
because reasoning is billed as output but is generally not carried into the
next turn [Inferred]. A continuation is charged that remembered size plus
its new input. An unknown id is marked `partial` and charged at least the median
recent input of the deployment.

Output is reserved by policy: `observed` (default) reserves the 90th percentile
of recently reported output tokens for the same reasoning effort, `maximum`
reserves `max_output_tokens`, and `none` reserves nothing. A safety margin
(default 10%) is added to the input. Every reservation is reconciled against
reported usage, so the choice affects only how much is held while a request runs.

### Admission outcomes

- **Fits now:** reserve and dispatch.
- **Temporary exhaustion:** wait in the deployment's queue.
- **Larger than the TPM budget:** if a lower-bound input estimate exceeds the
  configured TPM, the proxy returns HTTP 413 at once with diagnostics. If only
  the reservation does not fit, the reservation is clamped to the TPM so that
  the request can run in an empty window.
- **Context overflow:** if a context limit is known (policy `context_tokens`,
  or LiteLLM's model map for the base model) and a lower-bound input estimate
  exceeds it, the proxy returns HTTP 400 `context_length_exceeded`, the code
  OpenAI-compatible clients already recognize. A request with
  `truncation: "auto"` is exempt, because Azure then shortens the context
  itself. The proxy never truncates anything.

### Queue and fairness

Each deployment has a bounded queue (default 64 waiters) served by a single
timer. When capacity is short, one waiter is selected as the head and keeps
that position until it is admitted or leaves. The head is chosen from the flow
that consumed the fewest tokens in the last minute, oldest first. A flow is the
request's `prompt_cache_key` when present; requests without one share a single
FIFO flow. Other waiters may start before the head only when the model shows
that doing so does not delay the head's earliest start (backfilling), so a
large request is never starved by a stream of small ones. Waiters that exceed
the maximum wait receive HTTP 429 with `Retry-After` and `retry-after-ms`
headers, and cancelled waiters leave the queue at once.

### Retries

Upstream 429s are classified as TPM, RPM, reduced limit, backend capacity, or
other. A server hint sets the shared cooldown; without a hint, the cooldown is
an exponential backoff with jitter (1 to 60 seconds) driven by consecutive
hint-less 429s on that deployment. The cooldown is set before the throttled
attempt is refunded, because the refund wakes the queue and must not send
other requests into the same throttle. A retried request keeps its original
queue position. Retries stop at the three-minute window, and a request is never
retried once its stream has been returned to LiteLLM. LiteLLM's own
`enforce_model_rate_limits` check is removed from the policy, so the UTC-minute
counter no longer competes with the controller.

### Settlement

| Outcome | Tokens | Request slot |
| --- | --- | --- |
| Success with usage | replaced by actual input plus output | kept |
| Upstream 429 | refunded; Azure's headers carry its own count | kept |
| Other upstream error | reduced to the input reservation | kept |
| Client cancelled while upstream may be working | kept until usage arrives or the lease ends | kept |
| Client disconnected mid-stream | kept at the larger of the reservation and LiteLLM's partial count | kept |
| Cancelled before dispatch | refunded | refunded |

### Process model

The state lives in one process. The proxy already starts LiteLLM with
`--num_workers 1`, and the server entry point now refuses any other value.
Separate proxies sharing a deployment see each other only through Azure's
headers, as external traffic.

## Measured effect

`tests/test_admission_simulation.py` runs six saturating agent sessions
against a fake deployment that enforces a sliding 100,000-TPM window, counts
input at arrival and output at completion, and reports accurate headers. Over
ten simulated minutes:

| Policy | Upstream 429s | Tokens served, share of TPM |
| --- | --- | --- |
| Admission controller | 0 | 92% |
| Previous behaviour (check-only counter keyed by UTC minute) | about 1,500 | 99% |

The previous behaviour fills slightly more of the window only by sending
requests until Azure refuses them, and Azure counts those refusals against the
deployment's rate limit. The controller's remaining 8% is the price of its
margins: the one-second window guard, the 10% input margin, and the output
reservation held while a request runs. The estimator's mean input error in the
same run fell to 2.6% after calibration. The simulation is a model of Azure,
not a measurement of it.

## Limitations

- Azure's enforcement algorithm is not published in detail; this is a model.
- Router-level retries of non-429 errors (`num_retries: 2`) send extra
  requests that are not charged as separate RPM slots.
- Output produced by a stream that outlives the 60-second window is charged at
  admission time and reconciled only when the stream finishes.
- A request over the TPM budget is judged against the configured limit, not a
  temporarily reduced one, because the reduction may end while it waits. Such a
  request waits and, if the reduction outlasts the wait limit, receives a 429
  whose diagnostics name `tpm_temporarily_reduced`.
- The context limit is known only when LiteLLM's model map knows the base model
  or the policy sets `context_tokens`; otherwise only Azure detects overflow.
- `x-ratelimit-reset-*` units are undocumented; see above.
