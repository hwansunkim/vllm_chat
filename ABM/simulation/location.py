import heapq
import logging
from collections import defaultdict, deque

logger = logging.getLogger(__name__)

# zone 없는 노드의 "이동 구역" 키 접두사 — 실제 zone 이름(사용자 입력 문자열)과
# 충돌하지 않도록 NUL 문자로 시작한다. 경계 판정 전용(인지 판정에는 쓰지 않는다).
_ZONELESS_TRAVEL_PREFIX = "\0place:"


class _LocationMixin:
    """위치 그래프, BFS 경로 탐색, 상황 컨텍스트 관련 메서드."""

    def _expand_zone_edges(self, raw_nodes: list[dict]) -> None:
        """connects_to 의 zone 참조를 노드 레벨 엣지로 전개.

        외부 노드 X 의 raw connects_to 에 zone Z(입구 E, 내부 노드 집합 N)가 있으면:
        - 진입: X -> E 엣지 추가 (바깥에서 들어오면 입구를 거침)
        - 탈출: N 의 **모든** 내부 노드 -> X 엣지 추가 (구역 안 어디서든 1홉 탈출)
        E -> X 는 탈출 루프가 자동 추가(E 도 내부 노드) → X <-> E 대칭 + 나머지
        내부 노드는 X 로 단방향 탈출, 복귀는 X -> E -> ... -> 내부.

        전개 후 self._location_graph 는 여전히 순수 노드 인접 리스트라
        _get_adjacent/_build_situation_context/인지 로직 전부 무변경. 단 탈출 엣지
        때문에 순수 BFS 는 입구에서 먼 방끼리의 이동을 바깥으로 돌리므로
        _find_path 는 zone 이 있으면 경계 횡단 수를 먼저 줄인다(_find_path_zoned).
        zone 이 하나도 없으면 완전한 no-op — flat 그래프는 바이트 단위로 동일하다.
        """
        if not self._location_zone:
            return

        zone_names = set(self._location_zone.values())
        zone_nodes: dict[str, list[str]] = defaultdict(list)
        for loc, z in self._location_zone.items():
            zone_nodes[z].append(loc)

        known_node_names = {n.get("name", "") for n in raw_nodes}

        def _add(a: str, b: str) -> None:
            if a == b or a not in self._location_graph:
                return
            if b not in self._location_graph[a]:
                self._location_graph[a].append(b)

        for node in raw_nodes:
            x = node.get("name", "")
            if not x or x not in self._location_graph:
                continue
            for target in list(node.get("connects_to", [])):
                if target in self._location_graph:
                    continue  # 실존 노드 엣지 — 노드 우선(_is_location_name 선례)
                if target not in zone_names:
                    # zone 도 노드도 아닌 미해결 참조는 건드리지 않는다(기존 동작 유지).
                    if target not in known_node_names:
                        logger.warning(f"[zone 전개] connects_to 미해결: '{x}' -> '{target}'")
                    continue
                # 여기부터 target 은 zone 이름 — 노드 인접 리스트에서 걷어낸다.
                if target in self._location_graph[x]:
                    self._location_graph[x].remove(target)
                if self._location_zone.get(x) == target:
                    logger.warning(f"[zone 전개] 자기 구역 참조 무시: '{x}' -> '{target}'")
                    continue
                entry = self._zone_entry.get(target)
                if entry is None:
                    logger.warning(
                        f"[zone 전개] '{x}' -> '{target}': 해당 zone 에 입구 노드가 "
                        f"없어 무시(is_zone_entry 지정 필요)"
                    )
                    continue
                _add(x, entry)  # 진입
                for interior in zone_nodes.get(target, []):
                    _add(interior, x)  # 탈출 (E 포함)

    # ── 경계 통과 판정 (이동 시간·경유지·경로 비용 공통) ──────────────────────

    def _travel_zone(self, node: str) -> str:
        """이동 시간 판정용 "유효 구역" — zone이 있으면 그 zone, 없으면 노드 자신.

        zone을 쓰는 지도에서 zone 없는 장소(회사·고등학교·동네 등)는 **각자 독립된
        구역**이다. 그래서 zone 없는 장소끼리 직접 hop해도 경계를 넘는다(이동 시간).
        지도 밖 노드(빈 문자열 포함)는 예전처럼 '' — 위치 미설정 에이전트의 첫 이동
        판정을 바꾸지 않는다.

        **인지(awareness) 판정에는 쓰지 않는다** — 같은 zone의 다른 방 사람을 아는
        규칙은 실제 zone 문자열(`_location_zone`)로만 비교한다. zone 없는 장소의
        사람끼리 서로를 인지하게 되면 안 된다.
        """
        zone = self._location_zone.get(node, "")
        if zone:
            return zone
        if node and node in self._location_graph:
            return _ZONELESS_TRAVEL_PREFIX + node
        return ""

    def _crosses_boundary(self, a: str, b: str) -> bool:
        """a→b hop이 구역 경계를 넘는가. zone을 전혀 안 쓰는 지도는 항상 False.

        runner `_move_one_hop`(이동 시간), journey `_is_zone_boundary`(경유지),
        `_find_path_zoned`(경로 비용)가 함께 쓰는 단일 기준이다.
        """
        if not self._location_zone:
            return False
        # 지도 밖 위치(빈 값·그래프에 없는 이름)가 낀 hop은 예전 zone 문자열 비교를 그대로
        # 쓴다 — 위치 미설정 에이전트가 zone 없는 장소로 가는 첫 이동은 즉시, zone 안 장소로
        # 가는 첫 이동은 경계(이동 시간)였던 기존 동작을 보존한다(Codex 리뷰 P2-1).
        if a not in self._location_graph or b not in self._location_graph:
            return self._location_zone.get(a, "") != self._location_zone.get(b, "")
        return self._travel_zone(a) != self._travel_zone(b)

    def _find_path(self, start: str, goal: str) -> list[str]:
        """최단 경로. 시작 제외, 목표 포함.

        그래프 없음 → [goal] (하위 호환 직접 이동).
        그래프 있는데 goal이 지도 밖 → [] (이동 무시).

        zone 을 안 쓰는 지도는 예전 그대로 BFS(hop 수 최소). zone 을 쓰면
        **(zone 경계 횡단 수, hop 수)** 사전순 최소 경로다(`_find_path_zoned`).
        """
        if start == goal:
            return []
        if not self._location_graph:
            return [goal]  # 그래프 미설정 → 직접 이동 (하위 호환)
        if goal not in self._location_graph:
            return []  # 지도에 없는 목적지 → 이동 무시
        if start not in self._location_graph:
            return [goal]  # 시작 위치가 지도 밖인 예외 상황 → 직접 이동
        if self._location_zone:
            return self._find_path_zoned(start, goal)
        visited = {start}
        q = deque([(start, [])])
        while q:
            node, path = q.popleft()
            for nb in self._location_graph.get(node, []):
                new_path = path + [nb]
                if nb == goal:
                    return new_path
                if nb not in visited:
                    visited.add(nb)
                    q.append((nb, new_path))
        return []  # 연결 경로 없음 → 이동 무시

    def _find_path_zoned(self, start: str, goal: str) -> list[str]:
        """zone 지도용 최단 경로 — zone 경계를 **덜 넘는** 길이 먼저, 그다음 hop 수.

        순수 BFS(hop 수 최소)는 zone 탈출 엣지(`_expand_zone_edges` — 구역 안 어디서든
        바깥으로 1홉) 때문에 입구에서 먼 방끼리의 이동을 **바깥으로 돌아가게** 만든다:
        안방화장실→거실이 집 안 3홉([드레스룸, 안방, 거실]) 대신 [고등학교, 거실]
        2홉이 되어, 집 안 이동이 두 번의 zone 이동(각 10~20분 traveling)으로 둔갑한다.
        경계 hop 은 실제로 시간이 드는 이동이라 먼저 최소화한다. 지도(엣지)는 그대로다.

        동률 처리는 BFS 와 같다 — (횡단, hop, 발견 순서) 힙이라 경계를 안 넘는
        구간에서는 먼저 발견된 부모를 유지한다. 도달 불가면 [].
        """
        best: dict[str, tuple[int, int]] = {start: (0, 0)}
        parent: dict[str, str] = {}
        seq = 0
        heap: list[tuple[int, int, int, str]] = [(0, 0, seq, start)]
        while heap:
            crossings, hops, _, node = heapq.heappop(heap)
            if best.get(node) != (crossings, hops):
                continue  # 더 나은 값으로 갱신된 낡은 항목
            if node == goal:
                break
            for nb in self._location_graph.get(node, []):
                step = 1 if self._crosses_boundary(node, nb) else 0
                cost = (crossings + step, hops + 1)
                if nb not in best or cost < best[nb]:
                    best[nb] = cost
                    parent[nb] = node
                    seq += 1
                    heapq.heappush(heap, (cost[0], cost[1], seq, nb))
        if goal not in best:
            return []  # 연결 경로 없음 → 이동 무시
        path = [goal]
        while path[-1] in parent and parent[path[-1]] != start:
            path.append(parent[path[-1]])
        path.reverse()
        return path

    def _get_adjacent(self, location: str) -> list[str]:
        """현재 위치에서 이동 가능한 인접 장소 목록."""
        return list(self._location_graph.get(location, []))

    def _get_or_assign_stranger_id(self, observer_key: str, target_key: str) -> str:
        """observer가 target을 처음 보는 경우 stranger_N ID를 할당, 이미 있으면 기존 ID 반환.

        ThreadPoolExecutor 워커에서 동시에 불리므로 전체 read-modify-write를 락으로
        직렬화한다 (번호 중복/누락 방지).
        """
        with self._stranger_lock:
            self._stranger_map.setdefault(observer_key, {})
            self._stranger_rmap.setdefault(observer_key, {})
            if target_key in self._stranger_rmap[observer_key]:
                return self._stranger_rmap[observer_key][target_key]
            # 복원된 map에 번호 공백이 있어도 기존 ID를 덮어쓰지 않도록 빈 번호를 찾는다.
            n = len(self._stranger_map[observer_key]) + 1
            while f"stranger_{n}" in self._stranger_map[observer_key]:
                n += 1
            sid = f"stranger_{n}"
            self._stranger_map[observer_key][sid] = target_key
            self._stranger_rmap[observer_key][target_key] = sid
            return sid

    def _appearance_scene_msg(
        self, subject_key: str, observer_key: str, display: str, description: str
    ) -> str:
        """외모 변경 씬 메시지를 관찰자의 인지 상태에 맞춰 구성.

        아는 사이면 실명, 모르는 사이면 stranger_N ID로 익명화한다. 이동 씬 메시지
        (runner.py의 도착/이탈)가 쓰는 knowledge 분기와 같은 규칙이다. 예전엔 외모
        변경만 이 분기가 없어, 처음 보는 사이인데도 실명이 그대로 노출됐다.

        이동 알림과 달리 stranger_N ID를 함께 싣는 이유: 외모 변경은 본질적으로
        "같은 사람인데 모습이 바뀌었다"는 **동일인 연속성** 통보다. 낯선 이가 여럿인
        자리에서 ID가 없으면 관찰자는 누가 변했는지 특정할 수 없고, 새 사람이
        나타났다고 오인한다. `[현재 상황]` 블록(_build_situation_context)도 같은 ID로
        낯선 이를 나열하므로 두 정보가 서로 맞물린다.
        """
        if subject_key in self._agent_knowledge.get(observer_key, set()):
            return f"[씬] {display}의 외모가 변했다: {description}"
        sid = self._get_or_assign_stranger_id(observer_key, subject_key)
        return f'[씬] 낯선 이(ID: "{sid}")의 외모가 변했다: {description}'

    # ── 관찰자별 "마지막으로 본 외모" (재회 알림) ─────────────────────────────
    #
    # `_seen_visual[observer][subject]` = observer가 subject의 외모를 **마지막으로
    # 실제 인지한** 묘사. 외모 변경 씬은 변경 순간 같은 방 사람에게 1회만 가므로,
    # 그 자리에 없던 사람(안방에서 갈아입은 아빠를 거실에서 다시 만난 가족)은 영영
    # 모르고, 아는 사이는 [이 자리의 사람들]에 외모가 안 나와 알 길이 없었다.
    # 기록 시점: 변경 순간 같은 방 씬(runner/events), 낯선 이 도착 알림(외모 동봉),
    # 턴 시작 시 재회 판정(`_reunion_appearance_notices` → 턴 성공 시 커밋).
    # 미기록 = "처음 봄" — 알림 없이 조용히 기록만 한다(첫 만남은 도착 알림·
    # [이 자리의 사람들]이 담당). 시작 시드는 `_seed_seen_visual`.

    def _mark_seen(self, observer_key: str, subject_key: str, visual: str) -> None:
        """observer가 subject의 외모 `visual`을 방금 인지했다고 기록."""
        v = (visual or "").strip()
        if v:
            self._seen_visual.setdefault(observer_key, {})[subject_key] = v

    def _seed_seen_visual(self, observers=None) -> None:
        """시작 시점 seen 시드 — 아는 사이 + 같은 방(외부 공간 제외) 쌍을 현재 외모로.

        아는 사이는 시나리오 시작 외모를 "평소 모습"으로 이미 안다고 본다 — 시드가
        없으면 시작부터 다른 방에 있던 가족의 첫 변화가 "처음 봄"으로 묻혀 재회
        알림이 안 나간다. 모르는 사이는 같은 방에서 시작할 때만(이미 보고 있음).
        `observers`를 주면 그 관찰자 행만 다시 만든다(구 스냅샷 복원 폴백).
        """
        keys = list(self.agents) if observers is None else list(observers)
        for obs in keys:
            row: dict[str, str] = {}
            obs_loc   = self._agent_location.get(obs, "")
            knowledge = self._agent_knowledge.get(obs, set())
            for subj in self.agents:
                if subj == obs:
                    continue
                visual = (self._agent_visual.get(subj) or "").strip()
                if not visual:
                    continue
                subj_loc = self._agent_location.get(subj, "")
                same_room = (
                    obs_loc and obs_loc == subj_loc
                    and obs_loc not in self._exterior_locations
                )
                if subj in knowledge or same_room:
                    row[subj] = visual
            self._seen_visual[obs] = row

    def _reunion_appearance_notices(
        self, observer_key: str, now_elapsed: int
    ) -> tuple[list[dict], dict[str, str]]:
        """턴을 받은 관찰자가 지금 같은 방에서 보는 사람 중, 마지막으로 본 외모와
        달라진 사람의 1회 씬 알림을 만든다. **부작용 없음**(stranger_N 할당 제외) —
        반환한 갱신분은 턴이 성공했을 때 `_commit_seen`으로 반영한다(LLM 실패로
        incoming이 롤백되면 알림도 다음 턴에 다시 나간다).

        동석 판정은 `_compute_wave_targets`와 같다(외부 공간·양쪽 traveling 제외).
        관찰자가 잠들어 있으면(sleep) 아무것도 보지 못한 것으로 두고 기록도 미룬다.
        """
        st = self._agent_active_status(observer_key, now_elapsed)
        if st is not None and st.get("state") in ("sleep", "traveling"):
            return [], {}
        known, strangers = self._compute_wave_targets(observer_key)
        subjects = list(known) + [real for _, real, _ in strangers]
        seen = self._seen_visual.get(observer_key, {})
        msgs: list[dict] = []
        updates: dict[str, str] = {}
        for subj in subjects:
            cur = (self._agent_visual.get(subj) or "").strip()
            if not cur:
                continue
            prev = seen.get(subj)
            if prev == cur:
                continue
            updates[subj] = cur
            if prev is None:
                continue  # 처음 봄 — 조용히 기록만
            msgs.append({
                "speaker": "씬", "action_note": "",
                "content": self._reunion_appearance_msg(subj, observer_key, cur),
            })
        return msgs, updates

    def _commit_seen(self, observer_key: str, updates: dict[str, str]) -> None:
        for subj, visual in (updates or {}).items():
            self._mark_seen(observer_key, subj, visual)

    # ── 압축 전(raw) 메모리의 시간 앵커 ───────────────────────────────────────
    #
    # 압축된 구조화 기억은 `format_sim_day_period` 헤더로 "며칠차 언제 일인지"를
    # 이미 알지만, 아직 압축되지 않은 최근 대화(raw 메모리)에는 시간 정보가 전혀
    # 없다 — `elapsed_minutes`는 내부적으로만 붙고 `Agent.build_messages()`가 LLM
    # 호출 직전에 벗겨낸다. 그래서 "그게 언제 있었던 일인지"를 알 방법이 없었다.
    # 매 메시지에 타임스탬프를 붙이지는 않는다(엔진이 매 wave 끝에 시계를
    # 갱신하므로 "바뀌면 기록"이 곧 "매번 기록"이다). 큰 점프·자정 경계에서만
    # 라벨 한 줄을 남긴다.
    #
    # 문구는 문장이 아니라 **라벨**이다("지금은 ~입니다" 같은 현재형 서술은 이
    # 줄이 과거가 된 뒤 다시 읽힐 때 시제가 꼬인다). 압축 헤더와 같은 스타일이다.

    def _time_anchor_notice(
        self, agent_key: str, now_elapsed: int
    ) -> tuple[list[dict], int | None]:
        """이 에이전트의 raw 메모리에 시간 경과 마커를 조건부로 만든다.

        **부작용 없음** — 반환한 커밋값은 턴이 성공했을 때만 `_commit_time_anchor`
        로 반영한다(`_reunion_appearance_notices`와 같은 실패-안전 패턴: LLM 실패로
        incoming 이 롤백되면 이 판정도 다음 턴에 다시 일어난다).

        설정이 꺼져 있으면 추적 dict 를 건드리지 않고 아무것도 하지 않는다 —
        나중에 켜져도 그 순간부터 새로 시작한다.

        추적 dict 에서 이 에이전트를 처음 보는 거면(첫 턴) 마커 없이 조용히 시드만
        한다 — `_seen_visual`의 "처음 봄 = 알림 없이 기록만"과 같은 규칙이다.
        비교할 과거 시점이 없는데 마커를 만들 이유가 없다.

        그 외에는 마지막 커밋 시점(= 그 에이전트가 마지막으로 턴을 받은 때) 이후
        자정을 넘었으면 문턱값과 무관하게, 아니면 경과분이 문턱값 이상일 때만
        마커를 만든다. 어느 쪽이든 커밋값은 항상 `now_elapsed`다 — 다음 판정
        기준이 "이 에이전트가 마지막으로 턴을 받은 시점부터의 간격"이어야 하기
        때문이다(자주 발화하는 에이전트는 매번 짧은 간격으로 리셋되어 마커가 거의
        안 붙고, 한동안 조용했던 에이전트가 돌아오면 그 공백이 그대로 잡힌다).

        **문턱값 0 = 경과분 조건 자체를 끈다**(자정 경계에서만 기록). `>=` 비교만
        두면 0 은 "항상 참"이 되어 매 턴 마커가 붙는데, 그건 이 기능이 애초에
        피하려던 "바뀌면 기록 = 매번 기록" 실패 모드다. UI·스키마·문서가 모두 0을
        "자정 경계에서만"으로 약속하고 `page.js`가 0을 기본값으로 되돌리지 않고
        보존하므로(사용자가 실제로 넣을 수 있는 값) 여기서 명시적으로 걸러낸다.
        """
        if not self._memory_time_anchor_enabled:
            return [], None
        last = self._agent_time_anchor_seen.get(agent_key)
        if last is None:
            return [], now_elapsed
        now_total   = self._sim_start_minutes + now_elapsed
        last_total  = self._sim_start_minutes + last
        crossed_day = now_total // (24 * 60) > last_total // (24 * 60)
        thr         = self._memory_time_anchor_threshold_minutes
        big_jump    = thr > 0 and (now_elapsed - last) >= thr
        if not crossed_day and not big_jump:
            return [], now_elapsed
        tag   = "[날짜 변경]" if crossed_day else "[시간]"
        label = self._time_anchor_label(now_total)
        return [{"speaker": "씬", "action_note": "", "content": f"{tag} {label}"}], now_elapsed

    def _commit_time_anchor(self, agent_key: str, value: int | None) -> None:
        if value is not None:
            self._agent_time_anchor_seen[agent_key] = value

    def _time_anchor_label(self, total_min: int) -> str:
        """'N일차 요일 오전/오후 N시 M분' — 매 턴 [현재 시각]과 같은 `_format_time_str`
        라벨이다(일차 포함). 일차 공식은 `_constants.format_sim_day_period`와 **정확히
        같아야** 한다(`day_offset + 1`) — 다르면 압축 헤더와 이 라벨이 몇 주 뒤 서로
        다른 날짜를 가리킨다.
        """
        return self._format_time_str(total_min)

    def _reunion_appearance_msg(
        self, subject_key: str, observer_key: str, description: str
    ) -> str:
        """재회 알림 문구 — 이름 표기는 `_appearance_scene_msg`와 같은 규칙."""
        if subject_key in self._agent_knowledge.get(observer_key, set()):
            display = self._key_to_alias.get(subject_key, subject_key)
            return f"[씬] 다시 보니 {display}의 모습이 달라져 있다: {description}"
        sid = self._get_or_assign_stranger_id(observer_key, subject_key)
        return f'[씬] 다시 보니 낯선 이(ID: "{sid}")의 모습이 달라져 있다: {description}'

    def _action_scene_msg(
        self, subject_key: str, observer_key: str, display: str, action_note: str
    ) -> str:
        """독백 턴의 **행동**을 같은 방 사람에게 보여줄 씬 메시지.

        `perception_mode == "spatial"` 전용이다. 혼잣말(target=self/system)은 대사가
        들리지 않지만 몸으로 한 일은 같은 공간에 있으면 보인다 — "남편이 이미 밥을
        먹었다"를 아내가 모른 채 같은 안내를 반복하는 문제를 막는 채널이다.

        이름 표기는 `_appearance_scene_msg`와 **정확히 같은 규칙**이다: 아는 사이면
        실명, 아니면 `stranger_N`. 낯선 이가 여럿인 자리에서 누가 한 행동인지
        특정할 수 있어야 `[현재 상황]` 블록의 ID와 맞물린다.
        """
        if subject_key in self._agent_knowledge.get(observer_key, set()):
            return f"[씬] {display}: {action_note}"
        sid = self._get_or_assign_stranger_id(observer_key, subject_key)
        return f'[씬] 낯선 이(ID: "{sid}"): {action_note}'

    def _compute_wave_targets(self, agent_key: str):
        """현재 위치 기준 대화 가능 에이전트 계산.

        Returns (known: list[str], strangers: list[tuple[stranger_id, real_key, visual]])
        위치가 설정된 경우에만 필터링, 미설정 시 기존 동작.
        외부 공간에 있는 에이전트는 서로를 볼 수 없음.

        `traveling`(zone 경계 이동 중) 상태인 에이전트는 `_agent_location`이 이미
        목적지를 가리키고 있어도 아직 그 방에 없는 것과 같다 — 본인이 이동 중이면
        아무도 안 보이고(전원 제외), 남이 이동 중이면 raw 위치만 보고 "이미
        도착했다"고 오인해 목록에 넣지 않는다(`_same_room`과 같은 원칙, 여기선
        `[현재 상황]`의 아는 사람/타깃 목록 계산이라 별도 구현이다).
        """
        now         = self._current_elapsed_minutes(self.completed_waves)
        my_loc      = self._agent_location.get(agent_key, "")
        is_exterior = my_loc in self._exterior_locations
        if is_exterior or self._agent_traveling(agent_key, now):
            return [], []  # 외부 공간 또는 본인이 이동 중 — 아무도 보이지 않음

        knowledge = self._agent_knowledge.get(agent_key, set())
        known:     list[str]                    = []
        strangers: list[tuple[str, str, str]]   = []
        for other_key in self.active_agents:
            if other_key == agent_key:
                continue
            if self._agent_traveling(other_key, now):
                continue  # 상대가 이동 중 — 아직 그 방에 없다
            other_loc = self._agent_location.get(other_key, "")
            if other_loc in self._exterior_locations:
                continue  # 외부 공간에 있는 에이전트는 내부에서 보이지 않음
            if my_loc and other_loc and my_loc != other_loc:
                continue
            if other_key in knowledge:
                known.append(other_key)
            else:
                sid    = self._get_or_assign_stranger_id(agent_key, other_key)
                visual = self._agent_visual.get(other_key, "") or self._key_to_alias.get(other_key, other_key)
                strangers.append((sid, other_key, visual))
        return known, strangers

    def _has_reachable_partner(self, agent_key: str) -> bool:
        """이 에이전트가 지금 대화할 수 있는 다른 활성 에이전트가 있는가.

        `_compute_wave_targets` 와 같은 판정(같은 장소 · 외부 공간 격리)을 쓴다.
        위치를 안 쓰는 레거시 시나리오에서는 항상 전원이 보이므로 True.
        디렉터의 [고립된 에이전트] 목록(system.py)이 쓴다.
        """
        known, strangers = self._compute_wave_targets(agent_key)
        return bool(known or strangers)

    def _compute_zone_awareness(self, agent_key: str):
        """같은 구역(zone)의 **다른 장소**에 있는 에이전트 인지 계산.

        대화 범위(_compute_wave_targets)와는 별개다 — 여기 잡히는 사람들은
        "저기 있구나"라고 알 뿐, 말을 걸려면 move_to로 그 장소까지 가야 한다.
        (LocationNode.zone은 위치 개념이며 관계 지도와 무관.)

        Returns (known_elsewhere: list[tuple[key, location]],
                 strangers_elsewhere: list[tuple[stranger_id, real_key, visual, location]])
        현재 위치에 zone이 없거나 외부 공간이면 빈 목록.
        같은 장소에 있는 사람(= 이미 known/strangers에 포함)은 제외한다.
        """
        my_loc = self._agent_location.get(agent_key, "")
        if not my_loc or my_loc in self._exterior_locations:
            return [], []
        my_zone = self._location_zone.get(my_loc, "")
        if not my_zone:
            return [], []

        knowledge = self._agent_knowledge.get(agent_key, set())
        known_elsewhere:     list[tuple[str, str]]           = []
        strangers_elsewhere: list[tuple[str, str, str, str]] = []
        for other_key in self.active_agents:
            if other_key == agent_key:
                continue
            other_loc = self._agent_location.get(other_key, "")
            if not other_loc or other_loc == my_loc:
                continue  # 같은 장소 → 이미 대화 스코프에서 노출됨
            if other_loc in self._exterior_locations:
                continue  # 외부 공간은 zone과 무관하게 완전 격리
            if self._location_zone.get(other_loc, "") != my_zone:
                continue
            if other_key in knowledge:
                known_elsewhere.append((other_key, other_loc))
            else:
                sid    = self._get_or_assign_stranger_id(agent_key, other_key)
                visual = self._agent_visual.get(other_key, "") or self._key_to_alias.get(other_key, other_key)
                strangers_elsewhere.append((sid, other_key, visual, other_loc))
        return known_elsewhere, strangers_elsewhere

    def _build_situation_context(
        self,
        agent_key: str,
        known:     list[str],
        strangers: list[tuple],
        zone_awareness: tuple | None = None,
        now_elapsed: int | None = None,
    ) -> str | None:
        """현재 위치·이동 가능 장소·동석자 정보를 내러티브 user 메시지로 구성.

        여정(journey.py) 두 가지가 붙는다: 다른 구역을 거쳐야만 닿는 목적지의 "가는
        길" 안내(`_route_guide_lines`)와, 여정 중이면 "가던 길" 줄(멈춤이면 재출발
        방법, 가는 중이면 머무는 법 — `_journey_context_lines`). 외부 공간도 같다.

        ``now_elapsed``를 주면 자기 자신의 활성 상태(수면·개인 용무 — traveling은
        제외)도 한 줄 노출한다. 예전엔 에이전트 본인도 자기가 언제까지 그
        상태여야 하는지 알 방법이 없어서, 상태를 유지할지 끝낼지를 판단할
        근거 자체가 없었다(외부 리뷰가 지적한 "조기 완료 서술과 엔진 상태
        불일치"의 근본 원인). 이 줄이 곧 `enter_state` 재선언 여부를 스스로
        판단할 근거가 된다 — 계약 규칙(`build_state_hint`)과 짝을 이룬다.
        traveling은 빼는 이유는 두 가지: (1) 이미 아래 "이동 중" 줄이 다른
        형태(경로 hop 수)로 노출되고, (2) traveling은 애초에 `_same_room`이
        누구의 개입도 막아버려 본인이 "유지할지 끝낼지" 판단할 여지가 없는
        순수 엔진·시간 제어 상태이기 때문이다(수면·개인 용무와 다른 점).
        """
        my_loc = self._agent_location.get(agent_key, "")
        if not my_loc:
            return None

        is_exterior = my_loc in self._exterior_locations
        lines = ["[현재 상황]", f"현재 위치: {my_loc}"]
        # 본인의 현재 모습 — update_appearance 계약("현재 내 모습을 바탕으로 전체
        # 모습을 다시 쓸 것")의 근거다. 예전엔 본인도 자기 외모를 볼 방법이 없어
        # 잠깐의 상태("세수를 마쳐 뽀송뽀송해진 얼굴")만 써서 옷차림 정보가 덮어써졌다.
        # 외부 공간에서도 보인다(자기 몸은 어디서든 안다). 외모 미설정이면 생략.
        my_visual = (self._agent_visual.get(agent_key) or "").strip()
        if my_visual:
            lines.append(f"현재 내 모습: {my_visual}")

        if now_elapsed is not None:
            own_status = self._agent_active_status(agent_key, now_elapsed)
            if own_status and own_status.get("state") != "traveling":
                cat   = self._resolve_state_category(own_status.get("state"))
                label = (cat or {}).get("label") or own_status.get("state")
                remaining = max(0, own_status["until_elapsed"] - now_elapsed)
                until_str = self._format_time_str(
                    self._sim_start_minutes + own_status["until_elapsed"]
                )
                lines.append(
                    f"※ 당신은 지금 '{label}' 상태입니다 (약 {remaining}분 뒤 "
                    f"{until_str}에 자연히 끝날 예정). 이 상태를 계속 유지하려면 "
                    f"이번 턴에도 enter_state를 다시 선택하세요 — 선택하지 않으면 "
                    f"이 상태에서 벗어난 것으로 처리됩니다."
                )

        # 가는 길 안내(journey.py) — 다른 구역을 **거쳐야만** 닿는 목적지를 첫 경유
        # 구역별로 묶은 한두 줄. 예전엔 move_to 에 아무 장소명이나 넣으면 엔진이 조용히
        # 경로를 만들어, 에이전트는 집을 거쳐 간다는 사실을 출발할 때 몰랐다(case1:
        # 고등학교→동네가 실제로는 [거실, 동네]). 구역 안 다중 hop·1홉 목적지는 제외.
        route_guide = self._route_guide_lines(my_loc)

        path = self._agent_path.get(agent_key, [])
        path_lines: list[str] = []
        if path:
            dest  = path[-1]
            steps = len(path)
            if steps == 1:
                path_lines.append(f"이동 중: {dest}까지 1칸 남음")
            else:
                path_lines.append(f"이동 중: {dest} 방향 ({steps}칸 남음, 다음: {path[0]})")
        # 여정 줄 — 경유지에서 멈췄으면 "가던 길: 동네 (거실에서 멈춤) — 다시 출발하려면
        # move_to", 지나가는 중이면 목적지(= 위 "이동 중" 줄의 목적지)와 머무는 법.
        path_lines.extend(self._journey_context_lines(agent_key, my_loc))

        if is_exterior:
            lines.append("※ 이곳은 시뮬레이션 경계 밖의 공허한 공간입니다.")
            lines.append("  아무도 없고, 아무도 당신의 존재를 알지 못합니다.")
            lines.append("  이 공간에서의 말과 행동은 외부로 전달되지 않습니다.")
            adjacent = self._get_adjacent(my_loc)
            if adjacent:
                lines.append(f"  이곳에서 바로 갈 수 있는 곳: {', '.join(adjacent)} (move_to에 장소명을 적으세요)")
            lines.extend(f"  {line}" for line in route_guide)
            lines.extend(f"  {line}" for line in path_lines)
            return "\n".join(lines)

        adjacent = self._get_adjacent(my_loc)
        if adjacent:
            my_zone_here = self._location_zone.get(my_loc, "")
            def _adj_label(loc: str) -> str:
                if my_zone_here and self._location_zone.get(loc, "") != my_zone_here:
                    return f"{loc} (구역 밖)"
                return loc
            shown = [_adj_label(loc) for loc in adjacent] if my_zone_here else adjacent
            lines.append(f"이동 가능한 장소: {', '.join(shown)}")
        lines.extend(route_guide)
        lines.extend(path_lines)

        # 사람을 만나러 가는 중이면 목적지 좌표가 아니라 **누구를** 쫓는지 보여준다.
        # 경로 줄만 있으면 도중에 상대가 움직여 목적지가 바뀔 때 이유를 알 수 없다.
        # (이미 같은 자리에 있으면 [이 자리의 사람들]에 나오므로 중복 표시하지 않는다.
        #  lock 자체는 다음 wave 시작 시 "동석"으로 정리된다.)
        meet_key = self._meeting_intent.get(agent_key)
        if meet_key and meet_key in self.active_agents:
            meet_loc = self._agent_location.get(meet_key, "")
            if meet_loc and meet_loc != my_loc:
                label = self._meeting_label(agent_key, meet_key)
                lines.append(f"{label}을(를) 만나러 이동 중 (현재 {label}는 {meet_loc}에 있음)")
                lines.append("※ 생각이 바뀌면 move_to에 다른 장소나 다른 사람을 지정하세요 — 만나러 가던 것은 취소됩니다.")

        if known or strangers:
            lines.append("")
            lines.append("[이 자리의 사람들]")
            if known:
                # 관계 지도가 있으면 이름·ID 옆에 화자 시점의 관계어를 붙인다
                # (`채민경 (ID: "채민경", 아내)`). 계약의 [아는 사람] 블록과 같은
                # 사람이라는 걸 매 턴 상황 컨텍스트에서도 다시 못박아 준다.
                my_rels = self._agent_relationships.get(agent_key, {})
                labels = []
                for k in known:
                    rel = (my_rels.get(k) or "").strip()
                    name = self._key_to_alias.get(k, k)
                    labels.append(
                        f'{name} (ID: "{k}", {rel})' if rel else f'{name} (ID: "{k}")'
                    )
                lines.append(f"아는 사람: {', '.join(labels)}")
            if strangers:
                lines.append("처음 보는 사람:")
                for sid, _, visual in strangers:
                    lines.append(f'  - ID: "{sid}"  {visual}' if visual else f'  - ID: "{sid}"')
        else:
            alone_msg = "이 자리에는 아무도 없다."
            if adjacent:
                alone_msg += f" move_to로 인접 장소({', '.join(adjacent)})로 이동할 수 있다."
            lines.append(alone_msg)

        # 같은 구역의 다른 장소 — 인지만 되고 대화는 불가 (말을 걸려면 이동해야 함)
        my_zone = self._location_zone.get(my_loc, "")
        known_elsewhere, strangers_elsewhere = zone_awareness or ([], [])
        if my_zone and (known_elsewhere or strangers_elsewhere):
            lines.append("")
            lines.append(f"[같은 구역({my_zone})의 다른 곳]")

            # 각 줄에 그 사람을 만나러 가는 **정확한 입력값**을 인라인으로 붙인다.
            # 블록 끝의 정적 안내("move_to로 이동하세요")만으로는 채택률이 낮았고,
            # 특히 "장소명을 넣어야 하나 ID를 넣어야 하나"에서 모델이 갈렸다.
            # 이미 그 사람을 만나러 가는 중(meet_key)이면 힌트를 생략한다 —
            # 위쪽 "만나러 이동 중" 줄이 이미 상태를 보여주고 있어 중복이다.
            def _meet_hint(real_key: str, addressable_id: str) -> str:
                if meet_key and real_key == meet_key:
                    return ""
                return f'  → 만나려면 move_to: "{addressable_id}"'

            # 문 너머 대화(토글 on) — 바로 붙은 같은 구역 장소의 사람은 target 에 넣을 **정확한 ID**를 함께 보인다.
            # 보이지는 않으므로 외모(visual)는 문 너머 표시와 함께 두되 "보인다"고 하지 않는다(줄 형식 유지).
            any_door = False

            def _door_hint(real_key: str, addressable_id: str) -> str:
                nonlocal any_door
                if not self._door_reachable(agent_key, real_key):
                    return ""
                any_door = True
                return f' [문 너머 — 말 걸기: target "{addressable_id}"]'

            if known_elsewhere:
                lines.append("아는 사람:")
                for k, loc in known_elsewhere:
                    label = self._key_to_alias.get(k, k)
                    lines.append(f'  - {label} (ID: "{k}") — {loc}{_door_hint(k, k)}{_meet_hint(k, k)}')
            if strangers_elsewhere:
                lines.append("처음 보는 사람:")
                for sid, real_key, visual, loc in strangers_elsewhere:
                    desc = f'  - ID: "{sid}"'
                    if visual:
                        desc += f"  {visual}"
                    # 낯선 이는 실명이 아니라 stranger_N ID로만 지목할 수 있다
                    # (`_resolve_meet_target`의 인지 규칙과 같은 제약).
                    lines.append(f"{desc} — {loc}{_door_hint(real_key, sid)}{_meet_hint(real_key, sid)}")
            if any_door:
                lines.append("※ '문 너머'로 표시된 사람은 바로 붙은 곳에 있어 보이지 않지만, target 에 그 ID를 넣으면 "
                             "문 너머로 말이 닿습니다(행동은 보이지 않음). 나머지 사람에게 말을 걸려면 move_to로 그 "
                             "사람에게 가야 합니다.")
                # 엔진의 `all` 문 너머 규칙(`_resolve_door_targets`, 결정 2026-11-20)을 그대로 알린다 — 같은
                # 판정(`_same_room`)을 써서 안내와 실제 전달이 어긋나지 않게 한다. 모르면 문 너머 사람에게 할 말을
                # `all`에 섞어 닿지 않는다(v16 case1 `800eed05` W999–1014). 결정 2026-11-30.
                if any(self._same_room(agent_key, k) for k in self.active_agents if k != agent_key):
                    lines.append('※ 이 자리에 다른 사람이 있어 target "all"로 한 말은 이 자리에만 들립니다. '
                                 "문 너머 사람에게 할 말이면 그 ID를 target 에 함께 넣으세요.")
                else:
                    # 혼자여도 자는 사람·용무 중인 사람은 방송에서 빠진다(`_agent_unavailable`). 상대 상태를 알리지
                    # 않도록 "들릴 수 있다"로만 말하고, 특정인에게는 ID를 넣게 한다. 결정 2026-12-03.
                    lines.append('※ 지금 이 자리에 혼자라 target "all"로 외치면 문 너머까지 들릴 수 있습니다. '
                                 "특정인에게 할 말이면 그 ID를 target 에 넣으세요.")
                # 행동은 문 너머로 전해지지 않는다 — 물건을 문 앞에 둔 일 등은 말로 알려야 상대가 안다
                # (v16 case2 `a09472cf` W479–481). 결정 2026-11-30.
                lines.append("※ 문 너머에서는 행동이 보이지 않습니다. 문 앞에 물건을 두는 등 상대가 알아야 할 일은 "
                             "content 에 말로 알리세요.")
            else:
                lines.append("※ 이들은 지금 다른 장소에 있어 말을 걸 수 없습니다. 대화하려면 move_to로 그 사람에게 가야 합니다.")

        return "\n".join(lines)
