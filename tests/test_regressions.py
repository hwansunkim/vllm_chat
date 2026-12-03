import ast
import asyncio
import contextlib
import csv
import json
import math
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx
from pydantic import ValidationError
from tenacity import wait_none

from backend import config, state
from backend.api import conversations
from backend.api import _conv_helpers
from backend.api import agents as agents_api
from backend.api import servers as servers_api
from backend.api.schemas import (
    AgentCreate, AgentUpdate, ChatMessage, ServerCreate, ServerUpdate,
)
from backend.db.database import (
    get_db, init_tables, migrate_db, seed_default_servers,
)
from backend.llm.providers.anthropic import AnthropicProvider
from backend.api.simulation import runtime as sim_runtime
from backend.api.simulation.schemas import AgentConfig, SimContinueConfig, SimStartConfig
from backend.llm import bridge
from backend.llm import client as llm_client
from backend.llm import registry as llm_registry
from backend.llm.providers.base import LLMHTTPError
from backend.llm.providers.openai import OpenAIProvider
from backend.llm.providers.vllm import VLLMProvider, _extract_reply
from backend.llm.registry import NoProviderError
from backend.llm.pipeline import build_messages
from backend.websearch import service as websearch_service
from backend.websearch.context import format_search_context
from backend.websearch.schemas import SearchResult
from backend.websearch.providers.duckduckgo import (
    DuckDuckGoProvider, _unwrap_ddg_url,
)


# ── 레거시 `groups` → 관계 지도 변환 (테스트 shim) ──────────────────────────────
# ABM 엔진에서 `groups` 를 제거하면서, 옛 대칭 그룹 멤버십을 같은 known/stranger
# 위상을 만드는 관계 지도로 옮긴다. 규칙:
#   - 같은 그룹원끼리 상호 "지인" 엣지를 만든다.
#   - 관계 지도는 계약 층과 같은 on/off 다 — 지도가 비면 "전원 인지"(구 그룹
#     미설정 기본값), 하나라도 있으면 각자 명시한 상대만 아는 사이.
#   - 옛 "서로 다른 싱글턴 그룹 = 남남" 을 재현하려면 그룹을 쓰는 순간 지도가
#     non-empty 여야 한다. 공유 그룹이 없어 엣지가 하나도 안 생기면, 격리된
#     앵커 에이전트 하나에 모두를 연결해 "기능 사용" 상태만 만든다(앵커는
#     exterior 노드에 두어 어떤 씬·대화 스코프에도 안 낀다).
_GROUP_ANCHOR = "_외부인"


def _groups_to_relationships(groups, *, anchor_location=None):
    """returns (relationships, extra_locations).

    extra_locations 는 앵커가 필요할 때 {앵커 key: 위치} 로, sim 의 agent/location
    맵에 합쳐야 한다. 앵커가 필요 없으면 빈 dict.
    """
    groups = groups or {}
    members: dict[str, list] = {}
    for k, gs in groups.items():
        for g in (gs or []):
            members.setdefault(g, []).append(k)

    rels: dict[str, dict] = {}
    for k, gs in groups.items():
        for g in (gs or []):
            for other in members[g]:
                if other != k:
                    rels.setdefault(k, {})[other] = "지인"

    groups_in_use = any(gs for gs in groups.values())
    extra: dict[str, str] = {}
    if groups_in_use and not any(rels.values()) and anchor_location is not None:
        for k in groups:
            rels.setdefault(k, {})[_GROUP_ANCHOR] = "지인"
        rels[_GROUP_ANCHOR] = {k: "지인" for k in groups}
        extra[_GROUP_ANCHOR] = anchor_location
    return rels, extra


class FakeStreamResponse:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class FakeHTTPClient:
    def __init__(self, lines):
        self._lines = lines

    def stream(self, *args, **kwargs):
        return FakeStreamResponse(self._lines)

    async def aclose(self):
        return None


class FakeProvider:
    id = "server-1"
    name = "test server"
    model = "test-model"
    model_len = 1000


class FakeRegistry:
    def select(self, **kwargs):
        return FakeProvider()


class FakeJSONResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class FakePostClient:
    """chat() 의 post 호출 인자를 캡처하는 클라이언트."""

    def __init__(self, payload):
        self._payload = payload
        self.kwargs = None

    async def post(self, url, **kwargs):
        self.kwargs = kwargs
        return FakeJSONResponse(self._payload)

    async def aclose(self):
        return None


class FakeChatProvider:
    """bridge 테스트용 provider — chat() 만 구현한다."""

    id = "server-1"
    name = "test server"
    model = "test-model"
    model_len = 1000

    def __init__(self, error=None):
        self.error = error
        self.calls = 0
        self.seen_timeouts = []
        self.seen_temperatures = []
        self.seen_thinking_levels = []

    async def chat(self, messages, *, temperature=0.7, max_tokens=4096, timeout=None,
                   thinking_level=None):
        self.calls += 1
        self.seen_timeouts.append(timeout)
        self.seen_temperatures.append(temperature)
        self.seen_thinking_levels.append(thinking_level)
        await asyncio.sleep(0.01)  # 실제 IO 처럼 루프에 양보 → 스레드 동시성 노출
        if self.error is not None:
            raise self.error
        return f"answer:{messages[-1]['content']}", {
            "prompt_tokens": 1,
            "completion_tokens": 2,
            "thinking": "hidden",
        }


class FakeChatRegistry:
    def __init__(self, provider=None, error=None):
        self.provider = provider
        self.error = error
        self.selects = 0

    def select(self, **kwargs):
        self.selects += 1
        if self.error is not None:
            raise self.error
        return self.provider


class VLLMProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_reply_accepts_whitespace_before_think_tag(self):
        answer, thinking = _extract_reply({"content": "\n<think>hidden</think>\nanswer"})

        self.assertEqual(answer, "answer")
        self.assertEqual(thinking, "hidden")

    async def test_stream_parser_accepts_whitespace_before_think_tag(self):
        first = {
            "choices": [
                {"delta": {"content": "\n<thi"}, "finish_reason": None},
            ],
        }
        second = {
            "choices": [
                {"delta": {"content": "nk>hidden</think>\nanswer"}, "finish_reason": "stop"},
            ],
        }
        usage = {"usage": {"prompt_tokens": 3, "completion_tokens": 5}}
        provider = VLLMProvider("server-1", "test", "http://vllm", "model")
        provider._client = FakeHTTPClient([
            f"data: {json.dumps(first)}",
            f"data: {json.dumps(second)}",
            f"data: {json.dumps(usage)}",
            "data: [DONE]",
        ])

        events = [
            event
            async for event in provider.stream_chat([{"role": "user", "content": "hi"}])
        ]

        self.assertIn({"type": "thinking", "chunk": "hidden"}, events)
        self.assertIn({"type": "answer", "chunk": "answer"}, events)
        self.assertEqual(events[-1]["type"], "usage")
        self.assertEqual(events[-1]["data"]["thinking"], "hidden")
        self.assertEqual(events[-1]["data"]["answer"], "answer")


class TimeoutAndTemperatureTests(unittest.IsolatedAsyncioTestCase):
    """per-request timeout 과 벤더별 temperature 분기."""

    def _provider_with_fake_post(self, provider):
        fake = FakePostClient({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })
        provider._client = fake
        return fake

    async def test_chat_uses_per_request_timeout_when_given(self):
        provider = VLLMProvider("server-1", "test", "http://vllm", "model")
        fake = self._provider_with_fake_post(provider)

        await provider.chat([{"role": "user", "content": "hi"}], timeout=120)

        self.assertEqual(fake.kwargs["timeout"], httpx.Timeout(120))

    async def test_chat_keeps_client_default_timeout_when_omitted(self):
        # 회귀 가드: timeout 을 안 주면 생성자에서 정한 클라이언트 기본값을 그대로 써야 한다.
        provider = VLLMProvider("server-1", "test", "http://vllm", "model")
        fake = self._provider_with_fake_post(provider)

        await provider.chat([{"role": "user", "content": "hi"}])

        self.assertIs(fake.kwargs["timeout"], httpx.USE_CLIENT_DEFAULT)

    async def test_vllm_chat_always_sends_temperature(self):
        provider = VLLMProvider("server-1", "test", "http://vllm", "model")
        fake = self._provider_with_fake_post(provider)

        await provider.chat([{"role": "user", "content": "hi"}], temperature=0.3)

        self.assertEqual(fake.kwargs["json"]["temperature"], 0.3)

    def test_openai_reasoning_models_omit_temperature(self):
        for model in ("gpt-5", "gpt-5.1", "o1-mini", "o3", "o4-mini"):
            with self.subTest(model=model):
                p = OpenAIProvider("x", "x", "", model)
                self.assertEqual(p._temperature_body(0.7), {})

    def test_openai_classic_models_send_temperature(self):
        p = OpenAIProvider("x", "x", "", "gpt-4.1")
        self.assertEqual(p._temperature_body(0.7), {"temperature": 0.7})

    def test_vllm_temperature_body_always_present(self):
        p = VLLMProvider("x", "x", "http://vllm", "gpt-5-lookalike")
        self.assertEqual(p._temperature_body(0.7), {"temperature": 0.7})


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    """워커 스레드 → 메인 이벤트 루프 브릿지 (backend/llm/bridge.py)."""

    async def asyncSetUp(self):
        self.provider = FakeChatProvider()
        self.registry = FakeChatRegistry(self.provider)
        self.old_get_registry = llm_client.get_registry
        llm_client.get_registry = lambda: self.registry
        state.event_loop = asyncio.get_running_loop()

    async def asyncTearDown(self):
        llm_client.get_registry = self.old_get_registry
        state.event_loop = None

    def _no_wait_chat(self, **kwargs):
        """재시도 대기 없이 동작하는 콜러블 (테스트 시간 단축용)."""
        old_wait = bridge.wait_exponential
        bridge.wait_exponential = lambda **_: wait_none()
        try:
            return bridge.make_sync_chat(**kwargs)
        finally:
            bridge.wait_exponential = old_wait

    async def test_sync_chat_returns_three_tuple_without_thinking_in_usage(self):
        chat = bridge.make_sync_chat(timeout=5)

        content, reasoning, usage = await asyncio.to_thread(
            chat, [{"role": "user", "content": "hi"}]
        )

        self.assertEqual(content, "answer:hi")
        self.assertEqual(reasoning, "hidden")
        self.assertNotIn("thinking", usage)
        self.assertEqual(usage["completion_tokens"], 2)
        # per-request timeout 이 provider 까지 전달되는지
        self.assertEqual(self.provider.seen_timeouts, [5])

    async def test_zero_temperature_is_not_replaced_with_default(self):
        # temperature=0.0 은 falsy 라서 `value or default` 류 패턴이면 조용히
        # 기본값(0.7)으로 되돌아간다. 0.0 이 provider 까지 그대로 전달되는지 고정.
        chat = bridge.make_sync_chat(timeout=5, temperature=0.0)

        await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])

        self.assertEqual(self.provider.seen_temperatures, [0.0])

    async def test_many_worker_threads_share_the_main_loop(self):
        # "attached to a different loop" 회귀 가드.
        chat = bridge.make_sync_chat(timeout=5)

        results = await asyncio.gather(*[
            asyncio.to_thread(chat, [{"role": "user", "content": str(i)}])
            for i in range(8)
        ])

        self.assertEqual(
            sorted(r[0] for r in results),
            sorted(f"answer:{i}" for i in range(8)),
        )
        self.assertEqual(self.provider.calls, 8)

    async def test_missing_event_loop_raises_clear_runtime_error(self):
        state.event_loop = None
        chat = bridge.make_sync_chat(timeout=5)

        with self.assertRaises(RuntimeError) as ctx:
            await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])

        self.assertIn("이벤트 루프", str(ctx.exception))
        self.assertEqual(self.provider.calls, 0)

    async def test_permanent_http_error_fails_immediately_with_original_message(self):
        self.provider.error = LLMHTTPError(400, "HTTP 400 from test server: bad param")
        chat = self._no_wait_chat(timeout=5)

        with self.assertRaises(LLMHTTPError) as ctx:
            await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])

        # RetryError 로 감싸이지 않고 원본 메시지가 그대로 보존된다
        self.assertEqual(str(ctx.exception), "HTTP 400 from test server: bad param")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.provider.calls, 1)

    async def test_transient_http_error_is_retried_three_times(self):
        self.provider.error = LLMHTTPError(429, "HTTP 429 from test server: rate limit")
        chat = self._no_wait_chat(timeout=5)

        with self.assertRaises(LLMHTTPError) as ctx:
            await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])

        self.assertEqual(str(ctx.exception), "HTTP 429 from test server: rate limit")
        self.assertEqual(self.provider.calls, 3)

    async def test_missing_server_fails_immediately(self):
        self.registry.error = NoProviderError("사용 가능한 LLM 서버가 없습니다.")
        chat = self._no_wait_chat(timeout=5)

        with self.assertRaises(RuntimeError) as ctx:
            await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])

        self.assertIn("사용 가능한 LLM 서버가 없습니다", str(ctx.exception))
        self.assertEqual(self.registry.selects, 1)


class _AllowAllRegistry:
    """_make_agent_llm_map 테스트용 — 모든 server_id를 등록된 것으로 취급."""

    def get_provider(self, server_id):
        return object()


def _agent(name, *, server_id=None, temperature=None):
    return AgentConfig(name=name, system_prompt="", server_id=server_id, temperature=temperature)


def _cfg(agents, *, server_id=None, temperature=0.7):
    return SimStartConfig(
        agents=agents, background="", start_agent=agents[0].name,
        server_id=server_id, temperature=temperature,
    )


class AgentLlmMapTests(unittest.TestCase):
    """_make_agent_llm_map 의 server_id/temperature 두 축 판정 (backend/api/simulation/runtime.py)."""

    def setUp(self):
        self.old_get_registry = llm_registry.get_registry
        llm_registry.get_registry = lambda: _AllowAllRegistry()

    def tearDown(self):
        llm_registry.get_registry = self.old_get_registry

    def test_zero_override_differs_from_nonzero_default(self):
        # temperature=0.0 은 falsy 라서 `agent.temperature or cfg.temperature` 류
        # 판정이면 "값 없음"과 구별이 안 돼 조용히 매핑에서 빠진다. `is None` 비교로
        # 0.0 오버라이드가 실제로 매핑에 포함되는지 고정.
        cfg = _cfg([_agent("alice", temperature=0.0), _agent("bob")], temperature=0.7)

        result = sim_runtime._make_agent_llm_map(cfg)

        self.assertIn("alice", result)
        self.assertNotIn("bob", result)

    def test_zero_default_and_zero_override_match_and_are_excluded(self):
        cfg = _cfg([_agent("alice", temperature=0.0)], temperature=0.0)

        result = sim_runtime._make_agent_llm_map(cfg)

        self.assertNotIn("alice", result)

    def test_server_only_and_temperature_only_overrides_both_map(self):
        cfg = _cfg(
            [
                _agent("server_only", server_id="srv-2"),
                _agent("temp_only", temperature=1.5),
                _agent("neither"),
            ],
            server_id="srv-1", temperature=0.7,
        )

        result = sim_runtime._make_agent_llm_map(cfg)

        self.assertIn("server_only", result)
        self.assertIn("temp_only", result)
        self.assertNotIn("neither", result)


class TargetDurationTests(unittest.TestCase):
    """목표 기간(target_duration_minutes) 종료 조건 (ABM/simulation/runner.py)."""

    def _llm(self, category="normal_scene"):
        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys_text:  # time_classifier 호출
                return json.dumps({"category": category, "reason": "t"}), "", {}
            return json.dumps({
                "content": "안녕하세요.", "action_note": "", "target": "all",
                "move_to": None, "update_appearance": None,
            }), "", {}
        return llm

    def _run(self, *, time_mode="fixed", time_per_wave=30, target=None,
             max_waves=20, elapsed_init=0, category="normal_scene", end=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {
                key: Agent(key, f"너는 {key}다.", tmp, token_limit=4096)
                for key in ("a", "b")
            }
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=self._llm(category),
                time_per_wave=time_per_wave, time_mode=time_mode,
                elapsed_minutes_init=elapsed_init,
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=max_waves, step_delay=0.0,
                    target_duration_minutes=target, end_elapsed_minutes=end)
            end_ev = [d for t, d in emitted if t == "simulation_end"][-1]
            return sim, end_ev

    # ── 종료 시각(end_elapsed_minutes, 시작부터의 절대 경과분) ──────────────────

    def test_end_time_stops_exactly_at_the_end_in_variable_mode(self):
        # 식사 장면(5~10분)이 이어져도 마지막 점프가 종료 시각에서 잘려 정확히 그 분에 끝난다.
        sim, end = self._run(time_mode="variable", end=23, max_waves=50, category="meal_or_brief")
        self.assertEqual(end["end_reason"], "target_duration")
        self.assertEqual(sim._elapsed_minutes, 23)

    def test_end_time_is_absolute_across_resume(self):
        # 재개(누적 500분)에서도 같은 절대 시각(530분)에 끝난다 — 목표 기간처럼 새 예산을 받지 않는다.
        sim, end = self._run(time_mode="variable", end=530, max_waves=50,
                             category="meal_or_brief", elapsed_init=500)
        self.assertEqual(end["end_reason"], "target_duration")
        self.assertEqual(sim._elapsed_minutes, 530)

    def test_end_time_already_passed_runs_no_wave(self):
        sim, end = self._run(time_mode="variable", end=400, max_waves=50, elapsed_init=500)
        self.assertEqual(sim.completed_waves, 0)
        self.assertEqual(sim._elapsed_minutes, 500)
        self.assertEqual(end["end_reason"], "target_duration")

    def test_end_time_and_target_duration_whichever_comes_first(self):
        sim, _ = self._run(time_per_wave=30, target=60, end=600, max_waves=50)
        self.assertEqual(sim.completed_waves, 2)                 # 목표 60분이 먼저
        sim, _ = self._run(time_per_wave=30, target=600, end=90, max_waves=50)
        self.assertEqual(sim.completed_waves, 3)                 # 종료 시각 90분이 먼저

    def test_fixed_mode_end_time_never_overshoots(self):
        # fixed 는 wave 길이를 자를 수 없으니 종료 시각을 넘지 않는 마지막 wave 경계에서 멈춘다(Codex P1).
        sim, end = self._run(time_per_wave=30, end=23, max_waves=50)
        self.assertEqual((sim.completed_waves, sim._current_elapsed_minutes(sim.completed_waves)), (0, 0))
        self.assertEqual(end["end_reason"], "target_duration")
        sim, _ = self._run(time_per_wave=30, end=95, max_waves=50)
        self.assertEqual((sim.completed_waves, sim._current_elapsed_minutes(sim.completed_waves)), (3, 90))
        sim, _ = self._run(time_per_wave=30, end=90, max_waves=50)          # 경계와 같으면 그 경계까지
        self.assertEqual(sim.completed_waves, 3)
        sim, _ = self._run(time_per_wave=30, end=575, max_waves=50, elapsed_init=500)   # 재개 baseline
        self.assertEqual(sim._current_elapsed_minutes(sim.completed_waves), 560)

    def test_end_time_ignored_when_time_concept_disabled(self):
        sim, end = self._run(time_per_wave=0, end=10, max_waves=3)
        self.assertEqual(sim.completed_waves, 3)
        self.assertEqual(end["end_reason"], "max_waves")

    def test_schema_end_clock_converts_to_elapsed_minutes(self):
        from pydantic import ValidationError
        from backend.api.simulation.schemas import SimStartConfig
        base = {"agents": [], "background": "", "start_agent": "a", "sim_start_time": "05:50"}
        cfg = SimStartConfig(**base, sim_end_day=7, sim_end_time="24:00")
        self.assertEqual(cfg.end_elapsed_minutes(), 6 * 1440 + 1440 - 350)    # 9730 = 8일차 0시
        self.assertEqual(SimStartConfig(**base, sim_end_day=1, sim_end_time="6:00").sim_end_time, "06:00")
        self.assertIsNone(SimStartConfig(**base).end_elapsed_minutes())
        for bad in ({"sim_end_day": 7}, {"sim_end_time": "10:00"},           # 짝이 없음
                    {"sim_end_day": 7, "sim_end_time": "24:30"},
                    {"sim_end_day": 7, "sim_end_time": "7시"},
                    {"sim_end_day": 1, "sim_end_time": "05:50"}):            # 시작보다 뒤가 아님
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                SimStartConfig(**base, **bad)

    def test_cli_end_at_parsing(self):
        from ABM.cli import ConfigError, _parse_end_at
        self.assertEqual(_parse_end_at("7일차 24:00"), (7, "24:00"))
        self.assertEqual(_parse_end_at("7 9:30"), (7, "9:30"))
        self.assertEqual(_parse_end_at("none"), (None, None))
        with self.assertRaises(ConfigError):
            _parse_end_at("7일차")

    def test_fixed_mode_stops_when_target_reached(self):
        # tpw=30, target=60 → wave 0,1 실행 후 (1+1)*30 = 60 도달
        sim, end = self._run(time_per_wave=30, target=60, max_waves=20)

        self.assertEqual(sim.completed_waves, 2)
        self.assertEqual(end["end_reason"], "target_duration")

    def test_max_waves_still_caps_when_target_is_far(self):
        sim, end = self._run(time_per_wave=30, target=600, max_waves=3)

        self.assertEqual(sim.completed_waves, 3)
        self.assertEqual(end["end_reason"], "max_waves")

    def test_variable_mode_stops_on_accumulated_minutes(self):
        sim, end = self._run(time_mode="variable", target=20, max_waves=20,
                             category="meal_or_brief")  # wave당 5~10분

        self.assertEqual(end["end_reason"], "target_duration")
        self.assertGreaterEqual(sim._elapsed_minutes, 20)
        self.assertLessEqual(sim.completed_waves, 4)

    def test_resume_gets_a_fresh_duration_budget(self):
        # 복원된 누적 경과(elapsed_minutes_init)가 이미 목표를 넘었어도 즉시 멈추지
        # 않고, 이번 실행에서 목표 기간만큼 더 진행한다 (max_waves와 같은 성격).
        sim, end = self._run(time_mode="variable", target=20, max_waves=20,
                             category="meal_or_brief", elapsed_init=500)

        self.assertEqual(end["end_reason"], "target_duration")
        self.assertGreaterEqual(sim._elapsed_minutes - 500, 20)
        self.assertGreaterEqual(sim.completed_waves, 2)

    def test_target_ignored_when_time_concept_disabled(self):
        # fixed + time_per_wave=0 = 시간 개념 비활성 → 목표 기간은 무시(에러 아님)
        sim, end = self._run(time_per_wave=0, target=10, max_waves=3)

        self.assertEqual(sim.completed_waves, 3)
        self.assertEqual(end["end_reason"], "max_waves")

    def test_none_target_keeps_legacy_behavior(self):
        sim, end = self._run(target=None, max_waves=4)

        self.assertEqual(sim.completed_waves, 4)
        self.assertEqual(end["end_reason"], "max_waves")

    def test_schema_defaults_and_validation(self):
        cfg = SimStartConfig(agents=[_agent("a")], background="", start_agent="a")
        self.assertIsNone(cfg.target_duration_minutes)  # 구버전 설정 = 미사용

        cfg = SimStartConfig(agents=[_agent("a")], background="", start_agent="a",
                             target_duration_minutes=480)
        self.assertEqual(cfg.target_duration_minutes, 480)

        for bad in (0, -30):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    SimStartConfig(agents=[_agent("a")], background="",
                                   start_agent="a", target_duration_minutes=bad)

        self.assertIsNone(SimContinueConfig(start_agent="a").target_duration_minutes)
        self.assertEqual(
            SimContinueConfig(start_agent="a", target_duration_minutes=60)
            .target_duration_minutes,
            60,
        )

    def test_jump_clamp_schema_defaults(self):
        cfg = SimStartConfig(agents=[_agent("a")], background="", start_agent="a")
        self.assertEqual(cfg.max_scene_jump_minutes, 45)
        self.assertEqual(cfg.max_daytime_jump_minutes, 180)
        cfg = SimStartConfig(agents=[_agent("a")], background="", start_agent="a",
                             max_scene_jump_minutes=0, max_daytime_jump_minutes=90)
        self.assertEqual(cfg.max_scene_jump_minutes, 0)
        self.assertEqual(cfg.max_daytime_jump_minutes, 90)


class TurnExecutorReuseTests(unittest.TestCase):
    """wave마다 스레드풀을 새로 만들지 않고 run() 전체가 하나를 재사용하는지
    (ABM/simulation/runner.py::_RunnerMixin.run).

    예전엔 wave마다 `with ThreadPoolExecutor(...) as executor:`로 새 스레드를
    띄웠는데, ABM/db/conn.py가 스레드별 sqlite 커넥션을 캐싱하고 절대 닫지
    않는 구조라 장기 실행(수백~수천 wave)에서 파일 디스크립터가 고갈돼
    "unable to open database file"로 죽는 원인이었다.
    """

    def _llm(self):
        def llm(messages, max_tokens=None, **kw):
            return json.dumps({
                "content": "안녕.", "action_note": "", "target": "all",
                "move_to": None, "update_appearance": None,
            }), "", {}
        return llm

    def test_single_pool_reused_across_waves_and_shut_down(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.simulation import runner as runner_mod

        created = []
        real_executor_cls = runner_mod.ThreadPoolExecutor

        class CountingExecutor(real_executor_cls):
            def __init__(self, *a, **kw):
                created.append(self)
                super().__init__(*a, **kw)

        runner_mod.ThreadPoolExecutor = CountingExecutor
        try:
            with tempfile.TemporaryDirectory() as tmp:
                agent = Agent("a", "너는 a다.", tmp, token_limit=4096)
                sim = Simulation(
                    {"a": agent}, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                    llm=self._llm(),
                )
                sim._emit = lambda t, d: None
                sim.run("a", max_waves=5, step_delay=0.0)
        finally:
            runner_mod.ThreadPoolExecutor = real_executor_cls

        # 5 wave를 돌았지만 풀은 run() 전체에서 딱 하나만 만들어졌어야 한다 —
        # wave마다 새로 만드는 회귀가 생기면 여기서 5개가 잡힌다.
        self.assertEqual(len(created), 1)
        # 정상 종료했으면 그 풀도 명시적으로 닫혀 있어야 한다(스레드/커넥션 방치 방지).
        self.assertTrue(created[0]._shutdown)


class VariableTimeJumpClampTests(unittest.TestCase):
    """가변 시간 점프의 결정론적 상한 (_RunnerMixin._clamp_time_jump).

    LLM 분류기는 '장면의 질감'만 정하고, 실제 경과 분의 상한은 엔진이 벽시계·
    동석 상황 기준으로 강제한다 — 약한 모델이 오후 한복판에서 최대 범위(예:
    480분)를 골라 학원·퇴근·저녁 식사 같은 재집결 장면을 통째로 건너뛰는 것을
    막는다. 3개 실제 run(gemma/o4-mini/solar) 중 2개에서 화요일 저녁이 8시간
    점프로 소실된 것이 계기.
    """

    def _sim(self, *, scene_cap=45, daytime_cap=180, start="14:00", elapsed=0):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        self._tmp = tempfile.TemporaryDirectory()
        tmp = self._tmp.name
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                  for k in ("mom", "kid", "dad")}
        graph = [
            {"name": "livingroom", "connects_to": ["bedroom"],   "is_exterior": False, "zone": "home", "is_zone_entry": True},
            {"name": "bedroom",    "connects_to": ["livingroom"], "is_exterior": False, "zone": "home", "is_zone_entry": False},
            {"name": "office",     "connects_to": ["home"],       "is_exterior": True,  "zone": "",     "is_zone_entry": False},
            {"name": "school",     "connects_to": ["home"],       "is_exterior": True,  "zone": "",     "is_zone_entry": False},
        ]
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=lambda *a, **k: ("{}", "", {}),
            time_mode="variable", location_graph=graph,
            sim_start_time=start, elapsed_minutes_init=elapsed,
            max_scene_jump_minutes=scene_cap, max_daytime_jump_minutes=daytime_cap,
        )
        return sim

    def tearDown(self):
        if getattr(self, "_tmp", None):
            self._tmp.cleanup()

    @staticmethod
    def _spoke(*keys):
        return {k: {"success": True, "clean_content": "여보 밥 먹어요."} for k in keys}

    def test_co_located_interior_scene_is_hard_capped(self):
        sim = self._sim()
        sim._agent_location = {"mom": "livingroom", "kid": "livingroom", "dad": "office"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom", "kid"))
        self.assertEqual(jump, 45)
        self.assertIsNotNone(reason)

    def test_lone_interior_speaker_daytime_is_capped(self):
        # 채민경 혼자 발코니, 아이들·아빠는 학교·회사 — 5.6-sol Wave 69 상황.
        sim = self._sim(start="14:46")
        sim._agent_location = {"mom": "livingroom", "kid": "school", "dad": "office"}
        jump, reason = sim._clamp_time_jump(470, self._spoke("mom"))
        self.assertEqual(jump, 180)
        self.assertIsNotNone(reason)

    def test_night_is_not_capped(self):
        sim = self._sim(start="23:10")
        sim._agent_location = {"mom": "livingroom", "kid": "bedroom", "dad": "bedroom"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom"))
        self.assertEqual(jump, 400)
        self.assertIsNone(reason)

    def test_early_morning_is_not_capped(self):
        sim = self._sim(start="04:30")
        sim._agent_location = {"mom": "livingroom", "kid": "bedroom", "dad": "bedroom"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom"))
        self.assertEqual(jump, 400)

    def test_fully_empty_house_daytime_is_not_capped(self):
        # 모두 외출 — 건너뛸 재집결 장면 자체가 없다.
        sim = self._sim(start="10:00")
        sim._agent_location = {"mom": "office", "kid": "school", "dad": "office"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom", "dad"))
        self.assertEqual(jump, 400)
        self.assertIsNone(reason)

    def test_small_jump_is_never_touched(self):
        sim = self._sim()
        sim._agent_location = {"mom": "livingroom", "kid": "livingroom", "dad": "livingroom"}
        jump, reason = sim._clamp_time_jump(25, self._spoke("mom", "kid", "dad"))
        self.assertEqual(jump, 25)
        self.assertIsNone(reason)

    def test_scene_cap_zero_falls_through_to_daytime_cap(self):
        sim = self._sim(scene_cap=0, start="14:00")
        sim._agent_location = {"mom": "livingroom", "kid": "livingroom", "dad": "office"}
        jump, _ = sim._clamp_time_jump(400, self._spoke("mom", "kid"))
        self.assertEqual(jump, 180)  # 동석 캡은 꺼졌지만 주간 캡은 여전히 적용

    def test_both_caps_zero_disables_clamping(self):
        sim = self._sim(scene_cap=0, daytime_cap=0, start="14:00")
        sim._agent_location = {"mom": "livingroom", "kid": "livingroom", "dad": "office"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom", "kid"))
        self.assertEqual(jump, 400)
        self.assertIsNone(reason)

    def test_silent_agents_do_not_count_as_a_scene(self):
        # kid가 같은 방에 있어도 이번 wave에 발화가 없으면 '진행 중 장면'이 아니다.
        sim = self._sim(start="14:00")
        sim._agent_location = {"mom": "livingroom", "kid": "livingroom", "dad": "office"}
        results = {
            "mom": {"success": True, "clean_content": "혼자 청소나 하자."},
            "kid": {"success": True, "clean_content": "   "},  # 내용 없음
        }
        jump, reason = sim._clamp_time_jump(400, results)
        self.assertEqual(jump, 180)  # 동석 아님 → 주간 캡만

    def test_co_located_monologues_are_not_a_scene_when_nobody_reached(self):
        # 온 가족이 한 방에서 각자 독백(취침)만 하면 보호할 대화가 없다 —
        # 동석 캡을 걸지 않아 밤에 큰 시간 점프가 가능해야 한다. (any_reached=False)
        sim = self._sim(start="23:30")   # 밤 → 주간 캡도 안 걸림
        sim._agent_location = {"mom": "bedroom", "kid": "bedroom", "dad": "bedroom"}
        jump, reason = sim._clamp_time_jump(400, self._spoke("mom", "kid", "dad"),
                                           any_reached=False)
        self.assertEqual(jump, 400)
        self.assertIsNone(reason)
        # 대화가 오갔으면(any_reached=True) 여전히 동석 캡.
        jump2, reason2 = sim._clamp_time_jump(400, self._spoke("mom", "kid", "dad"),
                                             any_reached=True)
        self.assertEqual(jump2, 45)

    def test_state_cap_wins_even_when_a_later_checked_event_cap_is_looser(self):
        # 외부 리뷰 Finding 4 — 예전엔 예정 이벤트 캡이 먼저 걸리면 그 자리에서
        # 바로 반환해, 뒤에 있는(하지만 더 짧은) 상태 해제 캡이 무시됐다. 여기서는
        # 예정 이벤트가 60분 뒤(느슨함), 상태 해제가 10분 뒤(더 급함) — 실제로
        # 더 짧은 쪽(상태 해제)이 이겨야 한다.
        sim = self._sim(start="10:00")
        sim._agent_location = {"mom": "office", "kid": "school", "dad": "office"}
        sim._next_pending_beat = lambda: (sim._elapsed_minutes + 60, "16:30 학원")
        sim._agent_status["mom"] = {"state": "busy", "until_elapsed": sim._elapsed_minutes + 10}
        jump, reason = sim._clamp_time_jump(120, self._spoke("mom"))
        self.assertEqual(jump, 10)
        self.assertIn("상태 해제", reason)

    def test_event_cap_wins_when_it_is_the_tighter_one(self):
        # 반대 방향도 확인 — 예정 이벤트(10분 뒤)가 상태 해제(60분 뒤)보다
        # 급하면 예정 이벤트가 이겨야 한다(둘 다 확인해야 min() 통합이 방향과
        # 무관하게 옳다는 게 검증된다).
        sim = self._sim(start="10:00")
        sim._agent_location = {"mom": "office", "kid": "school", "dad": "office"}
        sim._next_pending_beat = lambda: (sim._elapsed_minutes + 10, "10:10 알림")
        sim._agent_status["mom"] = {"state": "busy", "until_elapsed": sim._elapsed_minutes + 60}
        jump, reason = sim._clamp_time_jump(120, self._spoke("mom"))
        self.assertEqual(jump, 10)
        self.assertIn("예정 이벤트", reason)

    def test_target_duration_deadline_caps_the_jump(self):
        # 새로 추가된 캡 — 목표 기간(target_duration_minutes) 마감을 넘겨
        # 점프하지 않는다. 실제 실행에서 2,880분 목표가 2,995분에야 종료된
        # 초과분(115분)의 원인이었다.
        sim = self._sim(start="10:00")
        sim._agent_location = {"mom": "office", "kid": "school", "dad": "office"}
        sim._target_deadline_elapsed = sim._elapsed_minutes + 20
        jump, reason = sim._clamp_time_jump(120, self._spoke("mom"))
        self.assertEqual(jump, 20)
        self.assertIn("목표 기간", reason)

    def test_target_duration_deadline_is_a_noop_when_not_set(self):
        sim = self._sim(start="10:00")
        sim._agent_location = {"mom": "office", "kid": "school", "dad": "office"}
        self.assertIsNone(sim._target_deadline_elapsed)
        jump, reason = sim._clamp_time_jump(120, self._spoke("mom"))
        self.assertEqual(jump, 120)
        self.assertIsNone(reason)


class TimeJumpEndTimeStrTests(unittest.TestCase):
    """`time_jump` 이벤트의 `end_time_str` (ABM/simulation/runner.py).

    위치 이력 CSV의 `wave_end_time`은 원래 "다음 wave 턴 로그의 time_str"을
    훔쳐보는 방식이라 **마지막 wave가 늘 빈칸**이었다(다음 wave가 없으니까).
    엔진은 마지막 wave에 대해서도 경과분을 판정하므로, 그 delta를 적용한 뒤의
    절대 시각을 이벤트에 함께 실어 CSV가 다음 wave 없이도 종료 시각을 채우게 한다.

    불변식: `end_time_str == _format_time_str(_sim_start_minutes + 이번 wave까지
    누적된 _elapsed_minutes)`. runner에서 `self._elapsed_minutes += jump`는 emit
    **다음**에 실행되므로, emit 시점의 `_elapsed_minutes`에 `jump`를 더해야 한다
    — 이 순서를 뒤집으면 한 wave씩 밀린 시각이 나간다.
    """

    # 분류기가 늘 고르는 normal_scene 은 min==max 로 랜덤 요소를 없애 wave당
    # 경과분을 결정론적으로 만든다. 두 번째 카테고리는 고르지 않지만, ai 모드의
    # sanity 범위(전 카테고리의 min~max)를 넓혀 추론값이 clamp되지 않게 한다.
    CATS = [
        {"id": "normal_scene", "label": "일반 장면",
         "min_minutes": 12, "max_minutes": 12},
        {"id": "long_gap", "label": "긴 공백",
         "min_minutes": 1, "max_minutes": 480},
    ]

    # 기존 필드 — 회귀(필드 삭제/개명) 방지용.
    LEGACY_FIELDS = ("wave", "mode", "used_fallback", "category_id",
                     "category_label", "reason", "raw_minutes", "minutes",
                     "clamp_reason")

    def _llm(self, *, ai_minutes=None):
        """가짜 LLM — 에이전트 턴 / 카테고리 분류 / AI 분 추론 셋을 구분해 응답."""
        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys_text:
                if "분 단위 정수" in sys_text:      # estimate_wave_minutes (ai 모드)
                    if ai_minutes is None:
                        return "not json", "", {}   # AI 실패 → 카테고리 폴백
                    return json.dumps({"minutes": ai_minutes,
                                       "reason": "짧은 대화"}), "", {}
                return json.dumps({"category": "normal_scene",
                                   "reason": "t"}), "", {}
            return json.dumps({
                "content": "안녕하세요.", "action_note": "", "target": "all",
                "move_to": None, "update_appearance": None,
            }), "", {}
        return llm

    def _run(self, *, estimation_mode="category", ai_minutes=None,
             start="14:00", weekday="mon", elapsed_init=0, max_waves=3):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                      for k in ("a", "b")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=self._llm(ai_minutes=ai_minutes),
                time_mode="variable", time_categories=list(self.CATS),
                time_estimation_mode=estimation_mode,
                sim_start_time=start, sim_start_weekday=weekday,
                elapsed_minutes_init=elapsed_init,
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=max_waves, step_delay=0.0)
            jumps = [d for t, d in emitted if t == "time_jump"]
            return sim, jumps

    def _assert_invariant(self, sim, jumps, *, elapsed_init=0):
        """각 이벤트의 end_time_str이 '그 wave 적용 후' 시각과 일치하는지."""
        self.assertTrue(jumps, "time_jump 이벤트가 하나도 없음")
        elapsed = elapsed_init
        for ev in jumps:
            elapsed += ev["minutes"]
            self.assertEqual(
                ev["end_time_str"],
                sim._format_time_str(sim._sim_start_minutes + elapsed),
                f"wave {ev['wave']} 의 end_time_str 불일치",
            )
        # 마지막 이벤트는 run 종료 시점의 시계와 같아야 한다 — CSV 마지막 행이
        # 이 값을 쓰므로 여기서 어긋나면 빈칸이 '틀린 값'으로 바뀔 뿐이다.
        self.assertEqual(elapsed, sim._elapsed_minutes)
        self.assertEqual(
            jumps[-1]["end_time_str"],
            sim._format_time_str(sim._sim_start_minutes + sim._elapsed_minutes),
        )

    def test_category_mode_emits_end_time_str(self):
        sim, jumps = self._run(estimation_mode="category", max_waves=3)

        self._assert_invariant(sim, jumps)
        # 14:00 시작 + wave당 12분 → 2시 12분 / 2시 24분 / 2시 36분
        self.assertEqual([e["end_time_str"] for e in jumps],
                         ["1일차 월요일 오후 2시 12분",
                          "1일차 월요일 오후 2시 24분",
                          "1일차 월요일 오후 2시 36분"])

    def test_ai_mode_emits_end_time_str(self):
        sim, jumps = self._run(estimation_mode="ai", ai_minutes=7, max_waves=3)

        self.assertEqual([e["mode"] for e in jumps], ["ai"] * 3)
        self.assertEqual([e["minutes"] for e in jumps], [7, 7, 7])
        self._assert_invariant(sim, jumps)

    def test_ai_fallback_path_also_emits_end_time_str(self):
        # AI 추론 실패 → normal_scene 카테고리 폴백. 이 경로도 emit 지점은 같다.
        sim, jumps = self._run(estimation_mode="ai", ai_minutes=None, max_waves=2)

        self.assertTrue(all(e["used_fallback"] for e in jumps))
        self.assertTrue(all(e["category_id"] == "normal_scene" for e in jumps))
        self._assert_invariant(sim, jumps)

    def test_resolve_time_category_falls_back_to_first_row_not_a_magic_id(self):
        # id는 설정 화면에 노출되지 않는 순수 내부 키다(라벨·범위만 편집 가능,
        # frontend/js/sim/settings/time-categories.js) — 사용자가 "normal_scene"
        # id를 가진 행의 라벨을 완전히 다른 뜻으로 바꿔놓아도, 알 수 없는 id
        # 요청은 그 특정 이름을 찾아가는 대신 목록의 **첫 번째 카테고리**로
        # 떨어져야 한다. 예전엔 "id=='normal_scene'인 행"을 위치와 무관하게
        # 특별 취급해서, 사용자가 첫 번째 행을 새 기본값으로 삼으려 해도
        # 조용히 무시되고 다른 위치의 "normal_scene" 행으로 갔다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=lambda *a, **kw: ("", "", {}),
                time_mode="variable",
                time_categories=[
                    {"id": "first_real",   "label": "첫 번째(사용자가 새 기본값으로 삼음)",
                     "min_minutes": 9, "max_minutes": 9},
                    {"id": "normal_scene", "label": "라벨을 완전히 다른 뜻으로 바꿔놓음",
                     "min_minutes": 77, "max_minutes": 77},
                ],
            )
            # 존재하지 않는 id → 첫 번째 카테고리로 폴백 (다른 위치의 "normal_scene"
            # 행으로 가지 않는다).
            self.assertEqual(sim._resolve_time_category("hallucinated_id")["id"], "first_real")
            # "normal_scene"을 정확히 요청하면 그 항목을 그대로 준다 — 이건
            # 폴백이 아니라 정상적인 직접 일치이므로 당연히 존중된다.
            self.assertEqual(sim._resolve_time_category("normal_scene")["id"], "normal_scene")

    def test_end_time_str_is_not_off_by_one_wave(self):
        # 회귀 방지: `_elapsed_minutes += jump` 뒤에 계산하거나(=한 wave 앞섬)
        # jump 를 빼먹으면(=한 wave 뒤처짐) 첫 이벤트가 시작 시각 그대로 나온다.
        sim, jumps = self._run(max_waves=2)
        self.assertNotEqual(jumps[0]["end_time_str"],
                            sim._format_time_str(sim._sim_start_minutes))

    def test_end_time_str_rolls_over_midnight(self):
        # 자정을 넘는 wave 도 일차·요일까지 함께 넘어간 문자열이어야 한다.
        sim, jumps = self._run(start="23:50", weekday="mon", max_waves=2)

        self._assert_invariant(sim, jumps)
        self.assertEqual(jumps[0]["end_time_str"], "2일차 화요일 오전 0시 02분")

    def test_resumed_run_counts_from_restored_elapsed(self):
        # /continue 로 복원된 누적 경과(elapsed_minutes_init)가 기준점이어야 한다.
        sim, jumps = self._run(elapsed_init=100, max_waves=2)

        self._assert_invariant(sim, jumps, elapsed_init=100)
        self.assertEqual(jumps[0]["end_time_str"],
                         sim._format_time_str(sim._sim_start_minutes + 112))

    def test_legacy_fields_are_untouched(self):
        # end_time_str 추가로 기존 필드가 사라지거나 개명되지 않았는지.
        _, jumps = self._run(estimation_mode="category", max_waves=1)

        ev = jumps[0]
        for field in self.LEGACY_FIELDS:
            self.assertIn(field, ev)
        self.assertIn("end_time_str", ev)
        self.assertEqual(ev["mode"], "category")
        self.assertIs(ev["used_fallback"], False)
        self.assertEqual(ev["category_id"], "normal_scene")
        self.assertEqual(ev["category_label"], "일반 장면")
        self.assertEqual(ev["raw_minutes"], 12)
        self.assertEqual(ev["minutes"], 12)
        self.assertIsNone(ev["clamp_reason"])

    def test_time_jump_is_persisted_with_the_new_field(self):
        # DB 스키마 변경 없이 payload 추가만으로 영속화되는지 (data_json 그대로).
        from ABM.simulation.core import _PERSIST_EVENTS
        self.assertIn("time_jump", _PERSIST_EVENTS)


class TimeClassifierCurrentTimeTests(unittest.TestCase):
    """Layer 0 — 시간 분류기 프롬프트에 현재 시각 주입 (ABM/time_classifier.py)."""

    def _run(self, current_time):
        from ABM.time_classifier import classify_wave_time
        captured = {}
        def llm(messages, max_tokens=None, **kw):
            captured["user"] = messages[-1]["content"]
            return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
        classify_wave_time(
            [{"speaker": "a", "content": "안녕", "action_note": ""}],
            [{"id": "normal_scene", "label": "일반"}],
            llm, current_time=current_time,
        )
        return captured["user"]

    def test_current_time_block_is_present_when_given(self):
        user = self._run("화요일 오후 2시 46분")
        self.assertIn("[현재 시각]", user)
        self.assertIn("화요일 오후 2시 46분", user)

    def test_block_is_omitted_when_empty(self):
        self.assertNotIn("[현재 시각]", self._run(""))

    def test_placement_and_next_beat_blocks_pass_through(self):
        from ABM.time_classifier import estimate_wave_minutes
        cap = {}
        def llm(messages, max_tokens=None, **kw):
            cap["user"] = messages[-1]["content"]
            cap["sys"]  = messages[0]["content"]
            return json.dumps({"reason": "x", "minutes": 5}), "", {}
        estimate_wave_minutes(
            [{"speaker": "짱구", "content": "놀자", "action_note": ""}],
            llm, current_time="화요일 오후 2시",
            placement="여러 곳에 흩어져 있음 (거실 1명, 회사 1명)",
            next_beat="16:00 (지금부터 47분 뒤)",
        )
        self.assertIn("[인물 배치] 여러 곳에 흩어져", cap["user"])
        self.assertIn("[다음 예정 시각] 16:00 (지금부터 47분 뒤)", cap["user"])
        self.assertIn("넘겨 점프하지 마십시오", cap["user"])
        self.assertIn("대사 1줄", cap["user"])
        # 앵커 문구 — 스텁 LLM들이 호출 종류 구분에 쓴다.
        self.assertIn("시간 관찰자", cap["sys"])
        self.assertIn("분 단위 정수", cap["sys"])

    def test_optional_blocks_fold_when_absent(self):
        from ABM.time_classifier import estimate_wave_minutes
        cap = {}
        def llm(messages, max_tokens=None, **kw):
            cap["user"] = messages[-1]["content"]
            return json.dumps({"reason": "x", "minutes": 5}), "", {}
        estimate_wave_minutes(
            [{"speaker": "a", "content": "안녕", "action_note": ""}], llm,
        )
        self.assertNotIn("[현재 시각]", cap["user"])
        self.assertNotIn("[인물 배치]", cap["user"])
        self.assertNotIn("[다음 예정 시각]", cap["user"])


class TimedEventTests(unittest.TestCase):
    """at_time(시계 시각) 트리거 이벤트 + 시간 추론이 예정 시각을 넘기지 않는지.

    "짱구 태권도 16:00" 같은 예정 서사가, 앞쪽에서 다들 흩어졌다고 보고 시간을
    크게 점프해버리면 통째로 스킵된다. at_time 이벤트는 (1) 시계가 그 시각에
    도달한 첫 wave에 발동하고 (2) 시간 추론·클램프가 그 시각을 넘겨 점프하지
    않도록 상한이 된다.
    """

    def _sim(self, events, *, start="14:00", weekday="mon", est="category",
             ai_minutes=None, elapsed_init=0, time_mode="variable", time_per_wave=0,
             wave_base_init=0, infection_model=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        # 두 카테고리 다 min==max 라 경과분이 결정론적이다. 분류기 스텁은 늘 "gap".
        cats = [{"id": "scene", "label": "장면", "min_minutes": 12, "max_minutes": 12},
                {"id": "gap",   "label": "공백", "min_minutes": 300, "max_minutes": 300}]

        def llm(messages, max_tokens=None, **kw):
            sys = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys:
                if "분 단위 정수" in sys:
                    if ai_minutes is None:
                        return "not json", "", {}
                    return json.dumps({"reason": "x", "minutes": ai_minutes}), "", {}
                return json.dumps({"reason": "x", "category": "gap"}), "", {}
            return json.dumps({"content": "...", "action_note": "", "target": "self",
                               "move_to": None, "update_appearance": None}), "", {}

        self._tmp = tempfile.TemporaryDirectory()
        self._events = events
        agents = {k: Agent(k, f"너는 {k}다.", self._tmp.name, token_limit=4096)
                  for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] t"}], self._tmp.name,
            llm=llm, time_mode=time_mode, time_categories=cats,
            time_per_wave=time_per_wave, time_estimation_mode=est, sim_start_time=start,
            sim_start_weekday=weekday, elapsed_minutes_init=elapsed_init,
            wave_base_init=wave_base_init,
            infection_model=infection_model,
        )
        self._emitted = []
        sim._emit = lambda t, d: self._emitted.append((t, d))
        return sim

    def _go(self, sim, *, max_waves=4):
        sim.run("a", max_waves=max_waves, step_delay=0.0,
                events=self._events, resume_wave={"a": [], "b": []})

    def tearDown(self):
        if getattr(self, "_tmp", None):
            self._tmp.cleanup()

    def _jumps(self):
        return [d for t, d in self._emitted if t == "time_jump"]

    def _mem(self, sim, key):
        return [m.get("content", "") for m in sim.agents[key].memory]

    def test_event_fires_when_clock_reaches_at_time_and_jump_is_capped(self):
        sim = self._sim([{"at_time": "15:00", "type": "system_message",
                          "message": "학원 갈 시간", "targets": ["a"]}])
        self._go(sim, max_waves=4)
        # 15:00(경과 60분)에 정확히 도달해 발동
        self.assertIn("[시스템] 학원 갈 시간", self._mem(sim, "a"))
        # wave 0: 300분을 원했지만 예정 이벤트 전까지 60분으로 캡
        j = self._jumps()
        self.assertEqual(j[0]["minutes"], 60)
        self.assertIn("예정 이벤트", j[0]["clamp_reason"])

    def test_system_message_notification_forces_target_into_this_waves_turn(self):
        # "b"는 시작 current_wave에 전혀 없다(라우팅으로 초대된 적 없음) — a만
        # 시작한다. at_time 알림이 "b"에게 뜨면 memory에 조용히 쌓이기만 하는 게
        # 아니라 **같은 wave**에 실제 발화 기회를 강제로 받아야 한다 — 안 그러면
        # "16:30. 학원 갈 시간이다" 가 그가 자연히 다시 초대될 때까지(누가 부르거나
        # 전원 침묵·소외 재투입이 올 때까지) 반응 없이 미뤄진다.
        sim = self._sim([{"at_time": "14:30", "type": "system_message",
                          "message": "학원 갈 시간", "targets": ["b"]}], start="14:30")
        starts, completes = [], []
        base = sim._emit
        def _capture(t, d):
            if t == "wave_start":
                starts.append(sorted(d.get("agents", [])))
            elif t == "turn_complete":
                completes.append(d.get("speaker"))
            else:
                base(t, d)
        sim._emit = _capture
        sim.run("a", max_waves=1, step_delay=0.0, events=self._events, resume_wave={"a": []})

        self.assertIn("[시스템] 학원 갈 시간", self._mem(sim, "b"))
        self.assertIn("b", starts[0])          # 같은 wave의 발화 후보 명단에 강제 편입
        self.assertIn("b", completes)          # 실제로 턴을 받아 응답했다

    def test_continue_past_the_beat_does_not_refire_it(self):
        # 이미 16:00(경과 120분)에서 이어가기 — 15:00 이벤트는 지난 것으로 본다.
        sim = self._sim([{"at_time": "15:00", "type": "system_message",
                          "message": "학원 갈 시간", "targets": ["a"]}],
                        elapsed_init=120)
        self._go(sim, max_waves=2)
        self.assertNotIn("[시스템] 학원 갈 시간", self._mem(sim, "a"))

    def test_at_time_before_start_rolls_to_next_day(self):
        sim = self._sim([{"at_time": "09:00", "type": "system_message",
                          "message": "x"}], start="14:00")
        self._go(sim, max_waves=0)
        self.assertEqual(sim._timed_events[0]["next_at"], (9 * 60) - (14 * 60) + 1440)

    def test_fired_events_carry_the_wave_they_fired_on(self):
        # scene_event emit 에 wave 를 안 실으면 _emit 이 0 으로 기록해서 마크다운
        # 내보내기가 모든 시나리오 이벤트를 Wave 0 에 몰아 버린다(실측 회귀).
        sim = self._sim([{"at_time": "15:00", "type": "system_message",
                          "message": "하교", "targets": ["a"]}])
        seen = []
        base = sim._emit
        sim._emit = lambda t, d: (seen.append((t, d.get("wave"), d.get("event_type")))
                                  if t == "scene_event" else base(t, d))
        self._go(sim, max_waves=8)
        fires = [w for (t, w, et) in seen if et == "system_message"]
        self.assertTrue(fires, "이벤트가 발동하지 않음")
        self.assertTrue(all(w and w > 0 for w in fires),
                        f"이벤트가 Wave 0 으로 기록됨: {fires}")

    def test_at_days_recurs_only_on_matching_weekdays(self):
        # 월요일 05:50 시작. 짱구 태권도 = 월·수·금 16:30. 첫 도래는 그날(월) 16:30.
        sim = self._sim([{"at_time": "16:30", "at_days": ["mon", "wed", "fri"],
                          "type": "system_message", "message": "태권도", "targets": ["a"]}],
                        start="05:50", weekday="mon")
        self._go(sim, max_waves=0)
        first = sim._timed_events[0]["next_at"]
        self.assertEqual(first, (16 * 60 + 30) - (5 * 60 + 50))   # 월 16:30
        # 그다음 도래는 수요일 16:30 (이틀 뒤)
        from ABM.simulation.runner import _beat_occurrence_after
        nxt = _beat_occurrence_after(16 * 60 + 30, {0, 2, 4}, first,
                                     sim._sim_start_minutes, sim._sim_start_weekday_idx)
        self.assertEqual(nxt - first, 2 * 1440)

    def test_ai_estimator_hi_is_capped_to_the_next_beat(self):
        # LLM은 300분을 원하지만 14:30(경과 30분) 이벤트가 있어 hi=30으로 캡된다.
        sim = self._sim([{"at_time": "14:30", "type": "system_message", "message": "b"}],
                        est="ai", ai_minutes=300)
        self._go(sim, max_waves=2)
        j = self._jumps()
        self.assertEqual(j[0]["minutes"], 30)      # 300 → hi 캡 30
        self.assertEqual(j[0]["raw_minutes"], 30)  # estimate_wave_minutes 내부에서 이미 clamp

    def test_idle_forced_jump_also_respects_the_next_beat(self):
        # 가족이 각자 흩어져 연속 전원 침묵 → idle 스케줄 강제 점프도 예정 이벤트 시각은
        # 넘기지 않아야 한다. (하교·학원이 "다들 나간 낮"에 통째로 건너뛰던 버그)
        sim = self._sim([{"at_time": "15:00", "at_days": ["mon"], "type": "system_message",
                          "message": "하교", "targets": ["a"]}], start="12:00", weekday="mon")
        # a, b 를 서로 도달 불가한 위치로 — 각자 독백만 하므로 매 wave 전원
        # 침묵이 이어져 2회째부터 idle 점프가 난다.
        sim._agent_location = {"a": "회사", "b": "학교"}
        sim._exterior_locations = {"회사", "학교"}
        jumps = []
        base = sim._emit
        sim._emit = lambda t, d: (jumps.append((d.get("mode"), d.get("minutes"),
                                                d.get("clamp_reason")))
                                  if t == "time_jump" else base(t, d))
        sim.run("a", max_waves=20, step_delay=0.0, events=self._events,
                resume_wave={"a": [], "b": []})
        idle = [(m, r) for (mode, m, r) in jumps if mode == "idle"]
        self.assertTrue(idle, "idle 점프가 발생하지 않음")
        # 15:00(경과 180분)을 넘긴 idle 점프가 없어야 한다.
        elapsed = 0
        for mode, mins, reason in jumps:
            if elapsed < 180:
                self.assertLessEqual(elapsed + mins, 180,
                                     f"idle 점프가 15:00 을 넘김: {jumps}")
            elapsed += mins
        self.assertIn("[시스템] 하교", self._mem(sim, "a"))

    def test_no_timed_events_leaves_time_logic_untouched(self):
        sim = self._sim([{"wave": 1, "type": "system_message", "message": "평범한 이벤트"}])
        self._go(sim, max_waves=2)
        self.assertEqual(sim._timed_events, [])
        self.assertIn("[시스템] 평범한 이벤트", self._mem(sim, "a"))
        # 예정 이벤트가 없으니 300분 점프가 그대로(동석/주간 캡도 위치 미설정이라 미적용)
        self.assertEqual(self._jumps()[0]["minutes"], 300)

    def test_at_time_schema_validation(self):
        from backend.api.simulation.schemas import ScenarioEvent
        self.assertEqual(ScenarioEvent(type="system_message", at_time="9:5").at_time, "09:05")
        self.assertEqual(ScenarioEvent(type="system_message").at_time, "")   # 기본 = wave 트리거
        for bad in ("16", "25:00", "12:99", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    ScenarioEvent(type="system_message", at_time=bad)

    def test_fixed_mode_fires_at_time_event_as_the_clock_advances(self):
        # fixed 모드: _elapsed_minutes 는 run 내내 고정이고 벽시계는
        # run_wave*time_per_wave 로 흐른다. 예전엔 at_time 판정이 _elapsed_minutes
        # 를 직접 봐서 fixed 모드에서 영영 발동하지 않았다(평가서 #1).
        sim = self._sim([{"at_time": "09:30", "type": "system_message",
                          "message": "학원", "targets": ["a"]}],
                        start="09:00", time_mode="fixed", time_per_wave=30)
        self._go(sim, max_waves=4)
        self.assertIn("[시스템] 학원", self._mem(sim, "a"))

    def test_exited_agent_is_dropped_from_the_wave_it_exits_on(self):
        # agent_exit 는 active_agents/_pending_wave 에서만 지운다 — current_wave
        # 를 그대로 두면 이미 나간 인물이 그 wave 에 계속 발화한다(평가서 #4).
        sim = self._sim([{"wave": 0, "type": "agent_exit", "agent": "b"}])
        starts = []
        base = sim._emit
        sim._emit = lambda t, d: (starts.append(sorted(d.get("agents", [])))
                                  if t == "wave_start" else base(t, d))
        self._go(sim, max_waves=1)
        self.assertEqual(starts[0], ["a"])   # b 는 wave 0 에서 이미 퇴장

    def test_event_infection_anchor_is_not_double_counted_on_fixed_resume(self):
        # fixed 모드 이어가기: elapsed=150(=09:00+2.5h), wave_base=5.
        # at_time=11:30 감염 이벤트는 재개 첫 wave 에 발동하고, 감염 시각은
        # 실제 경과 150분이어야 한다 — 예전엔 _set_infected 가 disp_wave(=5)를
        # _current_elapsed_minutes 에 넘겨 150 + 5*30 = 300 으로 밀렸다(평가서 #5).
        model = {"enabled": True, "disease_name": "열",
                 "beta": 0.0,
                 "symptom_stages": [{"id": "s", "label": "s", "min_minutes": 0,
                                     "max_minutes": 999, "symptom_text": "..."}],
                 "immune_after_recovery": True}
        sim = self._sim([{"at_time": "11:30", "type": "infect_agent", "agent": "a",
                          "message": "환자 0"}],
                        start="09:00", time_mode="fixed", time_per_wave=30,
                        elapsed_init=150, wave_base_init=5, infection_model=model)
        self._go(sim, max_waves=1)
        # 감염은 이제 즉시 I가 아니라 잠복기(E)로 들어간다 — SEIR 모델.
        self.assertEqual(sim._agent_infection["a"]["status"], "E")
        self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 150)


class _ScriptedLLM:
    """에이전트별·호출순서별 응답을 미리 정해두는 스텁 LLM.

    script = {"a": [{"content":..., "target":..., "move_to":..., "bring_along":[...],
                     "update_appearance":..., "action_note":...}, ...], ...}
    시스템 프롬프트의 "너는 {key}다." 로 화자를 식별한다. 스크립트가 소진되면
    마지막 항목을 반복한다. 생략된 필드는 None(=미사용).
    """

    def __init__(self, script: dict):
        self.script = script
        self.calls: dict[str, int] = {}

    def __call__(self, messages, max_tokens=None, **kw):
        sys_text = messages[0].get("content", "") if messages else ""
        if "시간 관찰자" in sys_text:  # time_classifier 호출
            return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
        key = next(k for k in self.script if f"너는 {k}다." in sys_text)
        idx = self.calls.get(key, 0)
        self.calls[key] = idx + 1
        turns = self.script[key]
        turn  = turns[idx] if idx < len(turns) else turns[-1]
        return json.dumps({
            "content":           turn.get("content", "..."),
            "action_note":       turn.get("action_note", ""),
            "target":            turn.get("target", "self"),
            "move_to":           turn.get("move_to"),
            "bring_along":       turn.get("bring_along"),
            "update_appearance": turn.get("update_appearance"),
            "enter_state":       turn.get("enter_state"),
            # 휴대폰 메시지 — 스크립트에 있을 때만 싣는다(없으면 기존 응답 JSON 과 글자 단위로 같게).
            **({"phone_message": turn["phone_message"]} if "phone_message" in turn else {}),
        }), "", {}


class CrossedSpeechTests(unittest.TestCase):
    """엇갈린 대사(2026-11-05 결정) — 같은 wave 의 턴은 병렬이라, 그 wave 에 자기도 턴을 한 사람이 받는
    그 wave 의 말은 "동시에 나온 말"로 표시한다(status.CROSSED_KEY → step.CROSSED_NOTE).

    실측 상황: 깬 짱구가 "배고파"라고 하는 동안 엄마가 "일어나"라고 하면, 짱구 기억엔 "내: 배고파 →
    엄마: 일어나" 순서로 쌓여 엄마가 듣고도 일어나라고 한 것처럼 읽혔다.
    """

    _ROOM = [{"name": "거실", "connects_to": []}]
    _TIME = [{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}]

    def _run(self, tmp, script, resume_wave, max_waves=2):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script), agent_locations={k: "거실" for k in script},
            location_graph=self._ROOM, time_mode="variable", time_categories=self._TIME,
        )
        turns = NaturalStatusExpiryTests._record_turns(sim)
        sim.run(next(iter(resume_wave)), max_waves=max_waves, step_delay=0.0,
                starvation_waves=100, resume_wave=resume_wave)
        return sim, turns

    def test_messages_from_the_same_wave_are_marked_crossed_for_both_speakers(self):
        from ABM.simulation.status import CROSSED_KEY
        from ABM.simulation.step import CROSSED_NOTE
        script = {"a": [{"content": "배고파, 밥 줘.", "target": "b"}],
                  "b": [{"content": "일어나!",       "target": "a"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, turns = self._run(tmp, script, {"a": [], "b": []})
            a_w1 = [inc for w, k, inc in turns if k == "a" and w == 1][0]
            b_w1 = [inc for w, k, inc in turns if k == "b" and w == 1][0]
            self.assertEqual(a_w1, [{"speaker": "b", "content": "일어나!", "action_note": "", CROSSED_KEY: True}])
            self.assertEqual(b_w1, [{"speaker": "a", "content": "배고파, 밥 줘.", "action_note": "", CROSSED_KEY: True}])
            # LLM 이 보는 기억: 자기 말 뒤에 상대 말 + 동시 설명.
            texts = [m["content"] for m in sim.agents["a"].memory]
            i_own = next(i for i, t in enumerate(texts) if "배고파" in t)
            i_in  = next(i for i, t in enumerate(texts) if t.startswith("[b] 일어나!"))
            self.assertLess(i_own, i_in)
            self.assertEqual(texts[i_in], f"[b] 일어나!\n{CROSSED_NOTE}")

    def test_reply_after_hearing_is_not_marked(self):
        # W0 a 만 말한다 → W1 b 는 그 말을 듣고 답한다(b 는 W0 에 턴이 없었다 — 동시가 아님)
        # → W2 a 가 받는 b 의 답도 a 가 W1 에 턴이 없었으므로 동시가 아니다.
        from ABM.simulation.status import CROSSED_KEY
        from ABM.simulation.step import CROSSED_NOTE
        script = {"a": [{"content": "배고파.", "target": "b"}],
                  "b": [{"content": "밥 차려 줄게.", "target": "a"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, turns = self._run(tmp, script, {"a": []}, max_waves=3)
            b_w1 = [inc for w, k, inc in turns if k == "b" and w == 1][0]
            a_w2 = [inc for w, k, inc in turns if k == "a" and w == 2][0]
            self.assertNotIn(CROSSED_KEY, b_w1[0])
            self.assertNotIn(CROSSED_KEY, a_w2[0])
            self.assertFalse(any(CROSSED_NOTE in m["content"] for m in sim.agents["a"].memory))

    def test_compression_prompt_explains_the_crossed_note(self):
        # Codex 리뷰 2026-11-05 P2: 압축 입력엔 "[수신] [b] 일어나!\n(↔ 동시에 나온 말: …)" 가 그대로 들어간다 —
        # 압축 LLM 이 엔진 설명을 등장인물의 말·지속 사실로 옮기지 않게 규칙이 같은 표식을 가리켜야 한다.
        from ABM.memory_compressor import _COMPRESSION_PROMPT, _format_messages
        from ABM.simulation.step import CROSSED_NOTE
        marker = CROSSED_NOTE.split(":", 1)[0]            # "(↔ 동시에 나온 말"
        self.assertIn(marker, _COMPRESSION_PROMPT)
        self.assertIn("등장인물이 한\n  말이 아니므로", _COMPRESSION_PROMPT)
        self.assertIn("내 말을 듣고 한 반응으로 요약하지 마세요", _COMPRESSION_PROMPT)
        text = _format_messages([{"role": "assistant", "content": "배고파"},
                                 {"role": "user", "content": f"[b] 일어나!\n{CROSSED_NOTE}"}], 0, 0)
        self.assertIn(marker, text)
        _COMPRESSION_PROMPT.format(agent_name="a", existing_memory="", messages_text=text)   # 중괄호 깨짐 없음

    def test_scene_messages_are_not_marked(self):
        # 같은 wave 에 턴을 한 사람이라도 씬(도착 알림 등)은 응답이 아니라 관찰이라 표시하지 않는다.
        from ABM.simulation.status import CROSSED_KEY
        script = {"a": [{"content": "어디 가?", "target": "b"}],
                  "b": [{"content": "잠깐.", "target": "a", "move_to": "부엌"}, {"content": "왔어.", "target": "a"}]}
        room = [{"name": "거실", "connects_to": ["부엌"]}, {"name": "부엌", "connects_to": ["거실"]}]
        with tempfile.TemporaryDirectory() as tmp:
            from ABM.agent import Agent
            from ABM.simulation import Simulation
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                             llm=_ScriptedLLM(script), agent_locations={"a": "거실", "b": "거실"},
                             location_graph=room, time_mode="variable", time_categories=self._TIME)
            turns = NaturalStatusExpiryTests._record_turns(sim)
            sim.run("a", max_waves=2, step_delay=0.0, starvation_waves=100, resume_wave={"a": [], "b": []})
        a_w1 = [inc for w, k, inc in turns if k == "a" and w == 1][0]
        scenes = [m for m in a_w1 if m["speaker"] == "씬"]
        speech = [m for m in a_w1 if m["speaker"] != "씬"]
        self.assertTrue(scenes, a_w1)                              # b 의 이탈 알림
        self.assertFalse(any(m.get(CROSSED_KEY) for m in scenes))
        self.assertTrue(all(m.get(CROSSED_KEY) for m in speech))  # b 가 떠나며 한 말은 동시


class MoveRoutingTests(unittest.TestCase):
    """move_to(이동)와 발화 라우팅/씬 통보의 순서 회귀 (ABM/simulation/runner.py).

    핵심 불변식: 발화 라우팅은 turn.py의 엣지 기록과 **같은 이동 전 스냅샷**으로
    판정돼야 한다. 이동 후 스냅샷으로 재해석하면 같은 턴에 발화하며 떠난
    에이전트의 말이 그래프엔 남고 수신자에겐 안 가는 "유령 발화"가 된다.
    """

    LOCATION_GRAPH = [
        {"name": "입구", "connects_to": ["매장"]},
        {"name": "매장", "connects_to": ["입구", "창고"]},
        {"name": "창고", "connects_to": ["매장"]},
    ]

    def _run(self, script, *, max_waves=1, locations=None,
             resume_wave=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {
                key: Agent(key, f"너는 {key}다.", tmp, token_limit=4096)
                for key in ("a", "b")
            }
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations=locations or {"a": "매장", "b": "매장"},
                location_graph=self.LOCATION_GRAPH,
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=max_waves, step_delay=0.0,
                    resume_wave=resume_wave)
            return sim, emitted

    @staticmethod
    def _spoken(msgs):
        """씬 메시지를 제외한 실제 발화만."""
        return [m for m in msgs if m["speaker"] != "씬"]

    def test_farewell_reaches_origin_room(self):
        # a가 같은 턴에 b에게 말하면서 창고로 떠난다. 이동 후 위치로 라우팅하면
        # (a@창고 vs b@매장) 이 작별 인사가 통째로 폐기된다.
        sim, _ = self._run({
            "a": [{"content": "먼저 갈게.", "target": ["b"], "move_to": "창고"}],
            "b": [{"content": "응.",       "target": "self"}],
        })

        self.assertIn("b", sim._pending_wave)
        self.assertEqual(
            [m["content"] for m in self._spoken(sim._pending_wave["b"])],
            ["먼저 갈게."],
        )
        self.assertEqual(sim._agent_location["a"], "창고")

    def test_edge_and_routing_agree(self):
        # turn_complete.new_edges(그래프·피드·DB)와 실제 next_wave 수신자가
        # 같은 진실 원천을 봐야 한다. 서로를 타겟하도록 wave 0에 둘 다 투입.
        sim, emitted = self._run(
            {
                "a": [{"content": "먼저 갈게.",  "target": ["b"], "move_to": "창고"}],
                "b": [{"content": "어, 조심해.", "target": ["a"]}],
            },
            resume_wave={"a": [], "b": []},
        )

        edge_targets = {
            e["target"]
            for t, d in emitted if t == "turn_complete"
            for e in d["new_edges"]
        }
        routed_recipients = {
            key for key, msgs in sim._pending_wave.items()
            if self._spoken(msgs)
        }

        self.assertEqual(edge_targets, {"a", "b"})
        self.assertEqual(edge_targets, routed_recipients)

    def test_departure_scene_injected_at_origin(self):
        # 내부 → 내부 이동. 도착지 알림만 있고 출발지 알림이 없으면 남은 쪽은
        # 상대가 떠난 걸 모른 채 계속 말을 건다.
        sim, _ = self._run({
            "a": [{"content": "창고 좀 볼게.", "target": "self", "move_to": "창고"}],
            "b": [{"content": "음.",          "target": "self"}],
        })

        scene = [m["content"] for m in sim._pending_wave.get("b", [])
                 if m["speaker"] == "씬"]
        self.assertEqual(scene, ["[씬] a이(가) 자리를 떠났다."])

    def test_situation_context_reflects_new_location(self):
        # 이미 정상 동작하는 경로의 회귀 가드 — 라우팅 순서를 바꿔도 다음 wave의
        # [현재 상황] 블록은 이동 후 위치를 반영해야 한다.
        # b를 입구에 두어 wave 0의 next_wave가 비게 하고(씬 주입 대상 없음),
        # 대화가 비면 전원 재투입되므로 a가 wave 1에도 돈다.
        sim, emitted = self._run(
            {
                "a": [{"content": "창고 좀 볼게.", "target": "self", "move_to": "창고"},
                      {"content": "여긴 창고군.", "target": "self"}],
                "b": [{"content": "음.", "target": "self"}],
            },
            max_waves=2,
            locations={"a": "매장", "b": "입구"},
        )

        situations = {
            (d["agent"], d["wave"]): d["text"]
            for t, d in emitted if t == "turn_situation"
        }
        self.assertIn("현재 위치: 매장", situations[("a", 0)])
        self.assertIn("현재 위치: 창고", situations[("a", 1)])
        self.assertIn("현재 위치: 입구", situations[("b", 1)])


class PostMoveDeliveryTests(unittest.TestCase):
    """이동 후 보강 배달(post-move delivery) 회귀 (runner `_deliver_post_move`).

    배경(case1 v9 W26): 거실의 엄마가 "짱구야! 얼른 씻고 나와"라며 화장실 문
    앞으로 걸어갔다(같은 zone 1홉 이동). 1차 라우팅은 이동 전 스냅샷이라 짱구가
    다른 방으로 판정돼 말이 폐기됐다. "말은 떠나기 전에 했다"(출발지 사람은
    듣는다)는 유지한 채, "걸어가며 한 말은 도착지에서도 들린다"를 더한다.
    """

    GRAPH = [
        {"name": "거실",       "connects_to": ["공용화장실", "동네"], "zone": "집"},
        {"name": "공용화장실", "connects_to": ["거실"],               "zone": "집"},
        {"name": "동네",       "connects_to": ["거실", "학교"],       "zone": "마을"},
        {"name": "학교",       "connects_to": ["동네"],               "zone": "마을"},
    ]

    def _run(self, script, locations, *, setup=None, zone_travel=(0, 0), wave0=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations=locations, location_graph=self.GRAPH,
                zone_travel_min_minutes=zone_travel[0],
                zone_travel_max_minutes=zone_travel[1],
                time_mode="variable",
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            if setup:
                setup(sim)
            sim.run("a", max_waves=1, step_delay=0.0,
                    resume_wave=wave0 or {"a": []})
            return sim, emitted

    @staticmethod
    def _heard(sim, key, speaker="a"):
        return [m["content"] for m in sim._pending_wave.get(key, [])
                if m["speaker"] == speaker]

    @staticmethod
    def _deliveries(emitted):
        return [d for t, d in emitted if t == "post_move_delivery"]

    def test_same_zone_one_hop_direct_target_is_delivered(self):
        # W26 재현 — 사람 지목 move_to(b)로 한 칸 걸어가며 b를 부른다.
        sim, emitted = self._run(
            {"a": [{"content": "짱구야! 얼른 씻고 나와.", "target": ["b"],
                    "move_to": "b", "action_note": "화장실 문 앞으로 다가가 말을 건다"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"},
        )
        self.assertEqual(sim._agent_location["a"], "공용화장실")
        self.assertEqual(self._heard(sim, "b"), ["짱구야! 얼른 씻고 나와."])
        # 도착 씬이 대사보다 앞에 온다(자연스러운 순서).
        contents = [m["content"] for m in sim._pending_wave["b"]]
        self.assertIn("도착했다", contents[0])
        # 관계 그래프 edge + 영속 이벤트 정합성.
        self.assertIn(("a", "b"), {(e["source"], e["target"]) for e in sim.edges})
        dl = self._deliveries(emitted)
        self.assertEqual(len(dl), 1)
        self.assertEqual((dl[0]["speaker"], dl[0]["target"], dl[0]["location"]),
                         ("a", "b", "공용화장실"))
        self.assertEqual(dl[0]["new_edges"][0]["target"], "b")
        # 말이 닿았으므로 b 는 다음 wave 에 실제 incoming 으로 턴을 받는다
        # (빈 incoming 소외 재투입이 아니라).
        self.assertTrue(sim._pending_wave["b"])

    def test_markdown_export_shows_post_move_delivery_scene(self):
        from ABM.export.markdown import render_markdown
        log = [{"speaker": "a", "content": "짱구야!", "targets": ["b"], "wave": 26,
                "timestamp": 1.0}]
        events = [{"event_type": "post_move_delivery", "wave": 26, "timestamp": 2.0,
                   "data": {"wave": 26, "speaker": "a", "speaker_display": "봉미선",
                            "target": "b", "target_display": "신짱구",
                            "from": "거실", "location": "공용화장실"}}]
        cfg = {"agents": [{"name": "a", "display_name": "봉미선"},
                          {"name": "b", "display_name": "신짱구"}]}
        md = render_markdown(config=cfg, shared_log=log, events=events, now=0)
        line = "> **[🗣️ 씬]** *봉미선의 말이 이동 후 신짱구에게 전달됐다 (공용화장실)*"
        self.assertIn(line, md)
        self.assertLess(md.index("짱구야!"), md.index(line))   # 대사 뒤
        md_off = render_markdown(config=cfg, shared_log=log, events=events, now=0,
                                 include={"time", "action"})
        self.assertNotIn("이동 후", md_off)                      # 이동 토글에 묶임

    def test_busy_direct_target_is_still_delivered(self):
        # sleep/busy 대상도 직접 부르면 전달(1차 라우팅 정책과 동일).
        def setup(sim):
            sim._agent_status["b"] = {"state": "busy", "until_elapsed": 999}
        sim, _ = self._run(
            {"a": [{"content": "얼른 씻고 나와.", "target": ["b"], "move_to": "공용화장실"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"}, setup=setup,
        )
        self.assertEqual(self._heard(sim, "b"), ["얼른 씻고 나와."])

    def test_zone_crossing_move_is_not_delivered(self):
        # zone 경계를 넘으면 traveling — 아직 아무 방에도 없으므로 배달 안 됨.
        sim, emitted = self._run(
            {"a": [{"content": "다녀올게.", "target": ["b"], "move_to": "동네"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "동네"}, zone_travel=(10, 10),
        )
        # 이 wave 끝의 시간 점프가 이동 시간을 넘길 수 있어 "지금" 상태 대신
        # 이동 시작 이벤트로 traveling 진입을 확인한다.
        self.assertTrue(any(
            t == "agent_status_change" and d["agent"] == "a"
            and d["action"] == "enter" and d["state"] == "traveling"
            for t, d in emitted))
        self.assertEqual(self._heard(sim, "b"), [])
        self.assertEqual(self._deliveries(emitted), [])

    def test_not_moved_other_room_is_not_delivered(self):
        sim, emitted = self._run(
            {"a": [{"content": "짱구야!", "target": ["b"]}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"},
        )
        self.assertEqual(self._heard(sim, "b"), [])
        self.assertEqual(self._deliveries(emitted), [])
        self.assertNotIn(("a", "b"), {(e["source"], e["target"]) for e in sim.edges})

    def test_first_pass_recipient_gets_no_duplicate(self):
        # b는 출발지(거실)에서 이미 받았고, c는 도착지에서 새로 받는다.
        sim, emitted = self._run(
            {"a": [{"content": "둘 다 들어.", "target": ["b", "c"], "move_to": "공용화장실"}],
             "b": [{"content": "...", "target": "self"}],
             "c": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "거실", "c": "공용화장실"},
        )
        self.assertEqual(self._heard(sim, "b"), ["둘 다 들어."])
        self.assertEqual(self._heard(sim, "c"), ["둘 다 들어."])
        self.assertEqual([d["target"] for d in self._deliveries(emitted)], ["c"])
        self.assertEqual(
            sorted(e["target"] for e in sim.edges if e["source"] == "a"), ["b", "c"])

    def test_all_target_is_not_post_move_delivered(self):
        sim, emitted = self._run(
            {"a": [{"content": "다들 들어!", "target": "all", "move_to": "공용화장실"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"},
        )
        self.assertEqual(self._heard(sim, "b"), [])
        self.assertEqual(self._deliveries(emitted), [])

    def test_real_name_to_stranger_is_dropped_but_stranger_id_works(self):
        def make_strangers(sim):
            sim._agent_knowledge.setdefault("a", set()).discard("b")
            sim._agent_knowledge.setdefault("b", set()).discard("a")
            sim._stranger_map.setdefault("a", {})["stranger_1"] = "b"
            sim._stranger_rmap.setdefault("a", {})["b"] = "stranger_1"

        # 실명(key)으로 낯선 이를 부름 → 핸드셰이크 생략이므로 폐기.
        sim, emitted = self._run(
            {"a": [{"content": "저기요 b씨!", "target": ["b"], "move_to": "공용화장실"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"}, setup=make_strangers,
        )
        self.assertEqual(self._heard(sim, "b"), [])
        self.assertEqual(self._deliveries(emitted), [])

        # 같은 상황에서 stranger_N으로 부르면 전달되고 서로 알게 된다.
        sim, emitted = self._run(
            {"a": [{"content": "저기요!", "target": ["stranger_1"], "move_to": "공용화장실"}],
             "b": [{"content": "...", "target": "self"}]},
            {"a": "거실", "b": "공용화장실"}, setup=make_strangers,
        )
        self.assertEqual(self._heard(sim, "b"), ["저기요!"])
        self.assertIn("b", sim._agent_knowledge["a"])


class ZoneAwarenessTests(unittest.TestCase):
    """LocationNode.zone — 인지 범위(같은 zone)와 대화 범위(같은 노드)의 분리.

    핵심 불변식: zone은 "저기 누가 있다"는 인지 정보만 넓힌다. 같은 zone이어도
    노드가 다르면 _resolve_targets()는 여전히 타깃을 폐기해야 한다. 이게 깨지면
    zone이 사실상 방 벽을 없애버려 위치 시스템 자체가 무의미해진다.

    주의: 여기서의 zone은 위치 개념이며, agent_groups(캐릭터 관계 그룹)와는 별개다.
    """

    LOCATION_GRAPH = [
        {"name": "안방",   "connects_to": ["거실"],                 "zone": "우리집"},
        {"name": "거실",   "connects_to": ["안방", "부엌", "마당"], "zone": "우리집"},
        {"name": "부엌",   "connects_to": ["거실"],                 "zone": "우리집"},
        {"name": "마당",   "connects_to": ["거실"]},  # zone 미설정
        {"name": "교실",   "connects_to": ["운동장"],               "zone": "학교"},
        {"name": "운동장", "connects_to": ["교실"],                 "zone": "학교"},
        {"name": "현관밖", "connects_to": ["마당"], "zone": "우리집", "is_exterior": True},
    ]

    # a=안방, b=거실(같은 zone/다른 노드), c=교실(다른 zone), d=마당(zone 없음),
    # e=현관밖(zone은 우리집이지만 외부 공간), f=안방(a와 같은 노드)
    LOCATIONS = {"a": "안방", "b": "거실", "c": "교실", "d": "마당", "e": "현관밖", "f": "안방"}

    def _make_sim(self, tmp, script=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        groups = kw.pop("agent_groups", None)
        locations = dict(self.LOCATIONS)
        if groups is not None:
            rels, extra = _groups_to_relationships(groups, anchor_location="현관밖")
            kw.setdefault("agent_relationships", rels)
            locations.update(extra)
        agents = {
            key: Agent(key, f"너는 {key}다.", tmp, token_limit=4096)
            for key in locations
        }
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script or {}),
            agent_locations=locations,
            location_graph=self.LOCATION_GRAPH,
            **kw,
        )

    def _situation(self, sim, agent_key):
        known, strangers = sim._compute_wave_targets(agent_key)
        zone_awareness   = sim._compute_zone_awareness(agent_key)
        return sim._build_situation_context(agent_key, known, strangers, zone_awareness)

    def test_same_zone_other_room_is_perceived_but_not_addressable(self):
        # a(안방)는 같은 "우리집" zone의 거실에 있는 b를 인지해야 한다 — 그래야
        # move_to로 찾아갈 동기가 생긴다. 하지만 말을 걸 수는 없어야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp)
            text = self._situation(sim, "a")

            self.assertIn("[같은 구역(우리집)의 다른 곳]", text)
            self.assertIn("거실", text.split("[같은 구역(우리집)의 다른 곳]")[1])
            self.assertIn('(ID: "b")', text)

            # 인지는 되지만 대화 스코프는 여전히 같은 노드 기준.
            known, strangers = sim._compute_wave_targets("a")
            self.assertEqual(known, ["f"])          # 같은 안방의 f만 대화 가능
            self.assertEqual(strangers, [])
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])
            self.assertEqual(sim._resolve_targets(["all"], "a"), ["f"])

            # 같은 노드(f)는 [이 자리의 사람들]에만, zone 섹션엔 중복 노출 금지.
            zone_section = text.split("[같은 구역(우리집)의 다른 곳]")[1]
            self.assertNotIn('"f"', zone_section)

    def test_other_zone_and_zoneless_and_exterior_are_not_perceived(self):
        # c=학교 zone, d=zone 미설정, e=외부 공간(zone이 우리집이어도 격리).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp)
            zone_section = self._situation(sim, "a").split("[같은 구역(우리집)의 다른 곳]")[1]

            for key, loc in (("c", "교실"), ("d", "마당"), ("e", "현관밖")):
                self.assertNotIn(f'"{key}"', zone_section)
                self.assertNotIn(loc, zone_section)

            known_elsewhere, strangers_elsewhere = sim._compute_zone_awareness("a")
            self.assertEqual(known_elsewhere, [("b", "거실")])
            self.assertEqual(strangers_elsewhere, [])

            # zone 미설정 노드(마당)에 있는 d에겐 zone 섹션 자체가 없어야 한다.
            self.assertEqual(sim._compute_zone_awareness("d"), ([], []))
            self.assertNotIn("[같은 구역", self._situation(sim, "d"))
            # 외부 공간(e)은 기존대로 완전 격리.
            self.assertEqual(sim._compute_zone_awareness("e"), ([], []))
            self.assertNotIn("[같은 구역", self._situation(sim, "e"))

    def test_zone_stranger_gets_stable_id_and_stays_unaddressable(self):
        # 낯선 사람을 zone 너머로 인지할 때도 stranger_N 체계를 공유해야, 나중에
        # 실제로 만났을 때 ID가 흔들리지 않는다. 그 ID로 말을 걸 순 없어야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, agent_groups={"a": ["가족"], "f": ["가족"]})
            _, strangers_elsewhere = sim._compute_zone_awareness("a")
            self.assertEqual([(sid, key) for sid, key, _, _ in strangers_elsewhere],
                             [("stranger_1", "b")])

            self.assertEqual(sim._resolve_targets(["stranger_1"], "a"), [])

            # 같은 방으로 옮겨오면 같은 ID가 유지되고 그제서야 대화 가능.
            sim._agent_location["b"] = "안방"
            self.assertEqual(sim._compute_zone_awareness("a"), ([], []))
            _, strangers = sim._compute_wave_targets("a")
            self.assertEqual([(sid, key) for sid, key, _ in strangers], [("stranger_1", "b")])
            self.assertEqual(sim._resolve_targets(["stranger_1"], "a"), ["b"])

    def test_zone_section_appears_in_running_simulation_prompt(self):
        # _assemble_agent_prompt 경유 end-to-end: turn_situation에 zone 섹션이 실리고,
        # zone 인지 대상이 <TARGETS>(visible_agents)로는 새지 않아야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, script={
                k: [{"content": "...", "target": "self"}] for k in self.LOCATIONS
            })
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0)

            texts = [d["text"] for t, d in emitted
                     if t == "turn_situation" and d["agent"] == "a"]
            self.assertTrue(texts)
            self.assertIn("[같은 구역(우리집)의 다른 곳]", texts[0])

            ctx = sim._assemble_agent_prompt("a")
            self.assertNotIn("b", ctx["visible_agents"])


class SpatialPerceptionTests(unittest.TestCase):
    """perception_mode="spatial" — 엿듣기 · 원거리 전달 · 독백 행동 관찰.

    옵트인 설정이다. 기본값 `"targeted"`는 기존 라우팅(타깃에게만 전달) 100%
    그대로이고, `"spatial"`일 때만 아래 규칙이 **추가**된다(화자의 이동 전 위치 기준):

      | 같은 방 · 직접 타깃      | 대사+행동 (기존과 동일)              |
      | 같은 방 · 제3자(엿듣기)  | 대사+행동, `[화자→대상들]` 태그       |
      | 같은 방 · 독백           | 행동만, 씬 채널                       |
      | 같은 zone 다른 방 · 타깃 | **대사만**, `[화자, 멀리서]` (행동 X) |
      | 같은 zone 다른 방 · 제3자| 없음 (zone 인지만 유지)               |
      | 다른 zone / exterior     | 없음                                  |

    가장 중요한 불변식은 첫 줄이다 — 기본 모드에서 이 로직이 **하나도** 발동하지
    않아야 한다. 대화 라우팅은 엔진의 코어 메커니즘이라 회귀 시 모든 시나리오가
    조용히 망가진다.
    """

    LOCATION_GRAPH = [
        {"name": "안방",   "connects_to": ["거실"],                 "zone": "우리집"},
        {"name": "거실",   "connects_to": ["안방", "부엌", "마당"], "zone": "우리집"},
        {"name": "부엌",   "connects_to": ["거실"],                 "zone": "우리집"},
        {"name": "마당",   "connects_to": ["거실"]},  # zone 미설정 — 벽이 그대로다
        {"name": "교실",   "connects_to": [],                       "zone": "학교"},
        {"name": "현관밖", "connects_to": ["마당"], "zone": "우리집", "is_exterior": True},
    ]

    def _make_sim(self, tmp, locations, script=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        groups = kw.pop("agent_groups", None)
        locations = dict(locations)
        if groups is not None:
            rels, extra = _groups_to_relationships(groups, anchor_location="현관밖")
            kw.setdefault("agent_relationships", rels)
            locations.update(extra)
        agents = {
            key: Agent(key, f"너는 {key}다.", tmp, token_limit=4096)
            for key in locations
        }
        full_script = {k: [{"content": "...", "target": "self"}] for k in locations}
        full_script.update(script or {})
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(full_script),
            agent_locations=locations,
            location_graph=self.LOCATION_GRAPH,
            **kw,
        )
        sim._emit = lambda t, d: None
        return sim

    def _speak(self, sim, speaker="a"):
        """화자 한 명만 도는 wave. 다른 에이전트가 턴을 갖지 않으므로 stranger_N
        할당 순서가 결정적이다(관찰자별 태그 검증에 필요)."""
        sim.run(speaker, max_waves=1, step_delay=0.0, resume_wave={speaker: []})

    def _incoming(self, sim, agent_key):
        """_pending_wave에 쌓인 메시지를 실제 메모리 문자열로 포매팅.

        step.py `_inject_incoming`을 그대로 태워 최종 표시 형태까지 확인한다 —
        원거리 포맷이 step.py 변경 없이 성립한다는 게 설계의 핵심이라 여기서
        직접 검증한다.
        """
        msgs = sim._pending_wave.get(agent_key, [])
        return [m["content"] for m in sim._inject_incoming(sim.agents[agent_key], msgs)]

    # ── 회귀: 기본 모드(targeted) ────────────────────────────────────────────

    def test_targeted_mode_is_default_and_has_no_leakage(self):
        # 같은 방의 제3자(c)도, 같은 zone 다른 방(d)도 아무것도 받지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "안방", "d": "거실"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
            )
            self.assertEqual(sim._perception_mode, "targeted")
            self.assertEqual(sim._resolve_targets(["d"], "a"), [])  # 다른 방 — 전달 불가

            self._speak(sim)
            self.assertEqual(sim._pending_wave["b"], [{
                "speaker": "a", "content": "밥 먹어.", "action_note": "상을 차린다",
            }])
            self.assertIsNone(sim._pending_wave.get("c"))
            self.assertIsNone(sim._pending_wave.get("d"))

    def test_targeted_mode_monologue_action_is_not_broadcast(self):
        # 독백 행동 브로드캐스트도 기본 모드에서는 발동하지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방"},
                {"a": [{"content": "배고프네.", "target": "self", "action_note": "밥을 먹는다"}]},
            )
            self._speak(sim)
            # 아무도 받지 못해 next_wave가 비고 → 침묵 재투입(빈 리스트)만 남는다.
            self.assertEqual(sim._pending_wave.get("b", []), [])

    # ── 같은 방: 엿듣기 ──────────────────────────────────────────────────────

    def test_same_room_bystander_overhears_with_target_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "안방"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
                perception_mode="spatial",
            )
            self._speak(sim)
            # 직접 타깃(b)은 기존과 글자 단위로 동일해야 한다.
            self.assertEqual(sim._pending_wave["b"], [{
                "speaker": "a", "content": "밥 먹어.", "action_note": "상을 차린다",
            }])
            # 제3자(c)는 누구에게 한 말인지 태그가 붙은 채로 대사+행동을 받는다.
            self.assertEqual(self._incoming(sim, "c"), ["[a→b] 밥 먹어.\n(상을 차린다)"])

    def test_eavesdrop_labels_are_per_observer_and_ignore_acquaintance(self):
        # a는 b(아는 사이)에게만 말을 건다. 같은 방의 c(아는 사이)·d(모르는 사이)는
        # 둘 다 엿듣는다 — 엿듣기는 물리적 사실이라 인지 관계와 무관하다. 대신
        # 라벨은 관찰자 시점: a도 d도 서로 모르므로 d의 엿듣기 태그는 전부 stranger_N.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "안방", "d": "안방"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
                perception_mode="spatial",
                agent_groups={"a": ["가족"], "b": ["가족"], "c": ["가족"], "d": ["이웃"]},
            )
            # "all"은 이제 인지 관계로 거르지 않는다 — 같은 방 전원이 후보다.
            self.assertEqual(sorted(sim._resolve_targets(["all"], "a")), ["b", "c", "d"])

            self._speak(sim)
            self.assertEqual(self._incoming(sim, "c"), ["[a→b] 밥 먹어.\n(상을 차린다)"])
            self.assertEqual(
                self._incoming(sim, "d"),
                ['[낯선 이(ID: "stranger_1")→낯선 이(ID: "stranger_2")] 밥 먹어.\n(상을 차린다)'],
            )

    def test_absent_named_target_is_still_overheard(self):
        # 부른 상대(b)가 이미 자리에 없어 resolved가 비어도, 원본 targets가 self가
        # 아니었으므로 "소리 내어 말한 것"이다 → 같은 방의 c는 듣는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "마당", "c": "안방"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
                perception_mode="spatial",
            )
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])  # 마당은 zone 밖
            self._speak(sim)
            self.assertIsNone(sim._pending_wave.get("b"))
            self.assertEqual(self._incoming(sim, "c"), ["[a→b] 밥 먹어.\n(상을 차린다)"])

    # ── 1-wave 대화 유예: 방금 자리를 뜬 상대에게 마지막 한마디 ────────────────

    def test_question_then_departure_still_gets_an_answer_via_grace(self):
        # 사용자가 지적한 시나리오 — a가 안방에서 b에게 질문. b는 (질문을 못 본 채
        # 병렬로) 같은 wave에 거실로 이동. 다음 wave엔 둘이 갈라졌지만 **직전 wave엔
        # 같은 방**이었으므로 한 라운드가 더 오간다(빨리 와 / 응 먹었어). 그 다음
        # wave부터는 유예가 닫혀 어느 쪽 대사도 닿지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "안방"},
                {"a": [{"content": "밥 먹었어?", "target": ["b"]},
                       {"content": "빨리 와.",  "target": ["b"]},
                       {"content": "야!",       "target": ["b"]}],
                 "b": [{"content": "화장실 좀.", "target": "self", "move_to": "거실"},
                       {"content": "응 먹었어.", "target": ["a"]},
                       {"content": "잠깐만.",   "target": ["a"]}]},
                perception_mode="spatial",
            )
            sim.run("a", max_waves=3, step_delay=0.0, resume_wave={"a": [], "b": []})
            edges = [(e["source"], e["target"], e["content"]) for e in sim.edges]
            self.assertIn(("a", "b", "밥 먹었어?"), edges)   # 질문 전달
            self.assertIn(("b", "a", "응 먹었어."), edges)   # 답 — 1-wave 유예
            self.assertIn(("a", "b", "빨리 와."), edges)     # 마지막 부름 — 유예
            self.assertNotIn(("a", "b", "야!"), edges)       # 유예 닫힘 → 드롭
            self.assertNotIn(("b", "a", "잠깐만."), edges)   # 유예 닫힘 → 드롭

    def test_direct_target_who_just_left_gets_one_more_line_then_thread_closes(self):
        # 지금은 다른 방이라 유예가 없으면 드롭. 직전 wave 시작 시점에 같은 방이었으면
        # 딱 한 번 더 배달되고(질문의 답·작별), 그 다음 wave엔 유예가 닫힌다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "거실"}, perception_mode="spatial",
            )
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])   # 유예 기준 없음

            sim._prev_wave_start_location = {"a": "안방", "b": "안방"}  # 방금 갈라섬
            self.assertEqual(sim._resolve_targets(["b"], "a"), ["b"])

            sim._prev_wave_start_location = {"a": "안방", "b": "거실"}  # 이미 다른 방
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])

    def test_all_gets_no_grace_only_direct_targets_do(self):
        # "모두"는 같은 방 한정 — 방금 나간 사람에게까지 방송을 밀지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "거실", "c": "안방"}, perception_mode="spatial",
            )
            sim._prev_wave_start_location = {"a": "안방", "b": "안방", "c": "안방"}
            self.assertEqual(sim._resolve_targets(["all"], "a"), ["c"])   # b 제외
            self.assertEqual(sim._resolve_targets(["b"], "a"), ["b"])     # 직접 타깃은 유예

    def test_grace_message_is_a_plain_line_speech_and_action(self):
        # 유예 배달엔 특별 포맷이 없다 (옛 "멀리서"는 제거됨). 대사+행동 그대로.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "거실", "c": "거실"},
                {"a": [{"content": "빨리 와.", "target": ["b"], "action_note": "문을 연다"}]},
                perception_mode="spatial",
            )
            sim._prev_wave_start_location = {"a": "안방", "b": "안방", "c": "안방"}
            self._speak(sim)
            self.assertEqual(sim._pending_wave["b"], [{
                "speaker": "a", "content": "빨리 와.", "action_note": "문을 연다",
            }])
            self.assertIsNone(sim._pending_wave.get("c"))  # 유예는 직접 타깃만

    def test_grace_never_crosses_exterior_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "현관밖"}, perception_mode="spatial",
            )
            # 직전에 같이 있었어도 지금 b가 외부 공간이면 유예 없음.
            sim._prev_wave_start_location = {"a": "안방", "b": "안방"}
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])

    def test_all_targets_stay_room_local_in_spatial_mode(self):
        # "모두"는 같은 방 한정. 다른 방 사람은 직접 지목해도(유예 없으면) 닿지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "거실"},
                perception_mode="spatial",
                agent_groups={"a": ["가족"], "b": ["가족"], "c": ["가족"]},
            )
            self.assertEqual(sim._resolve_targets(["all"], "a"), ["b"])
            self.assertEqual(sim._resolve_targets(["c"], "a"), [])

    # ── 격리: 다른 zone / exterior ───────────────────────────────────────────

    def test_other_zone_and_exterior_receive_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "교실", "c": "현관밖", "d": "마당"},
                {"a": [{"content": "밥 먹어.", "target": ["b", "c", "d"],
                        "action_note": "상을 차린다"}]},
                perception_mode="spatial",
            )
            self.assertEqual(sim._resolve_targets(["b", "c", "d"], "a"), [])
            self._speak(sim)
            # 아무에게도 안 갔으므로 침묵 재투입(전원 빈 리스트)만 남는다.
            self.assertTrue(all(not msgs for msgs in sim._pending_wave.values()))

    def test_exterior_speaker_delivers_nothing_even_to_same_place(self):
        # 외부 공간은 완전 격리 — 엿듣기·독백 관찰도 예외가 아니다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "현관밖", "b": "현관밖", "c": "현관밖"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
                perception_mode="spatial",
            )
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])
            self._speak(sim)
            self.assertTrue(all(not msgs for msgs in sim._pending_wave.values()))

    # ── 독백: 행동만 씬으로 ──────────────────────────────────────────────────

    def test_monologue_broadcasts_action_only_as_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "안방", "d": "거실"},
                {"a": [{"content": "배고프네.", "target": "self", "action_note": "밥을 먹는다"}]},
                perception_mode="spatial",
            )
            self._speak(sim)
            for observer in ("b", "c"):
                self.assertEqual(sim._pending_wave[observer], [{
                    "speaker": "씬", "content": "[씬] a: 밥을 먹는다", "action_note": "",
                }])
            # 혼잣말의 **대사**는 아무에게도 가지 않는다.
            self.assertNotIn("배고프네.", str(sim._pending_wave))
            # 같은 zone 다른 방에는 행동조차 보이지 않는다.
            self.assertEqual(sim._pending_wave.get("d", []), [])

    def test_scene_channel_prefix_is_not_doubled_on_injection(self):
        # 씬 메시지의 content는 이미 "[씬] "으로 시작한다(location.py 등). step.py의
        # `_inject_incoming`이 speaker="씬"을 다시 `[씬] `로 감싸면 "[씬] [씬] ..."로
        # 겹친다 — 실제 시나리오 로그에서 확인된 버그(이동/외모변경/이번 독백 관찰
        # 전부 해당). 최종 주입 문자열은 접두사가 한 번만 있어야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방"},
                {"a": [{"content": "배고프네.", "target": "self", "action_note": "밥을 먹는다"}]},
                perception_mode="spatial",
            )
            self._speak(sim)
            incoming = self._incoming(sim, "b")
            self.assertEqual(incoming, ["[씬] a: 밥을 먹는다"])
            self.assertNotIn("[씬] [씬]", incoming[0])

    def test_monologue_action_is_anonymized_for_strangers(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방"},
                {"a": [{"content": "배고프네.", "target": "self", "action_note": "밥을 먹는다"}]},
                perception_mode="spatial",
                agent_groups={"a": ["가족"], "b": ["이웃"]},
            )
            self._speak(sim)
            self.assertEqual(
                [m["content"] for m in sim._pending_wave["b"]],
                ['[씬] 낯선 이(ID: "stranger_1"): 밥을 먹는다'],
            )

    def test_monologue_without_action_broadcasts_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방"},
                {"a": [{"content": "배고프네.", "target": "self"}]},
                perception_mode="spatial",
            )
            self._speak(sim)
            self.assertEqual(sim._pending_wave.get("b", []), [])

    # ── 계약: 반환 타입 / 폴백 ────────────────────────────────────────────────

    def test_resolve_targets_return_type_is_unchanged_flat_list(self):
        # turn.py의 관계 그래프 edge 생성이 이 형태에 의존한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp,
                {"a": "안방", "b": "안방", "c": "거실"},
                {"a": [{"content": "밥 먹어.", "target": ["b"], "action_note": "상을 차린다"}]},
                perception_mode="spatial",
            )
            resolved = sim._resolve_targets(["b"], "a")
            self.assertIsInstance(resolved, list)
            self.assertTrue(all(isinstance(k, str) for k in resolved))

            self._speak(sim)
            # 직접 타깃엔 edge가 생성된다(엿듣기는 edge를 만들지 않는다).
            self.assertEqual(
                [(e["source"], e["target"]) for e in sim.edges], [("a", "b")]
            )

    def test_invalid_perception_mode_falls_back_to_targeted(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(
                tmp, {"a": "안방", "b": "거실"}, perception_mode="nonsense",
            )
            self.assertEqual(sim._perception_mode, "targeted")
            self.assertEqual(sim._resolve_targets(["b"], "a"), [])


class ZoneExitTests(unittest.TestCase):
    """Zone 입구 노드 + 구역 밖으로 1홉 탈출 (SPEC PART 1).

    핵심 불변식: 그래프 파싱 직후 컴파일 단계에서 zone 엣지를 노드 엣지로 전개한다.
    전개 후 _location_graph 는 여전히 순수 노드 인접 리스트라 _find_path/_get_adjacent/
    인지 로직 전부 무변경. zone 참조가 없으면 전개는 no-op(하위 호환 100%).
    """

    # 집 = {현관(입구), 거실, 침실} 선형. 길거리는 집 밖, connects_to 에 zone명 "집".
    GRAPH = [
        {"name": "침실", "connects_to": ["거실"],        "zone": "집"},
        {"name": "거실", "connects_to": ["침실", "현관"], "zone": "집"},
        {"name": "현관", "connects_to": ["거실"], "zone": "집", "is_zone_entry": True},
        {"name": "길거리", "connects_to": ["집", "회사"]},
        {"name": "회사", "connects_to": ["길거리"]},
    ]

    def _make_sim(self, tmp, graph=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({}),
            location_graph=self.GRAPH if graph is None else graph,
        )

    def test_zone_edges_expand_to_node_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp)
            g = sim._location_graph

            self.assertEqual(sim._zone_entry, {"집": "현관"})
            # 진입: 길거리 -> 현관 (입구). zone명 "집"은 사라진다.
            self.assertIn("현관", g["길거리"])
            self.assertNotIn("집", g["길거리"])
            # 탈출: 내부 모든 노드 -> 길거리
            self.assertIn("길거리", g["현관"])
            self.assertIn("길거리", g["거실"])
            self.assertIn("길거리", g["침실"])
            # X -> 비입구 내부 노드는 만들지 않는다
            self.assertNotIn("거실", g["길거리"])
            self.assertNotIn("침실", g["길거리"])

    def test_exit_is_one_hop_entry_is_multi_hop(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp)
            # 탈출: 침실에서 길거리로 1홉
            self.assertEqual(sim._find_path("침실", "길거리"), ["길거리"])
            # 진입: 길거리 -> 침실 은 현관 경유 다홉
            path = sim._find_path("길거리", "침실")
            self.assertEqual(path[0], "현관")
            self.assertIn("침실", path)
            self.assertGreater(len(path), 1)

    def test_cross_zone_commute_keeps_travel_time(self):
        # 길거리가 집·회사 두 zone 입구를 모두 참조 → 침실에서 회의실까지 순간이동이
        # 아니라 길거리를 거치는 다홉이어야 한다(통근 시간 유지).
        graph = [
            {"name": "침실", "connects_to": ["현관"], "zone": "집"},
            {"name": "현관", "connects_to": ["침실"], "zone": "집", "is_zone_entry": True},
            {"name": "길거리", "connects_to": ["집", "회사"]},
            {"name": "로비", "connects_to": ["회의실"], "zone": "회사", "is_zone_entry": True},
            {"name": "회의실", "connects_to": ["로비"], "zone": "회사"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, graph=graph)
            self.assertEqual(sim._zone_entry, {"집": "현관", "회사": "로비"})
            # 탈출 1홉: 침실 -> 길거리
            self.assertEqual(sim._find_path("침실", "길거리"), ["길거리"])
            # 진입: 길거리 -> 로비 -> 회의실
            self.assertEqual(sim._find_path("길거리", "회의실"), ["로비", "회의실"])
            # 통근 전체는 3홉(침실->길거리->로비->회의실), 순간이동 아님
            self.assertEqual(sim._find_path("침실", "회의실"),
                             ["길거리", "로비", "회의실"])

    def test_zone_without_entry_reference_is_ignored(self):
        # zone "집"에 is_zone_entry 노드가 없다 → 길거리 -> 집 참조 무시, 크래시 없음.
        graph = [
            {"name": "침실", "connects_to": ["거실"], "zone": "집"},
            {"name": "거실", "connects_to": ["침실"], "zone": "집"},
            {"name": "길거리", "connects_to": ["집"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, graph=graph)
            self.assertEqual(sim._zone_entry, {})
            self.assertNotIn("집", sim._location_graph["길거리"])
            # 탈출 엣지도 없어야 한다
            self.assertNotIn("길거리", sim._location_graph["침실"])

    def test_self_zone_reference_is_ignored(self):
        # 거실(zone=집)이 connects_to 에 "집"을 넣으면 자기 구역 참조 → 무시.
        graph = [
            {"name": "현관", "connects_to": ["거실"], "zone": "집", "is_zone_entry": True},
            {"name": "거실", "connects_to": ["현관", "집"], "zone": "집"},
            {"name": "길거리", "connects_to": ["집"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, graph=graph)
            # "집"은 거실의 인접 목록에서 사라져야 하고, self-edge(거실->거실)도 없다
            self.assertNotIn("집", sim._location_graph["거실"])
            self.assertNotIn("거실", sim._location_graph["거실"])

    def test_backward_compat_no_zone_reference_is_noop(self):
        # zone 참조가 없는 기존 그래프는 전개 전후 _location_graph 가 동일해야 한다.
        graph = [
            {"name": "입구", "connects_to": ["매장"]},
            {"name": "매장", "connects_to": ["입구", "창고"], "zone": "가게"},
            {"name": "창고", "connects_to": ["매장"], "zone": "가게"},
        ]
        expected = {"입구": ["매장"], "매장": ["입구", "창고"], "창고": ["매장"]}
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, graph=graph)
            self.assertEqual(sim._zone_entry, {})
            self.assertEqual(sim._location_graph, expected)
            # 재실행해도 변화 없음
            sim._expand_zone_edges(graph)
            self.assertEqual(sim._location_graph, expected)

    def test_duplicate_zone_entry_keeps_first(self):
        graph = [
            {"name": "현관", "connects_to": ["거실"], "zone": "집", "is_zone_entry": True},
            {"name": "뒷문", "connects_to": ["거실"], "zone": "집", "is_zone_entry": True},
            {"name": "거실", "connects_to": ["현관", "뒷문"], "zone": "집"},
            {"name": "길거리", "connects_to": ["집"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._make_sim(tmp, graph=graph)
            self.assertEqual(sim._zone_entry, {"집": "현관"})
            self.assertIn("현관", sim._location_graph["길거리"])
            self.assertNotIn("뒷문", sim._location_graph["길거리"])

    def test_map_contract_marks_entry_and_adds_exit_rule(self):
        from ABM.prompt_contract import build_map_contract

        graph = {"침실": ["거실", "길거리"], "거실": ["침실", "현관", "길거리"],
                 "현관": ["거실", "길거리"], "길거리": ["현관"]}
        zones = {"침실": "집", "거실": "집", "현관": "집"}

        without = build_map_contract(location_graph=graph, location_zone=zones)
        self.assertNotIn("바깥으로 바로 나갈 수 있습니다", without)
        self.assertIn("현관 [구역: 집]", without)

        withe = build_map_contract(
            location_graph=graph, location_zone=zones, zone_entry={"집": "현관"},
        )
        self.assertIn("현관 [구역: 집, 입구]", withe)
        self.assertIn("거실 [구역: 집]", withe)  # 비입구는 그대로
        self.assertIn("바깥으로 바로 나갈 수 있습니다", withe)

    def test_world_contract_threads_zone_entry(self):
        from ABM.prompt_contract import build_world_contract

        graph = {"현관": ["거실", "길거리"], "거실": ["현관"], "길거리": ["현관"]}
        text = build_world_contract(
            location_graph=graph, location_zone={"현관": "집", "거실": "집"},
            zone_entry={"집": "현관"},
        )
        self.assertIn("현관 [구역: 집, 입구]", text)
        self.assertIn("바깥으로 바로 나갈 수 있습니다", text)


class AppearanceUpdateTests(unittest.TestCase):
    """update_appearance(외모 변경) 처리의 순서·익명화·격리 회귀.

    핵심 불변식 3가지:
      1. 순서 — 외모 변경은 이동 **적용 전** 위치 스냅샷으로 판정된다. MoveRoutingTests가
         발화 라우팅에 대해 지키는 것과 같은 불변식이다. 깨지면 실제 목격자(출발지
         동석자)가 알림을 놓치고, 도착 알림이 갱신 전 옛 외모를 실어 뒤따르는 외모
         알림과 모순되는 두 줄이 도착지에 꽂힌다.
      2. 익명화 — 모르는 사이에게는 실명 대신 stranger_N ID로 나간다. 도착/이탈 씬
         메시지와 같은 knowledge 분기를 타야 한다. 새어나간 실명은 단순 노출로 끝나지
         않고 stranger_N 핸드셰이크를 우회하는 유효 타깃이 된다.
      3. 격리 — 외부 공간(is_exterior)에는 씬 메시지가 오가지 않는다.
    """

    LOCATION_GRAPH = [
        {"name": "입구", "connects_to": ["매장"]},
        {"name": "매장", "connects_to": ["입구", "창고"]},
        {"name": "창고", "connects_to": ["매장", "옥상"]},
        {"name": "옥상", "connects_to": ["창고"], "is_exterior": True},
    ]

    def _build(self, tmp, keys, script, locations, visuals, groups, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        rels, extra = _groups_to_relationships(groups, anchor_location="옥상")
        locations = {**locations, **extra}
        visuals = {**visuals, **{k: "" for k in extra}}
        keys = list(keys) + list(extra)
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations,
            agent_visuals=visuals,
            agent_relationships=rels,
            location_graph=self.LOCATION_GRAPH,
            **kw,
        )
        sim._emit = lambda t, d: None
        return sim

    @staticmethod
    def _scenes(msgs):
        return [m["content"] for m in msgs if m["speaker"] == "씬"]

    # ── A-1 / A-2: 이동 순서 ─────────────────────────────────────────────────

    def test_appearance_change_reaches_origin_room_when_speaker_also_moves(self):
        # a가 같은 턴에 옷을 갈아입고 매장 → 창고로 떠난다. 눈앞에서 그걸 본 건
        # 출발지(매장)의 b다. 외모 처리가 이동 뒤에 있으면 my_loc이 창고가 되어
        # b는 알림을 못 받고, 그 자리에 없던 c가 대신 받는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b", "c"),
                script={
                    "a": [{"content": "간다.", "target": "self", "move_to": "창고",
                           "update_appearance": "빨간 코트를 걸친 사람"}],
                    "b": [{"content": "음.", "target": "self"}],
                    "c": [{"content": "흠.", "target": "self"}],
                },
                locations={"a": "매장", "b": "매장", "c": "창고"},
                visuals={"a": "검은 코트를 걸친 사람", "b": "", "c": ""},
                groups={"a": ["g1"], "b": ["g2"], "c": ["g3"]},
            )
            sim.run("a", max_waves=1, step_delay=0.0,
                    resume_wave={"a": [], "b": [], "c": []})

            self.assertEqual(sim._agent_location["a"], "창고")
            self.assertEqual(sim._agent_visual["a"], "빨간 코트를 걸친 사람")

            b_scenes = self._scenes(sim._pending_wave.get("b", []))
            # 목격자 b는 외모 변화 + 이탈을 둘 다, 그 순서대로 받는다.
            self.assertEqual(len(b_scenes), 2)
            self.assertIn("외모가 변했다", b_scenes[0])
            self.assertIn("빨간 코트를 걸친 사람", b_scenes[0])
            self.assertIn("자리를 떠났다", b_scenes[1])

    def test_arrival_notice_carries_new_appearance_without_duplicate(self):
        # 도착지 c는 갱신된 새 외모가 실린 도착 알림 **한 줄만** 받아야 한다.
        # 예전엔 옛 외모("검은 코트")로 도착 알림이 나간 뒤 새 외모 알림이 또 와서,
        # c에게는 두 사람이 들어온 것처럼 읽히는 모순된 두 줄이 됐다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b", "c"),
                script={
                    "a": [{"content": "간다.", "target": "self", "move_to": "창고",
                           "update_appearance": "빨간 코트를 걸친 사람"}],
                    "b": [{"content": "음.", "target": "self"}],
                    "c": [{"content": "흠.", "target": "self"}],
                },
                locations={"a": "매장", "b": "매장", "c": "창고"},
                visuals={"a": "검은 코트를 걸친 사람", "b": "", "c": ""},
                groups={"a": ["g1"], "b": ["g2"], "c": ["g3"]},
            )
            sim.run("a", max_waves=1, step_delay=0.0,
                    resume_wave={"a": [], "b": [], "c": []})

            c_scenes = self._scenes(sim._pending_wave.get("c", []))
            self.assertEqual(c_scenes, ["[씬] 낯선 이가 나타났다: 빨간 코트를 걸친 사람"])
            # 무효한 옛 외모가 남아있으면 안 된다.
            self.assertNotIn("검은 코트", " ".join(c_scenes))

    # ── B-1 / B-2: 실명 노출 ─────────────────────────────────────────────────

    def test_runtime_appearance_change_is_anonymized_for_strangers(self):
        # b에게 a는 확실히 '낯선 이'다(그룹 분리). 실명 'a'가 새면 안 되고,
        # [현재 상황] 블록과 같은 stranger_N ID로 특정 가능해야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={
                    "a": [{"content": "옷을 갈아입는다.", "target": "self",
                           "update_appearance": "빨간 코트를 걸친 사람"}],
                    "b": [{"content": "음.", "target": "self"}],
                },
                locations={"a": "매장", "b": "매장"},
                visuals={"a": "검은 코트를 걸친 사람", "b": ""},
                groups={"a": ["g1"], "b": ["g2"]},
                name_aliases={"민준": "a", "서연": "b"},
            )
            known, strangers = sim._compute_wave_targets("b")
            self.assertEqual(known, [])
            self.assertEqual([(s[0], s[1]) for s in strangers], [("stranger_1", "a")])

            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            b_scenes = self._scenes(sim._pending_wave.get("b", []))
            self.assertEqual(
                b_scenes,
                ['[씬] 낯선 이(ID: "stranger_1")의 외모가 변했다: 빨간 코트를 걸친 사람'],
            )
            self.assertNotIn("민준", " ".join(b_scenes))  # 별칭도 새면 안 됨

    def test_known_agents_still_see_real_name(self):
        # 익명화가 과하게 걸려 아는 사이끼리도 실명을 잃으면 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={
                    "a": [{"content": "옷을 갈아입는다.", "target": "self",
                           "update_appearance": "빨간 코트"}],
                    "b": [{"content": "음.", "target": "self"}],
                },
                locations={"a": "매장", "b": "매장"},
                visuals={"a": "검은 코트", "b": ""},
                groups={"a": ["가족"], "b": ["가족"]},   # 서로 아는 사이
                name_aliases={"민준": "a"},
            )
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            self.assertEqual(
                self._scenes(sim._pending_wave.get("b", [])),
                ["[씬] 민준의 외모가 변했다: 빨간 코트"],
            )

    def test_scripted_event_appearance_change_is_anonymized(self):
        # events.py 경로(시나리오 스크립트 이벤트)도 런타임과 같은 규칙을 써야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"), script={},
                locations={"a": "매장", "b": "매장"},
                visuals={"a": "검은 코트를 걸친 사람", "b": ""},
                groups={"a": ["g1"], "b": ["g2"]},
            )
            sim._execute_event({
                "type": "update_appearance", "agent": "a",
                "message": "빨간 코트를 걸친 사람", "targets": ["all"], "wave": 0,
            })

            injected = [m["content"] for m in sim.agents["b"].memory
                        if "[씬]" in str(m.get("content", ""))]
            self.assertEqual(
                injected,
                ['[씬] 낯선 이(ID: "stranger_1")의 외모가 변했다: 빨간 코트를 걸친 사람'],
            )
            self.assertEqual(sim._agent_visual["a"], "빨간 코트를 걸친 사람")

    def test_leaked_name_cannot_bypass_stranger_handshake(self):
        # C-2: 어떤 경로로든 이름을 알게 돼도, 낯선 이 상태에서는 실명/key로 말을
        # 걸 수 없어야 한다. 정상 경로(stranger_N)는 그대로 동작해야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={
                    "a": [{"content": "옷 갈아입음", "target": "self",
                           "update_appearance": "빨간 코트"}],
                    "b": [{"content": "...", "target": "self"}],
                },
                locations={"a": "매장", "b": "매장"},
                visuals={"a": "검은 코트", "b": ""},
                groups={"a": ["g1"], "b": ["g2"]},
                name_aliases={"민준": "a", "서연": "b"},
            )
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            self.assertEqual(sim._resolve_targets(["민준"], "b"), [])  # 별칭
            self.assertEqual(sim._resolve_targets(["a"], "b"), [])     # 원본 key
            # 정상 핸드셰이크는 통하고, 그 후에는 실명 타깃도 열린다.
            self.assertEqual(sim._resolve_targets(["stranger_1"], "b"), ["a"])
            self.assertEqual(sim._resolve_targets(["민준"], "b"), ["a"])

    def test_legacy_scenario_without_groups_or_locations_still_routes(self):
        # C-2 회귀 방지(가장 중요) — 위치·그룹을 아예 쓰지 않는 레거시 시나리오는
        # knowledge 검사 때문에 대화가 막히면 안 된다. core.py가 그룹 미설정
        # 에이전트의 knowledge에 전원을 넣으므로 낯선 이 자체가 존재하지 않는다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                      for k in ("a", "b")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM({
                    "a": [{"content": "안녕.", "target": ["b"]}],
                    "b": [{"content": "응.",   "target": ["a"]}],
                }),
                name_aliases={"민준": "a", "서연": "b"},
            )   # agent_locations / agent_groups / location_graph 전부 미설정
            sim._emit = lambda t, d: None

            self.assertEqual(sim._resolve_targets(["b"], "a"), ["b"])
            self.assertEqual(sim._resolve_targets(["서연"], "a"), ["b"])
            self.assertEqual(sim._resolve_targets(["all"], "a"), ["b"])

            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})
            self.assertEqual(
                [m["content"] for m in sim._pending_wave.get("b", [])], ["안녕."]
            )

    def test_location_only_scenario_without_groups_still_routes(self):
        # 같은 회귀 방지 — 위치는 쓰되 그룹은 안 쓰는 시나리오(전원 아는 사이).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={"a": [{"content": "안녕.", "target": ["b"]}],
                        "b": [{"content": "응.",   "target": ["a"]}]},
                locations={"a": "매장", "b": "매장"},
                visuals={"a": "", "b": ""},
                groups=None,
            )
            self.assertEqual(sim._resolve_targets(["b"], "a"), ["b"])
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})
            self.assertEqual(
                [m["content"] for m in sim._pending_wave.get("b", [])], ["안녕."]
            )

    # ── C-1: 외부 공간 격리 ──────────────────────────────────────────────────

    def test_exterior_space_isolation_is_preserved(self):
        # 같은 옥상(is_exterior)에 있어도 서로 볼 수 없다 — _compute_wave_targets가
        # 빈 스코프를 주는 것과 대칭으로, 외모 알림도 오가면 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={
                    "a": [{"content": "...", "target": "self",
                           "update_appearance": "빨간 코트"}],
                    "b": [{"content": "...", "target": "self"}],
                },
                locations={"a": "옥상", "b": "옥상"},
                visuals={"a": "검은 코트", "b": ""},
                groups={"a": ["g1"], "b": ["g2"]},
            )
            self.assertEqual(sim._compute_wave_targets("b"), ([], []))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            self.assertEqual(self._scenes(sim._pending_wave.get("b", [])), [])
            # 격리돼도 외모 자체는 갱신된다 — 내부로 돌아오면 새 외모가 보여야 한다.
            self.assertEqual(sim._agent_visual["a"], "빨간 코트")

    def test_agent_in_exterior_does_not_receive_appearance_notice(self):
        # 내부에 있는 a의 외모 변화가 외부 공간(옥상)의 b에게 새면 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b"),
                script={
                    "a": [{"content": "...", "target": "self",
                           "update_appearance": "빨간 코트"}],
                    "b": [{"content": "...", "target": "self"}],
                },
                locations={"a": "창고", "b": "옥상"},
                visuals={"a": "검은 코트", "b": ""},
                groups={"a": ["가족"], "b": ["가족"]},   # 아는 사이여도 격리 우선
            )
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})
            self.assertEqual(self._scenes(sim._pending_wave.get("b", [])), [])

    def test_scripted_event_respects_exterior_isolation(self):
        # events.py 경로도 같은 격리 가드를 가져야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, ("a", "b", "c"), script={},
                locations={"a": "옥상", "b": "옥상", "c": "창고"},
                visuals={"a": "검은 코트", "b": "", "c": ""},
                groups={"a": ["가족"], "b": ["가족"], "c": ["가족"]},
            )
            sim._execute_event({
                "type": "update_appearance", "agent": "a",
                "message": "빨간 코트", "targets": ["all"], "wave": 0,
            })
            for key in ("b", "c"):
                injected = [m["content"] for m in sim.agents[key].memory
                            if "[씬]" in str(m.get("content", ""))]
                self.assertEqual(injected, [], f"{key}에게 누출됨")
            self.assertEqual(sim._agent_visual["a"], "빨간 코트")


class InfectionTimeModelTests(unittest.TestCase):
    """감염 모델의 시간 축 (ABM/simulation/infection.py + core.py).

    핵심 불변식: **전염만 wave/접촉 기준**이고, 증상 단계 progression과 회복은
    시뮬레이션 내 경과 분(`_current_elapsed_minutes`) 기준이다. 이게 깨지면
    variable 모드에서 5분짜리 식사 wave와 7시간짜리 취침 wave가 병의 진행에
    똑같이 기여해 "밤새 앓았는데 증상은 그대로"류의 모순이 생긴다.

    LLM 계약도 함께 지킨다: 프롬프트에는 status·확률·경과분 같은 raw 값이 아니라
    시나리오가 쓴 symptom_text만 들어간다.
    """

    # 상태 기반 증상 문구(시간창 없음). I에 두 개 → I 진행률 앞 절반/뒤 절반.
    STAGES = [
        {"status": "E", "symptom_text": "아직 아무렇지도 않다."},
        {"status": "I", "symptom_text": "목이 칼칼하다."},
        {"status": "I", "symptom_text": "온몸이 불덩이다."},
    ]

    def _model(self, **over) -> dict:
        model = {
            "enabled":                  True,
            "disease_name":             "테스트열",
            "beta":                     0.0,   # 기본은 전염 없음 — 단계/진행 테스트를 방해하지 않게
            "symptom_stages":           [dict(s) for s in self.STAGES],
            "immune_after_recovery":    True,
        }
        model.update(over)
        return model

    def _sim(self, tmp, *, infection, time_mode="fixed", time_per_wave=60,
             elapsed_init=0, keys=("a", "b"), locations=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}] for k in keys}),
            time_per_wave=time_per_wave, time_mode=time_mode,
            elapsed_minutes_init=elapsed_init,
            agent_locations=locations,
            infection_model=infection,
        )
        sim._emitted = []
        sim._emit = lambda t, d: sim._emitted.append((t, d))
        return sim

    @staticmethod
    def _symptom(sim, key, wave=None):
        """증상 컨텍스트에서 '[몸 상태]' 머리말을 뗀 본문. 없으면 None."""
        text = sim._build_symptom_context(key, wave)
        return None if text is None else text.split("\n", 1)[1]

    @staticmethod
    def _pin(sim, key, e=120, p=0, i=480):
        """E/P/I 길이(분)를 결정론적으로 고정 — 노출 기준 누적 델타로 저장된다.
        기본값이면 I 구간은 노출 후 120~600분, I 진행률 50% 지점은 360분."""
        entry = sim._agent_infection[key]
        entry["presymptomatic_at_minutes"] = e
        entry["infectious_at_minutes"]     = e + p
        entry["recover_at_minutes"]        = e + p + i

    # ── 1. fixed 모드: 문구는 상태 + 그 상태 안의 진행률(경과 분 기준)로 고른다 ────────

    def test_fixed_mode_symptom_follows_status_and_progress_in_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_per_wave=60)
            self.assertTrue(sim._set_infected("a", 0, "event"))
            self._pin(sim, "a")
            expected = {
                0:  "아직 아무렇지도 않다.",   #   0분 E
                1:  "아직 아무렇지도 않다.",   #  60분 E
                2:  "목이 칼칼하다.",          # 120분 → I 진입, 진행률 0
                5:  "목이 칼칼하다.",          # 300분 I 37.5%
                6:  "온몸이 불덩이다.",        # 360분 I 50% → 두 번째 문구
                9:  "온몸이 불덩이다.",        # 540분 I 87.5%
            }
            # 진행 판정은 wave **끝**(= 다음 wave 시작) 시각 — wave w-1 의 판정이 wave w
            # 시작 시각(w*60분)의 상태를 만든다(2026-10 wave 타이밍 정정).
            for w in range(0, 10):
                if w > 0:
                    sim._apply_infection_wave(w - 1)
                if w in expected:
                    self.assertEqual(self._symptom(sim, "a", w), expected[w], f"wave {w}")
            sim._apply_infection_wave(9)    # wave 9 끝 = 600분 — 회복(문구 대신 회복 안내)
            self.assertIn("씻은 듯이", sim._build_symptom_context("a", 10))

    def test_same_wave_count_gives_different_stage_when_wave_is_longer(self):
        # 같은 "2 wave 경과"라도 wave 길이가 다르면 상태·진행률이 달라야 한다 —
        # 이 어서션이 실패하면 모델이 다시 wave 기준으로 되돌아간 것이다.
        with tempfile.TemporaryDirectory() as tmp:
            short = self._sim(tmp, infection=self._model(), time_per_wave=10)
            long  = self._sim(tmp, infection=self._model(), time_per_wave=240)
            for sim in (short, long):
                sim._set_infected("a", 0, "event")
                self._pin(sim, "a")
                sim._apply_infection_wave(0)   # wave 0 끝 = 1 wave 경과
                sim._apply_infection_wave(1)   # wave 1 끝 = 2 wave 경과

            self.assertEqual(self._symptom(short, "a", 2), "아직 아무렇지도 않다.")  #  20분 E
            self.assertEqual(self._symptom(long,  "a", 2), "온몸이 불덩이다.")       # 480분 I 75%

    # ── 2. variable 모드: 누적 _elapsed_minutes로 진행 ─────────────────────────────

    def test_variable_mode_stage_follows_accumulated_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_mode="variable",
                            time_per_wave=0)
            self.assertTrue(sim._set_infected("a", 0, "event"))
            self._pin(sim, "a")
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 0)

            # variable 모드에서는 wave 번호가 아니라 누적 경과분만이 기준이다.
            self.assertEqual(self._symptom(sim, "a", 99), "아직 아무렇지도 않다.")
            sim._elapsed_minutes = 150
            sim._apply_infection_wave(0)                                     # E→I
            self.assertEqual(self._symptom(sim, "a", 0),  "목이 칼칼하다.")    # I 6%
            sim._elapsed_minutes = 400
            self.assertEqual(self._symptom(sim, "a", 0),  "온몸이 불덩이다.")  # I 58%

    def test_variable_mode_anchors_infection_at_current_elapsed(self):
        # 유행 도중(경과 500분)에 감염된 사람은 500분을 0으로 삼아 다시 잠복기부터.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_mode="variable",
                            time_per_wave=0, elapsed_init=500)
            sim._set_infected("a", 3, "transmission")
            self._pin(sim, "a")

            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 500)
            self.assertEqual(self._symptom(sim, "a", 3), "아직 아무렇지도 않다.")
            sim._elapsed_minutes = 500 + 130
            sim._apply_infection_wave(9)
            sim._elapsed_minutes = 500 + 400
            self.assertEqual(self._symptom(sim, "a", 9), "온몸이 불덩이다.")

    # ── 3. 회복: recover_at_minutes 도달 시 회복 / max<=0이면 영구 감염 ──────────

    def test_recovers_only_after_sampled_minutes_elapse(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._model())
            sim._set_infected("a", 0, "event")
            # 잠복기(E)는 감마분포 난수라 테스트에서는 델타를 직접 고정해
            # 결정론적으로 만든다 — 즉시 감염성(0분), 회복까지 총 180분.
            sim._agent_infection["a"]["infectious_at_minutes"] = 0
            sim._agent_infection["a"]["recover_at_minutes"] = 180

            sim._apply_infection_wave(0)   # wave 0 끝  60분 — E→I 전이(시작 스냅샷 기준이라 이번 wave엔 I→R 미적용)
            self.assertEqual(sim._agent_infection["a"]["status"], "I")
            sim._apply_infection_wave(1)   # wave 1 끝 120분 — 아직 회복 전
            self.assertEqual(sim._agent_infection["a"]["status"], "I")
            sim._apply_infection_wave(2)   # wave 2 끝 180분 — 도달
            self.assertEqual(sim._agent_infection["a"]["status"], "R")

    def test_incubation_and_recover_deltas_stay_within_research_spec_range(self):
        # 잠복기(E)는 절단 감마분포로 [1,10]일 범위에서 뽑힌다(연구 스펙 상수,
        # ABM/simulation/infection.py 참고) — 감염기(I)는 8일 고정이라
        # recover_at_minutes(노출→회복 총 델타)는 항상 잠복기+8일이다.
        with tempfile.TemporaryDirectory() as tmp:
            for _ in range(30):
                sim = self._sim(tmp, infection=self._model())
                sim._set_infected("a", 0, "event")
                entry = sim._agent_infection["a"]
                self.assertTrue(1 * 1440 <= entry["infectious_at_minutes"] <= 10 * 1440)
                self.assertEqual(entry["recover_at_minutes"],
                                 entry["infectious_at_minutes"] + 8 * 1440)

    # ── 4. immune_after_recovery 분기 유지 ──────────────────────────────────────

    def test_immune_after_recovery_branches(self):
        for immune, expected in ((True, "R"), (False, "S")):
            with self.subTest(immune=immune):
                with tempfile.TemporaryDirectory() as tmp:
                    sim = self._sim(
                        tmp, time_per_wave=60,
                        infection=self._model(immune_after_recovery=immune),
                    )
                    sim._set_infected("a", 0, "event")
                    # 결정론적 진행: 즉시 감염성(0분), 회복까지 총 60분.
                    sim._agent_infection["a"]["infectious_at_minutes"] = 0
                    sim._agent_infection["a"]["recover_at_minutes"] = 60
                    sim._apply_infection_wave(0)   # wave 0 끝 60분 — E→I 전이
                    self.assertEqual(sim._agent_infection["a"]["status"], "I")
                    sim._apply_infection_wave(1)   # wave 1 끝 120분 — I→R/S 판정
                    self.assertEqual(sim._agent_infection["a"]["status"], expected)
                    # 회복 안내는 상태와 무관하게 한 번 뜬다(raw 값 노출 없이).
                    self.assertIn("씻은 듯이", sim._build_symptom_context("a", 2))

    def test_sis_agent_can_be_reinfected_and_restarts_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, time_per_wave=60,
                infection=self._model(immune_after_recovery=False),
            )
            sim._set_infected("a", 0, "event")
            sim._agent_infection["a"]["infectious_at_minutes"] = 0
            sim._agent_infection["a"]["recover_at_minutes"] = 60
            sim._apply_infection_wave(0)   # wave 0 끝 60분 — E→I 전이
            self.assertEqual(sim._agent_infection["a"]["status"], "I")
            sim._apply_infection_wave(1)   # wave 1 끝 120분 — I→S(SEIRS)
            self.assertEqual(sim._agent_infection["a"]["status"], "S")

            # 재감염 — 앵커가 재감염 시점으로 옮겨져 다시 잠복기(E)부터 시작해야 한다.
            self.assertTrue(sim._set_infected("a", 10, "transmission"))
            self.assertEqual(sim._agent_infection["a"]["status"], "E")
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 600)
            self.assertEqual(self._symptom(sim, "a", 10), "아직 아무렇지도 않다.")

    # ── 5. /continue·/resume 직렬화·복원: 경과 분이 이어진다 ────────────────────

    def test_continue_rebases_minute_anchor(self):
        # /continue는 같은 sim_obj를 재사용하며 completed_waves를 0으로 되돌린다.
        # rebase 없이 되돌리면 fixed 모드의 '지금'이 0분이 되어 급성기 환자가
        # 잠복기로 되감긴다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_per_wave=60)
            sim._set_infected("a", 0, "event")
            self._pin(sim, "a")
            for w in range(0, 6):            # wave 0~5 끝 = 60~360분
                sim._apply_infection_wave(w)
            sim.completed_waves = 6                       # 경과 360분 = I 진행률 50%
            self.assertEqual(self._symptom(sim, "a", 6), "온몸이 불덩이다.")

            sim.rebase_infection_anchors()
            sim.completed_waves = 0
            # rebase 없이 되감기면 I 진입 시각보다 '지금'이 앞서 진행률 0 → 첫 문구로 퇴행.
            self.assertEqual(self._symptom(sim, "a", 0), "온몸이 불덩이다.")
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], -360)

    def test_continue_rebase_is_noop_in_variable_mode(self):
        # variable 모드는 _elapsed_minutes가 그대로 누적된 채 이어지므로 '지금'이
        # 되감기지 않는다 — 앵커를 건드리면 오히려 경과가 두 번 빠진다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_mode="variable",
                            time_per_wave=0)
            sim._set_infected("a", 0, "event")
            self._pin(sim, "a")
            sim._elapsed_minutes  = 400
            sim._apply_infection_wave(0)                  # E→I
            sim.completed_waves   = 5

            sim.rebase_infection_anchors()
            sim.completed_waves = 0
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 0)
            self.assertEqual(self._symptom(sim, "a", 0), "온몸이 불덩이다.")

    def test_export_restore_preserves_elapsed_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._model())
            sim._set_infected("a", 0, "event")
            # 결정론적 진행을 위해 델타를 직접 고정한다(잠복기는 감마분포 난수라
            # 테스트에서 직접 제어) — 100분에 I 진입, 노출로부터 총 500분 뒤 회복.
            self._pin(sim, "a", e=100, i=400)
            sim._apply_infection_wave(4)   # wave 4 끝 = 300분 경과 → E→I 전이 적용(I 진행률 50%)
            sim.completed_waves = 5        # export가 읽는 '지금' 기준
            self.assertEqual(sim._agent_infection["a"]["status"], "I")

            state = sim.export_agent_state()
            saved = state["a"]["infection"]
            self.assertEqual(saved["elapsed_minutes_since_infection"], 300)
            self.assertEqual(saved["infectious_at_minutes"], 100)  # 델타라 그대로 저장
            self.assertEqual(saved["recover_at_minutes"], 500)     # 델타라 그대로 저장

            fresh = self._sim(tmp, time_per_wave=60, infection=self._model())
            fresh.restore_agent_state(state)

            self.assertEqual(fresh._agent_infection["a"]["status"], "I")
            self.assertEqual(fresh._agent_infection["a"]["infected_at_minutes"], -300)
            self.assertEqual(fresh._agent_infection["a"]["recover_at_minutes"], 500)
            self.assertEqual(self._symptom(fresh, "a", 0), "온몸이 불덩이다.")
            # 남은 200분이 지나야 회복한다(재개 후 wave 3 끝 = 540분) — 복원으로 시계가
            # 리셋되지 않는다.
            fresh._apply_infection_wave(2)   # 480분
            self.assertEqual(fresh._agent_infection["a"]["status"], "I")
            fresh._apply_infection_wave(3)   # 540분
            self.assertEqual(fresh._agent_infection["a"]["status"], "R")

    def test_restore_preserves_elapsed_minutes_in_variable_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(), time_mode="variable",
                            time_per_wave=0)
            sim._set_infected("a", 0, "event")
            self._pin(sim, "a")
            sim._elapsed_minutes = 400
            sim._apply_infection_wave(0)                  # E→I
            state = sim.export_agent_state()
            self.assertEqual(state["a"]["infection"]["elapsed_minutes_since_infection"], 400)

            # /resume은 누적 경과를 elapsed_minutes_init으로 되살린 새 Simulation을 만든다.
            fresh = self._sim(tmp, infection=self._model(), time_mode="variable",
                              time_per_wave=0, elapsed_init=400)
            fresh.restore_agent_state(state)
            self.assertEqual(fresh._agent_infection["a"]["infected_at_minutes"], 0)
            self.assertEqual(self._symptom(fresh, "a", 0), "온몸이 불덩이다.")

    # ── 6. 시간 개념 꺼짐 — 첫 단계 고정(회귀 아님) ─────────────────────────────

    def test_time_disabled_pins_at_exposed_and_blocks_progression(self):
        # fixed + time_per_wave=0 = 시간이 흐르지 않는 세계. 경과분이 항상 0이라
        # 노출(E) 이후 어떤 시간 기준 진행(E→I, I→R)도 일어나지 않아 첫 단계(E)에
        # 영구히 머문다. 이는 시간 기준 모델의 정의상 결과이지 회귀가 아니다
        # (프론트가 경고 배지로 안내한다).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=0, infection=self._model())
            sim._set_infected("a", 0, "event")

            self.assertEqual(sim._current_elapsed_minutes(50), 0)
            self.assertEqual(self._symptom(sim, "a", 50), "아직 아무렇지도 않다.")
            for wave in range(1, 20):
                sim._apply_infection_wave(wave)
            self.assertEqual(sim._agent_infection["a"]["status"], "E")

    def test_transmission_requires_elapsed_time_between_checks(self):
        # 리서치 스펙 변경(사용자 확정): 전염 확률(λ=β×t_d)은 "판정 사이 실제
        # 경과 시간"에 비례한다 — 옛 모델처럼 순수 wave 카운트 기준이 아니다.
        # 그래서 시간 개념이 꺼져 있으면(경과분이 항상 0) t_d도 항상 0이라
        # β가 아무리 커도 전염이 일어나지 않는다. 회귀가 아니라 새 모델의
        # 정의상 결과다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=0,
                            infection=self._model(beta=1000.0),
                            locations={"a": "매장", "b": "매장"})
            sim._set_infected("a", 0, "event")

            sim._apply_infection_wave(0)
            sim._apply_infection_wave(1)
            self.assertEqual(sim._agent_infection["b"]["status"], "S")

    def test_transmission_occurs_once_real_time_elapses(self):
        # t_d 는 wave 자신의 경과 시간 — wave 시작에 E 였던 a 는 그 wave 의 전파원이
        # 아니고(끝에 I 로 진행), 다음 wave 시작엔 I 라 그 wave 60분 동안 b 를 감염시킨다.
        # 2026-10 이전의 "첫 판정 t_d=0" 규칙은 없어졌다 — wave 0 이라도 시작에 I 면 전염.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60,
                            infection=self._model(beta=1000.0),  # 사실상 확실히 전염
                            locations={"a": "매장", "b": "매장"})
            sim._set_infected("a", 0, "event")
            sim._agent_infection["a"]["infectious_at_minutes"] = 0
            sim._agent_infection["a"]["presymptomatic_at_minutes"] = 0
            sim._apply_infection_wave(0)   # 시작에 E → 전파원 아님, 끝에 E→I
            self.assertEqual(sim._agent_infection["a"]["status"], "I")
            self.assertEqual(sim._agent_infection["b"]["status"], "S")
            sim._apply_infection_wave(1)   # 시작에 I, 60분 → b 감염(시각 = wave 1 끝 120분)
            self.assertEqual(sim._agent_infection["b"]["status"], "E")
            self.assertEqual(sim._agent_infection["b"]["infected_at_minutes"], 120)

            fresh = self._sim(tmp, time_per_wave=60,
                              infection=self._model(beta=1000.0),
                              locations={"a": "매장", "b": "매장"})
            fresh._set_infected("a", 0, "event", start_status="I")
            fresh._apply_infection_wave(0)  # 첫 wave 라도 시작에 I 면 그 wave 60분으로 판정
            self.assertEqual(fresh._agent_infection["b"]["status"], "E")

    def test_transmission_beta_is_per_minute_in_both_time_modes(self):
        from ABM.tools.rebeta import _infection_probabilities
        from backend.api.simulation.schemas import InfectionModelConfig

        # 공저자 기준: 기본 β=0.04에서 100분 노출 시 98.1684%.
        # 짧은 접촉·β 변경·경과 0도 검사해 분/일 혼동과 β 변환 회귀를 잡는다.
        cases = [
            (None, 100, 0.9816843611112658, ((0.98, "E"), (0.99, "S"))),
            (0.02, 100, 0.8646647167633873, ((0.86, "E"), (0.87, "S"))),
            (None, 1, 0.0392105608476768, ((0.039, "E"), (0.040, "S"))),
            (None, 0, 0.0, ((0.0, "S"),)),
        ]
        for mode in ("fixed", "variable"):
            for beta, minutes, probability, draws in cases:
                for draw, expected in draws:
                    with self.subTest(mode=mode, beta=beta, minutes=minutes, draw=draw):
                        model = InfectionModelConfig(enabled=True).model_dump()
                        if beta is not None:
                            model["beta"] = beta
                        with tempfile.TemporaryDirectory() as tmp:
                            sim = self._sim(tmp, infection=model, time_mode=mode,
                                            time_per_wave=minutes, elapsed_init=500,
                                            locations={"a": "거실", "b": "거실"})
                            self.assertEqual(sim._infection_beta, 0.04 if beta is None else beta)
                            sim._set_infected("a", 0, "event", start_status="I")
                            start = sim._infection_wave_start(0)
                            probabilities = _infection_probabilities(sim, start, minutes)
                            self.assertAlmostEqual(probabilities.get("b", 0.0), probability)
                            if mode == "variable":
                                sim._elapsed_minutes += minutes
                            with mock.patch("ABM.simulation.infection.random.random",
                                            return_value=draw) as rng:
                                sim._apply_infection_wave(0, start=start)
                            if minutes:
                                rng.assert_called_once()
                            else:
                                rng.assert_not_called()
                            entry = sim._agent_infection["b"]
                            self.assertEqual(entry["status"], expected)
                            if expected == "E":
                                self.assertEqual(entry["infected_at_minutes"], 500 + minutes)
                                # E/P/I 기간 설정은 계속 일 단위: 기본 감염기는 8일.
                                self.assertEqual(entry["recover_at_minutes"] -
                                                 entry["infectious_at_minutes"], 8 * 1440)

    # ── LLM 계약: raw 값은 절대 프롬프트에 안 들어간다 ───────────────────────────

    def test_prompt_never_leaks_raw_infection_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._model())
            sim._set_infected("a", 0, "event", start_status="I")
            sim.completed_waves = 5
            ctx = sim._assemble_agent_prompt("a", 5)
            blob = json.dumps(ctx, ensure_ascii=False, default=str)

            for leak in ("infected_at_minutes", "infectious_at_minutes",
                         "recover_at_minutes", "presymptomatic_at_minutes",
                         "beta", "elapsed_minutes", "ratio"):
                self.assertNotIn(leak, blob, f"raw 값 누출: {leak}")
            self.assertIn("목이 칼칼하다.", blob)

    # ── 스키마 계약 (backend/api/simulation/schemas.py) ──────────────────────────

    def test_schema_defaults_and_validation(self):
        from backend.api.simulation.schemas import InfectionModelConfig, SymptomStage

        cfg = InfectionModelConfig()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.beta, 0.04)
        self.assertTrue(cfg.immune_after_recovery)
        self.assertEqual(cfg.symptom_stages, [])
        # 폐기된 필드(구 SIR 모델)는 스키마에서 사라졌다(구 설정이 와도 조용히 무시된다).
        for stale in ("recovery_probability", "transmission_probability",
                      "recovery_min_minutes", "recovery_max_minutes"):
            self.assertNotIn(stale, cfg.model_dump())
            self.assertNotIn(
                stale, InfectionModelConfig(**{stale: 0.5}).model_dump(),
            )

        # 상태 기반 문구 — 시간창 필드는 없다.
        stage = SymptomStage(status="I", symptom_text="t")
        self.assertEqual(stage.model_dump(), {"status": "I", "symptom_text": "t"})
        with self.assertRaises(ValidationError):
            SymptomStage(status="R", symptom_text="t")
        with self.assertRaises(ValidationError):
            SymptomStage(symptom_text="t")
        # 구버전(min/max, status 없음) 항목은 422 대신 조용히 버려진다 — 옛 config_json 열기 보장.
        legacy = InfectionModelConfig(symptom_stages=[
            {"id": "s", "label": "l", "min_minutes": 0, "max_minutes": 60, "symptom_text": "옛"},
            {"status": "P", "symptom_text": "새"},
        ])
        self.assertEqual([st.model_dump() for st in legacy.symptom_stages],
                         [{"status": "P", "symptom_text": "새"}])
        self.assertEqual(cfg.model_type, "sepir")
        with self.assertRaises(ValidationError):
            InfectionModelConfig(model_type="sis")

        with self.assertRaises(ValidationError):
            InfectionModelConfig(beta=-0.1)

    def test_engine_clamps_defensively(self):
        # 스키마를 거치지 않는 경로(저장된 시나리오 JSON 등)로 잘못된 값이 들어와도
        # 엔진이 방어적으로 처리한다: beta 음수는 0으로, status가 없거나 잘못된 증상
        # 항목(구버전 min/max 형식 등)은 버린다. model_type은 엔진이 읽지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._model(
                beta=-5, model_type="sir",
                symptom_stages=[{"id": "x", "label": "x", "min_minutes": 300,
                                 "max_minutes": 100, "symptom_text": "어지럽다."},
                                {"status": "R", "symptom_text": "이상"},
                                {"status": "I", "symptom_text": "기침"}],
            ))
            self.assertEqual(sim._infection_beta, 0.0)
            self.assertEqual(sim._infection_stages, [{"status": "I", "symptom_text": "기침"}])
            self.assertFalse(hasattr(sim, "_infection_model_type"))


class SepirModelTests(unittest.TestCase):
    """SEPIR 확장 (ABM/simulation/infection.py) — S→E→P→I→R.

    - E/P/I 지속 시간은 DurationSpec(uniform/gamma/gaussian + min~max 절단)으로 뽑는다.
    - P(무증상 전염기)도 전파원이다.
    - 환자 0번은 E/P/I 중 어디서든 시작할 수 있고, 건너뛴 앞 구간만큼 과거로 앵커링된다.
    - 기본값(E 절단 감마, P 0일, I 8일)은 SEPIR 이전과 **같은 난수 소비·같은 전이 시점**.
    - P 도입 전 저장된 딕셔너리(presymptomatic_at_minutes 없음)는 예전과 같은 시점에 I/R.
    """

    DAY = 1440
    # 상태별 증상 문구 — 상태당 하나
    STAGES = [
        {"status": "E", "symptom_text": "아직 아무렇지도 않다."},
        {"status": "P", "symptom_text": "특별한 증상은 없다."},
        {"status": "I", "symptom_text": "열이 오르고 기침이 난다."},
    ]

    @staticmethod
    def _fixed(days):
        return {"kind": "uniform", "min_days": days, "max_days": days}

    def _model(self, **over):
        model = {
            "enabled": True, "disease_name": "테스트열", "beta": 0.0,
            "symptom_stages": [dict(s) for s in self.STAGES],
            "immune_after_recovery": True,
        }
        model.update(over)
        return model

    def _sim(self, tmp, *, infection, time_per_wave=60, keys=("a", "b"), locations=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}] for k in keys}),
            time_per_wave=time_per_wave, time_mode="fixed",
            agent_locations=locations, infection_model=infection,
        )
        sim._emitted = []
        sim._emit = lambda t, d: sim._emitted.append((t, d))
        return sim

    def _statuses(self, sim, key="a"):
        return [d["status"] for t, d in sim._emitted
                if t == "infection_update" and d["agent"] == key]

    # ── 1. 분포 샘플러 ─────────────────────────────────────────────────────────

    def test_sampler_stays_within_truncation_range_for_every_kind(self):
        import random
        from ABM.simulation.infection import _sample_duration_minutes
        random.seed(1234)
        specs = {
            "uniform":  {"kind": "uniform",  "min_days": 2, "max_days": 6},
            "gamma":    {"kind": "gamma",    "shape": 1.926, "scale": 1.775, "min_days": 1, "max_days": 10},
            "gaussian": {"kind": "gaussian", "mean": 5, "stddev": 3, "min_days": 3, "max_days": 7},
        }
        for kind, spec in specs.items():
            with self.subTest(kind=kind):
                seen = set()
                for _ in range(500):
                    m = _sample_duration_minutes(spec)
                    self.assertEqual(m % self.DAY, 0, "일 단위로 반올림돼야 한다")
                    self.assertTrue(spec["min_days"] * self.DAY <= m <= spec["max_days"] * self.DAY, m)
                    seen.add(m)
                self.assertGreater(len(seen), 1, "범위 안에서 실제로 흩어져야 한다")

    def test_sampler_min_equals_max_is_fixed_regardless_of_kind(self):
        from ABM.simulation.infection import _sample_duration_minutes
        for kind in ("uniform", "gamma", "gaussian"):
            for _ in range(20):
                self.assertEqual(
                    _sample_duration_minutes({"kind": kind, "min_days": 8, "max_days": 8}), 8 * self.DAY)
        self.assertEqual(_sample_duration_minutes({"kind": "uniform", "min_days": 0, "max_days": 0}), 0)

    def test_sampler_mismatched_params_terminate_and_clamp(self):
        # 평균이 범위 밖 멀리 있는 가우시안 / 범위 밖 감마 — 무한루프 없이 끝나고 경계값으로 clamp.
        from ABM.simulation import infection as inf
        calls = {"n": 0}
        real_gauss = inf.random.gauss

        def counting_gauss(mu, sigma):
            calls["n"] += 1
            return real_gauss(mu, sigma)

        from unittest import mock
        with mock.patch.object(inf.random, "gauss", counting_gauss):
            m = inf._sample_duration_minutes(
                {"kind": "gaussian", "mean": 1000, "stddev": 0.1, "min_days": 1, "max_days": 3})
        self.assertEqual(m, 3 * self.DAY)
        self.assertEqual(calls["n"], inf._MAX_REJECTION_ATTEMPTS)

        m = inf._sample_duration_minutes(
            {"kind": "gamma", "shape": 500, "scale": 10, "min_days": 1, "max_days": 2})
        self.assertEqual(m, 2 * self.DAY)
        m = inf._sample_duration_minutes(
            {"kind": "gaussian", "mean": -1000, "stddev": 0.1, "min_days": 4, "max_days": 6})
        self.assertEqual(m, 4 * self.DAY)

    # ── 2. 기본값 = SEPIR 이전 동작 ────────────────────────────────────────────

    def test_default_config_reproduces_pre_sepir_sampling_and_timing(self):
        import random

        def old_incubation():   # SEPIR 이전 `_sample_incubation_minutes` 원본
            while True:
                days = random.gammavariate(1.926, 1.775)
                if 1.0 <= days <= 10.0:
                    return round(days) * 1440

        with tempfile.TemporaryDirectory() as tmp:
            for seed in range(25):
                random.seed(seed)
                expected_e = old_incubation()
                sim = self._sim(tmp, infection=self._model(), time_per_wave=self.DAY)
                random.seed(seed)
                sim._set_infected("a", 0, "event")
                entry = sim._agent_infection["a"]
                # 난수 소비까지 동일 — 같은 시드면 같은 잠복기가 나온다.
                self.assertEqual(entry["infectious_at_minutes"], expected_e)
                self.assertEqual(entry["presymptomatic_at_minutes"], expected_e)   # P = 0
                self.assertEqual(entry["recover_at_minutes"], expected_e + 8 * self.DAY)

                # 전이 시점: E→I는 경과 ≥ 잠복기인 첫 wave, I→R은 그다음 이후 ≥ 총 델타.
                # wave w 의 판정 시각은 wave 끝 = (w+1)일 — 그래서 경과 d일의 판정은 wave d-1.
                e_days = expected_e // self.DAY
                for w in range(1, e_days):
                    sim._apply_infection_wave(w - 1)
                    self.assertEqual(entry["status"], "E")
                sim._apply_infection_wave(e_days - 1)
                self.assertEqual(entry["status"], "I", "P 지속 0이면 P를 건너뛰고 같은 wave에 I")
                for w in range(e_days + 1, e_days + 8):
                    sim._apply_infection_wave(w - 1)
                    self.assertEqual(entry["status"], "I")
                sim._apply_infection_wave(e_days + 7)
                self.assertEqual(entry["status"], "R")
                self.assertEqual(self._statuses(sim), ["E", "I", "R"], "P 이벤트는 없어야 한다")

    # ── 3. P > 0: 세 단계 순서대로 ─────────────────────────────────────────────

    def test_positive_presymptomatic_goes_e_p_i_r_at_each_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=720, infection=self._model(
                exposed_duration=self._fixed(1), presymptomatic_duration=self._fixed(2),
                infectious_duration=self._fixed(3)))
            sim._set_infected("a", 0, "event")
            entry = sim._agent_infection["a"]
            self.assertEqual((entry["presymptomatic_at_minutes"], entry["infectious_at_minutes"],
                              entry["recover_at_minutes"]), (1440, 4320, 8640))
            expected = {1: "E", 2: "P", 3: "P", 5: "P", 6: "I", 11: "I", 12: "R"}
            for w in range(1, 13):
                sim._apply_infection_wave(w - 1)   # wave w-1 끝 = w*720분
                if w in expected:
                    self.assertEqual(entry["status"], expected[w], f"{w * 720}분")
            self.assertEqual(self._statuses(sim), ["E", "P", "I", "R"])
            p_to_i = [d for t, d in sim._emitted if t == "infection_update" and d["status"] == "I"][0]
            self.assertEqual(p_to_i["from_status"], "P")
            self.assertEqual(p_to_i["cause"], "progression")

    def test_long_wave_does_not_cascade_through_multiple_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30 * self.DAY, infection=self._model(
                exposed_duration=self._fixed(1), presymptomatic_duration=self._fixed(1),
                infectious_duration=self._fixed(1)))
            sim._set_infected("a", 0, "event")
            for w, st in ((0, "P"), (1, "I"), (2, "R")):   # wave w 끝 = (w+1)*30일
                sim._apply_infection_wave(w)
                self.assertEqual(sim._agent_infection["a"]["status"], st)

    def test_presymptomatic_agent_is_a_transmission_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, locations={"a": "매장", "b": "매장"},
                            infection=self._model(
                                beta=1000.0,
                                exposed_duration=self._fixed(1),
                                presymptomatic_duration=self._fixed(5),
                                infectious_duration=self._fixed(3)))
            sim._set_infected("a", 0, "event", start_status="P")
            self.assertEqual(sim._agent_infection["a"]["status"], "P")
            sim._apply_infection_wave(0)   # wave 0(60분) 시작에 P — 같은 방의 S를 감염시킨다
            self.assertEqual(sim._agent_infection["a"]["status"], "P")
            self.assertEqual(sim._agent_infection["b"]["status"], "E")

    def test_exposed_agent_is_still_not_a_transmission_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, locations={"a": "매장", "b": "매장"},
                            infection=self._model(beta=1000.0, exposed_duration=self._fixed(5)))
            sim._set_infected("a", 0, "event")
            for w in range(0, 5):
                sim._apply_infection_wave(w)
            self.assertEqual(sim._agent_infection["b"]["status"], "S")

    # ── 4. 환자 0번 시작 상태 앵커링 ───────────────────────────────────────────

    def _seed_model(self):
        return self._model(exposed_duration=self._fixed(2), presymptomatic_duration=self._fixed(1),
                           infectious_duration=self._fixed(8))

    def test_start_in_infectious_backdates_anchor_and_shows_late_symptom(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=self.DAY, infection=self._seed_model())
            sim._execute_event({"type": "infect_agent", "agent": "a", "wave": 3,
                                "at_minutes": 3 * self.DAY, "start_status": "I"})
            entry = sim._agent_infection["a"]
            self.assertEqual(entry["status"], "I")
            self.assertEqual(entry["infected_at_minutes"], 3 * self.DAY - 3 * self.DAY)  # E2 + P1 만큼 과거
            ctx = sim._build_symptom_context("a", 3)
            self.assertEqual(ctx.split("\n", 1)[1], "열이 오르고 기침이 난다.")
            ev = [d for t, d in sim._emitted if t == "infection_update"][0]
            self.assertEqual((ev["status"], ev["cause"]), ("I", "event"))
            # 감염기 8일이 온전히 남아 있다 — 시작(3일) + 8일 = 11일(wave 10 끝)에 회복.
            for w in range(3, 10):
                sim._apply_infection_wave(w)
                self.assertEqual(entry["status"], "I")
            sim._apply_infection_wave(10)
            self.assertEqual(entry["status"], "R")

    def test_start_in_presymptomatic_backdates_by_exposed_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=self.DAY, infection=self._seed_model())
            sim._execute_event({"type": "infect_agent", "agent": "a", "wave": 0,
                                "at_minutes": 0, "start_status": "P"})
            entry = sim._agent_infection["a"]
            self.assertEqual(entry["status"], "P")
            self.assertEqual(entry["infected_at_minutes"], -2 * self.DAY)
            self.assertEqual(sim._build_symptom_context("a", 0).split("\n", 1)[1], "특별한 증상은 없다.")
            sim._apply_infection_wave(0)   # wave 0 끝 — P 1일 경과 → I
            self.assertEqual(entry["status"], "I")
            self.assertEqual(sim._build_symptom_context("a", 1).split("\n", 1)[1], "열이 오르고 기침이 난다.")

    def test_start_status_defaults_to_exposed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=self.DAY, infection=self._seed_model())
            sim._execute_event({"type": "infect_agent", "agent": "a", "wave": 0, "at_minutes": 0})
            self.assertEqual(sim._agent_infection["a"]["status"], "E")
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 0)
            self.assertEqual(sim._build_symptom_context("a", 0).split("\n", 1)[1], "아직 아무렇지도 않다.")

    # ── 5. 하위호환 마이그레이션 ─────────────────────────────────────────────

    OLD_ENTRY = {   # SEPIR 이전 형식 — presymptomatic_at_minutes 없음, infectious_at = E→I 직행 델타
        "status": "E", "infected_at_minutes": 0, "infectious_at_minutes": 180,
        "recover_at_minutes": 300, "recovered_wave": None, "recovered_at_minutes": None,
        "notify_recovery": False,
    }

    def test_legacy_live_dict_transitions_at_same_waves_as_before(self):
        # 옛 코드: 180분에 E→I, 300분에 I→R. (판정 시각 = wave 끝 → wave w-1 이 w*60분)
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._model())
            sim._agent_infection["a"] = dict(self.OLD_ENTRY)
            timeline = []
            for w in range(1, 8):
                sim._apply_infection_wave(w - 1)
                timeline.append(sim._agent_infection["a"]["status"])
            self.assertEqual(timeline, ["E", "E", "I", "I", "R", "R", "R"])
            self.assertEqual(self._statuses(sim), ["I", "R"], "P를 거치지 않아야 한다")

    def test_legacy_snapshot_restore_fills_key_and_keeps_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_snapshot = {"a": {"infection": {**self.OLD_ENTRY, "elapsed_minutes_since_infection": 60}}}
            fresh = self._sim(tmp, time_per_wave=60, infection=self._model())
            fresh.restore_agent_state(old_snapshot)
            entry = fresh._agent_infection["a"]
            self.assertEqual(entry["infected_at_minutes"], -60)
            self.assertEqual(entry["presymptomatic_at_minutes"], 180, "누락 키는 옛 infectious_at으로 채운다")
            self.assertEqual(entry["infectious_at_minutes"], 180)
            timeline = []
            for w in range(1, 6):
                fresh._apply_infection_wave(w - 1)   # 재개 후 w*60분
                timeline.append(entry["status"])
            # 저장 시점 경과 60분 → 120분 더에 I, 240분 더에 R — 옛 코드와 동일.
            self.assertEqual(timeline, ["E", "I", "I", "R", "R"])

    def test_legacy_snapshot_in_infectious_state_restores_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = {"a": {"infection": {**self.OLD_ENTRY, "status": "I",
                                        "elapsed_minutes_since_infection": 200}}}
            fresh = self._sim(tmp, time_per_wave=60, infection=self._model())
            fresh.restore_agent_state(snap)
            fresh._apply_infection_wave(0)
            self.assertEqual(fresh._agent_infection["a"]["status"], "I")   # 260분
            fresh._apply_infection_wave(1)
            self.assertEqual(fresh._agent_infection["a"]["status"], "R")   # 320분 ≥ 300

    def test_presymptomatic_state_round_trips_through_export_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = self._seed_model()
            sim = self._sim(tmp, time_per_wave=self.DAY, infection=model)
            sim._set_infected("a", 0, "event", start_status="P")
            sim.completed_waves = 0
            state = sim.export_agent_state()
            saved = state["a"]["infection"]
            self.assertEqual(saved["status"], "P")
            self.assertEqual(saved["elapsed_minutes_since_infection"], 2 * self.DAY)
            self.assertEqual(saved["presymptomatic_at_minutes"], 2 * self.DAY)
            fresh = self._sim(tmp, time_per_wave=self.DAY, infection=model)
            fresh.restore_agent_state(state)
            self.assertEqual(fresh._agent_infection["a"]["status"], "P")
            fresh._apply_infection_wave(0)   # wave 0 끝 = 1일
            self.assertEqual(fresh._agent_infection["a"]["status"], "I")

    # ── 6. 스키마·표시 계약 ──────────────────────────────────────────────────

    def test_schema_duration_defaults_and_validation(self):
        from backend.api.simulation.schemas import DurationSpec, InfectionModelConfig, ScenarioEvent
        cfg = InfectionModelConfig().model_dump()
        self.assertEqual(
            {k: cfg["exposed_duration"][k] for k in ("kind", "shape", "scale", "min_days", "max_days")},
            {"kind": "gamma", "shape": 1.926, "scale": 1.775, "min_days": 1, "max_days": 10})
        self.assertEqual((cfg["presymptomatic_duration"]["min_days"], cfg["presymptomatic_duration"]["max_days"]), (0, 0))
        self.assertEqual((cfg["infectious_duration"]["kind"], cfg["infectious_duration"]["min_days"],
                          cfg["infectious_duration"]["max_days"]), ("uniform", 8, 8))
        with self.assertRaises(ValidationError):
            DurationSpec(min_days=5, max_days=2)
        with self.assertRaises(ValidationError):
            DurationSpec(kind="poisson")
        with self.assertRaises(ValidationError):
            DurationSpec(kind="gamma", shape=0)
        self.assertEqual(ScenarioEvent(type="infect_agent", agent="a").start_status, "E")
        self.assertEqual(ScenarioEvent(type="infect_agent", agent="a", start_status="I").model_dump()["start_status"], "I")
        with self.assertRaises(ValidationError):
            ScenarioEvent(type="infect_agent", agent="a", start_status="R")

    def test_presymptomatic_badge_and_markdown_lines(self):
        from ABM.export.labels import AgentIndex, infection_badge
        from ABM.export.markdown import _fmt_infection
        self.assertEqual(infection_badge("P", "progression")["cls"], "presymptomatic")
        idx = AgentIndex([{"name": "a", "display_name": "가온"}])
        base = {"agent": "a", "display_name": "가온", "disease_name": "감기"}
        self.assertIn("증상 없이 전염성", _fmt_infection({**base, "status": "P", "cause": "progression"}, idx, ""))
        self.assertIn("증상이 나타나기", _fmt_infection({**base, "status": "I", "cause": "progression", "from_status": "P"}, idx, ""))
        self.assertIn("잠복기를 지나 전염성", _fmt_infection({**base, "status": "I", "cause": "progression", "from_status": "E"}, idx, ""))
        self.assertIn("이미 감염기", _fmt_infection({**base, "status": "I", "cause": "event"}, idx, ""))
        self.assertIn("이미 무증상 전염기", _fmt_infection({**base, "status": "P", "cause": "event"}, idx, ""))

    def test_prompt_never_leaks_new_raw_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, infection=self._seed_model())
            sim._set_infected("a", 0, "event", start_status="P")
            blob = json.dumps(sim._assemble_agent_prompt("a", 0), ensure_ascii=False, default=str)
            for leak in ("presymptomatic_at_minutes", "start_status", "무증상 전염기"):
                self.assertNotIn(leak, blob)

    # ── 7. QA 후속: 소수 경계 반올림 / NaN·inf 방어 / 이벤트 에디터 동기화 ──────────

    def test_fractional_bounds_never_round_outside_range(self):
        # clamp 후 반올림하던 시절: {0.5,0.5}→항상 0일(P 소멸), {1.2,1.4}→항상 1일(범위 밖).
        import random
        from ABM.simulation.infection import _sample_duration_minutes
        random.seed(99)
        self.assertEqual(_sample_duration_minutes({"kind": "uniform", "min_days": 0.5, "max_days": 0.5}),
                         1 * self.DAY, "양수로 설정한 P가 반올림으로 사라지면 안 된다")
        self.assertEqual(_sample_duration_minutes({"kind": "uniform", "min_days": 0.2, "max_days": 0.2}),
                         1 * self.DAY)
        for kind in ("uniform", "gamma", "gaussian"):
            for _ in range(200):
                m = _sample_duration_minutes({"kind": kind, "shape": 2, "scale": 1, "mean": 1.3,
                                              "stddev": 1, "min_days": 1.2, "max_days": 1.4})
                self.assertIn(m, (1 * self.DAY, 2 * self.DAY))   # 범위에 정수가 없으면 가까운 정수 경계
            for _ in range(200):
                m = _sample_duration_minutes({"kind": kind, "shape": 2, "scale": 1, "mean": 2.5,
                                              "stddev": 1, "min_days": 1.6, "max_days": 3.4})
                self.assertTrue(2 * self.DAY <= m <= 3 * self.DAY, m)   # [ceil(lo), floor(hi)]

    def test_fractional_presymptomatic_still_produces_a_p_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=720, infection=self._model(
                exposed_duration=self._fixed(1), presymptomatic_duration=self._fixed(0.5),
                infectious_duration=self._fixed(3)))
            sim._set_infected("a", 0, "event")
            for w in range(1, 8):
                sim._apply_infection_wave(w)
            self.assertIn("P", self._statuses(sim))

    def test_schema_rejects_nan_and_inf_duration_params(self):
        from backend.api.simulation.schemas import DurationSpec
        for bad in ({"mean": float("nan")}, {"shape": float("inf")}, {"scale": float("inf")},
                    {"stddev": float("nan")}, {"max_days": float("inf")}, {"min_days": float("nan")}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    DurationSpec(kind="gamma", **bad)

    def test_engine_falls_back_on_non_finite_params_without_hang_or_crash(self):
        # 스키마를 우회한 raw dict(손편집 config_json 등). shape=inf는 예전엔 gammavariate가
        # 끝나지 않아 런 전체가 멈췄고, mean=NaN은 round(NaN)에서 크래시했다.
        import threading
        from ABM.simulation.infection import _sample_duration_minutes
        specs = [
            {"kind": "gamma",    "shape": float("inf"), "scale": 1.0, "min_days": 1, "max_days": 10},
            {"kind": "gamma",    "shape": 2.0, "scale": float("nan"), "min_days": 1, "max_days": 10},
            {"kind": "gaussian", "mean": float("nan"), "stddev": 1.0, "min_days": 1, "max_days": 10},
            {"kind": "gaussian", "mean": 5.0, "stddev": float("inf"), "min_days": 1, "max_days": 10},
            {"kind": "uniform",  "min_days": float("nan"), "max_days": float("inf")},
            {"kind": "gamma",    "shape": "abc", "scale": None, "min_days": 1, "max_days": 10},
        ]
        for spec in specs:
            with self.subTest(spec=spec):
                out = {}

                def run():
                    try:
                        out["v"] = [_sample_duration_minutes(spec) for _ in range(20)]
                    except Exception as e:   # noqa: BLE001 — 크래시 자체를 검증 대상에 포함
                        out["err"] = e

                t = threading.Thread(target=run, daemon=True)
                t.start()
                t.join(timeout=10)
                self.assertFalse(t.is_alive(), "무한 대기")
                self.assertNotIn("err", out, out.get("err"))
                lo = spec["min_days"] if isinstance(spec["min_days"], (int, float)) and spec["min_days"] == spec["min_days"] else 0
                for m in out["v"]:
                    self.assertEqual(m % self.DAY, 0)
                    if spec["kind"] != "uniform":
                        self.assertTrue(lo * self.DAY <= m <= 10 * self.DAY, m)

    def test_events_editor_start_status_change_repaints_patient_zero_picker(self):
        # 정적 계약: 이벤트 에디터의 start_status 변경 분기가 상단 피커를 다시 그린다.
        src = (Path(__file__).resolve().parent.parent / "frontend" / "js" / "sim" / "settings"
               / "events.js").read_text(encoding="utf-8")
        body = src[src.index("function syncEventField"):]
        branch = body[body.index("field === 'start_status'"):]
        branch = branch[:branch.index("} else")]
        self.assertIn("renderPatientZeroPicker()", branch)
        self.assertRegex(src, r"import \{[^}]*renderPatientZeroPicker[^}]*\} from './infection-config\.js'")



class SymptomStageByStatusTests(unittest.TestCase):
    """증상 문구 = 상태(E/P/I) + 그 상태 안의 진행률 (infection.py::_find_symptom_stage).

    예전 "노출 후 경과분" 시간창은 E/P/I 길이가 분포로 뽑히는 구조와 어긋날 수 있었다
    (I로 즉시 시작했는데 잠복기 문구 등). 지금은 실제 상태만 보므로 그 불일치가 구조적으로
    불가능하다 — 아래 테스트가 그 불변식을 지킨다.
    """

    DAY = 1440

    @staticmethod
    def _fixed(days):
        return {"kind": "uniform", "min_days": days, "max_days": days}

    def _sim(self, tmp, stages, *, e=2, p=2, i=4, tpw=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}] for k in agents}),
            time_per_wave=tpw or self.DAY // 2, time_mode="fixed",
            infection_model={
                "enabled": True, "disease_name": "테스트열", "beta": 0.0,
                "symptom_stages": stages, "immune_after_recovery": True,
                "exposed_duration": self._fixed(e), "presymptomatic_duration": self._fixed(p),
                "infectious_duration": self._fixed(i),
            },
        )
        sim._emit = lambda t, d: None
        return sim

    @staticmethod
    def _text(sim, wave):
        ctx = sim._build_symptom_context("a", wave)
        return None if ctx is None else ctx.split("\n", 1)[1]

    def _walk(self, sim, waves):
        """wave w 시작 시점의 (wave, 상태, 문구). 진행 판정은 wave 끝이라 wave w 시작의
        상태는 wave w-1 판정이 만든다."""
        out = []
        for w in range(waves):
            if w > 0:
                sim._apply_infection_wave(w - 1)
            out.append((w, sim._agent_infection["a"]["status"], self._text(sim, w)))
        return out

    ONE_EACH = [{"status": "E", "symptom_text": "E문구"},
                {"status": "P", "symptom_text": "P문구"},
                {"status": "I", "symptom_text": "I문구"}]

    def test_single_text_per_status_is_shown_exactly_while_in_that_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, self.ONE_EACH)   # E 2일 · P 2일 · I 4일, wave = 12시간
            sim._set_infected("a", 0, "event")
            seen = {"E": set(), "P": set(), "I": set()}
            for _, st, text in self._walk(sim, 16):
                if st in seen:
                    seen[st].add(text)
            self.assertEqual(seen, {"E": {"E문구"}, "P": {"P문구"}, "I": {"I문구"}})

    def test_multiple_texts_in_one_status_advance_with_progress_ratio(self):
        stages = [{"status": "I", "symptom_text": f"I-{k}"} for k in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, stages, e=0, p=0, i=6, tpw=self.DAY)
            sim._set_infected("a", 0, "event", start_status="I")
            texts = [text for _, st, text in self._walk(sim, 6) if st == "I"]
            # 6일 I를 3등분: 0~1일 → 0번, 2~3일 → 1번, 4~5일 → 2번 (진행률 0,1/6,…,5/6)
            self.assertEqual(texts, ["I-0", "I-0", "I-1", "I-1", "I-2", "I-2"])

    def test_progress_ratio_uses_the_sampled_status_length_not_absolute_time(self):
        # 같은 "I 진입 후 2일"이라도 I 길이가 4일이면 후반, 8일이면 초반 문구.
        stages = [{"status": "I", "symptom_text": "초반"}, {"status": "I", "symptom_text": "후반"}]
        with tempfile.TemporaryDirectory() as tmp:
            short = self._sim(tmp, stages, e=0, p=0, i=4, tpw=self.DAY)
            long  = self._sim(tmp, stages, e=0, p=0, i=8, tpw=self.DAY)
            for sim in (short, long):
                sim._set_infected("a", 0, "event", start_status="I")
            self.assertEqual(self._text(short, 2), "후반")
            self.assertEqual(self._text(long, 2), "초반")

    def test_start_in_infectious_never_shows_exposed_text(self):
        # QA가 잡은 원래 버그: I로 바로 시작해도 "노출 후 경과분"이 작으면 잠복기 문구가 나왔다.
        stages = [{"status": "E", "symptom_text": "잠복기 문구"},
                  {"status": "P", "symptom_text": "무증상 문구"},
                  {"status": "I", "symptom_text": "감염기 초반"},
                  {"status": "I", "symptom_text": "감염기 후반"}]
        with tempfile.TemporaryDirectory() as tmp:
            for e, p in ((1, 0), (10, 0), (1, 5), (0, 0)):
                with self.subTest(e=e, p=p):
                    sim = self._sim(tmp, stages, e=e, p=p, i=4)
                    sim._execute_event({"type": "infect_agent", "agent": "a", "wave": 0,
                                        "at_minutes": 0, "start_status": "I"})
                    self.assertEqual(self._text(sim, 0), "감염기 초반")
                    walk = self._walk(sim, 12)
                    texts = [text for _, st, text in walk if st == "I"]
                    self.assertTrue(texts and set(texts) <= {"감염기 초반", "감염기 후반"}, walk)
                    self.assertIn("감염기 후반", texts)
                    for _, _, text in walk:
                        self.assertNotIn(text, ("잠복기 문구", "무증상 문구"))

    def test_status_without_texts_shows_no_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, [{"status": "I", "symptom_text": "I문구"}], e=2, p=2, i=2)
            sim._set_infected("a", 0, "event")
            by_status = {}
            for _, st, text in self._walk(sim, 12):
                by_status.setdefault(st, set()).add(text)
            self.assertEqual(by_status["E"], {None})
            self.assertEqual(by_status["P"], {None})
            self.assertEqual(by_status["I"], {"I문구"})
            # 빈 문자열 문구도 카드 없음
            sim2 = self._sim(tmp, [{"status": "E", "symptom_text": ""}])
            sim2._set_infected("a", 0, "event")
            self.assertIsNone(sim2._build_symptom_context("a", 0))

    # ── 길이 0 구간 즉시 건너뛰기 (QA: SIR인데 한 wave는 E로 살며 잠복기 문구) ─────────

    def _sir_sim(self, tmp, *, e=0, p=0, i=4, beta=0.0, tpw=60):
        sim = self._sim(tmp, self.STAGES_EPI, e=e, p=p, i=i, tpw=tpw)
        sim._infection_beta = beta
        sim._agent_location = {"a": "방", "b": "방"}
        emitted = []
        sim._emit = lambda t, d: emitted.append((t, d)) if t == "infection_update" else None
        return sim, emitted

    STAGES_EPI = [{"status": "E", "symptom_text": "잠복기 문구"},
                  {"status": "P", "symptom_text": "무증상 문구"},
                  {"status": "I", "symptom_text": "감염기 문구"}]

    def test_sir_patient_zero_starts_infectious_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, emitted = self._sir_sim(tmp)   # E=0, P=0 (SIR)
            sim._execute_event({"type": "infect_agent", "agent": "a", "wave": 0, "at_minutes": 0})
            entry = sim._agent_infection["a"]
            self.assertEqual(entry["status"], "I")
            self.assertEqual(entry["infected_at_minutes"], 0, "건너뛴 구간 길이가 0이라 과거 앵커도 0")
            self.assertEqual(emitted[0][1]["status"], "I")
            self.assertEqual(self._text(sim, 0), "감염기 문구")
            for _, st, text in self._walk(sim, 3):
                self.assertNotIn(st, ("E", "P"))
                self.assertNotIn(text, ("잠복기 문구", "무증상 문구"))

    def test_sir_transmission_starts_infectious_in_the_same_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, emitted = self._sir_sim(tmp, beta=1000.0)
            sim._set_infected("a", 0, "event")
            sim._apply_infection_wave(0)                 # t_d 기준점
            sim._apply_infection_wave(1)                 # 60분 → b 감염
            b = sim._agent_infection["b"]
            self.assertEqual(b["status"], "I", "감염 wave에 곧바로 I — E로 한 wave를 살지 않는다")
            self.assertEqual(self._text_of(sim, "b", 1), "감염기 문구")
            b_events = [d for _, d in emitted if d["agent"] == "b"]
            self.assertEqual([(d["status"], d["cause"]) for d in b_events], [("I", "transmission")])

    def test_zero_length_skip_keeps_seir_and_sepir_starting_in_exposed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for e, p in ((2, 0), (1, 1)):
                with self.subTest(e=e, p=p):
                    sim, _ = self._sir_sim(tmp, e=e, p=p, beta=1000.0)
                    sim._set_infected("a", 0, "event", start_status="I")
                    sim._apply_infection_wave(0)
                    sim._apply_infection_wave(1)
                    self.assertEqual(sim._agent_infection["b"]["status"], "E")   # 전파
                    self.assertEqual(sim._agent_infection["b"]["infected_at_minutes"], 60)
                    self.assertEqual(self._text_of(sim, "b", 1), "잠복기 문구")

    def test_zero_length_skip_resolves_first_positive_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sir_sim(tmp, e=0, p=2)               # E만 0 → P에서 시작
            sim._set_infected("a", 0, "event")
            self.assertEqual(sim._agent_infection["a"]["status"], "P")
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], 0)
            sim2, _ = self._sir_sim(tmp, e=3, p=0)              # 명시적 P 시작인데 P=0 → I
            sim2._set_infected("a", 0, "event", start_status="P")
            self.assertEqual(sim2._agent_infection["a"]["status"], "I")
            self.assertEqual(sim2._agent_infection["a"]["infected_at_minutes"], -3 * self.DAY)
            sim3, _ = self._sir_sim(tmp, e=0, p=0, i=0)         # 전부 0 → I에서 멈추고 다음 판정에 회복
            sim3._set_infected("a", 0, "event")
            self.assertEqual(sim3._agent_infection["a"]["status"], "I")
            sim3._apply_infection_wave(1)
            self.assertEqual(sim3._agent_infection["a"]["status"], "R")

    @staticmethod
    def _text_of(sim, key, wave):
        ctx = sim._build_symptom_context(key, wave)
        return None if ctx is None else ctx.split("\n", 1)[1]



@unittest.skipUnless(__import__("shutil").which("node"), "node 필요")
class InfectionModelTypeFrontendTests(unittest.TestCase):
    """model_type(sir/seir/sepir) — 순수 UI 상태. 프론트가 숨긴 구간을 0일로 강제한다.

    node로 실제 ES 모듈(state.js, settings/infection-config.js)을 불러와, 최소한의 DOM
    스텁 위에서 setModelType()을 호출해 본다.
    """

    SCRIPT = r"""
    const els = {};
    // innerHTML 대입은 실제 DOM처럼 자식을 비운다(재렌더 때 옛 묶음이 남지 않게).
    const mkEl = () => ({ className: '', dataset: {}, _html: '', children: [], value: '',
                          get innerHTML() { return this._html; },
                          set innerHTML(v) { this._html = v; this.children = []; },
                          appendChild(c) { this.children.push(c); },
                          querySelector() { return null; }, classList: { toggle() {}, contains() { return false; } } });
    globalThis.document = {
      getElementById: id => (id === 'sim-inf-durations' || id === 'sim-inf-stages') ? (els[id] ??= mkEl()) : null,
      createElement: () => mkEl(),
    };
    const st = await import(ROOT + '/frontend/js/sim/state.js');
    const ic = await import(ROOT + '/frontend/js/sim/settings/infection-config.js');
    const out = {};
    const blocks = () => Object.fromEntries(els['sim-inf-durations'].children
                          .map(b => [b.dataset.slot, !b.className.includes('sim-hidden')]));
    // SEPIR에서 P를 3~5일로 설정해 둔 상태
    st.sim.infection_model = st.buildInfectionModel({ enabled: true,
      exposed_duration: { kind: 'uniform', min_days: 2, max_days: 4 },
      presymptomatic_duration: { kind: 'uniform', min_days: 3, max_days: 5 } });
    for (const mt of ['seir', 'sir', 'sepir']) {
      ic.setModelType(mt);
      const m = st.sim.infection_model;
      out[mt] = { visible: blocks(),
                  E: [m.exposed_duration.min_days, m.exposed_duration.max_days],
                  P: [m.presymptomatic_duration.min_days, m.presymptomatic_duration.max_days],
                  I: [m.infectious_duration.min_days, m.infectious_duration.max_days],
                  sent: st.buildInfectionModel(m).model_type };
    }
    // 저장된 설정이 sir인데 P>0이 박혀 있어도(손편집) 정규화 경로가 0으로 맞춘다.
    const hand = st.buildInfectionModel({ model_type: 'sir',
      presymptomatic_duration: { kind: 'uniform', min_days: 3, max_days: 3 } });
    out.hand = [hand.presymptomatic_duration.max_days, hand.exposed_duration.max_days];
    out.bogus = st.buildInfectionModel({ model_type: 'xyz' }).model_type;
    // 기본 SEPIR(P = 0일)에서 P 묶음은 "건너뜀"으로 표시돼야 한다 — 지속을 늘리면 해제.
    st.sim.infection_model = st.buildInfectionModel({ enabled: true });
    ic.setModelType('sepir');
    const skipped = () => Object.fromEntries(els['sim-inf-stages'].children
                            .map(g => [g.dataset.status, g.dataset.skipped === '1']));
    out.skipDefault = skipped();
    out.skipDefaultNote = els['sim-inf-stages'].children.find(g => g.dataset.status === 'P').innerHTML.includes('건너뜁니다');
    st.sim.infection_model.presymptomatic_duration = { kind: 'uniform', min_days: 1, max_days: 2 };
    ic.setModelType('sepir');
    out.skipWithP = skipped();
    ic.setModelType('sir');
    out.skipSir = skipped();
    // Python labels.normalize_symptom_stages 와 같은 결과인지(파리티)
    out.stages = st.normalizeSymptomStages([
      { status: 'I', symptom_text: 'i1' }, { id: 'old', min_minutes: 0, max_minutes: 60, symptom_text: '옛' },
      { status: 'E', symptom_text: 'e1' }, { status: 'I', symptom_text: 'i2' }, { status: 'R', symptom_text: 'x' }]);
    console.log(JSON.stringify(out));
    """

    def _run(self):
        import subprocess
        root = Path(__file__).resolve().parent.parent.as_uri()   # file:// — Windows 경로(C:\…)는 Node ESM 이 거부
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", f"const ROOT = {json.dumps(root)};\n" + self.SCRIPT],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_model_type_hides_editors_and_forces_zero_durations(self):
        out = self._run()
        self.assertEqual(out["seir"]["visible"], {"exposed_duration": True,
                                                  "presymptomatic_duration": False,
                                                  "infectious_duration": True})
        self.assertEqual(out["seir"]["P"], [0, 0])
        self.assertEqual(out["seir"]["E"], [2, 4], "SEIR은 E를 건드리지 않는다")
        self.assertEqual(out["sir"]["visible"], {"exposed_duration": False,
                                                 "presymptomatic_duration": False,
                                                 "infectious_duration": True})
        self.assertEqual((out["sir"]["E"], out["sir"]["P"]), ([0, 0], [0, 0]))
        self.assertEqual(out["sir"]["I"], [8, 8])
        # SEPIR로 되돌리면 전부 보이지만, 강제된 0은 복원하지 않는다(강제 설정 없음).
        self.assertEqual(set(out["sepir"]["visible"].values()), {True})
        self.assertEqual(out["sepir"]["P"], [0, 0])
        self.assertEqual([out[m]["sent"] for m in ("seir", "sir", "sepir")], ["seir", "sir", "sepir"])
        self.assertEqual(out["hand"], [0, 0])
        self.assertEqual(out["bogus"], "sepir")

    def test_symptom_group_note_flags_zero_length_status_even_in_sepir(self):
        out = self._run()
        self.assertEqual(out["skipDefault"], {"E": False, "P": True, "I": False})
        self.assertTrue(out["skipDefaultNote"])
        self.assertEqual(out["skipWithP"], {"E": False, "P": False, "I": False})
        self.assertEqual(out["skipSir"], {"E": True, "P": True, "I": False})

    def test_js_symptom_normalization_matches_python(self):
        from ABM.export.labels import normalize_symptom_stages
        raw = [{"status": "I", "symptom_text": "i1"},
               {"id": "old", "min_minutes": 0, "max_minutes": 60, "symptom_text": "옛"},
               {"status": "E", "symptom_text": "e1"}, {"status": "I", "symptom_text": "i2"},
               {"status": "R", "symptom_text": "x"}]
        self.assertEqual(self._run()["stages"], normalize_symptom_stages(raw))


class RoleTypeAgentTests(unittest.TestCase):
    """역할형 에이전트(AgentConfig.role_type) — 관찰 대상(주역)이 아니라 역할만 수행.

    소외 재투입·가용 전원 강제 호출·디렉터 감지에서 빠지고 move_to가 무시된다. 직접 지목·
    예약 이벤트로 턴을 받는 것은 일반 에이전트와 같다. 기본값 False면 기존 동작 그대로.
    """

    GRAPH = [{"name": "대기실", "connects_to": ["진료실"]},
             {"name": "진료실", "connects_to": ["대기실"]}]

    def _sim(self, tmp, *, keys=("a", "b", "d"), role=("d",), script=None, locations=None,
             graph=None, initial=None, system_agent=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in keys}
        llm = _ScriptedLLM(script or {k: [{"content": "...", "target": "self"}] for k in keys})
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=llm, time_per_wave=10, initial_agents=initial,
            agent_locations=locations, location_graph=graph,
            role_type_agents=set(role), system_agent=system_agent,
        )
        emitted = []
        sim._emit = lambda t, d: emitted.append((t, d))
        return sim, llm, emitted

    # ── 1. 소외 재투입 ─────────────────────────────────────────────────────────

    def test_role_type_is_never_starved(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp)
            starved, since = sim._starved_agents(50, 0, 0, 3)
            self.assertEqual(starved, ["a", "b"])
            self.assertNotIn("d", since)
            plain, _, _ = self._sim(tmp, role=())
            self.assertEqual(plain._starved_agents(50, 0, 0, 3)[0], ["a", "b", "d"])  # 회귀

    # ── 2. 가용 전원 강제 호출 ─────────────────────────────────────────────────

    def test_empty_wave_fallback_skips_role_type_unless_everyone_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp)
            self.assertEqual(sim._empty_wave_fallback(3, 0), {"a": [], "b": []})
            only, _, _ = self._sim(tmp, keys=("d", "e"), role=("d", "e"))
            self.assertEqual(only._empty_wave_fallback(3, 0), {"d": [], "e": []})   # 폴백
            plain, _, _ = self._sim(tmp, role=())
            self.assertEqual(plain._empty_wave_fallback(3, 0), {"a": [], "b": [], "d": []})

    def test_first_all_silent_reinject_skips_role_type(self):
        # 전원 침묵 1회째 "가용 전원 재투입"(run 루프)도 같은 후보 규칙을 쓴다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, _ = self._sim(tmp, initial=["a", "b", "d"])
            sim.run("a", max_waves=2, step_delay=0)     # W0: a 독백 → 전원 침묵 #1 → W1
            self.assertEqual(llm.calls.get("b"), 1)
            self.assertNotIn("d", llm.calls)

    # ── 3. 디렉터 ─────────────────────────────────────────────────────────────

    def test_director_never_sees_or_targets_role_type(self):
        from unittest import mock
        captured = {}

        def fake(**kw):
            captured.update(kw)
            return {"interventions": [{"targets": ["all"], "message": "종이 울린다"},
                                      {"targets": ["d"], "message": "의사 선생님?"}],
                    "director_memo": "", "reason": "t"}

        with tempfile.TemporaryDirectory() as tmp:
            sim, _, emitted = self._sim(
                tmp, graph=self.GRAPH,
                locations={"a": "대기실", "b": "진료실", "d": "진료실"},
                system_agent={"enabled": True, "intervention_interval": 1,
                              "silence_threshold": 1, "display_name": "내레이터"})
            sim._last_spoke_wave = {}
            sim.shared_log = [{"speaker": "d", "content": "다음 분", "action_note": ""}] * 5
            with mock.patch("ABM.system_agent.run_system_agent", side_effect=fake):
                wave = sim._run_system_agent(10, {})
        self.assertEqual(set(captured["active_agents"]), {"a", "b"})
        self.assertEqual(sorted(captured["silent_agents"]), ["a", "b"])
        # b는 역할형 d와 같은 방이라 고립이 아니다 — 고립 판정에서 역할형도 "대화 상대"로
        # 인정된다(목록에서 빠지는 건 역할형 자신뿐). a만 혼자라 고립.
        self.assertEqual(captured["isolated_agents"], ["a"])
        self.assertNotIn("d", captured["repetition_info"])
        self.assertNotIn("d", wave)
        ivs = [d for t, d in emitted if t == "system_intervention"]
        self.assertEqual([iv["targets"] for iv in ivs], [["a", "b"]])   # "d" 지목 개입은 버려짐
        self.assertEqual(ivs[0]["target_label"], "전체")

    # ── 4. 이동 무시 ──────────────────────────────────────────────────────────

    def test_role_type_move_to_is_always_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            for move in ("대기실", "a", "진료실", "없는 곳", "  대기실  "):
                with self.subTest(move=move):
                    sim, _, _ = self._sim(tmp, graph=self.GRAPH,
                                          locations={"a": "대기실", "b": "대기실", "d": "진료실"})
                    sim._apply_move_intents({"d": {"success": True, "move_to": move}}, 1)
                    sim._update_meeting_paths({})
                    self.assertEqual(sim._agent_location["d"], "진료실")
                    self.assertNotIn("d", sim._meeting_intent)
                    self.assertFalse(sim._agent_path.get("d"))
                    self.assertNotIn("d", sim._journey)
            # 회귀: 일반 에이전트는 그대로 이동 의도가 해석된다.
            plain, _, _ = self._sim(tmp, role=(), graph=self.GRAPH,
                                    locations={"a": "대기실", "b": "대기실", "d": "진료실"})
            plain._apply_move_intents({"d": {"success": True, "move_to": "대기실"}}, 1)
            self.assertTrue(plain._agent_path.get("d"))

    def test_role_type_prompt_says_fixed_place_instead_of_move_instructions(self):
        from ABM.prompt_contract import verify_contract
        with tempfile.TemporaryDirectory() as tmp:
            for graph in (self.GRAPH, None):
                with self.subTest(graph=bool(graph)):
                    locs = {"a": "대기실", "b": "대기실", "d": "진료실"} if graph else None
                    sim, _, _ = self._sim(tmp, graph=graph, locations=locs)
                    doc = sim.agents["d"].get_system_message(["a"])["content"]
                    pat = sim.agents["a"].get_system_message(["d"])["content"]
                    self.assertIn("항상 null로 두세요. 당신은 지금 있는 장소에 고정되어", doc)
                    self.assertNotIn("만나러 갈 사람의 ID", doc)
                    self.assertNotIn("이동할 위치 이름", doc)
                    self.assertIn('"move_to"', doc)           # 스키마 키는 유지(파서 호환)
                    self.assertNotIn("고정되어", pat)          # 일반 에이전트는 그대로
                    if graph:
                        self.assertIn("[고정된 자리]", doc)
                        self.assertNotIn("[고정된 자리]", pat)
                        self.assertIn("만나러 갈 사람의 ID", pat)
                        self.assertEqual(verify_contract(doc, has_location_graph=True), [])
                    else:
                        self.assertNotIn("[고정된 자리]", doc)

    # ── 5. 직접 지목·예약 이벤트는 정상 ────────────────────────────────────────

    DOCTOR_SCRIPT = {
        # a와 b가 계속 서로 이야기하고, a의 6번째 턴에서야 의사(d)를 부른다.
        "a": [{"content": "b야", "target": "b"}] * 5 + [{"content": "선생님!", "target": "d"}]
             + [{"content": "b야", "target": "b"}],
        "b": [{"content": "응 a야", "target": "a"}],
        "d": [{"content": "어디가 불편하세요?", "target": "a", "move_to": "대기실"}],
    }

    def test_role_type_stays_quiet_until_directly_targeted(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, emitted = self._sim(tmp, script=self.DOCTOR_SCRIPT)
            sim.run("a", max_waves=14, step_delay=0, starvation_waves=2)
            reinjected = [x for t, d in emitted if t == "starvation_reinject" for x in d["agents"]]
            self.assertNotIn("d", reinjected)
            self.assertEqual(llm.calls.get("d"), 1, "지목받은 한 번만 턴을 받는다")
            d_lines = [e for e in sim.shared_log if e.get("speaker") == "d"]
            self.assertEqual([e["content"] for e in d_lines], ["어디가 불편하세요?"])
            a_target_wave = next(e["wave"] for e in sim.shared_log
                                 if e.get("speaker") == "a" and e.get("content") == "선생님!")
            self.assertEqual(d_lines[0]["wave"], a_target_wave + 1)

    def test_same_scenario_without_role_type_starves_d_back_in(self):
        # 회귀 기준선: 역할형이 아니면 d도 소외 재투입으로 억지로 불려 나온다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, emitted = self._sim(tmp, role=(), script=self.DOCTOR_SCRIPT)
            sim.run("a", max_waves=14, step_delay=0, starvation_waves=2)
            reinjected = [x for t, d in emitted if t == "starvation_reinject" for x in d["agents"]]
            self.assertIn("d", reinjected)
            self.assertGreater(llm.calls.get("d", 0), 1)

    def test_role_type_enters_via_scheduled_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, _ = self._sim(tmp, initial=["a", "b"], script=self.DOCTOR_SCRIPT)
            sim.run("a", max_waves=4, step_delay=0, starvation_waves=99, events=[
                {"wave": 2, "type": "agent_enter", "agent": "d", "message": "의사가 출근했다."}])
            self.assertIn("d", sim.active_agents)
            self.assertGreaterEqual(llm.calls.get("d", 0), 1)

    # ── 7. 전원 잠금 판정은 역할형을 뺀 주역 기준 (QA 회귀: cfd0dc9 무력화) ─────────

    def _sleep_run(self, tmp, role):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        keys = ("a", "b", "d") if role else ("a", "b")
        script = {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"},
                        {"content": "음냐...", "target": "self", "enter_state": "sleep"}],
                  "b": [{"content": "나도 잔다.", "target": "self", "enter_state": "sleep"},
                        {"content": "쿨쿨...", "target": "self", "enter_state": "sleep"}],
                  "d": [{"content": "(차트를 본다)", "target": "self"}]}
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in keys}
        llm = _ScriptedLLM({k: script[k] for k in keys})
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            time_mode="variable",
            time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}],
            state_categories=[{"id": "sleep", "label": "수면", "min_minutes": 400, "max_minutes": 400}],
            role_type_agents={"d"} if role else set(),
        )
        jumps = []
        sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" and d.get("mode") == "idle" else None)
        sim.run("a", max_waves=4, step_delay=0.0, resume_wave={"a": [], "b": []})
        return sim, llm, jumps

    def test_all_protagonists_asleep_jumps_to_clear_time_even_with_role_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_sim, base_llm, base_jumps = self._sleep_run(tmp, role=False)
            sim, llm, jumps = self._sleep_run(tmp, role=True)
        self.assertTrue(base_jumps)
        self.assertEqual(base_jumps[0]["reason"], "전원 상태(수면·이동 등) 해제 대기")
        # 늘 깨어 있는 역할형 d가 있어도 주역(a·b) 전원 수면이면 똑같이 해제 시각으로 한 번에.
        self.assertEqual([(j["reason"], j["minutes"]) for j in jumps],
                         [(j["reason"], j["minutes"]) for j in base_jumps])
        # 60/120/180분 조각으로 흐르며 같은 주역이 매 wave 깨어나 잠꼬대하지 않는다.
        self.assertEqual(llm.calls, base_llm.calls)
        self.assertNotIn("d", llm.calls)

    # ── 8. 공유 배경은 역할형에게 가지 않는다 (step._background_for) ───────────────

    BG = "[배경] 테스트"

    def test_role_type_turn_messages_have_no_shared_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, _ = self._sim(tmp, script={
                "a": [{"content": "선생님!", "target": "d"}, {"content": "...", "target": "self"}],
                "b": [{"content": "...", "target": "self"}],
                "d": [{"content": "어디가 불편하세요?", "target": "a"}],
            })
            seen: dict[str, list] = {}
            real = sim._llm

            def spy(messages, **kw):
                sys_text = messages[0]["content"]
                who = next(k for k in ("a", "b", "d") if f"너는 {k}다." in sys_text)
                seen.setdefault(who, []).append(messages)
                return real(messages, **kw)

            sim._llm = spy
            sim._agent_llm = {}
            sim.run("a", max_waves=3, step_delay=0, starvation_waves=99)
        self.assertIn("d", seen)
        for msgs in seen["d"]:
            self.assertFalse(any(self.BG in (m.get("content") or "") for m in msgs), msgs)
        for msgs in seen["a"]:                         # 회귀 — 일반 에이전트는 그대로
            self.assertEqual(msgs[1]["content"], self.BG)

    def test_background_helper_feeds_compression_and_language_fix_paths(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp)
            self.assertEqual(sim._background_for("d"), [])
            self.assertEqual(sim._background_for("a"), sim.background_log)

            # 기억 압축 판정(_maybe_compress)의 토큰 추정에 넘어가는 배경
            sim._db, sim._sim_id = object(), "run-x"
            got = {}
            for key in ("a", "d"):
                agent = sim.agents[key]
                agent.memory = [{"role": "user", "content": "x"}] * 5
                with mock.patch.object(agent, "estimate_context_tokens",
                                       side_effect=lambda bg, *a, **k: got.__setitem__(key, bg) or 0):
                    sim._maybe_compress(agent, key, 0, 0, [])
            self.assertEqual(got["d"], [])
            self.assertEqual(got["a"], sim.background_log)

            # 언어 교정 재시도(_retry_language_fix)가 다시 조립하는 메시지의 배경
            sim._llm = lambda msgs, **kw: (json.dumps({"content": "괜찮아요", "target": "self"}), "", {})
            sim._agent_llm = {}
            for key in ("a", "d"):
                agent = sim.agents[key]
                real_build = agent.build_messages
                with mock.patch.object(agent, "build_messages",
                                       side_effect=lambda bg, *a, **k: (got.__setitem__(f"fix-{key}", bg),
                                                                        real_build(bg, *a, **k))[1]):
                    sim._retry_language_fix(agent, key, [], None, "漢字")
            self.assertEqual(got["fix-d"], [])
            self.assertEqual(got["fix-a"], sim.background_log)

    def test_interview_also_omits_background_for_role_type(self):
        from backend.api.simulation.interview import build_interview_messages
        from backend.api.simulation.schemas import SimStartConfig
        cfg = SimStartConfig(
            agents=[{"name": "a", "system_prompt": "너는 a다."},
                    {"name": "d", "system_prompt": "너는 d다.", "role_type": True}],
            background="이 집은 3층이다.", start_agent="a",
        )

        class _DB:
            def get_full_memory(self, run_id, key): return {}
            def get_agent_snapshots(self, run_id): return {}

        for key, expect in (("a", True), ("d", False)):
            msgs = build_interview_messages("run-x", key, "요즘 어때요?", "memory_only", cfg, _DB())
            has_bg = any("이 집은 3층이다." in (m.get("content") or "") for m in msgs)
            self.assertEqual(has_bg, expect, key)

    # ── 6. 배선·스키마·프론트 계약 ──────────────────────────────────────────────

    def test_schema_default_and_all_three_assembly_paths_pass_role_type(self):
        from backend.api.simulation.schemas import AgentConfig
        self.assertFalse(AgentConfig(name="a", system_prompt="x").role_type)
        self.assertTrue(AgentConfig(name="a", system_prompt="x", role_type=True).role_type)
        root = Path(__file__).resolve().parent.parent
        for rel in ("ABM/simulation/headless.py", "backend/api/simulation/runtime/load.py",
                    "backend/api/simulation/runtime/resume.py"):
            with self.subTest(path=rel):
                src = (root / rel).read_text(encoding="utf-8")
                self.assertIn("role_type_agents={a.name for a in cfg.agents if a.role_type}", src)

    def test_headless_run_honours_role_type(self):
        from ABM.simulation.headless import run_config
        from backend.api.simulation.schemas import SimStartConfig
        cfg = SimStartConfig(
            agents=[{"name": "a", "system_prompt": "너는 a다."},
                    {"name": "b", "system_prompt": "너는 b다."},
                    {"name": "d", "system_prompt": "너는 d다.", "role_type": True}],
            background="테스트", start_agent="a", max_waves=3, step_delay=0, time_per_wave=10,
        )
        holder = {}
        with tempfile.TemporaryDirectory() as tmp:
            run_config(cfg, llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}]
                                              for k in ("a", "b", "d")}),
                       log_dir=tmp, on_sim_ready=lambda s: holder.setdefault("sim", s))
        self.assertEqual(holder["sim"]._role_type_agents, {"d"})

    def test_frontend_editor_and_loader_carry_role_type(self):
        root = Path(__file__).resolve().parent.parent / "frontend" / "js" / "sim"
        agents_js = (root / "settings" / "agents.js").read_text(encoding="utf-8")
        self.assertIn("sim-acrd-role-cb", agents_js)
        self.assertIn("sim.agents[idx].role_type = e.target.checked", agents_js)
        self.assertIn("소외 재투입·전원 침묵 호출·디렉터 감지 대상에서 빠지며 이동도 하지 않습니다", agents_js)
        self.assertIn("role_type:          a.role_type === true",
                      (root / "scenarios.js").read_text(encoding="utf-8"))
        # buildSimConfig 는 에이전트 객체를 스프레드한다 — role_type 이 그대로 실린다.
        self.assertIn("(s.agents || []).map(a => ({ ...a,", (root / "config.js").read_text(encoding="utf-8"))


class BringAlongTests(unittest.TestCase):
    """동행(bring_along) — 같은 자리의 사람을 데리고 함께 이동 (meeting._apply_bring_along,
    runner._move_one_hop, status._expire_agent_states).

    실측 버그: 엄마가 아픈 아이를 병원에 데려가려 했지만 아이는 move_to 추격으로 따라가다
    엄마가 진료를 마치고 돌아올 때까지 못 따라잡았는데, 서사는 아이가 병원에 있는 것처럼
    흘렀다. 동행은 대상에게 따로 경로를 주지 않고 리더의 hop 을 같은 wave·같은 이동
    시간으로 그대로 밟게 한다.
    """

    # 집(거실·안방) ↔ 병원(대기실·진료실). 거실→대기실이 zone 경계(이동 시간).
    GRAPH = [
        {"name": "거실",   "connects_to": ["안방", "대기실"], "zone": "집"},
        {"name": "안방",   "connects_to": ["거실"],           "zone": "집"},
        {"name": "대기실", "connects_to": ["거실", "진료실"], "zone": "병원"},
        {"name": "진료실", "connects_to": ["대기실"],         "zone": "병원"},
    ]
    SLEEP = [{"id": "sleep", "label": "수면", "min_minutes": 600, "max_minutes": 600}]

    def _sim(self, tmp, script, locations, *, role=(), travel=(20, 40)):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        llm = _ScriptedLLM(script)
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            agent_locations=locations, location_graph=self.GRAPH,
            time_mode="variable",
            time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 5, "max_minutes": 5}],
            state_categories=self.SLEEP,
            zone_travel_min_minutes=travel[0], zone_travel_max_minutes=travel[1],
            role_type_agents=set(role),
        )
        ev = []
        sim._emit = lambda t, d: ev.append((t, d))
        return sim, llm, ev

    @staticmethod
    def _moves(ev, key):
        return [(d["wave"], d["from"], d["to"]) for t, d in ev if t == "agent_move" and d["agent"] == key]

    MOM = {"content": "병원 가자.", "target": "self", "move_to": "진료실", "bring_along": ["z"]}
    IDLE = {"content": "...", "target": "self"}

    def test_independent_move_wins_regardless_of_agent_order(self):
        for leader, child in [("a", "z"), ("z", "a")]:
            for already_escorted in (False, True):
                with self.subTest(leader=leader, existing=already_escorted), tempfile.TemporaryDirectory() as tmp:
                    sim, _, ev = self._sim(
                        tmp, {leader: [dict(self.MOM, bring_along=[child]), self.IDLE],
                              child: [dict(self.IDLE, move_to="안방"), self.IDLE]},
                        {leader: "거실", child: "거실"}, travel=(0, 0),
                    )
                    if already_escorted:
                        sim._escort_of[child] = leader
                    sim.run(leader, max_waves=2, step_delay=0,
                            resume_wave={leader: [], child: []}, starvation_waves=99)
                    self.assertEqual(sim._agent_location[child], "안방")
                    self.assertEqual(sim._agent_location[leader], "진료실")
                    self.assertEqual(self._moves(ev, child), [(0, "거실", "안방")])
                    self.assertEqual(sim._escort_of, {})

    def test_sleeping_companion_is_not_auto_called_on_arrival(self):
        for child in ("a", "z"):
            with self.subTest(child=child), tempfile.TemporaryDirectory() as tmp:
                sim, llm, _ = self._sim(
                    tmp, {"m": [dict(self.MOM, bring_along=[child]), self.IDLE], child: [self.IDLE]},
                    {"m": "거실", child: "거실"}, travel=(20, 20),
                )
                sim._enter_state(child, 0, minutes=600, state="sleep")
                sim.run("m", max_waves=3, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
                self.assertNotIn(child, llm.calls)
                self.assertEqual(sim._agent_status[child]["until_elapsed"], 600)
                self.assertEqual(sim._agent_status[child]["state"], "sleep")
                self.assertEqual(sim._agent_location[child], "진료실")

    def test_arrival_sleep_restoration_preserves_explicit_calls(self):
        for event in (False, True):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                sim, llm, _ = self._sim(
                    tmp, {"m": [self.IDLE], "a": [self.IDLE]},
                    {"m": "대기실", "a": "대기실"}, travel=(20, 20),
                )
                sim._enter_state("a", 0, minutes=20, state="traveling",
                                 resume_status={"state": "sleep", "until_elapsed": 600})
                sim._elapsed_minutes = 20
                incoming = [] if event else [{"speaker": "m", "content": "일어나.", "action_note": ""}]
                events = [{"wave": 0, "type": "system_message", "targets": ["a"], "content": "알람"}] if event else []
                sim.run("m", max_waves=1, step_delay=0, resume_wave={"a": incoming}, events=events)
                self.assertEqual(llm.calls.get("a"), 1)

    def test_snapshot_resume_keeps_companion_on_remaining_route(self):
        for paused in (False, True):
            with self.subTest(paused=paused), tempfile.TemporaryDirectory() as tmp:
                sim, _, _ = self._sim(tmp, {"m": [self.MOM, self.IDLE], "z": [self.IDLE]},
                                      {"m": "거실", "z": "거실"}, travel=(20, 20))
                sim._enter_state("z", 0, minutes=600, state="sleep")
                sim.run("m", max_waves=1, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
                if paused:
                    sim._agent_path.pop("m", None)
                    sim._journey["m"].update(status="paused", paused_at="대기실")
                snapshot = json.loads(json.dumps(sim.export_agent_state()))
                elapsed = sim._current_elapsed_minutes(sim.completed_waves)
                resumed, llm, ev = self._sim(
                    tmp, {"m": [dict(self.IDLE, move_to="진료실") if paused else self.IDLE, self.IDLE],
                          "z": [self.IDLE]}, {"m": "거실", "z": "거실"}, travel=(20, 20),
                )
                resumed._elapsed_minutes = elapsed
                resumed.restore_agent_state(snapshot)
                self.assertEqual(resumed._escort_of, {"z": "m"})
                resumed.run("m", max_waves=3, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
                self.assertEqual(resumed._agent_location, {"m": "진료실", "z": "진료실"})
                self.assertEqual(self._moves(ev, "m"), self._moves(ev, "z"))
                self.assertNotIn("z", llm.calls)
                self.assertEqual(resumed._agent_status["z"]["until_elapsed"], 600)

    def test_snapshot_rejects_invalid_escort_relationships(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp, {k: [self.IDLE] for k in ("m", "z", "d")},
                                  {"m": "거실", "z": "거실", "d": "거실"}, role=("d",))
            for leader in (None, "missing", "z", "d"):
                snapshot = sim.export_agent_state()
                snapshot["z"]["escort_leader"] = leader
                sim.restore_agent_state(snapshot)
                self.assertEqual(sim._escort_of, {})
            snapshot = sim.export_agent_state()
            snapshot["m"]["escort_leader"] = "z"
            snapshot["z"]["escort_leader"] = "m"
            sim.restore_agent_state(snapshot)
            self.assertEqual(sim._escort_of, {})

    # ── 1. zone 경계를 넘어 같은 wave 에 함께 도착 + 잠금 유지 + 씬 알림 ─────────────

    def test_escort_crosses_zone_with_sleeping_child_and_arrives_same_wave(self):
        import random
        random.seed(7)
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, ev = self._sim(
                tmp,
                {"m": [self.MOM, self.IDLE], "z": [self.IDLE], "p": [self.IDLE], "q": [self.IDLE]},
                {"m": "거실", "z": "거실", "p": "거실", "q": "진료실"},
            )
            sim._enter_state("z", 0, minutes=600, state="sleep")   # 아이는 자는 중
            sim.run("m", max_waves=8, step_delay=0, resume_wave={"m": []}, starvation_waves=99)

        self.assertEqual(self._moves(ev, "z"), self._moves(ev, "m"),
                         "동행은 리더와 같은 hop 을 같은 wave 에 밟는다")
        self.assertEqual([(a, b) for _, a, b in self._moves(ev, "m")],
                         [("거실", "대기실"), ("대기실", "진료실")])
        self.assertEqual(sim._agent_location["z"], "진료실")
        # zone 경계 이동 시간이 같다(각자 뽑으면 20~40분 중 달라질 수 있다).
        trav = {d["agent"]: d["minutes"] for t, d in ev
                if t == "agent_status_change" and d["action"] == "enter" and d["state"] == "traveling"}
        self.assertEqual(trav["z"], trav["m"])
        # 잠금은 풀리지도 연장되지도 않는다 — 원래 until_elapsed(600) 그대로 복원.
        st = sim._agent_status.get("z")
        self.assertEqual((st["state"], st["until_elapsed"]), ("sleep", 600))
        self.assertNotIn("z", llm.calls, "잠든 채 옮겨졌으니 턴을 받지 않는다")
        # 씬 알림: 출발지 사람(p)은 둘의 이탈을, 도착지(진료실) 사람(q)은 둘의 도착을 받는다.
        p_mem = " ".join(m["content"] for m in sim.agents["p"].memory)
        q_mem = " ".join(m["content"] for m in sim.agents["q"].memory)
        self.assertEqual(p_mem.count("자리를 떠났다"), 2)
        self.assertEqual(q_mem.count("나타났다") + q_mem.count("도착했다"), 2)
        self.assertEqual([d.get("escorted_by") for t, d in ev
                          if t == "agent_move" and d["agent"] == "z"], ["m", "m"])

    # ── 2. 같은 장소가 아니면 조용히 무시 ─────────────────────────────────────────

    def test_target_in_another_room_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(
                tmp,
                {"m": [dict(self.MOM, bring_along=["p"]), self.IDLE], "p": [self.IDLE]},
                {"m": "거실", "p": "안방"},
            )
            sim.run("m", max_waves=6, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
        self.assertEqual(sim._agent_location["p"], "안방")
        self.assertEqual(self._moves(ev, "p"), [])
        self.assertEqual(sim._agent_location["m"], "진료실")
        self.assertEqual(sim._escort_of, {})

    # ── 3. 여러 명 ────────────────────────────────────────────────────────────

    def test_multiple_companions_all_move_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(
                tmp,
                {"m": [dict(self.MOM, bring_along=["z", "y", "z"]), self.IDLE],
                 "z": [self.IDLE], "y": [self.IDLE]},
                {"m": "거실", "z": "거실", "y": "거실"},
            )
            sim.run("m", max_waves=6, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
        for k in ("z", "y"):
            self.assertEqual(self._moves(ev, k), self._moves(ev, "m"), k)
            self.assertEqual(sim._agent_location[k], "진료실")

    # ── 4. move_to 없으면 무효과 / 기존 move_to 회귀 ─────────────────────────────

    def test_bring_along_without_move_to_does_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(
                tmp,
                {"m": [{"content": "가자.", "target": "self", "bring_along": ["z"]}, self.IDLE],
                 "z": [self.IDLE]},
                {"m": "거실", "z": "거실"},
            )
            sim.run("m", max_waves=3, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
        self.assertEqual((sim._agent_location["m"], sim._agent_location["z"]), ("거실", "거실"))
        self.assertEqual([t for t, _ in ev if t == "agent_move"], [])
        self.assertEqual(sim._escort_of, {})

    def test_plain_move_to_is_unchanged(self):
        import random
        with tempfile.TemporaryDirectory() as tmp:
            random.seed(3)
            sim, _, ev = self._sim(
                tmp, {"m": [dict(self.MOM, bring_along=None), self.IDLE], "z": [self.IDLE]},
                {"m": "거실", "z": "거실"},
            )
            sim.run("m", max_waves=6, step_delay=0, resume_wave={"m": []}, starvation_waves=99)
        self.assertEqual(sim._agent_location["z"], "거실")
        self.assertEqual(self._moves(ev, "z"), [])
        self.assertEqual([(a, b) for _, a, b in self._moves(ev, "m")],
                         [("거실", "대기실"), ("대기실", "진료실")])

    # ── 5. 역할형 ─────────────────────────────────────────────────────────────

    def test_role_type_can_neither_be_brought_nor_bring(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(
                tmp,
                {"m": [dict(self.MOM, bring_along=["d"]), self.IDLE],
                 "d": [dict(self.MOM, bring_along=["z"])], "z": [self.IDLE]},
                {"m": "거실", "d": "거실", "z": "거실"},
                role=("d",),
            )
            sim.run("m", max_waves=6, step_delay=0, resume_wave={"m": [], "d": []},
                    starvation_waves=99)
        self.assertEqual(sim._agent_location["d"], "거실")     # 역할형은 데려갈 수 없다
        self.assertEqual(sim._agent_location["z"], "거실")     # 역할형이 데려가려 해도 무효과
        self.assertEqual(self._moves(ev, "d") + self._moves(ev, "z"), [])
        self.assertEqual(sim._agent_location["m"], "진료실")

    # ── 6. 해석 단위 ──────────────────────────────────────────────────────────

    def test_resolution_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(
                tmp, {"m": [self.IDLE], "z": [self.IDLE], "p": [self.IDLE], "d": [self.IDLE]},
                {"m": "거실", "z": "거실", "p": "안방", "d": "거실"}, role=("d",),
            )
            self.assertEqual(sim._resolve_bring_target("m", "z"), "z")
            self.assertEqual(sim._resolve_bring_target("m", " z "), "z")
            self.assertIsNone(sim._resolve_bring_target("m", "p"))        # 다른 방
            self.assertIsNone(sim._resolve_bring_target("m", "d"))        # 역할형
            self.assertIsNone(sim._resolve_bring_target("m", "m"))        # 자기 자신
            self.assertIsNone(sim._resolve_bring_target("m", "없는사람"))
            self.assertIsNone(sim._resolve_bring_target("m", 3))
            sim._enter_state("z", 0, minutes=30, state="busy")           # 잠금이어도 된다
            self.assertEqual(sim._resolve_bring_target("m", "z"), "z")
            sim._enter_state("z", 0, minutes=30, state="traveling")      # 이동 중이면 안 된다
            self.assertIsNone(sim._resolve_bring_target("m", "z"))

    def test_parser_normalizes_bring_along(self):
        from ABM.parser import parse_json_extras
        f = lambda v: parse_json_extras(json.dumps({"content": "x", "bring_along": v}))["bring_along"]
        self.assertEqual(f(["z", " y ", "z", "", 3]), ["z", "y"])
        self.assertEqual(f("z, y"), ["z", "y"])
        self.assertIsNone(f(None))
        self.assertIsNone(f([]))
        self.assertIsNone(parse_json_extras('{"content": "x"}')["bring_along"])

    # ── 7. 출력 계약 ──────────────────────────────────────────────────────────

    def test_output_contract_advertises_bring_along_only_where_it_works(self):
        from ABM.prompt_contract import build_engine_contract, build_output_contract
        with_graph = build_output_contract(["z"], [], has_location_graph=True)
        self.assertIn('"bring_along": null,', with_graph)
        self.assertIn("- bring_along: 지금 나와 **같은 자리**에 있는 사람을", with_graph)
        no_graph = build_output_contract(["z"], [], has_location_graph=False)
        self.assertNotIn("bring_along", no_graph)
        fixed = build_output_contract(["z"], [], has_location_graph=True, fixed_place=True)
        self.assertNotIn("bring_along", fixed)
        self.assertNotIn("<BRING_ALONG_LINE>", with_graph + no_graph + fixed)
        # 계약 미리보기(POST /contract-preview)가 쓰는 단일 진입점에도 그대로 실린다.
        preview = build_engine_contract(extra_fields=[], available_targets=["z"],
                                        location_graph={"거실": ["안방"], "안방": ["거실"]})
        self.assertIn('"bring_along"', preview)
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp, {"m": [self.IDLE], "d": [self.IDLE]},
                                  {"m": "거실", "d": "거실"}, role=("d",))
            self.assertIn('"bring_along"', sim.agents["m"].get_system_message(["d"])["content"])
            self.assertNotIn("bring_along", sim.agents["d"].get_system_message(["m"])["content"])


class FixedClockContinuityTests(unittest.TestCase):
    """fixed 시간 모드의 시계가 run 경계를 넘어 연속되는지 (m4).

    증상이었던 버그: `_current_elapsed_minutes`의 fixed 분기가 `wave*time_per_wave`
    만 계산해서, `/continue`·`/resume`이 wave를 0으로 되돌리면 에이전트가 보는
    `[현재 시각]`이 시나리오 시작 시각으로 되감겼다("1차 run 종료 시 월 14:00 →
    재개 첫 wave 월 09:00"). 감염 경과만 rebase/restore 보정으로 이어지고 시계는
    되감기는 비대칭이 남았다.

    불변식: `_elapsed_minutes`는 **두 모드 모두** '이전 run들의 누적 경과'를 담고,
    `_current_elapsed_minutes(w)`는 '누적 + 이번 run의 wave 경과'를 돌려준다.
    """

    STAGES = InfectionTimeModelTests.STAGES

    def _sim(self, tmp, *, time_mode="fixed", time_per_wave=30, elapsed_init=0,
             infection=None, start_time="09:00"):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}] for k in ("a", "b")}),
            time_per_wave=time_per_wave, time_mode=time_mode,
            elapsed_minutes_init=elapsed_init,
            sim_start_time=start_time,
            infection_model=infection,
        )
        sim._emit = lambda t, d: None
        return sim

    @staticmethod
    def _infection_model():
        return {
            "enabled":                  True,
            "disease_name":             "테스트열",
            "beta":                     0.0,
            "symptom_stages":           [dict(s) for s in InfectionTimeModelTests.STAGES],
            "immune_after_recovery":    True,
        }

    @staticmethod
    def _clock(sim, wave):
        """에이전트 프롬프트에 실제로 주입되는 '[현재 시각: ...]' 문자열."""
        return sim._format_time_str(
            sim._sim_start_minutes + sim._current_elapsed_minutes(wave)
        )

    # ── 1. /continue 후 프롬프트 시계가 연속된다 ─────────────────────────────────

    def test_fixed_continue_keeps_clock_moving_forward(self):
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30)
            sim.completed_waves = 2                       # 2 wave × 30분 = 60분
            self.assertEqual(sim._current_elapsed_minutes(), 60)

            fold_elapsed_and_reset_waves(sim)             # = /continue 준비 단계

            self.assertEqual(sim.completed_waves, 0)
            # 되감기지 않는다: 재개 첫 wave가 곧 60분 지점.
            self.assertEqual(sim._current_elapsed_minutes(0), 60)
            self.assertEqual(sim._current_elapsed_minutes(1), 90)
            self.assertEqual(sim._current_elapsed_minutes(2), 120)

    def test_fixed_continue_clock_string_does_not_rewind(self):
        # 회귀 전 증상 그대로: 09:00 시작 + 10 wave × 30분 = 14:00 → 재개 첫 wave가
        # 09:00으로 돌아가면 안 된다.
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30, start_time="09:00")
            sim.completed_waves = 10
            end_of_run = self._clock(sim, 10)
            self.assertIn("오후 2시", end_of_run)

            fold_elapsed_and_reset_waves(sim)

            self.assertEqual(self._clock(sim, 0), end_of_run)
            self.assertNotIn("오전 9시", self._clock(sim, 0))
            self.assertIn("오후 2시 30분", self._clock(sim, 1))

    def test_repeated_continues_keep_accumulating(self):
        # 여러 번 이어서 실행해도 누적이 계속 쌓인다(한 번만 접히는 게 아니다).
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30)
            for _ in range(3):
                sim.completed_waves = 4                   # 매 run 120분
                fold_elapsed_and_reset_waves(sim)
            self.assertEqual(sim._elapsed_minutes, 360)
            self.assertEqual(sim._current_elapsed_minutes(0), 360)

    # ── 2. /resume·/load 직렬화 왕복 후에도 연속 ─────────────────────────────────

    def test_fixed_resume_roundtrip_restores_total_elapsed(self):
        # finalize_run이 DB에 넣는 값 = 총 경과. /resume·/load는 그 값을
        # elapsed_minutes_init으로 새 Simulation을 만든다.
        from backend.api.simulation.runner import _total_elapsed_minutes

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30)
            sim.completed_waves = 7                       # 210분

            persisted = _total_elapsed_minutes(sim)
            self.assertEqual(persisted, 210)              # raw _elapsed_minutes(0)이 아니다

            fresh = self._sim(tmp, time_per_wave=30, elapsed_init=persisted)
            self.assertEqual(fresh._current_elapsed_minutes(0), 210)
            self.assertEqual(fresh._current_elapsed_minutes(3), 300)
            self.assertEqual(self._clock(fresh, 0), self._clock(sim, 7))

    def test_persisted_elapsed_survives_continue_then_resume(self):
        # /continue로 이어 돌린 뒤 저장해도 총계가 두 run을 모두 포함한다.
        from backend.api.simulation.runner import (
            _total_elapsed_minutes, fold_elapsed_and_reset_waves,
        )

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=30)
            sim.completed_waves = 4                       # 1차 run 120분
            fold_elapsed_and_reset_waves(sim)
            sim.completed_waves = 6                       # 2차 run 180분

            self.assertEqual(_total_elapsed_minutes(sim), 300)

    def test_total_elapsed_falls_back_for_legacy_sim_objects(self):
        # 헬퍼가 없는 목/구버전 객체에서도 finalize_run이 터지지 않는다.
        from backend.api.simulation.runner import _total_elapsed_minutes

        class _Legacy:
            _elapsed_minutes = 42

        self.assertEqual(_total_elapsed_minutes(_Legacy()), 42)
        self.assertIsNone(_total_elapsed_minutes(object()))

    # ── 3. 감염 경과 연속 + rebase가 no-op이 됨 ─────────────────────────────────

    def test_fixed_continue_keeps_infection_elapsed_and_rebase_is_noop(self):
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._infection_model())
            sim._set_infected("a", 0, "event")
            # 60분에 I 진입, I 480분 → 300분 지점이 I 진행률 50%(두 번째 문구).
            InfectionTimeModelTests._pin(sim, "a", e=60, i=480)
            sim._apply_infection_wave(0)                  # wave 0 끝 = 60분 — E→I
            sim.completed_waves = 5                       # 300분 = I 후반
            anchor_before = sim._agent_infection["a"]["infected_at_minutes"]

            fold_elapsed_and_reset_waves(sim)

            # 경과를 먼저 접었으므로 rebase는 앵커를 건드리지 않는다(no-op).
            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"],
                             anchor_before)
            # 그래도 증상 문구는 되감기지 않는다 — '지금'이 연속이기 때문.
            self.assertEqual(
                InfectionTimeModelTests._symptom(sim, "a", 0), "온몸이 불덩이다.",
            )
            self.assertEqual(sim._current_elapsed_minutes(0), 300)

    def test_rebase_defends_when_the_fold_is_skipped(self):
        # 접기를 빠뜨린 재개 경로가 생기면 rebase가 앵커를 과거로 옮겨 증상 단계
        # 되감김을 흡수한다 — no-op이 '아무 일도 안 하는 죽은 코드'가 아니라는 근거.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._infection_model())
            sim._set_infected("a", 0, "event")
            # 60분에 I 진입, I 480분 → 300분 지점이 I 진행률 50%(두 번째 문구).
            InfectionTimeModelTests._pin(sim, "a", e=60, i=480)
            sim._apply_infection_wave(0)                  # wave 0 끝 = 60분 — E→I
            sim.completed_waves = 5

            before = sim._current_elapsed_minutes(sim.completed_waves)
            sim.completed_waves = 0                       # 접기 없이 리셋(회귀 시뮬)
            sim.rebase_infection_anchors(now=before)

            self.assertEqual(sim._agent_infection["a"]["infected_at_minutes"], -300)
            self.assertEqual(
                InfectionTimeModelTests._symptom(sim, "a", 0), "온몸이 불덩이다.",
            )

    def test_fixed_resume_keeps_infection_elapsed(self):
        from backend.api.simulation.runner import _total_elapsed_minutes

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60, infection=self._infection_model())
            sim._set_infected("a", 0, "event")
            # 60분에 I 진입, I 480분 → 300분 지점이 I 진행률 50%(두 번째 문구).
            InfectionTimeModelTests._pin(sim, "a", e=60, i=480)
            sim._apply_infection_wave(0)                  # wave 0 끝 = 60분 — E→I
            sim.completed_waves = 5                       # 300분 = I 후반

            state     = sim.export_agent_state()
            persisted = _total_elapsed_minutes(sim)
            self.assertEqual(state["a"]["infection"]["elapsed_minutes_since_infection"], 300)

            fresh = self._sim(tmp, time_per_wave=60, infection=self._infection_model(),
                              elapsed_init=persisted)
            fresh.restore_agent_state(state)

            # 앵커가 '음수 시간'이 아니라 실제 감염 시점(0분)으로 복원된다.
            self.assertEqual(fresh._agent_infection["a"]["infected_at_minutes"], 0)
            self.assertEqual(
                InfectionTimeModelTests._symptom(fresh, "a", 0), "온몸이 불덩이다.",
            )
            # 시계와 병의 진행이 같은 원점을 쓴다.
            self.assertEqual(self._clock(fresh, 0), self._clock(sim, 5))

    # ── 4. 목표 기간: 기존 동작 유지 + 재개 시 '이번 run 이후' 기준 ────────────────

    def test_target_duration_is_per_run_in_fixed_mode(self):
        # 이전 run에서 이미 600분이 지났어도, 이번 run은 목표 60분만큼 더 돈다.
        sim, end = TargetDurationTests()._run(
            time_per_wave=30, target=60, max_waves=20, elapsed_init=600,
        )
        self.assertEqual(end["end_reason"], "target_duration")
        self.assertEqual(sim.completed_waves, 2)          # elapsed_init 없을 때와 동일
        self.assertEqual(sim._current_elapsed_minutes(), 660)

    def test_target_duration_fixed_baseline_unchanged(self):
        # elapsed_init=0인 기존 경로의 결과는 그대로.
        sim, end = TargetDurationTests()._run(time_per_wave=30, target=60, max_waves=20)
        self.assertEqual(sim.completed_waves, 2)
        self.assertEqual(end["end_reason"], "target_duration")

    # ── 5. variable / 시간 개념 꺼짐 모드는 무변경 ────────────────────────────────

    def test_variable_mode_is_unaffected_by_the_fold(self):
        from backend.api.simulation.runner import (
            _total_elapsed_minutes, fold_elapsed_and_reset_waves,
        )

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_mode="variable", time_per_wave=0)
            sim._elapsed_minutes = 400
            sim.completed_waves  = 5

            self.assertEqual(_total_elapsed_minutes(sim), 400)   # wave와 무관
            fold_elapsed_and_reset_waves(sim)
            self.assertEqual(sim._elapsed_minutes, 400)          # 접기는 no-op
            self.assertEqual(sim._current_elapsed_minutes(9), 400)

    def test_variable_mode_target_duration_unchanged(self):
        sim, end = TargetDurationTests()._run(
            time_mode="variable", target=20, max_waves=20,
            category="meal_or_brief", elapsed_init=500,
        )
        self.assertEqual(end["end_reason"], "target_duration")
        self.assertGreaterEqual(sim._elapsed_minutes - 500, 20)

    def test_time_disabled_mode_stays_frozen_at_zero(self):
        from backend.api.simulation.runner import (
            _total_elapsed_minutes, fold_elapsed_and_reset_waves,
        )

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=0)         # fixed + tpw=0 = 시간 없음
            sim.completed_waves = 50

            self.assertEqual(sim._current_elapsed_minutes(50), 0)
            self.assertEqual(_total_elapsed_minutes(sim), 0)
            fold_elapsed_and_reset_waves(sim)
            self.assertEqual(sim._elapsed_minutes, 0)
            self.assertEqual(sim._current_elapsed_minutes(50), 0)

    def test_time_disabled_mode_still_ignores_target_duration(self):
        sim, end = TargetDurationTests()._run(time_per_wave=0, target=10, max_waves=3)
        self.assertEqual(sim.completed_waves, 3)
        self.assertEqual(end["end_reason"], "max_waves")


class CumulativeWaveTests(unittest.TestCase):
    """`/continue`·`/resume` 후 wave 번호가 이어지도록 하는 wave 카운터 2개 분리.

    - `run()` 루프 = per-run 0-based `run_wave` → 시간/감염/목표기간 계산 전용(무변경).
    - `self._wave_base` = 이 run 이전까지 누적 wave(fresh /start는 0).
    - emit·영속화 라벨 = `disp_wave = _wave_base + run_wave`.
    - `self.completed_waves`는 per-run 유지, `cumulative_waves`가 누적 리포팅용.
    """

    def _sim(self, tmp, *, wave_base_init=0, time_per_wave=30, elapsed_init=0,
             infection=None, keys=("a", "b"), locations=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({k: [{"content": "...", "target": "self"}] for k in keys}),
            time_per_wave=time_per_wave, time_mode="fixed",
            elapsed_minutes_init=elapsed_init,
            wave_base_init=wave_base_init,
            agent_locations=locations,
            infection_model=infection,
        )
        sim._emitted = []
        sim._emit = lambda t, d: sim._emitted.append((t, d))
        return sim

    @staticmethod
    def _infection_model(**over):
        model = {
            "enabled":                  True,
            "disease_name":             "테스트열",
            "beta":                     1000.0,  # 사실상 확실히 전염되도록 크게
            "symptom_stages":           [],
            "immune_after_recovery":    True,
        }
        model.update(over)
        return model

    # ── 1. run()이 emit하는 wave가 누적값 ──────────────────────────────────────

    def test_run_emits_cumulative_wave_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, wave_base_init=10)
            sim.run("a", max_waves=3, step_delay=0.0)

            wave_starts = [d["wave"] for t, d in sim._emitted if t == "wave_start"]
            self.assertEqual(wave_starts, [10, 11, 12])
            # per-run 카운터는 그대로 3.
            self.assertEqual(sim.completed_waves, 3)
            self.assertEqual(sim.cumulative_waves, 13)

    def test_fresh_start_is_unchanged_by_the_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, wave_base_init=0)
            sim.run("a", max_waves=3, step_delay=0.0)

            wave_starts = [d["wave"] for t, d in sim._emitted if t == "wave_start"]
            self.assertEqual(wave_starts, [0, 1, 2])
            self.assertEqual(sim._wave_base, 0)
            self.assertEqual(sim.cumulative_waves, 3)

    def test_turn_complete_and_log_use_cumulative_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, wave_base_init=7)
            sim.run("a", max_waves=2, step_delay=0.0)

            tc_waves = {d["wave"] for t, d in sim._emitted if t == "turn_complete"}
            self.assertTrue(tc_waves <= {7, 8})
            self.assertIn(7, tc_waves)
            # shared_log 엔트리도 누적 wave로 저장된다(요약 구간 계산이 이 값에 의존).
            log_waves = {e["wave"] for e in sim.shared_log if isinstance(e.get("wave"), int)}
            self.assertTrue(log_waves <= {7, 8})

    # ── 2. 시각/경과 계산은 _wave_base와 무관 ─────────────────────────────────

    def test_current_elapsed_minutes_is_independent_of_wave_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            base0 = self._sim(tmp, wave_base_init=0, time_per_wave=30)
            base5 = self._sim(tmp, wave_base_init=5, time_per_wave=30)
            for w in (0, 1, 3, 10):
                self.assertEqual(
                    base0._current_elapsed_minutes(w),
                    base5._current_elapsed_minutes(w),
                    f"wave_base가 시각 계산에 샜다 (wave={w})",
                )
            base5.completed_waves = 4
            self.assertEqual(base5._current_elapsed_minutes(), 120)   # 4 * 30, base 무관

    def test_target_duration_baseline_ignores_wave_base(self):
        # 이전 run에서 누적 wave가 600이어도 이번 run은 목표 60분만큼만 더 돈다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, wave_base_init=600, time_per_wave=30)
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=20, step_delay=0.0,
                    target_duration_minutes=60)
            end = [d for t, d in emitted if t == "simulation_end"][-1]
            self.assertEqual(end["end_reason"], "target_duration")
            self.assertEqual(sim.completed_waves, 2)          # (1+1)*30 = 60
            wave_starts = [d["wave"] for t, d in emitted if t == "wave_start"]
            self.assertEqual(wave_starts, [600, 601])

    # ── 3. 감염 이벤트 라벨은 disp_wave, 경과 계산은 run_wave ────────────────────

    def test_infection_update_event_uses_disp_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60,
                            infection=self._infection_model(),
                            locations={"a": "매장", "b": "매장"})
            sim._set_infected("a", 0, "event")
            sim._agent_infection["a"]["infectious_at_minutes"] = 0  # 즉시 감염성(I) 고정
            sim._apply_infection_wave(0)   # wave 0 시작에 E(비전파) — 끝에 a E→I
            sim._emitted.clear()

            # run_wave=1 (wave 끝 = 경과 120분), disp_wave=42 (표시 라벨)
            sim._apply_infection_wave(1, 42)

            updates = [d for t, d in sim._emitted if t == "infection_update"]
            b_update = next(d for d in updates if d["agent"] == "b")
            self.assertEqual(b_update["wave"], 42)                    # 라벨 = disp_wave
            self.assertEqual(b_update["elapsed_minutes"], 120)       # 시간 = run_wave 기준
            self.assertEqual(sim._agent_infection["b"]["infected_at_minutes"], 120)

    def test_apply_infection_wave_disp_defaults_to_run_wave(self):
        # disp_wave 생략 시 run_wave를 라벨로 재사용(단위 테스트 하위 호환).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, time_per_wave=60,
                            infection=self._infection_model(),
                            locations={"a": "매장", "b": "매장"})
            sim._set_infected("a", 0, "event")
            sim._agent_infection["a"]["infectious_at_minutes"] = 0  # 즉시 감염성(I) 고정
            sim._apply_infection_wave(0)   # wave 0 시작에 E(비전파) — 끝에 a E→I
            sim._emitted.clear()
            sim._apply_infection_wave(3)
            b_update = next(d for t, d in sim._emitted
                            if t == "infection_update" and d["agent"] == "b")
            self.assertEqual(b_update["wave"], 3)

    # ── 5. DB: start_wave 컬럼 라운드트립 ─────────────────────────────────────

    def test_create_run_persists_start_wave(self):
        from ABM.db import SimDB

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            try:
                db.create_run("r1", "scn", "시나리오", "{}", start_wave=7)
                db.create_run("r2", "scn", "시나리오", "{}")   # 기본값 0

                self.assertEqual(db.get_run("r1")["start_wave"], 7)
                self.assertEqual(db.get_run("r2")["start_wave"], 0)
                runs = {r["run_id"]: r for r in db.get_runs("scn")}
                self.assertEqual(runs["r1"]["start_wave"], 7)
            finally:
                conn = getattr(db._local, "conn", None)
                if conn is not None:
                    conn.close()


class ResumeContinueWaveBaseTests(unittest.TestCase):
    """PART 2 — 백엔드 글루: /resume·/continue 가 누적 wave base 를 엔진에 전달.

    - `/resume`: `create_run(start_wave=이전 start_wave + total_waves)` +
      `Simulation(wave_base_init=...)` + 응답에 `start_wave`.
    - `fold_elapsed_and_reset_waves`: `completed_waves` 리셋 직전 `_wave_base` 누적.
    - `/resume` 이 `starvation_waves` 를 `run()` 까지 전달 (유실 시 기본값으로 회귀).
    """

    def tearDown(self):
        s = sim_runtime._sim
        s["status"]      = "idle"
        s["thread"]      = None
        s["sim_obj"]     = None
        s["event_queue"] = None
        s["stop_event"]  = None

    # ── fold_elapsed_and_reset_waves ─────────────────────────────────────────

    def test_fold_accumulates_wave_base_and_resets_completed(self):
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        class _Sim:
            def __init__(self):
                self.completed_waves  = 4
                self._wave_base       = 10
                self._elapsed_minutes = 0
                self.rebased_now      = "unset"
            def _current_elapsed_minutes(self, w=0):
                return self._elapsed_minutes
            def rebase_infection_anchors(self, now=None):
                self.rebased_now = now

        sim = _Sim()
        fold_elapsed_and_reset_waves(sim)
        self.assertEqual(sim._wave_base, 14)          # 10 + 4
        self.assertEqual(sim.completed_waves, 0)

        # 여러 번 이어서 실행해도 계속 누적된다.
        sim.completed_waves = 6
        fold_elapsed_and_reset_waves(sim)
        self.assertEqual(sim._wave_base, 20)          # 14 + 6
        self.assertEqual(sim.completed_waves, 0)

    def test_fold_defaults_wave_base_to_zero_when_absent(self):
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        class _Sim:
            completed_waves  = 3
            _elapsed_minutes = 0
            def _current_elapsed_minutes(self, w=0):
                return 0
            def rebase_infection_anchors(self, now=None):
                pass

        sim = _Sim()
        fold_elapsed_and_reset_waves(sim)
        self.assertEqual(sim._wave_base, 3)
        self.assertEqual(sim.completed_waves, 0)

    # ── /resume 엔드포인트 (의존성 stub) ──────────────────────────────────────

    def _run_resume(self, run_row, *, snapshots=None, states=None, req=None):
        """stub 의존성으로 resume_simulation 을 돌리고 (응답, 기록된 호출)을 반환."""
        from unittest import mock
        import ABM.agent as abm_agent
        import ABM.simulation as abm_simulation
        import ABM.db as abm_db
        import ABM.memory_compressor as abm_mc
        from backend.api.simulation.runtime import resume as resume_mod

        calls = {"create_run": None, "run": None, "sim_kwargs": None, "emitted": []}

        class FakeAgent:
            def __init__(self, *a, **k):
                self.memory = []
                self._memory_block = None

        class FakeSim:
            def __init__(self, *a, **k):
                calls["sim_kwargs"] = k
                self.agents         = {}
                self.background_log = []
                self.shared_log     = []
                self.edges          = []
                self.completed_waves = 0
                self._pending_wave  = None
                self.active_agents  = set()
                # 재개된 위치 — agent_positions_sync 가 이 값을 그대로 실어 보내는지
                # 검증하는 테스트용(LoadResumeLocationSyncTests 참고).
                self._agent_location = {"a": "부엌"}
            def restore_agent_state(self, s):        pass
            def export_agent_state(self):            return {}
            def _current_elapsed_minutes(self, w=0): return 0
            def _emit(self, t, d):
                calls["emitted"].append((t, d))
            def run(self, *a, **k):
                calls["run"] = {"args": a, "kwargs": k}

        class FakeDB:
            def create_run(self, *a, **k):
                calls["create_run"] = {"args": a, "kwargs": k}
            def finish_run(self, *a, **k):           pass
            def save_agent_snapshots(self, *a, **k): pass
            def get_run(self, rid):                  return run_row
            def get_agent_snapshots(self, rid):      return snapshots or {}
            def get_agent_states(self, rid):         return states or {}

        fake_db = FakeDB()
        sim_runtime._sim["status"]      = "idle"
        sim_runtime._sim["event_queue"] = None

        with mock.patch.object(resume_mod, "get_sim_db", lambda: fake_db), \
             mock.patch.object(resume_mod, "_make_llm", lambda *a, **k: None), \
             mock.patch.object(resume_mod, "_make_agent_llm_map", lambda *a, **k: {}), \
             mock.patch.object(abm_agent, "Agent", FakeAgent), \
             mock.patch.object(abm_simulation, "Simulation", FakeSim), \
             mock.patch.object(abm_db, "SimDB", lambda *a, **k: fake_db), \
             mock.patch.object(abm_mc, "build_memory_block", lambda *a, **k: None):
            resp = resume_mod.resume_simulation("prev-run", req)
            t = sim_runtime._sim.get("thread")
            if t is not None:
                t.join(timeout=5)
                self.assertFalse(t.is_alive(), "resume thread hung")
        return resp, calls

    @staticmethod
    def _run_row(cfg: SimStartConfig, *, start_wave=0, total_waves=0):
        return {
            "config_json":        cfg.model_dump_json(),
            "start_wave":         start_wave,
            "total_waves":        total_waves,
            "scenario_id":        "scn",
            "scenario_name":      "시나리오",
            "active_agents_json": None,
            "pending_wave_json":  None,
            "elapsed_minutes":    0,
        }

    def _cfg(self, **over):
        base = dict(agents=[AgentConfig(name="a", system_prompt="너는 a다.")],
                    background="테스트", start_agent="a")
        base.update(over)
        return SimStartConfig(**base)

    def test_resume_passes_cumulative_start_wave_to_create_run(self):
        resp, calls = self._run_resume(
            self._run_row(self._cfg(), start_wave=5, total_waves=8))
        self.assertEqual(calls["create_run"]["kwargs"].get("start_wave"), 13)
        self.assertEqual(calls["sim_kwargs"].get("wave_base_init"), 13)
        self.assertEqual(resp.get("start_wave"), 13)

    def test_resume_response_carries_infection_snapshot(self):
        # /resume 화면도 /load 처럼 감염·면역 뱃지를 즉시 복원한다 — 저장 상태에서 같은 헬퍼로 만든 스냅샷.
        states = {
            "a": {"infection": {"status": "R", "initially_immune": True}},
            "b": {"infection": {"status": "R", "recovered_wave": 3}},
            "c": {"infection": {"status": "I"}},
            "d": {"location": "부엌"},                                   # 감염 상태 없는 옛 스냅샷
        }
        resp, _ = self._run_resume(self._run_row(self._cfg()), states=states)
        self.assertEqual(resp["infection"], {
            "a": {"status": "R", "cause": "initial_immune"},
            "b": {"status": "R", "cause": "recovery"},
            "c": {"status": "I", "cause": "transmission"},
        })
        root = Path(__file__).resolve().parent.parent
        replay = (root / "frontend/js/sim/runs/replay.js").read_text(encoding="utf-8")
        self.assertEqual(replay.count("await restoreInfectionBadges(runId, data.infection);"), 2)   # /load·/resume
        load_src = (root / "backend/api/simulation/runtime/load.py").read_text(encoding="utf-8")
        self.assertIn("infection_badge_snapshot(sim_obj._agent_infection)", load_src)

    # ── 이어서 실행 = 추가 기간 (docs/decisions.md 2026-11-20) ──────────────────

    def test_resume_extends_by_request_not_by_the_original_end(self):
        from backend.api.simulation.schemas import ResumeRequest
        cfg = self._cfg(sim_start_time="05:50", target_duration_minutes=10080,
                        sim_end_day=7, sim_end_time="24:00")
        row = self._run_row(cfg)
        row["elapsed_minutes"] = 9730                                  # 7일차 24:00 에 끝난 실행
        _, calls = self._run_resume(row, req=ResumeRequest(target_duration_minutes=1440))
        kw = calls["run"]["kwargs"]
        # 추가 기간은 상대 기간(닿는 wave 까지)으로 — 원래 목표 기간·종료 시각은 다시 적용하지 않는다.
        self.assertEqual((kw["target_duration_minutes"], kw["end_elapsed_minutes"]), (1440, None))
        _, calls = self._run_resume(row, req=ResumeRequest(sim_end_day=9, sim_end_time="12:00"))
        kw = calls["run"]["kwargs"]
        self.assertEqual((kw["target_duration_minutes"], kw["end_elapsed_minutes"]), (None, 8 * 1440 + 720 - 350))
        _, calls = self._run_resume(row)                                  # 본문 없음 = max_waves 까지
        kw = calls["run"]["kwargs"]
        self.assertEqual((kw["target_duration_minutes"], kw["end_elapsed_minutes"]), (None, None))

    def test_resume_to_original_end_recovers_an_interrupted_run_and_rejects_a_finished_one(self):
        from fastapi import HTTPException
        from backend.api.simulation.schemas import ResumeRequest
        cfg = self._cfg(sim_start_time="05:50", sim_end_day=7, sim_end_time="24:00")
        row = self._run_row(cfg)
        row["elapsed_minutes"] = 4000                                   # 중간에 끊긴 실행
        _, calls = self._run_resume(row, req=ResumeRequest(to_original_end=True))
        self.assertEqual(calls["run"]["kwargs"]["end_elapsed_minutes"], 9730)   # 원래 조건이 종료 시각 → 절대
        dur = self._run_row(self._cfg(target_duration_minutes=10080))
        dur["elapsed_minutes"] = 4000
        _, calls = self._run_resume(dur, req=ResumeRequest(to_original_end=True))
        kw = calls["run"]["kwargs"]                                       # 원래 조건이 기간 → 남은 분(상대)
        self.assertEqual((kw["target_duration_minutes"], kw["end_elapsed_minutes"]), (6080, None))
        row["elapsed_minutes"] = 9730
        sim_runtime._sim["run_sim_id"] = "previous-run"
        with self.assertRaises(HTTPException) as cm:
            self._run_resume(row, req=ResumeRequest(to_original_end=True))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(sim_runtime._sim["status"], "idle")             # 낙관적 상태 전환을 되돌린다
        self.assertIsNone(sim_runtime._sim["run_sim_id"])                 # 거부된 요청의 새 ID 가 남지 않는다(Codex P2)

    def test_extension_fields_allow_only_one_condition(self):
        from pydantic import ValidationError
        from backend.api.simulation.schemas import ResumeRequest, SimContinueConfig
        for bad in ({"target_duration_minutes": 60, "to_original_end": True},
                    {"target_duration_minutes": 60, "sim_end_day": 2, "sim_end_time": "10:00"},
                    {"sim_end_day": 2}, {"sim_end_day": 2, "sim_end_time": "25:00"}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                ResumeRequest(**bad)
        with self.assertRaises(ValidationError):
            SimContinueConfig(start_agent="a", target_duration_minutes=60, to_original_end=True)
        self.assertEqual(SimContinueConfig(start_agent="a", sim_end_day=8, sim_end_time="9:00").sim_end_time, "09:00")

    def test_continue_extends_from_the_current_time(self):
        from unittest import mock
        from fastapi import HTTPException
        from backend.api.simulation.runtime import lifecycle
        from backend.api.simulation.schemas import SimContinueConfig
        got = {}

        class FakeSim:
            _db = None
            _sim_start_minutes = 350
            _elapsed_minutes = 9730
            completed_waves = 0
            _wave_base = 100
            _pending_wave = None
            def _current_elapsed_minutes(self, w=None): return self._elapsed_minutes
            def rebase_infection_anchors(self, now=None): pass
            def run(self, *a, **k): got.update(k)

        def _go(cfg):
            got.clear()
            sim_runtime._sim.update(status="done", sim_obj=FakeSim(), config_json=self._cfg(
                sim_start_time="05:50", sim_end_day=7, sim_end_time="24:00").model_dump_json())
            with mock.patch.object(lifecycle, "finalize_run", lambda *a, **k: None), \
                 mock.patch.object(lifecycle, "swap_event_queue", lambda *a, **k: None):
                lifecycle.continue_simulation(cfg)
                sim_runtime._sim["thread"].join(timeout=5)
            return got

        kw = _go(SimContinueConfig(start_agent="a", target_duration_minutes=1440))
        self.assertEqual((kw["target_duration_minutes"], kw["end_elapsed_minutes"]), (1440, None))
        kw = _go(SimContinueConfig(start_agent="a", sim_end_day=8, sim_end_time="12:00"))
        self.assertEqual(kw["end_elapsed_minutes"], 7 * 1440 + 720 - 350)
        with self.assertRaises(HTTPException) as cm:                     # 원래 종료 시점은 이미 지남
            _go(SimContinueConfig(start_agent="a", to_original_end=True))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(sim_runtime._sim["status"], "done")              # 상태를 바꾸지 않았다

    def test_status_reports_the_running_snapshot_for_the_extend_dialog(self):
        """이어서 실행 창은 편집 중인 설정이 아니라 메모리 실행의 스냅샷을 쓴다(Codex 리뷰 2026-11-20 P2)."""
        from backend.api.simulation.runtime.queries import get_status

        class FakeSim:
            _sim_start_minutes = 350
            def _current_elapsed_minutes(self, w=None): return 4000

        sim_runtime._sim.update(status="stopped", sim_obj=FakeSim(), config_json=self._cfg(
            sim_start_time="05:50", sim_end_day=7, sim_end_time="24:00").model_dump_json())
        st = get_status()
        self.assertEqual((st["elapsed_minutes"], st["sim_start_time"], st["original_end_elapsed"]),
                         (4000, "05:50", 9730))
        sim_runtime._sim["sim_obj"] = None
        st = get_status()
        self.assertEqual((st["elapsed_minutes"], st["sim_start_time"], st["original_end_elapsed"]), (None, None, None))

    def test_resolve_extension(self):
        from ABM.simulation.extend import Extension, ExtensionError, resolve_extension as r
        self.assertEqual(r(100, 350), Extension())
        self.assertEqual(r(9730, 350, add_minutes=1440), Extension(target_minutes=1440))
        self.assertEqual(r(9730, 350, end_day=8, end_time="24:00"), Extension(end_elapsed=11170))
        self.assertEqual(r(4000, 350, to_original_end=True, original=(9730, None)), Extension(end_elapsed=9730))
        self.assertEqual(r(4000, 350, to_original_end=True, original=(None, 10080)), Extension(target_minutes=6080))
        for kw in ({"end_day": 7, "end_time": "24:00"},                   # 이미 지남(= 지금)
                   {"to_original_end": True},
                   {"to_original_end": True, "original": (None, 9000)},  # 기간도 이미 지남
                   {"add_minutes": 10, "to_original_end": True, "original": (9999, None)},
                   {"end_day": 8}):
            with self.subTest(kw=kw), self.assertRaises(ExtensionError):
                r(9730, 350, **kw)

    def test_fixed_mode_added_duration_reaches_the_next_wave_but_end_clock_does_not_overshoot(self):
        """고정 모드: 추가 기간은 닿는 wave 까지, 종료 시각은 넘지 않음(Codex 리뷰 2026-11-20 P1)."""
        import tempfile as _tf
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.simulation.extend import resolve_extension

        def llm(messages, max_tokens=None, **kw):
            return json.dumps({"content": "응.", "target": "all", "move_to": None}), "", {}

        def go(**ext):
            with _tf.TemporaryDirectory() as tmp:
                agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
                sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp, llm=llm,
                                 time_mode="fixed", time_per_wave=30, elapsed_minutes_init=120)
                sim._emit = lambda *a: None
                sim.run("a", max_waves=10, step_delay=0.0, **resolve_extension(120, 540, **ext).run_kwargs())
                return sim._current_elapsed_minutes(sim.completed_waves)

        self.assertEqual(go(add_minutes=10), 150)                          # 10분 추가 → 한 wave(30분)
        self.assertEqual(go(end_day=1, end_time="11:10"), 120)             # 11:10(경과 130) → 넘지 않아 0 wave
        self.assertEqual(go(end_day=1, end_time="11:30"), 150)

    def test_resume_start_wave_defaults_zero_for_legacy_rows(self):
        row = self._run_row(self._cfg(), start_wave=0, total_waves=0)
        row["start_wave"]  = None          # 구버전 row: 컬럼 없음/NULL
        row["total_waves"] = None
        resp, calls = self._run_resume(row)
        self.assertEqual(calls["create_run"]["kwargs"].get("start_wave"), 0)
        self.assertEqual(resp.get("start_wave"), 0)

    def test_resume_forwards_state_categories_and_zone_travel_minutes(self):
        # load.py/resume.py 가 headless.py의 Simulation(...) 인자를 손으로
        # 복제하고 있어, 새 엔진 인자를 빠뜨리면 /start 로는 상태(수면·이동)
        # 기능이 걸리고 /resume 으로 되살린 실행에서만 조용히 꺼진다.
        custom_states = [{"id": "nap", "label": "낮잠", "min_minutes": 20, "max_minutes": 40}]
        resp, calls = self._run_resume(self._run_row(self._cfg(
            state_categories=custom_states,
            zone_travel_min_minutes=7, zone_travel_max_minutes=15,
        )))
        # completion_style 을 생략한 저장 config 는 기본값 "completive"(= 기존
        # "하던 일을 마쳤다" 문구)로 하이드레이트돼 그대로 엔진에 전달된다.
        self.assertEqual(calls["sim_kwargs"].get("state_categories"),
                         [{**custom_states[0], "completion_style": "completive"}])
        self.assertEqual(calls["sim_kwargs"].get("zone_travel_min_minutes"), 7)
        self.assertEqual(calls["sim_kwargs"].get("zone_travel_max_minutes"), 15)

    def test_resume_migrates_legacy_max_silence_waves_from_config_json(self):
        # DB 에 저장된 옛 config_json 은 max_silence_waves 만 갖고 있다.
        row = self._run_row(self._cfg())
        legacy = json.loads(row["config_json"])
        legacy.pop("starvation_waves", None)
        legacy["max_silence_waves"] = 7
        row["config_json"] = json.dumps(legacy)
        resp, calls = self._run_resume(row)
        self.assertEqual(calls["run"]["kwargs"].get("starvation_waves"), 7)

    def test_sim_start_config_migrates_legacy_max_silence_waves(self):
        base = dict(agents=[AgentConfig(name="a", system_prompt="너는 a다.")],
                    background="테스트", start_agent="a")
        self.assertEqual(SimStartConfig(**base).starvation_waves, 3)
        cfg = SimStartConfig(**base, max_silence_waves=5)
        self.assertEqual(cfg.starvation_waves, 5)
        self.assertNotIn("max_silence_waves", cfg.model_dump())
        # 둘 다 있으면 새 이름이 이긴다.
        self.assertEqual(
            SimStartConfig(**base, max_silence_waves=5, starvation_waves=2).starvation_waves, 2)
        # 저장된 옛 0 값으로 로드가 실패하지 않고 1로 clamp.
        self.assertEqual(SimStartConfig(**base, max_silence_waves=0).starvation_waves, 1)

    def test_resume_forwards_starvation_waves_to_run(self):
        resp, calls = self._run_resume(
            self._run_row(self._cfg(starvation_waves=9)))
        self.assertEqual(calls["run"]["kwargs"].get("starvation_waves"), 9)
        self.assertNotIn("max_silence_waves", calls["run"]["kwargs"])
        # 폐기된 플래그는 더 이상 넘기지 않는다.
        self.assertNotIn("early_stop_enabled", calls["run"]["kwargs"])

    def test_resume_emits_agent_positions_sync_before_running(self):
        # 프론트는 /resume 응답만으로는 복원된 위치를 알 수 없다(비동기 스레드라
        # 이 시점엔 아직 구성 전) — SSE로 한 번 더 알려줘야 "이어서 했더니 위치가
        # 리셋된 것처럼 보이는" 문제가 안 생긴다. run() 시작 *전*에 나가야 한다.
        resp, calls = self._run_resume(self._run_row(self._cfg()))
        synced = [d for t, d in calls["emitted"] if t == "agent_positions_sync"]
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0]["locations"], {"a": "부엌"})
        # run() 이 실제로 호출됐다는 것 자체가 emit 실패로 재개가 막히지 않았다는 뜻.
        self.assertIsNotNone(calls["run"])

    def test_resume_survives_sim_object_without_emit_or_location(self):
        # agent_positions_sync 는 UI 동기화용 곁가지다 — sim_obj 가 (구버전/테스트
        # 더블 등의 이유로) _emit 이나 _agent_location 이 없어도 재개 자체가
        # 실패하면 안 된다.
        from unittest import mock
        import ABM.agent as abm_agent
        import ABM.simulation as abm_simulation
        import ABM.db as abm_db
        import ABM.memory_compressor as abm_mc
        from backend.api.simulation.runtime import resume as resume_mod

        calls = {"run": None}

        class FakeAgent:
            def __init__(self, *a, **k):
                self.memory = []
                self._memory_block = None

        class BareFakeSim:
            def __init__(self, *a, **k):
                self.agents          = {}
                self.background_log  = []
                self.shared_log      = []
                self.edges           = []
                self.completed_waves = 0
                self._pending_wave   = None
                self.active_agents   = set()
                # 의도적으로 _emit, _agent_location 을 안 둔다.
            def restore_agent_state(self, s):        pass
            def export_agent_state(self):            return {}
            def _current_elapsed_minutes(self, w=0): return 0
            def run(self, *a, **k):
                calls["run"] = {"args": a, "kwargs": k}

        class FakeDB:
            def create_run(self, *a, **k):           pass
            def finish_run(self, *a, **k):           pass
            def save_agent_snapshots(self, *a, **k): pass
            def get_run(self, rid):                  return self._run_row
            def get_agent_snapshots(self, rid):      return {}
            def get_agent_states(self, rid):         return {}

        fake_db = FakeDB()
        fake_db._run_row = self._run_row(self._cfg())
        sim_runtime._sim["status"]      = "idle"
        sim_runtime._sim["event_queue"] = None

        with mock.patch.object(resume_mod, "get_sim_db", lambda: fake_db), \
             mock.patch.object(resume_mod, "_make_llm", lambda *a, **k: None), \
             mock.patch.object(resume_mod, "_make_agent_llm_map", lambda *a, **k: {}), \
             mock.patch.object(abm_agent, "Agent", FakeAgent), \
             mock.patch.object(abm_simulation, "Simulation", BareFakeSim), \
             mock.patch.object(abm_db, "SimDB", lambda *a, **k: fake_db), \
             mock.patch.object(abm_mc, "build_memory_block", lambda *a, **k: None):
            resume_mod.resume_simulation("prev-run")
            t = sim_runtime._sim.get("thread")
            if t is not None:
                t.join(timeout=5)
                self.assertFalse(t.is_alive(), "resume thread hung")

        self.assertIsNotNone(calls["run"], "누락된 _emit/_agent_location 때문에 재개 자체가 막혔다")

    def test_resume_forwards_the_relationship_map(self):
        # /start 에선 관계 계약이 붙고 /resume 에선 조용히 사라지는 비일관을 막는다.
        cfg = self._cfg(agents=[
            AgentConfig(name="a", system_prompt="너는 a다.",
                        relationships={"b": "아내"}),
            AgentConfig(name="b", system_prompt="너는 b다."),
        ])
        _, calls = self._run_resume(self._run_row(cfg))
        self.assertEqual(calls["sim_kwargs"].get("agent_relationships"),
                         {"a": {"b": "아내"}, "b": {}})


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmpdir.name) / "memory.db"
        conn = get_db()
        init_tables(conn)
        migrate_db(conn)
        now = "2026-05-22T00:00:00"
        conn.execute(
            """INSERT INTO conversations
               (id, title, system_prompt, agent_id, router_mode, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            ("conv-1", "새 대화", "", None, 0, now, now),
        )
        conn.commit()
        conn.close()

        self.old_registry = conversations.get_registry
        self.old_stream_chat = conversations.async_stream_chat
        self.old_extract_keywords = _conv_helpers.async_extract_keywords
        conversations.get_registry = lambda: FakeRegistry()
        _conv_helpers.async_extract_keywords = self._empty_keywords
        conversations.async_stream_chat = self._failing_stream

    async def asyncTearDown(self):
        conversations.get_registry = self.old_registry
        conversations.async_stream_chat = self.old_stream_chat
        _conv_helpers.async_extract_keywords = self.old_extract_keywords
        config.DB_PATH = self.old_db_path
        self.tmpdir.cleanup()

    async def _empty_keywords(self, text):
        return []

    async def _failing_stream(self, *args, **kwargs):
        raise RuntimeError("model down")
        yield

    async def test_user_turn_is_saved_when_llm_stream_fails(self):
        response = await conversations.send_chat(
            "conv-1",
            ChatMessage(content="hello", thinking=False),
        )

        chunks = [chunk async for chunk in response.body_iterator]

        conn = sqlite3.connect(config.DB_PATH)
        rows = conn.execute(
            "SELECT role, content FROM turns WHERE conversation_id=? ORDER BY created_at",
            ("conv-1",),
        ).fetchall()
        conn.close()

        self.assertEqual(rows, [("user", "hello")])
        self.assertTrue(any("event: error" in chunk for chunk in chunks))


    async def _run_chat_capturing_kwargs(self, msg, *, server_level=None, provider=None):
        """send_chat 을 끝까지 돌리고 async_stream_chat 이 받은 kwargs 를 돌려준다."""
        captured = {}

        async def ok_stream(messages, **kwargs):
            captured.update(kwargs)
            yield {"type": "answer", "chunk": "답"}
            yield {"type": "usage", "data": {"prompt_tokens": 3, "completion_tokens": 1,
                                             "answer": "답", "thinking": ""}}

        class LeveledProvider(FakeProvider):
            thinking_level = server_level

        if provider is not None:
            conversations.get_registry = lambda: FakeChatRegistry(provider)
        elif server_level is not None:
            conversations.get_registry = lambda: FakeChatRegistry(LeveledProvider())

        old_stream = conversations.async_stream_chat
        conversations.async_stream_chat = ok_stream
        try:
            response = await conversations.send_chat("conv-1", msg)
            chunks = [chunk async for chunk in response.body_iterator]
        finally:
            conversations.async_stream_chat = old_stream
        return captured, chunks

    async def test_chat_without_level_inherits_server_default(self):
        captured, chunks = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello"), server_level="high"
        )

        self.assertEqual(captured["thinking_level"], "high")
        self.assertTrue(any('"thinking_level": "high"' in c for c in chunks))

    async def test_chat_level_overrides_server_default(self):
        captured, _ = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello", thinking_level="low"), server_level="high"
        )

        self.assertEqual(captured["thinking_level"], "low")

    async def test_chat_can_turn_thinking_off_on_a_thinking_server(self):
        captured, chunks = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello", thinking_level="off"), server_level="medium"
        )

        self.assertEqual(captured["thinking_level"], "off")
        # off 면 max_tokens 상향(MAX_COMPLETION_TOKENS_THINKING)이 일어나지 않아야 한다.
        self.assertEqual(captured["max_tokens"], config.MAX_COMPLETION_TOKENS)
        self.assertTrue(any('"thinking_mode": false' in c for c in chunks))

    async def test_thinking_raises_max_tokens_ceiling(self):
        captured, _ = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello", thinking_level="low")
        )

        self.assertEqual(captured["max_tokens"], config.MAX_COMPLETION_TOKENS_THINKING)

    async def test_openai_reasoning_provider_raises_max_tokens_even_at_off(self):
        # QA m-5: 추론 모델은 off 여도 서버가 reasoning 을 하므로 4096 이면 빈 답이 온다.
        class ReasoningProvider(FakeProvider):
            thinking_level = "off"

            def needs_thinking_headroom(self, thinking_level=None):
                return True

        captured, _ = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello", thinking_level="off"),
            provider=ReasoningProvider(),
        )

        self.assertEqual(captured["thinking_level"], "off")
        self.assertEqual(captured["max_tokens"], config.MAX_COMPLETION_TOKENS_THINKING)

    async def test_classic_provider_at_high_level_still_uses_provider_verdict(self):
        # 일반 OpenAI 모델은 사고가 no-op 이므로 상향하지 않는다.
        class ClassicProvider(FakeProvider):
            thinking_level = "off"

            def needs_thinking_headroom(self, thinking_level=None):
                return False

        captured, _ = await self._run_chat_capturing_kwargs(
            ChatMessage(content="hello", thinking_level="high"),
            provider=ClassicProvider(),
        )

        self.assertEqual(captured["thinking_level"], "high")
        self.assertEqual(captured["max_tokens"], config.MAX_COMPLETION_TOKENS)

    async def test_provider_without_level_attribute_degrades_to_off(self):
        # 구 provider 객체/테스트 더블이 thinking_level 을 갖지 않아도 500 이 나면 안 된다.
        captured, _ = await self._run_chat_capturing_kwargs(ChatMessage(content="hello"))

        self.assertEqual(captured["thinking_level"], "off")

    async def test_web_search_emits_search_event_and_injects_context(self):
        captured = {}

        async def fake_build_query(user_msg, recent_turns):
            captured["recent_turns"] = recent_turns
            return f"q::{user_msg}"

        async def fake_web_search(query):
            captured["query"] = query
            return [
                SearchResult(title="제목1", url="https://example.com/1", snippet="스니펫1"),
                SearchResult(title="제목2", url="https://example.com/2", snippet="스니펫2"),
            ]

        async def ok_stream(messages, **kwargs):
            captured["messages"] = messages
            yield {"type": "answer", "chunk": "답"}
            yield {"type": "usage", "data": {"prompt_tokens": 3, "completion_tokens": 1,
                                             "answer": "답", "thinking": ""}}

        old_build = conversations.async_build_search_query
        old_search = conversations.web_search
        old_stream = conversations.async_stream_chat
        conversations.async_build_search_query = fake_build_query
        conversations.web_search = fake_web_search
        conversations.async_stream_chat = ok_stream
        try:
            response = await conversations.send_chat(
                "conv-1", ChatMessage(content="파이썬 뉴스", web_search=True),
            )
            chunks = [chunk async for chunk in response.body_iterator]
        finally:
            conversations.async_build_search_query = old_build
            conversations.web_search = old_search
            conversations.async_stream_chat = old_stream

        joined = "".join(chunks)
        self.assertIn("event: search", joined)
        self.assertIn("https://example.com/1", joined)
        self.assertEqual(captured["query"], "q::파이썬 뉴스")
        # 시스템 메시지에 검색 컨텍스트가 주입된다
        self.assertIn("제목1", captured["messages"][0]["content"])
        self.assertIn("스니펫2", captured["messages"][0]["content"])

        conn = sqlite3.connect(config.DB_PATH)
        row = conn.execute(
            "SELECT sources_json FROM turns WHERE conversation_id=? AND role='assistant'",
            ("conv-1",),
        ).fetchone()
        conn.close()
        self.assertIn("example.com/1", row[0])

    async def test_no_search_event_when_toggle_off(self):
        async def ok_stream(messages, **kwargs):
            yield {"type": "usage", "data": {"prompt_tokens": 1, "completion_tokens": 1,
                                             "answer": "", "thinking": ""}}

        old_stream = conversations.async_stream_chat
        conversations.async_stream_chat = ok_stream
        try:
            response = await conversations.send_chat(
                "conv-1", ChatMessage(content="hi", web_search=False),
            )
            chunks = [chunk async for chunk in response.body_iterator]
        finally:
            conversations.async_stream_chat = old_stream

        self.assertNotIn("event: search", "".join(chunks))


_DDG_SAMPLE_HTML = """
<html><body>
<div class="results">
  <div class="result results_links results_links_deep web-result">
    <div class="links_main links_deep result__body">
      <h2 class="result__title">
        <a rel="nofollow" class="result__a"
           href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FPython&amp;rut=abc">
          Python (programming language)
        </a>
      </h2>
      <a class="result__snippet"
         href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FPython">
        Python is a <b>high-level</b>, general-purpose programming language.
      </a>
    </div>
  </div>
  <div class="result results_links results_links_deep web-result">
    <div class="links_main links_deep result__body">
      <h2 class="result__title">
        <a rel="nofollow" class="result__a"
           href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.python.org%2F&amp;rut=def">
          Welcome to Python.org
        </a>
      </h2>
      <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.python.org%2F">
        The official home of the Python Programming Language.
      </a>
    </div>
  </div>
  <div class="result results_links results_links_deep web-result">
    <div class="links_main links_deep result__body">
      <h2 class="result__title">
        <a rel="nofollow" class="result__a"
           href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FPython&amp;rut=ghi">
          Python (duplicate)
        </a>
      </h2>
      <a class="result__snippet">A duplicate URL that should be de-duped.</a>
    </div>
  </div>
</div>
</body></html>
"""


class _FakeDDGResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class _FakeDDGClient:
    def __init__(self, text):
        self._text = text
        self.seen = {}

    async def post(self, url, **kwargs):
        self.seen["url"] = url
        self.seen["data"] = kwargs.get("data")
        return _FakeDDGResponse(self._text)

    async def aclose(self):
        return None


class WebSearchContextTests(unittest.TestCase):
    def test_format_empty_returns_empty_string(self):
        self.assertEqual(format_search_context([]), "")

    def test_format_includes_number_title_and_url(self):
        text = format_search_context([
            SearchResult(title="티어리스트", url="https://example.com/a", snippet="요약"),
        ])
        self.assertIn("[1]", text)
        self.assertIn("티어리스트", text)
        self.assertIn("https://example.com/a", text)
        self.assertIn("요약", text)

    def test_build_messages_injects_web_context_into_system(self):
        msgs = build_messages("SYS", [], [{"role": "user", "content": "hi"}],
                              web_context="WEBCTX-MARKER")
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("WEBCTX-MARKER", msgs[0]["content"])

    def test_build_messages_without_web_context_unchanged(self):
        msgs = build_messages("SYS", [], [{"role": "user", "content": "hi"}])
        self.assertEqual(msgs[0]["content"], "SYS")


class DuckDuckGoParserTests(unittest.IsolatedAsyncioTestCase):
    def test_unwrap_redirect_url(self):
        wrapped = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage&rut=x"
        self.assertEqual(_unwrap_ddg_url(wrapped), "https://example.com/page")

    def test_unwrap_passthrough_for_plain_url(self):
        self.assertEqual(_unwrap_ddg_url("https://plain.example/x"),
                         "https://plain.example/x")

    async def test_provider_parses_sample_html_into_results(self):
        provider = DuckDuckGoProvider()
        provider._client = _FakeDDGClient(_DDG_SAMPLE_HTML)

        results = await provider.search("python", k=5)

        self.assertEqual(len(results), 2)  # 3번째는 URL 중복으로 제거
        self.assertIsInstance(results[0], SearchResult)
        self.assertEqual(results[0].title, "Python (programming language)")
        self.assertEqual(results[0].url, "https://en.wikipedia.org/wiki/Python")
        self.assertIn("high-level", results[0].snippet)
        self.assertEqual(results[1].url, "https://www.python.org/")
        self.assertEqual(provider._client.seen["data"], {"q": "python", "kl": "wt-wt"})

    async def test_provider_respects_k_limit(self):
        provider = DuckDuckGoProvider()
        provider._client = _FakeDDGClient(_DDG_SAMPLE_HTML)

        results = await provider.search("python", k=1)

        self.assertEqual(len(results), 1)

    async def test_provider_truncates_snippet(self):
        long_snip = "x" * 5000
        html = _DDG_SAMPLE_HTML.replace(
            "Python is a <b>high-level</b>, general-purpose programming language.",
            long_snip,
        )
        provider = DuckDuckGoProvider()
        provider._client = _FakeDDGClient(html)

        results = await provider.search("python", k=5)

        self.assertLessEqual(len(results[0].snippet), config.WEB_SEARCH_MAX_SNIPPET_CHARS)


class WebSearchServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_search_returns_empty_list_on_provider_error(self):
        class BoomProvider:
            async def search(self, query, k):
                raise RuntimeError("429 blocked")

            async def close(self):
                pass

        old = websearch_service.get_provider
        websearch_service.get_provider = lambda: BoomProvider()
        try:
            result = await websearch_service.web_search("anything")
        finally:
            websearch_service.get_provider = old

        self.assertEqual(result, [])

    async def test_web_search_passes_through_results(self):
        class OkProvider:
            async def search(self, query, k):
                return [SearchResult(title="t", url="https://u", snippet="s")]

            async def close(self):
                pass

        old = websearch_service.get_provider
        websearch_service.get_provider = lambda: OkProvider()
        try:
            result = await websearch_service.web_search("q")
        finally:
            websearch_service.get_provider = old

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].title, "t")


class CapturingStreamClient:
    """stream() 요청 바디를 캡처하는 클라이언트 (한 라운드만 응답)."""

    def __init__(self):
        self.json_body = None

    def stream(self, *args, **kwargs):
        self.json_body = kwargs.get("json")
        payload = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return FakeStreamResponse([f"data: {json.dumps(payload)}", "data: [DONE]"])

    async def aclose(self):
        return None


class ThinkingLevelTranslationTests(unittest.IsolatedAsyncioTestCase):
    """thinking_level(off/low/medium/high) → 프로바이더별 요청 바디 번역표."""

    async def _stream_body(self, provider, **kwargs) -> dict:
        fake = CapturingStreamClient()
        provider._client = fake
        async for _ in provider.stream_chat([{"role": "user", "content": "hi"}], **kwargs):
            pass
        return fake.json_body

    # ── vLLM ─────────────────────────────────────────────────────────
    async def test_vllm_off_omits_chat_template_kwargs(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="off")
        body = await self._stream_body(p)
        self.assertNotIn("chat_template_kwargs", body)

    async def test_vllm_enables_thinking_for_every_non_off_level(self):
        for level in ("low", "medium", "high"):
            with self.subTest(level=level):
                p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level=level)
                body = await self._stream_body(p)
                self.assertEqual(
                    body["chat_template_kwargs"],
                    {"enable_thinking": True, "reasoning_effort": level},
                )

    # ── OpenAI ───────────────────────────────────────────────────────
    def test_openai_reasoning_models_send_reasoning_effort(self):
        # o1-mini / o1-preview 는 reasoning_effort 를 거부하므로 제외
        # (OpenAIReasoningEffortExclusionTests 참고).
        for model in ("gpt-5", "gpt-5.1-mini", "o1", "o3", "o3-mini", "o4-mini"):
            for level in ("low", "medium", "high"):
                with self.subTest(model=model, level=level):
                    p = OpenAIProvider("s", "t", "", model, thinking_level=level)
                    self.assertEqual(p._thinking_body(level), {"reasoning_effort": level})

    def test_openai_classic_models_never_send_reasoning_effort(self):
        # gpt-4o 등 일반 모델은 이 파라미터를 400 으로 거부한다 → level 이 조용한 no-op.
        # (2026-10-12) 판정 우선순위가 수동 > 감지 > 서버 사고 수준 > 이름이라, 서버 사고 수준을 켜 둔 채 한 번도
        # 감지하지 않은 gpt-4o 는 사고형으로 취급된다(그때 400 은 런타임 조정이 흡수). 일반 모델로 보장되는 건
        # 서버 수준이 off 이거나 감지 결과가 "사고형 아님"일 때다.
        for level in ("off", "low", "medium", "high"):
            with self.subTest(level=level):
                p = OpenAIProvider("s", "t", "", "gpt-4o", thinking_level="off")
                self.assertEqual(p._thinking_body(level), {})
                probed = OpenAIProvider("s", "t", "", "gpt-4o", thinking_level="high",
                                        capabilities={"is_reasoning": False})
                self.assertEqual(probed._thinking_body(level), {})

    def test_openai_off_omits_reasoning_effort_even_on_reasoning_models(self):
        # OpenAI 는 reasoning 을 끄는 스위치가 없다. 생략해 서버 기본값에 맡긴다.
        p = OpenAIProvider("s", "t", "", "gpt-5", thinking_level="off")
        self.assertEqual(p._thinking_body("off"), {})

    async def test_openai_stream_body_carries_reasoning_effort(self):
        p = OpenAIProvider("s", "t", "", "gpt-5", thinking_level="high")
        body = await self._stream_body(p)
        self.assertEqual(body["reasoning_effort"], "high")
        # 추론 모델이므로 temperature 는 여전히 생략된다(기존 회귀 가드와 동일 규칙).
        self.assertNotIn("temperature", body)

    # ── Anthropic ────────────────────────────────────────────────────
    def _anthropic_body(self, level, *, max_tokens=config.MAX_COMPLETION_TOKENS_THINKING):
        p = AnthropicProvider("s", "t", "", "claude-x", thinking_level=level)
        return p._build_body(
            [{"role": "user", "content": "hi"}],
            temperature=0.7, max_tokens=max_tokens,
            thinking_level=None, stream=False,
        )

    def test_anthropic_off_has_no_thinking_block(self):
        body = self._anthropic_body("off")
        self.assertNotIn("thinking", body)
        self.assertEqual(body["temperature"], 0.7)

    def test_anthropic_budget_tokens_per_level(self):
        for level, budget in (("low", 2048), ("medium", 8192), ("high", 24576)):
            with self.subTest(level=level):
                body = self._anthropic_body(level)
                self.assertEqual(body["thinking"], {"type": "enabled", "budget_tokens": budget})
                self.assertEqual(config.THINKING_BUDGET_BY_LEVEL[level], budget)

    def test_anthropic_forces_temperature_one_when_thinking(self):
        for level in ("low", "medium", "high"):
            with self.subTest(level=level):
                self.assertEqual(self._anthropic_body(level)["temperature"], 1)

    def test_anthropic_max_tokens_always_exceeds_budget(self):
        # high(24576) 는 MAX_COMPLETION_TOKENS_THINKING(16384) 보다 크므로
        # 상향이 없으면 API 가 400 을 낸다.
        for level in ("low", "medium", "high"):
            for max_tokens in (512, config.MAX_COMPLETION_TOKENS_THINKING):
                with self.subTest(level=level, max_tokens=max_tokens):
                    body = self._anthropic_body(level, max_tokens=max_tokens)
                    self.assertGreater(body["max_tokens"], body["thinking"]["budget_tokens"])

    def test_anthropic_keeps_large_max_tokens_untouched(self):
        body = self._anthropic_body("low", max_tokens=30000)
        self.assertEqual(body["max_tokens"], 30000)

    async def test_anthropic_llm_never_enables_thinking(self):
        # 메모리 키워드 추출·에이전트 라우팅 경로. 서버 기본이 high 여도 꺼져야 한다.
        p = AnthropicProvider("s", "t", "", "claude-x", thinking_level="high")
        fake = FakePostClient({
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 2},
        })
        p._client = fake

        await p.llm("hi", max_tokens=30)

        self.assertNotIn("thinking", fake.kwargs["json"])
        self.assertEqual(fake.kwargs["json"]["max_tokens"], 30)


class ThinkingLevelResolutionTests(unittest.IsolatedAsyncioTestCase):
    """서버 기본값(self.thinking_level) vs 요청별 오버라이드."""

    def test_none_falls_back_to_server_default(self):
        for cls, base in ((VLLMProvider, "http://vllm"), (AnthropicProvider, "")):
            for level in config.THINKING_LEVELS:
                with self.subTest(cls=cls.__name__, level=level):
                    p = cls("s", "t", base, "m", thinking_level=level)
                    self.assertEqual(p._effective_level(None), level)

    def test_explicit_level_overrides_server_default_in_both_directions(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="off")
        self.assertEqual(p._effective_level("high"), "high")

        p2 = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="high")
        self.assertEqual(p2._effective_level("off"), "off")

    def test_unknown_level_degrades_to_off(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="ultra")
        self.assertEqual(p.thinking_level, "off")
        self.assertEqual(p._effective_level("nonsense"), "off")

    def test_thinking_bool_stays_derived_from_level(self):
        for level, expected in (("off", False), ("low", True), ("medium", True), ("high", True)):
            with self.subTest(level=level):
                self.assertIs(VLLMProvider("s", "t", "http://v", "m", thinking_level=level).thinking,
                              expected)

    async def test_simulation_path_inherits_server_default(self):
        # bridge → client.async_chat → provider.chat() 은 level 을 넘기지 않는다.
        # 시뮬레이션에 별도 사고 UI 가 없어도 서버 기본값이 적용되는지 고정.
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="medium")
        fake = FakePostClient({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })
        p._client = fake

        await p.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(
            fake.kwargs["json"]["chat_template_kwargs"],
            {"enable_thinking": True, "reasoning_effort": "medium"},
        )

    async def test_bridge_passes_thinking_level_through(self):
        provider = FakeChatProvider()
        registry = FakeChatRegistry(provider)
        old = llm_client.get_registry
        llm_client.get_registry = lambda: registry
        state.event_loop = asyncio.get_running_loop()
        try:
            chat = bridge.make_sync_chat(timeout=5)
            await asyncio.to_thread(chat, [{"role": "user", "content": "hi"}])
            # 기본은 None = 서버 기본값 상속 (프로바이더가 해석)
            self.assertEqual(provider.seen_thinking_levels, [None])

            chat_high = bridge.make_sync_chat(timeout=5, thinking_level="high")
            await asyncio.to_thread(chat_high, [{"role": "user", "content": "hi"}])
            self.assertEqual(provider.seen_thinking_levels[-1], "high")
        finally:
            llm_client.get_registry = old
            state.event_loop = None


class ThinkingHeadroomTests(unittest.IsolatedAsyncioTestCase):
    """사고가 실린 요청은 max_tokens 를 상향해야 한다 (QA M-1 / m-5)."""

    def _fake_post(self, provider):
        fake = FakePostClient({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })
        provider._client = fake
        return fake

    async def test_short_simulation_call_gets_thinking_headroom(self):
        # ABM 의 classify_wave_time 은 max_tokens=256 으로 chat() 을 부른다.
        # 사고가 상속되면 256 이 전부 reasoning 에 소진돼 continuation 5회 빈 왕복이 된다.
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="medium")
        fake = self._fake_post(p)

        await p.chat([{"role": "user", "content": "hi"}], max_tokens=256)

        self.assertEqual(fake.kwargs["json"]["max_tokens"], config.MAX_COMPLETION_TOKENS_THINKING)

    async def test_off_short_max_tokens_is_also_raised_to_the_generous_budget(self):
        # (2026-10-12) 예전엔 사고가 꺼지면 256 을 그대로 보냈다. 이제 max_tokens 는 상한일 뿐이라 모든 호출이
        # 넉넉한 기본 예산을 받는다(잘려서 이어 붙이기·파싱 실패를 반복하는 쪽이 훨씬 비싸다).
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="off")
        fake = self._fake_post(p)

        await p.chat([{"role": "user", "content": "hi"}], max_tokens=256)

        self.assertEqual(fake.kwargs["json"]["max_tokens"], config.GENEROUS_COMPLETION_TOKENS)

    async def test_headroom_never_lowers_a_larger_budget(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="high")
        fake = self._fake_post(p)

        await p.chat([{"role": "user", "content": "hi"}], max_tokens=32000)

        self.assertEqual(fake.kwargs["json"]["max_tokens"], 32000)

    async def test_stream_chat_also_gets_headroom(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="low")
        fake = CapturingStreamClient()
        p._client = fake

        async for _ in p.stream_chat([{"role": "user", "content": "hi"}], max_tokens=256):
            pass

        self.assertEqual(fake.json_body["max_tokens"], config.MAX_COMPLETION_TOKENS_THINKING)

    def test_openai_reasoning_model_needs_headroom_even_when_off(self):
        # off 여도 OpenAI 는 reasoning 을 끌 수 없다(서버 기본값 medium).
        for model in ("gpt-5", "o1-mini", "o3", "o4-mini"):
            with self.subTest(model=model):
                p = OpenAIProvider("s", "t", "", model, thinking_level="off")
                self.assertTrue(p.needs_thinking_headroom("off"))

    def test_openai_classic_model_never_needs_headroom(self):
        # gpt-4o 는 4단계 전부 no-op 이므로 reasoning 토큰을 쓰지 않는다. (2026-10-12) 서버 사고 수준이 켜져 있어도
        # 감지 결과가 "사고형 아님"이면 일반 모델이다(감지 > 서버 수준).
        p = OpenAIProvider("s", "t", "", "gpt-4o", thinking_level="high", capabilities={"is_reasoning": False})
        for level in config.THINKING_LEVELS:
            with self.subTest(level=level):
                self.assertFalse(p.needs_thinking_headroom(level))

    async def test_openai_reasoning_model_off_still_raises_max_tokens(self):
        p = OpenAIProvider("s", "t", "", "gpt-5", thinking_level="off")
        fake = self._fake_post(p)

        await p.chat([{"role": "user", "content": "hi"}], max_tokens=4096)

        self.assertEqual(
            fake.kwargs["json"]["max_completion_tokens"],
            config.MAX_COMPLETION_TOKENS_THINKING,
        )
        # off 이므로 reasoning_effort 는 여전히 생략된다.
        self.assertNotIn("reasoning_effort", fake.kwargs["json"])

    def test_vllm_headroom_follows_effective_level(self):
        p = VLLMProvider("s", "t", "http://vllm", "m", thinking_level="off")
        self.assertFalse(p.needs_thinking_headroom(None))
        self.assertTrue(p.needs_thinking_headroom("low"))

    def test_anthropic_headroom_follows_effective_level(self):
        p = AnthropicProvider("s", "t", "", "claude-x", thinking_level="high")
        self.assertTrue(p.needs_thinking_headroom(None))
        self.assertFalse(p.needs_thinking_headroom("off"))


class OpenAIReasoningEffortExclusionTests(unittest.TestCase):
    """o1-mini / o1-preview 는 reasoning_effort 를 400 으로 거부한다 (QA m-2)."""

    def test_o1_mini_and_preview_omit_reasoning_effort(self):
        for model in ("o1-mini", "o1-preview", "o1-mini-2024-09-12"):
            for level in ("low", "medium", "high"):
                with self.subTest(model=model, level=level):
                    p = OpenAIProvider("s", "t", "", model, thinking_level=level)
                    self.assertEqual(p._thinking_body(level), {})

    def test_full_o1_still_sends_reasoning_effort(self):
        p = OpenAIProvider("s", "t", "", "o1", thinking_level="high")
        self.assertEqual(p._thinking_body("high"), {"reasoning_effort": "high"})

    def test_excluded_models_still_omit_temperature_and_need_headroom(self):
        # 제외는 _thinking_body 한정 — 다른 두 분기는 그대로여야 한다.
        p = OpenAIProvider("s", "t", "", "o1-mini", thinking_level="high")
        self.assertEqual(p._temperature_body(0.7), {})
        self.assertTrue(p.needs_thinking_headroom("high"))


class _ScriptedHTTP:
    """post/get/stream 을 순서대로 대본대로 돌려주는 가짜 httpx 클라이언트. 응답 = (status, payload|text)."""

    def __init__(self, posts=(), models=None, streams=()):
        self.posts = list(posts)
        self.models = models
        self.streams = list(streams)
        self.sent = []

    @staticmethod
    def _resp(spec, url="http://x/v1/chat/completions"):
        status, body = spec
        req = httpx.Request("POST", url)
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body, request=req)
        return httpx.Response(status, text=str(body), request=req)

    async def post(self, url, **kw):
        self.sent.append(kw.get("json"))
        spec = self.posts.pop(0)
        if isinstance(spec, Exception):
            raise spec
        return self._resp(spec, url)

    async def get(self, url, **kw):
        if self.models is None:
            return httpx.Response(500, text="no", request=httpx.Request("GET", url))
        return httpx.Response(200, json={"data": self.models}, request=httpx.Request("GET", url))

    def stream(self, method, url, **kw):
        self.sent.append(kw.get("json"))
        status, lines = self.streams.pop(0)
        outer = self

        class _S:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *a):
                return False

            def raise_for_status(self_inner):
                if status >= 400:
                    resp = httpx.Response(status, text=lines, request=httpx.Request("POST", url))
                    raise httpx.HTTPStatusError("err", request=resp.request, response=resp)

            async def aiter_lines(self_inner):
                for line in lines:
                    yield line
        return _S()

    async def aclose(self):
        return None


def _ok_chat(content="5", *, reasoning_tokens=0, reasoning_content=None, reasoning=None):
    msg = {"content": content}
    if reasoning_content is not None:
        msg["reasoning_content"] = reasoning_content
    if reasoning is not None:
        msg["reasoning"] = reasoning
    usage = {"prompt_tokens": 5, "completion_tokens": 3}
    if reasoning_tokens:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return (200, {"choices": [{"message": msg, "finish_reason": "stop"}], "usage": usage})


class ServerCapabilityProbeTests(unittest.IsolatedAsyncioTestCase):
    """서버 설정 시 능력 감지(probe_capabilities) · 판정 우선순위 · 생성 예산 (2026-10-12).

    실측: OpenAI 게이트웨이 "gpt-6-astra"(서버 사고 수준 medium)는 이름 목록(gpt-5/o1/o3/o4)에 없어 사고형으로
    취급되지 않았고, 기억 압축이 llm_max_tokens=512 상한에 잘려 JSON 파싱 실패 → 원문 삭제 → 재시도를 수백 번
    반복했다(messages seq 461,597 vs max id 293,955)."""

    def _p(self, cls, model, client, **kw):
        p = cls("s", "t", "http://x" if cls is VLLMProvider else "", model, **kw)
        p._client = client
        return p

    async def test_probe_openai_reasoning_via_usage_reasoning_tokens(self):
        c = _ScriptedHTTP(posts=[_ok_chat(reasoning_tokens=12)], models=[{"id": "gpt-6-astra"}])
        caps = await self._p(OpenAIProvider, "gpt-6-astra", c).probe_capabilities()
        self.assertEqual((caps["is_reasoning"], caps["supports_reasoning_effort"], caps["supports_temperature"],
                          caps["probe_error"]), (True, True, True, ""))
        self.assertEqual(c.sent[0]["reasoning_effort"], "low")
        self.assertEqual(c.sent[0]["temperature"], 0.3)
        self.assertTrue(caps["probed_at"])

    async def test_probe_learns_rejected_params_by_400_retry(self):
        # 일반 모델: reasoning_effort 거부 → 빼고 재시도 → 사고 흔적 없음.
        c = _ScriptedHTTP(posts=[(400, "Unrecognized request argument supplied: reasoning_effort"), _ok_chat()])
        caps = await self._p(OpenAIProvider, "gpt-4o", c).probe_capabilities()
        self.assertEqual((caps["is_reasoning"], caps["supports_reasoning_effort"], caps["supports_temperature"]),
                         (False, False, True))
        self.assertNotIn("reasoning_effort", c.sent[1])
        # 추론 모델: temperature 커스텀 값 거부 → 빼고 재시도.
        c2 = _ScriptedHTTP(posts=[(400, "Unsupported value: 'temperature' does not support 0.3 with this model. "
                                        "Only the default (1) value is supported."), _ok_chat()])
        caps2 = await self._p(OpenAIProvider, "x-reasoner", c2).probe_capabilities()
        self.assertEqual((caps2["is_reasoning"], caps2["supports_temperature"], caps2["supports_reasoning_effort"]),
                         (True, False, True))
        self.assertNotIn("temperature", c2.sent[1])

    async def test_probe_vllm_reasoning_content_think_tag_and_plain(self):
        cases = [(_ok_chat(reasoning_content="생각 중"), True), (_ok_chat(reasoning="r"), True),
                 (_ok_chat(content="<think>음</think>5"), True), (_ok_chat(), False)]
        for resp, expected in cases:
            with self.subTest(expected=expected):
                c = _ScriptedHTTP(posts=[resp], models=[{"id": "qwen", "max_model_len": 32768}])
                caps = await self._p(VLLMProvider, "qwen", c).probe_capabilities()
                self.assertEqual(caps["is_reasoning"], expected)
                self.assertEqual(caps["max_model_len"], 32768)
                self.assertEqual(c.sent[0]["chat_template_kwargs"]["enable_thinking"], True)

    async def test_probe_failure_records_error_and_leaves_unknown(self):
        c = _ScriptedHTTP(posts=[httpx.ConnectError("refused")])
        caps = await self._p(VLLMProvider, "m", c).probe_capabilities()
        self.assertIsNone(caps["is_reasoning"])
        self.assertIn("ConnectError", caps["probe_error"])
        c2 = _ScriptedHTTP(posts=[(401, "bad key")])
        caps2 = await self._p(OpenAIProvider, "m", c2).probe_capabilities()
        self.assertIn("HTTP 401", caps2["probe_error"])

    def test_precedence_override_probe_thinking_level_name(self):
        P = OpenAIProvider
        cases = [
            # (model, server level, capabilities, expected is_reasoning, expected source)
            ("gpt-4o", "off", {"reasoning_override": "on", "is_reasoning": False}, True, "override"),
            ("gpt-5", "high", {"reasoning_override": "off"}, False, "override"),
            ("gpt-5", "high", {"is_reasoning": False}, False, "probe"),
            ("gpt-4o", "off", {"is_reasoning": True}, True, "probe"),
            ("gpt-6-astra", "medium", {}, True, "thinking_level"),       # 실측 서버 — 감지 전에도 즉시 사고형
            ("gpt-5", "off", {}, True, "model_name"),
            ("gpt-4o", "off", {}, False, "none"),
        ]
        for model, level, caps, expected, source in cases:
            with self.subTest(model=model, caps=caps):
                p = P("s", "t", "", model, thinking_level=level, capabilities=caps)
                self.assertEqual((p.is_reasoning(), p.reasoning_source()), (expected, source))

    def test_never_probed_thinking_server_gets_reasoning_params_immediately(self):
        # chatGpt_kisti: provider openai, model gpt-6-astra, thinking medium, 감지 전.
        p = OpenAIProvider("s", "t", "", "gpt-6-astra", thinking_level="medium")
        self.assertEqual(p._thinking_body("medium"), {"reasoning_effort": "medium"})
        # 사고 수준만으로 사고형이 된 경우 temperature 는 미리 빼지 않는다(거부하면 실행 중 400 조정이 뺀다).
        self.assertEqual(p._temperature_body(0.7), {"temperature": 0.7})
        self.assertTrue(p.needs_thinking_headroom(None))
        # 이름 목록·수동 설정으로 사고형이면 미리 뺀다.
        self.assertEqual(OpenAIProvider("s", "t", "", "gpt-5")._temperature_body(0.7), {})
        self.assertEqual(OpenAIProvider("s", "t", "", "gpt-4o", capabilities={"reasoning_override": "on"})
                         ._temperature_body(0.7), {})
        # 감지가 "reasoning_effort 미지원·temperature 지원"이라고 하면 그대로 따른다.
        q = OpenAIProvider("s", "t", "", "gpt-6-astra", thinking_level="medium",
                           capabilities={"is_reasoning": True, "supports_reasoning_effort": False,
                                         "supports_temperature": True})
        self.assertEqual(q._thinking_body("medium"), {})
        self.assertEqual(q._temperature_body(0.7), {"temperature": 0.7})

    async def test_compression_sized_call_is_no_longer_capped_at_512(self):
        c = _ScriptedHTTP(posts=[_ok_chat('{"episodes": []}')])
        p = self._p(OpenAIProvider, "gpt-6-astra", c, thinking_level="medium")
        await p.chat([{"role": "user", "content": "압축해"}], max_tokens=512)
        self.assertEqual(c.sent[0]["max_completion_tokens"], config.GENEROUS_COMPLETION_TOKENS)
        self.assertEqual(c.sent[0]["reasoning_effort"], "medium")
        self.assertIn("temperature", c.sent[0])                       # 사고 수준 폴백은 temperature 를 빼지 않는다

    async def test_budget_is_clamped_to_known_context_length(self):
        c = _ScriptedHTTP(posts=[_ok_chat()])
        p = self._p(VLLMProvider, "m", c, configured_max_len=8192)
        msgs = [{"role": "user", "content": "가" * 4000}]
        await p.chat(msgs, max_tokens=512)
        expected = 8192 - (4000 // 2 + 8) - config.BUDGET_MARGIN_TOKENS
        self.assertEqual(c.sent[0]["max_tokens"], expected)
        # 감지로 알게 된 길이도 같은 클램프에 쓰인다(설정값이 없을 때).
        q = VLLMProvider("s", "t", "http://x", "m", capabilities={"max_model_len": 4096})
        self.assertEqual(q._budget(512, [{"role": "user", "content": "x"}]),
                         4096 - (0 + 8) - config.BUDGET_MARGIN_TOKENS)
        # 거의 꽉 찬 프롬프트 — 하한.
        self.assertEqual(q._budget(512, [{"role": "user", "content": "가" * 20000}]), config.BUDGET_MIN_TOKENS)

    async def test_runtime_400_adapts_without_probing(self):
        # 감지 전 서버가 temperature·출력 상한을 거부해도 조정해 다시 보낸다(인스턴스 안에서만 학습).
        c = _ScriptedHTTP(posts=[
            (400, "Unsupported parameter: 'temperature' is not supported with this model."),
            (400, "max_tokens is too large: 16384. This model supports at most 4096 completion tokens"),
            _ok_chat("ok")])
        p = self._p(OpenAIProvider, "gpt-4o", c)
        out, _ = await p.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "ok")
        self.assertIn("temperature", c.sent[0])
        self.assertNotIn("temperature", c.sent[1])
        self.assertEqual(c.sent[2]["max_completion_tokens"], 4096)

    async def test_stream_context_error_is_actually_retried(self):
        # 예전엔 async with 안의 break 가 재시도 루프까지 끝내 빈 답으로 끝났다.
        ok = [f"data: {json.dumps({'choices': [{'delta': {'content': 'hi'}, 'finish_reason': 'stop'}]})}",
              "data: [DONE]"]
        c = _ScriptedHTTP(streams=[
            (400, "This model's maximum context length is 8192 tokens. However, your prompt contains at least 8000"),
            (200, ok)])
        p = self._p(VLLMProvider, "m", c)
        events = [e async for e in p.stream_chat([{"role": "user", "content": "x"}])]
        self.assertEqual(events[-1]["data"]["answer"], "hi")
        self.assertEqual(c.sent[1]["max_tokens"], 192)


class LLMContextAndOutputLimitTests(unittest.IsolatedAsyncioTestCase):
    """컨텍스트 길이를 모르는 서버에서 16384 예산이 400 을 받아도 오류 문구의 숫자로 허용 출력을 계산해 다시 보낸다
    (QA M3 — 실행 중 길이 조회는 하지 않는다). chat · stream_chat · llm 세 경로, 재시도는 한정."""

    FORMATS = {
        "vllm_new": ("'max_tokens' or 'max_completion_tokens' is too large: 16384. This model's maximum context "
                     "length is 8192 tokens and your request has 120 input tokens (16384 > 8192 - 120).", 8072),
        "vllm_old": ("This model's maximum context length is 8192 tokens. However, you requested 16504 tokens "
                     "(120 in the messages, 16384 in the completion). Please reduce the length.", 8072),
        "prompt_at_least": ("This model's maximum context length is 8192 tokens. However, your prompt contains at "
                            "least 120 input tokens and you requested 16384 output tokens.", 8072),
        "openai_at_most": ("max_completion_tokens is too large: 16384. This model supports at most 4096 completion "
                           "tokens, whereas you provided 16384.", 4096),
        "gateway_le": ("Invalid 'max_tokens': integer above maximum value. Expected a value <= 8192, but got 16384 "
                       "instead.", 8192),
    }

    def _param(self, p):
        return p.MAX_TOKENS_PARAM

    async def test_chat_stream_and_llm_recover_from_each_format(self):
        ok_lines = [f"data: {json.dumps({'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]})}",
                    "data: [DONE]"]
        for name, (msg, allowed) in self.FORMATS.items():
            for cls in (VLLMProvider, OpenAIProvider):
                with self.subTest(fmt=name, cls=cls.__name__):
                    c = _ScriptedHTTP(posts=[(400, msg), _ok_chat("ok")])
                    p = cls("s", "t", "http://x", "m")
                    p._client = c
                    out, _ = await p.chat([{"role": "user", "content": "x"}], max_tokens=512)
                    self.assertEqual(out, "ok")
                    self.assertEqual(c.sent[1][self._param(p)], allowed)

                    c2 = _ScriptedHTTP(streams=[(400, msg), (200, ok_lines)])
                    p2 = cls("s", "t", "http://x", "m")
                    p2._client = c2
                    ev = [e async for e in p2.stream_chat([{"role": "user", "content": "x"}])]
                    self.assertEqual(ev[-1]["data"]["answer"], "ok")
                    self.assertEqual(c2.sent[1][self._param(p2)], allowed)

                    c3 = _ScriptedHTTP(posts=[(400, msg), _ok_chat("ok")])
                    p3 = cls("s", "t", "http://x", "m")
                    p3._client = c3
                    self.assertEqual(await p3.llm("x"), "ok")
                    self.assertEqual(c3.sent[1][self._param(p3)], allowed)

    async def test_retries_are_bounded(self):
        msg = self.FORMATS["vllm_new"][0]
        c = _ScriptedHTTP(posts=[(400, msg)] * 10)
        p = VLLMProvider("s", "t", "http://x", "m")
        p._client = c
        with self.assertRaises(Exception):
            await p.llm("x")
        self.assertLessEqual(len(c.sent), 4)
        c2 = _ScriptedHTTP(posts=[(400, msg)] * 10)
        p2 = VLLMProvider("s", "t", "http://x", "m")
        p2._client = c2
        with self.assertRaises(Exception):
            await p2.chat([{"role": "user", "content": "x"}])
        self.assertLessEqual(len(c2.sent), 6)

    def test_error_type_alone_is_not_a_parameter_rejection(self):
        from backend.llm.providers.openai_compatible import _mentions_param
        generic = json.dumps({"error": {"message": "Rate limit reached", "type": "invalid_request_error",
                                        "param": "temperature"}})
        self.assertFalse(_mentions_param(generic, "temperature"))
        real = json.dumps({"error": {"message": "Unsupported value: 'temperature' does not support 0.7",
                                     "type": "invalid_request_error"}})
        self.assertTrue(_mentions_param(real, "temperature"))
        self.assertTrue(_mentions_param("Unrecognized request argument supplied: reasoning_effort", "reasoning_effort"))


class ServerProbeTriggerTests(unittest.IsolatedAsyncioTestCase):
    """감지 시점 — UI 저장이 매번 감지하지 않고(QA M1), 실패한 재감지가 좋은 결과를 지우지 않으며(M2),
    연결 확인은 모델이 확인됐을 때만 감지한다."""

    async def _setup(self, **row):
        import sqlite3
        import backend.api.servers as servers_mod
        from backend.db.database import init_tables, migrate_db
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        init_tables(conn)
        migrate_db(conn)
        base = {"id": "k", "name": "kisti", "base_url": "http://gw/v1", "model": "gpt-6-astra",
                "provider_type": "openai", "api_key": "sk-secret-123456", "thinking": 1, "thinking_level": "medium",
                "created_at": "t", "cap_probed_at": "2026-10-12T00:00:00", "cap_is_reasoning": 1,
                "cap_supports_reasoning_effort": 1, "cap_supports_temperature": 0}
        base.update(row)
        cols = ",".join(base)
        conn.execute(f"INSERT INTO servers ({cols}) VALUES ({','.join('?' * len(base))})", list(base.values()))
        conn.commit()

        class _NoClose:
            def __init__(self, c): self.c = c
            def __getattr__(self, n): return getattr(self.c, n)
            def close(self): pass

        probes = []

        class _FakeProvider:
            model_len = 0
            def __init__(self, caps=None, model_ok=True):
                self._caps, self._model_ok = caps, model_ok
            async def fetch_model_len(self): return 0
            async def probe_capabilities(self):
                probes.append(1)
                return self._caps or {"is_reasoning": True, "supports_reasoning_effort": True,
                                      "supports_temperature": False, "max_model_len": 0, "probe_error": "",
                                      "probed_at": "2026-10-13T00:00:00"}
            def apply_capabilities(self, caps): self.applied = caps
            def is_reasoning(self): return True
            def reasoning_source(self): return "probe"
            async def health_status(self):
                from backend.llm.providers.base import HealthReport
                return HealthReport(status="ok" if self._model_ok else "model_missing", reachable=True,
                                    model_ok=self._model_ok)

        class _FakeRegistry:
            def __init__(self, provider): self.provider = provider
            async def register(self, row): return self.provider
            async def unregister(self, sid): pass
            def get_provider(self, sid): return self.provider

        return servers_mod, conn, _NoClose, _FakeProvider, _FakeRegistry, probes

    async def test_ui_shaped_save_without_connection_change_does_not_probe(self):
        from backend.api.schemas import ServerUpdate
        sm, conn, NC, FP, FR, probes = await self._setup()
        reg = FR(FP())
        ui_body = ServerUpdate(name="새 이름", weight=2, provider_type="openai", base_url="http://gw/v1/",
                               model="gpt-6-astra", api_key="", thinking_level="medium", is_default=False,
                               max_model_len=0)
        with mock.patch.object(sm, "get_db", lambda: NC(conn)), mock.patch.object(sm, "get_registry", lambda: reg):
            await sm.update_server("k", ui_body)
            self.assertEqual(probes, [])                                # 이름·가중치만 — 감지 안 함
            await sm.update_server("k", ServerUpdate(model="gpt-6-astra-2", provider_type="openai",
                                                     base_url="http://gw/v1"))
            self.assertEqual(len(probes), 1)                             # 모델이 바뀜 → 감지
            await sm.update_server("k", ServerUpdate(api_key="sk-new-key-9999"))
            self.assertEqual(len(probes), 2)                             # 새 키 → 감지

    async def test_failed_reprobe_keeps_previous_capabilities(self):
        sm, conn, NC, FP, FR, probes = await self._setup()
        failing = FP(caps={"is_reasoning": None, "supports_reasoning_effort": None, "supports_temperature": None,
                           "max_model_len": 0, "probe_error": "감지 요청 실패 [ConnectError]: x",
                           "probed_at": "2026-10-13T00:00:00"})
        with mock.patch.object(sm, "get_db", lambda: NC(conn)):
            await sm._probe_and_store("k", failing)
        row = dict(conn.execute("SELECT * FROM servers WHERE id='k'").fetchone())
        self.assertEqual((row["cap_is_reasoning"], row["cap_supports_reasoning_effort"],
                          row["cap_supports_temperature"], row["cap_probed_at"]),
                         (1, 1, 0, "2026-10-12T00:00:00"))
        self.assertIn("ConnectError", row["cap_probe_error"])
        self.assertIn("2026-10-13", row["cap_probe_error"])
        self.assertEqual(failing.applied["is_reasoning"], True)          # 실행 중 프로바이더도 이전 값 유지
        # 다음 성공한 감지는 오류를 지운다.
        with mock.patch.object(sm, "get_db", lambda: NC(conn)):
            await sm._probe_and_store("k", FP())
        self.assertEqual(conn.execute("SELECT cap_probe_error FROM servers WHERE id='k'").fetchone()[0], "")

    async def test_health_check_probes_only_when_model_is_confirmed(self):
        sm, conn, NC, FP, FR, probes = await self._setup()
        for model_ok, expected in ((False, 0), (True, 1)):
            reg = FR(FP(model_ok=model_ok))
            with mock.patch.object(sm, "get_db", lambda: NC(conn)), mock.patch.object(sm, "get_registry", lambda: reg):
                res = await sm.server_health("k")
            self.assertEqual(len(probes), expected)
            self.assertEqual(res.capabilities is not None, model_ok)


class ServerCapabilityStorageTests(unittest.IsolatedAsyncioTestCase):
    """감지 결과 저장(servers 테이블 마이그레이션) · API 직렬화 · registry 전달."""

    def _conn(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        return conn

    def test_migration_adds_capability_columns_to_old_table(self):
        from backend.db.database import migrate_db, init_tables
        conn = self._conn()
        conn.execute("""CREATE TABLE servers (id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL,
                        model TEXT NOT NULL, weight INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1,
                        is_default INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO servers (id,name,base_url,model,created_at) VALUES ('k','chatGpt_kisti','','gpt-6-astra','t')")
        init_tables(conn)
        migrate_db(conn)
        row = dict(conn.execute("SELECT * FROM servers WHERE id='k'").fetchone())
        from backend.llm.providers.openai_compatible import capabilities_from_row
        caps = capabilities_from_row(row)
        self.assertEqual((caps["is_reasoning"], caps["reasoning_override"], caps["probed_at"]), (None, "", ""))

    async def test_probe_and_store_writes_row_and_updates_live_provider(self):
        import sqlite3
        import backend.api.servers as servers_mod
        from backend.db.database import init_tables, migrate_db
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        init_tables(conn)
        migrate_db(conn)
        conn.execute("""INSERT INTO servers (id,name,base_url,model,provider_type,thinking,thinking_level,created_at)
                        VALUES ('k','kisti','','gpt-6-astra','openai',1,'medium','t')""")
        conn.commit()

        class _NoClose:
            def __init__(self, c): self.c = c
            def __getattr__(self, n): return getattr(self.c, n)
            def close(self): pass

        p = OpenAIProvider("k", "kisti", "", "gpt-6-astra", thinking_level="medium")
        p._client = _ScriptedHTTP(posts=[(400, "Unsupported parameter: 'reasoning_effort'"), _ok_chat(reasoning_tokens=3)])
        with mock.patch.object(servers_mod, "get_db", lambda: _NoClose(conn)):
            caps = await servers_mod._probe_and_store("k", p)
            d = servers_mod._row_to_dict(conn.execute("SELECT * FROM servers WHERE id='k'").fetchone())
        self.assertEqual((caps["is_reasoning"], caps["supports_reasoning_effort"]), (True, False))
        self.assertEqual(d["reasoning_detected"], True)
        self.assertEqual(d["capabilities"]["supports_reasoning_effort"], False)
        # 실행 중 프로바이더에 바로 반영 — 이제 reasoning_effort 는 보내지 않는다.
        self.assertEqual(p._thinking_body("medium"), {})
        self.assertEqual(p.reasoning_source(), "probe")

    def test_schema_override_field_and_registry_passes_capabilities(self):
        from backend.api.schemas import ServerCreate, ServerUpdate
        self.assertEqual(ServerCreate(name="a", base_url="", model="m").reasoning_override, "")
        self.assertEqual(ServerUpdate(reasoning_override="on").reasoning_override, "on")
        with self.assertRaises(ValidationError):
            ServerCreate(name="a", base_url="", model="m", reasoning_override="maybe")
        import asyncio
        from backend.llm.registry import ServerRegistry
        reg = ServerRegistry()
        p = asyncio.run(reg._create_provider({
            "id": "k", "name": "n", "base_url": "", "model": "gpt-4o", "provider_type": "openai",
            "enabled": 1, "thinking_level": "off", "max_model_len": 0, "reasoning_override": "on",
            "cap_is_reasoning": 0, "cap_max_model_len": 0}))
        self.assertEqual((p.is_reasoning(), p.reasoning_source()), (True, "override"))
        src = (Path(__file__).resolve().parent.parent / "frontend/js/servers.js").read_text(encoding="utf-8")
        for needle in ("reasoning_override:", "sv-reasoning-override", "reasoningDetectedLabel"):
            self.assertIn(needle, src)


class NormalizeThinkingLevelTests(unittest.TestCase):
    """SQLite INTEGER 는 int 로 돌아온다 — bool 폴백이 실제로 동작해야 한다 (QA m-1)."""

    def test_sqlite_integers_are_coerced_like_bools(self):
        self.assertEqual(config.normalize_thinking_level(1), "medium")
        self.assertEqual(config.normalize_thinking_level(0), "off")
        self.assertEqual(config.normalize_thinking_level(True), "medium")
        self.assertEqual(config.normalize_thinking_level(False), "off")

    def test_row_fallback_works_when_level_column_is_missing_or_junk(self):
        for row in ({"thinking": 1}, {"thinking_level": None, "thinking": 1},
                    {"thinking_level": "junk", "thinking": 1}):
            with self.subTest(row=row):
                self.assertEqual(servers_api._row_thinking_level(row), "medium")

    def test_row_fallback_off_when_legacy_flag_is_zero(self):
        self.assertEqual(servers_api._row_thinking_level({"thinking": 0}), "off")

    def test_valid_level_still_wins_over_legacy_flag(self):
        self.assertEqual(
            servers_api._row_thinking_level({"thinking_level": "low", "thinking": 1}), "low")

    def test_strings_and_none_are_unchanged(self):
        self.assertEqual(config.normalize_thinking_level(None), "off")
        self.assertIsNone(config.normalize_thinking_level(None, default=None))
        self.assertEqual(config.normalize_thinking_level(" HIGH "), "high")
        self.assertEqual(config.normalize_thinking_level("ultra"), "off")


class ThinkingLevelSchemaTests(unittest.TestCase):
    """ChatMessage / ServerCreate / ServerUpdate 의 thinking_level 계약."""

    def test_chat_message_defaults_to_none_meaning_server_default(self):
        self.assertIsNone(ChatMessage(content="hi").thinking_level)

    def test_chat_message_accepts_every_level(self):
        for level in config.THINKING_LEVELS:
            with self.subTest(level=level):
                self.assertEqual(ChatMessage(content="hi", thinking_level=level).thinking_level, level)

    def test_invalid_level_is_rejected(self):
        for payload in ({"content": "hi", "thinking_level": "ultra"},
                        {"content": "hi", "thinking_level": "OFF!"}):
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    ChatMessage(**payload)

    def test_invalid_server_level_is_rejected(self):
        with self.assertRaises(ValidationError):
            ServerCreate(name="n", base_url="u", model="m", thinking_level="maximum")

    def test_legacy_thinking_bool_is_coerced(self):
        self.assertEqual(ChatMessage(content="hi", thinking=True).thinking_level, "medium")
        self.assertEqual(ChatMessage(content="hi", thinking=False).thinking_level, "off")
        self.assertEqual(
            ServerCreate(name="n", base_url="u", model="m", thinking=True).thinking_level, "medium")
        self.assertEqual(ServerUpdate(thinking=True).thinking_level, "medium")

    def test_explicit_level_wins_over_legacy_bool(self):
        msg = ChatMessage(content="hi", thinking=True, thinking_level="off")
        self.assertEqual(msg.thinking_level, "off")

    def test_server_create_defaults_to_off(self):
        self.assertEqual(ServerCreate(name="n", base_url="u", model="m").thinking_level, "off")

    def test_server_update_leaves_level_unset_when_absent(self):
        self.assertNotIn("thinking_level", ServerUpdate(name="x").model_dump(exclude_unset=True))


class ThinkingLevelMigrationTests(unittest.TestCase):
    """servers.thinking(bool) → servers.thinking_level(TEXT) 값 마이그레이션."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmpdir.name) / "memory.db"

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmpdir.cleanup()

    def _legacy_db(self):
        conn = get_db()
        init_tables(conn)
        # 구 스키마 재현: thinking_level 컬럼이 없는 servers 테이블
        conn.execute("DROP TABLE servers")
        conn.execute("""
            CREATE TABLE servers (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL,
                model TEXT NOT NULL, provider_type TEXT NOT NULL DEFAULT 'vllm',
                api_key TEXT NOT NULL DEFAULT '',
                weight INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1, is_default INTEGER NOT NULL DEFAULT 0,
                thinking INTEGER NOT NULL DEFAULT 0, max_model_len INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        for sid, thinking in (("s-on", 1), ("s-off", 0)):
            conn.execute(
                "INSERT INTO servers (id, name, base_url, model, thinking, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (sid, sid, "http://x", "m", thinking, "2026-01-01T00:00:00"),
            )
        conn.commit()
        return conn

    def test_thinking_true_becomes_medium_and_false_becomes_off(self):
        conn = self._legacy_db()
        migrate_db(conn)
        rows = dict(conn.execute("SELECT id, thinking_level FROM servers").fetchall())
        conn.close()

        self.assertEqual(rows["s-on"], "medium")
        self.assertEqual(rows["s-off"], "off")

    def test_migration_is_idempotent(self):
        conn = self._legacy_db()
        migrate_db(conn)
        conn.execute("UPDATE servers SET thinking_level='high' WHERE id='s-on'")
        conn.commit()
        migrate_db(conn)  # 두 번째 실행이 이미 승격된 값을 덮어쓰지 않아야 한다
        rows = dict(conn.execute("SELECT id, thinking_level FROM servers").fetchall())
        conn.close()

        self.assertEqual(rows["s-on"], "high")

    def test_invalid_stored_level_is_normalized_to_off(self):
        conn = self._legacy_db()
        migrate_db(conn)
        conn.execute("UPDATE servers SET thinking_level='ultra' WHERE id='s-on'")
        conn.commit()
        migrate_db(conn)
        rows = dict(conn.execute("SELECT id, thinking_level FROM servers").fetchall())
        conn.close()

        self.assertEqual(rows["s-on"], "off")

    def test_sanity_update_resyncs_derived_thinking_column(self):
        # API 를 거치지 않는 외부 쓰기로 두 컬럼이 드리프트해도 기동 시 맞춰져야 한다.
        conn = self._legacy_db()
        migrate_db(conn)
        conn.execute("UPDATE servers SET thinking_level='high', thinking=0 WHERE id='s-on'")
        conn.execute("UPDATE servers SET thinking_level='off', thinking=1 WHERE id='s-off'")
        conn.commit()

        migrate_db(conn)
        rows = {r[0]: (r[1], r[2]) for r in
                conn.execute("SELECT id, thinking_level, thinking FROM servers").fetchall()}
        conn.close()

        self.assertEqual(rows["s-on"], ("high", 1))
        self.assertEqual(rows["s-off"], ("off", 0))

    def test_seed_honours_provider_type_and_thinking_level(self):
        conn = get_db()
        init_tables(conn)
        migrate_db(conn)
        seed = Path(self.tmpdir.name) / "servers.json"
        seed.write_text(json.dumps([
            {"name": "anthropic-seed", "base_url": "https://api.anthropic.com",
             "model": "claude-x", "provider_type": "anthropic", "thinking_level": "high"},
            {"name": "legacy-seed", "base_url": "http://v", "model": "m", "thinking": True},
            {"name": "plain-seed", "base_url": "http://v", "model": "m"},
        ]), encoding="utf-8")

        seed_default_servers(conn, path=str(seed))
        rows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM servers").fetchall()}
        conn.close()

        self.assertEqual(rows["anthropic-seed"]["provider_type"], "anthropic")
        self.assertEqual(rows["anthropic-seed"]["thinking_level"], "high")
        self.assertEqual(rows["anthropic-seed"]["thinking"], 1)
        # provider_type 미지정 seed 는 기존대로 vllm
        self.assertEqual(rows["legacy-seed"]["provider_type"], "vllm")
        self.assertEqual(rows["legacy-seed"]["thinking_level"], "medium")
        self.assertEqual(rows["plain-seed"]["thinking_level"], "off")

    def test_row_to_dict_exposes_level_and_derived_bool(self):
        conn = self._legacy_db()
        migrate_db(conn)
        row = conn.execute("SELECT * FROM servers WHERE id='s-on'").fetchone()
        conn.close()

        d = servers_api._row_to_dict(row)
        self.assertEqual(d["thinking_level"], "medium")
        self.assertIs(d["thinking"], True)


class MeetingHelperTests(unittest.TestCase):
    """랑데부 계산 순수 함수 (ABM/simulation/meeting.py).

    Simulation 상태와 무관한 계산만 담당하므로 여기서 단위로 못 박아 둔다.
    """

    # X — M — N — Z 선형 그래프 + Z에 매달린 W, 그리고 아무와도 연결 안 된 고립 노드.
    GRAPH = {
        "X": ["M"], "M": ["X", "N"], "N": ["M", "Z"], "Z": ["N", "W"], "W": ["Z"],
        "고립": [],
    }

    def _find_path(self, start, goal):
        from collections import deque
        if start == goal:
            return []
        if goal not in self.GRAPH or start not in self.GRAPH:
            return []
        visited, q = {start}, deque([(start, [])])
        while q:
            node, path = q.popleft()
            for nb in self.GRAPH.get(node, []):
                if nb == goal:
                    return path + [nb]
                if nb not in visited:
                    visited.add(nb)
                    q.append((nb, path + [nb]))
        return []

    def test_hop_count_separates_same_node_from_unreachable(self):
        from ABM.simulation.meeting import hop_count

        # _find_path는 둘 다 []로 돌려준다 — 비용 비교에서 반드시 갈라져야 한다.
        self.assertEqual(hop_count(self._find_path, "X", "X"), 0)
        self.assertEqual(hop_count(self._find_path, "X", "Z"), 3)
        self.assertIsNone(hop_count(self._find_path, "X", "고립"))

    def test_weak_components_merges_convergent_intents(self):
        from ABM.simulation.meeting import weak_components

        # a→c, b→c 는 방향이 c로만 향하지만 세 사람이 한 자리에 모여야 하므로
        # 하나의 컴포넌트다. d↔e 는 별개.
        self.assertEqual(
            weak_components({"a": "c", "b": "c", "d": "e", "e": "d"}),
            [["a", "b", "c"], ["d", "e"]],
        )

    def test_weak_components_is_order_independent(self):
        from ABM.simulation.meeting import weak_components

        chain = {"c": "b", "b": "a"}
        self.assertEqual(weak_components(chain), [["a", "b", "c"]])
        self.assertEqual(weak_components(dict(reversed(list(chain.items())))),
                         [["a", "b", "c"]])
        self.assertEqual(weak_components({}), [])

    def test_gathering_node_minimises_total_hops(self):
        from ABM.simulation.meeting import gathering_node

        # a@X, b@M, c@Z → X:0+1+3=4, M:1+0+2=3, Z:3+2+0=5 → M
        self.assertEqual(
            gathering_node({"a": "X", "b": "M", "c": "Z"}, self._find_path), "M")

    def test_gathering_node_breaks_ties_by_agent_key(self):
        from ABM.simulation.meeting import gathering_node

        # a@X, b@Z 는 어느 쪽으로 가도 총 3홉 — 사전순 앞선 a의 자리(X)로 고정.
        self.assertEqual(gathering_node({"a": "X", "b": "Z"}, self._find_path), "X")
        # key만 바꾸면 결과도 그 규칙대로 따라 움직인다(자리 이름이 아니라 key 기준).
        self.assertEqual(gathering_node({"z": "X", "b": "Z"}, self._find_path), "Z")

    def test_gathering_node_skips_unreachable_candidates_and_empty_input(self):
        from ABM.simulation.meeting import gathering_node

        # 고립 노드는 다른 참가자가 갈 수 없으므로 후보에서 빠지고, X가 남는다.
        self.assertEqual(
            gathering_node({"a": "X", "b": "고립"}, self._find_path), None)
        self.assertEqual(gathering_node({"a": "X", "b": "M"}, self._find_path), "X")
        self.assertIsNone(gathering_node({}, self._find_path))


class _MeetingSimHarness:
    """만남(추격/랑데부) 테스트용 공통 하네스. 그 자체는 TestCase가 아니다."""

    # X — M — N — Z 선형 + Z에 붙은 W, 그리고 Z 밖의 외부 공간. 전부 같은 구역.
    LOCATION_GRAPH = [
        {"name": "X", "connects_to": ["M"],      "zone": "집"},
        {"name": "M", "connects_to": ["X", "N"], "zone": "집"},
        {"name": "N", "connects_to": ["M", "Z"], "zone": "집"},
        {"name": "Z", "connects_to": ["N", "W", "밖"], "zone": "집"},
        {"name": "W", "connects_to": ["Z"],      "zone": "집"},
        {"name": "밖", "connects_to": ["Z"], "zone": "집", "is_exterior": True},
    ]

    def _run(self, script, locations, *, max_waves=1, graph=None, keys=None,
             events=None, **sim_kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        keys = keys or sorted(locations)
        groups = sim_kw.pop("agent_groups", None)
        locations = dict(locations)
        if groups is not None:
            rels, extra = _groups_to_relationships(groups, anchor_location="밖")
            sim_kw.setdefault("agent_relationships", rels)
            locations.update(extra)
            keys = list(keys) + list(extra)
        with tempfile.TemporaryDirectory() as tmp:
            agents = {
                key: Agent(key, f"너는 {key}다.", tmp, token_limit=4096)
                for key in keys
            }
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations=locations,
                location_graph=self.LOCATION_GRAPH if graph is None else graph,
                **sim_kw,
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run(keys[0], max_waves=max_waves, step_delay=0.0,
                    events=events,
                    resume_wave={k: [] for k in keys})
            return sim, emitted

    @staticmethod
    def _meet(target):
        """상대를 지목하는 첫 턴 + 그 뒤로는 아무 것도 선언하지 않는 턴."""
        return [{"content": "만나러 간다.", "target": "self", "move_to": target},
                {"content": "...", "target": "self"}]

    IDLE = [{"content": "...", "target": "self"}]

    @staticmethod
    def _meeting_events(emitted, chaser=None):
        return [d for t, d in emitted
                if t == "meeting_update" and (chaser is None or d["chaser"] == chaser)]

    def _flow(self, emitted, chaser):
        """chaser의 meeting_update 흐름을 (status, reason) 시퀀스로."""
        return [(d["status"], d["reason"]) for d in self._meeting_events(emitted, chaser)]


class MeetingRendezvousTests(_MeetingSimHarness, unittest.TestCase):
    """`move_to`에 사람을 지목했을 때의 추격/랑데부 (ABM/simulation/meeting.py).

    핵심 불변식: 서로를 만나려는 두 사람은 **반드시 수렴**해야 한다. 각자 상대의
    '현재 위치'를 목적지로 삼으면 두 자리를 영원히 맞바꾸며 엇갈린다(간선 스왑).
    """

    def test_mutual_intent_converges_without_swapping(self):
        # a@X와 b@Z가 서로를 지목 → 총 홉 동점(3:3)이므로 사전순 앞선 a의 자리 X로
        # 집결. b만 걸어오고 a는 한 발짝도 움직이지 않아야 한다(스왑 없음).
        sim, emitted = self._run(
            {"a": self._meet("b"), "b": self._meet("a")},
            {"a": "X", "b": "Z"}, max_waves=5,
        )

        self.assertEqual(sim._agent_location["a"], "X")
        self.assertEqual(sim._agent_location["b"], "X")
        self.assertEqual(sim._meeting_intent, {})   # 동석 성립 → lock 해제
        movers = {d["agent"] for t, d in emitted if t == "agent_move"}
        self.assertEqual(movers, {"b"})

    def test_rendezvous_node_is_not_recomputed_midway(self):
        # 랑데부는 한 번 정하면 도착까지 고정이다. 매 웨이브 다시 계산하면 b가
        # 다가오는 동안 총 홉 균형이 바뀌어 목적지가 흔들린다.
        sim, _ = self._run(
            {"a": self._meet("b"), "b": self._meet("a")},
            {"a": "X", "b": "Z"}, max_waves=2,
        )

        self.assertEqual(sim._agent_location["a"], "X")
        self.assertEqual(sim._agent_location["b"], "M")   # Z → N → M …
        self.assertEqual(sim._agent_path["b"], ["X"])     # 목적지는 계속 X

    def test_one_way_chase_targets_the_movers_final_destination(self):
        # b는 a를 만날 생각이 없고 Z→W로 이동 중. a가 b의 '현재 위치' Z를 쫓으면
        # 도착했을 때 b는 이미 없다. 최종 목적지 W로 직행해야 한다.
        sim, _ = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "저리 간다.", "target": "self", "move_to": "W"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=1,
        )

        self.assertEqual(sim._agent_location["b"], "W")
        self.assertEqual(sim._agent_location["a"], "M")
        self.assertEqual(sim._agent_path["a"], ["N", "Z", "W"])  # Z가 아니라 W까지

    def test_one_way_chase_eventually_catches_up(self):
        sim, _ = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "저리 간다.", "target": "self", "move_to": "W"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=6,
        )

        self.assertEqual(sim._agent_location["a"], "W")
        self.assertEqual(sim._agent_location["b"], "W")
        self.assertEqual(sim._meeting_intent, {})

    def test_new_move_to_cancels_the_lock(self):
        # 두 번째 턴에서 장소를 직접 지정하면 만남 lock은 그 발화로 취소되고,
        # 새 목적지가 기존 추격 경로를 덮어쓴다. (a는 wave 0에 X→M까지 갔다가
        # wave 1에 발길을 돌려 X로 되돌아온다.)
        sim, _ = self._run(
            {"a": [{"content": "만나러 간다.", "target": "self", "move_to": "b"},
                   {"content": "아니, 돌아간다.", "target": "self", "move_to": "X"}],
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=2,
        )

        self.assertEqual(sim._meeting_intent, {})
        self.assertEqual(sim._agent_location["a"], "X")
        self.assertNotIn("a", sim._agent_path)

    def test_staying_put_cancels_the_chase_path_too(self):
        # 자기가 지금 있는 곳을 move_to로 선언 = "여기 있겠다". lock만 풀고 경로를
        # 남겨두면 몸은 계속 옛 목적지로 걸어가는 유령 추격이 된다.
        sim, _ = self._run(
            {"a": [{"content": "만나러 간다.", "target": "self", "move_to": "b"},
                   {"content": "역시 여기 있겠다.", "target": "self", "move_to": "M"}],
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=3,
        )

        self.assertEqual(sim._meeting_intent, {})
        self.assertEqual(sim._agent_location["a"], "M")
        self.assertNotIn("a", sim._agent_path)

    def test_target_leaving_to_exterior_breaks_lock_with_scene(self):
        # b가 외부 공간으로 나가면 추격은 목적을 잃는다 — 가던 길을 멈추고
        # "어디론가 가버렸다" 씬을 받아 상황을 다시 판단할 수 있어야 한다.
        sim, _ = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "...", "target": "self"},
                   {"content": "나간다.", "target": "self", "move_to": "밖"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=3,
        )

        self.assertEqual(sim._agent_location["b"], "밖")
        self.assertEqual(sim._meeting_intent, {})
        self.assertNotIn("a", sim._agent_path)          # 추격 중단
        self.assertEqual(sim._agent_location["a"], "N")  # 두 칸만 가고 멈춤
        scene = [m["content"] for m in sim._pending_wave.get("a", [])
                 if m["speaker"] == "씬"]
        self.assertIn("[씬] b이(가) 어디론가 가버렸다.", scene)

    def test_chaser_already_at_the_goal_waits_instead_of_giving_up(self):
        # a가 b를 쫓아 M까지 왔는데 b가 뒤늦게 M으로 오기 시작한 상황. a는 가던
        # 길을 멈추고 그 자리에서 기다려야 한다 — lock을 버리면 안 된다.
        sim, _ = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "...", "target": "self"},
                   {"content": "그쪽으로 간다.", "target": "self", "move_to": "M"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=2,
        )

        self.assertEqual(sim._agent_location["a"], "M")
        self.assertNotIn("a", sim._agent_path)          # 제자리에서 대기
        self.assertEqual(sim._meeting_intent, {"a": "b"})  # lock 유지

    def test_chain_of_three_gathers_at_the_stationary_target(self):
        # a→c, b→c. c는 아무도 만나러 가지 않으므로 끌려다니면 안 된다.
        sim, emitted = self._run(
            {"a": self._meet("c"), "b": self._meet("c"), "c": self.IDLE},
            {"a": "X", "b": "Z", "c": "N"}, max_waves=4,
        )

        self.assertEqual(
            {k: sim._agent_location[k] for k in ("a", "b", "c")},
            {"a": "N", "b": "N", "c": "N"},
        )
        self.assertEqual(sim._meeting_intent, {})
        self.assertNotIn("c", {d["agent"] for t, d in emitted if t == "agent_move"})

    def test_intent_cycle_gathers_at_min_total_hop_node(self):
        # a→b→c→a 순환. 정지한 사람이 없으므로 총 홉 최소 노드(M)로 전원 집결.
        sim, _ = self._run(
            {"a": self._meet("b"), "b": self._meet("c"), "c": self._meet("a")},
            {"a": "X", "b": "M", "c": "Z"}, max_waves=4,
        )

        self.assertEqual(
            {k: sim._agent_location[k] for k in ("a", "b", "c")},
            {"a": "M", "b": "M", "c": "M"},
        )
        self.assertEqual(sim._meeting_intent, {})

    def test_exterior_agent_can_neither_chase_nor_be_chased(self):
        # 외부 공간은 완전 격리 — 지목 자체가 성립하지 않는다.
        sim, _ = self._run(
            {"a": self._meet("b"), "b": self._meet("a")},
            {"a": "밖", "b": "Z"}, max_waves=1,
        )

        self.assertEqual(sim._meeting_intent, {})
        self.assertEqual(sim._agent_location["a"], "밖")
        self.assertEqual(sim._agent_location["b"], "Z")

    def test_unperceivable_target_outside_zone_is_ignored(self):
        # zone이 설정된 시나리오에서 인지 범위 밖의 사람은 지목할 수 없다.
        # (그러지 않으면 zone이 세운 벽을 move_to 한 줄로 통과한다.)
        graph = self.LOCATION_GRAPH + [
            {"name": "먼곳", "connects_to": ["W"], "zone": "다른동네"},
        ]
        sim, _ = self._run(
            {"a": self._meet("b"), "b": self.IDLE},
            {"a": "X", "b": "먼곳"}, max_waves=1, graph=graph,
        )

        self.assertEqual(sim._meeting_intent, {})
        self.assertEqual(sim._agent_location["a"], "X")

    def test_situation_context_shows_who_is_being_followed(self):
        sim, emitted = self._run(
            {"a": self._meet("b"), "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=2,
        )

        texts = [d["text"] for t, d in emitted
                 if t == "turn_situation" and d["agent"] == "a"]
        self.assertNotIn("만나러 이동 중", texts[0])     # 아직 지목 전
        self.assertIn("b을(를) 만나러 이동 중 (현재 b는 Z에 있음)", texts[1])
        self.assertIn("만나러 가던 것은 취소됩니다", texts[1])

    def test_meeting_lock_survives_state_roundtrip(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        sim, _ = self._run(
            {"a": self._meet("b"), "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=1,
        )
        self.assertEqual(sim._meeting_intent, {"a": "b"})
        state = sim.export_agent_state()

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                      for k in ("a", "b")}
            revived = Simulation(
                agents, [], tmp, llm=_ScriptedLLM({}),
                location_graph=self.LOCATION_GRAPH,
            )
            revived.restore_agent_state(state)

            self.assertEqual(revived._meeting_intent, {"a": "b"})
            self.assertEqual(revived._agent_path["a"], sim._agent_path["a"])


class MeetingUpdateEventTests(_MeetingSimHarness, unittest.TestCase):
    """`meeting_update` SSE 이벤트 계약 (_workspace/CONTRACT_meeting_update.md).

    핵심 불변식: lock의 생성/해소가 한 wave에 한 건씩, 프론트가 추격선을 그렸다
    지울 수 있는 형태로 나가야 한다. diff 기준은 **지난 wave 종료 시점**이다 —
    _apply_move_intents가 만든 변화가 스냅샷에 먼저 녹아버리면 start 이벤트 자체가
    영영 나가지 않는다.
    """

    def test_start_event_payload(self):
        sim, emitted = self._run(
            {"a": self._meet("b"), "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=1,
            name_aliases={"민수": "a", "유나": "b"},
        )

        events = self._meeting_events(emitted)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0], {
            "wave":            0,
            "chaser":          "a",
            "chaser_name":     "민수",
            "target":          "b",
            "target_name":     "유나",
            "target_location": "Z",
            "status":          "start",
            "reason":          None,
        })

    def test_arrived_event_when_chase_completes(self):
        sim, emitted = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "저리 간다.", "target": "self", "move_to": "W"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=6,
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("arrived", "met")])
        arrived = self._meeting_events(emitted, "a")[-1]
        self.assertEqual(arrived["target_location"], "W")
        self.assertEqual(sim._agent_location["a"], "W")

    def test_mutual_rendezvous_emits_start_and_arrived_for_both(self):
        _, emitted = self._run(
            {"a": self._meet("b"), "b": self._meet("a")},
            {"a": "X", "b": "Z"}, max_waves=5,
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("arrived", "met")])
        self.assertEqual(self._flow(emitted, "b"),
                         [("start", None), ("arrived", "met")])

    def test_cancelled_new_move_to(self):
        _, emitted = self._run(
            {"a": [{"content": "만나러 간다.", "target": "self", "move_to": "b"},
                   {"content": "아니, 돌아간다.", "target": "self", "move_to": "X"}],
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=2,
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("cancelled", "new_move_to")])

    def test_cancelled_staying(self):
        _, emitted = self._run(
            {"a": [{"content": "만나러 간다.", "target": "self", "move_to": "b"},
                   {"content": "역시 여기 있겠다.", "target": "self", "move_to": "M"}],
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=3,
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("cancelled", "staying")])

    def test_cancelled_gone_when_target_leaves(self):
        _, emitted = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "...", "target": "self"},
                   {"content": "나간다.", "target": "self", "move_to": "밖"}] + self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=3,
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("cancelled", "gone")])
        self.assertEqual(self._meeting_events(emitted, "a")[-1]["target_location"], "밖")

    def test_chaser_leaving_simulation_cancels_the_line(self):
        # 추격자가 퇴장하면 내부 사유는 "invalid"지만, 프론트가 추격선을 지울 수
        # 있도록 계약서 열거 안의 값(unreachable)으로 접어 내보낸다.
        _, emitted = self._run(
            {"a": self._meet("b"), "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=2,
            events=[{"wave": 1, "type": "agent_exit", "agent": "a",
                     "message": "a가 사라졌다.", "targets": ["all"]}],
        )

        self.assertEqual(self._flow(emitted, "a"),
                         [("start", None), ("cancelled", "unreachable")])

    def test_target_switch_emits_a_single_start(self):
        # 목표를 갈아타면 취소+시작 두 건이 아니라 새 목표로의 start 한 건이다
        # (프론트는 chaser당 추격선 하나만 그린다).
        _, emitted = self._run(
            {"a": [{"content": "b한테 간다.", "target": "self", "move_to": "b"},
                   {"content": "아니 c한테.", "target": "self", "move_to": "c"}],
             "b": self.IDLE, "c": self.IDLE},
            {"a": "X", "b": "Z", "c": "N"}, max_waves=2,
        )

        events = self._meeting_events(emitted, "a")
        self.assertEqual([(d["status"], d["target"]) for d in events],
                         [("start", "b"), ("start", "c")])
        self.assertEqual([d["wave"] for d in events], [0, 1])

    def test_target_name_respects_stranger_anonymity(self):
        # a와 b가 서로 모르는 사이면 이벤트에도 실명이 실리면 안 된다.
        sim, emitted = self._run(
            {"a": [{"content": "저 사람한테 간다.", "target": "self",
                    "move_to": "stranger_1"}] + self.IDLE,
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=1,
            agent_groups={"a": ["갑"], "b": ["을"]},
            name_aliases={"민수": "a", "유나": "b"},
        )

        # zone 인지 단계에서 stranger_1이 발급돼 있어야 지목이 성립한다.
        self.assertEqual(sim._stranger_map["a"], {"stranger_1": "b"})
        event = self._meeting_events(emitted, "a")[0]
        self.assertEqual(event["target"], "b")
        self.assertEqual(event["target_name"], '낯선 이(ID: "stranger_1")')
        self.assertEqual(event["chaser_name"], "민수")

    def test_unreachable_reason_maps_to_cancelled(self):
        # 경로가 끊겨 폐기되는 경우는 고정 지도에서 재현이 어려우므로 사유 → 페이로드
        # 변환만 직접 못 박는다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                      for k in ("a", "b")}
            sim = Simulation(agents, [], tmp, llm=_ScriptedLLM({}),
                             agent_locations={"a": "X", "b": "Z"},
                             location_graph=self.LOCATION_GRAPH)
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._meeting_break_log["a"] = "unreachable"
            sim._emit_meeting_updates(7, {"a": "b"})

            self.assertEqual(self._flow(emitted, "a"), [("cancelled", "unreachable")])
            self.assertEqual(emitted[0][1]["wave"], 7)
            # 사유 버퍼는 wave 한정 — 소비 후 반드시 비워져야 다음 wave로 안 샌다.
            self.assertEqual(sim._meeting_break_log, {})

    def test_no_events_when_nobody_chases_anybody(self):
        # 사람 지목 move_to가 없는 기존 시나리오는 이벤트 0건.
        _, emitted = self._run(
            {"a": [{"content": "저기 간다.", "target": "self", "move_to": "M"}],
             "b": self.IDLE},
            {"a": "X", "b": "Z"}, max_waves=3,
        )

        self.assertEqual(self._meeting_events(emitted), [])

    def test_event_is_persisted(self):
        from ABM.simulation.core import _PERSIST_EVENTS

        self.assertIn("meeting_update", _PERSIST_EVENTS)


class MeetingGoalNodeZoneTests(_MeetingSimHarness, unittest.TestCase):
    """추격 목표 노드(`_meeting_goal_node`)의 zone 이탈 판정.

    핵심 불변식: 추격자는 대상이 **자기 구역 밖으로** 나가는 길까지 따라나서면 안
    된다. zone은 인지 범위의 벽이고 추격은 인지 가능한 상대에게만 성립하므로
    (`_resolve_meet_target`), 대상이 구역을 벗어나는 순간 만남은 "가버렸다"로 끝나야
    한다. 그런데 "zone 탈출 1홉 엣지"(구역 안 어디서든 바깥 노드로 직행) 때문에 그
    이탈이 한 웨이브 만에 일어나고, 그 시점의 `_agent_location`은 아직 이동 적용
    **전**이라 `_meeting_break_reason()`의 zone 체크가 걸리지 못한다. 목표 계산
    쪽에서도 같은 기준으로 걸러야 추격자가 같은 웨이브에 함께 벽을 넘지 않는다.

    `is_exterior`(무한히 넓어 동석해도 서로 못 보는 공간)와는 완전히 별개의 조건이다.
    """

    # 안방 — 거실 — 주방(전부 zone "우리집", 입구는 거실) + zone 밖의 초등학교.
    # 초등학교는 exterior가 아니다 — 이 테스트가 겨누는 건 오직 zone 이탈이다.
    # 동네는 같은 zone 안의 exterior 노드 — 두 조건이 독립임을 확인하는 대조군.
    ZONED_GRAPH = [
        {"name": "거실",    "connects_to": ["안방", "주방"], "zone": "우리집", "is_zone_entry": True},
        {"name": "안방",    "connects_to": ["거실"],         "zone": "우리집"},
        {"name": "주방",    "connects_to": ["거실"],         "zone": "우리집"},
        {"name": "동네",    "connects_to": ["거실"],         "zone": "우리집", "is_exterior": True},
        {"name": "초등학교", "connects_to": ["우리집"]},
    ]

    # zone을 전혀 쓰지 않는 기존 시나리오(하위 호환 대조군).
    FLAT_GRAPH = [
        {"name": "X", "connects_to": ["M"]},
        {"name": "M", "connects_to": ["X", "N"]},
        {"name": "N", "connects_to": ["M"]},
    ]

    def _build(self, locations, graph):
        """실행하지 않고 상태만 세운 Simulation — 목표 노드 계산을 직접 본다."""
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096)
                      for k in locations}
            return Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM({}), agent_locations=dict(locations),
                location_graph=graph,
            )

    def test_zone_escape_edge_exists(self):
        # 이 테스트들의 전제 — 구역 안 어디서든 바깥 노드로 1홉에 나갈 수 있다.
        sim = self._build({"mom": "안방"}, self.ZONED_GRAPH)
        self.assertEqual(sim._find_path("안방", "초등학교"), ["초등학교"])

    # ── (a) 같은 구역 안에서는 기존대로 최종 목적지를 쫓는다 ─────────────────────

    def test_goal_node_keeps_destination_inside_the_same_zone(self):
        sim = self._build({"son": "거실"}, self.ZONED_GRAPH)
        sim._agent_path["son"] = ["주방"]

        self.assertEqual(sim._meeting_goal_node("son"), "주방")

    def test_chase_inside_the_zone_still_targets_the_final_destination(self):
        # mom@안방이 son을 지목한 웨이브에 son이 거실→주방으로 움직인다. 같은 구역
        # 안이므로 mom은 stale 위치(거실)가 아니라 최종 목적지(주방)를 향해야 한다.
        sim, _ = self._run(
            {"mom": self._meet("son"),
             "son": [{"content": "주방 간다.", "target": "self", "move_to": "주방"}] + self.IDLE},
            {"mom": "안방", "son": "거실"}, max_waves=1, graph=self.ZONED_GRAPH,
        )

        self.assertEqual(sim._agent_location["son"], "주방")
        self.assertEqual(sim._agent_location["mom"], "거실")
        self.assertEqual(sim._agent_path["mom"], ["주방"])   # 거실이 아니라 주방까지
        self.assertEqual(sim._meeting_intent, {"mom": "son"})

    # ── (b) 구역 밖으로 나가는 목적지는 목표로 인정하지 않는다 (이번 회귀) ────────

    def test_goal_node_falls_back_when_target_leaves_its_zone(self):
        sim = self._build({"son": "거실"}, self.ZONED_GRAPH)
        sim._agent_path["son"] = ["초등학교"]

        # 초등학교는 exterior가 아니지만 zone 밖이다 → 아직 확정 목표로 보지 않는다.
        self.assertNotIn("초등학교", sim._exterior_locations)
        self.assertEqual(sim._meeting_goal_node("son"), "거실")

    def test_chaser_does_not_follow_the_target_out_of_the_zone(self):
        # 재현된 버그: mom@안방이 거실의 son을 만나러 가던 웨이브에 son이 zone 밖
        # 초등학교로 1홉 이동하자, mom도 안방→초등학교로 직행해 벽을 함께 넘었다.
        sim, _ = self._run(
            {"mom": self._meet("son"),
             "son": [{"content": "학교 간다.", "target": "self", "move_to": "초등학교"}] + self.IDLE},
            {"mom": "안방", "son": "거실"}, max_waves=1, graph=self.ZONED_GRAPH,
        )

        self.assertEqual(sim._agent_location["son"], "초등학교")
        self.assertEqual(sim._agent_location["mom"], "거실")   # son의 원래 자리까지만
        self.assertNotIn("초등학교", sim._agent_path.get("mom", []))

    def test_chase_out_of_the_zone_ends_as_gone_next_wave(self):
        # 한 웨이브 늦게, 실제로 나간 것이 확인되면 lock은 "가버렸다"로 풀린다.
        sim, emitted = self._run(
            {"mom": self._meet("son"),
             "son": [{"content": "학교 간다.", "target": "self", "move_to": "초등학교"}] + self.IDLE},
            {"mom": "안방", "son": "거실"}, max_waves=2, graph=self.ZONED_GRAPH,
        )

        self.assertNotEqual(sim._agent_location["mom"], "초등학교")
        self.assertEqual(sim._meeting_intent, {})
        self.assertEqual(self._flow(emitted, "mom"),
                         [("start", None), ("cancelled", "gone")])

    def test_exterior_check_is_independent_of_the_zone_check(self):
        # 동네는 같은 zone("우리집") 안이지만 exterior다 — zone 조건이 안 걸려도
        # 격리 공간 조건이 따로 걸러야 한다(두 조건은 별개의 이유로 존재한다).
        sim = self._build({"son": "거실"}, self.ZONED_GRAPH)
        sim._agent_path["son"] = ["동네"]

        self.assertEqual(sim._location_zone["동네"], sim._location_zone["거실"])
        self.assertEqual(sim._meeting_goal_node("son"), "거실")

    def test_target_already_outside_any_zone_keeps_its_destination(self):
        # 비교할 벽이 없는 경우(현재 위치에 zone이 없음)는 기존 동작 그대로.
        sim = self._build({"son": "초등학교"}, self.ZONED_GRAPH)
        sim._agent_path["son"] = ["거실"]

        self.assertEqual(sim._meeting_goal_node("son"), "거실")

    # ── (c) zone 미사용 시나리오는 기존 동작 100% 유지 ──────────────────────────

    def test_zoneless_scenario_is_untouched(self):
        sim = self._build({"a": "X", "b": "N"}, self.FLAT_GRAPH)
        self.assertEqual(sim._location_zone, {})   # zone 체크 자체가 무의미한 지도

        sim._agent_path["b"] = ["M"]
        self.assertEqual(sim._meeting_goal_node("b"), "M")
        sim._agent_path.pop("b")
        self.assertEqual(sim._meeting_goal_node("b"), "N")   # 이동 중이 아니면 현 위치

    def test_zoneless_chase_still_targets_the_final_destination(self):
        sim, _ = self._run(
            {"a": self._meet("b"),
             "b": [{"content": "저리 간다.", "target": "self", "move_to": "N"}] + self.IDLE},
            {"a": "X", "b": "M"}, max_waves=1, graph=self.FLAT_GRAPH,
        )

        self.assertEqual(sim._agent_location["b"], "N")
        self.assertEqual(sim._agent_location["a"], "M")
        self.assertEqual(sim._agent_path["a"], ["N"])   # M이 아니라 N까지


class MeetingBackCompatTests(unittest.TestCase):
    """사람 지목 move_to가 기존 시나리오의 동작을 건드리지 않는지 (하위 호환)."""

    GRAPH = [
        {"name": "입구", "connects_to": ["매장"]},
        {"name": "매장", "connects_to": ["입구", "창고"]},
        {"name": "창고", "connects_to": ["매장"]},
    ]

    def _sim(self, tmp, script, *, graph, locations=None, keys=("a", "b")):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=dict(locations) if locations else None,
            location_graph=graph,
        )

    def test_node_name_move_to_never_creates_a_meeting_lock(self):
        # zone 미설정 + 노드명 move_to = 기존 시나리오의 전형. 만남 lock은 애초에
        # 만들어지지 않아야 하고 이동 결과도 예전과 같아야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "창고 간다.", "target": "self", "move_to": "창고"}],
                 "b": [{"content": "음.", "target": "self"}]},
                graph=self.GRAPH, locations={"a": "매장", "b": "매장"},
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0)

            self.assertEqual(sim._meeting_intent, {})
            self.assertEqual(sim._agent_location["a"], "창고")

    def test_unknown_move_to_value_is_still_ignored(self):
        # 그래프에도 없고 사람도 아닌 값 → 예전처럼 조용히 무시(제자리).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "??", "target": "self", "move_to": "달나라"}],
                 "b": [{"content": "음.", "target": "self"}]},
                graph=self.GRAPH, locations={"a": "매장", "b": "매장"},
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0)

            self.assertEqual(sim._meeting_intent, {})
            self.assertEqual(sim._agent_location["a"], "매장")

    def test_graphless_scenario_keeps_legacy_direct_move(self):
        # 위치 그래프가 없는 시나리오에서는 move_to 값이 무엇이든 예전 그대로
        # '직접 이동'으로 처리된다 — 사람 지목 해석은 지도가 있을 때만 켜진다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "간다.", "target": "self", "move_to": "b"}],
                 "b": [{"content": "음.", "target": "self"}]},
                graph=None,
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0)

            self.assertEqual(sim._meeting_intent, {})
            self.assertEqual(sim._agent_location["a"], "b")

    def test_person_chase_works_without_zones(self):
        # zone을 안 쓰는 지도라도 사람 지목은 동작한다(제약은 외부 공간뿐).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "찾아간다.", "target": "self", "move_to": "b"}],
                 "b": [{"content": "음.", "target": "self"}]},
                graph=self.GRAPH, locations={"a": "입구", "b": "창고"},
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0)

            self.assertEqual(sim._meeting_intent, {"a": "b"})
            self.assertEqual(sim._agent_location["a"], "매장")
            self.assertEqual(sim._agent_path["a"], ["창고"])


# ── 프롬프트 계약 층 (ABM/prompt_contract.py) ─────────────────────────────────

# 이 변경 **이전에** 시나리오 저장 시점에 통째로 스냅샷돼 DB에 얼어붙은 템플릿.
# 로드된 옛 시나리오는 이걸 `output_format_template` 오버라이드로 들고 들어온다.
# `<MOVE_TO_HINT>` 자리표시자가 없다는 점이 핵심이다 — 치환이 no-op이 되고
# 하드코딩된 move_to 문구가 그대로 남아야 한다(문자열이 깨지지 않아야 한다).
_LEGACY_FROZEN_TEMPLATE = """

[Important Output Format]
당신의 응답은 반드시 다음 JSON 형식이어야 합니다. 다른 텍스트는 출력하지 마세요.
{
    "content": "당신의 말이나 행동을 자신의 말투로 (반드시 한국어로만)",
    "action_note": "행동이나 생각, 상황 묘사. 텍스트로 서술. 예: '한숨을 쉰다', '눈을 흘김'",
<FIELD_LINES>
    "target": ["id1", "id2"] 또는 "all" 또는 "self",
    "move_to": null,
    "update_appearance": null
}

- content: 당신의 말, 대사. **반드시 한국어로만 작성. 중국어 한자·영어 등 외국어 절대 금지.**
- action_note: 행동이나 생각 묘사. 이 내용은 다른 에이전트에게 **시각적 정보**로 전달됨.
<FIELD_HINTS>
- move_to: 이동할 위치 이름, 또는 **만나러 갈 사람의 ID** (그 사람이 있는 곳까지 따라갑니다). 이동 없으면 null
- update_appearance: 외모 변화가 있을 때 새 외모 전체 묘사 (없으면 null)
- target: 반드시 아래 시스템 ID만 사용 (표시 이름 절대 금지):
<TARGETS><TARGETS_FOOTER>
⚠ content 필드는 반드시 한국어로만 작성하십시오. 외국어·한자 사용 금지.
"""

_FIELDS = [
    {"name": "emotion",     "default": "neutral"},
    {"name": "action",      "default": "speak"},
    {"name": "action_note", "default": ""},
]

_GRAPH_FLAT = {"입구": ["매장"], "매장": ["입구", "창고"], "창고": ["매장"]}
_GRAPH_ZONED = {"안방": ["거실"], "거실": ["안방", "밖"], "밖": ["거실"]}
_ZONES = {"안방": "집", "거실": "집"}


class EngineContractBuilderTests(unittest.TestCase):
    """계약 빌더는 순수 함수다 — config 조합만 보고 문자열을 만든다.

    핵심 불변식: **활성화된 feature만** 지시어를 낸다. 특히 위치 그래프가 없으면
    `move_to` 사람 지목(rendezvous)을 절대 광고하지 않아야 한다 —
    `_MeetingMixin._is_location_name()`이 그래프 미설정 시 항상 True를 돌려주므로
    그 경로에서 사람 지목은 아예 해석되지 않는다(동작하지 않는 기능 광고 금지).
    """

    def test_move_to_hint_is_legacy_without_location_graph(self):
        from ABM.prompt_contract import build_move_to_hint

        hint = build_move_to_hint(has_location_graph=False, has_zone=False)
        self.assertIn("이동할 위치 이름", hint)
        self.assertNotIn("사람의 ID", hint)
        self.assertNotIn("중간", hint)  # 랑데부 안내 없음

    def test_move_to_hint_describes_rendezvous_with_graph(self):
        from ABM.prompt_contract import build_move_to_hint

        hint = build_move_to_hint(has_location_graph=True, has_zone=False)
        self.assertIn("만나러 갈 사람의 ID", hint)
        self.assertIn("중간 지점", hint)     # 랑데부
        self.assertIn("취소", hint)          # 마음 바꾸기
        # zone이 없으면 "장소명 말고 ID" 추가 안내는 붙지 않는다.
        self.assertNotIn("장소명이 아니라", hint)

    def test_move_to_hint_adds_zone_rule(self):
        from ABM.prompt_contract import build_move_to_hint

        hint = build_move_to_hint(has_location_graph=True, has_zone=True)
        self.assertIn("만나러 갈 사람의 ID", hint)
        self.assertIn("장소명이 아니라", hint)

    def test_map_contract_is_empty_without_graph(self):
        from ABM.prompt_contract import build_map_contract

        self.assertEqual(build_map_contract(location_graph=None), "")
        self.assertEqual(build_map_contract(location_graph={}), "")

    def test_state_hint_is_empty_without_state_categories(self):
        # 동작하지 않는 필드를 광고하지 않는다 — move_to/map과 같은 원칙.
        from ABM.prompt_contract import build_state_hint

        self.assertEqual(build_state_hint(None), "")
        self.assertEqual(build_state_hint([]), "")

    def test_state_hint_lists_category_ids_and_labels(self):
        from ABM.prompt_contract import build_state_hint

        hint = build_state_hint([
            {"id": "sleep", "label": "수면"},
            {"id": "busy",  "label": "개인 용무"},
        ])
        self.assertIn("enter_state", hint)
        self.assertIn('"sleep": 수면', hint)
        self.assertIn('"busy": 개인 용무', hint)

    def test_output_contract_includes_state_hint_only_when_categories_given(self):
        # "enter_state": null 필드 자체는 스키마 골격이라 항상 나온다(move_to와
        # 같은 원칙) — 조건부인 건 그 의미를 설명하는 안내 줄뿐이다.
        from ABM.prompt_contract import build_output_contract

        with_state = build_output_contract(
            ["a"], _FIELDS, state_categories=[{"id": "sleep", "label": "수면"}],
        )
        without_state = build_output_contract(["a"], _FIELDS, state_categories=None)
        self.assertIn("- enter_state:", with_state)
        self.assertNotIn("- enter_state:", without_state)

    def test_output_contract_forbids_imagining_absent_agents(self):
        # 실측된 문제: 같은 방에 없는 가족(이동 중이라 [이 자리의 사람들]에
        # 없음)이 방금 도착한 것처럼 상상해서 서술 — 엔진은 그 사람에게
        # 아무 신호도 준 적이 없는데 다른 에이전트가 순수 서사적 기대만으로
        # 지어낸다(v11 실행: 봉미선이 아직 귀가 전인 딸을 4번 연속 맞이함).
        # 특정 에이전트 성격과 무관한 규칙이라 상황(state_categories 등) 설정과
        # 무관하게 항상 켜져 있어야 한다.
        from ABM.prompt_contract import build_output_contract

        contract = build_output_contract(["a"], _FIELDS)
        self.assertIn("이 자리의 사람들", contract)
        self.assertIn("상상해서 서술하지 마십시오", contract)

    def test_map_contract_conditional_sections(self):
        from ABM.prompt_contract import build_map_contract

        plain = build_map_contract(location_graph=_GRAPH_FLAT)
        self.assertIn("[위치 그래프", plain)
        self.assertIn("매장: 입구, 창고", plain)
        self.assertNotIn("[외부 공간]", plain)
        self.assertNotIn("[구역:", plain)

        zoned = build_map_contract(
            location_graph=_GRAPH_ZONED,
            exterior_locations={"밖"},
            location_zone=_ZONES,
        )
        self.assertIn("안방 [구역: 집]", zoned)
        self.assertIn("밖 [외부 공간]", zoned)
        self.assertIn("시뮬레이션 경계 밖", zoned)
        self.assertIn("같은 생활권", zoned)

    def test_time_contract_toggles(self):
        from ABM.prompt_contract import build_time_contract

        self.assertEqual(build_time_contract(time_enabled=False), "")
        self.assertIn("[시간 인식]", build_time_contract(time_enabled=True))

    def test_infection_contract_toggles_and_names_disease(self):
        from ABM.prompt_contract import build_infection_contract

        self.assertEqual(build_infection_contract(infection_enabled=False), "")
        named = build_infection_contract(infection_enabled=True, disease_name="독감")
        self.assertIn("[몸 상태 인식]", named)
        self.assertIn("독감", named)
        # raw 상태값(S/I/R)·확률은 절대 새면 안 된다.
        self.assertNotIn("감염 확률", named)
        self.assertIn("지어내지 마세요", named)

        unnamed = build_infection_contract(infection_enabled=True, disease_name="")
        self.assertIn("전염병", unnamed)

    def test_world_contract_combines_only_active_features(self):
        from ABM.prompt_contract import build_world_contract

        self.assertEqual(build_world_contract(), "")

        full = build_world_contract(
            location_graph=_GRAPH_ZONED, exterior_locations={"밖"},
            location_zone=_ZONES, time_enabled=True,
            infection_enabled=True, disease_name="독감",
        )
        # 조립 순서: 지도 → 시간 → 감염
        self.assertLess(full.index("[위치 그래프"), full.index("[시간 인식]"))
        self.assertLess(full.index("[시간 인식]"), full.index("[몸 상태 인식]"))

    def test_output_contract_target_shapes(self):
        from ABM.prompt_contract import build_output_contract

        flat = build_output_contract(["a", "b"], _FIELDS, {"a": "에이", "b": "비"})
        self.assertIn('- ID: "a"  (에이)', flat)
        self.assertIn('전체에게: "all"', flat)

        sectioned = build_output_contract(
            [], _FIELDS, {"a": "에이"},
            target_sections=[("아는 사람", ["a"]), ("처음 보는 사람", ["stranger_1"])],
        )
        self.assertIn("[아는 사람]", sectioned)
        self.assertIn("[처음 보는 사람]", sectioned)
        self.assertIn('- ID: "stranger_1"', sectioned)
        # 섹션은 known/stranger 분류일 뿐 — 그룹 단축 표기 같은 건 이제 없다.
        self.assertNotIn("group:", sectioned)

        situational = build_output_contract([], _FIELDS, situation_targets=True)
        self.assertIn("[현재 상황] 컨텍스트에서", situational)

        empty = build_output_contract([], _FIELDS)
        self.assertIn("(없음)", empty)

    def test_engine_contract_full_assembly_order(self):
        from ABM.prompt_contract import build_engine_contract

        text = build_engine_contract(
            extra_fields=_FIELDS, available_targets=["a"],
            location_graph=_GRAPH_ZONED, exterior_locations={"밖"},
            location_zone=_ZONES, time_enabled=True,
            infection_enabled=True, disease_name="독감",
        )
        order = [
            text.index("[위치 그래프"),
            text.index("[시간 인식]"),
            text.index("[몸 상태 인식]"),
            text.index("[Important Output Format]"),
        ]
        self.assertEqual(order, sorted(order))

    def test_engine_contract_interview_carve_out(self):
        # 인터뷰 모드는 자연어 산문 답변을 받아야 하므로 출력 스키마를 뺀다.
        from ABM.prompt_contract import build_engine_contract

        text = build_engine_contract(
            extra_fields=_FIELDS, location_graph=_GRAPH_FLAT, time_enabled=True,
            include_output_schema=False,
        )
        self.assertIn("[위치 그래프", text)
        self.assertNotIn("[Important Output Format]", text)
        self.assertNotIn('"update_appearance"', text)

    def test_legacy_frozen_template_still_renders_equivalently(self):
        # 옛 프리즈 템플릿이 오버라이드로 들어와도 스키마/target/update_appearance
        # 문구는 엔진 생성본과 동등해야 한다(회귀 없음).
        from ABM.prompt_contract import build_output_contract

        kwargs = dict(key_to_alias={"a": "에이"}, has_location_graph=True)
        frozen = build_output_contract(["a"], _FIELDS, template=_LEGACY_FROZEN_TEMPLATE, **kwargs)
        engine = build_output_contract(["a"], _FIELDS, **kwargs)

        for token in ('"target": ["id1", "id2"]', '"move_to": null',
                      '"update_appearance": null', '- ID: "a"  (에이)',
                      '전체에게: "all"', '"emotion": "neutral"'):
            self.assertIn(token, frozen, token)
            self.assertIn(token, engine, token)
        # 자리표시자가 남지 않아야 한다.
        self.assertNotIn("<", frozen.replace("**", ""))

    def test_agent_module_reexports_stay_importable(self):
        # backend/api/simulation/scenarios.py 가 아직 이 경로로 import 한다.
        from ABM.agent import DEFAULT_OUTPUT_FORMAT_TEMPLATE, _build_output_format
        from ABM.prompt_contract import (
            DEFAULT_OUTPUT_FORMAT_TEMPLATE as CANON, build_output_contract,
        )

        self.assertIs(DEFAULT_OUTPUT_FORMAT_TEMPLATE, CANON)
        self.assertIs(_build_output_format, build_output_contract)


class EngineContractAssemblyTests(unittest.TestCase):
    """Simulation이 계약을 소유·주입하는 방식 (ABM/simulation/core.py).

    핵심 불변식: `agent.system_prompt`(사용자 소유)는 절대 오염되지 않는다.
    예전엔 core.py가 `agent.system_prompt += map_section` 으로 직접 이어붙여
    사용자 프롬프트와 엔진 지시어가 한 문자열로 뭉개졌고, 같은 Agent로
    Simulation을 두 번 만들면 계약이 중복 누적됐다.
    """

    def _sim(self, tmp, agents, **kw):
        from ABM.simulation import Simulation
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, **kw,
        )

    def _agents(self, tmp):
        from ABM.agent import Agent
        return {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in ("a", "b")}

    def test_presence_rule_is_in_every_located_prompt(self):
        # 리뷰 §4.1(W1074) — "보이는 사람 = [이 자리의 사람들]뿐" 규칙. 정적 세계 계약(지도)이라 출력 계약
        # 오버라이드(옛 프리즈 템플릿)를 써도 붙고, 위치 그래프가 없으면(상황 블록도 없음) 붙지 않는다.
        # [같은 구역…] 문장은 구역이 있을 때만.
        from ABM.prompt_contract import presence_rule
        zoned = presence_rule(has_zone=True)
        flat = presence_rule(has_zone=False)
        graph = [{"name": "안방", "connects_to": ["거실"], "zone": "집"},
                 {"name": "거실", "connects_to": ["안방"], "zone": "집"}]
        with tempfile.TemporaryDirectory() as tmp:
            agents = self._agents(tmp)
            sim = self._sim(tmp, agents, location_graph=graph, agent_locations={"a": "안방", "b": "거실"},
                            llm=_ScriptedLLM({"a": [{}], "b": [{}]}))
            ctx = sim._assemble_agent_prompt("a", 0)
            system = agents["a"].get_system_message(ctx["visible_agents"], ctx["key_to_alias"])["content"]
            self.assertIn(zoned, system)                                # 실제 턴의 시스템 메시지
            self.assertIn("이 자리에는 아무도 없다", ctx["situation_text"])   # 규칙이 가리키는 블록
            from ABM.agent import Agent
            frozen = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192,
                               output_format_template="출력: JSON {\"content\": ...}") for k in ("a", "b")}
            self._sim(tmp, frozen, location_graph=graph)
            self.assertIn(zoned, frozen["a"].engine_contract)
            nozone = self._agents(tmp)
            self._sim(tmp, nozone, location_graph=[{"name": "방", "connects_to": []}])
            self.assertIn(flat, nozone["a"].engine_contract)
            self.assertNotIn("같은 구역", flat)
            plain = self._agents(tmp)
            self._sim(tmp, plain)
            self.assertNotIn("[이 자리의 사람들]뿐", plain["a"].engine_contract)
        for rule in (zoned, flat):
            self.assertNotIn("최근", rule)                              # "최근 확인한 빈 곳" 줄 없음(사용자 결정)
            self.assertNotIn("들려온 소리", rule)                       # 방 사이 소리 경로는 없다
            self.assertIn("상황 안내나 누가 알려준 경우가 아니면", rule)

    def test_user_system_prompt_stays_pure(self):
        with tempfile.TemporaryDirectory() as tmp:
            agents = self._agents(tmp)
            self._sim(
                tmp, agents,
                location_graph=[{"name": "안방", "connects_to": ["거실"], "zone": "집"},
                                {"name": "거실", "connects_to": ["안방"], "zone": "집"}],
                time_per_wave=30,
                infection_model={"enabled": True, "disease_name": "독감"},
            )
            self.assertEqual(agents["a"].system_prompt, "너는 a다.")
            self.assertIn("[위치 그래프", agents["a"].engine_contract)
            self.assertIn("[시간 인식]", agents["a"].engine_contract)
            self.assertIn("[몸 상태 인식]", agents["a"].engine_contract)

    def test_contract_is_replaced_not_accumulated(self):
        # 같은 Agent 객체로 Simulation을 두 번 만들어도 계약은 한 벌만 남아야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            agents = self._agents(tmp)
            graph = [{"name": "안방", "connects_to": []}]
            self._sim(tmp, agents, location_graph=graph, time_per_wave=30)
            first = agents["a"].engine_contract
            self._sim(tmp, agents, location_graph=graph, time_per_wave=30)
            self.assertEqual(agents["a"].engine_contract, first)
            self.assertEqual(first.count("[시간 인식]"), 1)

    def test_assembled_system_message_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            agents = self._agents(tmp)
            self._sim(
                tmp, agents,
                location_graph=[{"name": "안방", "connects_to": ["거실"], "zone": "집"},
                                {"name": "거실", "connects_to": ["안방"], "zone": "집"}],
                time_per_wave=30,
                infection_model={"enabled": True, "disease_name": "독감"},
            )
            text = agents["a"].get_system_message(["b"], {"b": "비"})["content"]
            order = [
                text.index("너는 a다."),
                text.index("[위치 그래프"),
                text.index("[시간 인식]"),
                text.index("[몸 상태 인식]"),
                text.index("[Important Output Format]"),
            ]
            self.assertEqual(order, sorted(order))

    def test_legacy_scenario_gets_no_world_contract_and_legacy_move_to(self):
        # 위치 그래프·시간·감염이 전부 꺼진 옛 시나리오: 계약은 출력 스키마뿐이고
        # move_to 문구는 레거시(장소 이름)여야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            agents = self._agents(tmp)
            self._sim(tmp, agents, time_per_wave=0)
            self.assertEqual(agents["a"].engine_contract, "")
            text = agents["a"].get_system_message(["b"])["content"]
            self.assertNotIn("[위치 그래프", text)
            self.assertNotIn("[시간 인식]", text)
            self.assertNotIn("[몸 상태", text)
            self.assertIn("- move_to: 이동할 위치 이름", text)
            self.assertNotIn("만나러 갈 사람의 ID", text)

    def test_interview_path_never_inherits_the_contract(self):
        # 인터뷰는 cfg.system_prompt로 Agent를 새로 만들고 system 메시지를 통째로
        # 교체한다 — 출력 스키마도, 세계 계약도 붙지 않아야 한다.
        from ABM.agent import Agent
        from backend.api.simulation.interview import build_interview_system_prompt

        with tempfile.TemporaryDirectory() as tmp:
            fresh = Agent("a", "너는 a다.", tmp, token_limit=4096)
            self.assertEqual(fresh.engine_contract, "")

        text = build_interview_system_prompt("너는 a다.", "에이", "memory_only")
        for token in ("[Important Output Format]", '"update_appearance"',
                      "[위치 그래프", "[시간 인식]"):
            self.assertNotIn(token, text)


class EngineContractVerificationTests(unittest.TestCase):
    """시작 시 검증 어서션 — 활성 feature ⇒ 지시어 존재 (경고만, raise 금지)."""

    def _sim(self, tmp, agents, **kw):
        from ABM.simulation import Simulation
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, **kw,
        )

    GRAPH = [{"name": "안방", "connects_to": ["거실"], "zone": "집"},
             {"name": "거실", "connects_to": ["안방"], "zone": "집"}]

    def test_healthy_config_produces_no_warnings(self):
        from ABM.agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=8192)}
            sim = self._sim(
                tmp, agents, location_graph=self.GRAPH, time_per_wave=30,
                infection_model={"enabled": True, "disease_name": "독감"},
            )
            self.assertEqual(sim._verify_engine_contract(), [])

    def test_broken_override_is_warned_not_raised(self):
        # 사용자가 출력 스키마를 통째로 지운 오버라이드를 넣은 경우.
        from ABM.agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent(
                "a", "너는 a다.", tmp, token_limit=8192,
                output_format_template="\n\n[출력] 그냥 아무 말이나 하세요.\n",
            )}
            with self.assertLogs("ABM.simulation.core", level="WARNING") as cm:
                sim = self._sim(tmp, agents, location_graph=self.GRAPH)
            joined = "\n".join(cm.output)
            self.assertIn("계약 검증", joined)
            self.assertIn("move_to", joined)
            # raise 하지 않는다 — 시뮬레이션 객체는 정상적으로 만들어진다.
            self.assertIsNotNone(sim)
            problems = sim._verify_engine_contract()
            self.assertTrue(any("target" in p for p in problems))

    def test_legacy_frozen_override_passes_verification(self):
        # 옛 프리즈 템플릿을 들고 있는 시나리오도 경고 없이 통과해야 한다 —
        # 세계 계약(지도/시간/감염)은 이제 오버라이드와 무관하게 따로 주입된다.
        from ABM.agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent(
                "a", "너는 a다.", tmp, token_limit=8192,
                output_format_template=_LEGACY_FROZEN_TEMPLATE,
            )}
            sim = self._sim(
                tmp, agents, location_graph=self.GRAPH, time_per_wave=30,
                infection_model={"enabled": True, "disease_name": "독감"},
            )
            self.assertEqual(sim._verify_engine_contract(), [])

    def test_verify_contract_is_a_pure_function(self):
        from ABM.prompt_contract import verify_contract

        self.assertEqual(verify_contract("아무 것도 없음"), [
            p for p in verify_contract("아무 것도 없음")
        ])
        # 아무 feature도 켜지 않고 스키마도 요구하지 않으면 문제 없음.
        self.assertEqual(verify_contract("", include_output_schema=False), [])
        # 시간만 켜면 시간 지시어 하나만 문제로 잡힌다.
        problems = verify_contract("", time_enabled=True, include_output_schema=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("[시간 인식]", problems[0])


# ── 관계 지도 (AgentConfig.relationships) ──────────────────────────────────────
#
# 문제: 에이전트는 자기 정체("나는 아빠")는 알아도 **다른 에이전트가 자기에게
# 누구인지**를 모른다. 페르소나가 "딸"·"아내" 같은 역할어로만 쓰면 그 역할어가
# `target` 에 넣어야 할 어떤 ID 인지 바인딩되지 않는다. 그래서 관계를 프로즈가
# 아니라 **구조 데이터**로 받아(key = 그 사람 이름, 값 = 화자 시점의 관계어)
# 엔진이 계약 블록 · <TARGETS> 라벨 · 상황 컨텍스트 · knowledge 시드에 주입한다.
#
# 최상위 불변식: relationships 를 **쓰지 않는 시나리오는 한 글자도 달라지지
# 않는다** (`RelationshipOptOutTests`).

_REL_FAMILY = {
    "김봉남": {"채민경": "아내", "김미경": "큰딸"},
    "채민경": {"김봉남": "남편", "김미경": "큰딸"},
    "김미경": {"김봉남": "아빠", "채민경": "엄마"},
}


class RelationshipContractBuilderTests(unittest.TestCase):
    """`build_relationship_contract` 순수 함수."""

    def test_empty_map_renders_nothing(self):
        from ABM.prompt_contract import build_relationship_contract

        self.assertEqual(build_relationship_contract({}), "")
        self.assertEqual(build_relationship_contract({}, {"a": "에이"}), "")

    def test_renders_id_bound_lines_in_insertion_order(self):
        from ABM.prompt_contract import build_relationship_contract

        text = build_relationship_contract(_REL_FAMILY["김봉남"])
        self.assertIn("[아는 사람 (나와의 관계)]", text)
        self.assertIn("target 필드에 아래 ID를 씁니다", text)
        self.assertIn('  - 채민경 (ID: "채민경") — 당신의 아내', text)
        self.assertIn('  - 김미경 (ID: "김미경") — 당신의 큰딸', text)
        self.assertLess(text.index("채민경"), text.index("김미경"))

    def test_alias_supplies_the_display_name_key_stays_the_id(self):
        # key 는 언제나 시스템 ID 자리에, 표시 이름은 alias 가 있으면 그쪽을 쓴다.
        from ABM.prompt_contract import build_relationship_contract

        text = build_relationship_contract({"a": "아내"}, {"a": "채민경"})
        self.assertIn('  - 채민경 (ID: "a") — 당신의 아내', text)
        # alias 가 없으면 key 를 표시명 자리에 폴백
        self.assertIn('  - a (ID: "a") — 당신의 아내',
                      build_relationship_contract({"a": "아내"}, {}))
        self.assertIn('  - a (ID: "a") — 당신의 아내',
                      build_relationship_contract({"a": "아내"}, {"b": "비"}))

    def test_blank_relation_keeps_the_person_but_drops_the_suffix(self):
        # 관계어가 비어도 "이 사람을 안다"는 사실은 유효하다.
        from ABM.prompt_contract import build_relationship_contract

        text = build_relationship_contract({"a": "  "}, {"a": "에이"})
        self.assertIn('  - 에이 (ID: "a")', text)
        self.assertNotIn("당신의", text)

    def test_engine_contract_places_the_block_between_world_and_output(self):
        from ABM.prompt_contract import build_engine_contract

        text = build_engine_contract(
            extra_fields=_FIELDS, available_targets=["채민경"],
            location_graph=_GRAPH_ZONED, location_zone=_ZONES, time_enabled=True,
            relationships={"채민경": "아내"},
        )
        order = [
            text.index("[위치 그래프"),
            text.index("[시간 인식]"),
            text.index("[아는 사람 (나와의 관계)]"),
            text.index("[Important Output Format]"),
        ]
        self.assertEqual(order, sorted(order))
        # 같은 dict 가 <TARGETS> 라벨에도 쓰인다 — 한 번만 넘기면 두 자리에 반영.
        self.assertIn('- ID: "채민경"  (채민경 · 아내)', text)

    def test_interview_carve_out_still_drops_only_the_output_schema(self):
        from ABM.prompt_contract import build_engine_contract

        text = build_engine_contract(
            extra_fields=_FIELDS, time_enabled=True,
            relationships={"채민경": "아내"}, include_output_schema=False,
        )
        self.assertIn("[아는 사람 (나와의 관계)]", text)
        self.assertNotIn("[Important Output Format]", text)


class RelationshipTargetLabelTests(unittest.TestCase):
    """`<TARGETS>` 목록의 관계어 라벨 — `- ID: "채민경"  (채민경 · 아내)`."""

    def test_flat_targets_get_relationship_labels(self):
        from ABM.prompt_contract import build_output_contract

        text = build_output_contract(
            ["채민경", "김미경"], _FIELDS, {"채민경": "엄마"},
            speaker_relationships={"채민경": "아내", "김미경": "큰딸"},
        )
        # alias 가 있으면 표시명 자리에 alias, 없으면 key
        self.assertIn('- ID: "채민경"  (엄마 · 아내)', text)
        self.assertIn('- ID: "김미경"  (김미경 · 큰딸)', text)

    def test_sectioned_targets_get_relationship_labels(self):
        from ABM.prompt_contract import build_output_contract

        text = build_output_contract(
            [], _FIELDS, {"채민경": "엄마"},
            target_sections=[("아는 사람", ["채민경"]),
                             ("처음 보는 사람", ["stranger_1"])],
            speaker_relationships={"채민경": "아내"},
        )
        self.assertIn('- ID: "채민경"  (엄마 · 아내)', text)
        # 낯선 이 ID 는 관계 지도에 없으므로 라벨이 붙지 않는다.
        self.assertIn('- ID: "stranger_1"\n', text)

    def test_unrelated_targets_keep_the_plain_alias_label(self):
        from ABM.prompt_contract import build_output_contract

        text = build_output_contract(
            ["a", "b"], _FIELDS, {"a": "에이", "b": "비"},
            speaker_relationships={"a": "아내"},
        )
        self.assertIn('- ID: "a"  (에이 · 아내)', text)
        self.assertIn('- ID: "b"  (비)', text)      # 관계 없음 → 기존 포맷 그대로

    def test_no_relationships_is_byte_identical_to_the_old_render(self):
        from ABM.prompt_contract import build_output_contract

        base = build_output_contract(["a"], _FIELDS, {"a": "에이"})
        for empty in (None, {}):
            self.assertEqual(
                build_output_contract(["a"], _FIELDS, {"a": "에이"},
                                      speaker_relationships=empty),
                base,
            )


class RelationshipEngineWiringTests(unittest.TestCase):
    """Simulation 이 관계 지도를 소비하는 방식 (per-agent 계약 · knowledge · 상황)."""

    def _sim(self, tmp, *, keys=("김봉남", "채민경", "김미경"), rels=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in keys}
        sim = Simulation(
            agents, _BACKGROUND, tmp,
            agent_relationships=_REL_FAMILY if rels is None else rels, **kw,
        )
        return sim, agents

    def test_each_agent_gets_its_own_contract_block(self):
        # 관계는 화자 시점이라 공유 문자열 하나로는 표현할 수 없다.
        with tempfile.TemporaryDirectory() as tmp:
            _, agents = self._sim(tmp, time_per_wave=30)
            dad, mom = agents["김봉남"], agents["채민경"]
            self.assertNotEqual(dad.engine_contract, mom.engine_contract)
            self.assertIn('- 채민경 (ID: "채민경") — 당신의 아내', dad.engine_contract)
            self.assertIn('- 김봉남 (ID: "김봉남") — 당신의 남편', mom.engine_contract)
            # 공유분(세계 계약)은 그대로 양쪽에 동일하게 들어 있다.
            self.assertIn("[시간 인식]", dad.engine_contract)
            self.assertIn("[시간 인식]", mom.engine_contract)
            # 사용자 프롬프트는 여전히 오염되지 않는다.
            self.assertEqual(dad.system_prompt, "너는 김봉남다.")

    def test_display_names_come_from_name_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, agents = self._sim(
                tmp, keys=("dad", "mom"),
                rels={"dad": {"mom": "아내"}},
                name_aliases={"채민경": "mom"},   # {표시 이름: key}
            )
            self.assertIn('- 채민경 (ID: "mom") — 당신의 아내',
                          agents["dad"].engine_contract)

    def test_contract_is_replaced_not_accumulated(self):
        with tempfile.TemporaryDirectory() as tmp:
            from ABM.simulation import Simulation
            _, agents = self._sim(tmp)
            first = agents["김봉남"].engine_contract
            Simulation(agents, _BACKGROUND, tmp, agent_relationships=_REL_FAMILY)
            self.assertEqual(agents["김봉남"].engine_contract, first)
            self.assertEqual(first.count("[아는 사람 (나와의 관계)]"), 1)

    def test_targets_block_uses_the_speaker_relationships(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, agents = self._sim(tmp)
            dad = agents["김봉남"].get_system_message(["채민경"])["content"]
            mom = agents["채민경"].get_system_message(["김봉남"])["content"]
            self.assertIn('- ID: "채민경"  (채민경 · 아내)', dad)
            self.assertIn('- ID: "김봉남"  (김봉남 · 남편)', mom)

    def test_relationships_seed_knowledge_per_viewer(self):
        # 관계 지도가 knowledge 시드를 그대로 결정한다 — 각자 자기가 명시한 상대만.
        # (안 그러면 계약엔 "아내"라 써 놓고 같은 방에서 stranger_1 로 보인다.)
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp)   # _REL_FAMILY — 셋이 서로 다 안다
            self.assertEqual(sim._agent_knowledge["김봉남"], {"채민경", "김미경"})
            self.assertEqual(sim._agent_knowledge["채민경"], {"김봉남", "김미경"})

    def test_agent_without_relationships_knows_nobody_once_feature_is_on(self):
        # 관계 기능이 켜지면(누군가 관계를 명시) 관계를 안 쓴 에이전트는 명시한
        # 상대가 없으므로 아무와도 아는 사이가 아니다 — 같은 방에서 만나면 stranger.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, rels={"김봉남": {"채민경": "아내"},
                                          "채민경": {"김봉남": "남편"}})
            self.assertEqual(sim._agent_knowledge["김미경"], set())
            self.assertEqual(sim._agent_knowledge["김봉남"], {"채민경"})

    def test_no_relationships_anywhere_means_everyone_is_acquainted(self):
        # 관계를 아무도 안 쓰면(기능 미사용) 구 `groups` 미설정 기본값 그대로 —
        # 전원이 아는 사이라 stranger_N 체계 자체가 발동하지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, rels={})
            self.assertEqual(sim._agent_knowledge["김미경"], {"김봉남", "채민경"})
            self.assertEqual(sim._agent_knowledge["김봉남"], {"채민경", "김미경"})

    def test_situation_context_labels_known_people(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(
                tmp,
                agent_locations={"김봉남": "거실", "채민경": "거실", "김미경": "안방"},
                location_graph=[dict(n) for n in _ZONED_NODES],
            )
            known, strangers = sim._compute_wave_targets("김봉남")
            text = sim._build_situation_context("김봉남", known, strangers)
            self.assertIn('아는 사람: 채민경 (ID: "채민경", 아내)', text)

    def test_situation_context_is_unchanged_without_relationships(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(
                tmp, rels={},
                agent_locations={"김봉남": "거실", "채민경": "거실", "김미경": "안방"},
                location_graph=[dict(n) for n in _ZONED_NODES],
            )
            known, strangers = sim._compute_wave_targets("김봉남")
            text = sim._build_situation_context("김봉남", known, strangers)
            self.assertIn('아는 사람: 채민경 (ID: "채민경")', text)

    def test_dangling_and_self_keys_are_dropped_with_a_warning(self):
        # 시나리오 편집기에서 에이전트 이름(key)을 바꾸면 남의 relationships 에
        # 옛 이름이 남는다. 존재하지 않는 ID 를 지목하라고 가르치면 안 되므로
        # 계약·knowledge 양쪽에서 빼되, raise 하지 않고 경고만 남긴다.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertLogs("ABM.simulation.core", level="WARNING") as cm:
                sim, agents = self._sim(tmp, rels={
                    "김봉남": {"채민경": "아내", "없는사람": "유령", "김봉남": "나"},
                })
            joined = "\n".join(cm.output)
            self.assertIn("없는사람", joined)
            self.assertIn("자기 자신", joined)

            contract = agents["김봉남"].engine_contract
            self.assertIn('- 채민경 (ID: "채민경") — 당신의 아내', contract)
            self.assertNotIn("없는사람", contract)
            self.assertNotIn("유령", contract)
            self.assertEqual(sim._agent_relationships["김봉남"], {"채민경": "아내"})
            self.assertNotIn("없는사람", sim._agent_knowledge["김봉남"])
            problems = sim._verify_engine_contract()
            self.assertTrue(any("없는사람" in p for p in problems))

    def test_one_directional_relationship_warns_but_does_not_drop(self):
        # a→b 는 있는데 b→a 가 없으면 b 는 a 를 낯선 이로 본다. "각자 자기 시점"
        # 이라 오류는 아니지만 대개 config 실수라 경고만 낸다 (계약에서 빼지 않는다).
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertLogs("ABM.simulation.core", level="WARNING") as cm:
                sim, agents = self._sim(tmp, rels={"김봉남": {"채민경": "아내"}})
            joined = "\n".join(cm.output)
            self.assertIn("김봉남→채민경", joined)
            self.assertIn("낯선 이", joined)
            # 관계는 그대로 살아 있다 — 경고일 뿐 제거 아님
            self.assertIn("당신의 아내", agents["김봉남"].engine_contract)
            self.assertEqual(sim._agent_relationships["김봉남"], {"채민경": "아내"})

    def test_symmetric_relationships_do_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, rels={
                "김봉남": {"채민경": "아내"}, "채민경": {"김봉남": "남편"},
            })
            self.assertFalse([d for d in sim._dangling_relationships if "낯선 이" in d])

    def test_restored_knowledge_never_drops_the_relationship_seed(self):
        # /resume·/load 는 스냅샷의 knowledge 로 덮어쓴다. 저장된 run 의 시나리오에
        # 관계를 새로 추가한 뒤 재개하면, 계약엔 "아내"라고 쓰여 있는데 knowledge 엔
        # 없어 같은 방에서 stranger_N 으로 보이는 모순이 생긴다 — 관계는 config 사실
        # 이므로 복원 후에도 항상 known 이어야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, rels={"김봉남": {"채민경": "아내"}})
            sim.restore_agent_state({"김봉남": {"knowledge": ["김미경"]}})
            self.assertEqual(sim._agent_knowledge["김봉남"], {"김미경", "채민경"})

    def test_agent_config_schema_defaults_to_an_empty_map(self):
        from backend.api.simulation.schemas import AgentConfig

        self.assertEqual(AgentConfig(name="x", system_prompt="y").relationships, {})
        self.assertEqual(
            AgentConfig(name="x", system_prompt="y",
                        relationships={"b": "아내"}).relationships,
            {"b": "아내"},
        )


class RelationshipRestorePathTests(unittest.TestCase):
    """`/load` 도 관계 지도를 엔진에 넘긴다 (`/resume` 은 ResumeContinueWaveBaseTests).

    관계 계약은 저장되지 않고 실행 시점에 config 로부터 매번 새로 만들어진다 —
    지도/시간/감염 계약과 정확히 같은 원칙이다. 복원 경로가 이 인자를 빠뜨리면
    `/start` 로 시작한 시뮬레이션에만 관계가 붙고 `/load` 로 되살린 같은 시나리오는
    관계 없이 돌아간다(사용자는 알 방법이 없다).
    """

    def _load(self, cfg):
        from unittest import mock
        import ABM.agent as abm_agent
        import ABM.simulation as abm_simulation
        import ABM.db as abm_db
        import ABM.memory_compressor as abm_mc
        from backend.api.simulation.runtime import load as load_mod

        captured = {}

        class FakeAgent:
            def __init__(self, *a, **k):
                self.memory = []
                self._memory_block = None

        class FakeSim:
            def __init__(self, *a, **k):
                captured.update(k)
                self.agents            = {}
                self.background_log    = []
                self.shared_log        = []
                self._pending_wave     = None
                self._agent_infection  = {}
            def restore_agent_state(self, s): pass

        class FakeDB:
            def get_run(self, rid):
                return {"config_json": cfg.model_dump_json(), "start_wave": 0,
                        "total_waves": 0, "scenario_id": "scn",
                        "scenario_name": "시나리오", "active_agents_json": None,
                        "pending_wave_json": None, "elapsed_minutes": 0}
            def get_agent_snapshots(self, rid): return {}
            def get_agent_states(self, rid):    return {}
            def get_run_log(self, rid):         return []

        sim_runtime._sim["status"] = "idle"
        with mock.patch.object(load_mod, "get_sim_db", lambda: FakeDB()), \
             mock.patch.object(load_mod, "_make_llm", lambda *a, **k: None), \
             mock.patch.object(load_mod, "_make_agent_llm_map", lambda *a, **k: {}), \
             mock.patch.object(abm_agent, "Agent", FakeAgent), \
             mock.patch.object(abm_simulation, "Simulation", FakeSim), \
             mock.patch.object(abm_db, "SimDB", lambda *a, **k: None), \
             mock.patch.object(abm_mc, "build_memory_block", lambda *a, **k: None):
            resp = load_mod.load_simulation("prev-run")
        return resp, captured

    def test_load_forwards_the_relationship_map(self):
        cfg = SimStartConfig(
            agents=[AgentConfig(name="a", system_prompt="너는 a다.",
                                relationships={"b": "아내"}),
                    AgentConfig(name="b", system_prompt="너는 b다.")],
            background="테스트", start_agent="a",
        )
        resp, cap = self._load(cfg)
        self.assertEqual(resp["status"], "loaded")
        self.assertEqual(cap.get("agent_relationships"), {"a": {"b": "아내"}, "b": {}})

    def test_load_without_relationships_forwards_empty_maps(self):
        cfg = SimStartConfig(
            agents=[AgentConfig(name="a", system_prompt="너는 a다.")],
            background="테스트", start_agent="a",
        )
        _, cap = self._load(cfg)
        self.assertEqual(cap.get("agent_relationships"), {"a": {}})

    def test_load_forwards_state_categories_and_zone_travel_minutes(self):
        # headless.py/resume.py와 같은 이유 — 빠뜨리면 /start로는 상태(수면·이동)
        # 기능이 걸리고 /load로 되살린 실행에서만 조용히 꺼진다.
        custom_states = [{"id": "nap", "label": "낮잠", "min_minutes": 20, "max_minutes": 40}]
        cfg = SimStartConfig(
            agents=[AgentConfig(name="a", system_prompt="너는 a다.")],
            background="테스트", start_agent="a",
            state_categories=custom_states,
            zone_travel_min_minutes=7, zone_travel_max_minutes=15,
        )
        _, cap = self._load(cfg)
        # completion_style 생략 → 기본값 "completive"(기존 문구)로 하이드레이트.
        self.assertEqual(cap.get("state_categories"),
                         [{**custom_states[0], "completion_style": "completive"}])
        self.assertEqual(cap.get("zone_travel_min_minutes"), 7)
        self.assertEqual(cap.get("zone_travel_max_minutes"), 15)


class LoadLocationSyncTests(unittest.TestCase):
    """`/load` 응답에 복원된 위치를 실어 보낸다.

    /load 는 스레드 없이 이 요청 안에서 restore_agent_state()까지 끝나 있으므로
    응답에 곧바로 실을 수 있다 — 안 실으면 프론트의 initLocationMap()/
    renderAgentCards()가 시나리오 설정의 초기 위치로 지도·카드를 그려
    "불러왔더니 위치가 리셋된 것처럼 보이는" 문제가 생긴다.
    """

    def _load(self, cfg, *, agent_location=None):
        from unittest import mock
        import ABM.agent as abm_agent
        import ABM.simulation as abm_simulation
        import ABM.db as abm_db
        import ABM.memory_compressor as abm_mc
        from backend.api.simulation.runtime import load as load_mod

        class FakeAgent:
            def __init__(self, *a, **k):
                self.memory = []
                self._memory_block = None

        class FakeSim:
            def __init__(self, *a, **k):
                self.agents           = {}
                self.background_log   = []
                self.shared_log       = []
                self._pending_wave    = None
                self._agent_infection = {}
                if agent_location is not None:
                    self._agent_location = dict(agent_location)
            def restore_agent_state(self, s): pass

        class FakeDB:
            def get_run(self, rid):
                return {"config_json": cfg.model_dump_json(), "start_wave": 0,
                        "total_waves": 0, "scenario_id": "scn",
                        "scenario_name": "시나리오", "active_agents_json": None,
                        "pending_wave_json": None, "elapsed_minutes": 0}
            def get_agent_snapshots(self, rid): return {}
            def get_agent_states(self, rid):    return {}
            def get_run_log(self, rid):         return []

        sim_runtime._sim["status"] = "idle"
        with mock.patch.object(load_mod, "get_sim_db", lambda: FakeDB()), \
             mock.patch.object(load_mod, "_make_llm", lambda *a, **k: None), \
             mock.patch.object(load_mod, "_make_agent_llm_map", lambda *a, **k: {}), \
             mock.patch.object(abm_agent, "Agent", FakeAgent), \
             mock.patch.object(abm_simulation, "Simulation", FakeSim), \
             mock.patch.object(abm_db, "SimDB", lambda *a, **k: None), \
             mock.patch.object(abm_mc, "build_memory_block", lambda *a, **k: None):
            return load_mod.load_simulation("prev-run")

    def _cfg(self):
        return SimStartConfig(
            agents=[AgentConfig(name="a", system_prompt="너는 a다.", location="거실")],
            background="테스트", start_agent="a",
        )

    def test_load_response_includes_restored_agent_locations(self):
        resp = self._load(self._cfg(), agent_location={"a": "부엌"})
        self.assertEqual(resp["agent_locations"], {"a": "부엌"})

    def test_load_response_defaults_to_empty_when_sim_lacks_location_attr(self):
        # 구버전/테스트 더블처럼 _agent_location 자체가 없어도 500 이 나면 안 된다.
        resp = self._load(self._cfg(), agent_location=None)
        self.assertEqual(resp["agent_locations"], {})


class RelationshipOptOutTests(unittest.TestCase):
    """**relationships 를 쓰지 않는 시나리오는 완전히 불변**이어야 한다.

    관계 기능은 opt-in 이다. 필드를 비워 둔 시나리오에서 계약 문자열이 한 글자라도
    달라지면 프리즈 템플릿 비교·골든 파일·기존 프롬프트 튜닝이 전부 흔들린다.
    """

    def _contracts(self, tmp, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192,
                           extra_fields=_FIELDS) for k in ("a", "b")}
        Simulation(agents, _BACKGROUND, tmp, **kw)
        return {k: (ag.engine_contract,
                    ag.get_system_message(["b"], {"b": "비"})["content"])
                for k, ag in agents.items()}

    def test_omitted_and_empty_relationships_render_identically(self):
        with tempfile.TemporaryDirectory() as tmp:
            omitted = self._contracts(tmp, location_graph=[dict(n) for n in _ZONED_NODES],
                                      time_per_wave=30)
            empty   = self._contracts(tmp, location_graph=[dict(n) for n in _ZONED_NODES],
                                      time_per_wave=30, agent_relationships={})
            per_agent_empty = self._contracts(
                tmp, location_graph=[dict(n) for n in _ZONED_NODES],
                time_per_wave=30, agent_relationships={"a": {}, "b": {}},
            )
        self.assertEqual(omitted, empty)
        self.assertEqual(omitted, per_agent_empty)

    def test_no_relationship_block_appears_anywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._contracts(tmp, time_per_wave=30)
        for contract, assembled in out.values():
            self.assertNotIn("[아는 사람 (나와의 관계)]", contract)
            self.assertNotIn("[아는 사람 (나와의 관계)]", assembled)
            self.assertNotIn(" · ", assembled.split("[Important Output Format]")[-1])
        # 모든 에이전트가 같은 공유 계약을 받는다(= 예전 동작).
        self.assertEqual(out["a"][0], out["b"][0])

    def test_agent_relationships_defaults_to_empty(self):
        from ABM.agent import Agent

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(Agent("a", "너는 a다.", tmp).relationships, {})


class ZoneMeetHintTests(_MeetingSimHarness, unittest.TestCase):
    """[같은 구역의 다른 곳] 각 줄의 인라인 `→ 만나려면 move_to: "<ID>"` 힌트.

    정적 안내("move_to로 이동하세요")만으로는 모델이 장소명과 사람 ID 사이에서
    갈렸다. 지목해야 할 **정확한 입력값**을 그 사람 줄에 붙여준다.
    """

    def _situation(self, sim, key):
        known, strangers = sim._compute_wave_targets(key)
        return sim._build_situation_context(
            key, known, strangers, sim._compute_zone_awareness(key),
        )

    def _sim(self, tmp, locations, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        groups = kw.pop("agent_groups", None)
        locations = dict(locations)
        if groups is not None:
            rels, extra = _groups_to_relationships(groups, anchor_location="밖")
            kw.setdefault("agent_relationships", rels)
            locations.update(extra)
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in locations}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            agent_locations=locations,
            location_graph=self.LOCATION_GRAPH, **kw,
        )

    def test_known_person_elsewhere_gets_inline_move_to_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": "X", "b": "Z"})
            text = self._situation(sim, "a")
            self.assertIn('- b (ID: "b") — Z  → 만나려면 move_to: "b"', text)

    def test_stranger_elsewhere_is_hinted_by_stranger_id_not_real_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": "X", "b": "Z"},
                            agent_groups={"a": ["가족"], "b": ["이웃"]})
            text = self._situation(sim, "a")
            self.assertIn('→ 만나려면 move_to: "stranger_1"', text)
            # 실명은 지목 수단으로 노출되지 않는다(_resolve_meet_target의 인지 규칙).
            self.assertNotIn('move_to: "b"', text)

    def test_existing_meeting_lock_suppresses_the_hint(self):
        # 이미 그 사람을 만나러 가는 중이면 "만나러 이동 중" 줄이 상태를 보여주므로
        # 같은 사람에 대한 힌트는 중복이라 붙이지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": "X", "b": "Z", "c": "W"})
            sim._meeting_intent["a"] = "b"
            text = self._situation(sim, "a")
            self.assertIn("을(를) 만나러 이동 중", text)
            self.assertNotIn('만나려면 move_to: "b"', text)
            # 다른 사람(c)에 대한 힌트는 그대로 남는다.
            self.assertIn('만나려면 move_to: "c"', text)


class _DirectorLLM:
    """system 에이전트(디렉터)와 일반 에이전트 응답을 함께 처리하는 스텁 LLM."""

    def __init__(self):
        self.agent_calls: list[tuple[str, str]] = []    # (system_text, user_text)
        self.director_calls: list[str] = []             # user_text

    def __call__(self, messages, max_tokens=None, **kw):
        sys_text  = messages[0].get("content", "") if messages else ""
        user_text = "\n".join(m.get("content", "") for m in messages[1:])
        if "[현재 Wave:" in user_text:
            self.director_calls.append(user_text)
            n = len(self.director_calls)
            return json.dumps({
                "interventions": [{"targets": ["a"], "message": f"디렉터 자극 {n}"}],
                "director_memo": "",
                "reason":        "테스트",
            }), "", {}
        self.agent_calls.append((sys_text, user_text))
        return json.dumps({
            "content": "...", "action_note": "", "target": "self",
            "move_to": None, "update_appearance": None,
        }), "", {}


class ClockDayIndexTests(unittest.TestCase):
    """시각 라벨의 일차(시뮬레이션 시작일 = 1일차) — 매 턴 시계·상태 해제 시각·내보내기 공통."""

    def test_format_sim_time_prefixes_the_absolute_day(self):
        from ABM.simulation._constants import format_sim_day_period, format_sim_time
        total = 6 * 1440 + 22 * 60 + 19                  # 월요일 시작 → 7일차 일요일 22:19
        self.assertEqual(format_sim_time(total, 0), "7일차 일요일 오후 10시 19분")
        self.assertEqual(format_sim_time(0, 0), "1일차 월요일 오전 0시 00분")
        # 압축 구획 머리와 같은 일차를 가리킨다.
        self.assertTrue(format_sim_day_period(total, 0).startswith("7일차 일요일"))

    def test_old_log_fallback_uses_the_same_format(self):
        from ABM.export.labels import sim_time_label
        from ABM.simulation._constants import format_sim_time
        label = sim_time_label(50, time_mode="fixed", time_per_wave=30,
                               sim_start_time="09:00", sim_start_weekday="fri")
        self.assertEqual(label, format_sim_time(9 * 60 + 50 * 30, 4))
        self.assertTrue(label.startswith("2일차 토요일"))

    def test_time_contract_tells_the_agent_to_read_the_day_from_the_clock(self):
        from ABM.prompt_contract import build_time_contract
        contract = build_time_contract(time_enabled=True)
        self.assertIn("[현재 시각: N일차 요일", contract)
        self.assertIn("1일차 기준", contract)
        self.assertIn("일차와 요일이 자동으로 다음 날로", contract)


class SystemAgentTimeAndOrderTests(unittest.TestCase):
    """디렉터(system 에이전트)의 실행 시점과 시각 주입.

    핵심 불변식 2가지:
      1. 디렉터는 wave **시작**에 돈다 — 개입이 그 wave에서 소비되므로 emit의
         `wave`, 반응 wave, 표시 시각이 셋 다 일치한다. 예전엔 루프 끝에서 돌아
         한 wave 어긋났다.
      2. 디렉터가 보는 시각은 에이전트가 보는 시각과 **글자 단위로 같다** —
         갈라지면 world_event가 "벽시계 8시"를 치는데 에이전트는 6:45를 본다.
    """

    def _run(self, tmp, *, waves=3, interval=1, threshold=3, **sim_kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        llm    = _DirectorLLM()
        agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=8192)}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=llm,
            system_agent={"enabled": True, "intervention_interval": interval,
                          "silence_threshold": threshold, "display_name": "내레이터"},
            **sim_kw,
        )
        emitted: list[tuple[str, dict]] = []
        sim._emit = lambda t, d: emitted.append((t, d))
        sim.run("a", max_waves=waves, step_delay=0.0)
        return sim, llm, emitted

    def test_director_runs_before_wave_start_and_skips_wave_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, emitted = self._run(tmp, waves=3)

            seq = [(t, d.get("wave")) for t, d in emitted
                   if t in ("wave_start", "system_intervention")]
            self.assertEqual(
                seq,
                [("wave_start", 0),
                 ("system_intervention", 1), ("wave_start", 1),
                 ("system_intervention", 2), ("wave_start", 2)],
            )

    def test_intervention_is_consumed_in_the_same_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(tmp, waves=3)

            # 에이전트는 wave마다 정확히 한 번 호출된다(a 혼자, 전원 재투입).
            self.assertEqual(len(llm.agent_calls), 3)
            self.assertNotIn("디렉터 자극", llm.agent_calls[0][1])   # wave 0
            self.assertIn("디렉터 자극 1", llm.agent_calls[1][1])    # wave 1
            self.assertIn("디렉터 자극 2", llm.agent_calls[2][1])    # wave 2

    def test_interval_selects_the_same_waves_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, emitted = self._run(tmp, waves=7, interval=3)
            waves = [d["wave"] for t, d in emitted if t == "system_intervention"]
            self.assertEqual(waves, [3, 6])

    def test_silence_threshold_keeps_its_meaning_after_the_reorder(self):
        """디렉터가 wave **시작**에 돌면 `_last_spoke_wave`는 wave_num-1까지만
        반영돼 있다(turn.py가 발화 후 갱신). 그래서 침묵 판정도 (wave_num-1)
        기준이어야 디렉터가 wave 끝에서 돌던 이전 배치와 임계값 의미가 같다.
        보정이 없으면 실효 임계값이 1 줄어, threshold=1에서 **직전 wave에 말한**
        에이전트도 침묵으로 잡힌다(M-1 회귀)."""
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(tmp, waves=4, interval=1, threshold=1)
            # a는 _DirectorLLM 상 매 wave 발화한다. threshold=1("직전 wave 미발화 =
            # 침묵")인데 a는 직전 wave에 늘 말했으므로 어떤 디렉터 호출에서도
            # 침묵 목록에 없어야 한다.
            self.assertTrue(llm.director_calls)
            for call in llm.director_calls:
                silent_block = call.split("[침묵 중인 에이전트")[1].split("[고립된 에이전트")[0]
                self.assertIn("없음", silent_block)
                self.assertNotIn('"a"', silent_block)

    def test_director_sees_the_same_clock_as_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(
                tmp, waves=3, sim_start_time="06:45", sim_start_weekday="wed",
                time_per_wave=30,
            )
            # wave 1 → 06:45 + 30분
            self.assertIn("[현재 시각]\n1일차 수요일 오전 7시 15분", llm.director_calls[0])
            self.assertIn("[현재 시각: 1일차 수요일 오전 7시 15분]", llm.agent_calls[1][1])
            # wave 2 → 06:45 + 60분
            self.assertIn("[현재 시각]\n1일차 수요일 오전 7시 45분", llm.director_calls[1])
            self.assertIn("[현재 시각: 1일차 수요일 오전 7시 45분]", llm.agent_calls[2][1])

    def test_agent_clock_carries_the_day_index_across_midnight(self):
        # 요일만 주면 7일차 "일요일"과 배경의 "오늘(월요일, 1일차)"을 엮어 날짜를 착각한다
        # (v16 case1 `ba39a953` W1076). 매 턴 [현재 시각]에 일차가 붙어 자정에 함께 넘어가야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(
                tmp, waves=3, sim_start_time="23:15", sim_start_weekday="sun",
                time_per_wave=30,
            )
            prompts = "\n".join(c[1] for c in llm.agent_calls)
            self.assertIn("[현재 시각: 1일차 일요일 오후 11시 45분]", prompts)
            self.assertIn("[현재 시각: 2일차 월요일 오전 0시 15분]", prompts)

    def test_time_section_is_omitted_when_time_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(tmp, waves=2, time_per_wave=0)
            self.assertTrue(llm.director_calls)
            for user_msg in llm.director_calls:
                # 섹션 헤더는 자기 줄을 차지한다. 규칙 문구 안의 "[현재 시각]"
                # 언급("위 [현재 시각]만을 참조")과 구분하려고 개행까지 본다.
                self.assertNotIn("[현재 시각]\n", user_msg)
                self.assertNotIn("오전", user_msg)

    def test_director_rules_forbid_inventing_clocks_and_physical_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._run(tmp, waves=2, time_per_wave=30)
            rules = llm.director_calls[0]
            self.assertIn("시각·시계·시간을 임의로 지어내지 말 것", rules)
            self.assertIn("완료된 행동·없던 사물·물리적 상태 변화를 만들어내지 마십시오", rules)
            self.assertIn("느껴진다", rules)

    def test_director_off_is_unaffected(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            llm    = _DirectorLLM()
            agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=8192)}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            )
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=3, step_delay=0.0)

            self.assertEqual(llm.director_calls, [])
            self.assertFalse([t for t, _ in emitted if t == "system_intervention"])


class AgentStatusUnitTests(unittest.TestCase):
    """에이전트 상태(수면·이동 등)의 저장·조회·진입·만료 (ABM/simulation/status.py).

    발화/인지 억제에 실제로 개입하는 지점은 세 곳뿐이다 — `_same_room`(양방향
    대칭), 재투입 `wakeable` 후보, "전원 재투입" 시간 점프. 이 클래스는 그
    아래 순수 로직(카테고리 해석·진입·만료)만 단위 테스트한다. 통합(같은 방
    판정·재투입 배제·zone 이동)은 `ZoneTravelStateTests`/`SelfDeclaredStateTests`.
    """

    def _sim(self, tmp, *, state_categories=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=lambda *a, **kw: ("", "", {}),
            state_categories=state_categories,
        )

    def test_resolve_state_category_falls_back_to_first_row_not_a_magic_id(self):
        # time_categories와 같은 이유 — id는 화면에 안 보이는 순수 내부 키라
        # 알 수 없는 id는 다른 위치의 "sleep" 행을 찾아가는 대신 첫 행으로 간다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[
                {"id": "first",  "label": "첫 번째", "min_minutes": 9, "max_minutes": 9},
                {"id": "sleep",  "label": "라벨을 다른 뜻으로 바꿔놓음", "min_minutes": 77, "max_minutes": 77},
            ])
            self.assertEqual(sim._resolve_state_category("hallucinated")["id"], "first")
            self.assertEqual(sim._resolve_state_category("sleep")["id"], "sleep")

    def test_resolve_state_category_empty_list_means_feature_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[])
            self.assertIsNone(sim._resolve_state_category("sleep"))
            self.assertIsNone(sim._resolve_state_category(None))

    def test_enter_state_self_declared_draws_within_category_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[
                {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
            ])
            minutes = sim._enter_state("a", 1000, category_id="sleep")
            self.assertEqual(minutes, 300)
            self.assertEqual(sim._agent_status["a"],
                             {"state": "sleep", "until_elapsed": 1300})

    def test_enter_state_redeclare_of_same_active_state_keeps_the_existing_timer(self):
        # 사용자 설계: "이전 타이머가 남아 있는 상태에서 누군가에 의해 상태가
        # 해지될 수 있을 때 판단을 다시 하는 것으로, 타이머 변경 없이 이어서
        # 진행" — 같은 상태를 다시 선언해도(개입으로 턴을 받았지만 "계속
        # 유지"를 택한 경우) 이미 진행 중인 타이머는 그대로다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[
                {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
            ])
            sim._enter_state("a", 1000, category_id="sleep")
            self.assertEqual(sim._agent_status["a"]["until_elapsed"], 1300)

            # 아직 안 끝난 시점(1000~1300 사이)에 같은 카테고리를 다시 선언 —
            # 새로 뽑지 않고 반환값 None(변경 없음), 타이머도 그대로.
            result = sim._enter_state("a", 1050, category_id="sleep")
            self.assertIsNone(result)
            self.assertEqual(sim._agent_status["a"]["until_elapsed"], 1300)

    def test_enter_state_redeclare_after_expiry_draws_a_fresh_timer(self):
        # 타이머가 실제로 끝난 뒤(또는 애초에 상태가 없었을 때) 다시 진입하는
        # 경우는 새로 뽑아야 한다 — "타이머가 끝나서 그 때 다시 같이 상태에
        # 진입한다고 하면 그 때 다시 타이머를 뽑으면 될거 같아".
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[
                {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
            ])
            sim._enter_state("a", 1000, category_id="sleep")
            self.assertEqual(sim._agent_status["a"]["until_elapsed"], 1300)

            # 1300 시점(경계 = 이미 만료)에 다시 선언 — 새 타이머를 뽑는다.
            result = sim._enter_state("a", 1300, category_id="sleep")
            self.assertEqual(result, 300)
            self.assertEqual(sim._agent_status["a"]["until_elapsed"], 1600)

    def test_enter_state_redeclare_with_a_different_category_is_a_real_transition(self):
        # 같은 상태 유지가 아니라 다른 상태로 전환하는 경우는 재선언이 아니라
        # 진짜 전환이다 — 기존처럼 새 타이머를 뽑아야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[
                {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
                {"id": "busy",  "label": "용무", "min_minutes": 20,  "max_minutes": 20},
            ])
            sim._enter_state("a", 1000, category_id="sleep")
            self.assertEqual(sim._agent_status["a"]["until_elapsed"], 1300)

            result = sim._enter_state("a", 1050, category_id="busy")
            self.assertEqual(result, 20)
            self.assertEqual(sim._agent_status["a"],
                             {"state": "busy", "until_elapsed": 1070})

    def test_enter_state_self_declared_returns_none_when_categories_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[])
            self.assertIsNone(sim._enter_state("a", 0, category_id="sleep"))
            self.assertNotIn("a", sim._agent_status)

    def test_enter_state_world_provided_uses_explicit_minutes_and_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            minutes = sim._enter_state("a", 100, minutes=15, state="traveling",
                                       arrival_location="거실")
            self.assertEqual(minutes, 15)
            self.assertEqual(sim._agent_status["a"], {
                "state": "traveling", "until_elapsed": 115, "arrival_location": "거실",
            })

    def test_agent_unavailable_and_traveling_reflect_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            sim._enter_state("a", 0, minutes=10, state="sleep")
            self.assertTrue(sim._agent_unavailable("a", 5))
            self.assertFalse(sim._agent_traveling("a", 5))   # sleep, not traveling
            self.assertFalse(sim._agent_unavailable("a", 10))  # 정확히 경계 시점 = 해제
            self.assertFalse(sim._agent_unavailable("a", 11))

    def test_expire_agent_states_removes_only_what_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 10}
            sim._agent_status["b"] = {"state": "busy",  "until_elapsed": 100}
            expired = sim._expire_agent_states(10)
            self.assertEqual(set(expired), {"a"})
            self.assertNotIn("a", sim._agent_status)
            self.assertIn("b", sim._agent_status)

    def test_export_restore_rebases_status_anchor_like_infection(self):
        # 감염 상태 복원과 같은 원칙 — until_elapsed(절대 앵커)를 그대로 믿지
        # 않고 저장 시점 기준 **남은 분**만 넘겨, 복원 쪽이 새 run의 원점 기준
        # (elapsed_minutes_init)으로 다시 앵커를 잡는다. 그래야 재개 후에도
        # "몇 분 뒤 깨어날지"가 그대로 이어진다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            sim._enter_state("a", 100, minutes=500, state="sleep")  # until_elapsed=600
            sim._elapsed_minutes = 400                              # 저장 시점 '지금'

            state = sim.export_agent_state()
            saved = state["a"]["status"]
            self.assertEqual(saved["remaining_minutes"], 200)       # 600 - 400
            self.assertEqual(saved["state"], "sleep")
            self.assertNotIn("until_elapsed", saved)

            fresh = self._sim(tmp)
            fresh._elapsed_minutes = 400  # elapsed_minutes_init으로 복원된 새 run의 원점
            fresh.restore_agent_state(state)

            self.assertEqual(fresh._agent_status["a"]["state"], "sleep")
            self.assertEqual(fresh._agent_status["a"]["until_elapsed"], 600)  # 400 + 200
            self.assertTrue(fresh._agent_unavailable("a", 599))
            self.assertFalse(fresh._agent_unavailable("a", 600))

    def test_export_agent_state_omits_status_when_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            state = sim.export_agent_state()
            self.assertIsNone(state["a"]["status"])

    def test_earliest_status_clear_picks_the_minimum_or_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 500}
            sim._agent_status["b"] = {"state": "busy",  "until_elapsed": 200}
            self.assertEqual(sim._earliest_status_clear(["a", "b", "c"], 0), 200)
            self.assertIsNone(sim._earliest_status_clear(["c"], 0))
            # 이미 지난 상태는 후보에서 빠진다.
            self.assertIsNone(sim._earliest_status_clear(["a", "b"], 999))


class ZoneTravelStateTests(unittest.TestCase):
    """zone 경계를 건너는 이동(traveling) — 도착 알림 지연 + 양방향 인지 차단.

    배경: 딸이 학교에서 집으로 오는 중이어도 raw `_agent_location`은 hop
    적용 즉시 "거실"로 바뀐다. 아무 처리도 없으면 거실에 있는 가족이 아직
    도착 전인 딸을 그 즉시 타깃할 수 있다("도착도 안 했는데 target이 될 수
    있잖아"). `_same_room`/`_resolve_targets`/`_compute_wave_targets`가 모두
    `traveling` 상태를 보고 양방향으로 막아야 한다.
    """

    _GRAPH = [
        {"name": "거실", "connects_to": ["동네", "안방"], "zone": "집", "is_zone_entry": True},
        {"name": "안방", "connects_to": ["거실"], "zone": "집"},
        {"name": "동네", "connects_to": ["거실"], "is_exterior": True},
    ]

    def _sim(self, tmp, script, locations, *, zone_travel_min=10, zone_travel_max=20, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, location_graph=self._GRAPH,
            zone_travel_min_minutes=zone_travel_min, zone_travel_max_minutes=zone_travel_max,
            time_mode="variable",
            **kw,
        )

    def test_crossing_hop_enters_traveling_state_with_configured_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학교에서 출발.", "target": "self", "move_to": "거실"}]},
                {"a": "동네"},
                zone_travel_min=10, zone_travel_max=10,
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        # raw 위치는 기존처럼 즉시 갱신되지만(맵 표시용), traveling 상태로 묶인다.
        # until_elapsed는 이동이 시작된 시점(첫 wave 시작 = elapsed 0) 기준 절대값
        # 이다 — 활성 에이전트가 a 하나뿐이라 재투입 로직이 "전원 상태 해제 대기"로
        # 정확히 그 시점까지 시계를 이미 앞당겼을 수 있으므로(그 자체가 이번 기능의
        # 의도된 동작), 여기서는 sim._elapsed_minutes와 비교하지 않고 절대값만 본다.
        self.assertEqual(sim._agent_location["a"], "거실")
        st = sim._agent_status.get("a")
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "traveling")
        self.assertEqual(st["arrival_location"], "거실")
        self.assertEqual(st["until_elapsed"], 10)

    def test_crossing_hop_status_event_label_names_destination(self):
        # 이동 시작 emit 라벨은 `_status_display_label`(배너와 같은 정본)로 만든다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학교에서 출발.", "target": "self", "move_to": "거실"}]},
                {"a": "동네"},
                zone_travel_min=10, zone_travel_max=10,
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        enters = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "enter"]
        self.assertEqual(len(enters), 1)
        self.assertEqual(enters[0]["state"], "traveling")
        self.assertEqual(enters[0]["label"], "거실(으)로 이동 중")
        self.assertEqual(enters[0]["minutes"], 10)

    def test_arrival_announcement_is_deferred_not_immediate_but_fires_on_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학교에서 출발.", "target": "self", "move_to": "거실"}],
                 "b": [{"content": "...", "target": "self"}]},
                {"a": "동네", "b": "거실"},
                zone_travel_min=10, zone_travel_max=10,
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            # 이동을 시작한 바로 그 wave에는 아직 "도착했다"가 나가면 안 된다 —
            # raw 위치만 바뀌었을 뿐 실제로는 이동 시간이 남아 있다.
            b_incoming = sim._pending_wave.get("b", [])
            self.assertFalse(any("도착했다" in m.get("content", "") for m in b_incoming))
            self.assertIn("a", sim._agent_status)

            # 이동에 걸리는 시간(10분)이 다 찼다고 보고 직접 만료 처리하면, 그제서야
            # "도착했다" 알림이 지금(b가 실제로 있는 자리) 기준으로 만들어져야 한다.
            expired    = sim._expire_agent_states(sim._elapsed_minutes + 10)
            injections = sim._deferred_arrival_scene_injections(expired)

        self.assertIn("b", injections)
        self.assertIn("도착했다", injections["b"][0]["content"])

    def test_bystander_cannot_target_traveler_before_arrival(self):
        # 핵심 회귀: 거실에 있는 b가 "방금 거실로 온" a(아직 traveling)를
        # 직접 타깃해도 전달되지 않아야 한다 — raw 위치만 보면 이미 같은 방이다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학교에서 출발.", "target": "self", "move_to": "거실"}],
                 "b": [{"content": "...", "target": "self"},
                       {"content": "왔어?", "target": "a"}]},
                {"a": "동네", "b": "거실"},
                zone_travel_min=999, zone_travel_max=999,  # 절대 안 풀리게
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        self.assertTrue(sim._agent_traveling("a", sim._elapsed_minutes))
        # shared_log의 targets는 화자의 **원래 의도**(파싱된 target 필드)라 전달
        # 성공 여부와 무관하게 항상 "a"를 담고 있다 — 실제 배달 여부는 관계
        # 그래프(edges, _resolve_targets의 해석 결과)로만 확인할 수 있다.
        got = [e for e in sim.edges if e["source"] == "b" and e["target"] == "a"]
        self.assertFalse(got, "아직 도착 전인 a가 b의 직접 타깃을 받으면 안 된다")

    def test_scheduled_notify_does_not_force_a_turn_on_a_still_traveling_agent(self):
        # 외부 리뷰 Finding 1/6: 예약 이벤트(system_message)의 notified 강제
        # 편입은 next_wave의 hold 처리와 별개 경로라, 이동 중인데도 그 wave에
        # 바로 턴을 받아 "이미 도착한 것처럼" 서술하는 구멍이 있었다(실제
        # 실행 W82: 이동 중인 신짱구에게 "18:00 학원 끝났다" 알림이 그대로
        # 꽂혀 그 wave에 귀가 서사를 실행함). 도착 전까지는 이 강제 편입도
        # 막혀야 한다 — 단, memory 전달(사실 자체)은 이 필터와 무관하게
        # 그대로 이뤄져야 한다(도착 후 자연스럽게 반응할 근거가 남아야 함).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학원 끝나서 집에 왔어요!", "target": "self"}],
                 "b": [{"content": "...", "target": "self"}]},
                {"a": "거실", "b": "거실"},
                zone_travel_min=999, zone_travel_max=999,  # 절대 안 풀리게
            )
            # 이동을 실제로 트리거하는 wave 없이, 이미 이동 중인 상태를 직접
            # 구성한다 — 시간 판정/재투입 점프의 타이밍 불확실성을 배제하고
            # "notify 강제 편입"이라는 이 기능 하나만 결정론적으로 검증한다.
            sim._agent_status["a"] = {
                "state": "traveling", "until_elapsed": 999,
                "arrival_location": "거실", "pending_arrival_announcement": True,
            }
            sim._emit = lambda t, d: None
            sim.run(
                "b", max_waves=1, step_delay=0.0,
                events=[{"wave": 0, "type": "system_message",
                        "message": "18:00. 학원이 끝났다.", "targets": ["a"]}],
                resume_wave={"b": []},
            )

        # a는 여전히 이동 중이므로 이번 wave에 턴을 받으면 안 된다.
        a_spoke = [e for e in sim.shared_log if e.get("speaker") == "a"]
        self.assertEqual(a_spoke, [], f"이동 중인데 턴을 받음: {a_spoke}")
        # 그러나 알림 자체(사실)는 memory에 그대로 전달돼야 한다 — 도착 후
        # 자연스럽게 반응할 근거가 남는다.
        mem = [m.get("content", "") for m in sim.agents["a"].memory]
        self.assertTrue(any("18:00. 학원이 끝났다." in c for c in mem),
                        f"알림 자체가 memory에 안 남음: {mem}")
        # 상태 자체는 그대로 유지(막 만들어둔 값 그대로).
        self.assertIn("a", sim._agent_status)

    def test_direct_message_blocked_during_travel_even_via_1wave_grace(self):
        # 외부 리뷰에서 코드 재현으로 확인된 구멍: 직전 wave 시작 시점엔 같은
        # 방이었다가(1-wave 유예 조건 성립) 바로 그 wave에 zone 경계를 넘어
        # 이동을 시작하면, `_can_address`가 `_recently_co_located`를 먼저 봐서
        # traveling 체크(`_same_loc` 안)까지 가지 않고 통과시켜버렸다 — 집을
        # "나서는" 쪽에서 발생하는 문제라, "들어오는" 쪽을 다루는 위 테스트와는
        # 반대 방향이다.
        #
        # 목적지가 **외부(exterior) 공간이면 안 된다** — `_recently_co_located`
        # 는 "현재 위치가 외부"만으로도 이미 False를 반환하므로(격리 우선 규칙),
        # 그 경로로 우연히 막히면 이 테스트가 traveling 가드 자체를 검증하지
        # 못한다. 그래서 표준 _GRAPH 대신 목적지가 **내부 zone**인 그래프를 쓴다.
        _GRAPH_TWO_INTERIOR_ZONES = [
            {"name": "거실",   "connects_to": ["옆집"], "zone": "우리집", "is_zone_entry": True},
            {"name": "옆집",   "connects_to": ["거실"], "zone": "옆집",   "is_zone_entry": True},
        ]
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        script = {
            "a": [{"content": "옆집 다녀올게.", "target": "self", "move_to": "옆집"},
                  {"content": "...", "target": "self"}],
            "b": [{"content": "...", "target": "self"},
                  {"content": "빨리 와!", "target": "a"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations={"a": "거실", "b": "거실"},
                location_graph=_GRAPH_TWO_INTERIOR_ZONES,
                zone_travel_min_minutes=999, zone_travel_max_minutes=999,  # 절대 안 풀리게
                time_mode="variable",
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        self.assertTrue(sim._agent_traveling("a", sim._elapsed_minutes))
        # 목적지가 진짜 내부(exterior 아님)인지 재확인 — 아니면 이 테스트가
        # exterior 격리 규칙 덕에 우연히 통과했을 수 있다.
        self.assertNotIn(sim._agent_location["a"], sim._exterior_locations)
        got = [e for e in sim.edges if e["source"] == "b" and e["target"] == "a"]
        self.assertFalse(got, "1-wave 유예를 통해 이동 중인 a에게 말이 전달되면 안 된다")

    def test_message_queued_while_traveling_is_held_not_executed_then_released(self):
        # 외부 리뷰 Finding 1: 이미 routed/scene_injections로 next_wave에 실린
        # 메시지는 대상이 이동 중이어도 다음 wave에 정상 턴으로 실행됐다 —
        # "이동 중인데 이미 도착한 것처럼" 서술할 수 있는 구멍. 수신 자체를
        # 막는 대신 보류(hold)했다가 실제 도착 시점에 돌려줘야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                # wave 0: 같은 방(거실)에서 b가 a에게 직접 말을 걸면서, a는 동시에
                # 이동을 시작한다(라우팅은 이동 전 스냅샷이라 정상 배달됨).
                {"a": [{"content": "학교 간다.", "target": "self", "move_to": "동네"},
                       {"content": "...", "target": "self"}],
                 "b": [{"content": "잘 다녀와!", "target": "a"},
                       {"content": "...", "target": "self"}]},
                {"a": "거실", "b": "거실"},
                zone_travel_min=10, zone_travel_max=10,
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})

            # wave 0 종료 시점: a는 이동 중이라 "잘 다녀와!"가 next_wave로 바로
            # 안 가고 상태에 보류돼야 한다 — a가 그 다음 wave에 정상 턴을 받아
            # (아직 도착 전인데) 응답하면 안 되기 때문이다.
            self.assertNotIn("a", sim._pending_wave)
            st = sim._agent_status.get("a")
            self.assertIsNotNone(st)
            held = st.get("held_incoming") or []
            self.assertTrue(any("잘 다녀와" in m.get("content", "") for m in held))

            # 이동 시간이 다 찼다고 보고 만료 처리하면, 보류됐던 메시지가 본인
            # 것으로 돌아와야 한다(도착 알림과는 반대 방향).
            expired  = sim._expire_agent_states(sim._elapsed_minutes + 10)
            released = sim._release_held_incoming(expired)

        self.assertIn("a", released)
        self.assertTrue(any("잘 다녀와" in m.get("content", "") for m in released["a"]))

    def test_intra_zone_move_is_unaffected_no_travel_state(self):
        # 같은 zone 안(거실→안방)에서는 지금처럼 즉시 이동 — traveling 없음.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "안방으로.", "target": "self", "move_to": "안방"}]},
                {"a": "거실"},
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        self.assertEqual(sim._agent_location["a"], "안방")
        self.assertEqual(sim._agent_status, {})

    def test_zone_travel_disabled_when_max_minutes_zero(self):
        # 0 = 기능 비활성(다른 점프 캡과 같은 관례) — 기존 즉시 이동 동작 유지.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "학교에서 출발.", "target": "self", "move_to": "거실"}]},
                {"a": "동네"},
                zone_travel_min=0, zone_travel_max=0,
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        self.assertEqual(sim._agent_location["a"], "거실")
        self.assertEqual(sim._agent_status, {})


class SelfDeclaredStateTests(unittest.TestCase):
    """enter_state(수면·개인 용무) — LLM 출력 → 상태 진입 → 재투입 배제.

    직접 타깃팅(같은 방 사람이 알면서 말 걸기)은 재투입과 무관한 별개 경로이므로
    영향받지 않아야 한다 — 사용자가 명시적으로 정한 규칙("상대가 상태를 인지하고
    말을 걸었으면 전달되는 게 맞다").
    """

    def _sim(self, tmp, script, locations=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, time_mode="variable",
            **kw,
        )

    def test_enter_state_field_from_llm_output_sets_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"}]},
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        st = sim._agent_status.get("a")
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "sleep")

    def test_enter_state_emits_agent_status_change_event(self):
        # 관전 가능성(리뷰: "Markdown/DB 어디에도 상태 진입값이 없다") — 진입은
        # `_PERSIST_EVENTS`에 있는 이벤트로 나가야 SSE·DB·마크다운 내보내기
        # 어디서든 감사할 수 있다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"}]},
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        changes = [d for t, d in emitted if t == "agent_status_change"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["action"], "enter")
        self.assertEqual(changes[0]["agent"], "a")
        self.assertEqual(changes[0]["state"], "sleep")
        self.assertEqual(changes[0]["label"], "수면")
        self.assertEqual(changes[0]["minutes"], 300)
        self.assertIn("until_time_str", changes[0])

        from ABM.simulation.core import _PERSIST_EVENTS
        self.assertIn("agent_status_change", _PERSIST_EVENTS)

    def test_redeclaring_the_same_active_state_does_not_re_emit_enter(self):
        # 타이머가 안 바뀌면(재선언) 실제 변화가 없으므로 "enter" 이벤트도 다시
        # 나가면 안 된다 — 매번 개입받을 때마다 카드/피드에 새 진입 카드가
        # 스팸처럼 찍히는 걸 막는다. 아직 한참 안 끝난 상태를 직접 구성해
        # (전원 재투입의 "가장 이른 해제 시점까지 점프"가 경계에 걸리는 걸
        # 피해) 재선언 하나만 결정론적으로 본다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "으응... 조금만 더...", "target": "self",
                        "enter_state": "sleep"}]},
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 9999}
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        changes = [d for t, d in emitted if t == "agent_status_change"]
        self.assertEqual(changes, [], f"재선언인데 이벤트가 나감: {changes}")
        self.assertEqual(sim._agent_status["a"]["until_elapsed"], 9999)  # 타이머 그대로

    def test_state_clear_emits_agent_status_change_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": [{"content": "...", "target": "self"}]})
            # until_elapsed=0은 wave 0 시작 시점(now_elapsed=0)에 이미 만료된
            # 것으로 본다 — 만료 emit만 확인하면 되므로 정확히 그 경계를 쓴다.
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 0}
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        changes = [d for t, d in emitted if t == "agent_status_change"]
        self.assertTrue(any(c["action"] == "clear" and c["agent"] == "a" and c["state"] == "busy"
                            for c in changes))

    def test_sleeping_agent_excluded_from_passive_reinjection(self):
        # a는 자고 있고 b는 고립(대화 상대 없음) — a가 재투입 후보에서 빠지고
        # b 혼자만 다시 초대돼야 한다(전원 상태 잠금으로 잘못 판정되지 않음).
        # 연속 전원 침묵 2회째부터는 next_wave 에 소외 해당자만 넣으므로(W1 끝
        # `_pending_wave` 는 비어도 된다), "누가 다음 wave 에 실제로 말하는지"로
        # 본다 — W1 은 침묵 #1 재투입, W2 는 빈 wave 안전장치(가용 전원 = b).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"},
                       {"content": "...", "target": "self"}],
                 "b": [{"content": "...", "target": "self"},
                       {"content": "...", "target": "self"}]},
                {"a": "안방", "b": "거실"},
                location_graph=[
                    {"name": "안방", "connects_to": ["거실"]},
                    {"name": "거실", "connects_to": ["안방"]},
                ],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=3, step_delay=0.0, resume_wave={"a": [], "b": []})

        self.assertIn("a", sim._agent_status)  # 300분짜리라 아직 안 풀림
        for w in (1, 2):
            spk = {e.get("speaker") for e in sim.shared_log if e.get("wave") == w}
            self.assertEqual(spk, {"b"}, f"W{w}")
        self.assertNotIn("a", sim._pending_wave)

    def test_same_room_direct_message_to_sleeping_agent_still_delivered(self):
        # 핵심 설계 결정: 같은 방 사람이 자는 걸 알면서도 말을 걸면 전달돼야 한다
        # (sleep/busy는 _same_room 판정과 무관 — traveling과 다르다).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"},
                       {"content": "...",  "target": "self"}],
                 "b": [{"content": "...", "target": "self"},
                       {"content": "일어나!", "target": "a"}]},
                {"a": "거실", "b": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        got = [e for e in sim.edges if e["source"] == "b" and e["target"] == "a"]
        self.assertTrue(got, "같은 방에서 자는 걸 알고도 건 말은 전달돼야 한다")

    def test_all_active_agents_in_state_jumps_to_earliest_clear(self):
        # 전원이 상태로 묶여 있으면 idle 스케줄 랜덤값 대신 가장 이른 해제
        # 시점까지 정확히 점프해야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"}],
                 "b": [{"content": "일 본다.", "target": "self", "enter_state": "busy"}]},
                {"a": "안방", "b": "거실"},
                location_graph=[
                    {"name": "안방", "connects_to": ["거실"]},
                    {"name": "거실", "connects_to": ["안방"]},
                ],
                state_categories=[
                    {"id": "sleep", "label": "수면", "min_minutes": 500, "max_minutes": 500},
                    {"id": "busy",  "label": "용무", "min_minutes": 50,  "max_minutes": 50},
                ],
                idle_minutes_schedule=[9999],  # 랜덤 폴백이 쓰였으면 바로 티가 나게
            )
            jumps = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        idle_jumps = [d for d in jumps if d.get("mode") == "idle"]
        self.assertTrue(idle_jumps)
        self.assertEqual(idle_jumps[0]["minutes"], 50)  # busy(50) < sleep(500)
        self.assertEqual(idle_jumps[0]["reason"], "전원 상태(수면·이동 등) 해제 대기")

    def test_partial_state_lock_does_not_jump_to_the_locked_ones_clear_time(self):
        # 사용자가 실측한 버그: "전원 침묵"으로 판정됐다고 활성 에이전트 전원이
        # 상태 중인 건 아니다 — a만 수면(500분)에 들고 b는 아직 안 잤는데도(그냥
        # 고립돼 말이 안 닿았을 뿐) _earliest_status_clear가 a 한 명의 해제
        # 시점을 그대로 raw_jump로 써버리면, 아직 안 잔 b의 남은 저녁 시간까지
        # 통째로 건너뛴다(실제 사례: 22:53→03:38). 전원이 아니면 idle 스케줄의
        # 작은 조각(여기서는 42분)을 그대로 써야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"}],
                 "b": [{"content": "혼잣말.", "target": "self"}]},
                {"a": "안방", "b": "거실"},
                location_graph=[
                    {"name": "안방", "connects_to": ["거실"]},
                    {"name": "거실", "connects_to": ["안방"]},
                ],
                state_categories=[
                    {"id": "sleep", "label": "수면", "min_minutes": 500, "max_minutes": 500},
                ],
                idle_minutes_schedule=[42],
            )
            jumps = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            # W0: a 수면 선언 + b 독백 → 전원 침묵 #1(일반 시간 경로, b만 재투입). a 의 수면 진입은 세계 활동이지만
            # 그 뒤 깨어 있는 사람이 b 혼자라(혼자의 활동 규칙, 2026-10-13) 침묵으로 센다.
            # W1: b 독백 → 전원 침묵 #2 → idle 점프. a(잠김)만 있고 b는 안 잠긴
            # 상태라 a 의 해제 시점이 아니라 idle 스케줄 값이어야 한다.
            sim.run("a", max_waves=2, step_delay=0.0,
                    resume_wave={"a": [], "b": []})

        idle_jumps = [d for d in jumps if d.get("mode") == "idle"]
        self.assertEqual(len(idle_jumps), 1)
        self.assertEqual(idle_jumps[0]["wave"], 1)
        self.assertEqual(idle_jumps[0]["minutes"], 42)  # a(500분) 해제 시점 아님
        self.assertEqual(idle_jumps[0]["reason"], "연속 전원 침묵 2회")

    def test_state_locked_reinject_wakes_only_the_earliest_clearing_agent(self):
        # 실제 실행(v11)에서 확인된 문제: 전원이 상태로 묶이면 옛 코드는 활성
        # 에이전트 전원을 무조건 재투입해, 아직 해제 시점이 안 된 에이전트까지
        # 거의 같은 잠꼬대를 반복 재선언하게 만들었다(신짱구/신짱아가 같은 밤
        # 여러 번 "드르렁... 슛... 골!!!"류를 재선언). 이제는 가장 먼저 풀리는
        # 한 명(busy, 50분)만 다시 초대해야 하고, 아직 안 풀린 쪽(sleep, 500분)은
        # 이번엔 재투입되면 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"},
                       {"content": "...", "target": "self"}],
                 "b": [{"content": "일 본다.", "target": "self", "enter_state": "busy"},
                       {"content": "...", "target": "self"}]},
                {"a": "안방", "b": "거실"},
                location_graph=[
                    {"name": "안방", "connects_to": ["거실"]},
                    {"name": "거실", "connects_to": ["안방"]},
                ],
                state_categories=[
                    {"id": "sleep", "label": "수면", "min_minutes": 500, "max_minutes": 500},
                    {"id": "busy",  "label": "용무", "min_minutes": 50,  "max_minutes": 50},
                ],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        # wave 0에서 둘 다 상태 선언, wave 1에서 실제로 턴을 받은 사람만 본다
        # (`_pending_wave`는 wave 1 *다음*을 위해 다시 계산된 값이라 이 시점엔
        # 이미 기존 wakeable 필터가 자연히 a를 걸러내므로 fix 유무를 구분 못
        # 한다 — 대신 wave 1에 실제로 말을 한 사람이 누구였는지로 검증한다).
        wave1_speakers = {e.get("speaker") for e in sim.shared_log if e.get("wave") == 1}
        self.assertEqual(wave1_speakers, {"b"},
                         f"아직 안 풀린 a까지 재투입됨: {wave1_speakers}")
        # a는 500분짜리라 50분만 지난 시점엔 아직 상태 중이어야 한다.
        self.assertIn("a", sim._agent_status)

    def test_state_locked_reinject_falls_back_to_everyone_when_nobody_is_state_locked(self):
        # state_categories를 아예 안 쓰는(또는 상태가 하나도 안 걸린) 시나리오는
        # state_locked가 항상 빈 집합이라, 순수 고립(대화 상대 없음) 케이스의
        # 기존 "전원 재투입" 동작이 그대로 보존돼야 한다 — 회귀 없음 보증.
        # 침묵 #1 은 전원 재투입(W1), 침묵 #2 부터는 소외 해당자가 없어 next_wave
        # 가 비지만 다음 wave 시작의 빈 wave 안전장치가 전원을 부른다(W2).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "혼잣말.", "target": "self"}],
                 "b": [{"content": "혼잣말.", "target": "self"}]},
                {"a": "안방", "b": "거실"},
                location_graph=[
                    {"name": "안방", "connects_to": ["거실"]},
                    {"name": "거실", "connects_to": ["안방"]},
                ],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=3, step_delay=0.0,
                    resume_wave={"a": [], "b": []})

        for w in (1, 2):
            spk = {e.get("speaker") for e in sim.shared_log if e.get("wave") == w}
            self.assertEqual(spk, {"a", "b"}, f"W{w}")

    def test_clamp_time_jump_respects_earliest_state_clear_not_just_forced_silence(self):
        # 외부 리뷰 Finding 3: 완전한 침묵(forced_silence_reinject)이 아니라
        # 누군가 "..." 독백 하나라도 성공하면 시간 판정이 일반 AI/카테고리
        # 경로(_clamp_time_jump)로 빠진다 — 그 경로는 예전엔 상태 해제 시각을
        # 전혀 안 봐서, 짧은 busy(10~30분)가 곧 끝나야 하는데 다른 사람의
        # "깊은 잠" 독백만 보고 455분 같은 큰 값이 그대로 통과했다(실제 실행에서
        # 확인됨 — 씻으러 간 사람이 자기 방으로 못 돌아온 채 밤을 넘김).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": [{"content": "...", "target": "self"}]})
            # "a"가 busy 상태이고(예: 씻는 중), 10분 뒤 해제 예정이라고 가정.
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 10}
            jump, reason = sim._clamp_time_jump(455, {"a": {"success": True}}, any_reached=False)

        self.assertEqual(jump, 10)
        self.assertIn("상태 해제", reason)

    def test_clamp_time_jump_unaffected_when_no_state_is_active(self):
        # 상태가 아예 없으면(또는 이미 만료됐으면) 이 캡이 조용히 no-op이어야
        # 한다 — 기존 캡(예정 이벤트·동석·주간)만 정상 작동해야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"a": [{"content": "...", "target": "self"}]})
            jump, reason = sim._clamp_time_jump(455, {"a": {"success": True}}, any_reached=False)

        self.assertEqual(jump, 455)
        self.assertIsNone(reason)

    def test_broadcast_does_not_reach_sleeping_agent_but_direct_address_does(self):
        # 정책 결정(Finding 4): "같은 방 사람이 상태를 알고도 의도적으로 말을
        # 건다"는 예외는 그 사람을 콕 집어 부르는 **직접 타깃**에만 해당한다.
        # 전체(all)를 향한 말은 특정 상대를 겨냥한 게 아니므로 자는 사람에게는
        # 안 들리는 것으로 정책을 명시했다. traveling과 달리 sleep/busy는
        # 원래 같은 방 판정 자체는 그대로다(_same_room 무관) — 방송만 걸린다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "잔다.", "target": "self", "enter_state": "sleep"},
                       {"content": "...",  "target": "self"}],
                 "b": [{"content": "...", "target": "self"},
                       {"content": "다들 잘자!", "target": "all"}]},
                {"a": "거실", "b": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        broadcast_got = [e for e in sim.edges
                         if e["source"] == "b" and e["target"] == "a"
                         and e["content"] == "다들 잘자!"]
        self.assertFalse(broadcast_got, "방송(all)은 자는 사람에게 전달되면 안 된다")
        # 위 test_same_room_direct_message_to_sleeping_agent_still_delivered가
        # 직접 타깃은 여전히 전달됨을 이미 검증한다 — 여기서는 방송만 다르게
        # 취급되는지가 초점이다.

    def test_own_status_is_exposed_in_situation_context_for_sleep_busy_not_traveling(self):
        # 사용자 설계: 상태를 유지할지 스스로 판단하려면 먼저 자기 상태(라벨·
        # 남은 시간)를 알아야 한다 — [현재 상황]에 한 줄 노출한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "...", "target": "self"}]}, {"a": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 50}
            text = sim._build_situation_context("a", [], [], None, now_elapsed=20)
        self.assertIn("당신은 지금 '수면' 상태", text)
        self.assertIn("30분", text)  # 50 - 20 = 30분 남음

        # traveling은 이 줄에서 제외된다 — (1) 별도 "이동 중" 줄이 이미 있고,
        # (2) 개입 자체가 불가능한 순수 엔진 제어 상태라 유지/해제 판단 여지가 없다.
        with tempfile.TemporaryDirectory() as tmp2:
            sim2 = self._sim(
                tmp2, {"a": [{"content": "...", "target": "self"}]}, {"a": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
            )
            sim2._agent_status["a"] = {"state": "traveling", "until_elapsed": 50,
                                       "arrival_location": "거실"}
            text2 = sim2._build_situation_context("a", [], [], None, now_elapsed=20)
        self.assertNotIn("당신은 지금", text2)

    def test_own_status_line_is_omitted_when_now_elapsed_not_given(self):
        # 호출부가 now_elapsed를 안 주면(기존 테스트 호출부 호환) 조용히 생략된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "...", "target": "self"}]}, {"a": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 50}
            text = sim._build_situation_context("a", [], [], None)
        self.assertNotIn("당신은 지금", text)

    def test_no_enter_state_clears_a_self_declared_status_immediately(self):
        # 사용자 설계 결정: 잠긴 상태에서 턴을 받는다는 것 자체가 이미 누군가/뭔가
        # 개입했다는 뜻이다(소외·전원 침묵 재투입에서는 애초에 제외됨) — 이번 턴에
        # enter_state를 다시 선언하지 않으면 그 자리에서 즉시 해제한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp,
                {"a": [{"content": "안녕히 주무셨어요.", "target": "self"}]},  # enter_state 없음
                {"a": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 300, "max_minutes": 300}],
            )
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 9999}
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        self.assertNotIn("a", sim._agent_status)
        clears = [d for t, d in emitted if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertTrue(any(c["agent"] == "a" and c["state"] == "sleep" for c in clears))

    def test_no_enter_state_is_a_noop_for_an_agent_with_no_active_status(self):
        # 가장 흔한 경우(상태 자체가 없던 평범한 에이전트)는 아무 일도 없어야 한다
        # — 매 턴 clear 이벤트가 스푸리어스하게 나가면 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "그냥 평범한 하루.", "target": "self"}]},
                {"a": "거실"}, location_graph=[{"name": "거실", "connects_to": []}],
            )
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        clears = [d for t, d in emitted if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual(clears, [])

    def test_no_enter_state_does_not_clear_traveling_engine_controls_it_alone(self):
        # traveling은 애초에 (1) _same_room이 개입 자체를 막고, (2) 순수
        # 엔진·시간 제어라 이 규칙과 무관해야 한다. 유일한 활성 에이전트가
        # 이동 중인 극단 경우(Phase 2 "전원 이동 중" 폴백)로 실제 턴을 받게
        # 만들어, enter_state 없이 응답해도 traveling 상태가 그대로인지 확인한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "...", "target": "self"}]}, {"a": "거실"},
                location_graph=[{"name": "거실", "connects_to": []}],
            )
            sim._agent_status["a"] = {"state": "traveling", "until_elapsed": 9999,
                                       "arrival_location": "거실"}
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": []})

        self.assertIn("a", sim._agent_status)
        self.assertEqual(sim._agent_status["a"]["state"], "traveling")


class NaturalStatusExpiryTests(unittest.TestCase):
    """상태 자연 만료 — wave 시작 시점 처리 + 본인 해제 알림 + 그 wave 턴.

    상태 진입은 에이전트의 선택이지만 지속 시간은 엔진이 정한다. 예전엔 만료
    처리가 LLM 호출 **뒤**에 있어서 해제된 본인은 그 wave에 턴을 못 받고 아무
    알림도 없었다(case1 실측: 23:09에 씻기가 끝난 아빠가 01:46에야 턴을 받음).
    또 일부만 상태 중일 때 idle 점프가 해제 시점을 지나쳤다(22:46→23:46).

    시간을 결정론적으로 만들기 위해 time_categories를 10분 고정 한 개로 둔다 —
    일반 경로는 매 wave 10분, 상태 해제 캡(_clamp_time_jump)이 해제 시점에서 자른다.
    """

    _HOUSE = [
        {"name": "거실",       "connects_to": ["안방화장실", "누나방"]},
        {"name": "안방화장실", "connects_to": ["거실"]},
        {"name": "누나방",     "connects_to": ["거실"]},
    ]
    _TIME_CATS  = [{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}]
    _STATE_CATS = [
        {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
        {"id": "busy",  "label": "씻기", "min_minutes": 20,  "max_minutes": 20},
    ]
    # b·c 는 거실에서 계속 대화한다 — 전원 침묵·idle 점프 없이 일반 경로만 탄다.
    _CHAT = {
        "b": [{"content": "오늘 어땠어?", "target": "c"}],
        "c": [{"content": "좋았어.",      "target": "b"}],
    }

    def _sim(self, tmp, script, locations, graph=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        kw.setdefault("time_categories", self._TIME_CATS)
        kw.setdefault("state_categories", self._STATE_CATS)
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, location_graph=graph or self._HOUSE,
            time_mode="variable",
            **kw,
        )

    @staticmethod
    def _record_turns(sim) -> list[tuple[int, str, list[dict]]]:
        """(disp_wave, agent_key, incoming) — 실제로 LLM 턴을 받은 기록."""
        turns: list[tuple[int, str, list[dict]]] = []
        orig = sim._step_agent

        def wrapped(agent_key, run_wave, disp_wave, turn, incoming):
            turns.append((disp_wave, agent_key, [dict(m) for m in incoming]))
            return orig(agent_key, run_wave, disp_wave, turn, incoming)

        sim._step_agent = wrapped
        return turns

    @staticmethod
    def _of(turns, key):
        return [(w, inc) for w, k, inc in turns if k == key]

    def _run_expiry(self, state, location, until=25, extra_status=None, **kw):
        """a 는 `state` 로 묶여 있고(until=25), b·c 는 거실에서 대화 중.
        W0 0분 → W1 10분 → W2 20분(해제 캡 5분) → W3 25분에 a 가 풀린다."""
        script = dict(self._CHAT, a=[{"content": "다 됐다.", "target": "self"}])
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": location, "b": "거실", "c": "거실"}, **kw)
            sim._agent_status["a"] = {"state": state, "until_elapsed": until,
                                      **(extra_status or {})}
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = self._record_turns(sim)
            sim.run("b", max_waves=5, step_delay=0.0, starvation_waves=100,
                    resume_wave={"b": [], "c": []})
        return sim, turns, emitted

    # ── 본인 해제 알림 + 그 wave 턴 ───────────────────────────────────────────

    def test_busy_expiry_gives_the_agent_a_turn_that_wave_with_a_notice_first(self):
        sim, turns, emitted = self._run_expiry("busy", "안방화장실")

        a_turns = self._of(turns, "a")
        # 만료 전 wave(W0~W2)에는 턴이 없고, 만료 wave(W3) 에 바로 턴을 받는다.
        self.assertEqual([w for w, _ in a_turns][:1], [3], a_turns)
        first_incoming = a_turns[0][1]
        self.assertEqual(first_incoming[0], {
            "speaker": "씬", "action_note": "",
            "content": "[씬] 하던 일을 마쳤다: 씻기. (안방화장실)",
        })
        self.assertEqual(len(first_incoming), 1)
        self.assertEqual(sim._last_turn_wave.get("a"), 3)
        self.assertNotIn("a", sim._agent_status)

        # clear 이벤트는 여전히 정확히 한 번, 예전과 같은 wave 번호(만료 wave).
        clears = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual([(c["agent"], c["state"], c["wave"]) for c in clears],
                         [("a", "busy", 3)])
        # 이제 LLM 호출 전(wave 시작)에 처리되므로 그 wave 의 wave_start 보다 먼저
        # 나가고, wave_start 의 agents 에도 a 가 들어 있다.
        kinds = [(t, d.get("wave")) for t, d in emitted]
        self.assertLess(kinds.index(("agent_status_change", 3)), kinds.index(("wave_start", 3)))
        ws3 = next(d for t, d in emitted if t == "wave_start" and d["wave"] == 3)
        self.assertIn("a", ws3["agents"])

    def test_sleep_expiry_notice_says_woke_up_with_location(self):
        _, turns, _ = self._run_expiry("sleep", "누나방")
        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 3)
        self.assertEqual(a_turns[0][1][0]["content"], "[씬] 잠에서 깼다. (누나방)")

    def test_notice_goes_in_front_of_already_queued_incoming(self):
        # 씻는 중에 같은 방 사람이 콕 집어 말을 걸어(직접 타깃은 상태와 무관하게
        # 전달) 만료 wave 의 incoming 에 이미 메시지가 있으면, 알림이 그 앞에 온다.
        script = {
            "a": [{"content": "다 씻었다.", "target": "self", "enter_state": "busy"}],
            "b": [{"content": "오늘 어땠어?", "target": "c"},
                  {"content": "오늘 어땠어?", "target": "c"},
                  {"content": "밥 먹자!",     "target": "a"},
                  {"content": "오늘 어땠어?", "target": "c"}],
            "c": [{"content": "좋았어.", "target": "b"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "거실", "b": "거실", "c": "거실"})
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 25}
            sim._emit = lambda t, d: None
            turns = self._record_turns(sim)
            sim.run("b", max_waves=4, step_delay=0.0, starvation_waves=100,
                    resume_wave={"b": [], "c": []})

        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 3)
        contents = [m["content"] for m in a_turns[0][1]]
        self.assertEqual(contents, ["[씬] 하던 일을 마쳤다: 씻기. (거실)", "밥 먹자!"])

    def test_traveling_expiry_notice_then_held_messages_others_get_arrival_next_wave(self):
        graph = [
            {"name": "거실", "connects_to": ["동네", "안방"], "zone": "집", "is_zone_entry": True},
            {"name": "안방", "connects_to": ["거실"], "zone": "집"},
            {"name": "동네", "connects_to": ["거실"], "is_exterior": True},
        ]
        held = [{"speaker": "b", "content": "잘 다녀와!", "action_note": ""}]
        # raw 위치는 hop 적용 시 이미 도착지(거실)로 바뀌어 있다(엔진과 같은 모양).
        sim, turns, emitted = self._run_expiry(
            "traveling", "거실", graph=graph,
            extra_status={"arrival_location": "거실",
                          "pending_arrival_announcement": True,
                          "held_incoming": held},
        )

        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 3)
        self.assertEqual(
            [(m["speaker"], m["content"]) for m in a_turns[0][1]],
            [("씬", "[씬] 거실에 도착했다."), ("b", "잘 다녀와!")],
        )
        # 도착지 다른 사람(b)의 "도착했다" 알림은 예전처럼 **다음 wave**(W4).
        b_by_wave = dict(self._of(turns, "b"))
        self.assertFalse(any("도착했다" in m["content"] for m in b_by_wave[3]))
        self.assertTrue(any(m["content"] == "[씬] a이(가) 이곳에 도착했다."
                            for m in b_by_wave[4]), b_by_wave[4])
        # a 본인에게는 남 몫의 도착 알림도, held 도 다음 wave 에 또 오지 않는다.
        for w, inc in a_turns[1:]:
            self.assertFalse(any(m["content"] in ("잘 다녀와!", "[씬] 거실에 도착했다.")
                                 for m in inc), (w, inc))
        clears = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual([(c["agent"], c["wave"]) for c in clears], [("a", 3)])

    def test_stop_mid_wave_keeps_the_arrival_notice_for_resume(self):
        # 만료는 wave 시작에 처리돼 상태가 이미 지워진다. 그 wave 가 LLM 호출 중
        # 중지되면 다음 wave 몫의 도착 알림이 재개 입력(_pending_wave)에 남아야
        # 한다 — 버리면 재개해도 다시 만들어지지 않는다.
        graph = [
            {"name": "거실", "connects_to": ["동네"], "zone": "집", "is_zone_entry": True},
            {"name": "동네", "connects_to": ["거실"], "is_exterior": True},
        ]
        script = {"a": [{"content": "다녀왔습니다.", "target": "self"}],
                  "b": [{"content": "...", "target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "거실", "b": "거실"}, graph=graph)
            sim._agent_status["a"] = {"state": "traveling", "until_elapsed": 0,
                                      "arrival_location": "거실",
                                      "pending_arrival_announcement": True}
            sim._emit = lambda t, d: None
            orig = sim._step_agent

            def step_then_stop(*args):
                result = orig(*args)
                sim._stop_event.set()
                return result

            sim._step_agent = step_then_stop
            sim.run("b", max_waves=3, step_delay=0.0, resume_wave={"b": []})

        self.assertNotIn("a", sim._agent_status)
        self.assertIn("[씬] a이(가) 이곳에 도착했다.",
                      [m["content"] for m in sim._pending_wave.get("b", [])])

    def test_intervention_clear_gets_no_release_notice(self):
        # 개입(직접 부름)으로 턴을 받아 enter_state 를 비우면 그 자리에서 해제된다
        # — 이미 턴을 받은 것이므로 자연 만료 알림 대상이 아니다.
        script = {
            "a": [{"content": "으응... 일어났어.", "target": "self"}],  # enter_state 없음
            "b": [{"content": "일어나!", "target": "a"},
                  {"content": "...",     "target": "self"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "거실", "b": "거실"})
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 9999}
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = self._record_turns(sim)
            sim.run("b", max_waves=3, step_delay=0.0, resume_wave={"b": []})

        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 1)
        all_a_incoming = [m["content"] for _, inc in a_turns for m in inc]
        self.assertFalse([c for c in all_a_incoming if c.startswith("[씬] 잠에서 깼다")],
                         all_a_incoming)
        self.assertNotIn("a", sim._agent_status)
        clears = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual([(c["agent"], c["wave"]) for c in clears], [("a", 1)])

    def test_expired_status_restored_on_resume_is_released_on_the_first_wave(self):
        # 저장 시점에 이미 다 된(remaining 0) 상태가 복원되면, 재개 첫 wave 시작에
        # 바로 풀려 알림 + 턴을 받는다(예전엔 그 wave 에 턴 없이 조용히 지워졌다).
        script = dict(self._CHAT, a=[{"content": "다 씻었다.", "target": "self"}])
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "안방화장실", "b": "거실", "c": "거실"},
                            elapsed_minutes_init=300, wave_base_init=20)
            sim.restore_agent_state({"a": {"status": {"state": "busy", "remaining_minutes": 0}}})
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = self._record_turns(sim)
            sim.run("b", max_waves=1, step_delay=0.0, resume_wave={"b": [], "c": []})

        a_turns = self._of(turns, "a")
        self.assertEqual([w for w, _ in a_turns], [20])
        self.assertEqual(a_turns[0][1][0]["content"], "[씬] 하던 일을 마쳤다: 씻기. (안방화장실)")
        clears = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual([(c["agent"], c["wave"]) for c in clears], [("a", 20)])

    # ── 전원 상태 잠금 wake_key — 알림은 한 번만 ─────────────────────────────

    def test_all_locked_wake_key_gets_exactly_one_notice_on_the_next_wave(self):
        script = {
            "a": [{"content": "잔다.",   "target": "self", "enter_state": "sleep"}],
            "b": [{"content": "씻는다.", "target": "self", "enter_state": "busy"},
                  {"content": "다 씻었다.", "target": "self"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "누나방", "b": "안방화장실"},
                            idle_minutes_schedule=[9999])
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = self._record_turns(sim)
            sim.run("a", max_waves=2, step_delay=0.0, resume_wave={"a": [], "b": []})

        jumps = [d for t, d in emitted if t == "time_jump" and d.get("mode") == "idle"]
        self.assertEqual(jumps[0]["minutes"], 20)  # 전원 잠금 → 가장 이른 해제(busy 20)
        w1 = [(k, inc) for w, k, inc in turns if w == 1]
        # W1: 풀린 b 한 명만, incoming 은 해제 알림 딱 하나(wake_key [] + 만료 알림 합류).
        self.assertEqual(w1, [("b", [{"speaker": "씬", "action_note": "",
                                      "content": "[씬] 하던 일을 마쳤다: 씻기. (안방화장실)"}])])
        clears = [d for t, d in emitted
                  if t == "agent_status_change" and d.get("action") == "clear"]
        self.assertEqual([(c["agent"], c["wave"]) for c in clears], [("b", 1)])

    # ── idle 점프: 일부만 상태 중이어도 해제 시점을 넘지 않는다 ────────────────

    def _partial_lock_run(self, events=None, target_duration_minutes=None):
        # 22:30 시작. a 는 23:09(경과 39분)에 씻기가 끝나고, b 는 깨어 있지만 혼자
        # 독백 → W0 전원 침묵 #1(일반 경로 10분, 22:40) → W1 전원 침묵 #2 → idle
        # 점프 60분이 23:09 를 지나치면 안 된다.
        script = {
            "a": [{"content": "다 씻었다.", "target": "self"}],
            "b": [{"content": "혼잣말.",   "target": "self"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, {"a": "안방화장실", "b": "거실"},
                            sim_start_time="22:30", idle_minutes_schedule=[60])
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 39}
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = self._record_turns(sim)
            sim.run("b", max_waves=3, step_delay=0.0, events=events,
                    resume_wave={"b": []},
                    target_duration_minutes=target_duration_minutes)
        jumps = [d for t, d in emitted if t == "time_jump" and d.get("mode") == "idle"]
        return sim, turns, jumps

    def test_idle_jump_stops_at_a_partial_lock_release_time(self):
        sim, turns, jumps = self._partial_lock_run()
        self.assertEqual(jumps[0]["wave"], 1)
        self.assertEqual(jumps[0]["raw_minutes"], 60)
        self.assertEqual(jumps[0]["minutes"], 29)            # 22:40 → 23:09
        self.assertEqual(jumps[0]["reason"], "연속 전원 침묵 2회")
        self.assertEqual(jumps[0]["clamp_reason"], "상태 해제 시점 전까지 60→29분")
        # 해제 시점에 멈췄으니 다음 wave(W2) 시작에 a 가 알림과 함께 턴을 받는다.
        a_turns = self._of(turns, "a")
        self.assertEqual([w for w, _ in a_turns], [2])
        self.assertEqual(a_turns[0][1][0]["content"], "[씬] 하던 일을 마쳤다: 씻기. (안방화장실)")

    def test_idle_jump_earlier_beat_wins_over_state_release(self):
        # 22:50 예정 이벤트(경과 20분)가 해제 시점(39분)보다 이르면 이벤트가 우선.
        _, _, jumps = self._partial_lock_run(events=[
            {"at_time": "22:50", "type": "system_message",
             "message": "22:50. 드라마가 시작한다.", "targets": ["b"]},
        ])
        self.assertEqual(jumps[0]["minutes"], 10)            # 22:40 → 22:50
        self.assertEqual(jumps[0]["clamp_reason"], "예정 이벤트(22:50) 전까지 60→10분")

    def test_idle_jump_does_not_overshoot_the_target_duration(self):
        # 목표 25분이 해제 시점(39분)보다 이르면 목표에서 멈추고 정상 종료한다.
        # 예전엔 idle 경로에 목표 캡이 없어 해제 시점(39분)까지 가서 끝났다(v16 case2 10088분).
        sim, _, jumps = self._partial_lock_run(target_duration_minutes=25)
        self.assertEqual(jumps[0]["minutes"], 15)            # 22:40 → 22:55
        self.assertEqual(jumps[0]["clamp_reason"], "목표 기간 종료 전까지 60→15분")
        self.assertEqual(sim._elapsed_minutes, 25)

    # ── 문구 헬퍼 ─────────────────────────────────────────────────────────────

    def test_status_release_notice_wording(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "..."}]}, {"a": "거실"},
                graph=[{"name": "거실", "connects_to": ["동네"]},
                       {"name": "동네", "connects_to": ["거실"], "is_exterior": True}],
                state_categories=self._STATE_CATS + [
                    {"id": "nap", "label": "낮잠.", "min_minutes": 5, "max_minutes": 5}],
            )
            n = sim._status_release_notice
            # 외부 공간 도착도 본인 알림은 준다(남에게 가는 도착 알림만 외부를 건너뜀).
            self.assertEqual(n("a", {"state": "traveling", "arrival_location": "동네"}),
                             "[씬] 동네에 도착했다.")
            self.assertEqual(n("a", {"state": "sleep"}), "[씬] 잠에서 깼다. (거실)")
            self.assertEqual(n("a", {"state": "busy"}), "[씬] 하던 일을 마쳤다: 씻기. (거실)")
            # 사용자 정의 카테고리 — 표시 라벨 정본, 끝 마침표 중복 없음.
            self.assertEqual(n("a", {"state": "nap"}), "[씬] 하던 일을 마쳤다: 낮잠. (거실)")
            # 위치 미사용(레거시)이면 괄호 생략.
            sim._agent_location["a"] = ""
            self.assertEqual(n("a", {"state": "sleep"}), "[씬] 잠에서 깼다.")
            self.assertEqual(n("a", {"state": "traveling"}), "[씬] 목적지에 도착했다.")

    # ── completion_style (완결형 vs 지속형 해제 알림) ──────────────────────────
    #
    # 실측 버그: "집 밖에서 수행하는 고유 업무(학업)" 카테고리의 지속 시간은 min~max
    # 무작위인데 실제 학원 종료는 별도 예정 이벤트(21:30)가 정한다. 무작위 타이머가
    # 먼저 만료돼 완결 단정("하던 일을 마쳤다: 학업.")을 받은 에이전트가 "학원이
    # 끝났다"로 오해해 20:12에 하교하는 조퇴 서사를 만들어냈다.

    def test_completion_style_absent_or_completive_keeps_the_existing_wording(self):
        # 하위 호환의 핵심 — 키 **자체가 없는** 레거시 raw dict(옛 저장 시나리오,
        # pydantic 검증을 안 거친 경로)와 명시적 "completive"가 완전히 같아야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "..."}]}, {"a": "거실"},
                graph=[{"name": "거실", "connects_to": []}],
                state_categories=[
                    {"id": "legacy",    "label": "씻기", "min_minutes": 20, "max_minutes": 20},
                    {"id": "explicit",  "label": "씻기", "min_minutes": 20, "max_minutes": 20,
                     "completion_style": "completive"},
                ],
            )
            n = sim._status_release_notice
            self.assertEqual(n("a", {"state": "legacy"}),   "[씬] 하던 일을 마쳤다: 씻기. (거실)")
            self.assertEqual(n("a", {"state": "explicit"}), "[씬] 하던 일을 마쳤다: 씻기. (거실)")
            # 카테고리 목록에 아예 없는 id(엔진 부여 등)도 기본 문구로 떨어진다.
            self.assertEqual(n("a", {"state": "unknown"}),  "[씬] 하던 일을 마쳤다: unknown. (거실)")

    def test_ongoing_completion_style_notice_does_not_claim_completion(self):
        # 지속형 = "이제 조용히 있을 필요는 없다"일 뿐 실제 상황은 계속된다.
        _, turns, _ = self._run_expiry(
            "study", "누나방",
            state_categories=[{"id": "study", "label": "학업",
                               "min_minutes": 60, "max_minutes": 120,
                               "completion_style": "ongoing"}],
        )
        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 3)
        self.assertEqual(a_turns[0][1][0]["content"],
                         "[씬] 잠깐 정신이 들었다. (여전히 학업 중, 누나방)")

    def test_ongoing_completion_style_omits_location_suffix_when_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "..."}]}, {"a": "거실"},
                graph=[{"name": "거실", "connects_to": []}],
                state_categories=[{"id": "work", "label": "업무.", "min_minutes": 60,
                                   "max_minutes": 60, "completion_style": "ongoing"}],
            )
            # 위치 미사용(레거시) 경로 — 콤마+위치만 빠지고 나머지는 같다.
            sim._agent_location["a"] = ""
            self.assertEqual(sim._status_release_notice("a", {"state": "work"}),
                             "[씬] 잠깐 정신이 들었다. (여전히 업무 중)")

    def test_sleep_and_traveling_ignore_completion_style(self):
        # 둘은 completion_style 분기보다 **먼저** 전용 문구로 갈린다 — 수면은
        # "깼다"가 이미 완결 단정이 아니라 사실 그대로라 이 메커니즘이 필요 없고,
        # traveling 은 애초에 카테고리에서 오지 않는다. 설정해도 무시돼야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(
                tmp, {"a": [{"content": "..."}]}, {"a": "거실"},
                graph=[{"name": "거실", "connects_to": ["동네"]},
                       {"name": "동네", "connects_to": ["거실"], "is_exterior": True}],
                state_categories=[
                    {"id": "sleep",     "label": "수면", "min_minutes": 300, "max_minutes": 300,
                     "completion_style": "ongoing"},
                    {"id": "traveling", "label": "이동", "min_minutes": 10,  "max_minutes": 10,
                     "completion_style": "ongoing"},
                ],
            )
            n = sim._status_release_notice
            self.assertEqual(n("a", {"state": "sleep"}), "[씬] 잠에서 깼다. (거실)")
            self.assertEqual(n("a", {"state": "traveling", "arrival_location": "동네"}),
                             "[씬] 동네에 도착했다.")

        # 전체 실행 경로에서도 같다(수면).
        _, turns, _ = self._run_expiry(
            "sleep", "누나방",
            state_categories=[{"id": "sleep", "label": "수면", "min_minutes": 300,
                               "max_minutes": 300, "completion_style": "ongoing"}],
        )
        self.assertEqual(self._of(turns, "a")[0][1][0]["content"], "[씬] 잠에서 깼다. (누나방)")


class SelfStateHoldTests(unittest.TestCase):
    """자기 선언 상태(수면·busy·사용자 정의) 중 **비직접** 메시지 보류 (runner
    next_wave 조립 + 턴 직전 관문, status.py `_summarize_held`).

    실측(case1 v9 W108~114, spatial): 안방에서 먼저 잠든 아빠가 엄마의 도착 씬
    하나로 턴을 받아 잠든 채 "(깊은 잠에 빠져 숨을 쉰다)"를 뱉고, 그 행동이 행동
    관찰 씬으로 같은 방 엄마에게 가 엄마가 턴을 받고… 매 wave 핑퐁. next_wave 가
    늘 차 있어 "전원 상태 잠금 → 해제 시점 점프"가 막혀 밤이 5~45분 단위로 갈렸다.
    """

    _HOUSE = [
        {"name": "거실", "connects_to": ["안방"]},
        {"name": "안방", "connects_to": ["거실"]},
    ]
    _TIME_CATS  = [{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}]
    _STATE_CATS = [
        {"id": "sleep",       "label": "수면", "min_minutes": 300, "max_minutes": 300},
        {"id": "busy",        "label": "씻기", "min_minutes": 20,  "max_minutes": 20},
        {"id": "custom_game", "label": "게임", "min_minutes": 60,  "max_minutes": 60},
    ]
    _SLEEP_ON = {"content": "...", "target": "self",
                 "action_note": "깊은 잠에 빠져 숨을 쉰다", "enter_state": "sleep"}

    def _run(self, script, locations, *, resume, max_waves, setup=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        kw.setdefault("time_categories", self._TIME_CATS)
        kw.setdefault("state_categories", self._STATE_CATS)
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations=locations, location_graph=self._HOUSE,
                time_mode="variable", **kw,
            )
            if setup:
                setup(sim)
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = NaturalStatusExpiryTests._record_turns(sim)
            sim.run(resume[0], max_waves=max_waves, step_delay=0.0, starvation_waves=100,
                    resume_wave={k: [] for k in resume})
        return sim, turns, emitted

    _of = staticmethod(NaturalStatusExpiryTests._of)

    @staticmethod
    def _time_jumps(emitted):
        return [d for t, d in emitted if t == "time_jump"]

    # ── 실측 재현 ─────────────────────────────────────────────────────────────

    def test_case1_two_sleepers_same_room_no_pingpong_and_jump_to_release(self):
        # W0: a 는 안방에서 잠들고, b 는 거실에서 안방으로 들어와 잠든다. a 에게 가는
        # b 의 도착 씬은 비직접 → 보류. next_wave 가 비고 전원 상태 잠금 →
        # 해제 시점(300분)까지 한 번에 점프, 그 wave 에 둘 다 해제 알림으로 깬다.
        script = {
            "a": [{"content": "...", "target": "self",
                   "action_note": "불을 끄고 눕는다", "enter_state": "sleep"}],
            "b": [{"content": "자야지.", "target": "self", "move_to": "안방",
                   "action_note": "안방에 들어가 눕는다", "enter_state": "sleep"}],
        }
        sim, turns, emitted = self._run(
            script, {"a": "안방", "b": "거실"}, resume=["a", "b"], max_waves=2,
            perception_mode="spatial",
        )
        self.assertEqual([w for w, _ in self._of(turns, "a")], [0, 1])
        self.assertEqual([w for w, _ in self._of(turns, "b")], [0, 1])
        jumps = self._time_jumps(emitted)
        self.assertEqual(jumps[0]["mode"], "idle")
        self.assertEqual(jumps[0]["minutes"], 300)
        self.assertIn("전원 상태", jumps[0]["reason"])
        a_w1 = self._of(turns, "a")[1][1]
        self.assertEqual(a_w1[0]["content"], "[씬] 잠에서 깼다. (안방)")
        self.assertEqual(len(a_w1), 2, a_w1)
        self.assertIn("b", a_w1[1]["content"])
        self.assertIn("도착했다", a_w1[1]["content"])
        self.assertNotIn("kind", a_w1[1])

    def test_already_asleep_pair_continuing_sleep_does_not_pingpong(self):
        # 둘 다 이미 잠든 상태에서 a 만 (안전장치 등으로) 턴을 받아 잠을 이어간다 —
        # 그 숨소리 행동은 방송되지 않고, b 는 턴을 받지 않으며, 곧바로 a 의 해제
        # 시점까지 점프한다.
        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 300}
            sim._agent_status["b"] = {"state": "sleep", "until_elapsed": 400}

        script = {"a": [self._SLEEP_ON, {"content": "잘 잤다.", "target": "self"}],
                  "b": [self._SLEEP_ON]}
        sim, turns, emitted = self._run(
            script, {"a": "안방", "b": "안방"}, resume=["a"], max_waves=2,
            setup=setup, perception_mode="spatial",
        )
        self.assertEqual(self._of(turns, "b"), [])
        self.assertEqual([w for w, _ in self._of(turns, "a")], [0, 1])
        self.assertEqual(self._time_jumps(emitted)[0]["minutes"], 300)
        self.assertEqual(sim._agent_status["b"].get("held_incoming"), None)

    # ── 혼잣말 행동 방송 억제 / 소리 낸 대사는 엿들림 ────────────────────────

    def test_continuing_state_monologue_action_not_broadcast_to_awake_roommate(self):
        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 300}

        script = {"a": [self._SLEEP_ON],
                  "b": [{"content": "...", "target": "self"}]}
        _, turns, _ = self._run(script, {"a": "안방", "b": "안방"}, resume=["a", "b"],
                                max_waves=2, setup=setup, perception_mode="spatial")
        b_turns = self._of(turns, "b")
        # W1 은 전원 침묵 #1 재투입(빈 incoming) — 숨소리 행동 씬이 없다.
        self.assertEqual(b_turns[1], (1, []))

    def test_entering_sleep_action_is_still_visible(self):
        # 이번 턴에 상태에 **들어가는** 행동(잠자리에 든다)은 그대로 보인다.
        script = {"a": [{"content": "...", "target": "self",
                         "action_note": "불을 끄고 눕는다", "enter_state": "sleep"}],
                  "b": [{"content": "...", "target": "self"}]}
        _, turns, _ = self._run(script, {"a": "안방", "b": "안방"}, resume=["a", "b"],
                                max_waves=2, perception_mode="spatial")
        b_w1 = dict(self._of(turns, "b"))[1]
        self.assertEqual(len(b_w1), 1)
        self.assertIn("불을 끄고 눕는다", b_w1[0]["content"])
        self.assertNotIn("kind", b_w1[0])

    def test_sleep_talk_aloud_is_overheard_by_awake_roommate(self):
        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 300}

        script = {"a": [{"content": "음냐… c야 문 닫아.", "target": "c",
                         "enter_state": "sleep"}],
                  "b": [{"content": "...", "target": "self"}],
                  "c": [{"content": "...", "target": "self"}]}
        _, turns, _ = self._run(script, {"a": "안방", "b": "안방", "c": "안방"},
                                resume=["a"], max_waves=2, setup=setup,
                                perception_mode="spatial")
        by_key = {k: dict(self._of(turns, k)) for k in ("b", "c")}
        self.assertEqual([m["content"] for m in by_key["c"][1]], ["음냐… c야 문 닫아."])
        self.assertEqual([m["content"] for m in by_key["b"][1]], ["음냐… c야 문 닫아."])
        self.assertNotIn("kind", by_key["b"][1][0])

    # ── 직접 타깃 = 개입 턴, 보류분 먼저 + 즉시 해제에도 누락 없음 ─────────────

    def test_direct_target_wakes_sleeper_with_held_first_and_no_loss_on_clear(self):
        held = [{"speaker": "씬", "content": "[씬] c이(가) 이곳에 도착했다.",
                 "action_note": ""}]

        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 300,
                                      "held_incoming": list(held)}

        script = {"a": [{"content": "응? 왜?", "target": "b"}],   # enter_state 없음 → 해제
                  "b": [{"content": "여보, 일어나 봐.", "target": "a"},
                        {"content": "...", "target": "self"}]}
        sim, turns, _ = self._run(script, {"a": "거실", "b": "거실"}, resume=["b"],
                                  max_waves=2, setup=setup)
        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 1)
        self.assertEqual([m["content"] for m in a_turns[0][1]],
                         ["[씬] c이(가) 이곳에 도착했다.", "여보, 일어나 봐."])
        self.assertNotIn("a", sim._agent_status)

    def test_direct_target_same_wave_also_delivers_non_direct(self):
        # 잠든 a 에게 b 가 직접 말하고, 같은 wave 에 c 가 들어온다(도착 씬, 비직접).
        # 직접 타깃이 턴을 만들므로 도착 씬도 그 턴에 함께 간다.
        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 300}

        script = {"a": [self._SLEEP_ON],
                  "b": [{"content": "여보.", "target": "a"}, {"content": "...", "target": "self"}],
                  "c": [{"content": "...", "target": "self", "move_to": "안방"},
                        {"content": "...", "target": "self"}]}
        _, turns, _ = self._run(script, {"a": "안방", "b": "안방", "c": "거실"},
                                resume=["b", "c"], max_waves=2, setup=setup)
        a_w1 = dict(self._of(turns, "a"))[1]
        contents = [m["content"] for m in a_w1]
        self.assertIn("여보.", contents)
        self.assertTrue(any("c" in c and "도착했다" in c for c in contents), contents)

    # ── busy·사용자 정의 상태도 동일, targeted 모드에서도 ──────────────────────

    def test_busy_and_custom_states_hold_arrival_scene_in_targeted_mode(self):
        for state in ("busy", "custom_game", "sleep"):
            with self.subTest(state=state):
                def setup(sim, state=state):
                    sim._agent_status["a"] = {"state": state, "until_elapsed": 9999}

                script = {"a": [{"content": "...", "target": "self"}],
                          "b": [{"content": "...", "target": "self", "move_to": "안방"},
                                {"content": "...", "target": "self"}]}
                sim, turns, _ = self._run(script, {"a": "안방", "b": "거실"},
                                          resume=["b"], max_waves=3, setup=setup)
                self.assertEqual(self._of(turns, "a"), [])
                held = sim._agent_status["a"].get("held_incoming") or []
                self.assertEqual([m["content"] for m in held],
                                 ["[씬] b이(가) 이곳에 도착했다."])

    # ── 알람(예약 이벤트)은 상태 중에도 턴 ────────────────────────────────────

    def test_scheduled_event_notification_still_wakes_the_sleeper(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        script = {"a": [self._SLEEP_ON],
                  "b": [{"content": "오늘 어땠어?", "target": "c"}],
                  "c": [{"content": "좋았어.", "target": "b"}]}
        held = [{"speaker": "씬", "content": "[씬] b이(가) 자리를 떠났다.", "action_note": ""}]
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations={"a": "안방", "b": "거실", "c": "거실"},
                location_graph=self._HOUSE, time_mode="variable",
                time_categories=self._TIME_CATS, state_categories=self._STATE_CATS,
            )
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 9999,
                                      "held_incoming": list(held)}
            sim._emit = lambda t, d: None
            turns = NaturalStatusExpiryTests._record_turns(sim)
            sim.run("b", max_waves=3, step_delay=0.0, starvation_waves=100,
                    resume_wave={"b": [], "c": []},
                    events=[{"wave": 1, "type": "system_message",
                             "message": "알람이 울린다.", "targets": ["a"]}])
        a_turns = self._of(turns, "a")
        self.assertEqual([w for w, _ in a_turns], [1])
        self.assertEqual(a_turns[0][1], held)

    # ── 자연 해제 시 요약·상한 ────────────────────────────────────────────────

    @staticmethod
    def _held_mix():
        F = lambda i: {"speaker": "씬", "content": f"F{i}", "action_note": ""}
        A = lambda i: {"speaker": "씬", "content": f"A{i}", "action_note": "",
                       "kind": "action_scene"}
        O = lambda i: {"speaker": f"[x→y]", "content": f"O{i}", "action_note": "",
                       "kind": "overheard"}
        return [F(0), A(0), O(0), A(1), O(1), A(2), F(1), O(2), A(3), O(3), A(4), F(2)]

    def test_summarize_held_caps_actions_and_total_with_overflow_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            from ABM.agent import Agent
            from ABM.simulation import Simulation
            sim = Simulation({"a": Agent("a", "너는 a다.", tmp, token_limit=8192)},
                             [{"role": "user", "content": "[배경]"}], tmp,
                             llm=_ScriptedLLM({"a": [{}]}))
            out = sim._summarize_held(self._held_mix(), "sleep")
            self.assertEqual([m["content"] for m in out],
                             ["F0", "O0", "O1", "F1", "O2", "O3", "A4", "F2",
                              "[씬] (자는 동안) 그 밖에 4건의 일이 있었다."])
            self.assertFalse(any("kind" in m for m in out))
            # 행동 씬 2개 초과만 있고 상한 안이면 행동 씬만 줄어든다.
            few = [m for m in self._held_mix() if m["content"].startswith(("A", "F"))]
            out = sim._summarize_held(few, "busy")
            self.assertEqual([m["content"] for m in out],
                             ["F0", "F1", "A3", "A4", "F2",
                              "[씬] (하던 일 중에) 그 밖에 3건의 일이 있었다."])
            # 상한 이하·행동 씬 2개 이하면 그대로(traveling 기존 동작 불변).
            small = [{"speaker": "b", "content": "잘 다녀와!", "action_note": ""}]
            self.assertEqual(sim._summarize_held(small, "traveling"), small)

    def test_natural_release_delivers_summarized_held_after_notice(self):
        def setup(sim):
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 25,
                                      "held_incoming": self._held_mix()}

        script = {"a": [{"content": "잘 잤다.", "target": "self"}],
                  "b": [{"content": "오늘 어땠어?", "target": "c"}],
                  "c": [{"content": "좋았어.", "target": "b"}]}
        sim, turns, _ = self._run(script, {"a": "안방", "b": "거실", "c": "거실"},
                                  resume=["b", "c"], max_waves=5, setup=setup)
        a_turns = self._of(turns, "a")
        self.assertEqual(a_turns[0][0], 3)
        self.assertEqual([m["content"] for m in a_turns[0][1]],
                         ["[씬] 잠에서 깼다. (안방)",
                          "F0", "O0", "O1", "F1", "O2", "O3", "A4", "F2",
                          "[씬] (자는 동안) 그 밖에 4건의 일이 있었다."])

    def test_held_survives_state_switch_and_is_in_status_snapshot(self):
        # 보류분은 상태 dict 안에 있으므로 스냅샷(_export_status)에 그대로 실리고,
        # 다른 상태로 바뀌어도(_enter_state 교체) 사라지지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            from ABM.agent import Agent
            from ABM.simulation import Simulation
            sim = Simulation({"a": Agent("a", "너는 a다.", tmp, token_limit=8192)},
                             [{"role": "user", "content": "[배경]"}], tmp,
                             llm=_ScriptedLLM({"a": [{}]}),
                             state_categories=self._STATE_CATS)
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 20}
            sim._hold_incoming("a", [{"speaker": "씬", "content": "X", "action_note": ""}])
            sim._enter_state("a", 0, category_id="sleep")
            self.assertEqual(sim._agent_status["a"]["state"], "sleep")
            self.assertEqual([m["content"] for m in sim._agent_status["a"]["held_incoming"]], ["X"])
            snap = sim._export_status("a")
            self.assertEqual([m["content"] for m in snap["held_incoming"]], ["X"])


class MultiHopTravelTests(unittest.TestCase):
    """다중 hop 경로 + zone 경계 이동(traveling) — 이동 중엔 경로를 진행하지 않는다.

    case1 v9 실측: 짱아가 17:00 하교하며 move_to "동네" → 경로 [거실, 동네](외부
    노드는 거실에만 연결). W43 에 첫 hop(고등학교→거실)으로 17분 traveling 을
    시작했는데, W44(17:01 — idle 점프가 남의 상태 해제 시점에 클램프돼 1분만 흐름)
    의 이동 루프가 아직 traveling 인데도 다음 hop(거실→동네)을 꺼내 traveling 을
    덮어썼다 → 학교→집을 1분에 통과, 거실의 엄마에겐 도착 알림도 없음.

    시간 결정론: 일반 경로 5분 고정, zone 이동 12분 고정, m·c 는 계속 대화(침묵 없음).
    W0 0분(z 출발, ~12분) → W1 5분 → W2 10분(해제 캡 2분) → W3 12분(z 도착) → W4 17분.
    """

    _GRAPH = [
        {"name": "거실",     "connects_to": ["고등학교", "동네", "안방"], "zone": "집",
         "is_zone_entry": True},
        {"name": "안방",     "connects_to": ["거실"], "zone": "집"},
        {"name": "고등학교", "connects_to": ["거실"], "zone": "학교", "is_zone_entry": True},
        {"name": "동네",     "connects_to": ["거실"], "is_exterior": True},
    ]
    _TIME_CATS = [{"id": "normal_scene", "label": "t", "min_minutes": 5, "max_minutes": 5}]
    _CHAT = {
        "m": [{"content": "저녁 뭐 먹지?", "target": "c"}],
        "c": [{"content": "찌개요.",       "target": "m"}],
    }

    def _run(self, z_script, *, max_waves, locations=None, setup=None,
             extra_script=None, resume=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        script = dict(self._CHAT, z=z_script, **(extra_script or {}))
        locations = locations or {"z": "고등학교", "m": "거실", "c": "거실"}
        resume = resume if resume is not None else sorted(locations)
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=_ScriptedLLM(script),
                agent_locations=locations, location_graph=self._GRAPH,
                zone_travel_min_minutes=12, zone_travel_max_minutes=12,
                time_mode="variable", time_categories=self._TIME_CATS,
            )
            if setup:
                setup(sim)
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = NaturalStatusExpiryTests._record_turns(sim)
            sim.run("m", max_waves=max_waves, step_delay=0.0, starvation_waves=100,
                    resume_wave={k: [] for k in resume})
        return sim, turns, emitted

    _GO_OUT =[{"content": "떡볶이 먹으러 가자!", "target": "self", "move_to": "동네"},
               {"content": "집 앞이다. 계속 가자.", "target": "self"}]

    @staticmethod
    def _moves(emitted, agent):
        return [(d["wave"], d["from"], d["to"]) for t, d in emitted
                if t == "agent_move" and d["agent"] == agent]

    def test_remaining_path_is_kept_while_the_first_hop_is_still_traveling(self):
        sim, turns, emitted = self._run(self._GO_OUT, max_waves=2)

        # W1(5분)에도 아직 이동 중(~12분) — 다음 hop(거실→동네)을 꺼내면 안 된다.
        self.assertEqual(self._moves(emitted, "z"), [(0, "고등학교", "거실")])
        self.assertEqual(sim._agent_location["z"], "거실")
        self.assertEqual(sim._agent_path.get("z"), ["동네"])
        st = sim._agent_status["z"]
        self.assertEqual((st["state"], st["arrival_location"], st["until_elapsed"]),
                         ("traveling", "거실", 12))
        # 중간 노드 사람에게 갈 도착 알림 플래그가 덮어써지지 않고 살아 있다.
        self.assertTrue(st.get("pending_arrival_announcement"))
        self.assertEqual([w for w, k, _ in turns if k == "z"], [0])

    # 경유지(거실)에 깨어 있는 사람이 없는 배치 — m·c 는 안방에서 대화한다.
    # (거실에 가용한 사람이 있으면 여정이 거기서 멈춘다 — JourneyTests.)
    _NOBODY_AT_VIA = {"z": "고등학교", "m": "안방", "c": "안방"}

    def test_release_wave_gives_arrival_notice_then_takes_the_next_hop(self):
        sim, turns, emitted = self._run(self._GO_OUT, max_waves=4,
                                        locations=self._NOBODY_AT_VIA)

        z_turns = NaturalStatusExpiryTests._of(turns, "z")
        self.assertEqual([w for w, _ in z_turns], [0, 3])
        # 여정의 경유지 도착 — 알림에 "동네로 가는 길" 맥락이 붙는다(통과).
        self.assertEqual(z_turns[1][1][0]["content"],
                         "[씬] 거실에 도착했다. (동네로 가는 길에 들름, 그대로 지나가는 중)")
        # 도착 wave 턴의 move_to 가 null → 남은 경로 [동네] 로 이어서 간다.
        self.assertEqual(self._moves(emitted, "z"),
                         [(0, "고등학교", "거실"), (3, "거실", "동네")])
        self.assertEqual(sim._agent_location["z"], "동네")
        self.assertNotIn("z", sim._agent_path)
        st = sim._agent_status["z"]
        self.assertEqual((st["state"], st["arrival_location"], st["until_elapsed"]),
                         ("traveling", "동네", 24))

    def test_bystander_at_the_intermediate_node_gets_arrival_then_departure(self):
        # 중간 노드(거실)의 구경꾼 s 는 **잠들어 있다** — 경유지에 깨어 있는 사람이
        # 없으니 z 는 그대로 지나가고(멈추지 않음), s 는 도착 → 이탈을 차례로 받는다.
        # 잠든 s 에게 도착·이탈 씬은 **비직접** 메시지라 턴을 만들지 않고 보류된다
        # (자기 선언 상태 보류 — SelfStateHoldTests). 순서는 보류분에 그대로 남는다.
        def setup(sim):
            sim._agent_status["s"] = {"state": "sleep", "until_elapsed": 9999}

        sim, turns, _ = self._run(
            self._GO_OUT, max_waves=5, setup=setup,
            locations={**self._NOBODY_AT_VIA, "s": "거실"}, resume=["c", "m", "z"],
            extra_script={"s": [{"content": "쿨쿨...", "target": "self",
                                 "enter_state": "sleep"}]},
        )

        self.assertEqual(NaturalStatusExpiryTests._of(turns, "s"), [])
        held = [m["content"] for m in sim._agent_status["s"].get("held_incoming", [])]
        self.assertEqual(held,
                         ["[씬] z이(가) 이곳에 도착했다.", "[씬] z이(가) 자리를 떠났다."])

    def test_new_move_to_on_the_release_turn_replaces_the_remaining_path(self):
        script = [self._GO_OUT[0],
                  {"content": "그냥 집에 있을래.", "target": "self", "move_to": "안방"}]
        sim, _, emitted = self._run(script, max_waves=4)

        self.assertEqual(self._moves(emitted, "z"),
                         [(0, "고등학교", "거실"), (3, "거실", "안방")])
        self.assertEqual(sim._agent_location["z"], "안방")
        self.assertNotIn("z", sim._agent_path)
        self.assertNotIn("z", sim._agent_status)   # 구역 안 이동 — traveling 없음

    # ── 만남(meeting) lock 과 traveling ──────────────────────────────────────

    def test_meeting_steer_does_not_force_a_hop_on_a_traveling_chaser(self):
        # z 는 집으로 들어오는 중(~12분, raw 위치는 이미 거실)인데 안방의 m 을
        # 만나려는 lock 이 있다. `_update_meeting_paths` 가 매 wave 거실→안방
        # 경로를 깔지만, 도착 전엔 그 hop 을 밟으면 안 된다.
        def setup(sim):
            sim._agent_status["z"] = {"state": "traveling", "until_elapsed": 12,
                                      "arrival_location": "거실",
                                      "pending_arrival_announcement": True}
            sim._meeting_intent["z"] = "m"

        sim, turns, emitted = self._run(
            [{"content": "엄마 어디 있지?", "target": "self"}], max_waves=5,
            locations={"z": "거실", "m": "안방", "c": "안방"}, setup=setup,
        )

        self.assertEqual(self._moves(emitted, "z"), [(3, "거실", "안방")])
        self.assertEqual(sim._agent_location["z"], "안방")
        arrived = [(d["wave"], d["status"]) for t, d in emitted
                   if t == "meeting_update" and d["chaser"] == "z"]
        self.assertEqual(arrived, [(4, "arrived")])

    def test_meeting_is_not_met_while_the_target_is_still_traveling(self):
        # raw 위치가 같아도 대상이 아직 이동 중이면 "만났다"가 아니다 — lock 을
        # 유지하다가 도착(W3 시작의 자연 만료) 뒤에 met 으로 푼다.
        def setup(sim):
            sim._agent_status["z"] = {"state": "traveling", "until_elapsed": 12,
                                      "arrival_location": "거실",
                                      "pending_arrival_announcement": True}
            sim._meeting_intent["a"] = "z"

        # a 는 거실에서 z 를 기다리는 추격자(혼잣말만). 안방의 m·c 대화가 wave 를
        # 굴린다 — a 는 W0 이후 턴이 없어도 lock 판정은 매 wave 이동 단계에서 돈다.
        _, _, emitted = self._run(
            [{"content": "다녀왔어.", "target": "self"}], max_waves=5,
            locations={"z": "거실", "a": "거실", "m": "안방", "c": "안방"},
            setup=setup, extra_script={"a": [{"content": "...", "target": "self"}]},
            resume=["m", "c"],
        )

        flow = [(d["wave"], d["status"], d["reason"]) for t, d in emitted
                if t == "meeting_update" and d["chaser"] == "a"]
        self.assertEqual(flow, [(3, "arrived", "met")])
        self.assertEqual(self._moves(emitted, "a"), [])


class JourneyTests(unittest.TestCase):
    """여정(journey) — 먼 목적지로 가는 길의 경로 안내 · 경유지 멈춤/통과 · 재출발.

    case1 v9 실측: 짱아가 고등학교에서 `move_to: "동네"`를 골랐는데 외부 노드는
    거실(집 입구)에만 연결돼 있어 엔진이 조용히 [거실, 동네]로 집을 경유시켰다.
    에이전트는 출발할 때 경유 사실을 몰랐고, 집에 들렀을 때도 "동네로 가던 길"이라는
    맥락이 없었다. 그래프는 그대로 두고 엔진이 가는 방법을 정하고 알려준다
    (ABM/simulation/journey.py).

    시간 결정론(MultiHopTravelTests 와 같음): 일반 경로 5분 고정, zone 이동 12분 고정.
    W0 0분(z 출발, 거실 도착 12분) → W1 5분 → W2 10분(해제 캡 2분) → W3 12분(거실 도착).
    """

    # case1 과 같은 모양 — 집(우리집) 안 방들 + 집에만 연결된 바깥 장소들(zone 참조
    # "우리집" → 진입은 입구 거실, 탈출은 집 안 어디서든 1홉).
    _GRAPH = [
        {"name": "거실",       "connects_to": ["안방", "누나방"], "zone": "우리집",
         "is_zone_entry": True},
        {"name": "안방",       "connects_to": ["거실", "드레스룸"], "zone": "우리집"},
        {"name": "드레스룸",   "connects_to": ["안방", "안방화장실"], "zone": "우리집"},
        {"name": "안방화장실", "connects_to": ["드레스룸"], "zone": "우리집"},
        {"name": "누나방",     "connects_to": ["거실"], "zone": "우리집"},
        {"name": "고등학교",   "connects_to": ["우리집"]},
        {"name": "누나학원",   "connects_to": ["우리집"]},
        {"name": "동네",       "connects_to": ["우리집"], "is_exterior": True},
    ]
    _TIME_CATS = [{"id": "normal_scene", "label": "t", "min_minutes": 5, "max_minutes": 5}]
    # m·c 가 대화하며 wave 를 굴린다. m 은 z 도 부른다 — z 가 도착하기 전엔 이동 중/다른
    # 방이라 닿지 않고, 같은 방이 되면 z 가 다음 wave 턴을 받는다.
    _CHAT = {
        "m": [{"content": "저녁 뭐 먹지?", "target": ["c", "z"]}],
        "c": [{"content": "찌개요.",       "target": "m"}],
    }
    _GO_OUT = {"content": "떡볶이 먹으러 가자!", "target": "self", "move_to": "동네"}
    _IDLE   = {"content": "...", "target": "self"}

    def _sim(self, tmp, script, locations, *, zone_travel=12, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, location_graph=self._GRAPH,
            zone_travel_min_minutes=zone_travel, zone_travel_max_minutes=zone_travel,
            time_mode="variable", time_categories=self._TIME_CATS, **kw,
        )

    def _run(self, z_script, *, max_waves, locations=None, setup=None,
             extra_script=None, resume=None, inspect=None, events=None, **kw):
        script = dict(self._CHAT, z=z_script, **(extra_script or {}))
        locations = locations or {"z": "고등학교", "m": "거실", "c": "거실"}
        resume = resume if resume is not None else ["c", "m", "z"]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, script, locations, **kw)
            if setup:
                setup(sim)
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            turns = NaturalStatusExpiryTests._record_turns(sim)
            sim.run("m", max_waves=max_waves, step_delay=0.0, starvation_waves=100,
                    events=events, resume_wave={k: [] for k in resume})
            if inspect:
                inspect(sim, tmp)
        return sim, turns, emitted

    @staticmethod
    def _journey(emitted, agent="z"):
        return [(d["wave"], d["action"], d["at"], d.get("reason")) for t, d in emitted
                if t == "journey_update" and d["agent"] == agent]

    @staticmethod
    def _situations(emitted, agent="z"):
        return {d["wave"]: d["text"] for t, d in emitted
                if t == "turn_situation" and d["agent"] == agent
                and d["text"].startswith("[현재 상황]")}

    # ── 1. 경로 사전 안내 ─────────────────────────────────────────────────────

    def test_route_guide_from_high_school_lists_destinations_via_the_home_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE]}, {"z": "고등학교"})
            text = sim._build_situation_context("z", [], [], None)
        self.assertIn("이동 가능한 장소: 거실", text)
        # 바깥 장소는 이름을 나열하고, 경유 구역 안의 방들은 한 덩어리로 접는다.
        self.assertIn(
            "가는 길 — 거실(우리집) 경유: 누나학원, 동네, 우리집 안 다른 곳 "
            "(구역을 넘을 때마다 약 12분)", text)
        self.assertNotIn("안방화장실", text)   # 장황한 전체 목록 금지

    def test_no_route_guide_inside_the_house(self):
        # 집 안 어느 방에서든 바깥은 1홉(zone 탈출) — 경유지가 없다. 집 안 다중
        # hop(거실→안방화장실)은 같은 구역이라 역시 안내 대상이 아니다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE]}, {"z": "안방"})
            for room in ("안방", "거실", "안방화장실"):
                sim._agent_location["z"] = room
                text = sim._build_situation_context("z", [], [], None)
                self.assertNotIn("가는 길", text, room)
            self.assertEqual(sim._path_via("거실", sim._find_path("거실", "안방화장실")), [])

    def test_zoned_path_prefers_staying_inside_the_zone(self):
        # 순수 BFS 는 zone 탈출 엣지 때문에 안방화장실→거실을 [고등학교, 거실](바깥으로
        # 나갔다 입구로 재진입, zone 이동 2회)로 골랐다. 경계 횡단이 적은 길이 먼저다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE]}, {"z": "안방화장실"})
            self.assertEqual(sim._find_path("안방화장실", "거실"), ["드레스룸", "안방", "거실"])
            self.assertEqual(sim._find_path("안방화장실", "누나방"),
                             ["드레스룸", "안방", "거실", "누나방"])
            self.assertEqual(sim._find_path("안방화장실", "동네"), ["동네"])  # 1홉 탈출
            self.assertEqual(sim._find_path("고등학교", "동네"), ["거실", "동네"])
            self.assertEqual(sim._find_path("고등학교", "안방화장실"),
                             ["거실", "안방", "드레스룸", "안방화장실"])
            text = sim._build_situation_context("z", [], [], None)
        self.assertNotIn("가는 길", text)   # 집 안 어느 방에서도 경유 안내 없음

    def test_exterior_guidance_shows_direct_exit_and_via_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE]}, {"z": "동네"})
            text = sim._build_situation_context("z", [], [], None)
        self.assertNotIn("내부로 돌아가려면", text)
        self.assertIn("이곳에서 바로 갈 수 있는 곳: 거실", text)
        self.assertIn("가는 길 — 거실(우리집) 경유: 고등학교, 누나학원, 우리집 안 다른 곳", text)

    # ── 2~3. 여정 · 경유지 멈춤 → 재출발 → 목적지 도착 ────────────────────────

    def test_awake_person_at_the_via_pauses_then_same_destination_resumes(self):
        z_script = [self._GO_OUT,
                    {"content": "엄마 다녀왔어!", "target": ["m"]},        # W3: 멈춘 채
                    {"content": "나 동네 갔다 올게!", "target": ["m"],     # W4: 재출발
                     "move_to": "동네"},
                    self._IDLE]
        sim, turns, emitted = self._run(z_script, max_waves=8)

        # 여정 흐름: 출발(고등학교) → 거실에서 멈춤 → 거실에서 재출발 → 동네 도착.
        self.assertEqual(self._journey(emitted), [
            (0, "start", "고등학교", None), (3, "pause", "거실", None),
            (4, "resume", "거실", None), (7, "arrive", "동네", None),
        ])
        start = next(d for t, d in emitted if t == "journey_update" and d["action"] == "start")
        self.assertEqual((start["destination"], start["via"]), ("동네", ["거실"]))
        # 경유지 도착 알림에 여정 맥락 + 멈춤.
        z_turns = dict(NaturalStatusExpiryTests._of(turns, "z"))
        self.assertEqual(z_turns[3][0]["content"],
                         "[씬] 거실에 도착했다. (동네로 가는 길에 들름, 잠시 멈춤)")
        # 멈춘 동안 매 턴 "가던 길" 줄 — W3(도착 턴)·W4(null 로 머문 다음 턴).
        sits = self._situations(emitted)
        for w in (3, 4):
            self.assertIn('가던 길: 동네 (거실에서 멈춤) — 다시 출발하려면 move_to: "동네"',
                          sits[w], f"W{w}")
            self.assertNotIn("이동 중:", sits[w])
        # W3 null → 계속 머묾(W4 에야 거실→동네).
        moves = [(d["wave"], d["from"], d["to"]) for t, d in emitted
                 if t == "agent_move" and d["agent"] == "z"]
        self.assertEqual(moves, [(0, "고등학교", "거실"), (4, "거실", "동네")])
        self.assertEqual(sim._agent_location["z"], "동네")
        self.assertNotIn("z", sim._journey)   # 목적지 도착 → 해제
        # 목적지 도착 알림은 평범한 도착(여정 맥락 없음).
        self.assertEqual(z_turns[7][0]["content"], "[씬] 동네에 도착했다.")

    def test_paused_journey_state_after_the_arrival_turn(self):
        sim, _, _ = self._run([self._GO_OUT, {"content": "다녀왔어!", "target": ["m"]}],
                              max_waves=4)
        self.assertEqual(sim._agent_location["z"], "거실")
        self.assertNotIn("z", sim._agent_path)              # 남은 경로 비움
        self.assertEqual(sim._journey["z"]["status"], "paused")
        self.assertEqual(sim._journey["z"]["paused_at"], "거실")

    def test_nobody_awake_at_the_via_passes_through_in_the_same_wave(self):
        # 거실엔 잠든 s 뿐 — 멈출 이유가 없다. 도착 wave(W3) 이동 단계에서 바로 동네로.
        def setup(sim):
            sim._agent_status["s"] = {"state": "sleep", "until_elapsed": 9999}

        sim, turns, emitted = self._run(
            [self._GO_OUT, self._IDLE], max_waves=4, setup=setup,
            locations={"z": "고등학교", "m": "안방", "c": "안방", "s": "거실"},
            extra_script={"s": [{"content": "쿨쿨", "target": "self", "enter_state": "sleep"}]},
        )
        self.assertEqual(self._journey(emitted),
                         [(0, "start", "고등학교", None), (3, "pass", "거실", None)])
        z_turns = dict(NaturalStatusExpiryTests._of(turns, "z"))
        self.assertEqual(z_turns[3][0]["content"],
                         "[씬] 거실에 도착했다. (동네로 가는 길에 들름, 그대로 지나가는 중)")
        # 지나가는 턴의 상황 안내 — "이동 중" 줄과 여정 목적지가 같다.
        sit = self._situations(emitted)[3]
        self.assertIn("이동 중: 동네까지 1칸 남음", sit)
        self.assertIn('가던 길: 동네 — 계속 가는 중 (여기 머물려면 move_to: "거실")', sit)
        self.assertIn(("agent_move", 3, "거실", "동네"),
                      [(t, d["wave"], d["from"], d["to"]) for t, d in emitted
                       if t == "agent_move" and d["agent"] == "z"])
        self.assertEqual(sim._journey["z"]["status"], "en_route")  # 동네로 이동 중

    def test_busy_person_at_the_via_does_not_stop_the_journey(self):
        # busy(자리를 비우고 하는 개인적인 일)는 "all" 방송에서도 빠지는 상태 —
        # 멈출 이유로 치지 않는다(수면과 같은 취급). 통과 턴에 보이긴 한다.
        def setup(sim):
            sim._agent_status["s"] = {"state": "busy", "until_elapsed": 9999}

        _, _, emitted = self._run(
            [self._GO_OUT, self._IDLE], max_waves=4, setup=setup,
            locations={"z": "고등학교", "m": "안방", "c": "안방", "s": "거실"},
            extra_script={"s": [{"content": "...", "target": "self", "enter_state": "busy"}]},
        )
        self.assertEqual([a for _, a, _, _ in self._journey(emitted)], ["start", "pass"])

    # ── 멈춘 상태에서의 선택 ─────────────────────────────────────────────────

    def test_other_place_while_paused_cancels_the_journey(self):
        z_script = [self._GO_OUT, {"content": "다녀왔어!", "target": ["m"]},
                    {"content": "그냥 방에 있을래.", "target": "self", "move_to": "누나방"},
                    self._IDLE]
        sim, _, emitted = self._run(z_script, max_waves=5)
        self.assertEqual(self._journey(emitted), [
            (0, "start", "고등학교", None), (3, "pause", "거실", None),
            (4, "cancel", "거실", "new_move_to"),
        ])
        self.assertEqual(sim._agent_location["z"], "누나방")
        self.assertNotIn("z", sim._journey)

    def test_current_location_move_to_stays_and_cancels_path_and_journey(self):
        # 거실에 아무도 없어 지나가는 턴이지만 "여기 있겠다"(지금 위치)를 고르면 머문다.
        z_script = [self._GO_OUT,
                    {"content": "집에 있을래.", "target": "self", "move_to": "거실"},
                    self._IDLE]
        sim, _, emitted = self._run(
            z_script, max_waves=5,
            locations={"z": "고등학교", "m": "안방", "c": "안방"},
        )
        self.assertEqual(self._journey(emitted), [
            (0, "start", "고등학교", None), (3, "pass", "거실", None),
            (3, "cancel", "거실", "stay"),
        ])
        self.assertEqual(sim._agent_location["z"], "거실")
        self.assertNotIn("z", sim._agent_path)
        self.assertNotIn("z", sim._journey)

    def test_current_location_move_to_drops_a_plain_remaining_path(self):
        # 여정이 아닌 평범한 경로도 같다 — 예전엔 만남 lock 이 없으면 이 값을 무시해
        # 남은 경로로 계속 갔다(하위 호환 규칙 폐기).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE]}, {"z": "안방"})
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._agent_path["z"] = ["드레스룸", "안방화장실"]
            sim._apply_move_intents({"z": {"success": True, "move_to": "안방"}}, 7)
        self.assertNotIn("z", sim._agent_path)
        intents = [d for t, d in emitted if t == "move_intent"]
        self.assertEqual([(d["wave"], d["raw"], d["kind"]) for d in intents],
                         [(7, "안방", "stay")])

    # ── 여정 아님: 구역 안 다중 hop ───────────────────────────────────────────

    def test_in_zone_multi_hop_is_not_a_journey(self):
        a_script = [{"content": "씻으러 간다.", "target": "self", "move_to": "안방화장실"},
                    self._IDLE]
        sim, _, emitted = self._run(
            self._IDLE, max_waves=3, extra_script={"a": a_script},
            locations={"z": "누나방", "m": "누나방", "c": "누나방", "a": "거실"},
            resume=["a", "c", "m"],
        )
        moves = [(d["wave"], d["to"]) for t, d in emitted
                 if t == "agent_move" and d["agent"] == "a"]
        self.assertEqual(moves, [(0, "안방"), (1, "드레스룸"), (2, "안방화장실")])
        self.assertEqual([d for t, d in emitted if t == "journey_update"], [])
        self.assertEqual(sim._journey, {})
        intent = next(d for t, d in emitted if t == "move_intent" and d["agent"] == "a")
        self.assertEqual((intent["kind"], intent["path"]),
                         ("place", ["안방", "드레스룸", "안방화장실"]))
        self.assertNotIn("via", intent)

    # ── 이동 시간 0 — 경계 hop 이 즉시 적용되는 경우 ─────────────────────────

    def test_instant_crossing_pauses_at_the_via_with_a_scene_notice(self):
        sim, turns, emitted = self._run(
            [self._GO_OUT, {"content": "엄마!", "target": ["m"]}], max_waves=2,
            zone_travel=0,
        )
        self.assertEqual([(w, a) for w, a, _, _ in self._journey(emitted)],
                         [(0, "start"), (0, "pause")])
        z_turns = dict(NaturalStatusExpiryTests._of(turns, "z"))
        self.assertIn({"speaker": "씬", "action_note": "",
                       "content": "[씬] 거실에 도착했다. (동네로 가는 길에 들름, 잠시 멈춤)"},
                      z_turns[1])
        self.assertEqual(sim._agent_location["z"], "거실")
        self.assertNotIn("z", sim._agent_path)

    def test_instant_crossing_without_company_passes_and_arrives(self):
        _, _, emitted = self._run(
            [self._GO_OUT, self._IDLE], max_waves=3, zone_travel=0,
            locations={"z": "고등학교", "m": "안방", "c": "안방"},
        )
        self.assertEqual([(w, a) for w, a, _, _ in self._journey(emitted)],
                         [(0, "start"), (0, "pass"), (1, "arrive")])

    # ── 해제: 퇴장 · 수면 ──────────────────────────────────────────────────────

    def test_agent_exit_cancels_the_journey_at_wave_start(self):
        _, _, emitted = self._run(
            [self._GO_OUT, {"content": "다녀왔어!", "target": ["m"]}], max_waves=5,
            events=[{"wave": 4, "type": "agent_exit", "agent": "z"}],
        )
        cancels = [d for t, d in emitted
                   if t == "journey_update" and d["action"] == "cancel"]
        self.assertEqual([(d["wave"], d["reason"], d["at_wave_start"]) for d in cancels],
                         [(4, "exit", True)])

    def test_falling_asleep_while_paused_cancels_the_journey(self):
        sim, _, emitted = self._run(
            [self._GO_OUT, {"content": "졸려... 소파에서 잘래.", "target": "self",
                            "enter_state": "sleep"}], max_waves=4,
        )
        self.assertEqual(self._journey(emitted)[-1], (3, "cancel", "거실", "sleep"))
        self.assertNotIn("z", sim._journey)

    # ── 로깅 · 재개 ───────────────────────────────────────────────────────────

    def test_move_to_is_logged_raw_and_resolved(self):
        logs: dict = {}

        def inspect(sim, tmp):
            with open(os.path.join(tmp, "z.json"), encoding="utf-8") as f:
                logs["z"] = json.load(f)

        _, _, emitted = self._run([self._GO_OUT, self._IDLE], max_waves=1, inspect=inspect)
        entry = logs["z"][0]
        self.assertEqual(entry["move_to"], "동네")
        self.assertEqual(entry["move_resolved"],
                         {"kind": "journey", "destination": "동네",
                          "path": ["거실", "동네"], "via": ["거실"]})
        intent = next(d for t, d in emitted if t == "move_intent")
        self.assertEqual((intent["agent"], intent["raw"], intent["kind"], intent["via"]),
                         ("z", "동네", "journey", ["거실"]))
        from ABM.simulation.core import _PERSIST_EVENTS
        self.assertIn("move_intent", _PERSIST_EVENTS)
        self.assertIn("journey_update", _PERSIST_EVENTS)

    def test_person_move_to_is_logged_as_person(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, {"z": [self._IDLE], "m": [self._IDLE]},
                            {"z": "안방", "m": "거실"})
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._apply_move_intents({"z": {"success": True, "move_to": "m"}}, 2)
        intent = next(d for t, d in emitted if t == "move_intent")
        self.assertEqual((intent["kind"], intent["target"]), ("person", "m"))

    def test_paused_journey_survives_resume_snapshot(self):
        state: dict = {}

        def inspect(sim, tmp):
            state.update(sim.export_agent_state())

        self._run([self._GO_OUT, {"content": "다녀왔어!", "target": ["m"]}],
                  max_waves=4, inspect=inspect)
        self.assertEqual(state["z"]["journey"]["status"], "paused")
        self.assertIsNone(state["m"]["journey"])
        state = json.loads(json.dumps(state))   # DB(state_json) 왕복과 같은 모양
        with tempfile.TemporaryDirectory() as tmp:
            fresh = self._sim(tmp, {"z": [self._IDLE]}, {"z": "고등학교"})
            fresh.restore_agent_state(state)
            self.assertEqual(fresh._journey["z"]["destination"], "동네")
            self.assertEqual(fresh._journey["z"]["paused_at"], "거실")
            text = fresh._build_situation_context("z", [], [], None)
        self.assertIn('가던 길: 동네 (거실에서 멈춤) — 다시 출발하려면 move_to: "동네"', text)

    # ── 계약 · 마크다운 ───────────────────────────────────────────────────────

    def test_contract_describes_via_stop_and_stay(self):
        from ABM.prompt_contract import build_map_contract, build_move_to_hint, verify_contract

        zoned = build_move_to_hint(has_location_graph=True, has_zone=True)
        self.assertIn("같은 목적지를 다시", zoned)
        self.assertIn("그 자리에 머뭅니다", zoned)
        flat = build_move_to_hint(has_location_graph=True, has_zone=False)
        self.assertIn("그 자리에 머뭅니다", flat)
        self.assertNotIn("경유지", flat)        # zone 없는 지도엔 경유지가 없다
        m = build_map_contract(location_graph=_GRAPH_ZONED, location_zone=_ZONES)
        self.assertIn("경유지", m)
        self.assertNotIn("경유지", build_map_contract(location_graph=_GRAPH_FLAT))
        problems = verify_contract('"target" "move_to" update_appearance [위치 그래프 [구역:',
                                   has_location_graph=True, has_zone=True)
        self.assertEqual(len(problems), 1)
        self.assertIn("경유지", problems[0])

    def test_markdown_renders_journey_lines_under_the_move_toggle(self):
        from ABM.export.markdown import render_markdown
        log = [{"speaker": "z", "content": "엄마 다녀왔어!", "targets": ["m"], "wave": 3,
                "timestamp": 1.0}]

        def ev(action, at, wave, ts, **extra):
            return {"event_type": "journey_update", "wave": wave, "timestamp": ts,
                    "data": {"wave": wave, "agent": "z", "display_name": "신짱아",
                             "destination": "동네", "action": action, "at": at,
                             "via": ["거실"], "reason": None,
                             "at_wave_start": action in ("pause", "pass"), **extra}}

        events = [ev("start", "고등학교", 0, 0.5), ev("pause", "거실", 3, 2.0),
                  ev("resume", "거실", 4, 3.0), ev("pass", "거실", 5, 4.0),
                  ev("cancel", "거실", 6, 5.0, reason="exit"),
                  {"event_type": "move_intent", "wave": 0, "timestamp": 0.4,
                   "data": {"wave": 0, "agent": "z", "raw": "동네", "kind": "journey"}}]
        cfg = {"agents": [{"name": "z", "display_name": "신짱아"},
                          {"name": "m", "display_name": "봉미선"}]}
        md = render_markdown(config=cfg, shared_log=log, events=events, now=0)
        start  = "> **[🧭 씬]** *신짱아이(가) 동네(으)로 향한다 (거실 경유)*"
        pause  = "> **[🧭 씬]** *신짱아이(가) 동네(으)로 가던 길에 거실에서 멈췄다*"
        resume = "> **[🧭 씬]** *신짱아이(가) 거실에서 다시 동네(으)로 출발했다*"
        for line in (start, pause, resume):
            self.assertIn(line, md)
        # 경유지 멈춤은 wave 시작(대사 전) — 그 wave 의 대사보다 앞.
        self.assertLess(md.index(pause), md.index("엄마 다녀왔어!"))
        self.assertEqual(md.count("🧭"), 3)     # pass·퇴장 취소·move_intent 는 안 실림
        md_off = render_markdown(config=cfg, shared_log=log, events=events, now=0,
                                 include={"time", "action"})
        self.assertNotIn("🧭", md_off)


class ZonelessTravelBoundaryTests(unittest.TestCase):
    """zone 없는 장소는 각자 독립 구역 — 그 사이 직접 hop도 경계 통과(이동 시간).

    배경: 경계 판정이 zone 문자열 비교라서 zone 없는 장소(고등학교·누나학원 등)끼리
    직접 연결하면 둘 다 zone ''로 같아 순간이동했다. 이제 판정은
    `_crosses_boundary`(location.py) 하나로 모이고, zone 없는 노드의 "유효 구역"은
    노드 자신이다. 인지(같은 zone의 다른 방 사람을 앎)는 실제 zone으로만 판정하므로
    바뀌지 않는다. zone을 전혀 안 쓰는 지도는 예전처럼 경계가 없다.
    """

    # JourneyTests 지도 + 외부 장소 간 직접 연결(고등학교↔누나학원, 동네↔공원).
    _GRAPH = [
        {"name": "거실",     "connects_to": ["안방"], "zone": "우리집", "is_zone_entry": True},
        {"name": "안방",     "connects_to": ["거실"], "zone": "우리집"},
        {"name": "고등학교", "connects_to": ["우리집", "누나학원"]},
        {"name": "누나학원", "connects_to": ["우리집", "고등학교"]},
        {"name": "동네",     "connects_to": ["우리집", "공원"], "is_exterior": True},
        {"name": "공원",     "connects_to": ["동네"], "is_exterior": True},
    ]
    _FLAT_GRAPH = [
        {"name": "고등학교", "connects_to": ["누나학원"]},
        {"name": "누나학원", "connects_to": ["고등학교"]},
    ]
    _IDLE = {"content": "...", "target": "self"}

    def _sim(self, tmp, script, locations, *, graph=None, travel=(10, 20)):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, location_graph=graph or self._GRAPH,
            zone_travel_min_minutes=travel[0], zone_travel_max_minutes=travel[1],
            time_mode="variable",
        )
        emitted: list[tuple[str, dict]] = []
        sim._emit = lambda t, d: emitted.append((t, d))
        return sim, emitted

    @staticmethod
    def _travel_enters(emitted, key):
        return [d for t, d in emitted
                if t == "agent_status_change" and d.get("agent") == key
                and d.get("action") == "enter" and d.get("state") == "traveling"]

    def test_direct_hop_between_zoneless_places_is_traveling_within_range(self):
        for src, dst in (("고등학교", "누나학원"), ("동네", "공원")):  # 외부 공간끼리 포함
            with self.subTest(src=src, dst=dst), tempfile.TemporaryDirectory() as tmp:
                sim, emitted = self._sim(
                    tmp, {"z": [{"content": "간다.", "target": "self", "move_to": dst}]},
                    {"z": src},
                )
                sim.run("z", max_waves=1, step_delay=0.0, resume_wave={"z": []})
                moves = [(d["from"], d["to"]) for t, d in emitted if t == "agent_move"]
                self.assertEqual(moves, [(src, dst)])  # 직접 1홉(집 경유 아님)
                self.assertEqual(sim._agent_location["z"], dst)
                enters = self._travel_enters(emitted, "z")
                self.assertEqual(len(enters), 1)
                self.assertGreaterEqual(enters[0]["minutes"], 10)
                self.assertLessEqual(enters[0]["minutes"], 20)
                st = sim._agent_status.get("z")
                self.assertIsNotNone(st)
                self.assertEqual(st["state"], "traveling")
                self.assertEqual(st["arrival_location"], dst)

    def test_boundary_helper_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"z": [self._IDLE]}, {"z": "거실"})
            self.assertTrue(sim._crosses_boundary("고등학교", "누나학원"))
            self.assertTrue(sim._crosses_boundary("거실", "고등학교"))
            self.assertFalse(sim._crosses_boundary("거실", "안방"))
            self.assertTrue(sim._is_zone_boundary("고등학교", "누나학원"))
            # 내부 키는 실제 zone 이름과 충돌하지 않는다.
            self.assertNotIn(sim._travel_zone("고등학교"), set(sim._location_zone.values()))
            self.assertNotEqual(sim._travel_zone("고등학교"), sim._travel_zone("누나학원"))

    def test_unset_or_off_map_origin_keeps_previous_boundary_rule(self):
        # Codex 리뷰 P2-1 — 위치 미설정('')·지도 밖 이름에서의 첫 이동은 예전 zone 문자열 비교를
        # 그대로 따른다: zone 없는 장소로는 즉시(경계 아님), zone 안 장소로는 경계(이동 시간).
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, _ = self._sim(tmp, {"z": [self._IDLE]}, {"z": "거실"})
            for origin in ("", "지도에_없는_곳"):
                with self.subTest(origin=origin):
                    self.assertFalse(sim._crosses_boundary(origin, "고등학교"))
                    self.assertFalse(sim._crosses_boundary("고등학교", origin))
                    self.assertTrue(sim._crosses_boundary(origin, "거실"))
                    self.assertTrue(sim._crosses_boundary("거실", origin))
            # 지도 안 노드끼리는 새 규칙 그대로다.
            self.assertTrue(sim._crosses_boundary("고등학교", "누나학원"))

    def test_direct_link_preferred_over_route_through_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"z": [self._IDLE]}, {"z": "고등학교"})
            self.assertEqual(sim._find_path("고등학교", "누나학원"), ["누나학원"])
            self.assertEqual(sim._find_path("누나학원", "고등학교"), ["고등학교"])
            self.assertEqual(sim._path_via("고등학교", ["누나학원"]), [])
            # 집 안으로 가는 길은 여전히 입구 거실을 거친다.
            self.assertEqual(sim._find_path("고등학교", "안방"), ["거실", "안방"])

    def test_zoneless_chain_counts_each_hop_as_boundary(self):
        # 집과 무관하게 이어진 zone 없는 장소 사슬: 중간 노드는 경유지다(경계 hop 도착).
        graph = [
            {"name": "거실", "connects_to": [], "zone": "우리집", "is_zone_entry": True},
            {"name": "회사", "connects_to": ["역"]},
            {"name": "역",   "connects_to": ["회사", "학원"]},
            {"name": "학원", "connects_to": ["역"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"z": [self._IDLE]}, {"z": "회사"}, graph=graph)
            path = sim._find_path("회사", "학원")
            self.assertEqual(path, ["역", "학원"])
            self.assertEqual(sim._path_via("회사", path), ["역"])

    def test_map_without_zones_still_moves_instantly(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, emitted = self._sim(
                tmp, {"z": [{"content": "간다.", "target": "self", "move_to": "누나학원"}]},
                {"z": "고등학교"}, graph=self._FLAT_GRAPH,
            )
            sim.run("z", max_waves=1, step_delay=0.0, resume_wave={"z": []})
            self.assertEqual(sim._agent_location["z"], "누나학원")
            self.assertEqual(sim._agent_status, {})
            self.assertEqual(self._travel_enters(emitted, "z"), [])
            self.assertFalse(sim._crosses_boundary("고등학교", "누나학원"))
            self.assertFalse(sim._is_zone_boundary("고등학교", "누나학원"))

    def test_zoneless_places_do_not_become_mutually_aware(self):
        # 인지 판정은 실제 zone 으로만 — 직접 연결된 zone 없는 장소끼리도 서로 모른다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(
                tmp, {"a": [self._IDLE], "b": [self._IDLE], "c": [self._IDLE]},
                {"a": "고등학교", "b": "누나학원", "c": "고등학교"},
            )
            self.assertEqual(sim._compute_zone_awareness("a"), ([], []))
            self.assertEqual(sim._compute_zone_awareness("b"), ([], []))
            known, strangers = sim._compute_wave_targets("a")
            self.assertNotIn("b", known)
            self.assertNotIn("b", [s[1] for s in strangers])

    def test_companion_shares_leader_travel_time_on_zoneless_hop(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, emitted = self._sim(
                tmp,
                {"m": [{"content": "학원 가자.", "target": "self", "move_to": "누나학원",
                        "bring_along": ["z"]}, self._IDLE],
                 "z": [self._IDLE, self._IDLE]},
                {"m": "고등학교", "z": "고등학교"}, travel=(20, 40),
            )
            sim.run("m", max_waves=1, step_delay=0.0, resume_wave={"m": []},
                    starvation_waves=99)
            self.assertEqual(sim._agent_location["z"], "누나학원")
            st_m, st_z = sim._agent_status.get("m"), sim._agent_status.get("z")
            self.assertIsNotNone(st_m)
            self.assertIsNotNone(st_z)
            self.assertEqual(st_m["state"], "traveling")
            self.assertEqual(st_z["state"], "traveling")
            self.assertEqual(st_m["until_elapsed"], st_z["until_elapsed"])
            m_min = self._travel_enters(emitted, "m")[0]["minutes"]
            z_min = self._travel_enters(emitted, "z")[0]["minutes"]
            self.assertEqual(m_min, z_min)
            self.assertTrue(20 <= m_min <= 40)


class AgentContextStatusFieldTests(unittest.TestCase):
    """GET /agents/{name}/context 응답에 상태(수면·이동 등) 필드가 실리는지.

    UI(컨텍스트 패널)와 감사(리뷰가 지적한 "Markdown/DB 어디에도 상태 진입값이
    없다")를 보완하는 세 경로(SSE 이벤트·마크다운 export·이 API) 중 하나.
    """

    def tearDown(self):
        sim_runtime._sim["sim_obj"]        = None
        sim_runtime._sim["agents"]         = {}
        sim_runtime._sim["background_log"] = []

    def _install(self, tmp, *, status=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agent = Agent("a", "너는 a다.", tmp, token_limit=4096)
        sim = Simulation(
            {"a": agent}, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=lambda *a, **kw: ("", "", {}),
        )
        if status is not None:
            sim._agent_status["a"] = status
        sim_runtime._sim["sim_obj"]        = sim
        sim_runtime._sim["agents"]         = sim.agents
        sim_runtime._sim["background_log"] = sim.background_log
        return sim

    def test_context_includes_active_status(self):
        from backend.api.simulation.runtime.queries import get_agent_context
        with tempfile.TemporaryDirectory() as tmp:
            self._install(tmp, status={"state": "sleep", "until_elapsed": 300})
            resp = get_agent_context("a")

        self.assertIsNotNone(resp["status"])
        self.assertEqual(resp["status"]["state"], "sleep")
        self.assertEqual(resp["status"]["remaining_minutes"], 300)
        self.assertIn("until_time_str", resp["status"])

    def test_context_status_is_none_when_available(self):
        from backend.api.simulation.runtime.queries import get_agent_context
        with tempfile.TemporaryDirectory() as tmp:
            self._install(tmp)
            resp = get_agent_context("a")

        self.assertIsNone(resp["status"])

    def test_context_status_is_none_after_expiry(self):
        from backend.api.simulation.runtime.queries import get_agent_context
        with tempfile.TemporaryDirectory() as tmp:
            self._install(tmp, status={"state": "busy", "until_elapsed": 0})
            resp = get_agent_context("a")

        self.assertIsNone(resp["status"])

    def test_traveling_banner_label_is_destination_not_sleep(self):
        # 실측 회귀: 신짱아가 고등학교로 이동 중인데 배너가 🚶 + "수면 — …"로 떴다.
        # traveling은 state_categories에 없는 엔진 부여 상태라, 첫 카테고리로
        # 폴백하는 `_resolve_state_category`로 라벨을 만들면 sleep이 된다.
        from ABM.simulation.core import _DEFAULT_STATE_CATEGORIES
        from backend.api.simulation.runtime.queries import get_agent_context
        sleep_label = _DEFAULT_STATE_CATEGORIES[0]["label"]
        with tempfile.TemporaryDirectory() as tmp:
            self._install(tmp, status={"state": "traveling", "until_elapsed": 20,
                                       "arrival_location": "고등학교",
                                       "pending_arrival_announcement": True})
            resp = get_agent_context("a")

        self.assertEqual(resp["status"]["state"], "traveling")
        self.assertEqual(resp["status"]["label"], "고등학교(으)로 이동 중")
        self.assertNotEqual(resp["status"]["label"], sleep_label)
        # 응답 shape는 그대로여야 프론트(context.js)가 바뀌지 않는다.
        self.assertEqual(set(resp["status"]),
                         {"state", "label", "remaining_minutes", "until_time_str"})
        self.assertEqual(resp["status"]["remaining_minutes"], 20)

    def test_sleep_and_busy_banner_use_their_own_category_label(self):
        from ABM.simulation.core import _DEFAULT_STATE_CATEGORIES
        from backend.api.simulation.runtime.queries import get_agent_context
        labels = {c["id"]: c["label"] for c in _DEFAULT_STATE_CATEGORIES}
        for state in ("sleep", "busy"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                self._install(tmp, status={"state": state, "until_elapsed": 60})
                resp = get_agent_context("a")
                self.assertEqual(resp["status"]["label"], labels[state])

    def test_unknown_state_banner_shows_id_not_first_category(self):
        # 표시용이므로 목록에 없는 id를 첫 카테고리(sleep)로 둔갑시키지 않는다.
        from backend.api.simulation.runtime.queries import get_agent_context
        with tempfile.TemporaryDirectory() as tmp:
            self._install(tmp, status={"state": "meditating", "until_elapsed": 60})
            resp = get_agent_context("a")

        self.assertEqual(resp["status"]["label"], "meditating")


class StatusDisplayLabelTests(unittest.TestCase):
    """`_status_display_label` — 표시 전용 상태 라벨(배너·상태 진입 이벤트 공용).

    `_resolve_state_category`(자기-선언 진입용, 첫 카테고리 폴백)와 달리 모르는
    id를 폴백하지 않는다. 폴백 규칙 자체는 `_enter_state`가 의존하므로 그대로다.
    """

    def _sim(self, tmp, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        return Simulation(
            {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)},
            [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=lambda *a, **kw: ("", "", {}), **kw,
        )

    def test_traveling_uses_arrival_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            self.assertEqual(
                sim._status_display_label({"state": "traveling", "arrival_location": "고등학교"}),
                "고등학교(으)로 이동 중",
            )
            self.assertEqual(sim._status_display_label({"state": "traveling"}), "이동 중")

    def test_exact_category_label_and_no_fallback(self):
        cats = [{"id": "sleep", "label": "수면", "min_minutes": 1, "max_minutes": 1},
                {"id": "busy",  "label": "용무", "min_minutes": 1, "max_minutes": 1}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=cats)
            self.assertEqual(sim._status_display_label({"state": "sleep"}), "수면")
            self.assertEqual(sim._status_display_label({"state": "busy"}), "용무")
            self.assertEqual(sim._status_display_label({"state": "nap"}), "nap")
            self.assertIsNone(sim._status_display_label(None))
            self.assertIsNone(sim._status_display_label({}))
            # 자기-선언 진입용 폴백 규칙은 바뀌지 않았다.
            self.assertEqual(sim._resolve_state_category("nap")["id"], "sleep")

    def test_categories_off_shows_state_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, state_categories=[])
            self.assertEqual(sim._status_display_label({"state": "sleep"}), "sleep")


class IsolatedAgentReinjectTests(unittest.TestCase):
    """고립 에이전트 재투입 — 소외 재투입(starvation) + 전원 침묵 처리.

    옛 설계(고립 휴면 `_solo_streak`/`max_silence_waves`)는 누구를 **빼는지**만
    정했고 재투입은 전원 침묵 분기에서만 일어나서, 다른 가족이 거실에서 계속 떠드는
    동안 혼자 드레스룸에 간 아빠가 W10~W17 내내 턴을 못 받았다(case1 실측). 이제:
      - 소외 재투입: 대화가 오가는 wave 에도 마지막 턴 이후 `starvation_waves` wave
        이상 지난(상태에 묶이지 않은) 에이전트를 빈 incoming 으로 재투입.
      - 전원 침묵: 상태에 안 묶인 활성 에이전트 전원 재투입. 1회째는 일반 시간
        경로, 2회 연속부터 idle 스케줄 점프(흩어진 하루를 빠르게 지나감).
    """

    def _build(self, tmp, script, *, locations, graph, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations,
            location_graph=graph,
            **kw,
        )
        return sim

    _GRAPH = [
        {"name": "집",   "connects_to": ["회사", "학교"]},
        {"name": "회사", "connects_to": ["집"]},
        {"name": "학교", "connects_to": ["집"]},
    ]

    def test_all_isolated_fast_forwards_time_instead_of_grinding_waves(self):
        with tempfile.TemporaryDirectory() as tmp:
            # a 회사, b 집 — 서로 도달 불가. 둘 다 독백만(재회 없음).
            sim = self._build(
                tmp,
                {"a": [{"content": "일하자.", "target": "self"}],
                 "b": [{"content": "청소하자.", "target": "self"}]},
                locations={"a": "회사", "b": "집"}, graph=self._GRAPH,
                time_mode="variable",
            )
            jumps: list[dict] = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            sim.run("a", max_waves=8, step_delay=0.0,
                    resume_wave={"a": [], "b": []})

        # 매 wave 전원 침묵 → 둘 다 매 wave 재투입된다(누구도 빠지지 않음).
        for w in range(8):
            spk = {e["speaker"] for e in sim.shared_log if e.get("wave") == w}
            self.assertEqual(spk, {"a", "b"}, f"W{w}")
        # 1회째는 일반 경로(카테고리), 2회 연속부터 idle 스케줄 60/120/180(끝 포화).
        self.assertNotEqual(jumps[0]["mode"], "idle")
        self.assertLess(jumps[0]["minutes"], 60)
        self.assertEqual([j["minutes"] for j in jumps[1:4]], [60, 120, 180])
        self.assertTrue(all(j["mode"] == "idle" for j in jumps[1:]))
        # 8 wave 로도 하루 이상 흘렀다(조각 점프였다면 4시간도 안 됐을 것).
        self.assertGreater(sim._elapsed_minutes, 8 * 60)

    def test_first_all_silent_reinjects_everyone_without_idle_jump(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "음.", "target": "self"}],
                 "b": [{"content": "음.", "target": "self"}]},
                locations={"a": "회사", "b": "집"}, graph=self._GRAPH,
                time_mode="variable", idle_minutes_schedule=[77, 88],
            )
            jumps: list[dict] = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            sim.run("a", max_waves=1, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        self.assertEqual(set(sim._pending_wave), {"a", "b"})
        self.assertTrue(all(v == [] for v in sim._pending_wave.values()))
        self.assertEqual(len(jumps), 1)
        self.assertNotEqual(jumps[0]["mode"], "idle")

    def test_second_consecutive_all_silent_jumps_first_idle_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "음.", "target": "self"}],
                 "b": [{"content": "음.", "target": "self"}]},
                locations={"a": "회사", "b": "집"}, graph=self._GRAPH,
                time_mode="variable", idle_minutes_schedule=[77, 88],
            )
            jumps: list[dict] = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            sim.run("a", max_waves=4, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        self.assertEqual([j["mode"] == "idle" for j in jumps], [False, True, True, True])
        self.assertEqual([j["minutes"] for j in jumps[1:]], [77, 88, 88])
        self.assertEqual(jumps[1]["reason"], "연속 전원 침묵 2회")

    def test_silence_counter_resets_when_conversation_resumes(self):
        # 침묵 #1 → 대화(리셋) → 침묵 #1 은 다시 일반 경로여야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "음.", "target": "self"},
                       {"content": "야.", "target": "b"},
                       {"content": "음.", "target": "self"}],
                 "b": [{"content": "음.", "target": "self"}]},
                locations={"a": "집", "b": "집"}, graph=self._GRAPH,
                time_mode="variable", idle_minutes_schedule=[77],
            )
            jumps: list[dict] = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            # W0 a,b 독백(침묵#1) → W1 a→b(대화, 리셋) → W2 b 독백(침묵#1)
            sim.run("a", max_waves=3, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        self.assertFalse([j for j in jumps if j["mode"] == "idle"], jumps)

    def test_isolated_agent_reached_by_someone_gets_their_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            # a 는 집에서 계속 독백, b 는 회사에 있다가 3번째 턴에 집으로 이동해
            # a 에게 말을 건다.
            sim = self._build(
                tmp,
                {"a": [{"content": "혼잣말.", "target": "self"}],
                 "b": [{"content": "일.",     "target": "self"},
                       {"content": "일.",     "target": "self"},
                       {"content": "집에 갈까.", "target": "self", "move_to": "집"},
                       {"content": "왔어.",   "target": "a"}]},
                locations={"a": "집", "b": "회사"}, graph=self._GRAPH,
                time_mode="variable",
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=10, step_delay=0.0,
                    resume_wave={"a": [], "b": []})

        got = [e for e in sim.shared_log if e.get("speaker") == "b" and "a" in (e.get("targets") or [])]
        self.assertTrue(got)
        # a 는 b 의 발화 다음 wave 에 턴을 받았다.
        w = got[0]["wave"]
        self.assertTrue(any(e.get("speaker") == "a" and e.get("wave") == w + 1
                            for e in sim.shared_log))

    def test_legacy_no_location_scenario_reinjects_everyone_on_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "음.", "target": "self"}],
                 "b": [{"content": "음.", "target": "self"}]},
                locations=None, graph=[],
                time_mode="variable",
            )
            sim._emit = lambda t, d: None
            sim.run("a", max_waves=5, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        for w in range(5):
            spk = {e["speaker"] for e in sim.shared_log if e.get("wave") == w}
            self.assertEqual(spk, {"a", "b"}, f"W{w}")

    def test_co_located_silent_agents_fast_forward_the_night(self):
        # 같은 방(안방)에 있어도 아무도 서로 말을 안 걸면(각자 독백=취침) 연속
        # 전원 침묵 → idle 시간 점프로 밤이 빠르게 지나간다. (밤에 45분씩만
        # 흐르던 버그)
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "...", "target": "self"}],
                 "b": [{"content": "...", "target": "self"}]},
                locations={"a": "안방", "b": "안방"}, graph=self._GRAPH,
                time_mode="variable", sim_start_time="23:00",
            )
            jumps = []
            sim._emit = lambda t, d: (jumps.append(d["minutes"])
                                      if t == "time_jump" else None)
            sim.run("a", max_waves=10, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        self.assertTrue(any(j >= 60 for j in jumps), f"큰 점프가 없다: {jumps}")

    def test_co_located_agents_talking_never_idle_jump(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"a": [{"content": "밥 먹자.", "target": "b"}],
                 "b": [{"content": "그래.",   "target": "a"}]},
                locations={"a": "안방", "b": "안방"}, graph=self._GRAPH,
                time_mode="variable",
            )
            jumps: list[dict] = []
            sim._emit = lambda t, d: (jumps.append(d) if t == "time_jump" else None)
            sim.run("a", max_waves=8, step_delay=0.0,
                    resume_wave={"a": [], "b": []})
        self.assertTrue(jumps)
        self.assertFalse([j for j in jumps if j["mode"] == "idle"])

    # ── 소외 재투입 (starvation reinject) ────────────────────────────────────

    _HOUSE = [
        {"name": "거실",     "connects_to": ["드레스룸"]},
        {"name": "드레스룸", "connects_to": ["거실"]},
    ]
    # 엄마(m)·아이(k)는 거실에서 계속 대화, 아빠(d)는 드레스룸에서 혼잣말.
    _FAMILY = {
        "m": [{"content": "숙제 했니?", "target": "k"}],
        "k": [{"content": "지금 할게.", "target": "m"}],
        "d": [{"content": "넥타이가 어디 있지.", "target": "self"}],
    }
    _FAMILY_LOC = {"m": "거실", "k": "거실", "d": "드레스룸"}

    def _d_waves(self, sim):
        return sorted(e["wave"] for e in sim.shared_log if e.get("speaker") == "d")

    def test_isolated_agent_gets_turn_after_starvation_waves_while_others_talk(self):
        # case1 재현: 아빠가 W0 혼잣말 후 대화가 계속 오가는 동안 영영 턴을 못
        # 받으면 안 된다. starvation_waves=3 → 3 wave(W1~W3) 쉬고 W4 에 턴.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, self._FAMILY, locations=self._FAMILY_LOC,
                              graph=self._HOUSE, time_mode="variable")
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("m", max_waves=10, step_delay=0.0, starvation_waves=3,
                    resume_wave={"m": [], "k": [], "d": []})
        self.assertEqual(self._d_waves(sim), [0, 4, 8])
        # 거실 두 사람은 매 wave 대화 중 — 전원 침묵 분기는 한 번도 안 탔다.
        self.assertFalse([d for t, d in emitted if t == "time_jump" and d["mode"] == "idle"])
        sr = [d for t, d in emitted if t == "starvation_reinject"]
        self.assertEqual([(d["wave"], d["agents"], d["waves_since"]) for d in sr],
                         [(3, ["d"], {"d": 3}), (7, ["d"], {"d": 3})])

    def test_starvation_waves_option_controls_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, self._FAMILY, locations=self._FAMILY_LOC,
                              graph=self._HOUSE, time_mode="variable")
            sim._emit = lambda t, d: None
            sim.run("m", max_waves=7, step_delay=0.0, starvation_waves=1,
                    resume_wave={"m": [], "k": [], "d": []})
        # 최소값 1: 턴을 못 받은 wave 가 1개 생기면 곧바로 재투입(격 wave).
        self.assertEqual(self._d_waves(sim), [0, 2, 4, 6])

    def test_state_locked_agent_is_not_starvation_reinjected(self):
        script = dict(self._FAMILY)
        script["d"] = [{"content": "한숨 자야겠다.", "target": "self", "enter_state": "sleep"}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, script, locations=self._FAMILY_LOC, graph=self._HOUSE,
                time_mode="variable",
                state_categories=[{"id": "sleep", "label": "수면",
                                   "min_minutes": 100000, "max_minutes": 100000}],
            )
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("m", max_waves=10, step_delay=0.0, starvation_waves=3,
                    resume_wave={"m": [], "k": [], "d": []})
        self.assertEqual(self._d_waves(sim), [0])
        self.assertFalse([d for t, d in emitted if t == "starvation_reinject"])

    def test_traveling_agent_is_not_starvation_reinjected(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, self._FAMILY, locations=self._FAMILY_LOC,
                              graph=self._HOUSE, time_mode="variable")
            sim._emit = lambda t, d: None
            # d 를 아주 긴 이동 중 상태로 둔다(월드-부여형 traveling).
            sim._agent_status["d"] = {"state": "traveling", "label": "이동",
                                      "until_elapsed": 10 ** 7}
            sim.run("m", max_waves=10, step_delay=0.0, starvation_waves=3,
                    resume_wave={"m": [], "k": []})
        self.assertEqual(self._d_waves(sim), [])

    def test_no_mass_starvation_reinject_right_after_resume(self):
        # /resume 직후엔 `_last_turn_wave` 가 비어 있다. 한 번도 턴을 안 받은
        # 에이전트를 "run 시작 wave 에 턴을 받은 것"으로 간주해야 재개 첫 wave
        # 끝에 전원이 한꺼번에 쏟아지지 않는다.
        script = dict(self._FAMILY)
        script["g"] = [{"content": "음.", "target": "self"}]
        loc = dict(self._FAMILY_LOC, g="드레스룸")
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, script, locations=loc, graph=self._HOUSE,
                              time_mode="variable", wave_base_init=20)
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim.run("m", max_waves=5, step_delay=0.0, starvation_waves=3,
                    resume_wave={"m": [], "k": []})
        sr = [d for t, d in emitted if t == "starvation_reinject"]
        self.assertEqual(sr[0]["wave"], 23)
        self.assertEqual(sr[0]["agents"], ["d", "g"])
        self.assertEqual(self._d_waves(sim), [24])

    def test_director_prompt_lists_isolated_agents_and_carries_the_rule(self):
        from ABM.system_agent import run_system_agent, DEFAULT_SYSTEM_AGENT_PROMPT
        captured = {}

        def llm(messages, max_tokens=None, **kw):
            captured["user"] = messages[1]["content"]
            return json.dumps({"interventions": [],
                               "director_memo": "", "reason": ""}), "", {}

        run_system_agent(
            system_prompt="", wave=5,
            active_agents={"a": "가온", "b": "나린"},
            silent_agents=[], isolated_agents=["a"], silence_threshold=3,
            repetition_info={}, director_note="", director_memo="",
            key_to_alias={"a": "가온", "b": "나린"}, llm=llm,
        )
        self.assertIn("[고립된 에이전트", captured["user"])
        self.assertIn('ID: "a"', captured["user"].split("[고립된 에이전트")[1].split("[반복")[0])
        self.assertIn("억지로 발화시키지 마십시오", captured["user"])


class SilenceReinjectScopeTests(unittest.TestCase):
    """연속 전원 침묵 재투입 범위 축소 + 빈 wave 안전장치 (runner.py).

    case1 v9 실측: 낮(W31~47, 08:40~18:00) 턴 59개 중 50개가 반복 독백. 전원 침묵
    때마다 가용 전원을 재투입하는데, idle 점프가 남의 상태 해제·예정 이벤트 시점에
    클램프돼 1~16분짜리 짧은 wave 가 많아져 누가 이동을 마칠 때마다 4명 전원이 LLM
    을 호출했다. 이제:
      - 연속 전원 침묵 1회째: 가용(상태 미잠금) 활성 에이전트 전원 재투입(그대로).
      - 2회째부터: 소외 기준 해당자만 — next_wave 가 비어도 된다.
      - 다음 wave 시작(자연 만료·예정 이벤트 편입 뒤)에 그래도 비면 빈 wave
        안전장치가 가용 전원(전원 상태 잠금이면 가장 먼저 풀리는 한 명)을 부른다.
    """

    _GRAPH = [
        {"name": "거실", "connects_to": ["안방", "회사", "학교", "도장"]},
        {"name": "안방", "connects_to": ["거실"]},
        {"name": "회사", "connects_to": ["거실"]},
        {"name": "학교", "connects_to": ["거실"]},
        {"name": "도장", "connects_to": ["거실"]},
    ]
    _TIME_CATS  = [{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}]
    _STATE_CATS = [
        {"id": "sleep", "label": "수면", "min_minutes": 300, "max_minutes": 300},
        {"id": "busy",  "label": "수련", "min_minutes": 20,  "max_minutes": 20},
    ]
    _SOLO = [{"content": "혼잣말.", "target": "self"}]

    def _sim(self, tmp, keys, locations, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        script = {k: self._SOLO for k in keys}
        script.update(kw.pop("script", {}))
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        kw.setdefault("time_categories", self._TIME_CATS)
        kw.setdefault("state_categories", self._STATE_CATS)
        kw.setdefault("idle_minutes_schedule", [60])
        return Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, location_graph=self._GRAPH,
            time_mode="variable", **kw,
        )

    @staticmethod
    def _speakers(turns, wave):
        return {k for w, k, _ in turns if w == wave}

    def _go(self, sim, *, max_waves, resume_wave, events=None, starvation_waves=3):
        emitted: list[tuple[str, dict]] = []
        sim._emit = lambda t, d: emitted.append((t, d))
        turns = NaturalStatusExpiryTests._record_turns(sim)
        sim.run("a", max_waves=max_waves, step_delay=0.0, events=events,
                starvation_waves=starvation_waves, resume_wave=resume_wave)
        return turns, emitted

    # ── 침묵 재투입 범위 ─────────────────────────────────────────────────────

    def test_first_silence_reinjects_every_available_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b", "c"], {"a": "거실", "b": "회사", "c": "안방"})
            sim._agent_status["c"] = {"state": "sleep", "until_elapsed": 9999}
            self._go(sim, max_waves=1, resume_wave={"a": [], "b": []})
        self.assertEqual(sim._pending_wave, {"a": [], "b": []})   # 잠긴 c 제외

    def test_second_silence_reinjects_nobody_when_no_one_is_starved(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "거실", "b": "회사"})
            _, emitted = self._go(sim, max_waves=2, resume_wave={"a": [], "b": []})
        self.assertEqual(sim._pending_wave, {})
        jumps = [d for t, d in emitted if t == "time_jump"]
        # idle 점프 규칙은 그대로 — 재투입 대상이 비어도 2회째부터 idle 스케줄.
        self.assertEqual([(j["wave"], j["mode"]) for j in jumps],
                         [(0, "category"), (1, "idle")])
        self.assertEqual(jumps[1]["reason"], "연속 전원 침묵 2회")

    def test_failed_alert_wave_retries_the_same_agent_instead_of_silence(self):
        # starvation_waves=1. W0·W1 전원 독백(침묵 #1 전원 → #2 해당자 없음) →
        # idle 60분이 12:30 예정 이벤트에 클램프(20분) → W2 는 알림 대상 a 만인데 a 의 턴이 실패한다(LLM 오류).
        # 실패 wave 는 침묵이 아니다(2026-11-02 결정) — 예전엔 침묵 #3 으로 세어 b·d 를 소외 재투입했다.
        # 이제 시계를 멈추고 W3 에 a 만 같은 입력으로 다시 부른다. 소외 재투입은 W3 끝(정상 독백 침묵)부터다.
        events = [{"at_time": "12:30", "type": "system_message",
                   "message": "12:30. 점심시간이다.", "targets": ["a"]}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b", "d"],
                            {"a": "거실", "b": "회사", "d": "학교"},
                            sim_start_time="12:00")
            inner = sim._llm
            calls = {"a": 0}

            def flaky(messages, **kw):
                if "너는 a다." in (messages[0].get("content", "") if messages else ""):
                    calls["a"] += 1
                    if calls["a"] == 3:                        # W2 알림 턴
                        raise RuntimeError("LLM down")
                return inner(messages, **kw)
            sim._llm = flaky
            turns, emitted = self._go(sim, max_waves=4, events=events, starvation_waves=1,
                                      resume_wave={"a": [], "b": [], "d": []})
        self.assertEqual(self._speakers(turns, 1), {"a", "b", "d"})
        self.assertEqual(self._speakers(turns, 2), {"a"})        # 안전장치 미발동
        self.assertEqual(self._speakers(turns, 3), {"a"})        # 실패 wave 재시도
        sr = [(d["wave"], d["agents"]) for t, d in emitted if t == "starvation_reinject"]
        self.assertNotIn(2, [w for w, _ in sr])                   # 실패 wave 에서는 재투입하지 않는다
        rosters = {d["wave"]: d for t, d in emitted if t == "wave_roster"}
        self.assertEqual(rosters[2]["start_elapsed_minutes"], rosters[2]["end_elapsed_minutes"])

    def test_alert_response_wave_is_not_silence(self):
        # 같은 장면에서 a 가 12:30 알림에 정상으로 턴을 하면(2026-10-13) 그 wave 는 침묵이 아니다 — 카운터 리셋,
        # 시간은 일반 추정, 재투입은 전원 침묵 1회째와 같은 가용 전원(a·b·d), 소외 재투입 이벤트 없음.
        events = [{"at_time": "12:30", "type": "system_message",
                   "message": "12:30. 점심시간이다.", "targets": ["a"]}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b", "d"],
                            {"a": "거실", "b": "회사", "d": "학교"},
                            sim_start_time="12:00")
            turns, emitted = self._go(sim, max_waves=4, events=events, starvation_waves=1,
                                      resume_wave={"a": [], "b": [], "d": []})
        self.assertEqual(self._speakers(turns, 2), {"a"})
        self.assertEqual(self._speakers(turns, 3), {"a", "b", "d"})
        self.assertEqual([d for t, d in emitted if t == "starvation_reinject"], [])
        jumps = [(d["wave"], d["mode"]) for t, d in emitted if t == "time_jump"]
        self.assertEqual(jumps[2], (2, "category"))

    # ── 빈 wave 안전장치 ─────────────────────────────────────────────────────

    def test_safety_net_reinjects_all_available_when_nobody_has_a_reason(self):
        # 클램프 없이 idle 60분이 흐른 뒤라 해제·일정 알림 대상이 없다 → 가용 전원.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b", "c"], {"a": "거실", "b": "회사", "c": "안방"})
            sim._agent_status["c"] = {"state": "sleep", "until_elapsed": 9999}
            with self.assertLogs("ABM.simulation.runner", level="INFO") as logs:
                turns, emitted = self._go(sim, max_waves=3,
                                          resume_wave={"a": [], "b": []})
        self.assertEqual(sim._pending_wave, {})      # W2 끝(침묵 #3)도 해당자 없음
        self.assertEqual(self._speakers(turns, 2), {"a", "b"})   # 잠긴 c 제외
        net = [m for m in logs.output if "빈 wave 안전장치" in m]
        self.assertEqual(len(net), 1, logs.output)
        self.assertIn("[W2]", net[0])
        ws2 = next(d for t, d in emitted if t == "wave_start" and d["wave"] == 2)
        self.assertEqual(sorted(ws2["agents"]), ["a", "b"])

    def test_release_or_event_participants_suppress_the_safety_net(self):
        # 빈 current_wave 에 해제 대상(a)이 편입되면 그들만 턴을 받는다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "안방", "b": "회사"})
            sim._agent_status["a"] = {"state": "busy", "until_elapsed": 0}
            with self.assertLogs("ABM.simulation.runner", level="INFO") as logs:
                turns, _ = self._go(sim, max_waves=1, resume_wave={})
        self.assertEqual(self._speakers(turns, 0), {"a"})
        self.assertFalse([m for m in logs.output if "빈 wave 안전장치" in m])

    def test_safety_net_wakes_only_the_earliest_clearing_agent_when_all_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "안방", "b": "회사"})
            sim._agent_status["a"] = {"state": "sleep", "until_elapsed": 500}
            sim._agent_status["b"] = {"state": "busy",  "until_elapsed": 50}
            turns, _ = self._go(sim, max_waves=1, resume_wave={})
        self.assertEqual(self._speakers(turns, 0), {"b"})
        self.assertIn("a", sim._agent_status)

    def test_empty_resume_input_uses_the_safety_net_not_start_agent(self):
        # resume_wave={} 는 "직전 run 의 다음 wave 가 비어 있었다"는 명시적 재개
        # 입력이다(/resume 이 저장된 pending "{}" 를 그대로 넘긴다) — start_agent
        # 한 명이 아니라 끊기지 않은 실행과 같은 경로(안전장치)를 탄다.
        # resume_wave=None(새 시작)만 start_agent 로 시작한다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "거실", "b": "회사"})
            turns, _ = self._go(sim, max_waves=1, resume_wave={})
        self.assertEqual(self._speakers(turns, 0), {"a", "b"})
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "거실", "b": "회사"})
            turns, _ = self._go(sim, max_waves=1, resume_wave=None)
        self.assertEqual(self._speakers(turns, 0), {"a"})

    def test_no_active_agents_still_ends_with_no_agents(self):
        events = [{"wave": 1, "type": "agent_exit", "agent": "a", "message": "퇴장"},
                  {"wave": 1, "type": "agent_exit", "agent": "b", "message": "퇴장"}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "거실", "b": "회사"})
            turns, emitted = self._go(sim, max_waves=5, events=events,
                                      resume_wave={"a": [], "b": []})
        end = next(d for t, d in emitted if t == "simulation_end")
        self.assertEqual(end["end_reason"], "no_agents")
        self.assertEqual({w for w, _, _ in turns}, {0})

    def test_participants_exiting_leaves_the_rest_to_the_safety_net(self):
        # 이번 wave 참가자(a)만 퇴장하고 활성 에이전트(b)가 남았으면 no_agents 로
        # 끝내지 않는다(예전엔 여기서 no_agents 종료).
        events = [{"wave": 0, "type": "agent_exit", "agent": "a", "message": "퇴장"}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b"], {"a": "거실", "b": "회사"})
            turns, emitted = self._go(sim, max_waves=1, events=events,
                                      resume_wave={"a": []})
        self.assertEqual(self._speakers(turns, 0), {"b"})
        end = next(d for t, d in emitted if t == "simulation_end")
        self.assertEqual(end["end_reason"], "max_waves")

    def test_wave_of_only_traveling_participants_is_refilled_with_available_agents(self):
        # 18:00 알림 대상 a 가 하필 이동 중이고 다른 사유자가 없다 — a 를 턴에
        # 올리면 아직 도착 안 한 곳에서 활동한다(W82 재현). a 는 보류, 가용 전원.
        events = [{"at_time": "18:00", "type": "system_message",
                   "message": "18:00. 학원이 끝났다.", "targets": ["a"]}]
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["a", "b", "c"],
                            {"a": "거실", "b": "회사", "c": "안방"},
                            sim_start_time="18:00")
            sim._agent_status["a"] = {"state": "traveling", "until_elapsed": 999,
                                      "arrival_location": "거실"}
            turns, _ = self._go(sim, max_waves=1, events=events, resume_wave={})
            mem = [m.get("content", "") for m in sim.agents["a"].memory]
        self.assertEqual(self._speakers(turns, 0), {"b", "c"})
        self.assertTrue(any("18:00. 학원이 끝났다." in c for c in mem))   # 사실은 전달
        self.assertEqual(sim._agent_status["a"]["state"], "traveling")

    # ── 실측 재현형 ──────────────────────────────────────────────────────────

    def test_short_clamped_wave_after_one_release_gives_the_turn_only_to_that_agent(self):
        # 16:00 낮, 가족 넷이 각자 다른 곳에서 독백. k 는 16:11 에 수련이 끝난다.
        # W0(16:00) f·m·z 독백 → 침묵 #1(10분) → W1(16:10) 침묵 #2 → idle 60분이
        # k 해제 시점에 클램프돼 **1분** → W2(16:11) 는 k 혼자 턴(예전엔 넷 다).
        # 그 뒤 침묵 #3 → 클램프 없는 60분 점프 → W3(17:11) 은 안전장치로 전원.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, ["f", "k", "m", "z"],
                            {"f": "회사", "k": "도장", "m": "거실", "z": "학교"},
                            sim_start_time="16:00")
            sim._agent_status["k"] = {"state": "busy", "until_elapsed": 11}
            turns, emitted = self._go(sim, max_waves=4,
                                      resume_wave={"f": [], "m": [], "z": []})

        jumps = [(d["wave"], d["mode"], d["minutes"], d["clamp_reason"])
                 for t, d in emitted if t == "time_jump"]
        self.assertEqual(jumps[1], (1, "idle", 1, "상태 해제 시점 전까지 60→1분"))
        self.assertEqual(self._speakers(turns, 2), {"k"})
        k_w2 = next(inc for w, k, inc in turns if w == 2 and k == "k")
        self.assertEqual(k_w2[0]["content"], "[씬] 하던 일을 마쳤다: 수련. (도장)")
        # k 의 수련(busy) 자연 만료는 세계 활동이 아니다(2026-10-13 — 자연 만료는 기상·도착만) → 침묵 #3 → 60분.
        self.assertEqual(jumps[2], (2, "idle", 60, None))
        self.assertEqual(self._speakers(turns, 3), {"f", "k", "m", "z"})
        # LLM 턴 수: 3 + 3 + 1 + 4 = 11 (예전 클램프 도입 전: 3 + 3 + 4 + 4 = 14)
        self.assertEqual(len(turns), 11)


class MonologueMorningTimeTests(unittest.TestCase):
    """독백 모델의 아침 — 말은 아무에게도 닿지 않아도 이동·상태 해제·외모 변경·예정 알림 응답이 있으면
    "전원 침묵"이 아니다(2026-10-13). 실측(gpt-6-astra):
      - 532fa382 화: 06:50/07:30/08:25/08:40 알림마다 한 명씩 일어나·옷 입고·화장실·드레스룸으로 가는데 독백이라
        침묵 11회로 쌓여 08:45 에 180분 점프 → 11:45, 다들 12:00 무렵 도착.
      - 8890f96a 목: 07:30 +55분(짱아 옷 입는 중), 08:40 아빠가 깬 직후 +81분.
    """

    GRAPH = [{"name": n, "connects_to": ["거실"]} for n in ("짱아방", "안방", "공용화장실", "드레스룸", "현관")] + [
        {"name": "거실", "connects_to": ["짱아방", "안방", "공용화장실", "드레스룸", "현관"]}]
    ACTIONS = {   # 알림 문구 → 그 알림을 받은 사람의 엔진이 보는 행동(대사는 독백)
        "06:50": {"move_to": "공용화장실"},
        "07:30": {"move_to": "드레스룸"},
        "08:25": {"update_appearance": "교복을 입은 아이"},
        "08:40": {"move_to": "현관"},
    }

    class _AlertLLM:
        """알림을 처음 본 턴에만 행동(이동·외모), 그 밖에는 독백만 — 독백 모델 흉내. 시간 분류는 10분짜리 장면."""

        def __init__(self, actions):
            self.actions, self.done = actions, set()

        def __call__(self, messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys_text:
                return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
            me = next((k for k in ("짱아", "아빠", "짱구", "엄마") if f"너는 {k}다." in sys_text), "?")
            blob = " ".join(str(m.get("content", "")) for m in messages)
            out = {"content": "...", "action_note": "", "target": "self", "move_to": None,
                   "update_appearance": None, "enter_state": None, "bring_along": None}
            for tag, act in self.actions.items():
                if f"ALERT {tag}" in blob and (me, tag) not in self.done:
                    self.done.add((me, tag))
                    out.update(act)
                    break
            return json.dumps(out), "", {}

    def _sim(self, tmp, start="06:30", **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        keys = ("짱아", "아빠", "짱구", "엄마")
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 아침"}], tmp, llm=self._AlertLLM(self.ACTIONS),
            agent_locations={"짱아": "짱아방", "아빠": "안방", "짱구": "짱아방", "엄마": "거실"},
            location_graph=self.GRAPH, time_mode="variable", sim_start_time=start,
            time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 10, "max_minutes": 10}],
            state_categories=[{"id": "sleep", "label": "수면", "min_minutes": 600, "max_minutes": 600}],
            idle_minutes_schedule=[60, 120, 180], max_scene_jump_minutes=0, max_daytime_jump_minutes=0, **kw)
        ev = []
        sim._emit = lambda t, d: ev.append((t, d))
        return sim, ev

    EVENTS = [{"at_time": "06:50", "type": "system_message", "message": "ALERT 06:50 일어날 시간", "targets": ["짱아"]},
              {"at_time": "07:30", "type": "system_message", "message": "ALERT 07:30 출근 준비", "targets": ["아빠"]},
              {"at_time": "08:25", "type": "system_message", "message": "ALERT 08:25 옷 입기", "targets": ["짱구"]},
              {"at_time": "08:40", "type": "system_message", "message": "ALERT 08:40 등원", "targets": ["짱구"]}]

    @staticmethod
    def _clock(sim, elapsed):
        return sim._sim_start_minutes + elapsed

    def test_tuesday_alerts_with_monologue_do_not_skip_the_morning(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp)
            sim.run("짱아", max_waves=30, step_delay=0, starvation_waves=3, events=self.EVENTS,
                    resume_wave={"짱아": [], "아빠": [], "짱구": [], "엄마": []})
        jumps = [d for t, d in ev if t == "time_jump"]
        moves = {(d["agent"], d["to"]): d["wave"] for t, d in ev if t == "agent_move"}
        self.assertIn(("짱구", "현관"), moves)                          # 08:40 알림까지 실제로 갔다
        # 08:40 알림 응답 직후 큰 점프(예전 180분 → 11:45)가 없다 — 첫 idle 단계(60분) 이하.
        wave_0840 = moves[("짱구", "현관")]
        after = [j for j in jumps if j["wave"] in (wave_0840, wave_0840 + 1, wave_0840 + 2)]
        self.assertTrue(after)
        self.assertTrue(all(j["minutes"] <= 60 for j in after), [(j["wave"], j["minutes"], j["mode"]) for j in after])
        self.assertEqual([j["mode"] for j in jumps if j["wave"] == wave_0840], ["category"])
        # 알림·행동이 있었던 wave 는 idle 점프가 아니다.
        acted = {w for w in moves.values()} | {d["wave"] for t, d in ev if t == "appearance_update"}
        self.assertTrue(acted)
        self.assertFalse([j for j in jumps if j["wave"] in acted and j["mode"] == "idle"])
        # 진짜 침묵은 여전히 커진다 — 마지막 행동 뒤 독백만 이어지면 60 → 120 → 180.
        tail = [j["minutes"] for j in jumps if j["wave"] > wave_0840 and j["mode"] == "idle"]
        self.assertIn(120, tail)

    def test_thursday_wake_release_is_not_an_idle_jump(self):
        # 아빠가 08:40 까지 자고(상태 해제 = 활동), 짱아가 07:30 에 옷을 입는다. 그 두 wave 는 일반 추정(10분).
        events = [{"at_time": "07:30", "type": "system_message", "message": "ALERT 08:25 옷 입기", "targets": ["짱아"]}]
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, start="07:00")
            sim._agent_status["아빠"] = {"state": "sleep", "until_elapsed": 100}      # 08:40 기상
            sim.run("짱아", max_waves=25, step_delay=0, starvation_waves=3, events=events,
                    resume_wave={"짱아": [], "짱구": [], "엄마": []})
        jumps = {d["wave"]: d for t, d in ev if t == "time_jump"}
        dress = next(d["wave"] for t, d in ev if t == "appearance_update")
        wake = next(d["wave"] for t, d in ev if t == "agent_status_change" and d.get("agent") == "아빠"
                    and d.get("action") == "clear")
        for w in (dress, wake):
            self.assertEqual(jumps[w]["mode"], "category", (w, jumps[w]))
            self.assertEqual(jumps[w]["minutes"], 10)
        # 깬 직후 wave 도 큰 점프 없음(예전 +81분).
        self.assertLessEqual(jumps[wake + 1]["minutes"], 60)

    def _probe(self, tmp, fn, *, keys=("a", "b"), waves=6, pre=None, events=None, role=(), graph=None, ev_out=None):
        """두 사람(기본) 장면을 돌려 (elapsed, [(wave, mode, minutes)]) — fn(me) 가 그 턴의 추가 출력."""
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "")
            if "시간 관찰자" in sys_text:
                return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
            me = next(k for k in keys if f"너는 {k}다." in sys_text)
            out = {"content": "...", "action_note": "", "target": "self", "move_to": None,
                   "update_appearance": None, "enter_state": None, "bring_along": None}
            out.update(fn(me, messages) or {})
            return json.dumps(out), "", {}

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in keys}
        sim = Simulation(agents, [{"role": "user", "content": "[배경]"}], tmp, llm=llm,
                         agent_locations={k: ("거실" if i % 2 == 0 else "안방") for i, k in enumerate(keys)},
                         location_graph=graph or self.GRAPH, time_mode="variable", sim_start_time="13:00",
                         time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 5, "max_minutes": 5}],
                         state_categories=[{"id": "work", "label": "업무", "min_minutes": 30, "max_minutes": 30},
                                           {"id": "sleep", "label": "수면", "min_minutes": 600, "max_minutes": 600}],
                         idle_minutes_schedule=[60, 120, 180], max_scene_jump_minutes=0,
                         max_daytime_jump_minutes=0, role_type_agents=set(role))
        ev = [] if ev_out is None else ev_out
        sim._emit = lambda t, d: ev.append((t, d))
        if pre:
            pre(sim)
        sim.run(keys[0], max_waves=waves, step_delay=0, events=events, resume_wave={k: [] for k in keys})
        return sim._elapsed_minutes, [(d["wave"], d["mode"], d["minutes"]) for t, d in ev if t == "time_jump"]

    def test_no_op_signals_escalate_like_pure_monologue(self):
        # QA probe — 도달 불가 move_to 반복·같은 외모 반복은 세계 변화가 아니다 → 순수 독백과 똑같이 커진다
        # (6 wave 725분, 예전 판정이면 30분).
        with tempfile.TemporaryDirectory() as tmp:
            pure, _ = self._probe(tmp, lambda me, m: {})
            bad_move, _ = self._probe(tmp, lambda me, m: {"move_to": "없는장소"} if me == "a" else {})
            same_look, _ = self._probe(tmp, lambda me, m: {"update_appearance": "같은 옷"} if me == "a" else {},
                                       pre=lambda sim: sim._agent_visual.__setitem__("a", "같은 옷"))
        self.assertEqual(pure, 725)
        self.assertEqual(bad_move, pure)
        self.assertEqual(same_look, pure)

    def test_work_state_cycling_is_not_activity(self):
        # b 가 업무(30분)에 들어가 만료될 때마다 같은 업무로 다시 들어간다 — 자연 만료는 기상·도착만, 같은 상태 재진입은
        # 활동이 아니다(QA 실측 대부분이 custom 업무 상태의 30~50분 순환이었다).
        with tempfile.TemporaryDirectory() as tmp:
            _, jumps = self._probe(tmp, lambda me, m: {"enter_state": "work"} if me == "b" else {}, waves=8)
        self.assertIn("idle", [mode for _, mode, _ in jumps[2:]])

    def test_lone_wakeful_agent_does_not_stretch_the_night(self):
        # 532fa382 W234~238 — 다들 자는데 짱아 혼자 거실↔방을 오가며 외모를 바꾼다. 혼자의 활동은 침묵으로 쳐
        # 60·120·180 으로 커지고, 아침에 한 명이 깨면(기상 = 자연 수면 만료) 그 wave 는 리셋.
        def act(me, messages):
            if me == "a":
                n = sum(1 for m in messages if m.get("role") == "assistant")
                return {"move_to": "안방" if n % 2 == 0 else "거실", "update_appearance": f"잠옷 {n}"}
            return {"enter_state": "sleep"}

        def pre(sim):
            for k, until in (("b", 400), ("c", 900), ("d", 900)):
                sim._agent_status[k] = {"state": "sleep", "until_elapsed": until}
        with tempfile.TemporaryDirectory() as tmp:
            _, jumps = self._probe(tmp, act, keys=("a", "b", "c", "d"), waves=7, pre=pre)
        idle = [mn for _, mode, mn in jumps if mode == "idle"]
        self.assertGreaterEqual(len(idle), 3, jumps)
        self.assertIn(120, idle)

    def test_lone_multi_hop_trip_is_not_idle_jumped(self):
        # case1_v12 W132~134 — 다들 자는데 아빠 혼자 안방화장실→드레스룸→안방으로 가며 hop 마다 idle 점프(+60·+120)를
        # 맞아 23:17 출발이 02:17 에야 끝났다. 목적지를 향한 다중 hop 이동(mid-trip)은 혼자여도 활동이다.
        graph = [{"name": "거실", "connects_to": ["안방", "복도"]}, {"name": "안방", "connects_to": ["거실"]},
                 {"name": "복도", "connects_to": ["거실", "서재"]}, {"name": "서재", "connects_to": ["복도", "끝방"]},
                 {"name": "끝방", "connects_to": ["서재"]}]

        def act(me, messages):
            if me == "a" and not any(m.get("role") == "assistant" for m in messages):
                return {"move_to": "끝방"}   # 거실→복도→서재→끝방(3 hop), 이후 턴은 독백(move_to null = 이어서 간다)
            return {} if me == "a" else {"enter_state": "sleep"}

        def pre(sim):
            for k in ("b", "c"):
                sim._agent_status[k] = {"state": "sleep", "until_elapsed": 900}
        ev = []
        with tempfile.TemporaryDirectory() as tmp:
            sim_elapsed, jumps = self._probe(tmp, act, keys=("a", "b", "c"), waves=6, pre=pre, graph=graph, ev_out=ev)
        moves = [(d["wave"], d["to"]) for t, d in ev if t == "agent_move" and d["agent"] == "a"]
        self.assertEqual([to for _, to in moves], ["복도", "서재", "끝방"], moves)
        move_waves = {w for w, _ in moves}
        self.assertFalse([j for j in jumps if j[0] in move_waves and j[1] == "idle"], jumps)
        # 도착 뒤 혼자 독백만 이어지면 다시 침묵으로 커진다.
        self.assertIn("idle", [mode for w, mode, _ in jumps if w > max(move_waves)], jumps)

    def test_snooze_and_role_type_alert_responses_are_not_activity(self):
        events = [{"at_time": "13:20", "type": "system_message", "message": "ALERT 알람", "targets": ["a"]}]
        with tempfile.TemporaryDirectory() as tmp:
            # a 는 자고 있다가 알람에 같은 수면을 다시 선언한다(스누즈). b 는 혼자 깨어 독백.
            _, snooze = self._probe(tmp, lambda me, m: {"enter_state": "sleep"} if me == "a" else {}, waves=6,
                                    events=events,
                                    pre=lambda sim: sim._agent_status.__setitem__(
                                        "a", {"state": "sleep", "until_elapsed": 600}))
            _, asleep = self._probe(tmp, lambda me, m: {"enter_state": "sleep"} if me == "a" else {}, waves=6,
                                    pre=lambda sim: sim._agent_status.__setitem__(
                                        "a", {"state": "sleep", "until_elapsed": 600}))
            _, plain = self._probe(tmp, lambda me, m: {}, waves=6)
            _, role = self._probe(tmp, lambda me, m: {}, waves=6, events=events, role=("a",))
        # 스누즈 알람이 있어도 알람이 없는 밤과 시간 흐름의 **모양**이 같다(알람 wave 만 이벤트 클램프로 짧아질 수 있음).
        self.assertEqual([mode for _, mode, _ in snooze], [mode for _, mode, _ in asleep], (snooze, asleep))
        self.assertEqual([mode for _, mode, _ in role], [mode for _, mode, _ in plain])

    def test_genuine_silence_still_escalates_and_all_asleep_jumps_to_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, start="13:00")
            sim.run("짱아", max_waves=5, step_delay=0, starvation_waves=99,
                    resume_wave={"짱아": [], "아빠": [], "짱구": [], "엄마": []})
        self.assertEqual([(d["mode"], d["minutes"]) for t, d in ev if t == "time_jump"],
                         [("category", 10), ("idle", 60), ("idle", 120), ("idle", 180), ("idle", 180)])
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, start="22:00")
            for k, until in (("짱아", 300), ("아빠", 420), ("짱구", 360), ("엄마", 480)):
                sim._agent_status[k] = {"state": "sleep", "until_elapsed": until}
            # 깨워진 사람은 잠꼬대하며 같은 수면을 다시 선언한다(재선언 = 새 상태가 아니라 활동 아님).
            sim._llm = lambda messages, **kw: (json.dumps({
                "content": "드르렁", "action_note": "", "target": "self", "move_to": None,
                "update_appearance": None, "enter_state": "sleep"}), "", {}) if "시간 관찰자" not in (
                messages[0].get("content", "")) else (json.dumps({"category": "normal_scene"}), "", {})
            sim.run("짱아", max_waves=1, step_delay=0, resume_wave={})
        idle = [d for t, d in ev if t == "time_jump" and d["mode"] == "idle"]
        self.assertEqual(idle[0]["reason"], "전원 상태(수면·이동 등) 해제 대기")
        self.assertEqual(idle[0]["minutes"], 300)


class DirectorPlacementAwarenessTests(unittest.TestCase):
    """디렉터 프롬프트에 에이전트 위치를 넘겨 물리적으로 말이 안 되는 자극을
    막는다 (ABM/simulation/system.py::_SystemMixin._director_placement_summary).

    배경: 디렉터가 위치를 전혀 모른 채 개입해, 동네에 나가 있는 에이전트에게
    "찌개 냄새가 방 안까지 스며든다" 같은 실내 전용 자극을 보내는 사고가 실제
    시나리오에서 관측됐다. 개별 에이전트의 사적 기억·관계까지는 주지 않고
    "누가 어디 있는지"(장소별 그룹핑 + 외부 여부)만 최소한으로 준다.
    """

    _GRAPH = [
        {"name": "거실",   "connects_to": ["동네"], "zone": "우리집"},
        {"name": "동생방", "connects_to": ["거실"], "zone": "우리집"},
        {"name": "동네",   "connects_to": ["거실"], "is_exterior": True},
    ]

    def _make_llm(self):
        return lambda *a, **kw: (json.dumps({
            "content": "...", "action_note": "", "target": "self",
            "move_to": None, "update_appearance": None,
        }), "", {})

    def test_placement_summary_groups_by_location_and_flags_exterior(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192)
                      for k in ("a", "b", "c")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=self._make_llm(),
                agent_locations={"a": "거실", "b": "거실", "c": "동네"},
                location_graph=self._GRAPH,
            )
            summary = sim._director_placement_summary()

        self.assertIn("거실: a, b", summary)
        self.assertIn("동네 (외부): c", summary)

    def test_placement_summary_empty_for_legacy_no_location_scenario(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in ("a", "b")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=self._make_llm(),
            )
            self.assertEqual(sim._director_placement_summary(), "")

    def test_director_prompt_carries_placement_and_the_locality_rule(self):
        llm = _DirectorLLM()
        with tempfile.TemporaryDirectory() as tmp:
            from ABM.agent import Agent
            from ABM.simulation import Simulation
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in ("a", "c")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                llm=llm,
                agent_locations={"a": "거실", "c": "동네"},
                location_graph=self._GRAPH,
                system_agent={"enabled": True, "intervention_interval": 1,
                              "silence_threshold": 99, "display_name": "내레이터"},
            )
            sim._emit = lambda *a, **k: None
            sim._last_spoke_wave = {k: 9 for k in agents}
            sim._run_system_agent(10, {k: [] for k in agents})

        prompt = llm.director_calls[-1]
        self.assertIn("[에이전트 위치]", prompt)
        self.assertIn("동네 (외부): c", prompt)
        self.assertIn("실제로 있는 곳에서 지각 가능해야", prompt)

    def test_placement_section_omitted_when_summary_is_empty(self):
        from ABM.system_agent import run_system_agent
        captured = {}

        def llm(messages, max_tokens=None, **kw):
            captured["user"] = messages[1]["content"]
            return json.dumps({"interventions": [],
                               "director_memo": "", "reason": ""}), "", {}

        run_system_agent(
            system_prompt="", wave=1,
            active_agents={"a": "가온"}, silent_agents=[], silence_threshold=3,
            repetition_info={}, director_note="", director_memo="",
            key_to_alias={"a": "가온"}, llm=llm,
            placement_summary="",
        )
        # 규칙 문구 자체는 "[에이전트 위치] 섹션이 없다면..."처럼 그 이름을
        # 언급하므로, 여기서는 실제 섹션 블록([활성 에이전트] 앞부분)에만
        # 나타나지 않는지를 본다.
        before_agents = captured["user"].split("[활성 에이전트]")[0]
        self.assertNotIn("[에이전트 위치]", before_agents)


class DirectorRepetitionDetectionTests(unittest.TestCase):
    """디렉터의 반복 에이전트 판정 — content="..."(말 안 함)를 반복으로 오탐하지 않는다.

    과묵한 캐릭터는 매 턴 content="..."에 행동 묘사만 담는다. 예전엔 content만
    비교해 유사도 100%로 매 interval 반복 플래그가 떠, 디렉터가 그 한 명만
    "반복되는 생각에서 벗어나라"고 계속 붙잡았다. 이제 대사가 없으면 action_note로
    폴백해 "표현된 행동"이 실제로 도는지를 본다.
    """

    def _repetition_block(self, tmp, shared_log):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        llm    = _DirectorLLM()
        agents = {k: Agent(k, k, tmp, token_limit=8192) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            system_agent={"enabled": True, "intervention_interval": 1,
                          "silence_threshold": 99, "display_name": "내레이터"},
        )
        sim._emit = lambda *a, **k: None
        # _last_spoke_wave 를 최근으로 맞춰 침묵 목록이 비게 한다 (반복만 보려고).
        sim._last_spoke_wave = {k: 9 for k in agents}
        sim.shared_log = shared_log
        sim._run_system_agent(10, {k: [] for k in agents})
        prompt = llm.director_calls[-1]
        return prompt.split("[반복 중인 에이전트")[1].split("[")[0]

    def _log(self, speaker, content, action_note, n=4):
        return [{"speaker": speaker, "content": content, "action_note": action_note}
                for _ in range(n)]

    def test_normalize_utterance_drops_pure_filler(self):
        from ABM.simulation._constants import _normalize_utterance
        for filler in ("...", "…", "", "   ", ". . .", "—", "ㆍㆍ"):
            self.assertIsNone(_normalize_utterance(filler, ""))
        # 필러 content + 실제 행동 → 행동으로 폴백
        self.assertEqual(_normalize_utterance("...", "천장을 본다"), "천장을 본다")
        # 최소한의 발성도 발화로 친다(필러 아님)
        self.assertEqual(_normalize_utterance("으으...", ""), "으으...")
        # 둘 다 비면 None
        self.assertIsNone(_normalize_utterance("", "   "))

    def test_silent_character_with_varied_actions_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = (
                [{"speaker": "a", "content": "...", "action_note": act}
                 for act in ("천장을 본다", "세수를 한다", "드레스룸으로 간다", "휴대폰을 본다")]
                + self._log("b", "빨리 준비해", "재촉한다")   # b 는 같은 대사 반복
            )
            block = self._repetition_block(tmp, log)
            self.assertNotIn('"a"', block)   # 회귀: 과묵 캐릭터는 안 잡힌다
            self.assertIn('"b"', block)      # 실제 대사 반복은 여전히 잡힌다

    def test_silent_character_repeating_one_action_is_still_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = self._log("a", "...", "소파에 앉아 휴대폰을 본다")
            block = self._repetition_block(tmp, log)
            self.assertIn('"a"', block)   # 행동까지 똑같이 반복하면 진짜 정체 — 잡아야 한다

    def test_all_filler_history_scores_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = self._log("a", "...", "")   # 대사도 행동도 없음
            block = self._repetition_block(tmp, log)
            self.assertNotIn('"a"', block)


class DirectorRecentActivityTests(unittest.TestCase):
    """디렉터가 요약 없이도 최근 활동을 직접 읽는다 (D1).

    어휘 유사도(`_repetition_score`)는 축자 반복만 잡는다. 표현을 바꿔가며 같은
    화제를 맴도는 주제 반복은 디렉터가 `[최근 활동]` 다이제스트를 보고 판단한다.
    """

    def test_digest_groups_by_wave_and_falls_back_to_action(self):
        from ABM.simulation._constants import _recent_activity_digest
        log = [
            {"wave": 1, "speaker": "a", "content": "옛날 발화", "action_note": ""},
            {"wave": 5, "speaker": "a", "content": "...", "action_note": "천장을 본다"},
            {"wave": 5, "speaker": "b", "content": "일어나", "action_note": ""},
            {"wave": 6, "speaker": "b", "content": "밥 먹어", "action_note": ""},
        ]
        out = _recent_activity_digest(log, {"a": "김", "b": "이"}, waves=2)
        self.assertIn("— Wave 5 —", out)
        self.assertIn("— Wave 6 —", out)
        self.assertNotIn("옛날 발화", out)          # window 밖
        self.assertIn("김: (천장을 본다)", out)      # 필러 → 행동 폴백
        self.assertIn("이: 일어나", out)
        self.assertEqual(_recent_activity_digest([], {}), "")

    def test_digest_is_line_capped_keeping_the_most_recent(self):
        # digest_waves 를 크게 잡아도 총 라인은 max_lines 로 캡되고 최근이 남는다.
        from ABM.simulation._constants import _recent_activity_digest
        log = [
            {"wave": w, "speaker": "a", "content": f"발화 w{w}", "action_note": ""}
            for w in range(1, 41)
        ]
        out = _recent_activity_digest(log, {}, waves=40, max_lines=10)
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 11)          # +1 = "(이전 wave 생략)" 헤더
        self.assertIn("발화 w40", out)                # 최근은 남는다
        self.assertNotIn("발화 w1", out)              # 오래된 건 잘린다
        self.assertTrue(lines[0].startswith("— "))    # 첫 줄은 항상 헤더

    def test_director_prompt_includes_recent_activity_and_threshold(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.simulation._constants import _REPEAT_THRESHOLD

        with tempfile.TemporaryDirectory() as tmp:
            llm    = _DirectorLLM()
            agents = {k: Agent(k, k, tmp, token_limit=8192) for k in ("a", "b")}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
                system_agent={"enabled": True, "intervention_interval": 1,
                              "silence_threshold": 99, "display_name": "내레이터"},
            )
            sim._emit = lambda *a, **k: None
            sim._last_spoke_wave = {k: 9 for k in agents}
            # 주제 반복: 매 wave 표현을 바꿔 같은 욕구(배고픔·점심)를 맴돈다.
            # 어휘 유사도는 낮아 [반복 중인 에이전트]에는 안 잡힌다.
            sim.shared_log = [
                {"wave": w, "speaker": "a", "content": c, "action_note": ""}
                for w, c in [
                    (7, "언제 점심시간이야? 배고파 죽겠어, 오늘 급식 뭐지?"),
                    (8, "이제 조금만 있으면 점심이다! 배고파서 쓰러질 것 같아"),
                    (9, "10분 남았다! 급식 메뉴 진짜 궁금해, 빨리 종 쳐라"),
                ]
            ]
            sim._run_system_agent(10, {k: [] for k in agents})
            prompt = llm.director_calls[-1]

            self.assertIn("[최근 활동", prompt)
            self.assertIn("— Wave 9 —", prompt)
            self.assertIn("10분 남았다", prompt)
            # 어휘 반복은 안 잡혔다 — 디렉터는 [최근 활동]으로만 알 수 있다
            rep = prompt.split("[반복 중인 에이전트")[1].split("[최근 활동")[0]
            self.assertIn("없음", rep)
            # 반복 임계값 % 는 상수에서 온다 (하드코딩 제거)
            self.assertIn(f"{int(_REPEAT_THRESHOLD * 100)}%", prompt)


class DirectorViewAndCostTests(unittest.TestCase):
    """`system_agent.digest_waves` (디렉터 시야) + `director_call` 관측 이벤트.

    요약(summary_interval)을 제거하고, 디렉터가 되짚는 창을 직접 조절 가능하게 한
    변경. 창을 키우며 비용(prompt_tokens/elapsed_ms)을 보고 조절하라는 취지라
    director_call 이벤트가 **개입 여부와 무관하게** 매 디렉터 호출에서 나와야 한다.
    """

    def _sim(self, tmp, *, digest_waves=None, director_result=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        res = director_result if director_result is not None else {
            "interventions": [], "director_memo": "", "reason": "x",
        }

        def llm(messages, max_tokens=None, **kw):
            user = "\n".join(m.get("content", "") for m in messages[1:])
            if "[현재 Wave:" in user:
                return json.dumps(res), "", {"prompt_tokens": 1234}
            return json.dumps({"content": "네.", "action_note": "", "target": "self",
                               "move_to": None, "update_appearance": None}), "", {}

        sa = {"enabled": True, "intervention_interval": 1, "silence_threshold": 3,
              "display_name": "내레이터"}
        if digest_waves is not None:
            sa["digest_waves"] = digest_waves
        agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=8192)}
        sim = Simulation(agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
                         llm=llm, system_agent=sa)
        return sim

    def test_digest_waves_is_clamped(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._sim(tmp, digest_waves=100)._sys_digest_waves, 20)
            self.assertEqual(self._sim(tmp, digest_waves=0)._sys_digest_waves, 2)
            self.assertEqual(self._sim(tmp, digest_waves=8)._sys_digest_waves, 8)

    def test_digest_waves_defaults_to_six(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._sim(tmp)._sys_digest_waves, 6)

    def test_director_call_event_fires_even_without_intervention(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, digest_waves=9)          # 개입 없는 기본 result
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._run_system_agent(4, {"a": []})

            calls = [d for t, d in emitted if t == "director_call"]
            self.assertEqual(len(calls), 1)
            c = calls[0]
            self.assertEqual(c["wave"], 4)
            self.assertEqual(c["digest_waves"], 9)
            self.assertEqual(c["prompt_tokens"], 1234)
            self.assertIsInstance(c["prompt_chars"], int)
            self.assertIsInstance(c["elapsed_ms"], int)
            self.assertFalse(c["intervened"])
            self.assertFalse(c["failed"])
            # 개입/세계사건 이벤트는 없어야 한다
            self.assertNotIn("system_intervention", [t for t, _ in emitted])

    def test_director_call_reports_intervention_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, director_result={
                "interventions": [
                    {"targets": ["a"], "message": "일어나"},
                    {"targets": ["all"], "message": "종이 울린다"},
                ],
                "director_memo": "", "reason": "x",
            })
            emitted: list[tuple[str, dict]] = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._run_system_agent(4, {"a": []})
            c = next(d for t, d in emitted if t == "director_call")
            self.assertTrue(c["intervened"])
            self.assertEqual(c["n_interventions"], 2)
            ivs = [d for t, d in emitted if t == "system_intervention"]
            self.assertEqual(len(ivs), 2)
            self.assertEqual(ivs[1]["target_label"], "전체")

        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            # 디렉터가 깨진 응답 → run_system_agent 가 None
            sim._llm = lambda *a, **k: ("not json", "", {})
            emitted = []
            sim._emit = lambda t, d: emitted.append((t, d))
            sim._run_system_agent(4, {"a": []})
            c = next(d for t, d in emitted if t == "director_call")
            self.assertTrue(c["failed"])
            self.assertFalse(c["intervened"])

    def test_summary_interval_in_old_config_is_ignored_not_rejected(self):
        # 구 시나리오 JSON 은 summary_interval 을 들고 있다 — pydantic extra=ignore.
        cfg = SimStartConfig(agents=[_agent("a")], background="", start_agent="a",
                             summary_interval=5)
        self.assertFalse(hasattr(cfg, "summary_interval"))


# ── 계약 프리즈 중단 / 프리뷰 (backend/api/simulation) ─────────────────────────

_BACKGROUND = [{"role": "user", "content": "[배경] 테스트"}]

_ZONED_NODES = [
    {"name": "안방", "connects_to": ["거실"], "zone": "집"},
    {"name": "거실", "connects_to": ["안방"], "zone": "집"},
]


def _sim_cfg(**over) -> SimStartConfig:
    base = dict(
        agents=[AgentConfig(name="a", system_prompt="너는 a다."),
                AgentConfig(name="b", system_prompt="너는 b다.")],
        background="테스트 배경",
        start_agent="a",
    )
    base.update(over)
    return SimStartConfig(**base)


def _agents_like_lifecycle(cfg: SimStartConfig, tmp: str) -> dict:
    """lifecycle.py / load.py / resume.py 가 Agent 를 만드는 방식 그대로."""
    from ABM.agent import Agent
    return {
        a.name: Agent(
            a.name, a.system_prompt, tmp,
            token_limit=cfg.token_limit,
            extra_fields=[f.model_dump() for f in cfg.extra_fields],
            output_format_template=cfg.effective_output_format_override(),
        )
        for a in cfg.agents
    }


class ContractFreezeTests(unittest.TestCase):
    """C1 — 출력 계약은 더 이상 시나리오에 얼려 저장되지 않는다.

    프리즈의 실제 피해: 엔진에 기능을 추가해도(예: move_to 사람 지목 → 랑데부)
    기존 시나리오는 옛 지시어에 묶여 그 기능이 **조용히** 죽는다. 게다가 현재
    템플릿에는 `<MOVE_TO_HINT>` 자리표시자가 있어 그대로 프리즈하면 미치환
    문자열이 DB 에 들어간다.
    """

    def test_default_output_format_endpoint_returns_empty(self):
        from backend.api.simulation.scenarios import get_default_output_format

        body = get_default_output_format()
        self.assertEqual(body, {"template": ""})
        # 자리표시자·스키마가 스냅샷으로 새어 나가지 않는지
        self.assertNotIn("<MOVE_TO_HINT>", body["template"])
        self.assertNotIn("[Important Output Format]", body["template"])

    def test_override_is_forwarded_only_when_actually_set(self):
        self.assertIsNone(_sim_cfg().effective_output_format_override())
        self.assertIsNone(_sim_cfg(output_format_override="").effective_output_format_override())
        cfg = _sim_cfg(output_format_override="\n\n[출력] 커스텀\n")
        self.assertEqual(cfg.effective_output_format_override(), "\n\n[출력] 커스텀\n")

    def test_legacy_frozen_field_is_ignored_even_when_present(self):
        cfg = _sim_cfg(output_format_template=_LEGACY_FROZEN_TEMPLATE)
        self.assertIsNone(cfg.effective_output_format_override())
        # 새 오버라이드가 함께 있으면 그쪽이 유일한 진실
        both = _sim_cfg(output_format_template=_LEGACY_FROZEN_TEMPLATE,
                        output_format_override="\n\n[출력] 커스텀\n")
        self.assertEqual(both.effective_output_format_override(), "\n\n[출력] 커스텀\n")

    def test_config_without_the_new_field_still_parses(self):
        # DB 에 남아 있는 옛 config_json 은 output_format_override 키가 아예 없다.
        raw = json.loads(_sim_cfg(output_format_template=_LEGACY_FROZEN_TEMPLATE)
                         .model_dump_json())
        raw.pop("output_format_override")
        cfg = SimStartConfig(**raw)
        self.assertEqual(cfg.output_format_override, "")
        self.assertIsNone(cfg.effective_output_format_override())

    def test_loaded_legacy_scenario_gets_the_current_engine_contract(self):
        # 핵심 회귀: 옛 프리즈 문자열을 들고 있는 시나리오를 로드해도 그 값은
        # 무시되고, 엔진이 **현재 설정**으로 계약을 다시 만든다.
        from ABM.simulation import Simulation

        cfg = _sim_cfg(output_format_template=_LEGACY_FROZEN_TEMPLATE,
                       location_graph=_ZONED_NODES, time_per_wave=30)
        with tempfile.TemporaryDirectory() as tmp:
            agents = _agents_like_lifecycle(cfg, tmp)
            Simulation(agents, _BACKGROUND, tmp,
                       location_graph=[dict(n) for n in _ZONED_NODES],
                       time_per_wave=30)
            text = agents["a"].get_system_message(["b"], {"b": "비"})["content"]

        self.assertIn("만나러 갈 사람의 ID", text)
        self.assertIn("다음 발화에서 다른 장소나 다른 사람을 넣으면", text)  # 신규 문구
        self.assertNotIn("이동할 위치 이름, 또는", text)                    # 옛 프리즈 문구
        self.assertIn("[위치 그래프", text)
        self.assertIn("[시간 인식]", text)
        self.assertEqual(agents["a"].system_prompt, "너는 a다.")

    def test_explicit_override_still_wins_at_load_time(self):
        from ABM.simulation import Simulation

        cfg = _sim_cfg(output_format_override="\n\n[출력] 그냥 아무 말이나 하세요.\n",
                       location_graph=_ZONED_NODES, time_per_wave=30)
        with tempfile.TemporaryDirectory() as tmp:
            agents = _agents_like_lifecycle(cfg, tmp)
            Simulation(agents, _BACKGROUND, tmp,
                       location_graph=[dict(n) for n in _ZONED_NODES],
                       time_per_wave=30)
            text = agents["a"].get_system_message(["b"], {"b": "비"})["content"]

        self.assertIn("[출력] 그냥 아무 말이나 하세요.", text)
        self.assertNotIn("[Important Output Format]", text)
        # 오버라이드는 출력 계약만 대체한다 — 세계 계약은 계속 엔진 소유
        self.assertIn("[위치 그래프", text)
        self.assertIn("[시간 인식]", text)


class ScenarioContractPersistenceTests(unittest.TestCase):
    """C2 — 시나리오 CRUD/복제에서 계약 필드 왕복 정합성."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmpdir.name) / "memory.db"
        conn = get_db()
        init_tables(conn)
        migrate_db(conn)
        conn.commit()
        conn.close()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmpdir.cleanup()

    def _save(self, cfg, name="시나리오"):
        from backend.api.simulation.scenarios import create_scenario
        from backend.api.simulation.schemas import ScenarioSave
        return create_scenario(ScenarioSave(name=name, config=cfg))["id"]

    def _loaded(self, sid) -> SimStartConfig:
        from backend.api.simulation.scenarios import list_scenarios
        row = next(r for r in list_scenarios() if r["id"] == sid)
        return SimStartConfig(**row["config"])

    def test_new_scenario_saves_an_empty_output_format(self):
        # 프론트가 아직 옛 필드를 보내더라도 죽은 지시어를 저장하지 않는다.
        sid = self._save(_sim_cfg(output_format_template=_LEGACY_FROZEN_TEMPLATE))
        cfg = self._loaded(sid)
        self.assertEqual(cfg.output_format_template, "")
        self.assertEqual(cfg.output_format_override, "")
        self.assertIsNone(cfg.effective_output_format_override())

    def test_override_round_trips_through_save_load_clone_and_update(self):
        from backend.api.simulation.scenarios import update_scenario
        from backend.api.simulation.schemas import ScenarioSave

        override = "\n\n[출력] 커스텀 계약\n"
        sid = self._save(_sim_cfg(output_format_override=override,
                                  location_graph=_ZONED_NODES))
        loaded = self._loaded(sid)
        self.assertEqual(loaded.output_format_override, override)
        self.assertEqual([n.name for n in loaded.location_graph], ["안방", "거실"])

        # 복제 = 로드한 config 를 그대로 다시 저장
        clone_id = self._save(loaded, name="시나리오 (복사본)")
        self.assertNotEqual(clone_id, sid)
        self.assertEqual(self._loaded(clone_id).output_format_override, override)

        # 수정 — 오버라이드 해제하면 다시 엔진 생성 경로로 돌아온다
        update_scenario(sid, ScenarioSave(name="시나리오", config=_sim_cfg()))
        self.assertIsNone(self._loaded(sid).effective_output_format_override())


class ContractPreviewEndpointTests(unittest.TestCase):
    """C4 — POST /api/simulation/contract-preview (읽기 전용)."""

    def _preview(self, **kw):
        from backend.api.simulation.contract import preview_engine_contract
        from backend.api.simulation.schemas import ContractPreviewRequest
        return preview_engine_contract(ContractPreviewRequest(**kw))

    def test_preview_matches_what_the_engine_actually_injects(self):
        # 미리보기가 의미를 가지려면 실제 주입본과 **글자 단위로** 같아야 한다.
        # flat 타깃 경로와, 위치 그래프가 있을 때의 situation_targets 경로 둘 다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        infection = {"enabled": True, "disease_name": "독감"}
        res = self._preview(location_graph=_ZONED_NODES, time_per_wave=30,
                            infection_model=infection,
                            available_targets=["b"], key_to_alias={"b": "비"})
        # 위치 그래프가 있는 시나리오의 실제 <TARGETS>는 flat 목록이 아니라
        # "[현재 상황]에서 확인" 안내다 — 프론트가 그때 situation_targets=True를 보낸다.
        res_sit = self._preview(location_graph=_ZONED_NODES, time_per_wave=30,
                                infection_model=infection, situation_targets=True,
                                available_targets=["b"], key_to_alias={"b": "비"})

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, "너는 a다.", tmp, token_limit=8192,
                               extra_fields=_FIELDS) for k in ("a", "b")}
            Simulation(agents, _BACKGROUND, tmp,
                       location_graph=[dict(n) for n in _ZONED_NODES],
                       time_per_wave=30, infection_model=infection)
            injected = agents["a"].get_system_message(["b"], {"b": "비"})["content"]
            injected_sit = agents["a"].get_system_message(
                ["b"], {"b": "비"}, situation_targets=True)["content"]
            world = agents["a"].engine_contract

        self.assertEqual(injected, "너는 a다." + res.contract)
        self.assertEqual(injected_sit, "너는 a다." + res_sit.contract)
        self.assertNotEqual(res.contract, res_sit.contract)   # target 블록이 실제로 다르다
        self.assertEqual(res.world_contract, world)
        self.assertEqual(res.contract, res.world_contract + res.output_contract)
        self.assertEqual(res.warnings, [])

    def test_preview_reflects_feature_toggles(self):
        # time_per_wave 기본값은 SimStartConfig 와 같은 30 이므로, "아무 feature
        # 없음" 을 보려면 명시적으로 꺼야 한다 (프론트는 항상 폼 값을 보낸다).
        bare = self._preview(time_per_wave=0)
        self.assertEqual(bare.world_contract, "")
        self.assertIn("- move_to: 이동할 위치 이름", bare.contract)
        self.assertNotIn("만나러 갈 사람의 ID", bare.contract)
        self.assertEqual(
            bare.flags.model_dump(),
            {"has_location_graph": False, "has_zone": False, "time_enabled": False,
             "infection_enabled": False, "include_output_schema": True},
        )

        # 기본값(time_per_wave 생략)은 SimStartConfig 와 동일하게 시간 활성이다
        self.assertTrue(self._preview().flags.time_enabled)

        # variable 모드는 time_per_wave 가 0 이어도 시간 활성
        timed = self._preview(time_mode="variable")
        self.assertTrue(timed.flags.time_enabled)
        self.assertIn("[시간 인식]", timed.world_contract)

        flat = self._preview(location_graph=[{"name": "매장", "connects_to": []}])
        self.assertTrue(flat.flags.has_location_graph)
        self.assertFalse(flat.flags.has_zone)
        self.assertIn("만나러 갈 사람의 ID", flat.contract)

        zoned = self._preview(location_graph=_ZONED_NODES)
        self.assertTrue(zoned.flags.has_zone)
        self.assertIn("[구역: 집]", zoned.world_contract)

        sick = self._preview(infection_model={"enabled": True, "disease_name": "독감"})
        self.assertTrue(sick.flags.infection_enabled)
        self.assertIn("독감", sick.world_contract)

    def test_preview_renders_extra_fields_in_the_output_schema(self):
        res = self._preview(extra_fields=[{"name": "stress", "default": "0"}])
        self.assertIn('"stress"', res.output_contract)
        self.assertNotIn('"emotion"', res.output_contract)

    def test_preview_uses_a_placeholder_target_when_none_given(self):
        res = self._preview()
        self.assertIn('- ID: "agent_id"', res.output_contract)
        self.assertIn("표시 이름", res.output_contract)

    def test_preview_override_replaces_only_the_output_contract(self):
        override = "\n\n[출력] 그냥 아무 말이나 하세요.\n"
        res = self._preview(location_graph=_ZONED_NODES, time_per_wave=30,
                            output_format_override=override)
        self.assertEqual(res.output_contract, override)
        self.assertIn("[위치 그래프", res.world_contract)
        self.assertIn("[시간 인식]", res.world_contract)
        # 필수 지시어가 빠진 오버라이드는 경고로 잡아 준다(차단은 하지 않는다)
        self.assertTrue(res.warnings)
        self.assertTrue(any("target" in w for w in res.warnings))

    def test_preview_interview_carve_out_drops_the_output_schema(self):
        res = self._preview(location_graph=_ZONED_NODES, include_output_schema=False)
        self.assertEqual(res.output_contract, "")
        self.assertEqual(res.contract, res.world_contract)
        self.assertNotIn("[Important Output Format]", res.contract)
        self.assertEqual(res.warnings, [])

    def test_preview_renders_relationships_and_matches_the_injected_contract(self):
        # 관계 지도는 per-agent 라 프리뷰도 "지금 편집 중인 에이전트 한 명"의 시점을
        # 그린다. world_contract 조각은 그 에이전트의 engine_contract 와 같아야 한다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        rels = {"b": "아내"}
        res = self._preview(time_per_wave=30, relationships=rels,
                            available_targets=["b"], key_to_alias={"b": "비"})
        self.assertIn('- 비 (ID: "b") — 당신의 아내', res.world_contract)
        self.assertIn('- ID: "b"  (비 · 아내)', res.output_contract)
        self.assertEqual(res.contract, res.world_contract + res.output_contract)
        self.assertEqual(res.warnings, [])

        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, "너는 a다.", tmp, token_limit=8192,
                               extra_fields=_FIELDS) for k in ("a", "b")}
            Simulation(agents, _BACKGROUND, tmp, time_per_wave=30,
                       name_aliases={"비": "b"},
                       agent_relationships={"a": rels})
            injected = agents["a"].get_system_message(["b"], {"b": "비"})["content"]
            self.assertEqual(agents["a"].engine_contract, res.world_contract)

        self.assertEqual(injected, "너는 a다." + res.contract)

    def test_preview_without_relationships_is_unchanged(self):
        base = self._preview(time_per_wave=30, available_targets=["b"],
                             key_to_alias={"b": "비"})
        empty = self._preview(time_per_wave=30, relationships={},
                              available_targets=["b"], key_to_alias={"b": "비"})
        self.assertEqual(base.contract, empty.contract)
        self.assertNotIn("[아는 사람 (나와의 관계)]", base.contract)

    def test_preview_has_no_side_effects_on_disk(self):
        # Simulation/Agent 를 만들지 않으므로 로그 파일도 DB 도 건드리지 않는다.
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                self._preview(location_graph=_ZONED_NODES, time_per_wave=30)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(os.listdir(tmp), [])




# ── 헤드리스 러너 + 마크다운 내보내기 (ABM/simulation/headless.py, ABM/export) ──
#
# 골든 시나리오(tests/fixtures/golden_scenario.json)는 5 wave 안에서 씬 이벤트
# 타입이 최소 1건씩 나오도록 짜여 있고, **매 wave 발화자가 정확히 1명**이라
# 스레드 완료 순서에 흔들리지 않는다(2명이 같은 wave에 발화하면 shared_log 삽입
# 순서가 경쟁 상태가 되어 골든 파일이 간헐적으로 깨진다). 시나리오를 손보려면
# 이 불변식을 먼저 확인할 것.

_FIXTURES = Path(__file__).parent / "fixtures"


class _GoldenLLM:
    """골든 시나리오용 스텁 LLM — 에이전트 턴 · 디렉터 · 시간 분류를 처리한다.

    `_ScriptedLLM`과 달리 emotion/action 까지 스크립트로 고정해 마크다운의
    meta 라인(`😊 happy · move`)과 자동 아이콘 합성까지 골든에 걸린다.
    """

    SCRIPT = {
        "a": [
            {"content": "나린아, 일어났어?", "action_note": "부엌 쪽을 바라보며",
             "target": "b", "emotion": "neutral", "action": "speak"},
            {"content": "따라가 볼까.", "action_note": "슬리퍼를 끌며",
             "target": "self", "emotion": "happy", "action": "move",
             "move_to": "b", "update_appearance": "회색 후드티 위에 남색 담요를 둘렀다"},
            {"content": "나 잠깐 나갔다 올게.", "action_note": "현관문을 열며",
             "target": "self", "emotion": "fear", "action": "leave", "move_to": "현관"},
        ],
        "b": [
            {"content": "응, 지금 일어나. 부엌에 뭐 좀 가지러 갈게.", "action_note": "이불을 개며",
             "target": "a", "emotion": "sad", "action": "move", "move_to": "부엌"},
            {"content": "왜 따라와.", "action_note": "냄비를 내려놓으며",
             "target": "a", "emotion": "angry", "action": "speak"},
        ],
    }

    def __init__(self):
        self.calls: dict[str, int] = {}
        self.director_calls = 0

    def __call__(self, messages, max_tokens=None, **kw):
        sys_text  = messages[0].get("content", "") if messages else ""
        user_text = "\n".join(m.get("content", "") for m in messages[1:])
        if "시간 관찰자" in sys_text:                       # time_classifier
            return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
        if "[현재 Wave:" in user_text:                      # system agent (디렉터)
            self.director_calls += 1
            return json.dumps({
                # targets 를 b 로 좁혀야 a 가 이 wave 에 끌려 들어오지 않는다
                # (= wave 당 발화자 1명 불변식 유지).
                "interventions": [
                    {"targets": ["b"], "message": "창밖에서 자동차 경적이 길게 울린다."},
                ],
                "director_memo": "",
                "reason":        "정적을 깨기 위해",
            }), "", {}
        key = next(k for k in self.SCRIPT if f"너는 {k}다." in sys_text)
        idx = self.calls.get(key, 0)
        self.calls[key] = idx + 1
        turns = self.SCRIPT[key]
        turn  = turns[idx] if idx < len(turns) else turns[-1]
        return json.dumps({
            "content":           turn.get("content", "..."),
            "action_note":       turn.get("action_note", ""),
            "emotion":           turn.get("emotion", "neutral"),
            "action":            turn.get("action", "speak"),
            "target":            turn.get("target", "self"),
            "move_to":           turn.get("move_to"),
            "update_appearance": turn.get("update_appearance"),
        }), "", {}


def _golden_config():
    raw = json.loads((_FIXTURES / "golden_scenario.json").read_text(encoding="utf-8"))
    return SimStartConfig(**raw["config"]), raw["name"]


def _run_golden(db=None, sim_id=None):
    from ABM.simulation.headless import run_config
    # ignore_cleanup_errors — SimDB 커넥션은 스레드 로컬로 열린 채 남고(close() 가 없다)
    # Windows 는 열린 sqlite 파일을 못 지운다. 정리 실패로 테스트가 깨지면 안 된다.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, name = _golden_config()
        result = run_config(cfg, llm=_GoldenLLM(), log_dir=tmp, db=db, sim_id=sim_id)
    return cfg, name, result


# 골든 마크다운의 헤더에 박히는 고정 시각(현지 시각으로 포매팅된다).
_GOLDEN_STARTED = 1_700_000_000.0
_GOLDEN_ENDED   = 1_700_003_600.0
_GOLDEN_NOW     = 1_700_007_200.0
_ALL_TOGGLES = {"time", "action", "move", "appearance", "world", "intervention",
                "infection", "meeting"}


def _render_golden(cfg, name, result, include=None):
    from ABM.export.markdown import render_markdown
    return render_markdown(
        config=cfg.model_dump(),
        shared_log=result.shared_log,
        events=result.events,
        scenario_name=name,
        started_at=_GOLDEN_STARTED,
        ended_at=_GOLDEN_ENDED,
        status="done",
        include=include,
        now=_GOLDEN_NOW,
    )


class RunTurnCountTests(unittest.TestCase):
    """`simulation_runs.total_turns` 는 그 실행의 `simulation_log` 행 수와 같아야 한다.

    예전엔 종료 처리가 `len(shared_log)`를 저장해 초기 배경문 1개만큼 항상 +1이었고(DB의
    12개 실행 전부), 이어서 실행은 이전 실행 기록까지, 오류 종료는 0을 저장했다
    (Codex 분석 `to_master/2026-10-20_turn-count-mismatch_analysis.md` 재현 B).
    """

    def _run(self, tmp, name, *, raw='{"content":"hello","target":"self"}', backgrounds=1):
        from ABM.agent import Agent
        from ABM.db import SimDB
        from ABM.simulation import Simulation
        folder = str(Path(tmp) / name)
        db = SimDB(str(Path(tmp) / f"{name}.db"))
        db.create_run(name, None, name, "{}")
        sim = Simulation(
            {"a": Agent("a", "Act as a.", folder, token_limit=4096)},
            [{"role": "user", "content": "[배경] test"}] * backgrounds, folder,
            llm=lambda *a, **k: (raw, "", {}), db=db, sim_id=name,
            lang_fix_enabled=False, time_mode="fixed", time_per_wave=1,
        )
        sim.run("a", max_waves=1, step_delay=0)
        return db, sim

    def _stored_and_rows(self, db, rid):
        return db.get_run(rid)["total_turns"], len(db.get_run_log(rid))

    def test_gui_finalize_stores_log_row_count(self):
        import queue
        from backend.api.simulation.runner import finalize_run
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for name, kw in (("fresh", {}), ("two-backgrounds", {"backgrounds": 2}),
                             ("parse-failure", {"raw": "not json"})):
                with self.subTest(name=name):
                    db, sim = self._run(tmp, name, **kw)
                    finalize_run(db, name, threading.Event(), sim, queue.Queue())
                    stored, rows = self._stored_and_rows(db, name)
                    self.assertEqual(stored, rows)
                    self.assertEqual(rows, 0 if name == "parse-failure" else 1)

    def test_cli_finish_stores_log_row_count(self):
        from ABM.cli import _finish_db_run
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db, sim = self._run(tmp, "cli")
            _finish_db_run(db, "cli", sim, "done")
            self.assertEqual(self._stored_and_rows(db, "cli"), (1, 1))

    def test_simulation_end_reports_recorded_and_attempted_turns_separately(self):
        # 실시간 종료 이벤트도 total_turns = 이번 run 에서 기록된 턴 수, attempted_turns = 배정·시도 수.
        # 예전엔 total_turns 가 시도 수라 파싱 실패 1회에도 "총 1턴"이었다(Codex 분석 P2 보류 항목).
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves

        def run_once(sim):
            ends = []
            orig = sim._emit
            sim._emit = lambda t, d: (ends.append(d) if t == "simulation_end" else None, orig(t, d))
            sim.run("a", max_waves=1, step_delay=0)
            sim._emit = orig
            return ends[-1]["total_turns"], ends[-1]["attempted_turns"]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for name, raw, expected in (("ok", '{"content":"hello","target":"self"}', (1, 1)),
                                        ("parse-failure", "not json", (0, 1))):
                with self.subTest(name=name):
                    folder = str(Path(tmp) / name)
                    sim = Simulation({"a": Agent("a", "Act as a.", folder, token_limit=4096)},
                                     [{"role": "user", "content": "[배경] test"}], folder,
                                     llm=lambda *a, raw=raw, **k: (raw, "", {}),
                                     lang_fix_enabled=False, time_mode="fixed", time_per_wave=1)
                    self.assertEqual(run_once(sim), expected)
                    if name == "ok":   # 이어서 실행 — 배경문·이전 run 기록은 세지 않는다
                        fold_elapsed_and_reset_waves(sim)
                        self.assertEqual(run_once(sim), (1, 1))
                        self.assertEqual(len(sim.shared_log), 3)   # 배경 1 + 기록 2

    def test_stop_mid_wave_and_db_write_failure_keep_counts_consistent(self):
        # Codex 리뷰(to_master/2026-10-21_attempted-turns-label_review.md):
        # P2-1 LLM 호출 중 중지 → 제출된 턴은 기록되므로 시도 수도 1이어야 한다(예전 0).
        # P2-2 shared_log 추가 뒤 DB 저장 실패 → 기록 수는 DB 행 수 0이어야 한다(예전 1).
        from ABM.agent import Agent
        from ABM.db import SimDB
        from ABM.simulation import Simulation

        def run_case(tmp, name, *, stop_in_llm=False, fail_db=False):
            folder = str(Path(tmp) / name)
            db = SimDB(str(Path(tmp) / f"{name}.db"))
            db.create_run(name, None, name, "{}")
            holder = {}

            def llm(*a, **k):
                if stop_in_llm:
                    holder["sim"]._stop_event.set()
                return '{"content":"hello","target":"self"}', "", {}

            sim = Simulation({"a": Agent("a", "Act as a.", folder, token_limit=4096)},
                             [{"role": "user", "content": "[배경] test"}], folder,
                             llm=llm, db=db, sim_id=name, lang_fix_enabled=False,
                             time_mode="fixed", time_per_wave=1)
            holder["sim"] = sim
            ends = []
            orig = sim._emit
            sim._emit = lambda t, d: (ends.append(d) if t == "simulation_end" else None, orig(t, d))
            if fail_db:
                def broken(*a, **k):
                    raise sqlite3.OperationalError("database is locked")
                db.log_turn = broken
            sim.run("a", max_waves=1, step_delay=0)
            return ends[-1], db.count_run_turns(name)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            end, rows = run_case(tmp, "stop", stop_in_llm=True)
            self.assertEqual(end["end_reason"], "stopped")
            self.assertEqual((end["total_turns"], end["attempted_turns"], rows), (1, 1, 1))

            end, rows = run_case(tmp, "db-fail", fail_db=True)
            self.assertEqual((end["total_turns"], end["attempted_turns"], rows), (0, 1, 0))

    def test_error_exit_and_continued_run_count_only_their_own_rows(self):
        import queue
        from backend.api.simulation.runner import finalize_run, fold_elapsed_and_reset_waves
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db, sim = self._run(tmp, "error")
            finalize_run(db, "error", threading.Event(), sim, queue.Queue(), error=RuntimeError("x"))
            self.assertEqual(self._stored_and_rows(db, "error"), (1, 1))   # 예전엔 0

            db, sim = self._run(tmp, "first")
            finalize_run(db, "first", threading.Event(), sim, queue.Queue())
            sim._sim_id = "second"
            fold_elapsed_and_reset_waves(sim)
            db.create_run("second", None, "second", "{}", start_wave=sim._wave_base)
            sim.run("a", max_waves=1, step_delay=0)
            finalize_run(db, "second", threading.Event(), sim, queue.Queue())
            self.assertEqual(self._stored_and_rows(db, "second"), (1, 1))  # 예전엔 3


class HeadlessRunnerTests(unittest.TestCase):
    """`run_config` 가 GUI /start 와 같은 조립을 하는지 (ABM/simulation/headless.py)."""

    def test_golden_scenario_runs_to_max_waves(self):
        cfg, _, result = _run_golden()
        self.assertEqual(result.end_reason, "max_waves")
        self.assertEqual(result.completed_waves, cfg.max_waves)
        self.assertEqual(result.total_turns, 5)
        # background_log 항목 1개 + 발화 5개
        self.assertEqual(len(result.shared_log), 6)

    def test_collected_events_cover_every_markdown_type(self):
        _, _, result = _run_golden()
        kinds = {e["event_type"] for e in result.events}
        for expected in ("agent_move", "appearance_update", "system_intervention",
                         "infection_update", "meeting_update"):
            self.assertIn(expected, kinds)

    def test_collected_events_match_what_the_db_persists(self):
        """수집 리스트는 DB에 남는 행과 같은 집합·같은 순서여야 한다.

        마크다운을 실행 직후(메모리)와 나중에(DB)에서 뽑았을 때 결과가 갈리면
        `export --run-id` 가 GUI 내보내기와 달라진다.
        """
        from ABM.db import SimDB
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            db.create_run("run-1", None, "골든", "{}")
            _, _, result = _run_golden(db=db, sim_id="run-1")
            rows = db.get_run_events("run-1")
        self.assertEqual([e["event_type"] for e in result.events],
                         [r["event_type"] for r in rows])
        self.assertEqual([e["wave"] for e in result.events],
                         [r["wave"] for r in rows])

    def test_emit_wrapper_is_removed_after_the_run(self):
        """`_emit` 래퍼가 남으면 /continue 가 끝난 run 의 리스트에 계속 append 한다."""
        _, _, result = _run_golden()
        self.assertNotIn("_emit", result.sim.__dict__)

    def test_config_reaches_the_engine_intact(self):
        """최근 추가된 인자(zone entry · 감염 모델 · 시간 카테고리)가 빠지지 않았는지."""
        _, _, result = _run_golden()
        sim = result.sim
        self.assertTrue(sim._infection_enabled)
        self.assertEqual(sim._infection_disease_name, "감기")
        self.assertEqual(sim._time_per_wave, 30)
        self.assertEqual(sim._time_mode, "fixed")
        self.assertIn("현관", sim._exterior_locations)
        self.assertEqual(sim._key_to_alias, {"a": "가온", "b": "나린"})

    def test_run_is_deterministic(self):
        a = _render_golden(*_run_golden(), include=_ALL_TOGGLES)
        b = _render_golden(*_run_golden(), include=_ALL_TOGGLES)
        self.assertEqual(a, b)


class MarkdownGoldenTests(unittest.TestCase):
    """`ABM/export/markdown.py` 출력 고정 (JS 쌍둥이와의 동등성 앵커).

    골든 파일을 갱신해야 할 때는 `frontend/js/sim/export/markdown.js` 도 같은
    변경을 받았는지 먼저 확인할 것 — 두 구현이 갈리면 브라우저 다운로드와 CLI
    출력이 달라진다.
    """

    def _assert_golden(self, filename, include):
        cfg, name, result = _run_golden()
        actual = _render_golden(cfg, name, result, include=include)
        path = _FIXTURES / filename
        if os.environ.get("UPDATE_GOLDEN"):
            path.write_text(actual, encoding="utf-8")
        expected = path.read_text(encoding="utf-8")
        self.assertEqual(actual, expected)

    def test_all_toggles_on(self):
        self._assert_golden("golden_full.md", _ALL_TOGGLES)

    def test_default_toggles(self):
        # GUI 체크박스 기본값 = 전부 켜짐
        self._assert_golden("golden_default.md", None)

    def test_toggles_actually_drop_sections(self):
        cfg, name, result = _run_golden()
        full = _render_golden(cfg, name, result, include=_ALL_TOGGLES)
        bare = _render_golden(cfg, name, result, include={"time"})
        # 감염은 이제 즉시 I가 아니라 잠복기(E)로 들어간다(⏳) — SEIR 모델.
        for marker in ("[씬]", "[🎬 내레이터]", "[⏳ 감염]", "[🏃 씬]"):
            self.assertIn(marker, full)
            self.assertNotIn(marker, bare)
        # action 토글이 꺼지면 action_note 줄이 사라진다
        self.assertIn("*(부엌 쪽을 바라보며)*", full)
        self.assertNotIn("*(부엌 쪽을 바라보며)*", bare)
        # time 토글은 켜져 있으므로 wave 헤딩은 시각 형식 그대로
        self.assertIn("### 🕐 1일차 월요일 오전 9시 00분  ·  Wave 0", bare)

    def test_time_toggle_off_falls_back_to_plain_wave_heading(self):
        cfg, name, result = _run_golden()
        md = _render_golden(cfg, name, result, include={"action"})
        self.assertIn("### 🌊 Wave 0", md)
        self.assertNotIn("🕐", md)

    def test_empty_log_still_renders_a_document(self):
        from ABM.export.markdown import render_markdown
        cfg, name = _golden_config()
        md = render_markdown(config=cfg.model_dump(), shared_log=[], events=[],
                             scenario_name=name, now=_GOLDEN_NOW)
        self.assertIn("*대화 기록이 없습니다.*", md)
        self.assertIn("## 등장인물", md)

    def test_background_log_entries_are_filtered_out(self):
        """`speaker` 없는 background 항목은 문서에 실리지 않는다 (/logs 와 같은 규칙)."""
        cfg, name, result = _run_golden()
        md = _render_golden(cfg, name, result, include=_ALL_TOGGLES)
        self.assertNotIn("[배경] 좁은 아파트에", md)
        self.assertEqual(md.count("**Wave** 4 · **총 턴** 5"), 1)


class MarkdownStreamPhaseTests(unittest.TestCase):
    """`_build_stream()`의 (wave, phase, timestamp) 정렬 — 클럭 동점 회귀 가드.

    Windows 클럭 해상도(~15ms) 때문에 같은 wave의 대사와 이벤트가 정확히 같은
    ``timestamp``를 받는 경우가 실측 8% 확률로 발생했고, 예전엔 시각만으로
    정렬해 그 동점이 어느 쪽으로 뒤집힐지가 운에 달려 있었다(`MarkdownGoldenTests`
    가 실행마다 무작위로 실패한 원인). 여기서는 타이밍에 의존하지 않고 동일
    timestamp를 직접 구성해 phase 규칙 자체를 고정한다 — 클럭과 무관하게 항상
    같은 결과가 나와야 한다.
    """

    def _stream(self, log, events, include=None):
        from ABM.export.markdown import _build_stream
        want = include if include is not None else frozenset(
            {"move", "appearance", "intervention", "world", "infection", "meeting"})
        return [it["kind"] for it in _build_stream(log, events, want)]

    def test_pre_dialogue_event_sorts_before_tied_dialogue(self):
        # world_event는 그 wave의 대사보다 항상 먼저 emit된다(디렉터가 wave 루프
        # 상단에서 돎) — 동점이어도 이벤트가 앞에 와야 인과관계가 맞다.
        log    = [{"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."}]
        events = [{"wave": 0, "timestamp": 100.0, "event_type": "world_event", "data": {}}]
        self.assertEqual(self._stream(log, events), ["world_event", "dialogue"])

    def test_post_dialogue_event_sorts_after_tied_dialogue(self):
        # agent_move는 그 wave의 대사 결과(results)가 있어야 계산되므로 항상 나중.
        log    = [{"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."}]
        events = [{"wave": 0, "timestamp": 100.0, "event_type": "agent_move", "data": {}}]
        self.assertEqual(self._stream(log, events), ["dialogue", "agent_move"])

    def test_infection_update_phase_depends_on_cause(self):
        # cause="event" = 시나리오 스크립트가 심은 환자 0번 → 대사 전.
        # cause="transmission"/"recovery" = 매 wave 자동 판정 → 대사 후.
        log = [{"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."}]

        seeded = [{"wave": 0, "timestamp": 100.0, "event_type": "infection_update",
                   "data": {"cause": "event"}}]
        self.assertEqual(self._stream(log, seeded), ["infection_update", "dialogue"])

        spread = [{"wave": 0, "timestamp": 100.0, "event_type": "infection_update",
                   "data": {"cause": "transmission"}}]
        self.assertEqual(self._stream(log, spread), ["dialogue", "infection_update"])

        recovered = [{"wave": 0, "timestamp": 100.0, "event_type": "infection_update",
                      "data": {"cause": "recovery"}}]
        self.assertEqual(self._stream(log, recovered), ["dialogue", "infection_update"])

    def test_scenario_events_render_regardless_of_toggles(self):
        # 시나리오 이벤트(system_message)는 작가가 심은 서사 비트 — 어느 토글이
        # 꺼져 있어도 항상 스트림에 실리고, 대사보다 먼저 온다.
        from ABM.export.markdown import _build_stream, _fmt_scene_event, AgentIndex
        log = [{"wave": 3, "timestamp": 100.0, "speaker": "짱구", "content": "..."}]
        events = [{"wave": 3, "timestamp": 100.0, "event_type": "scene_event",
                   "data": {"event_type": "system_message",
                            "message": "16:30. 태권도학원 갈 시간이다.",
                            "targets": ["짱구"]}}]
        kinds = [it["kind"] for it in _build_stream(log, events, frozenset())]
        self.assertEqual(kinds, ["scene_event", "dialogue"])

        idx = AgentIndex([{"name": "짱구", "display_name": "신짱구"}])
        line = _fmt_scene_event(events[0]["data"], idx)
        self.assertIn("📢 시스템", line)
        self.assertIn("신짱구", line)
        self.assertIn("태권도학원 갈 시간이다", line)

        # infect_agent scene_event 는 infection_update 가 담당 → 빈 문자열.
        self.assertEqual(
            _fmt_scene_event({"event_type": "infect_agent", "message": "x"}, idx), "")

    def test_same_phase_tie_keeps_insertion_order(self):
        # 같은 phase 안의 동점(대사끼리, 이벤트끼리)은 인과관계가 없으므로
        # 안정 정렬의 삽입 순서(대사 전체 → 이벤트 전체)를 그대로 유지해도 된다 —
        # 이 부분은 이번 수정으로 바뀌지 않았음을 못박아 둔다.
        log = [
            {"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."},
            {"wave": 0, "timestamp": 100.0, "speaker": "b", "content": "..."},
        ]
        events = [
            {"wave": 0, "timestamp": 100.0, "event_type": "world_event", "data": {}},
            {"wave": 0, "timestamp": 100.0, "event_type": "system_intervention", "data": {}},
        ]
        self.assertEqual(
            self._stream(log, events),
            ["world_event", "system_intervention", "dialogue", "dialogue"],
        )


class MarkdownAgentStatusEventTests(unittest.TestCase):
    """`agent_status_change` 마크다운 렌더링 — 리뷰가 지적한 감사 공백 보완분.

    infection_update와 같은 이중 emit 패턴(해제=대사 전, 진입=대사 후)이라
    `_stream_phase`도 그와 같은 방식으로 검증한다.
    """

    def test_status_change_phase_depends_on_action(self):
        from ABM.export.markdown import _build_stream
        log = [{"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."}]

        entered = [{"wave": 0, "timestamp": 100.0, "event_type": "agent_status_change",
                    "data": {"action": "enter", "state": "sleep"}}]
        self.assertEqual([it["kind"] for it in _build_stream(log, entered, frozenset())],
                         ["dialogue", "agent_status_change"])

        cleared = [{"wave": 0, "timestamp": 100.0, "event_type": "agent_status_change",
                    "data": {"action": "clear", "state": "sleep"}}]
        self.assertEqual([it["kind"] for it in _build_stream(log, cleared, frozenset())],
                         ["agent_status_change", "dialogue"])

    def test_status_change_renders_regardless_of_toggles(self):
        # 시나리오 이벤트와 같은 이유로 토글과 무관하게 항상 실린다 — 감사 기록을
        # 옵션으로 숨길 수 있게 두면 도입 목적이 무너진다.
        from ABM.export.markdown import _build_stream
        log = [{"wave": 0, "timestamp": 100.0, "speaker": "a", "content": "..."}]
        events = [{"wave": 0, "timestamp": 100.0, "event_type": "agent_status_change",
                   "data": {"action": "enter", "state": "sleep"}}]
        kinds = [it["kind"] for it in _build_stream(log, events, frozenset())]
        self.assertIn("agent_status_change", kinds)

    def test_fmt_status_enter_and_clear_text(self):
        from ABM.export.markdown import _fmt_status, AgentIndex
        idx = AgentIndex([{"name": "짱구", "display_name": "신짱구"}])

        enter_line = _fmt_status({
            "agent": "짱구", "action": "enter", "state": "sleep",
            "label": "수면", "minutes": 420, "until_time_str": "오전 6시 30분",
        }, idx)
        self.assertIn("💤 상태 진입", enter_line)
        self.assertIn("신짱구", enter_line)
        self.assertIn("'수면' 상태가 됐다", enter_line)
        self.assertIn("약 420분", enter_line)
        self.assertIn("~오전 6시 30분까지", enter_line)

        travel_line = _fmt_status({
            "agent": "짱구", "action": "enter", "state": "traveling",
            "label": "학교(으)로 이동 중", "minutes": 15,
        }, idx)
        self.assertIn("🚶 상태 진입", travel_line)
        self.assertNotIn("~", travel_line)  # until_time_str 없으면 시각 구절 자체가 없다

        clear_line = _fmt_status({"agent": "짱구", "action": "clear", "state": "sleep",
                                   "label": "수면"}, idx)
        self.assertIn("🌅 상태 해제", clear_line)
        self.assertIn("신짱구이(가) '수면' 상태에서 벗어났다", clear_line)


class MarkdownLabelPortTests(unittest.TestCase):
    """state.js 포팅분(ABM/export/labels.py)의 JS 의미 재현."""

    def test_build_infection_model_fills_defaults_for_legacy_config(self):
        from ABM.export.labels import build_infection_model
        m = build_infection_model(None)
        self.assertFalse(m["enabled"])
        # 설정 없던 시나리오는 기본 문구(E 1 · P 1 · I 2) — 상태 기반, 시간창 없음
        self.assertEqual([st["status"] for st in m["symptom_stages"]], ["E", "P", "I", "I"])
        self.assertEqual(m["model_type"], "sepir")
        # 구버전(min/max, status 없음) 항목은 버리고, 남은 항목은 E→P→I 안정 정렬
        mixed = build_infection_model({"symptom_stages": [
            {"status": "I", "symptom_text": "i1"},
            {"id": "old", "min_minutes": 0, "max_minutes": 60, "symptom_text": "옛"},
            {"status": "E", "symptom_text": "e1"},
            {"status": "I", "symptom_text": "i2"},
        ]})["symptom_stages"]
        self.assertEqual([st["symptom_text"] for st in mixed], ["e1", "i1", "i2"])
        self.assertTrue(m["immune_after_recovery"])
        # 명시적 빈 배열은 존중한다
        self.assertEqual(build_infection_model({"symptom_stages": []})["symptom_stages"], [])
        # 명시적 false 는 살아남는다
        self.assertFalse(build_infection_model({"immune_after_recovery": False})["immune_after_recovery"])

    def test_build_infection_model_normalizes_beta(self):
        from ABM.export.labels import build_infection_model, DEFAULT_BETA
        # 기본값 — 설정 자체가 없던 시나리오.
        self.assertEqual(build_infection_model(None)["beta"], DEFAULT_BETA)
        # 비숫자는 기본값으로 폴백, 음수는 0으로 클램프(확률이 아니라 비율(rate)
        # 이라 상한은 없다).
        self.assertEqual(build_infection_model({"beta": "abc"})["beta"], DEFAULT_BETA)
        self.assertEqual(build_infection_model({"beta": -0.5})["beta"], 0)
        self.assertEqual(build_infection_model({"beta": 2.5})["beta"], 2.5)

    def test_sim_time_label_matches_the_engine_formatter(self):
        """구버전 로그 폴백이 엔진의 `_format_time_str` 과 글자 단위로 같아야 한다."""
        from ABM.export.labels import sim_time_label
        from ABM.simulation import Simulation
        with tempfile.TemporaryDirectory() as tmp:
            sim = Simulation({}, [], tmp, sim_start_time="22:30",
                             sim_start_weekday="sat", time_per_wave=45)
            for wave in (0, 1, 5, 33, 100):
                self.assertEqual(
                    sim_time_label(wave, time_mode="fixed", time_per_wave=45,
                                   sim_start_time="22:30", sim_start_weekday="sat"),
                    sim._format_time_str(sim._sim_start_minutes + wave * 45),
                )

    def test_sim_time_label_is_none_when_time_is_off(self):
        from ABM.export.labels import sim_time_label
        self.assertIsNone(sim_time_label(3, time_mode="variable"))
        self.assertIsNone(sim_time_label(3, time_mode="fixed", time_per_wave=0))

    def test_js_string_and_truthiness_semantics(self):
        """LLM 이 emotion 에 배열을 뱉은 실제 로그가 있다 — JS 와 같이 다뤄야 한다."""
        from ABM.export.labels import js_str, js_truthy
        self.assertEqual(js_str(["a", "b"]), "a,b")     # 파이썬 str() 이면 "['a', 'b']"
        self.assertEqual(js_str(1.0), "1")
        self.assertEqual(js_str(None), "")
        self.assertTrue(js_truthy([]))                  # JS 에서 빈 배열은 참
        self.assertFalse(js_truthy(""))
        self.assertFalse(js_truthy(0))

    def test_meeting_narration_covers_every_status(self):
        from ABM.export.labels import AgentIndex, meeting_narration
        idx = AgentIndex([{"name": "a", "display_name": "가온"},
                          {"name": "b", "display_name": "나린"}])
        base = {"chaser": "a", "target": "b"}
        self.assertIn("만나러 이동 중", meeting_narration({**base, "status": "start"}, idx)["text"])
        self.assertIn("만났다", meeting_narration({**base, "status": "arrived"}, idx)["text"])
        self.assertIn("자리를 뜬 뒤였다",
                      meeting_narration({**base, "status": "cancelled", "reason": "gone"}, idx)["text"])
        self.assertIn("그만뒀다",
                      meeting_narration({**base, "status": "cancelled", "reason": "x"}, idx)["text"])
        self.assertIsNone(meeting_narration({**base, "status": "미래값"}, idx))
        self.assertIsNone(meeting_narration({}, idx))

    def test_agent_icon_auto_derivation(self):
        from ABM.export.labels import get_agent_icon
        self.assertEqual(get_agent_icon({"icon": "🐱"}, "happy"), "🐱")  # 명시 아이콘 우선
        self.assertEqual(get_agent_icon({"icon": "🤖", "system_prompt": "너는 남자다."}), "👨")
        self.assertEqual(
            get_agent_icon({"icon": "🤖", "system_prompt": "너는 여자다."}, "happy"), "👩😊")


class CliTests(unittest.TestCase):
    """`python -m ABM.cli` (ABM/cli.py) — LLM 서버가 필요 없는 경로만."""

    def _args(self, argv):
        from ABM.cli import build_parser
        return build_parser().parse_args(argv)

    def test_run_bundle_final_context_and_safe_names(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from pathlib import Path
        from ABM.cli import _write_run_bundle
        agent = Mock()
        agent.build_messages.return_value = [
            {"role": "system", "content": "계약"},
            {"role": "user", "content": "최종 기억"},
        ]
        sim = Mock()
        sim.agents = {"../가": agent, "..\\가": agent}
        sim.background_log = []
        sim._assemble_agent_prompt.return_value = dict(
            visible_agents=[], key_to_alias={}, target_sections=None,
            location_name="방", situation_targets=False, ephemeral_msgs=[],
        )
        sim._fresh_memory_block.return_value = "최신 기억"
        res = SimpleNamespace(sim=sim, shared_log=[], events=[])
        cfg = Mock()
        cfg.model_dump.return_value = {}
        with tempfile.TemporaryDirectory() as directory:
            with patch("ABM.export.markdown.render_markdown", return_value="시나리오"), \
                 patch("ABM.export.csv.render_location_csv", return_value="agent,location\r\n"):
                _write_run_bundle(directory, cfg, "이름", res, "done", None)
            root = Path(directory)
            self.assertEqual((root / "scenario.md").read_text(), "시나리오")
            self.assertTrue((root / "locations.csv").exists())
            files = list((root / "contexts").glob("*.md"))
            self.assertEqual(len(files), 2)
            self.assertIn("최종 기억", files[0].read_text())
            self.assertEqual(agent.build_messages.call_args.args[-1], "최신 기억")

    def test_redirected_output_is_utf8_on_every_platform(self):
        # Windows 에서 `python -m ABM.cli export … > out.md` 처럼 리다이렉트하면 기본 인코딩이 cp949 라
        # 마크다운의 🕐·🦠·⚠ 에서 UnicodeEncodeError 로 죽었다(2026-10-14 재현). 파이프로 받은 바이트가
        # UTF-8 이어야 한다 — 인코딩을 강제하는 환경변수는 지워 OS 기본값으로 실행한다.
        import subprocess
        import sys
        root = Path(__file__).resolve().parent.parent
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        helped = subprocess.run([sys.executable, "-m", "ABM.cli", "--help"],
                                cwd=root, env=env, capture_output=True, timeout=60)
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("시나리오", helped.stdout.decode("utf-8"))
        emoji = subprocess.run([sys.executable, "-c",
                                "import sys; from ABM.cli import _utf8_stdio; _utf8_stdio();"
                                " print('### 🕐 월요일 · 🦠'); print('⚠ 경고', file=sys.stderr)"],
                               cwd=root, env=env, capture_output=True, timeout=60)
        self.assertEqual(emoji.returncode, 0, emoji.stderr)
        self.assertEqual(emoji.stdout.decode("utf-8").strip(), "### 🕐 월요일 · 🦠")
        self.assertEqual(emoji.stderr.decode("utf-8").strip(), "⚠ 경고")

    def test_dry_run_prints_the_engine_contract(self):
        from ABM.cli import EXIT_OK, cmd_run
        import io
        from contextlib import redirect_stdout
        args = self._args(["run", str(_FIXTURES / "golden_scenario.json"), "--dry-run"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cmd_run(args)
        out = buf.getvalue()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("골든 시나리오", out)
        self.assertIn("[위치 그래프", out)      # 위치 그래프 계약
        self.assertIn("[몸 상태", out)          # 감염 계약
        self.assertIn('"move_to"', out)         # 출력 계약
        self.assertIn("관계 지도     미사용", out)
        self.assertNotIn("[아는 사람 (나와의 관계)]", out)

    def test_dry_run_prints_the_relationship_map_per_agent(self):
        # 관계 지도만 에이전트마다 다르므로 공통 계약과 분리해서 보여준다.
        from ABM.cli import EXIT_OK, cmd_run
        import io
        from contextlib import redirect_stdout, redirect_stderr

        raw = json.loads((_FIXTURES / "golden_scenario.json").read_text(encoding="utf-8"))
        cfg = json.loads(raw["config_json"]) if "config_json" in raw else raw["config"]
        cfg["agents"][0]["relationships"] = {"b": "아내", "없는사람": "유령"}
        cfg["agents"][1]["relationships"] = {"a": "남편"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rel.json")
            Path(path).write_text(json.dumps({"name": "관계", "config": cfg}),
                                  encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cmd_run(self._args(["run", path, "--dry-run"]))

        text = out.getvalue()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("관계 지도     2명 설정", text)
        self.assertIn("## a", text)
        self.assertIn('- 나린 (ID: "b") — 당신의 아내', text)   # display_name 사용
        self.assertIn('- 가온 (ID: "a") — 당신의 남편', text)
        self.assertNotIn("유령", text)                          # dangling 은 렌더 제외
        self.assertIn("없는사람", err.getvalue())                # 대신 경고

    def test_dry_run_overrides_reach_the_config(self):
        from ABM.cli import _build_config
        args = self._args(["run", str(_FIXTURES / "golden_scenario.json"),
                           "--max-waves", "77", "--temperature", "1.5",
                           "--server-id", "srv-1", "--target-minutes", "480"])
        cfg, name = _build_config(args)
        self.assertEqual((cfg.max_waves, cfg.temperature, cfg.server_id,
                          cfg.target_duration_minutes), (77, 1.5, "srv-1", 480))
        self.assertEqual(name, "골든 시나리오")

    def test_scenario_file_shapes(self):
        from ABM.cli import ConfigError, _unwrap_scenario
        cfg = {"agents": [], "background": "", "start_agent": "a"}
        self.assertEqual(_unwrap_scenario(cfg), (cfg, ""))
        self.assertEqual(_unwrap_scenario({"name": "N", "config": cfg}), (cfg, "N"))
        self.assertEqual(_unwrap_scenario({"name": "N", "config_json": json.dumps(cfg)}),
                         (cfg, "N"))
        with self.assertRaises(ConfigError):
            _unwrap_scenario({"nope": 1})

    def test_invalid_scenario_exits_with_config_code(self):
        from ABM.cli import EXIT_CONFIG, main
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.json")
            Path(bad).write_text('{"agents": []}', encoding="utf-8")   # background/start_agent 없음
            self.assertEqual(main(["run", bad, "--dry-run"]), EXIT_CONFIG)
            missing = os.path.join(tmp, "nope.json")
            self.assertEqual(main(["run", missing, "--dry-run"]), EXIT_CONFIG)

    def test_include_exclude_parsing(self):
        from ABM.cli import ConfigError, _parse_include
        from ABM.export.markdown import DEFAULT_INCLUDE
        self.assertEqual(_parse_include(self._args(["export", "--run-id", "x"])),
                         DEFAULT_INCLUDE)
        self.assertEqual(
            _parse_include(self._args(["export", "--run-id", "x", "--include", "time,move"])),
            frozenset({"time", "move"}))
        self.assertNotIn(
            "move",
            _parse_include(self._args(["export", "--run-id", "x", "--exclude", "move"])))
        with self.assertRaises(ConfigError):
            _parse_include(self._args(["export", "--run-id", "x", "--include", "없는토글"]))

    def test_filename_helpers_match_the_browser(self):
        from ABM.cli import now_tag, safe_filename
        self.assertEqual(safe_filename('a/b:c*d?"e<f>g|h'), "a_b_c_d__e_f_g_h")
        self.assertEqual(len(safe_filename("가" * 200)), 80)
        # frontend/js/sim/utils/download.js 의 nowTag() 와 같은 모양 (UTC)
        self.assertRegex(now_tag(), r"^\d{4}-\d{2}-\d{2}_\d{4}$")

    def test_export_from_db_matches_direct_render(self):
        """`export --run-id` 가 실행 직후 렌더와 같은 문서를 만드는지."""
        from ABM.db import SimDB
        from ABM.export.markdown import render_markdown
        import ABM.cli as cli
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "simulation.db"))
            cfg, name = _golden_config()
            db.create_run("run-x", None, name, cfg.model_dump_json())
            _, _, result = _run_golden(db=db, sim_id="run-x")
            db.finish_run("run-x", "done", result.completed_waves, len(result.shared_log))

            direct = render_markdown(
                config=cfg.model_dump(), shared_log=result.shared_log,
                events=result.events, scenario_name=name, status="done",
                now=_GOLDEN_NOW)

            orig_log_dir = os.environ.get("ABM_LOG_DIR")
            os.environ["ABM_LOG_DIR"] = tmp
            try:
                import importlib
                import ABM.config
                importlib.reload(ABM.config)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli.cmd_export(self._args(["export", "--run-id", "run-x"]))
            finally:
                if orig_log_dir is None:
                    os.environ.pop("ABM_LOG_DIR", None)
                else:
                    os.environ["ABM_LOG_DIR"] = orig_log_dir
                import importlib
                import ABM.config
                importlib.reload(ABM.config)

        self.assertEqual(code, cli.EXIT_OK)
        # 추출 일시 한 줄만 다르다 (렌더 시각이 다르므로)
        strip = lambda s: [ln for ln in s.split("\n") if not ln.startswith("> **추출 일시**")]
        self.assertEqual(strip(buf.getvalue()), strip(direct))


# ── 위치 이력 CSV ─────────────────────────────────────────────────────────────

def _csv_rows(text):
    """CRLF CSV → 필드 리스트의 리스트 (마지막 빈 줄 제외)."""
    import csv as _stdlib_csv
    return list(_stdlib_csv.reader(text.split("\r\n")[:-1]))


class LocationCsvContactColumnsTests(unittest.TestCase):
    """위치 이력 CSV 의 접촉 분석 컬럼(infection_status · is_infectious ·
    elapsed_minutes_start/end · co_located_with · new_exposure) — 감염 모델을 켠 실제 실행으로.

    시나리오(가변 시간, wave 당 정확히 720분 = 12시간):
      a(환자 0번, I 로 시작) · b · c · e 가 거실, d 는 안방. a→[b,c], b→a, c→a 로 매 wave
      대화하고 d·e 는 혼잣말이라 wave 0 에만 발화한다(그 뒤엔 아무도 안 부른다).
      E 1일 · P 0일 · I 1일 고정, β 매우 큼.
      - W0: a 는 wave 시작의 infect_agent(start I)로 I. wave 시작 스냅샷에 I 라 W0 의
        720분 동안 거실의 S(b·c·e)를 감염시킨다(W0 끝 = 720분 노출 — 2026-10 wave 타이밍
        정정 전엔 "첫 판정 t_d=0"이라 W1 끝에야 감염됐다).
      - W1 끝(1440): a 회복(R, I 1일). W2 끝(2160): b·c E→I(진행 — new_exposure 아님).
    """

    DAY = 1440

    def _run(self, tmp, *, infection=True):
        from ABM.agent import Agent
        from ABM.db import SimDB
        from ABM.simulation import Simulation
        fx = lambda d: {"kind": "uniform", "min_days": d, "max_days": d}
        script = {
            "a": [{"content": "얘들아", "target": ["b", "c"]}],
            "b": [{"content": "응", "target": "a"}],
            "c": [{"content": "왜", "target": "a"}],
            "d": [{"content": "혼자다", "target": "self"}],
            "e": [{"content": "...", "target": "self"}],
        }
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        db = SimDB(os.path.join(tmp, "sim.db"))
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script), db=db, sim_id="run-csv",
            agent_locations={"a": "거실", "b": "거실", "c": "거실", "e": "거실", "d": "안방"},
            location_graph=[{"name": "거실", "connects_to": ["안방"]},
                            {"name": "안방", "connects_to": ["거실"]}],
            time_mode="variable",
            time_categories=[{"id": "normal_scene", "label": "t",
                              "min_minutes": 720, "max_minutes": 720}],
            max_scene_jump_minutes=0, max_daytime_jump_minutes=0,
            infection_model={
                "enabled": infection, "disease_name": "감기", "beta": 1000.0,
                "symptom_stages": [],
                "exposed_duration": fx(1), "presymptomatic_duration": fx(0),
                "infectious_duration": fx(1),
            },
        )
        events = []
        real_emit = sim._emit
        sim._emit = lambda t, d: (events.append({"event_type": t, "wave": d.get("wave", 0), "data": d}),
                                  real_emit(t, d))
        sim.run("a", max_waves=5, step_delay=0, starvation_waves=99,
                resume_wave={k: [] for k in script},
                events=[{"wave": 0, "type": "infect_agent", "agent": "a", "start_status": "I"}])
        return sim, db, events

    @staticmethod
    def _by(rows):
        hdr = rows[0]
        return {(r[0], r[3]): dict(zip(hdr, r)) for r in rows[1:]}

    def test_engine_logs_status_and_elapsed_and_time_jump_end_elapsed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, db, events = self._run(tmp)
            log = [e for e in sim.shared_log if "speaker" in e]
            db_log = db.get_run_log("run-csv")
        got = {(e["wave"], e["speaker"]): (e["infection_status"], e["elapsed_minutes"]) for e in log}
        self.assertEqual(got[(0, "a")], ("I", 0))
        self.assertEqual(got[(0, "b")], ("S", 0))
        self.assertEqual(got[(1, "b")], ("E", 720))   # W0 끝(720분)에 노출 — W1 턴부터 E
        self.assertEqual(got[(2, "b")], ("E", 1440))
        self.assertEqual(got[(3, "a")], ("R", 2160))
        self.assertEqual(got[(4, "b")], ("I", 2880))
        # DB 에도 같은 값(같은 스냅샷).
        self.assertEqual({(r["wave"], r["speaker"]): (r["infection_status"], r["elapsed_minutes"])
                          for r in db_log}, got)
        # time_jump.end_elapsed_minutes 는 end_time_str 과 같은 시점이고 다음 wave 의 시작이다.
        jumps = [e["data"] for e in events if e["event_type"] == "time_jump"]
        self.assertTrue(jumps)
        start = {w: el for (w, _), (_, el) in got.items()}
        for j in jumps:
            self.assertEqual(sim._format_time_str(sim._sim_start_minutes + j["end_elapsed_minutes"]),
                             j["end_time_str"])
            if j["wave"] + 1 in start:
                self.assertEqual(j["end_elapsed_minutes"], start[j["wave"] + 1])

    def test_csv_contact_columns_from_a_real_infection_run(self):
        from ABM.export.csv import render_location_csv
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, _, events = self._run(tmp)
            rows = _csv_rows(render_location_csv(sim.shared_log, events))
        by = self._by(rows)
        pick = lambda w, a, *cols: tuple(by[(str(w), a)][c] for c in cols)
        cols = ("infection_status", "is_infectious", "elapsed_minutes_start",
                "elapsed_minutes_end", "co_located_with", "new_exposure")
        # W0 — a 시드(I, 이벤트 감염), 거실 동석자는 그 wave 에 발화한 b·c·e, d 는 혼자.
        self.assertEqual(pick(0, "a", *cols), ("I", "true", "0", "720", "b|c|e", "true"))
        # b·c·e 는 W0 끝에 접촉 전파로 새 노출(턴 시점엔 아직 S) — new_exposure 는 W0 행.
        self.assertEqual(pick(0, "b", *cols), ("S", "false", "0", "720", "a|c|e", "true"))
        self.assertEqual(pick(0, "e", "new_exposure"), ("true",))
        self.assertEqual(pick(0, "d", *cols), ("S", "false", "0", "720", "", "false"))
        # W1 — b 는 E. 명단 형식이라 W1 에 발화하지 않은 e·d 도 행이 있고(acted=false) 동석자에 잡힌다
        # (예전 발화자 행만의 한계 해소).
        self.assertEqual(pick(1, "b", *cols), ("E", "false", "720", "1440", "a|c|e", "false"))
        self.assertEqual(pick(1, "a", "co_located_with", "new_exposure", "acted"), ("b|c|e", "false", "true"))
        self.assertEqual(pick(1, "e", "infection_status", "acted"), ("E", "false"))
        self.assertEqual(pick(1, "d", "co_located_with", "acted", "traveling"), ("", "false", "false"))
        # W2 — b 는 E(비전염), 새 노출 아님.
        self.assertEqual(pick(2, "b", "infection_status", "is_infectious", "new_exposure"),
                         ("E", "false", "false"))
        # W2 끝 E→I(진행), a 는 W1 끝 회복 — 둘 다 new_exposure 가 아니다.
        self.assertEqual(pick(3, "a", "infection_status", "is_infectious", "new_exposure"),
                         ("R", "false", "false"))
        self.assertEqual(pick(4, "b", "infection_status", "is_infectious", "new_exposure"),
                         ("I", "true", "false"))
        prog = [e for e in events if e["event_type"] == "infection_update"
                and e["data"]["cause"] in ("progression", "recovery")]
        self.assertTrue(prog)
        for e in prog:
            row = by.get((str(e["wave"]), e["data"]["agent"]))
            if row:
                self.assertEqual(row["new_exposure"], "false")
        # 기존 6개 컬럼(회귀) — 시작/종료 시각이 경과분과 같은 시점.
        self.assertEqual(pick(1, "a", "wave_start_time", "wave_end_time", "location", "is_exterior"),
                         (sim._format_time_str(sim._sim_start_minutes + 720),
                          sim._format_time_str(sim._sim_start_minutes + 1440), "거실", "false"))

    def test_infection_model_disabled_gives_all_s_and_no_exposure(self):
        from ABM.export.csv import render_location_csv
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, _, events = self._run(tmp, infection=False)
            rows = _csv_rows(render_location_csv(sim.shared_log, events))
        body = [dict(zip(rows[0], r)) for r in rows[1:]]
        self.assertTrue(body)
        self.assertEqual({r["infection_status"] for r in body}, {"S"})
        self.assertEqual({r["is_infectious"] for r in body}, {"false"})
        self.assertEqual({r["new_exposure"] for r in body}, {"false"})

    def test_is_infectious_per_status(self):
        from ABM.export.csv import render_location_csv
        log = [{"speaker": k, "wave": 0, "infection_status": st}
               for k, st in zip("abcdef", ("S", "E", "P", "I", "R", ""))]
        rows = _csv_rows(render_location_csv(log, []))
        self.assertEqual([(r[3], r[6], r[7]) for r in rows[1:]],
                         [("a", "S", "false"), ("b", "E", "false"), ("c", "P", "true"),
                          ("d", "I", "true"), ("e", "R", "false"), ("f", "", "")])

    def test_co_located_skips_exterior_and_missing_location_and_dedupes(self):
        from ABM.export.csv import render_location_csv
        log = [
            {"speaker": "a", "wave": 0, "location": "거실", "is_exterior": False},
            {"speaker": "b", "wave": 0, "location": "거실", "is_exterior": False},
            {"speaker": "a", "wave": 0, "location": "거실", "is_exterior": False},   # 같은 wave 두 턴
            {"speaker": "c", "wave": 1, "location": "거실", "is_exterior": False},   # 다른 wave
            {"speaker": "x", "wave": 0, "location": "길",   "is_exterior": True},
            {"speaker": "y", "wave": 0, "location": "길",   "is_exterior": True},
            {"speaker": "z", "wave": 0},                                             # 구버전 행
        ]
        rows = _csv_rows(render_location_csv(log, []))
        got = [(r[0], r[3], r[10]) for r in rows[1:]]
        self.assertEqual(got, [("0", "a", "b"), ("0", "b", "a"), ("0", "a", "b"),
                               ("0", "x", ""), ("0", "y", ""), ("0", "z", ""), ("1", "c", "")])

    def test_new_exposure_only_for_event_or_transmission_cause(self):
        from ABM.export.csv import render_location_csv
        log = [{"speaker": k, "wave": w} for w in (0, 1) for k in ("a", "b")]
        ev = lambda w, agent, status, cause: {"event_type": "infection_update", "wave": w,
                                               "data": {"agent": agent, "status": status, "cause": cause}}
        events = [ev(0, "a", "E", "event"), ev(1, "b", "I", "transmission"),   # SIR 은 바로 I
                  ev(1, "a", "I", "progression"), ev(0, "b", "R", "recovery"),
                  {"event_type": "time_jump", "wave": 1, "data": {"agent": "a", "cause": "event"}}]
        rows = _csv_rows(render_location_csv(log, events))
        self.assertEqual({(r[0], r[3]): r[11] for r in rows[1:]},
                         {("0", "a"): "true", ("0", "b"): "false",
                          ("1", "a"): "false", ("1", "b"): "true"})

    def test_elapsed_end_falls_back_to_next_wave_start(self):
        from ABM.export.csv import render_location_csv
        log = [{"speaker": "a", "wave": 0, "elapsed_minutes": 0},
               {"speaker": "a", "wave": 1, "elapsed_minutes": 30},
               {"speaker": "a", "wave": 2, "elapsed_minutes": 75}]
        events = [{"event_type": "time_jump", "wave": 2, "data": {"end_elapsed_minutes": 90}},
                  {"event_type": "time_jump", "wave": 0, "data": {"end_elapsed_minutes": True}}]  # bool 무시
        rows = _csv_rows(render_location_csv(log, events))
        self.assertEqual([(r[8], r[9]) for r in rows[1:]], [("0", "30"), ("30", "75"), ("75", "90")])

    # ── QA 후속: /load 복원 경로 · None 화자 ─────────────────────────────────────

    def _loaded_shared_log(self, run_log):
        """`/load`(runtime/load.py)가 DB 로그로 재구성한 shared_log — 엔진·LLM 은 가짜."""
        from unittest import mock
        import ABM.agent as abm_agent
        import ABM.simulation as abm_simulation
        import ABM.db as abm_db
        import ABM.memory_compressor as abm_mc
        from backend.api.simulation.runtime import load as load_mod

        cfg = SimStartConfig(
            agents=[AgentConfig(name=k, system_prompt=f"너는 {k}다.") for k in "abcde"],
            background="테스트", start_agent="a",
        )

        class FakeAgent:
            def __init__(self, *a, **k):
                self.memory = []
                self._memory_block = None

        class FakeSim:
            def __init__(self, *a, **k):
                self.agents, self.background_log, self.shared_log = {}, [], []
                self._pending_wave, self._agent_infection = None, {}
            def restore_agent_state(self, s): pass

        class FakeDB:
            def get_run(self, rid):
                return {"config_json": cfg.model_dump_json(), "start_wave": 0,
                        "total_waves": 0, "scenario_id": "scn", "scenario_name": "시나리오",
                        "active_agents_json": None, "pending_wave_json": None,
                        "elapsed_minutes": 0}
            def get_agent_snapshots(self, rid): return {}
            def get_agent_states(self, rid):    return {}
            def get_run_log(self, rid):         return run_log

        sim_runtime._sim["status"] = "idle"
        with mock.patch.object(load_mod, "get_sim_db", lambda: FakeDB()), \
             mock.patch.object(load_mod, "_make_llm", lambda *a, **k: None), \
             mock.patch.object(load_mod, "_make_agent_llm_map", lambda *a, **k: {}), \
             mock.patch.object(abm_agent, "Agent", FakeAgent), \
             mock.patch.object(abm_simulation, "Simulation", FakeSim), \
             mock.patch.object(abm_db, "SimDB", lambda *a, **k: None), \
             mock.patch.object(abm_mc, "build_memory_block", lambda *a, **k: None):
            load_mod.load_simulation("run-csv")
        return sim_runtime._sim["sim_obj"].shared_log

    def test_loaded_run_exports_the_same_csv(self):
        # QA: /load 가 infection_status·elapsed_minutes 를 shared_log 로 안 옮겨, 불러온 실행의
        # CSV(/api/simulation/logs → sim_obj.shared_log) 에서 그 칸들이 전부 빈 값이었다.
        from ABM.export.csv import render_location_csv
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, db, events = self._run(tmp)
            original = render_location_csv(sim.shared_log, events)
            loaded = self._loaded_shared_log(db.get_run_log("run-csv"))
        # 한 wave 안의 턴은 병렬 스레드라 메모리 shared_log 와 DB 행의 순서가 다를 수 있다
        # (각 스레드가 append 와 log_turn 을 따로 한다). CSV 는 "wave 안에서는 원래 턴
        # 순서"를 지키므로, wave 안 순서와 무관하게 행 집합이 같은지 본다.
        canon = lambda text: (_csv_rows(text)[0], sorted(map(tuple, _csv_rows(text)[1:])))
        self.assertEqual(canon(render_location_csv(loaded, events)), canon(original))
        body = [dict(zip(_csv_rows(original)[0], r)) for r in _csv_rows(original)[1:]]
        self.assertIn("I", {r["infection_status"] for r in body})          # 비교가 빈 값끼리가 아님
        self.assertNotIn("", {r["elapsed_minutes_start"] for r in body})

    def test_none_speaker_does_not_crash(self):
        # QA: 키는 있고 값이 None 인 화자 — e.get("speaker", "") 기본값이 안 쓰여 None 이
        # 동석 조인에 들어가 TypeError. JS 는 `?? ''` 라 원래 안전했다.
        from ABM.export.csv import render_location_csv
        log = [{"speaker": None, "wave": 0, "location": "거실", "is_exterior": False},
               {"speaker": "a",  "wave": 0, "location": "거실", "is_exterior": False},
               {"speaker": "b",  "wave": 0, "location": "거실", "is_exterior": False}]
        rows = _csv_rows(render_location_csv(log, []))
        self.assertEqual([(r[3], r[10]) for r in rows[1:]], [("", "a|b"), ("a", "|b"), ("b", "|a")])

    @unittest.skipUnless(__import__("shutil").which("node"), "node 필요")
    def test_python_and_js_render_identical_csv(self):
        import subprocess
        from ABM.export.csv import render_location_csv
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, _, events = self._run(tmp)
            log = [e for e in sim.shared_log if "speaker" in e]
            log_json = json.dumps(log, ensure_ascii=False, default=str)
            # JS 는 서버가 time_jump·infection_update 만 걸러 보내지만, 다른 타입이 섞여도
            # 같은 결과여야 한다(JS 도 이제 타입을 직접 거른다).
            ev_json = json.dumps(events, ensure_ascii=False, default=str)
            py = render_location_csv(json.loads(log_json), json.loads(ev_json))
        root = Path(__file__).resolve().parent.parent.as_uri()   # file:// — Windows 경로(C:\…)는 Node ESM 이 거부
        script = (
            f"const m = await import({json.dumps(root + '/frontend/js/sim/export/csv.js')});"
            "let s=''; process.stdin.setEncoding('utf8'); process.stdin.on('data', c => s += c); process.stdin.on('end', () => {"
            " const {log, events} = JSON.parse(s); process.stdout.write(m.buildLocationCsv(log, events)); });"
        )
        # text=True 는 CRLF 를 LF 로 바꿔버리므로 바이트로 받아 그대로 비교한다.
        proc = subprocess.run(["node", "--input-type=module", "-e", script],
                              input=json.dumps({"log": json.loads(log_json), "events": json.loads(ev_json)},
                                               ensure_ascii=False).encode("utf-8"),
                              capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout.decode("utf-8"), py)
        self.assertIn("new_exposure", py.splitlines()[0])


class RebetaToolTests(unittest.TestCase):
    """`ABM/tools/rebeta.py` — 위치 이력 CSV 로 다른 β 의 전염 확산을 재계산(LLM 재실행 없음).

    핵심: 감염 판정은 엔진 `_InfectionMixin`(`_infection_wave_start` → `_apply_infection_wave`)을 shim
    위에서 그대로 돈다. 엔진과 같이 wave w 판정 = wave w 명단(CSV `location` = wave 시작 위치, gap 은 다음
    행 값) × wave w 경과(`elapsed_minutes_end - elapsed_minutes_start`).
    """

    HEADER = ["wave", "wave_start_time", "wave_end_time", "agent", "location", "is_exterior",
              "infection_status", "is_infectious", "elapsed_minutes_start", "elapsed_minutes_end",
              "co_located_with", "new_exposure"]
    MODEL = {"beta": 0.04, "immune_after_recovery": True,
             "exposed_duration": {"kind": "uniform", "min_days": 1, "max_days": 1},
             "presymptomatic_duration": {"kind": "uniform", "min_days": 0, "max_days": 0},
             "infectious_duration": {"kind": "uniform", "min_days": 2, "max_days": 2}}

    def _csv(self, tmp, rows, step=60, name="t_locations.csv", times=None):
        """rows: [(wave, agent, location, is_exterior, status)] — 경과분은 wave*step.
        `times={wave: (start, end)}` 로 wave 별 시작·끝 경과분을 직접 줄 수 있다(end=None 이면 빈칸)."""
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(self.HEADER)
            for row in rows:
                wave, agent, loc, ext, st = row[:5]
                new_exposure = row[5] if len(row) > 5 else False   # 6번째 칸(선택) = new_exposure
                t0, t1 = (times or {}).get(wave, (wave * step, (wave + 1) * step))
                w.writerow([wave, f"t{wave}", f"t{wave + 1}", agent, loc, str(ext).lower(), st,
                            str(st in ("P", "I")).lower(), t0, "" if t1 is None else t1, "",
                            str(new_exposure).lower()])
        return path

    def _load(self, tmp, rows, step=60, backfill=False, times=None):
        from ABM.tools import rebeta
        obs = rebeta.load_location_csv(self._csv(tmp, rows, step, times=times))
        return rebeta, obs, rebeta.build_roster(obs, backfill=backfill)

    def test_forward_fill_and_absence_before_first_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, [(0, "a", "X", False, "S"), (0, "b", "Y", False, "S"),
                                           (1, "a", "Z", False, "S"), (2, "b", "X", False, "S"),
                                           (2, "c", "Q", False, "S")])
            back = rb.build_roster(obs, backfill=True)
        # 두 행 사이는 **다음 행**의 위치(= 앞 행 wave 의 이동 후 위치 = gap wave 의 시작 위치) — QA: 이동 전
        # 위치를 이어 쓰면 move_to 로 떠난 사람이 gap 내내 출발지에 남는다.
        self.assertEqual(ro[1]["b"], ("X", False, True))
        self.assertEqual(ro[2]["a"], ("Z", False, True))              # 마지막 행 이후는 마지막 위치
        self.assertEqual(ro[2]["c"], ("Q", False, False))
        self.assertNotIn("c", ro[0])                                  # 첫 행 이전엔 부재(기본)
        self.assertEqual(back[0]["c"], ("Q", False, True))            # --backfill
        self.assertEqual(obs.agents, ["a", "b", "c"])

    def test_exterior_is_not_a_contact_and_floater_joins_every_group(self):
        rows = []
        for w in range(3):
            rows += [(w, "a", "거실", False, "I"), (w, "b", "거실", False, "S"),
                     (w, "c", "길", True, "S"), (w, "d", "", False, "S"), (w, "e", "안방", False, "S")]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows)
            res = rb.simulate_once(obs, ro, self.MODEL, 1000.0, 1)
        self.assertEqual(res.infected, {"a", "b", "d"})               # c 외부 공간, e 다른 방
        self.assertEqual(obs.exterior, {"길"})

    def test_contact_time_is_each_waves_own_duration(self):
        # 사용자 예시 w10~w13 — 함께 5분 / 따로 7시간 / 함께 30분 / 따로. 합산 확률 = 1-exp(-β·35분).
        rows = [(10, "a", "거실", False, "I"), (10, "b", "거실", False, "S"),
                (11, "a", "짱구방", False, "I"), (11, "b", "거실", False, "S"),
                (12, "a", "거실", False, "I"), (12, "b", "거실", False, "S"),
                (13, "a", "짱구방", False, "I"), (13, "b", "거실", False, "S")]
        times = {10: (0, 5), 11: (5, 425), 12: (425, 455), 13: (455, None)}
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows, times=times)
            # 모든 wave의 노출 확률을 확인할 수 있도록 S 상태를 유지한다.
            with mock.patch("ABM.simulation.infection.random.random", return_value=1.0):
                res = rb.simulate_once(obs, ro, self.MODEL, 0.04, 1, record=True)
            one = rb.simulate_once(*self._load(tmp, rows[:2], times={10: (0, 60)})[1:], self.MODEL, 1e6, 1)
        p = {r["wave"]: r["sim_p_infect"] for r in res.waves if r["agent"] == "b"}
        td = {r["wave"]: r["sim_t_d_minutes"] for r in res.waves if r["agent"] == "b"}
        self.assertEqual(td, {10: 5, 11: 420, 12: 30, 13: 0})          # 마지막 wave 종료 경과분 없음 → 0
        self.assertAlmostEqual(p[10], 1 - math.exp(-0.04 * 5))
        self.assertEqual(p[11], 0.0)                                    # 7시간 따로 — 접촉 아님
        self.assertAlmostEqual(p[12], 1 - math.exp(-0.04 * 30))
        self.assertEqual(p[13], 0.0)
        # 첫 wave 라도 시작에 I 면 그 wave 경과로 판정한다(예전의 "첫 판정 t_d=0" 규칙 없음).
        self.assertEqual(one.infection_minutes.get("b"), 60)

    def test_beta_zero_means_no_new_infections_and_huge_beta_infects(self):
        rows = [(w, k, "X", False, "I" if k == "a" else "S") for w in range(4) for k in "abc"]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows)
            zero = rb.run_beta(obs, ro, self.MODEL, 0.0, 30, 7)
            huge = rb.run_beta(obs, ro, self.MODEL, 1e6, 30, 7)
        self.assertEqual(set(zero.counts), {1})
        self.assertEqual(set(huge.counts), {3})

    def test_seed_reproducibility(self):
        rows = [(w, k, "X", False, "I" if k == "a" else "S") for w in range(6) for k in "abcd"]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows, step=30)
            # 분⁻¹ 기준에서도 확률이 1로 포화되지 않아 시드 차이가 드러나는 전파율.
            r1 = rb.run_beta(obs, ro, self.MODEL, 0.002, 50, 42)
            r2 = rb.run_beta(obs, ro, self.MODEL, 0.002, 50, 42)
            r3 = rb.run_beta(obs, ro, self.MODEL, 0.002, 50, 43)
        self.assertEqual(r1.counts, r2.counts)
        self.assertEqual(r1.representative_run, r2.representative_run)
        self.assertNotEqual(r1.counts, r3.counts)
        self.assertGreater(len(set(r1.counts)), 1)                     # 실제로 확률적인 경우

    def test_replay_mode_follows_the_observed_course_of_the_initially_infected(self):
        rows = [(0, "a", "X", False, "I"), (0, "b", "Y", False, "S"),
                (1, "a", "X", False, "I"), (2, "a", "X", False, "R"), (3, "b", "Y", False, "S")]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows)
            res = rb.simulate_once(obs, ro, self.MODEL, 0.0, 1, record=True)
        st = {(r["wave"], r["agent"]): r["sim_status"] for r in res.waves}
        self.assertEqual([st[(w, "a")] for w in range(4)], ["I", "I", "R", "R"])   # 관찰 그대로(R 이후 유지)
        self.assertEqual(obs.observed_final_infected, 1)

    def test_engine_parity_with_real_simulation_step(self):
        # 같은 시드·같은 동선으로 실제 Simulation 의 감염 단계와 도구가 같은 결과를 내야 한다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        import random as _random
        locs = [  # wave 별 시작 위치 — 엔진은 wave w 판정에 wave w 시작 위치를 쓴다
            {"a": "X", "b": "X", "c": "Y", "d": "X"}, {"a": "X", "b": "Y", "c": "Y", "d": "X"},
            {"a": "Y", "b": "Y", "c": "X", "d": "X"}, {"a": "Y", "b": "X", "c": "X", "d": "Y"},
            {"a": "X", "b": "X", "c": "Y", "d": "Y"}, {"a": "X", "b": "Y", "c": "X", "d": "X"},
            {"a": "Y", "b": "Y", "c": "X", "d": "X"}, {"a": "X", "b": "X", "c": "X", "d": "X"},
        ] * 3
        step, beta, seed = 720, 1.5, 12345
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in "abcd"}
            sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp,
                             llm=_ScriptedLLM({k: [{"content": "."}] for k in "abcd"}),
                             time_mode="fixed", time_per_wave=step,
                             agent_locations=dict(locs[0]),
                             infection_model={**self.MODEL, "enabled": True, "beta": beta,
                                              "symptom_stages": []})
            sim._emit = lambda *a, **k: None
            _random.seed(seed)
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            engine_status = []
            for w in range(len(locs)):
                engine_status.append({k: sim._agent_infection[k]["status"] for k in "abcd"})
                sim._agent_location.update(locs[w])
                start = sim._infection_wave_start(w)
                sim._apply_infection_wave(w, w, start)
            engine_final = {k: dict(sim._agent_infection[k]) for k in "abcd"}

            rows = [(w, k, locs[w][k], False, "I" if (k == "a" and w == 0) else "S")
                    for w in range(len(locs)) for k in "abcd"]
            rb, obs, ro = self._load(tmp, rows, step=step)
            res = rb.simulate_once(obs, ro, self.MODEL | {"beta": beta}, beta, seed,
                                   initial_mode="sample", record=True)
        tool_status = [{r["agent"]: r["sim_status"] for r in res.waves if r["wave"] == w}
                       for w in range(len(locs))]
        self.assertEqual(tool_status, engine_status)
        keys = ("status", "infected_at_minutes", "presymptomatic_at_minutes",
                "infectious_at_minutes", "recover_at_minutes")
        self.assertEqual({k: {f: res.entries[k][f] for f in keys} for k in "abcd"},
                         {k: {f: engine_final[k][f] for f in keys} for k in "abcd"})
        self.assertGreater(len(res.infected), 1)                        # 실제로 전파가 있었던 경우

    # ── QA 후속 ───────────────────────────────────────────────────────────────

    E2E_GRAPH = [{"name": "매장", "connects_to": ["창고"]}, {"name": "창고", "connects_to": ["매장"]}]

    def _e2e(self, tmp, script, locs, waves=8, roster=True):
        """실제 Simulation.run → render_location_csv → 도구. β=1e6 이라 전파가 결정적이다."""
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.export.csv import render_location_csv
        from ABM.tools import rebeta
        import random as _random
        model = {**self.MODEL, "enabled": True, "beta": 1e6, "symptom_stages": [],
                 "infectious_duration": {"kind": "uniform", "min_days": 5, "max_days": 5}}
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in locs}
        sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp, llm=_ScriptedLLM(script),
                         time_mode="fixed", time_per_wave=60, agent_locations=dict(locs),
                         location_graph=self.E2E_GRAPH, infection_model=model)
        ev = []
        sim._emit = lambda t, d: ev.append({"event_type": t, "wave": d.get("wave") if isinstance(d, dict) else None,
                                            "data": d})
        _random.seed(1)
        sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
        sim.run("a", max_waves=waves, step_delay=0.0, starvation_waves=99, resume_wave={k: [] for k in locs})
        path = os.path.join(tmp, "e_locations.csv")
        with open(path, "w", encoding="utf-8") as fh:
            # roster=False — wave_roster 이벤트를 빼 옛 run(발화자 행만)의 CSV 를 만든다(구형식 경로 검증).
            fh.write(render_location_csv(sim.shared_log, [e for e in ev if roster or e["event_type"] != "wave_roster"]))
        engine = {d["data"]["agent"]: d["data"]["elapsed_minutes"] for d in ev
                  if d["event_type"] == "infection_update" and d["data"].get("cause") == "transmission"}
        obs = rebeta.load_location_csv(path)
        obs.time_mode, obs.time_per_wave = "fixed", 60                 # 시나리오 config 와 같게(CLI 는 JSON 에서)
        res = rebeta.simulate_once(obs, rebeta.build_roster(obs), model, 1e6, 1, record=True)
        tool = {k: v for k, v in res.infection_minutes.items() if k != "a"}
        return engine, tool, res

    def test_e2e_real_runner_mover_who_speaks_again_matches_engine(self):
        # b(창고)가 wave 0 에 move_to 매장 으로 전파원 a 에게 가고 한동안 침묵, wave 3 에 a 가 b 를 불러
        # 다시 발화한다 → gap(1~2)을 다음 행(매장)으로 채워 엔진과 같은 시각(wave 1 끝)에 감염된다.
        script = {"a": [{"target": ["c"]}, {"target": ["c"]}, {"target": ["b"]}, {"target": ["c"]}],
                  "b": [{"target": "self", "move_to": "매장"}, {"target": "self"}],
                  "c": [{"target": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            engine, tool, res = self._e2e(tmp, script, {"a": "매장", "b": "창고", "c": "매장"}, waves=6)
        self.assertIn("b", engine)
        self.assertEqual(tool, engine)
        b_rows = {r["wave"]: r for r in res.waves if r["agent"] == "b"}
        self.assertEqual((b_rows[1]["location"], b_rows[1]["is_imputed"]), ("매장", False))   # 명단 행(추론 아님)

    def test_e2e_real_runner_everyone_speaking_matches_engine(self):
        # QA e2e.py 케이스 — 전원이 매 wave 발화하며 b 가 창고에 갔다 돌아오는 경우 / b 가 창고로 간 뒤
        # 침묵하고 a 가 나중에 창고로 가는 경우.
        everyone = lambda k: [x for x in "abc" if x != k]
        case1 = {"a": [{"target": everyone("a")}],
                 "b": [{"target": everyone("b")}, {"target": everyone("b"), "move_to": "창고"},
                       {"target": everyone("b")}, {"target": everyone("b")},
                       {"target": everyone("b"), "move_to": "매장"}, {"target": everyone("b")}],
                 "c": [{"target": everyone("c"), "move_to": "창고"}, {"target": everyone("c")}]}
        case2 = {"a": [{"target": ["c"]}, {"target": ["c"]}, {"target": ["c"]},
                       {"target": ["c"], "move_to": "창고"}, {"target": ["c"]}],
                 "b": [{"target": "self"}, {"target": "self", "move_to": "창고"}, {"target": "self"}],
                 "c": [{"target": ["a"]}]}
        for script in (case1, case2):
            with self.subTest(case=script is case1 and 1 or 2):
                with tempfile.TemporaryDirectory() as tmp:
                    engine, tool, _ = self._e2e(tmp, script, {"a": "매장", "b": "매장", "c": "매장"})
                self.assertTrue(engine)
                self.assertEqual(tool, engine)

    def test_e2e_silent_mover_matches_engine_with_roster_rows(self):
        # QA e2e2.py — b 가 wave 0 에 move_to 로 a 에게 가고 **다시는 발화하지 않는다**. 명단 형식 CSV 에는
        # b 의 wave 1~ 행(매장, acted=false)이 있어 엔진과 같다(예전 발화자 행만의 CSV 에선 놓쳤다 — 아래 구형식).
        script = {"a": [{"target": ["c"]}], "b": [{"target": "self", "move_to": "매장"}, {"target": "self"}],
                  "c": [{"target": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            engine, tool, res = self._e2e(tmp, script, {"a": "매장", "b": "창고", "c": "매장"}, waves=6)
            _, legacy, _ = self._e2e(tmp, script, {"a": "매장", "b": "창고", "c": "매장"}, waves=6, roster=False)
        self.assertEqual(engine, {"b": 120, "c": 60})
        self.assertEqual(tool, engine)
        b_rows = {r["wave"]: r for r in res.waves if r["agent"] == "b"}
        self.assertEqual([b_rows[w]["location"] for w in range(3)], ["창고", "매장", "매장"])
        self.assertEqual(legacy, {"c": 60})                             # 구형식 경로 — 알려진 한계 그대로

    def test_e2e_fixed_mode_contact_in_the_last_wave_is_counted(self):
        # QA e2e_rebeta_last2 — fixed 모드는 time_jump 를 내지 않아 CSV 마지막 행의 elapsed_minutes_end 가
        # 빈칸이다. 엔진은 그 wave 에도 time_per_wave 를 썼으므로 도구도 tpw 를 써야 한다(예전: t_d=0 → d 누락).
        script = {"a": [{"target": ["b"]}] * 4 + [{"target": ["b"], "move_to": "창고"}, {"target": ["d"]}],
                  "b": [{"target": ["a"]}], "d": [{"target": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            engine, tool, res = self._e2e(tmp, script, {"a": "매장", "b": "매장", "d": "창고"}, waves=6)
        self.assertEqual(engine, {"b": 60, "d": 360})
        self.assertEqual(tool, engine)
        self.assertEqual({r["sim_t_d_minutes"] for r in res.waves if r["wave"] == 5}, {60})

    def test_fixed_mode_uses_time_per_wave_not_the_csv_end_or_next_row(self):
        from ABM.tools import rebeta
        rows = [(0, "a", "X", False, "I"), (0, "b", "Y", False, "S"),
                (2, "a", "X", False, "I"), (2, "b", "Y", False, "S")]          # wave 1 행 없음(전원 실패)
        with tempfile.TemporaryDirectory() as tmp:
            obs = rebeta.load_location_csv(self._csv(tmp, rows, times={0: (0, None), 2: (120, None)}))
            variable = rebeta.wave_ends(obs)
            obs.time_mode, obs.time_per_wave = "fixed", 60
            fixed = rebeta.wave_ends(obs)
            sc = os.path.join(tmp, "s.json")
            with open(sc, "w", encoding="utf-8") as fh:
                json.dump({"config": {"time_mode": "fixed", "time_per_wave": 60,
                                      "infection_model": self.MODEL}}, fh)
            cfg = rebeta.load_time_config(sc)
        self.assertEqual(variable, {0: 120, 2: 120})                    # 다음 행 추정 2×tpw, 마지막 0
        self.assertEqual(fixed, {0: 60, 2: 180})
        self.assertEqual(cfg, ("fixed", 60))

    def test_observed_final_counts_new_exposure_rows(self):
        # QA loc_var_last_clean — 마지막 wave 끝에 전파로 감염된 d 는 그 행 상태가 S(턴 시점)라 상태로는 안 보인다.
        from ABM.tools import rebeta
        rows = [(0, "a", "X", False, "I"), (0, "b", "X", False, "S", True), (0, "d", "Y", False, "S"),
                (1, "a", "Y", False, "I"), (1, "b", "X", False, "E"), (1, "d", "Y", False, "S", True)]
        with tempfile.TemporaryDirectory() as tmp:
            obs = rebeta.load_location_csv(self._csv(tmp, rows))
        self.assertEqual(obs.observed_final_infected, 3)

    def test_agent_absent_before_first_row_is_not_in_the_previous_check(self):
        rows = [(0, "a", "X", False, "I"), (1, "a", "X", False, "I"), (2, "a", "X", False, "I"),
                (2, "b", "X", False, "S")]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows)
            res = rb.simulate_once(obs, ro, self.MODEL, 1e6, 1, record=True)
            back = rb.simulate_once(obs, rb.build_roster(obs, backfill=True), self.MODEL, 1e6, 1,
                                    obs_status=rb.build_observed_status(obs, backfill=True))
        # 첫 행이 wave 2 → wave 0·1 엔 부재. wave 2 판정(끝 = 180분)에서만 접촉.
        self.assertEqual(res.infection_minutes.get("b"), 180)
        self.assertEqual(back.infection_minutes.get("b"), 60)           # --backfill 이면 처음부터 있음

    def _scenario(self, tmp, events=None, model=None):
        d = {"config": {"infection_model": model or self.MODEL}}
        if events is not None:
            d["config"]["events"] = events
        path = os.path.join(tmp, "sc.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        return path

    def test_seeds_come_from_infect_agent_events(self):
        from ABM.tools import rebeta
        rows = [(0, "a", "X", False, "S"), (0, "b", "X", False, "S"),
                (1, "a", "X", False, "S"), (2, "a", "X", False, "I"), (3, "c", "Y", False, "E")]
        with tempfile.TemporaryDirectory() as tmp:
            obs = rebeta.load_location_csv(self._csv(tmp, rows))
            sc = self._scenario(tmp, [{"type": "infect_agent", "agent": "a", "wave": 2, "start_status": "I"},
                                      {"type": "infect_agent", "agent": "ghost", "wave": 0}])
            seeds, warns, src = rebeta.resolve_seeds(obs, rebeta.load_seed_events(sc))
            res = rebeta.simulate_once(obs, rebeta.build_roster(obs), self.MODEL, 0.0, 1, seeds=seeds, record=True)
            fb_seeds, _, _ = rebeta.resolve_seeds(obs, None)
        self.assertEqual([(s.agent, s.wave, s.start_status) for s in seeds], [("a", 2, "I")])
        self.assertTrue(any("ghost" in w for w in warns))
        self.assertTrue(any(w.startswith("c 는 첫 관찰") for w in warns))   # 시드 아닌 첫 감염 관찰 → S 로
        st = {(r["wave"], r["agent"]): r["sim_status"] for r in res.waves}
        self.assertEqual([st[(w, "a")] for w in range(4)], ["S", "S", "I", "I"])   # 이벤트 wave 에서 시드
        self.assertEqual(st[(3, "c")], "S")
        self.assertEqual(res.infected, {"a"})
        # 이벤트 정보가 없으면 대체 규칙: 앞선 감염자가 없을 때 감염으로 처음 관찰된 사람만 시드.
        self.assertEqual([s.agent for s in fb_seeds], [])                  # a 는 처음엔 S 로 관찰

    def test_replay_gap_status_comes_from_the_next_row(self):
        rows = [(0, "a", "X", False, "I"), (3, "a", "X", False, "R")] + [(w, "z", "Q", False, "S") for w in range(5)]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows)
            res = rb.simulate_once(obs, ro, self.MODEL, 0.0, 1, record=True)
        st = {(r["wave"], r["agent"]): r["sim_status"] for r in res.waves}
        # 관찰된 회복은 gap 의 첫 wave 부터 — 회복한 사람이 전파원으로 늦게까지 남지 않는다.
        self.assertEqual([st[(w, "a")] for w in range(5)], ["I", "R", "R", "R", "R"])

    def test_sim_p_infect_is_the_combined_probability(self):
        rows = []
        for w in range(3):
            rows += [(w, "a", "X", False, "I"), (w, "b", "X", False, "I"), (w, "s", "X", False, "S"),
                     (w, "c", "Y", False, "I"), (w, "f", "", False, "S")]
        with tempfile.TemporaryDirectory() as tmp:
            rb, obs, ro = self._load(tmp, rows, step=5)
            res = rb.simulate_once(obs, ro, self.MODEL, 0.04, 1, record=True)
        p1 = 1 - math.exp(-0.04 * 5)
        p = {(r["wave"], r["agent"]): r["sim_p_infect"] for r in res.waves}
        self.assertAlmostEqual(p[(0, "s")], 1 - (1 - p1) ** 2)            # 같은 그룹 전파원 2명
        self.assertAlmostEqual(p[(0, "f")], 1 - (1 - p1) ** 3)            # floater: X 그룹 2 + Y 그룹 1

    def test_cli_edge_cases(self):
        import contextlib, io
        from ABM.tools import rebeta
        good = [(w, k, "X", False, "I" if k == "a" else "S") for w in range(3) for k in "ab"]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._csv(tmp, good)
            sc = self._scenario(tmp)
            header_only = os.path.join(tmp, "h.csv")
            with open(header_only, "w", encoding="utf-8") as fh:
                fh.write(",".join(self.HEADER) + "\n")
            bom = os.path.join(tmp, "bom.json")
            with open(bom, "w", encoding="utf-8-sig") as fh:
                json.dump(self.MODEL | {"enabled": False}, fh)
            blank = self._csv(tmp, [(w, k, "X", False, "" if k == "b" else "I") for w in range(2) for k in "ab"],
                              name="blank.csv")

            def run(*args):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = rebeta.main([*args, "--out", os.path.join(tmp, "o")])
                return rc, out.getvalue() + err.getvalue()

            r_header = run(header_only, sc, "--beta", "0.1", "--runs", "2")
            r_runs0 = run(path, sc, "--beta", "0.1", "--runs", "0")
            r_neg = run(path, sc, "--beta", "-0.1", "--runs", "2")
            r_bom = run(path, bom, "--beta", "0.1", "--runs", "2")
            r_blank = run(blank, sc, "--beta", "0.1", "--runs", "2")
            r_ok = run(path, sc, "--beta", "0.1", "--runs", "50")
            summary = open(os.path.join(tmp, "o", "t_locations_rebeta_summary.csv"), encoding="utf-8").read()
        self.assertEqual(r_header[0], 2); self.assertIn("헤더만", r_header[1])
        self.assertEqual(r_runs0[0], 2); self.assertIn("--runs", r_runs0[1])
        self.assertEqual(r_neg[0], 2); self.assertIn("--beta", r_neg[1])
        self.assertEqual(r_bom[0], 0); self.assertIn("enabled=false", r_bom[1])
        self.assertEqual(r_blank[0], 0); self.assertIn("빈 행 2개", r_blank[1])
        self.assertEqual(r_ok[0], 0)
        self.assertIn("±", r_ok[1])
        body = list(csv.DictReader(l for l in summary.splitlines() if not l.startswith("#")))
        r0 = body[0]
        p = float(r0["p_infected_b"])
        self.assertAlmostEqual(float(r0["se_infected_b"]), math.sqrt(p * (1 - p) / 50), places=4)
        self.assertIn("se_mean_final_infected", r0)
        self.assertIn("se_reproduce_observed", r0)

    def test_cli_outputs_and_sanity_check(self):
        import contextlib, io
        from ABM.tools import rebeta
        rows = [(w, k, "X", False, "I" if k == "a" else "S") for w in range(5) for k in "ab"]
        rows += [(w, "c", "Y", False, "S") for w in (0, 3)]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._csv(tmp, rows)
            for shape, payload in (("nested", {"config": {"infection_model": self.MODEL}}),
                                   ("top", {"infection_model": self.MODEL}), ("bare", self.MODEL)):
                sp = os.path.join(tmp, f"{shape}.json")
                with open(sp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                self.assertEqual(rebeta.load_infection_model(sp)["beta"], 0.04)
            out = os.path.join(tmp, "out")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rebeta.main([path, sp, "--beta", "0.5", "--runs", "20", "--seed", "1", "--out", out])
            text = buf.getvalue()
            files = sorted(os.listdir(out))
            summary = open(os.path.join(out, "t_locations_rebeta_summary.csv"), encoding="utf-8").read()
            waves = open(os.path.join(out, "t_locations_rebeta_beta0.5_waves.csv"), encoding="utf-8").read()
        self.assertEqual(files, ["t_locations_rebeta_beta0.04_waves.csv", "t_locations_rebeta_beta0.5_waves.csv",
                                 "t_locations_rebeta_summary.csv"])                # 원래 β 자동 추가
        self.assertIn("고정 행동 가정", text)
        self.assertIn("관찰 기간", text)
        self.assertIn("Sanity check: 원래 β=0.04", text)
        self.assertTrue(summary.startswith("# 고정 행동 가정"))
        body = list(csv.DictReader(l for l in summary.splitlines() if not l.startswith("#")))
        self.assertEqual([r["beta"] for r in body], ["0.5", "0.04"])
        self.assertEqual(body[1]["is_original_beta"], "true")
        self.assertIn("p_infected_c", body[0])
        wrows = list(csv.DictReader(l for l in waves.splitlines() if not l.startswith("#")))
        self.assertIn("sim_contact_location", wrows[0])
        imputed = [r for r in wrows if r["agent"] == "c" and r["is_imputed"] == "true"]
        self.assertEqual(sorted(int(r["wave"]) for r in imputed), [1, 2, 4])   # 0·3 은 원래 행

class InfectionWaveTimingTests(unittest.TestCase):
    """감염 판정 타이밍 — 사용자 wave 모형(2026-10 정정, `ABM/simulation/infection.py`).

    wave w 의 전염 = **wave w 시작 위치의 접촉 그룹 × wave w 자신의 경과 시간**. 예전 엔진은
    이동 **후** 위치(= w+1 시작 위치)에 직전 wave 의 경과(now − 직전 판정)를 곱해 두 wave 가
    어긋났다: 짱구·엄마가 거실 5분(w10) → 짱구 자기 방으로(w11 따로, 7시간 취침) → 거실 30분
    (w12) → 다시 따로(w13) 이면 정답은 함께 35분이고, 옛 엔진은 7시간을 w13 시작 위치에 썼다.
    """

    MODEL = {"enabled": True, "disease_name": "감기", "beta": 1.0, "symptom_stages": [],
             "exposed_duration": {"kind": "uniform", "min_days": 1, "max_days": 1},
             "presymptomatic_duration": {"kind": "uniform", "min_days": 0, "max_days": 0},
             "infectious_duration": {"kind": "uniform", "min_days": 30, "max_days": 30}}
    HOME = [{"name": "거실", "connects_to": ["짱구방"]}, {"name": "짱구방", "connects_to": ["거실"]}]

    @staticmethod
    @contextlib.contextmanager
    def _spy_lambdas(infect=False):
        """실제로 (전파원, S) 쌍 추첨에 쓰인 λ(=β·t_d)를 wave 마다 하나씩 기록한다.

        엔진은 wave 마다 p 를 한 번 계산(exp)하고 쌍마다 random() 을 뽑는다 — 추첨이 따라온 exp 만
        "접촉이 있었던 wave"로 센다. infect=False 면 난수 1.0 — 아무도 감염되지 않는다.
        """
        import ABM.simulation.infection as inf
        lams, real_math, real_random = [], inf.math, inf.random.random
        pending = []

        class _M:
            def __getattr__(self, name):
                return getattr(real_math, name)

            @staticmethod
            def exp(x):
                pending[:] = [-x]
                return real_math.exp(x)

        def _draw():
            if pending:
                lams.append(pending.pop())
            return real_random() if infect else 1.0

        with mock.patch.object(inf, "math", _M()), mock.patch.object(inf.random, "random", _draw):
            yield lams

    def _sim(self, tmp, script, locations, *, time_mode="variable", tpw=0, graph=None, model=None,
             elapsed_init=0, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        llm = _ScriptedLLM(script)
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            agent_locations=dict(locations), location_graph=graph or self.HOME,
            time_mode=time_mode, time_per_wave=tpw,
            time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 30, "max_minutes": 30}],
            max_scene_jump_minutes=0, max_daytime_jump_minutes=0,
            elapsed_minutes_init=elapsed_init,
            infection_model=model or self.MODEL, **kw,
        )
        ev = []
        sim._emit = lambda t, d: ev.append((t, d))
        return sim, llm, ev

    @staticmethod
    def _exposures(ev):
        return {d["agent"]: (d["wave"], d["elapsed_minutes"]) for t, d in ev
                if t == "infection_update" and d["cause"] == "transmission"}

    # ── 사용자 예시 w10~w13 ────────────────────────────────────────────────────

    def test_user_example_counts_35_minutes_together_not_the_7h_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "거실", "b": "거실"})
            sim._set_infected("a", 10, "event", at_minutes=0, start_status="I")
            plan = [({"a": "거실", "b": "거실"}, 5),        # w10 함께 5분
                    ({"a": "짱구방", "b": "거실"}, 420),    # w11 따로, 짱구 7시간 취침
                    ({"a": "거실", "b": "거실"}, 30),       # w12 함께 30분
                    ({"a": "짱구방", "b": "거실"}, 60)]     # w13 따로
            with self._spy_lambdas() as lams:
                for i, (locs, minutes) in enumerate(plan):
                    sim._agent_location.update(locs)          # wave 시작 위치
                    start = sim._infection_wave_start(i)
                    sim._elapsed_minutes += minutes           # wave 끝 시간 누적
                    sim._apply_infection_wave(i, 10 + i, start)
        self.assertEqual(len(lams), 2)
        self.assertAlmostEqual(lams[0], 5)
        self.assertAlmostEqual(lams[1], 30)
        self.assertAlmostEqual(sum(lams), 35)

    def test_user_example_through_the_real_runner(self):
        # 같은 예시를 실제 run() 으로 — wave 별 경과 5/420/30/60분, a 가 매 wave move_to 로 오간다.
        script = {"a": [{"target": ["b"], "move_to": "짱구방"}, {"target": ["b"], "move_to": "거실"},
                        {"target": ["b"], "move_to": "짱구방"}, {"target": ["b"]}],
                  "b": [{"target": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, llm, ev = self._sim(tmp, script, {"a": "거실", "b": "거실"})
            minutes = iter([5, 420, 30, 60])
            sim._random_minutes_for_category = lambda cid: next(minutes)
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            with self._spy_lambdas() as lams:
                sim.run("a", max_waves=4, step_delay=0, starvation_waves=1,
                        resume_wave={"a": [], "b": []})
            jumps = [d["minutes"] for t, d in ev if t == "time_jump"]
            moves = [(d["wave"], d["to"]) for t, d in ev if t == "agent_move" and d["agent"] == "a"]
        self.assertEqual(jumps, [5, 420, 30, 60])
        self.assertEqual(moves, [(0, "짱구방"), (1, "거실"), (2, "짱구방")])
        self.assertEqual(lams, [5, 30])                              # β=1/분: 함께였던 wave 0·2의 경과

    # ── 이동 직후 / 이동해 들어온 wave ──────────────────────────────────────────

    def test_contact_uses_wave_start_location_in_fixed_mode(self):
        # b 가 wave 0 에 a(I) 곁을 떠난다 → wave 0 의 60분은 함께였다(감염, 시각 = wave 0 끝).
        # c 는 wave 1 에 a 곁으로 온다 → wave 1 은 아직 따로, wave 2 시작부터 함께(감염 = wave 2 끝).
        graph = [{"name": "매장", "connects_to": ["창고"]}, {"name": "창고", "connects_to": ["매장"]}]
        script = {"a": [{"target": "self"}], "b": [{"target": "self", "move_to": "창고"}, {"target": "self"}],
                  "c": [{"target": "self"}, {"target": "self", "move_to": "매장"}, {"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(tmp, script, {"a": "매장", "b": "매장", "c": "창고"},
                                   time_mode="fixed", tpw=60, graph=graph,
                                   model={**self.MODEL, "beta": 1e6})
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            sim.run("a", max_waves=4, step_delay=0, starvation_waves=1,
                    resume_wave={k: [] for k in script})
        self.assertEqual(self._exposures(ev), {"b": (0, 60), "c": (2, 180)})

    def test_travelling_agent_is_alone_until_arrival(self):
        # zone 경계 이동 중엔 raw 위치가 이미 목적지지만 아무와도 접촉하지 않는다.
        graph = [{"name": "거실", "connects_to": ["교실"], "zone": "집"},
                 {"name": "교실", "connects_to": ["거실"], "zone": "학교"}]
        script = {"a": [{"target": "self", "move_to": "교실"}, {"target": "self"}], "c": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(tmp, script, {"a": "거실", "c": "교실"}, time_mode="fixed", tpw=60,
                                   graph=graph, model={**self.MODEL, "beta": 1e6},
                                   zone_travel_min_minutes=120, zone_travel_max_minutes=120)
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            sim.run("a", max_waves=4, step_delay=0, starvation_waves=1, resume_wave={"a": [], "c": []})
            travel = [d for t, d in ev if t == "agent_status_change" and d.get("state") == "traveling"]
        self.assertTrue(travel)                                       # 실제로 120분 이동이 걸렸다
        # wave 1(60~120분)은 이동 중 — 목적지의 c 와 접촉 없음. wave 2 시작(120분)에 도착 → wave 2 끝.
        self.assertEqual(self._exposures(ev), {"c": (2, 180)})

    def test_travel_groups_contain_only_companions(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, _ = self._sim(tmp, {k: [{}] for k in "mzcdf"},
                                  {"m": "교실", "z": "교실", "c": "교실", "d": "교실", "f": "거실"})
            sim._agent_location["f"] = ""                             # floater
            sim._enter_state("m", 0, minutes=60, state="traveling", travel_group=["m", "z"])
            sim._enter_state("z", 0, minutes=60, state="traveling", travel_group=["m", "z"])
            sim._enter_state("d", 0, minutes=60, state="traveling")
            groups = sorted(sorted(g) for g in sim._compute_contact_groups(0))
            arrived = sorted(sorted(g) for g in sim._compute_contact_groups(60))
        # 동행끼리만 한 그룹, 혼자 이동하는 d 는 아무와도, floater 는 이동 그룹에 끼지 않는다.
        self.assertEqual(groups, [["c", "f"], ["m", "z"]])
        self.assertEqual(arrived, [["c", "d", "f", "m", "z"]])

    # ── 시간이 흐르지 않은 wave ──────────────────────────────────────────────────

    def test_wave_without_elapsed_time_has_zero_contact_time(self):
        # 가변 모드에서 성공한 발화가 하나도 없으면(첫 전원 침묵 wave) 시간이 누적되지 않는다 →
        # t_d=0, 전염 판정 없음. (연속 침묵 2회째부터의 idle 점프 wave 는 턴이 실패해도 시간이 흐르므로
        # 그 wave 의 경과가 그대로 t_d 다.)
        class _Dead:
            def __call__(self, *a, **k):
                raise RuntimeError("LLM down")
        with tempfile.TemporaryDirectory() as tmp:
            sim, _, ev = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "거실", "b": "거실"},
                                   model={**self.MODEL, "beta": 1e6})
            sim._llm = _Dead()
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            with self._spy_lambdas(infect=True) as lams:
                sim.run("a", max_waves=1, step_delay=0, resume_wave={"a": [], "b": []})
        self.assertEqual(sim.completed_waves, 1)
        self.assertEqual(sim._elapsed_minutes, 0)
        self.assertEqual(lams, [])
        self.assertEqual(sim._agent_infection["b"]["status"], "S")

    # ── /resume parity ───────────────────────────────────────────────────────────

    def test_stop_and_resume_gives_the_same_contact_time_as_a_continuous_run(self):
        # 예전엔 재개 직후 첫 판정이 "직전 판정 시각 없음 → t_d=0"이라 한 구간을 잃었다.
        script = {"a": [{"target": ["b"]}], "b": [{"target": ["a"]}]}
        locs = {"a": "거실", "b": "거실"}
        with tempfile.TemporaryDirectory() as tmp:
            cont, _, _ = self._sim(tmp, script, locs)
            cont._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            with self._spy_lambdas() as l_cont:
                cont.run("a", max_waves=6, step_delay=0, resume_wave={"a": [], "b": []})

            first, _, _ = self._sim(tmp, script, locs)
            first._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            with self._spy_lambdas() as l_resumed:
                first.run("a", max_waves=3, step_delay=0, resume_wave={"a": [], "b": []})
                state, pending = first.export_agent_state(), first._pending_wave
                second, _, _ = self._sim(tmp, script, locs, elapsed_init=first._elapsed_minutes)
                second.restore_agent_state(state)
                second.run("a", max_waves=3, step_delay=0, resume_wave=pending)
        self.assertEqual(cont._elapsed_minutes, 180)
        self.assertEqual(second._elapsed_minutes, 180)
        self.assertEqual(l_cont, [30] * 6)
        self.assertEqual(l_resumed, [30] * 6)


class RosterCsvParityTests(unittest.TestCase):
    """task B — 명단 형식 위치 이력 CSV(엔진 `wave_roster` 이벤트)로 β 재계산 도구가 **추론 없이** 엔진과
    같은 값을 낸다. 실제 `Simulation.run` → `render_location_csv` → `rebeta` 를 β=1e6(결정적 전파)으로 돌려
    엔진의 접촉 전파(누가·언제)와 도구 결과를 비교한다."""

    MODEL = {"enabled": True, "disease_name": "감기", "beta": 1e6, "symptom_stages": [],
             "exposed_duration": {"kind": "uniform", "min_days": 0.1, "max_days": 0.1},
             "presymptomatic_duration": {"kind": "uniform", "min_days": 0, "max_days": 0},
             "infectious_duration": {"kind": "uniform", "min_days": 30, "max_days": 30}}
    HOME = [{"name": "거실", "connects_to": ["방1", "방2"]}, {"name": "방1", "connects_to": ["거실"]},
            {"name": "방2", "connects_to": ["거실"]}]
    ZONES = [{"name": "거실", "connects_to": ["안방", "대기실"], "zone": "집"},
             {"name": "안방", "connects_to": ["거실"], "zone": "집"},
             {"name": "대기실", "connects_to": ["거실", "진료실"], "zone": "병원"},
             {"name": "진료실", "connects_to": ["대기실"], "zone": "병원"}]

    def _sim(self, tmp, script, locs, *, graph=None, mode="fixed", tpw=60, durs=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=_ScriptedLLM(script),
            agent_locations=dict(locs), location_graph=graph or self.HOME, time_mode=mode, time_per_wave=tpw,
            time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 30, "max_minutes": 30}],
            state_categories=[{"id": "sleep", "label": "수면", "min_minutes": 600, "max_minutes": 600}],
            max_scene_jump_minutes=0, max_daytime_jump_minutes=0, infection_model=self.MODEL, **kw)
        ev = []
        sim._emit = lambda t, d: ev.append({"event_type": t, "wave": d.get("wave", 0), "data": d})
        if durs:
            it = iter(durs)
            sim._random_minutes_for_category = lambda cid: next(it)
        return sim, ev

    def _tool(self, tmp, sim, ev, *, mode="fixed", tpw=60):
        from ABM.export.csv import render_location_csv
        from ABM.tools import rebeta
        path = os.path.join(tmp, "r_locations.csv")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(render_location_csv(sim.shared_log, ev))
        obs = rebeta.load_location_csv(path)
        obs.time_mode, obs.time_per_wave = mode, tpw
        seeds, _, _ = rebeta.resolve_seeds(obs, None)
        res = rebeta.simulate_once(obs, rebeta.build_roster(obs), self.MODEL, 1e6, 1, seeds=seeds, record=True)
        engine = {e["data"]["agent"]: e["data"]["elapsed_minutes"] for e in ev
                  if e["event_type"] == "infection_update" and e["data"]["cause"] == "transmission"}
        tool = {a: m for a, m in res.infection_minutes.items() if a not in {s.agent for s in seeds}}
        return obs, engine, tool, res

    def _run(self, tmp, script, locs, *, waves=6, seed_agent="a", resume=None, **kw):
        sim, ev = self._sim(tmp, script, locs, **kw)
        sim._set_infected(seed_agent, 0, "event", at_minutes=0, start_status="I")
        sim.run(seed_agent, max_waves=waves, step_delay=0, starvation_waves=99,
                resume_wave=resume if resume is not None else {k: [] for k in script})
        return sim, ev

    def test_roster_rows_match_speaker_rows_and_engine_snapshot(self):
        script = {"a": [{"target": ["b"], "move_to": "방1"}, {"target": ["b"]}], "b": [{"target": ["a"]}],
                  "d": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._run(tmp, script, {"a": "거실", "b": "방1", "d": "방2"}, waves=4)
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
        self.assertTrue(obs.full)
        # 발화 행(턴 로그)과 명단 행이 같은 wave·같은 사람이면 위치·상태가 같아야 한다(같은 wave 시작 스냅샷).
        for e in sim.shared_log:
            if "speaker" not in e:
                continue
            row = next(r for r in obs.rows[e["wave"]] if r["agent"] == e["speaker"])
            self.assertEqual((row["location"], row["infection_status"], row["acted"]),
                             (e["location"], e["infection_status"], "true"))
        self.assertEqual(tool, engine)
        self.assertEqual(engine, {"b": 120})                           # a 가 w0 에 방1 로 → w1 함께 → 120

    def test_agent_who_never_speaks_and_initial_location(self):
        # c 는 한 번도 턴을 받지 않는다(resume_wave 에 없고 아무도 안 부름) — 명단 행만으로 wave 0 의 초기
        # 위치부터 잡혀 엔진과 같이 감염된다. 발화자 행만의 CSV 였다면 c 는 아예 보이지 않았다.
        # a·b 가 서로만 부르며 대화를 이어가 침묵 재투입이 없고(targeted 지각이라 엿듣기도 없음), 같은 방의
        # c 는 끝까지 턴을 받지 않는다.
        script = {"a": [{"target": ["b"]}], "b": [{"target": ["a"]}],
                  "c": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._run(tmp, script, {"a": "거실", "b": "거실", "c": "거실"}, waves=3,
                                resume={"a": [], "b": []})
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
        self.assertNotIn("c", {e.get("speaker") for e in sim.shared_log})
        self.assertEqual([(r["location"], r["acted"]) for r in obs.rows[0] if r["agent"] == "c"], [("거실", "false")])
        self.assertEqual(engine, {"b": 60, "c": 60})
        self.assertEqual(tool, engine)

    def test_cross_zone_traveller_is_isolated_in_csv_and_tool(self):
        script = {"a": [{"target": "self", "move_to": "대기실"}, {"target": "self"}], "c": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._run(tmp, script, {"a": "거실", "c": "대기실"}, waves=4, graph=self.ZONES,
                                zone_travel_min_minutes=120, zone_travel_max_minutes=120)
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
        a1 = next(r for r in obs.rows[1] if r["agent"] == "a")
        self.assertEqual((a1["location"], a1["traveling"], a1["travel_group"], a1["co_located_with"]),
                         ("대기실", "true", "a", ""))                  # raw 위치는 목적지, 동석 없음
        self.assertEqual(engine, {"c": 180})
        self.assertEqual(tool, engine)

    def test_status_column_is_status_in_effect_during_the_wave(self):
        # 결정 2026-12-02: wave 1 턴에서 잠든 a 는 wave 1 행부터 sleep — 상태 시계가 그 턴(wave 시작 시각,
        # 10:00 → 20:00까지)부터 돌기 때문이다. wave 시작 스냅샷이었다면 wave 1 이 none 으로 남아 그 wave 의
        # 시간만큼 수면이 빠졌다(모두 잠들어 시간을 건너뛰는 wave 에서 크게 빠진다).
        script = {"a": [{"target": "self", "enter_state": "sleep"}], "b": [{"target": "self"}, {"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            graph = [{"name": "거실", "connects_to": ["방1"], "zone": "집"},
                     {"name": "방1", "connects_to": ["거실"], "zone": "집"}]
            sim, ev = self._run(tmp, script, {"a": "방1", "b": "거실"}, waves=3, graph=graph, resume={"b": []})
            obs, _, _, _ = self._tool(tmp, sim, ev)
        a = [next(r for r in obs.rows[w] if r["agent"] == "a") for w in sorted(obs.rows)]
        self.assertEqual([r["agent_status_id"] for r in a], ["none", "sleep", "sleep"])   # a 의 첫 턴은 wave 1
        b0 = next(r for r in obs.rows[0] if r["agent"] == "b")
        self.assertEqual((b0["agent_status_id"], b0["zone"], b0["day"], b0["clock"]), ("none", "집", "1", "09:00"))
        roster1 = next(e["data"] for e in ev if e["event_type"] == "wave_roster" and e["data"]["wave"] == 1)
        a_ev = next(x for x in roster1["agents"] if x["agent"] == "a")
        self.assertEqual((a_ev["agent_status_id"], a_ev["agent_status_during"]), ("none", "sleep"))

    def test_escorted_sleeping_companion_counts_as_contact_during_travel(self):
        # z(I, 수면 중)를 m 이 병원으로 안고 간다(bring_along). 이동 중 m·z 는 서로만 접촉(동행), 목적지의 c 와는
        # 도착 뒤에만. m 은 출발 전 같은 방에서 이미 노출되므로, 이동 중 동행 접촉은 travel_group 으로 확인한다.
        script = {"m": [{"target": "self", "move_to": "진료실", "bring_along": ["z"]}, {"target": "self"}],
                  "z": [{"target": "self"}], "c": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"m": "거실", "z": "거실", "c": "대기실"}, graph=self.ZONES,
                                zone_travel_min_minutes=120, zone_travel_max_minutes=120)
            sim._set_infected("z", 0, "event", at_minutes=0, start_status="I")
            sim._enter_state("z", 0, minutes=600, state="sleep")
            sim.run("m", max_waves=4, step_delay=0, starvation_waves=99, resume_wave={"m": [], "c": []})
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
        rows1 = {r["agent"]: r for r in obs.rows[1]}
        self.assertEqual((rows1["m"]["traveling"], rows1["m"]["travel_group"], rows1["m"]["co_located_with"]),
                         ("true", "m|z", "z"))
        self.assertEqual(rows1["m"]["agent_status_id"], "traveling")
        # agent_status_id 는 그 wave 동안 적용된 상태(턴 후) — z 는 wave 0 에 안겨 떠났으므로 wave 0 부터
        # traveling 이다(출발 wave 는 위치·traveling 열이 출발지·false 인 채로 남는다 — 접촉은 wave 시작 기준).
        z0 = next(r for r in obs.rows[0] if r["agent"] == "z")
        self.assertEqual((z0["agent_status_id"], z0["traveling"], z0["location"]), ("traveling", "false", "거실"))
        self.assertEqual(rows1["z"]["co_located_with"], "m")
        self.assertEqual(rows1["c"]["co_located_with"], "")            # 목적지 사람은 아직 접촉 아님
        self.assertEqual(engine, {"m": 60, "c": 180})
        self.assertEqual(tool, engine)

    def test_wave_with_all_turns_failed_keeps_the_clock_and_contact_at_zero(self):
        # LLM 전부 실패 — 실패 wave 는 침묵이 아니라 시계를 멈춘다(2026-11-02 결정). 예전엔 wave 1 이 연속 침묵
        # idle 점프 60분이 돼, 아무도 행동하지 않은 60분의 동석이 감염 판정에 들어갔다. 명단 행은 남고
        # 도구도 엔진과 같이 접촉 0분을 본다.
        class _Dead:
            def __call__(self, *a, **k):
                raise RuntimeError("LLM down")
        script = {"a": [{}], "b": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "거실", "b": "거실"}, mode="variable", tpw=0,
                                idle_minutes_schedule=[60])
            sim._llm = _Dead()
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            sim.run("a", max_waves=2, step_delay=0, resume_wave={"a": [], "b": []})
            obs, engine, tool, _ = self._tool(tmp, sim, ev, mode="variable", tpw=0)
        self.assertEqual([e for e in sim.shared_log if "speaker" in e], [])
        self.assertEqual([(w, obs.start[w], obs.end[w]) for w in obs.waves], [(0, 0, 0), (1, 0, 0)])
        self.assertEqual(sim._agent_infection.get("b", {}).get("status", "S"), "S")
        self.assertEqual(tool, engine)

    def test_variable_mode_parity(self):
        script = {"a": [{"target": ["b"], "move_to": "방1"}, {"target": ["b"], "move_to": "거실"},
                        {"target": ["b"], "move_to": "방2"}, {"target": ["d"]}],
                  "b": [{"target": ["a"]}], "d": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._run(tmp, script, {"a": "거실", "b": "방2", "d": "방2"}, waves=4,
                                mode="variable", tpw=0, durs=[5, 420, 30, 60])
            _, engine, tool, _ = self._tool(tmp, sim, ev, mode="variable", tpw=0)
        self.assertEqual(engine, {"b": 515, "d": 515})                 # w3(455~515) 방2 에서 함께
        self.assertEqual(tool, engine)

    def test_continue_run_starts_from_previous_end_location(self):
        # /continue — 같은 객체로 이어 돌리면 둘째 run 의 첫 명단 위치 = 첫 run 끝 위치, wave 번호·경과도 이어진다.
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves
        script = {"a": [{"target": "self"}, {"target": "self", "move_to": "방1"}, {"target": "self"}],
                  "b": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._run(tmp, script, {"a": "거실", "b": "방1"}, waves=2)
            fold_elapsed_and_reset_waves(sim)
            sim.run("a", max_waves=2, step_delay=0, starvation_waves=99, resume_wave={"a": [], "b": []})
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
        self.assertEqual(obs.waves, [0, 1, 2, 3])
        self.assertEqual([r["location"] for r in obs.rows[2] if r["agent"] == "a"], ["방1"])
        self.assertEqual(obs.start[2], 120)
        self.assertEqual(engine, {"b": 180})
        self.assertEqual(tool, engine)

    class _StopLLM:
        """n 번째 에이전트 호출에서 콜백(중지·중간 내보내기)을 부르는 스텁 — 그 wave 는 턴 일부만 로그에 남는다."""

        def __init__(self, at, cb):
            self.n, self.at, self.cb = 0, at, cb

        def __call__(self, messages, **kw):
            text = messages[0]["content"]
            if "시간 관찰자" in text:
                return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
            self.n += 1
            if self.n == self.at:
                self.cb()
            return json.dumps({"content": "..", "target": "self"}), "", {}

    def _stoppable(self, tmp, at, cb_kind):
        import threading
        from ABM.export.csv import render_location_csv
        sim, ev = self._sim(tmp, {k: [{}] for k in "abc"}, {"a": "거실", "b": "거실", "c": "안방"},
                            graph=self.ZONES, stop_event=threading.Event())
        snap = {}

        def cb():
            if cb_kind == "stop":
                sim._stop_event.set()
            else:                                                      # 실행 중 내보내기
                snap["csv"] = render_location_csv(list(sim.shared_log), list(ev))
                snap["exposures"] = {e["data"]["agent"]: e["data"]["elapsed_minutes"] for e in list(ev)
                                     if e["event_type"] == "infection_update"
                                     and e["data"]["cause"] == "transmission"}
        sim._llm = self._StopLLM(at, cb)
        sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
        sim.run("a", max_waves=6, step_delay=0, starvation_waves=99, resume_wave={k: [] for k in "abc"})
        return sim, ev, snap

    def test_stopped_run_drops_the_unjudged_last_wave(self):
        # QA stop.py — 7번째 턴(wave 2 의 첫 턴)에서 중지. wave 2 는 발화 행만 있고 명단·판정이 없다(재개하면
        # 다시 돈다). 도구는 그 wave 를 빼고 명단 경로를 유지해야 한다(예전: 섞인 CSV 로 보고 추론 경로 → 어긋남).
        import contextlib, io
        from ABM.tools import rebeta
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev, _ = self._stoppable(tmp, 7, "stop")
            self.assertEqual([e["wave"] for e in ev if e["event_type"] == "wave_roster"], [0, 1])
            self.assertIn(2, {e["wave"] for e in sim.shared_log if "speaker" in e})
            obs, engine, tool, _ = self._tool(tmp, sim, ev)
            sc = os.path.join(tmp, "sc.json")
            with open(sc, "w", encoding="utf-8") as fh:
                json.dump({"config": {"time_mode": "fixed", "time_per_wave": 60, "infection_model": self.MODEL}}, fh)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rebeta.main([os.path.join(tmp, "r_locations.csv"), sc, "--beta", "1e6", "--runs", "3",
                             "--out", os.path.join(tmp, "o")])
        self.assertTrue(obs.full)
        self.assertFalse(obs.mixed)
        self.assertEqual(obs.waves, [0, 1])
        self.assertEqual(obs.dropped_unjudged, [2])
        self.assertEqual(engine, {"b": 60})
        self.assertEqual(tool, engine)
        self.assertIn("판정을 하기 전에 멈춘", buf.getvalue())
        self.assertNotIn("/continue", buf.getvalue())

    def test_export_while_running_matches_engine_so_far(self):
        # 실행 중 내보내기 — wave 1 의 두 번째 턴 도중에 CSV 를 만든다. 그 시점까지의 명단 wave(0)만 계산한다.
        from ABM.tools import rebeta
        with tempfile.TemporaryDirectory() as tmp:
            _, _, snap = self._stoppable(tmp, 6, "export")
            path = os.path.join(tmp, "mid_locations.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(snap["csv"])
            obs = rebeta.load_location_csv(path)
            seeds, _, _ = rebeta.resolve_seeds(obs, None)
            res = rebeta.simulate_once(obs, rebeta.build_roster(obs), self.MODEL, 1e6, 1, seeds=seeds)
        self.assertTrue(obs.full)
        self.assertEqual(obs.waves, [0])
        # wave 1 의 턴은 병렬이라 내보낸 순간 로그에 몇 개가 실렸는지는 순서에 달렸다 — 실렸으면 제외된다.
        self.assertIn(obs.dropped_unjudged, ([], [1]))
        self.assertEqual({a: m for a, m in res.infection_minutes.items() if a != "a"}, snap["exposures"])
        self.assertEqual(snap["exposures"], {"b": 60})

    def test_non_roster_wave_before_a_roster_wave_is_still_mixed(self):
        from ABM.tools import rebeta
        hdr = ("wave,wave_start_time,wave_end_time,agent,location,is_exterior,infection_status,is_infectious,"
               "elapsed_minutes_start,elapsed_minutes_end,co_located_with,new_exposure,acted,traveling,travel_group")
        body = ["0,t0,t1,a,X,false,I,true,0,60,,false,true,,",            # 옛 run 의 wave(명단 없음)
                "1,t1,t2,a,X,false,I,true,60,120,b,false,true,false,",
                "1,t1,t2,b,X,false,S,false,60,120,a,false,false,false,"]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "m.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join([hdr, *body]) + "\n")
            obs = rebeta.load_location_csv(path)
        self.assertEqual((obs.full, obs.mixed, obs.dropped_unjudged), (False, True, []))

    def test_repeated_seeding_without_immunity(self):
        # 면역 없는 모델: a 가 회복(S)한 뒤 infect_agent 로 다시 I — 두 번 모두 시드(첫 시드만 쓰면 두 번째 경과가 사라진다).
        from ABM.tools import rebeta
        hdr = ("wave,wave_start_time,wave_end_time,agent,location,is_exterior,infection_status,is_infectious,"
               "elapsed_minutes_start,elapsed_minutes_end,co_located_with,new_exposure,acted,traveling,travel_group")
        st = {0: "I", 1: "S", 2: "I", 3: "I"}
        body = [f"{w},t,t,a,X,false,{st[w]},{str(st[w] == 'I').lower()},{w * 60},{w * 60 + 60},b,"
                f"{str(w in (0, 2)).lower()},true,false," for w in range(4)]
        body += [f"{w},t,t,b,X,false,S,false,{w * 60},{w * 60 + 60},a,false,false,false," for w in range(4)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join([hdr, *body]) + "\n")
            obs = rebeta.load_location_csv(path)
            seeds, _, _ = rebeta.resolve_seeds(obs, None)
            model = {**self.MODEL, "immune_after_recovery": False}
            res = rebeta.simulate_once(obs, rebeta.build_roster(obs), model, 0.0, 1, seeds=seeds, record=True)
        self.assertEqual([(s.agent, s.wave, s.start_status) for s in seeds], [("a", 0, "I"), ("a", 2, "I")])
        got = {r["wave"]: r["sim_status"] for r in res.waves if r["agent"] == "a"}
        self.assertEqual(got, {0: "I", 1: "S", 2: "I", 3: "I"})

    def test_events_feed_covers_every_run_in_the_log(self):
        # /events 는 /logs(sim_obj.shared_log)와 같은 범위 — /continue 로 이어 붙인 run 들, /load 로 불러온 run.
        from backend.api.simulation.runtime import feeds
        from backend.api.simulation.state import _sim

        class _DB:
            def get_run_events(self, run_id, types=None):
                return [{"run": run_id, "types": types, "event_type": "time_jump"},
                        {"run": run_id, "types": types, "event_type": "wave_roster"}]

        class _Obj:
            _db, _sim_id, _export_run_ids = _DB(), "r2", ["r1", "r2"]

        legacy = _Obj()
        legacy._export_run_ids = []
        before = _sim.get("sim_obj")
        try:
            _sim["sim_obj"] = _Obj()
            got = feeds.get_sim_events("wave_roster,time_jump")
            _sim["sim_obj"] = legacy
            got_legacy = feeds.get_sim_events("")
        finally:
            _sim["sim_obj"] = before
        self.assertEqual([g["run"] for g in got], ["r1", "r1", "r2", "r2"])
        self.assertEqual(got[0]["types"], ["wave_roster", "time_jump"])
        # 목록이 없으면 현재 run 만(예전 동작). 타입을 안 주면 wave_roster 는 빠진다(마크다운 등 전체 조회).
        self.assertEqual([(g["run"], g["event_type"]) for g in got_legacy], [("r2", "time_jump")])

    def test_engine_tracks_export_run_ids(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        with tempfile.TemporaryDirectory() as tmp:
            a = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
            with_id = Simulation(a, [], tmp, llm=_ScriptedLLM({"a": [{}]}), sim_id="run-1")
            without = Simulation(a, [], tmp, llm=_ScriptedLLM({"a": [{}]}))
        self.assertEqual(with_id._export_run_ids, ["run-1"])
        self.assertEqual(without._export_run_ids, [])
        for path, needle in (("backend/api/simulation/runtime/lifecycle.py", "run_ids.append(run_sim_id)"),
                             ("backend/api/simulation/runtime/load.py", "sim_obj._export_run_ids = [run_id]")):
            self.assertIn(needle, (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8"))

    @unittest.skipUnless(__import__("shutil").which("node"), "node 필요")
    def test_python_and_js_render_identical_roster_csv(self):
        import subprocess
        from ABM.export.csv import render_location_csv
        log = [  # wave 0 은 명단 없는 옛 wave(구형식 행), wave 1·2 는 명단
            {"speaker": "a", "wave": 0, "time_str": "t0", "location": "거실", "is_exterior": False,
             "infection_status": "I", "elapsed_minutes": 0},
            {"speaker": "b", "wave": 0, "time_str": "t0", "location": "거실", "is_exterior": False,
             "infection_status": "S", "elapsed_minutes": 0},
            {"speaker": "a", "wave": 1, "time_str": "t1", "location": "거실", "is_exterior": False,
             "infection_status": "I", "elapsed_minutes": 60},
            {"speaker": "x", "wave": 2, "time_str": "t2", "location": "길", "is_exterior": True,
             "infection_status": "S", "elapsed_minutes": 120},   # 명단에 없는 발화자(방어 경로)
        ]
        agents1 = [
            {"agent": "a", "location": "거실", "zone": "집", "is_exterior": False, "status": "I",
             "traveling": False, "agent_status_id": "none", "agent_status_during": "none"},
            # wave 시작 스냅샷(agent_status_id)은 CSV 에 쓰지 않는다 — 그 wave 에 적용된 상태(during)만.
            {"agent": "b", "location": "거실", "zone": "집", "is_exterior": False, "status": "E",
             "traveling": False, "agent_status_id": "none", "agent_status_during": "online_class"},
            {"agent": "f", "location": "", "is_exterior": False, "status": "S", "traveling": False},
            {"agent": "m", "location": "진료실", "is_exterior": False, "status": "S", "traveling": True,
             "travel_group": ["z", "m"]},
            {"agent": "z", "location": "진료실", "is_exterior": False, "status": "I", "traveling": True,
             "travel_group": ["m", "z"]},
            {"agent": "s", "location": "진료실", "is_exterior": False, "status": "S", "traveling": True},
            {"agent": "o", "location": "길", "is_exterior": True, "status": "S", "traveling": False},
            {"agent": "q", "location": "안방, \"끝\"", "is_exterior": False, "status": "R", "traveling": False},
        ]
        agents2 = [{"agent": "f", "location": "", "is_exterior": False, "status": "S", "traveling": False},
                   {"agent": "g", "location": "", "is_exterior": False, "status": "S", "traveling": False}]
        events = [
            {"event_type": "time_jump", "wave": 0, "data": {"end_time_str": "t1", "end_elapsed_minutes": 60}},
            {"event_type": "wave_roster", "wave": 1, "data": {
                "wave": 1, "start_elapsed_minutes": 60, "end_elapsed_minutes": 120,
                "start_time_str": "t1", "end_time_str": "t2", "start_day": 2, "start_clock": "00:30",
                "agents": agents1}},
            {"event_type": "wave_roster", "wave": 2, "data": {
                "wave": 2, "start_elapsed_minutes": 120, "end_elapsed_minutes": 120,
                "start_time_str": "t2", "end_time_str": "t2", "agents": agents2}},
            {"event_type": "infection_update", "wave": 1, "data": {"agent": "f", "cause": "transmission"}},
            {"event_type": "infection_update", "wave": 0, "data": {"agent": "a", "cause": "event"}},
            {"event_type": "infection_update", "wave": 1, "data": {"agent": "b", "cause": "progression"}},
            {"event_type": "move_intent", "wave": 1, "data": {}},
        ]
        py = render_location_csv(log, events)
        legacy_only = render_location_csv(log, [e for e in events if e["event_type"] != "wave_roster"])
        root = Path(__file__).resolve().parent.parent.as_uri()   # file:// — Windows 경로(C:\…)는 Node ESM 이 거부
        script = (
            f"const m = await import({json.dumps(root + '/frontend/js/sim/export/csv.js')});"
            "let s=''; process.stdin.setEncoding('utf8'); process.stdin.on('data', c => s += c); process.stdin.on('end', () => {"
            " const {log, events, legacy} = JSON.parse(s);"
            " process.stdout.write(m.buildLocationCsv(log, events) + '=====' + m.buildLocationCsv(log, legacy)); });"
        )
        payload = {"log": log, "events": events,
                   "legacy": [e for e in events if e["event_type"] != "wave_roster"]}
        proc = subprocess.run(["node", "--input-type=module", "-e", script],
                              input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                              capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        js, js_legacy = proc.stdout.decode("utf-8").split("=====")
        self.assertEqual(js, py)
        self.assertEqual(js_legacy, legacy_only)
        rows = _csv_rows(py)
        by = {(r[0], r[3]): dict(zip(rows[0], r)) for r in rows[1:]}
        self.assertEqual(rows[0][-8:], ["acted", "traveling", "travel_group", "agent_status_id",
                                        "zone", "day", "clock", "exposure_cause"])
        self.assertEqual(len(_csv_rows(legacy_only)[0]), 17)
        self.assertEqual(by[("0", "b")]["agent_status_id"], "")
        self.assertEqual([by[("1", "a")][k] for k in ("zone", "day", "clock")], ["집", "2", "00:30"])
        self.assertEqual([by[("1", "o")][k] for k in ("zone", "day", "clock")], ["", "2", "00:30"])  # 구역 없음
        self.assertEqual([by[("0", "a")][k] for k in ("zone", "day", "clock")], ["", "", ""])        # 구형식 행
        self.assertEqual(by[("0", "a")]["exposure_cause"], "event")          # 최초 감염자 — 구형식 행에도
        self.assertEqual(by[("1", "f")]["exposure_cause"], "transmission")
        self.assertEqual(by[("1", "b")]["exposure_cause"], "")               # 자연 진행은 새 감염 아님
        legacy_by = {(r[0], r[3]): r for r in _csv_rows(legacy_only)[1:]}
        self.assertEqual(legacy_by[("0", "a")][-1], "event")
        self.assertEqual(by[("1", "a")]["agent_status_id"], "none")
        self.assertEqual(by[("1", "b")]["agent_status_id"], "online_class")
        self.assertEqual(by[("1", "f")]["agent_status_id"], "")
        self.assertEqual(by[("0", "b")]["acted"], "true")               # 구형식 wave 행
        self.assertEqual(by[("0", "b")]["traveling"], "")
        self.assertEqual(by[("1", "a")]["co_located_with"], "b|f")      # floater f 는 장소 그룹에
        self.assertEqual(by[("1", "f")]["co_located_with"], "a|b|q")    # floater 는 모든 장소 그룹
        self.assertEqual(by[("1", "m")]["co_located_with"], "z")        # 동행끼리만
        self.assertEqual(by[("1", "m")]["travel_group"], "m|z")
        self.assertEqual(by[("1", "s")]["co_located_with"], "")         # 혼자 이동
        self.assertEqual(by[("1", "o")]["co_located_with"], "")         # 외부 공간
        self.assertEqual((by[("1", "b")]["acted"], by[("1", "a")]["acted"]), ("false", "true"))
        self.assertEqual(by[("1", "f")]["new_exposure"], "true")
        self.assertEqual(by[("2", "f")]["co_located_with"], "g")        # 장소 그룹이 없으면 floater 끼리
        self.assertEqual(by[("2", "x")]["traveling"], "")               # 명단에 없는 발화자 → 구형식 행


class InitialImmunityTests(unittest.TestCase):
    """에이전트별 감염 시작 상태 — `AgentConfig.infection_start_status` "S"(기본) | "R"(처음부터 면역).

    새 실행에서만 적용(`initially_immune_agents`, headless 만 넘김). 감염 계산은 그대로 — R 은 감염되지 않고
    (S 만), 전파원이 아니며(P/I 만), 진행 대상도 아니라(E/P/I 만) immune_after_recovery 와 무관하게 끝까지 R.
    """

    MODEL = {"enabled": True, "disease_name": "감기", "beta": 1e6, "symptom_stages": [],
             "exposed_duration": {"kind": "uniform", "min_days": 0, "max_days": 0},
             "presymptomatic_duration": {"kind": "uniform", "min_days": 0, "max_days": 0},
             "infectious_duration": {"kind": "uniform", "min_days": 0.05, "max_days": 0.05}}

    def _sim(self, tmp, *, immune=("r",), model=None, keys="air", **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp,
                         llm=_ScriptedLLM({k: [{"target": "self"}] for k in keys}),
                         time_mode="fixed", time_per_wave=720,
                         agent_locations={k: "거실" for k in keys},
                         infection_model=self.MODEL if model is None else model,
                         initially_immune_agents=set(immune), **kw)
        sim._emitted = []
        sim._emit = lambda t, d: sim._emitted.append((t, d))
        return sim

    def test_immune_agent_is_never_infected_never_transmits_never_progresses(self):
        for immune_after in (True, False):
            with self.subTest(immune_after_recovery=immune_after), tempfile.TemporaryDirectory() as tmp:
                sim = self._sim(tmp, model={**self.MODEL, "immune_after_recovery": immune_after})
                entry = sim._agent_infection["r"]
                self.assertEqual((entry["status"], entry.get("initially_immune"), entry["infected_at_minutes"],
                                  entry["notify_recovery"]), ("R", True, None, False))
                sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
                for w in range(10):                      # 720분 wave × 10 — a 는 I 를 지나 회복(SEIRS 면 S)
                    sim._apply_infection_wave(w)
                self.assertEqual(sim._agent_infection["r"]["status"], "R")
                self.assertEqual(sim._agent_infection["i"]["status"] in ("E", "P", "I", "R", "S"), True)
                self.assertNotIn("r", {d["agent"] for t, d in sim._emitted if t == "infection_update"})
                self.assertIsNone(sim._build_symptom_context("r"))   # 회복 안내 등 서사 없음
                self.assertNotIn("r", {k for g in [sim._infection_wave_start(0)["status"]]
                                       for k, st in g.items() if st in ("P", "I")})

    def test_immune_agent_never_transmits_even_if_forced_into_the_only_contact(self):
        # 면역자와 S 만 같은 방 — R 은 전파원이 아니므로 아무 일도 없다(β 매우 큼).
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, keys="rs", immune=("r",))
            for w in range(5):
                sim._apply_infection_wave(w)
            self.assertEqual(sim._agent_infection["s"]["status"], "S")

    def test_ignored_when_infection_model_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp, model={**self.MODEL, "enabled": False})
        self.assertEqual(sim._agent_infection["r"]["status"], "S")
        self.assertNotIn("initially_immune", sim._agent_infection["r"])

    def test_infect_agent_event_on_immune_agent_is_ignored_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            with self.assertLogs("ABM.simulation.events", level="WARNING") as cm:
                sim._execute_event({"type": "infect_agent", "agent": "r", "wave": 0, "at_minutes": 0,
                                    "start_status": "I"})
        self.assertEqual(sim._agent_infection["r"]["status"], "R")
        self.assertTrue(any("면역" in m for m in cm.output))
        self.assertFalse([d for t, d in sim._emitted if t == "infection_update"])

    def test_start_option_is_not_reapplied_on_load_resume_or_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._sim(tmp)
            state = sim.export_agent_state()
            self.assertTrue(state["r"]["infection"]["initially_immune"])
            # /load·/resume — 새 객체(시작 옵션 없이) + 저장 상태 복원 → R + 표식 유지.
            restored = self._sim(tmp, immune=())
            restored.restore_agent_state(state)
            self.assertEqual((restored._agent_infection["r"]["status"],
                              restored._agent_infection["r"].get("initially_immune")), ("R", True))
            # 저장 상태가 S 인 실행을 불러오면(옵션 추가 전 실행 등) 지금 설정이 R 이어도 S 그대로.
            state["r"]["infection"] = {**state["r"]["infection"], "status": "S", "initially_immune": False}
            again = self._sim(tmp, immune=())
            again.restore_agent_state(state)
            self.assertEqual(again._agent_infection["r"]["status"], "S")
            # /continue — 같은 객체를 이어 쓴다(다시 적용할 지점이 없다). 진행 후에도 R.
            from backend.api.simulation.runner import fold_elapsed_and_reset_waves
            sim.completed_waves = 3
            fold_elapsed_and_reset_waves(sim)
            sim._apply_infection_wave(0)
            self.assertEqual(sim._agent_infection["r"]["status"], "R")
        for fname in ("load.py", "resume.py"):
            src = (Path(__file__).resolve().parent.parent / "backend/api/simulation/runtime" / fname).read_text(
                encoding="utf-8")
            self.assertNotIn("initially_immune_agents", src)

    def test_config_field_default_validation_and_headless_propagation(self):
        from ABM.simulation.headless import run_config
        self.assertEqual(AgentConfig(name="a", system_prompt="x").infection_start_status, "S")   # 구버전 JSON
        with self.assertRaises(ValidationError):
            AgentConfig(name="a", system_prompt="x", infection_start_status="I")
        cfg, _ = _golden_config()
        cfg = cfg.model_copy(deep=True)
        cfg.agents[1].infection_start_status = "R"
        cfg.agents[1].role_type = True                 # 역할형도 같은 옵션을 쓴다
        cfg.max_waves = 1
        seen = {}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            run_config(cfg, llm=_GoldenLLM(), log_dir=tmp,
                       on_sim_ready=lambda s: seen.update(sim=s, st={k: dict(v) for k, v in s._agent_infection.items()}))
        b = cfg.agents[1].name
        self.assertEqual((seen["st"][b]["status"], seen["st"][b].get("initially_immune")), ("R", True))
        self.assertEqual(seen["st"][cfg.agents[0].name]["status"], "S")
        self.assertEqual(SimStartConfig(**json.loads(cfg.model_dump_json())).agents[1].infection_start_status, "R")

    def test_badges_label_initial_immunity_as_immune_not_recovery(self):
        from ABM.export.labels import infection_badge
        self.assertEqual(infection_badge("R", "initial_immune")["label"], "면역")
        self.assertEqual(infection_badge("R", "recovery")["label"], "회복·면역")
        root = Path(__file__).resolve().parent.parent
        from backend.api.simulation.runner import infection_badge_snapshot   # /load·/resume 공용
        self.assertEqual(infection_badge_snapshot({"r": {"status": "R", "initially_immune": True}}),
                         {"r": {"status": "R", "cause": "initial_immune"}})
        if __import__("shutil").which("node"):                       # JS 뱃지도 같은 라벨(labels.py 미러)
            import subprocess
            js = ("const m = await import(" + json.dumps((root / "frontend/js/sim/state.js").as_uri()) + ");"
                  "process.stdout.write([m.infectionBadge('R','initial_immune').label,"
                  " m.infectionBadge('R','recovery').label].join('|'));")
            out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, timeout=60)
            self.assertEqual(out.stdout.decode("utf-8"), "면역|회복·면역", out.stderr.decode("utf-8", "replace"))
        self.assertIn("infection_start_status: a.infection_start_status === 'R' ? 'R' : 'S'",
                      (root / "frontend/js/sim/scenarios.js").read_text(encoding="utf-8"))
        control = (root / "frontend/js/sim/run/control.js").read_text(encoding="utf-8")
        # 시드는 /start 가 받아들여진 뒤(res.ok 검사 뒤)·SSE 연결 전.
        self.assertLess(control.index("if (!res.ok)"), control.index("  seedInitialImmunity();"))
        self.assertLess(control.index("  seedInitialImmunity();"), control.index("  connectSSE();\n}"))

    def test_rebeta_never_infects_initially_immune_agent(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.export.csv import render_location_csv
        from ABM.tools import rebeta
        model = {**self.MODEL, "infectious_duration": {"kind": "uniform", "min_days": 30, "max_days": 30}}
        script = {"a": [{"target": ["r"]}], "r": [{"target": ["a"]}], "s": [{"target": "self"}]}
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in script}
            sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp, llm=_ScriptedLLM(script),
                             time_mode="fixed", time_per_wave=60, agent_locations={k: "거실" for k in script},
                             infection_model=model, initially_immune_agents={"r"})
            ev = []
            sim._emit = lambda t, d: ev.append({"event_type": t, "wave": d.get("wave", 0), "data": d})
            sim._set_infected("a", 0, "event", at_minutes=0, start_status="I")
            sim.run("a", max_waves=4, step_delay=0, starvation_waves=99, resume_wave={k: [] for k in script})
            path = os.path.join(tmp, "i_locations.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(render_location_csv(sim.shared_log, ev))
            obs = rebeta.load_location_csv(path)
            seeds, _, _ = rebeta.resolve_seeds(obs, None)
            res = rebeta.simulate_once(obs, rebeta.build_roster(obs), model, 1e6, 1, seeds=seeds)
            engine = {e["data"]["agent"] for e in ev
                      if e["event_type"] == "infection_update" and e["data"]["cause"] == "transmission"}
        self.assertEqual(sim._agent_infection["r"]["status"], "R")
        self.assertEqual(engine, {"s"})
        self.assertEqual(obs.immune, {"r"})
        self.assertEqual([s.agent for s in seeds], ["a"])
        self.assertEqual(res.infected, {"a", "s"})                     # 면역자는 감염자로 세지 않는다
        self.assertEqual(obs.observed_final_infected, 2)
        self.assertEqual({r["infection_status"] for r in obs.rows[0] if r["agent"] == "r"}, {"R"})


class MarkdownInitialImmunityColumnTests(unittest.TestCase):
    """등장인물 표의 "감염 시작" 칸 — 감염 모델이 켜졌을 때만, py/js 같은 문구."""

    def test_column_only_with_infection_model_and_marks_immune(self):
        cfg, name, result = _run_golden()
        on = cfg.model_copy(deep=True)
        on.agents[1].infection_start_status = "R"
        md_on = _render_golden(on, name, result)
        off = on.model_copy(deep=True)
        off.infection_model.enabled = False
        md_off = _render_golden(off, name, result)
        self.assertIn("| 아이콘 | 이름 | ID | 초기 활성 | 감염 시작 |", md_on)
        self.assertIn("| 👩 | 나린 | `b` | ✅ | 🛡️ 면역 |", md_on)
        self.assertIn("| 🤖 | 가온 | `a` | ✅ | 감염 가능 |", md_on)
        self.assertIn("| 아이콘 | 이름 | ID | 초기 활성 |\n", md_off)
        self.assertNotIn("감염 시작", md_off)
        js = (Path(__file__).resolve().parent.parent / "frontend/js/sim/export/markdown.js").read_text(encoding="utf-8")
        for needle in ("| 아이콘 | 이름 | ID | 초기 활성 | 감염 시작 |", "' 🛡️ 면역 |'", "' 감염 가능 |'",
                       "|--------|------|----|-----------|-----------|"):
            self.assertIn(needle, js)


class EventDayRangeTests(unittest.TestCase):
    """이벤트 활성 일차 범위(`from_day`/`until_day`, N일차 = 시각 표시의 "N일차", 양끝 포함, 비면 무제한)."""

    def _sim(self, tmp, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
        sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp,
                         llm=_ScriptedLLM({"a": [{"target": "self"}]}),
                         time_mode="fixed", time_per_wave=720, sim_start_time="09:00", **kw)
        fired = []
        real = sim._execute_event
        sim._execute_event = lambda e: (fired.append((e.get("wave"), e.get("message"))), real(e))[1]
        sim._emit = lambda *a, **k: None
        return sim, fired

    def test_occurrence_search_respects_the_day_range(self):
        from ABM.simulation.runner import _beat_occurrence_after, sim_day_number
        start = 9 * 60                                                   # 1일차 09:00
        self.assertEqual(_beat_occurrence_after(480, None, -1, start, 0), 1440 + 480 - start)   # 2일차 08:00
        self.assertEqual(_beat_occurrence_after(480, None, -1, start, 0, 3, None), 2 * 1440 + 480 - start)
        self.assertIsNone(_beat_occurrence_after(480, None, 2 * 1440, start, 0, None, 2))
        far = _beat_occurrence_after(480, None, -1, start, 0, 30, None)  # 16일 창 밖의 시작도 찾는다
        self.assertEqual(sim_day_number(start + far), 30)
        self.assertEqual(sim_day_number(start), 1)

    def test_scheduled_event_fires_only_inside_the_range(self):
        ev = {"type": "system_message", "message": "출근", "at_time": "10:00", "from_day": 2, "until_day": 2}
        with tempfile.TemporaryDirectory() as tmp:
            sim, fired = self._sim(tmp)
            sim.run("a", max_waves=6, step_delay=0, starvation_waves=99, events=[ev])
        # 12시간 wave: w2=2일차 09:00, w3=2일차 21:00(10:00 도래 반영) — 1·3일차는 건너뛴다.
        self.assertEqual(fired, [(3, "출근")])

    def test_scheduled_event_is_not_fired_late_into_a_day_outside_the_range(self):
        # QA late.py — fixed 60분 wave, 05:50 시작: 1일차 23:55 도래가 2일차 00:50 wave 에 반영된다. until_day=1 이면
        # 발동하지 않아야 한다(도래가 아니라 실제 발동 시각의 일차). 같은 날 안에 반영되면 발동한다.
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        def go(tpw, start, at, waves):
            with tempfile.TemporaryDirectory() as tmp:
                sim = Simulation({"a": Agent("a", "너는 a다.", tmp, token_limit=4096)},
                                 [{"role": "user", "content": "x"}], tmp,
                                 llm=_ScriptedLLM({"a": [{"target": "self"}]}),
                                 time_mode="fixed", time_per_wave=tpw, sim_start_time=start)
                fired = []
                real = sim._execute_event
                sim._execute_event = lambda e: (fired.append(e.get("at_minutes")), real(e))[1]
                sim._emit = lambda *a, **k: None
                sim.run("a", max_waves=waves, step_delay=0, starvation_waves=999,
                        events=[{"type": "system_message", "message": "m", "at_time": at, "until_day": 1}])
                return fired
        self.assertEqual(go(60, "05:50", "23:55", 22), [])
        self.assertEqual(go(5, "23:30", "23:50", 10), [20])

    def test_wave_event_is_skipped_outside_the_range(self):
        evs = [{"type": "system_message", "message": "too-early", "wave": 2, "from_day": 3},
               {"type": "system_message", "message": "too-late", "wave": 4, "until_day": 2},
               {"type": "system_message", "message": "ok", "wave": 3, "from_day": 2, "until_day": 2},
               {"type": "system_message", "message": "legacy", "wave": 1}]
        with tempfile.TemporaryDirectory() as tmp:
            sim, fired = self._sim(tmp)
            sim.run("a", max_waves=6, step_delay=0, starvation_waves=99, events=evs)
        self.assertEqual([m for _, m in fired], ["legacy", "ok"])

    def test_day_numbering_is_absolute_across_continue(self):
        from backend.api.simulation.runner import fold_elapsed_and_reset_waves
        ev = {"type": "system_message", "message": "3일차", "at_time": "10:00", "from_day": 3}
        with tempfile.TemporaryDirectory() as tmp:
            sim, fired = self._sim(tmp)
            sim.run("a", max_waves=3, step_delay=0, starvation_waves=99, events=[ev])   # 1일차 09:00 ~ 2일차 09:00
            self.assertEqual(fired, [])
            fold_elapsed_and_reset_waves(sim)
            sim.run("a", max_waves=4, step_delay=0, starvation_waves=99, events=[ev],
                    resume_wave={"a": []})
        # 이어 돈 run 의 w2(누적 wave 5) = 3일차 21:00 — 3일차 10:00 도래. run 기준 wave 가 아니라 절대 일차.
        self.assertEqual(fired, [(5, "3일차")])

    def test_schema_validation_and_legacy_default(self):
        from backend.api.simulation.schemas import ScenarioEvent
        legacy = ScenarioEvent(type="system_message")
        self.assertEqual((legacy.from_day, legacy.until_day), (None, None))
        self.assertEqual(ScenarioEvent(type="system_message", from_day=2, until_day=2).until_day, 2)
        for bad in ({"from_day": 0}, {"until_day": 0}, {"from_day": 3, "until_day": 2}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                ScenarioEvent(type="system_message", **bad)
        root = Path(__file__).resolve().parent.parent
        src = (root / "frontend/js/sim/settings/events.js").read_text(encoding="utf-8")
        for needle in ('data-field="from_day"', 'data-field="until_day"', "field === 'from_day' || field === 'until_day'",
                       "value=\"${esc(ev.from_day ?? '')}\"", "trigger === 'wave' && ev.from_day > 1"):
            self.assertIn(needle, src)
        if __import__("shutil").which("node"):                       # 불러온 시나리오의 잘못된 값 정리(JS)
            import subprocess
            js = ("const m = await import(" + json.dumps((root / "frontend/js/sim/scenarios.js").as_uri()) + ");"
                  "const f = m.normalizeEventDayRange;"
                  "process.stdout.write(JSON.stringify([f({type:'x'}), f({from_day:0, until_day:'3'}),"
                  " f({from_day:5, until_day:2}), f({from_day:2.5, until_day:null})]));")
            out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, timeout=60)
            if out.returncode == 0:
                self.assertEqual(json.loads(out.stdout.decode("utf-8")), [
                    {"type": "x"}, {"from_day": None, "until_day": 3},
                    {"from_day": 5, "until_day": 5}, {"from_day": None, "until_day": None}])
            else:                                                     # scenarios.js 가 DOM 의존이면 소스로 확인
                self.assertIn("sim.events                 = (cfg.events                || []).map(normalizeEventDayRange);",
                              (root / "frontend/js/sim/scenarios.js").read_text(encoding="utf-8"))


class LocationCsvTests(unittest.TestCase):
    """`ABM/export/csv.py` — `frontend/js/sim/export/csv.js` 의 파이썬 쌍둥이.

    JS `buildLocationCsv()` 와 골든 파일로 묶지는 않지만(언어가 다르다) 규칙은
    같아야 한다: 컬럼 순서, `wave_end_time` 우선순위(time_jump → 다음 wave 시작 →
    빈 문자열), RFC 4180 이스케이프, CRLF, `String(true)` = 소문자 `"true"`.
    """

    LOG = [
        # background_log 항목 — speaker 가 없으므로 CSV 에서 빠진다 (/logs 와 같은 규칙)
        {"role": "user", "content": "[배경] 좁은 아파트"},
        {"speaker": "a", "wave": 0, "time_str": "월 09:00", "location": "안방",
         "is_exterior": False},
        {"speaker": "b", "wave": 0, "time_str": "월 09:00", "location": "부엌",
         "is_exterior": False},
        {"speaker": "a", "wave": 1, "time_str": "월 09:30", "location": "현관",
         "is_exterior": True},
    ]

    def _render(self, log=None, events=None):
        from ABM.export.csv import render_location_csv
        return render_location_csv(self.LOG if log is None else log, events)

    def test_header_and_rows(self):
        rows = _csv_rows(self._render())
        self.assertEqual(rows[0], ["wave", "wave_start_time", "wave_end_time",
                                   "agent", "location", "is_exterior",
                                   "infection_status", "is_infectious",
                                   "elapsed_minutes_start", "elapsed_minutes_end",
                                   "co_located_with", "new_exposure", "agent_status_id",
                                   "zone", "day", "clock", "exposure_cause"])
        self.assertEqual(len(rows), 4)                      # 헤더 + 발화 3개 (배경 제외)
        # 기존 6개 컬럼은 그대로(회귀) — 감염·경과분 필드가 없는 로그라 새 컬럼은 빈 값/false.
        self.assertEqual(rows[1], ["0", "월 09:00", "월 09:30", "a", "안방", "false",
                                   "", "", "", "", "", "false", "", "", "", "", ""])
        self.assertEqual(rows[2], ["0", "월 09:00", "월 09:30", "b", "부엌", "false",
                                   "", "", "", "", "", "false", "", "", "", "", ""])
        # 마지막 wave 는 time_jump 가 없으면 종료 시각을 알 수 없다 → 빈칸
        self.assertEqual(rows[3], ["1", "월 09:30", "", "a", "현관", "true",
                                   "", "", "", "", "", "false", "", "", "", "", ""])

    def test_crlf_line_endings_including_the_last_line(self):
        text = self._render()
        self.assertTrue(text.endswith("\r\n"))
        self.assertEqual(text.count("\r\n"), 4)
        self.assertNotIn("\n\n", text)
        # 홀로 선 LF 가 없어야 한다 (JS 쪽과 같은 바이트)
        self.assertEqual(text.count("\n"), text.count("\r\n"))

    def test_is_exterior_is_lowercase_like_js_string_true(self):
        """파이썬 `str(True)` = "True" 를 그대로 쓰면 JS 출력과 갈린다."""
        text = self._render()
        rows = _csv_rows(text)
        self.assertEqual([r[5] for r in rows[1:]], ["false", "false", "true"])   # is_exterior
        self.assertEqual({r[11] for r in rows[1:]}, {"false"})                   # new_exposure
        self.assertNotIn("True", text)
        self.assertNotIn("False", text)

    def test_time_jump_fills_the_last_wave(self):
        events = [
            {"wave": 1, "event_type": "time_jump", "timestamp": 2,
             "data": {"end_time_str": "월 11:00"}},
        ]
        rows = _csv_rows(self._render(events=events))
        self.assertEqual(rows[3][2], "월 11:00")            # 폴백으로는 못 채우던 칸
        self.assertEqual(rows[1][2], "월 09:30")            # wave 0 은 폴백 그대로

    def test_time_jump_wins_over_the_next_wave_fallback(self):
        events = [{"wave": 0, "event_type": "time_jump", "timestamp": 1,
                   "data": {"end_time_str": "월 09:29"}}]
        self.assertEqual(_csv_rows(self._render(events=events))[1][2], "월 09:29")

    def test_later_time_jump_for_the_same_wave_wins(self):
        """한 wave 에 이벤트가 두 번 실린 경우(재개 등) 나중 값이 최신이다."""
        events = [{"wave": 1, "event_type": "time_jump", "data": {"end_time_str": "옛값"}},
                  {"wave": 1, "event_type": "time_jump", "data": {"end_time_str": "새값"}}]
        self.assertEqual(_csv_rows(self._render(events=events))[3][2], "새값")

    def test_other_event_types_are_ignored(self):
        """JS 는 서버가 `types=time_jump` 로 걸러준 배열을 받지만 여기선 전체를 받는다."""
        events = [
            {"wave": 1, "event_type": "agent_move",
             "data": {"end_time_str": "이건 시간점프가 아니다"}},
            {"wave": 1, "event_type": "time_jump", "data": {"end_time_str": ""}},   # 빈 값
            {"wave": 1, "event_type": "time_jump", "data": {}},                     # 필드 없음
            {"wave": 1, "event_type": "time_jump", "data": None},                   # data 없음
            {"wave": 1, "event_type": "time_jump", "data": {"end_time_str": 7}},    # 문자열 아님
            None,                                                                   # 쓰레기
        ]
        self.assertEqual(_csv_rows(self._render(events=events))[3][2], "")

    def test_legacy_log_without_location_columns(self):
        """컬럼 추가 이전 run 의 로그 — 행을 버리지 않고 빈 값으로 남긴다."""
        rows = _csv_rows(self._render(log=[
            {"speaker": "a", "wave": 0},
            {"speaker": "b", "wave": 0, "location": None, "is_exterior": None,
             "time_str": None},
        ]))
        self.assertEqual(rows[1], ["0", "", "", "a", "", "", "", "", "", "", "", "false", "", "", "", "", ""])
        self.assertEqual(rows[2], ["0", "", "", "b", "", "", "", "", "", "", "", "false", "", "", "", "", ""])

    def test_missing_wave_defaults_to_zero(self):
        rows = _csv_rows(self._render(log=[{"speaker": "a"}]))
        self.assertEqual(rows[1][0], "0")

    def test_wave_start_time_scans_every_entry_of_the_wave(self):
        """앞쪽 항목에 time_str 이 없어도 같은 wave 의 뒷 항목에서 찾아낸다."""
        rows = _csv_rows(self._render(log=[
            {"speaker": "a", "wave": 0},
            {"speaker": "b", "wave": 0, "time_str": "월 09:00"},
        ]))
        self.assertEqual([r[1] for r in rows[1:]], ["월 09:00", "월 09:00"])

    def test_rfc4180_escaping(self):
        rows = _csv_rows(self._render(log=[
            {"speaker": '가온, "본명"', "wave": 0, "time_str": "월 09:00",
             "location": "거실\n(창가)", "is_exterior": False},
        ]))
        self.assertEqual(rows[1][3], '가온, "본명"')
        self.assertEqual(rows[1][4], "거실\n(창가)")
        raw = self._render(log=[{"speaker": 'a"b', "wave": 0, "location": "x,y"}])
        self.assertIn('"a""b"', raw)
        self.assertIn('"x,y"', raw)

    def test_sort_is_stable_within_a_wave(self):
        rows = _csv_rows(self._render(log=[
            {"speaker": "late", "wave": 2},
            {"speaker": "b", "wave": 0},
            {"speaker": "a", "wave": 0},
        ]))
        self.assertEqual([r[3] for r in rows[1:]], ["b", "a", "late"])

    def test_empty_and_none_input(self):
        from ABM.export.csv import render_location_csv
        header = ("wave,wave_start_time,wave_end_time,agent,location,is_exterior,"
                  "infection_status,is_infectious,elapsed_minutes_start,elapsed_minutes_end,"
                  "co_located_with,new_exposure,agent_status_id,zone,day,clock,exposure_cause\r\n")
        self.assertEqual(render_location_csv([], []), header)
        self.assertEqual(render_location_csv(None), header)

    def test_no_db_run_still_produces_a_csv(self):
        """`--no-db` 실행 경로 — `RunResult` 는 DB 없이도 로그/이벤트를 담고 있다.

        CSV 를 DB 조회로 만들었다면 여기서 빈 문서가 나왔을 것이다.
        """
        from ABM.export.csv import render_location_csv
        _, _, result = _run_golden()                        # db=None
        rows = _csv_rows(render_location_csv(result.shared_log, result.events))
        turns = [e for e in result.shared_log if "speaker" in e]
        # 명단 형식(엔진 wave_roster) — wave 마다 활성 에이전트 전원 1행, 턴을 받은 행은 acted=true.
        rosters = [e for e in result.events if e["event_type"] == "wave_roster"]
        self.assertEqual(len(rows) - 1, sum(len(e["data"]["agents"]) for e in rosters))
        self.assertEqual(rows[0][-8:], ["acted", "traveling", "travel_group", "agent_status_id",
                                        "zone", "day", "clock", "exposure_cause"])
        self.assertEqual({r[-5] for r in rows[1:]}, {"none"})
        self.assertTrue(all(r[-3] == "1" and re.fullmatch(r"\d\d:\d\d", r[-2]) for r in rows[1:]))  # day·clock
        self.assertEqual(sum(r[12] == "true" for r in rows[1:]), len(turns))
        self.assertEqual(len(turns), 5)
        # 엔진이 실어준 위치 컬럼이 실제로 채워진다. `location` 은 그 wave 의 이동이
        # 적용되기 **전** 값이라(turn.py `_apply_turn_result`) 마지막에 현관으로 나간
        # 턴도 실내 위치로 기록된다 — 접촉이 일어난 장소가 그쪽이기 때문.
        self.assertTrue(all(r[4] for r in rows[1:]))
        self.assertTrue(all(r[5] in ("true", "false") for r in rows[1:]))
        self.assertTrue(all(r[1] for r in rows[1:]))        # wave_start_time
        # wave 오름차순
        waves = [int(r[0]) for r in rows[1:]]
        self.assertEqual(waves, sorted(waves))


class CliFormatTests(unittest.TestCase):
    """`--format {md,csv}` 배선 (ABM/cli.py) — 확장자·렌더러 분기."""

    def _args(self, argv):
        from ABM.cli import build_parser
        return build_parser().parse_args(argv)

    def test_format_defaults_to_md(self):
        self.assertEqual(self._args(["run", "s.json"]).format, "md")
        self.assertEqual(self._args(["export", "--run-id", "x"]).format, "md")

    def test_unknown_format_is_rejected(self):
        with self.assertRaises(SystemExit):
            self._args(["run", "s.json", "--format", "pdf"])

    def test_csv_skips_markdown_toggle_validation(self):
        """토글은 마크다운 전용 — csv 에서는 알 수 없는 값이어도 오류가 아니다."""
        import io
        from contextlib import redirect_stderr
        from ABM.cli import ConfigError, _resolve_format
        err = io.StringIO()
        with redirect_stderr(err):
            fmt, ext, include = _resolve_format(
                self._args(["export", "--run-id", "x", "--format", "csv",
                            "--include", "없는토글"]))
        self.assertEqual((fmt, ext, include), ("csv", ".csv", None))
        self.assertIn("무시", err.getvalue())
        # md 는 그대로 검증한다
        with self.assertRaises(ConfigError):
            _resolve_format(self._args(["export", "--run-id", "x", "--include", "없는토글"]))

    def test_write_output_keeps_crlf_byte_for_byte(self):
        """Windows 텍스트 모드가 CSV 의 ``\\r\\n`` 을 ``\\r\\r\\n`` 으로 부풀리면 안 된다."""
        import io
        from contextlib import redirect_stdout
        from ABM.cli import _write_output
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.csv")
            _write_output("a\r\nb\r\n", path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"a\r\nb\r\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            _write_output("a\r\nb\r\n", "-")      # StringIO 엔 reconfigure 가 없다
        self.assertEqual(buf.getvalue(), "a\r\nb\r\n")

    def _run_cli(self, extra_argv, outdir):
        """LLM 없이 `cmd_run` 을 태운다 — 골든 실행 결과를 그대로 돌려주는 가짜 러너."""
        import signal
        import ABM.cli as cli
        import ABM.simulation.headless as headless
        from backend.api.simulation.runtime import llm_config

        _, _, result = _run_golden()

        class _NoRuntime:
            def __enter__(self): return self
            def __exit__(self, *a): return False

        originals = {
            (cli, "LLMRuntime"):            _NoRuntime,
            (headless, "run_config"):       lambda cfg, **kw: result,
            (llm_config, "_make_llm"):      lambda *a, **k: "LLM",
            (llm_config, "_make_agent_llm_map"): lambda c: {},
        }
        saved = {k: getattr(k[0], k[1]) for k in originals}
        prev_sigint = signal.getsignal(signal.SIGINT)
        try:
            for (mod, name), value in originals.items():
                setattr(mod, name, value)
            argv = ["run", str(_FIXTURES / "golden_scenario.json"),
                    "--no-db", "--quiet", "--outdir", outdir] + extra_argv
            code = cli.cmd_run(self._args(argv))
        finally:
            for (mod, name), value in saved.items():
                setattr(mod, name, value)
            signal.signal(signal.SIGINT, prev_sigint)
        return code, result

    def test_run_writes_csv_with_the_csv_extension(self):
        from ABM.cli import EXIT_OK
        from ABM.export.csv import render_location_csv
        with tempfile.TemporaryDirectory() as tmp:
            code, result = self._run_cli(["--format", "csv"], tmp)
            files = os.listdir(tmp)
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].endswith(".csv"), files[0])
            with open(os.path.join(tmp, files[0]), encoding="utf-8", newline="") as f:
                text = f.read()
        self.assertEqual(text, render_location_csv(result.shared_log, result.events))
        # CRLF 가 파일에 그대로 살아 있어야 한다 (\r\r\n 이 되면 안 된다)
        self.assertNotIn("\r\r\n", text)

    def test_run_defaults_to_md_extension(self):
        from ABM.cli import EXIT_OK
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = self._run_cli([], tmp)
            files = os.listdir(tmp)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".md"), files[0])

    def test_repeat_runs_use_the_format_extension(self):
        from ABM.cli import EXIT_OK
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = self._run_cli(["--format", "csv", "-n", "3"], tmp)
            files = sorted(os.listdir(tmp))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(len(files), 3)
        self.assertTrue(all(f.endswith(".csv") for f in files), files)
        self.assertTrue(all("_run" in f for f in files), files)

    def test_export_format_csv_from_the_db(self):
        """`export --run-id --format csv` 가 실행 직후 렌더와 같은 CSV 를 만드는지."""
        import ABM.cli as cli
        from ABM.db import SimDB
        from ABM.export.csv import render_location_csv

        # SimDB 커넥션이 스레드 로컬로 열린 채 남아 Windows 에서 파일을 못 지운다.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "simulation.db"))
            cfg, name = _golden_config()
            db.create_run("run-csv", None, name, cfg.model_dump_json())
            _, _, result = _run_golden(db=db, sim_id="run-csv")
            db.finish_run("run-csv", "done", result.completed_waves, len(result.shared_log))
            direct = render_location_csv(result.shared_log, result.events)

            outdir = os.path.join(tmp, "out")
            os.makedirs(outdir)
            orig_log_dir = os.environ.get("ABM_LOG_DIR")
            os.environ["ABM_LOG_DIR"] = tmp
            try:
                import importlib
                import ABM.config
                importlib.reload(ABM.config)
                code = cli.cmd_export(self._args(
                    ["export", "--run-id", "run-csv", "--format", "csv", "-o", outdir]))
                files = os.listdir(outdir)
                with open(os.path.join(outdir, files[0]), encoding="utf-8", newline="") as f:
                    text = f.read()
            finally:
                if orig_log_dir is None:
                    os.environ.pop("ABM_LOG_DIR", None)
                else:
                    os.environ["ABM_LOG_DIR"] = orig_log_dir
                import importlib
                import ABM.config
                importlib.reload(ABM.config)

        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".csv"), files[0])
        # DB 재조회 경로와 메모리 경로가 같은 문서를 만든다
        self.assertEqual(text, direct)


class StartEndpointDelegationTests(unittest.TestCase):
    """`/start` 가 `run_config` 로 위임한 뒤에도 GUI 계약이 그대로인지.

    lifecycle 리팩터의 회귀 방어선이다. 조립 자체는 `run_config` 가 하지만
    **SSE 큐 · stop_event · run row · `_sim` 전역 채우기 · finalize_run** 은
    여전히 lifecycle 의 책임이고, 하나라도 빠지면 브라우저에서 실행이 조용히
    죽거나(피드 없음) 이력이 안 남는다.
    """

    def test_start_wires_queue_db_globals_and_finalize(self):
        from backend.api.simulation.runtime import lifecycle
        from backend.api.simulation.state import _sim
        import ABM.db
        import ABM.simulation.headless as headless

        cfg = _sim_cfg(max_waves=1)
        captured = {}
        created_runs = []
        finalized = []

        class _FakeDB:
            def __init__(self, path):
                created_runs.append(("db", path))

            def create_run(self, run_id, scenario_id, scenario_name, config_json,
                           start_wave=0):
                created_runs.append((run_id, scenario_id, scenario_name, config_json))

        class _FakeSim:
            agents = {"a": object()}
            background_log = [{"role": "user", "content": "[배경] 테스트 배경"}]
            shared_log = []
            edges = []

        def _fake_run_config(config, **kw):
            captured.update(kw)
            captured["cfg"] = config
            kw["on_sim_ready"](_FakeSim())
            return headless.RunResult(
                run_id="r", shared_log=[], events=[], edges=[],
                end_reason="max_waves", completed_waves=1, total_turns=0,
            )

        patches = {
            (lifecycle, "_make_llm"):           lambda *a, **k: "LLM",
            (lifecycle, "_make_agent_llm_map"): lambda c: {"a": "LLM2"},
            (lifecycle, "finalize_run"):        lambda *a, **k: finalized.append((a, k)),
            (ABM.db, "SimDB"):                  _FakeDB,
            (headless, "run_config"):           _fake_run_config,
        }
        originals = {k: getattr(k[0], k[1]) for k in patches}
        prev_status = _sim["status"]
        _sim["status"] = "idle"
        try:
            for (mod, name), value in patches.items():
                setattr(mod, name, value)
            lifecycle.start_simulation(cfg)
            _sim["thread"].join(timeout=10)
        finally:
            for (mod, name), value in originals.items():
                setattr(mod, name, value)
            _sim["status"] = prev_status

        # 1) SSE 큐와 stop_event 가 엔진까지 전달됐다 (없으면 피드가 죽는다)
        self.assertIs(captured["event_queue"], _sim["event_queue"])
        self.assertIs(captured["stop_event"], _sim["stop_event"])
        # 2) DB/run id/로그 디렉토리
        from ABM.config import LOG_DIR
        self.assertEqual(captured["log_dir"], LOG_DIR)
        self.assertIsInstance(captured["db"], _FakeDB)
        self.assertTrue(captured["sim_id"])
        # 3) run row 가 config 스냅샷과 함께 만들어졌다
        run_rows = [r for r in created_runs if r[0] != "db"]
        self.assertEqual(len(run_rows), 1)
        self.assertEqual(run_rows[0][0], captured["sim_id"])
        self.assertEqual(json.loads(run_rows[0][3])["start_agent"], "a")
        # 4) LLM 오버라이드 맵이 전달됐다
        self.assertEqual(captured["agent_llm"], {"a": "LLM2"})
        # 5) `_sim` 전역이 run() 시작 전에 채워졌다 (/status·/logs·컨텍스트 조회용)
        self.assertIsInstance(_sim["sim_obj"], _FakeSim)
        self.assertEqual(_sim["scenario_id"], cfg.scenario_id)
        self.assertEqual(json.loads(_sim["config_json"])["start_agent"], "a")
        # 6) finalize_run 이 정확히 한 번, 오류 없이 불렸다
        self.assertEqual(len(finalized), 1)
        self.assertNotIn("error", finalized[0][1])

    def test_start_reports_assembly_failure_through_finalize_run(self):
        """조립 단계에서 터져도 finalize_run(error=) 로 UI 에 전달돼야 한다."""
        from backend.api.simulation.runtime import lifecycle
        from backend.api.simulation.state import _sim
        import ABM.simulation.headless as headless

        finalized = []
        boom = RuntimeError("서버 없음")

        def _explode(config, **kw):
            raise boom

        originals = {
            "_make_llm":           lifecycle._make_llm,
            "_make_agent_llm_map": lifecycle._make_agent_llm_map,
            "finalize_run":        lifecycle.finalize_run,
        }
        import ABM.db
        orig_run_config = headless.run_config
        orig_db = ABM.db.SimDB
        prev_status = _sim["status"]
        _sim["status"] = "idle"
        try:
            lifecycle._make_llm           = lambda *a, **k: "LLM"
            lifecycle._make_agent_llm_map = lambda c: {}
            lifecycle.finalize_run        = lambda *a, **k: finalized.append((a, k))
            ABM.db.SimDB                  = lambda path: type(
                "D", (), {"create_run": lambda *a, **k: None})()
            headless.run_config           = _explode
            lifecycle.start_simulation(_sim_cfg(max_waves=1))
            _sim["thread"].join(timeout=10)
        finally:
            for name, value in originals.items():
                setattr(lifecycle, name, value)
            headless.run_config = orig_run_config
            ABM.db.SimDB = orig_db
            _sim["status"] = prev_status

        self.assertEqual(len(finalized), 1)
        self.assertIs(finalized[0][1].get("error"), boom)


class HeadlessSimulationArgumentTests(unittest.TestCase):
    """`run_config` 가 Simulation 에 넘기는 인자 목록 고정.

    lifecycle 인라인 코드에서 옮겨오며 하나라도 빠지면 GUI 가 조용히 회귀한다
    (감염 모델이 꺼지거나, zone 입구가 사라지거나, 시계가 안 흐르거나…).
    """

    def _capture(self, cfg):
        import ABM.simulation as sim_pkg
        from ABM.simulation.headless import run_config

        captured = {}

        class _Recorder:
            def __init__(self, agents, background_log, log_dir, **kw):
                captured["positional"] = (agents, background_log, log_dir)
                captured.update(kw)
                self.agents = agents
                self.background_log = background_log
                self.shared_log = []
                self.edges = []
                self.completed_waves = 0

            def _emit(self, t, d):
                pass

            def run(self, start_agent, **kw):
                captured["run_kwargs"] = kw
                captured["run_start_agent"] = start_agent

        orig = sim_pkg.Simulation
        try:
            sim_pkg.Simulation = _Recorder
            with tempfile.TemporaryDirectory() as tmp:
                run_config(cfg, llm="LLM", agent_llm={"a": "L2"}, log_dir=tmp,
                           sim_id="sid")
        finally:
            sim_pkg.Simulation = orig
        return captured

    def test_every_engine_knob_is_forwarded(self):
        cfg, _ = _golden_config()
        cap = self._capture(cfg)

        self.assertEqual(cap["sim_id"], "sid")
        self.assertEqual(cap["agent_llm"], {"a": "L2"})
        self.assertEqual(cap["name_aliases"], {"가온": "a", "나린": "b"})
        self.assertEqual(cap["agent_locations"], {"a": "거실", "b": "거실"})
        self.assertEqual(cap["agent_visuals"]["a"], "회색 후드티를 입은 사람")
        self.assertTrue(cap["system_agent"]["enabled"])
        self.assertEqual(cap["sim_start_time"], "09:00")
        self.assertEqual(cap["sim_start_weekday"], "mon")
        self.assertEqual(cap["time_per_wave"], 30)
        self.assertEqual(cap["time_mode"], "fixed")
        self.assertEqual(len(cap["time_categories"]), 4)
        self.assertEqual(cap["idle_minutes_schedule"], [60, 120, 180])
        self.assertTrue(cap["infection_model"]["enabled"])
        self.assertEqual(cap["infection_model"]["disease_name"], "감기")
        self.assertEqual(cap["llm_max_tokens"], 2048)
        self.assertTrue(cap["lang_fix_enabled"])
        self.assertEqual(cap["lang_fix_retries"], 2)
        # 위치 그래프는 dict 로 평탄화되며 zone/입구 플래그까지 실려야 한다
        node = {n["name"]: n for n in cap["location_graph"]}
        self.assertEqual(set(node["거실"]), {"name", "connects_to", "is_exterior",
                                             "zone", "is_zone_entry"})
        self.assertTrue(node["현관"]["is_exterior"])
        # sim.run 인자
        self.assertEqual(cap["run_start_agent"], "a")
        self.assertEqual(cap["run_kwargs"]["max_waves"], 5)
        self.assertEqual(cap["run_kwargs"]["starvation_waves"], 3)
        self.assertNotIn("max_silence_waves", cap["run_kwargs"])
        self.assertIsNone(cap["run_kwargs"]["target_duration_minutes"])
        self.assertEqual(len(cap["run_kwargs"]["events"]), 1)
        self.assertEqual(cap["run_kwargs"]["events"][0]["type"], "infect_agent")

    def test_initial_active_and_zone_entry_survive(self):
        cfg, _ = _golden_config()
        data = cfg.model_dump()
        data["agents"][1]["initial_active"] = False
        data["location_graph"][2].update({"zone": "창고구역", "is_zone_entry": True})
        cap = self._capture(SimStartConfig(**data))
        self.assertEqual(cap["initial_agents"], ["a"])
        node = {n["name"]: n for n in cap["location_graph"]}
        self.assertEqual(node["창고"]["zone"], "창고구역")
        self.assertTrue(node["창고"]["is_zone_entry"])

    def test_all_active_agents_pass_none_so_the_engine_defaults(self):
        cfg, _ = _golden_config()
        self.assertIsNone(self._capture(cfg)["initial_agents"])

    def test_relationships_are_forwarded_per_agent(self):
        # 관계 지도는 location/groups/visuals 와 같은 방식으로 key 별로 뽑혀 전달된다.
        # 여기서 빠지면 GUI /start 만 관계 블록 없이 조용히 돌아간다(CLI 는 정상).
        cfg, _ = _golden_config()
        self.assertEqual(self._capture(cfg)["agent_relationships"], {"a": {}, "b": {}})

        data = cfg.model_dump()
        data["agents"][0]["relationships"] = {"b": "아내"}
        cap = self._capture(SimStartConfig(**data))
        self.assertEqual(cap["agent_relationships"], {"a": {"b": "아내"}, "b": {}})


class ChatAgentRelationshipsTests(unittest.TestCase):
    """관계 지도가 채팅 에이전트 테이블에서 왕복 보존되는가.

    시뮬레이션 -> 채팅 -> 시뮬레이션 왕복에서 groups 는 살아 돌아오는데
    relationships 만 경고 없이 {} 로 유실되던 회귀를 막는다.
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmpdir.name) / "memory.db"
        conn = get_db()
        init_tables(conn)
        migrate_db(conn)
        conn.close()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmpdir.cleanup()

    def _create(self, **kwargs):
        return agents_api.create_agent(AgentCreate(name="김봉남", **kwargs))

    def test_relationships_survive_create_and_get(self):
        created = self._create(relationships={"채민경": "아내", "김미경": "딸"})
        self.assertEqual(created["relationships"], {"채민경": "아내", "김미경": "딸"})
        # 새 커넥션으로 다시 읽어도(= DB 에 실제로 저장됐는가) 같아야 한다.
        self.assertEqual(agents_api.get_agent(created["id"])["relationships"],
                         {"채민경": "아내", "김미경": "딸"})

    def test_relationships_default_to_empty_map(self):
        created = self._create()
        self.assertEqual(created["relationships"], {})
        self.assertEqual(agents_api.list_agents()[0]["relationships"], {})

    def test_partial_update_preserves_relationships(self):
        created = self._create(relationships={"채민경": "아내"})
        # 이름만 고치는 부분 업데이트가 관계 지도를 지우면 안 된다.
        updated = agents_api.update_agent(created["id"], AgentUpdate(name="김봉남2"))
        self.assertEqual(updated["relationships"], {"채민경": "아내"})

    def test_explicit_null_does_not_reset_relationships(self):
        # groups 등 다른 보존 전용 필드와 동일하게, 명시적 null 은 "건드리지 않음"이다.
        created = self._create(relationships={"채민경": "아내"})
        updated = agents_api.update_agent(
            created["id"], AgentUpdate(**{"relationships": None, "name": "김봉남2"}))
        self.assertEqual(updated["relationships"], {"채민경": "아내"})

    def test_update_can_replace_and_clear_relationships(self):
        created = self._create(relationships={"채민경": "아내"})
        updated = agents_api.update_agent(
            created["id"], AgentUpdate(relationships={"김미경": "딸"}))
        self.assertEqual(updated["relationships"], {"김미경": "딸"})
        cleared = agents_api.update_agent(created["id"], AgentUpdate(relationships={}))
        self.assertEqual(cleared["relationships"], {})

    def test_legacy_row_without_relationships_reads_as_empty_map(self):
        # 마이그레이션으로 컬럼만 생긴 구 row 는 값이 NULL 이다 — json.loads(None) 방어.
        created = self._create(relationships={"채민경": "아내"})
        conn = get_db()
        conn.execute("UPDATE agents SET relationships=NULL WHERE id=?", (created["id"],))
        conn.commit()
        conn.close()
        self.assertEqual(agents_api.get_agent(created["id"])["relationships"], {})

    def test_corrupt_relationships_value_reads_as_empty_map(self):
        created = self._create()
        conn = get_db()
        for bad in ("not json", '["배열은 관계지도가 아니다"]'):
            conn.execute("UPDATE agents SET relationships=? WHERE id=?", (bad, created["id"]))
            conn.commit()
            self.assertEqual(agents_api.get_agent(created["id"])["relationships"], {})
        conn.close()

    def test_migration_adds_relationships_column_to_legacy_agents_table(self):
        conn = get_db()
        conn.execute("DROP TABLE agents")
        # relationships 컬럼이 없던 구 스키마 재현.
        conn.execute("""
            CREATE TABLE agents (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                system_prompt TEXT NOT NULL DEFAULT '',
                icon TEXT NOT NULL DEFAULT '🤖',
                model TEXT, temperature REAL NOT NULL DEFAULT 0.7,
                max_tokens INTEGER NOT NULL DEFAULT 1024,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO agents (id, name, created_at, updated_at) VALUES (?,?,?,?)",
            ("old-1", "구버전", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
        conn.commit()

        migrate_db(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(agents)").fetchall()]
        conn.close()

        self.assertIn("relationships", cols)
        self.assertEqual(agents_api.get_agent("old-1")["relationships"], {})
        # 마이그레이션 후에도 새 에이전트 생성(INSERT 컬럼 목록)이 동작해야 한다.
        self.assertEqual(self._create(relationships={"a": "친구"})["relationships"],
                         {"a": "친구"})


class MalformedJsonResponseTests(unittest.TestCase):
    """약한 모델이 한 응답에 JSON 객체를 여러 개 배치로 내는 경우 (ABM/parser.py).

    실전 사례: gemma4 에이전트가 강한 디렉터(gpt-5.6)의 "구체적으로 여러 단계
    처리하라" 압박에, 여러 턴 분량을 각각 ```json 펜스로 감싸 한 응답에 이어붙였다.
    옛 파서는 json.loads() 가 "Extra data" 로 터지자 **원본 블롭 전체를 clean_content
    로 덤프**해 shared_log·피드·메모리에 날 JSON 이 새고, target 을 self 로 강제하고,
    turn_error 도 안 냈다(완전 무성 실패).
    """

    _MULTI = (
        "```json\n"
        '{"content": "먼저 이것부터.", "action_note": "메일을 연다", '
        '"target": "self", "move_to": null, "update_appearance": null}\n'
        "```\n\n"
        "```json\n"
        '{"content": "다음은 이거.", "action_note": "답장을 쓴다", '
        '"target": "self", "move_to": "창고", "update_appearance": null}\n'
        "```\n"
    )

    def test_first_object_is_recovered_from_a_multi_object_blob(self):
        from ABM.parser import parse_json_response
        content, meta, targets, parsed = parse_json_response(self._MULTI)
        self.assertEqual(content, "먼저 이것부터.")
        self.assertEqual(targets, ["self"])
        self.assertEqual(meta["action_note"], "메일을 연다")
        self.assertIsInstance(parsed, dict)

    def test_extras_come_from_the_first_object_only(self):
        from ABM.parser import parse_json_extras
        # 첫 객체의 move_to 는 null → None. 두 번째의 "창고" 를 주워오면 안 된다.
        self.assertEqual(parse_json_extras(self._MULTI),
                         {"move_to": None, "bring_along": None,
                          "update_appearance": None, "enter_state": None,
                          "phone_message": None})

    def test_plain_and_fenced_single_objects_still_parse(self):
        from ABM.parser import parse_json_response
        plain  = '{"content": "안녕", "target": "a"}'
        fenced = '```json\n{"content": "안녕", "target": "a"}\n```'
        for raw in (plain, fenced):
            content, _, targets, parsed = parse_json_response(raw)
            self.assertEqual(content, "안녕")
            self.assertEqual(targets, ["a"])
            self.assertIsNotNone(parsed)

    def test_prose_before_the_object_is_tolerated(self):
        from ABM.parser import parse_json_response
        content, _, _, parsed = parse_json_response(
            '네, 알겠습니다:\n{"content": "감사합니다", "target": "self"}'
        )
        self.assertEqual(content, "감사합니다")
        self.assertIsNotNone(parsed)

    def test_no_json_object_at_all_is_a_parse_failure(self):
        from ABM.parser import parse_json_response, parse_json_extras
        content, meta, targets, parsed = parse_json_response("죄송합니다, 잘 모르겠어요.")
        self.assertIsNone(parsed)          # ← 호출부가 턴 실패로 취급하는 신호
        self.assertEqual(content, "")      # 원본을 대사로 흘리지 않는다
        self.assertEqual(targets, ["self"])
        self.assertEqual(parse_json_extras("그냥 텍스트"), {})

    def _run_one_turn(self, raw_reply):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys_text:
                return json.dumps({"category": "normal_scene", "reason": "t"}), "", {}
            return raw_reply, "", {}

        events: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
            sim = Simulation(
                agents, [{"role": "user", "content": "[배경] 테스트"}], tmp, llm=llm,
            )
            sim._emit = lambda t, d: events.append((t, d))
            sim.run("a", max_waves=1, step_delay=0.0)
        return sim, agents["a"], events

    def test_multi_object_reply_recovers_the_first_object_without_leaking_raw(self):
        sim, agent, events = self._run_one_turn(self._MULTI)
        kinds = [t for t, _ in events]
        self.assertIn("turn_complete", kinds)
        self.assertNotIn("turn_error", kinds)
        # shared_log 에는 정제된 첫 대사만 — 원본 블롭도, ```json 도 없다.
        entry = next(e for e in sim.shared_log if e.get("speaker") == "a")
        self.assertEqual(entry["content"], "먼저 이것부터.")
        # 메모리도 정규화된 단일 객체 — 다음 턴 프롬프트가 오염되지 않는다.
        self.assertEqual(len(agent.memory), 1)
        stored = json.loads(agent.memory[0]["content"])
        self.assertEqual(stored["content"], "먼저 이것부터.")
        self.assertNotIn("```", agent.memory[0]["content"])

    def test_unparseable_reply_surfaces_turn_error_and_rolls_back(self):
        sim, agent, events = self._run_one_turn("죄송합니다, 지금은 잘 모르겠어요.")
        kinds = [t for t, _ in events]
        self.assertIn("turn_error", kinds)
        self.assertNotIn("turn_complete", kinds)
        self.assertEqual([e for e in sim.shared_log if e.get("speaker") == "a"], [])
        self.assertEqual(agent.memory, [])   # incoming 롤백

    def test_output_contract_tells_the_model_to_emit_exactly_one_object(self):
        from ABM.prompt_contract import build_output_contract
        text = build_output_contract(["a"], [{"name": "emotion", "default": "neutral"}])
        self.assertIn("정확히 하나", text)

    def test_all_replies_unparseable_terminates_with_no_progress(self):
        """옛 early_stop 이 암묵적으로 하던 '전부 실패하면 max_waves 까지 두들기지
        말고 멈춘다'를 no_progress 백스톱이 대체한다."""
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "시간 관찰자" in sys_text:
                return json.dumps({"category": "normal_scene"}), "", {}
            return "미안, 지금은 응답 못 해.", "", {}   # 매 턴 파싱 실패

        events: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agents = {"a": Agent("a", "너는 a다.", tmp, token_limit=4096)}
            sim = Simulation(agents, [{"role": "user", "content": "[배경] t"}], tmp, llm=llm)
            sim._emit = lambda t, d: events.append((t, d))
            # max_waves=100 이지만 백스톱(연속 6 dead wave)에서 훨씬 일찍 멈춘다.
            sim.run("a", max_waves=100, step_delay=0.0, starvation_waves=3)

        end = next(d for t, d in events if t == "simulation_end")
        self.assertEqual(end["end_reason"], "no_progress")
        self.assertLess(sim.completed_waves, 20)


class TurnLocationLoggingTests(unittest.TestCase):
    """턴 로그의 위치 이력 (감염병 접촉 분석용 CSV 내보내기의 데이터 원천).

    핵심 불변식: 기록되는 `location` 은 그 wave 의 이동이 적용되기 **전** 스냅샷
    이어야 한다 — 이동은 wave 안 모든 턴이 끝난 뒤 runner 가 적용하므로, 그 값이
    바로 그 에이전트가 그 wave 동안 실제로 있던(=접촉이 일어난) 장소다. 이동
    **후** 값을 남기면 '이미 떠난 장소'가 접촉 시점 위치로 둔갑한다.
    """

    GRAPH = [
        {"name": "매장", "connects_to": ["창고", "동네"]},
        {"name": "창고", "connects_to": ["매장"]},
        # 외부 공간 — 동석해도 서로 못 보는 곳. 접촉으로 오판하면 안 되므로
        # is_exterior 를 로그에 같이 남긴다.
        {"name": "동네", "connects_to": ["매장"], "is_exterior": True},
    ]

    def _run_one_wave(self, tmp, *, db=None, sim_id=None):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM({
                # a 는 말하면서 같은 턴에 창고로 떠난다.
                "a": [{"content": "먼저 갈게.", "target": "self", "move_to": "창고"}],
                "b": [{"content": "음.",       "target": "self"}],
            }),
            agent_locations={"a": "매장", "b": "동네"},
            location_graph=self.GRAPH,
            db=db, sim_id=sim_id,
        )
        sim._emit = lambda t, d: None
        # 둘 다 wave 0 에 투입 — 한 wave 에 두 에이전트의 턴 로그를 얻기 위함.
        sim.run("a", max_waves=1, step_delay=0.0, resume_wave={"a": [], "b": []})
        return sim

    @staticmethod
    def _entry(log, speaker):
        return next(e for e in reversed(log)
                    if e.get("speaker") == speaker)

    def test_shared_log_records_pre_move_location_and_is_exterior(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._run_one_wave(tmp)

            a = self._entry(sim.shared_log, "a")
            # a 는 이 wave 동안 매장에 있었고, 이동은 턴이 끝난 뒤 적용됐다.
            self.assertEqual(sim._agent_location["a"], "창고")
            self.assertEqual(a["location"], "매장")
            self.assertIs(a["is_exterior"], False)

            b = self._entry(sim.shared_log, "b")
            self.assertEqual(b["location"], "동네")
            self.assertIs(b["is_exterior"], True)

    def test_engine_persists_location_to_db_log(self):
        from ABM.db import SimDB

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            try:
                db.create_run("r1", "scn", "시나리오", "{}")
                self._run_one_wave(tmp, db=db, sim_id="r1")

                rows = {r["speaker"]: r for r in db.get_run_log("r1")}
                self.assertEqual(rows["a"]["location"], "매장")
                self.assertIs(rows["a"]["is_exterior"], False)
                self.assertEqual(rows["b"]["location"], "동네")
                self.assertIs(rows["b"]["is_exterior"], True)
            finally:
                conn = getattr(db._local, "conn", None)
                if conn is not None:
                    conn.close()

    def test_log_turn_round_trip_and_backward_compatible_default(self):
        from ABM.db import SimDB

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            try:
                db.create_run("r1", "scn", "시나리오", "{}")
                db.log_turn("r1", 0, 0, "a", "안녕", "", {"emotion": "기쁨"}, ["b"],
                            time_str="09:00", location="매장", is_exterior=False)
                db.log_turn("r1", 0, 1, "b", "그래", "", {}, [],
                            time_str="09:00", location="동네", is_exterior=True)
                # location/is_exterior 를 안 넘기는 기존 호출부(하위 호환) — 깨지지 않고
                # 그 행은 NULL 로 남는다.
                db.log_turn("r1", 1, 2, "a", "옛 로그", "", {}, [])

                rows = db.get_run_log("r1")
                self.assertEqual([r["location"] for r in rows], ["매장", "동네", None])
                self.assertEqual([r["is_exterior"] for r in rows], [False, True, None])
                # 기존 필드는 그대로 살아있어야 한다.
                self.assertEqual(rows[0]["meta"], {"emotion": "기쁨"})
                self.assertEqual(rows[0]["targets"], ["b"])
                self.assertEqual(rows[0]["time_str"], "09:00")
            finally:
                conn = getattr(db._local, "conn", None)
                if conn is not None:
                    conn.close()

    def test_legacy_db_without_location_columns_is_migrated(self):
        from ABM.db import SimDB

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "old.db")
            # 컬럼 추가 이전 스키마의 DB를 손으로 만든다.
            legacy = sqlite3.connect(path)
            legacy.execute("""
                CREATE TABLE simulation_log (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id       TEXT    NOT NULL,
                    wave         INTEGER NOT NULL DEFAULT 0,
                    turn         INTEGER NOT NULL DEFAULT 0,
                    speaker      TEXT    NOT NULL,
                    content      TEXT    NOT NULL,
                    action_note  TEXT    NOT NULL DEFAULT '',
                    meta_json    TEXT    NOT NULL DEFAULT '{}',
                    targets_json TEXT    NOT NULL DEFAULT '[]',
                    timestamp    REAL    NOT NULL
                )
            """)
            legacy.execute(
                "INSERT INTO simulation_log (run_id, speaker, content, timestamp) VALUES (?,?,?,?)",
                ("r1", "a", "옛 발화", 0.0),
            )
            legacy.commit()
            legacy.close()

            db = SimDB(path)
            try:
                cols = {r[1] for r in db._conn().execute(
                    "PRAGMA table_info(simulation_log)").fetchall()}
                self.assertIn("location", cols)
                self.assertIn("is_exterior", cols)

                # 옛 행은 백필하지 않는다 — NULL 로 조회되는 게 정상.
                old = db.get_run_log("r1")[0]
                self.assertIsNone(old["location"])
                self.assertIsNone(old["is_exterior"])

                # 마이그레이션 후에도 새 INSERT(컬럼 목록)가 동작해야 한다.
                db.log_turn("r1", 0, 0, "b", "새 발화", "", {}, [], location="창고",
                            is_exterior=False)
                self.assertEqual(db.get_run_log("r1")[1]["location"], "창고")
            finally:
                conn = getattr(db._local, "conn", None)
                if conn is not None:
                    conn.close()


class SimulationAssemblyParityTests(unittest.TestCase):
    """`Simulation(...)` 을 직접 조립하는 세 경로가 config 필드를 함께 받는지 검사.

    `/start` 는 `ABM/simulation/headless.py::run_config` 를 타지만, `/load` 와
    `/resume` 은 `backend/api/simulation/runtime/load.py` · `resume.py` 가
    **각자 따로** `Simulation(...)` 을 조립한다. 새 설정 필드를 headless 에만
    넣고 두 파일을 빠뜨리면 되살린 실행만 조용히 엔진 기본값으로 돌아가는데,
    이 버그를 실제로 세 번 반복해서 냈다(`time_estimation_mode`,
    `perception_mode` 등). 런타임 테스트로는 잘 안 잡혀서 구조로 고정한다.

    규칙: headless 의 `Simulation(...)` 키워드 중 **값 표현식이 `cfg` 를
    참조하는 것**(= 시나리오 설정에서 온 값)은 load.py 와 resume.py 의
    `Simulation(...)` 에도 반드시 키워드로 존재해야 한다.
    """

    # 정당한 예외가 생기면 여기에 필드명과 사유를 함께 남길 것.
    _EXEMPT: dict[str, str] = {
        # 시작 옵션(처음부터 면역) — 새 실행에서만 적용한다. /load·/resume 은 저장된 감염 상태
        # (initially_immune 표식 포함)를 restore_agent_state 로 되살리므로 일부러 넘기지 않는다.
        "initially_immune_agents": "새 실행 전용 시작 옵션 — 재개 경로는 저장 상태를 쓴다",
    }

    _HEADLESS = Path(__file__).resolve().parents[1] / "ABM" / "simulation" / "headless.py"
    _RUNTIME  = Path(__file__).resolve().parents[1] / "backend" / "api" / "simulation" / "runtime"

    @staticmethod
    def _sim_call_keywords(path: Path) -> dict[str, ast.keyword]:
        """파일 안 `Simulation(...)` 호출의 키워드 인자 맵."""
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: dict[str, ast.keyword] = {}
        calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Simulation":
                calls += 1
                for kw in node.keywords:
                    if kw.arg:
                        found[kw.arg] = kw
        assert calls == 1, f"{path.name}: expected exactly 1 Simulation(...) call, found {calls}"
        return found

    @classmethod
    def _cfg_derived_fields(cls) -> set[str]:
        """headless 의 Simulation 키워드 중 값이 `cfg` 에서 오는 것들."""
        out = set()
        for name, kw in cls._sim_call_keywords(cls._HEADLESS).items():
            mentions_cfg = any(
                isinstance(n, ast.Name) and n.id == "cfg" for n in ast.walk(kw.value)
            )
            if mentions_cfg and name not in cls._EXEMPT:
                out.add(name)
        return out

    def test_cfg_derived_fields_are_wired_into_load_and_resume(self):
        expected = self._cfg_derived_fields()
        # 회귀 방지 하한 — 컴프리헨션이 깨져 빈 집합이 되면 테스트가 통과해 버린다.
        self.assertGreaterEqual(len(expected), 10)
        # 이번에 추가한 필드가 실제로 감지 대상에 들어오는지 못박아 둔다.
        self.assertIn("perception_mode", expected)
        self.assertIn("time_estimation_mode", expected)

        for fname in ("load.py", "resume.py"):
            with self.subTest(file=fname):
                actual_kw = self._sim_call_keywords(self._RUNTIME / fname)
                missing = sorted(expected - set(actual_kw))
                # 키워드가 있어도 값이 cfg를 참조하지 않으면(예: 상수를 하드코딩)
                # 실제로는 배선이 안 된 것과 같다 — 그 시나리오의 설정값이 무시된다.
                constant = sorted(
                    name for name in expected & set(actual_kw)
                    if not any(
                        isinstance(n, ast.Name) and n.id == "cfg"
                        for n in ast.walk(actual_kw[name].value)
                    )
                )
                self.assertEqual(
                    (missing, constant), ([], []),
                    f"backend/api/simulation/runtime/{fname} 의 Simulation(...) 이 "
                    f"config 필드 {missing} 를 아예 안 넘기거나(missing), {constant} 를 "
                    f"cfg 참조 없는 상수로 넘긴다(constant). headless.py(/start)에만 "
                    f"제대로 넣고 여기를 빠뜨리면 /load·/resume 으로 되살린 실행만 "
                    f"조용히 엔진 기본값으로 되돌아간다.",
                )

    def test_perception_mode_survives_scenario_round_trip(self):
        """시나리오 저장(config_json) → 재파싱에서 perception_mode 가 유실되지 않는다."""
        from backend.api.simulation.scenarios import _config_json

        base = dict(
            agents=[AgentConfig(name="a", system_prompt="p")],
            background="bg",
            start_agent="a",
        )
        self.assertEqual(SimStartConfig(**base).perception_mode, "targeted")

        saved = _config_json(SimStartConfig(**base, perception_mode="spatial"))
        self.assertEqual(
            SimStartConfig(**json.loads(saved)).perception_mode, "spatial"
        )

        # 필드가 없던 구버전 config_json 은 기본값으로 안전하게 로드된다.
        legacy = json.loads(saved)
        legacy.pop("perception_mode")
        self.assertEqual(SimStartConfig(**legacy).perception_mode, "targeted")

        with self.assertRaises(ValidationError):
            SimStartConfig(**base, perception_mode="bogus")


class MemoryExtractionFailureTests(unittest.IsolatedAsyncioTestCase):
    """추출 실패(LLM 다운·응답 잘림)를 '새 정보 없음'과 구분한다.

    예전엔 둘 다 `[]` 를 반환했고 `_maybe_archive` 는 결과와 무관하게 원문을
    `archived=1` 로 바꿨다 — 장애가 나면 그 대화 구간이 이후 LLM 입력·RAG
    검색에서 영영 사라졌다(외부 평가서 #3).
    """

    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmpdir.name) / "memory.db"
        conn = get_db()
        init_tables(conn)
        migrate_db(conn)
        now = "2026-09-10T00:00:00"
        conn.execute(
            """INSERT INTO conversations
               (id, title, system_prompt, agent_id, router_mode, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            ("c1", "t", "", None, 0, now, now),
        )
        for i in range(8):
            conn.execute(
                """INSERT INTO turns (id, conversation_id, role, content, created_at)
                   VALUES (?,?,?,?,?)""",
                (f"t{i}", "c1", "user" if i % 2 == 0 else "assistant",
                 f"내용 {i}", f"2026-09-10T00:0{i}:00"),
            )
        conn.commit()
        conn.close()
        self.old_extract = _conv_helpers.async_extract_memories_from_turns

    async def asyncTearDown(self):
        _conv_helpers.async_extract_memories_from_turns = self.old_extract
        config.DB_PATH = self.old_db_path
        self.tmpdir.cleanup()

    def _counts(self):
        conn = get_db()
        active = conn.execute(
            "SELECT COUNT(*) FROM turns WHERE conversation_id='c1' AND archived=0"
        ).fetchone()[0]
        mems = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        conn.close()
        return active, mems

    async def test_extraction_failure_skips_archive_and_keeps_originals(self):
        from backend.llm.pipeline import MemoryExtractionError

        async def _boom(turns):
            raise MemoryExtractionError("LLM 서버 다운")

        _conv_helpers.async_extract_memories_from_turns = _boom
        conn = get_db()
        archived = await _conv_helpers._maybe_archive(conn, "c1", 0.9, 1000)
        conn.close()

        self.assertEqual(archived, 0)
        active, mems = self._counts()
        self.assertEqual(active, 8)   # 하나도 아카이브되지 않음
        self.assertEqual(mems, 0)

    async def test_successful_extraction_archives_and_saves_atomically(self):
        async def _ok(turns):
            return [{"type": "fact", "content": "핵심 사실", "keywords": ["사실"]}]

        _conv_helpers.async_extract_memories_from_turns = _ok
        conn = get_db()
        archived = await _conv_helpers._maybe_archive(conn, "c1", 0.9, 1000)
        conn.close()

        self.assertEqual(archived, 4)   # 8 - KEEP_RECENT_TURNS(4)
        active, mems = self._counts()
        self.assertEqual(active, 4)
        self.assertEqual(mems, 1)

    async def test_genuine_empty_result_still_archives(self):
        async def _empty(turns):
            return []

        _conv_helpers.async_extract_memories_from_turns = _empty
        conn = get_db()
        archived = await _conv_helpers._maybe_archive(conn, "c1", 0.9, 1000)
        conn.close()

        self.assertEqual(archived, 4)
        active, mems = self._counts()
        self.assertEqual(active, 4)
        self.assertEqual(mems, 0)   # 저장할 메모리는 없지만 아카이브는 진행


class MemoryExtractionPipelineTests(unittest.IsolatedAsyncioTestCase):
    """`async_extract_memories_from_turns` 자체의 성공/실패 구분."""

    async def test_llm_error_raises_not_swallowed(self):
        from backend.llm import pipeline

        async def _raise(*a, **k):
            raise RuntimeError("connection refused")

        old = pipeline.async_llm
        pipeline.async_llm = _raise
        try:
            with self.assertRaises(pipeline.MemoryExtractionError):
                await pipeline.async_extract_memories_from_turns(
                    [{"role": "user", "content": "안녕"}]
                )
        finally:
            pipeline.async_llm = old

    async def test_truncated_array_raises(self):
        from backend.llm import pipeline

        async def _truncated(*a, **k):
            return '[{"type": "fact", "content": "잘린'

        old = pipeline.async_llm
        pipeline.async_llm = _truncated
        try:
            with self.assertRaises(pipeline.MemoryExtractionError):
                await pipeline.async_extract_memories_from_turns(
                    [{"role": "user", "content": "안녕"}]
                )
        finally:
            pipeline.async_llm = old

    async def test_valid_empty_array_returns_empty_list(self):
        from backend.llm import pipeline

        async def _empty(*a, **k):
            return "새로운 정보가 없습니다. []"

        old = pipeline.async_llm
        pipeline.async_llm = _empty
        try:
            self.assertEqual(
                await pipeline.async_extract_memories_from_turns(
                    [{"role": "user", "content": "안녕"}]
                ),
                [],
            )
        finally:
            pipeline.async_llm = old


class StopStartRaceTests(unittest.TestCase):
    """`/stop` 직후 새 실행이 들어와도 이전 실행 finalizer 가 전역을 덮어쓰지
    않는다 (외부 평가서 #2).
    """

    def setUp(self):
        self._snap = dict(sim_runtime._sim)

    def tearDown(self):
        sim_runtime._sim.clear()
        sim_runtime._sim.update(self._snap)

    def test_finalize_run_skips_globals_when_another_run_owns_the_slot(self):
        import queue as _q
        from backend.api.simulation.runner import finalize_run

        class _Sim:
            shared_log = [{"speaker": "old"}]
            edges = []
            agents = {}
            active_agents = set()
            completed_waves = 3
            _pending_wave = {}

        sim_runtime._sim["status"]     = "running"
        sim_runtime._sim["run_sim_id"] = "new-run"
        sim_runtime._sim["shared_log"] = [{"speaker": "new"}]

        ev = threading.Event()
        ev.set()   # 이전 실행은 중지로 끝났다
        finalize_run(None, "old-run", ev, _Sim(), _q.Queue())

        # 새 실행의 전역이 그대로여야 한다
        self.assertEqual(sim_runtime._sim["status"], "running")
        self.assertEqual(sim_runtime._sim["shared_log"], [{"speaker": "new"}])

    def test_finalize_run_writes_globals_when_it_still_owns_the_slot(self):
        import queue as _q
        from backend.api.simulation.runner import finalize_run

        class _Sim:
            shared_log = [{"speaker": "mine"}]
            edges = []
            agents = {}
            active_agents = set()
            completed_waves = 1
            _pending_wave = {}

        sim_runtime._sim["status"]     = "stopping"
        sim_runtime._sim["run_sim_id"] = "my-run"
        sim_runtime._sim["shared_log"] = []

        ev = threading.Event()
        ev.set()
        finalize_run(None, "my-run", ev, _Sim(), _q.Queue())

        self.assertEqual(sim_runtime._sim["status"], "stopped")
        self.assertEqual(sim_runtime._sim["shared_log"], [{"speaker": "mine"}])

    def test_stop_transitions_running_to_stopping_and_joins_worker(self):
        from backend.api.simulation.runtime import lifecycle

        started = threading.Event()
        release = threading.Event()
        observed = {}

        def _worker():
            started.set()
            release.wait(2)
            # 워커가 빠져나오며 상태를 확정한다 (finalize_run 흉내)
            with sim_runtime._sim_lock:
                observed["status_seen_by_worker"] = sim_runtime._sim["status"]
                sim_runtime._sim["status"] = "stopped"

        t = threading.Thread(target=_worker, daemon=True)
        stop_ev = threading.Event()
        sim_runtime._sim["status"]     = "running"
        sim_runtime._sim["stop_event"] = stop_ev
        sim_runtime._sim["thread"]     = t
        t.start()
        started.wait(1)

        release.set()
        resp = lifecycle.stop_simulation()

        self.assertTrue(stop_ev.is_set())
        self.assertEqual(observed["status_seen_by_worker"], "stopping")
        self.assertEqual(resp["status"], "stopped")
        self.assertFalse(t.is_alive())

    def test_stop_on_finished_run_does_not_wedge_state(self):
        from backend.api.simulation.runtime import lifecycle

        sim_runtime._sim["status"]     = "done"
        sim_runtime._sim["stop_event"] = threading.Event()
        sim_runtime._sim["thread"]     = None

        resp = lifecycle.stop_simulation()
        self.assertEqual(sim_runtime._sim["status"], "done")
        self.assertEqual(resp["status"], "done")

    def test_busy_states_reject_new_start(self):
        from fastapi import HTTPException
        from backend.api.simulation.runtime import lifecycle

        for busy in ("running", "stopping", "loading"):
            sim_runtime._sim["status"] = busy
            with self.assertRaises(HTTPException) as cm:
                lifecycle.start_simulation(_sim_cfg(max_waves=1))
            self.assertEqual(cm.exception.status_code, 409)


class AgentMemoryTimeTaggingTests(unittest.TestCase):
    """`add_to_memory`가 elapsed_minutes를 새기고, `build_messages`가 LLM에는
    role/content만 내보낸다 (2026-09 기억 시스템 재설계 — 층 1).
    """

    def _agent(self, tmp, token_limit=4096):
        from ABM.agent import Agent
        return Agent("a", "너는 a다.", tmp, token_limit=token_limit)

    def test_elapsed_minutes_does_not_leak_into_llm_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(tmp)
            agent.add_to_memory({"role": "user", "content": "안녕"}, elapsed_minutes=123)

            msgs = agent.build_messages([], [])
            mem_msgs = [m for m in msgs if m.get("content") == "안녕"]
            self.assertEqual(len(mem_msgs), 1)
            self.assertEqual(set(mem_msgs[0].keys()), {"role", "content"})
            # 내부 표현에는 남아 있다 — 압축이 "언제였는지" 알아야 하므로.
            self.assertEqual(agent.memory[-1]["elapsed_minutes"], 123)

    def test_add_to_memory_without_elapsed_minutes_omits_the_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(tmp)
            agent.add_to_memory({"role": "assistant", "content": "x"})
            self.assertNotIn("elapsed_minutes", agent.memory[-1])

    def test_memory_block_override_takes_precedence_over_cached_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(tmp)
            agent._memory_block = "옛 캐시"
            msgs = agent.build_messages([], [], memory_block="새 블록")
            contents = [m.get("content") for m in msgs]
            self.assertIn("새 블록", contents)
            self.assertNotIn("옛 캐시", contents)

    def test_memory_block_falls_back_to_cached_field_when_omitted(self):
        # 인터뷰 경로(턴 루프 밖, 한 번 세팅해 재사용)가 기대하는 동작 —
        # memory_block 인자를 안 주면 self._memory_block을 그대로 쓴다.
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._agent(tmp)
            agent._memory_block = "옛 캐시"
            msgs = agent.build_messages([], [])
            self.assertIn("옛 캐시", [m.get("content") for m in msgs])


class MemoryCompressorRecencyTests(unittest.TestCase):
    """`build_memory_block()`의 "방금"/"며칠 전, 어렴풋한 기억" recency 버킷.

    같은 사건이라도 "지금"(now_elapsed)이 얼마나 지났느냐에 따라 라벨이
    달라져야 한다 — 이게 이번 재개설계의 핵심("압축 시점에 굳는 게 아니라
    매번 다시 렌더링되는 시간 거리").
    """

    def _db(self, tmp):
        from ABM.db import SimDB
        return SimDB(os.path.join(tmp, "sim.db"))

    def test_episode_moves_from_recent_to_distant_as_time_passes(self):
        from ABM.memory_compressor import build_memory_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_episodes("s1", "a", [{"event": "축구 골을 넣었다", "importance": 3}],
                               wave=5, elapsed_minutes=100)

            just_after = build_memory_block("s1", "a", db, now_elapsed=100)
            self.assertIn("방금 있었던 일", just_after)
            self.assertIn("축구 골을 넣었다", just_after)
            self.assertNotIn("며칠 전", just_after)

            three_days_later = build_memory_block("s1", "a", db, now_elapsed=100 + 3 * 1440)
            self.assertIn("며칠 전, 어렴풋한 기억", three_days_later)
            self.assertIn("축구 골을 넣었다", three_days_later)
            self.assertNotIn("방금 있었던 일", three_days_later)

    def test_distant_bucket_caps_by_importance_and_reports_omitted_count(self):
        from ABM.memory_compressor import build_memory_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            trivial = [{"event": f"사소한 일 {i}", "importance": 1} for i in range(5)]
            important = [{"event": "중요한 일", "importance": 5}]
            db.upsert_episodes("s1", "a", trivial + important, wave=1, elapsed_minutes=0)

            block = build_memory_block("s1", "a", db, now_elapsed=5 * 1440)
            self.assertIn("중요한 일", block)          # 중요도 높은 건 뭉뚱그림에서 살아남는다
            self.assertIn("3건은 가물가물하다", block)  # 6개 중 상위 3개만 보이고 나머지 3개는 생략

    def test_no_structured_memory_yet_returns_none(self):
        from ABM.memory_compressor import build_memory_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            self.assertIsNone(build_memory_block("s1", "a", db, now_elapsed=0))

    def test_bucket_episodes_uncapped_shows_everything_for_interview(self):
        # 인터뷰(backend/api/simulation/interview.py)는 회고가 목적이라 오래된
        # 사건도 개수 제한 없이 전부 보여준다 — cap=False.
        from ABM.memory_compressor import bucket_episodes
        eps = [{"event": f"일 {i}", "importance": 1, "elapsed_minutes": 0} for i in range(10)]
        recent, distant, omitted = bucket_episodes(eps, now_elapsed=10 * 1440, cap=False)
        self.assertEqual(recent, [])
        self.assertEqual(len(distant), 10)
        self.assertEqual(omitted, 0)

    def test_legacy_episodes_without_elapsed_minutes_are_treated_as_distant(self):
        # 이 기능 이전에 압축된 옛 행은 elapsed_minutes가 NULL — "예전"으로
        # 안전하게 취급한다(못 보게 하는 대신 뭉뚱그려서라도 보여준다).
        from ABM.memory_compressor import bucket_episodes
        eps = [{"event": "옛날 일", "importance": 3, "elapsed_minutes": None}]
        recent, distant, omitted = bucket_episodes(eps, now_elapsed=0)
        self.assertEqual(recent, [])
        self.assertEqual(len(distant), 1)


class MemoryFactCapTests(unittest.TestCase):
    """`semantic_memory`(사실)는 episodes와 달리 표시 상한이 아예 없었다.

    장기 시뮬레이션에서 압축 사이클이 쌓일수록 "■ 알고 있는 사실:" 목록이
    끝없이 자라 `[나의 기억 요약]`이 무한정 커지고, 그만큼 실제 대화(agent.memory)
    가 들어갈 자리가 줄어든다 — 심하면 trim_to_token_limit이 대화 원문을 전부
    비워도 사실 목록 하나만으로 token_limit을 넘겨 LLM 호출이 실패할 수 있었다.
    """

    def _db(self, tmp):
        from ABM.db import SimDB
        return SimDB(os.path.join(tmp, "sim.db"))

    def _facts(self, n):
        return [{"fact": f"사실 {i}", "confidence": 1.0 - i * 0.01} for i in range(n)]

    def test_build_memory_block_caps_facts_and_keeps_highest_confidence(self):
        from ABM.memory_compressor import build_memory_block, _FACT_SHOW_MAX
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            for f in self._facts(_FACT_SHOW_MAX + 5):
                db.upsert_facts("s1", "a", [f], wave=0, elapsed_minutes=0)
            block = build_memory_block("s1", "a", db, now_elapsed=0)

        self.assertIn("사실 0", block)                    # 확신 가장 높은 것 유지
        self.assertNotIn(f"사실 {_FACT_SHOW_MAX + 4}", block)  # 확신 가장 낮은 것은 생략
        self.assertIn("5건은 생략", block)

    def test_fact_count_within_cap_shows_everything_without_omission_note(self):
        from ABM.memory_compressor import build_memory_block, _FACT_SHOW_MAX
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            for f in self._facts(_FACT_SHOW_MAX):
                db.upsert_facts("s1", "a", [f], wave=0, elapsed_minutes=0)
            block = build_memory_block("s1", "a", db, now_elapsed=0)

        self.assertIn(f"사실 {_FACT_SHOW_MAX - 1}", block)
        self.assertNotIn("생략", block)

    def test_compression_recap_also_caps_facts_shown_to_the_llm(self):
        # _format_existing() — 압축 LLM에게 "기존 기억"으로 보여주는 입력도
        # 상한이 있어야 한다. 안 그러면 압축 프롬프트 자체가 시뮬레이션이
        # 길어질수록 끝없이 커진다. (2~3단계부터 이 상한은 후보 검색의
        # `_CANDIDATE_FACT_LIMIT` — 관련 사실이 없으면 확신 높은 순으로 채운다.)
        from ABM.db import SimDB
        from ABM.memory_compressor import compress, _CANDIDATE_FACT_LIMIT as _FACT_SHOW_MAX

        captured = {}

        def fake_llm(messages, max_tokens=None, **kw):
            captured["prompt"] = messages[-1]["content"]
            return json.dumps({
                "episodes": [], "facts": [], "relationships": [], "self_state": "평온함",
            }), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            for i in range(_FACT_SHOW_MAX + 3):
                db.upsert_facts("s1", "a", [{"fact": f"사실 {i}", "confidence": 1.0 - i * 0.01}],
                                wave=0, elapsed_minutes=0)
            compress(
                agent_name="a", agent_key="a", sim_id="s1",
                messages=[{"role": "user", "content": "x", "elapsed_minutes": 0}],
                wave=1, db=db, llm=fake_llm,
            )

        self.assertIn("사실 0", captured["prompt"])
        self.assertNotIn(f"사실 {_FACT_SHOW_MAX + 2}", captured["prompt"])
        self.assertIn("다른 사실 3건은 생략", captured["prompt"])


class SelfStateRemovedTests(unittest.TestCase):
    """"현재 상태"(self_state) 제거(2026-10-08) — 압축 때만 덮어써 평균 10~19 시뮬레이션 시간 묵은 한 줄이 시각
    없이 매 턴 맨 위에 붙던 것. 테이블·옛 행은 남지만 프롬프트·압축 입력·출력 어디에도 쓰이지 않는다."""

    def _db(self, tmp):
        from ABM.db import SimDB
        return SimDB(os.path.join(tmp, "sim.db"))

    def test_memory_block_ignores_an_existing_self_state_row(self):
        from ABM.memory_compressor import build_memory_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_self_state("s1", "a", "7일차 일요일 오후 사과를 먹고 있다", 3)    # 옛 DB 의 행
            only_state = build_memory_block("s1", "a", db)
            db.upsert_facts("s1", "a", [{"fact": "사과를 좋아한다", "confidence": 0.9}], wave=0, elapsed_minutes=0)
            block = build_memory_block("s1", "a", db)
            self.assertEqual(db.get_self_state("s1", "a"), "7일차 일요일 오후 사과를 먹고 있다")   # 데이터는 보존
        self.assertIsNone(only_state)                                   # 그것만 있으면 "기억 없음"
        self.assertNotIn("현재 상태", block)
        self.assertNotIn("사과를 먹고 있다", block)
        self.assertIn("사과를 좋아한다", block)

    def test_compression_prompt_has_no_self_state_and_legacy_output_is_not_written(self):
        from ABM.memory_compressor import compress, _COMPRESSION_PROMPT
        captured = {}

        def fake_llm(messages, max_tokens=None, **kw):
            captured["prompt"] = messages[-1]["content"]
            return json.dumps({"episodes": [{"event": "e", "participants": ["a"], "importance": 2}],
                               "facts": [], "relationships": [], "self_state": "새 상태"}), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_self_state("s1", "a", "묵은 상태", 0)
            compress(agent_name="a", agent_key="a", sim_id="s1",
                     messages=[{"role": "user", "content": "x", "elapsed_minutes": 0}],
                     wave=1, db=db, llm=fake_llm)
            stored = db.get_self_state("s1", "a")
        self.assertNotIn("self_state", _COMPRESSION_PROMPT)
        self.assertNotIn("현재 상태", captured["prompt"])
        self.assertNotIn("묵은 상태", captured["prompt"])
        self.assertEqual(stored, "묵은 상태")                           # 옛 응답의 self_state 는 쓰지 않는다
        # episodes 지시는 감정 반응·변화를 계속 담게 한다(현재 상태가 하던 기분 잇기 역할).
        self.assertIn("감정 반응", _COMPRESSION_PROMPT)
        self.assertIn("기분의 변화", _COMPRESSION_PROMPT)

    def test_interview_memory_block_has_no_self_state(self):
        from backend.api.simulation.interview import format_full_memory as _format_interview_memory
        mem = {"episodes": [], "facts": [], "relationships": [], "self_state": "평온함"}
        self.assertIsNone(_format_interview_memory(mem))
        mem["facts"] = [{"fact": "f", "confidence": 1.0}]
        self.assertNotIn("현재 상태", _format_interview_memory(mem))


class FactIdMatchingTests(unittest.TestCase):
    """기억 메커니즘 2~3단계 — 사실(facts)의 후보 검색 · ID 판정 · 원문 근거.

    실측(일주일 실행): 날짜만 다른 같은 사실("6일차 …까지 맛과 냄새를 느끼지 못한다" /
    "7일차 …")이 문자열이 달라 6개 이상 쌓였고 전부 확신 100%였다. 1단계(2차 정리의
    상향 제거)는 이미 생긴 중복엔 효과가 없다 — 생성 자체를 막는다:
      코드가 후보를 추림 → LLM 이 후보 id 로 동일_의미/변경 판정 → DB 가 소속 검증.
    """

    def _db(self, tmp, name="sim.db"):
        from ABM.db import SimDB
        return SimDB(os.path.join(tmp, name))

    @staticmethod
    def _rows(db, sim="s1", agent="a"):
        return [dict(r) for r in db._conn().execute(
            "SELECT id, fact, confidence, prev_fact, prev_confidence, updated_at, "
            "elapsed_minutes, source_message_ids FROM semantic_memory "
            "WHERE sim_id=? AND agent_key=? ORDER BY id", (sim, agent)).fetchall()]

    @staticmethod
    def _msgs(n, tag="m"):
        return [{"role": "user", "content": f"{tag}{i} 맛과 냄새가 안 난다", "elapsed_minutes": 0}
                for i in range(n)]

    # ── 후보 검색 ─────────────────────────────────────────────────────────────

    def test_candidates_rank_by_bigram_overlap_cap_and_fill_by_confidence(self):
        from ABM.memory_compressor import _select_candidate_facts
        facts = [
            {"id": 1, "fact": "치즈 햄버거를 좋아한다", "confidence": 1.0},
            {"id": 2, "fact": "코로나19로 맛과 냄새를 느끼지 못한다", "confidence": 0.6},
            {"id": 3, "fact": "6일차까지 맛과 냄새를 느끼지 못하고 있다", "confidence": 0.9},
            {"id": 4, "fact": "수학 학원에 다닌다", "confidence": 0.8},
            {"id": 5, "fact": "축구를 싫어한다", "confidence": 0.95},
        ]
        text = "[수신] 짱구야 아직도 맛과 냄새가 안 느껴져?\n[나] 응 냄새를 못 맡겠어"
        got = [f["id"] for f in _select_candidate_facts(facts, text, limit=3)]
        self.assertEqual(got[:2], [3, 2] if got[0] == 3 else [2, 3])   # 관련 둘이 먼저
        self.assertEqual(set(got[:2]), {2, 3})
        self.assertEqual(len(got), 3)
        # 관련 없는 사실은 점수 0 → 남는 자리는 확신 높은 순(1: 1.0 > 5: 0.95)으로 채운다.
        self.assertEqual(got[2], 1)
        self.assertEqual([f["id"] for f in _select_candidate_facts(facts, text, limit=4)][3], 5)
        self.assertEqual(_select_candidate_facts(facts, text, limit=0), [])
        self.assertEqual(_select_candidate_facts([], text), [])
        # 점수 순서 검증: 원문 바이그램을 더 많이 포함하는 쪽이 먼저.
        from ABM.memory_compressor import _char_bigrams
        sc = lambda f: len(_char_bigrams(f["fact"]) & _char_bigrams(text)) / len(_char_bigrams(f["fact"]))
        self.assertGreaterEqual(sc(facts[got[0] - 1]), sc(facts[got[1] - 1]))

    def test_compression_prompt_shows_candidates_with_ids(self):
        from ABM.memory_compressor import compress
        captured = {}

        def llm(messages, max_tokens=None, **kw):
            captured["prompt"] = messages[-1]["content"]
            return json.dumps({"facts": [], "self_state": "x"}), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "코로나19로 맛과 냄새를 느끼지 못한다", "confidence": 1.0}], wave=0)
            fid = self._rows(db)[0]["id"]
            compress("a", "a", "s1", self._msgs(2), 1, db, llm)
        self.assertIn(f"[id={fid}] 코로나19로 맛과 냄새를 느끼지 못한다 (확신 100%)", captured["prompt"])
        self.assertIn('"judgment"', captured["prompt"])
        self.assertIn("동일_의미", captured["prompt"])

    # 자연스러운 한국어 일상 사실 — 어미("는다"·"한다"·"있다")·이름("짱구"·"엄마")을 많이
    # 공유한다. 예전 테스트의 "무관한 취미 N번"(원문과 겹침 0)은 이 문제를 못 잡았다(QA).
    EVERYDAY_FACTS = [
        "짱구는 초코비를 좋아하고 매일 먹고 싶어 한다", "아빠는 회사에서 늦게 들어온다",
        "엄마는 짱구가 숙제를 안 하면 화를 낸다", "짱구는 액션가면을 좋아하고 매주 챙겨 본다",
        "흰둥이는 짱구가 기르는 강아지다", "짱구는 유치원에 다니고 있다",
        "짱아는 짱구의 여동생이고 아직 아기다", "짱구는 피망을 싫어해서 잘 안 먹는다",
        "철수는 짱구의 친구이고 공부를 잘한다", "짱구는 예쁜 누나를 보면 말을 건다",
        "엄마는 짱구에게 자주 잔소리를 한다", "아빠는 주말에는 집에서 쉬고 있다",
        "짱구는 엉덩이춤을 추는 것을 좋아한다", "할머니는 가끔 집에 놀러 온다",
        "짱구는 밤에 무서운 꿈을 꾸면 엄마를 찾는다", "유리는 짱구의 친구이고 소꿉놀이를 좋아한다",
        "짱구는 목욕하는 것을 귀찮아한다", "엄마는 장보러 마트에 자주 간다",
    ]
    COVID_FACT = "코로나19로 맛과 냄새를 느끼지 못한다"
    TASTE_TALK = [
        {"role": "user", "content": "짱구야 밥 먹어야지. 엄마가 계란말이 해 줬어.", "elapsed_minutes": 0},
        {"role": "assistant", "content": '{"content": "엄마, 아무 맛도 안 나. 냄새도 하나도 안 느껴져.", "target": "엄마"}', "elapsed_minutes": 0},
        {"role": "user", "content": "아직도 그러니? 열은 좀 내렸는데 걱정이다.", "elapsed_minutes": 0},
        {"role": "assistant", "content": '{"content": "초코비도 맛이 없을 것 같아. 나 계속 이러면 어떡해?", "target": "엄마"}', "elapsed_minutes": 0},
    ]

    def test_compress_surfaces_a_relevant_fact_beyond_the_cap(self):
        # 사실이 상한보다 많을 때 — 관련 사실(코로나로 맛·냄새 상실)이 확신 낮고 가장 나중
        # id 여도 후보에 들어가야 LLM 이 id 로 지칭할 수 있다. 무관한 일상 사실들이 흔한 어미·
        # 이름 바이그램을 대화와 많이 공유해도 IDF 가중치가 그 신호를 지운다.
        from ABM.memory_compressor import compress, _CANDIDATE_FACT_LIMIT
        captured = {}

        def llm(messages, max_tokens=None, **kw):
            captured["prompt"] = messages[-1]["content"]
            return json.dumps({"facts": [], "self_state": "x"}), "", {}

        self.assertGreater(len(self.EVERYDAY_FACTS) + 1, _CANDIDATE_FACT_LIMIT)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            for fact in self.EVERYDAY_FACTS:
                db.upsert_facts("s1", "a", [{"fact": fact, "confidence": 0.9}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": self.COVID_FACT, "confidence": 0.3}], wave=0)
            fid = self._rows(db)[-1]["id"]
            compress("짱구", "a", "s1", self.TASTE_TALK, 1, db, llm)
        self.assertIn(f"[id={fid}] {self.COVID_FACT}", captured["prompt"])
        self.assertEqual(captured["prompt"].count("[id="), _CANDIDATE_FACT_LIMIT)

    def test_idf_ranks_the_relevant_fact_near_the_top(self):
        from ABM.memory_compressor import _select_candidate_facts, _format_messages
        facts = [{"id": i + 1, "fact": t, "confidence": 0.9} for i, t in enumerate(self.EVERYDAY_FACTS)]
        facts.append({"id": 99, "fact": self.COVID_FACT, "confidence": 0.3})
        text = _format_messages(self.TASTE_TALK, 0, 0)
        ranked = [f["id"] for f in _select_candidate_facts(facts, text, limit=len(facts))]
        self.assertLessEqual(ranked.index(99), 4)          # 상위 5 안 (IDF 없이는 14위였다)
        # 모든 사실에 나오는 바이그램만 공유하는 사실은 점수 0 → 관련 순위에 못 낀다.
        same = [{"id": 1, "fact": "가나다", "confidence": 1.0}, {"id": 2, "fact": "가나라", "confidence": 1.0}]
        self.assertEqual([f["id"] for f in _select_candidate_facts(same, "가나", limit=1)], [2])  # 확신 동점 → 최근 id

    # ── upsert 라우팅 ─────────────────────────────────────────────────────────

    def test_same_meaning_merges_sources_without_new_row_or_confidence_change(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "6일차까지 맛과 냄새를 못 느낀다", "confidence": 0.7}],
                            wave=0, elapsed_minutes=100, source_message_ids=[1, 2])
            before = self._rows(db)[0]
            db.upsert_facts("s1", "a", [{"fact": "7일차까지 맛과 냄새를 못 느낀다", "confidence": 1.0,
                                         "judgment": "동일_의미", "matches_id": before["id"]}],
                            wave=5, elapsed_minutes=900, source_message_ids=[2, 3, 4],
                            candidate_ids=[before["id"]])
            rows = self._rows(db)
        self.assertEqual(len(rows), 1)
        after = rows[0]
        self.assertEqual(after["fact"], before["fact"])
        self.assertEqual(after["confidence"], 0.7)                       # 확신도 불변
        self.assertEqual(after["updated_at"], before["updated_at"])       # 재진술은 새 발생 아님
        self.assertEqual(after["elapsed_minutes"], 100)
        self.assertEqual(json.loads(after["source_message_ids"]), [1, 2, 3, 4])   # 순서 유지·중복 제거

    def test_changed_updates_row_and_keeps_previous_values(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "엄마는 햄버거를 주겠다고 약속했다", "confidence": 0.8}],
                            wave=0, source_message_ids=[1])
            fid = self._rows(db)[0]["id"]
            db.upsert_facts("s1", "a", [{"fact": "엄마는 햄버거 약속을 취소했다", "confidence": 0.9,
                                         "judgment": "변경", "matches_id": fid,
                                         "prev_fact": "LLM이 지어낸 엉뚱한 이전 문장"}],
                            wave=3, elapsed_minutes=500, source_message_ids=[7], candidate_ids=[fid])
            rows = self._rows(db)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["fact"], r["confidence"]), ("엄마는 햄버거 약속을 취소했다", 0.9))
        # 이전 값은 LLM 이 적은 prev_fact 가 아니라 실제 행에서 가져온다.
        self.assertEqual((r["prev_fact"], r["prev_confidence"]), ("엄마는 햄버거를 주겠다고 약속했다", 0.8))
        # 현재 근거는 이번 배치로 리셋 — 이전 문장을 지지했던 [1] 은 이력 쪽에 있다(리뷰 2번).
        self.assertEqual(json.loads(r["source_message_ids"]), [7])
        self.assertEqual(r["elapsed_minutes"], 500)

    def test_new_unsure_and_missing_fields_insert_like_before(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "기존 사실", "confidence": 0.8}], wave=0)
            fid = self._rows(db)[0]["id"]
            db.upsert_facts("s1", "a", [
                {"fact": "새 사실 1", "confidence": 0.5, "judgment": "신규"},
                {"fact": "새 사실 2", "confidence": 0.5, "judgment": "보류", "matches_id": fid},
                {"fact": "새 사실 3", "confidence": 0.5},                                # 필드 없음
                {"fact": "새 사실 4", "confidence": 0.5, "judgment": "동일_의미"},       # id 없음
                {"fact": "기존 사실", "confidence": 0.8, "judgment": "신규"},           # 문자열 일치 경로
            ], wave=1, source_message_ids=[9])
            rows = self._rows(db)
        self.assertEqual([r["fact"] for r in rows], ["기존 사실", "새 사실 1", "새 사실 2", "새 사실 3", "새 사실 4"])
        self.assertEqual(rows[0]["confidence"], 0.8)
        self.assertEqual({json.loads(r["source_message_ids"])[-1] for r in rows}, {9})

    def test_matches_id_from_another_agent_or_run_is_rejected(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "b", [{"fact": "b의 사실", "confidence": 0.7}], wave=0)
            db.upsert_facts("s2", "a", [{"fact": "다른 실행의 a 사실", "confidence": 0.7}], wave=0)
            b_id  = self._rows(db, "s1", "b")[0]["id"]
            s2_id = self._rows(db, "s2", "a")[0]["id"]
            db.upsert_facts("s1", "a", [
                {"fact": "a의 새 사실 1", "confidence": 0.9, "judgment": "변경",      "matches_id": b_id},
                {"fact": "a의 새 사실 2", "confidence": 0.9, "judgment": "동일_의미", "matches_id": s2_id},
                {"fact": "a의 새 사실 3", "confidence": 0.9, "judgment": "동일_의미", "matches_id": 99999},
            ], wave=1, source_message_ids=[5], candidate_ids=[b_id, s2_id, 99999])   # 후보로 줘도 소속 검증에서 거부
            a_rows, b_rows, s2_rows = self._rows(db), self._rows(db, "s1", "b"), self._rows(db, "s2", "a")
        self.assertEqual([r["fact"] for r in a_rows], ["a의 새 사실 1", "a의 새 사실 2", "a의 새 사실 3"])
        self.assertEqual((b_rows[0]["fact"], b_rows[0]["prev_fact"], b_rows[0]["source_message_ids"]),
                         ("b의 사실", None, None))                  # 남의 기억은 그대로
        self.assertEqual((s2_rows[0]["fact"], s2_rows[0]["source_message_ids"]), ("다른 실행의 a 사실", None))

    def test_judgment_parse_falls_back_to_new(self):
        from ABM.memory_compressor import _parse_compression_result
        data = _parse_compression_result(json.dumps({"facts": [
            {"fact": "a", "judgment": "동일_의미", "matches_id": "12"},
            {"fact": "b", "judgment": "몰라", "matches_id": 3},
            {"fact": "c", "judgment": "변경", "matches_id": True},
            {"fact": "d", "judgment": "보류", "matches_id": 4},
            {"fact": "e"},
            {"fact": ""}, "쓰레기",
        ]}))
        self.assertEqual([(f["fact"], f["judgment"], f["matches_id"]) for f in data["facts"]],
                         [("a", "동일_의미", 12), ("b", "신규", None), ("c", "신규", None),
                          ("d", "보류", None), ("e", "신규", None)])

    # ── 원문 근거 id · 저장 순서 ───────────────────────────────────────────────

    def test_compress_saves_messages_before_llm_and_links_their_ids(self):
        from ABM.memory_compressor import compress
        seen = {}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            self.assertEqual(db.save_messages("x", "y", self._msgs(2), 0), [1, 2])   # id 반환

            def llm(messages, max_tokens=None, **kw):
                seen["during"] = [r[0] for r in db._conn().execute(
                    "SELECT id FROM messages WHERE sim_id='s1' ORDER BY id").fetchall()]
                return json.dumps({"facts": [{"fact": "맛과 냄새를 못 느낀다", "confidence": 0.9}],
                                   "self_state": "x"}), "", {}

            compress("a", "a", "s1", self._msgs(3), 1, db, llm)
            rows = self._rows(db)
        self.assertEqual(seen["during"], [3, 4, 5])                    # LLM 호출 전에 이미 저장
        self.assertEqual(json.loads(rows[0]["source_message_ids"]), [3, 4, 5])

    def test_llm_failure_still_archives_nothing(self):
        from ABM.memory_compressor import compress
        for bad in (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
                    lambda *a, **k: ("이건 JSON 이 아니다", "", {})):
            with self.subTest():
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    db = self._db(tmp)
                    self.assertIsNone(compress("a", "a", "s1", self._msgs(3), 1, db, bad))
                    n = db._conn().execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                    self.assertEqual(n, 0)
                    self.assertEqual(self._rows(db), [])

    def test_old_schema_db_migrates_without_touching_rows(self):
        import sqlite3
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE semantic_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, sim_id TEXT NOT NULL,
                    agent_key TEXT NOT NULL, fact TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 1.0, source_wave INTEGER,
                    elapsed_minutes INTEGER, prev_fact TEXT, prev_confidence REAL,
                    updated_at REAL NOT NULL);
                INSERT INTO semantic_memory (sim_id, agent_key, fact, confidence, source_wave,
                    elapsed_minutes, updated_at) VALUES ('s1','a','옛 사실',0.8,3,120,1.5);
            """)
            conn.commit(); conn.close()
            db = self._db(tmp, "old.db")
            cols = {r[1] for r in db._conn().execute("PRAGMA table_info(semantic_memory)")}
            rows = self._rows(db)
            # 옛 행에 동일_의미 병합을 해도 근거를 모르는 앞부분을 지어내지 않는다.
            db.upsert_facts("s1", "a", [{"fact": "옛 사실 재진술", "confidence": 1.0,
                                         "judgment": "동일_의미", "matches_id": rows[0]["id"]}],
                            wave=4, source_message_ids=[11], candidate_ids=[rows[0]["id"]])
            merged = self._rows(db)
        self.assertIn("source_message_ids", cols)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["fact"], rows[0]["confidence"], rows[0]["elapsed_minutes"],
                          rows[0]["updated_at"], rows[0]["source_message_ids"]),
                         ("옛 사실", 0.8, 120, 1.5, None))
        self.assertEqual(json.loads(merged[0]["source_message_ids"]), [11])

    # ── QA 후속 ───────────────────────────────────────────────────────────────

    def test_save_messages_failure_rolls_back_and_releases_the_lock(self):
        import sqlite3, threading
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            bad = [{"role": "user", "content": "멀쩡함"}, {"role": "user", "content": None}]
            with self.assertRaises(Exception):
                db.save_messages("s1", "a", bad, 0)
            self.assertFalse(db._conn().in_transaction)          # 열린 트랜잭션이 없다
            self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            # 다른 스레드(다른 커넥션)의 쓰기가 잠금에 막히지 않는다.
            err = []

            def other():
                try:
                    c = sqlite3.connect(os.path.join(tmp, "sim.db"), timeout=0.5)
                    c.execute("INSERT INTO messages (sim_id, agent_key, role, content, created_at) "
                              "VALUES ('s2','b','user','x',0)")
                    c.commit(); c.close()
                except Exception as e:      # noqa: BLE001
                    err.append(e)
            t = threading.Thread(target=other); t.start(); t.join(5)
            self.assertEqual(err, [])

    def test_two_changes_to_the_same_text_in_one_batch_keep_prev_fact(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "X는 0.5", "confidence": 0.5}], wave=0)
            fid = self._rows(db)[0]["id"]
            db.upsert_facts("s1", "a", [
                {"fact": "X는 0.9", "confidence": 0.9, "judgment": "변경", "matches_id": fid},
                {"fact": "X는 0.9", "confidence": 0.9},          # 같은 결과를 다시(문자열 경로)
            ], wave=1, candidate_ids=[fid])
            rows = self._rows(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["fact"], rows[0]["confidence"], rows[0]["prev_fact"],
                          rows[0]["prev_confidence"]), ("X는 0.9", 0.9, "X는 0.5", 0.5))

    def test_consolidation_prompt_shows_supporting_batch_count(self):
        # 6번 재진술돼 1행으로 병합된 사실이 2차 정리에서 "한 번만 언급됨"으로 보이면 쇠퇴
        # 대상이 된다 — 근거 **배치** 수(메시지 수 아님)를 함께 보여준다.
        from ABM.memory_compressor import compress, consolidate_facts
        captured = {}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            llm = self._smell_llm(with_judgment=True)
            for day in range(3):                              # 3배치 × 3메시지 → 1행
                compress("짱구", "a", "s1", self._msgs(3, tag=f"d{day}-"), day, db, llm)
            db.upsert_facts("s1", "a", [{"fact": "한 배치에서 한 번 나온 사실", "confidence": 0.6}],
                            wave=4, source_message_ids=db.save_messages("s1", "a", self._msgs(5, "z"), 4))
            db.upsert_facts("s1", "a", [{"fact": "근거 모르는 옛 사실", "confidence": 0.6}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "또 다른 옛 사실", "confidence": 0.6}], wave=0)

            def fake(messages, max_tokens=None, **kw):
                captured["p"] = messages[-1]["content"]
                return json.dumps({"adjustments": []}), "", {}
            consolidate_facts("짱구", "a", "s1", db, fake)
        lines = {l.split("] ", 1)[1].split(" (")[0]: l for l in captured["p"].splitlines() if l.startswith("[id=")}
        self.assertIn("3번의 대화에서 확인", lines["1일차까지 코로나19로 지속적으로 맛과 냄새를 느끼지 못하고 있다"])
        self.assertIn("(확신 60%, 1번의 대화에서 확인)", lines["한 배치에서 한 번 나온 사실"])
        self.assertTrue(lines["근거 모르는 옛 사실"].endswith("(확신 60%)"))

    def test_non_object_llm_response_is_a_failure_and_archives_nothing(self):
        from ABM.memory_compressor import compress, _parse_compression_result
        with self.assertRaises(ValueError):
            _parse_compression_result('[{"fact": "x"}]')
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            out = compress("a", "a", "s1", self._msgs(3), 1, db,
                           lambda *a, **k: ('[{"fact": "배열 응답"}]', "", {}))
            n = db._conn().execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertIsNone(out)
        self.assertEqual(n, 0)

    # ── 코드 리뷰(to_master/2026-10-02_memory_id_matching_code_review.md) 재현 4건 ──────

    def test_review1_id_outside_this_calls_candidates_is_rejected(self):
        # 13개 중 후보 12개만 보여줬는데 LLM 이 후보 밖 id 로 "변경"을 지정 → 거부(신규 폴백).
        from ABM.memory_compressor import compress, _CANDIDATE_FACT_LIMIT
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            for i in range(_CANDIDATE_FACT_LIMIT + 1):
                db.upsert_facts("s1", "a", [{"fact": f"서로 다른 취향 {i}", "confidence": 0.9}], wave=0)
            all_ids = [r["id"] for r in self._rows(db)]
            seen = {}

            def llm(messages, max_tokens=None, **kw):
                shown = {int(m) for m in re.findall(r"\[id=(\d+)\]", messages[-1]["content"])}
                seen["shown"] = shown
                outside = next(i for i in all_ids if i not in shown)
                inside = sorted(shown)[0]
                seen["outside"], seen["inside"] = outside, inside
                return json.dumps({"facts": [
                    {"fact": "다른 내용으로 덮음", "confidence": 0.9, "judgment": "변경", "matches_id": outside},
                    {"fact": "후보 재진술", "confidence": 0.9, "judgment": "동일_의미", "matches_id": inside},
                ], "self_state": "x"}), "", {}

            compress("a", "a", "s1", self._msgs(2), 1, db, llm)
            rows = {r["id"]: r for r in self._rows(db)}
        self.assertEqual(len(seen["shown"]), _CANDIDATE_FACT_LIMIT)
        out = rows[seen["outside"]]
        self.assertTrue(out["fact"].startswith("서로 다른 취향"))      # 후보 밖 기억은 그대로
        self.assertIsNone(out["prev_fact"])
        self.assertIn("다른 내용으로 덮음", {r["fact"] for r in rows.values()})   # 신규로 폴백
        # 정상 후보의 병합은 유지(새 행 없이 근거만 붙음).
        self.assertNotIn("후보 재진술", {r["fact"] for r in rows.values()})
        self.assertIsNotNone(rows[seen["inside"]]["source_message_ids"])

    def test_review1_direct_call_without_candidates_disables_id_matching(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "원래 사실", "confidence": 0.8}], wave=0)
            fid = self._rows(db)[0]["id"]
            db.upsert_facts("s1", "a", [{"fact": "바뀐 사실", "confidence": 0.9,
                                         "judgment": "변경", "matches_id": fid}], wave=1)
            rows = self._rows(db)
        self.assertEqual([r["fact"] for r in rows], ["원래 사실", "바뀐 사실"])

    def _football_llm(self):
        """배치 1~3: "축구를 좋아한다"(1은 신규, 2·3은 동일_의미), 배치 4: "축구를 싫어한다"(변경)."""
        state = {"n": 0}

        def llm(messages, max_tokens=None, **kw):
            state["n"] += 1
            m = re.search(r"\[id=(\d+)\] 축구를", messages[-1]["content"])
            if state["n"] == 1:
                f = {"fact": "축구를 좋아한다", "confidence": 0.9, "judgment": "신규"}
            elif state["n"] <= 3:
                f = {"fact": "축구를 정말 좋아한다", "confidence": 0.9, "judgment": "동일_의미",
                     "matches_id": int(m.group(1))}
            else:
                f = {"fact": "축구를 싫어한다", "confidence": 0.9, "judgment": "변경",
                     "matches_id": int(m.group(1))}
            return json.dumps({"facts": [f], "self_state": "x"}), "", {}
        return llm

    def test_review2_changed_fact_counts_only_its_own_supporting_batches(self):
        from ABM.memory_compressor import compress, consolidate_facts
        captured = {}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            llm = self._football_llm()
            for i in range(4):
                compress("a", "a", "s1", [{"role": "user", "content": f"축구 얘기 {i}", "elapsed_minutes": 0}],
                         i, db, llm)
            for k in range(3):        # 2차 정리 최소 개수(4) 채우기
                db.upsert_facts("s1", "a", [{"fact": f"다른 사실 {k}", "confidence": 0.6}], wave=0)
            fid = [r for r in self._rows(db) if r["fact"] == "축구를 싫어한다"][0]["id"]

            def fake(messages, max_tokens=None, **kw):
                captured["p"] = messages[-1]["content"]
                return json.dumps({"adjustments": []}), "", {}
            consolidate_facts("a", "a", "s1", db, fake)
            hist = db.get_fact_history("s1", "a", fid)
            prev_batches = db.count_source_batches(hist[0]["source_message_ids"])
        line = next(l for l in captured["p"].splitlines() if "축구를 싫어한다" in l)
        self.assertIn("(확신 90%, 1번의 대화에서 확인)", line)           # 예전엔 "4번"
        self.assertEqual((hist[0]["fact"], hist[0]["reason"]), ("축구를 좋아한다", "changed"))
        self.assertEqual(prev_batches, 3)                                # 이전 3배치는 과거 버전 근거로 보존

    def test_review3_every_previous_version_survives_a_b_c(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "축구를 좋아한다", "confidence": 0.9}],
                            wave=0, source_message_ids=[1, 2])
            fid = self._rows(db)[0]["id"]
            db.upsert_facts("s1", "a", [{"fact": "축구를 싫어한다", "confidence": 0.8,
                                         "judgment": "변경", "matches_id": fid}],
                            wave=1, source_message_ids=[3], candidate_ids=[fid])
            db.upsert_facts("s1", "a", [{"fact": "축구에 관심 없다", "confidence": 0.7,
                                         "judgment": "변경", "matches_id": fid}],
                            wave=2, source_message_ids=[4], candidate_ids=[fid])
            hist = db.get_fact_history("s1", "a", fid)
        self.assertEqual([(h["fact"], h["confidence"], h["source_message_ids"], h["reason"]) for h in hist],
                         [("축구를 좋아한다", 0.9, "[1, 2]", "changed"),
                          ("축구를 싫어한다", 0.8, "[3]", "changed"),
                          ("축구에 관심 없다", 0.7, "[4]", "current")])
        self.assertTrue(all(h["updated_at"] for h in hist))

    def test_review3_legacy_row_without_sources_keeps_its_first_text(self):
        import sqlite3
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db._conn().execute(
                "INSERT INTO semantic_memory (sim_id, agent_key, fact, confidence, source_wave, "
                "elapsed_minutes, updated_at) VALUES ('s1','a','옛 최초 문장',0.8,3,120,1.5)")
            db._conn().commit()
            fid = self._rows(db)[0]["id"]
            for i, text in enumerate(("두 번째 문장", "세 번째 문장")):
                db.upsert_facts("s1", "a", [{"fact": text, "confidence": 0.9, "judgment": "변경",
                                             "matches_id": fid}], wave=4 + i,
                                source_message_ids=[10 + i], candidate_ids=[fid])
            hist = db.get_fact_history("s1", "a", fid)
        self.assertEqual([h["fact"] for h in hist], ["옛 최초 문장", "두 번째 문장", "세 번째 문장"])
        self.assertEqual((hist[0]["confidence"], hist[0]["source_message_ids"],
                          hist[0]["elapsed_minutes"], hist[0]["updated_at"]), (0.8, None, 120, 1.5))

    def test_review4_change_into_an_existing_text_merges_into_one_row(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "6일차까지 증상이 있다", "confidence": 0.7}],
                            wave=0, source_message_ids=[1])
            db.upsert_facts("s1", "a", [{"fact": "7일차까지 증상이 있다", "confidence": 0.95}],
                            wave=1, source_message_ids=[2, 3])
            id1, id2 = [r["id"] for r in self._rows(db)]
            db.upsert_facts("s1", "a", [
                {"fact": "7일차까지 증상이 있다", "confidence": 0.9, "judgment": "변경", "matches_id": id1},
                # 같은 배치 안에서 지워진 id2 를 다시 지칭 → 대표(id1)로 이어진다.
                {"fact": "7일차까지 증상이 계속된다", "confidence": 0.9, "judgment": "동일_의미",
                 "matches_id": id2},
            ], wave=2, source_message_ids=[4], candidate_ids=[id1, id2])
            rows = self._rows(db)
            hist = db.get_fact_history("s1", "a", id1)
        self.assertEqual(len(rows), 1)                                    # 표시되는 대표 기억은 하나
        r = rows[0]
        self.assertEqual((r["id"], r["fact"], r["confidence"]), (id1, "7일차까지 증상이 있다", 0.95))  # max
        self.assertEqual(sorted(json.loads(r["source_message_ids"])), [2, 3, 4])   # 현재 문장 지지 근거
        by = {(h["fact_id"], h["reason"]): h for h in hist}
        self.assertEqual(by[(id1, "changed")]["fact"], "6일차까지 증상이 있다")      # 양쪽 이력 보존
        self.assertEqual(by[(id1, "changed")]["source_message_ids"], "[1]")
        self.assertEqual((by[(id2, "merged")]["fact"], by[(id2, "merged")]["merged_into"],
                          by[(id2, "merged")]["source_message_ids"]),
                         ("7일차까지 증상이 있다", id1, "[2, 3]"))

    # ── QA 후속(리뷰 반영 라운드) ─────────────────────────────────────────────

    def test_upsert_failure_rolls_back_everything_and_releases_the_lock(self):
        import sqlite3, threading
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "X", "confidence": 0.5}], wave=0)
            x = self._rows(db)[0]["id"]
            with self.assertRaises(TypeError):
                db.upsert_facts("s1", "a", [
                    {"fact": "Y", "confidence": 0.9, "judgment": "변경", "matches_id": x},
                    {"fact": "Z", "confidence": None},
                ], wave=1, candidate_ids=[x])
            self.assertFalse(db._conn().in_transaction)
            rows = self._rows(db)
            hist = db._conn().execute("SELECT COUNT(*) FROM semantic_memory_history").fetchone()[0]
            # 이후 같은 스레드의 무관한 commit 이 반쯤 적용된 변경을 확정하지 않는다.
            db.log_compression("s1", "a", 1, 2)
            rows_after = self._rows(db)
            err = []

            def other():
                try:
                    c = sqlite3.connect(os.path.join(tmp, "sim.db"), timeout=0.5)
                    c.execute("INSERT INTO messages (sim_id, agent_key, role, content, created_at) "
                              "VALUES ('s2','b','user','x',0)")
                    c.commit(); c.close()
                except Exception as e:      # noqa: BLE001
                    err.append(e)
            t = threading.Thread(target=other); t.start(); t.join(5)
        self.assertEqual([(r["fact"], r["confidence"]) for r in rows], [("X", 0.5)])
        self.assertEqual(hist, 0)
        self.assertEqual([(r["fact"], r["confidence"]) for r in rows_after], [("X", 0.5)])
        self.assertEqual(err, [])

    def test_judgment_normalization_sanitizes_confidence(self):
        from ABM.memory_compressor import _parse_compression_result
        data = _parse_compression_result(json.dumps({"facts": [
            {"fact": "a", "confidence": None}, {"fact": "b", "confidence": "높음"},
            {"fact": "c"}, {"fact": "d", "confidence": 1.7}, {"fact": "e", "confidence": -0.2},
            {"fact": "f", "confidence": "0.4"},
        ]}).replace('"c"}', '"c"}'))
        self.assertEqual([f["confidence"] for f in data["facts"]], [1.0, 1.0, 1.0, 1.0, 0.0, 0.4])
        nan = _parse_compression_result('{"facts": [{"fact": "g", "confidence": NaN}]}')
        self.assertEqual(nan["facts"][0]["confidence"], 1.0)

    def test_compress_write_failure_deletes_the_archived_messages(self):
        from unittest import mock
        from ABM.memory_compressor import compress
        llm = lambda *a, **k: (json.dumps({"facts": [{"fact": "f", "confidence": 0.9}],
                                           "episodes": [{"event": "e", "participants": [], "importance": 3}],
                                           "self_state": "x"}), "", {})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            with mock.patch.object(db, "upsert_facts", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    compress("a", "a", "s1", self._msgs(3), 1, db, llm)
            n_msgs = db._conn().execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            n_comp = db.count_compressions("s1", "a")
            n_eps  = len(db.get_episodes("s1", "a"))
        self.assertEqual((n_msgs, n_comp, n_eps), (0, 0, 0))   # 사실이 맨 앞이라 아무것도 안 남음

    def test_compress_failure_after_facts_keeps_the_referenced_messages(self):
        # 사실이 커밋된 뒤 관계 반영이 중간에 실패 — 사실의 근거 원문은 남아야 하고,
        # 반쯤 쓴 관계(첫 행)는 delete_messages 등의 commit 에 섞여 저장되면 안 된다.
        from ABM.memory_compressor import compress
        llm = lambda *a, **k: (json.dumps({
            "facts": [{"fact": "f", "confidence": 0.9}],
            "relationships": [{"target": "b", "trust": 0.5}, {"trust": 0.1}],   # 둘째 행 target 없음
        }), "", {})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            with self.assertRaises(Exception):
                compress("a", "a", "s1", self._msgs(3), 1, db, llm)
            conn = db._conn()
            self.assertFalse(conn.in_transaction)
            src = json.loads(self._rows(db)[0]["source_message_ids"])
            alive = {r[0] for r in conn.execute("SELECT id FROM messages")}
            n_rel = conn.execute("SELECT COUNT(*) FROM relationship_memory").fetchone()[0]
        self.assertTrue(src and set(src) <= alive)     # 근거가 허공을 가리키지 않는다
        self.assertEqual(n_rel, 0)                     # 반쪽 관계 쓰기는 롤백됨

    def test_same_text_change_is_treated_exactly_like_same_meaning(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "축구를 좋아한다", "confidence": 0.95}],
                            wave=0, elapsed_minutes=10, source_message_ids=[1])
            before = self._rows(db)[0]
            db.upsert_facts("s1", "a", [{"fact": "축구를 좋아한다", "confidence": 0.2,
                                         "judgment": "변경", "matches_id": before["id"]}],
                            wave=5, elapsed_minutes=900, source_message_ids=[2],
                            candidate_ids=[before["id"]])
            after = self._rows(db)[0]
            hist = db._conn().execute("SELECT COUNT(*) FROM semantic_memory_history").fetchone()[0]
        self.assertEqual((after["confidence"], after["updated_at"], after["elapsed_minutes"], after["prev_fact"]),
                         (0.95, before["updated_at"], 10, None))       # 0.95 가 0.2 로 바뀌지 않는다
        self.assertEqual(json.loads(after["source_message_ids"]), [1, 2])
        self.assertEqual(hist, 0)

    def test_delete_run_removes_fact_history(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("run-x", "a", [{"fact": "A", "confidence": 0.9}], wave=0)
            fid = self._rows(db, "run-x")[0]["id"]
            db.upsert_facts("run-x", "a", [{"fact": "B", "confidence": 0.9, "judgment": "변경",
                                            "matches_id": fid}], wave=1, candidate_ids=[fid])
            self.assertEqual(db._conn().execute(
                "SELECT COUNT(*) FROM semantic_memory_history WHERE sim_id='run-x'").fetchone()[0], 1)
            db.delete_run("run-x")
            left = db._conn().execute(
                "SELECT COUNT(*) FROM semantic_memory_history WHERE sim_id='run-x'").fetchone()[0]
        self.assertEqual(left, 0)

    def test_history_redirect_requires_the_representative_to_be_a_candidate(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "6일차까지 증상", "confidence": 0.7}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "7일차까지 증상", "confidence": 0.9}], wave=0)
            id1, id2 = [r["id"] for r in self._rows(db)]
            db.upsert_facts("s1", "a", [{"fact": "7일차까지 증상", "confidence": 0.9, "judgment": "변경",
                                         "matches_id": id1}], wave=1, candidate_ids=[id1])   # id2 통합·삭제
            # 다음 호출: 지워진 id2 만 후보로 보였고 대표 id1 은 안 보임 → 리다이렉트 거부(신규).
            db.upsert_facts("s1", "a", [{"fact": "8일차까지 증상", "confidence": 0.9, "judgment": "변경",
                                         "matches_id": id2}], wave=2, candidate_ids=[id2])
            rows = {r["fact"]: r for r in self._rows(db)}
            # 대표가 후보에 있으면 리다이렉트 허용.
            db.upsert_facts("s1", "a", [{"fact": "9일차까지 증상", "confidence": 0.9, "judgment": "변경",
                                         "matches_id": id2}], wave=3, candidate_ids=[id2, id1])
            final = {r["id"]: r["fact"] for r in self._rows(db)}
        self.assertEqual(rows["7일차까지 증상"]["id"], id1)                # 대표는 그대로
        self.assertIn("8일차까지 증상", rows)                              # 신규로 폴백
        self.assertEqual(final[id1], "9일차까지 증상")

    def test_change_keeps_lookup_for_a_duplicate_sharing_the_old_text(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            for _ in range(2):        # 기존 중복(이 기능 이전 실행) — 같은 문장 두 행
                db._conn().execute("INSERT INTO semantic_memory (sim_id, agent_key, fact, confidence, "
                                   "updated_at) VALUES ('s1','a','옛 문장',0.8,1.0)")
            db._conn().commit()
            a1, a2 = [r["id"] for r in self._rows(db)]
            db.upsert_facts("s1", "a", [
                {"fact": "새 문장", "confidence": 0.9, "judgment": "변경", "matches_id": a1},
                {"fact": "옛 문장", "confidence": 0.8},          # 같은 배치 — 살아 있는 a2 로 잡혀야
            ], wave=1, source_message_ids=[5], candidate_ids=[a1])
            rows = self._rows(db)
        self.assertEqual([(r["id"], r["fact"]) for r in rows], [(a1, "새 문장"), (a2, "옛 문장")])
        self.assertEqual(json.loads(rows[1]["source_message_ids"]), [5])

    # ── 핵심 성공 기준: 일주일 실행의 "날짜만 다른 같은 사실 6개" ───────────────────

    def _smell_llm(self, *, with_judgment: bool, judgment: str = "동일_의미"):
        """N번째 압축마다 "N일차까지 … 맛과 냄새를 느끼지 못한다"를 쓰는 스크립트 LLM.
        with_judgment 면 프롬프트의 후보 목록에서 그 사실의 id 를 찾아 `judgment`로 지칭한다."""
        state = {"day": 0}

        def llm(messages, max_tokens=None, **kw):
            state["day"] += 1
            fact = {"fact": f"{state['day']}일차까지 코로나19로 지속적으로 맛과 냄새를 느끼지 못하고 있다",
                    "confidence": 1.0}
            if with_judgment:
                m = re.search(r"\[id=(\d+)\] [^\n]*맛과 냄새", messages[-1]["content"])
                if m:
                    fact.update(judgment=judgment, matches_id=int(m.group(1)))
                else:
                    fact.update(judgment="신규")
            return json.dumps({"facts": [fact], "self_state": "아프다"}), "", {}
        return llm

    def test_week_of_restatements_stays_one_row(self):
        from ABM.memory_compressor import compress
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            llm = self._smell_llm(with_judgment=True)
            batch_ids = []
            for day in range(6):
                before = db._conn().execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
                compress("짱구", "a", "s1", self._msgs(3, tag=f"d{day}-"), day, db, llm,
                         now_elapsed=day * 1440)
                batch_ids += list(range(before + 1, before + 4))
            rows = self._rows(db)
        self.assertEqual(len(rows), 1, [r["fact"] for r in rows])
        self.assertEqual(rows[0]["fact"], "1일차까지 코로나19로 지속적으로 맛과 냄새를 느끼지 못하고 있다")
        self.assertEqual(json.loads(rows[0]["source_message_ids"]), batch_ids)   # 6배치 근거 누적
        self.assertEqual(rows[0]["confidence"], 1.0)

    def test_week_of_date_updates_judged_changed_keeps_one_row_with_latest_date(self):
        # 프롬프트 규칙상 "N일차까지 계속"의 날짜 갱신은 변경이다 — 그래도 1개 행이고,
        # 문장은 최신 날짜로, 직전 문장은 prev_fact 로 남는다.
        from ABM.memory_compressor import compress, _COMPRESSION_PROMPT
        self.assertIn('"6일차까지 …" → "7일차까지 …"', _COMPRESSION_PROMPT)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            llm = self._smell_llm(with_judgment=True, judgment="변경")
            for day in range(6):
                compress("짱구", "a", "s1", self._msgs(3, tag=f"d{day}-"), day, db, llm,
                         now_elapsed=day * 1440)
            rows = self._rows(db)
            hist = db.get_fact_history("s1", "a", rows[0]["id"])
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["fact"].startswith("6일차까지"))
        self.assertTrue(rows[0]["prev_fact"].startswith("5일차까지"))
        # 현재 근거는 현재 문장을 지지한 마지막 배치(3메시지)뿐, 앞의 5개 버전은 이력에 근거와 함께.
        self.assertEqual(len(json.loads(rows[0]["source_message_ids"])), 3)
        self.assertEqual([h["fact"][:5] for h in hist],
                         ["1일차까지", "2일차까지", "3일차까지", "4일차까지", "5일차까지", "6일차까지"])
        self.assertEqual(sum(len(json.loads(h["source_message_ids"])) for h in hist), 18)

    def test_without_judgment_the_same_scenario_still_accumulates(self):
        # 대조군(회귀 기준선) — 판정 필드를 안 주는 응답(구버전과 같은 형태)은 예전처럼
        # 날짜만 다른 행이 6개 쌓인다. 판정 필드가 실제로 일을 하고 있다는 근거.
        from ABM.memory_compressor import compress
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            llm = self._smell_llm(with_judgment=False)
            for day in range(6):
                compress("짱구", "a", "s1", self._msgs(3, tag=f"d{day}-"), day, db, llm,
                         now_elapsed=day * 1440)
            self.assertEqual(len(self._rows(db)), 6)


class MemoryConsolidationTests(unittest.TestCase):
    """2차 기억 정리(consolidate_facts) — "한 번뿐이면 옅어진다"(쇠퇴만).

    1차 압축은 새 대화 조각 하나만 보고 판단해 표현만 바뀐 같은 사실이 별개
    행으로 계속 쌓인다. 예전 2차 정리는 그 중복 행들을 "반복 확인된 사실"로
    보고 확신을 올렸는데(강화), 표현만 다른 중복을 독립 증거로 오인해 반복된
    주제가 점점 격상되는 자기강화 루프가 됐다(case1 v11 "햄버거" 48%). 1단계
    조치로 강화를 **임시로** 제거했다 — 프롬프트 규칙 삭제 + 상향 조정 무시.
    쇠퇴(한 번뿐·안 뒷받침된 사소한 사실의 확신 하향)는 그대로. 행은 지우지
    않고 점수만 바꾼다.
    """

    def _db(self, tmp):
        from ABM.db import SimDB
        return SimDB(os.path.join(tmp, "sim.db"))

    def test_consolidate_facts_never_raises_confidence_but_still_decays(self):
        # 모델이 표현만 다른 중복 사실들을 "반복 확인"이라며 끌어올리려 해도(예전 강화
        # 규칙의 습관) 상향은 반영되지 않는다. 쇠퇴는 그대로 반영된다.
        from ABM.memory_compressor import consolidate_facts

        def fake_llm(messages, max_tokens=None, **kw):
            prompt = messages[-1]["content"]
            ids = [int(m) for m in re.findall(r"\[id=(\d+)\]", prompt)]
            return json.dumps({
                "adjustments": [
                    {"id": ids[0], "new_confidence": 0.95, "reason": "반복 확인"},
                    {"id": ids[1], "new_confidence": 0.9,  "reason": "반복 확인"},
                    {"id": ids[2], "new_confidence": 0.85, "reason": "반복 확인"},
                    {"id": ids[3], "new_confidence": 0.15, "reason": "한 번뿐"},
                ],
            }), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            # 표현만 다른 같은 이야기(괴물→블랙홀→은하계) — 문자열이 달라 별개 행으로 쌓인다.
            for fact in ("아픈 느낌을 괴물에 빗대어 말한다",
                         "아픈 느낌을 블랙홀에 빗대어 말한다",
                         "아픈 느낌을 은하계에 빗대어 말한다",
                         "한 번만 언급된 사소한 사실"):
                db.upsert_facts("s1", "a", [{"fact": fact, "confidence": 0.6}], wave=0)

            applied = consolidate_facts("a", "a", "s1", db, fake_llm)
            facts = {f["fact"]: f["confidence"] for f in db.get_all_facts("s1", "a")}

        self.assertEqual(applied, 1)   # 쇠퇴 1건만 반영 — 상향 3건은 무시
        for word in ("괴물", "블랙홀", "은하계"):
            self.assertAlmostEqual(facts[f"아픈 느낌을 {word}에 빗대어 말한다"], 0.6)
        self.assertAlmostEqual(facts["한 번만 언급된 사소한 사실"], 0.15)

    def test_consolidation_prompt_drops_only_the_reinforcement_rule(self):
        from ABM.memory_compressor import _CONSOLIDATION_PROMPT as P
        self.assertNotIn("반복 확인된 사실", P)
        self.assertNotIn("확신을 원래보다 높이세요", P)
        self.assertNotIn("상향", P)
        # 나머지 규칙(쇠퇴·제외 조건·문장 불변·JSON 형식)은 그대로다.
        self.assertIn("딱 한 번만 언급되고 다른 어떤 사실로도 뒷받침되지 않는 사소한 사실은", P)
        self.assertIn("확신을 낮추세요(0.1~0.2 하향, 최소 0.1)", P)
        self.assertIn("이미 충분히 높거나(0.9 이상) 이미 낮은(0.3 이하) 사실", P)
        self.assertIn("사실 문장 자체는 바꾸지 마세요", P)
        self.assertIn('"adjustments"', P)
        P.format(agent_name="a", facts_text="x")   # 자리표시자·중괄호 이스케이프가 깨지지 않았다

    def test_compression_prompt_asks_for_outcome_centred_episodes(self):
        from ABM.memory_compressor import _COMPRESSION_PROMPT as P
        rules = P[P.index("규칙:"):]
        line = rules[rules.index("- episodes의 사건 문장에는"):]
        line = line[:line.index("\n- facts:")]
        for word in ("요구", "행동", "반응", "변화", "미해결", "지키지 않은 약속"):
            self.assertIn(word, line)
        self.assertIn("행동 방침까지 추론해서 지어내지는", line)
        # 기존 episodes 규칙 바로 다음 항목이다.
        self.assertLess(rules.index("- episodes: 이번 대화에서 새로 경험한 사건만"),
                        rules.index("- episodes의 사건 문장에는"))
        P.format(agent_name="a", existing_memory="m", messages_text="t")

    def test_consolidate_facts_ignores_unknown_ids_and_clamps_confidence(self):
        from ABM.memory_compressor import consolidate_facts

        def fake_llm(messages, max_tokens=None, **kw):
            return json.dumps({
                "adjustments": [
                    {"id": 999999, "new_confidence": 0.1},   # 존재하지 않는 id — 무시
                    {"id": 1,      "new_confidence": -0.7},   # 범위 밖 — 0.0으로 클램프
                ],
            }), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "사실 A", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "사실 B", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "사실 C", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "사실 D", "confidence": 0.5}], wave=0)
            applied = consolidate_facts("a", "a", "s1", db, fake_llm)
            facts = db.get_all_facts("s1", "a")

        self.assertEqual(applied, 1)   # 존재하는 id 하나만 반영(999999는 무시)
        by_fact = {f["fact"]: f["confidence"] for f in facts}
        self.assertEqual(by_fact["사실 A"], 0.0)   # id=1(삽입 순서상 "사실 A") → 0.0으로 클램프
        self.assertEqual(by_fact["사실 B"], 0.5)   # 안 건드린 것들은 그대로
        self.assertEqual(by_fact["사실 C"], 0.5)
        self.assertEqual(by_fact["사실 D"], 0.5)

    def test_consolidate_facts_skips_when_too_few_facts(self):
        from ABM.memory_compressor import consolidate_facts

        called = []

        def fake_llm(messages, max_tokens=None, **kw):
            called.append(1)
            return json.dumps({"adjustments": []}), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "사실 하나뿐", "confidence": 0.5}], wave=0)
            applied = consolidate_facts("a", "a", "s1", db, fake_llm)

        self.assertEqual(applied, 0)
        self.assertEqual(called, [])   # LLM 호출 자체가 스킵돼야 한다

    def test_consolidate_facts_does_not_delete_rows_on_decay(self):
        # 쇠퇴는 확신만 낮추지, 행을 지우지 않는다 — 표시 상한이 알아서 가린다.
        from ABM.memory_compressor import consolidate_facts

        def fake_llm(messages, max_tokens=None, **kw):
            fid = int(re.search(r"\[id=(\d+)\]", messages[-1]["content"]).group(1))
            return json.dumps({"adjustments": [{"id": fid, "new_confidence": 0.1}]}), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            db.upsert_facts("s1", "a", [{"fact": "사소한 사실", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "다른 사실 1", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "다른 사실 2", "confidence": 0.5}], wave=0)
            db.upsert_facts("s1", "a", [{"fact": "다른 사실 3", "confidence": 0.5}], wave=0)
            applied = consolidate_facts("a", "a", "s1", db, fake_llm)
            facts = db.get_all_facts("s1", "a")

        self.assertEqual(applied, 1)      # 실제로 조정이 적용됐는지(스킵 아님) 확인
        self.assertEqual(len(facts), 4)   # 행 수는 그대로

    def test_count_compressions_tracks_per_agent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = self._db(tmp)
            self.assertEqual(db.count_compressions("s1", "a"), 0)
            db.log_compression("s1", "a", msg_count=5, wave=1)
            db.log_compression("s1", "a", msg_count=5, wave=2)
            db.log_compression("s1", "b", msg_count=5, wave=1)   # 다른 에이전트는 안 섞임
            self.assertEqual(db.count_compressions("s1", "a"), 2)
            self.assertEqual(db.count_compressions("s1", "b"), 1)

    def test_maybe_consolidate_triggers_every_nth_compression(self):
        from ABM.simulation._constants import _CONSOLIDATION_EVERY_N_COMPRESSIONS

        class _FakeAgent:
            name = "a"

        class _FakeDB:
            def __init__(self):
                self.counts = {}
            def count_compressions(self, sim_id, agent_key):
                return self.counts.get(agent_key, 0)
            def get_all_facts(self, sim_id, agent_key):
                return []   # _CONSOLIDATION_MIN_FACTS 미만 — consolidate_facts가 바로 스킵

        class _Sim:
            from ABM.simulation.step import _StepMixin
            _maybe_consolidate_facts = _StepMixin._maybe_consolidate_facts

            def __init__(self):
                self._db = _FakeDB()
                self._sim_id = "s1"
                self.llm_max_tokens = 512
                self.emitted = []
            def _emit(self, t, d):
                self.emitted.append((t, d))
            def _llm_for(self, key):
                return lambda messages, max_tokens=None, **kw: (
                    json.dumps({"adjustments": []}), "", {},
                )

        sim = _Sim()
        fired_at = []
        for n in range(1, _CONSOLIDATION_EVERY_N_COMPRESSIONS * 2 + 1):
            sim._db.counts["a"] = n
            sim.emitted.clear()
            sim._maybe_consolidate_facts(_FakeAgent(), "a", wave=n)
            if any(t == "consolidation_start" for t, _ in sim.emitted):
                fired_at.append(n)

        self.assertEqual(
            fired_at,
            [_CONSOLIDATION_EVERY_N_COMPRESSIONS, _CONSOLIDATION_EVERY_N_COMPRESSIONS * 2],
        )


class InterviewMemoryFactTrimTests(unittest.TestCase):
    """`format_full_memory()`(인터뷰 회고 블록)의 예산 초과 시 사실 정리 방향.

    `get_facts()`는 confidence **내림차순**으로 정렬해 돌려준다. 예산이 부족해
    사실을 덜어낼 때 앞을 자르면 거꾸로 가장 확신 높은 것부터 없어진다 —
    "확신이 낮은 것부터 생략"이라는 의도와 정반대였다.
    """

    def test_low_confidence_facts_are_dropped_first_under_tight_budget(self):
        # 이름에 "확신"이라는 단어를 넣지 않는다 — 생략 안내 문구 자체가
        # "확신이 낮은 사실 N건 생략"이라 부분 문자열 매칭이 안내 문구와
        # 헷갈릴 수 있다. 대신 순서로만 구분되는 고유한 이름을 쓴다.
        from backend.api.simulation.interview import format_full_memory

        facts = [
            {"fact": "코코아를 좋아한다", "confidence": 0.99},
            {"fact": "액션가면을 좋아한다", "confidence": 0.7},
            {"fact": "닌자 흉내를 즐긴다", "confidence": 0.3},
        ]
        memory = {"episodes": [], "facts": facts, "relationships": [], "self_state": ""}

        full = format_full_memory(memory)
        for f in facts:
            self.assertIn(f["fact"], full)

        # 하나도 못 들어갈 만큼 빡빡한 예산 — 그래도 남는 게 있다면 반드시
        # 확신이 가장 높은 것이어야 한다("코코아를 좋아한다"가 먼저 밀려나면
        # 방향이 거꾸로 된 것이다).
        from ABM.agent import _estimate_tokens
        budget = _estimate_tokens(full) - 1
        trimmed = format_full_memory(memory, token_budget=budget)
        self.assertIn("코코아를 좋아한다", trimmed)
        self.assertNotIn("닌자 흉내를 즐긴다", trimmed)


class MemoryCompressorPromptTests(unittest.TestCase):
    """압축 원문의 요일 구획 헤더 + episode/fact 시각 앵커의 결정론적 스탬핑.

    외부 평가서가 지적한 "episode wave 오염"(한 압축 배치의 모든 사건이 같은
    wave로 찍힘)의 근본 원인은 원문에 시각 정보가 아예 없어 LLM이 알 방법이
    없었던 것 — 이제 원문에 요일 구획이 붙고, 실제 저장값은 LLM에 묻지 않고
    코드가 못박는다.
    """

    def test_format_messages_groups_by_day_period_and_changes_on_day_rollover(self):
        from ABM.memory_compressor import _format_messages
        msgs = [
            {"role": "user",      "content": "A", "elapsed_minutes": 10},
            {"role": "assistant", "content": "B", "elapsed_minutes": 15},   # 같은 구획 — 헤더 안 반복
            {"role": "user",      "content": "C", "elapsed_minutes": 1500},  # 다음날 오전 — 새 헤더
        ]
        text = _format_messages(msgs, sim_start_minutes=0, start_weekday_idx=0)
        headers = [line for line in text.split("\n") if line.startswith("---")]
        self.assertEqual(headers, ["--- 1일차 월요일 오전 ---", "--- 2일차 화요일 오전 ---"])

    def test_format_sim_day_period_counts_days_from_sim_start(self):
        from ABM.simulation._constants import format_sim_day_period
        self.assertEqual(format_sim_day_period(0, start_weekday_idx=0), "1일차 월요일 오전")
        self.assertEqual(format_sim_day_period(13 * 60, start_weekday_idx=0), "1일차 월요일 오후")
        self.assertEqual(format_sim_day_period(1 * 1440, start_weekday_idx=0), "2일차 화요일 오전")
        self.assertEqual(format_sim_day_period(8 * 1440, start_weekday_idx=0), "9일차 화요일 오전")

    def test_day_period_header_disambiguates_the_same_weekday_across_weeks(self):
        # 요일만 쓰면 일주일이 지난 뒤의 같은 요일이 똑같은 라벨이 된다 —
        # 압축 LLM이 그 라벨을 그대로 옮겨 적으면(예: "화요일 저녁 메뉴는...")
        # 몇 주 뒤 같은 문구가 다시 나와 기억이 혼선된다. 일차를 앞에 붙여
        # 절대 안 겹치게 한다.
        from ABM.memory_compressor import _format_messages
        this_tuesday = {"role": "user", "content": "A", "elapsed_minutes": 1 * 1440}   # 2일차 화요일
        next_tuesday = {"role": "user", "content": "B", "elapsed_minutes": 8 * 1440}   # 9일차 화요일
        text = _format_messages([this_tuesday, next_tuesday], sim_start_minutes=0, start_weekday_idx=0)
        headers = [line for line in text.split("\n") if line.startswith("---")]
        self.assertEqual(headers, ["--- 2일차 화요일 오전 ---", "--- 9일차 화요일 오전 ---"])
        self.assertNotEqual(headers[0], headers[1])   # 둘 다 "화요일"이지만 라벨은 달라야 한다

    def test_existing_memory_recap_omits_importance_suffix_to_avoid_llm_echo(self):
        # 실측 버그: build_memory_block()의 "[중요도 N]" 접미사가 붙은 문장을
        # 압축 LLM에게 "기존 기억"으로 그대로 보여주면, 두 번째 압축부터 LLM이
        # 새로 쓰는 event 문장 끝에도 똑같은 "[중요도 N]" 텍스트를 따라 적는
        # 사례가 실제 시뮬레이션 결과에서 나왔다("... [중요도 2] [중요도 2]").
        # "기존과 중복 제외" 판단에는 중요도 숫자가 필요 없으므로 이 입력에서는
        # 아예 안 보여준다.
        from ABM.memory_compressor import _format_existing
        episodes = [{"event": "축구 골을 넣었다", "importance": 4, "elapsed_minutes": 0}]
        text = _format_existing(episodes, [], [], now_elapsed=0)
        self.assertIn("축구 골을 넣었다", text)
        self.assertNotIn("중요도", text)

    def test_build_memory_block_still_shows_importance_to_the_agent(self):
        # 최종 사용자(에이전트)에게 보이는 블록에는 여전히 중요도가 붙는다 —
        # 위 테스트는 "압축 LLM 입력"에서만 뺀 것이지 최종 렌더링을 바꾼 게 아니다.
        from ABM.db import SimDB
        from ABM.memory_compressor import build_memory_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            db.upsert_episodes("s1", "a", [{"event": "축구 골을 넣었다", "importance": 4}],
                               wave=1, elapsed_minutes=0)
            block = build_memory_block("s1", "a", db, now_elapsed=0)
        self.assertIn("[중요도 4]", block)

    def test_messages_without_elapsed_minutes_get_no_header(self):
        from ABM.memory_compressor import _format_messages
        msgs = [{"role": "user", "content": "A"}]
        text = _format_messages(msgs, sim_start_minutes=0, start_weekday_idx=0)
        self.assertNotIn("---", text)
        self.assertIn("[수신] A", text)

    def test_compress_stamps_now_elapsed_on_every_episode_ignoring_llm_wave_guess(self):
        from ABM.db import SimDB
        from ABM.memory_compressor import compress

        captured = {}

        def fake_llm(messages, max_tokens=None, **kw):
            captured["prompt"] = messages[-1]["content"]
            return json.dumps({
                "episodes": [
                    {"event": "아침을 먹었다", "importance": 2},
                    # LLM이 wave를 지어내도(옛 스키마 흔적·환각) 무시돼야 한다.
                    {"event": "학교에 갔다", "importance": 3, "wave": 999},
                ],
                "facts": [], "relationships": [], "self_state": "평온함",
            }), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            messages = [
                {"role": "user",      "content": "학교 가야지", "elapsed_minutes": 500},
                {"role": "assistant", "content": "네",          "elapsed_minutes": 500},
            ]
            compress(
                agent_name="a", agent_key="a", sim_id="s1", messages=messages, wave=7,
                db=db, llm=fake_llm,
                sim_start_minutes=350, start_weekday_idx=0, now_elapsed=520,
            )

        episodes = db.get_episodes("s1", "a")
        self.assertEqual(len(episodes), 2)
        for ep in episodes:
            self.assertEqual(ep["elapsed_minutes"], 520)   # LLM이 준 999가 아니라 now_elapsed
        self.assertIn("월요일", captured["prompt"])          # 요일 구획 헤더가 실제로 붙었다

    def test_compress_stamps_facts_with_now_elapsed_too(self):
        from ABM.db import SimDB
        from ABM.memory_compressor import compress

        def fake_llm(messages, max_tokens=None, **kw):
            return json.dumps({
                "episodes": [], "relationships": [], "self_state": "평온함",
                "facts": [{"fact": "매운 음식을 좋아한다", "confidence": 0.9}],
            }), "", {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = SimDB(os.path.join(tmp, "sim.db"))
            messages = [{"role": "user", "content": "x", "elapsed_minutes": 200}]
            compress(
                agent_name="a", agent_key="a", sim_id="s1", messages=messages, wave=2,
                db=db, llm=fake_llm, now_elapsed=200,
            )

        row = db._conn().execute(
            "SELECT elapsed_minutes FROM semantic_memory WHERE sim_id='s1' AND agent_key='a'"
        ).fetchone()
        self.assertEqual(row["elapsed_minutes"], 200)


class MemoryDbMigrationTests(unittest.TestCase):
    """`episodic_memory`/`semantic_memory`에 `elapsed_minutes` 컬럼이 없는 기존
    DB 파일도(이 기능 이전에 생성됨) 안전하게 추가 마이그레이션된다.
    """

    def test_migrate_adds_elapsed_minutes_to_pre_existing_tables(self):
        import sqlite3
        from ABM.db.schema import SCHEMA, migrate

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(path)
            conn.executescript(SCHEMA)   # 다른 테이블은 이미 최신 스키마
            # episodic_memory/semantic_memory만 이 기능 이전 버전으로 되돌려
            # "옛 DB 파일" 상황을 재현한다.
            conn.executescript("""
                DROP TABLE episodic_memory;
                CREATE TABLE episodic_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, sim_id TEXT, agent_key TEXT,
                    wave INTEGER, event TEXT NOT NULL, participants TEXT,
                    importance INTEGER DEFAULT 3, created_at REAL NOT NULL
                );
                DROP TABLE semantic_memory;
                CREATE TABLE semantic_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, sim_id TEXT, agent_key TEXT,
                    fact TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0,
                    source_wave INTEGER, prev_fact TEXT, prev_confidence REAL,
                    updated_at REAL NOT NULL
                );
            """)
            conn.commit()

            migrate(conn)

            ep_cols  = {r[1] for r in conn.execute("PRAGMA table_info(episodic_memory)").fetchall()}
            sem_cols = {r[1] for r in conn.execute("PRAGMA table_info(semantic_memory)").fetchall()}
            self.assertIn("elapsed_minutes", ep_cols)
            self.assertIn("elapsed_minutes", sem_cols)
            conn.close()


class MemoryCompressionIntegrationTests(unittest.TestCase):
    """실제 wave 루프(Simulation.run)를 통해 압축이 일어날 때도 elapsed_minutes가
    벽시계 기준으로 정확히 꽂히는지 — 단위 테스트가 아니라 실제 배선 확인.
    """

    # 900이었으나 enter_state 계약 힌트(build_state_hint)가 "상태 중 개입 시
    # 유지/해제 판단" 규칙을 얻으며 기본 state_categories가 켜진 시스템 프롬프트가
    # 커져, 메모리가 거의 비어 있어도(len=1) 900을 넘겨 트림만 반복하고 압축까지
    # 못 가는 현상이 생겼다 — 압축이 실제로 몇 차례 일어날 여유를 주도록 올림.
    def _sim(self, tmp, token_limit=1200):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from ABM.db import SimDB

        cats = [{"id": "scene", "label": "장면", "min_minutes": 30, "max_minutes": 30}]

        def llm(messages, max_tokens=None, **kw):
            sys_text = messages[0].get("content", "") if messages else ""
            if "기억 정리 도우미" in sys_text:
                return json.dumps({
                    "episodes": [{"event": "가족과 대화를 나눴다", "importance": 3}],
                    "facts": [], "relationships": [], "self_state": "평온함",
                }), "", {}
            if "시간 관찰자" in sys_text:
                return json.dumps({"category": "scene", "reason": "x"}), "", {}
            return json.dumps({
                "content": "안녕하세요 오늘도 좋은 하루입니다 다들 잘 지내고 있나요",
                "action_note": "웃으며 손을 흔든다", "target": "all",
                "move_to": None, "update_appearance": None,
            }), "", {}

        db = SimDB(os.path.join(tmp, "sim.db"))
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=token_limit) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] t"}], tmp,
            llm=llm, time_mode="variable", time_categories=cats,
            sim_start_time="09:00", db=db, sim_id="s1",
        )
        sim._emit = lambda t, d: None
        return sim, db

    def test_compressed_episode_elapsed_minutes_tracks_the_wave_clock(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            sim, db = self._sim(tmp)
            sim.run("a", max_waves=20, step_delay=0.0, resume_wave={"a": [], "b": []})

            episodes = db.get_episodes("s1", "a") + db.get_episodes("s1", "b")
            self.assertTrue(episodes, "압축이 한 번도 안 일어남 — token_limit 조정 필요")
            for ep in episodes:
                self.assertIsNotNone(ep["elapsed_minutes"])
                # 카테고리가 min=max=30분 고정이라 경과분은 항상 30의 배수다.
                # wave 번호를 그대로 찍었다면(옛 버그) 이 불변식이 broken이다.
                self.assertEqual(ep["elapsed_minutes"] % 30, 0)
                self.assertGreater(ep["elapsed_minutes"], 20)   # wave 수(≤20)보다 훨씬 큼


class AppearanceReunionTests(unittest.TestCase):
    """외모 인지 — 본인 현재 모습 표시 + 재회 시 1회 알림 (location.py `_seen_visual`).

    빈틈: 외모 변경 씬은 변경 순간 같은 방 사람에게만 1회 간다. 안방에서 갈아입은
    아빠가 거실로 오면 가족은 "도착했다"만 받고, [이 자리의 사람들]은 아는 사람의
    외모를 보여주지 않아 영영 모른다. 재회 알림은 관찰자의 **다음 턴** incoming 에만
    얹는다(턴을 새로 만들지 않음) — 기록(seen)은 턴 성공 시 갱신.
    """

    GRAPH = [
        {"name": "안방", "connects_to": ["거실"]},
        {"name": "거실", "connects_to": ["안방", "옥상"]},
        {"name": "옥상", "connects_to": ["거실"], "is_exterior": True},
    ]
    NEW = "편한 티셔츠와 트레이닝 바지 차림"

    def _build(self, tmp, script, locations, visuals, groups=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        groups = groups or {"d": ["가족"], "k": ["가족"]}
        rels, extra = _groups_to_relationships(groups, anchor_location="옥상")
        locations = {**locations, **extra}
        visuals   = {**visuals, **{k: "" for k in extra}}
        keys = list(groups) + list(extra)
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in keys}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script),
            agent_locations=locations, agent_visuals=visuals,
            agent_relationships=rels, location_graph=self.GRAPH,
            name_aliases={"신영식": "d", "짱아": "k"}, **kw,
        )
        sim._emit = lambda t, d: None
        return sim

    @staticmethod
    def _mem_scenes(sim, key, needle="다시 보니"):
        return [m["content"] for m in sim.agents[key].memory
                if needle in str(m.get("content", ""))]

    # ── 1. 본인 현재 모습 + 계약 ────────────────────────────────────────────

    def test_situation_shows_own_appearance_only_when_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                              {"d": "정장 차림", "k": ""})
            known, strangers = sim._compute_wave_targets("d")
            text = sim._build_situation_context("d", known, strangers)
            self.assertIn("현재 내 모습: 정장 차림", text)
            known, strangers = sim._compute_wave_targets("k")
            self.assertNotIn("현재 내 모습", sim._build_situation_context("k", known, strangers))
            # 외부 공간에서도 보인다.
            sim._agent_location["d"] = "옥상"
            self.assertIn("현재 내 모습: 정장 차림",
                          sim._build_situation_context("d", [], []))

    def test_contract_asks_for_full_appearance(self):
        from ABM.prompt_contract import DEFAULT_OUTPUT_FORMAT_TEMPLATE as T
        self.assertIn("현재 내 모습", T)
        self.assertIn("전체 모습", T)
        self.assertIn("옷차림", T)

    # ── 2. 재회 알림 ─────────────────────────────────────────────────────────

    def test_reunion_notice_once_after_change_in_other_room(self):
        # 아빠(d)가 안방에서 갈아입고 거실로 온다. 짱아(k)는 거실에서 변화를 못 봤다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"d": [{"content": "갈아입자.", "target": "self",
                        "update_appearance": self.NEW, "move_to": "거실"}],
                 "k": [{"content": "음.", "target": "self"}]},
                {"d": "안방", "k": "거실"}, {"d": "정장 차림", "k": "교복"},
            )
            sim.run("d", max_waves=1, step_delay=0.0, resume_wave={"d": [], "k": []})
            self.assertEqual(sim._agent_location["d"], "거실")
            # 변경 순간 자리에 없었다 — 외모 변경 씬 없음, 도착 알림만.
            k_in = [m["content"] for m in sim._pending_wave.get("k", [])]
            self.assertIn("[씬] 신영식이(가) 이곳에 도착했다.", k_in)
            self.assertFalse(any("외모가 변했다" in c for c in k_in))
            self.assertEqual(sim._seen_visual["k"]["d"], "정장 차림")

            sim.run("d", max_waves=1, step_delay=0.0,
                    resume_wave={"k": sim._pending_wave.get("k", [])})
            self.assertEqual(
                self._mem_scenes(sim, "k"),
                [f"[씬] 다시 보니 신영식의 모습이 달라져 있다: {self.NEW}"],
            )
            self.assertEqual(sim._seen_visual["k"]["d"], self.NEW)

            # 다음 턴엔 반복되지 않는다.
            sim.run("d", max_waves=1, step_delay=0.0, resume_wave={"k": []})
            self.assertEqual(len(self._mem_scenes(sim, "k")), 1)

    def test_witness_of_change_gets_no_duplicate_reunion(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"d": [{"content": "갈아입자.", "target": "self",
                        "update_appearance": self.NEW}],
                 "k": [{"content": "음.", "target": "self"}]},
                {"d": "거실", "k": "거실"}, {"d": "정장 차림", "k": ""},
            )
            sim.run("d", max_waves=1, step_delay=0.0, resume_wave={"d": [], "k": []})
            self.assertEqual(
                [m["content"] for m in sim._pending_wave.get("k", [])
                 if m["speaker"] == "씬"],
                [f"[씬] 신영식의 외모가 변했다: {self.NEW}"],
            )
            sim.run("d", max_waves=1, step_delay=0.0,
                    resume_wave={"k": sim._pending_wave.get("k", [])})
            self.assertEqual(self._mem_scenes(sim, "k"), [])

    def test_no_notice_when_appearance_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp,
                {"d": [{"content": "간다.", "target": "self", "move_to": "거실"}],
                 "k": [{"content": "음.", "target": "self"}]},
                {"d": "안방", "k": "거실"}, {"d": "정장 차림", "k": ""},
            )
            sim.run("d", max_waves=1, step_delay=0.0, resume_wave={"d": [], "k": []})
            sim.run("d", max_waves=1, step_delay=0.0,
                    resume_wave={"k": sim._pending_wave.get("k", [])})
            self.assertEqual(self._mem_scenes(sim, "k"), [])

    def test_stranger_reunion_uses_stranger_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                              {"d": "검은 코트", "k": ""},
                              groups={"d": ["g1"], "k": ["g2"]})
            # 같은 방에서 시작 → 시드됨. d가 안방에서 갈아입고, k가 안방으로 찾아옴
            # (k의 이동이라 d의 도착 알림이 없다 — 재회 알림만이 변화를 알린다).
            self.assertEqual(sim._seen_visual["k"]["d"], "검은 코트")
            sim._agent_location["d"] = "안방"
            sim._agent_visual["d"] = "빨간 코트"
            sim._agent_location["k"] = "안방"
            msgs, updates = sim._reunion_appearance_notices("k", 0)
            self.assertEqual(
                [m["content"] for m in msgs],
                ['[씬] 다시 보니 낯선 이(ID: "stranger_1")의 모습이 달라져 있다: 빨간 코트'],
            )
            self.assertNotIn("신영식", msgs[0]["content"])
            self.assertEqual(updates, {"d": "빨간 코트"})
            # 계산만으로는 기록하지 않는다(턴 성공 시 커밋).
            self.assertEqual(sim._seen_visual["k"]["d"], "검은 코트")

    def test_first_sight_is_silent_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "안방", "k": "거실"},
                              {"d": "검은 코트", "k": ""},
                              groups={"d": ["g1"], "k": ["g2"]})
            self.assertNotIn("d", sim._seen_visual["k"])   # 모르는 사이·다른 방
            sim._agent_location["k"] = "안방"
            msgs, updates = sim._reunion_appearance_notices("k", 0)
            self.assertEqual(msgs, [])
            self.assertEqual(updates, {"d": "검은 코트"})

    def test_exterior_traveling_and_sleep_observers_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                              {"d": "정장 차림", "k": ""})
            sim._agent_visual["d"] = self.NEW
            # 기준: 같은 방·깨어 있음 → 알림.
            self.assertEqual(len(sim._reunion_appearance_notices("k", 0)[0]), 1)
            # 수면 중인 관찰자는 못 본다(기록도 미룸).
            sim._agent_status["k"] = {"state": "sleep", "until_elapsed": 100}
            self.assertEqual(sim._reunion_appearance_notices("k", 0), ([], {}))
            del sim._agent_status["k"]
            # 대상이 이동 중이면 아직 그 방에 없다.
            sim._agent_status["d"] = {"state": "traveling", "until_elapsed": 100,
                                      "arrival_location": "거실"}
            self.assertEqual(sim._reunion_appearance_notices("k", 0), ([], {}))
            del sim._agent_status["d"]
            # 외부 공간은 격리.
            sim._agent_location["k"] = "옥상"
            sim._agent_location["d"] = "옥상"
            self.assertEqual(sim._reunion_appearance_notices("k", 0), ([], {}))

    def test_reunion_does_not_create_turn(self):
        # 변한 d와 같은 방에 있어도 k에게 턴이 없으면 알림도 기록도 없다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(
                tmp, {"d": [{"content": "음.", "target": "self"}],
                      "k": [{"content": "음.", "target": "self"}]},
                {"d": "거실", "k": "거실"}, {"d": "정장 차림", "k": ""},
            )
            sim._agent_visual["d"] = self.NEW
            sim.run("d", max_waves=1, step_delay=0.0, resume_wave={"d": []})
            self.assertEqual(self._mem_scenes(sim, "k"), [])
            self.assertEqual(sim._seen_visual["k"]["d"], "정장 차림")

    def test_failed_turn_does_not_consume_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                              {"d": "정장 차림", "k": ""})
            sim._agent_visual["d"] = self.NEW
            sim._llm = lambda *a, **k: (None, "", {})
            sim._llm_for = lambda key: sim._llm
            res = sim._step_agent("k", 0, 0, 0, [])
            self.assertFalse(res["success"])
            self.assertEqual(sim._seen_visual["k"]["d"], "정장 차림")
            self.assertEqual(self._mem_scenes(sim, "k"), [])

    # ── 3. 재개 스냅샷 ───────────────────────────────────────────────────────

    def test_seen_visual_survives_resume_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                              {"d": "정장 차림", "k": ""})
            sim._agent_visual["d"] = self.NEW   # k는 아직 못 봄
            state = sim.export_agent_state()
            self.assertEqual(state["k"]["seen_visual"], {"d": "정장 차림"})
            fresh = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                                {"d": "정장 차림", "k": ""})
            fresh.restore_agent_state(state)
            self.assertEqual(fresh._seen_visual["k"], {"d": "정장 차림"})
            self.assertEqual(len(fresh._reunion_appearance_notices("k", 0)[0]), 1)

            # 구버전 스냅샷(seen_visual 없음) → 복원된 외모로 다시 시드, 거짓 알림 없음.
            old = {k: {kk: vv for kk, vv in v.items() if kk != "seen_visual"}
                   for k, v in state.items()}
            legacy = self._build(tmp, {}, {"d": "거실", "k": "거실"},
                                 {"d": "정장 차림", "k": ""})
            legacy.restore_agent_state(old)
            self.assertEqual(legacy._seen_visual["k"], {"d": self.NEW})
            self.assertEqual(legacy._reunion_appearance_notices("k", 0), ([], {}))


class MemoryTimeAnchorTests(unittest.TestCase):
    """압축 전(raw) 메모리의 시간 앵커 (location.py `_time_anchor_notice`).

    빈틈: 압축된 구조화 기억은 `elapsed_minutes` + `format_sim_day_period` 헤더로
    "며칠차 언제 일인지"를 알지만, 아직 압축되지 않은 최근 대화에는 시간 정보가
    전혀 없다(`Agent.build_messages()`가 LLM 호출 직전에 벗겨낸다). 매 메시지에
    타임스탬프를 붙이는 대신 **문턱값 이상 점프** 또는 **자정 경계**에서만 라벨
    한 줄을 남긴다. 기록은 턴 성공 시에만 커밋한다(재회 알림과 같은 실패-안전).
    """

    def _build(self, tmp, *, script=None, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation

        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=4096) for k in ("a", "b")}
        sim = Simulation(
            agents, [{"role": "user", "content": "[배경] 테스트"}], tmp,
            llm=_ScriptedLLM(script or {"a": [{"content": "음.", "target": "self"}],
                                        "b": [{"content": "음.", "target": "self"}]}),
            # variable 모드면 `_current_elapsed_minutes`가 `_elapsed_minutes`를 그대로
            # 돌려주므로 테스트가 "지금 몇 분 지났나"를 한 줄로 조작할 수 있다.
            time_mode="variable",
            name_aliases={"에이": "a", "비": "b"}, **kw,
        )
        sim._emit = lambda t, d: None
        return sim

    @staticmethod
    def _anchors(sim, key):
        return [m["content"] for m in sim.agents[key].memory
                if str(m.get("content", "")).startswith(("[시간]", "[날짜 변경]"))]

    # ── 1. 문턱값 판정 ────────────────────────────────────────────────────────

    def test_no_marker_below_threshold_same_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            sim._agent_time_anchor_seen["a"] = 0
            # 30분 < 45분, 자정도 안 넘었다 → 마커 없음. 커밋값은 그래도 갱신된다.
            self.assertEqual(sim._time_anchor_notice("a", 30), ([], 30))

    def test_marker_at_threshold_has_exact_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="09:00", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            sim._agent_time_anchor_seen["a"] = 0
            # 경계값(정확히 문턱값)도 마커가 붙는다(`>=`).
            self.assertEqual(sim._time_anchor_notice("a", 45)[0][0]["content"],
                             "[시간] 1일차 월요일 오전 9시 45분")
            # 같은 날 큰 점프 — 09:00 + 600분 = 19:00.
            msgs, commit = sim._time_anchor_notice("a", 600)
            self.assertEqual(msgs, [{"speaker": "씬", "action_note": "",
                                     "content": "[시간] 1일차 월요일 오후 7시 00분"}])
            self.assertEqual(commit, 600)
            # 계산만으로는 기록하지 않는다(턴 성공 시 커밋).
            self.assertEqual(sim._agent_time_anchor_seen["a"], 0)

    def test_day_boundary_marker_ignores_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="23:50", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            sim._agent_time_anchor_seen["a"] = 0
            # 23:50 → 다음날 00:10 = 20분. 문턱값(45) 미달이지만 자정을 넘었다.
            msgs, commit = sim._time_anchor_notice("a", 20)
            self.assertEqual([m["content"] for m in msgs],
                             ["[날짜 변경] 2일차 화요일 오전 0시 10분"])
            self.assertEqual(commit, 20)

    def test_threshold_zero_means_day_boundary_only(self):
        # 문턱값 0 = "경과분 조건 끔"(UI·스키마·문서가 약속한 의미). `>=` 비교만
        # 두면 0 이 항상 참이 되어 **매 턴** 마커가 붙는다 — 이 기능이 피하려던
        # "바뀌면 기록 = 매번 기록" 실패 모드가 그대로 재현된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="22:00", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=0)
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])   # 시드(0분)
            # 같은 날 안에서 시간이 계속 흘러도(1분·30분·110분) 마커가 전혀 없다.
            for turn, elapsed in enumerate((1, 31, 110), start=1):
                sim._elapsed_minutes = elapsed
                self.assertTrue(sim._step_agent("a", 0, 0, turn, [])["success"])
                self.assertEqual(self._anchors(sim, "a"), [],
                                 f"elapsed={elapsed} 에서 마커가 붙었다")
            # 자정을 넘는 순간에만 붙는다 — 22:00 + 125분 = 다음날 00:05.
            sim._elapsed_minutes = 125
            self.assertTrue(sim._step_agent("a", 0, 0, 4, [])["success"])
            self.assertEqual(self._anchors(sim, "a"),
                             ["[날짜 변경] 2일차 화요일 오전 0시 05분"])

    def test_day_label_matches_compression_header_formula(self):
        # 일차 공식이 압축 헤더(`format_sim_day_period`)와 갈라지면 몇 주 뒤
        # 두 라벨이 서로 다른 날짜를 가리킨다.
        from ABM.simulation._constants import format_sim_day_period
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="09:00", sim_start_weekday="thu",
                              memory_time_anchor_enabled=True)
            for elapsed in (0, 60, 1440, 1441, 14400, 40320):
                total = sim._sim_start_minutes + elapsed
                header = format_sim_day_period(total, sim._sim_start_weekday_idx)
                label  = sim._time_anchor_label(total)
                # "N일차 요일" 까지가 두 포맷의 공통 접두사다(라벨은 분까지, 헤더는 오전/오후).
                self.assertTrue(label.startswith(" ".join(header.split()[:2])),
                                f"{label!r} vs {header!r}")

    # ── 2. 기본값 off · 첫 턴 시드 ────────────────────────────────────────────

    def test_disabled_by_default_even_on_huge_jump(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp)   # 인자 생략 = 기존 시나리오
            self.assertFalse(sim._memory_time_anchor_enabled)
            sim._agent_time_anchor_seen["a"] = 0
            # 꺼져 있으면 추적 dict 도 건드리지 않는다(커밋값 None).
            self.assertEqual(sim._time_anchor_notice("a", 100000), ([], None))
            sim._elapsed_minutes = 100000
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])
            self.assertEqual(self._anchors(sim, "a"), [])
            self.assertEqual(sim._agent_time_anchor_seen["a"], 0)

    def test_first_turn_is_silent_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            self.assertNotIn("a", sim._agent_time_anchor_seen)
            # 비교할 과거 시점이 없다 — 큰 경과분이어도 마커 없이 시드만.
            self.assertEqual(sim._time_anchor_notice("a", 5000), ([], 5000))
            sim._elapsed_minutes = 5000
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])
            self.assertEqual(self._anchors(sim, "a"), [])
            self.assertEqual(sim._agent_time_anchor_seen["a"], 5000)

    # ── 3. 턴 통합 · 실패 롤백 ───────────────────────────────────────────────

    def test_marker_injected_into_memory_on_successful_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="09:00", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])   # 시드
            sim._elapsed_minutes = 600
            self.assertTrue(sim._step_agent("a", 0, 0, 1, [])["success"])
            # "씬" 화자라 화자 이름이 덧붙지 않는다(`_inject_incoming`).
            self.assertEqual(self._anchors(sim, "a"),
                             ["[시간] 1일차 월요일 오후 7시 00분"])
            # 기준이 갱신됐으므로 바로 다음 턴엔 반복되지 않는다.
            sim._elapsed_minutes = 610
            self.assertTrue(sim._step_agent("a", 0, 0, 2, [])["success"])
            self.assertEqual(len(self._anchors(sim, "a")), 1)

    def test_anchor_precedes_this_wave_utterances(self):
        # 마커는 이번 wave에 들은 발화 **앞**에 와야 한다 — 뒤에 붙으면 나중에
        # 다시 읽을 때 방금 들은 말이 이전(공백 전) 시간대에 속한 것처럼 보인다.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="09:00", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])   # 시드
            before = len(sim.agents["a"].memory)
            sim._elapsed_minutes = 600                                      # 10시간 공백
            heard = [{"speaker": "b", "action_note": "", "content": "안녕"}]
            self.assertTrue(sim._step_agent("a", 0, 0, 1, heard)["success"])
            injected = [str(m.get("content", "")) for m in sim.agents["a"].memory[before:]]
            self.assertEqual(injected[0], "[시간] 1일차 월요일 오후 7시 00분")
            self.assertTrue(injected[1].startswith("[b] 안녕"), injected)

    def test_anchor_precedes_reunion_notice(self):
        # "시간이 지났다" → "누구를 다시 본다" 순서.
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            sim._agent_visual["b"] = "정장 차림"
            sim._seed_seen_visual()
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])   # 시드
            sim._agent_visual["b"] = "편한 티셔츠 차림"
            sim._elapsed_minutes = 600
            self.assertTrue(sim._step_agent("a", 0, 0, 1, [])["success"])
            scenes = [m["content"] for m in sim.agents["a"].memory
                      if str(m.get("content", "")).startswith(("[시간]", "[씬]"))]
            self.assertTrue(scenes[0].startswith("[시간]"), scenes)
            self.assertTrue(any("다시 보니" in s for s in scenes), scenes)

    def test_failed_turn_does_not_consume_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = self._build(tmp, sim_start_time="09:00", sim_start_weekday="mon",
                              memory_time_anchor_enabled=True,
                              memory_time_anchor_threshold_minutes=45)
            self.assertTrue(sim._step_agent("a", 0, 0, 0, [])["success"])   # 시드(0분)
            ok_llm = sim._llm
            sim._llm = lambda *a, **k: (None, "", {})
            sim._llm_for = lambda key: sim._llm
            sim._elapsed_minutes = 600
            self.assertFalse(sim._step_agent("a", 0, 0, 1, [])["success"])
            # 롤백 — 메모리에도 안 남고 기준도 안 움직였다.
            self.assertEqual(self._anchors(sim, "a"), [])
            self.assertEqual(sim._agent_time_anchor_seen["a"], 0)
            # 다음(성공) 턴에 다시 판정된다.
            sim._llm = ok_llm
            sim._llm_for = lambda key: ok_llm
            self.assertTrue(sim._step_agent("a", 0, 0, 2, [])["success"])
            self.assertEqual(self._anchors(sim, "a"),
                             ["[시간] 1일차 월요일 오후 7시 00분"])
            self.assertEqual(sim._agent_time_anchor_seen["a"], 600)


if __name__ == "__main__":
    unittest.main()


class CommunicationChannelTests(unittest.TestCase):
    """소통 채널 — 문 너머 대화(talk_through_doors)·휴대폰 메시지(phone_messages). 둘 다 시나리오 토글, 기본 off.

    지도: 구역 "집" 안에 안방—거실—누나방(안방·누나방은 서로 안 붙음), 거실에 붙은 구역 없는 화장실, 거실에 붙은
    외부 공간 마당(구역 표기가 있어도 외부 공간은 제외), 거실에 붙은 다른 구역 옆집.
    """

    GRAPH = [
        {"name": "안방",   "connects_to": ["거실"], "zone": "집"},
        {"name": "거실",   "connects_to": ["안방", "누나방", "화장실", "마당", "옆집"], "zone": "집"},
        {"name": "누나방", "connects_to": ["거실"], "zone": "집"},
        {"name": "화장실", "connects_to": ["거실"]},
        {"name": "마당",   "connects_to": ["거실"], "zone": "집", "is_exterior": True},
        {"name": "옆집",   "connects_to": ["거실"], "zone": "이웃"},
    ]

    def _sim(self, tmp, script, locs, *, doors=True, phone=False, **kw):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        agents = {k: Agent(k, f"너는 {k}다.", tmp, token_limit=8192) for k in script}
        kw.setdefault("time_mode", "fixed")
        kw.setdefault("time_per_wave", 10)
        sim = Simulation(agents, [{"role": "user", "content": "x"}], tmp, llm=_ScriptedLLM(script),
                         agent_locations=dict(locs), location_graph=[dict(n) for n in self.GRAPH],
                         talk_through_doors=doors, phone_messages=phone, **kw)
        ev = []
        sim._emit = lambda t, d: ev.append((t, d))
        return sim, ev

    def _run(self, sim, waves, start=None):
        """첫 wave 는 상태(수면 등)에 묶이지 않은 전원이 턴을 받는다(잠든 사람을 첫 wave 에 깨우지 않게)."""
        turns = NaturalStatusExpiryTests._record_turns(sim)
        sim.run(start or next(iter(sim.agents)), max_waves=waves, step_delay=0, starvation_waves=99,
                resume_wave={k: [] for k in sim.agents if k not in sim._agent_status})
        return turns

    @staticmethod
    def _inc(turns, key, wave):
        return [m for w, k, inc in turns if k == key and w == wave for m in inc]

    # ── 문 너머 대화 ──────────────────────────────────────────────────────────

    def test_door_adjacency_is_one_hop_same_zone_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"a": [{}]}, {"a": "안방"})
            adj = sim._door_adjacent
            self.assertTrue(adj("안방", "거실") and adj("거실", "안방") and adj("거실", "누나방"))
            self.assertFalse(adj("안방", "누나방"))          # 두 칸 — 바로 붙지 않음
            self.assertFalse(adj("거실", "화장실"))          # 구역 없는 장소
            self.assertFalse(adj("거실", "마당"))            # 외부 공간(구역 표기가 있어도)
            self.assertFalse(adj("거실", "옆집"))            # 구역 경계
            self.assertFalse(adj("거실", "거실"))
            off, _ = self._sim(tmp, {"a": [{}]}, {"a": "안방"}, doors=False)
            self.assertFalse(off._door_adjacent("안방", "거실"))

    def test_door_speech_delivered_tagged_wakes_sleeper_and_records_edge(self):
        script = {"a": [{"content": "일어나!", "target": ["b", "c"], "action_note": "문을 두드린다"}, {}],
                  "b": [{}], "c": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "거실", "c": "누나방"})
            sim._agent_status["b"] = {"state": "sleep", "until_elapsed": 999}
            turns = self._run(sim, waves=2, start="a")
        got = self._inc(turns, "b", 1)
        self.assertEqual([(m["speaker"], m["content"], m["action_note"]) for m in got],
                         [("a (방문 너머로)", "일어나!", "")])     # 들리기만 — 행동은 안 감
        self.assertEqual(self._inc(turns, "c", 1), [])            # 누나방은 안방과 안 붙음
        self.assertEqual([(d["speaker"], d["target"], d["from"], d["location"])
                          for t, d in ev if t == "door_delivery"], [("a", "b", "안방", "거실")])
        door_edges = [e for e in sim.edges if e.get("door")]
        self.assertEqual([(e["source"], e["target"]) for e in door_edges], [("a", "b")])
        self.assertIn("door_delivery", __import__("ABM.simulation.core", fromlist=["x"])._PERSIST_EVENTS)

    def test_broadcast_from_a_room_alone_reaches_awake_people_through_the_door(self):
        """혼자 있는 방에서 all 로 외친 말은 문 너머 깨어 있는 사람에게 간다(case2 2177b753 W961~989)."""
        script = {"a": [{"content": "엄마!! 아빠!! 나 여기 있어!!", "target": ["all"]}, {}],
                  "b": [{}], "c": [{}], "d": [{}]}
        locs = {"a": "안방", "b": "거실", "c": "거실", "d": "누나방"}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, locs)
            sim._agent_status["c"] = {"state": "sleep", "until_elapsed": 999}
            turns = self._run(sim, waves=2, start="a")
        got = self._inc(turns, "b", 1)
        self.assertEqual([(m["speaker"], m["content"]) for m in got],
                         [("a (방문 너머로)", "엄마!! 아빠!! 나 여기 있어!!")])
        self.assertEqual(self._inc(turns, "c", 1), [])            # 방송은 잠든 사람을 깨우지 않는다
        self.assertEqual(self._inc(turns, "d", 1), [])            # 누나방은 안방과 안 붙음
        self.assertEqual([(d["speaker"], d["target"]) for t, d in ev if t == "door_delivery"], [("a", "b")])
        self.assertEqual([(e["source"], e["target"]) for e in sim.edges if e.get("door")], [("a", "b")])

    def test_spatial_broadcast_through_door_skips_sleepers_even_as_overheard(self):
        """spatial 이어도 all 방송은 문 너머 방의 잠든 사람에게 엿듣기 보류분으로 쌓이지 않는다(Codex P2)."""
        script = {"a": [{"content": "hello", "target": ["all"]}, {}], "b": [{}], "c": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, script, {"a": "안방", "b": "거실", "c": "거실"}, perception_mode="spatial")
            sim._agent_status["c"] = {"state": "sleep", "until_elapsed": 999}
            turns = self._run(sim, waves=2, start="a")
        self.assertEqual([m["content"] for m in self._inc(turns, "b", 1)], ["hello"])
        self.assertFalse(sim._agent_status["c"].get("held_incoming"))
        self.assertEqual(self._inc(turns, "c", 1), [])

    def test_broadcast_with_company_stays_in_the_room(self):
        """같은 방에 누가 있으면 all 은 그 방 한정이다 — 거실 대화가 옆방으로 새지 않는다."""
        script = {"a": [{"content": "밥 먹자", "target": ["all"]}, {}], "x": [{}], "b": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "거실", "x": "거실", "b": "안방"})
            turns = self._run(sim, waves=2, start="a")
        self.assertTrue(any(m.get("content") == "밥 먹자" for m in self._inc(turns, "x", 1)))
        self.assertFalse(any(m.get("content") == "밥 먹자" for m in self._inc(turns, "b", 1)))
        self.assertFalse([t for t, _ in ev if t == "door_delivery"])

    def test_broadcast_alone_not_through_doors_when_toggle_off_or_from_exterior(self):
        with tempfile.TemporaryDirectory() as tmp:
            off, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "안방", "b": "거실"}, doors=False)
            self.assertEqual(off._resolve_door_targets(["all"], "a"), [])
            on, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "마당", "b": "거실"})
            self.assertEqual(on._resolve_door_targets(["all"], "a"), [])
            on2, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "안방", "b": "거실"})
            self.assertEqual(on2._resolve_door_targets(["ALL"], "a"), ["b"])
            self.assertEqual(on2._resolve_door_targets(["all", "b"], "a"), ["b"])   # 중복 없음

    def test_toggle_off_keeps_same_room_only(self):
        script = {"a": [{"content": "일어나!", "target": ["b"]}, {}], "b": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "거실"}, doors=False)
            turns = self._run(sim, waves=2, start="a")
        self.assertFalse(any(m.get("content") == "일어나!" for m in self._inc(turns, "b", 1)))
        self.assertFalse([t for t, _ in ev if t == "door_delivery"])

    def test_door_excludes_zoneless_exterior_other_zone_and_traveling(self):
        cases = {"화장실": None, "마당": None, "옆집": None, "거실": "traveling"}
        for loc, state in cases.items():
            with self.subTest(loc=loc), tempfile.TemporaryDirectory() as tmp:
                script = {"a": [{"content": "거기 있어?", "target": ["b"]}, {}], "b": [{}]}
                start = "거실" if loc != "거실" else "안방"
                sim, ev = self._sim(tmp, script, {"a": start, "b": loc})
                if state:
                    sim._agent_status["b"] = {"state": "traveling", "until_elapsed": 999, "arrival_location": "거실"}
                self._run(sim, waves=1, start="a")
                self.assertFalse([t for t, _ in ev if t == "door_delivery"])
        # 화자가 이동 중이어도 안 된다.
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, {"a": [{"content": "x", "target": ["b"]}], "b": [{}]}, {"a": "안방", "b": "거실"})
            sim._agent_status["a"] = {"state": "traveling", "until_elapsed": 999, "arrival_location": "안방"}
            self.assertEqual(sim._resolve_door_targets(["b"], "a"), [])

    def test_overhearing_scope_both_rooms_in_spatial_only(self):
        script = {"a": [{"content": "밥 먹자", "target": ["b"]}, {}], "b": [{}], "x": [{}], "y": [{}], "z": [{}]}
        locs = {"a": "안방", "x": "안방", "b": "거실", "y": "거실", "z": "누나방"}
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, script, locs, perception_mode="spatial")
            turns = self._run(sim, waves=2, start="a")
        heard = {k: [m for m in self._inc(turns, k, 1) if m.get("content") == "밥 먹자"] for k in "bxyz"}
        self.assertEqual(heard["b"][0]["speaker"], "a (방문 너머로)")
        self.assertEqual(len(heard["x"]), 1)                          # 화자 방의 제3자(기존 엿듣기)
        self.assertNotIn("방문 너머로", heard["x"][0]["speaker"])
        self.assertEqual(len(heard["y"]), 1)                          # 타깃 방의 제3자 — 문 너머로 엿들음
        self.assertTrue(heard["y"][0]["speaker"].endswith("(방문 너머로)"))
        self.assertIn("→", heard["y"][0]["speaker"])
        self.assertEqual(heard["z"], [])
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, script, locs)                     # targeted — 엿듣기 없음
            turns = self._run(sim, waves=2, start="a")
        self.assertEqual([k for k in "xyz" if any(m.get("content") == "밥 먹자" for m in self._inc(turns, k, 1))], [])

    def test_no_infection_across_a_door(self):
        model = {"enabled": True, "disease_name": "테스트열", "beta": 1000.0, "symptom_stages": [],
                 "exposed_duration": {"kind": "uniform", "min_days": 1, "max_days": 1},
                 "presymptomatic_duration": {"kind": "uniform", "min_days": 1, "max_days": 1},
                 "infectious_duration": {"kind": "uniform", "min_days": 30, "max_days": 30}}
        script = {"a": [{"content": "콜록, 괜찮아?", "target": ["b"]}], "b": [{"content": "응 괜찮아", "target": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "거실"}, infection_model=model, time_per_wave=60)
            sim._agent_infection["a"].update(status="I", infected_at_minutes=0)
            self._run(sim, waves=4, start="a")
        self.assertGreaterEqual(len([t for t, _ in ev if t == "door_delivery"]), 3)   # 실제로 말을 주고받았다
        self.assertEqual(sim._agent_infection["b"]["status"], "S")

    def test_no_double_delivery_with_post_move(self):
        script = {"a": [{"content": "나 간다", "target": ["b"], "move_to": "거실"}, {}], "b": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "거실"})
            turns = self._run(sim, waves=2, start="a")
        self.assertEqual(sim._agent_location["a"], "거실")
        self.assertEqual(len([m for m in self._inc(turns, "b", 1) if m.get("content") == "나 간다"]), 1)
        self.assertFalse([t for t, _ in ev if t == "post_move_delivery"])

    def test_situation_context_lists_door_reachable_people_with_target_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"a": [{}], "b": [{}], "c": [{}]}, {"a": "안방", "b": "거실", "c": "누나방"})
            text = sim._assemble_agent_prompt("a", 0)["situation_text"]
            self.assertIn('거실 [문 너머 — 말 걸기: target "b"]', text)
            self.assertNotIn('target "c"', text)                      # 누나방은 안 붙음
            self.assertIn("문 너머로 말이 닿습니다", text)
            self.assertIn('혼자라 target "all"로 외치면 문 너머까지 들릴 수 있습니다', text)
            self.assertIn("특정인에게 할 말이면 그 ID를 target 에 넣으세요", text)
            self.assertIn("content 에 말로 알리세요", text)
            off, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "안방", "b": "거실"}, doors=False)
            self.assertNotIn("문 너머", off._assemble_agent_prompt("a", 0)["situation_text"])

    def test_situation_all_hint_follows_engine_same_room_rule(self):
        # 같은 자리에 사람이 있으면 "all은 이 자리에만" 안내 — 엔진 전달(_resolve_door_targets)과 같은 판정.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"a": [{}], "b": [{}], "c": [{}]}, {"a": "거실", "b": "거실", "c": "안방"})
            text = sim._assemble_agent_prompt("a", 0)["situation_text"]
            self.assertIn('target "all"로 한 말은 이 자리에만 들립니다', text)
            self.assertNotIn("문 너머까지 들릴 수 있습니다", text)
            self.assertNotIn("c", sim._resolve_door_targets(["all"], "a", set()))
            self.assertIn("c", sim._resolve_door_targets(["c"], "a", set()))

    def test_alone_all_hint_does_not_promise_delivery_to_sleeping_neighbor(self):
        # 혼자여도 문 너머 사람이 자면 `all`은 닿지 않는다 — 안내는 "들릴 수 있다"로만 말하고(상대 상태는 알리지
        # 않는다) ID 지목을 권하며, ID로 지목하면 전달된다. Codex 2026-12-03 P2.
        with tempfile.TemporaryDirectory() as tmp:
            sim, _ = self._sim(tmp, {"a": [{}], "b": [{}]}, {"a": "거실", "b": "안방"})
            awake = sim._assemble_agent_prompt("a", 0)["situation_text"]
            sim._agent_status["b"] = {"state": "sleep", "until_elapsed": 999}
            text = sim._assemble_agent_prompt("a", 0)["situation_text"]
            self.assertIn('혼자라 target "all"로 외치면 문 너머까지 들릴 수 있습니다', text)
            self.assertIn("특정인에게 할 말이면 그 ID를 target 에 넣으세요", text)
            self.assertNotIn("문 너머 사람에게도 들립니다", text)
            hint = lambda s: [l for l in s.splitlines() if l.startswith("※")]
            self.assertEqual(hint(awake), hint(text))                 # 상대가 자든 깨어 있든 안내는 같다
            self.assertEqual(sim._resolve_door_targets(["all"], "a", set()), [])
            self.assertEqual(sim._resolve_door_targets(["b"], "a", set()), ["b"])

    # ── 계약 ─────────────────────────────────────────────────────────────────

    def test_toggles_off_change_no_contract_and_on_adds_text_preview_parity(self):
        from ABM.agent import Agent
        from ABM.simulation import Simulation
        from backend.api.simulation.contract import preview_engine_contract
        from backend.api.simulation.schemas import ContractPreviewRequest
        base = dict(location_graph=_ZONED_NODES, time_per_wave=30, situation_targets=True,
                    available_targets=["b"], key_to_alias={"b": "비"})
        off = preview_engine_contract(ContractPreviewRequest(**base))
        self.assertEqual(off.contract, preview_engine_contract(ContractPreviewRequest(
            **base, talk_through_doors=False, phone_messages=False)).contract)
        for token in ("문 너머", "phone_message", "[휴대폰 메시지]"):
            self.assertNotIn(token, off.contract)
        on = preview_engine_contract(ContractPreviewRequest(**base, talk_through_doors=True, phone_messages=True))
        self.assertIn("문 너머로 말을 걸 수 있고", on.world_contract)
        self.assertIn('혼자일 때는 문 너머까지 들릴 수 있습니다', on.world_contract)
        self.assertIn("이름을 불러 특정인에게 하는 말이면 그 ID를 target 에", on.world_contract)
        self.assertIn("상대가 알아야 할 일은 말로 알려야 합니다", on.world_contract)
        self.assertIn("[휴대폰 메시지]", on.world_contract)
        self.assertIn('"phone_message": null,', on.output_contract)
        self.assertEqual(on.warnings, [])
        with tempfile.TemporaryDirectory() as tmp:
            agents = {k: Agent(k, "너는 a다.", tmp, token_limit=8192, extra_fields=_FIELDS) for k in ("a", "b")}
            Simulation(agents, _BACKGROUND, tmp, location_graph=[dict(n) for n in _ZONED_NODES], time_per_wave=30,
                       talk_through_doors=True, phone_messages=True)
            injected = agents["a"].get_system_message(["b"], {"b": "비"}, situation_targets=True)["content"]
        self.assertEqual(injected, "너는 a다." + on.contract)
        # 구역이 없으면 문 너머 문장은 붙지 않는다(동작하지 않는 기능 광고 금지) — 휴대폰은 그대로.
        flat = [{"name": "가", "connects_to": ["나"]}, {"name": "나", "connects_to": ["가"]}]
        nozone = preview_engine_contract(ContractPreviewRequest(location_graph=flat, talk_through_doors=True))
        self.assertNotIn("문 너머", nozone.contract)

    # ── 휴대폰 메시지 ────────────────────────────────────────────────────────

    def test_phone_delivered_anywhere_only_to_recipients(self):
        msg = {"to": ["b", "c"], "text": "저녁 먹고 와?"}
        script = {"a": [{"content": "", "target": "self", "phone_message": msg}, {}],
                  "b": [{}], "c": [{}], "x": [{}]}
        locs = {"a": "안방", "x": "안방", "b": "마당", "c": "옆집"}
        with tempfile.TemporaryDirectory() as tmp:
            # 보낸 사람이 역할형이어도 된다(역할형도 보내고 받는다 — 결정).
            sim, ev = self._sim(tmp, script, locs, phone=True, doors=False, perception_mode="spatial",
                                role_type_agents={"a"})
            turns = self._run(sim, waves=2, start="a")
        for k in ("b", "c"):
            self.assertIn("[휴대폰 메시지] a: 저녁 먹고 와?", [m["content"] for m in self._inc(turns, k, 1)])
        self.assertFalse(any("저녁 먹고 와?" in m.get("content", "") for m in self._inc(turns, "x", 1)))
        evs = [d for t, d in ev if t == "phone_message"]
        self.assertEqual([(d["sender"], d["recipients"], d["text"], d["rejected"]) for d in evs],
                         [("a", ["b", "c"], "저녁 먹고 와?", [])])
        self.assertIn("phone_message", __import__("ABM.simulation.core", fromlist=["x"])._PERSIST_EVENTS)
        # 기억 — 받은 사람은 받은 줄, 보낸 사람은 자기 턴 JSON(phone_message 포함).
        self.assertTrue(any("[휴대폰 메시지] a: 저녁 먹고 와?" in m["content"] for m in sim.agents["b"].memory))
        self.assertTrue(any(m["role"] == "assistant" and "저녁 먹고 와?" in m["content"]
                            for m in sim.agents["a"].memory))

    def test_phone_rejects_strangers_unknown_and_malformed_with_notice(self):
        script = {"a": [{"content": "", "target": "self",
                         "phone_message": {"to": ["c", "nobody", "stranger_1", "a"], "text": "안녕"}},
                        {"content": "", "target": "self", "phone_message": {"to": "b"}}, {}],
                  "b": [{}], "c": [{}]}
        rels = {"a": {"b": "동생"}, "b": {"a": "형"}, "c": {}}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "거실", "c": "누나방"}, phone=True,
                                agent_relationships=rels)
            turns = self._run(sim, waves=3, start="a")
        notes = [m["content"] for m in self._inc(turns, "a", 1)]
        self.assertTrue(any("c의 번호를 모른다" in n for n in notes), notes)
        self.assertTrue(any("'nobody'(이)라는 연락처가 없다" in n for n in notes), notes)
        self.assertTrue(any("stranger_1" in n and "번호를 모른다" in n for n in notes), notes)
        self.assertTrue(any("자기 자신에게는" in n for n in notes), notes)
        self.assertFalse(any("안녕" in m.get("content", "") for w, k, inc in turns if k == "c" for m in inc))
        self.assertEqual([[r["reason"] for r in d["rejected"]] for t, d in ev if t == "phone_message"],
                         [["stranger", "unknown", "stranger", "self"]])
        self.assertTrue(any('"phone_message": {"to": ["<ID>"]' in m["content"] for m in self._inc(turns, "a", 2)))

    def test_phone_held_while_asleep_not_waking_then_shown_when_state_ends(self):
        script = {"a": [{"content": "", "target": "self", "phone_message": {"to": ["b"], "text": "자?"}}, {}],
                  "b": [{}], "c": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "누나방", "c": "안방"}, phone=True)
            sim._agent_status["b"] = {"state": "sleep", "until_elapsed": 25}
            turns = self._run(sim, waves=4, start="a")
        b_turns = [(w, [m["content"] for m in inc]) for w, k, inc in turns if k == "b"]
        self.assertTrue(b_turns and b_turns[0][0] == 3, b_turns)       # W1·W2 는 자는 중 — 깨우지 않음
        self.assertTrue(any("[휴대폰 메시지] a: 자?" in c for c in b_turns[0][1]), b_turns)
        self.assertEqual([d["held"] for t, d in ev if t == "phone_message"], [["b"]])

    def test_phone_counts_as_world_activity(self):
        script = {"a": [{"content": "", "target": "self", "phone_message": {"to": ["b"], "text": "늦어"}}, {}],
                  "b": [{}], "c": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "누나방", "c": "거실"}, phone=True, doors=False,
                                time_mode="variable",
                                time_categories=[{"id": "normal_scene", "label": "t", "min_minutes": 10,
                                                  "max_minutes": 10}],
                                idle_minutes_schedule=[60], max_scene_jump_minutes=0, max_daytime_jump_minutes=0)
            sim._agent_status["b"] = {"state": "sleep", "until_elapsed": 999}
            with self.assertLogs("ABM.simulation.runner", level="INFO") as logs:
                sim.run("a", max_waves=1, step_delay=0, resume_wave={"a": [], "c": []})
        self.assertTrue(any("침묵 아님" in m and "휴대폰:a" in m for m in logs.output), logs.output)
        self.assertEqual([d["recipients"] for t, d in ev if t == "phone_message"], [["b"]])

    def test_phone_toggle_off_ignores_field(self):
        script = {"a": [{"content": "", "target": "self", "phone_message": {"to": ["b"], "text": "x"}}, {}],
                  "b": [{}]}
        with tempfile.TemporaryDirectory() as tmp:
            sim, ev = self._sim(tmp, script, {"a": "안방", "b": "누나방"}, doors=False)
            turns = self._run(sim, waves=2, start="a")
        self.assertFalse([t for t, _ in ev if t == "phone_message"])
        self.assertFalse(any("휴대폰" in m.get("content", "") for w, k, inc in turns for m in inc))

    def test_parser_phone_message_shapes(self):
        from ABM.parser import parse_json_extras, parse_json_extras_checked
        ok, err = parse_json_extras_checked(json.dumps({"content": "x", "phone_message": {"to": [" b ", "b", "c"],
                                                                                          "text": " 안녕 "}}))
        self.assertEqual((ok["phone_message"], err), ({"to": ["b", "c"], "text": "안녕"}, []))
        one, _ = parse_json_extras_checked(json.dumps({"content": "x", "phone_message": {"to": "b", "text": "t"}}))
        self.assertEqual(one["phone_message"], {"to": ["b"], "text": "t"})
        for bad in ("안녕", {"to": ["b"]}, {"text": "t"}, {"to": [3], "text": "t"}, {"to": [], "text": "t"},
                    {"to": ["b"], "text": "  "}):
            with self.subTest(bad=bad):
                ex, err = parse_json_extras_checked(json.dumps({"content": "x", "phone_message": bad}))
                self.assertIsNone(ex["phone_message"])
                self.assertEqual(err[0]["field"], "phone_message")
        with self.assertLogs("ABM.parser", level="WARNING") as logs:
            parse_json_extras(json.dumps({"content": "x", "phone_message": "x"}))
        self.assertIn('{"to": ["<ID>", ...], "text": "<내용>"}/null 이어야 함', logs.output[0])

    def test_markdown_py_js_parity_and_always_included(self):
        import shutil
        import subprocess
        from ABM.export import markdown as md
        cases = [
            {"sender": "a", "sender_name": "엄마", "recipients": ["b"], "recipient_names": ["짱구"], "text": "밥\n먹어",
             "rejected": []},
            {"sender": "a", "recipients": [], "recipient_names": [], "text": "x",
             "rejected": [{"to": "stranger_1", "reason": "stranger"}]},
        ]
        doors = [{"speaker": "a", "speaker_display": "엄마", "target": "b", "target_display": "짱구",
                  "location": "거실"}, {"speaker": "a", "target": "b"}]

        class _Idx:
            def label(self, k):
                return k
        py = [md._fmt_phone_message(c, _Idx()) for c in cases] + [md._fmt_door_delivery(d, _Idx()) for d in doors]
        self.assertEqual(py[0], "\n> **[📱 휴대폰]** *엄마 → 짱구: 밥\n> 먹어*\n")
        self.assertEqual(py[1], "\n> **[📱 휴대폰]** *a → (전달 안 됨): x* *(보내지 못함: stranger_1)*\n")
        self.assertEqual(py[2], "\n> **[🚪 씬]** *엄마의 말이 문 너머 짱구에게 전달됐다 (거실)*\n")
        stream = md._build_stream([], [{"event_type": "phone_message", "wave": 1, "data": cases[0]},
                                       {"event_type": "door_delivery", "wave": 1, "data": doors[0]}], frozenset())
        self.assertEqual([it["kind"] for it in stream], ["phone_message", "door_delivery"])
        node = shutil.which("node")
        if not node:
            self.skipTest("node 없음")
        import re
        src = (Path(__file__).resolve().parent.parent / "frontend/js/sim/export/markdown.js").read_text(encoding="utf-8")
        fns = "".join(re.search(rf"function {n}\(data\) {{.*?\n}}\n", src, re.S).group(0)
                      for n in ("fmtPhoneMessage", "fmtDoorDelivery"))
        prog = ("const agentLabel = k => k;\n" + fns +
                "const a = JSON.parse(process.argv[1]); const d = JSON.parse(process.argv[2]);"
                "process.stdout.write(JSON.stringify([...a.map(fmtPhoneMessage), ...d.map(fmtDoorDelivery)]));")
        out = subprocess.run([node, "-e", prog, json.dumps(cases, ensure_ascii=False),
                              json.dumps(doors, ensure_ascii=False)], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(out.stdout), py, out.stderr)

    def test_schema_round_trip_frontend_wiring_and_assembly_paths(self):
        cfg = SimStartConfig(agents=[{"name": "a", "system_prompt": "x"}], background="b", start_agent="a",
                             talk_through_doors=True, phone_messages=True)
        again = SimStartConfig(**json.loads(cfg.model_dump_json()))
        self.assertTrue(again.talk_through_doors and again.phone_messages)
        legacy = SimStartConfig(agents=[{"name": "a", "system_prompt": "x"}], background="b", start_agent="a")
        self.assertFalse(legacy.talk_through_doors or legacy.phone_messages)       # 구버전 = 꺼짐
        with self.assertRaises(ValidationError):
            SimStartConfig(agents=[{"name": "a", "system_prompt": "x"}], background="b", start_agent="a",
                           phone_messages="maybe")
        root = Path(__file__).resolve().parent.parent
        read = lambda rel: (root / rel).read_text(encoding="utf-8")
        for rel in ("ABM/simulation/headless.py", "backend/api/simulation/runtime/load.py",
                    "backend/api/simulation/runtime/resume.py"):
            src = read(rel)
            self.assertIn("talk_through_doors=", src, rel)
            self.assertIn("phone_messages=", src, rel)
        self.assertIn("talk_through_doors:     !!s.talk_through_doors,", read("frontend/js/sim/config.js"))
        scen = read("frontend/js/sim/scenarios.js")
        self.assertIn("sim.talk_through_doors     = cfg.talk_through_doors === true;", scen)
        self.assertIn("sim.phone_messages         = cfg.phone_messages === true;", scen)
        html = read("frontend/index.html")
        self.assertIn('id="sim-talk-through-doors"', html)
        self.assertIn('id="sim-phone-messages"', html)
        prev = read("frontend/js/sim/settings/contract-preview.js")
        self.assertIn("...readChannelToggles(),", prev)
        self.assertIn("p.talk_through_doors, p.phone_messages,", prev)
        sse = read("frontend/js/sim/run/sse.js")
        self.assertIn("es.addEventListener('phone_message'", sse)
        self.assertIn("es.addEventListener('door_delivery'", sse)


class HistoryWaveContextTests(unittest.TestCase):
    """`frontend/js/sim/runs/wave-context.js` — 이력 피드의 wave·에이전트별 위치·상태·감염 조회(2026-11-05).

    상태 구간 규칙: enter 는 턴 안에서 일어나 **다음 wave 부터**, clear 는 wave 시작(자연 만료)이라
    **그 wave 부터** 상태가 아니다 → enter@w … clear@c = [w+1, c).
    """

    def _at(self, events, queries):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("node 없음")
        root = Path(__file__).resolve().parent.parent.as_uri()
        script = (
            f"const m = await import({json.dumps(root + '/frontend/js/sim/runs/wave-context.js')});"
            f"const c = m.buildWaveContext({json.dumps(events, ensure_ascii=False)});"
            f"process.stdout.write(JSON.stringify({{ has: c.hasRoster, out: "
            f"{json.dumps(queries, ensure_ascii=False)}.map(([w, a]) => c.at(w, a)) }}));"
        )
        proc = subprocess.run(["node", "--input-type=module", "-e", script],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    @staticmethod
    def _st(wave, agent, action, state="sleep", label="수면"):
        return {"event_type": "agent_status_change", "wave": wave,
                "data": {"wave": wave, "agent": agent, "action": action, "state": state, "label": label}}

    def test_status_interval_starts_next_wave_and_ends_at_clear_wave(self):
        ev = [self._st(2, "a", "enter"), self._st(5, "a", "clear")]
        r = self._at(ev, [[2, "a"], [3, "a"], [4, "a"], [5, "a"]])
        self.assertFalse(r["has"])
        self.assertIsNone(r["out"][0])                                   # 진입한 wave 의 턴은 아직 상태 전
        self.assertEqual(r["out"][1]["activity"], {"state": "sleep", "label": "수면"})
        self.assertEqual(r["out"][2]["activity"]["label"], "수면")
        self.assertIsNone(r["out"][3])                                   # 해제 wave 부터 상태 아님
        self.assertIsNone(r["out"][1]["location"])                       # 명단 없는 구버전 — 위치 모름

    def test_clear_and_reenter_in_same_wave_switches_label(self):
        ev = [self._st(1, "a", "enter", "custom_3", "업무A"), self._st(4, "a", "clear", "custom_3"),
              self._st(4, "a", "enter", "custom_3", "업무B")]
        r = self._at(ev, [[3, "a"], [4, "a"], [5, "a"]])
        self.assertEqual(r["out"][0]["activity"]["label"], "업무A")
        self.assertIsNone(r["out"][1])
        self.assertEqual(r["out"][2]["activity"]["label"], "업무B")

    def test_traveling_status_is_left_to_roster_and_roster_gives_location(self):
        roster = {"event_type": "wave_roster", "wave": 3, "data": {"wave": 3, "agents": [
            {"agent": "a", "location": "거실", "status": "I", "traveling": True}]}}
        ev = [self._st(2, "a", "enter", "traveling", "이동"), roster]
        r = self._at(ev, [[3, "a"], [3, "zz"], [4, "a"]])
        self.assertTrue(r["has"])
        self.assertEqual(r["out"][0], {"location": "거실", "infection": "I", "traveling": True, "activity": None})
        self.assertIsNone(r["out"][1])
        self.assertIsNone(r["out"][2])                                   # traveling 상태 이벤트로는 꼬리표를 만들지 않는다


class ChannelHistoryFeedDomTests(unittest.TestCase):
    """Codex 리뷰 P2(2026-10-27) — 과거 피드(불러온 실행 #sim-feed · 이력 보기 모달)가 소통 채널 이벤트를 읽어
    실시간과 같은 카드로 그린다. feed.js·replay.js 실제 소스를 최소 DOM(node vm)에서 실행한다."""

    HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const strip = src => src.replace(/^import[\s\S]*?from '[^']+';\n/gm, '').replace(/^export /gm, '');
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ''; this.dataset = {}; this._html = ''; }
  set innerHTML(v) { this._html = v; this.children = []; }
  get innerHTML() { return this._html + this.children.map(c => c.outerHTML).join(''); }
  get outerHTML() { return `<${this.tag} class="${this.className}">${this.innerHTML}</${this.tag}>`; }
  appendChild(c) { this.children.push(c); return c; }
  get lastElementChild() { return this.children.at(-1); }
  scrollIntoView() {}
  remove() {}
}
const feed = new El('div'); const modalFeed = new El('div');
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const ctx = { sim: { agents: [], extra_fields: [] }, esc, emotionClass: () => '', agentLabel: k => String(k),
  getAgentIcon: () => '', simTimeLabel: () => '',
  infectionBadge: st => ({ I: { icon: '🦠', label: '감염', cls: 'infected' },
                           E: { icon: '⏳', label: '잠복기', cls: 'exposed' } })[st] || null,
  meetingNarration: () => '',
  agentStatusBadge: () => null, console,
  document: { getElementById: id => id === 'sim-feed' ? feed : null, createElement: t => new El(t) } };
vm.createContext(ctx);
vm.runInContext(strip(fs.readFileSync('frontend/js/sim/runs/wave-context.js', 'utf8')), ctx);
vm.runInContext(strip(fs.readFileSync('frontend/js/sim/run/feed.js', 'utf8')), ctx);
vm.runInContext(strip(fs.readFileSync('frontend/js/sim/runs/replay.js', 'utf8')), ctx);
const log = [
  { wave: 0, speaker: 'a', content: '', targets: ['self'], meta: {}, action_note: '', timestamp: 1 },
  { wave: 0, speaker: 'c', content: '밥 먹자', targets: ['b'], meta: {}, action_note: '', timestamp: 2,
    location: '거실', infection_status: 'I' },
  { wave: 1, speaker: 'b', content: '응', targets: ['c'], meta: {}, action_note: '', timestamp: 3 },
];
const phone = { wave: 0, sender: 'a', sender_name: 'A', recipients: ['b'], recipient_names: ['B'],
                text: 'UNIQUE_PHONE', rejected: [], held: [] };
const door = { wave: 0, speaker: 'c', speaker_display: 'C', target: 'b', target_display: 'B', from: '안방', location: '거실' };
const events = [ { event_type: 'door_delivery', wave: 0, data: door, timestamp: 2.5 },
                 { event_type: 'phone_message', wave: 0, data: phone, timestamp: 2.4 },
                 { event_type: 'agent_move', wave: 0, data: {}, timestamp: 2.6 },
                 // 위치·상태·감염 문맥(wave 시작 명단 · 상태 진입) — 카드로 그리지 않고 대사 꼬리표가 된다
                 { event_type: 'wave_roster', wave: 0, timestamp: 0.5, data: { wave: 0, agents: [
                     { agent: 'b', location: '안방', status: 'E', traveling: false },
                     { agent: 'c', location: '거실', status: 'I', traveling: false } ] } },
                 { event_type: 'wave_roster', wave: 1, timestamp: 2.9, data: { wave: 1, agents: [
                     { agent: 'b', location: '안방', status: 'E', traveling: false },
                     { agent: 'c', location: '거실', status: 'I', traveling: true } ] } },
                 { event_type: 'agent_status_change', wave: 0, timestamp: 2.7,
                   data: { wave: 0, agent: 'b', action: 'enter', state: 'sleep', label: '수면' } } ];
const out = {};
// 실시간
ctx.addPhoneMessageCard(phone); ctx.addDoorDeliveryCard(door);
out.live = feed.children.map(c => c.outerHTML);
// 불러온 실행 피드
ctx.renderHistoricalFeed(log, events);
out.history = feed.children.map(c => c.outerHTML);
// 이력 보기 모달
ctx.renderReplayFeed(modalFeed, log, events);
out.modal = modalFeed.children.map(c => c.outerHTML);
// 이벤트 없이(구버전·채널 미사용) — 예전과 같은 대사만
const plain = new El('div'); ctx.renderReplayFeed(plain, log, []);
out.plain = plain.children.length;
process.stdout.write(JSON.stringify(out));
"""

    def _run(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node 없음")
        root = Path(__file__).resolve().parent.parent
        res = subprocess.run([node, "-e", self.HARNESS], cwd=root, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_phone_only_turn_text_visible_in_both_history_views(self):
        out = self._run()
        for view in ("history", "modal"):
            with self.subTest(view=view):
                self.assertTrue(any("UNIQUE_PHONE" in h and "휴대폰 메시지" in h for h in out[view]), out[view])

    def test_door_delivery_not_drawn_in_history_but_phone_ordered_after_dialogue(self):
        # 2026-11-05 사용자 요청: 이력의 대사 꼬리표가 서로 다른 위치를 보여 줘 문 너머 카드는 중복 → 그리지 않는다.
        out = self._run()
        for view in ("history", "modal"):
            with self.subTest(view=view):
                items = out[view]
                self.assertFalse(any("문 너머" in h for h in items))
                i_phone = next(i for i, h in enumerate(items) if "UNIQUE_PHONE" in h)
                i_c = next(i for i, h in enumerate(items) if "밥 먹자" in h)
                i_b = next(i for i, h in enumerate(items) if "응" in h and "sim-feed" in h)
                self.assertLess(i_c, i_phone)                # 같은 wave 의 대사 뒤
                self.assertLess(i_phone, i_b)                # 다음 wave 대사 앞
                self.assertFalse(any("agent_move" in h for h in items))   # 채널 외 이벤트는 그리지 않는다

    def test_live_and_history_cards_identical_and_no_events_is_legacy(self):
        out = self._run()
        live_phone, live_door = out["live"]
        for view in ("history", "modal"):
            with self.subTest(view=view):
                self.assertIn(live_phone, out[view])
                self.assertNotIn(live_door, out[view])       # 문 너머 카드는 실시간에만
        self.assertIn("문 너머", live_door)
        self.assertEqual(out["plain"], 3)                    # 채널 이벤트가 없으면 대사 3개뿐
        root = Path(__file__).resolve().parent.parent
        replay = (root / "frontend/js/sim/runs/replay.js").read_text(encoding="utf-8")
        self.assertIn("[...CHANNEL_EVENT_TYPES, ...CONTEXT_EVENT_TYPES].join(',')", replay)
        self.assertIn("renderHistoricalFeed(data.log, await fetchFeedEvents(runId));", replay)
        self.assertIn("renderReplayFeed(feedEl, log, feedEvents);", replay)

    def test_history_lines_show_location_status_and_infection_of_speaker_and_targets(self):
        # 2026-11-05 사용자 요청: 이력에는 씬 알림이 없어 위치·상태가 빠졌다 → "이름(위치 · 상태 · 감염) W# → 대상(…)".
        out = self._run()
        for view in ("history", "modal"):
            with self.subTest(view=view):
                items = out[view]
                c0 = next(h for h in items if "밥 먹자" in h)
                b1 = next(h for h in items if "응" in h and "sim-feed" in h)
                # 화자는 로그 행의 스냅샷, 대상은 wave_roster. S 는 표시하지 않는다.
                self.assertIn("(거실 · <span class=\"sim-feed-ctx-inf inf-infected\">🦠 감염</span>)", c0)
                self.assertIn("b<span class=\"sim-feed-ctx\"", c0)
                self.assertIn("(안방 · <span class=\"sim-feed-ctx-inf inf-exposed\">⏳ 잠복기</span>)", c0)
                # wave 0 에 진입한 수면은 wave 1 부터 보인다. 대상 c 는 wave 1 에 이동 중.
                self.assertIn("(안방 · <span title=\"수면\">💤 수면</span> · "
                              "<span class=\"sim-feed-ctx-inf inf-exposed\">⏳ 잠복기</span>)", b1)
                self.assertIn("(거실 · 🚶 이동 중 · <span class=\"sim-feed-ctx-inf inf-infected\">🦠 감염</span>)", b1)
                self.assertFalse(any("wave_roster" in h or "agent_status_change" in h for h in items))

