"""GUI 없이 ``SimStartConfig`` 하나로 시뮬레이션을 돌리는 순수 러너.

원래 이 조립 로직은 ``backend/api/simulation/runtime/lifecycle.py:_run()`` 안에
FastAPI 전역(``_sim`` dict, SSE 큐, run row 생성)과 뒤엉켜 있었다. 여기로 옮겨
"설정 → Agent들 + Simulation → sim.run() → 결과 수집"만 남기고, lifecycle 은
SSE 큐 연결과 run row 생명주기만 담당하는 얇은 래퍼가 됐다.

**이 모듈이 GUI ``/start`` 의 유일한 실행 경로다.** 즉 여기를 고치면 CLI와 GUI가
함께 바뀐다(그게 목적이다) — Simulation/sim.run 인자를 하나라도 빠뜨리면 GUI가
같이 회귀한다.

``/load`` · ``/resume`` 은 과거 실행 상태를 복원하는 별도 조립 경로(load.py ·
resume.py)를 쓴다. CLI 재개는 resume_from으로 저장 상태를 복원한다.
"""
from __future__ import annotations

import queue as _queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .core import _PERSIST_EVENTS


@dataclass
class RunResult:
    """한 번의 ``run_config()`` 실행 결과.

    ``events`` 는 ``_PERSIST_EVENTS`` 에 속한 이벤트만 담는다 — DB에 기록되는 것과
    정확히 같은 집합이라 ``db.get_run_events(run_id)`` 로 다시 읽어도 동일하고,
    마크다운 내보내기(``ABM/export/markdown.py``)가 그대로 소비할 수 있다.
    항목 모양도 DB 조회 결과와 같다: ``{wave, event_type, data, timestamp}``.
    """

    run_id:          str
    shared_log:      list[dict]
    events:          list[dict]
    edges:           list[dict]
    end_reason:      str
    completed_waves: int
    total_turns:     int          # 이번 실행에서 기록된 턴 수(DB simulation_log 행과 같은 기준)
    attempted_turns: int = 0      # 배정·시도한 턴 수(파싱 실패·중지 포함) — 기록 수와 다를 수 있다
    # 실행이 끝난 Simulation 객체. lifecycle 이 finalize_run(스냅샷 저장 등)에 쓰고
    # /continue 가 이어받는다. 순수 CLI 소비자는 무시해도 된다.
    sim:             Any = field(default=None, repr=False)


def run_config(
    cfg,
    *,
    llm,
    agent_llm:    dict | None                    = None,
    log_dir:      str,
    db                                            = None,
    sim_id:       str | None                     = None,
    event_queue:  "_queue.Queue | None"          = None,
    stop_event:   threading.Event | None         = None,
    on_event:     Callable[[str, dict], None] | None = None,
    on_sim_ready: Callable[[Any], None] | None   = None,
    resume_from: str | None = None,
    extend=None,
) -> RunResult:
    """``SimStartConfig`` 를 실행하고 결과를 모아 돌려준다.

    Parameters
    ----------
    cfg
        ``backend.api.simulation.schemas.SimStartConfig`` 인스턴스. (ABM 이 pydantic
        모델을 import 하지 않도록 타입 힌트는 붙이지 않는다 — 덕 타이핑.)
    llm
        ``(messages, max_tokens=…) -> (content, reasoning, usage)`` 동기 콜러블.
        보통 ``backend/api/simulation/runtime/llm_config.py:_make_llm()`` 의 결과.
    agent_llm
        에이전트 키 → 콜러블 오버라이드 맵(``_make_agent_llm_map()``). 없으면 전부 ``llm``.
    log_dir
        agent 로그 json · shared_log.json · edges.json 이 쌓이는 디렉토리.
        **동시 실행할 때는 run 마다 반드시 다른 경로를 줄 것** (서로 덮어쓴다).
    db
        ``ABM.db.SimDB`` 또는 None. None 이면 턴/이벤트가 DB에 기록되지 않는다.
        run row(``create_run``/``finish_run``)는 호출자 책임이다.
    sim_id
        DB 기록에 쓰이는 run id. 생략하면 새 uuid4.
    event_queue
        SSE 소비자용 큐(GUI 경로). CLI 는 None.
    stop_event
        외부 중지 신호. 생략하면 내부에서 새로 만든다.
    on_event
        모든 emit 에 대해 ``(event_type, data)`` 로 호출되는 진행률 콜백. 이 콜백에서
        난 예외는 시뮬레이션을 죽이지 않고 무시된다.
    on_sim_ready
        ``Simulation`` 생성 직후 · ``run()`` 시작 **전에** 그 객체로 한 번 호출된다.
        lifecycle 이 ``_sim`` 전역을 채우는 자리라 순서가 곧 GUI 동작이다.
    resume_from / extend
        재개할 실행 id 와 그 연장 조건(``ABM/simulation/extend.py::Extension``, ``resolve_extension`` 결과).
        재개에서는 시나리오의 목표 기간·종료 시각을 다시 적용하지 않고 이 조건만 쓴다. None 이면 max_waves 까지.
    """
    from ..agent import Agent
    from . import Simulation

    run_sim_id = sim_id or str(uuid.uuid4())
    stop_ev    = stop_event or threading.Event()

    prior = db.get_run(resume_from) if resume_from and db is not None else None
    if resume_from and not prior:
        raise ValueError("Resume requires an existing run and database")

    agents = {
        a.name: Agent(a.name, a.system_prompt, log_dir,
                      token_limit=cfg.token_limit,
                      extra_fields=[f.model_dump() for f in cfg.extra_fields],
                      # 오버라이드가 실제로 설정됐을 때만 전달. 비어 있으면
                      # 엔진이 현재 설정으로 출력 계약을 생성한다.
                      output_format_template=cfg.effective_output_format_override())
        for a in cfg.agents
    }
    from .extend import Extension
    extend = extend or Extension()
    if prior and extend.end_estimate(prior.get("elapsed_minutes") or 0) is not None \
            and (prior.get("elapsed_minutes") or 0) >= extend.end_estimate(prior.get("elapsed_minutes") or 0):
        raise ValueError("The extension end has already passed")
    if prior:
        from ..memory_compressor import build_memory_block
        # 구조화 기억을 새 run 으로 이어받는다 — 새 run 의 압축·다음 재개도 이전 기억을 본다.
        db.copy_structured_memory(resume_from, run_sim_id)
        snapshots = db.get_agent_snapshots(resume_from)
        aliases = {a.name: a.display_name for a in cfg.agents if a.display_name.strip()}
        for name, agent in agents.items():
            agent.memory = list(snapshots[name])
            block = build_memory_block(resume_from, name, db, key_to_alias=aliases,
                                       now_elapsed=prior.get("elapsed_minutes") or 0)
            if block:
                agent._memory_block = block
    background_log = [{"role": "user", "content": f"[배경] {cfg.background}"}]

    # initial_active 설정 — False인 에이전트는 비활성으로 시작
    initial_agents = [a.name for a in cfg.agents if a.initial_active]
    init_param = None if len(initial_agents) == len(cfg.agents) else initial_agents

    # display_name → key 매핑 (한국어 이름을 target으로 사용해도 올바른 키로 resolve)
    alias_map = {a.display_name: a.name for a in cfg.agents if a.display_name.strip()}
    agent_locations = {a.name: a.location           for a in cfg.agents}
    agent_visuals   = {a.name: a.visual_description for a in cfg.agents}
    # 관계 지도 — 에이전트별 [아는 사람] 계약 블록과 <TARGETS> 관계 라벨의 원본.
    # 비어 있는 시나리오는 엔진이 블록을 아예 만들지 않는다(기존 동작 불변).
    agent_relationships = {a.name: dict(a.relationships) for a in cfg.agents}

    import json
    if prior and prior.get("active_agents_json") is not None:
        init_param = json.loads(prior["active_agents_json"])

    sim = Simulation(
        agents, background_log, log_dir,
        llm=llm,
        event_queue=event_queue,
        stop_event=stop_ev,
        initial_agents=init_param,
        name_aliases=alias_map,
        sim_id=run_sim_id,
        db=db,
        agent_relationships=agent_relationships,
        # 역할형 에이전트 — 새 시작/불러오기/이어하기 세 경로 모두 같은 줄로 전달해야 한다.
        role_type_agents={a.name for a in cfg.agents if a.role_type},
        # 처음부터 면역(R) — **새 실행 전용**. /load·/resume(runtime/load.py·resume.py)은 저장 상태를 쓰므로
        # 일부러 넘기지 않는다(시작 옵션을 다시 적용하지 않는다).
        initially_immune_agents=set() if prior else {a.name for a in cfg.agents if a.infection_start_status == "R"},
        system_agent=cfg.system_agent.model_dump(),
        agent_locations=agent_locations,
        agent_visuals=agent_visuals,
        agent_llm=agent_llm or {},
        location_graph=[{"name": n.name, "connects_to": n.connects_to, "is_exterior": n.is_exterior, "zone": n.zone, "is_zone_entry": n.is_zone_entry} for n in cfg.location_graph],
        # 백엔드 스키마가 아직 이 필드를 갖고 있지 않을 수 있으므로 getattr로 안전하게.
        # 기본값 "targeted" = 기존 라우팅 동작 그대로.
        perception_mode=getattr(cfg, "perception_mode", "targeted"),
        # 소통 채널 토글 — 세 조립 경로(/start·headless, /load, /resume)가 같아야 한다(빠뜨리면 그 경로만 꺼진다).
        talk_through_doors=getattr(cfg, "talk_through_doors", False),
        phone_messages=getattr(cfg, "phone_messages", False),
        lang_fix_enabled=cfg.lang_fix_enabled,
        lang_fix_retries=cfg.lang_fix_retries,
        llm_max_tokens=cfg.llm_max_tokens,
        sim_start_time=cfg.sim_start_time,
        sim_start_weekday=cfg.sim_start_weekday,
        time_per_wave=cfg.time_per_wave,
        time_mode=cfg.time_mode,
        time_categories=[c.model_dump() for c in cfg.time_categories],
        # 백엔드 스키마가 아직 이 필드를 갖고 있지 않을 수 있으므로 getattr로 안전하게.
        time_estimation_mode=getattr(cfg, "time_estimation_mode", "category"),
        idle_minutes_schedule=cfg.idle_minutes_schedule,
        max_scene_jump_minutes=cfg.max_scene_jump_minutes,
        max_daytime_jump_minutes=cfg.max_daytime_jump_minutes,
        memory_time_anchor_enabled=cfg.memory_time_anchor_enabled,
        memory_time_anchor_threshold_minutes=cfg.memory_time_anchor_threshold_minutes,
        state_categories=[c.model_dump() for c in cfg.state_categories],
        zone_travel_min_minutes=cfg.zone_travel_min_minutes,
        zone_travel_max_minutes=cfg.zone_travel_max_minutes,
        infection_model=cfg.infection_model.model_dump(),
        elapsed_minutes_init=(prior.get("elapsed_minutes") or 0) if prior else 0,
        wave_base_init=((prior.get("start_wave") or 0) + (prior.get("total_waves") or 0)) if prior else 0,
    )

    if prior:
        sim.restore_agent_state(db.get_agent_states(resume_from))

    if on_sim_ready is not None:
        on_sim_ready(sim)

    # ── 이벤트 수집 ────────────────────────────────────────────────────────────
    # `_emit` 을 인스턴스 속성으로 감싼다. 원본 바운드 메서드를 그대로 먼저 호출하므로
    # SSE 큐 push 와 DB log_event 는 손대지 않은 채 그대로 일어난다.
    # **끝나면 반드시 벗겨낸다** — /continue 가 같은 Simulation 객체로 run() 을 다시
    # 부르는데, 래퍼가 남아 있으면 끝난 run 의 리스트에 계속 append 되어 샌다.
    collected:  list[dict] = []
    end_data:   dict       = {}
    orig_emit              = sim._emit

    def _wrapped_emit(event_type: str, data: dict) -> None:
        orig_emit(event_type, data)
        if event_type in _PERSIST_EVENTS:
            collected.append({
                # `_emit` 이 DB에 쓰는 wave 와 같은 규칙(없으면 0) — `wave` 키가 없는
                # 이벤트가 DB와 다른 값을 갖지 않도록.
                "wave":       data.get("wave", 0),
                "event_type": event_type,
                "data":       data,
                "timestamp":  time.time(),
            })
        elif event_type == "simulation_end":
            end_data.update(data)
        if on_event is not None:
            try:
                on_event(event_type, data)
            except Exception:
                pass  # 진행률 출력 실패가 시뮬레이션을 죽이면 안 된다

    sim._emit = _wrapped_emit
    try:
        sim.run(
            cfg.start_agent,
            max_waves=cfg.max_waves,
            step_delay=cfg.step_delay,
            events=[e.model_dump() for e in cfg.events if not prior or e.at_time],
            resume_wave=json.loads(prior["pending_wave_json"]) if prior and prior.get("pending_wave_json") else None,
            starvation_waves=cfg.starvation_waves,
            # 재개는 연장 조건(extend)만 쓴다 — 원래 종료 조건은 다시 적용하지 않는다.
            target_duration_minutes=extend.target_minutes if prior else cfg.target_duration_minutes,
            timed_events_state=json.loads(prior["timed_events_json"]) if prior and prior.get("timed_events_json") else None,
            end_elapsed_minutes=extend.end_elapsed if prior else cfg.end_elapsed_minutes(),
        )
    finally:
        sim.__dict__.pop("_emit", None)

    return RunResult(
        run_id          = run_sim_id,
        shared_log      = sim.shared_log,
        events          = collected,
        edges           = sim.edges,
        end_reason      = end_data.get("end_reason", ""),
        completed_waves = sim.completed_waves,
        total_turns     = int(end_data.get("total_turns", 0) or 0),
        attempted_turns = int(end_data.get("attempted_turns", 0) or 0),
        sim             = sim,
    )
