"""Choose a retry action without changing the error or settling the attempt.

The controller in ``foundry_backoff`` is the only owner of inference retries.
LiteLLM's own retry layers are switched off, so every failure that used to be
replayed inside ``dispatch`` now ends here: either a typed handler below says it
is safe to send again, or nothing does. What is deliberately *not* retried is
listed in docs/admission-control.md ("Intentional reductions").
"""

from collections.abc import Callable
from enum import Enum, auto

import httpx
from litellm import RateLimitError, ServiceUnavailableError
from litellm.exceptions import MidStreamFallbackError, RateLimitType
from litellm.litellm_core_utils.exception_mapping_utils import provider_origin_status
from litellm.types.router import RouterRateLimitError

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
