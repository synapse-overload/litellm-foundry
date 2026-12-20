"""Choose a retry action without changing the error or settling the attempt."""

from collections.abc import Callable
from enum import Enum, auto

from litellm import RateLimitError
from litellm.exceptions import RateLimitType
from litellm.types.router import RouterRateLimitError


class FailureKind(Enum):
    FINAL = auto()
    LOCAL_LIMIT = auto()
    AZURE_THROTTLE = auto()


class FailureAction(Enum):
    RERAISE = auto()
    RETRY_ROUTER = auto()
    RETRY_LOCAL = auto()
    RETRY_AZURE = auto()


type Failure = RateLimitError | RouterRateLimitError
type Handler = Callable[[Failure], FailureAction]
_handlers: dict[FailureKind, Handler] = {}


def on_failure(kind: FailureKind) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        if kind in _handlers:
            raise ValueError(f"Duplicate failure handler for {kind.name}")
        _handlers[kind] = handler
        return handler

    return register


def _failure_kind(error: Failure) -> FailureKind:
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


def decide_failure(error: Failure) -> FailureAction:
    return _handlers[_failure_kind(error)](error)
