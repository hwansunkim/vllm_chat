# 인수인계: 문 너머 대화 지시문 보강 (`all` 범위 · 물건은 말로 알리기)

- 작성: Claude Code
- 작성일: 2026-11-30
- 브랜치: `door-speech-prompt-hints` (`40727db` feat, `87a174d` docs). 검증 전에 master에 병합됨(`c4c5ae9`, 2026-12-02 사용자 지시) — 사후 검증.
- 기준 커밋: `8393c60` (master) → `87a174d`. 검토 범위: `git diff 8393c60...door-speech-prompt-hints`
- 적용 후 실행(참고): case1 `run/case1_v16_감염병O_2026-10-30_1601/ff611593-…`, `1e8f42d6-…`(2일). 적용 전 비교: `800eed05-…`
- 관련 결정: `docs/decisions.md` 2026-11-30 "문 너머 대화 지시문 보강"
- 계기: `to_master/2026-11-20_v16_batch_20261120_claude_review.md` F1·F2 (사용자가 지시문 방향 결정. F3 지도는 사용자가 직접 수정)

## 바꾼 것
- **`ABM/prompt_contract.py`** (토글 `talk_through_doors` on + 구역 있음일 때만 붙는 문장)
  - `_MAP_RULE_PRESENCE_DOOR`: `target "all"은 이 자리에 다른 사람이 있으면 이 자리에만 들리고, 혼자 있을 때만 문 너머 사람에게도 들립니다.` 추가.
  - `_MAP_RULE_ZONE_DOOR`: `그래서 문 앞에 물건을 두는 등 상대가 알아야 할 일은 말로 알려야 합니다.` 추가.
- **`ABM/simulation/location.py`** [현재 상황]의 `[같은 구역(...)의 다른 곳]` 블록, 문 너머 사람이 있을 때(`any_door`):
  - 엔진 판정과 같은 `_same_room(agent_key, k)` 기준으로 같은 자리에 누가 있으면 `※ 이 자리에 다른 사람이 있어 target "all"로 한 말은 이 자리에만 들립니다. 문 너머 사람에게 할 말이면 그 ID를 target 에 함께 넣으세요.`, 혼자면 `※ 지금 이 자리에 혼자라 target "all"로 한 말은 문 너머 사람에게도 들립니다.`
  - `※ 문 너머에서는 행동이 보이지 않습니다. 문 앞에 물건을 두는 등 상대가 알아야 할 일은 content 에 말로 알리세요.`
- 엔진 전달 규칙(`targets.py` `_resolve_door_targets`)은 바꾸지 않았다.
- 문서: `docs/decisions.md` 한 줄, `docs/simulation-features.md` 문 너머 대화 "인지·계약" 단락.

## 테스트
- `CommunicationChannelTests`
  - 기존 `test_situation_context_lists_door_reachable_people_with_target_id`: 혼자일 때 "문 너머 사람에게도 들립니다"와 물건 안내 문장을 확인.
  - 새 `test_situation_all_hint_follows_engine_same_room_rule`: 같은 자리에 사람이 있을 때 "이 자리에만" 안내가 나오고, 그때 엔진도 `all`을 문 너머(c)로 보내지 않으며 직접 타깃은 보낸다.
  - `test_toggles_off_change_no_contract_and_on_adds_text_preview_parity`: on 계약에 두 문장, off 계약에는 "문 너머" 없음(기존), 미리보기와 주입 계약 일치(기존).
- Claude 실행: `-k "CommunicationChannelTests or contract or Contract"` 82개, `-k "prompt or contract or situation or door"` 100개 통과. 전체 스위트는 실행하지 않았다.

## 의도한 동작
- 토글 off 시나리오와 구역 없는 시나리오는 계약·상황 문구가 글자 단위로 이전과 같다.
- 안내 문구가 그 턴의 실제 전달 결과와 어긋나지 않는다(같은 `_same_room` 판정).

## 검증 요청
1. 전체 테스트.
2. [현재 상황]의 `_same_room` 판정과 `_resolve_door_targets`의 판정이 모든 경우에 같은지(이동 중·잠든 사람·위치 미설정 레거시·외부 공간). 특히 `[이 자리의 사람들]` 목록에는 없지만 `_same_room`은 참인 경우(잠든 사람 등)에 안내가 "이 자리에만"이 되는 것이 엔진과 맞는지.
3. 계약 프리즈·`verify_contract` 필수 토큰·골든 비교에 영향이 없는지.
4. 문구가 "LLM은 감염 상태를 보지 않는다" 원칙이나 지각 규칙과 충돌하지 않는지.

## 위험 지점
- 같은 자리에 잠든 사람만 있어도 "이 자리에만" 안내가 나온다. 엔진도 그 경우 `all`을 문 너머로 보내지 않으므로 안내는 사실과 맞다. (정정 2026-12-03: 잠든 동석자도 [이 자리의 사람들]에 표시된다 — Codex 확인. "비어 보일 수 있다"는 틀린 추정이었다.)
- 대화 양상이 이전 v16 실행과 달라질 수 있다(비교 시 고려, 결정 기록에 적음).

## 범위 밖
- F3 지도(사용자 수정), F5 종료 기준 표기, F6·F7.

## 1차 검증 반영 (2026-12-03, 브랜치 `door-all-hint-r2`)
- P2: 혼자여도 문 너머 사람이 자거나 용무 중이면 `all` 방송에서 빠지는데(`targets.py` `_agent_unavailable`) 안내는 "들립니다"라고 약속했다.
  - 지도 계약: `혼자일 때는 문 너머까지 들릴 수 있습니다. 이름을 불러 특정인에게 하는 말이면 그 ID를 target 에 넣으세요.`
  - [현재 상황] 혼자일 때: `※ 지금 이 자리에 혼자라 target "all"로 외치면 문 너머까지 들릴 수 있습니다. 특정인에게 할 말이면 그 ID를 target 에 넣으세요.`
  - 문구는 문 너머 사람의 상태와 상관없이 같다(수면 여부를 알리지 않는다). 엔진 전달 규칙은 그대로다.
- 새 테스트 `test_alone_all_hint_does_not_promise_delivery_to_sleeping_neighbor`: 상대가 잘 때 새 안내, 깨어 있을 때와 안내 동일, `all` 미전달, ID 지목 전달.
- 기존 테스트 2개의 문구 기대값, `docs/simulation-features.md`, `docs/decisions.md` 2026-12-03 줄.
- Claude 실행: 전체 1009개 통과.
