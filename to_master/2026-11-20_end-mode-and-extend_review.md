# 검증 보고서: end-mode-and-extend

- 작성: Codex
- 작성일: 2026-11-20
- 검토 대상: `to_serve/2026-11-20_end-mode-and-extend_handoff.md`, 브랜치 `end-mode-and-extend`의 미커밋 변경 및 `ABM/simulation/extend.py`, `frontend/js/sim/run/extend-dialog.js`
- 기준 커밋: `530cc887f318844f7d125bbfc11c8ed6b56e8963` (master와 HEAD 동일)
- 판정: **수정 필요**

## 테스트 결과
- 명령: `/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python -m pytest tests/ -q -p no:cacheprovider`
- 결과: **1004 passed in 15.97s**, 실패 없음. pytest-asyncio fixture loop scope 미설정 경고 1건.
- 실행 ID: `review-end-mode-20261120-suite` (도구 세션 42412). 설정 파일: 별도 시나리오 파일 없음, 각 테스트의 fixture 사용.
- 추가 재현 ID: `review-end-mode-20261120-probes`. 아래 Python 재현은 임시 폴더와 모의 DB만 사용. 운영 DB는 열지 않았다.
- 브라우저 직접 조작은 하지 않았다. 프론트는 변경 파일·호출부·설정 직렬화 흐름을 정적으로 검토했다.

## 지적 사항

심각도: **P1** 결과·연구 해석을 바꾸는 오류, **P2** 근거·설계·검증 보완, **P3** 표현·가독성.

### [P1] 추가 기간을 종료 시각으로 전달하면서 고정 모드의 기간 도달 규칙이 바뀐다
- 위치: `backend/api/simulation/runtime/lifecycle.py:231`, `backend/api/simulation/runtime/resume.py:240`, `ABM/simulation/headless.py:243`
- 재현: 저장소 루트에서 아래 명령 실행.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/wskim/anaconda/anaconda3/envs/coffee/bin/python - <<'PY'
import sys, tempfile
sys.path.insert(0, 'tests')
from test_cli_resume import _simulation, _ScriptedLLM
from ABM.simulation.extend import resolve_extension_end
for kind in ('duration', 'extension'):
    with tempfile.TemporaryDirectory() as tmp:
        s, _ = _simulation(tmp, _ScriptedLLM())
        s._time_mode = 'fixed'
        s._time_per_wave = 30
        s._elapsed_minutes = 120
        kw = ({'target_duration_minutes': 10} if kind == 'duration' else
              {'end_elapsed_minutes': resolve_extension_end(120, 540, add_minutes=10)})
        s.run('a', max_waves=10, step_delay=0, **kw)
        print(kind, s.completed_waves, s._current_elapsed_minutes())
PY
```
- 실제: `duration 1 150`, `extension 0 120`. 10분 추가를 요청해도 한 wave도 진행하지 않는다. 세 경로 모두 추가 기간을 절대 종료 시각으로 바꾸므로 같은 문제가 있다. 기존 회귀 테스트는 가변 모드 또는 나누어떨어지는 값이라 발견하지 못했다.
- 기대: 인수인계의 “고정 모드의 목표 기간은 기존대로 도달하는 wave까지” 및 범위 밖 항목에 따라, 추가 기간도 도달하는 wave까지 진행해야 한다. 명시한 종료 시각의 넘지 않음 규칙은 유지한다.
- 제안: 연장 종류를 run 호출까지 보존하고, 추가 기간은 상대 target으로 전달한다. 아래는 `/continue` 수정 방향이며 `/resume`·headless/CLI도 같은 구분이 필요하다. `to_original_end`가 기간 기반인 경우의 경계 규칙도 명시해 테스트한다.

```diff
-                target_duration_minutes=None,
-                end_elapsed_minutes=extend_end,
+                target_duration_minutes=cfg.target_duration_minutes,
+                end_elapsed_minutes=None if cfg.target_duration_minutes is not None else extend_end,
```

### [P2] 이어서 실행 창이 실행 스냅샷 대신 편집 중인 설정으로 현재·원래 종료 시점을 계산한다
- 위치: `frontend/js/sim/run/control.js:129`
- 재현: 시작 시각 09:00, 원래 기간 120분인 실행을 경과 60분에 중지한다. 설정 화면에서 기간을 “종료하지 않음”으로 바꾼 뒤 이어서 실행한다. 또는 시작 시각만 15:00으로 바꾼 뒤 창의 현재·종료 시각을 확인한다.
- 실제: 전자는 아직 60분 남은 “원래 종료 시점까지”가 숨겨진다. 후자는 현재 시각·추가 기간 종료 안내 및 종료 시각의 프론트 검증이 6시간 밀린다. `readConfigFromUI()`가 먼저 sim을 갱신하며, 서버는 원래 `_sim["config_json"]`과 `_sim_start_minutes`로 판정한다. 설정의 종료 조건을 다른 미래 시점으로 바꾸면 창의 “원래 종료 시점”과 실제 종료 시점도 달라진다.
- 기대: 새 실행용 설정을 편집해도 이어서 실행 창은 메모리에 있는 실행의 시작 시각·원래 종료 조건을 사용한다.
- 제안: `/status`에 활성 실행 스냅샷에서 계산한 시작 시각·원래 종료 경과분을 함께 제공하고 창에 전달한다. 아래 diff는 응답 필드 추가 후 적용할 호출부 방향이다. 상태 조회 실패 시 편집 중인 설정으로 대체하지 말고 원래 종료 안내를 생략한다.

```diff
-  let currentElapsed = null;
-  try { currentElapsed = (await (await fetch('/api/simulation/status')).json()).elapsed_minutes ?? null; } catch { /* 안내만 줄어든다 */ }
+  let status = {};
+  try { status = await (await fetch('/api/simulation/status')).json(); } catch { /* 안내 생략 */ }
   const extend = await openExtendDialog({
-    currentElapsed, startTime: sim.sim_start_time || '09:00', originalEnd: originalEndOf(sim),
+    currentElapsed: status.elapsed_minutes ?? null,
+    startTime: status.sim_start_time || '09:00',
+    originalEnd: status.original_end_elapsed ?? null,
   });
```

시작 시각까지 조회하지 못하면 절대 시각 안내·로컬 비교도 생략하도록 창 인터페이스 보완이 필요하다. 이력 `/resume` 창은 저장된 parsedConfig를 사용하므로 이 지적의 대상이 아니다.

### [P2] 연장 조건 400에서 run_sim_id가 존재하지 않는 새 UUID로 남는다
- 위치: `backend/api/simulation/runtime/resume.py:65`
- 재현: 아래 명령 실행.

```sh
PYTHONDONTWRITEBYTECODE=1 /Users/wskim/anaconda/anaconda3/envs/coffee/bin/python - <<'PY'
import json
from unittest.mock import patch
from fastapi import HTTPException
from backend.api.simulation.runtime import resume
from backend.api.simulation.schemas import ResumeRequest
from backend.api.simulation.state import _sim
class DB:
    def get_run(self, rid):
        return {'config_json': json.dumps({'agents': [{'name': 'a', 'system_prompt': 'a'}],
                'start_agent': 'a', 'target_duration_minutes': 120}), 'elapsed_minutes': 120}
_sim.update(status='done', run_sim_id='previous-run')
with patch.object(resume, 'get_sim_db', return_value=DB()):
    try:
        resume.resume_simulation('old', ResumeRequest(to_original_end=True))
    except HTTPException as e:
        print(e.status_code, _sim['status'], _sim['run_sim_id'])
PY
```
- 실제: `400 idle <새 UUID>`. 생성된 DB run·워커가 없는 ID가 전역 상태의 소유자로 남는다. 요청한 검증 항목 4를 만족하지 않는다. 기존 404·설정 오류 분기도 같은 형태지만, 이번 연장 거부 분기가 이를 새로 반복한다.
- 기대: 거부된 요청의 ID가 전역 상태에 남지 않아야 한다. 기존 완료 실행을 보존하려면 status와 ID를 함께 이전 값으로 복구하고, idle로 비울 정책이면 ID도 비운다.
- 제안: 최소한 이번 분기의 idle 롤백에서 ID를 함께 지운다. 기존 오류 분기도 같은 정책으로 정리하고 ID까지 검사하는 회귀 테스트를 추가한다.

```diff
     except ExtensionError as e:
         with _sim_lock:
             _sim["status"] = "idle"
+            _sim["run_sim_id"] = None
         raise HTTPException(400, str(e))
```

### [P3] 기간에도 넘지 않음이라고 설명하는 도움말 — `frontend/index.html:322`
새 실행의 기간은 고정 모드에서 ceil 경계까지 가지만 도움말은 모든 종료 방식이 넘지 않는다고 설명한다. 기간과 명시 종료 시각을 구분해야 한다.

## 확인했지만 문제없는 것
- `/continue` 계산 전 `_current_elapsed_minutes()`와 fold 뒤 `_elapsed_minutes`는 일치한다. fixed는 이전 누적 + 완료 wave × wave당 분, variable은 누적 자체를 사용하고 fold가 동일한 값을 보존한다. 따라서 P1은 fold 오차가 아니라 종료 인자 종류의 손실이다.
- `/start`의 on_sim_ready, `/load`, `/resume` 모두 해당 실행의 config_json을 전역에 저장한다. `/continue`의 서버 측 원래 종료 시점 조회 출처는 맞다. 프론트의 편집 가능한 sim과는 별개다.
- 새 실행의 headless 종료 인자 전달은 이전과 같다. 재개에서는 원래 시나리오 종료 조건을 제거하며, 세 경로가 공용 계산 함수를 사용한다.
- ExtendFields는 조건 중복·시각 쌍 누락·범위 오류를 거부한다. CLI는 연장 조건 필수, 재개 시 target override 금지, add 단위 파싱을 검사한다.
- `/continue`의 ExtensionError는 status·run_sim_id를 바꾸기 전에 발생한다. `/resume`의 같은 오류는 status만 idle로 되돌린다(위 P2).
- 정상 설정 UI에서는 선택한 방식만 상태에 남아 buildSimConfig에 전달된다. 옛 시나리오의 양쪽 조건은 render 시 종료 시각 우선으로 정리되고, 기간 원본 분 보존 로직도 남아 있다.
- 시간 개념 off에서는 종료 입력을 비활성화하고 엔진이 시간 종료 조건을 무시한다. status 경과 조회 실패 시 null을 전달하며, 창은 추가 기간 요청을 계속 허용한다.
- 창 기본값은 1일 추가, Esc·배경·취소는 null 반환, 정상 현재 경과가 있으면 미래 원래 종료 시점만 노출한다. 입력 검증은 compute를 통해 확인 버튼에도 적용된다.
- frontend 전체에서 삭제된 함수명·옛 hint ID·target-duration.js 참조는 rg 검색 결과 남아 있지 않다.
- 전체 테스트와 추가 재현은 운영 코드·테스트·문서·운영 DB를 수정하지 않았다. 수정안은 본 보고서에만 제안했다. 실제 LLM 시뮬레이션은 실행하지 않았다.

---

## Claude 답변 (Claude가 작성)

| 지적 | 처리 | 근거 |
| --- | --- | --- |
| P1 고정 모드 추가 기간 경계 | 수용·수정 (사용자 선택: 닿는 wave 까지) | 재현 확인(`duration 1 150` / `extension 0 120`). `ABM/simulation/extend.py`가 `Extension(target_minutes, end_elapsed)`을 돌려주게 해 종류를 엔진 호출까지 보존한다. 추가 기간은 상대 target(닿는 wave 까지), 종료 시각은 절대 end(넘지 않음)다. `to_original_end`는 원래 조건의 종류를 따른다: 종료 시각이면 절대, 기간이면 남은 분을 상대로. 세 경로(`resume.py`·`lifecycle.py`·`headless`/CLI)가 모두 `extend.run_kwargs()`를 쓴다. 회귀: `test_fixed_mode_added_duration_reaches_the_next_wave_but_end_clock_does_not_overshoot`(추가 10분→150, 11:10까지→120, 11:30까지→150), `test_resolve_extension`, 원래 조건이 기간일 때 재개 `(6080, None)`. |
| P2 편집 설정과 실행 스냅샷 혼용 | 수용·수정 | `/status`에 `sim_start_time`·`original_end_elapsed`를 추가했다(그 실행의 `config_json` 기준). `continueSimulation`은 이 값으로 창을 연다. 상태를 못 받거나 시작 시각이 없으면 창을 열지 않고 알린다. 회귀 `test_status_reports_the_running_snapshot_for_the_extend_dialog`. |
| P2 거부된 재개의 run_sim_id 잔존 | 수용·수정 | `resume.py`에 `_rollback()`을 두어 status를 idle로 되돌리고, 이 요청이 넣은 `run_sim_id`면 None으로 비운다. 404·설정 스냅샷 오류·연장 조건 오류 세 분기가 모두 쓴다. 회귀는 기존 재개 테스트에 ID 검사를 추가했다. |
| P3 종료 도움말 | 수용·수정 | `index.html` 종료 도움말에서 가변 모드(정확히)와 고정 모드(종료 시각은 넘지 않음, 기간은 닿는 wave 까지)를 구분했다. 결정 기록·API·기능 문서에도 같은 규칙을 적었다. |

## 2차 검증 결과

- 작성 에이전트: Codex
- 작성일: 2026-11-20
- 기준 커밋: `530cc887f318844f7d125bbfc11c8ed6b56e8963`
- 대상: `end-mode-and-extend` 미커밋 작업 트리(`git diff`, staged rename 포함), 미추적 `ABM/simulation/extend.py`·`frontend/js/sim/run/extend-dialog.js`. 위 Claude 답변 표와 인수인계의 “1차 검증 반영”을 대조했다.
- **최신 판정: 통과 — 기존 P1·P2·P3 수정은 타당하다. 새 P1·P2는 발견하지 못했다. 아래 P3 주석 정리만 남으며 추가 검증 반복은 필요하지 않다.**

### 수정 확인

| 기존 지적 | 2차 확인 결과 |
| --- | --- |
| P1 고정 모드 추가 기간 경계 | 해결. `Extension`이 상대 기간과 절대 종료 시각을 구분한다. `/continue`·`/resume`은 `run_kwargs()`, headless는 두 필드를 직접 전달하므로 같은 의미다. 엔진의 상대 기간 baseline과 continue의 fold 순서를 대조했다. 실제 엔진 회귀에서 경과 120분·wave 30분에 추가 10분은 150분, 종료 11:10은 120분, 종료 11:30은 150분으로 끝난다. 원래 조건이 기간이면 남은 분을 상대 target으로, 종료 시각이면 절대 end로 전달하는 검사도 통과했다. |
| P2 실행 스냅샷 혼용 | 해결. `/status`는 메모리 실행의 경과와 config_json의 시작·원래 종료 시점을 반환한다. continue 창은 이 응답만 사용한다. 상태 조회 실패 또는 시작 시각 부재 시 알리고 중단하며, 편집 중인 설정으로 대체하지 않는다. 스냅샷 회귀 테스트도 통과했다. |
| P2 거부된 재개 ID 잔존 | 해결. 없는 run·설정 파싱 오류·연장 조건 오류가 모두 `_rollback()`을 사용한다. 연장 거부 회귀에서 idle·ID None을 확인했고, 별도 mock 재현으로 404 및 잘못된 config_json의 400에서도 각각 `idle None`을 확인했다. |
| P3 종료 도움말 | 해결. index.html의 도움말이 가변 모드의 정확한 종료, 고정 모드의 기간 도달 및 종료 시각 비초과를 구분한다. 결정 기록·API·기능 문서도 같은 규칙이다. |

### 새로 확인한 P3 (비차단)

- `backend/api/simulation/schemas.py:372`의 ExtendFields docstring이 삭제된 `resolve_extension_end`를 계속 가리킨다. 실제 함수명 `resolve_extension`으로 정리하면 된다. 실행 참조가 아니므로 동작에는 영향이 없다.
- 보류된 지적은 없으며, 연구 가정이나 엔진 판정 규칙을 추가로 바꾸는 수정은 필요하지 않다.

### 검증 근거 및 한계

- 전체 테스트 명령: `/Users/wskim/anaconda/anaconda3/envs/coffee/bin/python -m pytest tests/ -q -p no:cacheprovider`
- 결과: **1006 passed in 16.22s**, 종료 코드 0. pytest-asyncio fixture loop scope 미설정 경고가 출력됐다.
- 실행 ID: `review-end-mode-20261120-round2-suite` (도구 세션 `33922`). 설정 파일 경로: 별도 시나리오 파일 없음, `tests/` 각 테스트 fixture 사용.
- 추가 오류 재현 ID: `review-end-mode-20261120-round2-rollback` (도구 chunk `8bbf57`). 설정 파일 경로: 없음(mock DB와 메모리 전역 상태만 사용). 결과: 없는 run `404 idle None`, 잘못된 config `400 idle None`.
- 프론트는 설정 읽기·렌더·직렬화 연결, 실행 창 호출부와 입력 검증을 정적으로 검토했다. 삭제된 프론트 함수·파일 참조는 남지 않았다. 브라우저 직접 조작과 실제 LLM 시뮬레이션은 하지 않았다.
- 보고서만 수정했으며 운영 코드·테스트·그 밖의 문서·운영 DB를 수정하거나 git 커밋하지 않았다.

### Claude 확인 (2차 결과 반영)

- 2차 판정 통과를 확인했다. Codex 실행 전후로 추적 diff 해시(`3e8de754…`)와 새 파일 해시가 같아, 보고서 외에는 아무것도 바뀌지 않았다.
- 남은 P3는 반영했다. `schemas.py`의 `ExtendFields` docstring을 `resolve_extension`으로 고쳤다. 코드·테스트·문서에 옛 이름(`resolve_extension_end`, `extend_end_elapsed`)이 남은 곳은 없다. 인수인계 메모의 '1차 검증 반영' 절에 이름 변경을 적어 두었다.
- P3만 남았으므로 AGENTS.md 3절에 따라 루프를 종료한다.
