// frontend/js/sim/settings/end-condition.js
// 시간 설정의 "종료" — 새 실행의 종료 조건을 셋 중 하나로 고른다(docs/decisions.md 2026-11-20).
//   종료 시각(sim_end_day / sim_end_time) · 기간(target_duration_minutes) · 종료하지 않음(최대 wave 수까지).
// 고른 방식의 입력만 보이고, 저장·전송할 때 나머지는 null 로 비운다 — 두 조건이 겹쳐 "먼저 오는 쪽"을
// 따져야 하는 일이 화면에서 생기지 않는다. 이어서 실행의 추가 기간은 여기가 아니라 이어서 실행 창(run/extend-dialog.js).

import { sim, DEFAULT_DURATION_UNIT, normalizeTargetDuration,
         minutesToDurationParts, durationPartsToMinutes,
         isTimeConceptDisabled, normalizeEndClock, endClockElapsedMinutes,
         elapsedToDayClock } from '../state.js';

const MODES = ['clock', 'duration', 'none'];

// 마지막으로 폼에 그려 넣은 (숫자, 단위)와 그때의 원본 분 값.
// 저장된 분 값이 어떤 단위로도 딱 떨어지지 않으면 화면에는 일 단위 근사치를 보여주는데,
// 사용자가 입력을 건드리지 않았다면 이 원본 분 값을 그대로 되돌려줘야 한다
// (근사치를 다시 저장하면 저장할 때마다 값이 조금씩 흘러가 버린다).
let _renderedDuration = { value: '', unit: DEFAULT_DURATION_UNIT, minutes: null, exact: true };

const $ = id => document.getElementById(id);

/** 상태에서 종료 방식을 추론한다 — 종료 시각이 있으면 우선(두 값이 모두 든 옛 시나리오 포함). */
function modeFromState() {
  if (normalizeEndClock(sim.sim_end_day, sim.sim_end_time).day !== null) return 'clock';
  if (normalizeTargetDuration(sim.target_duration_minutes) !== null) return 'duration';
  return 'none';
}

function currentMode() {
  const checked = document.querySelector('input[name="sim-end-mode"]:checked');
  return MODES.includes(checked?.value) ? checked.value : modeFromState();
}

export function renderEndCondition() {
  const valEl = $('sim-target-duration-value'), unitEl = $('sim-target-duration-unit');
  const dayEl = $('sim-end-day'), timeEl = $('sim-end-time');
  if (!valEl || !unitEl || !dayEl || !timeEl) return;

  const minutes = normalizeTargetDuration(sim.target_duration_minutes);
  const parts = minutesToDurationParts(minutes);
  valEl.value  = parts.value === '' ? '' : String(parts.value);
  unitEl.value = parts.unit;
  _renderedDuration = { value: valEl.value, unit: unitEl.value, minutes, exact: parts.exact };

  const e = normalizeEndClock(sim.sim_end_day, sim.sim_end_time);
  dayEl.value  = e.day === null ? '' : String(e.day);
  timeEl.value = e.time ?? '';

  const mode = modeFromState();
  for (const r of document.querySelectorAll('input[name="sim-end-mode"]')) r.checked = r.value === mode;
  // 상태도 고른 방식 하나로 정리한다(옛 시나리오에 둘 다 있으면 종료 시각만 남김).
  Object.assign(sim, readEndCondition());
  updateEndConditionUI();
}

/** 폼이 렌더 직후 그대로면 원본 분 값, 사용자가 건드렸으면 입력값 × 단위. */
function _resolveTargetMinutes() {
  const valEl = $('sim-target-duration-value'), unitEl = $('sim-target-duration-unit');
  if (!valEl || !unitEl) return normalizeTargetDuration(sim.target_duration_minutes);
  const raw = String(valEl.value).trim();
  if (raw === _renderedDuration.value && unitEl.value === _renderedDuration.unit) return _renderedDuration.minutes;
  return durationPartsToMinutes(raw, unitEl.value);
}

/**
 * 폼 → { target_duration_minutes, sim_end_day, sim_end_time }. 고른 방식 외의 값은 null.
 * 설정 패널이 없으면 상태 그대로(temperature 와 같은 규칙).
 */
export function readEndCondition() {
  const valEl = $('sim-target-duration-value'), unitEl = $('sim-target-duration-unit');
  const dayEl = $('sim-end-day'), timeEl = $('sim-end-time');
  if (!valEl || !unitEl || !dayEl || !timeEl) {
    const e = normalizeEndClock(sim.sim_end_day, sim.sim_end_time);
    return { target_duration_minutes: normalizeTargetDuration(sim.target_duration_minutes),
             sim_end_day: e.day, sim_end_time: e.time };
  }
  const mode = currentMode();
  const minutes = _resolveTargetMinutes();
  const raw = String(valEl.value).trim();
  if (raw !== _renderedDuration.value || unitEl.value !== _renderedDuration.unit) {
    _renderedDuration = { value: raw, unit: unitEl.value, minutes, exact: true };
  }
  const e = normalizeEndClock(dayEl.value, timeEl.value);
  return {
    target_duration_minutes: mode === 'duration' ? minutes : null,
    sim_end_day:  mode === 'clock' ? e.day  : null,
    sim_end_time: mode === 'clock' ? e.time : null,
  };
}

/** 고른 방식의 입력만 보이고, 실제로 끝나는 시점("N일차 HH:MM")을 안내한다. */
export function updateEndConditionUI() {
  const hintEl = $('sim-end-hint');
  if (!hintEl) return;
  const mode = currentMode();
  for (const row of document.querySelectorAll('.sim-end-input')) {
    row.style.display = row.dataset.endMode === mode ? '' : 'none';
  }

  const tmode = $('sim-time-mode')?.value === 'variable' ? 'variable' : 'fixed';
  const tpw   = parseInt($('sim-time-per-wave')?.value) || 0;
  const off   = isTimeConceptDisabled(tmode, tpw);
  for (const r of document.querySelectorAll('input[name="sim-end-mode"]')) r.disabled = off && r.value !== 'none';
  for (const id of ['sim-end-day', 'sim-end-time', 'sim-target-duration-value', 'sim-target-duration-unit']) {
    const el = $(id); if (el) el.disabled = off;
  }
  hintEl.classList.remove('sim-hint-warn', 'sim-hint-off');
  const maxWaves = parseInt($('sim-max-waves')?.value) || 10;

  if (off) {
    hintEl.classList.add('sim-hint-off');
    hintEl.textContent = '시간 개념이 꺼져 있어 최대 wave 수까지 실행합니다 (시간 모드 "고정" + wave당 시간 0분).';
    return;
  }
  if (mode === 'none') {
    hintEl.textContent = `종료 조건 없이 최대 wave 수(${maxWaves.toLocaleString('ko-KR')})까지 실행합니다.`;
    return;
  }

  const start = $('sim-start-time')?.value || sim.sim_start_time || '09:00';
  let mins;
  if (mode === 'clock') {
    const rawDay = String($('sim-end-day')?.value ?? '').trim(), rawTime = String($('sim-end-time')?.value ?? '').trim();
    if (normalizeEndClock(rawDay, rawTime).day === null) {
      hintEl.classList.add('sim-hint-warn');
      hintEl.textContent = '일차(1 이상)와 시각(HH:MM, 00:00~24:00)을 모두 입력해야 적용됩니다.';
      return;
    }
    mins = endClockElapsedMinutes(rawDay, rawTime, start);
    if (mins <= 0) {
      hintEl.classList.add('sim-hint-warn');
      hintEl.textContent = `시작 시각(1일차 ${start})보다 뒤여야 합니다.`;
      return;
    }
  } else {
    mins = _resolveTargetMinutes();
    if (mins === null) {
      hintEl.classList.add('sim-hint-warn');
      hintEl.textContent = '기간을 입력해야 적용됩니다.';
      return;
    }
  }

  const end = elapsedToDayClock(mins, start);
  let text = `= 시작부터 ${mins.toLocaleString('ko-KR')}분 · ${end.day}일차 ${end.time}에 종료`;
  if (tmode === 'fixed' && tpw > 0) {
    if (mode === 'clock' && mins % tpw) {
      const last = elapsedToDayClock(mins - (mins % tpw), start);
      text = `= 시작부터 ${mins.toLocaleString('ko-KR')}분 · 고정 모드라 넘지 않는 마지막 wave 경계`
           + `(${last.day}일차 ${last.time})에서 종료`;
    }
    const needed = mode === 'clock' ? Math.floor(mins / tpw) : Math.ceil(mins / tpw);
    text += ` · 약 ${needed.toLocaleString('ko-KR')} wave 필요`;
    if (needed > maxWaves) {
      hintEl.classList.add('sim-hint-warn');
      text += ` — 최대 wave 수(${maxWaves})에서 먼저 멈춥니다`;
    }
  }
  hintEl.textContent = text;
}

export function initEndConditionUI() {
  const sync = () => {
    Object.assign(sim, readEndCondition());
    updateEndConditionUI();
  };
  for (const r of document.querySelectorAll('input[name="sim-end-mode"]')) r.addEventListener('change', sync);
  for (const id of ['sim-end-day', 'sim-end-time', 'sim-target-duration-value']) $(id)?.addEventListener('input', sync);
  $('sim-target-duration-unit')?.addEventListener('change', sync);
  // 시작 시각·시간 모드·wave당 시간·최대 wave 수는 안내 문구와 활성 여부에 영향을 준다.
  for (const id of ['sim-start-time', 'sim-time-per-wave', 'sim-max-waves']) $(id)?.addEventListener('input', updateEndConditionUI);
  $('sim-time-mode')?.addEventListener('change', updateEndConditionUI);
}
