// frontend/js/sim/run/extend-dialog.js
// 이어서 실행 창 — 이어서 실행(/continue)·이력 재개(/resume)가 함께 쓴다(docs/decisions.md 2026-11-20).
// 이어서 실행은 원래 시나리오의 종료 조건을 다시 쓰지 않고, 여기서 고른 연장 조건 하나로 끝난다:
//   추가 기간(기본) · 종료 시각("N일차 HH:MM") · 원래 종료 시점까지(끊긴 실행일 때만 보인다).
// 돌려주는 값은 백엔드 ExtendFields 와 같은 키 — { target_duration_minutes } | { sim_end_day, sim_end_time }
// | { to_original_end: true }. 취소하면 null.

import { normalizeEndClock, endClockElapsedMinutes, elapsedToDayClock } from '../state.js';

const ADD_UNITS = [
  { id: 'hour', label: '시간', minutes: 60 },
  { id: 'day',  label: '일',   minutes: 1440 },
  { id: 'week', label: '주',   minutes: 10080 },
];

const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/** 시나리오 설정의 원래 종료 시점(시작부터 분). 종료 시각 우선, 없으면 기간. 없으면 null. */
export function originalEndOf(cfg) {
  if (!cfg) return null;
  const clock = endClockElapsedMinutes(cfg.sim_end_day, cfg.sim_end_time, cfg.sim_start_time);
  if (clock !== null && clock > 0) return clock;
  const d = parseInt(cfg.target_duration_minutes);
  return Number.isFinite(d) && d > 0 ? d : null;
}

/**
 * @param {object} o
 * @param {number|null} o.currentElapsed  지금까지 흐른 분(모르면 null — 안내만 줄어든다)
 * @param {string} o.startTime            시나리오 시작 시각 'HH:MM'
 * @param {number|null} o.originalEnd     원래 종료 시점(분). 지금보다 뒤일 때만 "원래 종료 시점까지"를 보인다.
 * @returns {Promise<object|null>}
 */
export function openExtendDialog({ currentElapsed = null, startTime = '09:00', originalEnd = null } = {}) {
  return new Promise(resolve => {
    const known = Number.isFinite(currentElapsed);
    const now = known ? elapsedToDayClock(currentElapsed, startTime) : null;
    const canOriginal = Number.isFinite(originalEnd) && (!known || originalEnd > currentElapsed);
    const orig = canOriginal ? elapsedToDayClock(originalEnd, startTime) : null;
    const defDay = now ? (now.time === '24:00' ? now.day + 1 : now.day) : 1;

    const overlay = document.createElement('div');
    overlay.className = 'sim-extend-overlay';
    overlay.innerHTML = `
      <div class="sim-extend-box" role="dialog" aria-modal="true" aria-label="이어서 실행">
        <h3>이어서 실행</h3>
        <div class="sim-extend-now">${now ? `현재 ${now.day}일차 ${now.time}` : '현재 시각을 알 수 없습니다'}
          · 원래 시나리오의 종료 조건은 다시 쓰지 않습니다.</div>
        <label class="sim-extend-opt">
          <input type="radio" name="sim-extend-mode" value="add" checked/> 추가로
          <input type="number" id="sim-extend-add" min="1" step="1" value="1"/>
          <select id="sim-extend-unit">${ADD_UNITS.map(u => `<option value="${u.id}"${u.id === 'day' ? ' selected' : ''}>${u.label}</option>`).join('')}</select>
          더 진행
        </label>
        <label class="sim-extend-opt">
          <input type="radio" name="sim-extend-mode" value="clock"/>
          <input type="number" id="sim-extend-day" min="1" step="1" value="${defDay}"/> 일차
          <input type="text" id="sim-extend-time" inputmode="numeric" maxlength="5" value="24:00" placeholder="HH:MM"/> 까지
        </label>
        ${canOriginal ? `
        <label class="sim-extend-opt">
          <input type="radio" name="sim-extend-mode" value="original"/>
          원래 종료 시점(${esc(orig.day)}일차 ${esc(orig.time)})까지 — 중간에 끊긴 실행 복구
        </label>` : ''}
        <div class="sim-extend-hint" id="sim-extend-hint"></div>
        <div class="sim-extend-actions">
          <button type="button" class="sim-ctrl-btn settings" id="sim-extend-cancel">취소</button>
          <button type="button" class="sim-ctrl-btn continue" id="sim-extend-ok">↩ 이어서 실행</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    const q = sel => overlay.querySelector(sel);

    const mode = () => q('input[name="sim-extend-mode"]:checked')?.value || 'add';
    /** 현재 입력 → { spec, endMins, error } */
    const compute = () => {
      const m = mode();
      if (m === 'add') {
        const n = parseInt(q('#sim-extend-add').value);
        const unit = ADD_UNITS.find(u => u.id === q('#sim-extend-unit').value) || ADD_UNITS[1];
        if (!Number.isFinite(n) || n < 1) return { error: '추가 기간은 1 이상이어야 합니다.' };
        const add = n * unit.minutes;
        return { spec: { target_duration_minutes: add }, endMins: known ? currentElapsed + add : null };
      }
      if (m === 'clock') {
        const e = normalizeEndClock(q('#sim-extend-day').value, q('#sim-extend-time').value);
        if (e.day === null) return { error: '일차(1 이상)와 시각(HH:MM, 00:00~24:00)을 입력하세요.' };
        const end = endClockElapsedMinutes(e.day, e.time, startTime);
        if (known && end <= currentElapsed) return { error: '지금보다 뒤의 시각이어야 합니다.' };
        return { spec: { sim_end_day: e.day, sim_end_time: e.time }, endMins: end };
      }
      return { spec: { to_original_end: true }, endMins: originalEnd };
    };
    const refresh = () => {
      const r = compute();
      const hint = q('#sim-extend-hint');
      hint.classList.toggle('warn', !!r.error);
      if (r.error) { hint.textContent = r.error; }
      else if (r.endMins !== null) {
        const end = elapsedToDayClock(r.endMins, startTime);
        hint.textContent = `${now ? `${now.day}일차 ${now.time} → ` : ''}${end.day}일차 ${end.time}에 종료`
                         + (known ? ` (${(r.endMins - currentElapsed).toLocaleString('ko-KR')}분 더)` : '');
      } else { hint.textContent = ''; }
      q('#sim-extend-ok').disabled = !!r.error;
    };
    const close = value => { overlay.remove(); document.removeEventListener('keydown', onKey); resolve(value); };
    const onKey = e => { if (e.key === 'Escape') close(null); };

    // 어떤 선택지의 입력칸을 누르면 그 선택지가 골라진다(라디오를 따로 누르지 않아도 되게).
    overlay.addEventListener('focusin', e => {
      const opt = e.target.closest?.('.sim-extend-opt');
      if (opt && e.target.type !== 'radio') { opt.querySelector('input[type="radio"]').checked = true; refresh(); }
    });
    overlay.addEventListener('input', refresh);
    overlay.addEventListener('change', refresh);
    overlay.addEventListener('click', e => { if (e.target === overlay) close(null); });
    q('#sim-extend-cancel').addEventListener('click', () => close(null));
    q('#sim-extend-ok').addEventListener('click', () => { const r = compute(); if (!r.error) close(r.spec); });
    document.addEventListener('keydown', onKey);
    refresh();
    q('#sim-extend-add').focus();
  });
}
