// frontend/js/sim/settings/state-categories.js
// 에이전트 상태(수면·개인 용무) 카테고리 에디터 — time-categories.js와 같은 패턴.

import { sim, esc, DEFAULT_STATE_CATEGORIES } from '../state.js';
import { expandSection } from './sections.js';

const RESERVED_STATE_IDS = new Set(['sleep', 'traveling', 'none']);

// "지속형"(completion_style: 'ongoing') 체크박스 안내. 백엔드
// StateCategory.completion_style / ABM/simulation/status.py::_status_release_notice 와
// 같은 개념 — 상태가 만료될 때 본인에게 주는 알림이 완결 단정인지 아닌지를 가른다.
const _ONGOING_TIP =
  '지속형: 상태 종료는 타이머일 뿐이고, 실제 종료는 다른 신호(예정 이벤트 등)가 '
  + '알려줍니다 — 만료 시 "잠깐 정신이 들었다. (여전히 … 중)"으로 알립니다(학업·업무 등). '
  + '완결형(기본, 체크 해제): 상태 종료 = 실제 완료 — "하던 일을 마쳤다: …"(씻기 등). '
  + '수면 카테고리는 전용 문구("잠에서 깼다")를 쓰므로 이 값의 영향을 받지 않습니다.';

// 카테고리 개수는 자유다(백엔드가 "비어있지만 않으면" 개수 제한 없음) — 단 시간
// 카테고리와 달리 **빈 목록 자체가 유효한 값**이다(자기-선언형 상태 기능 off).
// 그래서 마지막 1개를 강제로 남기지 않는다 — time-categories.js와 다른 점.
export function renderStateCategories() {
  const container = document.getElementById('sim-state-cat-list');
  if (!container) return;

  const cats = sim.state_categories || [];
  container.innerHTML = '';

  cats.forEach((cat, idx) => {
    const row = document.createElement('div');
    row.className = 'sim-time-cat-row';
    row.dataset.catId = cat.id;
    row.innerHTML = `
      <label class="sim-state-cat-id-wrap">상태 ID
        <input type="text" class="sim-time-cat-label sim-state-cat-id" value="${esc(cat.id ?? '')}"
               spellcheck="false" autocapitalize="off"${cat.id === 'sleep' ? ' readonly' : ''}/>
      </label>
      <input type="text" class="sim-time-cat-label sim-state-cat-name" value="${esc(cat.label)}" placeholder="상태 ${idx + 1}"/>
      <input type="number" class="sim-time-cat-min" value="${esc(cat.min_minutes)}" min="1" max="1440"/>
      <span class="sim-time-cat-sep">~</span>
      <input type="number" class="sim-time-cat-max" value="${esc(cat.max_minutes)}" min="1" max="1440"/>
      <span class="sim-time-cat-unit">분</span>
      <label class="sim-time-cat-ongoing-wrap" title="${esc(_ONGOING_TIP)}">
        <input type="checkbox" class="sim-time-cat-ongoing"${cat.completion_style === 'ongoing' ? ' checked' : ''}/>
        <span>지속형</span>
      </label>
      <button type="button" class="sim-time-cat-del" title="상태 삭제">×</button>`;
    container.appendChild(row);
  });

  container.onclick = e => {
    const del = e.target.closest('.sim-time-cat-del');
    if (!del) return;
    del.closest('.sim-time-cat-row').remove();
  };
}

// 렌더된 행 수만큼 읽는다. 비었거나 범위를 벗어나면 안전한 기본값으로 보정한다
// (백엔드는 min_minutes >= 1, max_minutes >= min_minutes를 요구함).
export function readStateCategories() {
  const rows = document.querySelectorAll('#sim-state-cat-list .sim-time-cat-row');
  const result = [];
  rows.forEach((row, idx) => {
    const id = row.querySelector('.sim-state-cat-id').value.trim();
    const labelEl = row.querySelector('.sim-state-cat-name');
    const minEl   = row.querySelector('.sim-time-cat-min');
    const maxEl   = row.querySelector('.sim-time-cat-max');
    const ongoEl  = row.querySelector('.sim-time-cat-ongoing');
    const label   = labelEl?.value.trim() || `상태 ${idx + 1}`;
    let min = parseInt(minEl?.value);
    if (isNaN(min) || min < 1) min = 5;
    let max = parseInt(maxEl?.value);
    if (isNaN(max) || max < min) max = min;
    result.push({
      id, label, min_minutes: min, max_minutes: max,
      completion_style: ongoEl?.checked ? 'ongoing' : 'completive',
    });
  });
  // 행이 하나도 없으면(패널이 렌더되기 전 저장 등) 기존 상태를 그대로 보존한다 —
  // "행이 0개"와 "사용자가 의도적으로 다 지움"을 이 경로에서는 구분할 수 없어,
  // time-categories.js와 달리 빈 배열로 덮어쓰지 않는다(자기-선언형 상태를 쓰던
  // 시나리오가 패널을 열지 않은 채 저장했다가 기능을 잃는 것을 막는다).
  if (result.length || document.getElementById('sim-state-cat-list')) return result;
  return sim.state_categories?.length ? sim.state_categories.map(c => ({ ...c })) : [];
}

export function validateStateCategoryIds() {
  const inputs = document.querySelectorAll('#sim-state-cat-list .sim-state-cat-id');
  const seen = new Set();
  for (const input of inputs) {
    const id = input.value.trim();
    const originalId = input.closest('.sim-time-cat-row').dataset.catId;
    let message = '';
    if (!id) {
      message = '상태 ID를 입력하세요.';
    } else if (seen.has(id)) {
      message = `상태 ID가 중복됩니다. (${id})`;
    } else if (id !== originalId && RESERVED_STATE_IDS.has(id)) {
      message = `시스템에서 사용하는 상태 ID입니다. (${id})`;
    } else if (id !== originalId && !/^[a-z][a-z0-9_]*$/.test(id)) {
      message = '상태 ID는 영문 소문자로 시작하고 소문자, 숫자, 밑줄만 사용하세요.';
    }
    if (message) {
      expandSection('agent-state');
      alert(message);
      input.focus();
      return false;
    }
    seen.add(id);
  }
  return true;
}

function _newStateCatId(existingIds) {
  const taken = new Set(existingIds);
  let n = taken.size + 1;
  while (taken.has(`custom_${n}`)) n++;
  return `custom_${n}`;
}

// 가변 상태 "+ 상태 추가" 버튼
export function addStateCategory() {
  if (!validateStateCategoryIds()) return;
  sim.state_categories = readStateCategories();
  sim.state_categories.push({
    id: _newStateCatId(sim.state_categories.map(c => c.id)),
    label: `상태 ${sim.state_categories.length + 1}`,
    min_minutes: 10,
    max_minutes: 30,
    completion_style: 'completive',   // 기본 = 완결형(기존 문구). 지속형은 사용자가 체크.
  });
  renderStateCategories();
  document.querySelector('#sim-state-cat-list .sim-time-cat-row:last-child .sim-state-cat-id')?.select();
}

// "기본값으로 복원" — 처음 켜는 사용자를 위한 지름길(빈 목록에서 시작하면
// "카테고리를 하나도 안 만들면 무슨 일이 생기는지" 알기 어렵다).
export function resetStateCategoriesToDefault() {
  sim.state_categories = DEFAULT_STATE_CATEGORIES.map(c => ({ ...c }));
  renderStateCategories();
}
