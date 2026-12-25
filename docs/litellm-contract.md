# LiteLLM integration contract

This is the evidence. For the concepts, read [just enough LiteLLM](litellm-primer.md) first;
it also lists [where this project hooks in](litellm-primer.md#where-this-project-hooks-in).

**Decision: the controller is the only retry owner for managed Responses and
Chat routes.** Dispatch returning a stream was not the last point at which
LiteLLM could resend inference, and a zero router default is not a ceiling, so
the router's retries, its stream replay and request-selected fallbacks are
switched off or removed, each by a control that a test proves alone. The
controller resends a 429 and a 503 proven to precede any stream, nothing else.
A successful client result is still not proof that its usage was settled. The
observations below record what the pinned release did and how each layer is
controlled now. Transport-level resends (a redirect, session and connection
recovery) are limits, not features.

## Scope and evidence

- **Source:** LiteLLM and litellm-proxy 1.113.3, upstream tag
  [v1.113.3](https://github.com/BerriAI/litellm/tree/v1.113.3/litellm)
  (`a6bac0cd`). Compared installed Python router, request processing, stream and
  transport modules with the tag. Rust references below are to the tag, not a
  reproducible-build verification of the installed binary. The [lock](../uv.lock)
  also selects openai 3.65.0, httpx 0.29.0, httpcore 1.0.9, aiohttp 3.14.5,
  FastAPI 0.165.2 and Starlette 1.10.0. Observations used Python 3.15.3.
- **Measured:** [route tests](../tests/test_foundry_routes.py) exercise real
  in-process endpoints, generated entries, router, adapter and callbacks. Only
  synthetic traffic goes to a private loopback server. The fixture substitutes
  authentication, supplies synthetic endpoint settings, skips router sleeps and
  uses a fake admission clock. No production startup, real proxy key, network
  latency claim or billing assumption. The [direct control](../tests/test_foundry_backoff.py)
  also replaces the transport to separate the Responses adapter from the router.
- **Local configuration, not field behavior:** the key-free snapshot generated
  Responses routes with both limits. The installed provider registration used
  Responses, matching [provider generation](../foundry_local_proxy/proxy.py). Converted and
  native Chat are separate compatibility controls, not evidence of Copilot usage.
  No usable recorded workload was available. Actual Copilot retries, Azure
  charging, connection reuse, cancellation at the provider and event frequencies
  remain unknown. For field comparison use only [local aggregates](admission-control.md#interpreting-telemetry):
  compare route, effort, usage source, reasoning as a subset of output, pressure,
  retries and missing samples. Never infer socket sends from dispatch telemetry.

## Execution map

```text
Copilot or compatible client
  -> Python proxy: validation, authentication, logging object, disconnect watcher
  -> wrapped route_request: measure -> queue -> admit -> tag -> dispatch
       -> LiteLLM router: pre-checks, selection, health, retry budget
            -> PythonHost.invoke: aresponses or acompletion
                 -> Azure adapter (possibly convert Chat to Responses)
                      -> transport -> upstream request
       <- complete object: settle, observe headers, wake waiters
       <- stream: mark streaming, observe headers, return iterator
            -> wrapper read-ahead / recovery -> first client body -> terminal event
            -> asynchronous callbacks -> settle if reservation still eligible
```

Arrows describe ownership, not a total event order. A callback can arrive after
the last client body, a body may contain only lifecycle metadata, and one
iterator can wrap several upstream streams. The test trace distinguishes
`request`, `admitted`, `router`, `adapter:*`, `send:*`, `router:wait`, `handoff`,
`callback:*`, `settled`, `client:first-body` and `client:end`. `send` means the
loopback server received a request body, not a connection attempt. `handoff`
means the dispatch result returned to the controller, not client delivery.

## Boundaries and decisions

Paths in the source column are relative to the tagged `litellm` package.

| Boundary | Evidence and decision | Source or executable check |
| --- | --- | --- |
| Startup and precedence | The launcher selects the Python gateway, one worker and a temporary configuration. This does **not** disable the Rust router core. The proxy loader filters router keys. The tests check that the shipped keys are accepted and use asynchronous-only router settings. Keep configuration generation local. | [Launcher](../foundry_local_proxy/proxy.py), [entry point](../foundry_local_proxy/foundry_proxy_server.py), `proxy/proxy_server.py:7528`, `router.py:_core_class` |
| Admission | Only `aresponses` and `acompletion` with a uniquely resolved deployment are admitted. Unknown routes pass through; a failed lookup is not cached. Local caps lower snapshot limits. Keep queue, estimation, budgets, fairness and 429 and proven 503 scheduling in the controller. Generic pre-checks remain enabled, not the optional `enforce_model_rate_limits` limiter. | [Policy](../foundry_local_proxy/data/litellm.policy.yaml), [route generation](../foundry_local_proxy/foundry_deployments.py), [wrapper](../foundry_local_proxy/foundry_backoff.py), `RouteLimitTests` |
| Selection and health | One entry per alias, no configured fallback chain. The observed router used `simple-shuffle`, five-second cooldown and no response cache. A single 401 made the immediate second call return a local 429 without another send or token charge under zero wait. Do not treat this as an upstream throttle. The single-deployment 1,000-failure rule is not universal. | `rust/crates/router-core/src/health.rs:is_cooldown_required`, `ratio_cools`, `LifecycleTests.test_authentication_cooldown_does_not_send_or_charge_the_next_call` |
| Retry precedence | Request `num_retries` overrides the route's and the router's budget in both directions, except that a `retry_policy` field replaces the budget for its error class unless the request sets zero. Measured for unary calls and streams: the route's budget, the router's and the policy each end the default retries alone; only the policy also stops a positive request budget. A group policy can supersede global policy. A 403 mapped to a generic adapter error in the direct control; a status alone does not determine retry eligibility. **Decision:** all three are zero, and the controller pins the request's budget to zero and removes the request's fallback and override keys, admitted or not. Do not rely on the default alone. | `rust/crates/router-core/src/call.rs:1082`, `retry.rs:retries_for`, `should_retry`, `router_rust/invoke/shaping.py:stamp_deployment_num_retries`, `proxy/route_llm_request.py:per_request_router_settings`, `test_each_router_control_alone_ends_the_default_retries` |
| Timeouts | Admission's 180-second default bounds waiting for dispatch, not total execution. With deployment timeout 2.5, request timeout 8 and stream timeout 4 seconds, the Responses adapter received timeout 8 complete / 4 streaming; Chat received 8 and a separate stream timeout of 4. Neither field reached the upstream body. A stalled read returned 408 after up to three sends under the former policy, one now. Do not equate the router's observed 6,000-second timeout attribute with a wire deadline. | `router_rust/invoke/shaping.py:_set_timeouts`, `LifecycleTests.test_timeout_precedence_at_adapter_boundary`, `ProxyContractTests` |
| Transport and caching | Delegate connection management. The default transport selector chose aiohttp; HTTP (Hypertext Transfer Protocol) version 2 or explicit settings can change it. Async handlers are cached by provider and parameters. Two identical prompts caused two admissions, sends and settlements. A client cache is not an answer cache. See [transport controls](../tests/test_adapter_transport.py) for distinct connection, write and pool failures. | `llms/custom_httpx/http_handler.py:should_use_aiohttp_transport`, `get_async_httpx_client`, `LifecycleTests.test_repeated_prompts_preserve_controls_without_caching` |
| Translation | Responses preserved `store: false`, reasoning effort and output limit. Converted Chat mapped `reasoning_effort` and `max_completion_tokens` to `reasoning.effort` and `max_output_tokens`. Native Chat preserved the Chat limit. Leave translation to LiteLLM; validate output separately from usage. | `LifecycleTests`, [terminal results](admission-control.md#adapter-evidence-litellm-11133) |
| Cancellation | With `cancel_on_disconnect`, an injected disconnect after receipt but before headers produced 499 and one abandoned charge. Cancelling during a router wait stopped the resend. Cancellation before dispatch releases local work; after dispatch a late usage callback or lease expiry can retire the reservation. Cancelling a direct iterator is not equivalent to a proxy disconnect. | `proxy/common_request_processing.py:4134`, `LifecycleTests`, `SettlementTests`, [admission](../foundry_local_proxy/foundry_admission.py) |
| Callbacks and state | Keep per-attempt tags, not client call identifiers, authoritative. The complete result settles synchronously; streamed callbacks can settle only a live streaming or abandoned attempt. Missing usage retains capacity. The private estimate marker distinguishes inferred counts from provider usage. Preserve continuation accounting by decoded upstream response identifier, not a client-facing nonce. | `responses/streaming_iterator.py:_estimate_usage_safely`, `AttemptIdentityTests`, `GeneratedRouteTests`, `SettlementTests` |
| Background work and privacy | LiteLLM schedules logging and stream cleanup independently of the client. A completed request does not imply callbacks have drained. The server stops the optional writer in `finally`, and on SIGTERM before the process ends. Keep body logging off; reports contain fixed scenario labels, counts, status and event categories, not request content or secrets. Synthetic failures still generate diagnostics on standard error. | `proxy/common_request_processing.py:5625`, `router_rust/invoke/streaming.py:_record_in_background`, [writer](../foundry_local_proxy/telemetry_writer.py) |

## Azure API versions

The pinned adapter sends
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

## What the trace disproved

Items 1 to 4 describe the router's former policy (budget two). The *Resolution*
line of each says what the shipped settings do now; the former behavior is
still reproduced in [route tests](../tests/test_foundry_routes.py) as the
"former policy" so that a pin change cannot silently bring it back.

1. **A handoff is not a replay barrier.** In `early`, send a created event then
   an error without text, followed by a healthy stream on the next send. The
   Responses trace showed `send:200 → handoff → callback:failure → settled →
   router:wait → adapter:aresponses → send:200 → client:first-body`. The recovered
   success reported 25 input and 7 output tokens but the earlier settlement kept
   4,098 reserved. Both Chat routes recovered before handoff and charged 32. With
   zero router retries all three sent once. In `partial`, delivering text before
   the error prevented replay in the tested Responses and converted Chat cases.
   `router_rust/invoke/streaming.py:_responses_stream_retries` checks held output,
   tool-call state and error type, not the controller's handoff flag.
   *Resolution:* the stream's retry budget is the same one, so the route,
   router and policy settings and the request's pinned zero give one send on all
   three routes (Responses: a failed event in a 200 stream; Chat: 500).
2. **Zero is only a default.** With a 503 then success, a request specifying
   `num_retries: 1` caused two sends even under the zero-default control on all
   routes. Conversely, request zero stopped recovery under the former policy.
   No retry parameter was forwarded in the tested upstream bodies.
   *Resolution:* the retry policy's default field is zero, which a positive
   request budget cannot beat, and the controller sets the request budget to
   zero anyway, also against the `x-litellm-num-retries` header.
3. **Hint units matter.** With `Retry-After: 3` the router scheduled at least
   three seconds before retrying 503. With only `retry-after-ms: 3000` it
   scheduled less. This measures requested sleep, not elapsed time. The Rust
   retry code caps honored provider delays at 60 seconds. A scheduled wait is
   not itself proof of another send. See [status and usage evidence](admission-control.md#adapter-evidence-litellm-11133).
   *Resolution:* the router no longer waits or resends a 503. The controller
   reads all three hint headers, longest valid first.

4. **No configured fallback does not mean no fallback.** In the authenticated
   [lifespan probe](../tests/adapter_runtime.py), first send a successful stream.
   Then request `num_retries: 0` and a `fallbacks` mapping from the original alias
   to a second generated alias. Inject 500 on the primary. The second request
   returned 200 after sending to both aliases. Across both requests the primary
   had two admissions, the backup none. The backup's capacity was not checked
   by the controller. This used the synthetic master-key path, not a claim about
   what Copilot sends or all proxy access modes. *Resolution:* the controller
   removes `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks`,
   `model_group_retry_policy` and `max_retries` from a managed request, and the
   retry and fallback settings (only those) from its `router_settings_override`,
   so the same request sends once and the backup is never
   admitted. `user_config` and `api_base` in a body are refused by LiteLLM's own
   request check, and the policy file may not configure fallbacks.
5. **Adapter calls are not wire counts.** With either router budget a same-origin
   307 followed by 200 produced two received request bodies for one adapter call
   on each route. Separately, an owned Responses handler recovered a simulated
   `ConnectError` with a fresh client, then closed it. The caller-owned control
   did not. Two transport attempts do **not** establish two accepted requests.
   *Resolution:* not controlled. No per-route setting exists: the HTTP handler
   follows redirects by default, the "Session is closed" resend happens before
   any bytes are written (`aiohttp_transport.py:handle_async_request`) and the
   owned-client recovery follows a connect error, which precedes the write
   (`http_handler.py:AsyncHTTPHandler.post`). A redirect answers instead of
   processing, so only its target runs the inference. Documented as a limit; the
   probe keeps reporting the two bodies. Monkeypatching LiteLLM would trade this
   for a worse risk.

   *Credentials on a redirect (controlled):* the same follow-redirects default
   also meant that a 3xx `Location` on **another origin** received the request's
   headers. httpx removes only `Authorization` there, so Azure's `api-key`
   (generated routes read `AZURE_API_KEY`) would have been sent to that host.
   Following redirects cannot be turned off (no setting, and replacing the client
   would change transport selection and pooling), so
   [`foundry_redirects`](../foundry_local_proxy/foundry_redirects.py) wraps the one httpx
   method that computes a redirect's headers, `BaseClient._redirect_headers`, and
   on any change of scheme, host or port also drops `api-key`, `Authorization`
   (also on an http to https upgrade, which httpx exempts), `x-api-key` and
   `Ocp-Apim-Subscription-Key`, case-insensitively. A same-origin redirect is
   unchanged. The entry point installs it before serving and exits if httpx's
   method is missing, has another signature, is overridden by a client class, or
   a probe redirect still carries a key. The method is private; the pin is the
   reason that is acceptable, and the checks are the upgrade gate. Native Chat
   goes through the OpenAI client, whose bearer token httpx already removed;
   the wrapper covers it as well, since that client is an httpx client.
6. **Local concurrency can resemble an Azure throttle.** With one explicit
   router slot, zero controller wait and a Chat stream held before its terminal
   usage, a competing call was admitted but returned 429 before the adapter.
   Both Chat variants incremented `upstream_429_other`. `MaxParallelRequestsLimit`
   raises `CONCURRENT_REQUESTS`; the [classifier](../foundry_local_proxy/foundry_response.py)
   does not recognize that as local. The controller refunds tokens but retains a
   request charge and applies backoff. Responses let the second call through.
   The deliberate one-slot override is not a claim that the shipped limits bind.

7. **A comma in `model` fans out around the wrapper.** `route_request`
   sends an `acompletion` whose model contains a comma to every listed
   deployment (`abatch_completion`, or `abatch_completion_fastest_response` when
   `fastest_response` is set) before any router lookup of a single group, so no
   admission applies and the client's `num_retries` and `fallbacks` stay intact.
   The wrapper refuses such a name with 400 `unsupported_model_list` before
   `dispatch`; a failed single-route lookup is the other way into its
   pass-through, and that branch also removes the retry controls. The route tests
   post a list on Responses and Chat and count zero sends.
8. **A 503 number in a stream is not an HTTP 503.** A Responses error event
   (or `response.failed`) whose `code` is all digits, such as `"503"`, makes
   LiteLLM build a 503 error and record 503 as the provider's own status
   (`status` and `status_code` fields in the event are ignored). The Responses
   route returns the event inside the 200 stream, converted Chat raises it
   wrapped as a mid-stream failure, and native Chat raises a connection error, so
   nothing is resent on this pin, but the status alone looked identical to a
   real answer (route test `test_a_numeric_503_inside_a_stream_error_is_never_replayed`). A 503 is therefore proven only when an `httpx.HTTPStatusError`
   for a 503 response is among its causes, which every real pre-stream 503 has on
   all three routes.
9. **`disable_fallbacks` is a router-only key.** The deployment call never sends it.
   See [Retries](admission-control.md#retries) for what it stops and when it is set.

**Release condition for retry work (met for these routes at this pin):** the
controller is the sole inference retry owner. Before enabling another retry
class, demonstrate that request overrides, deployment settings, fallback,
redirects, conversion failures and pre-content recovery cannot create unadmitted
sends. Require no replay after handoff, admission against each actual target, no
Azure charge for an unsent local refusal, and correct accounting for late usage.
Separate proven connection failures from ambiguous delivery. If a mechanism
cannot be controlled, keep that path ineligible. The controls above satisfy this
for the router's retries, stream replay and request-selected fallbacks, and the
only 503 resend needs positive evidence. A same-origin redirect and the two connection
recoveries remain uncontrolled, with the reasons given in finding 5, and a pin
change must re-check them. A redirect to another origin never carries a
credential header (finding 5, `tests.test_foundry_redirects`). The probes document what the former policy did
without asserting that a defect must remain.

## Coverage matrix

**Verified** means observed in the named offline control, not certified for
other providers, versions or configurations. **Source** describes code paths;
**not applicable** describes an absent feature of this configuration. The first
three columns of the trace to compare are admissions, adapter calls and sends.

| Area | Evidence, owner and limit |
| --- | --- |
| Configuration | **Verified:** [runtime](../tests/adapter_runtime.py) loads the generated file with the real proxy loader, synthetic key and temporary home. See precedence below. The exact Rust build is unverified. |
| Lifecycle | **Verified:** startup → authenticated streaming request → one received body → one successful settlement → fallback control → lifespan exit → event-loop shutdown. Not a live server restart test. |
| Redirect credentials | **Verified:** [tests](../tests/test_foundry_redirects.py) send a 307 from one loopback origin to a second port on all three routes through the real adapter. The second server received no credential header name (names only are compared, never values); the unguarded control shows the pinned httpx would have sent `api-key`; a same-origin 307 still carried it. Unit tests cover case, port, scheme and http to https. Startup and `adapter_runtime` call `foundry_redirects.install()`, which raises if httpx changed. Other redirect behavior is unchanged. |
| Retry and fallback | **Verified:** [probe](../tests/adapter_probe.py) rows with `former_router_policy` true reproduce the router's own retries; with it false, each of `deployment`, `group`, `client`, `override` and every status row sends once per admission, except `unavailable` (three admissions) and `throttle`. A route or group setting is overridden by the controller's request budget of zero; startup rejects configured fallbacks. `redirect` still crossed the transport boundary twice. [Runtime](../tests/adapter_runtime.py) loads the generated file and checks the effective budgets, no fallbacks and no send to a second target. See findings 1–5. |
| Timeouts | **Verified:** [deadline tests](../tests/test_adapter_transport.py) saw 408 after one stalled send with `total_timeout`, but 400 and no admission for that option on a stream. An idle read after content failed inside a 200 stream, without replay. |
| Pooling | **Verified:** injected connect, write, read and pool timeouts and remote protocol errors did not resend in the direct Responses control. A single-slot httpx pool timed out while held, reused a released socket and replaced it after orderly server close. Not a measurement of aiohttp under provider load. |
| Cancellation | **Verified:** counting, queue, pre-dispatch refund, post-send abandonment and cancellation during backoff have separate tests. [Real app disconnect](../tests/test_adapter_concurrency.py) after first body retained the charge on all routes, freed the slot and allowed the next call. Remote cancellation remains unknown. |
| Rate limits | **Verified:** a short 429 then success took two admissions; the over-budget case took one. The independent Chat slot behaves as in finding 6. **Not applicable:** optional minute limiter, external shared counters and per-user quota configuration are absent here. Registered hooks alone do not prove enforcement. |
| Router health | **Verified:** 401 temporarily blocked selection; a shortened one-second cooldown recovered. With zero router retries, four successive 500s on a single alias still allowed a fifth successful call. **Source:** `health.rs:cooldown_rule` considers status, policy and group shape, not a universal three-failure cutoff. |
| Protocol | **Verified:** [protocol tests](../tests/test_adapter_protocol.py) preserve function-call identity, tool results, strict schema and inline image detail across the applicable routes. No external image fetch or tool execution. |
| Request parameters | **Verified:** Chat schema becomes `text.format` on conversion; native Chat retains `response_format`. `store`, reasoning effort, limits and prompt cache key are covered individually. Timeout and router retry controls are not upstream body fields in the tested cases. Not every provider parameter was exercised. |
| Conversation | **Verified:** a returned Responses identifier round-tripped to the upstream identifier and known prior context. Earlier instructions were not copied. Chat history was supplied explicitly. Provider-side persistence is unverified. |
| Streaming | **Verified:** [route tests](../tests/test_foundry_routes.py) distinguish read-ahead, first body, terminal event and callbacks. No replay after tested visible text or tool arguments. Empty, filtered, incomplete and refusal paths do not all yield usable client output. |
| Usage | **Verified:** 25 input including 10 cached and 7 output including 4 reasoning cost 32 locally on six route/stream combinations. Missing, estimated, interrupted and reported usage remain distinct. Provider billing is unverified. |
| Errors | **Verified:** with the former policy 408, 409, 502 and 504 were resent by the router and 422 was not; under the shipped settings none is resent (one send each), and a 529, which LiteLLM reports as 503, is not resent either. A 503 is resent only when LiteLLM recorded it as the provider's own status and no stream existed. Provider retry hints used `llm_provider-` headers; the failure hook replaces them with the controller's for a 429 and for such a 503. Error events after headers can leave status 200. |
| Outcomes | **Verified:** [route tests](../tests/test_foundry_routes.py) name 30 terminal-state combinations across Responses, converted and native Chat, streamed and not, plus 14 upstream failure statuses and codes on every route, each with one counted result; the same scenarios with observation off and on gave the same client status, body and charge. What the hooks and callbacks can see, redaction, and the known losses are in [Response outcomes](admission-control.md#response-outcomes). |
| Callbacks | **Verified:** [identity tests](../tests/test_foundry_backoff.py) compete terminal callbacks in both orders; duplicate, foreign, late and shared-identifier events cannot retire a different tagged attempt. The first eligible settlement wins, which can lose later usage in finding 1. A success callback can also signal disconnect. |
| Cache and state | **Verified:** [transport tests](../tests/test_adapter_transport.py) use a private clock for client reuse, parameter separation, expiry and deferred closure. Repeated prompts still sent twice. **Source:** local route and continuation caches have different lifetimes; see below. |
| Diagnostics | **Verified:** no synthetic input or authentication marker in captured default runtime output on success and recovered fallback. [Telemetry tests](../tests/test_telemetry_writer.py) exercise rotation and loss. This does not certify debug logs, arbitrary exception messages or other sinks. |
| Background work | **Verified:** four original tasks survived lifespan exit, none was cancelling, and the isolated runner cancelled all four. No surviving process was required. See shutdown below. |
| Performance | **Measured:** two warmed local runs below. Not an isolated machine, a regression comparison or a service-level guarantee. |
| Field comparison | **Unverified:** local provider configuration matches Responses; no attributable telemetry segments were available. No paid calls. A user-run comparison needs a private home and port, verified headroom, one synthetic baseline and at most two sequential higher-effort requests without tools. Stop at pressure, retries, errors or uncertainty. |

### Effective settings and state

- [Generation](../foundry_local_proxy/foundry_deployments.py) requires a matching snapshot;
  older than 24 hours warns, ineligible entries are omitted. Local caps can only
  lower a reported limit. Per-deployment values override admission defaults.
  Generated parameters reference child environment variables, not literal keys.
  The launcher passes through other environment settings, forces the Python
  gateway and rejects multiple workers. The probe uses a clean environment, not
  the shell or package state of a running proxy.
- The [policy](../foundry_local_proxy/data/litellm.policy.yaml) installs the controller, retains unsupported
  parameters for validation (`drop_params: false`), disables message logging and
  enables disconnect handling. Runtime: pre-call checks on, `num_retries: 0`,
  every route `num_retries: 0`, `retry_policy` zero for rate limits, 503 and the
  default, `allowed_fails: 3`, cooldown 5 seconds, no background health routing,
  weighted failover or mid-stream continuation. `max_fallbacks: 5`
  is a chain budget, not a list of targets. Model info refresh interval 300 seconds
  is a setting, not proof that a periodic fetch occurred.
- `router_rust/invoke/shaping.py` resolves normal timeout from request, service
  tier, deployment, process, router and default parameters; stream-specific
  request, tier, deployment, router, process and defaults are checked separately.
  Observed router timeout 6,000 seconds, stream timeout unset. Admission wait
  and reservation lease default to 180 and 1,800 seconds, respectively. See
  [admission settings](../foundry_local_proxy/foundry_admission.py) for queue and estimate
  controls. A request explicitly setting zero retries suppressed a deployment
  retry in the tested 500 case; group `DefaultRetries` and matching error fields
  must be checked separately (`retry.rs:retries_for`). The policy file may not
  set any of them: `load_policy` rejects fallbacks, a nonzero `num_retries`, a
  nonzero retry policy, a group retry policy and mid-stream continuation.
- `router_rust/steps/precall.py` supplies token, context and parameter facts for
  selection. `router_rust/invoke/slots.py` separately caches a per-deployment
  concurrency limit: explicit limit, requests per minute, six per thousand tokens
  per minute (floor, minimum one), then global default. No wait in that slot.
- `DISABLE_AIOHTTP_TRANSPORT` switched the selector off when true and back on
  when false. Explicit transport and `LITELLM_HTTP2` can change selection too.
  `get_async_httpx_client` keys by parameters and provider, scoped to the event
  loop by `caching/llm_caching_handler.py`. Handler lifetime is 3,600 seconds;
  eviction queues owned clients for idle cleanup after a 900-second grace period
  (shortened in the test). This is not a socket lifetime. Caller-owned clients
  are not closed on eviction. No response cache or database in this fixture.
- The controller caches a successful unique route lookup for its lifetime, not
  a failed lookup. Its [estimator](../foundry_local_proxy/foundry_estimate.py) keeps calibration
  per deployment but remembers up to 1,024 decoded response identifiers in one
  least-recently-used table. A new process does not inherit that history, local
  cooldowns, reservations or router slots. It can still consume the same Azure quota.

### Shutdown and diagnostics

`proxy/utils.py:2557` starts daily reporting and hanging-request checks when
those alert types are selected, plus the independent model deprecation email
poller. `proxy/proxy_server.py:2147` starts the adaptive router flusher. Each
schedules a task without retaining a shutdown handle. A quarter second after
lifespan exit the same four task objects were sleeping. The email and adaptive
loops poll every 30 and 10 seconds; without a database they cannot perform those
writes. Scheduling a report is not evidence of delivery. The shared session
closed and the telemetry startup task did not persist. Large-body preparation
can also leave the controller's single bounded wake timer until its deadline.
The isolated `asyncio.run` shutdown cancelled pending tasks. **Do not assume
lifespan exit cleans a reused event loop**, or cancel unrelated worker tasks.

Admission events go to standard error at warning level by default. The opt-in
local writer (`FOUNDRY_TELEMETRY=1`) queues 1,024 records, rotates at 8 mebibytes,
retains 14 days by default and can drop events. Its stop wait is bounded.
LiteLLM's separate `proxy/telemetry/runtime.py` returns without a database or
endpoint; its settings check the disabled veto, pinned groups and stored consent,
defaulting to off. The isolated probe blocks non-loopback Python socket connects
and name resolution. This is not a guarantee about every third-party integration.

### Local workload

`uv run --offline --locked python -m tests.adapter_runtime --benchmark` runs
three warmups and twelve sequential timings per cell, then three separate Python
allocation traces. The full path is an authenticated, non-streamed Responses
request to a synthetic loopback server; the input repeats `one two `. Counting
uses the controller's bundled tokenizer and 32-kibibyte offload threshold.
Serialization measures only standard-library encoding, not all proxy conversions.
Ranges below cover two fresh processes, not percentiles.

| Input bytes | Median count (milliseconds) | Median serialization (milliseconds) | Median full path (milliseconds) | Median full-path peak traced bytes |
| --- | --- | --- | --- | --- |
| 1,024 | 0.06–0.08 | 0.02–0.03 | 14.36–14.73 | 366,713–367,774 |
| 65,536 | 1.70–1.71 | 0.06–0.07 | 15.92–15.98 | 1,020,358–1,020,375 |

Full-path mean process time was 15.62–16.93 milliseconds per exchange including
fixture work. The one-millisecond heartbeat saw up to 17.10 milliseconds of
lateness, but even serialization saw 15.47. Timer granularity and shared load
prevent attributing that delay to the proxy. Traced memory excludes native
allocations; component timings are not additive.

## Upgrade gate

Use the same test code and synthetic fixtures in two isolated checkouts with
separate locked environments. Run the old pin first, then the candidate. Use
new private report paths outside version control. In PowerShell:

```powershell
$baseline = Join-Path $env:TEMP 'adapter-baseline.json'
$candidate = Join-Path $env:TEMP 'adapter-candidate.json'
# In the baseline checkout:
uv run --offline --locked python -m tests.adapter_probe $baseline
# In the candidate checkout:
uv run --offline --locked python -m tests.adapter_probe $candidate --compare $baseline
```

The [probe](../tests/adapter_probe.py) runs 100 isolated exchanges. A failed
probe is not a comparison. Exit 2 after writing a candidate report means
observations changed; review improvements too. Compare versions and inspect
raw event order manually: the comparison excludes package versions and the
interleaving of independent trace events, but includes callback sequences,
sends after boundaries, usage, charge, status and hint handling. No drift is
not a safety certification. Never commit private reports.

The redirect guard wraps a private httpx method, so every httpx upgrade must
also pass `uv run --offline --locked pytest tests/test_foundry_redirects.py` and
`foundry_redirects.install()` (the unit tests refuse a changed or missing method
and a client class that bypasses it). Check by reading `httpx/_client.py` that
`_build_redirect_request` still calls `_redirect_headers` and that no other
code path builds a redirect request. LiteLLM's `follow_redirects` default and
the aiohttp transport's `allow_redirects=False` should be rechecked the same way.

WebSockets have their own control,
[`foundry_websockets`](../foundry_local_proxy/foundry_websockets.py). It refuses every
WebSocket client, and stops the `websockets` library from following redirects on
the connections LiteLLM opens itself for realtime and live sessions. Every
LiteLLM or websockets upgrade must pass
`uv run --offline --locked pytest tests/test_foundry_websockets.py`, which starts
the real entry point. Also check that LiteLLM still opens these connections with
`websockets.connect`, and that its Rust WebSocket client
(`rust_bridge/responses/websocket.py`) is still used only by the refused
Responses WebSocket route: the redirect control does not cover it.

Run `uv run --offline --locked python -m tests.adapter_runtime` separately for
both pins. Compare effective settings, callback names, fallback targets versus
admissions, and task names at shutdown, not just exit codes. Authentication,
startup and global cache changes require process isolation. Protocol, transport
and concurrency regressions run as ordinary tests, not baseline rows: they
check invariants rather than preserving observed defects.

Run the [contract skill's full pin checks](../.agents/skills/verify-proxy-contract/SKILL.md),
including stress, simulation and counting. Review changed upstream symbols in
the table, test real generated routes and synthetic failures, and check the
normal repository suite, lint and both type-check platforms. Reject unexplained
changes. Update evidence and safety tests together. No live service, account,
provider file or shared proxy is needed for this gate.
