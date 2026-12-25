# Admission control for Azure Foundry deployments

This note records the audit of the proxy's original rate-limit handling and the
design that replaced it. The README describes the behaviour from a user's point
of view; this file explains why it is built the way it is.

## Interpreting telemetry

[Local recording](../README.md#local-performance-telemetry) observes the existing
scheduler; it never changes the budget. Schema version 1 uses a process `run_id`,
a random `request_id` and a one-based dispatch `attempt` (zero before dispatch).
Retries share one completion. `admission_wait` and `budget_snapshot` are deployment
observations, not per-request events. The blocker describes the **cheapest** waiter;
`protection` means that it fits the budget but remained queued. Fairness deliberately
limits backfill. Local token headroom alone ignores cooldowns, request limits,
external usage, and stale observations. Neither measure proves Azure would accept
another request.

- The report reconstructs rolling TPM (tokens per minute) from Azure-reported
  usage only. It assigns input to dispatch and output to settlement. This is not
  Azure's counter. In-progress, lost, interrupted and estimated usage can leave
  gaps; completed streams can revise earlier input totals. The local 61-second
  series includes reservations. Cached input and reasoning are subsets, not extra
  tokens. Peak and budget series are separate per run and deployment.
- Snapshots follow scheduler passes and repeat every five seconds while busy.
  Queued utilization weights known usage divided by effective capacity by time
  until the next sample, capped at five seconds. Percentiles are sample-based.
  Excess reservation is positive reserved cost minus actual usage times seconds
  with concurrent queued demand, excluding requests outliving the charge window.
  Token-seconds measure pressure, not recoverable tokens.
- Durations use a monotonic clock. Counting includes worker wait; retry wait is
  part of queue time. The stream header time is dispatch to stream return, not
  wire latency. First content is measured from wrapper entry to a text or tool
  delta. LiteLLM 1.113.3 loopback tests show converted Chat can read ahead during
  dispatch, while native Chat exposes only a stop chunk to this hook. Missing
  observations stay blank. Speed divides reported output (including reasoning)
  by first-to-last content time when distinct; it is not visible typing speed.
- `result`, `failure` and `partial_output` on a completed request name what the
  response was, a different fact from `outcome` (how the reservation ended) and
  `source` (who counted the usage). See [Response outcomes](#response-outcomes).
  Older records lack them and are left out of that count, never read as unknown.
- `proxy replay` compares recorded costs against an alternate input margin and
  output reserve multiplier. It uses successful single-attempt Azure records with
  configured limits, grouped by run, deployment and limits. Select `--run` or
  `--deployment` to narrow it. Both scenarios use the real guarded budget with
  default short windows, fixed arrivals and service times, one ordered queue,
  no deadlines, fairness, retries, external traffic or temporary reductions.
  Settlements over budget are a risk signal, not predicted rejections. Compare
  representative live runs before changing policy.

## Audit of the original implementation

The proxy combined two independent mechanisms.

1. **LiteLLM's `enforce_model_rate_limits` pre-call check** compared a counter
   keyed by the UTC minute (`%H-%M`) with the deployment's TPM (tokens per
   minute) and RPM (requests per minute). Tokens were added to the counter only
   after a request succeeded, and the check only asked whether the counter had
   already reached the limit. Concurrent requests therefore all passed while the
   counter was below the limit, and their combined cost was discovered
   afterwards. Requests were counted before dispatch. The size of the incoming
   request was never considered, so a 400,000-token agent turn passed the check
   as easily as a 50-token one.
2. **`FoundryBackoff.run`** wrapped LiteLLM's `route_request` and retried 429s,
   except LiteLLM's own budget and iteration limits. A 429 from the local check
   produced a wait until the next UTC minute boundary plus up to a second of
   jitter, which released every waiting request almost together. A 429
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
did not retry the tested upstream 429s (`RateLimitErrorRetries: 0`). For a
single deployment the router's default failure-ratio rule requires at least
1,000 failures and no successes for a 429 cooldown. Other statuses differ:
one 401 can cool the deployment immediately (see the [integration contract](litellm-contract.md)). The router's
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
- [Unverified] When Azure debits those tokens, at which moment a response's
  `x-ratelimit-*` headers were read from its counter, and whether a rejected
  request costs exactly one request slot and no tokens. The page says what
  counts, not when. The accounting below assumes input on arrival, output on
  completion, headers as of arrival, and rejections without tokens.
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
- [Verified, same method] A Chat Completions stream that LiteLLM converts from
  the Responses API, which is what the generated routes do, loses the provider's
  headers: its outer object only has `x-ratelimit-*` values that LiteLLM's
  router made up. The original Responses stream is still inside and has them.
- [Verified, `proxy/common_request_processing.py`] The client may choose the
  `litellm_call_id` with a header, so two live requests can have the same one.
  The logging object is created per request, and its `model_call_details` are
  what the callbacks receive.
- [Verified, same method, and `responses/streaming_iterator.py`] A response whose
  `usage` is null arrives as `None` on a non-streamed Responses result. For a
  Responses stream, also one converted to Chat Completions, LiteLLM puts its own
  estimate in its place, counted from the text alone, with nothing to tell it
  from Azure's figures. A native Chat Completions stream keeps its chunks, which
  show whether one of them reported usage.
- [Verified, same method] A stream whose client disconnects also reaches
  `async_log_success_event`, with `status: "incomplete"`, usage that LiteLLM
  counted itself from the part it relayed (8 input and 1 output token in the
  test, where Azure would have reported 1,234 and 56), and
  `standard_logging_object.error_information` set to `ClientDisconnected` /
  `499`. Treating that as Azure's usage would release capacity Azure may still
  be consuming, so the proxy keeps the reservation instead.
- [Verified, same method, and `proxy/hooks/responses_id_security.py`] The
  proxy encrypts response ids with a nonce, so the id the client receives can
  differ from the id the logging callback sees for the same response. Both
  decode with `decrypted_response_id` and
  `decode_previous_response_id_to_original_previous_response_id` to the
  upstream Azure id, which is what continuations are matched on.
- [Measured, see adapter evidence below] With LiteLLM's own defaults one
  admission was **not** one upstream send: the router retried 408, 409, 5xx,
  timeouts and connection errors, and could replay a stream after it was handed
  back. The shipped settings turn those retries off, so the controller is the
  only retry owner. The transport-level resends listed below remain.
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
  loads offline, in under a second. It counts some tens of MB of text per second
  and releases the GIL while it encodes, so a large body can be counted in a
  worker thread [Measured, tiktoken 0.14.0, Python 3.15.3]. Building the list
  of token ids still holds the GIL for short moments. An earlier version of this note
  claimed the vocabulary needed a download; that was wrong, and the byte
  heuristic it justified produced refusals Azure would not make (see
  Estimation).
- [Unverified] Whether the deployed GPT-6.x models use `o200k_base`. Their
  tokenizer is not published, so the counts are calibrated against reported
  usage, and refusals keep a tolerance.

### Adapter evidence (LiteLLM 1.113.3)

[Generated routes](../tests/test_foundry_routes.py) went through the real
router, adapter and callbacks against a loopback server, counting admissions,
adapter invocations and received requests separately. Responses, converted Chat
and native Chat agreed. The *former* policy is the router's own budget of two
(only rate limits excepted) that the project shipped before the controller
became the only retry owner; the *shipped* policy is described under
[Retries](#retries).

| Injected result | Sends per admission, former policy | Shipped policy | Client and accounting (shipped) |
| --- | --- | --- | --- |
| 400, 401 | 1 | 1 | Same status; input retained |
| 403 | 3 | 1 | 403; input retained once |
| 429 beyond the wait budget | 1 | 1 | 429 with both retry hints; tokens refunded |
| 500, 502, 504, 529 (reported as 503) | 3 | 1 | Same status; full reservation retained once |
| Read timeout after receipt | 3 | 1 | 408; full reservation retained once |
| 503, once then success | 2, one admission | 2 admissions, 1 send each | 200; the 503 keeps its request slot, the retry's usage is the charge |
| 503 every time | 3, then the controller's own retries add up to 9 | 3 admissions, 1 send each; the third is final | 503 with one pair of retry hints; no tokens retained |
| Error event before content in a stream | 2 (Responses: after handoff and settlement) | 1 | Responses: a failed event in the 200 stream; Chat: 500; reservation retained |

Each adapter invocation sent once, but not each adapter invocation was one
received request. Other controls found two requests on a same-origin 307
redirect, a second transport attempt on an owned client's connection failure,
and a request-selected fallback to a second deployment without its own
admission. The first two cannot be switched off per route and are limitations
(see [Retries](#retries)); the fallback, like every request-selected retry key,
is removed by the controller. A short 429 followed by success took **two
admissions**; the failure callback preceded stream handoff and one successful
settlement followed it. For an unhandled 5xx with hints the client sees
provider-prefixed hints, not ordinary retry headers. Router sleeps were skipped
in the former-policy rows, and the controller's waits use a fake clock: these
tests establish counts, not delays.

Converting a non-streamed failed or empty Responses result to Chat produced 500
and three sends under one admission with the former policy, and one send now.
No replay was seen after a delivered text delta under either policy. Cancelling
the iterator directly kept the charge; it need not produce the proxy disconnect
callback described above.

- Incomplete output (Chat `length`), filtered Chat, tool calls and refusals
  settled reported usage once. A converted refusal streamed as text but its
  non-streamed message lacked the refusal text. Settlement does not imply usable output.
- After partial text, `error` and `response.failed` became a failed Responses
  event or Chat error. The failure callback lacked even the usage supplied in
  `response.failed`. Empty converted streams ended with `stop` and a success
  callback without usage. Both paths kept the reservation, not a zero charge.
- Eight unobserved admission rejections and a missing `completed_response` on a
  synthetic iterator were fixture defects. The same container-ownership warning
  remains visible on real adapter error streams. No live Azure or Copilot traffic
  was measured; actual provider frequencies and client retries remain unknown.

## Design

The new code is split by responsibility so that the accounting can be tested
with a fake clock and without LiteLLM.

| Module | Responsibility |
| --- | --- |
| `foundry_ratelimit.py` | Parse rate-limit headers and retry hints; classify 429s; compute backoff. |
| `foundry_budget.py` | One deployment's sliding-window accounting. Synchronous and clock-free: every method takes the time as an argument. |
| `foundry_estimate.py` | Estimate a request's token cost and calibrate the estimate against reported usage. |
| `foundry_admission.py` | Clock, settings, the per-deployment fair queue, reservations and diagnostics. |
| `foundry_counting.py` | Count large bodies in a fixed number of worker threads. |
| `foundry_backoff.py` | LiteLLM integration: the `route_request` wrapper, retry loop and callbacks. |
| `foundry_response.py` | Typed decisions on dispatch failures: which may be resent, which never. |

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
of any accounting leak. Three durations must not be confused: the proxy's own
ledger covers 61 seconds; Azure's headers are compared with the last 60; and a
reservation whose end is never reported stays registered for a lease of 1,800
seconds, long after its charge has stopped counting, so that usage reported late
can still settle it.

When a request settles, its charge keeps the reported input at the admission
time, and its reported output becomes a new charge at the time of the
response. Azure counts generated tokens, which exist only after the admission,
so the output leaves the window a minute after the response.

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
start is therefore one of those events, the first after which the request fits,
and a binary search finds it. Because fitting is also monotone in cost, the
timer only needs that answer for the head of the queue and for the cheapest
other waiter.

A scheduling pass asks many such questions at one instant, and everything else
on the event loop waits for it, other deployments included. Each pass therefore
sums the charges once, into a `Forecast`, and answers from that. With 5,400
recent charges and 64 waiters, starting 63 of them around a waiting head takes
about 2 ms, where an earlier version that swept the log for every question took
600 to 800 ms on the same machine; 64 waits that end together take 3 ms instead
of 250 [Measured, Python 3.15.3, Windows; synthetic load, not a worst case].

A request that a forecast promises to fit at some time must not be refused when
that time comes. All windows therefore compute the same sum, the charge's time
plus the width, instead of comparing differences that round differently.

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

A completed response is applied as one event: first its usage replaces the
reservation, then its headers are compared with that ledger, and only then is
the queue served. Serving it in between would give away capacity that the very
same response reports as used by others.

What Azure counted beyond that is other clients' usage. It is held until
Azure's reset time when Azure gives one, and otherwise for one window, because
steady outside traffic keeps the window as full as it was; a newer response
replaces it. If no response confirms it within a minute it is dropped, so that
a proxy blocked only by it sends a request and learns again.

For a converted Chat Completions stream, the headers are read from the Responses
stream inside it. Only the `llm_provider-` copies of the headers are read. LiteLLM copies every
upstream header under that prefix, while the unprefixed `x-ratelimit-*` names
can come from LiteLLM's router, which fills them from its own per-minute
counter when Azure sent none [Verified, `add_retry_fallback_headers.py` and
`get_headers.py` of the pinned LiteLLM].

A `x-ratelimit-limit-*` value below the configured limit is recorded as a
temporary reduction. Newer observations refresh or clear it, and it expires
after `reduction_hold_seconds` without confirmation. Limits are never raised
above the configured value. Without a configured limit, the highest one Azure
has reported stands in for it, for TPM and RPM alike. A lower report is then a
reduction that expires as well, so a request that waits for more than the
reduced limit allows starts again without needing another response to say so.

Headers are upstream input. A number with more than 15 digits is ignored, as is
a retry hint beyond a week, without losing the other headers. Nothing in a
response's metadata can fail the request or strand its reservation.

### Estimation

The estimator walks the request body and collects the model-visible text:
instructions, messages, tool calls and their outputs, and reasoning summaries.
It counts that text with the bundled `o200k_base` tokenizer, each content part
on its own, since the API frames them separately. Tool definitions and
output schemas are counted the same way but kept apart, because Azure
presents them to the model in its own format; encrypted reasoning is counted
by its decoded size. Per deployment, an exponentially weighted ratio of
reported `input_tokens` to this count corrects the systematic error after a
few responses. It learns only from requests whose whole input is in the body:
no continuation, no images and no files. Otherwise the error of the other
parts, such as a 100,000-token remembered context, would be credited to a few
hundred tokens of new text and multiplied accordingly.

A body with more than 32 KB of material goes to a worker thread, for the walk
as well as the count. Text, schemas, reasoning and the number of elements all
count towards that limit, and the walk stops as soon as it is passed, so finding
out costs no more than a small body does. There are four workers, and an
executor's own queue is never used, because it has no limit and keeps every body
alive: a request beyond the fourth waits for a worker in its deployment's
bounded queue. The wait limit runs from the request's arrival, so counting is
part of it. A cancelled request leaves at once, but its worker counts as busy
until it really is done. With a wait limit of zero there is no time to wait for
a worker; a large body is then estimated from its bytes.

If the tokenizer cannot be loaded, or fails on a body (a million spaces in a row
make it panic), UTF-8 bytes at 3 per token stand in. That errs high for prose
and code, which is safe for a reservation, but bytes give no lower bound: a line
of 80 `=` signs is one token. Without a tokenizer, text therefore never
contributes to a refusal. A body nested too deeply to walk is reserved for by
the bytes of its strings.

Images and inline files are estimated apart from the text. An image costs a
configurable fixed amount (1,536 tokens by default, 85 at low detail). An
inline file costs its decoded size at 12 bytes per token [Hypothesis]: Azure
bills what the model sees, such as a PDF's extracted text and page images, and
no published figure maps file bytes to tokens.

For `previous_response_id`, the controller remembers the context size of each
response it served, in a bounded map keyed by the upstream response id. The
size is the reported input plus the output without its reasoning tokens,
because reasoning is billed as output but is generally not carried into the
next turn [Inferred], and without the instructions, since OpenAI documents that
a continuation does not carry them over [Inferred for Azure]. A continuation is
charged that remembered size plus its new input. An unknown id is marked
`partial` and charged at least the median recent input of the deployment, as is
a request that names a stored prompt or item.

Output is reserved by policy: `observed` (default) reserves the 90th percentile
of recently reported output tokens for the same reasoning effort, `maximum`
reserves `max_output_tokens`, and `none` reserves nothing. A safety margin
(default 10%) is added to the input. Every reservation is reconciled against
reported usage, so the choice affects only how much is held while a request
runs. Only a response's own usage teaches the estimator; the shared
`x-ratelimit-*` counters say nothing about a single request's output.

### Admission outcomes

- **Fits now:** reserve and dispatch.
- **Temporary exhaustion:** wait in the deployment's queue.
- **Larger than the TPM budget:** if the text the request certainly holds
  exceeds the configured TPM, the proxy returns HTTP 413 at once with
  diagnostics. If only the reservation does not fit, it is clamped to the TPM so
  that the request can run in an empty window.
- **Context overflow:** if a context limit is known (policy `context_tokens`,
  or LiteLLM's model map for the base model) and the same text exceeds it, the
  proxy returns HTTP 400 `context_length_exceeded`, the code OpenAI-compatible
  clients recognize.

With `truncation: "auto"` Azure shortens the context itself, so such a request
is refused for neither reason. The proxy never truncates anything.

A refusal is final, and an estimate good enough for a reservation is not good
enough for that. The bound counts only the fields whose text the model certainly
reads in this request: instructions, message text, and the arguments and results
of function and custom tools. Everything else is reserved for but counts for
nothing:

- images and files, whose token cost depends on the model (computer-use
  screenshots and generated images sent back are images too);
- tool schemas, also inside an MCP (Model Context Protocol) tool list, search
  results, web sources and citations, which Azure renders in its own way or not
  at all;
- encrypted reasoning and reasoning summaries, which it may not bill again;
- per-item framing, guessed context, and item types this version does not know;
- the context behind `previous_response_id`. Its size was reported by Azure, but
  the service can compact or prune it before the next turn.

The counted text is scaled down if calibration found the deployment counts
fewer tokens than `o200k_base`, less a 10% tolerance. How the parts are joined
matters as well, in both directions: 2,000 parts of `a` are 2,000 tokens
separately and 250 joined, while 500 pairs of `adda` and `forward` are 1,000
separately and 2,000 joined. The bound takes the smaller count. None of this is
a proof, since neither the deployed tokenizer nor Azure's serialization is
published [Unverified]; it makes a wrong refusal unlikely. The price is that some
requests Azure will refuse are sent to it, such as a continuation whose
remembered context is too long. Azure then answers with its own error.

The TPM refusal needs a configured limit. One learned from headers is used for
the clamp, but the first report may already be a temporary reduction, and a
refusal would make that permanent for the request. The refusal's diagnostics
include the bound it compared.

The codes are sent as `error.code`. LiteLLM would put the HTTP status there, so
the proxy raises LiteLLM's own error type with the code filled in, and keeps the
details under `error.provider_specific_fields`. Errors from Azure keep the
envelope LiteLLM gives them. What Copilot does with the codes is [Unverified].

### Queue and fairness

Each deployment has a bounded queue (default 64 waiters) served by a single
timer. When capacity is short, one waiter is selected as the head and keeps
that position until it is admitted or leaves. A flow is the request's
`prompt_cache_key` when present; requests without one share a single flow.
Within a flow, requests keep their order of arrival whatever they cost. Between
flows, the head is the request with the smallest key: its flow's usage in the
last minute plus its own cost, as in weighted fair queueing, less a minute's
share of the TPM for every second it has waited, counted from its first attempt
so that a retry keeps it. Without a TPM limit the queue is first come, first
served.

Every waiter ages at the same rate, so the key is a virtual start tag: a
request that arrives more than `(usage + cost) / (TPM / 60)` seconds after
another ranks behind it, which is at most about two minutes because neither term
exceeds the TPM. Without aging, a large request could wait forever behind a
steady stream of small ones whose usage kept leaving the window. Aging bounds
which later arrivals can overtake a request. It does not bound the wait itself:
six requests that each need the whole TPM start a minute apart, however fair the
order, and those that cannot start within the wait limit are refused.

Other waiters may start before the head (backfilling), also ahead of older ones
of their own flow that do not fit yet. This is the deliberate exception to the
order above, and it must not delay the head. When the head can start depends on
when the running requests settle and how much output they report, which is not
known. The scheduler reasons about three cases: they report no output, up to
their likely output (the 90th percentile observed, or the configured prior), or
use their whole reservation. Usage only falls until the next grant, so the head
starts by a given time exactly if it fits at that time. A waiter may go first
only if the head still

- fits beside it at the start it has if nothing settles, and at the start it has
  if outputs are as likely, when those are before its deadline; and
- is delayed by it, together with everything let past the head before, in at
  most a tenth of the likely settlements, both at the head's earliest possible
  start and at its deadline.

The second condition covers outputs below the likely one, which free capacity
for the head sooner. An earlier version checked only the first, at two sampled
moments, and let a 5,000-token request take the last room from a head that a
small settlement would have started in time. Requiring zero risk instead would
stop all backfill whenever the head's start depends on a settlement. A head that
misses its deadline even if running requests produce no output is doomed and is
not protected, since holding capacity for it would waste it.

Each pass of the scheduler first removes the waiters whose wait is already over:
a timer or the event loop can be late, and overdue work is never sent. It then
grants what fits, removes the waiters whose wait ends at this very moment, and
grants again, because an expired head may have held others back. A request whose
wait ends at the moment it fits therefore starts. If the loop stalls between a
grant and the request resuming, the deadline is checked once more and the
reservation returned. A zero wait means now or not at all: the first attempt is
admitted if it fits, and there is no second one.

A refused request receives HTTP 429 with `Retry-After` and `retry-after-ms`. The
hint is the time until the request alone would fit, whatever holds it back:
tokens, requests, a cooldown or Azure's reset. It also allows for the work queued
ahead, but not beyond the last of those deadlines, by when every one of them has
left. Cancelled waiters leave the queue at once.

### Retries

**One owner.** For a managed Responses or Chat request, the controller is the
only layer that resends to Azure. Every send it makes was admitted and is
counted. The pinned LiteLLM has these resend layers; the last column says how
each is controlled, or that it is not
([evidence](litellm-contract.md#what-the-trace-disproved)):

| Layer | What decides it | Control |
| --- | --- | --- |
| Router retry of a complete result | Budget: the request's `num_retries`, else the route's, else the router's (both pinned to 0); a `retry_policy` field replaces the budget for its error class, unless the request sets `num_retries: 0` | Each generated route has `num_retries: 0`; `router_settings.num_retries: 0`; `retry_policy` zero for rate limits, 503 and the default; the controller sets the request's `num_retries` to 0 |
| Router retry of a stream failing before content, which can run after `dispatch` returned the stream | The same budget (`stream_policy`) | The same controls; measured for Responses, converted and native Chat |
| Request-selected retries and fallbacks | Request keys `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks`, `model_group_retry_policy`, `max_retries`, the header `x-litellm-num-retries`, and the same settings inside `router_settings_override`, which LiteLLM also fills from a key's or team's router settings | `foundry_backoff.own_retries` removes them, and only them, from the override (its other settings stay), sets `disable_fallbacks`, and counts `client_retry_controls_removed`; it runs for every Responses or Chat request on the managed route types, admitted or not (`client_retry_controls_removed_unadmitted`); startup rejects policy files that configure fallbacks or retries |
| Comma-separated `model` on Chat | `route_request` sends an `acompletion` whose model contains a comma to every listed deployment (`abatch_completion`, `abatch_completion_fastest_response`) around the wrapper's admission | Refused with 400 `unsupported_model_list` before anything is sent; counted as `rejected_unsupported_model_list` in the status' top-level `counters` |
| OpenAI client | `max_retries` | The router's own default is 0; the request key is removed |
| Same-origin redirect (307) | The HTTP client follows redirects; there is no per-route switch | **Not controlled.** A redirect answers instead of processing the request, so the second send is its first accepted one, but it can cost an extra request against RPM |
| Redirect to another origin | The same client would resend the request, and httpx drops only `Authorization`, so Azure's `api-key` would follow | **Credentials controlled, resend not.** `foundry_redirects` removes every credential header when the origin changes ([contract](litellm-contract.md#what-the-trace-disproved), finding 5); the redirect still costs a request on the target and is not admitted |
| WebSocket client | LiteLLM serves `/v1/responses`, realtime and other routes over WebSocket, around the wrapper's admission | Refused with 403 for every path before LiteLLM sees it (`foundry_websockets`) |
| WebSocket redirect | LiteLLM opens a WebSocket to Azure itself when an HTTP request starts a realtime or live session; the `websockets` library follows a redirect to any host with every header | Not followed (`foundry_websockets`); the connection fails with the redirect's status |
| aiohttp "Session is closed" resend | Raised before any bytes are written | **Not controlled**, and not a duplicate |
| Owned client's connection failure | A connect error, before the request is written, makes a fresh client | **Not controlled**, and not a duplicate |

`disable_fallbacks` is a second barrier, read from the pinned LiteLLM source:
the router treats it as a routing key (`router_attempt.ROUTING_KEYS`), so the
deployment call, and Azure, never receive it (the route tests assert that), and
a true value stops its fallback walk and its mid-stream replay
(`router_utils/fallback_event_handlers.fallbacks_disabled_for_request`). It is
not set when there is no router, because the request would then go straight to
LiteLLM's client.

The three configuration controls each end the default retries alone. Only the
retry-policy field also stops a client's positive `num_retries` (test
`test_each_router_control_alone_ends_the_default_retries`); the controller's
removal of request keys covers every other key, and the other layers cover the
routes that a request bypasses. Routes are the ones this proxy generates;
nothing else is in the router's model list. Changing the policy to give LiteLLM
a retry budget or a fallback is a startup error, because two owners would send
unadmitted requests.

Only rate-limit exceptions and 503 errors from dispatch go through
`foundry_response.decide_failure`. It chooses a typed action without waiting,
retrying or changing a reservation. Budget and iteration limits are final even
if the error also carries a local limiter marker. Router cooldowns and minute
limits come next: these attempts never reached Azure, so both charges are
released. Remaining rate-limit errors are treated as upstream throttles. A 503
is handled below. Every other failure (authentication, validation, 404, 5xx
other than a proven 503, timeouts, connection errors, cancellation, an error
inside a stream) is never resent; it settles like any failure.

**Intentional reductions.** The router used to resend 408, 409, 500, 502, 504,
529, other 5xx, read timeouts and connection errors up to twice, and to replay a
stream that failed before content. None of that is replayed now, on purpose: a
timeout or a dropped connection may have executed the request, a 5xx after
handing back may have produced output, and an operation whose outcome is unknown
cannot be repeated safely. The client sees the first failure and decides.
Recovery that used to be silent, such as a pre-content stream error in a
converted Chat stream, now surfaces as an error.

The loop in `foundry_backoff` owns dispatch, cooldown, settlement and rethrow.
Cancellation and ordinary errors bypass that decision. Complete responses are
settled immediately; once a stream is handed off, its callbacks own settlement.

Upstream 429s are classified as TPM, RPM, reduced limit, backend capacity, or
other. Three headers carry a hint: `Retry-After` (seconds, or an HTTP date),
`retry-after-ms` and `x-ms-retry-after-ms` (milliseconds), in any case and with
LiteLLM's `llm_provider-` prefix. [Unverified] Azure's own documentation names
`retry-after-ms`; the `x-ms-` spelling is also read as milliseconds because
Azure's client libraries use it. The longest valid hint wins, and a value that
is not a whole number (or a date, for `Retry-After`), or is longer than a week,
counts as no hint, so it neither hides another header nor the 429. When
several copies of one name differ, all are kept and the longest valid one wins.
A server hint sets the shared cooldown; without a hint, the cooldown is
an exponential backoff with jitter (1 to 60 seconds) driven by consecutive
hint-less 429s on that deployment. 429s that arrive while their burst's
cooldown is running share one backoff step, so six requests in flight do not
escalate it six times. The cooldown is set before the throttled attempt is
refunded, because the refund wakes the queue and must not send other requests
into the same throttle. A retried request keeps its age and its arrival number,
though not its position: another request may have become the head meanwhile. Its
cost is computed again, since the 429 may have revealed the limit. The controller
stops retrying at its deadline, after `max_retries` or when dispatch returns a
stream; LiteLLM's stream wrapper no longer replays one (see above). If the
controller runs out of wait budget after an upstream 429, the client gets Azure's
last error, with a retry time no shorter than Azure's or the proxy's own. LiteLLM's own
`enforce_model_rate_limits` check is removed from the policy, so the UTC-minute
counter no longer competes with the controller.

**Retry bound.** `max_retries` (0 to 100, default 5) limits the sends after the
first one, so a request makes six by default. Booleans, floats and strings are
rejected. It is independent of `max_wait_seconds`, which keeps its default of 180
seconds and its zero-wait meaning: whichever limit comes first ends the request.
A request keeps one counter for all of its retryable failures, so changing from a
router cooldown to an Azure 429, or from a 429 to a 503, does not start it over. A retry is counted when
the request is actually sent again, after it was admitted once more, never for a
wait that ended in a refusal. Refusals that never reached Azure (LiteLLM's router
cooldown or minute limiter) use the same counter, but are counted apart:
`retries_unsent` released their reservation and request slot, while
`retries_azure` followed a 429 or 503 that Azure answered, of which
`retries_503` counts the 503s. `retries` is the sum of the first two. With
`max_retries: 0` the first send is admitted and made as usual, and a throttle is
returned without a replay.

When the bound is reached, the final failure is handled like any other: the
shared cooldown is set from it and its reservation settled, in that order. Only
then is its error raised, without another sleep or admission, and
`retries_exhausted` counts it. The failure hook gives the client the remaining
cooldown, which already contains the longest valid hint of that error (the
error's own hint if the cooldown has passed), in the two headers this proxy
writes. It removes every other retry header by name, in any case and with
LiteLLM's prefix, because a copy of Azure's hint would contradict the computed
delay. It adds no other header. Cancellation during a wait is unchanged: the
request leaves the queue, nothing is dispatched, and the cooldown stays for
others.

**503 before a stream.** A 503 is resent only on positive evidence that Azure
rejected the request before any stream existed. Four facts must hold: LiteLLM
raised its 503 error from `dispatch` itself, so no stream had been returned;
LiteLLM recorded 503 as *the provider's own* HTTP status
(`exception_mapping_utils.provider_origin_status`, which it never sets for a
status it made up or mapped, such as a 529 reported as 503); the error is not a
mid-stream failure that LiteLLM re-labelled; and an `httpx.HTTPStatusError` for a
503 response is among its causes. The fourth fact exists because the provider's
status is not enough on its own: a Responses error event inside a 200 stream
whose `code` is all digits (`"503"`) makes LiteLLM build a 503 error from the
number, with the provider's-own-status record set. On the pinned version the
event is wrapped as a mid-stream failure and so refused by the third fact (route
test `test_a_numeric_503_inside_a_stream_error_is_never_replayed`, which covers
`status`, `status_code` and `code` in a Responses `error` event and a
`response.failed` event, converted Chat, and native Chat), but nothing but that
wrapper kept it apart from a real 503. Only a real HTTP response chains the client
library's status error. The absence of client bytes is not evidence: a timeout, a
dropped connection, a 500, 502 or 504, or an error after the first event may all
have executed. Anything else is settled and raised like any failure.

The three hints (`Retry-After`, `retry-after-ms`, `x-ms-retry-after-ms`) set the
wait as for a 429: the longest valid one, plus up to a second of jitter. Without
a hint the wait is the same bounded, jittered exponential backoff (1 to 60
seconds), one step per burst, reset by a hinted rejection or a response. A 503 is
a capacity signal for the deployment, so it sets the shared cooldown: requests
queued behind it must not be sent into an unavailable backend. It is never
classified as token or request exhaustion; it is counted as `upstream_503`, with
`retries_503` for the resends it caused. Azure answered, so the reservation's
tokens return and the request slot stays, as for a 429; whatever Azure counted
shows in later responses' headers. That Azure does not count the tokens of a
rejected 503 is an assumption, the same one made for a 429, and has not been
verified. The cooldown a 503's hint sets covers the whole deployment, so a long
hint holds every request queued behind it for as long as it says, up to the
existing one-week limit: a longer hint counts as no hint at all. A request resends after a 503 at most twice.
Those resends belong to the same `max_retries`, and a sequence mixing 429s and
503s resets neither count. Every resend waits in the queue again within the
original deadline, so the request keeps its priority and others are not
overtaken. At the last failure there is no sleep: the client gets the 503 with
its status and the computed retry hints, which replace Azure's own, as for a
429.

A request for a name the router does not serve with exactly one deployment, or
whose lookup failed, passes through without admission and is not remembered:
LiteLLM rejects an unknown model itself, and the next request repeats a failed
lookup instead of running without limits for the life of the process. It still
loses its retry and fallback controls (`own_retries` runs before the pass-through),
because the router may serve it after a failed lookup, and the router's model
list holds only the generated managed routes.

A `model` that contains a comma is never passed through. LiteLLM's
`route_request` takes it for a list of deployments and sends the request to every
one of them at once, with the client's `num_retries` and `fallbacks`, without
the admission of any. The wrapper answers 400 `unsupported_model_list` before
anything is sent, for Responses and Chat alike, counted as
`rejected_unsupported_model_list`. Send one request for each model.

If recording a 429 or 503 fails (for example the cooldown cannot be set), the
reservation is settled at once with its whole charge kept, as for any failure that
may have run, the failure is logged by name as `retry_bookkeeping_failed`, and the
client gets Azure's original error. The request is not resent.

### Settlement

A callback has to find the attempt it reports on. The call id cannot identify
it, because the client may choose it and reuse it. Each reservation therefore
has its own random token, stored in the `model_call_details` that LiteLLM hands
to the callbacks and never sends to Azure. A callback with a token settles that
attempt or nothing, so repeated, late and foreign callbacks have no effect. The
call id is only a fallback for an attempt that could not be tagged, and only
while no other live request has used it. A 429 reported late, when its retry is
already streaming, is recognized by its exception.

Whether a result is a stream is decided by whether it can be read, not by whether
it has usage: a complete response may lack it. Who counted a stream's usage is
not left to guesswork either. The server entry point wraps LiteLLM's estimator,
which is handed the stream's own request data, so that it leaves a mark there.
That function is private to LiteLLM; the version is pinned, and the proxy does
not start without it.

| Outcome | Tokens | Request slot |
| --- | --- | --- |
| Success with Azure's usage | input from admission, output from the response | kept |
| Native Chat Completions stream with LiteLLM's own count | that count; the estimator does not learn | kept |
| Response or stream without usage, whatever LiteLLM filled in | whole reservation kept; the estimator does not learn | kept |
| Upstream 429 | refunded; Azure's headers carry its own count | kept |
| Upstream 503 proven to precede any stream | refunded | kept |
| Upstream 4xx other than 429 | reduced to the input reservation | kept |
| Timeout, connection or server error | whole reservation kept, Azure may still be generating | kept |
| Client cancelled while upstream may be working | kept until usage arrives or the lease ends | kept |
| Client disconnected mid-stream | kept at the larger of the reservation and LiteLLM's partial count | kept |
| Cancelled before dispatch | refunded | refunded |

An error that never reached Azure cannot be told apart reliably from one that
did, so it is charged like a timeout. That overstates usage for one window,
which is the safe direction.

### Response outcomes

Observation only: the proxy names what each response was and changes nothing in
it. A response is never replayed, buffered, rewritten or kept, a retry decision
never reads these labels, and the charge is whatever settlement says. The
labels are counted per deployment whether or not telemetry is on (`outcome_*`,
`failure_*` and `failed_after_output` in the status route's counters) and, with
telemetry on, written as `result`, `failure` and `partial_output` beside the
settlement's own `outcome` and `source`. Each logical request has one
`Observation`, which every attempt and every late or repeated callback shares:
only the first verdict recorded counts, so a request retried after a 429 reports
its final attempt only, and a cancelled request keeps `cancelled` when its usage
arrives later.

| Label | Derived from |
| --- | --- |
| `completed` | A normal ending (`status: completed`, finish reason `stop`) with usable output |
| `tool_call` | An item that asks the client to act (`function_call`, `custom_tool_call`, `local_shell_call`, `computer_call`, `apply_patch_call`, `mcp_approval_request`, a `tool_search_call` with `execution: client`, a `shell_call` outside a hosted container) or Chat `tool_calls` (a tool outranks text). Tools the server ran (`web_search_call`, `file_search_call`, `code_interpreter_call`, `image_generation_call`, `mcp_call`, `mcp_list_tools` and every `*_output` item) are output, not requests: with text they are `completed`, alone they are `completed` as well |
| `refused` | A `refusal` content part, a Chat `refusal` or, for a converted stream, `response.refusal.delta` events seen on the way |
| `truncated` | `incomplete_details.reason` or Chat `finish_reason` of `max_output_tokens`, `max_tokens` or `length` |
| `filtered` | the reason `content_filter`, or a content-filter error that arrives after output was relayed (the filter cut the completion short; it counts as `failed_after_output` too) |
| `incomplete_other` | `status: incomplete` for any other or no reason |
| `empty` | A definitive normal ending whose every choice holds nothing usable; reasoning alone and whitespace alone count as nothing |
| `failed` | A result with `status: failed`, an exception raised by dispatch, or the failure callback of a started stream |
| `disconnected` | LiteLLM's `ClientDisconnected` marker; not a failure |
| `cancelled` | The client cancelled before a response existed, or the Responses status `cancelled` |
| `unknown` | Anything else: a missing or unfinished result, an unlisted finish reason, no choices, a contradiction, a stream whose lease expired with no report, a redacted result that nothing relayed can decide |

`unknown` is never `empty`. A converted stream that ended with no output after
output events were relayed is a contradiction, so it is `unknown` as well.

A content-filter error is `blocked_prompt` only before any output: raised by
dispatch, or reported for a stream, with nothing relayed. After output (also the
first delta of a converted Chat stream, which LiteLLM reads inside dispatch) the
model had started, so the verdict is `filtered` with `failed_after_output`. A
stream's handover alone is no proof of output: LiteLLM may open the provider's
stream on first read and deliver a prompt rejection through it.

A stream that no callback ever ends gets `unknown` when its lease expires
(`lease_expired`), through the same once-only path, so a request that already has
a result keeps it. LiteLLM reports nothing when the client leaves before the
first chunk: the proxy's `_ClientDisconnectedBeforeFirstChunk` path
(`proxy/common_request_processing.py:1547`, `:4959`) only closes the stream
(`aclose`, which logs nothing, `streaming_handler.py:815`), and the cancelled
fetch raises `CancelledError`, which the stream wrapper does not catch as an
error. Such a request is `unknown` after its lease, not `disconnected`.

Failures carry one class, taken from fields in this order: a stable code
(`code`, `type`, Azure's `innererror.code`, all lowercased and only if they look
like codes), then LiteLLM's exception class and the HTTP status, then the
causes behind the error (a timeout or a dropped connection from the HTTP
client). A mid-stream failure arrives wrapped in LiteLLM's
`MidStreamFallbackError`; the error it keeps as `original_exception` is what is
classified, so a mid-stream 429 is `throttled` and a dropped connection is
`connection`. The message is never read, because its wording changes and may hold the
prompt. The order of the rules is their registration order in
`foundry_local_proxy/foundry_response.py`:

| Class | Fields |
| --- | --- |
| `blocked_prompt` | `content_filter`, `ResponsibleAIPolicyViolation`, `content_policy_violation`, `ContentPolicyViolationError` |
| `too_large` | `context_length_exceeded`, `string_above_max_length`, HTTP 413, `ContextWindowExceededError` |
| `unsupported_tools` | HTTP 400 or 422 whose `param` begins with `tools`, `tool_choice`, `functions`, `function_call` or `parallel_tool_calls` |
| `validation` | any other 400 or 422, `invalid_request_error`, `invalid_value` and similar codes |
| `auth` | 401, 403, `AuthenticationError`, `PermissionDeniedError`, `AccessDenied` |
| `not_found` | 404, `DeploymentNotFound`, `NotFoundError` |
| `conflict` | 409 |
| `throttled` | 429, `RateLimitError`, `RouterRateLimitError`, `rate_limit_exceeded` |
| `timeout` | 408, 504, `Timeout`, an HTTP client timeout in the causes |
| `connection` | a dropped or refused connection in the causes |
| `server` | the provider's own 5xx (LiteLLM keeps it as `litellm_provider_origin_status`, which it does not set for a status it made up) or `server_error` and similar codes |
| `adapter` | a 5xx class or status that LiteLLM raised itself with no provider answer behind it: a connection it could not set up, a conversion that broke, a mid-stream wrapper with nothing behind it, and, on native Chat, an error event inside a 200 stream (LiteLLM keeps neither its code nor a provider status) |
| `other` | everything else, such as Azure's plain `BadRequest` for an unsupported tool |

Where the evidence comes from, in the pinned LiteLLM 1.113.3:

- A streamed Responses result reaches `async_log_success_event` as a
  `ResponsesAPIResponse` (`responses/streaming_iterator.py:664`), with `status`,
  `incomplete_details.reason`, `error` and typed `output` items. `response.failed`
  and `error` never arrive as events: LiteLLM raises them, and the failure
  callback's `exception` carries the mapped class, status and `body`
  (`streaming_iterator.py:345`, `:840`). The two cannot be told apart there, so
  both are `failed`.
- A converted or native Chat result is a `ModelResponse` with `choices[].finish_reason`
  and a message holding `content`, `tool_calls`, `function_call` and, for native
  Chat only, `refusal`.
- The streaming deployment hook sees every Responses event, including those under
  a converted stream, and the converted Chat chunks. A native Chat stream reaches
  it for the final chunk only (`litellm_core_utils/streaming_handler.py:2890`), so
  a missing flag is never proof of silence. The hook keeps four flags per attempt
  (text, refusal, tool, other) and nothing of what they came from. For native
  Chat the wrapper's own bookkeeping is read instead, by reference and only when
  a callback needs it: `response_uptil_now` (whether the text it relayed is
  non-empty; no copy) and `_emitted_disqualifying_content` (whether a delta
  carried a tool call, reasoning, audio, images or annotations, reported as
  `other`), `streaming_handler.py:3159`. Through the router the stream is a
  wrapper around the one that reads (`router_rust/invoke/streaming.py:947`,
  `_source_stream`), so each layer is asked. They are held weakly, and are also
  read when the final chunk reaches the hook, because the wrapper may be gone by
  the time the success callback runs. Nothing is walked or kept, and a refusal
  delta is not among them, so a native Chat stream that fails
  after only a refusal is not counted as `failed_after_output`. It runs with
  telemetry off, replacing nothing: the proxy does not implement
  `async_post_call_streaming_hook`, which would put every stream on LiteLLM's
  slow path.
- With `turn_off_message_logging` on, as the generated policy has it, the final
  object a success callback receives is redacted in the proxy path: LiteLLM
  deep-copies it and puts one constant (`redacted-by-litellm`) in every message
  field that is not `None`, in Responses `output_text` and refusal text, and in
  tool arguments, and drops audio and images
  (`litellm_core_utils/litellm_logging.py:5415`,
  `litellm_core_utils/redact_messages.py:1020`). Structure survives: item and
  part types, `finish_reason`, `status`, the tool-call list. Text does not, so
  an empty string and real text are alike. Whether it applies is read with
  LiteLLM's own `should_redact_message_logging` and, as a second check, from the
  constant itself. When it applies, the verdict never reads text: the ending
  comes from `finish_reason` or `status`, tool calls from structure, and what
  the response held from what was relayed (the hook's flags, complete for
  Responses and converted Chat, and the native wrapper's record). A
  `refusal` field that is present counts as a refusal (Chat leaves it null
  otherwise). Nothing relayed is `empty` only where the hook saw every chunk;
  for native Chat it is `unknown`, because audio and images are dropped and the
  empty string cannot be told from text. Text relayed is `completed` either way. A test runs a real native Chat stream
  with redaction on and off.
- A late failure report for an attempt already handled can carry the current
  token, because LiteLLM gives every callback of a request the same details and
  the proxy retags them per attempt. It is recognised by the error (the object
  dispatch raised, or one wrapped around it or mapped from it, through
  `__cause__` and `original_exception`) and by LiteLLM's own attempt marker
  (`current_attempt_api_call_start_time`, `litellm_logging.py:2270`), recorded
  for each attempt the controller retried. A stream's own failure callback copies
  the details when it is raised (`attempt_scoped_copy`, `litellm_logging.py:3415`)
  and carries its own marker. Pre-stream failures are logged inside the awaited
  `@client` wrapper before the error reaches the controller (`utils.py:3057`), so
  a late one needs LiteLLM to log again from a router path; the guard is there for
  that, and a report it wrongly drops would only leave the lease to end it.

Limits that follow from the evidence, all observed with loopback tests and none
changed by the proxy:

- A converted non-streamed refusal reaches Chat Completions as a message with
  empty content and no refusal text, so it reports `empty`: that is what the
  client received. The stream of the same refusal reports `refused`.
- A converted non-streamed Responses result with no output, or with status
  `failed`, becomes LiteLLM's HTTP 500 (`completion_extras/
  litellm_responses_transformation/transformation.py:1946`), reported as
  `failed` with class `server`, not `empty`.
- A refusal beside text is `refused`, text beside a tool call is `tool_call`.
- Provider correlation identifiers (`apim-request-id`, `x-request-id`,
  `x-ms-request-id`) are deliberately not recorded anywhere. There is no approved
  private diagnostic channel for them; the telemetry files are not one. Provider
  headers still reach the client as LiteLLM forwards them.

No client-visible correction was made. The two known losses above happen inside
LiteLLM's conversion before any callback runs; repairing them would mean
replacing a private function of the pinned release, which is more than a minimal
change.

### Process model

The state lives in one process. The proxy starts LiteLLM with `--num_workers 1`.
The server entry point checks every occurrence of that option, because the last
one wins, and then asks LiteLLM's own parser what it would use.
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
responses. `tests/test_admission_stress.py` covers those with random workloads,
but checks invariants (no grant against a known limit or after a deadline, no
waiter without a wakeup, no reservation left behind), not throughput.

An earlier version of this table, and the message of commit `1900ac3`, compared
against a model in which each session retried on its own and reported about
1,500 429s for the previous behaviour. That overstated the difference roughly
sixfold.

## Limitations

- Azure's enforcement algorithm is not published in detail; this is a model.
- A same-origin redirect (307) and the HTTP client's recovery from a connection
  failure resend without a separate admission. Neither can be switched off per
  route; neither creates a second accepted inference request, but a redirect
  can cost an extra request against RPM. A redirect to another origin is
  resent without any credential header, so it fails there instead of leaking a
  key. The router's own retries and
  fallbacks no longer exist for these routes. Conversely, a Chat concurrency
  refusal inside the router can consume a local request slot and trigger
  Azure-style backoff without an upstream send.
- Not resending a timeout, a 500, 502, 504, a connection error or a stream error
  turns failures that LiteLLM used to hide into errors the client sees. That
  is deliberate (see the intentional reductions) and only a 503 proven to precede
  a stream is recovered.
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
- Usage above its reservation is only known when a response settles. The window
  can then exceed the TPM, and the next requests wait for it to drain.
- Backfill relies on the likely output of running requests, with every total up
  to it taken as equally likely. A request that produces more can still delay
  the head by the time its output takes to leave the window.
- No wait is guaranteed under an arbitrary backlog. A large request that became
  the head is not overtaken, but reaching the head takes as long as the work
  ranked before it.
- Counting a very large body still holds the interpreter lock for short moments,
  and a scheduling pass for a few milliseconds at thousands of requests per
  minute. Both delay every deployment, since they share one event loop.
