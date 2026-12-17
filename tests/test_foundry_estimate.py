import base64
import json
import math
from typing import Any
import unittest

from scripts import foundry_estimate as estimate_module
from scripts.foundry_estimate import EstimatorSettings, TokenEstimator, measure_body

SETTINGS = EstimatorSettings()


def quarter(text):
    """A stand-in tokenizer: four characters per token."""
    return len(text) // 4


def tool(index):
    """A Copilot-style function tool with a JSON schema."""
    return {
        "type": "function",
        "name": f"tool_{index}",
        "description": "Edit a file in the workspace by replacing exact text.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute file path."},
                "old_str": {"type": "string", "description": "Text to replace."},
                "new_str": {"type": "string", "description": "Replacement text."},
            },
            "required": ["path", "old_str", "new_str"],
        },
    }


def agent_history(turns, *, output_bytes=2_000):
    """A Responses API input with messages, tool calls and tool results."""
    items: list[dict[str, Any]] = [
        {"role": "developer", "content": "Follow the repository rules."}
    ]
    for turn in range(turns):
        items += [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": f"Step {turn}"}],
            },
            {
                "type": "reasoning",
                "id": f"rs_{turn}",
                "summary": [],
                "encrypted_content": base64.b64encode(b"r" * 300).decode(),
            },
            {
                "type": "function_call",
                "call_id": f"call_{turn}",
                "name": "tool_1",
                "arguments": json.dumps({"path": "/src/main.py", "old_str": "a"}),
            },
            {
                "type": "function_call_output",
                "call_id": f"call_{turn}",
                "output": "x" * output_bytes,
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done with that step."}],
            },
        ]
    return items


class MeasureTests(unittest.TestCase):
    def test_counts_every_part_of_an_agentic_request(self):
        body = {
            "instructions": "You are a coding agent.",
            "input": agent_history(3),
            "tools": [tool(i) for i in range(5)],
            "text": {"format": {"type": "json_schema", "schema": {"type": "object"}}},
        }

        measure = measure_body(body)

        self.assertEqual(measure.tools, 5)
        self.assertEqual(measure.items, 1 + 3 * 4)  # reasoning items are not framed
        self.assertEqual(measure.encrypted_bytes, 3 * 400)
        # Tool outputs dominate the text: 3 x 2,000 bytes.
        self.assertGreater(measure.text_bytes, 6_000)
        self.assertEqual(measure.instruction_bytes, len("You are a coding agent."))
        # Tool definitions and the output schema are kept apart.
        self.assertGreater(measure.schema_bytes, 5 * 300)

    def test_identifiers_are_not_counted_as_text(self):
        with_ids = measure_body(
            {
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": "c" * 500,
                        "output": "ok",
                    }
                ]
            }
        )
        self.assertEqual(with_ids.text_bytes, 2)

    def test_images_cost_a_fixed_amount_not_their_base64_size(self):
        image = "data:image/png;base64," + "A" * 4_000_000
        body = {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "What is this?"},
                        {"type": "input_image", "image_url": image},
                        {"type": "input_image", "image_url": image, "detail": "low"},
                    ],
                }
            ]
        }
        measure = measure_body(body)

        self.assertEqual((measure.images, measure.low_detail_images), (2, 1))
        self.assertLess(measure.raw_tokens(), 100)
        self.assertEqual(measure.media_tokens(1536), 1536 + 85)

    def test_screenshots_and_generated_images_are_media_not_text(self):
        screenshot = "data:image/png;base64," + "A" * 600_000
        body = {
            "input": [
                {
                    "type": "computer_call_output",
                    "call_id": "c1",
                    "output": {"type": "computer_screenshot", "image_url": screenshot},
                },
                {"type": "image_generation_call", "id": "ig", "result": "B" * 400_000},
            ]
        }
        measure = measure_body(body, quarter)

        self.assertEqual(measure.images, 2)
        self.assertLess(measure.text_tokens or 0, 10)
        estimate = TokenEstimator(counter=quarter).estimate("astra", body, SETTINGS)
        self.assertLess(estimate.input_lower_bound(), 10)

    def test_reasoning_summaries_are_reserved_but_not_relied_on(self):
        summary = "I considered the options at length. " * 500
        body = {
            "input": [
                {
                    "type": "reasoning",
                    "id": "rs",
                    "summary": [{"type": "summary_text", "text": summary}],
                }
            ]
        }
        estimate = TokenEstimator(counter=quarter).estimate("astra", body, SETTINGS)

        self.assertGreaterEqual(estimate.input_tokens, len(summary) // 4)
        self.assertEqual(estimate.input_lower_bound(), 0)

    def test_chat_completions_bodies_are_measured_too(self):
        body = {
            "messages": [
                {"role": "system", "content": "Be brief."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:,", "detail": "low"},
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "f", "arguments": "{}"}}],
                },
            ],
            "functions": [{"name": "f", "parameters": {}}],
        }
        measure = measure_body(body)
        self.assertEqual(
            (measure.items, measure.tools, measure.low_detail_images), (3, 1, 1)
        )


class EstimatorTests(unittest.TestCase):
    def setUp(self):
        self.estimator = TokenEstimator()

    def test_large_history_is_estimated_from_the_whole_body(self):
        small = self.estimator.estimate("astra", {"input": agent_history(1)}, SETTINGS)
        large = self.estimator.estimate(
            "astra", {"input": agent_history(200)}, SETTINGS
        )

        self.assertGreater(large.input_tokens, 150 * small.input_tokens)
        # 200 tool outputs of 2,000 bytes at 3 bytes per token.
        self.assertGreater(large.input_tokens, 200 * 2_000 / 3)
        self.assertEqual(large.input_reserved, round(large.input_tokens * 1.1 + 0.5))

    def test_output_reservation_policies(self):
        body = {"input": "hi", "max_output_tokens": 128_000}

        def reserve(policy, **options):
            settings = EstimatorSettings(output_reservation=policy, **options)
            return self.estimator.estimate("astra", body, settings).output_reserved

        self.assertEqual(reserve("observed"), 4096)
        self.assertEqual(reserve("maximum"), 128_000)
        self.assertEqual(reserve("none"), 0)
        self.assertEqual(reserve("observed", expected_output_tokens=200_000), 128_000)

    def test_observed_output_learns_per_reasoning_effort(self):
        first = self.estimator.estimate("astra", {"input": "x"}, SETTINGS)
        for output in (100, 200, 300, 400, 10_000):
            self.estimator.reconcile("astra", first, 10, output, None)

        high = self.estimator.estimate(
            "astra", {"input": "x", "reasoning": {"effort": "high"}}, SETTINGS
        )
        default = self.estimator.estimate("astra", {"input": "x"}, SETTINGS)

        # The default effort's 90th percentile, close to its largest sample.
        self.assertGreater(default.output_reserved, 5_000)
        self.assertLessEqual(default.output_reserved, 10_000)
        # "high" has no history of its own and borrows the pooled history.
        self.assertEqual(high.output_reserved, default.output_reserved)
        self.assertEqual(high.effort, "high")

    def test_known_continuation_adds_the_remembered_context(self):
        self.estimator.remember("resp_1", 250_000)
        body = {
            "previous_response_id": "resp_1",
            "input": [{"role": "user", "content": "go"}],
        }

        continued = self.estimator.estimate("astra", body, SETTINGS)

        self.assertEqual(continued.continuation, "known")
        self.assertEqual(continued.prior_context_tokens, 250_000)
        self.assertGreater(continued.input_tokens, 250_000)
        self.assertLess(continued.input_tokens, 250_100)
        # Remembered context is Azure's own count and needs no tolerance.
        self.assertGreaterEqual(continued.input_lower_bound(), 250_000)

    def test_unknown_continuation_is_partial_and_assumes_a_typical_request(self):
        first = self.estimator.estimate("astra", {"input": "x"}, SETTINGS)
        for actual in (40_000, 50_000, 60_000):
            self.estimator.reconcile("astra", first, actual, 10, None)

        unknown = self.estimator.estimate(
            "astra", {"previous_response_id": "resp_lost", "input": "next"}, SETTINGS
        )
        server_side = self.estimator.estimate(
            "astra", {"conversation": "conv_1", "input": "next"}, SETTINGS
        )

        self.assertEqual(
            (unknown.continuation, unknown.confidence), ("unknown", "partial")
        )
        self.assertEqual(unknown.input_tokens, 50_000)
        self.assertEqual(server_side.continuation, "unknown")

    def test_continuations_are_matched_on_the_canonical_id(self):
        estimator = TokenEstimator(canonical_id=lambda rid: rid.split(":")[-1])
        estimator.remember("logged:resp_1", 9_000)

        continued = estimator.estimate(
            "astra", {"previous_response_id": "sent:resp_1", "input": "x"}, SETTINGS
        )

        self.assertEqual(continued.continuation, "known")
        self.assertEqual(continued.prior_context_tokens, 9_000)

    def test_continuations_carry_visible_output_but_not_reasoning(self):
        first = self.estimator.estimate("astra", {"input": "plan"}, SETTINGS)
        self.estimator.reconcile(
            "astra",
            first,
            20_000,
            9_000,
            "resp_r",
            reasoning_tokens=8_000,
        )

        continued = self.estimator.estimate(
            "astra", {"previous_response_id": "resp_r", "input": "go"}, SETTINGS
        )

        self.assertEqual(continued.prior_context_tokens, 21_000)

    def test_reasoning_tokens_from_responses_and_chat_usage(self):
        class Details:
            reasoning_tokens = 30

        class Chat:
            completion_tokens_details = Details()

        responses = {"output_tokens_details": {"reasoning_tokens": 12}}
        self.assertEqual(estimate_module.reasoning_tokens(responses), 12)
        self.assertEqual(estimate_module.reasoning_tokens(Chat()), 30)
        self.assertEqual(estimate_module.reasoning_tokens({"output_tokens": 5}), 0)
        self.assertEqual(estimate_module.reasoning_tokens(None), 0)

    def test_continuations_do_not_move_the_calibration(self):
        """A continuation's error lies mostly in context, not in its new text."""
        self.estimator.remember("resp_c", 100_000)
        body = {"previous_response_id": "resp_c", "input": "short tool output"}
        for _ in range(7):
            turn = self.estimator.estimate("astra", body, SETTINGS)
            # Azure counted 1% more context than remembered.
            self.estimator.reconcile("astra", turn, 101_000 + 6, 100, None)

        self.assertEqual(self.estimator.calibration("astra").ratio, 1.0)
        self.assertEqual(self.estimator.calibration("astra").samples, 0)

    def test_media_requests_do_not_move_the_calibration(self):
        body = {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "describe " * 50},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,AA",
                        },
                    ],
                }
            ]
        }
        for _ in range(20):
            turn = self.estimator.estimate("astra", body, SETTINGS)
            self.estimator.reconcile("astra", turn, 400, 50, None)

        self.assertEqual(self.estimator.calibration("astra").samples, 0)

    def test_refusal_bound_ignores_calibration_upward_and_guesses(self):
        estimator = TokenEstimator(counter=quarter)
        estimator.calibration("astra").ratio = 3.0
        estimator.calibration("astra").samples = 10
        fresh = estimator.estimate("astra", {"input": "x" * 360_000}, SETTINGS)

        # Calibrated estimate is 270,000, but a refusal relies on the counted
        # 90,000 less the tolerance, which calibration does not narrow.
        self.assertEqual(fresh.input_tokens, 270_000)
        self.assertEqual(fresh.input_lower_bound(), math.floor(90_000 * 0.9))

        for actual in (50_000, 60_000, 70_000):
            estimator.calibration("astra").recent_inputs.append(actual)
        unknown = estimator.estimate(
            "astra", {"previous_response_id": "resp_gone", "input": "go"}, SETTINGS
        )
        self.assertEqual(unknown.input_tokens, 60_000)
        self.assertLess(unknown.input_lower_bound(), 10)

    def test_calibration_below_one_scales_the_bound_down(self):
        estimator = TokenEstimator(counter=quarter)
        estimator.calibration("astra").ratio = 0.5
        estimate = estimator.estimate("astra", {"input": "x" * 40_000}, SETTINGS)

        self.assertEqual(estimate.input_lower_bound(), math.floor(5_000 * 0.9))

    def test_without_a_tokenizer_text_never_causes_a_refusal(self):
        """Bytes cannot bound tokens from below: one token can be 80 bytes."""
        estimate = self.estimator.estimate(
            "astra", {"input": ("=" * 80 + "\n") * 5_000}, SETTINGS
        )

        self.assertGreater(estimate.input_tokens, 100_000)  # Reserved generously.
        self.assertEqual(estimate.input_lower_bound(), 0)

    def test_a_continuation_does_not_count_resent_instructions_twice(self):
        estimator = TokenEstimator(counter=quarter)
        estimator.remember("resp_1", 100_000)  # Held the old instructions too.
        body = {
            "previous_response_id": "resp_1",
            "instructions": "i" * 60_000,
            "input": "n" * 4_000,
        }

        continued = estimator.estimate("astra", body, SETTINGS)
        fresh = estimator.estimate(
            "astra", {"instructions": "i" * 60_000, "input": "n" * 4_000}, SETTINGS
        )

        self.assertEqual(continued.input_lower_bound(), 100_000 + 900)
        self.assertEqual(fresh.input_lower_bound(), math.floor(16_000 * 0.9))
        # The reservation still counts them, which errs on the safe side.
        self.assertGreater(continued.input_tokens, 115_000)

    def test_tool_schemas_count_towards_the_reservation_only(self):
        estimator = TokenEstimator(counter=quarter)
        body = {"input": "x" * 400, "tools": [tool(i) for i in range(50)]}

        estimate = estimator.estimate("astra", body, SETTINGS)

        self.assertGreater(estimate.input_tokens, 50 * 75)
        self.assertEqual(estimate.input_lower_bound(), 90)

    def test_inline_files_are_not_counted_by_their_base64_size(self):
        pdf = "A" * 200_000  # 150 KB decoded
        body = {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_file", "file_data": pdf, "filename": "a.pdf"}
                    ],
                }
            ]
        }
        estimate = self.estimator.estimate("astra", body, SETTINGS)

        # 150 KB at 12 bytes per token, plus the file name.
        self.assertAlmostEqual(estimate.media_tokens, 12_500, delta=2)
        self.assertLess(estimate.input_lower_bound(), 100)

    def test_many_images_cost_at_least_low_detail_when_refusing(self):
        parts = [{"type": "input_image", "image_url": "data:,"} for _ in range(45)]
        body = {"input": [{"role": "user", "content": parts}]}
        estimate = self.estimator.estimate("astra", body, SETTINGS)

        self.assertEqual(estimate.media_tokens, 45 * 1536)
        self.assertLess(estimate.input_lower_bound(), 45 * 85 + 50)

    def test_unknown_reasoning_efforts_share_one_history(self):
        for effort in ("weird-1", "weird-2", "weird-3"):
            turn = self.estimator.estimate(
                "astra", {"input": "x", "reasoning": {"effort": effort}}, SETTINGS
            )
            self.estimator.reconcile("astra", turn, 10, 10, None)

        self.assertEqual(set(self.estimator.calibration("astra").outputs), {"other"})

    def test_response_memory_is_bounded(self):
        estimator = TokenEstimator(response_memory=2)
        for index in range(3):
            estimator.remember(f"resp_{index}", index)
        known = estimator.estimate(
            "astra", {"previous_response_id": "resp_0"}, SETTINGS
        )
        self.assertEqual(known.continuation, "unknown")

    def test_calibration_converges_on_reported_input_tokens(self):
        """Estimator accuracy against upstream usage metadata."""
        body = {"input": agent_history(20), "tools": [tool(i) for i in range(10)]}
        # Suppose Azure's tokenizer packs 4.2 bytes per token on this traffic.
        raw = measure_body(body).raw_tokens()
        actual = round(raw * estimate_module.BYTES_PER_TOKEN / 4.2)

        errors: list[float] = []
        for _ in range(8):
            guess = self.estimator.estimate("astra", body, SETTINGS)
            error = self.estimator.reconcile("astra", guess, actual, 500, None)
            assert error is not None
            errors.append(error)

        self.assertGreater(errors[0], 0.3)  # Uncalibrated: errs high, as intended.
        self.assertLess(abs(errors[-1]), 0.01)
        calibrated = self.estimator.estimate("astra", body, SETTINGS)
        self.assertEqual(calibrated.confidence, "calibrated")
        report = self.estimator.describe("astra", SETTINGS)
        self.assertEqual(report["calibration_samples"], 8)
        self.assertLess(abs(report["last_input_error"]), 0.01)

    def test_calibration_is_stable_when_many_requests_settle_together(self):
        """Concurrent requests are all estimated before any of them settles."""
        body = {"input": "x" * 40_000}
        guesses = [self.estimator.estimate("astra", body, SETTINGS) for _ in range(18)]
        actual = 10_000  # 4 bytes per token, against the estimator's 3.

        for guess in guesses:
            self.estimator.reconcile("astra", guess, actual, 200, None)

        self.assertAlmostEqual(
            self.estimator.calibration("astra").ratio, 0.75, places=3
        )
        settled = self.estimator.estimate("astra", body, SETTINGS)
        self.assertAlmostEqual(settled.input_tokens, actual, delta=2)

    def test_calibration_is_per_deployment_and_bounded(self):
        body = {"input": "y" * 3_000}
        guess = self.estimator.estimate("astra", body, SETTINGS)
        self.estimator.reconcile("astra", guess, 1_000_000, 1, None)

        self.assertEqual(self.estimator.calibration("astra").ratio, 5.0)
        self.assertEqual(self.estimator.calibration("sol").ratio, 1.0)

    def test_usage_shapes_from_responses_and_chat(self):
        self.assertEqual(
            estimate_module.usage_tokens({"input_tokens": 5, "output_tokens": 7}),
            (5, 7),
        )

        class Chat:
            prompt_tokens = 3
            completion_tokens = 4

        self.assertEqual(estimate_module.usage_tokens(Chat()), (3, 4))
        self.assertIsNone(estimate_module.usage_tokens({"input_tokens": 5}))
        self.assertIsNone(estimate_module.usage_tokens(None))
