import logging

logger = logging.getLogger(__name__)


class _TargetsMixin:
    """에이전트 target 해석 및 가시성 관련 메서드."""

    def _normalize_target(self, t: str) -> str:
        """한국어 display_name → 시스템 key 정규화. 이미 key면 그대로 반환."""
        if t in self.agents:
            return t
        return self._alias_to_key.get(t, t)

    def _resolve_targets(self, targets: list[str], speaker_key: str) -> list[str]:
        """발화 target 해석 — active_agents 기준, 위치 기반 필터링 적용.

        지원 형식:
          "all"        → 화자와 **같은 방**의 활성 에이전트 (유예 없음)
          "stranger_N" → 해당 낯선 이 (real_key 변환 + knowledge 확장)
          "<key>"      → 특정 에이전트

        대화는 **같은 방**이어야 성립한다(zone 전체가 아니다 — 벽 너머로 또렷이
        대화하는 건 공간 개념을 무너뜨린다). 단 직접 타깃(`<key>`/`stranger_N`)에
        한해 **1-wave 유예**를 둔다: 지금은 다른 방이지만 **직전 wave 시작 시점에
        같은 방이었으면** 한 번 더 배달한다. 방금 자리를 뜬 상대에게 마지막 한마디를
        건네는 경우(질문에 대한 답, 작별 인사)를 위한 것으로, 그 다음 wave엔 다시
        같은 방이어야 한다. 외부 공간(exterior) 격리는 유예로도 못 뚫는다.

        위치 미설정 에이전트는 기존 동작 유지(항상 같은 방 취급 — 하위 호환).
        외부 공간 화자는 아무에게도 전달할 수 없다.

        **반환 타입은 언제나 플랫 `list[str]`이다.** runner.py(라우팅)와
        turn.py(`_apply_turn_result`의 관계 그래프 edge 생성)가 둘 다 이 형태를
        기대하므로 절대 바꾸지 말 것.
        """
        now         = self._current_elapsed_minutes(self.completed_waves)
        speaker_loc = self._agent_location.get(speaker_key, "")
        if speaker_loc in self._exterior_locations or self._agent_traveling(speaker_key, now):
            return []  # 외부 공간 화자, 또는 화자 본인이 이동 중 — 메시지 전달 불가

        resolved    = []

        def _same_loc(key: str) -> bool:
            """위치 시스템 활성 시 같은 위치인지 확인. 위치 미설정이면 항상 True.

            `traveling` 중인 상대는 raw 위치가 이미 목적지를 가리켜도 아직 그
            방에 없는 것과 같다 — `_same_room`과 같은 원칙(둘 중 하나라도 이동
            중이면 같은 방 아님)의 화자 시점 버전이다.
            """
            if self._agent_traveling(key, now):
                return False
            if not speaker_loc:
                return True
            other_loc = self._agent_location.get(key, "")
            if not other_loc:
                return True
            if speaker_loc == other_loc:
                return True
            # 위치 불일치로 타깃이 폐기되는 경로. 무성 폐기(silent drop)는 웨이브가
            # 통째로 비는 원인이 되므로 추적 가능하도록 남긴다.
            logger.debug(
                "target drop (location mismatch): speaker=%s@%s target=%s@%s",
                speaker_key, speaker_loc, key, other_loc,
            )
            return False

        def _can_address(key: str) -> bool:
            """직접 타깃(`<key>`/`stranger_N`) 전용 도달 판정.

            1-wave 유예(`_recently_co_located`)를 먼저 본다. 순서가 중요하다 —
            `_same_loc`을 먼저 부르면 유예로 살아남는 타깃에도 "location mismatch"
            드롭 로그가 남아 추적을 흐린다.
            """
            if self._recently_co_located(speaker_key, key):
                return True
            return _same_loc(key)

        for t in targets:
            t_s = t.strip()
            if t_s.lower() in ("self", "system"):
                continue
            elif t_s.lower() == "all":
                # "모두"는 유예 없이 **같은 방 한정**이다 — 방금 나간 사람에게까지
                # 방송을 밀어 넣을 이유가 없다(직접 타깃만 마지막 한마디를 받는다).
                #
                # 정책: 수면·개인 용무(sleep/busy) 중인 사람은 **방송에서도** 뺀다.
                # "같은 방 사람이 상태를 알고도 의도적으로 말을 건다"는 예외는
                # 그 사람을 콕 집어 부르는 직접 타깃(_can_address, 아래 else 분기)
                # 에만 해당한다 — 전체를 향한 말은 그 상태의 상대를 겨냥한 게
                # 아니라서 "알고도 깨웠다"는 전제가 성립하지 않는다. traveling은
                # 이미 _same_loc()이 걸러주므로 여기서는 sleep/busy만 추가로 본다.
                candidates = (k for k in self.active_agents if k != speaker_key)
                resolved.extend(
                    k for k in candidates
                    if _same_loc(k) and not self._agent_unavailable(k, now)
                )
            else:
                parsed = self._parse_direct_target(t_s, speaker_key)
                if parsed is None:
                    continue
                key, via_stranger = parsed
                if via_stranger:
                    # stranger_N ID는 같은 장소에서뿐 아니라 같은 zone의 다른 장소를
                    # 인지할 때도 발급된다. 대화 가능 범위는 어디까지나 "같은 방"이므로
                    # _can_address()(같은 방 + 1-wave 유예)로 걸러야 zone 인지가 대화
                    # 채널로 새지 않는다.
                    if key in self.active_agents and _can_address(key):
                        self._learn_each_other(speaker_key, key)
                        resolved.append(key)
                elif key in self.active_agents and key != speaker_key and _can_address(key):
                    if self._is_anonymous_to(speaker_key, key):
                        # 화자가 아직 '낯선 이'로만 인지하는 상대를 실명/key로 부른
                        # 경우. stranger_N 핸드셰이크를 건너뛴 것이므로 폐기한다.
                        logger.debug(
                            "target drop (not acquainted): speaker=%s target=%s",
                            speaker_key, key,
                        )
                        continue
                    resolved.append(key)
        return list(dict.fromkeys(resolved))

    def _parse_direct_target(self, t: str, speaker_key: str) -> tuple[str, bool] | None:
        """원본 target 하나를 **직접 타깃**으로 해석 — `(실제 key, stranger_N 경유?)`.

        `"self"`/`"system"`/`"all"`/빈 값은 직접 타깃이 아니므로 None. `stranger_N`은
        **화자의** `_stranger_map`으로만 번역되며, 번역 불가(발급된 적 없는 ID)면
        None. 일반 이름/alias는 `_normalize_target`으로 key화만 하고, 활성 여부·
        자기 자신·인지(`_is_anonymous_to`)·공간 판정은 호출부가 한다 — 1차 라우팅
        (`_resolve_targets`)과 이동 후 보강 배달(`_resolve_post_move_targets`)이
        **같은 해석 규칙**을 공유하기 위한 공통 부분이다.
        """
        t_s = str(t).strip()
        low = t_s.lower()
        if not t_s or low in ("self", "system", "all"):
            return None
        if t_s.startswith("stranger_"):
            real_key = self._stranger_map.get(speaker_key, {}).get(t_s)
            return (real_key, True) if real_key else None
        return self._normalize_target(t_s), False

    # ── 문 너머 대화 (talk_through_doors) ────────────────────────────────────

    def _door_adjacent(self, loc_a: str, loc_b: str) -> bool:
        """두 장소가 "문 너머"인가 — 토글 on + 서로 다른 두 장소가 확장 그래프에서 **바로 붙어 있고**(1 hop)
        **같은 구역**(빈 구역 아님)이며 어느 쪽도 외부 공간이 아니다. 구역 경계(구역 탈출 엣지 등)는 넘지 않는다."""
        if not getattr(self, "_talk_through_doors", False):
            return False
        if not loc_a or not loc_b or loc_a == loc_b:
            return False
        if loc_a in self._exterior_locations or loc_b in self._exterior_locations:
            return False
        zone = self._location_zone.get(loc_a, "")
        if not zone or self._location_zone.get(loc_b, "") != zone:
            return False
        return (loc_b in self._location_graph.get(loc_a, [])
                or loc_a in self._location_graph.get(loc_b, []))

    def _door_reachable(self, a: str, b: str, now: int | None = None) -> bool:
        """a 와 b 가 **지금** 문 너머로 말이 닿는가 — 둘 다 이동 중이 아니고, 서로의 장소가 `_door_adjacent`.
        라우팅 시점의 `_agent_location` 은 이동 적용 전(= wave 시작 스냅샷)이다."""
        if now is None:
            now = self._current_elapsed_minutes(self.completed_waves)
        if self._agent_traveling(a, now) or self._agent_traveling(b, now):
            return False
        return self._door_adjacent(self._agent_location.get(a, ""), self._agent_location.get(b, ""))

    def _resolve_door_targets(
        self, targets: list[str], speaker_key: str, exclude: set[str] | list[str] = (),
    ) -> list[str]:
        """원본 targets 의 **직접 타깃**(`<key>`/alias/`stranger_N`) 중 1차 해석(`exclude`)에 없고 문 너머에
        있는 사람. 인지 규칙은 1차와 같다 — 실명으로 낯선 이를 부르면 폐기, `stranger_N` 은 화자의 사전으로
        해석하고 성공하면 서로를 알게 된다(말을 주고받았다). 수면·개인 용무 중인 사람도 직접 타깃이면
        전달된다(같은 방 직접 지목과 같은 규칙 — 깨운다).

        `"all"` 은 화자가 **방에 혼자 있을 때만** 문 너머 사람 전원에게 간다(외침). 같은 방에 누가 있으면 방송은
        같은 방 한정 그대로다 — 거실의 일상 대화가 옆방으로 새지 않게. 방송 정책대로 수면·개인 용무 중인
        사람은 빠지고, 낯선 이도 들을 수 있다(누구를 부른 게 아니라 들린 것). 사례: case2 `2177b753` W961~989,
        격리 중 혼자 안방에 있던 짱구가 "엄마!! 아빠!! 누나!!"를 `all` 로 9번 외쳤지만 아무도 듣지 못해, 가족이
        반응이 없다며 안방에 들어갔다가 감염됐다."""
        if not getattr(self, "_talk_through_doors", False):
            return []
        now = self._current_elapsed_minutes(self.completed_waves)
        speaker_loc = self._agent_location.get(speaker_key, "")
        if (not speaker_loc or speaker_loc in self._exterior_locations
                or self._agent_traveling(speaker_key, now)):
            return []
        exclude = set(exclude or ())
        out: list[str] = []
        for t in targets or []:
            parsed = self._parse_direct_target(t, speaker_key)
            if parsed is None:
                continue
            key, via_stranger = parsed
            if (key not in self.active_agents or key == speaker_key
                    or key in exclude or key in out):
                continue
            if not via_stranger and self._is_anonymous_to(speaker_key, key):
                continue
            if not self._door_reachable(speaker_key, key, now):
                continue
            if via_stranger:
                self._learn_each_other(speaker_key, key)
            out.append(key)
        if any(str(t).strip().lower() == "all" for t in targets or []):
            others = [k for k in self.active_agents if k != speaker_key]
            if not any(self._same_room(speaker_key, k) for k in others):
                out.extend(
                    k for k in sorted(others)
                    if k not in exclude and k not in out
                    and not self._agent_unavailable(k, now)
                    and self._door_reachable(speaker_key, k, now)
                )
        return out

    def _learn_each_other(self, a: str, b: str) -> None:
        """stranger_N으로 말을 건넨 순간 서로를 '아는 사이'로 만든다(양방향)."""
        self._agent_knowledge.setdefault(a, set()).add(b)
        self._agent_knowledge.setdefault(b, set()).add(a)

    def _resolve_post_move_targets(
        self,
        targets:     list[str],
        speaker_key: str,
        exclude:     set[str],
        now:         int,
    ) -> list[str]:
        """이동 후 보강 배달(post-move delivery) 대상 해석.

        "말은 떠나기 전에 했다"(1차 `_resolve_targets`, 이동 전 스냅샷) 위에
        "걸어가며 한 말은 도착지에서도 들린다"를 얹는다 — 거실에서 "짱구야! 얼른
        씻고 나와"라며 화장실 문 앞까지 걸어간 엄마의 말이, 출발 시점엔 다른
        방이었다는 이유로 짱구에게 폐기되던 버그(case1 v9 W26).

        호출부(runner)가 "화자가 이번 wave에 실제로 위치가 바뀌었다"를 이미
        확인한 뒤 **이동이 모두 적용된 현재 위치**로 부른다. 여기서는:

          - **직접 타깃만** (`<key>`/alias/`stranger_N`) — `"all"`은 대상이 아니다
            (방송은 이동 전 같은 방 한정 정책 그대로).
          - `exclude`(1차에서 이미 받은 사람)는 중복 배달하지 않는다.
          - 화자·대상 누구도 `traveling`이 아니어야 한다(zone 경계를 넘은
            이동은 traveling이 되므로 여기서 자연히 빠지지만 명시적으로 본다).
          - 지금 **같은 방**(`_same_room` — exterior 격리 존중)이어야 한다.
            1-wave 유예(`_recently_co_located`)는 여기서 쓰지 않는다 — 그건 1차
            라우팅의 몫이고, 여기서 유예를 또 열면 범위만 넓어진다.
          - 인지 규칙은 1차와 같다: 실명으로 낯선 이를 부르면 폐기, `stranger_N`은
            화자의 사전으로 해석하고 성공 시 서로를 알게 된다.
          - sleep/busy 대상도 직접 타깃이면 전달(1차 정책과 동일 — 알면서 부른 것).
        """
        speaker_loc = self._agent_location.get(speaker_key, "")
        if (not speaker_loc or speaker_loc in self._exterior_locations
                or self._agent_traveling(speaker_key, now)):
            return []
        out: list[str] = []
        for t in targets or []:
            parsed = self._parse_direct_target(t, speaker_key)
            if parsed is None:
                continue
            key, via_stranger = parsed
            if (key not in self.active_agents or key == speaker_key
                    or key in exclude or key in out):
                continue
            if not via_stranger and self._is_anonymous_to(speaker_key, key):
                logger.debug(
                    "post-move drop (not acquainted): speaker=%s target=%s",
                    speaker_key, key,
                )
                continue
            if self._agent_traveling(key, now) or not self._same_room(speaker_key, key):
                continue
            if via_stranger:
                self._learn_each_other(speaker_key, key)
            out.append(key)
        return out

    # ── 대화 도달성 ───────────────────────────────────────────────────────────

    def _same_room(self, a: str, b: str) -> bool:
        """a, b가 **지금** 같은 방에 있는가.

        위치 미설정(레거시)은 어느 한쪽이라도 비어 있으면 "같은 방"으로 본다 —
        `_resolve_targets._same_loc`과 같은 하위 호환 규칙. 외부 공간(exterior)이
        한쪽이라도 끼면 격리가 우선이라 False.

        둘 중 누구라도 지금 `traveling`(zone 경계 이동 중) 상태면 무조건 False —
        raw 위치(`_agent_location`)는 hop 적용 즉시 목적지로 바뀌지만, 실제로는
        아직 이동 시간이 남아 있어 그 방에 없는 것과 같다. 이 가드 하나로 양방향이
        같이 풀린다: 이동 중인 쪽은 남을 못 보고(엿듣기·인지 억제), 이미 그 방에
        있는 쪽도 raw 위치만 보고 그를 "도착한 것"으로 오인해 타깃하지 않는다 —
        예: 딸이 하교 중이라 `_agent_location`은 이미 "거실"이어도, 실제로 도착할
        때까지는 거실에 있는 다른 가족이 그녀를 타깃할 수 없다. `sleep`/`busy`는
        물리적으로 그 자리에 있는 것이므로 이 가드와 무관하다 — 같은 방 사람이
        (자고 있음을) 알면서 말을 걸면 정상적으로 전달돼야 한다.
        """
        now = self._current_elapsed_minutes(self.completed_waves)
        if self._agent_traveling(a, now) or self._agent_traveling(b, now):
            return False
        la = self._agent_location.get(a, "")
        lb = self._agent_location.get(b, "")
        if la in self._exterior_locations or lb in self._exterior_locations:
            return la == lb and la not in self._exterior_locations
        return (not la) or (not lb) or (la == lb)

    def _recently_co_located(self, a: str, b: str) -> bool:
        """직전 wave **시작 시점**에 a, b가 같은 방이었는가 (1-wave 대화 유예).

        지금 같은 방이면 이 함수와 무관하게 배달되므로(호출부가 `_same_loc`을 따로
        본다), 여기서 참이 의미를 갖는 건 **방금 갈라선** 경우뿐이다. 그 상황에서
        직접 타깃에게 마지막 한마디(질문의 답·작별)를 한 번 더 배달한다. 그 다음
        wave엔 직전 스냅샷도 '다른 방'이 되므로 유예가 자동으로 닫힌다.

        외부 공간(exterior)은 **지금이든 직전이든** 한쪽이라도 끼면 격리가 우선이라
        False. 직전 위치를 모르면(재개 첫 wave 등) 유예 없음.

        **`traveling` 우선 검사** — `_can_address()`가 이 함수를 `_same_loc()`보다
        먼저 확인하므로(순서는 그 함수 docstring 참고), 여기서 걸러주지 않으면
        `_same_loc()`의 traveling 가드가 아예 호출되지 않고 그냥 통과해버린다.
        정확히 "직전 wave에 같은 방이었다가 방금 zone 경계를 넘어 이동을 시작한"
        경우가 이 유예의 트리거 조건과 겹쳐서, 막 이동을 시작한 상대에게도 마지막
        한마디가 전달되는 구멍이 있었다(리뷰에서 코드 재현으로 확인됨).
        """
        now = self._current_elapsed_minutes(self.completed_waves)
        if self._agent_traveling(a, now) or self._agent_traveling(b, now):
            return False
        if (self._agent_location.get(a, "") in self._exterior_locations
                or self._agent_location.get(b, "") in self._exterior_locations):
            return False
        prev = self._prev_wave_start_location
        if not prev:
            return False
        la = prev.get(a, "")
        lb = prev.get(b, "")
        if not la or not lb:
            return False
        if la in self._exterior_locations or lb in self._exterior_locations:
            return False
        return la == lb

    def _is_monologue_targets(self, targets: list[str] | None) -> bool:
        """이 턴이 '혼잣말'인지 — 원본 targets 필드 기준.

        **해석 결과가 아니라 의도 기준**이다. `["self"]`/`["system"]`(또는 빈
        목록)뿐이면 소리 내어 말한 게 아니므로 같은 방 제3자에게 대사가 가지 않고
        행동만 보인다. 반대로 누군가를 불렀다면 — 그 상대가 이미 자리에 없어
        `_resolve_targets`가 전부 폐기했더라도 — "소리 내어 말한 것"이므로 같은
        방의 제3자는 엿듣는다.
        """
        for t in (targets or []):
            if str(t).strip().lower() not in ("", "self", "system"):
                return False
        return True

    def _eavesdrop_tag(
        self, observer_key: str, speaker_key: str, targets: list[str] | None
    ) -> str:
        """엿듣는 사람에게 보일 `화자→대상1, 대상2` 태그 문자열.

        이름은 전부 **관찰자(observer) 시점**으로 계산한다 — 아는 사이면 표시
        이름, 아직 모르면 `stranger_N`. 규칙은 `_meeting_label()`을 그대로 재사용
        하므로 씬 메시지·상황 블록과 ID가 어긋나지 않는다. 관찰자마다 아는 범위가
        다르므로 **이 문자열은 bystander별로 다르다 — 캐시하지 말 것.**

        대상 목록은 `_resolve_targets`의 해석 결과가 아니라 **원본 targets 참조**를
        정규화해서 쓴다. 실제로 전달됐는지와 무관하게 "누구를 불렀는가"가 엿듣는
        쪽에 정보 가치가 있기 때문이다(부른 상대가 이미 없었다는 사실 자체가 단서).
        """
        speaker_label = self._meeting_label(observer_key, speaker_key)
        labels: list[str] = []
        for t in (targets or []):
            t_s = str(t).strip()
            low = t_s.lower()
            if not t_s or low in ("self", "system"):
                continue
            if low == "all":
                label = "모두"
            else:
                if t_s.startswith("stranger_"):
                    # stranger_N은 **화자**의 사전에서만 의미가 있다. 관찰자에게는
                    # 자기 사전의 ID(또는 실명)로 다시 번역해 줘야 한다.
                    real_key = self._stranger_map.get(speaker_key, {}).get(t_s)
                else:
                    real_key = self._normalize_target(t_s)
                    if real_key not in self.agents:
                        real_key = None
                if real_key is None:
                    label = t_s          # 해석 불가(환각 이름 등) — 원문 그대로
                elif real_key == observer_key:
                    # 관찰자 본인을 불렀는데 해석에서 빠진 경우(예: 미지의 상대를
                    # 실명으로 부름). 자기 자신에게 stranger_N을 발급하면 안 된다.
                    label = "당신"
                elif real_key in self._agent_knowledge.get(observer_key, set()):
                    label = self._key_to_alias.get(real_key, real_key)
                elif self._same_room(observer_key, real_key):
                    # 관찰자와 **같은 방**에 있는 사람이면 새 stranger_N을 발급해도
                    # 안전하다 — 관찰자가 그 사람의 존재를 몰랐다면 이 순간 처음
                    # 알게 된 것이므로 `_meeting_label()`의 정상적인 발급 경로를 탄다.
                    label = self._meeting_label(observer_key, real_key)
                else:
                    # 관찰자와 다른 방이면 ID를 새로 발급하지
                    # 않는다(읽기 전용 조회). 대화에 이름만 등장했을 뿐 관찰자가
                    # 실제로 마주친 적 없는 사람에게 `_get_or_assign_stranger_id`로
                    # ID를 선점시키면 (1) 나중에 실제로 만난 사람의 번호가 밀리고,
                    # (2) `_is_anonymous_to()`가 그 사람을 곧바로 "낯선 이"로 간주해
                    # 관찰자가 실명으로는 다시 부를 수 없게 막아버린다(조용한 드롭).
                    # 이미 발급된 ID가 있으면(=과거에 지각 범위 안에서 마주친 적
                    # 있으면) 그것만 재사용한다.
                    sid = self._stranger_rmap.get(observer_key, {}).get(real_key)
                    label = f'낯선 이(ID: "{sid}")' if sid else "누군가"
            if label not in labels:
                labels.append(label)
        if not labels:
            return speaker_label
        return f"{speaker_label}→{', '.join(labels)}"

    def _is_anonymous_to(self, observer_key: str, target_key: str) -> bool:
        """observer가 target을 아직 '낯선 이'로만 인지 중인지.

        `stranger_N` 분기(위)는 해석과 동시에 _agent_knowledge를 양방향으로 갱신해
        "이름은 만나서 알아내는 것"이라는 전제를 지킨다. 반면 일반 key 분기는
        knowledge를 전혀 보지 않아, 어떤 경로로든(과거의 외모변경 씬 메시지 누출,
        시나리오 배경 텍스트 등) 이름을 알게 되면 핸드셰이크 없이 곧바로 말을 걸 수
        있었다. 그러면 memory엔 실명이 있는데 `[현재 상황]` 블록은 계속 stranger_N을
        보여주는 상태 불일치가 고착된다.

        **하위 호환 설계 — 보수적 판정.** knowledge 검사를 무조건 걸면 위치/관계
        시스템을 쓰지 않는 레거시 시나리오를 깨뜨릴 위험이 있으므로, "stranger_N ID가
        실제로 발급된 적 있는 상대"에게만 knowledge를 요구한다. ID는 관찰자가 그
        사람을 익명으로 본 적이 있을 때만(_compute_wave_targets / _compute_zone_awareness)
        발급되므로:

          - 관계 미설정 시나리오: core.py가 knowledge에 전원을 넣어두므로 애초에 낯선
            이가 없고 ID도 발급되지 않는다 → 항상 False → 기존 동작 그대로.
          - 위치 미설정 + 관계 설정 시나리오: 위치가 비어도 _compute_wave_targets는
            동작하므로 ID가 정상 발급된다 → 익명화가 그대로 적용된다.

        _resolve_targets는 언제나 화자 자신의 턴 **직후**에 불리고, 그 턴의 프롬프트
        조립(_assemble_agent_prompt → _compute_wave_targets)이 이미 동석한 모든 미지의
        상대에게 ID를 발급해둔 뒤다. 따라서 실전 경로에서는 이 보수적 판정이 무조건적
        knowledge 검사와 동일하게 동작하면서, 레거시 경로만 안전하게 비켜간다.
        """
        if target_key in self._agent_knowledge.get(observer_key, set()):
            return False
        return target_key in self._stranger_rmap.get(observer_key, {})

    def _resolve_event_targets(self, targets: list[str]) -> list[str]:
        """이벤트 알림 대상 해석 — active_agents 기준 (speaker 제한 없음).

        지원 형식:
          "all"      → 모든 활성 에이전트
          "<key>"    → 특정 에이전트
        """
        if any(t.strip().lower() == "all" for t in targets):
            return list(self.active_agents)
        resolved = []
        for t in targets:
            key = self._normalize_target(t.strip())
            if key in self.active_agents:
                resolved.append(key)
        return list(dict.fromkeys(resolved))
