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
  examples are bare numbers, `10` for requests and `300` for tokens. The proxy
  reads bare numbers as seconds, accepts OpenAI-style durations such as `6m0s`
  or `20ms`, and caps the value at 60 seconds, since a per-minute window cannot
  take longer to reset. If `300` meant 300 ms, the proxy holds other clients'
  usage longer than necessary; if it meant 300 s, the cap shortens the hold to
  the one window that matters.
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
- [Verified, `litellm_core_utils/default_encoding.py` and a run with the
  network blocked] The pinned LiteLLM bundles tiktoken's `o200k_base`
  vocabulary and points `TIKTOKEN_CACHE_DIR` at it on import, so the tokenizer
  loads offline, in about 0.6 s. It counts 10 to 24 MB of text per second and
  releases the GIL while it encodes, so a large body can be counted in a
  worker thread [Measured, tiktoken 0.14.0, Python 3.15.3]. Building the list
  of token ids still holds the GIL, and the walk over the body runs on the
  event loop: a 2 MB body delays the loop by about 6 ms, a 20 MB one by about
  100 ms, and 200,000 items by about 200 ms. An earlier version of this note
  claimed the vocabulary needed a download; that was wrong, and the byte
  heuristic it justified produced refusals Azure would not make (see
  Estimation).
- [Unverified] Whether the deployed GPT-6.x models use `o200k_base`. Their
  tokenizer is not published, so the counts are calibrated against reported
  usage, and refusals keep a tolerance.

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

Each deployment keeps a log of charges, ordered by admission sequence number
and, because charges are only ever appended at the current time, by time too.
A charge records its time, its token cost, the part of that cost Azure counts
on arrival (the input), whether it has settled, whether it counts as a request,
and the fairness flow it belongs to. Admission requires all of the following at
the same instant:

- Tokens charged in the last 61 seconds (a minute plus a one-second guard for
  the delay between admission and Azure's receipt) plus the new cost stay
  within the *effective* TPM: the configured limit, which is Azure's deployment
  limit or a lower local cap, lowered while Azure reports a temporary
  reduction. A sliding window that never exceeds the limit also never exceeds
  it in any fixed minute, whatever that minute's alignment, so the model does
  not need to know when Azure's window starts [Inferred].
- The same tokens plus the usage of other clients that Azure's headers reveal
  stay within *Azure's* limit: its reported `x-ratelimit-limit-tokens` when that
  is above the effective limit (a local cap), and the effective limit
  otherwise.
- Requests in the last 61 seconds stay below the effective RPM, and requests in
  the last 1 and 10 seconds, each plus a 50 ms guard, stay below RPM/60 and
  RPM/6 (at least one). These short windows pace bursts the way Azure's
  documented enforcement does. Other clients' requests count against Azure's
  RPM in the minute window.
- No 429 cooldown is active.

Every window drops a charge at the same instant, so a charge that is never
settled cannot hold capacity for more than 61 seconds. This bounds the damage
of any accounting leak.

When a request settles, its charge keeps the reported input at the admission
time, and its reported output becomes a new charge at the time of the
response. That mirrors Azure, which counts input on arrival and output as it is
generated, so the output leaves the window a minute after the response rather
than after the admission.

A sliding window that never exceeds the limit is also safe if Azure uses a
token bucket that refills at TPM/60 per second instead of a window, provided
the bucket holds at least one minute's worth, TPM tokens [Inferred]: a bucket
of that size only runs dry when usage over some interval exceeds TPM plus the
refill over that interval, and over any interval of up to 60 seconds the
window already caps usage at TPM. A smaller bucket would refuse bursts the
window allows; the 1 and 10 second request windows are the only burst pacing.

To find when a waiting request can start, the budget uses the fact that every
constraint only loosens while no new request is admitted: charges leave the
windows, other clients' usage expires, and reductions expire. The earliest
start is therefore the latest of the times at which each constraint is first
satisfied, and each of those comes from one sweep over the charge expiries.
Because fitting is also monotone in cost, the timer only needs that answer for
the head of the queue and for the cheapest other waiter. A randomized check of
2,000 budgets against a 10 ms brute-force scan found no case where the computed
time was refused, later than the scan, or followed by a refusal. On a saturated
1,500 RPM deployment with 64 waiters, one scheduling pass takes 3 to 4 ms, and
12 ms at 6,000 RPM [Measured, Python 3.15.3 on this container's CPU]; an
earlier version that searched over candidate times took 138 ms, which would
have stalled every stream on the event loop.

A charge records whether its tokens are reported usage. Only then is all of
it taken as counted by Azure; of a request still running, or one that ended
without usage after a timeout or a disconnect, only the input is. The rest of
such a reservation is this proxy's caution, and counting it as seen would hide
other clients' usage. The input part of a reservation is the best estimate of
the input, without the 10% safety margin, for the same reason.

### Azure observations

A response's headers describe Azure's counter when it received that request,
at about its admission. They are compared with the charges this proxy had sent
by then, over Azure's 60-second window, so a slow response is not compared
with a window that has since moved on. Charges stay in the log two minutes
longer than any window for that purpose. Of a request still in flight, Azure
has counted only the input; of a settled one, the reported usage. Requests
admitted after the observed one were not included, so charges with a higher
sequence number are left out. An observation with a lower sequence number than
the stored one is older and does not replace it, which keeps out-of-order
responses from rolling the estimate back.

What Azure counted beyond that is other clients' usage. It is held until
Azure's reset time when Azure gives one, and otherwise for one window, because
steady outside traffic keeps the window as full as it was; a newer response
replaces it. If no response confirms it within a minute it is dropped, so that
a proxy blocked only by it sends a request and learns again.

Only the `llm_provider-` copies of the headers are read. LiteLLM copies every
upstream header under that prefix, while the unprefixed `x-ratelimit-*` names
can come from LiteLLM's router, which fills them from its own per-minute
counter when Azure sent none [Verified, `add_retry_fallback_headers.py` and
`get_headers.py` of the pinned LiteLLM].

A `x-ratelimit-limit-*` value below the configured limit is recorded as a
temporary reduction. Newer observations refresh or clear it, and it expires
after `reduction_hold_seconds` without confirmation. Limits are never raised
above the configured value. Without a configured limit, Azure's reported one
applies directly.

### Estimation

The estimator walks the request body and collects the model-visible text:
instructions, messages, tool calls and their outputs, and reasoning summaries.
It counts that text with the bundled `o200k_base` tokenizer, in a worker
thread when the body holds more than 64 KB of text. Tool definitions and
output schemas are counted the same way but kept apart, because Azure
presents them to the model in its own format; encrypted reasoning is counted
by its decoded size. Per deployment, an exponentially weighted ratio of
reported `input_tokens` to this count corrects the systematic error after a
few responses. It learns only from requests whose whole input is in the body:
no continuation, no images and no files. Otherwise the error of the other
parts, such as a 100,000-token remembered context, would be credited to a few
hundred tokens of new text and multiplied accordingly.

If the tokenizer cannot be loaded, UTF-8 bytes at 3 per token stand in. That
errs high for prose and code, which is safe for a reservation, but bytes give
no lower bound: a line of 80 `=` signs is one token. Without a tokenizer,
text therefore never contributes to a refusal.

Images and inline files are estimated apart from the text. An image costs a
configurable fixed amount (1,536 tokens by default, 85 at low detail). An
inline file costs its decoded size at 12 bytes per token [Hypothesis]: Azure
bills what the model sees, such as a PDF's extracted text and page images, and
no published figure maps file bytes to tokens.

For `previous_response_id`, the controller remembers the context size of each
response it served, in a bounded map keyed by the upstream response id. The
size is the reported input plus the output without its reasoning tokens,
because reasoning is billed as output but is generally not carried into the
next turn [Inferred]. A continuation is charged that remembered size plus its
new input. An unknown id is marked `partial` and charged at least the median
recent input of the deployment.

Output is reserved by policy: `observed` (default) reserves the 90th percentile
of recently reported output tokens for the same reasoning effort, `maximum`
reserves `max_output_tokens`, and `none` reserves nothing. A safety margin
(default 10%) is added to the input. Every reservation is reconciled against
reported usage, so the choice affects only how much is held while a request
runs.

### Admission outcomes

- **Fits now:** reserve and dispatch.
- **Temporary exhaustion:** wait in the deployment's queue.
- **Larger than the TPM budget:** if a lower bound of the input exceeds the
  configured TPM, the proxy returns HTTP 413 at once with diagnostics. If only
  the reservation does not fit, the reservation is clamped to the TPM so that
  the request can run in an empty window.
- **Context overflow:** if a context limit is known (policy `context_tokens`,
  or LiteLLM's model map for the base model) and the lower bound exceeds it,
  the proxy returns HTTP 400 `context_length_exceeded`, the code
  OpenAI-compatible clients already recognize. A request with
  `truncation: "auto"` is exempt, because Azure then shortens the context
  itself. The proxy never truncates anything.

A refusal is final, so the lower bound counts only what the request certainly
holds: the remembered context, which Azure reported, and the tokenized visible
text, scaled down if calibration found the deployment counts fewer tokens than
`o200k_base`, less a 10% tolerance for tokenizer differences. Calibration does
not narrow the tolerance, because the ratio is learned over the whole body,
schemas and framing included, and so does not measure how the text alone is
tokenized. Everything else counts for nothing: images and files, whose token
cost depends on the model (computer-use screenshots and generated images sent
back are images too); tool schemas; encrypted reasoning and reasoning
summaries, which Azure may not bill again; per-item framing; a guessed
continuation context; and, on a known continuation, the re-sent
`instructions`, since OpenAI documents that instructions are not carried over
and the remembered context already holds them [Inferred for Azure].

By construction the bound is 0.90 of the `o200k_base` count of the visible
text, so it is a lower bound exactly as far as the deployed models' tokenizer
counts at least 90% of what `o200k_base` does [Unverified]. Before this
change, bytes stood in for tokens, and 400 KB of separator lines, 10,000
tokens, gave a bound of 101,000.

Without a configured TPM, the highest `x-ratelimit-limit-tokens` Azure has
reported is the budget for both the clamp and the refusal, so that a
temporary reduction does not become permanent. The refusal's diagnostics
include the lower bound it compared.

### Queue and fairness

Each deployment has a bounded queue (default 64 waiters) served by a single
timer. When capacity is short, one waiter is selected as the head and keeps
that position until it is admitted or leaves. The head is the request with
the smallest key: its flow's usage in the last minute plus its own cost, as in
weighted fair queueing, less a minute's share of the TPM for every second it
has waited, counted from its first attempt so that a retry keeps it. Every
waiter ages at the same rate, so this is a virtual start tag: a request that
arrives more than `(usage + cost) / (TPM / 60)` seconds after another ranks
behind it, which is at most about two minutes because neither term exceeds
the TPM. Without aging, a large request could wait forever behind a steady
stream of small ones whose usage kept leaving the window; ranking by usage
alone, on the other hand, favoured sessions that send small requests. A flow
is the request's `prompt_cache_key` when present; requests without one share
a single FIFO flow. Without a TPM limit the queue is first come, first served.

Other waiters may start before the head only when that does not delay the
head (backfilling). The head's start is checked at two moments. Its
pessimistic start counts every reservation in full. Running requests usually
settle far below their reservations, whose output part is a high percentile,
so the head is likely to start sooner: when they settle at their input plus
the deployment's typical (median) output. A waiter may go first only if the
head still fits beside it at both moments. Assuming no output at all would let
a small request take the room a modest settlement frees for the head; assuming
the whole reservation is the pessimistic view alone, which let small requests
make a head expire. A head that misses its deadline even if running requests
produce no output is doomed and is not protected, since holding capacity for
it would waste it.

Each pass of the scheduler first grants what fits, then expires the waiters
whose wait has ended, and grants again if one expired, because an expired head
may have held others back. A request whose wait ends at the moment it fits
therefore starts, and a zero wait admits what fits now. Expired waiters
receive HTTP 429 with `Retry-After` and `retry-after-ms` headers, and cancelled
waiters leave the queue at once.

### Retries

Upstream 429s are classified as TPM, RPM, reduced limit, backend capacity, or
other. A server hint sets the shared cooldown; without a hint, the cooldown is
an exponential backoff with jitter (1 to 60 seconds) driven by consecutive
hint-less 429s on that deployment. 429s that arrive while their burst's
cooldown is running share one backoff step, so six requests in flight do not
escalate it six times. The cooldown is set before the throttled attempt is
refunded, because the refund wakes the queue and must not send other requests
into the same throttle. A retried request keeps its original queue position.
Retries stop at the three-minute window, and a request is never retried once
its stream has been returned to LiteLLM. LiteLLM's own
`enforce_model_rate_limits` check is removed from the policy, so the UTC-minute
counter no longer competes with the controller.

A request for a name the router does not serve with exactly one deployment, or
whose lookup failed, passes through without admission and is not remembered:
LiteLLM rejects an unknown model itself, and the next request repeats a failed
lookup instead of running without limits for the life of the process.

### Settlement

| Outcome | Tokens | Request slot |
| --- | --- | --- |
| Success with Azure's usage | input from admission, output from the response | kept |
| Streamed Chat Completion with LiteLLM's own count | that count; the estimator does not learn | kept |
| Upstream 429 | refunded; Azure's headers carry its own count | kept |
| Upstream 4xx other than 429 | reduced to the input reservation | kept |
| Timeout, connection or server error | whole reservation kept, Azure may still be generating | kept |
| Client cancelled while upstream may be working | kept until usage arrives or the lease ends | kept |
| Client disconnected mid-stream | kept at the larger of the reservation and LiteLLM's partial count | kept |
| Cancelled before dispatch | refunded | refunded |

An error that never reached Azure cannot be told apart reliably from one that
did, so it is charged like a timeout. That overstates usage for one window,
which is the safe direction.

### Process model

The state lives in one process. The proxy already starts LiteLLM with
`--num_workers 1`, and the server entry point now refuses any other value.
Separate proxies sharing a deployment see each other only through Azure's
headers, as external traffic.

## Measured effect

`tests/test_admission_simulation.py` runs six saturating agent sessions, each
naming its conversation with `prompt_cache_key`, against a fake deployment
that enforces a sliding 100,000-TPM window, counts input at arrival and output
at completion, and reports accurate headers. Over ten simulated minutes:

| Scenario | Policy | Upstream 429s | Tokens served |
| --- | --- | --- | --- |
| Deployment to itself | Admission controller | 0 | 93% of TPM, sessions within 18% of each other |
| Deployment to itself | Previous wrapper | about 230 | 96% of TPM |
| Another client uses 30% | Admission controller | 1 | 96% of what is left |
| Another client uses 30% | Previous wrapper | about 235 | not compared |

The previous wrapper is modelled as it was: one cooldown shared by the
deployment's requests, the longer retry hint plus up to a second of jitter,
and LiteLLM's local limiter, which compared a counter keyed by the UTC minute
with the TPM and charged it only after a response succeeded. It fills a little
more of the window by sending requests until Azure refuses them, and Azure
counts each refusal against the deployment's rate limit. Its share of what
another client leaves is not compared, because the fake checks only a
request's input on arrival: outputs can push the window past the limit, so a
wrapper that overshoots can appear to use more than all of it. The
controller's remaining few percent are the price of the window guard, the
input margin, and holding capacity for a queue head.

The simulation is a model of Azure, not a measurement of it. It dates every
response's headers at the request's arrival, which is the design's own
assumption, so the controller's result partly confirms itself there. It does
not exercise RPM limits, streams that outlast the window, or reordered
responses.

An earlier version of this table, and the message of commit `1900ac3`, compared
against a model in which each session retried on its own and reported about
1,500 429s for the previous behaviour. That overstated the difference roughly
sixfold.

## Limitations

- Azure's enforcement algorithm is not published in detail; this is a model.
- Router-level retries of non-429 errors (`num_retries: 2`) send extra
  requests that are not charged as separate RPM slots.
- The reserved output of a stream that outlives the window is charged at
  admission time; the reported output replaces it only when the stream ends.
- When another client stops, the proxy keeps assuming its usage until a newer
  response or a minute without one, and can underuse the deployment meanwhile.
- The headers of a non-streamed response are assumed to describe Azure's
  counter when the request arrived, as a stream's do [Unverified].
- A request over the TPM budget is judged against the configured limit, not a
  temporarily reduced one, because the reduction may end while it waits. Such a
  request waits and, if the reduction outlasts the wait limit, receives a 429
  whose diagnostics name `tpm_temporarily_reduced`.
- The context limit is known only when LiteLLM's model map knows the base model
  or the policy sets `context_tokens`; otherwise only Azure detects overflow.
- `x-ratelimit-reset-*` units are undocumented; see above.
- The deployed models' tokenizer may differ from `o200k_base`; refusals keep a
  10% tolerance for that, which is a judgement, not a measurement.
- Backfill relies on the typical output of running requests. A request that
  produces far more than typical can still delay the head by the time its
  output takes to leave the window.
- A large request can wait up to about two minutes for its turn behind a
  steady stream of small ones, which the default three-minute wait allows.
