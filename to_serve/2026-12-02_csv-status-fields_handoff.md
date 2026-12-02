# 인수인계: 위치 CSV를 접촉·일상 모니터링용으로 정리 (P1·P2)

- 작성: Claude Code
- 작성일: 2026-12-02
- 브랜치: `csv-status-fields` (미커밋 작업 트리)
- 기준 커밋: `c4c5ae9` (master) → 작업 트리
- 관련 결정: `docs/decisions.md` 2026-12-02 "위치 CSV를 접촉·일상 모니터링용으로 정리"
- 계기: case1 `run/case1_v16_감염병O_2026-10-30_1601/1e8f42d6-…/locations.csv` 분석. 짱아의 2일 수면이 239분으로 나왔는데, 상태 진입·해제 이벤트로 보면 실제는 약 760분이다.

## 바꾼 것
- **엔진 `ABM/simulation/infection.py`**
  - `_wave_roster`: 에이전트 항목에 `zone`(그 장소의 구역, 없으면 "")을 추가했다. 기존 `agent_status_id`(wave 시작 스냅샷)는 이벤트에 그대로 둔다.
  - `_emit_wave_roster`: 에이전트마다 `agent_status_during`을 붙인다. 이 값은 emit 시점(턴 후)에 `_agent_active_status(key, start)`로 구한 상태 ID이고, 없으면 `none`이다. 이벤트에는 `start_day`(시작일 = 1)와 `start_clock`(`HH:MM`)을 추가했다.
  - 만료 정리(`_expire_agent_states`)는 다음 wave 시작에만 돌므로(`runner.py:368`), emit 시점에는 이번 턴에 들어간 상태가 그대로 보인다.
- **CSV `ABM/export/csv.py` ↔ `frontend/js/sim/export/csv.js`** (두 출력이 같아야 하며, 기존 Node 대조 테스트로 확인한다)
  - 끝 열 `agent_status_id` 하나를 `agent_status_id, zone, day, clock, exposure_cause` 다섯 열로 바꿨다.
  - 명단 형식은 20열, 구형식은 17열이다.
  - `agent_status_id`는 `agent_status_during` 값만 쓴다. 이 값이 없는 기록(12-02 이전)은 빈칸이다. 12-01 실행의 시작 스냅샷은 뜻이 달라 섞지 않는다.
  - `_build_new_exposure_set`(JS `buildNewExposureSet`)은 집합 대신 `{(agent, wave): cause}` 맵을 돌려준다. `new_exposure`는 지금처럼 `in` 검사로 판정하고, 맵의 값은 `exposure_cause` 열에 쓴다.
  - 구형식 행은 `acted=true`, 이동 2열 빈칸, 상태·구역·일차·시각 빈칸이고 `exposure_cause`만 채운다.
- **문서:** `docs/simulation-features.md` 위치 CSV 절, `docs/frontend.md`, `docs/decisions.md`.

## 테스트
- **새 테스트 `RosterCsvParityTests.test_status_column_is_status_in_effect_during_the_wave`:**
  - wave 1 턴에서 잠든 사람은 wave 1 행부터 `sleep`이다.
  - 이벤트의 `agent_status_id`(none)와 `agent_status_during`(sleep)이 갈린다.
  - `zone`·`day`·`clock` 값을 확인한다.
- **기존 테스트 갱신**
  - Python/JS 대조 테스트: 시작 스냅샷을 쓰지 않는지, `zone`·`day`·`clock`, 구역 없음, 구형식 행 빈칸, `exposure_cause`(event·transmission, progression은 빈칸)를 확인한다. 구형식만 있는 출력은 17열이다.
  - 헤더 테스트, 빈 입력 테스트, golden(`--no-db`) 테스트.
  - 동행 수면자 테스트: 안겨 떠난 wave는 `traveling`이고, 위치와 `traveling` 열은 출발지·false다(의도한 동작 — 아래 위험 지점).
- Claude 실행: 전체 1008개 통과.

## 의도한 동작
- 접촉 판정과 `location`·`traveling`·`travel_group`·`co_located_with`·`infection_status`의 기준(wave 시작, 결정 2026-10-06)은 바뀌지 않는다. β 재계산(`ABM/tools/rebeta.py`)은 열 이름으로 읽으므로 영향이 없다.
- `elapsed_minutes_end − elapsed_minutes_start`를 `agent_status_id`로 가중하면 상태별 시간이 맞게 나온다.

## 검증 요청
1. 전체 테스트, Python/JS 출력 일치.
2. `agent_status_during`이 모든 경로에서 "그 wave 동안 적용된 상태"인지 확인한다.
   - 대상: 실패 wave, `no_progress` 종료 wave, 고정 모드, 이동 중 도착, 깨우기(`runner.py:773`의 `del self._agent_status`), `resume_status` 복원, `/continue`·`/resume` 첫 wave.
   - 특히 wave 중간에 끝나는 상태(고정 모드에서 30분 wave 안에 끝나는 10분 용무)는 그 wave 전체가 그 상태로 찍힌다. 이것이 수용할 만한 근사인지 판단해 달라.
3. 실제 실행(웹 또는 CLI) CSV에서 수면 시간이 상태 진입·해제 이벤트와 맞는지 확인한다.
4. `rebeta.py` 등 CSV를 읽는 다른 도구가 열 수·위치에 의존하지 않는지 확인한다.

## 위험 지점
- **이동을 시작한 wave의 불일치:** `agent_status_id=traveling`인데 `location`은 출발지, `traveling` 열은 false다. 엔진의 상태 시계는 wave 시작부터 돌고 이동은 wave 끝에 적용되기 때문이다. 이 시점 차이 때문에 접촉 귀속에서도 이동 시간 일부가 출발지 접촉으로 잡힌다(case1 `1e8f42d6` W149: 짱아가 22:00에 학원을 출발해 15분 이동했는데, 22:00–22:10이 학원 체류로 계산됨). 이번 범위 밖이며 연구 가정 쟁점으로 남긴다.
- **12-01~12-02 실행:** 이 기간의 실행을 다시 내보내면 `agent_status_id`가 빈칸이 된다.

## 1차 검증 반영 (2026-12-02)
- P1: 사용자 결정으로 열을 추가하지 않고 문서로 명시했다(`ABM/export/csv.py` 모듈 설명, `docs/simulation-features.md`). `agent_status_id` 가중합은 wave 경계 기준 점유 시간이다. 가변 모드는 타이머와 같고, 고정 모드는 wave보다 짧은 상태가 wave 전체에 붙는다.
- P3: JS의 옛 Set 주석을 지웠다.

## 범위 밖
- 상태 구간 CSV(누가 깨웠나 등), 타이머 기준 상태 분(`status_minutes`) 열.
- 에이전트별 시작 상태(1일차 새벽 수면).
- 위 이동 시점 차이 문제.
