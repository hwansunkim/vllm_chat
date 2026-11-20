# 인수인계: 혼자 있는 방의 `all` 외침 문 너머 전달 · 종료 시각 지정

- 작성: Claude Code
- 작성일: 2026-11-20
- 브랜치: `door-broadcast-end-time` (미커밋 작업 트리)
- 기준 커밋: `ba93897` (master) → 작업 트리
- 관련 결정: `docs/decisions.md` 2026-11-20 두 줄("혼자 있는 방에서 `all`로 한 말은 문 너머로 간다", "종료 시각 지정"), 결정 대기 D2 방향 메모

## 바꾼 것

### 1. `all` 외침의 문 너머 전달
- `ABM/simulation/targets.py` `_resolve_door_targets`: targets에 `all`이 있고 화자 방에 다른 사람이 없으면(`_same_room` 기준), 문으로 바로 붙은 장소(`_door_reachable`)의 깨어 있는 사람(`_agent_unavailable` 아님) 전원을 문 너머 대상에 넣는다. 직접 타깃과 중복되지 않는다.
- 이 함수 하나를 라우팅(`runner._route_door_speech`)과 관계 그래프 edge(`turn.py`)가 함께 쓰므로 두 곳에 같이 반영된다. 프롬프트 계약 문구는 바꾸지 않았다.

### 2. 종료 시각 지정 (목표 기간과 함께 지원)
- `backend/api/simulation/schemas.py` `SimStartConfig`:
  - `sim_end_day`(≥1)와 `sim_end_time`(`HH:MM`, 00:00~24:00) 필드를 추가했다.
  - 둘 중 하나만 있거나 시작 시각보다 앞서면 422를 낸다.
  - `end_elapsed_minutes()`는 `(일차−1)×1440 + 종료 시각 − 시작 시각`을 돌려준다.
- `ABM/simulation/runner.py` `run(end_elapsed_minutes=...)`:
  - 절대 경과분을 남은 분(`end − baseline`)으로 바꿔 `target_minutes`와 비교하고 작은 쪽을 쓴다.
  - 그래서 기존 마감 경로를 그대로 탄다. 시간 점프 클램프 `_target_deadline_elapsed`와 종료 체크가 모두 같다.
  - 이미 지났으면 wave 0개, `end_reason="target_duration"`.
  - 시간 개념이 꺼져 있으면 무시한다.
- 엔진에 넘기는 곳:
  - `ABM/simulation/headless.py`: 웹 시작·CLI 실행과 CLI 재개. 이미 도달한 실행을 재개하면 ValueError.
  - `backend/api/simulation/runtime/resume.py`: 웹 재개.
  - `/continue`(`lifecycle.py`)는 자체 예산(`SimContinueConfig`)을 쓰는 연장이라 종료 시각을 넘기지 않는다.
- `ABM/cli.py`:
  - `--end-at '7일차 24:00'` 옵션을 추가했다. `none`이면 종료 시각을 쓰지 않는다.
  - 재개할 때 이미 도달했으면 ConfigError를 낸다.
  - `--dry-run`에 종료 시각 줄을 출력한다.
- 프론트:
  - `index.html`: "종료 시각" 입력(일차 + `HH:MM`)과 안내 문구를 추가했다.
  - `settings/target-duration.js`: render·read·UI·init 함수를 추가했다.
  - `state.js`: `normalizeEndClock`, `endClockElapsedMinutes`, 기본값.
  - 그 밖에 `config.js`(payload), `scenarios.js`(새 시나리오·불러오기), `settings/page.js`, `sim/index.js`, `simulation.css`.

### 테스트 (`tests/test_regressions.py`)
- `CommunicationChannelTests`:
  - 혼자일 때 `all` 전달: 잠든 사람은 제외, 안 붙은 방은 제외. door_delivery 이벤트와 edge를 확인한다.
  - 동석자가 있을 때 같은 방 한정인지 확인한다.
  - 토글이 꺼졌을 때·외부 공간일 때·대소문자·중복을 확인한다.
- `TargetDurationTests`:
  - variable 모드에서 종료 시각에 정확히 끝나는지(23분).
  - 재개해도 같은 절대 시각에 끝나는지(500→530).
  - 이미 지난 경우 wave가 0개인지.
  - 목표 기간과 종료 시각 중 먼저 오는 쪽에서 끝나는지.
  - 시간 개념이 꺼졌을 때 무시되는지.
  - 스키마의 환산(7일차 24:00, 05:50 시작 → 9730분)과 검증 실패 5종.
  - CLI `--end-at` 파싱.
- Claude 실행: 관련 테스트 85개, 골든·계약·시나리오·CLI 테스트 154개 통과. 전체 스위트는 돌리지 않았다.

## 의도한 동작
- **`all` 외침:** v16 case2 `2177b753` W961~989에서 혼자 안방에 있던 짱구가 `all`로 9번 외쳤지만 아무도 듣지 못했다. 가족은 반응이 없다며 안방에 들어갔고 짱아가 감염됐다(W994). 수정 후에는 거실의 깨어 있는 가족이 `(방문 너머로)`로 듣는다.
- **거실 대화:** 같은 방에 사람이 있을 때 `all`은 예전처럼 같은 방 한정이다. 거실 대화가 안방에 새지 않는다.
- **종료 시각:** v16(05:50 시작)에 `7일차 24:00`을 주면 9730분에서 정확히 끝난다(가변 모드. 고정 모드는 넘지 않는 마지막 wave 경계). 8일차 00:00~05:50 구간은 사용자 결정으로 연구에 필요 없는 구간이다.
- **기존 시나리오:** 종료 시각을 비우면 기존 동작과 같다(필드가 없는 옛 시나리오 포함).

## 검증 요청
1. 전체 테스트: `<vllm python> -m pytest tests/ -q -p no:cacheprovider`
2. `all` 전달이 다른 경로와 어긋나지 않는지:
   - spatial 엿듣기(타깃 방 제3자. 잠든 사람이 엿듣기 보류분으로 받는지)
   - `reached_someone`/`first_resolved` 갱신에 따른 침묵 판정·이동 후 보강 배달
   - `stranger_N` 인지 규칙. 방송은 낯선 이도 듣게 했다. 표시 이름은 `_meeting_label`이 정한다.
3. "혼자" 판정에 `_same_room`을 쓴 것이 맞는지. 같은 방에 잠든 사람만 있으면 혼자가 아니라서 문 너머로 가지 않는다. 의도는 "같은 방에 사람이 있으면 방 한정"이지만 이 경우가 타당한지 의견을 달라.
4. 종료 시각:
   - 웹 시작(`lifecycle` → `headless.run_config`), CLI 재개, 웹 재개 세 경로에서 같은 절대 시각에 끝나는지.
   - `/continue`에 넘기지 않은 판단이 타당한지.
5. 스키마 검증:
   - 저장된 옛 `config_json` 로드가 깨지지 않는지(새 필드 없음 → None).
   - `sim_start_time`이 비정상일 때 `model_validator`에서 예외 메시지가 적절한지.
6. 프론트:
   - `buildSimConfig`가 짝이 안 맞으면 둘 다 null로 보내는지.
   - 시나리오 저장·불러오기를 왕복해도 값이 유지되는지.
   - `test_frontend_payload.py`가 새 필드를 인식하는지.

## 위험 지점
- `all` 전달 범위가 넓어지면서 격리자가 외칠 때마다 거실 가족이 턴을 받는다. wave 구성과 대화량이 달라질 수 있다.
- runner의 `max_waves = 0` 처리: 이미 지난 종료 시각에서 루프 없이 종료 경로로 간다. 종료 이벤트와 `_pending_wave`가 정상인지 확인이 필요하다.
- 기존 `headless` 재개는 `target_duration_minutes`에서 이전 경과를 빼는데(절대처럼 취급), 웹 재개는 그대로 넘긴다(상대). 원래 있던 불일치이고 이번에는 건드리지 않았다.

## 1차 검증 반영 (2026-11-20)
- P1: fixed 모드 종료 시각은 넘지 않는 마지막 wave 경계에서 끝난다(`runner.run` 루프 시작 사전 검사). 목표 기간(분)의 fixed 의미는 그대로다.
- P2: spatial 문 너머 엿듣기에서 `all` 방송이면 수면·개인 용무 중인 사람을 뺀다.
- 회귀 테스트 2개 추가. 관련 테스트 70개 통과(Claude). 세부는 `to_master/2026-11-20_door-broadcast-end-time_review.md` 답변 표.

## 범위 밖
- 검사·확진의 엔진 판정(의사 역할형 에이전트). 사용자 결정으로 방향만 D2에 기록하고 구현하지 않았다.
- 로컬 v16 시나리오 파일(`run/`)에 종료 시각 7일차 24:00 적용(사용자 확인 후).
- 프롬프트 계약에 "혼자일 때 all로 외치면 문 너머로 들린다" 안내 추가(필요하면 별도 결정).
