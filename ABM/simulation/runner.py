import random
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from ._constants import _WEEKDAY_KEYS
from .status import CROSSED_KEY, HELD_KIND_ACTION, HELD_KIND_KEY, HELD_KIND_OVERHEARD, strip_held_kind

logger = logging.getLogger(__name__)


def _parse_hhmm(at_time: str) -> int | None:
    """`"HH:MM"` → 자정 기준 분(0~1439). 형식이 틀리면 None."""
    try:
        hh, mm = str(at_time).strip().split(":")
        v = int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        return None
    return v if 0 <= v < 1440 else None


def _stamp_event(e, disp_wave: int, at_minutes: int):
    """시나리오 이벤트에 발동 wave·경과분을 새겨 넣는다.

    ``wave`` (disp_wave) 는 emit·영속화용 — 안 넣으면 `_emit` 이 0 으로 기록해
    이벤트가 전부 Wave 0 에 몰린다. ``at_minutes`` 는 이벤트 감염의 시각 앵커
    전용 — disp_wave 를 `_current_elapsed_minutes` 에 넘기면 재개 후 fixed
    모드에서 누적분을 두 번 세어 앵커가 미래로 밀린다. dict 가 아닌 이벤트
    (레거시)는 그대로 통과.
    """
    if not isinstance(e, dict):
        return e
    return {**e, "wave": disp_wave, "at_minutes": at_minutes}


def sim_day_number(total_wall_minutes: int) -> int:
    """벽시계 총 분(시작 시각 + 경과분) → 시뮬레이션 N일차(1부터). `format_sim_day_period` 의 "N일차"와 같다."""
    return total_wall_minutes // 1440 + 1


def _in_day_range(day: int, from_day: int | None, until_day: int | None) -> bool:
    return (from_day is None or day >= from_day) and (until_day is None or day <= until_day)


def _beat_occurrence_after(
    hhmm: int, days: set[int] | None, after_elapsed: int,
    sim_start_minutes: int, start_weekday_idx: int,
    from_day: int | None = None, until_day: int | None = None,
) -> int | None:
    """시작 기준 경과분으로 표현한 `at_time` 이벤트의 다음 도래 시점.

    `after_elapsed` **보다 큰** 경과분 중 벽시계가 `hhmm`이고(요일 필터 `days`가
    있으면 그 요일인) 가장 이른 값. `days=None` 이면 매일. 14일치 시뮬레이션을
    커버하도록 최대 16일 앞까지 훑고, 못 찾으면 None.

    `from_day`/`until_day`(활성 일차 범위, 양끝 포함)가 있으면 그 일차의 도래만 센다 — 훑기는
    `from_day` 부터 시작하고(먼 미래 시작도 16일 창에 들어오게), `until_day` 를 넘으면 None.
    """
    base_wall = sim_start_minutes + after_elapsed
    base_day  = base_wall // 1440
    if from_day is not None:
        base_day = max(base_day, from_day - 1)
    for day_off in range(0, 17):
        wall = (base_day + day_off) * 1440 + hhmm
        t = wall - sim_start_minutes
        if t <= after_elapsed:
            continue
        if until_day is not None and sim_day_number(wall) > until_day:
            return None
        if not _in_day_range(sim_day_number(wall), from_day, until_day):
            continue
        wd = (start_weekday_idx + wall // 1440) % 7
        if days is None or wd in days:
            return t
    return None


class _RunnerMixin:
    """시뮬레이션 실행 루프, 웨이브 요약, system 에이전트."""

    def export_timed_events(self) -> list[dict]:
        """예정(at_time) 이벤트의 다음 도래 경과분 — 재개 때 ``run(timed_events_state=)`` 로 되돌린다."""
        return [{"at_time": te["event"].get("at_time"), "next_at": te.get("next_at")}
                for te in getattr(self, "_timed_events", None) or []]

    def run(
        self,
        start_agent:       str,
        max_waves:         int         = 10,
        step_delay:        float       = 1.0,
        events:            list        = None,
        resume_wave:       dict | None = None,
        starvation_waves:  int         = 3,
        target_duration_minutes: int | None = None,
        timed_events_state: list | None = None,
        end_elapsed_minutes: int | None = None,
    ):
        """Wave-based BFS + 시나리오 이벤트 실행.

        종료 조건: ``max_waves`` 도달 · ``target_duration_minutes`` 도달 ·
        ``end_elapsed_minutes``(시뮬레이션 시작부터의 **절대** 경과분 = 종료 시각) 도달 · 활성
        에이전트 없음(``no_agents``) · 외부 중지(``stopped``) · **진행 불가**
        (``no_progress`` — 연속으로 성공한 발화가 하나도 없어 사실상 고장난 실행).

        대화가 시들해지는 것 자체로는 멈추지 않는다 — 전원 침묵 1회째엔 상태에 안
        묶인 활성 에이전트를 전원 재투입하고, 2회 연속 침묵부터는 소외 기준
        해당자만 재투입하면서 시간을 크게 건너뛴다(``idle`` 시간 점프 — 예정
        이벤트·상태 해제 시점 클램프). 그 결과 클램프된 짧은 wave 에는 사유가 있는
        사람(자연 만료 해제 알림·예정 이벤트 알림·소외 해당)만 턴을 받고, 클램프
        없이 크게 흘러 아무도 오지 않은 wave 는 wave 시작의 **빈 wave 안전장치**가
        가용 전원(전원 상태 잠금이면 가장 먼저 풀리는 한 명)을 부른다. 대화가
        오가는 동안에도 ``starvation_waves`` wave 이상 턴을 못 받은 에이전트는 빈
        incoming 으로 재투입한다(소외 재투입 — starvation 방지).
        ``resume_wave`` 는 ``None`` 이면 ``{start_agent: []}`` 로 시작하고, 빈 dict
        ``{}`` 는 명시적 "빈 다음 wave" 재개 입력으로 그대로 받는다(안전장치 경로). 예전의 ``early_stop_enabled`` 플래그는 제거됐다:
        시간 개념이 있으면 "침묵"은 종료 신호가 아니라 "건너뛰기" 신호이고,
        시간 개념이 없는 순수 대화 시나리오는 더 이상 쓰이지 않는다.
        """
        # 이벤트 트리거는 wave 번호 또는 시계 시각(at_time) 둘 중 하나.
        # at_time 이벤트는 at_days 가 있으면 그 요일마다 반복 발동한다(하루 일과).
        events_by_wave: dict[int, list] = {}
        # 예정 이벤트의 "다음 도래" 저장값 — 재개(timed_events_state, finish_run 이 저장한
        # export_timed_events())나 같은 객체로 이어 가는 /continue(직전 run() 의 목록). 없으면 아래
        # 계산(시작 시각 이전 도래 = 발동함)을 쓴다. 저장값이 필요한 경우: 실패 wave 로 시계가 선
        # 시각 T 에 이미 발동한 T 이벤트는 계산만으로는 "아직 안 발동"과 구별되지 않아 재개 첫 wave 에
        # 다시 발동했다(Codex 리뷰 2026-11-02 P1).
        saved_timed = (timed_events_state if timed_events_state is not None
                       else self.export_timed_events())
        self._timed_events: list[dict] = []
        for e in (events or []):
            if not isinstance(e, dict):
                events_by_wave.setdefault(0, []).append(e)
                continue
            hhmm = _parse_hhmm(e.get("at_time", ""))
            if hhmm is not None:
                raw_days = [str(d).lower() for d in (e.get("at_days") or [])]
                days = {_WEEKDAY_KEYS.index(d) for d in raw_days
                        if d in _WEEKDAY_KEYS} or None
                te = {"hhmm": hhmm, "days": days, "event": e,
                      "from_day": e.get("from_day"), "until_day": e.get("until_day")}
                # run 시작 시점보다 앞선 도래는 "이미 발동함"으로 본다(/continue·
                # /resume 로 넘겨 이어가는 경우 — 되돌릴 수 없다).
                te["next_at"] = _beat_occurrence_after(
                    hhmm, days, self._current_elapsed_minutes(0) - 1,
                    self._sim_start_minutes, self._sim_start_weekday_idx,
                    te["from_day"], te["until_day"],
                )
                self._timed_events.append(te)
            else:
                events_by_wave.setdefault(e.get("wave", 0), []).append(e)
        # 저장값은 같은 이벤트 목록(순서·at_time)일 때만 쓴다 — 설정이 달라졌으면 계산값 그대로.
        if (isinstance(saved_timed, list) and saved_timed
                and len(saved_timed) == len(self._timed_events)
                and all(isinstance(sv, dict) and sv.get("at_time") == te["event"].get("at_time")
                        for sv, te in zip(saved_timed, self._timed_events))):
            for sv, te in zip(saved_timed, self._timed_events):
                na = sv.get("next_at")
                te["next_at"] = int(na) if isinstance(na, (int, float)) else None

        # `resume_wave=None`(새 시작·재개 입력 없음)만 start_agent 로 시작한다.
        # **빈 dict `{}`** 는 "직전 run 의 다음 wave 가 비어 있었다"는 명시적
        # 재개 입력이다 — 연속 전원 침묵 2회째부터는 소외 해당자가 없으면
        # next_wave 가 비는 게 정상이라(아래 침묵 처리) 흔하다. 그 경우 start_agent
        # 한 명으로 재시작하지 않고, 끊기지 않은 실행과 똑같이 첫 wave 시작의
        # 자연 만료·예정 이벤트 편입 → 그래도 비면 빈 wave 안전장치가 처리한다.
        # (/continue 는 백엔드가 빈 pending 을 None 으로 바꿔 넘기므로 사용자가
        # 고른 start_agent 로 시작한다 — lifecycle.py.)
        current_wave: dict[str, list] = (
            dict(resume_wave) if resume_wave is not None else {start_agent: []}
        )
        turn_counter  = 0
        # 턴 수는 두 가지다(docs/decisions.md 2026-10-20):
        # - attempted_turns: wave 에 배정한 턴 수(시도). 파싱 실패·중지·기록 전 오류도 센다.
        # - 기록된 턴 수: DB를 쓰는 실행이면 이 run 의 simulation_log 행 수(finish_run 과 같은
        #   기준). shared_log 추가 뒤 DB 저장 전에 턴이 실패할 수 있어 shared_log 길이로는 DB와
        #   같다고 보장할 수 없다(Codex 리뷰 P2-2). DB가 없으면 이번 run() 동안 shared_log 에
        #   추가된 에이전트 기록 수(배경문·이전 run 은 시작 길이를 빼서 제외).
        attempted_turns = 0
        log_start       = len(self.shared_log)
        silence_count = 0
        retrying_failed_wave = False   # 직전 wave 가 실패 wave 였다(이번 wave 는 그 재시도)
        # 연속으로 "성공한 발화가 0인" wave 수. 옛 early_stop 이 암묵적으로 하던
        # "LLM 이 전부 죽으면 max_waves 까지 두들기지 말고 멈춘다"를 대체하는
        # 명시적 백스톱. 짧은 말이라도 뱉으면(any success) 0 으로 리셋되므로
        # "대화가 시들해짐"이 아니라 "정말 아무것도 생성 못 함(고장)"만 잡는다.
        dead_waves = 0
        starvation_waves = max(1, int(starvation_waves))
        dead_wave_limit = max(6, starvation_waves * 2)
        # 소외 재투입 기준점: 이번 run() 에서 아직 한 번도 턴을 받지 않은 에이전트는
        # "run 시작 wave 에 턴을 받은 것"으로 간주한다 — /resume 직후(빈
        # `_last_turn_wave`) 전원이 한꺼번에 소외 재투입으로 쏟아지지 않게.
        starve_baseline = self._wave_base

        # ── 목표 기간(선택) ──────────────────────────────────────────────────
        # 시간 개념이 꺼져 있으면(fixed 모드 + time_per_wave=0) 목표 기간은 계산할
        # 기준 자체가 없으므로 조용히 무시한다 — 에러가 아니라 "사용 안 함".
        # variable 모드는 time_per_wave와 무관하게 경과 시간을 누적하므로 항상 유효.
        time_enabled   = self._time_mode == "variable" or self._time_per_wave > 0
        if self._timed_events and not time_enabled:
            logger.warning(
                f"at_time 이벤트 {len(self._timed_events)}건이 설정됐으나 시간 개념이 "
                f"비활성(time_mode=fixed, time_per_wave=0)이라 시계가 흐르지 않아 "
                f"영영 발동하지 않습니다."
            )
        target_minutes = int(target_duration_minutes or 0)
        if target_minutes > 0 and not time_enabled:
            logger.info(
                f"목표 기간({target_minutes}분)이 설정됐으나 시간 개념이 비활성"
                f"(time_mode=fixed, time_per_wave=0)이라 무시합니다."
            )
            target_minutes = 0
        # 목표 기간은 '이번 run() 호출 이후' 경과분 기준이다. max_waves가 실행마다
        # 새로 주어지는 예산인 것과 동일한 성격 — resume/continue도 목표 기간만큼
        # 더 진행한다(누적 경과가 이미 목표를 넘었다고 즉시 멈추지 않는다).
        # `_elapsed_minutes`는 두 모드 모두 '이전 run들의 누적'이므로 이게 곧
        # 이번 run 시작 시점의 총 경과다(fixed는 wave 0 = 아직 0분 진행).
        elapsed_baseline = self._elapsed_minutes
        # 종료 시각(절대)은 이번 run 기준 남은 분으로 바꿔 목표 기간과 같은 경로로 처리한다 — 둘 다 있으면
        # 먼저 오는 쪽. variable 모드는 같은 마감이 시간 점프 클램프(_target_deadline_elapsed)에도 걸려 그 시각에서 정확히
        # 끝난다(fixed 모드는 아래 사전 검사로 넘지 않는 마지막 wave 경계에서 끝난다).
        # 이미 그 시각을 지났으면 wave 를 하나도 돌리지 않는다.
        end_reason_preset = "max_waves"
        # fixed 모드는 wave 길이가 고정이라 마지막 wave 를 자를 수 없다 — 종료 시각을 **넘지 않는** 마지막
        # wave 경계에서 멈춘다(아래 루프 시작의 사전 검사, Codex 리뷰 2026-11-20 P1).
        fixed_end_deadline = (
            int(end_elapsed_minutes)
            if end_elapsed_minutes is not None and time_enabled and self._time_mode == "fixed"
            else None
        )
        if end_elapsed_minutes is not None and time_enabled:
            remaining = int(end_elapsed_minutes) - elapsed_baseline
            if remaining <= 0:
                logger.info(f"종료 시각(경과 {end_elapsed_minutes}분)을 이미 지났습니다 — 실행하지 않습니다.")
                max_waves = 0
                end_reason_preset = "target_duration"
            else:
                target_minutes = min(target_minutes, remaining) if target_minutes > 0 else remaining
        # _clamp_time_jump가 다른 캡들과 함께 min()으로 참조할 수 있도록 절대
        # 경과분(마감 시각)으로 저장해둔다 — target_minutes(상대값)는 이 함수
        # 지역 변수라 그 밖에서 못 본다.
        self._target_deadline_elapsed = (
            elapsed_baseline + target_minutes if target_minutes > 0 else None
        )
        end_reason = end_reason_preset

        # 이번 run() 호출 전체가 재사용하는 스레드풀. 예전엔 wave마다
        # `with ThreadPoolExecutor(...) as executor:`로 새로 만들어 매번 새 OS
        # 스레드를 띄웠는데, `ABM/db/conn.py`가 스레드마다 sqlite 커넥션을 캐싱해두고
        # 절대 닫지 않는 구조라 그 새 스레드들이 죽어도 커넥션(=파일 디스크립터)이
        # 조용히 새고 있었다. 수백~수천 wave가 누적되면 결국 프로세스의 FD 한도를
        # 넘겨 "unable to open database file"/"Too many open files"로 죽는다
        # (에이전트 로그 json open()까지 실패할 정도로 — sqlite만의 문제가 아니라
        # 프로세스 전체 FD 고갈). 에이전트 로스터는 run() 내내 고정이므로 그 크기를
        # 상한으로 풀 하나만 만들어 재사용한다 — 어떤 wave도 활성 에이전트 수보다
        # 많은 동시 작업을 submit하지 않는다.
        self._turn_executor = ThreadPoolExecutor(max_workers=max(1, len(self.agents)))

        for run_wave in range(max_waves):
            # per-run 카운터(run_wave)는 시간/감염/목표기간 계산 전용이다.
            # emit·영속화(피드 뱃지, DB wave 컬럼, 요약 구간)에는 이전 run들의 누적을
            # 더한 disp_wave를 쓴다 — /continue·/resume 후에도 wave 번호가 이어지도록.
            disp_wave = self._wave_base + run_wave
            if self._stop_event.is_set():
                end_reason = "stopped"
                break
            if (fixed_end_deadline is not None
                    and self._current_elapsed_minutes(run_wave + 1) > fixed_end_deadline):
                logger.info(f"[W{disp_wave}] 이번 wave 가 종료 시각(경과 {fixed_end_deadline}분)을 넘으므로 "
                            f"그 전 wave 경계에서 정상 종료")
                end_reason = "target_duration"
                break

            # 이번 wave **시작 시점**의 실제 경과 분(벽시계). variable 모드는
            # `_elapsed_minutes`(누적)와 같고, fixed 모드는
            # `_elapsed_minutes + run_wave*time_per_wave` 로 wave 마다 흐른다.
            # `_elapsed_minutes` 는 fixed 모드에서 run 내내 고정이라, at_time
            # 이벤트 판정·이벤트 감염 시각 앵커에 직접 쓰면 시계가 안 흐른다.
            now_elapsed = self._current_elapsed_minutes(run_wave)

            # 이벤트에 발동 wave(disp_wave)·경과분(now_elapsed)을 새긴다 — 자세한
            # 이유는 _stamp_event docstring.
            # wave 이벤트도 활성 일차 범위(from_day/until_day)를 지킨다 — 발동 시점의 일차가 범위 밖이면
            # 발동하지 않는다(한 번뿐이라 그 이벤트는 사라진다). 범위가 없으면 예전 그대로.
            today = sim_day_number(self._sim_start_minutes + now_elapsed)
            wave_events = []
            for e in events_by_wave.get(run_wave, []):
                if isinstance(e, dict) and not _in_day_range(today, e.get("from_day"), e.get("until_day")):
                    logger.info(f"[W{disp_wave}] wave 이벤트 건너뜀 — {today}일차가 활성 범위 "
                                f"({e.get('from_day') or '-'}~{e.get('until_day') or '-'}일차) 밖: {e.get('type')}")
                    continue
                wave_events.append(_stamp_event(e, disp_wave, now_elapsed))
            # 시계가 예정 시각에 도달한 at_time 이벤트도 이 wave에 발동한다.
            # 여러 도래를 건너뛴 점프는 한 번만(가장 최근 것) 발동하고 다음 도래를
            # 다시 계산한다 — 밀린 이벤트가 몰아치지 않는다.
            for te in self._timed_events:
                na = te["next_at"]
                if na is not None and now_elapsed >= na:
                    # 도래는 범위 안이어도 **실제 발동 시각**이 범위 밖일 수 있다(fixed 모드 — 23:55 도래가
                    # 다음 날 00:50 wave 에 반영). 발동 시각의 일차로 한 번 더 거르고, 건너뛰어도 다음 도래는 다시 잡는다.
                    if _in_day_range(today, te.get("from_day"), te.get("until_day")):
                        wave_events.append(_stamp_event(te["event"], disp_wave, now_elapsed))
                        logger.info(
                            f"[W{disp_wave}] at_time 이벤트 발동 "
                            f"({te['event'].get('at_time')}, 경과 {now_elapsed}분): "
                            f"{te['event'].get('type')}"
                        )
                    else:
                        logger.info(
                            f"[W{disp_wave}] at_time 이벤트 건너뜀 — 발동 시각이 {today}일차로 활성 범위 "
                            f"({te.get('from_day') or '-'}~{te.get('until_day') or '-'}일차) 밖: "
                            f"{te['event'].get('type')}"
                        )
                    te["next_at"] = _beat_occurrence_after(
                        te["hhmm"], te["days"], now_elapsed,
                        self._sim_start_minutes, self._sim_start_weekday_idx,
                        te.get("from_day"), te.get("until_day"),
                    )
            event_invited: set[str] = set()
            for event in wave_events:
                ev_result = self._execute_event(event)
                entrant   = ev_result.get("entrant")
                if entrant:
                    event_invited.add(entrant)
                if entrant and entrant not in current_wave:
                    current_wave[entrant] = []
                # system_message로 알림을 받은 사람은 이번 wave에 발화 후보로
                # 강제 편입한다 — 안 그러면 "16:30. 학원 갈 시간이다" 가
                # memory에는 들어갔지만 current_wave(지난 wave 라우팅으로 이미
                # 확정됨)에 없어서, 자연히 다시 초대될 때까지 반응이 미뤄진다.
                # 이미 라우팅으로 받은 incoming이 있으면 그대로 유지(setdefault).
                for notified_key in ev_result.get("notified", []):
                    event_invited.add(notified_key)
                    current_wave.setdefault(notified_key, [])

            # 퇴장(agent_exit)이 이번 wave 참가자를 비활성으로 만들었으면 이번 wave
            # 발화 목록에서도 뺀다 — active_agents/_pending_wave 에서만 지우고
            # current_wave 를 그대로 두면 이미 나간 인물이 이 wave 에 계속 발화해
            # 로그·다른 인물 맥락에 남는다. 활성 에이전트 전원이 퇴장했으면 아래
            # 가드에서 no_agents 로 종료(참가자만 퇴장하고 남은 활성 에이전트가
            # 있으면 빈 wave 안전장치가 그들을 부른다).
            current_wave = {k: v for k, v in current_wave.items()
                            if k in self.active_agents}

            # ── 상태 자연 만료 — wave **시작** 시점, LLM 호출 전 ─────────────────
            # 상태 진입은 에이전트의 선택이지만 지속 시간은 엔진이 정한다. 그러니
            # 끝나는 순간도 엔진이 본인에게 알려야 한다. 예전엔 이 처리가 LLM 호출이
            # 끝난 **뒤**(결과 수집 후)에 있어서, 만료 판정은 wave 시작 시각 기준인데
            # 해제된 사람은 그 wave에 턴을 못 받았고 본인에겐 아무 알림도 없었다 —
            # 누가 말을 걸거나 재투입에 걸릴 때까지 멈춰 있었다(case1 실측: 23:09에
            # 씻기가 끝난 아빠가 01:46에야 "씻고 나와 수건으로 닦는다").
            #
            # 위치 = 예약 이벤트·활성 필터 **뒤**, `if not current_wave` 가드·디렉터·
            # traveling 관문 **앞**:
            # - 자연 만료는 at_time 이벤트의 notified와 같은 "엔진이 시간으로 부르는
            #   참가자"다. 이벤트 뒤라 agent_exit로 방금 비활성이 된 사람은 편입하지
            #   않는다(아래 active_agents 확인) — 그래서 가드 앞에 둬도 "전원 퇴장 →
            #   no_agents" 종료를 되살리지 않는다(디렉터가 가드 뒤에 있는 이유와 충돌
            #   없음). 또 가드 앞이어야 빈 wave 안전장치가 "이번 wave에 사유가 있는
            #   사람(해제·일정 알림)이 정말 아무도 없을 때"만 발동한다.
            # - 디렉터 앞이라 디렉터 개입이 해제 알림 **뒤**에 이어 붙는다(알림 →
            #   개입 순). 디렉터의 판단 입력(배치·고립·침묵)은 상태 조회가 전부
            #   now_elapsed 기준이라 삭제 시점과 무관하다.
            # - traveling 관문 앞이라 방금 도착한 사람은 상태가 지워져 통과하고,
            #   아직 이동 중인 사람만 보류된다.
            # clear 이벤트는 그래서 wave_start보다 먼저 나간다(wave 값은 예전과 같은
            # disp_wave) — 디렉터 카드처럼 피드가 구분선 뒤로 미뤄 붙이고, 마크다운
            # 내보내기는 원래 clear를 "대사 전"으로 놓는다.
            expired_statuses = self._expire_agent_states(now_elapsed)
            for key, st in expired_statuses.items():
                self._emit("agent_status_change", {
                    "wave":         disp_wave,
                    "agent":        key,
                    "display_name": self._key_to_alias.get(key, key),
                    "action":       "clear",
                    "state":        st.get("state"),
                })
                resumed = st.get("resumed_status")
                if resumed:
                    # 동행으로 잠금 중에 옮겨진 사람 — 도착과 함께 원래 잠금으로 돌아갔다.
                    self._emit("agent_status_change", {
                        "wave":         disp_wave,
                        "agent":        key,
                        "display_name": self._key_to_alias.get(key, key),
                        "action":       "enter",
                        "state":        resumed.get("state"),
                        "label":        self._status_display_label(resumed),
                        "minutes":      max(0, resumed.get("until_elapsed", 0) - now_elapsed),
                        "until_time_str": self._format_time_str(
                            self._sim_start_minutes + resumed.get("until_elapsed", now_elapsed)
                        ),
                    })
            # 여정(journey.py) — traveling 해제 = 도착. 경유지면 멈춤/통과를, 목적지면
            # 여정 해제를 여기서 정한다. 아래 본인 해제 알림이 그 결과("동네로 가는
            # 길에 들름, 잠시 멈춤")를 읽으므로 반드시 알림 조립 **앞**이다. 멈춤이면
            # 남은 경로가 지워져 이 wave 이동 단계에서 다음 hop 을 밟지 않는다(턴의
            # move_to 로 재출발하면 `_apply_move_intents` 가 새 경로를 깐다).
            self._journey_on_status_expiry(expired_statuses, disp_wave, now_elapsed)
            # 도착지의 **다른 사람**에게 가는 "도착했다" 알림은 지금 그 자리 사람
            # 기준으로 만들되(status.py 참고) 예전처럼 **다음 wave**에 전달한다 —
            # 아래 scene_injections 버퍼가 이 dict로 시작한다.
            arrival_injections = self._deferred_arrival_scene_injections(expired_statuses)
            # 본인: [해제 알림, *이동 중 놓친 메시지, *이미 받은 incoming] 으로 이번
            # wave에 턴을 준다. 알림이 맨 앞이어야 뒤따르는 말을 "깨어난/도착한
            # 뒤"에 듣는 순서가 된다. 전원 상태 잠금에서 wake_key로 [] 재투입된
            # 경우도 여기서 같은 키에 알림이 한 번만 붙는다(dict 키라 중복 없음).
            held_released = self._release_held_incoming(expired_statuses)
            for key, st in expired_statuses.items():
                if key not in self.active_agents:
                    continue
                if st.get("resumed_status"):
                    # 전원 잠금 스케줄러가 예약한 빈 wake_key는 이동 종료만으로
                    # 수면을 깨우면 안 된다. 직접 수신·예약 이벤트 호출은 유지한다.
                    if not current_wave.get(key) and key not in event_invited:
                        current_wave.pop(key, None)
                    continue  # 아직 잠금 중(잠든 채 도착) — 해제 알림·턴 없음
                notice = {"speaker": "씬", "action_note": "",
                          "content": self._status_release_notice(key, st)}
                current_wave[key] = [notice, *held_released.get(key, []),
                                     *current_wave.get(key, [])]

            # ── 빈 wave 안전장치 ────────────────────────────────────────────────
            # 연속 전원 침묵 2회째부터는 next_wave 에 소외 해당자만 넣으므로(아래
            # 침묵 처리) 여기까지 빈 채로 오는 게 정상 경로다. 그 뒤 시간이
            # - 누군가의 상태 해제·예정 이벤트 시점에 **클램프돼 짧게** 흘렀으면
            #   위 자연 만료·이벤트 편입이 그 사유가 있는 사람만 채워 여기 안 걸리고,
            # - 클램프 없이 idle 스케줄(60/120/180분…)대로 **크게** 흘렀으면 아무도
            #   사유가 없어 비어 있다 — 오랜 시간이 지났으니 전원이 움직이는 게
            #   자연스럽다. 가용(상태 미잠금) 활성 에이전트 **전원**을 빈 incoming
            #   으로 부르고, 전원 상태 잠금이면 가장 먼저 풀리는 한 명(침묵 처리의
            #   wake_key 와 같은 규칙).
            # 활성 에이전트가 하나도 없을 때만(초기 시나리오에 에이전트가 없거나
            # 전원 agent_exit) 아래 no_agents 로 끝난다. 위치는 자연 만료 **뒤**,
            # 디렉터·traveling 관문 **앞**(디렉터 개입이 이 wave 명단 위에 얹힌다).
            if not current_wave and self.active_agents:
                current_wave = self._empty_wave_fallback(disp_wave, now_elapsed)

            if not current_wave:
                # 직전 루프가 종료 사유를 이미 세팅했으면(no_progress 등) 존중하고,
                # 아직 기본값이면 "활성 에이전트 없음"으로 본다 (초기 시나리오에
                # 에이전트가 없거나 전원 agent_exit 한 경우).
                if end_reason == "max_waves":
                    end_reason = "no_agents"
                break

            # ── system 에이전트 (디렉터) — wave **시작** 시점 ────────────────────
            # 예전엔 루프 **끝**에서 돌며 다음 wave의 current_wave에 개입을 꽂았다.
            # 그 배치의 문제: emit의 `wave` 값은 방금 끝난 wave인데 개입은 다음
            # wave에서 소비되고, 디렉터가 참조하는 시각도 한 wave 어긋났다
            # ("6:45인데 벽시계가 8시를 친다"류 환각의 직접 원인).
            # 이제 이번 wave의 current_wave에 바로 주입하므로 emit의 wave, 반응
            # wave, 표시 시각이 셋 다 일치한다.
            # 배치는 `if not current_wave` 가드 **뒤**다 — 앞이면 디렉터의 개입이
            # 전원 agent_exit 로 비워진 wave 를 되살려 no_agents 종료를 무력화한다.
            # 판정식도 `(wave_num+1) % interval` → `wave_num % interval`로 바뀌지만
            # 실제로 개입이 꽂히는 wave 번호는 예전과 동일하다(wave 0만 스킵).
            # 실패 wave 재시도는 같은 입력이어야 하므로 디렉터를 다시 부르지 않는다(개입이 쌓이거나
            # 참가자가 바뀐다 — Codex 리뷰 2026-11-02 P2). 원래 개입은 재시도 입력에 이미 들어 있다.
            if self._sys_enabled and disp_wave > 0 and not self._stop_event.is_set() and not retrying_failed_wave:
                if disp_wave % self._sys_interval == 0:
                    logger.info(f"[W{disp_wave}] system 에이전트 호출 시작, current_wave={list(current_wave.keys())}")
                    try:
                        current_wave = self._run_system_agent(disp_wave, current_wave)
                        logger.info(f"[W{disp_wave}] system 에이전트 완료, current_wave={list(current_wave.keys())}")
                    except Exception as e:
                        logger.error(f"[W{disp_wave}] system 에이전트 예외: {e}", exc_info=True)

            # ── 이동 중 강제 편입 차단 — 공통 관문 ────────────────────────────
            # 방금 위 두 블록(예약 이벤트의 entrant/notified, 디렉터 개입)은 둘 다
            # traveling 체크 없이 current_wave에 직접 꽂는다 — next_wave 구성
            # 시점의 hold 처리(아래, scene_injections/routed → next_wave)로는 못
            # 막는 구멍이었다(외부 리뷰 Finding 1/6: 이동 중인데 "18:00 학원
            # 끝났다" 알림이 그대로 꽂혀, 그 wave에 아직 도착 안 한 집에서 활동
            # 하는 서사가 실제로 나옴 — W82 재현). 새 주입 경로가 또 생겨도 이
            # 한 곳만 지키면 되도록, 실제 LLM 호출(turn_executor.submit) 바로
            # 직전에 한 번 더 공통으로 거른다. 메시지 자체는 이미
            # `_execute_event`/디렉터가 각자 memory에 직접 적어뒀으므로(이 필터와
            # 무관하게 항상 전달됨), 여기서 막는 건 오직 "이번 wave에 턴을 받아
            # 즉시 반응하는 것"뿐이다 — 도착 후 자연스러운 계기(직접 부름·소외
            # 재투입 등)에 반응한다.
            travelers = {k for k in current_wave if self._agent_traveling(k, now_elapsed)}
            if travelers and len(travelers) < len(current_wave):
                for key in travelers:
                    self._hold_incoming(key, current_wave.pop(key))
            elif travelers:
                # 이번 wave 참가자 **전원**이 이동 중. 연속 전원 침묵 2회째부터는
                # 짧은 클램프 wave 에 사유가 있는 사람만 들어오므로(아래 침묵 처리)
                # "예정 이벤트 알림 대상이 하필 이동 중인 한 명뿐" 같은 wave 가 흔해졌다.
                # 이동 중이 아닌 가용(상태 미잠금) 활성 에이전트가 있으면 참가자를
                # 보류하고 그들로 채운다 — 빈 wave 안전장치와 같은 규칙이다(가드는
                # 이미 지났으므로 여기서 한 번 더). 이동 중인 사람에게 턴을 주면
                # 아직 도착 안 한 곳에서 활동하는 서사가 나온다(W82 재현).
                available = sorted(
                    k for k in self._forced_call_pool()
                    if not self._agent_unavailable(k, now_elapsed)
                )
                if available:
                    for key in travelers:
                        self._hold_incoming(key, current_wave.pop(key))
                    current_wave = {k: [] for k in available}
                    logger.info(
                        f"[W{disp_wave}] 참가자 전원 이동 중 {sorted(travelers)} — 보류하고 "
                        f"빈 wave 안전장치로 가용 전원 재투입: {available}"
                    )
                else:
                    # 활성 에이전트 전원이 상태에 묶였고 이번 wave 참가자는 전부 이동
                    # 중인 극단적 경우 — current_wave를 완전히 비우면 빈 wave가 돌아
                    # no_progress 카운트만 쌓인다. 이 희귀 케이스는 옛 동작(그대로
                    # 진행)으로 폴백한다 — 완벽히 막기보다 진행 불가를 피한다.
                    logger.warning(
                        f"[W{disp_wave}] 활성 에이전트 전원이 이동 중(또는 상태 잠금) — "
                        f"traveling 필터를 건너뜀(전체 보류 시 진행 불가 위험): "
                        f"{sorted(travelers)}"
                    )

            # ── 자기 선언 상태 중 턴 — 보류분 먼저 ─────────────────────────────
            # 수면·busy 등 상태 중인데도 이번 wave 에 턴을 받는 사람(직접 타깃·
            # 예약 이벤트 알람·디렉터 개입·안전장치 wake_key)은 그동안 보류된
            # 비직접 메시지(status.py)를 incoming 맨 앞에서 요약해 받는다 — 보류분이
            # 이 턴 뒤의 사건이 아니라 이전 사건이므로. 턴에서 `enter_state`를 비워
            # 즉시 해제되든 재선언하든, 보류분은 이미 여기서 전달돼 누락이 없다.
            # 자연 만료자는 wave 시작 블록에서 상태가 지워지며 이미 받았다.
            for key in list(current_wave):
                released = self._pop_held_for_turn(key, now_elapsed)
                if released:
                    current_wave[key] = [*released, *current_wave[key]]

            self._emit("wave_start", {
                "wave":   disp_wave,
                "agents": list(current_wave.keys()),
            })

            results: dict[str, dict] = {}
            # 풀 자체는 위에서 run() 전체용으로 한 번만 만든 걸 재사용한다(wave마다
            # 새로 만들지 않음 — 이유는 위 주석).
            future_map = {
                self._turn_executor.submit(
                    self._step_agent, agent_key, run_wave, disp_wave,
                    turn_counter + i, incoming,
                ): agent_key
                for i, (agent_key, incoming) in enumerate(current_wave.items())
            }
            # 시도 수는 제출 시점에 센다 — 아래 중지 분기가 wave 를 빠져나가도 제출된 턴은
            # 끝까지 실행·기록되므로(Codex 리뷰 P2-1) 여기서 세야 기록 수와 모순이 없다.
            attempted_turns += len(future_map)
            for future in as_completed(future_map):
                agent_key = future_map[future]
                try:
                    results[agent_key] = future.result()
                except Exception as e:
                    # 최후의 안전망 — `_step_agent` 가 주입 이후 예외를 스스로 turn_error·
                    # 롤백으로 수렴시키므로 정상이라면 여기 오지 않는다(주입 이전 구간의
                    # 예외만 남는다). 원인 추적을 위해 traceback 을 반드시 남긴다.
                    logger.exception(f"Wave {disp_wave} agent {agent_key} 예외: {type(e).__name__}: {e}")
                    results[agent_key] = {"success": False, "agent_key": agent_key}
                if self._stop_event.is_set():
                    break

            if self._stop_event.is_set():
                end_reason = "stopped"
                # 상태 만료는 이미 wave 시작에 처리돼 상태가 지워졌다. 그 도착 알림
                # (다음 wave 몫)을 여기서 버리면 재개해도 다시 만들어지지 않으므로,
                # 재개 입력(_pending_wave = current_wave)에 실어 둔다.
                for k, msgs in arrival_injections.items():
                    if k in self.active_agents:
                        current_wave[k] = [*current_wave.get(k, []), *msgs]
                break

            # as_completed()가 채운 `results`는 LLM 응답 지연에 따른 **완료 순서**라
            # 매 실행마다 다르다. 아래 라우팅·외모변경·이동 블록이 전부 이 dict를
            # 순회하므로, 여기서 키 순으로 한 번 정규화해 이벤트 emit 순서를
            # 결정론적으로 만든다(LLM 호출 자체의 병렬성은 그대로 유지).
            results = {k: results[k] for k in sorted(results)}

            # ── 이번 wave 의 "세계에 보이는 활동" (엔진이 아는 신호만 — 대사·action_note 텍스트는 해석하지 않는다) ──
            # 아무도 서로 말을 걸지 않아도(독백 모델 — gpt-astra 실측) 누가 이동·이동 의도·상태 진입/해제·외모 변경을
            # 했거나 예정 이벤트 알림을 받고 턴을 했으면 그 wave 는 "전원 침묵"이 아니다 — 연속 침묵 카운터를 리셋하고
            # idle 점프 대신 일반 시간 추정을 탄다(아래 침묵 처리). 실측 532fa382 화: 06:50~08:40 알림마다 한 명씩
            # 일어나·옷 입고·화장실로 가는데 독백이라 침묵 11회로 쌓여 08:45 에 180분 점프 → 11:45.
            #
            # 범위를 좁힌 이유(QA 재생 — 532fa382·8890f96a·e2aa142d): 처음 판정은 옛 침묵 wave 의 85~90% 를 활동으로
            # 뒤집었다. 대부분 사용자 정의 상태(업무 등)가 30~50분마다 자연 만료 → 같은 상태 재진입이었다. 그래서
            #   - 자연 만료는 **수면(기상)·이동(도착)**만, 같은 wave 에 같은 상태로 다시 들어가면 활동 아님,
            #     동행으로 옮겨진 뒤 원래 잠금으로 돌아간 경우(resumed_status)도 아님
            #   - 상태 진입은 방금 끝난 것과 **다른** 상태만(같은 상태 재진입·재선언은 아님)
            #   - 이동은 실제 이동·새로 깔린 경로·바뀐 만남 의도만(도달 불가·잘못된 move_to·역할형 move_to 는 아님 —
            #     `_apply_move_intents` 뒤 결과로 판정)
            #   - 외모는 실제로 바뀐 경우만, 예정 알림 응답은 역할형이 아니고 같은 상태 재선언(스누즈)이 아닐 때만
            world_activity: set[str] = set()
            expired_kind: dict[str, str] = {}
            for key, st in expired_statuses.items():          # wave 시작의 상태 해제
                state = st.get("state")
                if st.get("resumed_status") or state not in ("sleep", "traveling"):
                    continue
                expired_kind[key] = state
                world_activity.add(f"{'기상' if state == 'sleep' else '도착'}:{key}")
            for speaker_key, result in results.items():
                if not result.get("success") or speaker_key not in event_invited:
                    continue
                if speaker_key in self._role_type_agents:
                    continue
                st_now = self._agent_active_status(speaker_key, now_elapsed)
                declared = result.get("enter_state")
                if st_now is not None and declared and (
                        self._resolve_state_category(declared) or {}).get("id") == st_now.get("state"):
                    continue                                   # 스누즈 — 같은 상태 재선언
                world_activity.add(f"알림응답:{speaker_key}")

            turn_counter += len(current_wave)
            self.completed_waves = run_wave + 1
            # 소외 재투입 판정용 "마지막으로 턴을 받은 wave"(key 기준, disp_wave 축).
            # 성공 여부와 무관하게 턴을 받았으면 갱신한다 — LLM 실패로 같은
            # 에이전트가 매 wave 소외 재투입되는 폭주를 막는다. turn.py 의
            # `_last_spoke_wave`(agent.name 키, 성공 시에만 — 디렉터 침묵 감지용)와는
            # 의미가 달라 별도로 둔다.
            for agent_key in current_wave:
                self._last_turn_wave[agent_key] = disp_wave

            # 이번 wave **시작 시점**(이동 적용 전) 위치 스냅샷. 라우팅이 곧 이걸
            # 쓰고(지금 `_agent_location` 과 동일), 이번 wave 끝에서 다음 wave의
            # 1-wave 대화 유예 기준(`_prev_wave_start_location`)으로 넘긴다.
            wave_start_location = dict(self._agent_location)
            # 감염 모델 — wave **시작** 접촉·상태 스냅샷(턴 결과의 이동이 반영되기 전).
            # 판정은 이번 wave 의 시간이 누적된 **뒤**(아래 `_finish_infection_wave`)에
            # 이번 wave 자신의 경과 시간으로 한다(사용자 wave 모형 — infection.py).
            infection_start = self._infection_wave_start(run_wave)
            # 같은 시점의 활성 에이전트 전원 명단 — wave 끝에 `wave_roster` 이벤트로 남겨 위치
            # 이력 CSV·β 재계산 도구가 추론 없이 엔진과 같은 접촉을 재구성한다(infection.py).
            wave_roster = self._wave_roster(run_wave)

            # ── 발화 라우팅 (이동 적용 *전* 위치 스냅샷 기준) ──────────────────
            # turn.py의 1차 _resolve_targets() 해석(엣지/피드/DB 기록)과 반드시 같은
            # 스냅샷을 써야 한다. 예전엔 이 블록이 이동 처리 뒤에 있어서, 같은 턴에
            # 발화하면서 move_to로 떠난 에이전트의 말이 "그래프엔 있는데 상대는 못 받는"
            # 유령 발화가 됐고, 그 타깃이 유일했다면 next_wave가 통째로 비어 시뮬레이션이
            # 즉시 침묵 종료됐다. 의미론: "말은 떠나기 전에 했으므로 그 자리에 있던
            # 사람은 듣는다."
            #
            # `perception_mode == "spatial"`이면 여기에 더해 엿듣기·독백 행동 관찰이
            # 붙는다(_route_spatial). 그 판정도 **같은 이동 전 스냅샷** 위에서
            # 일어나야 하므로 반드시 이 자리다.
            #
            # 씬 주입 버퍼는 원래 아래 외모·이동 블록에서 만들었지만, 독백 행동
            # 브로드캐스트가 같은 채널을 쓰므로 라우팅보다 앞으로 옮겼다.
            # wave 시작 시점의 상태 자연 만료(위)가 만든 "X이(가) 도착했다" 알림
            # (도착지의 다른 사람 몫)으로 시작한다 — 예전처럼 다음 wave에 전달된다.
            # 만료된 사람 본인의 held_incoming은 더 이상 여기로 오지 않는다(이번
            # wave incoming에 해제 알림과 함께 이미 실렸다).
            scene_injections: dict[str, list] = arrival_injections

            routed: dict[str, list] = {}
            # 이번 wave 에 발화한 에이전트가 실제로 누군가에게 말이 닿았는지
            # (순수 혼잣말이면 False). 아래 시간 추정(any_reached)·보강 배달에 쓴다.
            reached_someone: dict[str, bool] = {}
            # 화자별 1차(이동 전) 해석 결과 — 아래 이동 후 보강 배달이 중복을
            # 거르는 기준이다.
            first_resolved: dict[str, set[str]] = {}
            spatial = self._perception_mode == "spatial"
            for speaker_key, result in results.items():
                if not result.get("success"):
                    continue
                # _resolve_targets 는 "같은 방 + 1-wave 유예"까지 해석한다 —
                # 방금 자리를 뜬 상대에게 마지막 한마디가 닿는 경로.
                resolved = self._resolve_targets(result["targets"], speaker_key)
                reached_someone[speaker_key] = bool(resolved)
                first_resolved[speaker_key]  = set(resolved)
                for target_key in resolved:
                    routed.setdefault(target_key, []).append({
                        "speaker":     speaker_key,
                        "content":     result["clean_content"],
                        "action_note": result.get("action_note", ""),
                    })
                if self._talk_through_doors:
                    # 문 너머 대화 — 바로 붙은 같은 구역 장소의 직접 타깃. 직접 타깃 집합에 합류하므로 잠든
                    # 사람도 깨우고(같은 방 직접 지목과 같은 규칙), 아래 이동 후 보강 배달은 이들을 다시 주지 않는다.
                    door = self._route_door_speech(
                        speaker_key, result, resolved, routed, disp_wave, spatial=spatial,
                    )
                    if door:
                        reached_someone[speaker_key] = True
                        first_resolved[speaker_key].update(door)
                if spatial:
                    # 직접 배달 위에 얹히는 공간 효과(엿듣기·독백 행동 관찰)만.
                    self._route_spatial(
                        speaker_key, result, resolved, routed, scene_injections,
                        now_elapsed=now_elapsed,
                    )

            # ── 휴대폰 메시지 (위치 무관, 이동 전 — 사용자 결과만 본다) ─────────────
            # 받는 사람의 다음 턴 incoming(scene_injections, kind=phone). 직접 타깃이 아니라서 자기 선언 상태인
            # 사람은 깨우지 않고 보류된다(아래 next_wave 조립). 토글 off 면 아무것도 하지 않는다 — phone.py.
            if self._phone_messages:
                self._process_phone_messages(results, scene_injections, world_activity, disp_wave, now_elapsed)

            # ── 외모·이동 처리 ────────────────────────────────────────────────

            # ── 외모 변경 (이동 적용 *전* 위치 스냅샷 기준) ────────────────────
            # 발화 라우팅과 같은 원칙이다: "옷은 떠나기 전에 갈아입었으므로 그 자리에
            # 있던 사람이 본다." 이 블록이 예전처럼 이동 처리 **뒤에** 있으면 두 가지가
            # 동시에 깨진다.
            #   1) my_loc이 이동 *후* 위치가 되어, 실제 목격자(출발지 동석자)는 알림을
            #      못 받고 그 자리에 없던 도착지 사람이 대신 받는다. 출발지 사람에겐
            #      나중에 다시 만났을 때 아무 설명 없이 외모만 바뀌어 보인다.
            #   2) 아래 이동 루프의 mover_visual이 아직 갱신되지 않은 **옛** 외모를 읽어
            #      도착 알림("낯선 이가 나타났다: 검은 코트")과 뒤이은 외모 알림
            #      ("...빨간 코트")이 서로 모순되는 두 줄로 도착지에 함께 꽂힌다.
            # 따라서 _agent_visual 갱신 자체가 반드시 이동 루프보다 먼저 일어나야 한다.
            # 순서를 옮기면 도착지 사람은 외모 알림을 받지 않는데, 이는 정상이다 —
            # 그들은 도착 알림에서 이미 갱신된 새 외모를 본다.
            for speaker_key, result in results.items():
                if not result.get("success"):
                    continue
                update_appearance = result.get("update_appearance")
                if not update_appearance:
                    continue
                if (self._agent_visual.get(speaker_key) or "").strip() != str(update_appearance).strip():
                    world_activity.add(f"외모:{speaker_key}")
                self._agent_visual[speaker_key] = update_appearance
                display = self._key_to_alias.get(speaker_key, speaker_key)
                self._emit("appearance_update", {
                    "wave": disp_wave, "agent": speaker_key,
                    "display_name": display,
                    "description":  update_appearance,
                })
                my_loc = self._agent_location.get(speaker_key, "")
                if my_loc in self._exterior_locations:
                    # 외부 공간은 완전 격리 — 아무도 그를 볼 수 없으므로 씬 브로드캐스트
                    # 자체를 하지 않는다 (_resolve_targets의 "외부 화자는 전달 불가"와
                    # 대칭). _agent_visual 갱신과 emit은 그대로 두어, 내부로 돌아왔을 때
                    # 새 외모가 보이도록 한다.
                    continue
                for other_key in self.active_agents:
                    if other_key == speaker_key:
                        continue
                    other_loc = self._agent_location.get(other_key, "")
                    if other_loc in self._exterior_locations:
                        continue  # 외부 공간의 에이전트에게는 씬 메시지 전달 안 함
                    if my_loc and other_loc and my_loc != other_loc:
                        continue
                    scene_injections.setdefault(other_key, []).append({
                        "speaker": "씬",
                        "content": self._appearance_scene_msg(
                            speaker_key, other_key, display, update_appearance
                        ),
                        "action_note": "",
                    })
                    # 변경 순간을 봤다 — 재회 알림 기준 갱신(다음 턴 중복 알림 방지).
                    self._mark_seen(other_key, speaker_key, update_appearance)

            # ── 상태 선언 처리 (enter_state, 이동 적용과 무관) ──────────────────
            # 자기-선언형 상태(수면·개인 용무 등)는 "지금부터"라 이동/외모 처리
            # 같은 스냅샷 시점 제약이 없다 — 이번 wave 시작 시점(now_elapsed)
            # 기준으로 바로 건다. zone-crossing 이동(traveling)은 에이전트가
            # 선택하지 않으므로 여기서 다루지 않고, 아래 이동 루프에서 엔진이
            # 자동으로 건다.
            for speaker_key, result in results.items():
                if not result.get("success"):
                    continue
                category_id = result.get("enter_state")
                if not category_id:
                    # enter_state가 없다 = "이 상태를 유지하지 않겠다"는 뜻으로
                    # 본다. 지금 자기-선언형(수면·개인 용무) 상태 중이었다면
                    # 그 자리에서 바로 해제한다 — 사용자 설계 결정: 잠긴
                    # 에이전트가 턴을 받는 경로는 직접 지목·예약 이벤트·디렉터
                    # 개입뿐이라(소외·전원 침묵 재투입에서는 이미 제외됨), 턴을
                    # 받았다는 것 자체가 이미 "누군가/뭔가 개입했다"는 뜻이고,
                    # 그때 상태를 유지할지는 그 순간의 판단에 맡기는 게 자연
                    # 스럽다(예: 엄마가 깨우면 실제로 일어나 세수하러 감).
                    # traveling은 에이전트가 선택하지 않는 상태라 이 판단과
                    # 무관하다(원래도 여기서 안 건드림). 애초에 상태가 없던
                    # 평범한 에이전트(가장 흔한 경우)는 조용히 넘어간다.
                    st = self._agent_active_status(speaker_key, now_elapsed)
                    if st is not None and st.get("state") != "traveling":
                        del self._agent_status[speaker_key]
                        world_activity.add(f"상태해제:{speaker_key}")
                        # 보류분은 턴 직전 관문에서 이미 꺼냈지만, 방어적으로 남은
                        # 게 있으면 다음 wave 로 넘긴다(상태 dict 와 함께 사라지지 않게).
                        leftover = st.get("held_incoming")
                        if leftover:
                            scene_injections[speaker_key] = [
                                *self._summarize_held(leftover, st.get("state")),
                                *scene_injections.get(speaker_key, []),
                            ]
                        logger.info(
                            f"[W{disp_wave}] {speaker_key} 상태 해제(재선언 없음): "
                            f"{st.get('state')}"
                        )
                        self._emit("agent_status_change", {
                            "wave":         disp_wave,
                            "agent":        speaker_key,
                            "display_name": self._key_to_alias.get(speaker_key, speaker_key),
                            "action":       "clear",
                            "state":        st.get("state"),
                        })
                    continue
                minutes = self._enter_state(speaker_key, now_elapsed, category_id=category_id)
                if minutes is not None:
                    # 새로 들어간 상태만 — 같은 상태 재선언은 None 이고, 방금(wave 시작) 끝난 것과 같은 상태로 다시
                    # 들어가는 것(업무 30분 만료 → 업무)도 활동이 아니다. 그 경우 그 사람의 기상/도착 표시도 지운다.
                    ended = (expired_statuses.get(speaker_key) or {}).get("state")
                    new_state = (self._agent_status.get(speaker_key) or {}).get("state")
                    if ended and ended == new_state:
                        world_activity.discard(f"기상:{speaker_key}")
                        world_activity.discard(f"도착:{speaker_key}")
                    else:
                        world_activity.add(f"상태진입:{speaker_key}")
                    st    = self._agent_status.get(speaker_key, {})
                    state = st.get("state", category_id)
                    logger.info(f"[W{disp_wave}] {speaker_key} 상태 진입: {state} ({minutes}분)")
                    if state == "sleep" and self._journey_cancel(speaker_key, disp_wave, "sleep"):
                        # 잠들었으면 가던 길(여정)은 끝났다 — 남은 경로도 함께 버린다.
                        # 안 그러면 잠든 채 경유지를 지나 목적지로 걸어간다. 여정이
                        # 아닌 평범한 경로는 예전 동작 그대로 둔다(하위 호환).
                        self._agent_path.pop(speaker_key, None)
                    self._emit("agent_status_change", {
                        "wave":         disp_wave,
                        "agent":        speaker_key,
                        "display_name": self._key_to_alias.get(speaker_key, speaker_key),
                        "action":       "enter",
                        "state":        state,
                        # 표시 라벨 정본(status.py) — 컨텍스트 배너와 같은 문구.
                        "label":        self._status_display_label({"state": state}),
                        "minutes":      minutes,
                        "until_time_str": self._format_time_str(
                            self._sim_start_minutes + now_elapsed + minutes
                        ),
                    })

            # ── 이동 의도 해석 (이동 적용 *전* 위치 스냅샷 기준) ────────────────
            # 1) 이번 wave의 move_to를 장소 이동 / "사람을 만나러 간다"로 분류
            # 2) 살아 있는 만남 의도를 실제 경로로 환산 (추격 / 랑데부 / 집결)
            # 두 단계 모두 아래 이동 루프가 돌기 **전**, 즉 발화 라우팅·외모 처리와
            # 같은 스냅샷 위에서 계산돼야 한다 — 이동 후 위치로 목표를 잡으면 이번
            # wave에 이미 한 칸 움직인 결과를 근거로 다음 목표를 정하게 되어, 서로
            # 다가가는 두 사람의 랑데부 지점이 매 wave 흔들린다.
            # 스냅샷은 두 단계 **앞**에서 뜬다. _apply_move_intents가 새 lock을
            # 세우고(start) 어떤 lock은 그 자리에서 취소하므로(new_move_to/staying),
            # _update_meeting_paths 직전에 뜨면 그 변화들이 이미 스냅샷에 녹아
            # meeting_update가 영영 안 나간다. diff 기준은 "지난 wave 종료 시점"이다.
            meeting_before = dict(self._meeting_intent)
            journey_dest_before = {k: j.get("destination") for k, j in self._journey.items()}
            path_before = {k: tuple(p) for k, p in self._agent_path.items()}
            self._apply_move_intents(results, disp_wave)
            self._update_meeting_paths(scene_injections)
            # 3) 동행(bring_along) — 리더의 이번 경로가 확정된 뒤에 대상을 리더에 묶는다.
            #    대상은 자기 경로 없이 아래 이동 루프에서 리더의 hop 을 그대로 밟는다.
            self._apply_bring_along(results, disp_wave, journey_dest_before)
            self._emit_meeting_updates(disp_wave, meeting_before)
            # 이동 의도는 **엔진이 받아들인 것**만 활동이다 — 새로 깔렸거나 바뀐 경로, 새로/다르게 잡힌 만남 의도.
            # 도달 불가·잘못된 장소·역할형의 move_to 는 경로가 안 생겨 여기 안 걸린다(실제 이동은 아래 루프가 센다).
            for k, p in self._agent_path.items():
                if p and tuple(p) != path_before.get(k):
                    world_activity.add(f"이동의도:{k}")
            for k, target in self._meeting_intent.items():
                if target != meeting_before.get(k):
                    world_activity.add(f"이동의도:{k}")
            self._escort_prune()

            # 이동 시간 없이(zone_travel_max_minutes == 0) 경유지에 들어선 여정 중인
            # 사람 — 멈춤/통과는 루프가 **끝난 뒤** 이번 wave 최종 위치로 판정한다
            # (`_journey_after_moves`). 루프 안에서 판정하면 순회 순서에 따라 같은
            # wave 에 떠나는 사람이 아직 있는 것으로 보이기도, 없기도 한다.
            instant_via_arrivals: list[str] = []
            # 이번 wave 에 실제 hop 을 밟은 mid-trip 이동자 — 아래 침묵 처리의 lone 예외가 쓴다.
            mid_trip_movers: set[str] = set()
            for agent_key in list(self.active_agents):
                if agent_key in self._escort_of:
                    continue  # 동행 대상 — 리더의 hop 과 함께 움직인다(아래 companions)
                path = self._agent_path.get(agent_key)
                if not path:
                    continue
                # 아직 이동 중(traveling)이면 경로를 **진행하지 않고 보존**한다 —
                # hop 하나가 zone 경계를 건너 N분짜리 이동이 됐는데, 그 사이의 짧은
                # wave(idle 점프가 남의 상태 해제·예정 이벤트 시점에 클램프돼 1분만
                # 흐른 wave 등)에서 다음 hop을 꺼내면 traveling을 덮어써 순간이동이
                # 되고, 중간 노드 사람에게 갈 도착 알림(pending_arrival_announcement)도
                # 함께 사라진다(case1 v9 실측: 짱아가 17:00 고등학교→[거실, 동네]
                # 경로의 첫 hop으로 17분 이동을 시작했는데 17:01 wave에서 바로
                # 거실→동네로 넘어가 집을 1분에 통과, 거실의 엄마는 도착 알림 없음).
                # 이 wave에서 `_apply_move_intents`/`_update_meeting_paths`가 경로를
                # 새로 깔았더라도(만남 lock 재계산 등) 마찬가지로 보류만 한다. 도착
                # 시점엔 wave 시작의 자연 만료 처리가 상태를 지우고 본인에게 알림 +
                # 턴을 주므로, 그 wave의 이 루프에서 남은 경로가 정상 진행된다(그
                # 턴의 move_to가 null이면 이어서 가고, 다른 곳을 고르면 위
                # `_apply_move_intents`가 이미 경로를 교체해 둔 상태다).
                if self._agent_traveling(agent_key, now_elapsed):
                    continue
                next_loc = path.pop(0)
                if not path:
                    self._agent_path.pop(agent_key, None)
                old_loc = self._agent_location.get(agent_key, "")
                if old_loc == next_loc:
                    continue
                # 동행(bring_along): 이 사람이 데려가는 사람들 — 같은 hop 을 같은 wave 에,
                # zone 경계면 **같은 이동 시간**으로 밟는다(meeting._apply_bring_along).
                companions = self._companions_of(agent_key)
                group = frozenset((agent_key, *companions))
                world_activity.add(f"이동:{agent_key}")
                # 목적지를 향해 가는 중(mid-trip) — 이번 hop 뒤에도 남은 경로가 있거나, wave 시작 전부터
                # 깔려 있던 경로의 연속이다. 이번 wave 에 새로 깔린 1-hop 으로 한 칸 옮기고 끝난 서성임은 아니다.
                if path or path_before.get(agent_key):
                    mid_trip_movers.add(agent_key)
                crossing_zone, travel_minutes = self._move_one_hop(
                    agent_key, old_loc, next_loc, disp_wave, now_elapsed, scene_injections,
                    group=group,
                )
                for comp in companions:
                    self._move_one_hop(
                        comp, self._agent_location.get(comp, ""), next_loc, disp_wave,
                        now_elapsed, scene_injections, group=group,
                        travel_minutes=travel_minutes if crossing_zone else 0, escorted_by=agent_key,
                    )
                if not path:
                    self._escort_release(agent_key, "arrived")
                if (not crossing_zone and path and agent_key in self._journey
                        and self._is_zone_boundary(old_loc, next_loc)):
                    instant_via_arrivals.append(agent_key)

            # ── 여정 정리 (이동 후 위치 기준) ──────────────────────────────────
            # 이동 시간 없는 경계 hop 의 경유지 판정 + 구역 안 hop 으로 목적지에 들어선
            # 여정 해제. traveling 으로 도착하는 경우는 wave 시작의 자연 만료가 처리한다.
            self._journey_after_moves(
                instant_via_arrivals, disp_wave, now_elapsed, scene_injections,
            )

            # ── 이동 후 보강 배달 (post-move delivery) ─────────────────────────
            # 위 1차 라우팅은 "말은 떠나기 전에 했다"(이동 전 스냅샷)라 출발지
            # 사람은 계속 듣는다 — 그건 그대로 둔다. 여기서는 그 위에 "걸어가며
            # 한 말은 도착지에서도 들린다"를 더한다: 같은 zone 안에서 한 방 건너
            # 걸어가며 부른 **직접 타깃**이 이동 후 같은 방이 됐으면 한 번 더
            # 배달한다(case1 v9 W26: 엄마가 화장실 문 앞으로 가며 "짱구야! 얼른
            # 씻고 나와"라고 했는데 이동 전 기준으로 짱구가 다른 방이라 폐기됨).
            # 반드시 이동 루프 **뒤**(도착 위치가 필요), any_reached·next_wave
            # 조립 **앞**(reached_someone·routed에 반영돼야 함)이다.
            self._deliver_post_move(
                results, wave_start_location, first_resolved,
                routed, reached_someone, disp_wave, now_elapsed,
            )

            # 이번 wave 에 실제로 누군가 누군가에게 말이 닿았나 — 아래 시간 추정
            # (장면 보호 캡)이 쓴다. 다들 각자 독백이면 False.
            any_reached = any(reached_someone.values())

            # ── next_wave 구성 ────────────────────────────────────────────────
            # 조립 자체는 이동이 끝난 뒤에 한다(도착/이탈 씬 메시지가 필요하므로).
            # "누가 무엇을 듣는지" 판정만 위에서 이동 전 스냅샷으로 이미 끝났다.
            #
            # 대상이 **지금(이동 적용 후) 여전히 traveling**이면 여기서 한 번 더
            # 막는다 — `_same_room`/`_resolve_targets`의 traveling 가드는 "새로
            # 타깃을 해석할 때"만 적용되고, 이미 routed/scene_injections에 실려
            # 여기 도달한 메시지는 그 필터를 다시 통과하지 않는다. 그대로 두면
            # 이동 중인 사람이 다음 wave에 정상 턴을 받아 "이미 도착한 것처럼"
            # 서술할 수 있다(리뷰에서 코드 재현으로 확인된 구멍). 막는 대신
            # 버리지 않고 상태에 보관했다가(`_hold_incoming`) 실제 도착 시점에
            # 본인에게 돌려준다(`_release_held_incoming` — wave 시작 시점 만료
            # 처리가 해제 알림 바로 뒤에 붙여 그 wave incoming으로 준다).
            #
            # **자기 선언 상태**(수면·busy·사용자 정의 — traveling 외) 수신자는
            # 이번 wave 에 그 사람을 **직접 타깃**한 말(1차 해석·1-wave 유예·이동 후
            # 보강 배달 = `first_resolved`)이 있을 때만 턴을 받는다. 그 턴이 어차피
            # 생기므로 같은 wave 의 비직접 메시지(씬·엿듣기)도 원래 순서대로 함께
            # 준다. 직접 타깃이 없으면 전부 보류 — 도착 씬·행동 관찰 씬 하나로 잠든
            # 사람이 턴을 받아 "(깊은 잠에 빠져 숨을 쉰다)"를 주고받던 핑퐁(case1 v9
            # W108~114) 차단. 보류분은 해제 알림 뒤(자연 만료) 또는 상태 중 다른
            # 이유로 받는 턴의 맨 앞(턴 직전 관문)에서 요약돼 전달된다(status.py).
            # 이로써 next_wave 가 비면 아래 전원 침묵 처리가 그대로 돈다 — 전원
            # 상태 잠금이면 wake_key + 해제 시점 점프(밤 점프 복원).
            # `reached_someone`/`any_reached` 는 위에서 직접 해석으로만 정해져
            # 보류와 무관하다(보류분은 애초에 직접 타깃이 아니라 "닿음"이 아니다).
            direct_recipients: set[str] = set().union(*first_resolved.values())

            def _hold_reason(agent_key: str) -> str | None:
                if self._agent_traveling(agent_key, now_elapsed):
                    return "traveling"
                if (agent_key not in direct_recipients
                        and self._agent_self_state(agent_key, now_elapsed) is not None):
                    return "self_state"
                return None

            # 엇갈린 대사 — 이번 wave 에 자기 턴을 한 사람이 받는 이번 wave 의 말(routed: 직접·문 너머·
            # 엿듣기·이동 후 보강)은 그 턴과 **동시에** 나왔다(턴은 병렬, 말한 사람은 받는 사람의 이번 턴을
            # 모른다). 표식(CROSSED_KEY)을 달아 `_inject_incoming` 이 그렇게 알려 준다. 씬(도착·휴대폰·행동
            # 관찰)은 응답이 아니라 관찰이라 달지 않는다. 보류분은 나중에 요약돼 전달되므로 달지 않는다.
            acted_now = {k for k, r in results.items() if r.get("success")}

            next_wave: dict[str, list] = {}
            held_now: dict[str, int] = {}
            for buffer in (scene_injections, routed):
                for agent_key, msgs in buffer.items():
                    if agent_key not in self.active_agents or not msgs:
                        continue
                    reason = _hold_reason(agent_key)
                    if reason is not None:
                        self._hold_incoming(agent_key, msgs)
                        if reason == "self_state":
                            held_now[agent_key] = held_now.get(agent_key, 0) + len(msgs)
                        continue
                    msgs = strip_held_kind(msgs)
                    if buffer is routed and agent_key in acted_now:
                        msgs = [{**m, CROSSED_KEY: True} for m in msgs]
                    next_wave.setdefault(agent_key, []).extend(msgs)
            if held_now:
                logger.info(
                    f"[W{disp_wave}] 자기 선언 상태 중 비직접 메시지 보류: "
                    + ", ".join(f"{k}({n}건)" for k, n in sorted(held_now.items()))
                )

            # ── 실패 wave — 턴을 시도했지만 성공한 응답이 하나도 없다 ─────────────
            # LLM 연결 오류·빈 응답 등으로 아무도 행동하지 못한 wave 는 "전원 침묵"이 아니다.
            # 침묵으로 세면 연속 침묵 idle 점프(60·120·180분…)가 걸려, 아무도 움직이지 않은
            # 채 몇 시간이 흐르고 그 사이 동석 시간이 감염 판정에 들어간다(v16 case1 실측:
            # 연결 끊김 뒤 08:21 → 13:30). 실패 wave 는 시간을 흘리지 않고(감염 t_d=0)
            # 침묵 카운터도 건드리지 않으며, 같은 입력으로 같은 참가자를 다시 부른다.
            # 연속되면 아래 진행 불가 백스톱(no_progress)이 마지막 정상 wave 시각에서 멈춘다.
            dead_wave = bool(results) and not any(r.get("success") for r in results.values())
            retrying_failed_wave = dead_wave

            # ── 침묵 처리 — 종료가 아니라 재투입/시간 점프 ────────────────────────
            organically_filled = bool(next_wave)
            # 이번 wave 끝에 결정적 idle 시간 점프를 할지(아래 시간 누적 블록).
            idle_jump = False

            # 세계 활동이 있었어도 활성 에이전트 **전원**이 상태(수면·이동 등)에 묶였으면 그 활동은 "잠들기/떠나기"로
            # 끝난 것이다 — 예전처럼 침묵 처리(가장 먼저 풀리는 시점까지 점프)를 탄다.
            _pool_now = self._forced_call_pool()
            all_locked_now = bool(_pool_now) and all(self._agent_unavailable(k, now_elapsed) for k in _pool_now)
            # 혼자 깨어 있는 사람(가용자가 1명 이하)의 활동은 기상·예정 알림 응답이 아니면 침묵으로 친다 — 잠 못 드는
            # 한 사람이 밤새 서성이며(이동·외모) 밤을 5분 추정 wave 50개로 늘이지 않게(532fa382 W234~236: 짱아 혼자
            # 머리 말리며 거실↔누나방). 아침 사례(알림 응답·기상)는 그대로 카운터를 리셋한다.
            # 단, 목적지를 향한 다중 hop 이동 중(mid-trip)은 혼자여도 활동이다 — 안 그러면 hop 마다 idle 점프가 걸려
            # 방 두 칸 걷는 데 몇 시간이 걸린다(case1_v12 W132~134: 아빠 혼자 23:17 안방화장실→드레스룸→안방, hop 마다
            # +60·+120분으로 02:17 에야 잠듦). 이번 hop 뒤 zone 경계 이동(traveling)이 된 사람은 이미 unavailable 이라
            # 기존 경로(해제 시점 클램프)를 타므로 빼고 센다.
            _available_now = [k for k in _pool_now if not self._agent_unavailable(k, now_elapsed)]
            _mid_trip_now = any(not self._agent_traveling(k, now_elapsed) for k in mid_trip_movers)
            lone_activity = (
                len(_available_now) <= 1
                and not _mid_trip_now
                and not any(tag.startswith(("알림응답:", "기상:")) for tag in world_activity)
            )
            if dead_wave:
                # 실패한 턴은 incoming 을 롤백했으므로 이번 wave 입력을 그대로 다시 넣는다
                # (보류 해제분·알림 포함). 이번 wave 에 새로 생긴 주입이 있으면 뒤에 붙인다.
                retry = {
                    k: [*current_wave.get(k, []), *next_wave.get(k, [])]
                    for k in [*current_wave, *(k for k in next_wave if k not in current_wave)]
                    if k in self.active_agents
                }
                next_wave = retry
                logger.warning(
                    f"[W{disp_wave}] 성공한 응답 0 — 실패 wave(시간 정지·침묵 아님), "
                    f"같은 입력으로 재시도: {sorted(retry)}"
                )
            elif not next_wave and world_activity and not all_locked_now and not lone_activity:
                # 말은 아무에게도 닿지 않았지만 세계가 움직였다 — 침묵이 아니다. 카운터를 리셋하고 시간은 일반 추정.
                # 재투입은 전원 침묵 1회째와 같다(상태에 안 묶인 가용 전원) — 무언가 막 일어났으니 다들 반응할 수 있게.
                # 재투입 규칙 자체(1회째 전원 · 2회째부터 소외 해당자)는 바꾸지 않는다 — 카운터만 리셋된다.
                silence_count = 0
                pool = self._forced_call_pool()
                available = sorted(k for k in pool if not self._agent_unavailable(k, now_elapsed))
                next_wave = {k: [] for k in available}
                logger.info(f"[W{disp_wave}] 말은 닿지 않았지만 활동 있음 — 침묵 아님(가용 전원 재투입 "
                            f"{len(available)}명): {sorted(world_activity)}")
            elif not next_wave:
                # 전원 침묵 — 이번 wave 에 아무도 서로에게 닿지 않았다. 종료하지
                # 않는다(max_waves 까지 계속). 누구를 다시 부를지는 연속 횟수로
                # 갈린다(직접 타깃팅 — routed/scene_injections — 은 위 조립에서 이미
                # 처리돼 이 경로와 무관):
                # - **1회째**(silence_count == 1): 상태(수면·개인 용무·이동)에 안 묶인
                #   활성 에이전트 **전원** 재투입 — 대화가 잠깐 끊긴 것일 수 있다.
                # - **2회째부터**: **소외 기준 해당자만**(`_starved_agents` — 대화 중
                #   소외 재투입과 같은 판정). next_wave 가 비어도 된다. 예전엔 매번
                #   가용 전원을 불러서, idle 점프가 남의 상태 해제·예정 이벤트 시점에
                #   클램프된 1~16분짜리 짧은 wave 마다 4명 전원이 LLM 을 호출해 같은
                #   독백을 되풀이했다(case1 v9 실측: 낮 W31~47 턴 59개 중 50개가 반복
                #   독백). 이제 그 짧은 wave 에는 **사유가 있는 사람만** 턴을 받는다 —
                #   해제 알림 대상은 다음 wave 시작의 자연 만료 처리가, 예정 이벤트
                #   알림 대상은 이벤트 편입(notified)이 자동으로 넣으므로 여기서 따로
                #   넣지 않는다. 클램프 없이 idle 스케줄대로 크게 흘러 아무도 사유가
                #   없으면 다음 wave 시작의 **빈 wave 안전장치**가 가용 전원을 부른다
                #   (오랜 시간이 지났으니 전원 행동이 자연스럽다).
                # - 가용자가 없고 전원 상태 잠금이면 가장 먼저 풀리는 한 명(wake_key).
                #
                # 시간: 연속 전원 침묵 1회째는 일반 시간 경로(has_content → LLM/
                # 카테고리 추정)를 탄다. **2회 연속부터** idle 스케줄로 크게 점프한다
                # (예정 이벤트·상태 해제 시점 클램프) — 가족이 각자 회사·학교로
                # 흩어진 낮이 몇 분씩 조각나 max_waves 까지 갈리는 것을 막는다.
                # 재투입 대상이 비어도(2회째+ 소외 해당자 없음) 가용자가 있으면
                # idle 점프 규칙은 그대로다.
                silence_count += 1
                # 역할형은 "가용 전원"에서 뺀다(전원 역할형이면 전체) — _forced_call_pool.
                pool = self._forced_call_pool()
                state_locked = {
                    k for k in pool
                    if self._agent_unavailable(k, now_elapsed)
                }
                available = sorted(pool - state_locked)
                reinject: list[str] = []
                if available:
                    idle_jump = silence_count >= 2
                    jump_note = " + idle 시간 점프" if idle_jump else ""
                    if silence_count == 1:
                        reinject = available
                        logger.info(
                            f"[W{disp_wave}] 전원 침묵 #1 — 가용 전원 재투입"
                            f"({len(reinject)}명){jump_note}"
                        )
                    else:
                        reinject, waves_since = self._starved_agents(
                            disp_wave, now_elapsed, starve_baseline, starvation_waves,
                        )
                        logger.info(
                            f"[W{disp_wave}] 전원 침묵 #{silence_count} — 소외 해당자만 "
                            f"재투입 {reinject or '(없음)'}{jump_note}"
                        )
                        if reinject:
                            self._emit("starvation_reinject", {
                                "wave":        disp_wave,
                                "agents":      reinject,
                                "waves_since": waves_since,
                            })
                elif state_locked:
                    # 활성 에이전트 전원이 상태에 묶였다. 묶였다는 건 아직 시간이
                    # 덜 지났다는 뜻이라 전원을 깨워도 잠꼬대 반복뿐이다(v11 실측:
                    # 신짱구/신짱아가 같은 밤 3~4번 "드르렁..." 재선언). **가장 먼저
                    # 풀리는 한 명만** 재투입하고, 시간은 그 해제 시점까지 점프한다
                    # (아래 all_locked 분기). wake_key 자신도 다음 wave 시작의 만료
                    # 처리에서 해제 알림을 받는다 — 여기서 넣는 [] 에 알림이 앞에 붙을
                    # 뿐 키가 하나라 중복되지 않는다(점프가 예정 이벤트에서 먼저 멈춰
                    # 아직 안 풀렸으면 알림 없이 개입 턴이 된다). 나머지는 각자의 해제
                    # 시점에 다음 wave 상단의 만료 처리(`_expire_agent_states`)로
                    # 해제 알림과 함께 턴을 받아 자연히 합류한다.
                    idle_jump = True
                    wake_key = self._earliest_clearing_agent(state_locked, now_elapsed)
                    reinject = [wake_key]
                    logger.info(
                        f"[W{disp_wave}] 전원 침묵 #{silence_count} — 전원 상태 잠금"
                        f"({len(state_locked)}명) → 시간 점프 + {wake_key} 우선 재투입"
                    )
                next_wave = {k: [] for k in reinject}
            else:
                silence_count = 0
                # ── 소외 재투입 (starvation reinject) ─────────────────────────
                # 대화가 오가는 동안(next_wave 비어있지 않음)에도, 마지막으로 턴을
                # 받은 지 starvation_waves wave 이상 지난 에이전트를 빈 incoming 으로
                # 끼워 넣는다. 예전엔 재투입이 전원 침묵 분기에서만 일어나서, 거실에서
                # 다른 가족이 계속 떠드는 동안 혼자 드레스룸으로 간 아빠가 W10~W17
                # 내내 턴을 한 번도 못 받았다(case1 실측). 상태(수면·개인 용무·이동)
                # 중인 에이전트는 제외 — 묶인 동안엔 깨워도 얻을 게 없다.
                starved, waves_since = self._starved_agents(
                    disp_wave, now_elapsed, starve_baseline, starvation_waves,
                    exclude=next_wave,
                )
                if starved:
                    for k in starved:
                        next_wave[k] = []
                    logger.info(
                        f"[W{disp_wave}] 소외 재투입 — {starved} "
                        f"(마지막 턴 이후 {waves_since} wave)"
                    )
                    # 관전 텔레메트리 — 엔진 스케줄링 신호라 영속하지 않는다(재투입된
                    # 턴 자체는 turn_complete/DB 로 정상 기록된다).
                    self._emit("starvation_reinject", {
                        "wave":        disp_wave,
                        "agents":      starved,
                        "waves_since": waves_since,
                    })

            # ── 진행 불가 백스톱 ─────────────────────────────────────────────────
            # 이번 wave 에 성공한 발화가 하나라도 있었으면 리셋, 없으면 카운트.
            # 연속으로 아무 응답도 못 받으면(LLM 서버 다운, 전부 파싱 실패 등)
            # max_waves 까지 헛되이 두들기지 말고 멈춘다. 이건 옛 early_stop 이
            # 암묵적으로 하던 보호였다.
            if any(r.get("success") for r in results.values()):
                dead_waves = 0
            else:
                dead_waves += 1
                if dead_waves >= dead_wave_limit:
                    logger.warning(
                        f"[W{disp_wave}] 연속 {dead_waves} wave 동안 성공한 발화 0 — "
                        f"진행 불가로 종료(no_progress)"
                    )
                    end_reason = "no_progress"
                    current_wave = next_wave
                    # 이 wave 는 완료된 wave 다(completed_waves 반영) — 감염 판정도 마친다.
                    # 가변 모드는 시간이 흐르지 않아 t_d=0(진행 판정만), fixed 모드는
                    # 시계가 wave 단위로 흐르므로 time_per_wave 만큼.
                    self._apply_infection_wave(run_wave, disp_wave, infection_start)
                    self._emit_wave_roster(run_wave, disp_wave, wave_roster)
                    break

            # ── 시간 누적 (가변 모드) ─────────────────────────────────────────
            # organically_filled(라우팅으로 next_wave가 자연스럽게 채워짐)가 아니어도,
            # 이번 wave에 성공한 발화가 있었다면(전원 재투입됐지만 에이전트들이 서로를
            # 타겟하지 않고 각자 행동하는 경우) 진짜 침묵이 아니므로 LLM 분류 대상에
            # 포함시킨다. idle_jump(연속 전원 침묵 2회 이상 · 전원 상태 잠금)만
            # 결정적 idle 스케줄을 쓴다.
            if self._time_mode == "variable":
                has_content = any(r.get("success") for r in results.values())
                if dead_wave:
                    # 실패 wave — 시계를 멈춘다(위 침묵 처리 주석). time_jump 도 내지 않는다.
                    pass
                elif idle_jump:
                    # 연속 전원 침묵 2회째에 스케줄 첫 값, 3회째에 둘째 값 … (끝에서
                    # 포화). 전원 상태 잠금으로 1회째에 들어온 경우도 인덱스 0 —
                    # 어차피 아래 all_locked 분기가 해제 시점으로 덮어쓴다.
                    sched = self._idle_minutes_schedule or [60]
                    idx  = max(0, min(silence_count - 1, len(sched)) - 1)
                    # 별도 가드는 두지 않는다(2026-10-13 설계 결정): 활동(이동·상태 진입/해제·외모·알림 응답)이 있던
                    # wave 는 위에서 침묵이 아니므로 카운터가 0 으로 돌아가고, 그 뒤 첫 침묵은 일반 추정, 두 번째가
                    # 스케줄 첫 값이다 — 활동 직후에 큰 단계로 뛰는 경로가 없다. 남은 경로(다중 hop)는 다음 wave 에 실제
                    # 이동(=활동)이 되고, 이동 중(traveling)은 아래 상태 해제 시점 클램프가 도착 시각에서 멈춘다.
                    raw_jump    = sched[idx]
                    jump_reason = f"연속 전원 침묵 {silence_count}회"
                    # 활성 에이전트 **전원**이 상태(수면·이동 등)에 묶여 있다면,
                    # idle 스케줄의 랜덤값 대신 **가장 이른 상태 해제 시점까지
                    # 정확히** 점프한다 — 몇 분 뒤 깨어날지 이미 아는데 굳이
                    # 60/120/180분 임의 조각으로 나눠 깨울 이유가 없다(예정 이벤트
                    # 클램프는 아래에서 그대로 적용된다). 반드시 "전원"이어야 한다 — 실측된
                    # 버그(사용자 제안): 이 wave가 "전원 침묵"으로 판정됐다고 해서
                    # 활성 에이전트 전원이 상태 중인 건 아니다. 짱구 혼자만 막
                    # 수면에 들고 신짱아는 아직 안 잤는데 `_earliest_status_clear`가
                    # 짱구 한 명의 해제 시점(몇 시간 뒤)을 반환해, 아직 안 잔
                    # 신짱아의 남은 저녁 시간까지 통째로 건너뛰었다(22:53→03:38).
                    # 전원이 아니면 idle 스케줄의 작은 조각(raw_jump 기본값)으로
                    # 그대로 둔다 — 다음 "전원 침묵" 사이클에 다시 판단하면 되므로
                    # 막히지 않는다. 단 그 조각도 누군가의 해제 시점은 넘지 않는다
                    # (아래 상태 해제 클램프).
                    # "전원"은 강제 호출 후보(`_forced_call_pool` — 역할형 제외)
                    # 기준이다. 늘 깨어 있는 역할형(의사 등)이 하나만 있어도 원본
                    # active_agents 기준이면 전원 잠금이 영원히 성립하지 않아, 주역
                    # 전원이 자는데도 60/120/180분 조각으로 흐르며 같은 주역이 매 wave
                    # 깨어나 잠꼬대를 반복했다(QA 재현). 아래 클램프용
                    # `_earliest_status_clear(self.active_agents, …)`는 역할형 자신의
                    # 상태 해제도 반영해야 하므로 원본 집합 그대로 둔다.
                    pool = self._forced_call_pool()
                    all_locked = all(
                        self._agent_active_status(k, self._elapsed_minutes) is not None
                        for k in pool
                    )
                    if all_locked:
                        state_wake_at = self._earliest_status_clear(
                            pool, self._elapsed_minutes,
                        )
                        if state_wake_at is not None:
                            raw_jump    = max(1, state_wake_at - self._elapsed_minutes)
                            jump_reason = "전원 상태(수면·이동 등) 해제 대기"
                    # 결정적 idle 점프도 아래 시각(과 목표 기간 마감)은 넘기지 않는다. _clamp_time_jump 는
                    # LLM/카테고리 경로 전용이라 여기서 따로 못 박는다(같은 원칙: 후보를
                    # 모아 min 한 번).
                    # - 예정 이벤트(at_time) — "가족이 각자 나가 있는 낮"에 15:00 하교·
                    #   16:30 학원이 통째로 건너뛰어지던 버그.
                    # - 가장 이른 상태 해제 시점 — 전원 잠금이 아니면 위 all_locked
                    #   분기를 안 타서 idle 스케줄(60/120/180분)이 누군가의 해제
                    #   시점을 그냥 지나쳤다(실측: 씻기가 23:09에 끝나는데 22:46→23:46
                    #   점프). 해제 시점에서 멈추면 다음 wave 시작의 만료 처리가 그
                    #   사람에게 해제 알림 + 턴을 준다. 전원 잠금이면 raw_jump가 이미
                    #   그 시점이라 이 후보는 걸리지 않는다.
                    # 동률이면 예정 이벤트 → 상태 해제 → 목표 순(목록 순서 — min은 첫 최솟값을 고른다).
                    # 앞의 두 후보는 "지금보다 뒤"만 남는 조회라(_next_pending_beat는
                    # next_at > 지금, _earliest_status_clear는 아직 유효한 상태만)
                    # room ≥ 1이지만, 0분 점프면 같은 시각에 머문 채 침묵 wave가
                    # 반복되므로 max(1, …)로 한 번 더 못 박는다.
                    idle_clamp_reason: str | None = None
                    jump = raw_jump
                    idle_limits: list[tuple[int, str]] = []
                    beat = self._next_pending_beat()
                    if beat is not None:
                        room = beat[0] - self._elapsed_minutes
                        if 0 <= room < raw_jump:
                            idle_limits.append((room, f"예정 이벤트({beat[1]})"))
                    state_wake_at = self._earliest_status_clear(
                        self.active_agents, self._elapsed_minutes,
                    )
                    if state_wake_at is not None:
                        room = state_wake_at - self._elapsed_minutes
                        if 0 < room < raw_jump:
                            idle_limits.append((room, "상태 해제 시점"))
                    # 목표 기간 마감 — _clamp_time_jump 와 같은 캡. 빠져 있어 마지막 idle
                    # 점프가 목표를 지나쳤다(실측: v16 case2 `b7eb9b06` W1093, 남은 6분인데
                    # 상태 해제까지 14분 점프 → 10088분 종료).
                    if self._target_deadline_elapsed is not None:
                        room = self._target_deadline_elapsed - self._elapsed_minutes
                        if 0 < room < raw_jump:
                            idle_limits.append((room, "목표 기간 종료"))
                    if idle_limits:
                        cap, cap_label = min(idle_limits, key=lambda t: t[0])
                        jump = max(1, cap)
                        idle_clamp_reason = f"{cap_label} 전까지 {raw_jump}→{jump}분"
                    # 관전 텔레메트리 — 연속 전원 침묵으로 시간이 크게 건너뛰는
                    # 것을 피드에서 볼 수 있게 한다. 예전엔 이 점프가 조용히 일어나
                    # "왜 갑자기 3시간이 지났지?"가 됐다.
                    self._emit("time_jump", {
                        "wave":           disp_wave,
                        "mode":           "idle",
                        "used_fallback":  False,
                        "category_id":    None,
                        "category_label": None,
                        "reason":         jump_reason,
                        "raw_minutes":    raw_jump,
                        "minutes":        jump,
                        "clamp_reason":   idle_clamp_reason,
                        "end_time_str":   self._format_time_str(
                            self._sim_start_minutes + self._elapsed_minutes + jump
                        ),
                        # 같은 종료 시점의 절대 경과분(숫자) — 위치 이력 CSV 의
                        # elapsed_minutes_end. end_time_str 과 같은 식(시작 시각 제외).
                        "end_elapsed_minutes": self._elapsed_minutes + jump,
                    })
                    self._elapsed_minutes += jump
                elif organically_filled or has_content:
                    # raw_jump(이번 wave의 경과 분)를 정하는 방식만 모드별로 갈린다.
                    # 이후의 _clamp_time_jump()는 모드 무관 공통 경로다 — 그 함수는
                    # 카테고리가 아니라 최종 분 숫자만 보고 동작한다.
                    # 아래 세 값이 곧 `time_jump` 이벤트의 판정 근거다. category
                    # 경로(직접/폴백)를 탔을 때만 category_id 가 채워지고, ai 성공
                    # 시에만 ai_reason 이 채워진다.
                    category_id:   str | None = None
                    ai_reason:     str | None = None
                    used_fallback: bool       = False
                    # `any_reached`(이번 wave에 실제로 누군가 누군가에게 말이 닿았나)는
                    # 위(next_wave 구성 직전)에서 이미 계산됐다. 다들 각자 독백이면
                    # "진행 중인 대화 장면"이 아니므로 시간 추론이 장면 보호 캡을
                    # 걸지 않는다 — 온 가족이 잠든 밤에도 45분씩만 흐르던 버그.
                    if self._time_estimation_mode == "ai":
                        ai_result = self._estimate_wave_minutes(disp_wave, results, any_reached)
                        if ai_result is None:
                            # AI 추론 실패 — 카테고리 모드로 조용히 폴백. "normal_scene"은
                            # 있으면 그리로, 없으면(사용자가 라벨을 바꿨거나 지웠으면)
                            # _resolve_time_category가 알아서 첫 카테고리로 떨어뜨린다.
                            used_fallback = True
                            category_id = "normal_scene"
                            raw_jump    = self._random_minutes_for_category(category_id)
                            jump_source = "ai→카테고리 폴백"
                            logger.info(
                                f"[W{disp_wave}] 시간 추론 모드=ai 실패 — "
                                f"카테고리 방식으로 폴백, {raw_jump}분"
                            )
                        else:
                            raw_jump, ai_reason = ai_result
                            jump_source = "ai"
                            logger.info(f"[W{disp_wave}] 시간 추론 모드=ai — {raw_jump}분")
                    else:
                        category_id = self._classify_wave_time(disp_wave, results, any_reached)
                        raw_jump    = self._random_minutes_for_category(category_id)
                        jump_source = category_id
                    jump, clamp_reason = self._clamp_time_jump(raw_jump, results, any_reached)
                    if clamp_reason:
                        logger.info(f"[W{disp_wave}] 시간 점프 클램프({jump_source}): {clamp_reason}")
                    # 판정 결과를 관전용 텔레메트리로 노출한다(director_call 과 같은
                    # 성격 — 대사가 아니고 어떤 에이전트 메모리에도 들어가지 않는다).
                    # 사용자가 카테고리 라벨/범위를 미세조정하려면 "이번 wave 가 어느
                    # 카테고리로 판정됐는지"를 화면에서 볼 수 있어야 한다.
                    resolved_cat = (
                        self._resolve_time_category(category_id)
                        if category_id is not None else None
                    ) or {}
                    # 이 wave 의 **종료 시각**(delta 적용 후 절대 시각). 아래
                    # `self._elapsed_minutes += jump` 가 emit *다음*에 실행되므로
                    # 여기서는 아직 이번 wave 가 반영되지 않은 `_elapsed_minutes`
                    # 에 `jump` 를 직접 더해야 한다. CSV 내보내기가 "다음 wave 의
                    # 시작 시각 훔쳐보기" 대신 이 값을 쓰면 마지막 wave 도 종료
                    # 시각이 채워진다(다음 wave 가 없어도 됨).
                    end_time_str = self._format_time_str(
                        self._sim_start_minutes + self._elapsed_minutes + jump
                    )
                    self._emit("time_jump", {
                        "wave":           disp_wave,
                        "mode":           self._time_estimation_mode,
                        "used_fallback":  used_fallback,
                        "category_id":    resolved_cat.get("id"),
                        "category_label": resolved_cat.get("label") or None,
                        "reason":         ai_reason or None,
                        "raw_minutes":    raw_jump,
                        "minutes":        jump,
                        "clamp_reason":   clamp_reason,
                        "end_time_str":   end_time_str,
                        "end_elapsed_minutes": self._elapsed_minutes + jump,
                    })
                    self._elapsed_minutes += jump
                # else: 이번 wave에 성공한 발화가 전혀 없음 — 시간 미누적

            # ── 감염 모델 — wave 끝 ───────────────────────────────────────────
            # wave 시작 스냅샷(위 `infection_start`)의 접촉 그룹 × **이번 wave 의 경과
            # 시간**(위에서 누적된 끝 시각 − 시작 시각)으로 전염을, 끝 시각으로 진행을
            # 판정한다. 시간이 안 흐른 wave(성공 발화 0)는 t_d=0. 모델이 꺼져 있으면 즉시
            # 반환한다. 반드시 시간 누적 **뒤**·목표 기간 종료 판정 **앞**이다.
            self._apply_infection_wave(run_wave, disp_wave, infection_start)
            self._emit_wave_roster(run_wave, disp_wave, wave_roster)

            current_wave = next_wave
            logger.info(f"[W{disp_wave}] next_wave: {list(current_wave.keys())}")

            # 다음 wave의 1-wave 대화 유예 기준. 이번 wave에 갈라선 상대에게
            # 다음 wave에 마지막 한마디가 닿게 한다("방금 자리를 뜬 사람에게 답").
            self._prev_wave_start_location = wave_start_location

            # ── 목표 기간 도달 체크 ───────────────────────────────────────────
            # 이번 wave까지의 경과 시간이 목표에 도달하면 정상 종료한다.
            # 경과 시간 기준은 에이전트에게 보여지는 시각 계산(step.py) 및 감염
            # 진행과 동일한 `_current_elapsed_minutes`로 단일화한다 — 모드별로
            # 따로 계산하면 한쪽만 고칠 때 시계와 종료 조건이 어긋난다.
            # baseline을 빼므로 값은 "이번 run() 이후 경과"다: variable은 누적분의
            # 증가량, fixed는 (wave_num + 1) * time_per_wave (이전 누적은 상쇄).
            if target_minutes > 0:
                elapsed_since_start = (
                    self._current_elapsed_minutes(run_wave + 1) - elapsed_baseline
                )
                if elapsed_since_start >= target_minutes:
                    logger.info(
                        f"[W{disp_wave}] 목표 기간 도달 — 경과 {elapsed_since_start}분 "
                        f">= 목표 {target_minutes}분, 정상 종료"
                    )
                    end_reason = "target_duration"
                    break

            if current_wave and not self._stop_event.is_set():
                elapsed  = 0.0
                interval = 0.1
                while elapsed < step_delay and not self._stop_event.is_set():
                    time.sleep(interval)
                    elapsed += interval

        # 정상 종료 경로 — 여기 도착 못 하고 run()이 예외로 빠져나가는 경우의
        # 대비책은 finalize_run()의 방어적 shutdown(backend/api/simulation/runner.py).
        self._turn_executor.shutdown(wait=True)

        self._pending_wave = current_wave
        self._save_edges()

        self._emit("simulation_end", {
            # total_turns = 이번 run 에서 기록된 턴 수, attempted_turns = 배정·시도 수.
            "total_turns":     (
                self._db.count_run_turns(self._sim_id)
                if self._db is not None and self._sim_id is not None
                else len(self.shared_log) - log_start
            ),
            "attempted_turns": attempted_turns,
            "edges_count": len(self.edges),
            "log_count":   len(self.shared_log),
            # 종료 사유 (추가 필드 — 모르는 소비자는 무시해도 기존과 동일하게 동작):
            # "max_waves" | "target_duration" | "no_agents" | "no_progress" | "stopped"
            "end_reason":  end_reason,
        })

    # ── 재투입 대상 선정 (소외 · 전원 상태 잠금 · 빈 wave 안전장치) ──────────────

    def _starved_agents(
        self,
        disp_wave:        int,
        now_elapsed:      int,
        starve_baseline:  int,
        starvation_waves: int,
        exclude=(),
    ) -> tuple[list[str], dict[str, int]]:
        """소외 기준 해당자 — (key 사전순 목록, {key: 마지막 턴 이후 wave 수}).

        가용(상태 미잠금) 활성 에이전트 중 마지막으로 턴을 받은 wave
        (`_last_turn_wave`, 없으면 `starve_baseline`)로부터 `starvation_waves`
        wave 이상 지난 사람. `exclude`(이미 next_wave 에 있는 사람 등)는 건너뛴다.
        대화 중 소외 재투입과 연속 전원 침묵 2회째+ 재투입이 같은 판정을 쓴다.
        """
        starved: list[str] = []
        waves_since: dict[str, int] = {}
        for k in sorted(self.active_agents):
            if k in exclude or self._agent_unavailable(k, now_elapsed):
                continue
            if k in self._role_type_agents:
                continue  # 역할형 — 아무도 안 부르면 영원히 조용해도 된다
            gap = disp_wave - self._last_turn_wave.get(k, starve_baseline)
            if gap >= starvation_waves:
                starved.append(k)
                waves_since[k] = gap
        return starved, waves_since

    def _earliest_clearing_agent(self, locked_keys, now_elapsed: int) -> str:
        """상태 잠금 에이전트 중 가장 먼저 풀리는 한 명(wake_key).

        동률이면 key 사전순 — 집합 순회 순서(해시 시드)에 따라 매 실행 다른
        사람이 깨는 일이 없게 한다. 호출부는 `locked_keys`가 전부 지금 유효한
        상태를 가진 비어 있지 않은 집합임을 보장한다.
        """
        return min(
            sorted(locked_keys),
            key=lambda k: self._agent_active_status(k, now_elapsed)["until_elapsed"],
        )

    def _move_one_hop(
        self, agent_key: str, old_loc: str, next_loc: str, disp_wave: int,
        now_elapsed: int, scene_injections: dict, *,
        group: frozenset = frozenset(), travel_minutes: int | None = None,
        escorted_by: str | None = None,
    ) -> tuple[bool, int | None]:
        """한 사람을 경로의 다음 노드로 한 칸 옮긴다 — raw 위치, zone 경계면 traveling
        상태(이동 시간), `agent_move` 이벤트, 출발지/도착지 씬 알림까지.

        반환 `(crossing_zone, travel_minutes)` — 동행(bring_along) 대상에게 **같은
        이동 시간**을 넘기려고 쓴다(`travel_minutes`를 주면 새로 뽑지 않는다). `group`은
        함께 움직이는 사람 전체(리더 + 동행)로, 서로에게는 알림을 내지 않는다.
        `escorted_by`가 있으면 동행으로 끌려가는 쪽이다 — 잠금 상태면 그 잠금을
        `resume_status`로 보관해 도착 후 복원한다.
        """
        if old_loc == next_loc:
            return False, None
        self._agent_location[agent_key] = next_loc
        display          = self._key_to_alias.get(agent_key, agent_key)
        to_exterior      = next_loc in self._exterior_locations
        from_exterior    = old_loc  in self._exterior_locations
        # zone 경계를 건너는 hop인가 — 어느 방에서 출발했든 구역을 나가는
        # 쪽은 무조건 1홉이라(location.py::_expand_zone_edges "구역 안
        # 어디서든 1홉 탈출") raw 위치가 이 hop 하나로 바로 바뀐다. 지리적
        # 사실이라 에이전트가 아니라 엔진이 판단한다(0이면 기능 꺼짐).
        # zone 없는 노드는 각자 독립 구역이다(location._travel_zone) — 외부
        # 장소끼리 직접 hop해도 이동 시간이 붙는다. zone 안 쓰는 지도는 False.
        crossing_zone = (
            self._zone_travel_max_minutes > 0
            and self._crosses_boundary(old_loc, next_loc)
        )
        if crossing_zone:
            if not travel_minutes:
                lo, hi = self._zone_travel_min_minutes, self._zone_travel_max_minutes
                travel_minutes = random.randint(lo, hi) if lo < hi else lo
            extra: dict = {}
            if len(group) > 1:
                # 동행 그룹 — 서로에게는 도착/이탈 알림을 내지 않는다(함께 움직였다).
                extra["travel_group"] = sorted(group)
            if escorted_by is not None:
                extra["escorted_by"] = escorted_by
                # 잠금(수면·개인 용무 등) 중에 안겨/이끌려 가는 사람 — 잠금 자체는
                # 풀리지 않는다. 이동하는 동안만 traveling 으로 두고(같은 시간 = 같은 wave
                # 도착), 원래 잠금 dict 를 그대로 보관했다가 도착 시 복원한다
                # (status._expire_agent_states — until_elapsed 원래 값 유지).
                prev = self._agent_active_status(agent_key, now_elapsed)
                if prev is not None and prev.get("state") != "traveling":
                    extra["resume_status"] = {
                        k: v for k, v in prev.items() if k != "held_incoming"
                    }
            self._enter_state(
                agent_key, now_elapsed, minutes=travel_minutes, state="traveling",
                arrival_location=next_loc, pending_arrival_announcement=True, **extra,
            )
            self._emit("agent_status_change", {
                "wave":         disp_wave,
                "agent":        agent_key,
                "display_name": display,
                "action":       "enter",
                "state":        "traveling",
                # 방금 건 상태 dict 그대로 — 컨텍스트 배너와 같은 문구 정본.
                "label":        self._status_display_label(self._agent_status.get(agent_key)),
                "minutes":      travel_minutes,
                "until_time_str": self._format_time_str(
                    self._sim_start_minutes + now_elapsed + travel_minutes
                ),
            })
        move_ev = {
            "wave": disp_wave, "agent": agent_key,
            "display_name": display,
            "from": old_loc, "to": next_loc,
            "to_exterior": to_exterior,
        }
        if escorted_by is not None:
            move_ev["escorted_by"] = escorted_by   # bring_along 동행(관전용 부가 정보)
        self._emit("agent_move", move_ev)
        mover_visual = self._agent_visual.get(agent_key, "") or display
        for other_key in self.active_agents:
            if other_key == agent_key or other_key in group:
                continue  # 자신·함께 움직인 동행에게는 도착/이탈 알림을 내지 않는다
            other_loc = self._agent_location.get(other_key, "")
            if other_loc in self._exterior_locations:
                continue  # 외부 공간의 에이전트에게는 씬 메시지 전달 안 함
            if to_exterior:
                # 내부에서 외부로 나갔을 때 — 출발지 사람들에게만 알림
                if other_loc == old_loc and not from_exterior:
                    if agent_key in self._agent_knowledge.get(other_key, set()):
                        scene_msg = f"[씬] {display}이(가) 자리를 떠났다."
                    else:
                        scene_msg = "[씬] 낯선 이가 자리를 떠났다."
                    scene_injections.setdefault(other_key, []).append({
                        "speaker": "씬", "content": scene_msg, "action_note": ""
                    })
            else:
                # 일반 이동 (내부 → 내부, 외부 → 내부) — 도착지 사람들에게 알림
                if other_loc == next_loc:
                    if crossing_zone:
                        # zone 경계를 건넜다 — 실제 도착 알림은 이동 시간이
                        # 다 찬 뒤에야 낸다(status.py
                        # _deferred_arrival_scene_injections). 여기서 바로
                        # 내면 raw 위치만 바뀐 시점에 "도착했다"가 나가버려
                        # 아직 이동 중인데 말을 걸 수 있는 것처럼 보인다.
                        continue
                    if agent_key in self._agent_knowledge.get(other_key, set()):
                        scene_msg = f"[씬] {display}이(가) 이곳에 도착했다."
                    else:
                        scene_msg = (
                            f"[씬] 낯선 이가 나타났다: {mover_visual}"
                            if mover_visual else "[씬] 낯선 이가 나타났다."
                        )
                        # 외모가 알림에 실렸다 = 인지함(재회 알림 기준).
                        self._mark_seen(
                            other_key, agent_key, self._agent_visual.get(agent_key, "")
                        )
                    scene_injections.setdefault(other_key, []).append({
                        "speaker": "씬", "content": scene_msg, "action_note": ""
                    })
                elif other_loc == old_loc and old_loc:
                    # 출발지에 남은 사람들에게도 이탈을 알린다. 이게 없으면
                    # 남은 쪽 memory의 마지막 대화가 여전히 "진행 중"이라
                    # 떠난 상대에게 계속 말을 거는 무성 발화가 반복된다.
                    if agent_key in self._agent_knowledge.get(other_key, set()):
                        scene_msg = f"[씬] {display}이(가) 자리를 떠났다."
                    else:
                        scene_msg = "[씬] 낯선 이가 자리를 떠났다."
                    scene_injections.setdefault(other_key, []).append({
                        "speaker": "씬", "content": scene_msg, "action_note": ""
                    })
        return crossing_zone, (travel_minutes if crossing_zone else None)

    def _forced_call_pool(self) -> set[str]:
        """"가용 전원"을 강제로 부르는 경로(빈 wave 안전장치, 전원 침묵 1회째 재투입,
        참가자 전원 이동 중 대체)의 후보 집합 — 활성 에이전트에서 역할형을 뺀 것.

        역할형(`_role_type_agents`)은 누가 부르거나 사건이 걸릴 때만 반응하면 되는
        에이전트라 억지로 불러내지 않는다. 단 활성 에이전트가 **전부** 역할형이면 원래
        전체 집합으로 폴백한다 — 아무도 못 불러 시뮬레이션이 멈추는 것보단 역할형이라도
        한 번 불리는 게 낫다.
        """
        return (self.active_agents - self._role_type_agents) or set(self.active_agents)

    def _empty_wave_fallback(self, disp_wave: int, now_elapsed: int) -> dict[str, list]:
        """빈 wave 안전장치 — wave 시작(자연 만료·예정 이벤트 편입 뒤)에 이번 wave
        참가자가 아무도 없을 때의 대체 명단. 활성 에이전트가 있을 때만 불린다.

        - 후보는 역할형(`_role_type_agents`)을 뺀 활성 에이전트(전원 역할형이면 전체).
        - 가용(상태 미잠금) 후보가 있으면 **전원**을 빈 incoming 으로.
          정상 흐름에서 여기 오는 건 연속 전원 침묵 2회째+ 에 소외 해당자가 없었고
          그 뒤 idle 점프가 클램프 없이 크게(60/120/180분…) 흘러 해제·일정 알림
          대상도 없는 경우다 — 오랜 시간이 지났으니 전원이 움직이는 게 자연스럽다.
        - 가용자가 없고 전원 상태 잠금이면 가장 먼저 풀리는 한 명(침묵 처리의
          wake_key 규칙과 동일). 시간 점프는 하지 않는다(이미 wave 시작 시각).
        """
        pool = self._forced_call_pool()
        state_locked = {
            k for k in pool if self._agent_unavailable(k, now_elapsed)
        }
        available = sorted(pool - state_locked)
        if available:
            logger.info(
                f"[W{disp_wave}] 빈 wave 안전장치 — 이번 wave 에 턴을 받을 사람이 "
                f"없어 가용 활성 에이전트 전원 재투입: {available}"
            )
            return {k: [] for k in available}
        wake_key = self._earliest_clearing_agent(state_locked, now_elapsed)
        logger.info(
            f"[W{disp_wave}] 빈 wave 안전장치 — 활성 에이전트 전원 상태 잠금"
            f"({len(state_locked)}명) → 가장 먼저 풀리는 {wake_key} 재투입"
        )
        return {wake_key: []}

    # ── 공간 기반 인지 라우팅 (perception_mode == "spatial") ────────────────────

    def _deliver_post_move(
        self,
        results:             dict[str, dict],
        wave_start_location: dict[str, str],
        first_resolved:      dict[str, set[str]],
        routed:              dict[str, list],
        reached_someone:     dict[str, bool],
        disp_wave:           int,
        now_elapsed:         int,
    ) -> None:
        """이동 후 보강 배달 — 걸어가며 부른 직접 타깃에게 도착지에서 한 번 더.

        조건(전부 만족): 이번 wave에 성공한 발화 / 화자의 위치가 이번 wave에 실제로
        바뀜(wave 시작 스냅샷 ≠ 지금) / 원본 targets의 직접 타깃 중 1차 해석에
        없던 사람 / 이동 후 같은 방 + 화자·대상 누구도 traveling 아님 / 인지 규칙
        준수. 세부 판정은 `_resolve_post_move_targets`(targets.py)가 1차 해석과
        같은 규칙으로 한다.

        범위는 **직접 타깃 한정**이다 — spatial 모드여도 도착지 제3자 엿듣기로는
        넓히지 않는다. 도착지 사람들은 이미 "[씬] X이(가) 이곳에 도착했다"를
        받았고, 출발지에서 한 말이 도착지 제3자에게까지 퍼지면 한 발화가 두 방에서
        동시에 엿들리는 셈이라 "같은 방이어야 들린다" 원칙이 흐려진다.

        배달이 일어나면 turn.py의 1차 edge 생성과 같은 모양의 관계 그래프 edge를
        `self.edges`에 더하고, `post_move_delivery` 이벤트(영속 대상)로 알린다 —
        `turn_complete`는 턴 직후 이미 나갔으므로 다시 쏘지 않는다.
        """
        for speaker_key, result in results.items():
            if not result.get("success"):
                continue
            before = wave_start_location.get(speaker_key, "")
            after  = self._agent_location.get(speaker_key, "")
            if not after or before == after:
                continue  # 이번 wave에 움직이지 않았다 — 1차 라우팅이 전부다.
            if self._agent_traveling(speaker_key, now_elapsed):
                continue  # zone 경계를 넘어 아직 이동 중 — 아무 방에도 없다.
            extra = self._resolve_post_move_targets(
                result.get("targets") or [], speaker_key,
                first_resolved.get(speaker_key, set()), now_elapsed,
            )
            if not extra:
                continue
            reached_someone[speaker_key] = True
            # 직접 타깃 집합에 합류 — next_wave 조립이 자기 선언 상태 수신자의
            # 직접/비직접을 이 dict 로 가른다.
            first_resolved.setdefault(speaker_key, set()).update(extra)
            speaker_name = getattr(self.agents.get(speaker_key), "name", speaker_key)
            meta = dict(result.get("meta") or {})
            for target_key in extra:
                routed.setdefault(target_key, []).append({
                    "speaker":     speaker_key,
                    "content":     result["clean_content"],
                    "action_note": result.get("action_note", ""),
                })
                edge = {
                    "source":    speaker_name,
                    "target":    target_key,
                    "emotion":   meta.get("emotion", ""),
                    "meta":      meta,
                    "content":   result["clean_content"],
                    "timestamp": time.time(),
                    "post_move": True,
                }
                self.edges.append(edge)
                logger.info(
                    f"[W{disp_wave}] 이동 후 보강 배달: {speaker_key} "
                    f"({before}→{after}) → {target_key}"
                )
                self._emit("post_move_delivery", {
                    "wave":           disp_wave,
                    "speaker":        speaker_key,
                    "speaker_display": self._key_to_alias.get(speaker_key, speaker_key),
                    "target":         target_key,
                    "target_display": self._key_to_alias.get(target_key, target_key),
                    "from":           before,
                    "location":       after,
                    "new_edges":      [edge],
                })

    # ── 문 너머 대화 (talk_through_doors) ────────────────────────────────────

    # 문 너머로 들린 말의 화자 표식(엔진 공용 중립 문구).
    DOOR_TAG = "(방문 너머로)"

    def _route_door_speech(
        self,
        speaker_key: str,
        result:      dict,
        resolved:    list[str],
        routed:      dict[str, list],
        disp_wave:   int,
        *,
        spatial:     bool = False,
    ) -> list[str]:
        """문 너머의 직접 타깃에게 말을 배달하고 그 목록을 돌려준다(토글 off 면 호출되지 않는다).

        이동 전 스냅샷(= 지금 `_agent_location`) 기준. 들리기만 하고 보이지 않으므로 대사만 가고 행동
        묘사(action_note)는 가지 않는다. 화자 표시는 받는 사람 시점 이름 + "(방문 너머로)".
        spatial 모드면 **타깃이 있는 장소**의 제3자도 같은 표식으로 엿듣는다(화자 장소의 제3자는
        `_route_spatial` 이 원래대로 처리한다). 그 밖의 장소에는 아무것도 가지 않는다.
        `door_delivery` 이벤트(영속)와 관계 그래프 edge(turn.py — `door: True`)가 남는다.
        """
        content = (result.get("clean_content") or "").strip()
        if not content:
            return []          # 소리 낸 말이 없다 — 문 너머로 전할 것이 없다
        door = self._resolve_door_targets(result.get("targets") or [], speaker_key, resolved)
        if not door:
            return []
        speaker_loc = self._agent_location.get(speaker_key, "")
        hearers: set[str] = set(resolved) | set(door) | {speaker_key}
        for target_key in door:
            routed.setdefault(target_key, []).append({
                "speaker":     f"{self._meeting_label(target_key, speaker_key)} {self.DOOR_TAG}",
                "content":     result["clean_content"],
                "action_note": "",
            })
            target_loc = self._agent_location.get(target_key, "")
            logger.info(f"[W{disp_wave}] 문 너머 대화: {speaker_key}({speaker_loc}) → {target_key}({target_loc})")
            self._emit("door_delivery", {
                "wave":            disp_wave,
                "speaker":         speaker_key,
                "speaker_display": self._key_to_alias.get(speaker_key, speaker_key),
                "target":          target_key,
                "target_display":  self._key_to_alias.get(target_key, target_key),
                "from":            speaker_loc,
                "location":        target_loc,
            })
        if spatial:
            # all 방송(혼자 있는 방의 외침)은 수면·개인 용무 중인 사람에게 엿듣기로도 가지 않는다 — 방송 정책과
            # 같다(Codex 리뷰 2026-11-20 P2). 직접 지목 대화의 문 너머 엿듣기는 그대로다.
            broadcast = any(str(t).strip().lower() == "all" for t in result.get("targets") or [])
            now = self._current_elapsed_minutes(self.completed_waves)
            for target_key in door:
                for k in sorted(self.active_agents):
                    if k in hearers or not self._same_room(k, target_key):
                        continue
                    if broadcast and self._agent_unavailable(k, now):
                        continue
                    hearers.add(k)
                    routed.setdefault(k, []).append({
                        "speaker":     f"{self._eavesdrop_tag(k, speaker_key, result.get('targets'))} {self.DOOR_TAG}",
                        "content":     result["clean_content"],
                        "action_note": "",
                        HELD_KIND_KEY: HELD_KIND_OVERHEARD,
                    })
        return door

    def _route_spatial(
        self,
        speaker_key:      str,
        result:           dict,
        resolved:         list[str],
        routed:           dict[str, list],
        scene_injections: dict[str, list],
        now_elapsed:      int | None = None,
    ) -> None:
        """한 화자의 발화의 **공간 부가 효과**를 배달한다 (spatial 모드 전용).

        직접 타깃(resolved) 배달 자체는 run()의 공통 라우팅 블록이 이미 끝냈다 —
        여기서는 그 위에 얹히는 것만 한다. ``perception_mode == "targeted"``에서는
        **호출조차 되지 않는다**.

        화자의 **이동 전** 위치를 기준으로:

        1. 같은 방 + 제3자(엿듣기) — 대사+행동을 `[화자→대상들]` 태그로. 같은
           공간이면 못 들을 이유가 없으므로 **인지 관계 필터를 적용하지 않는다**
           (관계는 "누구를 타깃할 수 있는가"의 서사적 장치이고, 엿듣기는 물리적
           사실이다). 태그는 관찰자 시점이라 bystander마다 다르다.
        2. 같은 방 + 독백(target=self/system) — 대사는 안 들리고 **행동만** 씬
           채널로 보인다.

        다른 방의 제3자에겐 아무것도 가지 않는다. 화자/수신자가 외부 공간
        (exterior)이면 전부 차단된다.

        두 경로의 항목엔 `kind` 표식(overheard/action_scene)을 붙인다 — 수신자가
        자기 선언 상태(수면 등)면 run()의 next_wave 조립이 이들을 **비직접**으로
        보류하고, 해제 시 요약 우선순위(`_summarize_held`)에 쓴다. 정상 배달 시엔
        조립 단계가 표식을 뗀다.

        화자가 자기 선언 상태를 **이어가는** 턴(같은 상태 재선언)의 (2) 행동 방송은
        하지 않는다 — 실측 case1 v9 W108~114: 잠든 아빠의 "(깊은 잠에 빠져 숨을
        쉰다)"가 같은 방 엄마에게 행동 씬으로 가 엄마가 턴을 받고, 엄마의 같은
        독백이 다시 아빠에게… 핑퐁. 이 턴에 상태에 **들어가는**(잠자리에 든다)
        행동이나 상태를 끝내는 행동은 그대로 보인다. 상태 중이라도 소리 내어 누군가
        에게 한 말(1)은 기존대로 엿들린다.
        """
        content = result.get("clean_content", "") or ""
        action  = (result.get("action_note", "") or "").strip()

        speaker_loc = self._agent_location.get(speaker_key, "")
        if speaker_loc in self._exterior_locations:
            # 외부 공간 화자는 아무도 보거나 들을 수 없다(_resolve_targets의 가드와
            # 대칭). resolved도 이미 비어 있다.
            return

        # (1)(2) 같은 방의 제3자. `_same_room`이 exterior 격리와 위치 미설정
        # (레거시 — 어느 한쪽이라도 비면 "같은 방") 하위 호환을 모두 처리한다.
        resolved_set = set(resolved)
        bystanders = [
            k for k in sorted(self.active_agents)
            if k != speaker_key
            and k not in resolved_set
            and self._same_room(speaker_key, k)
        ]
        if not bystanders:
            return

        if not self._is_monologue_targets(result.get("targets")) and content.strip():
            # 소리 내어 말한 턴 — 부른 상대가 자리에 없어 resolved가 비었더라도
            # 같은 방 사람은 듣는다. 태그는 관찰자별로 계산한다(캐시 금지).
            for bystander in bystanders:
                routed.setdefault(bystander, []).append({
                    "speaker":     self._eavesdrop_tag(
                        bystander, speaker_key, result.get("targets"),
                    ),
                    "content":     content,
                    "action_note": action,
                    HELD_KIND_KEY: HELD_KIND_OVERHEARD,
                })
        elif action:
            # 혼잣말이거나 대사가 비었지만 몸으로 한 일이 있는 턴 — 행동만 보인다.
            # 단 자기 선언 상태를 이어가는 턴이면 방송하지 않는다(docstring).
            if self._continuing_self_state(speaker_key, result, now_elapsed):
                return
            display = self._key_to_alias.get(speaker_key, speaker_key)
            for bystander in bystanders:
                scene_injections.setdefault(bystander, []).append({
                    "speaker":     "씬",
                    "content":     self._action_scene_msg(
                        speaker_key, bystander, display, action,
                    ),
                    "action_note": "",
                    HELD_KIND_KEY: HELD_KIND_ACTION,
                })

    def _continuing_self_state(
        self, speaker_key: str, result: dict, now_elapsed: int | None,
    ) -> bool:
        """이번 턴 시작 시점에 자기 선언 상태였고, 이번 턴에 **같은 상태**를 다시
        선언해 이어가는가. `enter_state` 해석은 `_enter_state`와 같은 폴백 규칙
        (`_resolve_state_category`)."""
        if now_elapsed is None:
            now_elapsed = self._elapsed_minutes
        st = self._agent_self_state(speaker_key, now_elapsed)
        if st is None:
            return False
        declared = result.get("enter_state")
        if not declared:
            return False
        cat = self._resolve_state_category(declared)
        return bool(cat and cat.get("id") == st.get("state"))

    def _classify_wave_time(self, wave_num: int, results: dict,
                            any_reached: bool = True) -> str:
        """이번 wave의 발화 결과를 LLM으로 분류해 시간 경과 카테고리 id를 반환.

        절대 예외를 밖으로 던지지 않음 — 실패 시 ``"normal_scene"``을 반환하지만,
        이 문자열 자체는 이제 아무 의미가 없다(그 id를 가진 카테고리가 실제로
        있는지는 `_resolve_time_category`가 신경 쓰지 않는다) — 있으면 그리로,
        없으면 목록의 첫 카테고리로 조용히 떨어진다.
        """
        try:
            from ..time_classifier import classify_wave_time

            entries = [
                {
                    "speaker":     speaker_key,
                    "content":     result.get("clean_content", ""),
                    "action_note": result.get("action_note", ""),
                }
                for speaker_key, result in results.items()
                if result.get("success")
            ]
            # Layer 0 — 분류기에 현재 시각을 준다. "이 시각 이후 다른 구성원이
            # 귀가·등장하거나 함께 모이는 장면을 건너뛸 수 있으니 큰 카테고리는
            # 확실히 한적/야간일 때만" 이라는 판단을 LLM이 하도록.
            now_str = self._format_time_str(self._sim_start_minutes + self._elapsed_minutes)
            beat = self._next_pending_beat()
            next_beat = ""
            if beat is not None:
                next_beat = f"{beat[1]} (지금부터 {beat[0] - self._elapsed_minutes}분 뒤)"
            category_id = classify_wave_time(
                entries, self._time_categories, self._llm,
                wave=wave_num,
                key_to_alias=self._key_to_alias,
                llm_max_tokens=min(self.llm_max_tokens, 256),
                current_time=now_str,
                placement=self._placement_summary(results, any_reached),
                next_beat=next_beat,
            )
            valid_ids = {c["id"] for c in self._time_categories}
            if category_id is None or category_id not in valid_ids:
                logger.warning(f"[W{wave_num}] 시간 분류 실패/알수없는 카테고리({category_id!r}) — 첫 카테고리로 폴백")
                return "normal_scene"
            return category_id
        except Exception as e:
            logger.warning(f"[W{wave_num}] 시간 분류 예외 — 첫 카테고리로 폴백: {e}")
            return "normal_scene"

    def _resolve_time_category(self, category_id: str | None) -> dict | None:
        """category id → 실제로 사용될 카테고리 dict.

        알 수 없는 id(또는 None)면 항상 목록의 **첫 번째 카테고리**로 폴백한다.
        카테고리가 하나도 설정되지 않았으면 ``None``.

        예전엔 ``id == "normal_scene"``인 항목을 특별 취급해 그리로 폴백했는데,
        설정 화면은 카테고리의 label·min·max만 편집하게 하고 id는 아예 보여주지
        않는다(`renderTimeCategories()`, frontend) — 즉 id는 사용자가 절대 못
        보는 순수 내부 키인데 코드 한 군데(`_resolve_time_category`)만 그 값에
        의미를 두고 있었다. 사용자가 그 항목의 라벨을 다른 뜻으로 바꾸거나
        지워버리면(둘 다 UI에서 자유롭게 가능) 이 특별 취급은 그냥 조용히
        `cats[0]`으로 떨어지던 것과 동작이 같았으므로, "id는 완전히 불투명한
        키이고 목록의 첫 항목이 곧 기본값"이라는 규칙 하나로 정리했다 —
        설정 화면에도 이 규칙을 안내한다(index.html의 카테고리 목록 힌트).

        `time_jump` 이벤트가 "실제로 쓰인" 카테고리의 id/label을 싣기 위해 분리했다
        — 폴백이 걸렸을 때 요청된 id를 그대로 보여주면 사용자가 라벨/범위를
        미세조정할 때 엉뚱한 카테고리를 고치게 된다.
        """
        cats = self._time_categories or []
        if not cats:
            return None
        return next((c for c in cats if c["id"] == category_id), None) or cats[0]

    def _random_minutes_for_category(self, category_id: str | None) -> int:
        """카테고리 id의 min~max 범위에서 경과 분을 뽑는다 (카테고리 모드의 원래 로직).

        알 수 없는 id(또는 None)면 목록의 첫 카테고리로 폴백한다.
        """
        cat = self._resolve_time_category(category_id)
        if cat is None:
            # 카테고리가 하나도 없는 설정. 시간을 정할 근거가 없으니 0분으로 본다
            # (시뮬레이션 자체는 계속 돌아야 한다).
            return 0
        lo, hi = cat["min_minutes"], cat["max_minutes"]
        if lo > hi:
            lo, hi = hi, lo
        return random.randint(lo, hi)

    def _next_pending_beat(self) -> tuple[int, str] | None:
        """아직 발동하지 않은 at_time 이벤트 중 가장 이른 것 → ``(경과분, "HH:MM")``.

        시간 추론(카테고리/AI)과 `_clamp_time_jump`가 이 시각을 **넘겨** 점프하지
        않도록 하는 데 쓴다 — "짱구 태권도 16:00" 같은 예정 서사가 큰 시간 점프에
        통째로 스킵되는 것을 막는다. 없으면 None.
        """
        pending = [
            t for t in getattr(self, "_timed_events", [])
            if t["next_at"] is not None and t["next_at"] > self._elapsed_minutes
        ]
        if not pending:
            return None
        nxt = min(pending, key=lambda t: t["next_at"])
        return nxt["next_at"], str(nxt["event"].get("at_time", ""))

    def _placement_summary(self, results: dict, any_reached: bool = True) -> str:
        """이번 장면 화자들의 위치·상호작용 한 줄 요약 (시간 추론 프롬프트용).

        ``any_reached`` = 이번 wave에 누군가 누군가에게 말이 닿았는가. 같은 방에
        있어도 아무도 말을 안 걸었으면(각자 독백·취침) "진행 중인 대화"가 아니므로
        압축 여지를 열어준다. 위치 미설정(레거시)은 빈 문자열 → 블록 생략.
        """
        by_loc: dict[str, list[str]] = {}
        for k, r in results.items():
            if not (r.get("success") and (r.get("clean_content") or "").strip()):
                continue
            loc = self._agent_location.get(k, "")
            if not loc:
                continue
            by_loc.setdefault(loc, []).append(self._key_to_alias.get(k, k))
        if not by_loc:
            return ""
        quiet = " — 아무도 서로 말을 걸지 않았다(각자 독백/조용함). 장면 내용에 따라 압축 가능" \
            if not any_reached else ""
        if len(by_loc) == 1:
            loc, names = next(iter(by_loc.items()))
            if len(names) == 1:
                return f"{names[0]} 혼자 {loc}에 있음 (상호작용 없음 — 시간 압축 가능)"
            base = f"{', '.join(names)} 모두 같은 곳({loc})에 함께 있음"
            return base + (quiet or " (대화가 오가는 중이면 압축 금지)")
        parts = [f"{loc} {len(names)}명" for loc, names in by_loc.items()]
        return f"여러 곳에 흩어져 있음 ({', '.join(parts)}) — 서로 상호작용 없으면 압축 가능"

    def _estimate_wave_minutes(self, wave_num: int, results: dict,
                               any_reached: bool = True) -> tuple[int, str] | None:
        """AI 모드 — LLM에게 이번 wave의 경과 분을 직접 추론시킨다.

        sanity 범위는 두 모드가 같은 설정을 공유하도록 ``_time_categories`` 전체의
        min(min_minutes) ~ max(max_minutes)를 쓴다.

        반환: ``(minutes, reason)`` — reason은 LLM이 준 한 줄 이유(빈 문자열일 수
        있음)로, 호출부가 `time_jump` 이벤트에 실어 사용자에게 보여준다.
        절대 예외를 밖으로 던지지 않음 — 실패 시 ``None``(호출부가 카테고리 폴백).
        """
        try:
            from ..time_classifier import estimate_wave_minutes

            entries = [
                {
                    "speaker":     speaker_key,
                    "content":     result.get("clean_content", ""),
                    "action_note": result.get("action_note", ""),
                }
                for speaker_key, result in results.items()
                if result.get("success")
            ]
            cats = self._time_categories or []
            lo = min((int(c["min_minutes"]) for c in cats), default=1)
            hi = max((int(c["max_minutes"]) for c in cats), default=480)
            now_str = self._format_time_str(self._sim_start_minutes + self._elapsed_minutes)

            next_beat = ""
            beat = self._next_pending_beat()
            if beat is not None:
                beat_elapsed, beat_str = beat
                room = beat_elapsed - self._elapsed_minutes
                hi = min(hi, max(lo, room))
                next_beat = f"{beat_str} (지금부터 {room}분 뒤)"

            return estimate_wave_minutes(
                entries, self._llm,
                wave=wave_num,
                key_to_alias=self._key_to_alias,
                llm_max_tokens=min(self.llm_max_tokens, 256),
                current_time=now_str,
                lo=lo,
                hi=hi,
                placement=self._placement_summary(results, any_reached),
                next_beat=next_beat,
            )
        except Exception as e:
            logger.warning(f"[W{wave_num}] AI 시간 추론 예외 — 카테고리 폴백: {e}")
            return None

    def _clamp_time_jump(self, raw_jump: int, results: dict,
                         any_reached: bool = True) -> tuple[int, str | None]:
        """가변 시간 점프(분)를 벽시계·동석 상황 기준으로 결정론적으로 캡한다.

        LLM 분류기는 '장면의 질감'만 정하고, 실제 경과 분의 상한은 여기서 엔진이
        강제한다 — 약한 모델이 오후 한복판에서 최대 범위(예: 480분)를 골라 학원·
        퇴근·저녁 식사 같은 재집결 장면을 통째로 건너뛰는 것을 막는다.

        ``any_reached`` = 이번 wave에 누군가 누군가에게 말이 닿았는가. 같은 방에
        있어도 아무도 말을 안 걸었으면(각자 독백·취침) "진행 중인 대화 장면"이
        아니므로 동석 캡을 걸지 않는다 — 온 가족이 잠든 밤에 45분씩만 흐르던 버그.

        적용 가능한 상한을 전부 (분, 사유) 후보로 모아 마지막에 **한 번에**
        min()을 취한다 — 예전엔 우선순위 순서(예정 이벤트 → 상태 해제 → 동석 →
        주간)로 **먼저 걸리는 조건에서 바로 반환**했는데, 그러면 뒤에 있는 캡이
        실제로 더 짧아도 무시된다. 실제 실행에서 확인된 버그(외부 리뷰 Finding 4):
        상태 해제가 10분 뒤인데 예정 이벤트가 60분 뒤라 예정 이벤트 캡이 먼저
        걸려 60분이 그대로 통과, 정작 더 급한 상태 해제 시점을 넘겨버렸다.

        반환: ``(clamped_jump, 사유_문자열 or None)``. 사유가 None이면 캡 미적용.
        """
        limits: list[tuple[int, str]] = []

        # 예정된 at_time 이벤트를 넘기지 않는다. 시간 추론 프롬프트도 이 시각을
        # 보지만(hi 캡 + next_beat), 카테고리 모드의 랜덤 추출이나 AI 추론 실패
        # 폴백은 프롬프트를 안 타므로 여기서 못 박는다.
        beat = self._next_pending_beat()
        if beat is not None:
            room = beat[0] - self._elapsed_minutes
            if room >= 0:
                limits.append((room, f"예정 이벤트({beat[1]})"))

        # 가장 이른 상태(수면·이동 등) 해제 시점도 같은 원칙으로 넘기지 않는다.
        # 짧은 개인 용무(예: busy 10~30분)가 곧 끝나 돌아와야 하는 사람이
        # 있는데, 다른 누군가의 "깊은 잠에 빠졌다" 같은 무성 독백 하나만 보고
        # LLM이 몇 시간을 통째로 점프시키면 그 활동 완료·복귀 서사가 그대로
        # 묻힌다 — 실제 실행에서 확인된 버그(리뷰 3번: 씻으러 간 사람이 자기
        # 방으로 돌아오지 못한 채 밤을 넘김). `idle_jump` 경로
        # (전원 침묵)는 이 함수를 안 타므로 run()이 `_earliest_status_clear`로
        # 같은 캡(전원 잠금이면 해제 시점까지 점프, 아니면 해제 시점에서 클램프)을
        # 직접 걸지만, 이 경로(LLM이 실제로 뭔가 판단한 경우)는 여기서 막아야 한다.
        state_wake_at = self._earliest_status_clear(self.active_agents, self._elapsed_minutes)
        if state_wake_at is not None:
            room = state_wake_at - self._elapsed_minutes
            if room >= 0:
                limits.append((room, "상태 해제 시점"))

        # 목표 기간(target_duration_minutes) 마감도 같은 방식으로 넘기지 않는다
        # — 예전엔 이 캡이 아예 없어서, 목표를 이미 다 채운 뒤에도 자유 점프가
        # 목표를 몇 시간 더 지나쳐야 다음 wave의 "목표 기간 도달" 체크가 뒤늦게
        # 걸렸다(실제 실행에서 2,880분 목표가 2,995분에서야 종료).
        if self._target_deadline_elapsed is not None:
            room = self._target_deadline_elapsed - self._elapsed_minutes
            if room >= 0:
                limits.append((room, "목표 기간 종료"))

        # 이번 wave에 실제 내용 있는 발화를 한 에이전트들의 현재(이동 반영 후) 위치.
        speaker_locs = [
            self._agent_location.get(k, "")
            for k, r in results.items()
            if r.get("success") and (r.get("clean_content") or "").strip()
        ]
        interior_locs = [
            loc for loc in speaker_locs
            if loc and loc not in self._exterior_locations
        ]

        # 실내 한 곳에 2명 이상이 **서로 말을 주고받는 중** = 진행 중인 장면.
        # 강하게 캡. 각자 독백만 하고 있으면(any_reached=False) 같은 방이어도
        # 보호할 대화가 없다 — 취침 장면이 45분씩 갈리지 않도록.
        scene_cap = self._max_scene_jump_minutes
        if (scene_cap > 0 and any_reached
                and len(interior_locs) != len(set(interior_locs))):
            limits.append((scene_cap, "동석 장면(실내 2인+)"))

        # 밤(22~06시)이 아니고 집에 남아 있는 사람이 있으면 주간 상한 적용.
        # 모두 외부(회사·학교·학원)로 나가 집이 완전히 빈 낮은 캡하지 않는다
        # — 그때는 건너뛸 재집결 장면 자체가 없다.
        daytime_cap = self._max_daytime_jump_minutes
        now_hour = ((self._sim_start_minutes + self._elapsed_minutes) % 1440) // 60
        is_night = now_hour >= 22 or now_hour < 6
        if daytime_cap > 0 and not is_night and interior_locs:
            limits.append((daytime_cap, "주간·재실자 있음"))

        if not limits:
            return raw_jump, None

        cap_minutes, cap_reason = min(limits, key=lambda t: t[0])
        if raw_jump > cap_minutes:
            return cap_minutes, f"{cap_reason} {raw_jump}→{cap_minutes}분"
        return raw_jump, None
