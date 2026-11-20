"""이어서 실행(재개·연장)의 종료 조건 계산 — 웹 /resume·/continue 와 CLI --resume 이 함께 쓴다.

결정(docs/decisions.md 2026-11-20 "이어서 실행은 추가 기간"): 이어서 실행은 원래 시나리오의 종료 조건(목표 기간·
종료 시각)을 다시 적용하지 않고, 이번에 받은 **연장 조건 하나**로 끝난다. 7일을 마친 실행을 더 보고 싶어 잇는 경우가
중간에 끊겨 잇는 경우보다 흔하기 때문이다. 끊긴 실행의 복구는 `to_original_end` 로 명시할 때만 한다.

연장 조건의 **종류를 엔진 호출까지 보존한다**(Codex 리뷰 2026-11-20 P1). 고정 시간 모드에서 두 규칙이 다르기 때문이다:
- 기간(추가 기간, 원래 조건이 기간이면 그 남은 분) → `target_duration_minutes`(상대) — 닿는 wave 까지 간다.
- 종료 시각(이번 연장의 종료 시각, 원래 조건이 종료 시각이면 그 시각) → `end_elapsed_minutes`(절대) — 넘지 않는다.
가변 모드는 둘 다 같은 마감 클램프로 정확히 그 분에 끝난다.
"""
from __future__ import annotations

from dataclasses import dataclass


class ExtensionError(ValueError):
    """연장 조건이 잘못됐거나 이미 지난 시점을 가리킨다."""


@dataclass(frozen=True)
class Extension:
    """엔진 `Simulation.run()` 에 넘길 종료 조건. 둘 다 None 이면 max_waves 까지."""
    target_minutes: int | None = None   # 상대 — 지금부터 이만큼(닿는 wave 까지)
    end_elapsed:    int | None = None   # 절대 — 시작부터 이 경과분(넘지 않음)

    def run_kwargs(self) -> dict:
        return {"target_duration_minutes": self.target_minutes, "end_elapsed_minutes": self.end_elapsed}

    def end_estimate(self, prior_elapsed: int) -> int | None:
        """끝나는 시점(절대 경과분)의 명목값 — 안내·검증용."""
        if self.end_elapsed is not None:
            return self.end_elapsed
        if self.target_minutes is not None:
            return int(prior_elapsed) + self.target_minutes
        return None


def clock_to_elapsed(day: int, hhmm: str, start_minutes: int) -> int:
    """'N일차 HH:MM' → 시작부터의 경과분(시작일 = 1일차, 24:00 = 그날 자정)."""
    h, m = (int(x) for x in str(hhmm).split(":"))
    return (int(day) - 1) * 1440 + h * 60 + m - int(start_minutes)


def original_end(cfg) -> tuple[int | None, int | None]:
    """시나리오의 원래 종료 조건 → (종료 시각의 절대 경과분, 기간 = 시작부터의 전체 분). 종료 시각이 우선."""
    end = cfg.end_elapsed_minutes() if hasattr(cfg, "end_elapsed_minutes") else None
    if end:
        return int(end), None
    return None, (getattr(cfg, "target_duration_minutes", None) or None)


def original_end_elapsed(cfg) -> int | None:
    """원래 종료 시점의 절대 경과분(종류 무관) — 안내용."""
    clock, duration = original_end(cfg)
    return clock if clock is not None else duration


def resolve_extension(
    prior_elapsed: int,
    start_minutes: int,
    *,
    add_minutes: int | None = None,
    end_day: int | None = None,
    end_time: str | None = None,
    to_original_end: bool = False,
    original: tuple[int | None, int | None] = (None, None),
) -> Extension:
    """연장 조건 → ``Extension``. 조건이 없으면 빈 Extension(= max_waves 까지만).

    - ``add_minutes``: 지금(``prior_elapsed``)부터 이만큼 더(기간 규칙).
    - ``end_day``/``end_time``: 그 시각까지(종료 시각 규칙).
    - ``to_original_end``: 원래 시나리오의 종료 조건까지 — ``original``(=`original_end(cfg)`)의 종류를 따른다.
    셋 중 하나만 줄 수 있다. 가리키는 시점이 지금 이전이거나 같으면 ExtensionError.
    """
    has_clock = end_day is not None or end_time is not None
    if sum([bool(add_minutes), has_clock, bool(to_original_end)]) > 1:
        raise ExtensionError("추가 기간, 종료 시각, 원래 종료 시각까지 중 하나만 지정할 수 있습니다.")
    prior = int(prior_elapsed or 0)
    if add_minutes:
        if int(add_minutes) < 1:
            raise ExtensionError("추가 기간은 1분 이상이어야 합니다.")
        return Extension(target_minutes=int(add_minutes))
    if has_clock:
        if end_day is None or end_time is None:
            raise ExtensionError("종료 시각은 일차와 시각을 함께 지정해야 합니다.")
        ext = Extension(end_elapsed=clock_to_elapsed(end_day, end_time, start_minutes))
    elif to_original_end:
        clock, duration = original
        if clock is not None:
            ext = Extension(end_elapsed=int(clock))
        elif duration:
            ext = Extension(target_minutes=int(duration) - prior)
        else:
            raise ExtensionError("원래 시나리오에 종료 조건(목표 기간·종료 시각)이 없습니다.")
    else:
        return Extension()
    end = ext.end_estimate(prior)
    if end is None or end <= prior:
        raise ExtensionError(f"지정한 종료 시점(경과 {end}분)이 이미 지났습니다(현재 경과 {prior}분).")
    return ext
