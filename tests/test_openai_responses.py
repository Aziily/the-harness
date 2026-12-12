"""Offline unit and integration tests for the `openai_responses` (/v1/responses) backend."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch

import helpers  # noqa: F401
from harness import providers
from harness.core.http import Preempted, RequestCancellation
from harness.runtime.decision.model import (
    BUILT_IN,
    ChatModel,
    _read_responses_sse,
    chat_url,
    endpoint_url,
    responses_sse_transport,
    uses_native_tools_config,
)
from harness.runtime.safety.isolation import endpoints as isolation_endpoints
from harness.services.registry import PROTOCOLS


def _sse_lines(events: list[tuple[str | None, object]]) -> list[bytes]:
    out: list[bytes] = []
    for ev, payload in events:
        if ev is None:
            out.append(f": {payload}\n".encode("utf-8"))
            continue
        if ev:
            out.append(f"event: {ev}\n".encode("utf-8"))
        data = payload if isinstance(payload, str) else json.dumps(payload)
        out.append(f"data: {data}\n".encode("utf-8"))
        out.append(b"\n")
    return out


class OpenAIResponsesUrlAndConfigTests(unittest.TestCase):
    def test_url_normalization_and_isolation_ssot(self):
        cases = [
            ("https://api.openai.com/v1", "https://api.openai.com/v1/responses"),
            ("https://api.openai.com/v1/", "https://api.openai.com/v1/responses"),
            ("https://api.openai.com", "https://api.openai.com/v1/responses"),
            ("https://api.openai.com/", "https://api.openai.com/v1/responses"),
            ("https://proxy.example.com/custom/v1", "https://proxy.example.com/custom/v1/responses"),
            ("https://proxy.example.com/api/v4", "https://proxy.example.com/api/v4/responses"),
            ("https://api.openai.com/v1/responses", "https://api.openai.com/v1/responses"),
            ("https://api.openai.com/v1/responses/", "https://api.openai.com/v1/responses"),
            ("http://127.0.0.1:8000", "http://127.0.0.1:8000/v1/responses"),
            ("http://127.0.0.1:8000/v1", "http://127.0.0.1:8000/v1/responses"),
        ]
        for base, expected in cases:
            with self.subTest(base=base):
                self.assertEqual(endpoint_url("openai_responses", base), expected)
                self.assertEqual(chat_url("openai_responses", base), expected)

        with self.assertRaisesRegex(ValueError, "openai_responses requires base_url"):
            endpoint_url("openai_responses", None)

        # L4 network isolation uses the shared URL resolver.
        allowlisted = isolation_endpoints({
            "models": {
                "main": {
                    "backend": "openai_responses",
                    "base_url": "https://proxy.example.com:8443/custom/v1",
                    "model": "gpt-5",
                }
            }
        })
        self.assertIn(("proxy.example.com", 8443), allowlisted)

    def test_v1_decisions_opt_in_and_registry_unchanged(self):
        self.assertIn("openai_responses", BUILT_IN)
        self.assertNotIn("openai_responses", PROTOCOLS)

        # Decision 1: default `openai` provider stays on `openai_chat` in v1.
        default_role = providers.model_role({"provider": "openai", "model": "gpt-5"})
        self.assertEqual(default_role["backend"], "openai_chat")
        self.assertEqual(default_role["max_tokens_key"], "max_completion_tokens")

        # Opt-in `openai_responses` omits Chat-only `max_tokens_key`.
        opt_in_role = providers.model_role({"provider": "openai", "model": "gpt-5", "backend": "openai_responses"})
        self.assertEqual(opt_in_role["backend"], "openai_responses")
        self.assertEqual(opt_in_role["base_url"], "https://api.openai.com/v1")
        self.assertEqual(opt_in_role["api_key_env"], "OPENAI_API_KEY")
        self.assertNotIn("max_tokens_key", opt_in_role)

        # models_url strips /responses cleanly.
        self.assertEqual(
            providers.models_url({"provider": "openai", "base_url": "https://api.openai.com/v1/responses"}),
            "https://api.openai.com/v1/models",
        )
        self.assertTrue(uses_native_tools_config({"backend": "openai_responses", "model": "gpt-5"}))


class OpenAIResponsesPayloadTests(unittest.TestCase):
    def test_stateless_payload_tools_multimodal_and_parameter_isolation(self):
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://proxy.example.com/v1",
            "max_output_tokens": 2048,
            "reasoning_effort": "high",
            "temperature": 0.2,
            "stream": True,
            "extra_body": {
                "max_tokens": 999,
                "max_completion_tokens": 888,
                "stream_options": {"include_usage": True},
                "cache_control": {"type": "ephemeral"},
                "usage": {"include": True},
                "previous_response_id": "resp_should_drop",
                "store": True,
                "tool_choice": "auto",
                "parallel_tool_calls": True,
            },
        })
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "python",
                    "description": "Run Python code",
                    "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
                    "strict": True,
                },
            }
        ]
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect this"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAAA", "detail": "high"},
                ],
            }
        ]
        payload = model.payload("You are helpful.", messages, tools=tools)

        self.assertEqual(payload["model"], "gpt-5")
        self.assertEqual(payload["instructions"], "You are helpful.")
        self.assertIs(payload["store"], False)
        self.assertEqual(payload["max_output_tokens"], 2048)
        self.assertEqual(payload["stream"], True)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertIs(payload["parallel_tool_calls"], True)

        # Third-party endpoint does NOT force `include`.
        self.assertNotIn("include", payload)

        # Strict Chat Completions parameter isolation.
        for forbidden in ("max_tokens", "max_completion_tokens", "stream_options", "cache_control", "usage", "previous_response_id"):
            self.assertNotIn(forbidden, payload)

        # Flattened tool schema.
        self.assertEqual(payload["tools"], [{
            "type": "function",
            "name": "python",
            "description": "Run Python code",
            "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
            "strict": True,
        }])

        # Multimodal input preserved directly.
        self.assertEqual(payload["input"], [{
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Inspect this"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA", "detail": "high"},
            ],
        }])

    def test_official_openai_include_and_targeted_degradation(self):
        seen_payloads: list[dict] = []

        def transport(url, headers, payload, timeout):
            seen_payloads.append(dict(payload))
            if len(seen_payloads) == 1:
                raise RuntimeError("Provider HTTP 400: Invalid parameter: 'include' reasoning.encrypted_content not supported")
            return {
                "id": "resp_ok",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 4},
            }

        model = ChatModel({
            "backend": "openai_responses",
            "model": "o3",
            "base_url": "https://api.openai.com/v1",
            "reasoning_effort": "medium",
            "stream": False,
            "retries": 0,
        }, transport=transport)

        reply = model.complete("sys", [{"role": "user", "content": "hi"}])
        self.assertEqual(reply.text, "done")
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0].get("include"), ["reasoning.encrypted_content"])
        self.assertNotIn("include", seen_payloads[1])

        # Subsequent call remembers degradation without an extra round trip.
        reply2 = model.complete("sys", [{"role": "user", "content": "hi again"}])
        self.assertEqual(reply2.text, "done")
        self.assertEqual(len(seen_payloads), 3)
        self.assertNotIn("include", seen_payloads[2])

    def test_arbitrary_http_400_never_blind_retries(self):
        calls = {"count": 0}

        def transport(url, headers, payload, timeout):
            calls["count"] += 1
            raise RuntimeError("Provider HTTP 400: request must include a valid model id")

        model = ChatModel({
            "backend": "openai_responses",
            "model": "bad-model",
            "base_url": "https://api.openai.com/v1",
            "reasoning_effort": "medium",
            "stream": False,
            "retries": 2,
        }, transport=transport)

        with self.assertRaisesRegex(RuntimeError, r"Provider HTTP 400"):
            model.complete("sys", [{"role": "user", "content": "hi"}])
        self.assertEqual(calls["count"], 1)

    def test_http_404_and_405_diagnostic_hint_without_downgrade(self):
        for code in (404, 405):
            with self.subTest(code=code):
                urls_called: list[str] = []

                def transport(url, headers, payload, timeout):
                    urls_called.append(url)
                    raise RuntimeError(f"Provider HTTP {code}: Not Found on /v1/responses")

                model = ChatModel({
                    "backend": "openai_responses",
                    "model": "demo",
                    "base_url": "http://127.0.0.1:8000/v1",
                    "stream": False,
                    "retries": 2,
                }, transport=transport)

                with self.assertRaises(RuntimeError) as ctx:
                    model.complete("sys", [{"role": "user", "content": "hi"}])
                msg = str(ctx.exception)
                self.assertIn(f"Provider HTTP {code}", msg)
                self.assertIn("Not Found on /v1/responses", msg)
                self.assertIn('backend = "openai_chat"', msg)
                self.assertEqual(urls_called, ["http://127.0.0.1:8000/v1/responses"])

    def test_mid_conversation_system_folding_for_strict_providers(self):
        model = ChatModel({
            "backend": "openai_responses",
            "model": "claude-4-sonnet",
            "base_url": "https://proxy.example.com/v1",
        })
        payload = model.payload("initial", [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "ack"},
            {"role": "system", "content": "clock update"},
            {"role": "user", "content": "second"},
        ])
        roles = [item["role"] for item in payload["input"] if item.get("type") == "message"]
        self.assertEqual(roles, ["user", "assistant", "user"])
        self.assertIn("clock update", str(payload["input"][2]["content"]))


class OpenAIResponsesParsingAndSSETests(unittest.TestCase):
    def test_streaming_and_non_streaming_parity_with_annotations_and_cached_tokens(self):
        canonical_response = {
            "id": "resp_123",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "encrypted_content": "enc_blob_1",
                    "summary": [{"type": "summary_text", "text": "Thinking step."}],
                },
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "text": "Hello world!",
                        "annotations": [{"type": "url_citation", "url": "https://example.com", "title": "Example"}],
                    }],
                },
                {
                    "type": "function_call",
                    "id": "fc_item_1",
                    "call_id": "call_abc",
                    "name": "python",
                    "arguments": '{"code": "1+1"}',
                },
            ],
            "usage": {
                "input_tokens": 120,
                "output_tokens": 45,
                "input_tokens_details": {"cached_tokens": 80},
            },
        }
        sse_events = [
            (None, "keep-alive"),
            ("response.created", {"type": "response.created", "response": {"id": "resp_123"}}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_1", "summary": []}}),
            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "Thinking "}),
            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "step."}),
            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": canonical_response["output"][0]}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 1, "item": {"type": "message", "id": "msg_1", "role": "assistant", "content": []}}),
            ("response.content_part.added", {"type": "response.content_part.added", "output_index": 1, "content_index": 0, "part": {"type": "output_text", "text": ""}}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "Hello "}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "world!"}),
            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 1, "item": canonical_response["output"][1]}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 2, "item": {"type": "function_call", "id": "fc_item_1", "call_id": "call_abc", "name": "python", "arguments": ""}}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '{"code": '}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '"1+1"}'}),
            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 2, "item": canonical_response["output"][2]}),
            ("response.completed", {"type": "response.completed", "response": canonical_response}),
            # Intentionally NO trailing [DONE] sentinel per Open Responses spec.
        ]

        streamed_chunks: list[tuple[str, str]] = []

        @contextmanager
        def _fake_open(*args, **kwargs):
            yield _sse_lines(sse_events)

        tools = [{"type": "function", "function": {"name": "python", "parameters": {"type": "object"}}}]

        non_stream_model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
        }, transport=lambda *a, **kw: canonical_response)
        reply_rest = non_stream_model.complete("sys", [{"role": "user", "content": "hi"}], tools=tools)

        stream_model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": True,
        })
        with patch("harness.runtime.decision.model.open_url", _fake_open):
            reply_sse = stream_model.complete(
                "sys",
                [{"role": "user", "content": "hi"}],
                on_text=lambda kind, text: streamed_chunks.append((kind, text)),
                tools=tools,
            )

        self.assertEqual(reply_sse.text, reply_rest.text)
        self.assertEqual(reply_sse.reasoning, reply_rest.reasoning)
        self.assertEqual(reply_sse.reasoning_details, reply_rest.reasoning_details)
        self.assertEqual(reply_sse.tool_calls, reply_rest.tool_calls)
        self.assertEqual(reply_sse.annotations, reply_rest.annotations)
        self.assertEqual(reply_sse.usage, reply_rest.usage)
        self.assertEqual(reply_sse.response_id, "resp_123")
        # call_id (not fc_item_1) is bound to tool_calls[].id.
        self.assertEqual(reply_sse.tool_calls[0]["id"], "call_abc")
        self.assertEqual(reply_sse.usage["cached_tokens"], 80)
        self.assertEqual(reply_sse.usage["finish_reason"], "tool_calls")
        self.assertIn(("", ""), streamed_chunks)
        self.assertIn(("reasoning", "Thinking "), streamed_chunks)
        self.assertIn(("text", "Hello "), streamed_chunks)

    def test_parallel_function_calls_indexed_without_duplication_and_precedence(self):
        # Interleaved deltas for two parallel function_call items, with output_item.done
        # authoritative over deltas and response.completed.response.output empty.
        events = [
            ("response.created", {"type": "response.created", "response": {"id": "resp_par"}}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"type": "function_call", "id": "fc_0", "call_id": "call_0", "name": "tool_a", "arguments": ""}}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 1, "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "tool_b", "arguments": ""}}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"x":'}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"y":'}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": "1}"}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": "2}"}),
            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": {"type": "function_call", "id": "fc_0", "call_id": "call_0", "name": "tool_a", "arguments": '{"x":1}'}}),
            # Leave output_index 1 without output_item.done to verify fallback to accumulated deltas.
            ("response.completed", {"type": "response.completed", "response": {"id": "resp_par", "status": "completed", "output": []}}),
        ]
        body = _read_responses_sse(_sse_lines(events))
        self.assertEqual(len(body["output"]), 2)
        self.assertEqual(body["output"][0]["call_id"], "call_0")
        self.assertEqual(body["output"][0]["arguments"], '{"x":1}')
        self.assertEqual(body["output"][1]["call_id"], "call_1")
        self.assertEqual(body["output"][1]["arguments"], '{"y":2}')

    def test_reasoning_text_delta_and_content_fallback_parity(self):
        # OpenRouter / Open Responses streams raw reasoning via `response.reasoning_text.delta`
        # and returns terminal reasoning items with `summary: []` and `content: [{type: "reasoning_text", text: ...}]`.
        events = [
            ("response.created", {"type": "response.created", "response": {"id": "resp_rt_1"}}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_rt_1", "summary": [], "content": []}}),
            ("response.content_part.added", {"type": "response.content_part.added", "output_index": 0, "content_index": 0, "part": {"type": "reasoning_text", "text": ""}}),
            ("response.reasoning_text.delta", {"type": "response.reasoning_text.delta", "output_index": 0, "item_id": "rs_rt_1", "content_index": 0, "delta": "17 * 23 = "}),
            ("response.reasoning_text.delta", {"type": "response.reasoning_text.delta", "output_index": 0, "item_id": "rs_rt_1", "content_index": 0, "delta": "391."}),
            ("response.reasoning_text.done", {"type": "response.reasoning_text.done", "output_index": 0, "item_id": "rs_rt_1", "content_index": 0, "text": "17 * 23 = 391."}),
            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": {"type": "reasoning", "id": "rs_rt_1", "summary": [], "content": [{"type": "reasoning_text", "text": "17 * 23 = 391."}]}}),
            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 1, "item": {"type": "message", "role": "assistant", "content": []}}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "391"}),
            ("response.completed", {
                "type": "response.completed",
                "response": {
                    "id": "resp_rt_1",
                    "status": "completed",
                    "output": [
                        {"type": "reasoning", "id": "rs_rt_1", "summary": [], "content": [{"type": "reasoning_text", "text": "17 * 23 = 391."}]},
                        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "391"}]},
                    ],
                    "usage": {"input_tokens": 12, "output_tokens": 9},
                },
            }),
        ]
        streamed: list[tuple[str, str]] = []
        streamed_body = _read_responses_sse(_sse_lines(events), on_text=lambda k, t: streamed.append((k, t)))
        self.assertEqual(
            streamed,
            [("reasoning", "17 * 23 = "), ("reasoning", "391."), ("text", "391")],
        )

        # Also verify delta-only fallback (empty terminal output) preserves reasoning_text in item content.
        delta_only_events = events[:-1] + [
            ("response.completed", {"type": "response.completed", "response": {"id": "resp_rt_1", "status": "completed", "output": []}}),
        ]
        delta_only_body = _read_responses_sse(_sse_lines(delta_only_events))

        for body in (streamed_body, delta_only_body):
            m = ChatModel({
                "backend": "openai_responses",
                "model": "openrouter/free",
                "base_url": "https://openrouter.ai/api/v1",
                "stream": False,
            }, transport=lambda *a, **kw: body)
            reply = m.complete("sys", [{"role": "user", "content": "17*23"}])
            self.assertEqual(reply.text, "391")
            self.assertEqual(reply.reasoning, "17 * 23 = 391.")
            self.assertEqual(reply.reasoning_details[0]["id"], "rs_rt_1")

        # When both summary and content are populated, prefer summary without duplicating content.
        both_body = {
            "id": "resp_rt_both",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_both",
                    "summary": [{"type": "summary_text", "text": "Concise summary."}],
                    "content": [{"type": "reasoning_text", "text": "Long raw trace."}],
                },
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        m_both = ChatModel({
            "backend": "openai_responses",
            "model": "openrouter/free",
            "base_url": "https://openrouter.ai/api/v1",
            "stream": False,
        }, transport=lambda *a, **kw: both_body)
        reply_both = m_both.complete("sys", [{"role": "user", "content": "hi"}])
        self.assertEqual(reply_both.reasoning, "Concise summary.")

    def test_incomplete_response_drops_all_tool_calls_and_preserves_reason(self):
        tools = [{"type": "function", "function": {"name": "python", "parameters": {"type": "object"}}}]

        # Case 1: incomplete due to max_output_tokens -> finish_reason == "length", NO tool_calls executed.
        incomplete_max = {
            "id": "resp_inc_1",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "python", "arguments": '{"code": "ok()"}'},
                {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "python", "arguments": '{"code": "trunc'},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 100},
        }
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
        }, transport=lambda *a, **kw: incomplete_max)
        reply = model.complete("sys", [{"role": "user", "content": "run"}], tools=tools)
        self.assertEqual(reply.tool_calls, [])
        self.assertEqual(reply.usage["finish_reason"], "length")
        self.assertEqual(reply.usage["incomplete_reason"], "max_output_tokens")

        # Case 2: incomplete due to content_filter -> NOT misclassified as "length".
        incomplete_filter = {
            "id": "resp_inc_2",
            "status": "incomplete",
            "incomplete_details": {"reason": "content_filter"},
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "partial"}]}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        model2 = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
        }, transport=lambda *a, **kw: incomplete_filter)
        reply2 = model2.complete("sys", [{"role": "user", "content": "run"}], tools=tools)
        self.assertEqual(reply2.usage["finish_reason"], "incomplete:content_filter")
        self.assertEqual(reply2.usage["incomplete_reason"], "content_filter")

    def test_refusal_and_failed_retryability(self):
        refusal_body = {
            "id": "resp_ref",
            "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "Cannot comply."}]}],
            "usage": {"input_tokens": 8, "output_tokens": 3},
        }
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
        }, transport=lambda *a, **kw: refusal_body)
        reply = model.complete("sys", [{"role": "user", "content": "x"}])
        self.assertEqual(reply.text, "Cannot comply.")
        self.assertEqual(reply.usage["finish_reason"], "refusal")
        self.assertEqual(reply.usage["refusal"], "Cannot comply.")

        # Non-retryable failed response raises immediately without sleeping.
        attempts = {"n": 0}

        def fail_invalid(*args, **kwargs):
            attempts["n"] += 1
            return {"id": "resp_f1", "status": "failed", "error": {"code": "invalid_request_error", "message": "bad input"}}

        model_fail = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
            "retries": 3,
        }, transport=fail_invalid)
        with self.assertRaisesRegex(RuntimeError, "bad input"):
            model_fail.complete("sys", [{"role": "user", "content": "x"}])
        self.assertEqual(attempts["n"], 1)

        # Retryable failed response (`server_error`) retries and succeeds.
        flaky_attempts = {"n": 0}

        def flaky_server(*args, **kwargs):
            flaky_attempts["n"] += 1
            if flaky_attempts["n"] == 1:
                return {"id": "resp_f2", "status": "failed", "error": {"code": "server_error", "message": "temporary"}}
            return {
                "id": "resp_ok",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "recovered"}]}],
                "usage": {"input_tokens": 5, "output_tokens": 2},
            }

        model_retry = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": False,
            "retries": 2,
        }, transport=flaky_server)
        with patch("harness.runtime.decision.model.time.sleep"):
            reply_ok = model_retry.complete("sys", [{"role": "user", "content": "x"}])
        self.assertEqual(reply_ok.text, "recovered")
        self.assertEqual(flaky_attempts["n"], 2)

    def test_sse_truncated_stream_raises_oserror(self):
        truncated = _sse_lines([
            ("response.created", {"type": "response.created", "response": {"id": "resp_cut"}}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 0, "delta": "hi"}),
        ])
        with self.assertRaisesRegex(OSError, "terminal response event"):
            _read_responses_sse(truncated)


class OpenAIResponsesRuntimeIntegrationTests(unittest.TestCase):
    def test_multi_turn_tool_loop_reasoning_replay_and_prefix_mutation_invalidation(self):
        captured: list[dict] = []
        reasoning_item = {
            "type": "reasoning",
            "id": "rs_turn1",
            "encrypted_content": "enc_secret_payload",
            "summary": [{"type": "summary_text", "text": "Plan step 1"}],
        }

        def transport(url, headers, payload, timeout):
            captured.append(payload)
            if len(captured) == 1:
                return {
                    "id": "resp_1",
                    "status": "completed",
                    "output": [
                        reasoning_item,
                        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking..."}]},
                        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "python", "arguments": '{"code": "1+1"}'},
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                }
            return {
                "id": f"resp_{len(captured)}",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Answer is 2"}]}],
                "usage": {"input_tokens": 40, "output_tokens": 8},
            }

        tools = [{"type": "function", "function": {"name": "python", "parameters": {"type": "object"}}}]
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "reasoning_effort": "high",
            "stream": False,
        }, transport=transport)

        # Turn 1
        msgs: list[dict] = [{"role": "user", "content": "Compute 1+1"}]
        reply1 = model.complete("sys", msgs, tools=tools)
        self.assertEqual(reply1.reasoning_details, [reasoning_item])
        self.assertEqual(reply1.tool_calls[0]["id"], "call_1")

        # Turn 2: append assistant turn + tool result -> prefix unchanged, reasoning item MUST replay in order!
        msgs.append({
            "role": "assistant",
            "content": reply1.text,
            "tool_calls": reply1.tool_calls,
            "reasoning_details": reply1.reasoning_details,
        })
        msgs.append({
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "python",
            "content": "2",
        })
        reply2 = model.complete("sys", msgs, tools=tools)
        self.assertEqual(reply2.text, "Answer is 2")

        turn2_input = captured[1]["input"]
        types_order = [item["type"] for item in turn2_input]
        self.assertEqual(types_order, ["message", "reasoning", "message", "function_call", "function_call_output"])
        self.assertEqual(turn2_input[1], reasoning_item)
        self.assertEqual(turn2_input[3]["call_id"], "call_1")
        self.assertEqual(turn2_input[4]["call_id"], "call_1")
        self.assertEqual(turn2_input[4]["output"], "2")

        # Turn 3: mutate prefix (e.g., compaction/pruning changes msgs[0]) -> reasoning item MUST be invalidated & dropped!
        mutated_msgs = [
            {"role": "user", "content": "[Compacted] Compute 1+1"},
            *msgs[1:],
        ]
        model.complete("sys", mutated_msgs, tools=tools)
        turn3_input = captured[2]["input"]
        self.assertNotIn("reasoning", [item["type"] for item in turn3_input])

    def test_mid_session_backend_switch_drops_foreign_reasoning_schema(self):
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
        })
        payload = model.payload("sys", [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "using tool",
                "reasoning_details": [
                    {"type": "reasoning.text", "text": "openrouter style"},
                    {"type": "reasoning.encrypted", "data": "foreign"},
                ],
                "tool_calls": [{"id": "call_x", "type": "function", "function": {"name": "python", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "call_x", "content": "ok"},
        ])
        self.assertNotIn("reasoning", [item["type"] for item in payload["input"]])

    def test_streaming_cancellation_aborts_cleanly(self):
        cancel = RequestCancellation()
        cancel.cancel()
        model = ChatModel({
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": True,
        })
        with self.assertRaises(Preempted):
            model.complete("sys", [{"role": "user", "content": "hi"}], cancellation=cancel)

    def test_titles_non_streaming_works_with_openai_responses(self):
        from pathlib import Path
        import sys

        agent_pkg = str(Path(__file__).resolve().parent.parent / "packages" / "agent")
        if agent_pkg not in sys.path:
            sys.path.insert(0, agent_pkg)
        from harness_agent.identity.titles import build_title_model_config, complete_title_from_config

        cfg = {
            "backend": "openai_responses",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "stream": True,
        }
        title_cfg = build_title_model_config(cfg)
        self.assertIsNotNone(title_cfg)
        self.assertFalse(title_cfg["stream"])

        seen: list[dict] = []

        def fake_transport(url, headers, payload, timeout):
            seen.append(payload)
            return {
                "id": "resp_title",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Responses API Setup"}]}],
                "usage": {"input_tokens": 12, "output_tokens": 4},
            }

        title = complete_title_from_config(cfg, "Help me configure OpenAI Responses API", transport=fake_transport)
        self.assertEqual(title, "Responses API Setup")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("stream", seen[0])
        self.assertIs(seen[0]["store"], False)


class OpenAIResponsesRealHttpE2ETests(unittest.TestCase):
    """End-to-end tests over real local TCP sockets (`ThreadingHTTPServer`) exercising
    `urllib_transport`, `responses_sse_transport`, `#686` transient retry, HTTP 404/405
    diagnostics, and a real two-turn `TaskRun` host-tool execution loop."""

    def test_real_tcp_sse_and_rest_multi_turn_taskrun_e2e(self):
        received: list[tuple[str, dict]] = []
        reasoning_item = {
            "type": "reasoning",
            "id": "rs_e2e_1",
            "encrypted_content": "enc_e2e_blob",
            "summary": [{"type": "summary_text", "text": "Need to call ping tool."}],
        }

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw)
                received.append((self.path, body))

                if self.path == "/legacy/v1/responses":
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"Not Found: /v1/responses"}}')
                    return

                if body.get("stream"):
                    # Turn 1: fail attempt 1 with truncated JSON to verify #686 retry over real TCP.
                    if len(received) == 1:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        self.wfile.write(b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"cut')
                        return

                    has_tool_output = any(item.get("type") == "function_call_output" for item in body.get("input") or ())
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if not has_tool_output:
                        events = [
                            (None, "keep-alive"),
                            ("response.created", {"type": "response.created", "response": {"id": "resp_e2e_1"}}),
                            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_e2e_1", "summary": []}}),
                            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "Need to call ping tool."}),
                            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": reasoning_item}),
                            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 1, "item": {"type": "function_call", "id": "fc_e2e_1", "call_id": "call_ping_1", "name": "life__ping", "arguments": ""}}),
                            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"msg":"hello"}'}),
                            ("response.output_item.done", {"type": "response.output_item.done", "output_index": 1, "item": {"type": "function_call", "id": "fc_e2e_1", "call_id": "call_ping_1", "name": "life__ping", "arguments": '{"msg":"hello"}'}}),
                            ("response.completed", {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_e2e_1",
                                    "status": "completed",
                                    "output": [
                                        reasoning_item,
                                        {"type": "function_call", "id": "fc_e2e_1", "call_id": "call_ping_1", "name": "life__ping", "arguments": '{"msg":"hello"}'},
                                    ],
                                    "usage": {"input_tokens": 30, "output_tokens": 12},
                                },
                            }),
                        ]
                    else:
                        events = [
                            ("response.created", {"type": "response.created", "response": {"id": "resp_e2e_2"}}),
                            ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "role": "assistant", "content": []}}),
                            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "Pong received: hello"}),
                            ("response.completed", {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_e2e_2",
                                    "status": "completed",
                                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Pong received: hello"}]}],
                                    "usage": {"input_tokens": 50, "output_tokens": 6, "input_tokens_details": {"cached_tokens": 20}},
                                },
                            }),
                        ]
                    self.wfile.write(b"".join(_sse_lines(events)))
                    return

                # Non-streaming JSON response
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "id": "resp_e2e_rest",
                    "status": "completed",
                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Pong received: hello"}]}],
                    "usage": {"input_tokens": 50, "output_tokens": 6, "input_tokens_details": {"cached_tokens": 20}},
                }).encode("utf-8"))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}/v1"
            tools = [{
                "type": "function",
                "function": {
                    "name": "life__ping",
                    "description": "Echo a message",
                    "parameters": {"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
                },
            }]
            stream_model = ChatModel({
                "backend": "openai_responses",
                "model": "gpt-5",
                "base_url": base_url,
                "stream": True,
                "retries": 2,
            })

            # Drive a real TaskRun `_output` + `_out_tool_calls` cycle over real TCP SSE.
            from types import SimpleNamespace
            from harness.runtime.task.run import TaskRun

            run = TaskRun.__new__(TaskRun)
            run.trace = SimpleNamespace(emit=lambda *a, **kw: None)
            run.summary = {}
            run.config = SimpleNamespace(runtime={"mode": "program"})
            run.chat = stream_model
            run._condition = threading.Condition()
            run._interrupt = False
            run.host_tools = {"life": {"ping": lambda msg="": {"pong": msg}}}
            run._native_host_map = {"life__ping": ("life", "ping")}
            run._native_space_map = {}
            run._record = lambda: None
            run._record_reply = lambda *a, **kw: None
            run._logged = 0
            run.reason = "start"
            run.messages = [{"role": "user", "content": "Please ping hello"}]
            loop = SimpleNamespace(call=0, thought="", empties=0, malformed_from=None, kinds=("python",))

            streamed: list[tuple[str, str]] = []
            with patch("harness.runtime.decision.model.time.sleep"):
                reply1 = stream_model.complete(
                    "You are a test agent.",
                    run.messages,
                    on_text=lambda k, t: streamed.append((k, t)),
                    tools=tools,
                )
            self.assertEqual(reply1.tool_calls[0]["id"], "call_ping_1")
            self.assertIn(("reasoning", "Need to call ping tool."), streamed)

            out_kind, parsed_calls = run._output(reply1, loop)
            self.assertEqual(out_kind, "tool_calls")
            run._out_tool_calls(reply1, parsed_calls, loop)

            # Turn 2 over real TCP SSE: verify reasoning item + call_id paired function_call_output.
            reply2 = stream_model.complete("You are a test agent.", run.messages, tools=tools)
            self.assertEqual(reply2.text, "Pong received: hello")
            self.assertEqual(reply2.usage["cached_tokens"], 20)

            turn2_path, turn2_body = received[-1]
            self.assertEqual(turn2_path, "/v1/responses")
            self.assertIs(turn2_body["store"], False)
            self.assertEqual(
                [item["type"] for item in turn2_body["input"]],
                ["message", "reasoning", "function_call", "function_call_output"],
            )
            self.assertEqual(turn2_body["input"][1], reasoning_item)
            self.assertEqual(turn2_body["input"][2]["call_id"], "call_ping_1")
            self.assertEqual(turn2_body["input"][3]["call_id"], "call_ping_1")
            self.assertIn("hello", turn2_body["input"][3]["output"])

            # Non-streaming REST over real TCP produces identical text/usage.
            rest_model = ChatModel({
                "backend": "openai_responses",
                "model": "gpt-5",
                "base_url": base_url,
                "stream": False,
            })
            reply_rest = rest_model.complete("You are a test agent.", run.messages, tools=tools)
            self.assertEqual(reply_rest.text, reply2.text)
            self.assertEqual(reply_rest.usage, reply2.usage)

            # Real HTTP 404 over TCP preserves upstream error and adds backend="openai_chat" hint.
            legacy_model = ChatModel({
                "backend": "openai_responses",
                "model": "gpt-5",
                "base_url": f"http://127.0.0.1:{server.server_port}/legacy/v1",
                "stream": True,
                "retries": 1,
            })
            with self.assertRaises(RuntimeError) as ctx:
                legacy_model.complete("sys", [{"role": "user", "content": "hi"}])
            self.assertIn("Provider HTTP 404", str(ctx.exception))
            self.assertIn('backend = "openai_chat"', str(ctx.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
