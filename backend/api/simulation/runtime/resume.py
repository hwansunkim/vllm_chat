"""/resume/{run_id} — 과거 실행 상태를 복원해 새 run 으로 이어서 실행."""
from __future__ import annotations

import json
import os
import queue
import threading
import uuid

from fastapi import APIRouter, HTTPException

from ..runner import finalize_run, infection_badge_snapshot, swap_event_queue
from ABM.simulation.extend import ExtensionError, original_end, resolve_extension

from ..schemas import ResumeRequest, SimStartConfig
from ..state import _BUSY_STATES, _sim, _sim_lock, get_sim_db
from .llm_config import _make_agent_llm_map, _make_llm


router = APIRouter()


@router.post("/resume/{run_id}")
def resume_simulation(run_id: str, req: ResumeRequest | None = None):
    """과거 실행 상태를 복원해 이어서 실행.

    본문(``ResumeRequest``)의 연장 조건 하나로 끝난다 — 추가 기간 / 종료 시각 / 원래 종료 시각까지. 원래 시나리오의
    목표 기간·종료 시각은 다시 적용하지 않는다(docs/decisions.md 2026-11-20). 본문이 없으면 max_waves 까지.
    """
    req = req or ResumeRequest()
    run_sim_id = str(uuid.uuid4())
    with _sim_lock:
        if _sim["status"] in _BUSY_STATES:
            raise HTTPException(409, "Simulation already running")
        _sim["status"]     = "running"
        _sim["run_sim_id"] = run_sim_id

    db = get_sim_db()
    run = db.get_run(run_id)
    def _rollback():
        """낙관적 상태 전환을 되돌린다 — 거부된 요청의 새 실행 ID 가 전역 상태에 남지 않게(Codex 리뷰 2026-11-20 P2)."""
        with _sim_lock:
            _sim["status"] = "idle"
            if _sim.get("run_sim_id") == run_sim_id:
                _sim["run_sim_id"] = None

    if run is None:
        _rollback()
        raise HTTPException(404, "Run not found")

    config_json = run.get("config_json") or "{}"
    try:
        cfg_dict = json.loads(config_json)
        if not cfg_dict.get("agents"):
            raise ValueError("empty config")
        cfg = SimStartConfig(**cfg_dict)
    except Exception:
        _rollback()
        raise HTTPException(400, "이 실행은 설정 스냅샷이 없어 재개할 수 없습니다")

    try:
        sh, sm = (int(x) for x in (cfg.sim_start_time or "09:00").split(":"))
        extend = resolve_extension(
            run.get("elapsed_minutes") or 0, sh * 60 + sm,
            add_minutes=req.target_duration_minutes,
            end_day=req.sim_end_day, end_time=req.sim_end_time,
            to_original_end=req.to_original_end, original=original_end(cfg),
        )
    except ExtensionError as e:
        _rollback()
        raise HTTPException(400, str(e))

    # 이 재개 run 의 첫 wave 가 가질 누적 표시 wave 번호.
    # 직전 run 의 시작점(start_wave, 구버전 row 는 0) + 그 run 이 완료한 wave 수.
    prior_cum = (run.get("start_wave") or 0) + (run.get("total_waves") or 0)

    snapshots        = db.get_agent_snapshots(run_id)
    saved_states     = db.get_agent_states(run_id)
    active_json      = run.get("active_agents_json")
    pending_json     = run.get("pending_wave_json")
    saved_active     = set(json.loads(active_json))  if active_json  else None
    saved_pending    = json.loads(pending_json)       if pending_json else None

    eq      = queue.Queue()
    stop_ev = threading.Event()
    swap_event_queue(eq, stop_ev,
                     shared_log=[], edges=[], sim_obj=None)

    def _run():
        new_db     = None
        sim = None
        try:
            from ABM.agent import Agent
            from ABM.simulation import Simulation
            from ABM.db import SimDB
            from ABM.config import LOG_DIR
            from ABM.memory_compressor import build_memory_block

            llm       = _make_llm(cfg.server_id, cfg.temperature)
            agent_llm = _make_agent_llm_map(cfg)
            new_db        = SimDB(os.path.join(LOG_DIR, "simulation.db"))
            scenario_name = run.get("scenario_name")
            new_db.create_run(run_sim_id, run.get("scenario_id"), scenario_name, config_json,
                              start_wave=prior_cum, resumed_from=run_id)
            # 구조화 기억을 새 run 으로 이어받는다(CLI 재개와 같은 규칙) — 새 run 의 첫 압축 뒤나
            # 다시 재개할 때 이전 기억이 빠지지 않는다.
            try:
                new_db.copy_structured_memory(run_id, run_sim_id)
            except Exception as e:   # 기억 복사 실패가 재개 자체를 막지는 않는다(옛 캐시 경로가 첫 압축까지 이어 준다)
                import logging
                logging.getLogger(__name__).warning(f"구조화 기억 복사 실패 {run_id} → {run_sim_id}: {e}")

            alias_map    = {a.display_name: a.name for a in cfg.agents if a.display_name.strip()}
            key_to_alias = {v: k for k, v in alias_map.items()}

            agents = {}
            for a in cfg.agents:
                agent = Agent(
                    a.name, a.system_prompt, LOG_DIR,
                    token_limit=cfg.token_limit,
                    extra_fields=[f.model_dump() for f in cfg.extra_fields],
                    # 오버라이드가 설정된 실행만 전달. 옛 실행의 프리즈 스냅샷은
                    # 무시되고 엔진이 최신 계약을 다시 만든다.
                    output_format_template=cfg.effective_output_format_override(),
                )
                if a.name in snapshots:
                    agent.memory = list(snapshots[a.name])
                # 이 시점엔 sim._sim_id 가 아직 이번 재개의 새 run_id 로 안 바뀌어 있어
                # 라이브 경로(_fresh_memory_block)가 옛 run 의 구조화 기억을 못 본다 —
                # 여기서 옛 run_id 로 한 번 직접 읽어 캐시해둔다(다음 압축이 새 run_id
                # 아래 일어나기 전까지의 다리 역할). "지금"은 옛 run 이 끝난 시점.
                block = build_memory_block(
                    run_id, a.name, db, key_to_alias=key_to_alias,
                    now_elapsed=run.get("elapsed_minutes") or 0,
                )
                if block:
                    agent._memory_block = block
                agents[a.name] = agent

            background_log  = [{"role": "user", "content": f"[배경] {cfg.background}"}]
            init_agents     = list(saved_active) if saved_active is not None else None

            agent_locations = {a.name: a.location          for a in cfg.agents}
            agent_visuals   = {a.name: a.visual_description for a in cfg.agents}
            # 관계 지도도 config 에서 매번 새로 만든다 — 계약 층과 같은 원칙이다.
            # 여기서 빠뜨리면 /start 로는 관계가 붙고 /resume 으로는 조용히 사라진다.
            agent_relationships = {a.name: dict(a.relationships) for a in cfg.agents}

            sim = Simulation(
                agents, background_log, LOG_DIR,
                llm=llm,
                event_queue=eq, stop_event=stop_ev,
                initial_agents=init_agents,
                name_aliases=alias_map,
                sim_id=run_sim_id, db=new_db,
                agent_relationships=agent_relationships,
                # 역할형 에이전트 — 새 시작/불러오기/이어하기 세 경로 모두 같은 줄로 전달해야 한다.
                role_type_agents={a.name for a in cfg.agents if a.role_type},
                system_agent=cfg.system_agent.model_dump(),
                agent_locations=agent_locations,
                agent_visuals=agent_visuals,
                agent_llm=agent_llm,
                location_graph=[{"name": n.name, "connects_to": n.connects_to, "is_exterior": n.is_exterior, "zone": n.zone, "is_zone_entry": n.is_zone_entry} for n in cfg.location_graph],
                # load.py 와 같은 이유 — 빠뜨리면 재개한 실행만 targeted 로 되돌아간다.
                perception_mode=cfg.perception_mode,
                # 소통 채널 토글 — 세 조립 경로(/start·headless, /load, /resume)가 같아야 한다(빠뜨리면 그 경로만 꺼진다).
                talk_through_doors=cfg.talk_through_doors,
                phone_messages=cfg.phone_messages,
                lang_fix_enabled=cfg.lang_fix_enabled,
                lang_fix_retries=cfg.lang_fix_retries,
                llm_max_tokens=cfg.llm_max_tokens,
                sim_start_time=cfg.sim_start_time,
                sim_start_weekday=cfg.sim_start_weekday,
                time_per_wave=cfg.time_per_wave,
                time_mode=cfg.time_mode,
                time_categories=[c.model_dump() for c in cfg.time_categories],
                # load.py 와 같은 이유 — 빠뜨리면 재개한 실행만 category 로 되돌아간다.
                time_estimation_mode=cfg.time_estimation_mode,
                idle_minutes_schedule=cfg.idle_minutes_schedule,
                max_scene_jump_minutes=cfg.max_scene_jump_minutes,
                max_daytime_jump_minutes=cfg.max_daytime_jump_minutes,
                # load.py 와 같은 이유 — 빠뜨리면 재개한 실행만 raw 메모리
                # 시간 앵커가 꺼진다.
                memory_time_anchor_enabled=cfg.memory_time_anchor_enabled,
                memory_time_anchor_threshold_minutes=cfg.memory_time_anchor_threshold_minutes,
                # load.py 와 같은 이유 — 빠뜨리면 재개한 실행만 상태(수면·이동)
                # 기능이 꺼진다.
                state_categories=[c.model_dump() for c in cfg.state_categories],
                zone_travel_min_minutes=cfg.zone_travel_min_minutes,
                zone_travel_max_minutes=cfg.zone_travel_max_minutes,
                infection_model=cfg.infection_model.model_dump(),
                elapsed_minutes_init=run.get("elapsed_minutes") or 0,
                # 재개 run 의 wave 라벨이 직전 run 에 이어지도록 누적 base 주입.
                # 시간·감염·목표기간 계산에는 들어가지 않는다(회귀 방지).
                wave_base_init=prior_cum,
            )
            # 저장된 런타임 상태(이동한 위치, 바뀐 외모, 인지관계)를 시나리오 초기값 위에 덮어씀.
            # 저장된 상태가 없는 구버전 실행은 위 초기값을 그대로 유지한다.
            sim.restore_agent_state(saved_states)

            # 프론트의 initLocationMap()/renderAgentCards()는 이 시점에 아직 SSE가
            # 연결 전이라 시나리오 설정의 초기 위치로 지도·카드를 그려둔다 — 그
            # 상태에서 에이전트가 한 번도 안 움직이면 agent_move 가 안 와서 초기
            # 위치인 채로 안 고쳐진다("이어서 했더니 위치가 리셋된 것처럼 보임").
            # 큐는 스레드 시작 전에 이미 설치돼 있어(swap_event_queue) SSE 연결이
            # 이 시점보다 늦어도 유실되지 않는다 — queue.Queue라 순서대로 쌓인다.
            # UI 동기화용 곁가지라 실패해도 재개 자체를 막으면 안 된다(best-effort).
            try:
                sim._emit("agent_positions_sync", {
                    "wave": prior_cum,
                    "locations": dict(getattr(sim, "_agent_location", {}) or {}),
                })
            except Exception:
                pass

            _sim["agents"]         = sim.agents
            _sim["background_log"] = sim.background_log
            _sim["sim_obj"]        = sim
            _sim["scenario_id"]    = run.get("scenario_id")
            _sim["scenario_name"]  = scenario_name
            _sim["config_json"]    = config_json

            # B9 fix: do NOT replay wave-triggered scenario events on resume.
            # Resume picks up from ``saved_pending`` (the wave the previous run
            # paused at), so wave-keyed events already fired; re-passing them
            # would re-inject system messages and re-toggle enter/exit states.
            # at_time(시계 시각) 이벤트는 예외 — run()이 이번 시작 시점에 이미 지난
            # 시각을 "발동함"으로 표시하므로 다시 넘겨도 되고, 넘겨야 이어가기 중에도
            # "짱구 태권도 16:00" 같은 예정 서사가 유지된다.
            timed_only = [e for e in (cfg.events or [])
                          if getattr(e, "at_time", "")]
            sim.run(
                cfg.start_agent,
                max_waves=cfg.max_waves,
                step_delay=cfg.step_delay,
                events=[e.model_dump() for e in timed_only],
                resume_wave=saved_pending,
                # 재개 시 starvation_waves 유실 방지 — cfg 는 이미 복원된
                # SimStartConfig 라 필드가 존재한다(옛 config_json 의
                # max_silence_waves 는 스키마 validator 가 옮겨 읽는다).
                starvation_waves=cfg.starvation_waves,
                # 연장 조건만 쓴다(원래 목표 기간·종료 시각은 다시 적용하지 않음). 기간은 상대(닿는 wave 까지),
                # 종료 시각은 절대(넘지 않음) — ABM/simulation/extend.py.
                timed_events_state=json.loads(run["timed_events_json"]) if run.get("timed_events_json") else None,
                **extend.run_kwargs(),
            )
            finalize_run(new_db, run_sim_id, stop_ev, sim, eq)
        except Exception as e:
            finalize_run(new_db, run_sim_id, stop_ev, sim, eq, error=e)

    t = threading.Thread(target=_run, daemon=True)
    _sim["thread"] = t
    t.start()
    # 감염 뱃지 복원용 스냅샷 — 스레드가 복원할 저장 상태(saved_states)와 같은 값에서 만든다(/load 와 같은
    # 헬퍼). 이게 없으면 재개 화면에서 감염·면역 뱃지가 다음 전이 때까지 비어 있었다.
    infection = infection_badge_snapshot(
        {k: st.get("infection") for k, st in (saved_states or {}).items() if isinstance(st, dict)})
    return {"status": "resuming", "start_wave": prior_cum, "infection": infection}
