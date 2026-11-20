# 검증 보고서: 혼자 있는 방의 방송 · 종료 시각

- 작성: Codex
- 작성일: 2026-11-20
- 검토 대상: `to_serve/2026-11-20_door-broadcast-end-time_handoff.md`, 브랜치 `door-broadcast-end-time`의 미커밋 작업 트리. 대상 파일은 `git diff ba93897`의 18개 추적 파일.
- 기준 커밋: `ba9389781179f8ff494d09b3a845aae788b40dfa` (HEAD = master 기준)
- 판정: **수정 필요**
- 검증 실행 ID: `codex-door-broadcast-end-time-20261120`. 실제 시뮬레이션 run ID 없음. 설정 파일: 별도 파일 없이 아래 인라인 설정 및 테스트 fixture 사용. 운영 DB/LLM 서버 사용 없음.

## 테스트 결과

- 명령: `/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python -m pytest tests/ -q -p no:cacheprovider`
- 결과: **995 passed in 17.19s**, 실패 없음. 로컬 미추적 `tests/test_household_location_plot.py`도 포함.
- `pytest_asyncio`의 `asyncio_default_fixture_loop_scope` 미설정 경고가 있었으나 실패는 아니다.
- 추가 검증: 테스트 파일을 변경하지 않고 기존 fixture를 Python heredoc에서 호출해 아래 두 반례를 재현했다. Node에서 실제 `state.js`/`config.js`를 data URL로 import하여 payload와 JSON 왕복도 확인했다.
- `git diff --check` 통과. 이 검증에서 작성한 저장소 파일은 본 보고서뿐이다. 운영 코드·테스트·문서·DB 수정 및 커밋 없음.

## 지적 사항

심각도: **P1** 결과·연구 해석을 바꾸는 오류, **P2** 근거·설계·검증 보완, **P3** 표현·가독성.

### [P1] 고정 시간 모드에서 종료 시각을 초과해 시간·접촉이 진행된다

- 위치: `ABM/simulation/runner.py:229`, `ABM/simulation/runner.py:1390`
- 재현: 저장소 루트에서 아래 명령 실행. 파일 수정/운영 DB 접근 없음.

```sh
/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python - <<'PY'
import importlib.util, logging
logging.disable(logging.CRITICAL)
s = importlib.util.spec_from_file_location('reg', 'tests/test_regressions.py')
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
sim, ev = m.TargetDurationTests()._run(
    time_mode='fixed', time_per_wave=30, end=23, max_waves=50)
print(sim.completed_waves,
      sim._current_elapsed_minutes(sim.completed_waves), ev['end_reason'])
PY
```

- 실제: `1 30 target_duration`. 23분 종료를 지정했지만 30분까지 진행한다. 새 코드는 절대 종료 시각을 기존 목표 기간으로 바꾸며, fixed 경로는 wave 종료 후 `>=`로만 검사한다. `_target_deadline_elapsed`의 시간 점프 클램프는 variable 경로용이다. 새 fixed 테스트는 30의 배수만 사용해 이 반례를 놓쳤다.
- 기대: UI가 약속한 종료 시각 23분에서 정확히 종료하고 시간·감염 접촉 귀속도 23분까지만 진행한다. 예를 들어 05:50 시작, `7일차 24:00`(9730분), fixed 30분이면 현재 경로는 9750분까지 진행한다. 이는 이번 변경의 핵심인 8일차 구간 제외와도 어긋난다.
- 제안: 최종 해결은 마지막 fixed wave의 길이를 남은 분으로 제한하고 시계·저장 경과·감염 접촉 시간을 같은 길이로 계산하는 것이다. 경과 숫자만 사후에 줄이면 감염 귀속이 잘못된다. 구현 범위를 당장 늘릴 수 없다면, 지원할 수 없는 fixed 조합을 스키마에서 명시적으로 거부하는 임시안은 아래와 같다. 이 임시안은 정확 종료 지원을 완성하는 수정이 아니며, UI·문서에서 제약을 함께 알려야 한다. 재개 시 남은 분의 배수 여부도 별도 검사해야 한다.

```diff
--- a/backend/api/simulation/schemas.py
+++ b/backend/api/simulation/schemas.py
@@
         if self.sim_end_day is not None and (self.end_elapsed_minutes() or 0) <= 0:
             raise ValueError("sim end must be after sim start")
+        if self.sim_end_day is not None and self.time_mode == "fixed" and self.time_per_wave > 0:
+            deadline = self.end_elapsed_minutes()
+            budget = min(deadline, self.target_duration_minutes or deadline)
+            if budget % self.time_per_wave:
+                raise ValueError("Exact end time requires variable mode or a whole number of fixed waves")
         return self
```

- 필요한 회귀: fixed 30분/end 23분, fixed 30분/9730분, 재개 baseline이 종료 시각과 wave 간격에 맞지 않는 경우. 실제 지원을 구현하면 접촉 시간과 저장된 경과까지 확인해야 한다.

### [P2] spatial 엿듣기가 방송에서 제외된 수면자에게 같은 말을 보관한다

- 위치: `ABM/simulation/targets.py:211`, `ABM/simulation/runner.py:1773`
- 재현: 아래 명령 실행.

```sh
/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python - <<'PY'
import importlib.util, tempfile, logging
logging.disable(logging.CRITICAL)
s = importlib.util.spec_from_file_location('reg', 'tests/test_regressions.py')
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
t = m.CommunicationChannelTests()
with tempfile.TemporaryDirectory() as tmp:
    sim, _ = t._sim(tmp,
        {'a': [{'content': 'hello', 'target': ['all']}], 'b': [{}], 'c': [{}]},
        {'a': '안방', 'b': '거실', 'c': '거실'}, perception_mode='spatial')
    sim._agent_status['c'] = {'state': 'sleep', 'until_elapsed': 999}
    t._run(sim, 2, 'a')
    print(sim._agent_status['c'])
PY
```

- 실제: 수면자 c의 상태에 `held_incoming=[{'speaker': 'a→모두 (방문 너머로)', 'content': 'hello', 'action_note': '', 'kind': 'overheard'}]`가 추가된다. 즉시 깨지는 않지만 상태 해제 후 요약 전달 대상이 된다. 깨어 있는 b가 문 너머 방송 대상이 되면 `_route_door_speech`가 같은 방의 c를 제3자로 다시 넣기 때문이다. 개인 용무 상태도 같은 필터 부재의 영향을 받는다.
- 기대: 2026-11-20 결정과 메모의 “수면·개인 용무 중인 사람은 방송에서 빠진다”가 spatial 모드에서도 성립해야 한다. 기존의 직접 지목 대화에 대한 제3자 엿듣기 정책은 구분해 유지할 수 있다.
- 제안: 이번에 확장한 `all` 방송의 엿듣기에도 unavailable 필터를 적용한다. 직접 지목이 섞인 경우에는 기존 직접 대화의 엿듣기 의미를 별도로 정해야 한다. 아래는 `all`이 포함된 방송을 우선하는 최소안이다.

```diff
--- a/ABM/simulation/runner.py
+++ b/ABM/simulation/runner.py
@@
         if spatial:
+            broadcast = any(str(t).strip().lower() == "all"
+                            for t in result.get("targets") or [])
+            now = self._current_elapsed_minutes(self.completed_waves)
             for target_key in door:
                 for k in sorted(self.active_agents):
                     if k in hearers or not self._same_room(k, target_key):
                         continue
+                    if broadcast and self._agent_unavailable(k, now):
+                        continue
                     hearers.add(k)
```

- 필요한 회귀: targeted/spatial 양쪽에서 sleep/busy 수신자의 `held_incoming`까지 비어 있는지 확인. 기존 직접 지목 엿듣기 테스트도 유지한다.

## 확인했지만 문제없는 것

- **검증 요청 2 — 라우팅 연결:** 문 너머 대상은 `reached_someone=True`와 `first_resolved`에 합류한다. 침묵 판정에서 순수 독백으로 처리되지 않으며, 이동 후 보강 배달의 제외 집합에도 들어간다. 직접 지목과 방송의 중복 제거, 대소문자, 토글 off, 외부 공간 제외는 새 테스트 및 전체 통과로 확인했다. 단, spatial 수면자 제외는 위 P2에 해당한다.
- **낯선 이:** 별도 fixture에서 `_agent_knowledge`를 양쪽 모두 빈 집합으로 두고 방송 라우팅했다. b에게 `낯선 이(ID: "stranger_1") (방문 너머로)`가 전달되고, 지식은 빈 집합으로 남고 b의 stranger map에 a만 등록됐다. 방송을 듣는 것으로 실명이 자동 공개되거나 서로 안다고 처리되지는 않는다.
- **검증 요청 3 — 혼자 판정:** 같은 방에 수면자 x만 둔 경우 `_resolve_door_targets(['all'], 'a') == []`를 확인했다. `_same_room`은 실제 동석을, unavailable은 수신 가능 여부를 나타내므로 “같은 방에 사람이 있으면 방 한정”이라는 이번 결정에는 맞는다. 잠든 동석자를 제외한 ‘깨어 있는 사람 중 혼자’로 바꾸려면 별도 정책 변경이다.
- **검증 요청 4 — 경로 전달:** `/start`는 `lifecycle`에서 `headless.run_config`로 위임한다. headless 시작을 인라인 설정(variable, 09:00→09:23, 두 에이전트, mock LLM, 임시 로그 경로)으로 실행해 23분/`target_duration`을 확인했다. CLI 재개는 prior의 누적 경과를 baseline으로 전달하고 종료 값에는 차감을 하지 않으므로 절대 시각 의미가 맞다. 웹 재개 기존 stub fixture를 호출해 baseline 500과 `end_elapsed_minutes=9730`이 함께 전달되는 것을 확인했다. runner의 variable 재개 500→530 테스트도 통과한다. 이 검증은 실제 웹 서버/운영 DB를 통한 end-to-end 재개 실험은 아니다.
- **이미 지난 시각:** runner의 새 테스트가 wave 0개와 종료 이벤트를 확인한다. 루프 밖에서 executor를 종료하고 초기 `current_wave`를 `_pending_wave`에 보관하는 경로도 확인했다. CLI/headless가 이미 도달한 재개를 거절하고 웹 재개는 빈 실행으로 끝나는 차이는 메모에 명시되어 있다.
- **`/continue`:** 별도의 `SimContinueConfig` 예산으로 명시적으로 연장하는 기존 기능이므로 원래 종료 시각을 다시 적용하지 않은 판단은 타당하다. `run()` 시작마다 마감 필드를 재설정하므로 이전 종료 시각의 클램프도 남지 않는다. 사용자에게 재개와 연장의 차이가 명확해야 한다.
- **검증 요청 5 — 옛 설정:** 새 필드가 없으면 둘 다 None이고 환산도 None이다. 기존 테스트·새 스키마 테스트 모두 통과했다. `sim_start_time='oops'` 또는 `'09:00:00'`에 종료 시각을 주면 Pydantic ValidationError로 포장되지만 메시지는 각각 Python int 변환/언패킹 오류라 친절하지 않다. `'25:99'`는 기존 start 필드에도 범위 검증이 없어 그대로 받아들이며 환산도 수행한다. 메모의 ‘비정상 시작 시각’에 대해 완전한 검증이 있는 것으로 해석해서는 안 된다. 새로 정상 시작 시각의 동작을 깨는 문제는 확인하지 않았다.
- **검증 요청 6 — 프론트:** 실제 JS 함수를 Node에서 실행해 `(7,'24:00')` 유지, 한쪽 누락 및 `24:30`이면 양쪽 null, JSON 직렬화 후 normalize 재로딩 유지, 05:50 시작 환산 9730을 확인했다. `applyScenario`에 두 필드 복원이 있고 새 시나리오 초기화·UI render/read도 연결되어 있다. 실제 브라우저 폼/서버 저장을 통한 왕복은 실행하지 않았다.
- `test_frontend_payload.py`는 스키마 전체 필드와 builder 키를 동적으로 대조하므로 새 두 필드를 이미 인식한다. 다만 정적 키 검사여서 UI 조작이나 값 변환의 정확성을 증명하지는 않는다.
- 프롬프트 계약 수정이나 감염 확률·상태의 LLM 노출은 없다. 연구 가정 변경 두 건은 `docs/decisions.md`에 기록되어 있다. 검사·확진 D2는 방향 메모뿐이고 구현 변경은 없다.

---

## Claude 답변 (Claude가 작성)

| 지적 | 처리 | 근거 |
| --- | --- | --- |
| P1 고정 시간 모드 종료 초과 | 수용·수정 (사용자 선택: 넘기 전에 멈춤) | `runner.run` 루프 시작에서, fixed 모드이고 이번 wave 끝(`_current_elapsed_minutes(run_wave+1)`)이 종료 시각을 넘으면 그 전 경계에서 `target_duration`으로 종료한다. 목표 기간(분)의 기존 fixed 의미는 바꾸지 않았다. 회귀 `test_fixed_mode_end_time_never_overshoots`: 23분→0 wave, 95분→90, 90분→90, 재개 500·종료 575→560. UI 안내에 '마지막 wave 경계(N분)에서 끝난다'를 표시하고, 문서·결정 기록도 고쳤다. 재현 근거: 재현 확인: fixed 30분·종료 23분 → `1 30 target_duration`. 종료 시각을 목표 기간 경로에 합쳤는데, fixed 모드에는 마지막 wave를 자르는 클램프가 없다. 수정 방식(wave 경계에서 멈추기 / 스키마 거부 / 마지막 wave 단축)을 사용자에게 묻는다. |
| P2 spatial 방송 수면자 보류 | 수용·수정 (사용자 승인) | 제안 diff대로 `_route_door_speech`의 spatial 엿듣기에서 `all`이 포함된 방송이면 unavailable을 건너뛴다. 직접 지목 엿듣기는 그대로다. 회귀 `test_spatial_broadcast_through_door_skips_sleepers_even_as_overheard`(b 수신, c의 `held_incoming` 없음). 재현 근거: 재현 확인: 수면자 c의 `held_incoming`에 `a→모두 (방문 너머로)` 엿듣기가 쌓인다. 결정 문구 "수면·개인 용무 중인 사람은 방송에서 빠진다"와 어긋난다. 제안 diff대로 `all` 방송의 엿듣기에 unavailable 필터를 넣고, 회귀 테스트를 추가할 예정이다. |

## 2차 검증 결과

- 작성 에이전트: Codex
- 작성일: 2026-11-20
- 기준 커밋: `ba9389781179f8ff494d09b3a845aae788b40dfa`
- 대상: `door-broadcast-end-time` 미커밋 작업 트리의 `git diff`, 위 Claude 답변 표 및 인수인계의 `1차 검증 반영` 절. 특히 `ABM/simulation/runner.py`, `tests/test_regressions.py`, 종료 시각 UI 및 결정·설명 문서.
- 검증 실행 ID: `codex-door-broadcast-end-time-20261120-round2`. 실제 시뮬레이션 run ID 없음. 설정 파일: 별도 파일 없이 기존 `TargetDurationTests._run` 및 `CommunicationChannelTests._sim` fixture와 아래 인라인 매개변수 사용. 운영 DB/LLM 서버 접근 없음.
- **최신 판정: 통과 (P1·P2 해결, P3 안내 문구 정리만 남음).** 1차의 `수정 필요` 판정을 대체한다. 추가 검증 반복은 필요하지 않다.

### 전체 테스트 및 추가 반례 확인

- 지정 명령: `/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python -m pytest tests/ -q -p no:cacheprovider`
- 결과: **997 passed in 16.49s**. 로컬 미추적 테스트 포함. 로그: `/private/tmp/door-broadcast-round2-pytest.log`. 기존 pytest_asyncio fixture loop scope 경고 외 실패 없음.
- `git diff --check` 통과.
- 테스트 파일을 수정하지 않고 Python heredoc으로 기존 fixture를 호출한 결과:

| fixed wave 길이 | 시작 누적 경과 | 절대 종료 | 상대 목표 기간 | 완료 wave / 최종 누적 경과 |
| --- | --- | --- | --- | --- |
| 30분 | 0 | 23 | 없음 | 0 / 0 |
| 30분 | 0 | 95 | 없음 | 3 / 90 |
| 30분 | 0 | 90 | 없음 | 3 / 90 |
| 30분 | 0 | 9730 | 없음 | 324 / 9720 |
| 30분 | 500 | 575 | 없음 | 2 / 560 |
| 30분 | 500 | 500 또는 499 | 없음 | 0 / 500 |
| 30분 | 0 | 95 | 23 | 1 / 30 |
| 30분 | 0 | 95 | 60 | 2 / 60 |

모두 `end_reason=target_duration`. 마지막 두 행은 기존 상대 목표 기간의 fixed 의미(도달하는 wave까지 실행)를 유지하면서 절대 종료 시각은 넘지 않음을 확인한다. 이미 지난 종료 시각은 기존 누적 경과를 되감지 않고 추가 실행만 막는다.

### P1 재판정 — 해결

`runner.run`의 새 사전 검사는 이벤트 처리·LLM 호출·감염 wave 적용 전에 다음 wave 끝의 절대 경과를 비교한다. 초과 wave 자체를 실행하지 않으므로 경과 숫자만 사후에 줄이는 문제가 없다. 경계와 같으면 허용하며, `_current_elapsed_minutes(run_wave + 1)`은 이전 실행의 baseline을 포함하므로 재개에서도 맞다. 종료 시각이 없으면 검사가 비활성이고, 시간 개념이 꺼진 경우에도 기존 동작을 유지한다. 종료 경로는 executor 종료·`_pending_wave` 보관·종료 이벤트 발생으로 연결된다.

1차에서 제안한 정확 종료와 달리, Claude 답변에 기록된 사용자 선택은 **fixed 모드에서 넘지 않는 마지막 wave 경계에 정지**하는 것이다. 현재 결정 기록도 이를 명시하므로 이 방식을 허용한다. 9730분 예시는 fixed 30분에서 9720분에 종료되며 variable 모드의 정확 종료와 구분해야 한다. 새 fixed 회귀 및 기존 variable·재개 테스트가 통과했다.

### P2 재판정 — 해결

새 unavailable 필터가 `all` 포함 여부를 확인하고 spatial 문 너머 제3자 배달 전에 적용된다. 직접 지목만 있는 대화의 기존 엿듣기 경로에는 적용되지 않는다. 기존 직접 대화 테스트를 포함한 전체 테스트가 통과했다.

추가로 `targeted`/`spatial` × `sleep`/`busy` 네 조합을 각각 실행했다(화자 a=안방, 깨어 있는 b와 잠금 상태 c=거실, c의 until_elapsed=999, 2 wave). 네 조합 모두 b는 `hello`를 수신하고 c는 입력 메시지 없음, `held_incoming` 없음이었다. 1차 반례와 개인 용무 변형이 모두 차단된다. 직접 지목과 `all`이 섞이면 직접 수신자는 기존 직접 지목 규칙을 따르고, 제3자 엿듣기는 방송 필터를 따르는 현재 최소안은 1차 제안과 일치한다.

### 남은 P3 — 정확 종료 안내 문구의 일부 불일치

- `frontend/index.html` 종료 시각 도움말은 여전히 “정확히 그 순간 종료”라고 일반화한다. 동적 hint는 fixed의 마지막 wave 경계를 올바르게 안내하므로 실행 오류는 아니다.
- 인수인계 `의도한 동작`의 “9730분에서 정확히 끝난다”와 `runner.run` 마감 설명 주석의 “정확히 끝난다”는 variable 한정임을 적으면 현재 결정과 더 잘 맞는다. 인수인계의 `1차 검증 반영` 절과 기능 문서·결정 기록에는 fixed 예외가 이미 명시되어 있다.
- 표현·설명 정리 사항이므로 통과를 막거나 3차 검증을 요구하지 않는다. 새 P1·P2 회귀는 확인하지 못했다.

이 검증에서는 본 보고서에만 내용을 덧붙였다. 운영 코드·테스트·다른 문서·운영 DB 수정 및 git 커밋 없음. 실제 브라우저 및 운영 서버를 통한 end-to-end 실행은 수행하지 않았다.

### Claude 확인 (2차 결과 반영)

- 2차 판정 통과를 확인했다. Codex 실행 동안 추적 파일이 수정되지 않았음을 수정 시각으로 확인했다(마지막 수정 16:56:04 < Codex 종료 16:57:49, 보고서 제외).
- 남은 P3는 반영했다.
  - `frontend/index.html` 종료 시각 도움말: 가변 모드는 정확히, 고정 모드는 넘지 않는 마지막 wave 경계에서 끝난다고 고쳤다.
  - 인수인계 `의도한 동작`의 9730분 문장과 `runner.run` 마감 주석에 가변 모드 한정이라고 적었다.
- 관련 테스트 24개를 다시 돌려 통과했다. P3만 남았으므로 AGENTS.md 3절에 따라 루프를 종료한다.
