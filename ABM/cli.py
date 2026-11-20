"""GUI 없이 시나리오를 돌리고 스크린플레이 마크다운(또는 위치 이력 CSV)을 얻는 CLI.

같은 시나리오를 N회 반복하거나, 파라미터를 바꿔가며 스윕하거나, 회귀 평가를
자동화할 때 쓴다. 브라우저에서 하던 "시작 → 지켜보기 → 내보내기"를 명령 한 줄로
접은 것이며, 실행 경로(``ABM/simulation/headless.run_config``)와 문서 포맷
(``ABM/export/markdown.render_markdown`` · ``ABM/export/csv.render_location_csv``)을
GUI 와 **공유**한다.

    # 리포지토리 루트에서 실행할 것 (memory.db · servers.json · logs_graph 경로가 상대경로)
    cd /path/to/vllm

    # 설정만 검증하고 엔진이 주입할 프롬프트 계약을 확인
    python -m ABM.cli run scenario.json --dry-run

    # 한 번 실행 → 파일로 (기본 파일명: {시나리오명}_{YYYY-MM-DD_HHMM}.md)
    python -m ABM.cli run scenario.json

    # stdout 으로
    python -m ABM.cli run scenario.json -o -

    # 같은 시나리오 20회, 4개씩 병렬 → results/ 에 20개 마크다운
    python -m ABM.cli run scenario.json -n 20 --outdir results/ --concurrency 4

    # DB에 저장된 시나리오를 id 로 실행 + 설정 오버라이드
    python -m ABM.cli run --scenario-id <uuid> --max-waves 200 --server-id <server>

    # 멈춘 실행(LLM 연결 끊김 등)을 저장 상태에서 이어 실행 — 새 실행 ID, 누적 wave·시각.
    # 목표 기간은 원래 시나리오의 누적 종료 시점이라 남은 분만 돈다. --output-dir 결과는
    # 앞선 실행들까지 이어 붙인 전체 기간을 담는다.
    python -m ABM.cli run --resume <run_id> --output-dir run/case1/

    # 이미 끝난 실행(GUI 실행 포함)을 마크다운으로 다시 뽑기
    python -m ABM.cli export --run-id <uuid> -o out.md
    python -m ABM.cli export --scenario "4인가족" --latest

    # 위치 이력 CSV (감염병 접촉 분석용) — GUI 의 CSV 다운로드와 같은 컬럼
    python -m ABM.cli run scenario.json --format csv -o out.csv
    python -m ABM.cli run scenario.json --no-db --format csv -o out.csv
    python -m ABM.cli export --run-id <uuid> --format csv -o out.csv

시나리오 파일(``scenario.json``)은 세 가지 모양을 모두 받는다.
  1. ``SimStartConfig`` 그 자체 (``{"agents": [...], "background": ..., ...}``)
  2. 시나리오 저장 형식 (``{"name": ..., "config": {...}}``) — ``name`` 이 문서 제목이 된다
  3. ``/api/simulation/scenarios`` 응답 항목 (``{"name": ..., "config_json": "..."}``)

**포맷** (``--format``): ``md`` (기본, 스크린플레이 마크다운) 또는 ``csv``
(위치 이력 — ``wave,wave_start_time,wave_end_time,agent,location,is_exterior``).
출력 파일 확장자도 포맷을 따라간다.

**토글** (``--include`` / ``--exclude``, 쉼표 구분):
``time`` ``action`` ``move`` ``appearance`` ``intervention`` ``infection``
``meeting`` (``world`` 는 ``intervention`` 의 별칭 — 구 실행의 세계 사건).
기본값은 전부 포함. **마크다운 전용**이라 ``--format csv`` 에서는 무시된다.

**종료 코드**
  0  정상 (``end_reason`` 이 무엇이든)
  1  ``--strict`` 이고 ``end_reason`` 이 ``no_progress`` / ``no_agents``
  2  설정·입출력 오류 (파일 없음, JSON 파싱 실패, 스키마 위반, 알 수 없는 토글)
  3  실행 중 예외 (LLM 연결 실패 등)

**주의**
  - LLM 서버는 채팅 DB(``memory.db``)의 ``servers`` 테이블에서 읽는다. 비어 있으면
    리포지토리 루트의 ``servers.json`` 으로 시드한다 — 백엔드 기동과 같은 규칙이라
    GUI 에서 쓰던 서버 설정을 그대로 쓴다.
  - run 마다 에이전트 로그(json)는 임시 디렉토리에 격리된다. ``ABM_LOG_DIR``
    (기본 ``logs_graph``)은 ``simulation.db`` 경로로만 쓰인다.
  - ``--no-db`` 가 아니면 실행이 ``simulation.db`` 에 기록돼 GUI 의 실행 이력·
    불러오기·인터뷰에서 그대로 보인다.
  - ``--seed`` 는 엔진의 ``random`` 사용처(가변 시간 모드의 구간 샘플링, 감염 판정)
    만 고정한다. LLM 응답 자체는 여전히 변동하므로 완전 재현은 되지 않는다.
    전역 ``random`` 을 건드리므로 ``--concurrency`` > 1 과 함께 쓰면 무의미하다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import signal
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


# ── 종료 코드 ─────────────────────────────────────────────────────────────────

EXIT_OK      = 0
EXIT_STRICT  = 1
EXIT_CONFIG  = 2
EXIT_RUNTIME = 3

_STRICT_END_REASONS = {"no_progress", "no_agents"}


class ConfigError(Exception):
    """설정·입출력 오류 → 종료 코드 2."""


# ── 파일명 (frontend/js/sim/utils/download.js 와 같은 규칙) ────────────────────

_UNSAFE_FILENAME = re.compile(r'[/\\:*?"<>|]')


def safe_filename(s: str) -> str:
    return _UNSAFE_FILENAME.sub("_", s)[:80]


def now_tag() -> str:
    """``2026-09-03_0550`` — JS ``nowTag()`` 와 같이 **UTC** 기준이다."""
    return datetime.now(timezone.utc).isoformat()[:16].replace("T", "_").replace(":", "")


# ── 설정 로딩 ─────────────────────────────────────────────────────────────────

def _unwrap_scenario(raw: dict) -> tuple[dict, str]:
    """시나리오 파일의 세 가지 모양을 (config dict, name) 으로 정규화."""
    if not isinstance(raw, dict):
        raise ConfigError("시나리오 JSON 의 최상위는 객체여야 합니다.")
    name = str(raw.get("name") or "")
    if isinstance(raw.get("config"), dict):
        return raw["config"], name
    if isinstance(raw.get("config_json"), str):
        try:
            return json.loads(raw["config_json"]), name
        except json.JSONDecodeError as e:
            raise ConfigError(f"config_json 을 파싱할 수 없습니다: {e}") from e
    if "agents" not in raw:
        raise ConfigError(
            "시나리오 JSON 에서 설정을 찾지 못했습니다 — "
            "'agents' 를 가진 SimStartConfig 이거나 'config'/'config_json' 을 담은 "
            "시나리오 저장 형식이어야 합니다."
        )
    return raw, name


def _load_scenario(path: str | None, scenario_id: str | None) -> tuple[dict, str]:
    if scenario_id:
        from backend.db.database import get_db
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT name, config_json FROM simulation_scenarios WHERE id=?",
                (scenario_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ConfigError(f"시나리오를 찾을 수 없습니다: {scenario_id}")
        try:
            data = json.loads(row["config_json"])
        except json.JSONDecodeError as e:
            raise ConfigError(f"저장된 config_json 을 파싱할 수 없습니다: {e}") from e
        data.setdefault("scenario_id", scenario_id)
        return data, row["name"]

    if not path:
        raise ConfigError("scenario.json 경로 또는 --scenario-id 가 필요합니다.")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except OSError as e:
        raise ConfigError(f"시나리오 파일을 읽을 수 없습니다: {e}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"시나리오 JSON 파싱 실패: {e}") from e
    data, name = _unwrap_scenario(raw)
    if not name:
        name = os.path.splitext(os.path.basename(path))[0]
    return data, name


def _build_config(args):
    """시나리오 dict + CLI 오버라이드 → 검증된 ``SimStartConfig``."""
    from pydantic import ValidationError
    from backend.api.simulation.schemas import SimStartConfig

    resume_row = None
    if getattr(args, "resume", None):
        data, name, resume_row = _load_resume_source(args)
    else:
        data, name = _load_scenario(getattr(args, "scenario", None), args.scenario_id)
    data = dict(data)
    # 구 시나리오 스냅샷에만 있는 폐기 필드 — 런타임이 무시하지만 남겨둬도 무해하다.
    if args.max_waves is not None:
        data["max_waves"] = args.max_waves
    if resume_row is not None:
        # 재개는 시나리오 설정을 바꾸지 않는다 — 종료는 연장 조건(--add / --end-at / --to-original-end)으로만.
        if args.target_minutes is not None:
            raise ConfigError("--resume 에서는 --target-minutes 대신 --add 로 추가 기간을 지정하세요.")
    else:
        if getattr(args, "add", None) or getattr(args, "to_original_end", False):
            raise ConfigError("--add / --to-original-end 는 --resume 과 함께만 쓸 수 있습니다.")
        if args.target_minutes is not None:
            data["target_duration_minutes"] = args.target_minutes or None
        if getattr(args, "end_at", None) is not None:
            data["sim_end_day"], data["sim_end_time"] = _parse_end_at(args.end_at)
    if args.server_id is not None:
        data["server_id"] = args.server_id or None
    if args.temperature is not None:
        data["temperature"] = args.temperature
    if args.step_delay is not None:
        data["step_delay"] = args.step_delay

    try:
        cfg = SimStartConfig(**data)
    except ValidationError as e:
        raise ConfigError(f"시나리오 설정이 스키마를 만족하지 않습니다:\n{e}") from e
    args.extend = None
    if resume_row is not None:
        # 이어서 실행 = 추가 기간(docs/decisions.md 2026-11-20). 원래 종료 조건은 --to-original-end 일 때만.
        from ABM.simulation.extend import ExtensionError, original_end, resolve_extension
        end_day = end_time = None
        if getattr(args, "end_at", None) is not None:
            end_day, end_time = _parse_end_at(args.end_at)
        sh, sm = (int(x) for x in (cfg.sim_start_time or "09:00").split(":"))
        try:
            args.extend = resolve_extension(
                resume_row["elapsed_minutes"] or 0, sh * 60 + sm,
                add_minutes=_parse_add(args.add) if getattr(args, "add", None) else None,
                end_day=end_day, end_time=end_time,
                to_original_end=bool(getattr(args, "to_original_end", False)),
                original=original_end(cfg),
            )
        except ExtensionError as e:
            raise ConfigError(str(e)) from e
        if args.extend.target_minutes is None and args.extend.end_elapsed is None:
            raise ConfigError("--resume 에는 --add(추가 기간), --end-at(종료 시각), --to-original-end 중 하나가 필요합니다.")
    return cfg, (name or "시나리오")


_ADD_UNITS = {"분": 1, "m": 1, "min": 1, "시간": 60, "h": 60, "일": 1440, "d": 1440, "주": 10080, "w": 10080}


def _parse_add(text: str) -> int:
    """``--add`` 값 — "1일", "12시간", "90분", "2주"(단위 생략 = 분)."""
    m = re.fullmatch(r"\s*(\d+)\s*([^\d\s]*)\s*", str(text or ""))
    if not m or (m[2] and m[2] not in _ADD_UNITS) or int(m[1]) < 1:
        raise ConfigError(f"--add 형식은 '1일', '12시간', '90분', '2주' 입니다: {text!r}")
    return int(m[1]) * _ADD_UNITS.get(m[2] or "분", 1)


def _parse_end_at(text: str) -> tuple[int | None, str | None]:
    """``--end-at`` 값 — "7일차 24:00" 또는 "7 24:00". "none"·빈 값은 종료 시각을 지운다."""
    t = (text or "").strip()
    if t.lower() in ("", "none", "off"):
        return None, None
    m = re.fullmatch(r"(\d+)\s*(?:일차)?\s+(\d{1,2}:\d{2})", t)
    if not m:
        raise ConfigError(f"--end-at 형식은 'N일차 HH:MM' 입니다: {text!r}")
    return int(m[1]), m[2]


def _load_resume_source(args) -> tuple[dict, str, dict]:
    """``--resume RUN_ID`` — 저장된 실행의 설정과 재개 가능 여부를 읽기 전용으로 확인한다.

    재개는 그 실행이 끝날 때 남긴 설정 스냅샷·기억·런타임 상태(``agent_snapshots``)를 쓴다.
    끝나지 않은(``running``) 실행이나 스냅샷이 빠진 실행(실행 중 예외로 끝난 경우 등)은
    거절한다. 시나리오 파일은 받지 않는다 — 시나리오를 고친 뒤 재개하면 같은 실행이 아니다.
    """
    if args.scenario or args.scenario_id or args.no_db or args.runs != 1 or args.concurrency != 1:
        raise ConfigError("--resume 은 시나리오 입력, --no-db, 반복/동시 실행과 함께 쓸 수 없습니다.")
    from ABM.config import LOG_DIR
    import sqlite3
    path = os.path.join(LOG_DIR, "simulation.db")
    if not os.path.exists(path):
        raise ConfigError(f"실행 기록 DB가 없습니다: {path}")
    conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM simulation_runs WHERE run_id=?", (args.resume,)).fetchone()
        if row is None:
            raise ConfigError("재개할 실행을 찾을 수 없습니다: " + args.resume)
        if row["status"] == "running":
            raise ConfigError("아직 실행 중으로 기록된 실행은 재개할 수 없습니다 "
                              "(프로세스가 강제 종료됐다면 상태 스냅샷도 남지 않았습니다).")
        try:
            data = json.loads(row["config_json"])
            saved = conn.execute(
                "SELECT agent_key, memory_json, state_json FROM agent_snapshots WHERE run_id=?",
                (args.resume,),
            ).fetchall()
            if {a["name"] for a in data["agents"]} != {r["agent_key"] for r in saved}:
                raise ValueError("incomplete snapshots")
            for r in saved:
                if not isinstance(json.loads(r["memory_json"]), list) or not isinstance(json.loads(r["state_json"]), dict):
                    raise ValueError("invalid snapshots")
        except (TypeError, ValueError, KeyError) as e:
            raise ConfigError("설정 또는 상태 스냅샷이 없어 재개할 수 없습니다.") from e
        return data, row["scenario_name"] or "", dict(row)
    finally:
        conn.close()


def _resume_history(db, run_id: str) -> tuple[list[dict], list[dict]]:
    """재개한 실행의 조상(``resumed_from`` 사슬)이 남긴 로그·이벤트를 오래된 순으로 모은다.

    재개 run 은 wave 번호가 누적으로 이어지므로(``start_wave``) 이어 붙이면 하나의 실행처럼
    읽힌다. ``/continue`` 처럼 링크를 남기지 않은 이음매에서는 거기서 멈춘다.
    """
    chain: list[str] = []
    cur = run_id
    while cur and cur not in chain:
        row = db.get_run(cur)
        if row is None:
            break
        chain.append(cur)
        cur = row.get("resumed_from")
    logs: list[dict] = []
    events: list[dict] = []
    for rid in reversed(chain):
        logs.extend(db.get_run_log(rid))
        events.extend(db.get_run_events(rid))
    return logs, events


def _parse_include(args) -> frozenset:
    from ABM.export.markdown import DEFAULT_INCLUDE, INCLUDE_KEYS

    def _split(v):
        return [t.strip() for t in (v or "").split(",") if t.strip()]

    if args.include:
        keys = set(_split(args.include))
    else:
        keys = set(DEFAULT_INCLUDE)
    keys -= set(_split(args.exclude))
    unknown = keys - set(INCLUDE_KEYS)
    if unknown:
        raise ConfigError(
            f"알 수 없는 토글: {', '.join(sorted(unknown))} "
            f"(가능: {', '.join(INCLUDE_KEYS)})"
        )
    return frozenset(keys)


# ── 출력 포맷 ─────────────────────────────────────────────────────────────────

FORMAT_EXT = {"md": ".md", "csv": ".csv"}


def _resolve_format(args) -> tuple[str, str, frozenset | None]:
    """``(포맷, 확장자, include 집합)``.

    ``--include`` / ``--exclude`` 는 마크다운 전용 토글이라 CSV 에서는 파싱조차 하지
    않고(알 수 없는 토글이어도 오류를 내지 않는다) 무시한다는 안내만 stderr 에 남긴다.
    """
    fmt = getattr(args, "format", None) or "md"
    if fmt == "csv":
        if getattr(args, "include", None) or getattr(args, "exclude", None):
            print("⚠ --include/--exclude 는 마크다운 전용 토글입니다 — "
                  "--format csv 에서는 무시됩니다.", file=sys.stderr)
        return fmt, FORMAT_EXT[fmt], None
    return fmt, FORMAT_EXT[fmt], _parse_include(args)


# ── LLM 런타임 부트스트랩 ─────────────────────────────────────────────────────

class LLMRuntime:
    """백엔드 lifespan 없이 provider 계층을 쓰기 위한 최소 부트스트랩.

    ``backend/llm/bridge.py`` 의 동기 어댑터는 provider 코루틴을 **메인 이벤트
    루프**(``backend.state.event_loop``)로 위탁 실행한다. FastAPI 밖에서는 그 루프가
    없으므로 여기서 전용 루프를 백그라운드 스레드에 띄우고 참조를 심어준다.
    서버 목록은 백엔드 기동과 같은 순서로 채팅 DB → ``servers.json`` 시드에서 읽는다.
    """

    def __init__(self):
        self._loop = None
        self._thread = None

    def __enter__(self):
        from backend import state as backend_state
        from backend.db.database import (
            get_db, init_tables, migrate_db, seed_default_servers,
        )
        from backend.llm import client as llm_client
        from backend.llm.registry import get_registry

        # sqlite3 커넥션은 만든 스레드에서만 쓸 수 있으므로 DB 준비 전체를 루프
        # 스레드 안에서 돌린다 — 백엔드 lifespan 이 하는 순서 그대로다.
        async def _bootstrap():
            conn = get_db()
            try:
                init_tables(conn)
                migrate_db(conn)
                seed_default_servers(conn)
                await llm_client.setup(conn)
            finally:
                conn.close()

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        backend_state.event_loop = self._loop

        try:
            asyncio.run_coroutine_threadsafe(_bootstrap(), self._loop).result()
            if not get_registry().list_providers():
                raise ConfigError(
                    "사용 가능한 LLM 서버가 없습니다 — memory.db 의 servers 테이블이 비어 있고 "
                    "servers.json 도 없습니다. 리포지토리 루트에서 실행했는지 확인하세요."
                )
        except BaseException:
            self.__exit__(None, None, None)   # 루프 스레드를 남기지 않는다
            raise
        return self

    def __exit__(self, *exc):
        from backend import state as backend_state
        from backend.llm import client as llm_client
        try:
            asyncio.run_coroutine_threadsafe(
                llm_client.teardown(), self._loop).result(timeout=30)
        except Exception:
            pass
        backend_state.event_loop = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        try:
            self._loop.close()
        except Exception:
            pass
        return False


# ── 진행률 ────────────────────────────────────────────────────────────────────

class Progress:
    """stderr 진행률. 여러 run 이 동시에 써도 줄이 섞이지 않도록 락을 건다."""

    def __init__(self, quiet: bool, total_runs: int, max_waves: int):
        self.quiet = quiet
        self.total_runs = total_runs
        self.max_waves = max_waves
        self._lock = threading.Lock()

    def say(self, msg: str) -> None:
        if self.quiet:
            return
        with self._lock:
            print(msg, file=sys.stderr, flush=True)

    def callback(self, idx: int):
        state = {"turns": 0}

        def _on_event(event_type: str, data: dict):
            if event_type == "turn_complete":
                state["turns"] += 1
            elif event_type == "wave_start":
                prefix = f"[run {idx}/{self.total_runs}] " if self.total_runs > 1 else ""
                self.say(f"{prefix}wave {data.get('wave', 0)}/{self.max_waves} "
                         f"· 턴 {state['turns']} · {', '.join(data.get('agents') or [])}")
        return _on_event


# ── run 서브커맨드 ────────────────────────────────────────────────────────────

def _dry_run(cfg, scenario_name: str) -> int:
    from backend.api.simulation.contract import preview_engine_contract
    from backend.api.simulation.schemas import ContractPreviewRequest

    print(f"# 시나리오: {scenario_name}")
    print(f"에이전트     {len(cfg.agents)}명 — {', '.join(a.name for a in cfg.agents)}")
    print(f"시작 에이전트 {cfg.start_agent}"
          f"{'  ⚠ 에이전트 목록에 없습니다' if cfg.start_agent not in {a.name for a in cfg.agents} else ''}")
    print(f"max_waves    {cfg.max_waves}")
    print(f"목표 기간     {cfg.target_duration_minutes or '미사용'}")
    print(f"종료 시각     {f'{cfg.sim_end_day}일차 {cfg.sim_end_time}' if cfg.sim_end_day else '미사용'}")
    print(f"시간         {cfg.time_mode} · wave당 {cfg.time_per_wave}분 · "
          f"시작 {cfg.sim_start_weekday} {cfg.sim_start_time}")
    if cfg.time_mode == "variable":
        print(f"점프 상한     동석 {cfg.max_scene_jump_minutes or '없음'}분 · "
              f"주간 {cfg.max_daytime_jump_minutes or '없음'}분")
    print(f"위치 그래프   {len(cfg.location_graph)}개 노드")
    print(f"감염 모델     {'ON — ' + (cfg.infection_model.disease_name or '(이름 없음)') if cfg.infection_model.enabled else 'OFF'}")
    if cfg.system_agent.enabled:
        sa = cfg.system_agent
        print(f"디렉터       ON · 개입주기 {sa.intervention_interval}w · 침묵기준 {sa.silence_threshold}w · "
              f"시야 {sa.digest_waves}w")
    else:
        print("디렉터       OFF")
    _rel_agents = [a for a in cfg.agents if a.relationships]
    print(f"관계 지도     {f'{len(_rel_agents)}명 설정' if _rel_agents else '미사용'}")
    print(f"서버         {cfg.server_id or '(기본)'} · temperature {cfg.temperature}")
    print(f"시나리오 이벤트 {len(cfg.events)}건")
    print(f"소통 채널     문 너머 대화 {'ON' if cfg.talk_through_doors else 'OFF'} · "
          f"휴대폰 메시지 {'ON' if cfg.phone_messages else 'OFF'}")

    req = ContractPreviewRequest(
        location_graph         = cfg.location_graph,
        time_mode              = cfg.time_mode,
        time_per_wave          = cfg.time_per_wave,
        infection_model        = cfg.infection_model,
        extra_fields           = cfg.extra_fields,
        output_format_override = cfg.output_format_override,
        situation_targets      = bool(cfg.location_graph),
        available_targets      = [a.name for a in cfg.agents],
        key_to_alias           = {a.name: a.display_name for a in cfg.agents if a.display_name.strip()},
        talk_through_doors     = cfg.talk_through_doors,
        phone_messages         = cfg.phone_messages,
    )
    try:
        preview = preview_engine_contract(req)
    except Exception as e:
        print(f"\n계약을 생성할 수 없습니다: {e}", file=sys.stderr)
        return EXIT_CONFIG
    print("\n" + "─" * 60 + "\n엔진 프롬프트 계약 (공통)\n" + "─" * 60)
    print(preview.contract)

    # 관계 지도만 에이전트마다 다르다 — 공통 계약을 N번 반복해 찍는 대신
    # 각자에게 실제로 붙는 [아는 사람] 블록만 따로 보여준다. 실존하지 않는 상대
    # key 는 실행 시 계약에서 빠지므로(Simulation._sanitize_relationships) 여기서도
    # 같은 규칙으로 표시해 dry-run 이 실행과 어긋나지 않게 한다.
    if _rel_agents:
        from ABM.prompt_contract import build_relationship_contract

        known_keys = {a.name for a in cfg.agents}
        # 엔진과 같은 2단계 역맵: {display_name: name} 을 먼저 만들고 뒤집는다.
        # display_name 이 겹치면 정방향에서 충돌해 한 명만 살아남는 것까지 실행과 일치.
        _fwd    = {a.display_name: a.name for a in cfg.agents if a.display_name.strip()}
        aliases = {v: k for k, v in _fwd.items()}
        print("\n" + "─" * 60 + "\n에이전트별 관계 지도\n" + "─" * 60)
        for a in _rel_agents:
            valid   = {k: v for k, v in a.relationships.items()
                       if k in known_keys and k != a.name}
            dangled = [k for k in a.relationships if k not in valid]
            print(f"\n## {a.name}")
            print(build_relationship_contract(valid, aliases).strip() or "  (렌더할 관계 없음)")
            for k in dangled:
                why = "자기 자신" if k == a.name else "실존하지 않는 에이전트"
                print(f"  ⚠ {k!r} — {why} (실행 시 제외됨)", file=sys.stderr)
    if preview.warnings:
        print("\n⚠ 계약 경고:", file=sys.stderr)
        for w in preview.warnings:
            print(f"  - {w}", file=sys.stderr)
    return EXIT_OK


def _write_output(text: str, path: str | None) -> None:
    if path is None or path == "-":
        # CSV 는 CRLF 를 직접 넣으므로 Windows 텍스트 모드의 재변환(\r\r\n)을 막는다.
        # (StringIO 로 리다이렉트된 테스트 환경에는 reconfigure 가 없다.)
        try:
            sys.stdout.reconfigure(newline="")
        except (AttributeError, ValueError):
            pass
        sys.stdout.write(text)
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    # newline="" — CSV 는 이미 CRLF 를 직접 넣으므로 파이썬이 한 번 더 변환하면 안 된다
    # (Windows 에서 \r\r\n 이 된다). 마크다운은 \n 만 쓰므로 영향이 없다.
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _finish_db_run(db, run_id: str, sim, status: str) -> None:
    """``backend/api/simulation/runner.py:finalize_run`` 의 DB 부분과 같은 기록."""
    try:
        elapsed = sim._current_elapsed_minutes(sim.completed_waves)
    except Exception:
        elapsed = getattr(sim, "_elapsed_minutes", None)
    try:
        db.finish_run(
            run_id, status, sim.completed_waves, len(sim.shared_log),
            active_agents=sim.active_agents,
            pending_wave=sim._pending_wave,
            elapsed_minutes=elapsed,
            timed_events=sim.export_timed_events() if hasattr(sim, "export_timed_events") else None,
        )
    except Exception:
        pass
    # 스냅샷까지 남겨야 GUI 의 /load · /resume · 인터뷰가 CLI 실행에도 동작한다.
    try:
        snapshots = {key: agent.memory for key, agent in sim.agents.items()}
        try:
            states = sim.export_agent_state()
        except Exception:
            states = None
        db.save_agent_snapshots(run_id, snapshots, states)
    except Exception:
        pass


def _write_run_bundle(directory, cfg, scenario_name, res, status, include, shared_log=None, events=None):
    """실행 종료 상태를 GUI 컨텍스트 조회와 같은 프롬프트 조립 경로로 저장한다.

    ``shared_log``/``events`` 를 주면(재개 실행의 전체 이력) 문서·CSV 를 그것으로 만든다.
    """
    from ABM.export.csv import render_location_csv
    from ABM.export.markdown import render_markdown

    shared_log = res.shared_log if shared_log is None else shared_log
    events = res.events if events is None else events
    _write_output(render_markdown(
        config=cfg.model_dump(), shared_log=shared_log, events=events,
        scenario_name=scenario_name, status=status, include=include,
    ), os.path.join(directory, "scenario.md"))
    _write_output(render_location_csv(shared_log, events),
                  os.path.join(directory, "locations.csv"))
    sim = res.sim
    for index, (name, agent) in enumerate(sim.agents.items(), 1):
        ctx = sim._assemble_agent_prompt(name)
        memory = sim._fresh_memory_block(name, sim._current_elapsed_minutes())
        messages = agent.build_messages(
            sim.background_log, ctx["visible_agents"], ctx["key_to_alias"],
            ctx["target_sections"], ctx["location_name"], ctx["situation_targets"],
            ctx["ephemeral_msgs"], memory,
        )
        parts = [f"# {name} — 최종 컨텍스트\n",
                 "실행 종료 상태에서 재구성한 다음 호출용 메시지입니다.\n"]
        for number, message in enumerate(messages, 1):
            parts.append(f"## {number}. {message['role']}\n\n{message['content']}\n")
        # 순번으로 정규화 후 이름 충돌과 . / .. 경로를 방지한다.
        filename = f"{index:03d}_{safe_filename(name)}.md"
        _write_output("\n".join(parts), os.path.join(directory, "contexts", filename))


def cmd_run(args) -> int:
    cfg, scenario_name = _build_config(args)
    fmt, ext, include = _resolve_format(args)

    if args.dry_run:
        return _dry_run(cfg, scenario_name)

    n = max(1, args.runs)
    bundle_dir = getattr(args, "output_dir", None)
    if bundle_dir and (args.output or args.outdir or fmt != "md"):
        raise ConfigError("--output-dir 은 -o/--output, --outdir, --format csv 와 함께 쓸 수 없습니다.")
    if n > 1 and not (args.outdir or bundle_dir):
        raise ConfigError("-n/--runs 가 2 이상이면 --outdir 이 필요합니다.")
    if args.output and args.output != "-" and n > 1:
        raise ConfigError("-o/--output 은 단일 실행에만 쓸 수 있습니다 (-n > 1 이면 --outdir).")
    if args.seed is not None and args.concurrency > 1:
        print("⚠ --seed 는 전역 random 을 건드리므로 --concurrency > 1 에서는 "
              "재현성을 보장하지 않습니다.", file=sys.stderr)

    from ABM.config import LOG_DIR
    from ABM.db import SimDB
    from ABM.export.csv import render_location_csv
    from ABM.export.markdown import render_markdown
    from ABM.simulation.headless import run_config
    from backend.api.simulation.runtime.llm_config import _make_agent_llm_map, _make_llm

    progress = Progress(args.quiet, n, cfg.max_waves)
    stop_ev = threading.Event()

    def _on_sigint(signum, frame):
        stop_ev.set()
        print("\n중지 신호 — 진행 중인 wave 를 마치고 종료합니다 "
              "(한 번 더 누르면 강제 종료).", file=sys.stderr)
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except ValueError:
        pass  # 메인 스레드가 아니면 핸들러 설치 불가 — 조용히 넘어간다

    results: list[dict] = []
    results_lock = threading.Lock()

    with LLMRuntime():
        llm       = _make_llm(cfg.server_id, cfg.temperature)
        agent_llm = _make_agent_llm_map(cfg)
        sim_db_path = os.path.join(LOG_DIR, "simulation.db")
        # SimDB 는 커넥션이 스레드 로컬이라 인스턴스 하나를 공유해도 안전하다(WAL).
        db = None if args.no_db else SimDB(sim_db_path)

        with tempfile.TemporaryDirectory(prefix="abm_cli_") as tmp_root:

            def _one(i: int) -> dict:
                idx = i + 1
                run_id = str(uuid.uuid4())
                log_dir = os.path.join(tmp_root, f"cli_run_{run_id}")
                os.makedirs(log_dir, exist_ok=True)
                if args.seed is not None:
                    random.seed(args.seed + i)
                started = time.time()
                if db is not None:
                    prior = db.get_run(args.resume) if getattr(args, "resume", None) else None
                    start_wave = ((prior.get("start_wave") or 0) + (prior.get("total_waves") or 0)) if prior else 0
                    db.create_run(run_id, cfg.scenario_id, scenario_name, cfg.model_dump_json(),
                                  start_wave=start_wave, resumed_from=getattr(args, "resume", None))
                try:
                    res = run_config(
                        cfg,
                        llm=llm,
                        agent_llm=agent_llm,
                        log_dir=log_dir,
                        db=db,
                        sim_id=run_id,
                        stop_event=stop_ev,
                        on_event=progress.callback(idx),
                        resume_from=getattr(args, "resume", None),
                        extend=getattr(args, "extend", None),
                    )
                except Exception as e:
                    if db is not None:
                        try:
                            db.finish_run(run_id, "error", 0, 0)
                        except Exception:
                            pass
                    progress.say(f"[run {idx}/{n}] ❌ 실행 실패: {e}")
                    return {"idx": idx, "error": e, "run_id": run_id}

                status = "stopped" if stop_ev.is_set() else "done"
                if db is not None:
                    _finish_db_run(db, run_id, res.sim, status)

                # 이번 run 은 메모리의 shared_log/events 를 그대로 쓴다(--no-db 에서도 문서가 나온다).
                # 재개 실행이면 앞선 실행들의 기록을 DB 에서 읽어 앞에 붙여, 문서·CSV 가
                # 시나리오 처음부터의 전체 기간을 담게 한다.
                shared_log, events = res.shared_log, res.events
                if getattr(args, "resume", None) and db is not None:
                    prior_log, prior_events = _resume_history(db, args.resume)
                    shared_log = prior_log + shared_log
                    events = prior_events + events

                if bundle_dir:
                    directory = bundle_dir if n == 1 else os.path.join(bundle_dir, f"run_{idx:03d}")
                    # 기존 결과를 덮어쓰지 않도록 실행별 고유 디렉토리를 만든다.
                    directory = os.path.join(directory, run_id)
                    _write_run_bundle(directory, cfg, scenario_name, res, status, include,
                                      shared_log=shared_log, events=events)
                    progress.say(f"→ {directory}")

                if fmt == "csv":
                    doc = render_location_csv(shared_log, events)
                else:
                    doc = render_markdown(
                        config=cfg.model_dump(),
                        shared_log=shared_log,
                        events=events,
                        scenario_name=scenario_name,
                        status=status,
                        include=include,
                    )
                progress.say(
                    f"[run {idx}/{n}] ✅ {res.end_reason or status} · "
                    f"wave {res.completed_waves} · 턴 {res.total_turns}"
                    + (f"(시도 {res.attempted_turns})" if res.attempted_turns != res.total_turns else "")
                    + " · "
                    f"{time.time() - started:.0f}s"
                )
                if res.end_reason == "no_progress" and db is not None:
                    # 진행률이 아니라 조치 안내라 --quiet 에서도 낸다.
                    print(
                        f"⚠ [run {idx}/{n}] 성공한 응답이 이어지지 않아 멈췄습니다(LLM 연결 등). "
                        f"마지막 정상 wave 시각에서 이어 가려면: python -m ABM.cli run --resume {run_id}"
                        + (f" --output-dir {bundle_dir}" if bundle_dir else ""),
                        file=sys.stderr, flush=True,
                    )
                return {
                    "idx": idx, "run_id": run_id, "doc": doc, "error": None,
                    "end_reason": res.end_reason,
                    "waves": res.completed_waves, "turns": res.total_turns,
                    "attempted_turns": res.attempted_turns,
                }

            if args.concurrency > 1 and n > 1:
                with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                    for r in pool.map(_one, range(n)):
                        with results_lock:
                            results.append(r)
            else:
                for i in range(n):
                    results.append(_one(i))
                    if stop_ev.is_set():
                        break

    # ── 출력 ──────────────────────────────────────────────────────────────────
    tag = now_tag()
    base = safe_filename(scenario_name)
    for r in sorted(results, key=lambda x: x["idx"]):
        if bundle_dir:
            continue
        if r.get("error") is not None:
            continue
        if n > 1:
            path = os.path.join(args.outdir, f"{base}_run{r['idx']}_{tag}{ext}")
        elif args.output:
            path = args.output
        elif args.outdir:
            path = os.path.join(args.outdir, f"{base}_{tag}{ext}")
        else:
            path = f"{base}_{tag}{ext}"
        _write_output(r["doc"], path)
        if path != "-":
            print(f"→ {path}", file=sys.stderr)

    # ── 요약 ──────────────────────────────────────────────────────────────────
    ok      = [r for r in results if r.get("error") is None]
    errored = [r for r in results if r.get("error") is not None]
    strict_hits = [r for r in ok if r.get("end_reason") in _STRICT_END_REASONS]
    if n > 1 or not args.quiet:
        by_reason: dict[str, int] = {}
        for r in ok:
            by_reason[r.get("end_reason") or "?"] = by_reason.get(r.get("end_reason") or "?", 0) + 1
        parts = " / ".join(f"{k} {v}" for k, v in sorted(by_reason.items()))
        avg_w = sum(r["waves"] for r in ok) / len(ok) if ok else 0
        avg_t = sum(r["turns"] for r in ok) / len(ok) if ok else 0
        print(f"완료 {len(ok)} / 오류 {len(errored)}"
              f"{(' — ' + parts) if parts else ''} · "
              f"평균 wave {avg_w:.1f} · 평균 턴 {avg_t:.1f}", file=sys.stderr)

    if errored:
        return EXIT_RUNTIME
    if args.strict and strict_hits:
        return EXIT_STRICT
    return EXIT_OK


# ── export 서브커맨드 ─────────────────────────────────────────────────────────

def cmd_export(args) -> int:
    from ABM.config import LOG_DIR
    from ABM.db import SimDB
    from ABM.export.csv import render_location_csv
    from ABM.export.markdown import render_markdown

    fmt, ext, include = _resolve_format(args)
    db = SimDB(os.path.join(LOG_DIR, "simulation.db"))

    run_id = args.run_id
    if not run_id:
        if not args.scenario_name:
            raise ConfigError("--run-id 또는 --scenario <name> 이 필요합니다.")
        runs = [r for r in db.get_runs() if (r.get("scenario_name") or "") == args.scenario_name]
        if not runs:
            raise ConfigError(f"'{args.scenario_name}' 시나리오의 실행 기록이 없습니다.")
        # get_runs() 는 started_at DESC 정렬이라 첫 항목이 최신이다.
        run_id = runs[0]["run_id"]

    run = db.get_run(run_id)
    if run is None:
        raise ConfigError(f"실행을 찾을 수 없습니다: {run_id}")
    try:
        config = json.loads(run.get("config_json") or "{}")
    except json.JSONDecodeError:
        config = {}

    log    = db.get_run_log(run_id)
    events = db.get_run_events(run_id)
    if fmt == "csv":
        doc = render_location_csv(log, events)
    else:
        doc = render_markdown(
            config=config,
            shared_log=log,
            events=events,
            scenario_name=run.get("scenario_name") or "시나리오",
            status=run.get("status") or "",
            include=include,
        )
    path = args.output
    if path and path != "-" and os.path.isdir(path):
        path = os.path.join(
            path, f"{safe_filename(run.get('scenario_name') or '시나리오')}_{now_tag()}{ext}")
    _write_output(doc, path)
    if path and path != "-":
        print(f"→ {path}", file=sys.stderr)
    return EXIT_OK


# ── 인자 파서 ─────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m ABM.cli",
        description="시나리오 JSON → 시뮬레이션 → 스크린플레이 마크다운 / 위치 이력 CSV (GUI 불필요)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = p.add_subparsers(dest="command", required=True)

    def _add_toggles(sp):
        # 기본값 md — 기존 사용자는 아무것도 바뀌지 않는다.
        sp.add_argument("--format", choices=sorted(FORMAT_EXT), default="md",
                        help="출력 포맷: md=스크린플레이 마크다운(기본), csv=위치 이력")
        sp.add_argument("--include", metavar="a,b,c",
                        help="포함할 항목 (기본: 전부, 마크다운 전용)")
        sp.add_argument("--exclude", metavar="a,b,c", help="제외할 항목 (마크다운 전용)")

    # run ---------------------------------------------------------------------
    r = sub.add_parser("run", help="시나리오를 실행하고 문서(마크다운/CSV)를 만든다")
    r.add_argument("--resume", metavar="RUN_ID",
                   help="멈춘 실행을 저장 상태에서 이어 실행(새 실행 ID, 누적 wave·시각). 시나리오 파일 대신 쓴다")
    r.add_argument("scenario", nargs="?", help="시나리오 JSON 경로")
    r.add_argument("--scenario-id", help="DB(simulation_scenarios)에 저장된 시나리오 id")
    r.add_argument("-o", "--output", help="출력 파일 (- 면 stdout)")
    r.add_argument("--outdir", help="출력 디렉토리 (-n > 1 이면 필수)")
    r.add_argument("--output-dir", help="실행별 폴더에 scenario.md, locations.csv, contexts/*.md 를 함께 저장")
    r.add_argument("-n", "--runs", type=int, default=1, help="반복 실행 횟수 (기본 1)")
    r.add_argument("--concurrency", type=int, default=1, help="동시 실행 수 (기본 1)")
    _add_toggles(r)
    r.add_argument("--max-waves", type=int, help="config 오버라이드")
    r.add_argument("--target-minutes", type=int, help="목표 기간(분). 0 = 미사용")
    r.add_argument("--end-at", metavar="'N일차 HH:MM'",
                   help="종료 시각(예: '7일차 24:00'). none = 미사용. --resume 과 함께면 이번 연장의 종료 시각")
    r.add_argument("--add", metavar="기간", help="--resume 연장: 지금부터 추가로 진행할 기간(예: 1일, 12시간, 90분)")
    r.add_argument("--to-original-end", action="store_true",
                   help="--resume 연장: 원래 시나리오의 종료 시점까지(끊긴 실행 복구)")
    r.add_argument("--server-id", help="LLM 서버 id 오버라이드")
    r.add_argument("--temperature", type=float, help="샘플링 온도 오버라이드")
    r.add_argument("--step-delay", type=float, help="wave 간 대기(초) 오버라이드")
    r.add_argument("--seed", type=int, help="random 시드 (N회 실행은 seed+i)")
    r.add_argument("--no-db", action="store_true", help="simulation.db 에 기록하지 않는다")
    r.add_argument("--dry-run", action="store_true",
                   help="설정 검증 + 엔진 계약 출력만 하고 실행하지 않는다")
    r.add_argument("--quiet", action="store_true", help="stderr 진행률 억제")
    r.add_argument("--strict", action="store_true",
                   help="end_reason 이 no_progress/no_agents 면 종료 코드 1")
    r.set_defaults(func=cmd_run)

    # export ------------------------------------------------------------------
    e = sub.add_parser("export", help="이미 끝난 실행을 문서(마크다운/CSV)로 다시 뽑는다")
    e.add_argument("--run-id", help="simulation_runs.run_id")
    e.add_argument("--scenario", dest="scenario_name", help="시나리오 이름 (--latest 와 함께)")
    e.add_argument("--latest", action="store_true",
                   help="--scenario 의 가장 최근 실행 (기본 동작이라 생략 가능)")
    e.add_argument("-o", "--output", help="출력 파일 또는 디렉토리 (기본 stdout)")
    _add_toggles(e)
    e.set_defaults(func=cmd_export)

    return p


def _utf8_stdio() -> None:
    """표준 출력·오류를 UTF-8 로 맞춘다.

    Windows 에서 `> out.md`·파이프로 리다이렉트하면 기본 인코딩이 로캘(cp949)이라 마크다운의
    이모지(🕐·🦠)나 경고의 ⚠ 에서 UnicodeEncodeError 로 죽고, 죽지 않아도 파일이 cp949 로
    저장된다(`-o` 파일 출력은 이미 UTF-8). 대화형 콘솔은 영향이 없고, Linux·macOS 는 원래 UTF-8 이다.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass   # StringIO 로 바꿔 끼운 테스트 환경 등 — reconfigure 가 없다


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"오류: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("중단됨", file=sys.stderr)
        return EXIT_RUNTIME
    except Exception as e:                              # noqa: BLE001 — 최상위 방어선
        import traceback
        traceback.print_exc()
        print(f"실행 오류: {e}", file=sys.stderr)
        return EXIT_RUNTIME


if __name__ == "__main__":
    sys.exit(main())
