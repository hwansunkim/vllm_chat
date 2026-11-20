# 인수인계: 종료 조건 하나 고르기 · 이어서 실행 = 추가 기간

- 작성: Claude Code
- 작성일: 2026-11-20
- 브랜치: `end-mode-and-extend` (미커밋 작업 트리, 새 파일 `ABM/simulation/extend.py`·`frontend/js/sim/run/extend-dialog.js`는 미추적)
- 기준 커밋: `530cc88` (master) → 작업 트리
- 관련 결정: `docs/decisions.md` 2026-11-20 "이어서 실행은 추가 기간으로 진행한다"

## 바꾼 것

### 이어서 실행의 종료 (엔진·백엔드·CLI)
- **`ABM/simulation/extend.py` (새 파일):** `resolve_extension_end(prior_elapsed, start_minutes, add_minutes | end_day+end_time | to_original_end, original_end)`를 두었다.
  - 돌려주는 값은 절대 종료 경과분이다.
  - 셋 중 하나만 받는다. 아무것도 없으면 None(max_waves까지만).
  - 지금 이전이나 지금과 같은 시점이면 `ExtensionError`.
  - `original_end_elapsed(cfg)`는 종료 시각을 우선하고, 없으면 목표 기간(시작부터)을 쓴다.
- **`backend/api/simulation/schemas.py`:**
  - `ExtendFields` 믹스인을 추가했다: `target_duration_minutes`(추가 분), `sim_end_day`/`sim_end_time`, `to_original_end`. 하나만 받고 짝도 검증한다.
  - `ResumeRequest(ExtendFields)`를 추가했다.
  - `SimContinueConfig`가 `ExtendFields`를 상속한다. `target_duration_minutes`의 의미는 원래도 추가분이었고 그대로다.
  - 종료 시각 검증은 `_normalize_end_time` 하나로 모았다.
- **웹 재개 `runtime/resume.py`:**
  - 본문 `ResumeRequest`(생략 가능)를 받아 `resolve_extension_end`로 계산한다.
  - `run(target_duration_minutes=None, end_elapsed_minutes=…)`로 넘긴다.
  - 오류면 상태를 idle로 되돌리고 400을 낸다.
- **`/continue` `runtime/lifecycle.py`:**
  - 상태를 바꾸기 전에 `sim_obj._current_elapsed_minutes()`와 `_sim_start_minutes`, 그리고 `_sim["config_json"]`에서 얻은 원래 종료 시점으로 계산한다.
  - 오류면 상태를 바꾸지 않고 400을 낸다.
  - `run(target=None, end=…)`로 넘긴다.
- **`ABM/simulation/headless.py` `run_config(extend_end_elapsed=…)`:**
  - 재개(prior)일 때는 시나리오의 목표 기간과 종료 시각을 쓰지 않고 이 값만 쓴다.
  - 이미 지났으면 ValueError.
  - 새 실행은 이전과 같다.
- **`ABM/cli.py` `--resume`:**
  - `--add 1일|12시간|90분|2주`(`_parse_add`), `--end-at 'N일차 HH:MM'`(이번 연장의 절대 시각), `--to-original-end` 중 하나가 **필수**다.
  - `--resume`과 `--target-minutes`를 함께 쓰면 거부한다.
  - `--add`, `--to-original-end`는 `--resume`과 함께만 쓸 수 있다.
  - 재개해도 시나리오 설정(config_json)은 바꾸지 않는다.
- **`runtime/queries.py` `/status`:** `elapsed_minutes`를 추가했다. 이어서 실행 창의 안내 문구용이다.

### 설정 화면 (프론트)
- **`index.html`:**
  - 실행 옵션에서 목표 기간과 종료 시각 줄을 뺐다. 최대 wave 수는 안전장치로 남는다.
  - 시간 설정의 시작 시각 아래에 `종료 (종료 시각 / 기간 / 종료하지 않음)` 라디오와 해당 입력, 안내 문구 `#sim-end-hint`를 넣었다.
- **`settings/target-duration.js` → `settings/end-condition.js`로 이름을 바꿔 다시 썼다:**
  - `renderEndCondition`: 상태에서 방식을 추론한다. 종료 시각이 우선이고, 둘 다 있는 옛 시나리오는 종료 시각만 남긴다.
  - `readEndCondition`: 고른 방식 외의 값은 null로 보낸다.
  - `updateEndConditionUI`: 고른 방식의 입력만 보이고 "= N분 · N일차 HH:MM에 종료"를 안내한다. 고정 모드의 경계 안내와 max_waves 경고도 여기서 한다.
  - `initEndConditionUI`.
- 위 이름 변경에 맞춰 연결을 고쳤다: `page.js`, `index.js`, `time-categories.js`, `infection-config.js`(주석).
- **`state.js`:** `elapsedToDayClock(mins, start)`를 추가했다. 자정에 끝나면 "N일차 24:00"으로 표시한다.
- **`run/extend-dialog.js` (새 파일):** 이어서 실행 창.
  - 선택지는 추가 기간(시간/일/주, 기본 1일), N일차 HH:MM까지, 원래 종료 시점까지. 마지막은 지금보다 뒤일 때만 보인다.
  - "현재 7일차 24:00 → 8일차 24:00에 종료 (1,440분 더)" 형식으로 안내한다.
  - Esc나 바깥을 누르면 취소된다.
  - `originalEndOf(cfg)`를 함께 둔다.
- **`run/control.js` `continueSimulation`:** `/status`에서 경과를 읽고 창을 띄운 뒤, 고른 연장 조건을 본문에 싣는다. 설정 화면의 목표 기간은 더 이상 보내지 않는다.
- **`runs/replay.js` 이력의 "↩ 이어서":** 창을 띄우고, 고른 조건을 JSON 본문으로 `/resume`에 보낸다. 현재 경과는 `run.elapsed_minutes`를 쓴다.
- **`simulation.css`:** 종료 라디오와 이어서 실행 창 스타일을 추가하고, 옛 힌트 id 규칙을 정리했다.

### 테스트
- `test_cli_resume.py`:
  - 끊긴 실행 복구 테스트는 `--to-original-end`로 바꿨다. 정확히 120분에서 끝나는지 확인한다.
  - 거부 사례: 조건 없음, 이미 지남, `--target-minutes`, 조건 둘 이상, 재개 없이 `--add`.
  - 새 `ResumeExtendTests`: 끝난 실행에 `--add 1시간`을 주면 180분까지 가고 config는 그대로인지, `--end-at`이면 240분인지 확인한다. `_parse_add`도 확인한다.
  - `ResumeStateCarryTests._run`은 원래 종료 시점을 명시하도록 바꿨다.
- `test_regressions.py` `ResumeContinueWaveBaseTests`:
  - 웹 재개에서 추가 기간, 종료 시각, 본문 없음일 때 넘기는 값.
  - 원래 종료 시점 복구, 그리고 끝난 실행이면 400과 함께 상태가 idle로 돌아가는지.
  - `ExtendFields` 검증, `/continue` 세 가지 경우(400이면 상태를 바꾸지 않음), `resolve_extension_end`.
- Claude 실행: 전체 1004개 통과.
- 브라우저에서 직접 눌러 보지는 않았다(정적 확인과 Node 함수 실행만).

## 의도한 동작
- 사용자 결정(2026-11-20): 7일을 마친 실행을 더 보고 싶어 잇는 경우가 흔하다. 그래서 이어서 실행의 기본은 "추가 기간"이고, 끊긴 실행 복구는 명시할 때만 한다.
- **수정 전 문제:**
  - 종료 시각 도입(`9664102`) 뒤 7일차 24:00에 끝난 실행을 이력에서 재개하면, 원래 종료 시각에 막혀 0 wave로 끝났다.
  - 목표 기간의 의미가 경로마다 달랐다: CLI 재개는 남은 분, 웹 재개는 다시 그만큼, `/continue`는 추가분.
- **설정 화면:** 새 실행의 종료 조건은 하나만 고른다. 두 값을 함께 보내지 않는다.

## 검증 요청
1. 전체 테스트: `<vllm python> -m pytest tests/ -q -p no:cacheprovider`
2. 세 경로(웹 `/resume`, `/continue`, CLI `--resume`)가 같은 연장 의미인지.
   - 특히 `/continue`의 현재 경과(`_current_elapsed_minutes()`, fold 전)와 엔진 baseline(fold 후 `_elapsed_minutes`)이 fixed·variable 모두에서 같은지.
3. `/continue`의 원래 종료 시점을 `_sim["config_json"]`에서 읽는 것이 맞는지. `/load`나 `/resume` 뒤 continue에서 config_json이 그 실행의 설정인지.
4. 오류 경로에서 `_sim["status"]`·`run_sim_id`가 남지 않는지.
   - resume: 낙관적 전환 뒤 400을 내기 전에 되돌린다.
   - continue: 전환 전에 400을 낸다.
5. 프론트(정적 검토, 가능하면 브라우저):
   - 종료 방식 라디오 전환, 옛 시나리오(둘 다 있음)·새 시나리오·불러오기 왕복.
   - `buildSimConfig`에 고른 방식만 실리는지.
   - 시간 개념이 꺼졌을 때의 비활성.
   - 이어서 실행 창의 기본값·검증·취소, "원래 종료 시점까지"가 보이는 조건.
   - `/status`의 `elapsed_minutes`를 못 읽을 때의 처리.
6. 남은 참조: 지운 함수(`renderTargetDuration`, `readEndClock` 등)나 옛 DOM id(`sim-target-duration-hint`, `sim-end-time-hint`)를 쓰는 곳이 남았는지.

## 위험 지점
- CLI `--resume`에 연장 조건이 필수가 됐다. 기존 재개 명령(중단 복구)은 `--to-original-end`를 붙여야 같은 동작이다. 저장소의 스크립트 중 `--resume`을 쓰는 곳은 찾지 못했다.
- `/resume` 본문을 생략하면 이제 max_waves까지 돈다. 프론트는 항상 조건을 보낸다.
- `elapsedToDayClock`은 자정 종료를 "N일차 24:00"으로 표시한다. 엔진의 `time_str`은 "N+1일차 오전 0시"로 표시하므로 표기가 다르다(뜻은 같음).
- 고정 모드의 목표 기간(분)은 기존대로 "도달하는 wave까지" 간다. 고정 모드에서 종료 시각만 "넘지 않음"이다.

## 1차 검증 반영 (2026-11-20)
- **P1:** 연장 조건의 종류를 보존한다(`Extension(target_minutes, end_elapsed)`). 고정 모드에서 추가 기간은 닿는 wave까지, 종료 시각은 넘지 않는다. `to_original_end`는 원래 조건의 종류를 따른다.
- **P2:**
  - `/status`가 실행 스냅샷의 시작 시각과 원래 종료 시점을 준다. 실행 화면의 이어서 실행 창은 이 값만 쓰고, 못 받으면 창을 열지 않는다.
  - `/resume`이 거부될 때 새 `run_sim_id`를 비운다(세 분기).
- **P3:** 종료 도움말을 고쳤다.
- 위 '바꾼 것'의 `resolve_extension_end`·`extend_end_elapsed` 표기는 각각 `resolve_extension`·`extend`(Extension)로 바뀌었다.

## 범위 밖
- 고정 모드에서 목표 기간을 "넘지 않음"으로 통일하는 것.
- 이어서 실행 창에서 max_waves 조정(지금은 설정 화면 값이나 시나리오 값).
