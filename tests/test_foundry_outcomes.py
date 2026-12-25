"""Name what a response was from LiteLLM's fields, never from its text."""

import re
from typing import Any
import unittest
from unittest.mock import patch

import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm
    from litellm.constants import REDACTED_BY_LITELLM
    from litellm.litellm_core_utils.exception_mapping_utils import (
        PROVIDER_ORIGIN_STATUS_ATTRIBUTE,
    )
    from litellm.types.router import RouterRateLimitError

    from foundry_local_proxy import foundry_response as response

from foundry_local_proxy.foundry_outcomes import (
    FailureClass,
    Observation,
    Outcome,
    Seen,
    Verdict,
    known_label,
)

C = Outcome


def message(text="hi"):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def refusal():
    return {"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}


def responses(status="completed", output=None, **fields):
    return {"status": status, "output": [] if output is None else output, **fields}


def choice(reason="stop", **fields):
    return {"finish_reason": reason, "message": {"role": "assistant", **fields}}


def chat(*choices):
    return {"object": "chat.completion", "choices": list(choices)}


class LabelTests(unittest.TestCase):
    def test_label_sets_are_small_fixed_and_safe_to_write(self):
        for labels in (Outcome, FailureClass):
            values = [label.value for label in labels]
            self.assertLessEqual(len(values), 16)
            self.assertEqual(len(values), len(set(values)))
            for value in values:
                self.assertRegex(value, r"[a-z_]{3,20}")

    def test_readers_accept_only_known_labels(self):
        self.assertEqual(known_label("truncated", Outcome), "truncated")
        self.assertEqual(known_label("a prompt, say", Outcome), "unknown")
        self.assertEqual(known_label(None, FailureClass), "unknown")
        self.assertEqual(known_label("completed", FailureClass), "unknown")

    def test_a_logical_request_keeps_the_first_verdict_only(self):
        observation = Observation()
        self.assertTrue(observation.record(Verdict(C.CANCELLED)))
        self.assertFalse(observation.record(Verdict(C.COMPLETED)))
        self.assertEqual(observation.verdict, Verdict(C.CANCELLED))

    def test_registrations_are_complete_and_never_duplicated(self):
        self.assertEqual(set(response._readers), set(response.Terminal))
        self.assertEqual(set(response._rules), set(FailureClass) - {FailureClass.OTHER})
        with self.assertRaisesRegex(ValueError, "Duplicate terminal reader"):
            response.on_terminal(response.Terminal.UNRECOGNIZED)(
                lambda result, context: Verdict(C.UNKNOWN)
            )
        with self.assertRaisesRegex(ValueError, "Duplicate failure rule"):
            response.on_class(FailureClass.SERVER)(lambda evidence: False)


class ResponsesTests(unittest.TestCase):
    def test_a_completed_result_is_named_by_what_it_holds(self):
        tool = {"type": "function_call", "name": "lookup", "arguments": "{}"}
        cases = {
            "text": (responses(output=[message()]), C.COMPLETED),
            "only whitespace": (responses(output=[message(" \n")]), C.EMPTY),
            "no output": (responses(output=[]), C.EMPTY),
            "no part": (responses(output=[{"type": "message"}]), C.EMPTY),
            "reasoning only": (responses(output=[{"type": "reasoning"}]), C.EMPTY),
            "a tool call": (responses(output=[tool]), C.TOOL_CALL),
            "a server-run tool": (
                responses(output=[{"type": "web_search_call"}]),
                C.COMPLETED,
            ),
            "text beside a server-run tool": (
                responses(output=[{"type": "web_search_call"}, message()]),
                C.COMPLETED,
            ),
            "text then a tool": (responses(output=[message(), tool]), C.TOOL_CALL),
            "a refusal": (responses(output=[refusal()]), C.REFUSED),
            "text and a refusal": (responses(output=[message(), refusal()]), C.REFUSED),
            "an unknown item": (responses(output=[{"type": "mystery"}]), C.COMPLETED),
            "an unknown part": (
                responses(
                    output=[{"type": "message", "content": [{"type": "output_audio"}]}]
                ),
                C.COMPLETED,
            ),
            "no list of output": ({"status": "completed"}, C.UNKNOWN),
        }
        for label, (result, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(response.classify_result(result).outcome, expected)

    def test_only_items_that_ask_the_client_to_act_are_tool_calls(self):
        server_run: list[dict[str, Any]] = [
            {"type": "web_search_call"},
            {"type": "file_search_call"},
            {"type": "code_interpreter_call"},
            {"type": "image_generation_call"},
            {"type": "mcp_call"},
            {"type": "mcp_list_tools"},
            {"type": "function_call_output"},
            {"type": "tool_search_call", "execution": "server"},
            {"type": "shell_call", "environment": {"type": "container_reference"}},
        ]
        client_run: list[dict[str, Any]] = [
            {"type": "function_call"},
            {"type": "custom_tool_call"},
            {"type": "local_shell_call"},
            {"type": "computer_call"},
            {"type": "apply_patch_call"},
            {"type": "mcp_approval_request"},
            {"type": "tool_search_call", "execution": "client"},
            {"type": "shell_call", "environment": {"type": "local"}},
            {"type": "shell_call"},
        ]
        for item in server_run:
            with self.subTest(server=item["type"]):
                for output, expected in (
                    ([item], C.COMPLETED),
                    ([item, message()], C.COMPLETED),
                ):
                    result = responses(output=output)
                    self.assertEqual(response.classify_result(result).outcome, expected)
                added = {"type": "response.output_item.added", "item": item}
                done = {"type": "response.output_item.done", "item": item}
                self.assertEqual(response.chunk_seen(added), Seen.OTHER)
                self.assertEqual(response.chunk_seen(done), Seen.OTHER)
        for item in client_run:
            with self.subTest(client=item["type"]):
                result = responses(output=[message(), item])
                self.assertEqual(response.classify_result(result).outcome, C.TOOL_CALL)
                added = {"type": "response.output_item.added", "item": item}
                self.assertEqual(response.chunk_seen(added), Seen.TOOL)

    def test_incomplete_is_split_by_the_reason_the_provider_gives(self):
        for reason, expected in (
            ("max_output_tokens", C.TRUNCATED),
            ("length", C.TRUNCATED),
            ("max_tokens", C.TRUNCATED),
            ("content_filter", C.FILTERED),
            ("something_new", C.INCOMPLETE),
            (None, C.INCOMPLETE),
        ):
            with self.subTest(reason=reason):
                details = None if reason is None else {"reason": reason}
                result = responses("incomplete", incomplete_details=details)
                self.assertEqual(response.classify_result(result).outcome, expected)

    def test_a_failed_result_carries_a_class_from_its_error_code(self):
        for code, expected in (
            ("server_error", FailureClass.SERVER),
            ("rate_limit_exceeded", FailureClass.THROTTLED),
            ("content_filter", FailureClass.BLOCKED_PROMPT),
            ("503", FailureClass.SERVER),
            ("anything else", FailureClass.OTHER),
        ):
            with self.subTest(code=code):
                result = responses("failed", error={"code": code, "message": "words"})
                self.assertEqual(
                    response.classify_result(result), Verdict(C.FAILED, expected)
                )
        self.assertEqual(
            response.classify_result(responses("failed")),
            Verdict(C.FAILED, FailureClass.OTHER),
        )

    def test_results_that_have_not_ended_or_cannot_be_read_are_unknown(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError(name)

        for label, result in (
            ("queued", responses("queued")),
            ("in progress", responses("in_progress")),
            ("nothing", None),
            ("not a response", "text"),
            ("hostile", Hostile()),
        ):
            with self.subTest(label):
                self.assertEqual(response.classify_result(result), Verdict(C.UNKNOWN))
        self.assertEqual(
            response.classify_result(responses("cancelled")), Verdict(C.CANCELLED)
        )


class ChatTests(unittest.TestCase):
    def test_a_choice_is_named_by_its_finish_reason_and_content(self):
        calls = [{"function": {"name": "lookup"}}]
        cases = {
            "text": (choice(content="hi"), C.COMPLETED),
            "no content": (choice(content=None), C.EMPTY),
            "empty text": (choice(content=""), C.EMPTY),
            "parts": (choice(content=[{"type": "text"}]), C.COMPLETED),
            "refusal": (choice(content=None, refusal="no"), C.REFUSED),
            "text beside a refusal": (choice(content="x", refusal="no"), C.REFUSED),
            "calls": (choice(content=None, tool_calls=calls), C.TOOL_CALL),
            "calls under stop": (choice("stop", tool_calls=calls), C.TOOL_CALL),
            "tool reason": (choice("tool_calls"), C.TOOL_CALL),
            "length": (choice("length", content="x"), C.TRUNCATED),
            "max tokens": (choice("max_tokens"), C.TRUNCATED),
            "filtered": (choice("content_filter", content="x"), C.FILTERED),
            "no reason": (choice(None, content="x"), C.UNKNOWN),
            "an unknown reason": (choice("novel", content="x"), C.UNKNOWN),
        }
        for label, (one, expected) in cases.items():
            with self.subTest(label):
                result = response.classify_result(chat(one))
                self.assertEqual(result.outcome, expected)

    def test_empty_needs_every_choice_to_be_a_definitive_nothing(self):
        nothing, text = choice(content=None), choice(content="hi")
        unclear = choice("novel")
        cases = {
            "all empty": ((nothing, nothing), C.EMPTY),
            "empty and unknown": ((nothing, unclear), C.UNKNOWN),
            "empty and text": ((nothing, text), C.COMPLETED),
            "text and a limit": ((text, choice("length")), C.TRUNCATED),
            "no choices": ((), C.UNKNOWN),
        }
        for label, (choices, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    response.classify_result(chat(*choices)).outcome, expected
                )

    def test_a_redacted_message_is_never_judged_by_its_text(self):
        # With message logging off LiteLLM puts one constant in every field that
        # is not None, so an empty string and real text look alike, and audio
        # and images are dropped. Only what was relayed can say what it held.
        calls = [{"function": {"name": "lookup", "arguments": REDACTED_BY_LITELLM}}]
        Context = response.Context
        text = chat(choice(content=REDACTED_BY_LITELLM))
        hollow = chat(choice(content=None))
        cases = {
            "no relay data": (text, Context(redacted=True), C.UNKNOWN),
            "nothing relayed, inexact": (
                text,
                Context(redacted=True, exact=False),
                C.UNKNOWN,
            ),
            "nothing relayed, exact": (
                text,
                Context(redacted=True, exact=True),
                C.EMPTY,
            ),
            "text relayed": (text, Context(True, Seen.TEXT, False), C.COMPLETED),
            "audio relayed": (hollow, Context(True, Seen.OTHER, False), C.COMPLETED),
            "refusal relayed": (text, Context(True, Seen.REFUSAL, True), C.REFUSED),
            "a refusal field survives": (
                chat(choice(content=None, refusal=REDACTED_BY_LITELLM)),
                Context(redacted=True),
                C.REFUSED,
            ),
            "no content, inexact": (hollow, Context(redacted=True), C.UNKNOWN),
            "no content, exact": (hollow, Context(True, Seen.NONE, True), C.EMPTY),
            "calls survive": (
                chat(choice(content=REDACTED_BY_LITELLM, tool_calls=calls)),
                Context(redacted=True),
                C.TOOL_CALL,
            ),
            "reason survives": (
                chat(choice("length", content=REDACTED_BY_LITELLM)),
                Context(redacted=True),
                C.TRUNCATED,
            ),
        }
        for label, (result, context, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    response.classify_result(result, context).outcome, expected
                )
        # The same object without redaction is judged as before.
        self.assertEqual(
            response.classify_result(text, Context(redacted=False)).outcome,
            C.COMPLETED,
        )

    def test_a_redacted_responses_result_keeps_types_but_not_text(self):
        Context = response.Context
        text = responses(output=[message(REDACTED_BY_LITELLM)])
        refusal_part = responses(
            output=[
                {
                    "type": "message",
                    "content": [{"type": "refusal", "refusal": REDACTED_BY_LITELLM}],
                }
            ]
        )
        cases = {
            "unproven": (text, Context(redacted=True), C.UNKNOWN),
            "text relayed": (text, Context(True, Seen.TEXT, True), C.COMPLETED),
            "exact nothing": (text, Context(True, Seen.NONE, True), C.EMPTY),
            "a typed refusal": (refusal_part, Context(redacted=True), C.REFUSED),
            "a server tool": (
                responses(output=[{"type": "web_search_call"}]),
                Context(redacted=True),
                C.COMPLETED,
            ),
            "a client tool": (
                responses(output=[{"type": "function_call"}]),
                Context(redacted=True),
                C.TOOL_CALL,
            ),
        }
        for label, (result, context, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    response.classify_result(result, context).outcome, expected
                )

    def test_redaction_is_found_from_litellms_rule_or_its_constant(self):
        plain = chat(choice(content="hi"))
        marked = chat(choice(content=REDACTED_BY_LITELLM))
        parts = responses(output=[message(REDACTED_BY_LITELLM)])
        for flag, details, result, expected in (
            (False, {}, plain, False),
            (False, {}, marked, True),
            (False, {}, parts, True),
            (True, {}, plain, True),
            (None, "not details", plain, False),
        ):
            with (
                self.subTest(flag=flag, result=str(result)[:20]),
                patch.object(litellm, "turn_off_message_logging", bool(flag)),
            ):
                self.assertIs(response.redaction_applies(details, result), expected)

        # What cannot be read is taken as redacted: unknown beats a guess.
        with patch.object(
            response, "should_redact_message_logging", side_effect=RuntimeError("bug")
        ):
            self.assertTrue(response.redaction_applies({}, plain))


class StreamTests(unittest.TestCase):
    def test_chunks_report_kinds_of_output_and_nothing_else(self):
        text = {"type": "response.output_text.delta", "delta": "x"}
        cases = {
            "text": (text, Seen.TEXT),
            "empty text": ({**text, "delta": ""}, Seen.NONE),
            "refusal": ({"type": "response.refusal.delta", "delta": "n"}, Seen.REFUSAL),
            "arguments": (
                {"type": "response.function_call_arguments.delta", "delta": "{"},
                Seen.TOOL,
            ),
            "a tool item": (
                {
                    "type": "response.output_item.added",
                    "item": {"type": "function_call"},
                },
                Seen.TOOL,
            ),
            "a message item": (
                {"type": "response.output_item.added", "item": {"type": "message"}},
                Seen.NONE,
            ),
            "lifecycle": ({"type": "response.created"}, Seen.NONE),
            "terminal": ({"type": "response.completed", "response": {}}, Seen.NONE),
            "chat text": ({"choices": [{"delta": {"content": "x"}}]}, Seen.TEXT),
            "chat role": ({"choices": [{"delta": {"role": "assistant"}}]}, Seen.NONE),
            "chat calls": (
                {"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]},
                Seen.TOOL,
            ),
            "chat stop": (
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                Seen.NONE,
            ),
            "no chunk": (None, Seen.NONE),
        }
        for label, (chunk, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(response.chunk_seen(chunk), expected)

    def test_a_final_nothing_after_relayed_output_is_a_contradiction(self):
        empty = Verdict(C.EMPTY)
        self.assertEqual(response.reconcile(empty, Seen.NONE), empty)
        self.assertEqual(response.reconcile(empty, Seen.TEXT), Verdict(C.UNKNOWN))

    def test_a_converted_refusal_is_recognized_from_the_events_it_came_in(self):
        done = Verdict(C.COMPLETED)
        reconcile = response.reconcile
        self.assertEqual(reconcile(done, Seen.REFUSAL), Verdict(C.REFUSED))
        self.assertEqual(reconcile(done, Seen.REFUSAL | Seen.TEXT), done)
        self.assertEqual(reconcile(done, Seen.NONE), done)
        failed = Verdict(C.FAILED, FailureClass.SERVER)
        self.assertEqual(reconcile(failed, Seen.TEXT), failed)


def status_error(cls, **fields):
    return cls(message="words", model="astra", llm_provider="azure", **fields)


def from_provider(error, status):
    """An error as LiteLLM maps one from the provider's own HTTP answer."""
    setattr(error, PROVIDER_ORIGIN_STATUS_ATTRIBUTE, status)
    return error


def with_status(error, status):
    """An error whose status LiteLLM replaced after it chose the class."""
    error.status_code = status
    return error


class FailureTests(unittest.TestCase):
    def test_codes_decide_before_status_or_class(self):
        def api(status, **body):
            return litellm.APIError(status, "words", "azure", "astra", body=body)

        cases = {
            FailureClass.BLOCKED_PROMPT: [
                api(400, code="content_filter"),
                api(400, innererror={"code": "ResponsibleAIPolicyViolation"}),
                api(200, error={"code": "content_policy_violation"}),
                status_error(litellm.ContentPolicyViolationError),
            ],
            FailureClass.TOO_LARGE: [
                api(400, code="context_length_exceeded"),
                api(413),
                status_error(litellm.ContextWindowExceededError),
            ],
            FailureClass.UNSUPPORTED_TOOLS: [
                api(400, code="invalid_value", param="tools[0].function"),
                api(422, param="tool_choice"),
                api(400, param="parallel_tool_calls"),
            ],
            FailureClass.VALIDATION: [
                api(400, code="invalid_value", param="temperature"),
                api(400),
                api(422, type="invalid_request_error"),
                api(200, type="invalid_request_error"),
                status_error(litellm.BadRequestError),
            ],
            FailureClass.AUTH: [
                api(401),
                api(403, code="AccessDenied"),
                api(200, code="invalid_api_key"),
                status_error(litellm.AuthenticationError),
            ],
            FailureClass.NOT_FOUND: [
                api(404),
                api(200, code="DeploymentNotFound"),
                status_error(litellm.NotFoundError),
            ],
            FailureClass.CONFLICT: [api(409)],
            FailureClass.THROTTLED: [
                api(429),
                api(200, type="rate_limit_error"),
                status_error(litellm.RateLimitError),
                RouterRateLimitError("astra", 1.0, True, []),
            ],
            FailureClass.TIMEOUT: [
                api(408),
                api(504),
                status_error(litellm.Timeout),
            ],
            FailureClass.SERVER: [
                from_provider(api(500), 500),
                from_provider(api(503), 503),
                api(503, code="service_unavailable"),
                api(200, code="server_error"),
                from_provider(status_error(litellm.ServiceUnavailableError), 503),
                from_provider(status_error(litellm.InternalServerError), 500),
            ],
            # LiteLLM's own 5xx: no provider answer stands behind it.
            FailureClass.ADAPTER: [
                api(500),
                status_error(litellm.ServiceUnavailableError),
                status_error(litellm.InternalServerError),
                status_error(litellm.BadGatewayError),
                litellm.APIConnectionError(
                    message="words", llm_provider="azure", model="astra"
                ),
                litellm.exceptions.MidStreamFallbackError("words", "astra", "azure"),
                with_status(status_error(litellm.ServiceUnavailableError), 402),
                with_status(status_error(litellm.InternalServerError), 402),
                with_status(status_error(litellm.BadGatewayError), 402),
                with_status(status_error(litellm.APIConnectionError), 402),
            ],
            FailureClass.OTHER: [
                api(200),
                RuntimeError("words"),
            ],
        }
        for expected, errors in cases.items():
            for error in errors:
                with self.subTest(expected=expected.value, error=type(error).__name__):
                    self.assertEqual(response.classify_error(error), expected)

    def test_a_dropped_connection_or_timeout_in_the_cause_chain_counts(self):
        request = httpx.Request("POST", "http://127.0.0.1/")
        for cause, expected in (
            (httpx.ReadError("words", request=request), FailureClass.CONNECTION),
            (httpx.RemoteProtocolError("words"), FailureClass.CONNECTION),
            (httpx.ReadTimeout("words", request=request), FailureClass.TIMEOUT),
            (TimeoutError("words"), FailureClass.TIMEOUT),
            # No transport evidence: only LiteLLM's own status of 500 is left,
            # and the provider answered nothing.
            (ValueError("words"), FailureClass.ADAPTER),
        ):
            with self.subTest(cause=type(cause).__name__):
                error = litellm.APIConnectionError(
                    message="words", llm_provider="azure", model="astra"
                )
                error.__cause__ = cause
                # LiteLLM reports such errors as 500; the cause is the evidence.
                self.assertEqual(response.classify_error(error), expected)

    def test_a_mid_stream_wrapper_is_classified_by_the_error_it_wraps(self):
        request = httpx.Request("POST", "http://127.0.0.1/")

        def wrap(original):
            return litellm.exceptions.MidStreamFallbackError(
                "words", "astra", "azure", original_exception=original
            )

        dropped = litellm.APIConnectionError(
            message="words", llm_provider="azure", model="astra"
        )
        dropped.__cause__ = httpx.ReadError("words", request=request)
        cases = {
            "a mid-stream 429": (
                wrap(status_error(litellm.RateLimitError)),
                FailureClass.THROTTLED,
            ),
            "a provider 500": (
                wrap(from_provider(status_error(litellm.InternalServerError), 500)),
                FailureClass.SERVER,
            ),
            "a dropped connection": (wrap(dropped), FailureClass.CONNECTION),
            "a filter": (
                wrap(status_error(litellm.ContentPolicyViolationError)),
                FailureClass.BLOCKED_PROMPT,
            ),
            "wrapped twice": (
                wrap(wrap(status_error(litellm.RateLimitError))),
                FailureClass.THROTTLED,
            ),
            "nothing behind it": (wrap(None), FailureClass.ADAPTER),
        }
        for label, (error, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(response.classify_error(error), expected)

    def test_a_cycle_in_the_causes_or_a_foreign_value_cannot_break_it(self):
        one, other = RuntimeError("one"), RuntimeError("two")
        one.__cause__, other.__cause__ = other, one
        self.assertEqual(response.classify_error(one), FailureClass.OTHER)
        self.assertEqual(response.classify_error("a string"), FailureClass.OTHER)
        self.assertEqual(response.classify_error(None), FailureClass.OTHER)

    def test_the_message_is_never_read(self):
        error = litellm.APIError(
            200,
            "content_filter 429 DeploymentNotFound context_length_exceeded",
            "azure",
            "astra",
        )
        self.assertEqual(response.classify_error(error), FailureClass.OTHER)

    def test_only_code_shaped_values_are_kept_as_evidence(self):
        error = litellm.APIError(
            400,
            "words",
            "azure",
            "astra",
            body={"code": "a sentence with words", "type": "x" * 200},
        )
        evidence = response._evidence_of_fields(error, cause=error)
        self.assertFalse(
            [code for code in evidence.codes if not re.fullmatch(r"[a-z0-9_.-]+", code)]
        )
        self.assertNotIn("a sentence with words", evidence.codes)


class FailureVerdictTests(unittest.TestCase):
    def test_a_filter_after_output_is_a_filtered_completion(self):
        blocked = status_error(litellm.ContentPolicyViolationError)
        cases = {
            "before any output": (
                Seen.NONE,
                Verdict(C.FAILED, FailureClass.BLOCKED_PROMPT),
            ),
            "after text": (Seen.TEXT, Verdict(C.FILTERED, after_output=True)),
            "after a tool call": (Seen.TOOL, Verdict(C.FILTERED, after_output=True)),
            # A field whose text was redacted is not proof of relayed output.
            "after a hidden field only": (
                Seen.HIDDEN,
                Verdict(C.FAILED, FailureClass.BLOCKED_PROMPT),
            ),
        }
        for label, (seen, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(response.failure_verdict(blocked, seen), expected)

    def test_other_failures_keep_their_class_and_note_output(self):
        server = from_provider(status_error(litellm.InternalServerError), 500)
        self.assertEqual(
            response.failure_verdict(server, Seen.TEXT),
            Verdict(C.FAILED, FailureClass.SERVER, after_output=True),
        )
        self.assertEqual(
            response.failure_verdict(server, Seen.NONE),
            Verdict(C.FAILED, FailureClass.SERVER),
        )
        self.assertEqual(
            response.failure_verdict(None, Seen.NONE),
            Verdict(C.FAILED, FailureClass.OTHER),
        )


class NativeChatProgressTests(unittest.TestCase):
    def test_the_wrapper_state_names_kinds_and_nothing_else(self):
        class Wrapper:
            response_uptil_now = ""
            _emitted_disqualifying_content = False

        wrapper = Wrapper()
        self.assertEqual(response.wrapper_seen(wrapper), Seen.NONE)
        wrapper.response_uptil_now = "  \n"
        self.assertEqual(response.wrapper_seen(wrapper), Seen.NONE)
        wrapper.response_uptil_now = "private-text"
        self.assertEqual(response.wrapper_seen(wrapper), Seen.TEXT)
        wrapper._emitted_disqualifying_content = True
        self.assertEqual(response.wrapper_seen(wrapper), Seen.TEXT | Seen.OTHER)
        self.assertEqual(response.wrapper_seen(object()), Seen.NONE)
