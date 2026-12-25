"""Estimate how many tokens a request will cost, and learn from reported usage.

Text is counted with a tokenizer when one is available: the proxy uses the
``o200k_base`` vocabulary that LiteLLM bundles, which is offline and exact for
OpenAI's recent models. The tokenizer of the deployed models is not published,
so a per-deployment calibration corrects the remaining systematic error.
Without a tokenizer, UTF-8 bytes stand in for tokens. See
docs/admission-control.md.
"""

from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
import json
import math
import statistics
from typing import Any, Literal

# Without a tokenizer: a deliberately low ratio. English prose is closer to 4
# bytes per token, JSON and code closer to 3, so the estimate errs high. Bytes
# give no lower bound at all, though: a line of 80 "=" signs is one token.
BYTES_PER_TOKEN = 3.0

# Framing that every message or item adds: role markers, separators.
ITEM_OVERHEAD_TOKENS = 4
TOOL_OVERHEAD_TOKENS = 8

# OpenAI documents 85 tokens for a low-detail image on GPT-4o-class models.
LOW_DETAIL_IMAGE_TOKENS = 85

# Base64 carries 3 bytes of data in 4 characters.
BASE64_DATA_RATIO = 0.75

# Inline files (PDF, audio) are billed as what the model sees, such as the
# extracted text and page images of a PDF, not as their bytes, and compressed
# binary formats hold far fewer tokens than bytes. This divisor is a
# [Hypothesis]: no published figure maps file bytes to tokens. Files therefore
# never count towards an immediate refusal, only towards the reservation.
FILE_BYTES_PER_TOKEN = 12.0

# The refusal bound gives counted text this tolerance, because the deployed
# models' tokenizer may differ from o200k_base [Unverified]. Calibration does
# not narrow it: the ratio is learned over the whole body, schemas and framing
# included, so it does not measure how the text alone is tokenized.
TOKENIZER_TOLERANCE = 0.10

# Reasoning efforts kept apart in the output history; anything else a client
# sends is pooled, so the history cannot grow with arbitrary strings.
KNOWN_EFFORTS = frozenset(
    {"default", "none", "minimal", "low", "medium", "high", "xhigh", "max"}
)

# Items whose payload is an image the model sees, not text: a computer-use
# screenshot and an image the model generated, sent back in a later turn.
_IMAGE_KINDS = frozenset({"input_image", "image_url", "image", "computer_screenshot"})

# The fields whose text the model certainly reads, by item type. Everything
# else a body holds is only reserved for, never relied on for a refusal: the
# client can send search results, citations, the tool lists of an MCP (Model
# Context Protocol) server or reasoning summaries, and which of them Azure shows
# to the model or bills again is not documented [Unverified]. New item types
# are uncertain until they are listed here.
_MESSAGE_FIELDS = frozenset({"content", "tool_calls"})
_VISIBLE_FIELDS: Mapping[object, frozenset[str]] = {
    "message": _MESSAGE_FIELDS,
    "input_text": frozenset({"text"}),
    "output_text": frozenset({"text"}),
    "text": frozenset({"text"}),
    "refusal": frozenset({"refusal"}),
    "function_call": frozenset({"arguments"}),
    "function_call_output": frozenset({"output"}),
    "custom_tool_call": frozenset({"input"}),
    "custom_tool_call_output": frozenset({"output"}),
    # Chat Completions: tool_calls[] = {"type": "function", "function": {...}}.
    "function": frozenset({"function"}),
    None: _MESSAGE_FIELDS | {"text", "arguments"},
}

# Where a string in the body goes: text the model certainly reads, the
# instructions (certain too), or text whose billing is uncertain.
Target = Literal["text", "instructions", "uncertain"]

# What visiting one element of the body counts as, in bytes, against the limit
# on measuring a body at once. Walking an element costs about as much time as
# tokenizing this many bytes.
ELEMENT_BYTES = 16

# Keys that hold identifiers or enumerations rather than model-visible text.
_NON_TEXT_KEYS = frozenset({"id", "call_id", "status", "type", "role", "detail"})

# No response uses more tokens than this; a larger count is malformed.
MAXIMUM_USAGE_TOKENS = 10**12

CALIBRATION_FLOOR = 0.2
CALIBRATION_CEILING = 5.0
MINIMUM_SMOOTHING = 0.2  # Weight of the newest sample once history is long.
OUTPUT_HISTORY = 64
OUTPUT_QUANTILE_SAMPLES = 5  # Fewer samples than this use the configured prior.
RESPONSE_MEMORY = 1024

OutputPolicy = Literal["observed", "maximum", "none"]
Continuation = Literal["none", "known", "unknown"]
Confidence = Literal["default", "calibrated", "partial"]

# Counts the tokens of a string.
TokenCounter = Callable[[str], int]


class BodyTooLarge(Exception):
    """Measuring this body at once would hold up the event loop."""


@dataclass(slots=True)
class BodyMeasure:
    """What a request body contains, without its contents.

    The walk collects the strings; ``count`` then tokenizes them and drops
    them, so the measure keeps only numbers. Text the model certainly reads
    includes the ``instructions``, which are also counted on their own because
    a continuation does not carry them over. Tool definitions and output
    schemas are kept apart: Azure presents them to the model in its own format,
    so their JSON size says little about their tokens. Text whose billing is
    not known is kept apart too.
    """

    text_bytes: int = 0
    instruction_bytes: int = 0
    schema_bytes: int = 0
    uncertain_bytes: int = 0
    items: int = 0
    tools: int = 0
    images: int = 0
    low_detail_images: int = 0
    files: int = 0
    file_bytes: int = 0
    references: int = 0  # Stored items or prompts this body only names.
    encrypted_bytes: int = 0
    # Set by ``count`` when a tokenizer ran; None means bytes stand in.
    text_tokens: int | None = None
    certain_tokens: int | None = None
    instruction_tokens: int | None = None
    schema_tokens: int | None = None
    uncertain_tokens: int | None = None
    texts: list[str] = field(default_factory=list, repr=False)
    instructions: list[str] = field(default_factory=list, repr=False)
    schemas: list[str] = field(default_factory=list, repr=False)
    uncertain: list[str] = field(default_factory=list, repr=False)
    # How much more may be measured before ``BodyTooLarge``, in bytes.
    allowance: float = math.inf
    worker_wait_ms: float | None = field(default=None, compare=False)
    worker_count_ms: float | None = field(default=None, compare=False)

    @property
    def tokenized(self) -> bool:
        return self.text_tokens is not None

    @property
    def has_media(self) -> bool:
        """Whether part of the input is not text, whatever price it is given."""
        return self.images > 0 or self.files > 0

    def spend(self, size: int) -> None:
        self.allowance -= size
        if self.allowance < 0:
            raise BodyTooLarge

    def count(self, counter: TokenCounter | None) -> None:
        """Tokenize the collected strings, then let them go.

        The strings are counted one by one, because the API frames each content
        part separately. How Azure joins them is not documented, though, and a
        tokenizer can merge characters across a joint or fail to: counting them
        joined gives more tokens for some texts and fewer for others. A refusal
        therefore relies on the smaller of the two counts.
        """
        if counter is not None:
            self.text_tokens = _count_each(counter, self.texts)
            self.certain_tokens = self.text_tokens
            if len(self.texts) > 1:
                joined = counter("".join(self.texts))
                self.certain_tokens = min(joined, self.text_tokens)
            self.instruction_tokens = _count_each(counter, self.instructions)
            self.schema_tokens = _count_each(counter, self.schemas)
            self.uncertain_tokens = _count_each(counter, self.uncertain)
        self.texts, self.instructions, self.schemas, self.uncertain = [], [], [], []

    def raw_tokens(self) -> int:
        """Tokens of everything but media, before calibration."""
        encrypted = math.ceil(
            self.encrypted_bytes * BASE64_DATA_RATIO / BYTES_PER_TOKEN
        )
        return (
            _tokens(self.text_tokens, self.text_bytes)
            + _tokens(self.schema_tokens, self.schema_bytes)
            + _tokens(self.uncertain_tokens, self.uncertain_bytes)
            + encrypted
            + self.items * ITEM_OVERHEAD_TOKENS
            + self.tools * TOOL_OVERHEAD_TOKENS
        )

    def media_tokens(self, high_detail_tokens: int) -> int:
        """Tokens to reserve for images and inline files."""
        high = self.images - self.low_detail_images
        images = (
            high * high_detail_tokens + self.low_detail_images * LOW_DETAIL_IMAGE_TOKENS
        )
        return images + math.ceil(self.file_bytes / FILE_BYTES_PER_TOKEN)


def _tokens(counted: int | None, size: int) -> int:
    return counted if counted is not None else math.ceil(size / BYTES_PER_TOKEN)


def _count_each(counter: TokenCounter, texts: list[str]) -> int:
    return sum(counter(text) for text in texts if text)


def measure_body(
    body: Mapping[str, object],
    counter: TokenCounter | None = None,
    *,
    limit: float = math.inf,
) -> BodyMeasure:
    """Measure the model-visible parts of a Responses or Chat Completions body.

    Without ``counter`` the strings stay collected until ``count`` is called.
    Raises ``BodyTooLarge`` once the body turns out to hold more than ``limit``
    bytes of text, schemas and structure; finding that out never takes longer
    than measuring a body of that size.
    """
    measure = BodyMeasure(allowance=limit)

    _walk(body.get("instructions"), measure, "instructions")
    for key in ("input", "messages"):
        _walk(body.get(key), measure)

    # A stored prompt's text is not in the body, only its variables.
    prompt = body.get("prompt")
    if isinstance(prompt, Mapping) and prompt.get("id"):
        measure.references += 1
    _walk(prompt, measure, "uncertain")

    for key in ("tools", "functions"):
        tools = body.get(key)
        if isinstance(tools, list):
            for tool in tools:
                measure.tools += 1
                _add_schema(tool, measure)

    # A structured-output schema is shown to the model as well.
    text = body.get("text")
    if isinstance(text, Mapping) and isinstance(text.get("format"), Mapping):
        _add_schema(text["format"], measure)
    if isinstance(body.get("response_format"), Mapping):
        _add_schema(body["response_format"], measure)

    if counter is not None:
        measure.count(counter)
    return measure


# The fields ``measure_body`` reads.
_MEASURED_FIELDS = (
    "instructions",
    "input",
    "messages",
    "prompt",
    "tools",
    "functions",
    "text",
    "response_format",
)


def measure_bytes(body: Mapping[str, object]) -> BodyMeasure:
    """Measure a body by its size alone, for when it cannot be tokenized.

    This is the last resort, so no body may make it fail. One nested too deeply
    to walk is measured as uncertain text: that still reserves for it, and
    never counts towards a refusal.
    """
    try:
        measure = measure_body(body)
    except RecursionError:
        texts = _strings([body.get(key) for key in _MEASURED_FIELDS])
        size = sum(len(text.encode("utf-8", "surrogatepass")) for text in texts)
        return BodyMeasure(uncertain_bytes=size)

    measure.count(None)
    return measure


def _add_schema(value: object, measure: BodyMeasure) -> None:
    if measure.allowance < math.inf:
        _spend_structure(value, measure)  # Before encoding what may be huge.
    try:
        encoded = json.dumps(value, separators=(",", ":"))
    except (TypeError, ValueError):
        return
    measure.schemas.append(encoded)
    measure.schema_bytes += len(encoded.encode("utf-8"))


def _spend_structure(value: object, measure: BodyMeasure) -> None:
    measure.spend(ELEMENT_BYTES)
    if isinstance(value, str):
        measure.spend(len(value))
    elif isinstance(value, Mapping):
        for item in value.values():
            _spend_structure(item, measure)
    elif isinstance(value, list):
        for item in value:
            _spend_structure(item, measure)


def _walk(value: object, measure: BodyMeasure, target: Target = "text") -> None:
    measure.spend(ELEMENT_BYTES)
    if isinstance(value, str):
        measure.spend(len(value))  # Never more than its encoded size.
        _add_string(value, measure, target)
    elif isinstance(value, list):
        for item in value:
            _walk(item, measure, target)
    elif isinstance(value, Mapping):
        _walk_item(value, measure, target)


def _add_string(value: str, measure: BodyMeasure, target: Target) -> None:
    # Images and files are recognized by the item that holds them, not by
    # their content: a data URL typed into a message is text the model reads.
    size = len(value.encode("utf-8", "surrogatepass"))
    if target == "uncertain":
        measure.uncertain.append(value)
        measure.uncertain_bytes += size
        return
    measure.texts.append(value)
    measure.text_bytes += size
    if target == "instructions":
        measure.instructions.append(value)
        measure.instruction_bytes += size


def _walk_item(
    item: Mapping[str, object], measure: BodyMeasure, target: Target
) -> None:
    """Measure one message, content part, tool call or reasoning item."""
    kind = item.get("type")
    if not (kind is None or isinstance(kind, str)):
        # Not an item: in a JSON schema, such as an MCP tool's, "type" may be a
        # list of types, or a property of that name.
        kind = ""
    if "role" in item or kind in ("message", "function_call", "function_call_output"):
        measure.items += 1

    if kind in _IMAGE_KINDS or (kind is None and "image_url" in item):
        measure.images += 1
        detail = item.get("detail")
        url = item.get("image_url")
        if isinstance(url, Mapping):
            detail = url.get("detail", detail)
        measure.low_detail_images += detail == "low"
        return

    if kind == "image_generation_call":
        # Its result is the generated image, as base64.
        measure.images += 1
        return

    if kind in ("input_file", "file", "input_audio"):
        # Count the decoded size of inline data; names and ids are negligible.
        measure.files += 1
        for data in _strings(item):
            measure.file_bytes += int(len(data) * BASE64_DATA_RATIO)
        return

    if kind == "item_reference":
        measure.references += 1
        return

    visible = _VISIBLE_FIELDS.get(kind, frozenset())
    for key, value in item.items():
        if key in _NON_TEXT_KEYS:
            continue
        if key == "encrypted_content" and isinstance(value, str):
            measure.encrypted_bytes += len(value)
        else:
            _walk(value, measure, target if key in visible else "uncertain")


def _strings(value: object) -> Iterator[str]:
    """Every string inside a value, in no particular order and at any depth."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, str):
            yield current
        elif isinstance(current, Mapping):
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)


@dataclass(frozen=True, slots=True)
class Estimate:
    """The expected cost of one request and how it was derived."""

    # input_tokens = prior_context_tokens + text + media_tokens + guessed_tokens
    input_tokens: int  # best estimate of reported input_tokens
    input_reserved: int  # input_tokens plus the safety margin
    output_reserved: int
    max_output_tokens: int | None
    prior_context_tokens: int  # remembered size of previous_response_id
    raw_body_tokens: int  # text-derived tokens before calibration
    continuation: Continuation
    confidence: Confidence
    effort: str
    images: int
    # truncation "auto": Azure drops old items instead of refusing the request.
    server_truncation: bool = False
    media_tokens: int = 0  # images and inline files, as reserved
    guessed_tokens: int = 0  # assumed for a continuation the proxy cannot see
    certain_text_tokens: int = 0  # counted text the model certainly reads
    instruction_tokens: int = 0  # the part of input_tokens not carried over
    ratio: float = 1.0  # the calibration ratio the estimate used
    calibrates: bool = True  # the whole input is tokenized text in the body

    @property
    def cost(self) -> int:
        return self.input_reserved + self.output_reserved

    def input_lower_bound(self) -> int:
        """A low estimate of input tokens, used before refusing a request.

        Refusing is final, so this counts only text the model certainly reads
        in this request: instructions, messages, and tool calls with their
        results. It is scaled down if calibration found that the deployment
        counts fewer tokens, less a tolerance for tokenizer differences. That
        makes a refusal unlikely to be wrong; it is not a proof, because
        neither the deployed tokenizer nor Azure's serialization is published.

        Everything else counts for nothing: images and files, schemas,
        metadata, reasoning, framing and guesses. So does the context behind
        ``previous_response_id``: its size is known from Azure, but the service
        may compact or prune it before the next turn. With truncation "auto"
        Azure may drop any part of the input, so nothing is certain.
        """
        if self.server_truncation:
            return 0
        text = self.certain_text_tokens * min(1.0, self.ratio)
        return math.floor(text * (1 - TOKENIZER_TOLERANCE))

    def describe(self) -> dict[str, object]:
        return {
            "input_tokens": self.input_tokens,
            "input_lower_bound": self.input_lower_bound(),
            "input_reserved": self.input_reserved,
            "output_reserved": self.output_reserved,
            "max_output_tokens": self.max_output_tokens,
            "admission_cost": self.cost,
            "continuation": self.continuation,
            "confidence": self.confidence,
        }


@dataclass(slots=True)
class Calibration:
    """What one deployment's reported usage taught the estimator."""

    ratio: float = 1.0
    samples: int = 0
    error_count: int = 0
    absolute_error_sum: float = 0.0
    signed_error_sum: float = 0.0
    last_error: float | None = None
    recent_inputs: deque[int] = field(default_factory=lambda: deque(maxlen=64))
    outputs: dict[str, deque[int]] = field(default_factory=dict)

    def output_history(self, effort: str) -> deque[int]:
        return self.outputs.setdefault(effort, deque(maxlen=OUTPUT_HISTORY))


@dataclass(frozen=True, slots=True)
class EstimatorSettings:
    """The parts of the admission settings the estimator needs."""

    output_reservation: OutputPolicy = "observed"
    expected_output_tokens: int = 4096
    input_safety_margin: float = 0.10
    image_tokens: int = 1536


def _same_id(response_id: str) -> str:
    return response_id


class TokenEstimator:
    """Estimate request costs and calibrate them per deployment.

    ``canonical_id`` maps a response id to a stable key. LiteLLM gives the
    client a different encrypted id each time it encodes the same upstream
    response, so continuations are matched on the upstream id it decodes to.
    """

    def __init__(
        self,
        *,
        response_memory: int = RESPONSE_MEMORY,
        canonical_id: Callable[[str], str] = _same_id,
        counter: TokenCounter | None = None,
    ) -> None:
        self._calibrations: dict[str, Calibration] = {}
        self._contexts: OrderedDict[str, int] = OrderedDict()
        self._response_memory = response_memory
        self._canonical_id = canonical_id
        self.counter = counter

    def calibration(self, deployment: str) -> Calibration:
        return self._calibrations.setdefault(deployment, Calibration())

    def estimate(
        self,
        deployment: str,
        body: Mapping[str, object],
        settings: EstimatorSettings,
        measure: BodyMeasure | None = None,
    ) -> Estimate:
        """Estimate ``body``; ``measure`` may be counted already, off the loop."""
        calibration = self.calibration(deployment)
        if measure is None:
            measure = measure_body(body, self.counter)

        # The ratio was learned from tokenizer counts, so it says nothing about
        # a body that had to be estimated from its bytes instead.
        comparable = measure.tokenized == (self.counter is not None)
        ratio = calibration.ratio if comparable else 1.0

        raw_body = measure.raw_tokens()
        text_tokens = math.ceil(raw_body * ratio)
        media = measure.media_tokens(settings.image_tokens)

        prior, continuation = self._prior_context(body)
        if measure.references and continuation == "none":
            continuation = "unknown"  # It names content this body does not hold.
        input_tokens = prior + text_tokens + media
        guessed = 0
        if continuation == "unknown" and calibration.recent_inputs:
            # The stored context is invisible; assume a typical request.
            typical = int(statistics.median(calibration.recent_inputs))
            guessed = max(0, typical - input_tokens)
            input_tokens += guessed

        confidence: Confidence = "calibrated" if calibration.samples >= 3 else "default"
        if continuation == "unknown":
            confidence = "partial"

        effort = _effort(body)
        maximum = _max_output_tokens(body)
        output = self._output_reservation(calibration, settings, effort, maximum)

        return Estimate(
            input_tokens=input_tokens,
            input_reserved=math.ceil(input_tokens * (1 + settings.input_safety_margin)),
            output_reserved=output,
            max_output_tokens=maximum,
            prior_context_tokens=prior,
            raw_body_tokens=raw_body,
            continuation=continuation,
            confidence=confidence,
            effort=effort,
            images=measure.images,
            server_truncation=body.get("truncation") == "auto",
            media_tokens=media,
            guessed_tokens=guessed,
            certain_text_tokens=measure.certain_tokens or 0,
            instruction_tokens=math.ceil((measure.instruction_tokens or 0) * ratio),
            ratio=ratio,
            calibrates=comparable and continuation == "none" and not measure.has_media,
        )

    def _prior_context(self, body: Mapping[str, object]) -> tuple[int, Continuation]:
        previous = body.get("previous_response_id")
        if isinstance(previous, str) and previous:
            key = self._canonical_id(previous)
            if key in self._contexts:
                self._contexts.move_to_end(key)
                return self._contexts[key], "known"
            return 0, "unknown"

        # A server-side conversation holds context this body does not show.
        if body.get("conversation"):
            return 0, "unknown"
        return 0, "none"

    def _output_reservation(
        self,
        calibration: Calibration,
        settings: EstimatorSettings,
        effort: str,
        maximum: int | None,
    ) -> int:
        """How many output tokens to hold while the request runs.

        Azure counts generated tokens, not max_output_tokens, so "observed"
        holds a high percentile of recent outputs instead of the ceiling.
        """
        if settings.output_reservation == "none":
            return 0
        if settings.output_reservation == "maximum":
            return maximum if maximum is not None else settings.expected_output_tokens

        history = calibration.output_history(effort)
        if len(history) < OUTPUT_QUANTILE_SAMPLES:
            # Fall back to every effort level before falling back to the prior.
            history = deque(n for h in calibration.outputs.values() for n in h)

        if len(history) >= OUTPUT_QUANTILE_SAMPLES:
            expected = _high_quantile(history)
        else:
            expected = settings.expected_output_tokens

        return expected if maximum is None else min(expected, maximum)

    def likely_output(self, deployment: str, settings: EstimatorSettings) -> int:
        """The output that nine of ten recent responses stayed within.

        The configured prior until enough responses were observed.
        """
        calibration = self.calibration(deployment)
        observed = [n for history in calibration.outputs.values() for n in history]
        if len(observed) < OUTPUT_QUANTILE_SAMPLES:
            return settings.expected_output_tokens
        return _high_quantile(observed)

    def reconcile(
        self,
        deployment: str,
        estimate: Estimate,
        input_tokens: int,
        output_tokens: int,
        response_id: str | None,
        *,
        reasoning_tokens: int = 0,
        learn: bool = True,
    ) -> float | None:
        """Learn from reported usage; returns the relative input error, if known.

        The error is (estimate - actual) / actual, so positive means the
        estimate was too high. With ``learn`` false the usage was counted by
        LiteLLM rather than reported by Azure: it is remembered for
        continuations but teaches the estimator nothing.
        """
        calibration = self.calibration(deployment)
        if response_id:
            # Reasoning tokens are billed as output but are generally not part
            # of the context a continuation carries forward.
            visible_output = max(0, output_tokens - reasoning_tokens)
            # Nor are the instructions: OpenAI documents that a continuation
            # does not carry them over [Inferred for Azure].
            carried = max(0, input_tokens - estimate.instruction_tokens)
            self.remember(response_id, carried + visible_output)
        if not learn:
            return None

        if input_tokens > 0:
            calibration.recent_inputs.append(input_tokens)
        calibration.output_history(estimate.effort).append(output_tokens)

        if estimate.continuation == "unknown" or input_tokens <= 0:
            return None

        error = (estimate.input_tokens - input_tokens) / input_tokens
        calibration.error_count += 1
        calibration.absolute_error_sum += abs(error)
        calibration.signed_error_sum += error
        calibration.last_error = error

        # Adjust the ratio applied to the text-derived part of the estimate,
        # but only from requests whose whole input is that text. In a
        # continuation, or with images or files, the text is a small part of
        # the input, and the error of the other parts would be credited to it
        # many times over. The raw size is stored on the estimate because
        # other requests may have moved the ratio since this one was estimated.
        if estimate.calibrates and estimate.raw_body_tokens > 0:
            observed = input_tokens / estimate.raw_body_tokens
            observed = min(CALIBRATION_CEILING, max(CALIBRATION_FLOOR, observed))
            calibration.samples += 1
            weight = max(MINIMUM_SMOOTHING, 1 / calibration.samples)
            calibration.ratio += weight * (observed - calibration.ratio)

        return error

    def remember(self, response_id: str, context_tokens: int) -> None:
        """Keep the context size of a response for later continuations."""
        key = self._canonical_id(response_id)
        self._contexts[key] = context_tokens
        self._contexts.move_to_end(key)
        while len(self._contexts) > self._response_memory:
            self._contexts.popitem(last=False)

    def describe(self, deployment: str, settings: EstimatorSettings) -> dict[str, Any]:
        calibration = self.calibration(deployment)
        errors = calibration.error_count
        return {
            "input_ratio": round(calibration.ratio, 3),
            "calibration_samples": calibration.samples,
            "mean_absolute_input_error": (
                round(calibration.absolute_error_sum / errors, 3) if errors else None
            ),
            "mean_input_error": (
                round(calibration.signed_error_sum / errors, 3) if errors else None
            ),
            "last_input_error": (
                None
                if calibration.last_error is None
                else round(calibration.last_error, 3)
            ),
            "expected_output_tokens": self._output_reservation(
                calibration, settings, "default", None
            ),
        }


def _high_quantile(outputs: Iterable[int]) -> int:
    return math.ceil(statistics.quantiles(outputs, n=10, method="inclusive")[-1])


def _effort(body: Mapping[str, object]) -> str:
    reasoning = body.get("reasoning")
    effort: object = body.get("reasoning_effort")
    if isinstance(reasoning, Mapping) and isinstance(reasoning.get("effort"), str):
        effort = reasoning["effort"]
    if not isinstance(effort, str):
        return "default"
    return effort if effort in KNOWN_EFFORTS else "other"


def _max_output_tokens(body: Mapping[str, object]) -> int | None:
    for key in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        value = body.get(key)
        if type(value) is int and value > 0:
            return value
    return None


def reasoning_tokens(usage: object) -> int:
    """Reasoning tokens inside the reported output tokens; 0 when not reported."""
    for name in ("output_tokens_details", "completion_tokens_details"):
        details = (
            usage.get(name)
            if isinstance(usage, Mapping)
            else getattr(usage, name, None)
        )
        value = (
            details.get("reasoning_tokens")
            if isinstance(details, Mapping)
            else getattr(details, "reasoning_tokens", None)
        )
        if type(value) is int and value > 0:
            return value
    return 0


def usage_tokens(usage: object) -> tuple[int, int] | None:
    """(input, output) tokens from a Responses or Chat Completions usage."""
    if usage is None:
        return None

    def read(*names: str) -> int | None:
        for name in names:
            value = (
                usage.get(name)
                if isinstance(usage, Mapping)
                else getattr(usage, name, None)
            )
            if type(value) is int and 0 <= value <= MAXIMUM_USAGE_TOKENS:
                return value
        return None

    input_tokens = read("input_tokens", "prompt_tokens")
    output_tokens = read("output_tokens", "completion_tokens")
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens, output_tokens
