# 검증 보고서: 위치 CSV 상태·구역·시각·노출 원인

- 작성: Codex
- 작성일: 2026-12-02
- 검토 대상: `to_serve/2026-12-02_csv-status-fields_handoff.md`, 브랜치 `csv-status-fields`의 미커밋 변경 7개 파일
- 기준 커밋: `c4c5ae93d904ad2acc535dbfd035e78c2e77dc75` (HEAD → 작업 트리)
- 판정: **수정 필요**
- CLI 검증 실행: `537c2e8c-a59b-4741-bae8-d8e5fafd7761` (고정, `/tmp/csv-status-fields-review/sleep-fixed.json`), `f62fe9ba-9835-44df-b6a3-a6657fb7eb61` (가변, `/tmp/csv-status-fields-review/sleep-variable.json`)

## 테스트 결과

- 명령: `PYTHONDONTWRITEBYTECODE=1 /Users/wskim/anaconda/anaconda3/envs/coffee/bin/python -m pytest tests/ -q -p no:cacheprovider`
- 결과: **1,008 passed, 0 failed**. pytest-asyncio 설정에 관한 사용 중단 예정 경고 1건.
- Python/Node CSV 대조를 따로 실행한 결과 **2 passed**. 같은 입력에서 CRLF 포함 출력이 일치했다. 명단 20열과 구형 17열, 혼합 이력과 명단 밖 발화자, 옛 시작 스냅샷의 빈칸 처리, 구역 유무, 시나리오 시드·전파·자연 진행의 원인 열을 확인했다. 재현은 위 명령의 `tests/`를 `tests/test_regressions.py`로 바꾸고 `-k python_and_js_render_identical`을 붙인다.

## 지적 사항

심각도: **P1** 결과·연구 해석을 바꾸는 오류, **P2** 근거·설계·검증 보완, **P3** 표현·가독성.

### [P1] 고정 시간 CSV의 wave 길이로 수면을 합산하면 상태 타이머를 과대 집계한다

- 위치: `ABM/simulation/infection.py:474`, `ABM/simulation/status.py:204`, `ABM/export/csv.py:29`, `docs/simulation-features.md:1297`.
- 재현: 저장소 루트에서 아래 명령을 실행한다. CLI 파일 쓰기와 엔진은 실제 경로를 사용했고 LLM 응답만 스크립트로 공급했다. CLI는 `--no-db`로 실행했다.

  ```sh
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests /Users/wskim/anaconda/anaconda3/envs/coffee/bin/python /tmp/csv-status-fields-review/cli_probe.py fixed
  ```

  임시 스크립트가 없을 때 아래 명령으로 같은 상태 판정과 CSV 계측 차이를 재현할 수 있다.

  ```sh
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests /Users/wskim/anaconda/anaconda3/envs/coffee/bin/python - <<'PY'
  import csv
  import io
  from tempfile import TemporaryDirectory
  from ABM.export.csv import render_location_csv
  from test_regressions import RosterCsvParityTests

  with TemporaryDirectory() as tmp:
      sim, events = RosterCsvParityTests()._sim(
          tmp, {"a": [{"enter_state": "sleep"}, {}]}, {"a": "거실"}, tpw=30)
      sim._state_categories[0].update(min_minutes=10, max_minutes=10)
      sim.run("a", max_waves=2, step_delay=0, resume_wave={"a": []})
      rows = csv.DictReader(io.StringIO(render_location_csv(sim.shared_log, events)))
      print("CSV minutes:", sum(int(r["elapsed_minutes_end"]) - int(r["elapsed_minutes_start"])
                                for r in rows if r["agent_status_id"] == "sleep"))
      print([(e["wave"], e["data"]["action"], e["data"].get("minutes"))
             for e in events if e["event_type"] == "agent_status_change"])
  PY
  ```

- 실제: 고정 30분 wave의 W0에서 23:55에 수면 진입, 이벤트 타이머 10분(00:05까지), CSV 수면 30분(00:25까지). `clear`는 W1 시작 00:25에 발생한다. 즉 엔진이 다음 경계에서 상태를 정리하므로 CSV와 해제 이벤트의 경계는 일치하지만, CSV 가중합은 진입 이벤트의 타이머보다 20분 크다. 30분 wave에서 이런 10분 상태가 반복되면 매번 3배로 기록된다.
- 기대: wave 단위 관측값으로는 현재 라벨을 사용할 수 있다. CSV 가중합을 타이머 기준 수면·용무 지속시간으로 안내하려면 wave 안에서 타이머가 만료되는 구간도 구분할 수 있어야 한다. 20열 사양을 유지할 때는 고정 시간 가중합을 wave 경계 기준 근사로 명시해야 한다. 짧은 상태의 정량 분석에는 현재 근사를 수용하기 어렵다.
- 제안: 현재 20열 계약을 유지하는 최소 수정이다. 정확한 타이머 집계가 필요하면 별도 변경에서 wave별 타이머 만료 경과분을 보존하고 행의 시작·종료 경과분으로 잘라 합산할 수 있다. 고정 wave 자체의 길이, 접촉 귀속, 상태 해제 스케줄은 현행 기준을 사용한다.

  ```diff
  diff --git a/ABM/export/csv.py b/ABM/export/csv.py
  --- a/ABM/export/csv.py
  +++ b/ABM/export/csv.py
  @@ -29,5 +29,7 @@
   - ``agent_status_id`` — **그 wave 동안 적용된** 활성 상태 ID(턴 후 상태, 엔진 ``agent_status_during``).
     상태 시계는 턴에서 들어간 순간(wave 시작 시각)부터 돌기 때문에, 이번 wave 에 잠든 사람은 이 wave 부터
  -  ``sleep`` 이다. ``elapsed_minutes_end - elapsed_minutes_start`` 로 가중하면 상태별 시간이 된다.
  +  ``sleep`` 이다. ``elapsed_minutes_end - elapsed_minutes_start`` 로 wave 경계 기준 상태 점유 시간을 합산한다.
  +  고정 시간 모드에서는 타이머가 중간에 만료되어도 상태 ID가 wave 전체에 붙는다.
  +  예를 들어 30분 wave 에서 시작한 10분 수면은 이 합산에서 30분으로 잡힌다.
     상태가 없으면 ``none``. 이 값을 수집하지 않은 기록(2026-12-02 이전 run·구형식 행)은 빈칸이다 —
     12-01~12-02 사이 run 의 wave 시작 스냅샷은 뜻이 달라 섞지 않는다.
  diff --git a/docs/simulation-features.md b/docs/simulation-features.md
  --- a/docs/simulation-features.md
  +++ b/docs/simulation-features.md
  @@ -1295,5 +1295,5 @@
   | 컬럼 | 의미 |
   |---|---|
  -| `agent_status_id` | **그 wave 동안 적용된** 상태 ID(턴 후 상태 = 엔진 `agent_status_during`). 상태 시계는 턴에서 들어간 순간(wave 시작 시각)부터 돌기 때문에 이번 wave 에 잠든 사람은 이 wave 부터 `sleep`이다. `elapsed_minutes_end − elapsed_minutes_start`로 가중하면 상태별 시간(수면·외부 업무 등)이 된다. 상태 없음 = `none`. 수집하지 않은 기록(12-02 이전 run·구형식 행)은 빈칸 — 12-01 run 의 wave 시작 스냅샷(`agent_status_id` 이벤트 키)은 뜻이 달라 쓰지 않는다. ⚠ 이동을 시작한 wave 는 `traveling`인데 `location`·`traveling` 컬럼은 출발지·false(접촉은 wave 시작 위치 기준, 결정 2026-10-06) |
  +| `agent_status_id` | **그 wave 동안 적용된** 상태 ID(턴 후 상태 = 엔진 `agent_status_during`). 상태 시계는 턴에서 들어간 순간(wave 시작 시각)부터 돌기 때문에 이번 wave 에 잠든 사람은 이 wave 부터 `sleep`이다. `elapsed_minutes_end − elapsed_minutes_start`로 wave 경계 기준 상태 점유 시간을 합산한다. 고정 시간 모드에서는 이 합계가 타이머 지속시간을 초과할 수 있다(30분 wave에서 시작한 10분 수면은 30분으로 집계). 상태 없음 = `none`. 수집하지 않은 기록(12-02 이전 run·구형식 행)은 빈칸 — 12-01 run 의 wave 시작 스냅샷(`agent_status_id` 이벤트 키)은 뜻이 달라 쓰지 않는다. ⚠ 이동을 시작한 wave 는 `traveling`인데 `location`·`traveling` 컬럼은 출발지·false(접촉은 wave 시작 위치 기준, 결정 2026-10-06) |
   | `zone` | `location`의 구역 이름. 구역 없는 장소는 빈칸(v16 지도에서는 집 밖 장소) |
   | `day`, `clock` | wave 시작의 일차(시작일 = 1)와 `HH:MM` — `wave_start_time` 문장의 기계용 판 |
  ```

### [P3] 새 노출 원인 맵을 집합으로 설명하는 주석이 남아 있다

- 위치: `frontend/js/sim/export/csv.js:96`. 실제 반환값을 설명하는 바로 아래 Map 주석 하나면 충분하다.

## 확인했지만 문제없는 것

- **가변 수면 및 일차 전환.** `cli_probe.py variable`에서 W0은 1일차 23:55부터 10분간 `sleep`, W1은 2일차 00:05부터 `none`이었다. 진입 타이머와 CSV 합계가 모두 10분이고, W1에 해제 이벤트가 발생했다. 이 검증은 해당 브랜치의 실제 CLI/엔진으로 수행했다. 인수인계의 case1 실행 `1e8f42d6-5ba0-48ec-9b8d-6dfc156ba5b1`은 변경 전 16열 보관본만 참고했으며 해당 사례의 수면 합계는 재산출하지 않았다.
- **실패 wave와 `no_progress`.** `cli_probe.py`와 같은 임시 경로의 `paths_probe.py`를 같은 인터프리터·환경으로 실행했다. 기존에 수면 중인 에이전트의 라벨은 LLM 실패 W0–W5에 유지됐다. 가변 모드는 6개 행 모두 경과 `5→5`, 고정 모드는 30분씩 경과했으며 마지막 `no_progress` W5도 `155→185` 명단을 남겼다.
- **깨우기.** 직접 지목에 응답한 수면자가 상태 재선언을 생략하자 W1 시작 경과 30분에서 `clear(sleep)`이 발생했다. CSV는 W0 `sleep`, W1 `none`이었다. 턴 전 수면 스냅샷이 해제 wave에 남는 문제는 없었다.
- **이동 도착·동행 상태 복원·이어 실행.** `paths_probe.py`에서 자는 동행자는 출발 W0에 `traveling`으로 표시됐고 위치는 출발지, 접촉용 `traveling=false`였다. 이어지는 W1은 2일차 00:15, 경과 30분, 목적지 위치와 `traveling=true`였다. W2 00:45에 `clear(traveling)`·`enter(sleep)`이 발생했고 행도 목적지에서 `sleep`, `traveling=false`로 바뀌었다. `/continue`의 경과·wave 접기와 `/resume`의 누적 시간·wave 초기화 및 저장 상태 복원을 엔진에 적용해 두 경로에서 W1·W2가 일치함을 확인했다. HTTP 요청 자체는 실행하지 않았다. 이동 출발 wave의 상태·접촉 기준 차이는 인수인계에서 밝힌 사양이다.
- **CSV 소비 도구.** `ABM/tools/rebeta.py:221`와 로컬 `tools/plot_household_locations.py:266`은 `DictReader`와 필수 이름을 사용한다. 실제 CLI의 20열 파일을 두 로더에 넣었고 열을 역순으로 재배치해도 성공했다. `rebeta`는 17열 구형 CSV도 구형 경로로 읽었다. 플롯 도구는 명단 전용이다. 확인 가능한 다른 저장소 내 위치 CSV 소비처에서 전체 열 수·위치에 고정된 파싱을 찾지 못했다.
- 검증 범위는 로컬 작업 트리, 오프라인 CLI와 엔진 재현이다. 실서비스 LLM 및 브라우저를 사용하지 않았으며, 검토는 단독으로 수행했다.

---

## Claude 답변 (Claude가 작성)

| 지적 | 처리 | 근거 |
| --- | --- | --- |
| P1 고정 시간 상태 지속시간 과대 집계 | 수용 (문서) | 재현 확인: 30분 wave에서 10분 수면 → CSV W0 `sleep` 0→30, 이벤트 enter 10분·W1 clear. 엔진은 상태를 wave 경계에서만 정리하므로 엔진 동작상으로는 30분간 잠긴 상태다. 사용자 결정(2026-12-02)으로 열을 추가하지 않고, `ABM/export/csv.py` 모듈 설명과 `docs/simulation-features.md`에 "wave 경계 기준 점유 시간 — 가변 모드는 타이머와 같고, 고정 모드는 짧은 상태가 wave 전체에 붙는다"를 명시했다. 타이머 기준 열(`status_minutes`)은 보류. |
| P3 집합으로 설명하는 주석 | 수용 | `frontend/js/sim/export/csv.js` 옛 Set 주석 삭제. |
