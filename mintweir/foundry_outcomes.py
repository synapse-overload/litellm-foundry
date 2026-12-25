"""What a response turned out to be: bounded labels, no LiteLLM imports.

Observation only. These labels name the semantic result of one logical request,
which is a different fact from how its usage was counted (``source``) and how its
reservation ended (``outcome`` in the telemetry). Nothing here reads, keeps or
names a body, a message or an identifier, so a label set is safe to count,
write to a private file and show in a report. The decision module
``foundry_response`` derives them from LiteLLM's objects.
"""

from dataclasses import dataclass
from enum import Flag, StrEnum, auto


class Outcome(StrEnum):
    COMPLETED = "completed"  # Usable output and a normal ending.
    EMPTY = "empty"  # A definitive ending with no usable output in any choice.
    TRUNCATED = "truncated"  # A token limit ended it.
    FILTERED = "filtered"  # A content filter ended it.
    REFUSED = "refused"  # The model declined.
    TOOL_CALL = "tool_call"  # It ended asking the client to run a tool.
    INCOMPLETE = "incomplete_other"  # Incomplete for a reason this list lacks.
    FAILED = "failed"  # An error, whether before or inside the stream.
    DISCONNECTED = "disconnected"  # The client left; not a failure.
    CANCELLED = "cancelled"  # The client cancelled before a response existed.
    UNKNOWN = "unknown"  # Not enough evidence; never counted as empty.


class FailureClass(StrEnum):
    BLOCKED_PROMPT = "blocked_prompt"
    UNSUPPORTED_TOOLS = "unsupported_tools"
    VALIDATION = "validation"
    AUTH = "auth"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    TOO_LARGE = "too_large"
    THROTTLED = "throttled"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    SERVER = "server"  # The provider itself answered with a 5xx or said so.
    ADAPTER = "adapter"  # LiteLLM raised a 5xx of its own, with no provider answer.
    OTHER = "other"


class Seen(Flag):
    """The kinds of output one attempt relayed, never what the output said."""

    NONE = 0
    TEXT = auto()
    REFUSAL = auto()
    TOOL = auto()  # A tool call or a built-in tool's item.
    OTHER = auto()  # Any other valid non-text output, such as a server-run tool.
    # Only inside a redacted result: a field that held text is present, but
    # LiteLLM replaced the text, so whether it was empty cannot be told.
    HIDDEN = auto()


@dataclass(frozen=True, slots=True)
class Verdict:
    outcome: Outcome
    failure: FailureClass | None = None
    # An error ended the request after output had been relayed, so a client may
    # hold partial output. Also true of a filter that cut a stream short.
    after_output: bool = False


class Observation:
    """The one result of a logical request, whichever late callback reports it.

    A request may be sent several times and reported by several callbacks, some
    of them late or repeated. Only the first verdict recorded counts.
    """

    __slots__ = ("seen", "verdict")

    def __init__(self) -> None:
        self.verdict: Verdict | None = None
        # The kinds the attempt in progress has relayed, for an error that
        # ends the request before the attempt had a reservation to ask.
        self.seen = Seen.NONE

    def record(self, verdict: Verdict) -> bool:
        """Keep ``verdict`` unless one exists; tell whether it was kept."""
        if self.verdict is not None:
            return False
        self.verdict = verdict
        return True


def known_label(value: object, labels: type[StrEnum]) -> str:
    """``value`` when it is one of ``labels``, so that readers stay bounded."""
    if isinstance(value, str) and value in {label.value for label in labels}:
        return value
    return "unknown"
