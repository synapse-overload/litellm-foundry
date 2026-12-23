---
name: verify-proxy-contract
description: Verify the local proxy's assumptions about the pinned LiteLLM Azure adapter when changing the dependency pin, request wrapper, streamed callbacks, or admission accounting.
---

# Verify the proxy contract

Start with the assumption the change touches, in `foundry_local_proxy/foundry_backoff.py`
or `docs/admission-control.md`, and state it as an observable outcome, such as
"a converted Chat stream's rate-limit headers reach the budget before its first
byte" or "a stream that ends without usage keeps its reservation". Then choose
evidence at the boundary where that assumption could break:

| Claim | Smallest useful check from the repository root |
| --- | --- |
| The Responses adapter exposes stream headers, and its callback settles reported usage | `uv run --locked pytest tests/test_foundry_backoff.py::AzureAdapterContractTests` |
| The generated routes (Responses, Chat converted to Responses, native Chat) report Azure's headers, settle their own usage under a shared call id, and tell Azure's usage from LiteLLM's estimate | `uv run --locked pytest tests/test_foundry_routes.py` |
| Tool history, usage details, transport ownership, slot release and disconnect recovery | `uv run --offline --locked pytest tests/test_adapter_protocol.py tests/test_adapter_transport.py tests/test_adapter_concurrency.py` |
| Effective retry settings, request-selected fallbacks and retries versus admissions, and shutdown, with synthetic configuration | `uv run --offline --locked python -m tests.adapter_runtime` in its own process (`tests.test_adapter_runtime` runs it and checks the settings); review targets versus admissions and surviving tasks, not just the exit code |
| A cancellation, retry, refusal, late header or callback changes local state correctly | The matching case in `tests.test_foundry_backoff`, `tests.test_foundry_admission` or `tests.test_foundry_budget`, with the fake clock |
| A scheduling change keeps its invariants and its throughput | `uv run --locked pytest tests/test_admission_stress.py tests/test_admission_simulation.py` |
| Large bodies are counted off the event loop, within the queue's limits | `uv run --locked pytest tests/test_foundry_counting.py` |
| A redirect to another origin never carries `api-key`, `Authorization`, `x-api-key` or `Ocp-Apim-Subscription-Key`, and a same-origin one still does | `uv run --locked pytest tests/test_foundry_redirects.py` |

For a pin change, follow the [integration contract](../../../docs/litellm-contract.md#upgrade-gate).
Run `uv run --offline --locked python -m tests.adapter_probe BASELINE` on the old
lock, then the same command with `CANDIDATE --compare BASELINE` on the new lock.
Use new private output paths. Review every difference, including improvements;
unchanged known defects are not proof that expanding retries is safe. Distinguish
handoff, first client body and first generated delta when checking stream replay.
The controller is the only retry owner: a changed row that shows a second send
under one admission, or a send to a second target, means a LiteLLM retry layer
came back and must be controlled before the pin changes.

Run all of the above even if the unit tests pass, and check the
LiteLLM internals the proxy depends on. A changelog will not announce changes
to them:

- `common_request_processing.route_request`, which the server entry point wraps.
- httpx's `BaseClient._redirect_headers` (private; `foundry_redirects` wraps it
  so a cross-origin redirect drops Azure's key), `_build_redirect_request`
  calling it, and LiteLLM's `follow_redirects=True` default. `install()` and
  `tests.test_foundry_redirects` must pass after every httpx or LiteLLM bump.
- `responses.streaming_iterator._estimate_usage_safely` and the `request_data`
  it receives; the entry point wraps it to mark usage LiteLLM estimated.
- The stream attributes `_source_stream`, `completion_stream` and
  `streaming_response`, which `upstream_headers` walks to find Azure's headers.
- `model_call_details`, which carries each attempt's token to the callbacks.
- `exception_mapping_utils.provider_origin_status`, which is the only evidence
  that a 503 was Azure's own answer; `foundry_response.rejected_before_stream`
  reads it.
- The retry budget order (request, route, router, then `retry_policy`) and the
  request keys in `foundry_backoff.RETRY_CONTROL_KEYS`.
- `ProxyException.to_dict` and the proxy's exception handler, which put the
  refusal code into `error.code`.

Keep the pinned adapter and its callbacks real and fake only the HTTP exchange,
with `httpx.MockTransport` or a loopback server as in
`tests/test_foundry_routes.py`. A mocked `route_request` or a callback called by
hand cannot verify the contract. Use synthetic requests and credentials, never
saved provider settings, Azure CLI or billable inference, and never start, stop
or reconfigure a proxy someone is using: an end-to-end check gets its own
`127.0.0.1` port and a temporary key file. Do not unlock dependencies to make a
check pass.

Behaviour is tested with the fake clock. A claim about speed needs the same
workload on the old and the new code, on the same machine, with nothing else
running; `git archive <commit>` gives the old code without another worktree.

Report the pin, the checks run, what they observed, and what remains an
assumption about Azure or Copilot. If a documented assumption changed, update
its evidence in `docs/admission-control.md` as part of the change, not during
review.
