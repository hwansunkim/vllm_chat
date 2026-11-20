"""실행 라이프사이클 엔드포인트: /start, /stop, /continue.

과거 실행을 되살리는 /load · /resume 은 ``load.py`` · ``resume.py`` 에 있다.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import uuid

from fastapi import APIRouter, HTTPException

from ABM.simulation.extend import ExtensionError, original_end, resolve_extension

from ....db.database import get_db
from ..runner import fold_elapsed_and_reset_waves, finalize_run, swap_event_queue
from ..schemas import SimContinueConfig, SimStartConfig
from ..state import _BUSY_STATES, _sim, _sim_lock
from .llm_config import _make_agent_llm_map, _make_llm


router = APIRouter()


def _lookup_scenario_name(scenario_id: str | None) -> str | None:
    """채팅 DB에서 시나리오 표시 이름을 찾는다. 없거나 조회 실패면 None."""
    if not scenario_id:
        return None
    try:
        chat_conn = get_db()
        row = chat_conn.execute(
            "SELECT name FROM simulation_scenarios WHERE id=?",
            (scenario_id,),
        ).fetchone()
        chat_conn.close()
        return row["name"] if row else None
    except Exception:
        return None


# ── /start ────────────────────────────────────────────────────────────────────

@router.post("/start")
def start_simulation(cfg: SimStartConfig):
    run_sim_id = str(uuid.uuid4())
    # Atomic check-and-set so two concurrent /start requests can't both pass,
    # and so a /stop 직후 아직 안 끝난 워커가 있는 동안(``stopping``)에는 못 들어온다.
    with _sim_lock:
        if _sim["status"] in _BUSY_STATES:
            raise HTTPException(409, "Simulation already running")
        _sim["status"]     = "running"
        _sim["run_sim_id"] = run_sim_id
        _sim["shared_log"] = []
        _sim["edges"] = []
        _sim["sim_obj"] = None

    eq      = queue.Queue()
    stop_ev = threading.Event()
    # Install new queue and send sentinel to any old SSE consumer.
    swap_event_queue(eq, stop_ev)

    def _run():
        # Defensive defaults so the except branch can never NameError on
        # `db` even if the very first imports fail.
        db = None
        sim = None
        try:
            from ABM.simulation.headless import run_config
            from ABM.db import SimDB
            from ABM.config import LOG_DIR

            llm       = _make_llm(cfg.server_id, cfg.temperature)
            agent_llm = _make_agent_llm_map(cfg)

            db            = SimDB(os.path.join(LOG_DIR, "simulation.db"))
            scenario_name = _lookup_scenario_name(cfg.scenario_id)
            config_json   = cfg.model_dump_json()
            db.create_run(run_sim_id, cfg.scenario_id, scenario_name, config_json)

            def _on_sim_ready(sim_obj):
                # 조립 직후 · run() 시작 전에 전역을 채운다. 예전 인라인 코드와 같은
                # 자리라 /status·/logs·컨텍스트 조회가 실행 중에 그대로 동작한다.
                nonlocal sim
                sim = sim_obj
                _sim["agents"]         = sim_obj.agents
                _sim["background_log"] = sim_obj.background_log
                _sim["sim_obj"]        = sim_obj
                _sim["scenario_id"]    = cfg.scenario_id
                _sim["scenario_name"]  = scenario_name
                _sim["config_json"]    = config_json

            run_config(
                cfg,
                llm=llm,
                agent_llm=agent_llm,
                log_dir=LOG_DIR,
                db=db,
                sim_id=run_sim_id,
                event_queue=eq,
                stop_event=stop_ev,
                on_sim_ready=_on_sim_ready,
            )
            finalize_run(db, run_sim_id, stop_ev, sim, eq)
        except Exception as e:
            finalize_run(db, run_sim_id, stop_ev, sim, eq, error=e)

    t = threading.Thread(target=_run, daemon=True)
    _sim["thread"] = t
    t.start()
    return {"status": "started"}


# ── /stop ─────────────────────────────────────────────────────────────────────

@router.post("/stop")
def stop_simulation():
    # 워커 스레드가 실제로 wave 루프를 빠져나올 때까지는 ``stopping`` 이다 —
    # 그동안 /start·/continue·/resume 은 거부된다(_BUSY_STATES). 워커가
    # finalize_run 에 도착하면 그때 ``stopped`` 로 확정한다. 이미 끝난
    # (done/stopped/error/idle) 실행에 stop 이 와도 상태는 그대로 두고
    # stop_event 만 세팅한다 — 안 그러면 되돌릴 워커가 없어 상태가 영영
    # ``stopping`` 에 갇힌다.
    ev = _sim.get("stop_event")
    if ev:
        ev.set()
    with _sim_lock:
        if _sim["status"] == "running":
            _sim["status"] = "stopping"
        t = _sim.get("thread")

    # 워커가 현재 wave(대개 LLM 한 라운드)를 마치고 finalize_run 으로 빠져나올
    # 때까지 잠깐 기다린다. 그 사이 finalize 가 상태를 stopped 로 확정하므로,
    # 대부분의 경우 이 응답은 이미 최종 상태를 담는다 — 프론트가 곧바로
    # "이어서 실행" 을 눌러도 409 가 안 난다. 타임아웃을 넘기면(긴 LLM 호출에
    # 걸림) status 는 stopping 으로 남고 프론트가 /status 로 확정을 폴링한다.
    if t is not None and t.is_alive():
        t.join(timeout=15)

    with _sim_lock:
        status = _sim["status"]
    return {"status": status}


# ── /continue ─────────────────────────────────────────────────────────────────

@router.post("/continue")
def continue_simulation(cfg: SimContinueConfig):
    run_sim_id = str(uuid.uuid4())
    with _sim_lock:
        if _sim["status"] not in ("done", "stopped"):
            raise HTTPException(409, "이어서 실행은 완료 또는 중지된 시뮬레이션에서만 가능합니다")
        sim_obj = _sim.get("sim_obj")
        if sim_obj is None:
            raise HTTPException(409, "이어서 실행할 시뮬레이션 상태가 없습니다")
        # 연장 조건 → 절대 종료 경과분. 원래 종료 조건은 다시 적용하지 않는다(docs/decisions.md 2026-11-20).
        try:
            try:
                _orig = original_end(SimStartConfig(**json.loads(_sim.get("config_json") or "{}")))
            except Exception:
                _orig = (None, None)
            extend = resolve_extension(
                sim_obj._current_elapsed_minutes(), getattr(sim_obj, "_sim_start_minutes", 9 * 60),
                add_minutes=cfg.target_duration_minutes,
                end_day=cfg.sim_end_day, end_time=cfg.sim_end_time,
                to_original_end=cfg.to_original_end, original=_orig,
            )
        except ExtensionError as e:
            raise HTTPException(400, str(e))
        _sim["status"]     = "running"
        _sim["run_sim_id"] = run_sim_id

    eq      = queue.Queue()
    stop_ev = threading.Event()
    swap_event_queue(eq, stop_ev)

    def _run():
        db = sim_obj._db
        try:
            scenario_id   = _sim.get("scenario_id")
            scenario_name = _sim.get("scenario_name")

            sim_obj._event_queue    = eq
            sim_obj._stop_event     = stop_ev
            sim_obj._sim_id         = run_sim_id
            # shared_log 이 이어지므로 내보내기 이벤트 범위도 이어 붙인다(feeds./events).
            run_ids = getattr(sim_obj, "_export_run_ids", None)
            if isinstance(run_ids, list):
                run_ids.append(run_sim_id)
            # 이번까지의 총 경과를 _elapsed_minutes로 접고 completed_waves를 0으로
            # 되돌린다 — 접기를 빠뜨리면 fixed 모드에서 에이전트가 보는 [현재 시각]이
            # 시나리오 시작 시각으로 되감긴다. 순서 의존이 있어 헬퍼로 묶어뒀다.
            fold_elapsed_and_reset_waves(sim_obj)

            config_json = _sim.get("config_json") or "{}"

            # 원래 실행의 starvation_waves 를 복원해 run()에 다시 넘긴다
            # (옛 config_json 의 max_silence_waves 는 스키마 validator 가 옮겨 읽는다).
            # /continue 요청 본문(SimContinueConfig)에는 이 필드가 없어서,
            # 이어서 실행하면 항상 기본값으로 돌던 버그가 있었다.
            starvation_waves = 3
            try:
                _start_cfg = SimStartConfig(**json.loads(config_json))
                starvation_waves = _start_cfg.starvation_waves
            except Exception:
                pass  # 스냅샷이 없거나 파싱 실패 → 방어적으로 기본값 유지

            if db is not None:
                # fold 이후라 _wave_base 가 누적값(직전 run 들의 wave 합).
                db.create_run(run_sim_id, scenario_id, scenario_name, config_json,
                              start_wave=getattr(sim_obj, "_wave_base", 0))

            # Use pending wave (agents targeted last but not yet responded) if available,
            # otherwise start fresh from cfg.start_agent.
            pending = getattr(sim_obj, "_pending_wave", None) or None
            # B9와 동일한 이유로 wave 트리거 이벤트는 재생하지 않는다: continue는
            # wave 0부터 다시 세므로 원래 시나리오의 wave 3 이벤트(예: infect_agent
            # 시드)가 이어서 실행할 때마다 다시 발동한다.
            # at_time(시계 시각) 이벤트는 예외 — run()이 이미 지난 시각을 "발동함"으로
            # 표시하므로 재전달해도 안전하고, 넘겨야 이어가기 중에도 예정 서사가 유지된다.
            timed_only = [e for e in (getattr(cfg, "events", None) or [])
                          if getattr(e, "at_time", "")]
            sim_obj.run(
                cfg.start_agent,
                max_waves=cfg.max_waves,
                step_delay=cfg.step_delay,
                events=[e.model_dump() for e in timed_only],
                resume_wave=pending,
                starvation_waves=starvation_waves,
                # 연장 조건 — 기간은 상대(닿는 wave 까지), 종료 시각은 절대(넘지 않음). ABM/simulation/extend.py.
                **extend.run_kwargs(),
            )
            finalize_run(db, run_sim_id, stop_ev, sim_obj, eq)
        except Exception as e:
            finalize_run(db, run_sim_id, stop_ev, sim_obj, eq, error=e)

    t = threading.Thread(target=_run, daemon=True)
    _sim["thread"] = t
    t.start()
    return {"status": "continuing"}
