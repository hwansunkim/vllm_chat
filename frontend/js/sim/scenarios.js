// frontend/js/sim/scenarios.js
// Scenario list CRUD + current-scenario selection.

import { sim, _expandedAgents, DEFAULT_TIME_CATEGORIES, DEFAULT_IDLE_MINUTES_SCHEDULE, DEFAULT_START_WEEKDAY, normalizeWeekday,
         DEFAULT_TEMPERATURE, normalizeTemperature, normalizeAgentTemperature,
         normalizeTargetDuration, normalizeEndClock, buildInfectionModel, normalizeRelationships,
         DEFAULT_STATE_CATEGORIES, DEFAULT_ZONE_TRAVEL_MIN_MINUTES,
         DEFAULT_ZONE_TRAVEL_MAX_MINUTES } from './state.js';
// 저장·파일 내보내기·실행(/start)이 같은 직렬화기를 쓴다 — 필드 목록은 ./config.js 한 곳에만 있다.
// 저장본 config 에는 scenario_id 를 넣지 않는다(실행 요청에서만 붙는다, config.js 주석 참고).
import { buildSimConfig } from './config.js';
import { renderSettingsPage, readConfigFromUI } from './settings/page.js';
import { refreshRunHistory } from './runs/history.js';
import { downloadFile, safeFilename, nowTag } from './utils/download.js';

// 파일로 내보낸 시나리오를 다시 불러올 때 쓰는 스키마 버전.
// 필드가 추가되고 기본값(??)으로 충분히 처리되는 변경에는 올리지 않는다 — 그건 이미
// applyScenario()의 낙관적 로딩이 처리한다. 필드의 의미/이름이 바뀌어 자동으로는 채울 수
// 없는 "진짜 breaking change"가 생겼을 때만 올리고, 아래 MIGRATIONS에 변환 함수를 추가한다.
const CURRENT_SCHEMA_VERSION = 1;

// 키: 마이그레이션 대상 버전(그 버전에서 다음 버전으로 올리는 변환). 값: config => config.
// 지금은 필요한 마이그레이션이 없으므로 빈 상태로 시작 — 확장점만 마련해둔다.
const MIGRATIONS = {};

const APP_ID = 'vllm-chat-sim-scenario';

/**
 * 저장된 시나리오 목록을 그대로 가져온다 (각 항목에 전체 `config` 포함).
 * DOM 도, sim 상태도 건드리지 않으므로 시뮬레이션 화면 밖(예: 채팅 에이전트 관리의
 * "시뮬레이션에서 가져오기")에서도 안전하게 재사용할 수 있다.
 */
export async function fetchScenarioList() {
  const res = await fetch('/api/simulation/scenarios');
  if (!res.ok) throw new Error(`시나리오 목록을 불러오지 못했습니다. (HTTP ${res.status})`);
  const list = await res.json();
  return Array.isArray(list) ? list : [];
}

export async function loadScenarios() {
  sim.scenarios = await fetchScenarioList();
  const sel = document.getElementById('sim-scenario-select');
  sel.innerHTML = '<option value="">-- 불러오기 --</option>';
  sim.scenarios.forEach(s => {
    const opt = document.createElement('option');
    opt.value = s.id;
    opt.textContent = s.name;
    sel.appendChild(opt);
  });
  // 현재 시나리오가 로드된 상태면 이력 버튼 활성화
  const histBtn = document.getElementById('sim-history-btn');
  if (histBtn) histBtn.disabled = !sim.currentScenarioId;
}

export async function saveScenario() {
  if (!readConfigFromUI()) return;
  const nameEl = document.getElementById('sim-scenario-name');
  const name   = nameEl.value.trim();
  if (!name) { nameEl.focus(); nameEl.style.borderColor = '#ef4444'; return; }
  nameEl.style.borderColor = '';

  const payload = {
    name,
    description: '',
    config: buildSimConfig(),
  };

  let res;
  if (sim.currentScenarioId) {
    res = await fetch(`/api/simulation/scenarios/${sim.currentScenarioId}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  } else {
    res = await fetch('/api/simulation/scenarios', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      const data = await res.json();
      sim.currentScenarioId = data.id;
    }
  }

  if (res.ok) {
    sim.currentScenarioName = name;
    const delBtn = document.getElementById('sim-delete-scenario-btn');
    if (delBtn) delBtn.disabled = false;
    await loadScenarios();
    const btn = document.getElementById('sim-save-scenario-btn');
    const orig = btn.textContent;
    btn.textContent = '✓ 저장됨';
    btn.style.color = '#15803d';
    setTimeout(() => { btn.textContent = orig; btn.style.color = ''; }, 1500);
  }
}

export async function deleteScenario() {
  if (!sim.currentScenarioId) return;
  if (!confirm(`시나리오 "${sim.currentScenarioName}"을(를) 삭제하시겠습니까?`)) return;
  await fetch(`/api/simulation/scenarios/${sim.currentScenarioId}`, { method: 'DELETE' });
  sim.currentScenarioId   = null;
  sim.currentScenarioName = '';
  document.getElementById('sim-scenario-name').value = '';
  const delBtn = document.getElementById('sim-delete-scenario-btn');
  if (delBtn) delBtn.disabled = true;
  await loadScenarios();
}

export function newScenario() {
  sim.currentScenarioId   = null;
  sim.currentScenarioName = '';
  sim.agents              = [];
  sim.background          = '';
  sim.start_agent         = '';
  sim.max_waves           = 10;
  sim.target_duration_minutes = null;
  sim.sim_end_day         = null;
  sim.sim_end_time        = null;
  sim.step_delay          = 1.0;
  sim.token_limit         = 8192;
  sim.llm_max_tokens      = 16384;
  sim.extra_fields        = [
    { name: 'emotion',     default: 'neutral' },
    { name: 'action',      default: 'speak'   },
    { name: 'action_note', default: ''        },
  ];
  sim.events                 = [];
  sim.location_graph         = [];
  sim.perception_mode        = 'targeted';
  sim.talk_through_doors     = false;
  sim.phone_messages         = false;
  sim.lang_fix_enabled       = true;
  sim.lang_fix_retries       = 2;
  sim.output_format_override = '';
  sim.sim_start_time         = '09:00';
  sim.sim_start_weekday      = DEFAULT_START_WEEKDAY;
  sim.time_per_wave          = 30;
  sim.time_mode              = 'fixed';
  sim.time_categories        = DEFAULT_TIME_CATEGORIES.map(c => ({ ...c }));
  sim.time_estimation_mode   = 'category';
  sim.idle_minutes_schedule  = [...DEFAULT_IDLE_MINUTES_SCHEDULE];
  sim.max_scene_jump_minutes   = 45;
  sim.max_daytime_jump_minutes = 180;
  sim.memory_time_anchor_enabled           = false;
  sim.memory_time_anchor_threshold_minutes = 45;
  sim.starvation_waves       = 3;
  sim.state_categories        = DEFAULT_STATE_CATEGORIES.map(c => ({ ...c }));
  sim.zone_travel_min_minutes = DEFAULT_ZONE_TRAVEL_MIN_MINUTES;
  sim.zone_travel_max_minutes = DEFAULT_ZONE_TRAVEL_MAX_MINUTES;
  sim.server_id              = null;
  sim.temperature            = DEFAULT_TEMPERATURE;
  sim.system_agent           = { enabled: false, icon: '🎬', display_name: '내레이터', system_prompt: '', intervention_interval: 1, silence_threshold: 3, director_note: '', digest_waves: 6 };
  // 꺼진 상태 + 바로 쓸 수 있는 기본 증상 단계 (buildInfectionModel의 기본값).
  sim.infection_model        = buildInfectionModel(null);
  _expandedAgents.clear();
  document.getElementById('sim-scenario-name').value = '';
  document.getElementById('sim-scenario-select').value = '';
  const delBtn = document.getElementById('sim-delete-scenario-btn');
  if (delBtn) delBtn.disabled = true;
  const histBtn = document.getElementById('sim-history-btn');
  if (histBtn) { histBtn.disabled = true; histBtn.textContent = '📋 이력'; }
  document.getElementById('sim-run-history-panel')?.classList.add('sim-hidden');
  renderSettingsPage();
}

/**
 * 불러온 이벤트의 활성 일차 범위 정리 — 서버 스키마(정수 ≥1, from_day ≤ until_day)를 어기면 /start 가
 * 422 로 막히므로 여기서 맞춘다. 정수가 아니거나 1 미만이면 null(제한 없음). 역순이면 until_day 를 from_day 에
 * 맞춘다(편집기 settings/events.js syncEventField 의 from_day 편집과 같은 방향). 필드가 없던 구버전 이벤트는
 * 손대지 않는다(그대로 무제한).
 */
export function normalizeEventDayRange(ev) {
  if (!ev || typeof ev !== 'object') return ev;
  const out = { ...ev };
  for (const k of ['from_day', 'until_day']) {
    if (!(k in out)) continue;
    const v = typeof out[k] === 'string' && out[k].trim() !== '' ? Number(out[k]) : out[k];
    out[k] = Number.isInteger(v) && v >= 1 ? v : null;
  }
  if (out.from_day != null && out.until_day != null && out.from_day > out.until_day) out.until_day = out.from_day;
  return out;
}

export function applyScenario(s) {
  const cfg = s.config;
  sim.currentScenarioId   = s.id;
  sim.currentScenarioName = s.name;
  sim.agents       = (cfg.agents || []).map(a => ({
    ...a,
    location:           a.location           ?? '',
    visual_description: a.visual_description ?? '',
    // 구버전 시나리오에는 필드 자체가 없다 — null(= 시뮬레이션 기본 서버)로 채운다.
    server_id:          a.server_id          ?? null,
    // 마찬가지로 없으면 null(= 시뮬레이션 기본 temperature 사용).
    temperature:        normalizeAgentTemperature(a.temperature),
    // 구버전 시나리오에는 필드가 없다. 편집기가 undefined 를 만지지 않도록 빈 객체로 채운다
    // (빈 객체 = 관계 기능 미사용 = 프롬프트가 관계 도입 전과 동일).
    relationships:      normalizeRelationships(a.relationships),
    // 역할형 에이전트 — 구버전 시나리오에는 필드가 없다(= 일반 에이전트).
    role_type:          a.role_type === true,
    // 감염 시작 상태 — 구버전 시나리오에는 필드가 없다(= 감염 가능 S). 'R'만 면역.
    infection_start_status: a.infection_start_status === 'R' ? 'R' : 'S',
  }));
  sim.background   = cfg.background   || '';
  sim.start_agent  = cfg.start_agent  || (cfg.agents?.[0]?.name ?? '');
  sim.max_waves    = cfg.max_waves    || 10;
  // 구버전 시나리오에는 필드가 없다 — normalizeTargetDuration()이 null(= 미사용)로 폴백한다.
  sim.target_duration_minutes = normalizeTargetDuration(cfg.target_duration_minutes);
  // 종료 시각 — 구버전 시나리오에는 없다(= 미사용).
  ({ day: sim.sim_end_day, time: sim.sim_end_time } = normalizeEndClock(cfg.sim_end_day, cfg.sim_end_time));
  sim.step_delay   = cfg.step_delay   || 1.0;
  // Migrate legacy memory_limit (message count) to token_limit.
  // Old default was 20 messages; ~400 tokens/message is a reasonable estimate.
  sim.token_limit     = cfg.token_limit ?? (cfg.memory_limit ? cfg.memory_limit * 400 : 8192);
  sim.llm_max_tokens  = cfg.llm_max_tokens ?? 16384;
  sim.extra_fields = cfg.extra_fields || [
    { name: 'emotion',     default: 'neutral' },
    { name: 'action',      default: 'speak'   },
    { name: 'action_note', default: ''        },
  ];
  // Back-compat: ensure action_note exists even in scenarios saved before it was added.
  if (!sim.extra_fields.some(f => f.name === 'action_note')) {
    sim.extra_fields.push({ name: 'action_note', default: '' });
  }
  sim.events                 = (cfg.events                || []).map(normalizeEventDayRange);
  // zone은 구버전 시나리오에 없다 — undefined가 남지 않도록 ''로 정규화한다.
  sim.location_graph = (cfg.location_graph || []).map(n => ({ ...n, connects_to: [...(n.connects_to || [])], is_exterior: !!n.is_exterior, zone: (n.zone || '').trim(), is_zone_entry: !!n.is_zone_entry }));
  // 구버전 시나리오에는 필드가 없다 — 'targeted'(기존 동작)로 폴백.
  sim.perception_mode        = cfg.perception_mode === 'spatial' ? 'spatial' : 'targeted';
  // 구버전 시나리오에는 없다 — false(기존 동작).
  sim.talk_through_doors     = cfg.talk_through_doors === true;
  sim.phone_messages         = cfg.phone_messages === true;
  sim.lang_fix_enabled       = cfg.lang_fix_enabled       ?? true;
  sim.lang_fix_retries       = cfg.lang_fix_retries       ?? 2;
  // 구 시나리오의 `output_format_template`(엔진 계약을 통째로 얼려 저장하던 필드)은
  // 의도적으로 **읽지 않는다** — 백엔드도 런타임에서 무시하고 저장 시 비운다.
  // 그대로 오버라이드로 승격하면 옛 이동 규칙·출력 스키마가 되살아나 새 엔진 계약과
  // 충돌한다. 오버라이드는 사용자가 D3 체크박스로 명시적으로 켤 때만 생긴다.
  sim.output_format_override = cfg.output_format_override || '';
  sim.sim_start_time         = cfg.sim_start_time         ?? '09:00';
  // 구버전 시나리오에는 필드가 없다 — normalizeWeekday()가 'mon'으로 폴백한다.
  sim.sim_start_weekday      = normalizeWeekday(cfg.sim_start_weekday);
  sim.time_per_wave          = cfg.time_per_wave          ?? 30;
  sim.time_mode              = cfg.time_mode === 'variable' ? 'variable' : 'fixed';
  sim.time_categories        = cfg.time_categories?.length ? cfg.time_categories : DEFAULT_TIME_CATEGORIES.map(c => ({ ...c }));
  // 구버전 시나리오에는 필드가 없다 — 'category'(기존 동작)로 폴백.
  sim.time_estimation_mode   = cfg.time_estimation_mode === 'ai' ? 'ai' : 'category';
  sim.idle_minutes_schedule  = cfg.idle_minutes_schedule?.length ? cfg.idle_minutes_schedule : [...DEFAULT_IDLE_MINUTES_SCHEDULE];
  // 구버전 시나리오에는 필드가 없다 — 엔진/스키마 기본값과 같은 45/180으로 폴백.
  sim.max_scene_jump_minutes   = cfg.max_scene_jump_minutes   ?? 45;
  sim.max_daytime_jump_minutes = cfg.max_daytime_jump_minutes ?? 180;
  // 구버전 시나리오에는 필드가 없다 — 스키마와 같은 false/45 로 폴백(기존 동작).
  sim.memory_time_anchor_enabled           = !!cfg.memory_time_anchor_enabled;
  sim.memory_time_anchor_threshold_minutes = cfg.memory_time_anchor_threshold_minutes ?? 45;
  // 구버전 시나리오의 max_silence_waves(고립 휴면 기준)를 옮겨 읽는다.
  sim.starvation_waves       = cfg.starvation_waves ?? cfg.max_silence_waves ?? 3;
  // time_categories와 달리 **빈 배열은 그대로 보존**한다(자기-선언형 상태 기능을
  // 의도적으로 끈 것) — 필드 자체가 없는 구버전 시나리오만 기본값으로 폴백한다.
  sim.state_categories = Array.isArray(cfg.state_categories)
    ? cfg.state_categories : DEFAULT_STATE_CATEGORIES.map(c => ({ ...c }));
  sim.zone_travel_min_minutes = cfg.zone_travel_min_minutes ?? DEFAULT_ZONE_TRAVEL_MIN_MINUTES;
  sim.zone_travel_max_minutes = cfg.zone_travel_max_minutes ?? DEFAULT_ZONE_TRAVEL_MAX_MINUTES;
  sim.server_id              = cfg.server_id              ?? null;
  // 구버전 시나리오에는 필드가 없다 — normalizeTemperature()가 0.7로 폴백한다.
  sim.temperature            = normalizeTemperature(cfg.temperature);
  const sa = cfg.system_agent ?? {};
  sim.system_agent = {
    enabled:               sa.enabled               ?? false,
    icon:                  sa.icon                  ?? '🎬',
    display_name:          sa.display_name          ?? '내레이터',
    system_prompt:         sa.system_prompt         ?? '',
    intervention_interval: sa.intervention_interval ?? 1,
    silence_threshold:     sa.silence_threshold     ?? 3,
    director_note:         sa.director_note         ?? '',
    digest_waves:          sa.digest_waves          ?? 6,
  };
  // 구버전 시나리오에는 필드가 없다 — buildInfectionModel()이 "꺼진 모델 + 기본 증상 단계"로 폴백한다.
  sim.infection_model        = buildInfectionModel(cfg.infection_model);
  _expandedAgents.clear();
  const histBtn = document.getElementById('sim-history-btn');
  if (histBtn) {
    histBtn.disabled = false;
    histBtn.textContent = '📋 이력';
  }
  // 이력 패널이 열려있으면 갱신
  refreshRunHistory();
  renderSettingsPage();
}

// ── File export/import (백엔드 호출 없음, DB에는 저장하지 않음) ──────────────────

export function exportScenarioFile() {
  if (!readConfigFromUI()) return;
  const config = buildSimConfig();
  const envelope = {
    app: APP_ID,
    schema_version: CURRENT_SCHEMA_VERSION,
    exported_at: new Date().toISOString(),
    name: sim.currentScenarioName || '시나리오',
    description: '',
    config,
  };
  const filename = `${safeFilename(sim.currentScenarioName || '시나리오')}_${nowTag()}.json`;
  downloadFile(JSON.stringify(envelope, null, 2), filename, 'application/json;charset=utf-8');
}

export async function importScenarioFile(file) {
  let parsed;
  try {
    const text = await file.text();
    parsed = JSON.parse(text);
  } catch (e) {
    alert('올바른 JSON 파일이 아닙니다.');
    return;
  }

  let config;
  if (parsed && typeof parsed === 'object' && parsed.config && typeof parsed.config === 'object') {
    config = parsed.config;
  } else if (parsed && Array.isArray(parsed.agents)) {
    // envelope 없는 날것의 config 파일 허용 (구버전/외부 생성 파일).
    config = parsed;
  } else {
    alert('올바른 시나리오 파일이 아닙니다.');
    return;
  }

  let version = typeof parsed.schema_version === 'number' ? parsed.schema_version : 0;
  if (version > CURRENT_SCHEMA_VERSION) {
    alert('이 파일은 더 최신 버전에서 내보내졌습니다. 일부 설정이 무시됐을 수 있습니다.');
  } else {
    while (version < CURRENT_SCHEMA_VERSION) {
      const migrate = MIGRATIONS[version];
      if (migrate) config = migrate(config);
      version += 1;
    }
  }

  sim.currentScenarioId = null;
  applyScenario({ id: null, name: parsed.name || '가져온 시나리오', config });
  document.getElementById('sim-scenario-name').value = sim.currentScenarioName;
}
