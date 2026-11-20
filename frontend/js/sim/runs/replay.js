// frontend/js/sim/runs/replay.js
// Run replay modal: read-only feed + resume / restart actions.

import { sim, esc, emotionClass } from '../state.js';
import { fmtTime, statusIcon } from '../utils/time.js';
import { applyScenario } from '../scenarios.js';
import { setStatus } from '../run/control.js';
import { renderAgentCards, resetRunState, updateAgentInfection, updateAgentMeetingBadge } from '../run/cards.js';
import { renderHistoricalFeed, resetWaveCardBuffer, mergeFeedStream, buildChannelCard,
         CHANNEL_EVENT_TYPES, historyEntryContext } from '../run/feed.js';
import { buildWaveContext, CONTEXT_EVENT_TYPES } from './wave-context.js';
import { initD3Graph, refreshInfectionStyles } from '../graph/d3.js';
import { initLocationMap, updateAgentInfectionOnMap, setMeetingIntentOnMap } from '../map/d3.js';
import { updateScenarioLabel } from '../views.js';
import { connectSSE } from '../run/sse.js';
import { openExtendDialog, originalEndOf } from '../run/extend-dialog.js';
import { exportRunMarkdown } from '../export/markdown.js';
import { openInterviewPanel, isInterviewable, closeInterviewPanel } from './interview.js';

/**
 * 감염 뱃지를 복원한다. `/load` 응답의 `infection` 스냅샷(서버가 들고 있는 현재
 * `_agent_infection` 상태 그대로)을 우선 쓴다 — 이벤트 재생만으로는 이 run 안에서
 * 한 번도 상태가 안 바뀐 에이전트(특히 /continue로 만들어진 run은 새 run_id를 쓰므로
 * 이전 run의 전이 이벤트를 안 물려받는다)를 복원할 수 없다.
 * `snapshot`이 없으면(구버전 서버) 저장된 `infection_update` 이벤트를 시간순으로
 * 재적용하는 예전 방식으로 폴백한다 — 이 경우 위와 같은 사각지대가 남는다.
 * 실패해도 불러오기 자체에는 영향을 주지 않는다(뱃지만 비어 있게 된다).
 */
async function restoreInfectionBadges(runId, snapshot) {
  try {
    if (snapshot && typeof snapshot === 'object') {
      for (const [agent, entry] of Object.entries(snapshot)) {
        updateAgentInfection({ agent, status: entry.status, cause: entry.cause });
        updateAgentInfectionOnMap(agent);
      }
      refreshInfectionStyles();
      return;
    }
    const res = await fetch(
      `/api/simulation/runs/${encodeURIComponent(runId)}/events?types=infection_update`);
    if (!res.ok) return;
    const events = await res.json();
    for (const evt of events) {
      if (evt.event_type !== 'infection_update' || !evt.data) continue;
      updateAgentInfection(evt.data);
      updateAgentInfectionOnMap(evt.data.agent);
    }
    refreshInfectionStyles();
  } catch (e) {
    console.warn('[replay] 감염 상태 복원 실패:', e);
  }
}

/**
 * 진행 중이던 만남(추격선 + 카드 뱃지)을 복원한다.
 * 만남 lock에는 감염(`/load`의 infection)과 달리 서버 스냅샷이 없으므로, 저장된
 * `meeting_update` 이벤트를 시간순으로 재적용해 "마지막까지 해소되지 않은 lock"만 남긴다
 * (start → 추가, arrived/cancelled → 제거 — 라이브 SSE와 같은 상태 기계).
 * 이 이벤트를 모르는 구버전 실행은 배열이 비어 있어 아무 일도 일어나지 않는다.
 * 실패해도 불러오기 자체에는 영향을 주지 않는다.
 */
async function restoreMeetingIntents(runId) {
  try {
    const res = await fetch(
      `/api/simulation/runs/${encodeURIComponent(runId)}/events?types=meeting_update`);
    if (!res.ok) return;
    const events = await res.json();
    for (const evt of events) {
      if (evt.event_type !== 'meeting_update' || !evt.data) continue;
      setMeetingIntentOnMap(evt.data);
      updateAgentMeetingBadge(evt.data);
    }
  } catch (e) {
    console.warn('[replay] 만남 상태 복원 실패:', e);
  }
}

/**
 * 이력 피드가 대사와 함께 쓰는 저장 이벤트.
 * - 소통 채널(phone_message · door_delivery): 휴대폰 본문·문 너머 전달 사실은 로그에 없고 이 이벤트에만
 *   있다 — 대사와 합쳐 카드로 그린다(feed.js mergeFeedStream).
 * - 문맥(wave_roster · agent_status_change): 대사 머리의 위치·상태·감염 꼬리표(wave-context.js).
 * 저장 형식은 그대로이고, 해당 이벤트가 없는(구버전) 실행은 빈 배열이라 예전과 같다. 실패해도 대사 피드는 그린다.
 */
export async function fetchFeedEvents(runId) {
  const types = [...CHANNEL_EVENT_TYPES, ...CONTEXT_EVENT_TYPES].join(',');
  try {
    const res = await fetch(
      `/api/simulation/runs/${encodeURIComponent(runId)}/events?types=${types}`);
    return res.ok ? await res.json() : [];
  } catch (e) {
    console.warn('[replay] 피드 이벤트(채널·위치 문맥)를 불러오지 못했습니다:', e);
    return [];
  }
}

/** 이력 보기 모달의 대사 항목 하나(읽기 전용 피드). */
export function buildReplayDialogueItem(entry, waveCtx = null) {
  const div = document.createElement('div');
  div.className = 'sim-feed-item';
  const agentObj = sim.agents.find(a => a.name === entry.speaker);
  const icon = agentObj?.icon || '🤖';
  const label = agentObj?.display_name || entry.speaker;
  const actionNote = entry.action_note || '';
  const extraFields = sim.extra_fields || [];
  const metaBadges = extraFields
    .filter(f => f.name !== 'action_note' && entry.meta && entry.meta[f.name] != null)
    .map(f => {
      const val = String(entry.meta[f.name]);
      const cls = f.name === 'emotion' ? emotionClass(val) : 'emotion-neutral';
      return `<span class="sim-feed-badge ${cls}">${esc(val)}</span>`;
    }).join('');
  const { speakerTag, targetsHtml } = historyEntryContext(
    { ...entry, targets: Array.isArray(entry.targets) ? entry.targets : [] }, waveCtx);
  div.innerHTML = `
    <div class="sim-feed-speaker">
      <span class="sim-feed-icon">${esc(icon)}</span>
      <span class="sim-feed-name">${esc(label)}</span>
      ${speakerTag}
      <span class="sim-feed-wave-badge"${entry.time_str ? ` title="${esc(entry.time_str)}"` : ''}>W${entry.wave}</span>
    </div>
    <div class="sim-feed-body">
      <div class="sim-feed-content">${esc(entry.content)}</div>
      ${actionNote ? `<div class="sim-feed-action">*${esc(actionNote)}*</div>` : ''}
      <div class="sim-feed-meta">
        ${metaBadges}
        ${targetsHtml ? `<span class="sim-feed-target">→ ${targetsHtml}</span>` : ''}
      </div>
    </div>`;
  return div;
}

/** 이력 보기 모달 피드 — 대사와 채널 이벤트를 wave 순으로(실시간·불러온 피드와 같은 채널 카드). */
export function renderReplayFeed(feedEl, log, events) {
  const waveCtx = buildWaveContext(events);
  for (const { kind, item } of mergeFeedStream(log, events)) {
    const el = kind === 'channel' ? buildChannelCard(item) : buildReplayDialogueItem(item, waveCtx);
    if (el) feedEl.appendChild(el);
  }
}

export async function openRunReplay(runId, runNum) {
  // 기존 모달 제거 — 인터뷰 패널도 함께 닫는다.
  // (남겨 두면 이전 run_id 를 가리키는 패널이 새 리플레이 위에 떠 있게 된다.)
  document.getElementById('sim-replay-modal')?.remove();
  closeInterviewPanel();

  const [runRes, logRes] = await Promise.all([
    fetch(`/api/simulation/runs/${encodeURIComponent(runId)}`),
    fetch(`/api/simulation/runs/${encodeURIComponent(runId)}/log`),
  ]);
  if (!runRes.ok || !logRes.ok) { alert('대화 기록을 불러오지 못했습니다.'); return; }

  const run = await runRes.json();
  const log = await logRes.json();
  const feedEvents = await fetchFeedEvents(runId);
  const channelEvents = feedEvents.filter(e => CHANNEL_EVENT_TYPES.includes(e?.event_type));

  // config_json 파싱 (빈 객체면 재시작 불가)
  let parsedConfig = null;
  try {
    const c = JSON.parse(run.config_json || '{}');
    if (c.agents && c.agents.length) parsedConfig = c;
  } catch (_) {}

  // 인터뷰 진입점 — config 스냅샷이 있고(없으면 API가 400) 종료된 실행일 때만(아니면 409).
  // 진행 중인 실행에서는 버튼을 비활성 상태로 남겨 왜 못 하는지 알 수 있게 한다.
  // 이어서 실행으로 만들어진 run 은 wave 번호가 누적(start_wave..start_wave+total_waves).
  // 구버전 row 는 start_wave 가 0/null 이라 기존처럼 per-run 개수만 보여준다.
  const startWave = run.start_wave || 0;
  const waveLabel = startWave > 0 && run.total_waves > 0
    ? `W${startWave}–${startWave + run.total_waves} (${run.total_waves}wave)`
    : `${run.total_waves}wave`;

  const canInterview   = !!parsedConfig && isInterviewable(run);
  const showInterview  = !!parsedConfig;
  const interviewTitle = canInterview
    ? '이 실행의 에이전트에게 사후 질문하기'
    : '시뮬레이션이 진행 중입니다. 종료된 뒤에 인터뷰할 수 있습니다.';

  const modal = document.createElement('div');
  modal.id = 'sim-replay-modal';
  modal.className = 'sim-replay-modal-overlay';
  modal.innerHTML = `
    <div class="sim-replay-modal-box">
      <div class="sim-replay-header">
        <div class="sim-replay-title">
          <span class="sim-replay-run-badge">#${runNum}</span>
          <span>${esc(run.scenario_name || '직접 실행')}</span>
          <span class="sim-replay-status">${statusIcon[run.status] || run.status}</span>
          <span class="sim-replay-meta">${fmtTime(run.started_at, { includeYear: true })} · ${waveLabel} · ${run.total_turns}turn</span>
        </div>
        <div class="sim-replay-actions">
          ${showInterview ? `<button id="sim-replay-interview-btn" class="sim-ctrl-btn settings sim-itv-open-btn" style="font-size:12px;padding:4px 10px" title="${esc(interviewTitle)}" ${canInterview ? '' : 'disabled'}>🎤 인터뷰</button>` : ''}
          ${parsedConfig ? `<button id="sim-replay-resume-btn" class="sim-ctrl-btn continue" style="font-size:12px;padding:4px 10px">↩ 이어서</button>` : ''}
          ${parsedConfig ? `<button id="sim-replay-restart-btn" class="sim-ctrl-btn settings" style="font-size:12px;padding:4px 10px">이력 불러오기</button>` : ''}
          ${log.length   ? `<button id="sim-replay-md-btn" class="sim-ctrl-btn settings" style="font-size:12px;padding:4px 10px">📥 MD</button>` : ''}
          <button id="sim-replay-close-btn" class="sim-ctrl-btn settings" style="font-size:12px;padding:4px 10px">✕ 닫기</button>
        </div>
      </div>
      <div class="sim-replay-feed" id="sim-replay-feed">
        ${log.length === 0 && channelEvents.length === 0 ? '<div class="sim-feed-empty-msg">저장된 대화 기록이 없습니다.</div>' : ''}
      </div>
    </div>`;

  document.body.appendChild(modal);

  // 피드 렌더링
  const feedEl = document.getElementById('sim-replay-feed');
  renderReplayFeed(feedEl, log, feedEvents);

  // MD 내보내기
  document.getElementById('sim-replay-md-btn')?.addEventListener('click', async () => {
    const btn = document.getElementById('sim-replay-md-btn');
    if (btn) { btn.disabled = true; btn.textContent = '...'; }
    try {
      await exportRunMarkdown(runId, run, log);
    } catch (e) {
      console.error('[replay] MD 내보내기 실패:', e);
      alert(`MD 내보내기 실패: ${e.message}`);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '📥 MD'; }
    }
  });

  // 인터뷰 — 리플레이 모달 위에 겹쳐 연다 (리플레이는 그대로 유지)
  if (canInterview) {
    document.getElementById('sim-replay-interview-btn')?.addEventListener('click', () => {
      openInterviewPanel(runId, runNum, run, parsedConfig.agents);
    });
  }

  // 닫기 — 위에 겹쳐 뜬 인터뷰 패널도 함께 정리한다.
  const closeReplay = () => { closeInterviewPanel(); modal.remove(); };
  document.getElementById('sim-replay-close-btn').addEventListener('click', closeReplay);
  modal.addEventListener('click', e => { if (e.target === modal) closeReplay(); });

  // 이어서 실행 — 에이전트 메모리 복원 후 이어서
  const resumeBtn = document.getElementById('sim-replay-resume-btn');
  if (resumeBtn && parsedConfig) {
    resumeBtn.addEventListener('click', async () => {
      // 연장 조건 — 원래 시나리오의 종료 조건은 다시 쓰지 않는다(docs/decisions.md 2026-11-20).
      const extend = await openExtendDialog({
        currentElapsed: Number.isFinite(run.elapsed_minutes) ? run.elapsed_minutes : null,
        startTime: parsedConfig.sim_start_time || '09:00',
        originalEnd: originalEndOf(parsedConfig),
      });
      if (!extend) return;
      resumeBtn.disabled = true;
      resumeBtn.textContent = '복원 중...';
      const res = await fetch(`/api/simulation/resume/${encodeURIComponent(runId)}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(extend),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(`재개 실패: ${err.detail || '서버 오류'}`);
        resumeBtn.disabled = false;
        resumeBtn.textContent = '↩ 이어서';
        return;
      }
      // 설정 반영 (에이전트 카드 등 UI 동기화)
      applyScenario({ id: run.scenario_id, name: run.scenario_name || '', config: parsedConfig });
      const data = await res.json().catch(() => ({}));
      // 실행 교체 — 화면에 남아 있던 다른 실행의 상태를 비운 뒤 카드를 그린다.
      resetRunState();
      renderAgentCards();
      // 이전 실행의 상호작용 그래프도 비운다 — 화면 복귀는 ensureD3Graph()라 그래프를
      // 지우지 않으므로, 여기서 비우지 않으면 다른 실행의 엣지가 계속 남는다.
      initD3Graph();
      // 재개 시나리오의 location_graph로 지도를 다시 세운다 (아바타는 설정상의 초기 위치에서
      // 시작하고, 이후 agent_move 이벤트로 실제 위치를 따라간다 — 에이전트 카드와 동일한 기준).
      initLocationMap();
      // 감염·면역 뱃지 복원 — /resume 응답의 infection 스냅샷(저장 상태 기준, /load 와 같은 형식·같은 헬퍼).
      // 카드·그래프·지도를 다 세운 뒤(/load 와 같은 순서). 없으면(구버전 서버) 저장된 infection_update
      // 재생으로 폴백한다.
      await restoreInfectionBadges(runId, data.infection);
      // 저장된 만남 lock 복원 — 엔진은 `meeting_target`을 이어받지만 meeting_update는
      // "이전 웨이브 대비 변화"만 보내므로, 재개 직후에는 살아있는 lock이 다시 오지
      // 않을 수 있다. SSE를 붙이기 전에 채워두면 이후 해소 이벤트와도 맞물린다.
      await restoreMeetingIntents(runId);
      closeReplay();

      // /resume 는 과거 피드를 복원하지 않는다(renderHistoricalFeed 미호출). 깨끗한
      // 슬레이트로 시작해야, 이전 /load 세션이 남긴 stale _currentWave 가 재개 run 의
      // 첫 wave_start(누적값, 예: W13) divider 생성을 `wave > _currentWave` 비교로
      // 막는 일이 없다. wave 는 이제 백엔드가 누적으로 emit 하므로 오프셋 계산은 불필요.
      document.getElementById('sim-feed').innerHTML =
        '<div id="sim-feed-empty">이어서 실행 준비 중...</div>';
      resetWaveCardBuffer();
      document.getElementById('sim-turn-text').textContent = '대기 중';

      setStatus('running');
      connectSSE();
    });
  }

  // 이력 불러오기 — 에이전트 메모리·피드 복원 후 '이어서' 준비 상태로
  const restartBtn = document.getElementById('sim-replay-restart-btn');
  if (restartBtn && parsedConfig) {
    restartBtn.addEventListener('click', async () => {
      restartBtn.disabled = true;
      restartBtn.textContent = '불러오는 중...';

      const res = await fetch(`/api/simulation/load/${encodeURIComponent(runId)}`, { method: 'POST' });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(`불러오기 실패: ${err.detail || '서버 오류'}`);
        restartBtn.disabled = false;
        restartBtn.textContent = '이력 불러오기';
        return;
      }
      const data = await res.json();

      // 시나리오 설정 반영 (sim.* 상태 업데이트)
      applyScenario({ id: run.scenario_id, name: run.scenario_name || '', config: parsedConfig });

      // 에이전트 카드 · 그래프 · 위치 지도 초기화 — 시나리오 설정의 초기 위치가
      // 아니라 이 run이 저장한 실제 위치로 세운다(data.agent_locations). 안 그러면
      // "불러왔더니 위치가 리셋된 것처럼 보이는" 문제가 생긴다 — /load는 스레드
      // 없이 이 응답 안에서 이미 복원이 끝나 있으므로 곧바로 쓸 수 있다.
      // 실행 교체이므로 이전 실행 상태를 먼저 비운다(감염·만남은 아래에서 이 run 기준으로 복원).
      resetRunState();
      renderAgentCards(data.agent_locations);
      initD3Graph();
      initLocationMap(data.agent_locations);

      // 과거 대화 피드 복원 — 휴대폰·문 너머 채널 이벤트를 대사와 합쳐 그린다.
      renderHistoricalFeed(data.log, await fetchFeedEvents(runId));

      // 감염 뱃지 복원 — /load 응답의 infection 스냅샷을 우선 쓰고, 구버전 서버라
      // 그 필드가 없으면 저장된 infection_update 이벤트 재생으로 폴백한다.
      await restoreInfectionBadges(runId, data.infection);

      // 진행 중이던 만남(추격선 + "→ 목표" 뱃지) 복원 — 저장된 meeting_update 재생.
      await restoreMeetingIntents(runId);

      // 시뮬레이션 뷰 표시 (설정창 닫기)
      document.getElementById('sim-settings-view').classList.add('sim-hidden');
      document.getElementById('sim-view').classList.remove('sim-hidden');
      updateScenarioLabel();

      // status='done' → '이어서' 버튼 활성화
      setStatus('done');

      modal.remove();
    });
  }
}
