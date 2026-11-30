"""엔진 계약 층 (Engine Contract Layer) — LLM 프롬프트 중 **엔진이 소유하는 부분**.

프롬프트는 두 층으로 나뉜다:

| 층      | 소유자 | 내용                                                        | 저장   |
|---------|--------|-------------------------------------------------------------|--------|
| 서사 층 | 사용자 | 페르소나, 배경, 세계 설정, 감독 노트                        | 시나리오에 저장 |
| 계약 층 | 엔진   | JSON 출력 스키마, `move_to` 의미, target ID 규칙, 위치/zone/ | **저장 안 함** |
|         |        | 외부공간 규칙, 시간 인식 포맷, 감염 증상 포맷               | (실행 시 생성) |

계약 층은 **코드가 파싱·동작하는 방식에 의해 강제**되므로 사용자 편집 대상이 아니다.
DB에 스냅샷으로 얼려두면 엔진에 기능을 추가해도(예: `move_to` 사람 지목 →
rendezvous) 기존 시나리오는 옛 지시어를 그대로 들고 있어 기능이 **조용히 죽는다**.
그래서 이 모듈은 실행 시점의 config만 보고 계약 문자열을 새로 만든다 — 엔진을
업그레이드하면 기존 시나리오 전부가 DB 마이그레이션 없이 새 계약을 받는다.

### 왜 `ABM/simulation/` 이 아니라 여기인가
`ABM/agent.py`가 이 모듈을 써야 하는데, `ABM/simulation/__init__.py`는
`from .core import Simulation`을, `core.py`는 `from ..agent import Agent`를 한다.
계약 모듈을 `ABM/simulation/` 아래에 두면 `ABM/__init__.py`의
`from .agent import Agent` 시점에 순환 import가 난다. 이 모듈은 ABM 안의 어떤
모듈도 import 하지 않아(순수 문자열 빌더) 어느 쪽에서든 안전하게 쓸 수 있다.

### 조립 순서 (recency — 계약이 맨 뒤)
    [사용자 system_prompt: 페르소나 + 배경]
      + [엔진: 위치/zone/외부공간 규칙]   (위치 그래프 활성 시)
      + [엔진: 시간 인식 포맷]            (시간 개념 활성 시)
      + [엔진: 감염 증상 포맷]            (감염 모델 활성 시)
      + [엔진: 출력 계약 (스키마 + move_to + target)]  (항상, 단 인터뷰 모드 제외)

앞의 세 블록은 시뮬레이션 수명 동안 고정이라(`build_world_contract`) Agent에
한 번 붙여두고, 마지막 출력 계약은 매 턴 타깃이 달라지므로
(`build_output_contract`) `Agent.get_system_message()`가 호출 때마다 만든다.
"""
from __future__ import annotations

# ── 출력 계약 템플릿 ──────────────────────────────────────────────────────────
#
# `<...>` 자리표시자는 `build_output_contract()`가 채운다:
#   <FIELD_LINES>    extra_fields의 JSON 라인
#   <FIELD_HINTS>    extra_fields의 설명 라인
#   <MOVE_TO_HINT>   move_to 의미 (위치 그래프/zone 유무에 따라 조건부) + bring_along 설명
#   <BRING_ALONG_LINE> JSON 의 "bring_along": null 줄 (위치 그래프 있고 고정 자리가 아닐 때만)
#   <PHONE_LINE>     JSON 의 "phone_message": null 줄 (휴대폰 메시지 토글이 켜졌을 때만)
#   <STATE_HINT>     enter_state 의미 (state_categories 설정 시에만 — §상태)
#   <TARGETS>        지목 가능한 시스템 ID 목록
#   <TARGETS_FOOTER> all/self 단축 표기
#
# 하위 호환: 사용자가 **명시적으로** 넘긴 오버라이드 템플릿에는 `<MOVE_TO_HINT>`가
# 없을 수 있다(구버전 프리즈 템플릿). 그 경우 치환이 그냥 no-op이 되고 템플릿에
# 하드코딩된 move_to 문구가 그대로 쓰인다.
DEFAULT_OUTPUT_FORMAT_TEMPLATE = """

[Important Output Format]
당신의 응답은 반드시 다음 JSON 형식이어야 합니다. 다른 텍스트는 출력하지 마세요.
**이번 턴의 행동 하나만** 담은 JSON 객체를 **정확히 하나** 출력합니다. 여러 단계를
미리 나열하거나 객체를 여러 개 이어 붙이지 마세요. 코드블록(```) 없이 순수 JSON만.
{
    "content": "당신의 말이나 행동을 자신의 말투로 (반드시 한국어로만)",
    "action_note": "행동이나 생각, 상황 묘사. 텍스트로 서술. 예: '한숨을 쉰다', '눈을 흘김'",
<FIELD_LINES>
    "target": ["id1", "id2"] 또는 "all" 또는 "self",
    "move_to": null,<BRING_ALONG_LINE><PHONE_LINE>
    "update_appearance": null,
    "enter_state": null
}

- content: 당신의 말, 대사. **반드시 한국어로만 작성. 중국어 한자·영어 등 외국어 절대 금지.**
- action_note: 행동이나 생각 묘사. 이 내용은 다른 에이전트에게 **시각적 정보**로 전달됨.
<FIELD_HINTS>
<MOVE_TO_HINT>
- update_appearance: 옷을 갈아입는 등 눈에 띄는 외모 변화가 있을 때만. [현재 상황]의 '현재 내 모습'을 바탕으로 옷차림까지 포함한 **전체 모습**을 다시 쓸 것 (잠깐의 상태·표정만 쓰지 말 것). 없으면 null
<STATE_HINT>
- target: 반드시 아래 시스템 ID만 사용 (표시 이름 절대 금지):
<TARGETS><TARGETS_FOOTER>
⚠ content 필드는 반드시 한국어로만 작성하십시오. 외국어·한자 사용 금지.
⚠ JSON 객체는 이번 턴의 것 **하나만** 출력하십시오. 다음 턴 몫까지 미리 쓰지 마십시오.
⚠ [현재 상황]의 '이 자리의 사람들'에 없는 사람이 방금 왔다거나 지금 곁에 있다고
상상해서 서술하지 마십시오. 그 사람이 실제로 그 목록에 나타난 뒤에만 상호작용을
서술할 수 있습니다.
"""

# ── move_to 의미 (조건부) ─────────────────────────────────────────────────────

# 위치 그래프가 없는 레거시 시나리오. `_MeetingMixin._is_location_name()`이
# 그래프 미설정 시 **항상 True**를 돌려주므로 사람 지목 해석 자체가 일어나지
# 않는다 — 여기서 사람 ID를 안내하면 동작하지 않는 기능을 광고하는 셈이다.
_MOVE_TO_LEGACY = '- move_to: 이동할 위치 이름 (이동 없으면 null)'

_MOVE_TO_GRAPH = (
    '- move_to: 위 [위치 그래프]의 장소명, **또는 만나러 갈 사람의 ID**. '
    '사람 ID를 넣으면 그 사람이 있는 곳까지 알아서 따라갑니다. 상대가 이동 중이면 '
    '그가 도착할 곳으로 가고, 상대도 당신을 만나러 오는 중이면 엇갈리지 않도록 '
    '중간 지점에서 만납니다. 다음 발화에서 다른 장소나 다른 사람을 넣으면 그 즉시 '
    '취소됩니다. 지금 있는 곳을 넣으면 가던 길을 멈추고 그 자리에 머뭅니다. '
    '이동 없으면 null'
)

_MOVE_TO_ZONE_SUFFIX = (
    '\n  ※ 다른 장소에 있는 사람에게 말을 걸고 싶다면 move_to에 **그 사람의 ID**를 '
    '넣으세요(장소명이 아니라). 그래야 상대가 움직여도 놓치지 않습니다.'
    # 여정(ABM/simulation/journey.py). 경유지는 zone 경계에서만 생기므로 zone 이
    # 있을 때만 광고한다 — 동작하지 않는 기능 광고 금지(아래 build_move_to_hint).
    '\n  ※ 먼 곳을 고르면 [현재 상황]에 안내된 길을 따라가며, 경유지에 깨어 있는 '
    '사람이 있으면 그곳에서 멈춥니다. 다시 출발하려면 같은 목적지를 다시 넣으세요.'
)


# 역할형 에이전트(AgentConfig.role_type) — 엔진이 move_to를 해석하지 않는다
# (meeting._apply_move_intents). 이동 안내를 그대로 주면 "대기실로 갑니다"라고
# 말해 놓고 다음 턴에도 제자리인 서사 어긋남이 생기므로 고정 안내로 바꾼다. JSON
# 스키마의 "move_to" 키 자체는 남긴다(파서·verify_contract 토큰 호환).
_MOVE_TO_FIXED = (
    '- move_to: 항상 null로 두세요. 당신은 지금 있는 장소에 고정되어 있어 이동할 수 '
    '없습니다 — 누군가 당신이 필요하면 그 사람이 당신에게 옵니다.'
)

_FIXED_PLACE_CONTRACT = (
    "\n\n[고정된 자리]\n"
    "당신은 이 장소에 고정된 역할이라 이동할 수 없습니다. 위 [위치 그래프]의 이동 규칙"
    "(move_to로 장소·사람 지목)은 당신에게 적용되지 않습니다. 다른 곳으로 가겠다고 말하거나 "
    "행동하지 말고, 지금 자리에서 찾아온 사람을 상대하세요."
)


def build_fixed_place_contract(*, has_location_graph: bool = False) -> str:
    """역할형 에이전트 전용 [고정된 자리] 블록. 위치 그래프가 없으면 빈 문자열
    (지도 규칙 자체가 없으니 덮어쓸 것도 없다 — move_to 설명만 고정 안내로 바뀐다)."""
    return _FIXED_PLACE_CONTRACT if has_location_graph else ""


# 동행(bring_along) — 같은 자리의 사람을 데리고 함께 이동(meeting._apply_bring_along).
# 위치 그래프가 있고 고정 자리(역할형)가 아닐 때만 광고한다 — 동작하지 않는 필드를
# 광고하지 않는다(그래프가 없으면 경로 자체가 없다).
_BRING_ALONG_SCHEMA_LINE = '\n    "bring_along": null,'
_BRING_ALONG_HINT = (
    '\n- bring_along: 지금 나와 **같은 자리**에 있는 사람을 데리고 함께 이동할 때, 그 사람들의 '
    'ID를 배열로 적으세요(예: ["id1"]). 잠들어 있거나 다른 일을 하는 중이어도 데려갈 수 '
    '있고, 나와 같은 길로 같은 때에 함께 도착합니다. 지금 나와 다른 곳에 있는 사람은 적을 '
    '수 없습니다(적어도 무시됩니다). move_to 없이(이동하지 않으면) 아무 효과가 없습니다. '
    '데려가지 않으면 생략하거나 null'
)


def bring_along_enabled(*, has_location_graph: bool = False, fixed_place: bool = False) -> bool:
    """이 에이전트의 출력 계약에 bring_along 을 싣는가."""
    return bool(has_location_graph) and not fixed_place


def build_move_to_hint(*, has_location_graph: bool = False, has_zone: bool = False,
                       fixed_place: bool = False) -> str:
    """`move_to` 필드의 의미 설명 한 덩어리.

    - 그래프 없음 → 레거시("이동할 위치 이름")
    - 그래프 있음 → 장소명 또는 사람 ID(추격/랑데부 의미 포함) + 지금 위치 = 머무름
    - zone 있음   → 위 + "다른 장소의 사람은 장소명이 아니라 그 사람 ID로 지목"
                    + 여정(경유지에서 멈춤 → 같은 목적지로 재출발)
    """
    if fixed_place:
        return _MOVE_TO_FIXED
    if not has_location_graph:
        return _MOVE_TO_LEGACY
    hint = _MOVE_TO_GRAPH
    if has_zone:
        hint += _MOVE_TO_ZONE_SUFFIX
    return hint + _BRING_ALONG_HINT


# ── enter_state 의미 (조건부, state_categories 설정 시에만) ────────────────────
#
# 에이전트가 스스로 "한동안 상황에서 빠지겠다"고 선언하는 유일한 통로다. 정확한
# 지속 시간(분)은 에이전트가 정하지 않는다 — 시간 추론(time_categories)과 같은
# 원칙으로, LLM이 부르는 임의의 숫자를 그대로 믿지 않고 사용자가 설정한
# state_categories의 min~max 범위에서 엔진이 무작위로 뽑는다
# (`_StatusMixin._enter_state`). id는 `_resolve_time_category`와 같은 이유로
# 화면에 노출되지 않는 순수 내부 키다 — LLM에게는 id와 label을 같이 보여줘
# id로 고르게 한다.
def build_state_hint(state_categories: list[dict] | None = None) -> str:
    """`enter_state` 필드의 의미 설명. `state_categories`가 비면 빈 문자열
    (기능 자체가 꺼진 시나리오에는 동작하지 않는 필드를 광고하지 않는다)."""
    cats = state_categories or []
    if not cats:
        return ""
    lines = "\n".join(f'    - "{c["id"]}": {c.get("label", "")}' for c in cats)
    return (
        "- enter_state: 지금부터 한동안 스스로 상황에서 빠지고 싶을 때(자거나 "
        "혼자 씻는 등, 곧바로 대화나 행동을 이어가기 어려운 상태) 아래 중 하나의 "
        "id를 적으세요. 평소처럼 대화·행동을 계속한다면 null.\n"
        f"{lines}\n"
        "  ※ 정확히 몇 분 동안일지는 신경 쓰지 마십시오 — 상황에 맞게 자동으로 "
        "정해지고, 그동안은 당신에게 말을 걸어도 자연히 반응이 없는 것으로 "
        "처리됩니다. 같은 공간에 있는 사람이 그 사실을 알면서도 말을 거는 경우는 "
        "예외입니다.\n"
        "  ※ 상태 중 개입으로 턴을 받으면 유지 여부를 스스로 판단하세요 — 계속 "
        "유지하려면 같은 id를 다시, 벗어났다면 null을 적으세요(즉시 해제)."
    )


# ── 위치 / zone / 외부 공간 계약 ──────────────────────────────────────────────

_MAP_RULE_GRAPH_ONLY = (
    "※ move_to 필드에는 위 그래프에 있는 장소명을 사용할 것. 바로 이웃한 곳이 "
    "아니어도 길은 자동으로 정해집니다. 그래프에 없는 장소로의 이동은 무시됩니다."
)
_MAP_RULE_PERSON = (
    "※ move_to에 **사람의 ID**를 넣으면 그 사람이 있는 곳까지 알아서 따라갑니다. "
    "상대가 이동 중이면 그가 도착할 곳으로 갑니다. 상대도 당신을 만나러 오는 중이라면 "
    "서로 엇갈리지 않도록 중간에서 만나게 됩니다. 마음이 바뀌면 다음 발화의 move_to에 "
    "다른 장소나 사람을 넣으세요 — 그 즉시 취소됩니다."
)
_MAP_RULE_EXTERIOR = (
    "※ [외부 공간]으로 표시된 장소는 시뮬레이션 경계 밖입니다. "
    "그곳에서는 다른 누구도 볼 수 없고, 누구도 당신을 볼 수 없습니다."
)
_MAP_RULE_ZONE = (
    "※ [구역: ...]은 같은 생활권을 뜻합니다. 같은 구역 안의 다른 장소에 있는 사람은 "
    "서로 존재를 인지하지만, 대화는 같은 장소에 있어야만 할 수 있습니다. "
    "말을 걸고 싶다면 move_to에 그 사람의 ID(또는 그 장소명)를 넣으세요."
)
_MAP_RULE_ZONE_EXIT = (
    "※ 구역(집·회사 등) 안에서는 어느 장소에서든 바깥으로 바로 나갈 수 있습니다"
    "(현관까지 걸어갈 필요 없음). 바깥에서 구역으로 들어올 때는 입구를 거칩니다."
)
# 여정 — 다른 구역을 거쳐야 닿는 목적지는 그 사이의 **경유지**(예: 집 입구)에
# 들렀다 간다. 경유지 판정·멈춤은 엔진이 한다(ABM/simulation/journey.py). 이 줄은
# 정적 세계 계약(구역이 있을 때)이라 출력 계약 오버라이드(옛 프리즈 템플릿)를 쓰는
# 시나리오에도 들어간다 — verify_contract 의 "경유지" 토큰이 이걸 확인한다.
# 재출발 방법("같은 목적지를 다시")은 move_to 설명과 [현재 상황]의 "가던 길" 줄이
# 매 턴 안내하므로 여기서는 반복하지 않는다(프롬프트 길이).
_MAP_RULE_JOURNEY = (
    "※ 다른 구역을 거쳐야 닿는 곳은 그 사이의 경유지(예: 구역 입구)에 들렀다 갑니다. "
    "경유지에 깨어 있는 사람이 있으면 그곳에서 멈추고, 없으면 그대로 지나갑니다."
)


# 보이는 사람 = [이 자리의 사람들] 뿐 — 실측(W1074): 동네에 있던 엄마가 안방의 짱아를 "카페 창가에 보인다"고
# 서술. 매 턴 [현재 상황]이 주는 범주(이 자리 · 같은 구역의 다른 곳(구역이 있을 때만) · 그 밖)를 그대로 묶는다.
# 다른 방의 소리를 듣는 경로는 없으므로 "들려온 소리"는 쓰지 않고 "전해 들은 말"(원거리 전달·남의 말)만
# 허용한다 — 지어낸 소리를 부르지 않게. [현재 상황]의 "현재 X는 Y에 있음" 같은 안내도 아는 것으로 친다.
# verify_contract 필수 토큰은 아니다(옛 프리즈 템플릿과 무관한 정적 세계 계약이라 항상 붙는다).
_MAP_RULE_PRESENCE_HEAD = "※ 지금 보거나 마주 보고 말할 수 있는 사람은 [현재 상황]의 [이 자리의 사람들]뿐입니다. "
_MAP_RULE_PRESENCE_ZONE = "[같은 구역(...)의 다른 곳]의 사람은 어디 있는지 알 뿐 보이지 않습니다. "
_MAP_RULE_PRESENCE_TAIL = (
    "그 밖의 사람은 상황 안내나 누가 알려준 경우가 아니면 어디 있는지 모릅니다. 전해 들은 말은 들은 것으로만 "
    "다루고, 목록에 없는 사람을 보인다·눈앞에 있다·이곳에 있다고 서술하지 마십시오."
)


# 문 너머 대화(talk_through_doors) — 구역이 있을 때만(바로 붙은 같은 구역 장소끼리만 성립). "보이는 사람"과
# "문 너머로 들리는 사람"을 갈라 말한다: 보이지는 않고 말만 오간다.
_MAP_RULE_PRESENCE_DOOR = (
    "그중 '문 너머'로 표시된 사람(바로 붙은 장소에 있음)은 보이지는 않지만 target 에 그 ID를 넣어 문 너머로 "
    "말을 걸 수 있고, 그 사람의 말도 문 너머로 들립니다. target \"all\"은 이 자리에 다른 사람이 있으면 이 자리에만 "
    "들리고, 혼자 있을 때만 문 너머 사람에게도 들립니다. "
)


def presence_rule(*, has_zone: bool, talk_through_doors: bool = False) -> str:
    """보이는 사람 규칙 — 구역이 있을 때만 [같은 구역…] 문장을 넣는다(그 블록은 구역이 있어야 나온다).
    문 너머 대화가 켜졌고 구역이 있으면 "문 너머로 들리는 사람" 문장이 붙는다."""
    door = _MAP_RULE_PRESENCE_DOOR if (has_zone and talk_through_doors) else ""
    return (_MAP_RULE_PRESENCE_HEAD + (_MAP_RULE_PRESENCE_ZONE if has_zone else "") + door
            + _MAP_RULE_PRESENCE_TAIL)


# 구역 규칙의 문 너머 판(토글 on + 구역 있음). 끄면 _MAP_RULE_ZONE 그대로(기존 시나리오 글자 단위 동일).
_MAP_RULE_ZONE_DOOR = (
    "※ [구역: ...]은 같은 생활권을 뜻합니다. 같은 구역 안의 다른 장소에 있는 사람은 "
    "서로 존재를 인지합니다. 마주 보고 대화하려면 같은 장소에 있어야 하고, 바로 붙은 장소(같은 구역)에 "
    "있으면 문 너머로 말만 주고받을 수 있습니다(서로 보이지 않음 — 행동은 전해지지 않습니다). "
    "그래서 문 앞에 물건을 두는 등 상대가 알아야 할 일은 말로 알려야 합니다. "
    "그 밖의 사람에게 말을 걸고 싶다면 move_to에 그 사람의 ID(또는 그 장소명)를 넣으세요."
)


def build_map_contract(
    *,
    location_graph:     dict[str, list[str]] | None = None,
    exterior_locations: set[str] | None             = None,
    location_zone:      dict[str, str] | None       = None,
    zone_entry:         dict[str, str] | None       = None,
    talk_through_doors: bool                        = False,
) -> str:
    """[위치 그래프] 블록 + 이동/외부공간/구역 규칙. 그래프가 없으면 빈 문자열.

    `talk_through_doors` 가 켜지고 구역이 있으면 보이는 사람 규칙·구역 규칙이 문 너머 대화 판으로 바뀐다.

    `zone_entry` (zone -> 입구 노드명)가 주어지면 입구 노드에 ", 입구" 표기를 붙이고
    구역 밖으로 바로 나갈 수 있다는 규칙 한 줄을 추가한다. 탈출 엣지 자체는 이미
    전개된 `location_graph` 에 들어 있어 [위치 그래프] 블록에 자동 노출된다.
    """
    if not location_graph:
        return ""
    exterior = exterior_locations or set()
    zones    = location_zone or {}
    entries  = zone_entry or {}

    lines = ["\n\n[위치 그래프 — 이동 가능한 경로]"]
    for loc, conns in location_graph.items():
        conn_str      = ", ".join(conns) if conns else "(연결 없음)"
        exterior_mark = " [외부 공간]" if loc in exterior else ""
        zone_name     = zones.get(loc, "")
        if zone_name:
            is_entry  = entries.get(zone_name) == loc
            zone_mark = f" [구역: {zone_name}{', 입구' if is_entry else ''}]"
        else:
            zone_mark = ""
        lines.append(f"  {loc}{exterior_mark}{zone_mark}: {conn_str}")
    lines.append(_MAP_RULE_GRAPH_ONLY)
    lines.append(_MAP_RULE_PERSON)
    door = bool(talk_through_doors) and bool(zones)
    lines.append(presence_rule(has_zone=bool(zones), talk_through_doors=door))
    if exterior:
        lines.append(_MAP_RULE_EXTERIOR)
    if zones:
        lines.append(_MAP_RULE_ZONE_DOOR if door else _MAP_RULE_ZONE)
    if entries:
        lines.append(_MAP_RULE_ZONE_EXIT)
    if zones:
        lines.append(_MAP_RULE_JOURNEY)
    return "\n".join(lines)


# ── 시간 인식 계약 ────────────────────────────────────────────────────────────

_TIME_CONTRACT = (
    "\n\n[시간 인식]\n"
    "매 대화 맥락에 [현재 시각: N일차 요일 + 오전/오후 시각] 정보가 제공됩니다. "
    "N일차는 이 이야기가 시작된 날을 1일차로 센 날짜입니다. 배경 설명 속 '오늘'·'어제'는 "
    "1일차 기준이므로, 지금이 며칠째인지는 [현재 시각]의 일차로 판단하세요. "
    "이를 자연스럽게 인지하고 시간대에 맞는 행동을 하세요. "
    "예) 점심 시간엔 식사를 제안하거나, 퇴근 시간이 다가오면 마무리 행동을 취하는 등.\n"
    "요일도 함께 고려하세요. 평일(월~금)과 주말(토·일)의 일상은 다릅니다. "
    "예) 평일 아침엔 출근·등교를 준비하고, 주말엔 늦잠을 자거나 여가·약속 위주로 움직이는 등. "
    "자정을 넘기면 일차와 요일이 자동으로 다음 날로 바뀝니다."
)


def build_time_contract(*, time_enabled: bool = False) -> str:
    """[시간 인식] 블록. 시간 개념이 꺼져 있으면 빈 문자열."""
    return _TIME_CONTRACT if time_enabled else ""


# ── 감염 증상 계약 ────────────────────────────────────────────────────────────


def build_infection_contract(
    *, infection_enabled: bool = False, disease_name: str = ""
) -> str:
    """[몸 상태 인식] 블록. 감염 모델이 꺼져 있으면 빈 문자열.

    감염 상태(S/E/I/R)·확률·경과 시간 같은 raw 값은 **절대** 프롬프트에 넣지 않는다
    (`_build_symptom_context` 참고). 여기서 알려주는 것은 "[몸 상태] 블록이 오면
    그게 네 몸이고, 안 오면 너는 멀쩡하다"는 읽는 법뿐이다 — 이 안내가 없으면
    모델이 유행 설정만 보고 증상을 지어낸다.
    """
    if not infection_enabled:
        return ""
    disease = (disease_name or "").strip()
    what    = f'"{disease}"이(가) ' if disease else "전염병이 "
    return (
        "\n\n[몸 상태 인식]\n"
        f"이 세계에는 {what}돌고 있습니다. 당신이 아플 때에 한해 대화 맥락에 "
        "[몸 상태] 블록이 함께 주어집니다.\n"
        "- [몸 상태]에 적힌 증상만을 지금 당신이 실제로 느끼는 것으로 여기고, "
        "말과 행동에 자연스럽게 드러내세요.\n"
        "- [몸 상태] 블록이 없으면 당신은 지금 아무 증상도 느끼지 않습니다. "
        "증상이나 감염 여부를 임의로 지어내지 마세요.\n"
        "- 자신의 감염 여부를 수치나 상태값으로 알 수는 없습니다. 몸으로 느끼는 것만 압니다."
    )


# ── 휴대폰 메시지 계약 ────────────────────────────────────────────────────────
#
# phone_messages 토글이 켜졌을 때만. 정적 세계 계약이라 출력 계약 오버라이드(옛 프리즈 템플릿 —
# <PHONE_LINE> 자리표시자가 없음)를 쓰는 시나리오에도 사용법이 들어간다.
_PHONE_CONTRACT = (
    "\n\n[휴대폰 메시지]\n"
    "당신에게는 휴대폰이 있습니다. 아는 사람에게는 어디에 있든 메시지를 보낼 수 있습니다 — 출력 JSON 의 "
    '"phone_message" 에 {"to": ["<ID>", ...], "text": "<보낼 내용>"} 를 넣고, 보내지 않으면 null 로 두십시오. '
    "ID 는 아는 사람의 ID(target 과 같은 ID)입니다. 처음 보는 사람(stranger_N)에게는 번호를 몰라 보낼 수 "
    "없습니다.\n"
    "- 메시지는 받는 사람만 읽습니다(곁에 있는 사람에게 들리지 않고, 만나는 것도 아닙니다).\n"
    "- 받은 메시지는 [휴대폰 메시지] 로 표시됩니다. 자거나 다른 일에 빠져 있는 사람은 그 상태가 끝난 뒤에 "
    "읽습니다."
)
_PHONE_SCHEMA_LINE = '\n    "phone_message": null,'


def build_phone_contract(*, phone_messages: bool = False) -> str:
    """[휴대폰 메시지] 블록. 토글이 꺼져 있으면 빈 문자열."""
    return _PHONE_CONTRACT if phone_messages else ""


# ── 관계 지도 계약 ────────────────────────────────────────────────────────────
#
# `relationships` 는 **에이전트마다 다른** 유일한 계약 블록이다. 나머지 세계 계약
# (지도/시간/감염)은 시뮬레이션 전체가 공유하지만, "채민경은 나의 아내"는 김봉남의
# 시점에서만 참이다. 그래서 `build_world_contract` 안에 넣지 않고 별도 빌더로 두고
# `core._apply_engine_contract` 가 에이전트별로 이어붙인다.
#
# 왜 프로즈가 아니라 구조 데이터인가: 페르소나가 "당신은 아빠다. 딸이 하나 있다"
# 라고만 쓰면 LLM 은 그 "딸"이 `target` 에 넣어야 할 어떤 ID 인지 모른다. 이름(key)과
# 관계어를 한 줄에 바인딩해야 지목이 성립한다.

# 헤더가 `[아는 사람]` 이 아닌 이유: `build_targets_block` 의 섹션 라벨도 `[아는 사람]`
# 이라(step.py 가 만든다) 위치 미사용 시나리오에서는 한 프롬프트에 같은 헤더가 두 번
# 나온다 — 하나는 "내 관계 로스터", 하나는 "이번 턴에 지목 가능한 목록"으로 뜻이 다르다.
# 섹션 라벨 쪽을 고치면 관계를 안 쓰는 기존 시나리오의 프롬프트까지 바뀌므로(회귀),
# 관계를 쓸 때만 붙는 이쪽 헤더를 구체화했다.
_RELATIONSHIP_HEADER = (
    "\n\n[아는 사람 (나와의 관계)]\n"
    "당신이 아는 사람들입니다. 이들에게 말을 걸 때 target 필드에 아래 ID를 씁니다."
)


def build_relationship_contract(
    relationships: dict[str, str],
    key_to_alias:  dict[str, str] | None = None,
) -> str:
    """[아는 사람] 블록. `relationships` 가 비면 빈 문자열.

    Parameters
    ----------
    relationships
        ``{상대 agent key: 내가 그를 부르는 관계}``. **화자 한 명의 시점**이다
        (김봉남의 `{"채민경": "아내"}` 와 채민경의 `{"김봉남": "남편"}` 은 별개).
        dict 삽입 순서를 그대로 렌더 순서로 쓴다.
    key_to_alias
        agent key → 표시 이름. 없으면 key 를 그대로 표시명으로 쓴다.

    실존하지 않는 key(dangling)를 거르는 것은 **호출자 책임**이다 — 이 모듈은
    에이전트 명부를 모른다(순수 문자열 빌더). 엔진 경로에서는
    `Simulation._sanitize_relationships()` 가 초기화 시 한 번 걸러낸다.
    """
    if not relationships:
        return ""
    alias = key_to_alias or {}
    lines = [_RELATIONSHIP_HEADER]
    for key, relation in relationships.items():
        name = alias.get(key) or key
        rel  = (relation or "").strip()
        # 관계어가 비어도 "이 사람을 안다"는 사실 자체는 유효하므로 줄은 남긴다.
        suffix = f" — 당신의 {rel}" if rel else ""
        lines.append(f'  - {name} (ID: "{key}"){suffix}')
    return "\n".join(lines)


# ── 정적(세계) 계약 조립 ──────────────────────────────────────────────────────


def build_world_contract(
    *,
    location_graph:     dict[str, list[str]] | None = None,
    exterior_locations: set[str] | None             = None,
    location_zone:      dict[str, str] | None       = None,
    zone_entry:         dict[str, str] | None       = None,
    time_enabled:       bool                        = False,
    infection_enabled:  bool                        = False,
    disease_name:       str                         = "",
    talk_through_doors: bool                        = False,
    phone_messages:     bool                        = False,
) -> str:
    """시뮬레이션 수명 동안 고정인 계약 블록들(지도 + 시간 + 감염 + 휴대폰)을 순서대로 이어붙인다.

    반환 문자열은 사용자 `system_prompt` **뒤에**, 출력 계약 **앞에** 붙는다.
    활성화된 feature가 하나도 없으면 빈 문자열.
    """
    return (
        build_map_contract(
            location_graph     = location_graph,
            exterior_locations = exterior_locations,
            location_zone      = location_zone,
            zone_entry         = zone_entry,
            talk_through_doors = talk_through_doors,
        )
        + build_time_contract(time_enabled=time_enabled)
        + build_infection_contract(
            infection_enabled = infection_enabled,
            disease_name      = disease_name,
        )
        + build_phone_contract(phone_messages=phone_messages)
    )


# ── 출력 계약 (스키마 + move_to + target) ─────────────────────────────────────

_FIELD_DESCS: dict[str, str] = {
    "action_note": "행동이나 생각 묘사. 이 내용은 다른 에이전트에게 **시각적 정보**로 전달됨.",
}


def _field_line(f: dict) -> str:
    if f["name"] == "action_note":
        return '    "action_note": "행동이나 생각, 상황 묘사. 텍스트로 서술. 예: \'한숨을 쉰다\', \'눈을 흘김\'",'
    return f'    "{f["name"]}": "{f["default"]}",'


def _field_hint(f: dict) -> str:
    desc = _FIELD_DESCS.get(f["name"])
    if desc:
        return f'- {f["name"]}: {desc}'
    return f'- {f["name"]}: 적절한 값 (기본값 예시: "{f["default"]}")'


def _target_label(
    key:           str,
    key_to_alias:  dict[str, str] | None,
    relationships: dict[str, str] | None,
) -> str:
    """`- ID: "<key>"` 뒤에 붙는 괄호 라벨. 없으면 빈 문자열.

    - 관계 있음: ``  (채민경 · 아내)``  — 표시명이 없으면 key 를 표시명 자리에 쓴다
    - 관계 없음: ``  (표시명)``          — 기존 동작 그대로
    """
    alias = (key_to_alias or {}).get(key, "")
    rel   = ((relationships or {}).get(key) or "").strip()
    if rel:
        return f'  ({alias or key} · {rel})'
    return f'  ({alias})' if alias else ""


def build_targets_block(
    available_targets: list[str],
    key_to_alias:      dict[str, str] | None                = None,
    target_sections:   list[tuple[str, list[str]]] | None   = None,
    situation_targets: bool                                 = False,
    *,
    speaker_relationships: dict[str, str] | None            = None,
) -> tuple[str, str]:
    """(targets_block, targets_footer) — `<TARGETS>` / `<TARGETS_FOOTER>` 치환값.

    `speaker_relationships` 는 **이 블록을 읽는 화자 시점**의 관계 지도다. 목록에
    있는 ID 가 거기 있으면 표시명 옆에 관계어를 붙여, 모델이 `[아는 사람]` 블록과
    `<TARGETS>` 를 같은 사람으로 묶을 수 있게 한다(낯선 이 `stranger_N` ID 는
    관계 지도에 없으므로 자동으로 라벨이 붙지 않는다).
    """
    if situation_targets:
        # 위치 기반 모드: 대화 상대는 상황 컨텍스트에서 ID 포함하여 제공됨
        targets_block = "  ([현재 상황] 컨텍스트에서 대화 상대와 ID를 확인하세요)\n"
    elif target_sections:
        parts: list[str] = []
        for section_label, members in target_sections:
            parts.append(f"[{section_label}]")
            for t in members:
                parts.append(f'  - ID: "{t}"' + _target_label(t, key_to_alias, speaker_relationships))
        targets_block = ("\n".join(parts) + "\n") if parts else "  (없음)\n"
    else:
        lines: list[str] = []
        for t in available_targets:
            lines.append(f'  - ID: "{t}"' + _target_label(t, key_to_alias, speaker_relationships))
        targets_block = ("\n".join(lines) + "\n") if lines else "  (없음)\n"

    targets_footer = '  전체에게: "all" / 혼잣말·독백·탄식 등: "self"\n'

    return targets_block, targets_footer


def build_output_contract(
    available_targets: list[str],
    extra_fields:      list[dict],
    key_to_alias:      dict[str, str] | None              = None,
    template:          str | None                         = None,
    target_sections:   list[tuple[str, list[str]]] | None = None,
    location_name:     str                                = "",
    situation_targets: bool                               = False,
    *,
    has_location_graph: bool = False,
    has_zone:           bool = False,
    speaker_relationships: dict[str, str] | None = None,
    state_categories: list[dict] | None = None,
    fixed_place: bool = False,
    phone_messages: bool = False,
) -> str:
    """출력 JSON 스키마 + move_to 의미 + target ID 규칙을 담은 계약 블록.

    `fixed_place=True`(역할형 에이전트)면 move_to 설명이 "항상 null — 고정된 자리"
    안내로 바뀐다.

    `template`이 **명시적으로** 주어졌을 때만 사용자 오버라이드로 취급하고, 그렇지
    않으면 항상 엔진 기본 템플릿을 쓴다(= 엔진 업그레이드가 자동 반영된다).
    `location_name`은 시그니처 호환을 위해 남겨둔 미사용 인자다.
    `speaker_relationships`는 `<TARGETS>` 목록에 관계어를 붙이는 화자 시점 관계 지도.
    `state_categories`가 주어지면(비어있지 않으면) `enter_state` 필드 안내가 붙는다.
    """
    targets_block, targets_footer = build_targets_block(
        available_targets, key_to_alias, target_sections, situation_targets,
        speaker_relationships=speaker_relationships,
    )

    tmpl = template if template is not None else DEFAULT_OUTPUT_FORMAT_TEMPLATE
    # 템플릿에 action_note가 이미 하드코딩돼 있으면 <FIELD_LINES>/<FIELD_HINTS>에서 제외 (중복 방지)
    hardcoded = {name for name in ("action_note",) if f'"{name}"' in tmpl}
    active_fields = [f for f in extra_fields if f["name"] not in hardcoded]

    field_lines = "\n".join(_field_line(f) for f in active_fields)
    field_hints = "\n".join(_field_hint(f) for f in active_fields)
    move_to_hint = build_move_to_hint(
        has_location_graph=has_location_graph, has_zone=has_zone, fixed_place=fixed_place,
    )
    state_hint = build_state_hint(state_categories)

    bring_line = (
        _BRING_ALONG_SCHEMA_LINE
        if bring_along_enabled(has_location_graph=has_location_graph, fixed_place=fixed_place)
        else ""
    )

    return (
        tmpl
        .replace("<BRING_ALONG_LINE>", bring_line)
        .replace("<PHONE_LINE>", _PHONE_SCHEMA_LINE if phone_messages else "")
        .replace("<FIELD_LINES>", field_lines)
        .replace("<FIELD_HINTS>", field_hints)
        .replace("<MOVE_TO_HINT>", move_to_hint)
        .replace("<STATE_HINT>", state_hint)
        .replace("<TARGETS>", targets_block)
        .replace("<TARGETS_FOOTER>", targets_footer)
    )


def build_engine_contract(
    *,
    extra_fields:       list[dict],
    available_targets:  list[str] | None                   = None,
    key_to_alias:       dict[str, str] | None              = None,
    target_sections:    list[tuple[str, list[str]]] | None = None,
    situation_targets:  bool                               = False,
    location_graph:     dict[str, list[str]] | None        = None,
    exterior_locations: set[str] | None                    = None,
    location_zone:      dict[str, str] | None              = None,
    zone_entry:         dict[str, str] | None              = None,
    time_enabled:       bool                               = False,
    infection_enabled:  bool                               = False,
    disease_name:       str                                = "",
    include_output_schema: bool                            = True,
    output_format_override: str | None                     = None,
    relationships:      dict[str, str] | None              = None,
    state_categories:   list[dict] | None                  = None,
    fixed_place:        bool                               = False,
    talk_through_doors: bool                               = False,
    phone_messages:     bool                               = False,
) -> str:
    """계약 층 전체(세계 계약 + 관계 지도 + 출력 계약)를 한 번에 만든다.

    실행 경로는 두 조각을 따로 쓰지만(정적 블록은 Agent에 한 번, 출력 계약은 매 턴),
    **계약 프리뷰 엔드포인트**나 테스트처럼 "지금 설정이면 무엇이 주입되는가"를
    통째로 보고 싶은 호출자를 위한 단일 진입점이다.

    `relationships` 는 **한 명의 화자 시점** 관계 지도다. 주어지면 [아는 사람]
    블록으로 렌더되고, 동시에 `<TARGETS>` 목록의 관계어 라벨로도 쓰인다 — 실행
    경로(`core._apply_engine_contract` + `Agent.get_system_message`)가 같은 dict 를
    두 자리에 쓰는 것과 정확히 같다.

    `include_output_schema=False`면 출력 스키마를 뺀다 — 인터뷰 모드처럼 자연어
    산문 답변을 받아야 하는 경로용 carve-out이다.
    """
    world = build_world_contract(
        location_graph     = location_graph,
        exterior_locations = exterior_locations,
        location_zone      = location_zone,
        zone_entry         = zone_entry,
        time_enabled       = time_enabled,
        infection_enabled  = infection_enabled,
        disease_name       = disease_name,
        talk_through_doors = talk_through_doors,
        phone_messages     = phone_messages,
    ) + (build_fixed_place_contract(has_location_graph=bool(location_graph)) if fixed_place else "") \
      + build_relationship_contract(relationships or {}, key_to_alias)
    if not include_output_schema:
        return world
    return world + build_output_contract(
        available_targets or [],
        extra_fields,
        key_to_alias,
        template           = output_format_override,
        target_sections    = target_sections,
        situation_targets  = situation_targets,
        has_location_graph = bool(location_graph),
        has_zone           = bool(location_zone),
        speaker_relationships = relationships or None,
        state_categories   = state_categories,
        fixed_place        = fixed_place,
        phone_messages     = phone_messages,
    )


# ── 시작 시 검증 ──────────────────────────────────────────────────────────────

# (feature 이름, 조립된 프롬프트에 반드시 있어야 하는 토큰, 없을 때의 진단 문구)
_CONTRACT_ASSERTIONS: list[tuple[str, str, str, str]] = [
    ("location_graph", "has_location_graph", "move_to",
     "위치 그래프가 활성인데 프롬프트에 move_to 지시어가 없습니다 — 에이전트가 이동/추격을 하지 못합니다"),
    ("location_graph", "has_location_graph", "[위치 그래프",
     "위치 그래프가 활성인데 프롬프트에 [위치 그래프] 블록이 없습니다 — 에이전트가 지도를 모릅니다"),
    ("zone", "has_zone", "[구역:",
     "구역(zone)이 설정됐는데 프롬프트에 구역 표기가 없습니다 — 다른 방의 사람을 만나러 갈 방법을 모릅니다"),
    ("zone", "has_zone", "경유지",
     "구역(zone)이 설정됐는데 프롬프트에 경유지 규칙이 없습니다 — 먼 곳으로 가는 길에 들르는 곳에서 왜 멈추는지 모릅니다"),
    ("time", "time_enabled", "[시간 인식]",
     "시간 개념이 활성인데 프롬프트에 [시간 인식] 안내가 없습니다 — 에이전트가 시각을 무시합니다"),
    ("infection", "infection_enabled", "[몸 상태",
     "감염 모델이 활성인데 프롬프트에 [몸 상태] 읽는 법 안내가 없습니다 — 증상 환각이 늘어납니다"),
    ("output_schema", "include_output_schema", '"target"',
     "출력 계약이 필요한데 프롬프트에 target 스키마가 없습니다 — 발화 라우팅이 전부 실패합니다"),
    ("output_schema", "include_output_schema", '"move_to"',
     "출력 계약이 필요한데 프롬프트에 move_to 스키마가 없습니다 — 이동이 전혀 일어나지 않습니다"),
    ("output_schema", "include_output_schema", "update_appearance",
     "출력 계약이 필요한데 프롬프트에 update_appearance 스키마가 없습니다 — 외모 변경이 전달되지 않습니다"),
]


def verify_contract(
    prompt: str,
    *,
    has_location_graph:    bool = False,
    has_zone:              bool = False,
    time_enabled:          bool = False,
    infection_enabled:     bool = False,
    include_output_schema: bool = True,
) -> list[str]:
    """활성 feature마다 필요한 지시어가 조립된 프롬프트에 실제로 들어 있는지 확인.

    `bring_along`은 의도적으로 검사하지 않는다 — 없어도 move_to 이동·추격은 그대로
    동작하는 **선택적 보강**이고, 옛 프리즈 템플릿 오버라이드(`<BRING_ALONG_LINE>` 자리
    표시자가 없음)는 경고 없이 통과해야 한다는 불변식이 있다
    (`test_legacy_frozen_override_passes_verification`).

    문제를 발견하면 사람이 읽을 수 있는 경고 문자열 목록을 돌려준다(예외를 던지지
    않는다 — 시뮬레이션은 계속 돌아야 한다). 사용자가 옛 프리즈 템플릿을
    오버라이드로 들고 있거나, 계약 블록 주입 경로가 리팩터링 중에 끊겼을 때
    **실행 전에** 잡아내는 안전망이다.
    """
    flags = {
        "has_location_graph":    bool(has_location_graph),
        "has_zone":              bool(has_zone),
        "time_enabled":          bool(time_enabled),
        "infection_enabled":     bool(infection_enabled),
        "include_output_schema": bool(include_output_schema),
    }
    problems: list[str] = []
    for _feature, flag, token, message in _CONTRACT_ASSERTIONS:
        if flags[flag] and token not in prompt:
            problems.append(f"{message} (누락 토큰: {token!r})")
    return problems
