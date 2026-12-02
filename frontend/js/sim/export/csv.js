// frontend/js/sim/export/csv.js
// 위치 이력 CSV 내보내기 — 감염병 접촉 분석용(누가 언제 어느 장소에 있었는가).
//
// 데이터 출처는 마크다운 내보내기와 같은 `GET /api/simulation/logs` 다. 각 로그 항목은
// "그 에이전트가 그 wave에 턴을 받았다"는 사실이고, 엔진이 실어주는 `location`/`is_exterior`
// 는 **그 wave의 이동이 적용되기 전** 값 — 즉 그 wave 동안 실제로 접촉이 일어난 장소다
// (ABM/simulation/turn.py `_apply_turn_result` 참고).
//
// 구버전 run(컬럼 추가 이전)의 로그는 `location`/`is_exterior`가 null/없음이다. 그 행을
// 버리지 않고 빈 값으로 남긴다 — wave/agent 정보 자체는 유효하기 때문.
//
// `wave_end_time`은 `GET /api/simulation/events?types=time_jump` 의 `data.end_time_str`
// (엔진이 그 wave의 시간 델타를 적용한 뒤의 절대 시각, ABM/simulation/runner.py)을 1순위로
// 쓴다. 이 이벤트는 **가변 시간 모드에서만**, 그리고 강제 침묵 재투입 wave를 빼고 emit되므로
// 고정 시간 모드·침묵 wave·이 필드 추가 이전에 저장된 run에는 없다. 그래서 기존의
// "다음 wave의 시작 시각 훔쳐보기" 폴백을 그대로 남긴다(마지막 wave만 빈칸이 되던 그 로직).
//
// 접촉 분석 컬럼(2026-10 추가) — 정의·한계는 ABM/export/csv.py 모듈 docstring이 정본이다:
//   infection_status(턴 시점 S/E/P/I/R) · is_infectious(P/I) · elapsed_minutes_start ·
//   elapsed_minutes_end(time_jump.end_elapsed_minutes → 다음 wave 시작 폴백) ·
//   co_located_with(같은 wave·같은 장소의 **다른 발화자**, `|` 구분·이름 오름차순, 외부 공간 제외) ·
//   new_exposure(infection_update 중 cause가 event/transmission).
// ⚠ (구형식) 행은 "그 wave에 발화한 에이전트"뿐이라 발화하지 않은 동석자는 co_located_with에 안
//   잡힌다 — 완전한 동석 기록이 아니라 발화한 사람들끼리의 동석이다.
//
// 명단 형식(2026-10 task B) — 엔진이 wave마다 `wave_roster` 이벤트(활성 에이전트 전원의 wave 시작
// 위치·상태·이동 중 여부·동행 + 시작·끝 경과분)를 남긴 run은 그 wave를 **활성 에이전트 전원 1행씩**
// 쓴다. 컬럼 3개 추가: acted(그 wave에 턴을 받았나) · traveling · travel_group. co_located_with는
// 엔진 접촉 그룹(`rosterContactGroups` — infection.py::_compute_contact_groups와 같은 규칙)이다.
// 끝의 다섯 열(2026-12-02, ABM/export/csv.py 모듈 설명이 정본):
//   agent_status_id — 그 wave 동안 적용된 상태(턴 후, 엔진 agent_status_during). 미수집 기록은 빈칸.
//   zone — location 의 구역(없으면 빈칸) · day, clock — wave 시작 일차·HH:MM ·
//   exposure_cause — new_exposure 의 원인(event | transmission), 아니면 빈칸.

import { sim } from '../state.js';
import { downloadFile, safeFilename, nowTag } from '../utils/download.js';

const CSV_HEADER = [
  'wave', 'wave_start_time', 'wave_end_time', 'agent', 'location', 'is_exterior',
  'infection_status', 'is_infectious', 'elapsed_minutes_start', 'elapsed_minutes_end',
  'co_located_with', 'new_exposure',
];
const ROSTER_EXTRA_HEADER = ['acted', 'traveling', 'travel_group'];
const TAIL_HEADER = ['agent_status_id', 'zone', 'day', 'clock', 'exposure_cause'];
const EXPOSURE_CAUSES     = ['event', 'transmission'];   // 자연 진행·회복은 새 감염이 아니다
const INFECTIOUS_STATUSES = ['P', 'I'];
const CO_LOCATED_SEP      = '|';
const isInt = v => typeof v === 'number' && Number.isInteger(v);

// CSV 필드 이스케이프 (RFC 4180): 쉼표·따옴표·개행이 있으면 따옴표로 감싸고 내부 `"`는 `""`.
function csvField(value) {
  if (value === null || value === undefined) return '';
  const s = String(value);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function csvRow(values) {
  return values.map(csvField).join(',');
}

/**
 * `time_jump` 이벤트 배열 → wave → end_time_str 맵.
 *
 * 이벤트의 `wave`는 표시 wave(disp_wave — /continue 의 wave_base가 반영된 값)라 턴 로그의
 * `wave`와 같은 좌표계다. `end_time_str`이 없는(=이 필드 추가 이전에 저장된) 이벤트는
 * 건너뛰어 폴백이 그 wave를 처리하게 둔다.
 *
 * @param {Array<Object>} events - `[{wave, event_type, timestamp, data: {end_time_str, ...}}]`
 * @returns {Map<number, string>}
 */
function buildWaveEndMap(events) {
  const map = new Map();
  for (const evt of (events || [])) {
    // 서버에 time_jump·infection_update 를 함께 요청하므로 여기서 타입을 거른다.
    if (!evt || typeof evt !== 'object' || evt.event_type !== 'time_jump') continue;
    const end = evt.data?.end_time_str;
    if (typeof end !== 'string' || !end) continue;
    // 한 wave에 이벤트가 두 번 실린 경우(재개 등)엔 나중 값이 최신이므로 덮어쓴다.
    map.set(evt.wave ?? 0, end);
  }
  return map;
}

/** `time_jump` 이벤트 → wave → end_elapsed_minutes (buildWaveEndMap과 같은 규칙). */
function buildWaveEndElapsedMap(events) {
  const map = new Map();
  for (const evt of (events || [])) {
    if (!evt || typeof evt !== 'object' || evt.event_type !== 'time_jump') continue;
    const end = evt.data?.end_elapsed_minutes;
    if (!isInt(end)) continue;
    map.set(evt.wave ?? 0, end);
  }
  return map;
}

/** 새 감염 → Map(`agent\0wave` → cause). `.has()`는 new_exposure, 값은 exposure_cause 열. */
function buildNewExposureSet(events) {
  const set = new Map();
  for (const evt of (events || [])) {
    if (!evt || typeof evt !== 'object' || evt.event_type !== 'infection_update') continue;
    const d = evt.data;
    if (!d || typeof d !== 'object' || !EXPOSURE_CAUSES.includes(d.cause)) continue;
    if (typeof d.agent !== 'string' || !d.agent) continue;
    set.set(`${d.agent}\u0000${evt.wave ?? 0}`, d.cause);
  }
  return set;
}

/** `wave_roster` 이벤트 → wave → data (agents가 배열이 아니면 건너뜀, 나중 값이 이김). */
function buildRosterMap(events) {
  const map = new Map();
  for (const evt of (events || [])) {
    if (!evt || typeof evt !== 'object' || evt.event_type !== 'wave_roster') continue;
    const d = evt.data;
    if (!d || typeof d !== 'object' || !Array.isArray(d.agents)) continue;
    map.set(evt.wave ?? 0, d);
  }
  return map;
}

/**
 * 명단 → 엔진 `_compute_contact_groups`와 같은 규칙의 접촉 그룹(2명 이상).
 * ABM/export/csv.py `roster_contact_groups`와 같아야 한다(이동 중은 travel_group끼리만, 외부 공간
 * 제외, 위치 없는 floater는 모든 장소 그룹에 — 장소 그룹이 없으면 floater끼리 한 그룹).
 */
export function rosterContactGroups(agents) {
  const buckets = new Map();
  const travel = new Map();
  const floaters = [];
  for (const a of (agents || [])) {
    if (!a || typeof a !== 'object') continue;
    const key = a.agent || '';
    if (a.traveling === true) {
      const members = Array.isArray(a.travel_group) ? a.travel_group : [];
      const tkey = (members.length ? members : [key]).map(String).sort().join('\u0000');
      if (!travel.has(tkey)) travel.set(tkey, []);
      travel.get(tkey).push(key);
      continue;
    }
    const loc = a.location || '';
    if (a.is_exterior === true) continue;
    if (loc) {
      if (!buckets.has(loc)) buckets.set(loc, []);
      buckets.get(loc).push(key);
    } else {
      floaters.push(key);
    }
  }
  const groups = buckets.size ? [...buckets.values()].map(g => [...g, ...floaters]) : [floaters];
  groups.push(...travel.values());
  return groups.filter(g => g.length >= 2);
}

/** 발화 행(구형식) — 같은 wave·같은 장소의 다른 발화자만 동석으로 친다. */
function legacyRows(ordered, waveStart, waveEnd, waveEndElapsed, newExposure) {
  const present = new Map();
  for (const e of ordered) {
    const loc = e.location;
    if (typeof loc !== 'string' || !loc || e.is_exterior === true) continue;
    const key = `${e.wave ?? 0}\u0000${loc}`;
    if (!present.has(key)) present.set(key, []);
    const names = present.get(key);
    const who = e.speaker ?? '';
    if (!names.includes(who)) names.push(who);
  }
  return ordered.map(e => {
    const w = e.wave ?? 0;
    const speaker = e.speaker ?? '';
    const loc = e.location;
    const status = (typeof e.infection_status === 'string' && e.infection_status) ? e.infection_status : '';
    const coLocated = (typeof loc === 'string' && loc && e.is_exterior !== true)
      ? (present.get(`${w}\u0000${loc}`) || []).filter(n => n !== speaker).sort().join(CO_LOCATED_SEP)
      : '';
    return [
      w, waveStart.get(w) ?? '', waveEnd.get(w) ?? '', speaker, e.location ?? '',
      typeof e.is_exterior === 'boolean' ? String(e.is_exterior) : '',
      status, status ? INFECTIOUS_STATUSES.includes(status) : '',
      isInt(e.elapsed_minutes) ? e.elapsed_minutes : '', waveEndElapsed.get(w) ?? '',
      coLocated, newExposure.has(`${speaker}\u0000${w}`),
    ];
  });
}

/** 명단 형식 렌더링 — ABM/export/csv.py `_render_with_roster`와 같은 규칙. */
function renderWithRoster(entries, roster, waveStart, waveEnd, waveEndElapsed, newExposure) {
  const byWave = new Map();
  for (const e of entries) {
    const w = e.wave ?? 0;
    if (!byWave.has(w)) byWave.set(w, []);
    byWave.get(w).push(e);
  }
  const lines = [csvRow([...CSV_HEADER, ...ROSTER_EXTRA_HEADER, ...TAIL_HEADER])];
  // 구형식 행(기본 12열): acted=true, 이동 2열 빈칸, 끝 다섯 열은 원인만(row[3]=agent, row[0]=wave).
  const legacyTail = row => [...row, true, '', '', '', '', '', '', newExposure.get(`${row[3]}\u0000${row[0]}`) ?? ''];
  const waves = [...new Set([...byWave.keys(), ...roster.keys()])].sort((a, b) => a - b);
  for (const w of waves) {
    const spoken = byWave.get(w) || [];
    const data = roster.get(w);
    if (!data) {
      for (const row of legacyRows(spoken, waveStart, waveEnd, waveEndElapsed, newExposure)) {
        lines.push(csvRow(legacyTail(row)));
      }
      continue;
    }
    const agents = data.agents.filter(a => a && typeof a === 'object');
    const groups = rosterContactGroups(agents);
    const acted = new Set(spoken.map(e => e.speaker ?? ''));
    const startEl = data.start_elapsed_minutes;
    const endEl = data.end_elapsed_minutes;
    const startStr = typeof data.start_time_str === 'string' ? data.start_time_str : '';
    const endStr = typeof data.end_time_str === 'string' ? data.end_time_str : '';
    const day = isInt(data.start_day) ? data.start_day : '';
    const clock = typeof data.start_clock === 'string' ? data.start_clock : '';
    const listed = new Set();
    for (const a of agents) {
      const key = a.agent || '';
      listed.add(key);
      const status = typeof a.status === 'string' ? a.status : '';
      const others = new Set();
      for (const g of groups) if (g.includes(key)) for (const m of g) if (m !== key) others.add(m);
      const traveling = a.traveling === true;
      const group = traveling && Array.isArray(a.travel_group) ? a.travel_group : [];
      lines.push(csvRow([
        w, startStr, endStr, key, a.location || '',
        typeof a.is_exterior === 'boolean' ? String(a.is_exterior) : '',
        status, status ? INFECTIOUS_STATUSES.includes(status) : '',
        isInt(startEl) ? startEl : '', isInt(endEl) ? endEl : '',
        [...others].sort().join(CO_LOCATED_SEP), newExposure.has(`${key}\u0000${w}`),
        acted.has(key), traveling, group.map(String).sort().join(CO_LOCATED_SEP),
        a.agent_status_during ?? '',                          // 12-02 이전 기록 → 빈칸
        a.zone ?? '', day, clock,
        newExposure.get(`${key}\u0000${w}`) ?? '',
      ]));
    }
    // 명단에 없는 발화자(엔진 불변식상 없어야 한다) — 버리지 않고 구형식 행으로 남긴다.
    const stray = spoken.filter(e => !listed.has(e.speaker ?? ''));
    for (const row of legacyRows(stray, waveStart, waveEnd, waveEndElapsed, newExposure)) {
      lines.push(csvRow(legacyTail(row)));
    }
  }
  return lines.join('\r\n') + '\r\n';
}

/**
 * 로그 배열 → 위치 이력 CSV 문자열. 순수 함수(네트워크 접근 없음).
 *
 * @param {Array<Object>} log - `/api/simulation/logs` 응답 (항목: {speaker, wave, time_str, location, is_exterior}).
 * @param {Array<Object>} [events] - `/api/simulation/events?types=time_jump,infection_update,wave_roster` 응답.
 *   생략/빈 배열이면 `wave_end_time`/`elapsed_minutes_end`는 "다음 wave 시작" 폴백으로만
 *   채워지고 `new_exposure`는 전부 false다.
 * @returns {string} CRLF 줄바꿈 CSV (헤더 1행 + 로그 항목당 1행).
 */
export function buildLocationCsv(log, events) {
  const entries = (log || []).filter(e => e && typeof e === 'object');

  // 1) wave → time_str. 같은 wave의 모든 턴은 같은 time_str을 공유하므로 처음 만난 값이면 충분하다.
  //    (앞쪽 항목에 time_str이 없을 수 있어 wave의 첫 항목만 보지 않고 전체를 훑는다.)
  const waveStart = new Map();
  const waveStartElapsed = new Map();
  for (const e of entries) {
    const w = e.wave ?? 0;
    if (!waveStart.has(w) && e.time_str) waveStart.set(w, e.time_str);
    if (!waveStartElapsed.has(w) && isInt(e.elapsed_minutes)) waveStartElapsed.set(w, e.elapsed_minutes);
  }

  // 2) 각 wave의 종료 시각. 우선순위:
  //      (a) time_jump 이벤트의 end_time_str  — 마지막 wave도 채워지는 유일한 경로
  //      (b) 다음 wave의 시작 시각             — 고정 시간 모드/침묵 wave/구버전 run 폴백
  //      (c) 빈 문자열
  //    (a)와 (b)는 엔진 불변식상 같은 값이므로 섞여도 열 값이 흔들리지 않는다.
  const jumpEnd = buildWaveEndMap(events);
  const jumpEndElapsed = buildWaveEndElapsedMap(events);
  const waves = [...new Set(entries.map(e => e.wave ?? 0))].sort((a, b) => a - b);
  const waveEnd = new Map();
  const waveEndElapsed = new Map();
  waves.forEach((w, i) => {
    const next = waves[i + 1];
    const fallback = next === undefined ? '' : (waveStart.get(next) ?? '');
    waveEnd.set(w, jumpEnd.get(w) ?? fallback);
    const fallbackEl = next === undefined ? '' : (waveStartElapsed.get(next) ?? '');
    waveEndElapsed.set(w, jumpEndElapsed.get(w) ?? fallbackEl);
  });

  const newExposure = buildNewExposureSet(events);
  const roster = buildRosterMap(events);
  if (roster.size) return renderWithRoster(entries, roster, waveStart, waveEnd, waveEndElapsed, newExposure);

  // 3) wave 오름차순 정렬(같은 wave 안에서는 원래 턴 순서 유지 — Array.sort는 stable).
  const ordered = entries.slice().sort((a, b) => (a.wave ?? 0) - (b.wave ?? 0));

  // 4) (wave, 장소) → 그 자리에 있던 발화자들(중복 없음, 출력은 이름 오름차순). 장소가 없거나
  //    외부 공간이면 동석으로 치지 않는다(엔진 접촉 판정과 같은 규칙).
  const present = new Map();
  for (const e of ordered) {
    const loc = e.location;
    if (typeof loc !== 'string' || !loc || e.is_exterior === true) continue;
    const key = `${e.wave ?? 0}\u0000${loc}`;
    if (!present.has(key)) present.set(key, []);
    const names = present.get(key);
    const who = e.speaker ?? '';
    if (!names.includes(who)) names.push(who);
  }

  const lines = [csvRow([...CSV_HEADER, ...TAIL_HEADER])];
  for (const e of ordered) {
    const w = e.wave ?? 0;
    const speaker = e.speaker ?? '';
    const loc = e.location;
    const status = (typeof e.infection_status === 'string' && e.infection_status) ? e.infection_status : '';
    const coLocated = (typeof loc === 'string' && loc && e.is_exterior !== true)
      ? (present.get(`${w}\u0000${loc}`) || []).filter(n => n !== speaker).sort().join(CO_LOCATED_SEP)
      : '';
    lines.push(csvRow([
      w,
      waveStart.get(w) ?? '',
      waveEnd.get(w) ?? '',
      speaker,
      e.location ?? '',                                        // 구버전 로그 → ''
      typeof e.is_exterior === 'boolean' ? String(e.is_exterior) : '',  // true / false / ''
      status,                                                  // S/E/P/I/R / ''
      status ? INFECTIOUS_STATUSES.includes(status) : '',      // true / false / ''
      isInt(e.elapsed_minutes) ? e.elapsed_minutes : '',
      waveEndElapsed.get(w) ?? '',
      coLocated,
      newExposure.has(`${speaker}\u0000${w}`),                // true / false
      '', '', '', '',                                           // 상태·구역·일차·시각 미수집
      newExposure.get(`${speaker}\u0000${w}`) ?? '',
    ]));
  }
  return lines.join('\r\n') + '\r\n';
}

/**
 * 현재 실행의 위치 이력을 CSV 파일로 다운로드한다.
 * 로그가 비어 있으면 다운로드하지 않고 알림만 띄운다.
 */
export async function exportLocationHistoryCsv() {
  // 두 요청은 서로 독립이라 병렬로 던진다(markdown.js `fetchAll()` 과 같은 패턴).
  // 이벤트 조회는 실패해도 CSV를 막지 않는다 — wave_end_time 이 폴백 경로로 내려갈 뿐이다.
  // infection_update 는 new_exposure 컬럼용, wave_roster 는 명단 형식(활성 에이전트 전원 행)의 정본 —
  // 타입 필터는 buildLocationCsv 안에서 다시 한다.
  const [logRes, evtRes] = await Promise.all([
    fetch('/api/simulation/logs'),
    fetch('/api/simulation/events?types=time_jump,infection_update,wave_roster').catch(() => null),
  ]);

  if (!logRes.ok) throw new Error(`로그 조회 실패 (HTTP ${logRes.status})`);
  const log = await logRes.json();

  if (!Array.isArray(log) || !log.length) {
    alert('내보낼 로그가 없습니다. 시뮬레이션을 먼저 실행하세요.');
    return;
  }

  let events = [];
  if (evtRes?.ok) {
    try {
      const parsed = await evtRes.json();
      if (Array.isArray(parsed)) events = parsed;
    } catch (e) {
      console.warn('[export] 이벤트 파싱 실패 — 폴백으로 진행합니다.', e);
    }
  }

  const scenarioName = sim.currentScenarioName || '시나리오';
  const filename = safeFilename(`${scenarioName}_${nowTag()}`) + '_locations.csv';
  downloadFile(buildLocationCsv(log, events), filename, 'text/csv;charset=utf-8');
}
