"""Decide what a failure or a finished response means, changing neither.

The controller in ``foundry_backoff`` is the only owner of inference retries.
LiteLLM's own retry layers are switched off, so every failure that used to be
replayed inside ``dispatch`` now ends here: either a typed handler below says it
is safe to send again, or nothing does. What is deliberately *not* retried is
listed in docs/admission-control.md ("Intentional reductions").

The second half only observes. It names the terminal state of a response
(``on_terminal``) and the class of an upstream failure (``on_class``), using
fields LiteLLM keeps for each route, and never replays, buffers, rewrites or
keeps anything. See docs/admission-control.md ("Response outcomes").
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum, auto
import re

import httpx
from litellm import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    BadRequestError,
    ContentPolicyViolationError,
    ContextWindowExceededError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
    UnprocessableEntityError,
    UnsupportedParamsError,
)
from litellm.constants import REDACTED_BY_LITELLM
from litellm.exceptions import MidStreamFallbackError, RateLimitType
from litellm.litellm_core_utils.exception_mapping_utils import provider_origin_status
from litellm.litellm_core_utils.redact_messages import should_redact_message_logging
from litellm.types.router import RouterRateLimitError

from foundry_local_proxy.foundry_outcomes import FailureClass, Outcome, Seen, Verdict

# The most 503 answers one request may replay. They count inside the request's
# ``max_retries`` as well, and mixed 429/503 sequences never reset either count.
MAXIMUM_UNAVAILABLE_RETRIES = 2


class FailureKind(Enum):
    FINAL = auto()
    LOCAL_LIMIT = auto()
    AZURE_THROTTLE = auto()
    UNAVAILABLE = auto()  # Azure answered HTTP 503 before any stream existed.
    UNHANDLED = auto()  # Not ours to decide: a 503 without positive evidence.


class FailureAction(Enum):
    RERAISE = auto()
    RETRY_ROUTER = auto()
    RETRY_LOCAL = auto()
    RETRY_AZURE = auto()
    RETRY_UNAVAILABLE = auto()
    PASS_THROUGH = auto()  # Settle like any other failure; never replay.


type Failure = RateLimitError | RouterRateLimitError | ServiceUnavailableError
type Handler = Callable[[Failure], FailureAction]
_handlers: dict[FailureKind, Handler] = {}


def on_failure(kind: FailureKind) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        if kind in _handlers:
            raise ValueError(f"Duplicate failure handler for {kind.name}")
        _handlers[kind] = handler
        return handler

    return register


def rejected_before_stream(error: BaseException) -> bool:
    """Whether Azure itself answered this request with HTTP 503, before a stream.

    Not merely the absence of client bytes. Four facts have to hold:

    * the error is LiteLLM's 503 class and says 503;
    * LiteLLM recorded 503 as the *provider's own* status, which it does not do
      for a status it made up or mapped from another one (a 529 is mapped to a
      different class);
    * the error is not a mid-stream failure that LiteLLM re-labelled;
    * an HTTP response with status 503 stands behind it: the ``httpx`` status
      error for it is among the causes. (LiteLLM's own error classes extend
      OpenAI's, so they cannot serve as that evidence.) The provider's status
      alone is not enough, because LiteLLM also records one when an error
      *event inside a 200 stream* has an all-digit ``code`` such as ``"503"``:
      it builds a 503 from that, and the number looks as real as an HTTP
      status. Only an HTTP response can have refused the request before any
      stream existed.

    ``dispatch`` raising it means that no stream was handed back, so none can
    have started. A timeout, a dropped connection, a 500, 502 or 504, or an
    error event inside a 200 stream may all have been executed, and are never
    accepted here. Missing evidence settles the attempt conservatively.
    """
    if not isinstance(error, ServiceUnavailableError):
        return False
    if getattr(error, "status_code", None) != 503:
        return False
    if provider_origin_status(error) != 503:
        return False

    answered_with_503 = False
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen:
        if isinstance(link, MidStreamFallbackError):
            return False
        answered_with_503 = answered_with_503 or _is_http_503(link)
        seen.add(id(link))
        link = link.__cause__ or link.__context__
    return answered_with_503


def _is_http_503(link: BaseException) -> bool:
    """Whether ``link`` is the HTTP client's report of a 503 response."""
    return isinstance(link, httpx.HTTPStatusError) and link.response.status_code == 503


def _failure_kind(error: Failure) -> FailureKind:
    if isinstance(error, ServiceUnavailableError):
        if rejected_before_stream(error):
            return FailureKind.UNAVAILABLE
        return FailureKind.UNHANDLED

    if isinstance(error, RateLimitError) and error.rate_limit_type in (
        RateLimitType.BUDGET,
        RateLimitType.MAX_ITERATIONS,
    ):
        return FailureKind.FINAL

    if isinstance(error, RouterRateLimitError):
        return FailureKind.LOCAL_LIMIT

    # LiteLLM's minute limiter marks unsent requests with a pseudo method.
    request = getattr(error, "request", None)
    method = getattr(request, "method", "")
    if isinstance(method, str) and method.upper() == "MODEL_RATE_LIMIT_CHECK":
        return FailureKind.LOCAL_LIMIT
    return FailureKind.AZURE_THROTTLE


@on_failure(FailureKind.FINAL)
def _final(error: Failure) -> FailureAction:
    return FailureAction.RERAISE


@on_failure(FailureKind.LOCAL_LIMIT)
def _local_limit(error: Failure) -> FailureAction:
    if isinstance(error, RouterRateLimitError):
        return FailureAction.RETRY_ROUTER
    return FailureAction.RETRY_LOCAL


@on_failure(FailureKind.AZURE_THROTTLE)
def _azure_throttle(error: Failure) -> FailureAction:
    return FailureAction.RETRY_AZURE


@on_failure(FailureKind.UNAVAILABLE)
def _unavailable(error: Failure) -> FailureAction:
    return FailureAction.RETRY_UNAVAILABLE


@on_failure(FailureKind.UNHANDLED)
def _unhandled(error: Failure) -> FailureAction:
    return FailureAction.PASS_THROUGH


def decide_failure(error: Failure) -> FailureAction:
    return _handlers[_failure_kind(error)](error)


# --- Observing what a response was ---------------------------------------------
#
# Everything below reads fields, never text. A string is only asked whether it is
# empty, and a body is never copied or kept. A reading that cannot be made yields
# ``unknown``, which no report may treat as empty.


def _get(item: object, name: str) -> object:
    """A field of a mapping or an object, whichever LiteLLM handed over."""
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _label(value: object) -> str | None:
    """A field that is a string or an enum of strings, as a string."""
    value = getattr(value, "value", value)
    return value if isinstance(value, str) else None


def _items(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _is_text(value: object) -> bool:
    """Whether a string carries anything. It is never copied or stripped."""
    return isinstance(value, str) and bool(value) and not value.isspace()


# The reasons a model stopped at a token limit. Responses reports the first,
# Chat Completions the second; ``max_tokens`` is what other adapters call it.
TOKEN_LIMITS = frozenset({"length", "max_tokens", "max_output_tokens"})
_FILTERED = frozenset({"content_filter"})
_TOOL_REASONS = frozenset({"tool_calls", "function_call"})
_NORMAL_ENDS = frozenset({"stop"})


def _seen_in_message(message: object, redacted: bool = False) -> Seen:
    """The kinds of output a Chat message or delta holds.

    LiteLLM redacts message text from its callbacks when message logging is
    off, replacing every string that is not ``None`` by one constant and
    dropping audio and images. A field's presence survives, but an empty string
    and real text look alike, so redacted ``content`` is only ``HIDDEN``: the
    caller decides from what was relayed. A tool call's structure survives, and
    so does a ``refusal`` field, which Chat leaves null unless the model declined.
    """
    seen = Seen.NONE
    content = _get(message, "content")
    refusal = _get(message, "refusal")
    if redacted:
        if content is not None:
            seen |= Seen.HIDDEN
        if refusal is not None:
            # Chat sets ``refusal`` only when the model declined, and null
            # otherwise: that the field exists is structure, not text.
            seen |= Seen.REFUSAL
    else:
        if _is_text(content) or (isinstance(content, list) and content):
            seen |= Seen.TEXT
        if _is_text(refusal):
            seen |= Seen.REFUSAL
    if _items(_get(message, "tool_calls")) or _get(message, "function_call"):
        seen |= Seen.TOOL
    if _get(message, "audio") or _get(message, "images"):
        seen |= Seen.OTHER
    return seen


_DELTAS = {
    "response.output_text.delta": Seen.TEXT,
    "response.refusal.delta": Seen.REFUSAL,
    "response.function_call_arguments.delta": Seen.TOOL,
    "response.custom_tool_call_input.delta": Seen.TOOL,
}


# The output items that ask the client to act, in the pinned OpenAI types. Every
# other ``*_call`` item (``web_search_call``, ``file_search_call``,
# ``code_interpreter_call``, ``image_generation_call``, ``mcp_call``) was run by
# the server and comes with its result, so it is output and not a request.
_CLIENT_ITEMS = frozenset(
    {
        "function_call",
        "custom_tool_call",
        "local_shell_call",
        "computer_call",
        "apply_patch_call",
        "mcp_approval_request",
    }
)


def _asks_the_client(kind: str, item: object) -> bool:
    """Whether an output item of this type waits for the client to act."""
    if kind in _CLIENT_ITEMS:
        return True
    if kind == "tool_search_call":
        return _label(_get(item, "execution")) == "client"
    if kind == "shell_call":
        # A hosted container runs it on the server; a local one is the client's.
        return _label(_get(_get(item, "environment"), "type")) != "container_reference"
    return False


def _seen_in_item(item: object) -> Seen:
    """What one Responses output item stands for, apart from its text."""
    kind = _label(_get(item, "type"))
    if kind is None or kind in ("message", "reasoning"):
        return Seen.NONE
    if _asks_the_client(kind, item):
        return Seen.TOOL
    return Seen.OTHER


def delta_seen(chunk: object) -> Seen:
    """What a chunk holds of output the model is generating at this moment.

    Whole items are left out: a server-run tool's item marks time in which the
    model wrote nothing. That makes this the measure for generation speed.
    """
    choices = _get(chunk, "choices")
    if isinstance(choices, list):
        seen = Seen.NONE
        for choice in choices:
            seen |= _seen_in_message(_get(choice, "delta"))
        return seen

    kind = _label(_get(chunk, "type"))
    if kind in _DELTAS:
        return _DELTAS[kind] if _is_text(_get(chunk, "delta")) else Seen.NONE
    return Seen.NONE


def chunk_seen(chunk: object) -> Seen:
    """What one streamed chunk or event carries, cheaply and without a copy.

    Responses events and converted or native Chat chunks reach the same hook.
    Native Chat reaches it for its final chunk only, so a missing flag is never
    proof that nothing was streamed.
    """
    kind = _label(_get(chunk, "type"))
    if kind in ("response.output_item.added", "response.output_item.done"):
        return _seen_in_item(_get(chunk, "item"))
    return delta_seen(chunk)


def _seen_in_response(response: object, redacted: bool = False) -> Seen | None:
    """What a Responses result holds, or None when it lists no output at all.

    A part's type survives redaction, so a refusal part stays one; the text of
    an ``output_text`` part does not, and is only ``HIDDEN`` then.
    """
    output = _get(response, "output")
    if not isinstance(output, list):
        return None
    seen = Seen.NONE
    for item in output:
        seen |= _seen_in_item(item)
        if _label(_get(item, "type")) != "message":
            continue
        for part in _items(_get(item, "content")):
            kind = _label(_get(part, "type"))
            if kind == "output_text":
                if redacted:
                    seen |= Seen.HIDDEN
                elif _is_text(_get(part, "text")):
                    seen |= Seen.TEXT
            elif kind == "refusal":
                seen |= Seen.REFUSAL
            else:
                seen |= Seen.OTHER
    return seen


@dataclass(frozen=True, slots=True)
class Context:
    """What else is known about a finished stream besides its final object."""

    # LiteLLM replaced the text of the final object (``turn_off_message_logging``),
    # so it cannot say whether a field held text, only which fields exist.
    redacted: bool = False
    # The kinds of output that were relayed, from the callback on every chunk.
    relayed: Seen = Seen.NONE
    # Whether ``relayed`` is complete: every chunk reached the hook. Native Chat
    # reaches it for its final chunk only, so nothing relayed proves nothing.
    exact: bool = False


_KINDS = Seen.TEXT | Seen.REFUSAL | Seen.TOOL | Seen.OTHER


def _by_content(seen: Seen, context: Context) -> Outcome:
    """The outcome of a normal ending. A tool call outranks text, a refusal both.

    In a redacted result the text is not judged at all: only structure and what
    was relayed count, and without either that nothing is empty only when the
    relay was complete, and otherwise unknown.
    """
    if context.redacted:
        seen |= context.relayed
        if not seen & _KINDS:
            return Outcome.EMPTY if context.exact else Outcome.UNKNOWN
    if Seen.TOOL in seen:
        return Outcome.TOOL_CALL
    if Seen.REFUSAL in seen:
        return Outcome.REFUSED
    if seen & _KINDS:
        return Outcome.COMPLETED
    return Outcome.EMPTY


class Terminal(Enum):
    """The distinct final states a result can be in. Never one per token."""

    RESPONSE_COMPLETED = auto()
    RESPONSE_INCOMPLETE = auto()
    RESPONSE_FAILED = auto()
    RESPONSE_CANCELLED = auto()
    CHAT_COMPLETION = auto()
    UNRECOGNIZED = auto()


type Reader = Callable[[object, Context], Verdict]
_readers: dict[Terminal, Reader] = {}


def on_terminal(kind: Terminal) -> Callable[[Reader], Reader]:
    def register(reader: Reader) -> Reader:
        if kind in _readers:
            raise ValueError(f"Duplicate terminal reader for {kind.name}")
        _readers[kind] = reader
        return reader

    return register


_RESPONSE_STATES = {
    "completed": Terminal.RESPONSE_COMPLETED,
    "incomplete": Terminal.RESPONSE_INCOMPLETE,
    "failed": Terminal.RESPONSE_FAILED,
    "cancelled": Terminal.RESPONSE_CANCELLED,
}


def _terminal(result: object) -> Terminal:
    """Tell a Chat completion from a Responses result, then its final state.

    A ``response.failed`` or ``error`` event never arrives here as a result:
    LiteLLM raises it, and ``classify_error`` sees the exception. A result that
    is still ``queued`` or ``in_progress`` has not ended.
    """
    if isinstance(_get(result, "choices"), list):
        return Terminal.CHAT_COMPLETION
    state = _label(_get(result, "status"))
    return _RESPONSE_STATES.get(state or "", Terminal.UNRECOGNIZED)


@on_terminal(Terminal.RESPONSE_COMPLETED)
def _response_completed(result: object, context: Context) -> Verdict:
    seen = _seen_in_response(result, context.redacted)
    if seen is None:
        return Verdict(Outcome.UNKNOWN)
    return Verdict(_by_content(seen, context))


@on_terminal(Terminal.RESPONSE_INCOMPLETE)
def _response_incomplete(result: object, context: Context) -> Verdict:
    reason = _label(_get(_get(result, "incomplete_details"), "reason"))
    if reason in TOKEN_LIMITS:
        return Verdict(Outcome.TRUNCATED)
    if reason in _FILTERED:
        return Verdict(Outcome.FILTERED)
    return Verdict(Outcome.INCOMPLETE)


@on_terminal(Terminal.RESPONSE_FAILED)
def _response_failed(result: object, context: Context) -> Verdict:
    return Verdict(
        Outcome.FAILED, _class_of(_evidence_of_fields(_get(result, "error")))
    )


@on_terminal(Terminal.RESPONSE_CANCELLED)
def _response_cancelled(result: object, context: Context) -> Verdict:
    return Verdict(Outcome.CANCELLED)


# The order in which choices decide a request that has several: what a client
# most needs to know first, an unknown reading last.
_CHOICE_ORDER = (
    Outcome.FILTERED,
    Outcome.TRUNCATED,
    Outcome.REFUSED,
    Outcome.TOOL_CALL,
    Outcome.COMPLETED,
    Outcome.UNKNOWN,
)


def _choice_outcome(choice: object, context: Context) -> Outcome:
    reason = _label(_get(choice, "finish_reason"))
    if reason in TOKEN_LIMITS:
        return Outcome.TRUNCATED
    if reason in _FILTERED:
        return Outcome.FILTERED
    if reason in _TOOL_REASONS:
        return Outcome.TOOL_CALL
    if reason in _NORMAL_ENDS:
        message = _seen_in_message(_get(choice, "message"), context.redacted)
        return _by_content(message, context)
    return Outcome.UNKNOWN


@on_terminal(Terminal.CHAT_COMPLETION)
def _chat_completion(result: object, context: Context) -> Verdict:
    """Empty only if every choice ended normally and held nothing."""
    outcomes = {_choice_outcome(c, context) for c in _items(_get(result, "choices"))}
    for outcome in _CHOICE_ORDER:
        if outcome in outcomes:
            return Verdict(outcome)
    if outcomes == {Outcome.EMPTY}:
        return Verdict(Outcome.EMPTY)
    return Verdict(Outcome.UNKNOWN)


@on_terminal(Terminal.UNRECOGNIZED)
def _unrecognized(result: object, context: Context) -> Verdict:
    return Verdict(Outcome.UNKNOWN)


def classify_result(result: object, context: Context = Context()) -> Verdict:
    """The verdict on a finished response; ``unknown`` if it cannot be read."""
    try:
        return _readers[_terminal(result)](result, context)
    except Exception:  # Observation must never change what the client gets.
        return Verdict(Outcome.UNKNOWN)


def redaction_applies(details: object, result: object) -> bool:
    """Whether the text of a callback's final object was replaced by LiteLLM.

    ``turn_off_message_logging`` (also set per request or by a header) makes
    LiteLLM deep-copy the final object for every callback and put one constant
    in each string field that is not ``None``, drop audio and images, and keep
    the structure. The callback is not told, so this asks LiteLLM's own rule and
    also looks for the constant. When neither can be read, assume redaction:
    the cost is an ``unknown`` instead of a guess.
    """
    try:
        if isinstance(details, Mapping) and should_redact_message_logging(
            dict(details)
        ):
            return True
        return _holds_marker(result)
    except Exception:
        return True


def _holds_marker(result: object) -> bool:
    """Whether a text field of ``result`` is the constant LiteLLM redacts with."""
    fields: list[object] = []
    for choice in _items(_get(result, "choices")):
        message = _get(choice, "message")
        fields += [_get(message, "content"), _get(message, "refusal")]
    for item in _items(_get(result, "output")):
        for part in _items(_get(item, "content")):
            fields += [_get(part, "text"), _get(part, "refusal")]
    return any(field == REDACTED_BY_LITELLM for field in fields)


def wrapper_seen(wrapper: object) -> Seen:
    """What a native Chat stream wrapper says it relayed, read when asked.

    The wrapper keeps, for its own fallback logic, the text it relayed and
    whether any delta carried a tool call, reasoning, audio, images or
    annotations. Native Chat reaches the per-chunk hook for its final chunk
    only, so these are the only evidence a failure callback has. They are read
    by reference at callback time: no chunk is walked and nothing is copied. A
    refusal delta is not among them, so this can miss a refusal, and its
    absence never proves that nothing was relayed.
    """
    seen = Seen.NONE
    if _is_text(getattr(wrapper, "response_uptil_now", None)):
        seen |= Seen.TEXT
    if getattr(wrapper, "_emitted_disqualifying_content", False) is True:
        seen |= Seen.OTHER
    return seen


def reconcile(verdict: Verdict, seen: Seen) -> Verdict:
    """Check a verdict on a streamed response against what was relayed.

    A final object that says nothing was produced, after output was relayed, is
    a contradiction, not emptiness. A converted refusal reaches Chat Completions
    as plain text, so the Responses events seen on the way are what show it.
    """
    if verdict.outcome is Outcome.EMPTY and seen:
        return Verdict(Outcome.UNKNOWN)
    others = Seen.TEXT | Seen.TOOL | Seen.OTHER
    if (
        verdict.outcome is Outcome.COMPLETED
        and Seen.REFUSAL in seen
        and not (seen & others)
    ):
        return Verdict(Outcome.REFUSED)
    return verdict


# --- Classifying failures -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a failure says in fields: never its message, never an identifier."""

    error: BaseException | None
    status: int | None
    codes: frozenset[str]
    param: str | None
    timed_out: bool
    transport: bool
    # The provider's own HTTP status, when LiteLLM kept one (it keeps none for
    # an error it raised itself), or the status in a document the provider
    # sent, such as a ``response.failed`` result.
    provider_status: int | None = None


_SAFE_CODE = re.compile(r"[a-z0-9_.-]{1,64}")


def _documents(*roots: object) -> Iterator[Mapping[object, object]]:
    """The error documents inside a body: itself, ``error`` and ``innererror``."""
    for root in roots:
        if not isinstance(root, Mapping):
            continue
        yield root
        for key in ("error", "innererror"):
            yield from _documents(root.get(key))


def _status_of(error: object, codes: frozenset[str]) -> int | None:
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status < 600:
        return status
    # LiteLLM itself reads an all-digit code as an HTTP status.
    for code in codes:
        if code.isdecimal() and 400 <= int(code) <= 599:
            return int(code)
    return None


def _evidence_of_fields(
    error: object, *, cause: BaseException | None = None
) -> Evidence:
    """Evidence from an error object or mapping with ``code``, ``type``, ``param``.

    LiteLLM mirrors the provider's error object on its exceptions: ``code``,
    ``type`` and ``param`` come from OpenAI's base class, ``body`` is the
    provider's own document, and Azure nests a stable code under
    ``innererror``. Only identifiers that look like codes are kept.
    """
    values: list[object] = []
    param: object = None
    for document in _documents(
        error, _get(error, "body"), _get(error, "provider_specific_fields")
    ):
        values += [document.get("code"), document.get("type")]
        param = param or document.get("param")
    values += [_get(error, "code"), _get(error, "type")]
    param = param or _get(error, "param")

    codes = frozenset(
        text.lower()
        for value in values
        if isinstance(value, (str, int))
        and not isinstance(value, bool)
        and _SAFE_CODE.fullmatch(text := str(value).lower())
    )
    timed_out = transport = False
    for link in _chain(cause):
        timed_out = timed_out or isinstance(
            link, (httpx.TimeoutException, TimeoutError)
        )
        transport = transport or (
            isinstance(link, (httpx.TransportError, ConnectionError))
            and not isinstance(link, httpx.TimeoutException)
        )
    status = _status_of(error, codes)
    if isinstance(error, BaseException):
        provider_status = provider_origin_status(error)
    elif isinstance(error, Mapping):
        provider_status = status  # A document the provider itself sent.
    else:
        provider_status = None
    return Evidence(
        error=cause,
        status=status,
        codes=codes,
        param=param if isinstance(param, str) else None,
        timed_out=timed_out,
        transport=transport,
        provider_status=provider_status,
    )


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    seen: set[int] = set()
    link = error
    while link is not None and id(link) not in seen:
        yield link
        seen.add(id(link))
        link = link.__cause__ or link.__context__


type Rule = Callable[[Evidence], bool]
_rules: dict[FailureClass, Rule] = {}


def on_class(failure: FailureClass) -> Callable[[Rule], Rule]:
    """Register what makes a failure this class. Registration order is the order
    in which classes are tried, so a narrow class comes before a wide one."""

    def register(rule: Rule) -> Rule:
        if failure in _rules:
            raise ValueError(f"Duplicate failure rule for {failure.name}")
        _rules[failure] = rule
        return rule

    return register


def _is(evidence: Evidence, *types: type[BaseException]) -> bool:
    return isinstance(evidence.error, types)


def _status_in(evidence: Evidence, *statuses: int) -> bool:
    return evidence.status in statuses


@on_class(FailureClass.BLOCKED_PROMPT)
def _blocked_prompt(evidence: Evidence) -> bool:
    return _is(evidence, ContentPolicyViolationError) or bool(
        evidence.codes
        & {
            "content_filter",
            "content_policy_violation",
            "responsibleaipolicyviolation",
            "image_content_policy_violation",
        }
    )


@on_class(FailureClass.TOO_LARGE)
def _too_large(evidence: Evidence) -> bool:
    return (
        _is(evidence, ContextWindowExceededError)
        or _status_in(evidence, 413)
        or bool(
            evidence.codes
            & {
                "context_length_exceeded",
                "string_above_max_length",
                "request_too_large",
                "payload_too_large",
                "input_too_large",
            }
        )
    )


# The request fields that carry tools, as providers name them in ``param``.
_TOOL_PARAMETERS = frozenset(
    {
        "tools",
        "tool",
        "tool_choice",
        "functions",
        "function_call",
        "parallel_tool_calls",
    }
)


@on_class(FailureClass.UNSUPPORTED_TOOLS)
def _unsupported_tools(evidence: Evidence) -> bool:
    if not _status_in(evidence, 400, 422) or evidence.param is None:
        return False
    return re.split(r"[.\[]", evidence.param.lower(), maxsplit=1)[0] in _TOOL_PARAMETERS


@on_class(FailureClass.VALIDATION)
def _validation(evidence: Evidence) -> bool:
    return (
        _is(evidence, BadRequestError, UnprocessableEntityError, UnsupportedParamsError)
        or _status_in(evidence, 400, 422)
        or bool(
            evidence.codes
            & {
                "invalid_request_error",
                "invalid_value",
                "invalid_parameter",
                "unsupported_value",
                "unsupported_parameter",
                "missing_required_parameter",
                "unknown_parameter",
                "invalid_type",
                "badrequest",
            }
        )
    )


@on_class(FailureClass.AUTH)
def _auth(evidence: Evidence) -> bool:
    return (
        _is(evidence, AuthenticationError, PermissionDeniedError)
        or _status_in(evidence, 401, 403)
        or bool(
            evidence.codes
            & {
                "invalid_api_key",
                "unauthorized",
                "accessdenied",
                "permission_denied",
                "forbidden",
                "authentication_error",
            }
        )
    )


@on_class(FailureClass.NOT_FOUND)
def _not_found(evidence: Evidence) -> bool:
    return (
        _is(evidence, NotFoundError)
        or _status_in(evidence, 404)
        or bool(
            evidence.codes
            & {"deploymentnotfound", "model_not_found", "not_found", "resourcenotfound"}
        )
    )


@on_class(FailureClass.CONFLICT)
def _conflict(evidence: Evidence) -> bool:
    return _status_in(evidence, 409) or "conflict" in evidence.codes


@on_class(FailureClass.THROTTLED)
def _throttled(evidence: Evidence) -> bool:
    return (
        _is(evidence, RateLimitError, RouterRateLimitError)
        or _status_in(evidence, 429)
        or bool(
            evidence.codes
            & {"rate_limit_exceeded", "rate_limit_error", "insufficient_quota"}
        )
    )


@on_class(FailureClass.TIMEOUT)
def _timeout(evidence: Evidence) -> bool:
    return (
        evidence.timed_out
        or _is(evidence, Timeout)
        or _status_in(evidence, 408, 504)
        or bool(evidence.codes & {"timeout", "request_timeout", "vector_store_timeout"})
    )


@on_class(FailureClass.CONNECTION)
def _connection(evidence: Evidence) -> bool:
    return evidence.transport


@on_class(FailureClass.SERVER)
def _server(evidence: Evidence) -> bool:
    """The provider answered with a 5xx, or its error document says so.

    LiteLLM raises the same classes for failures it makes up (a connection it
    could not set up, a conversion that broke) and gives them a status of 500
    or 503. Only a provider's own status, which LiteLLM keeps separately,
    makes a 5xx the provider's.
    """
    return (
        evidence.provider_status is not None and evidence.provider_status >= 500
    ) or bool(
        evidence.codes
        & {"server_error", "internal_error", "service_unavailable", "bad_gateway"}
    )


@on_class(FailureClass.ADAPTER)
def _adapter(evidence: Evidence) -> bool:
    """A 5xx that LiteLLM raised itself, with no provider answer behind it."""
    return _is(
        evidence,
        APIConnectionError,
        InternalServerError,
        ServiceUnavailableError,
        BadGatewayError,
        MidStreamFallbackError,
    ) or (evidence.status is not None and evidence.status >= 500)


def _class_of(evidence: Evidence) -> FailureClass:
    for failure, rule in _rules.items():
        if rule(evidence):
            return failure
    return FailureClass.OTHER


def classify_error(error: object) -> FailureClass:
    """The class of an upstream failure, from its codes before anything else.

    The order is a stable code, then the exception class and HTTP status, then
    the causes behind it. The message is never read: wording changes between
    releases, and may hold the prompt. What has no code stays ``other``, such as
    Azure's plain "BadRequest" for an unsupported tool without a ``param``.
    """
    if not isinstance(error, BaseException):
        return FailureClass.OTHER
    try:
        error = _original(error)
        return _class_of(_evidence_of_fields(error, cause=error))
    except Exception:
        return FailureClass.OTHER


def _original(error: BaseException) -> BaseException:
    """The error behind LiteLLM's mid-stream wrapper, when it names one.

    A stream that failed after it started is re-raised as a
    ``MidStreamFallbackError`` that keeps the mapped provider error as
    ``original_exception``. That error, such as a 429 or a dropped connection,
    is what the failure was. A wrapper with nothing behind it stays as it is.
    """
    for _ in range(4):
        inner = getattr(error, "original_exception", None)
        if not isinstance(error, MidStreamFallbackError) or not isinstance(
            inner, BaseException
        ):
            break
        error = inner
    return error


def failure_verdict(error: object, seen: Seen) -> Verdict:
    """The verdict on an error that ended a request, after output or before it.

    A content-filter error is a rejected prompt only when it came before any
    generation. Once output was relayed the model had started, and the filter
    cut the completion short: that is ``filtered``, not a rejected prompt, and
    it is partial output a client may hold. A stream's own handover is no proof
    of output, since LiteLLM may open the provider's stream on first read and
    deliver a prompt rejection through it.
    """
    failure = classify_error(error)
    after_output = bool(seen & _KINDS)
    if failure is FailureClass.BLOCKED_PROMPT and after_output:
        return Verdict(Outcome.FILTERED, after_output=True)
    return Verdict(Outcome.FAILED, failure, after_output=after_output)
