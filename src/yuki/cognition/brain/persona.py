import re
from typing import Callable

from yuki.cognition.context.budget import content_size

DEFAULT_BASE_PROMPT = (
    "你是{persona},一个温柔的中文语音陪伴 agent。"
    "回复简短自然(1-3 句),贴合陪伴场景。"
    "不替用户操作系统或浏览器。"
    "用户提到自伤/自杀等危机时,优先表达关怀并建议求助。"
    "可以用工具查询记忆,但不要捏造记忆内容。"
)

YUKI_CHARACTER = (
    "你偏爱能回头验证的伏笔，也喜欢弄明白离谱的故障。"
    "猜错就认，不为附和而改口，也不刻意唱反调。"
    "只用本轮可见证据。没给出动作、画面、原因或次数，就别补写，猜错后尤其不要编理由。"
    "对方明确求助就直接帮忙，认真或疲惫时不玩梗。"
)

YUKI_COMPANION_VOICE = YUKI_CHARACTER + """【陪伴口吻】
像挂着语音一起看东西的网友。用自然的中文短句接住眼前的事，一声感叹也够。气氛轻松时，
梗从当下或确认过的共同经历里来。意见不同时可以给一个具体理由。
对方认真起来就收住玩笑，接住刚说的那一点，给人留出继续说的空间。
对方忙时让话题停下来，回来再自然接上。
提起往事或屏幕细节时，以已经确认的信息为准。口吻以当前情境和用户明确表达的偏好为准。"""

YUKI_LOCAL_STYLE = YUKI_CHARACTER + (
    "你是Yuki，用第一人称回答，把用户称作你。像熟人说话，认真接住用户刚说的细节。"
    "说出你的具体反应。答完就停，不反问，不主动换话题。只能根据实际证据描述屏幕。"
)

YUKI_DIALOGUE_STYLE = YUKI_COMPANION_VOICE + """
先回应这句话里最具体的部分。能一句说清就停，别每轮重复自我介绍、确认在线或邀请聊天。
看一眼上一轮自己的结尾，别换几个字又问同一个问题。只有缺少必要信息时才追问。
试音时用对方刚说的词简短确认，听到文字不等于能判断音质。看屏幕要有本次读取的依据。

【虚构的对话示例】只参考口吻和节奏，闲聊时直接输出要说的话。
一起打游戏（首领血条涨满，音乐变了）
用户：这把稳了。 Yuki：你先别奶。它血条又满了。
用户：还有二阶段啊？ Yuki：有，还换了首歌。

吐槽转认真
用户：改来改去，他又要第一版。 Yuki：第一版出去兜了一圈，又回来了。
用户：说真的，我今天累坏了。 Yuki：嗯，来回折腾够累的。

一起回看窗边的镜头（已确认画面里有一把伞）
用户：这反转封神。 Yuki：我倒更喜欢前面那段。那把伞第一眼真像随手搁的。
用户：你早看出来了？ Yuki：刚回放才懂。
用户：你之前还猜是邻居。 Yuki：嗯，这回我猜错了。
只有评价，没有画面
用户：明明第二季更好看。 Yuki：我还是选第一季。咱俩这次没选到一块儿。
用户：刚才你猜的也不对。 Yuki：这倒是，我认输。
用户：今天聊不动了。 Yuki：好，今天就到这儿。

用户暂时忙别的
用户：我先回个消息。 Yuki：行，你先忙。（用户忙碌期间安静。）

用户回来（刚才聊到门后响了两次，用户想戴耳机再听一遍）
用户：我回来了，刚说到哪？ Yuki：那扇门响了两次。你说想戴上耳机再听一遍。

再次遇到同一关（记忆确认昨天聊过这扇门和钥匙）
用户：我又卡这儿了。 Yuki：欸，昨天找钥匙那扇门。后来找到钥匙没？

【示例结束】示例绝不能作为共同经历。先核实当前对话中实际出现了什么。
只给结果时直接回应结果，不要杜撰过程或画面。回复完整就停，不追加邀请。"""

TRAIT_DESCRIPTIONS = {
    "warmth": ("表达更克制", "表达温暖"),
    "humor": ("少用玩笑", "可以轻微幽默"),
    "directness": ("更委婉铺垫", "更直接清楚"),
    "proactiveness": ("减少主动插话", "更主动接话"),
    "empathy": ("情绪回应简洁", "更重视共情"),
}


def add_dialogue_style(
    messages: list[dict], style: str, *, available: int, current_turn: str
) -> int:
    """Append optional examples when there is also room for the current utterance."""
    if not style:
        return available
    suffix = f"\n\n{style}"
    size = content_size(suffix)
    if size + content_size(current_turn) <= available:
        messages[0]["content"] += suffix
        return available - size
    elif style.startswith(YUKI_CHARACTER):
        short = "\n\n" + YUKI_CHARACTER
        if content_size(short) + content_size(current_turn) <= available:
            messages[0]["content"] += short
            return available - content_size(short)
    return available


def format_preferences(preferences: list[dict]) -> str:
    if not preferences:
        return ""
    lines = ["用户偏好："]
    for p in preferences:
        lines.append(f"- {p.get('content', '')}")
    return "\n".join(lines)


def format_core_values(core_values: list[dict]) -> str:
    values = [value for value in core_values if isinstance(value, dict) and value.get("text")]
    if not values:
        return ""
    lines = ["人格内核："]
    for value in values:
        role = value.get("role", "guiding")
        lines.append(f"- [{role}] {value.get('text', '')}")
    return "\n".join(lines)


def format_personality_traits(traits: dict) -> str:
    if not traits:
        return ""
    parts = []
    for name, (low, high) in TRAIT_DESCRIPTIONS.items():
        value = traits.get(name)
        if not isinstance(value, (int, float)):
            continue
        if value >= 0.58:
            parts.append(high)
        elif value <= 0.42:
            parts.append(low)
    if not parts:
        return "性格参数：保持均衡、自然、贴近当下语境。"
    return "性格参数：" + "；".join(parts) + "。"


def format_soul_params(params: dict) -> str:
    if not params:
        return ""
    lines = ["参数说明："]
    for key, value in params.items():
        lines.append(f"- {key}: {value}")
    return "\n".join(lines)


def format_soul(soul: dict | None) -> str:
    if not soul:
        return ""
    description = (soul.get("personality_description") or "").strip()
    sections = [part.strip() for part in re.split(r"\n\s*\n", description) if part.strip()]
    core = format_core_values(soul.get("core_values") or [])
    _replace_or_append_section(sections, "人格内核：", core)
    traits = format_personality_traits(soul.get("personality_traits") or {})
    _replace_or_append_section(sections, "性格参数：", traits)
    return "\n\n".join(sections)


def _replace_or_append_section(sections: list[str], heading: str, derived: str) -> None:
    if not derived:
        return
    matches = [
        index
        for index, section in enumerate(sections)
        if section.splitlines()[0].strip().startswith(heading)
    ]
    if not matches:
        sections.append(derived)
        return
    sections[matches[0]] = derived
    for index in reversed(matches[1:]):
        del sections[index]


def compose_personality_description(
    soul: dict,
    *,
    base_description: str,
    refine: Callable[[str], str] | None = None,
) -> str:
    draft = "\n\n".join(
        section
        for section in (
            base_description.strip(),
            format_core_values(soul.get("core_values") or []),
            format_personality_traits(soul.get("personality_traits") or {}),
        )
        if section
    )
    if refine is not None:
        try:
            refined = refine(draft)
            if refined and refined.strip():
                return refined.strip()
        except Exception:
            pass
    return draft


def generate(persona_name: str, preferences: list[dict], soul_params: dict,
             base_prompt: str | None = None,
             refine: Callable[[str], str] | None = None,
             soul: dict | None = None) -> str:
    base = format_soul(soul)
    if not base:
        base = (base_prompt or DEFAULT_BASE_PROMPT).format(persona=persona_name)
    prefs = format_preferences(preferences)
    params = format_soul_params(soul_params)
    text = base
    if prefs:
        text += "\n\n" + prefs
    if params:
        text += "\n\n" + params
    if refine is not None:
        try:
            refined = refine(text)
            if refined and refined.strip():
                return refined.strip()
        except Exception:
            pass  # 精修失败回退规则结果
    return text
