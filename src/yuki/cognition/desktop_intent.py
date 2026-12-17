"""Explicit requests to examine what is on screen right now."""

import re

_SURFACE = r"(?:桌面|屏幕|当前窗口|前台窗口|这个窗口|当前页面|这个页面|当前画面)"
_INSPECT = re.compile(
    r"(?:^|[，,。！？!?]|帮我|帮忙|给我|请|麻烦|你|能否|可以|能|试着|y?uki|小雪)"
    r"(?:看(?:一看|一下|下|看|见|到|得见|得到)?|读(?:取|一下|出)?|识别|观察|分析|描述|总结|解释)"
    rf"(?:一下|下)?(?:我|我这边|电脑|的|正在|现在|当前|此刻|这个|这块|上|[，,])*{_SURFACE}"
    rf"|{_SURFACE}(?:上|里|中|的|都|现在|目前|正在|显示|打开|有|是|写|着|了|内容|能|你|看到|看见)*"
    r"(?:什么|啥|哪些|哪[个些]|看得到吗|看得见吗|能看到吗|识别一下|分析一下)"
    r"|(?:我|电脑)(?:现在|当前)(?:打开|在用|开着|在看)(?:的|了|着|是)*(?:什么|哪个)(?:软件|程序|应用|窗口|网页)"
    r"|(?:what(?:'s|is)on(?:my|the)(?:screen|desktop)|(?:lookat|read|describe|canyousee)my(?:screen|desktop))",
    re.IGNORECASE,
)
_EXCLUDE = re.compile(
    r"不要|别看|别读|别识别|别分析|不许|不用|无需|禁止|不想|停止|"
    r"怎么(?:才能)?(?:看|识别|读取)|如何(?:看|识别|读取)|假设|如果|比如|举例|翻译|这句话|这条指令|"
    r"我看到|我看见|我能看到|没让你|不是让你|桌面端|桌面应用|桌面程序|桌面版|桌面客户端|"
    r"屏幕分辨率|屏幕共享|屏幕刷新率|我在看|我正在看|看屏幕太久|屏幕是什么做的|"
    r"don't|donot|never", re.IGNORECASE,
)


def compare_recent_scene(text: str) -> bool:
    return bool(re.search(
        r"上一帧|前后画面|(?:刚才|刚刚|几秒前).{0,12}(?:发生|变化|区别|不同|对比|画面|相比)"
        r"|(?:屏幕|画面).{0,8}(?:有何变化|有什么变化|和刚才|跟刚才)"
        r"|what just happened|previous frame", text, re.IGNORECASE,
    ))


def requests_screen(text: str) -> bool:
    compact = "".join(text.split())
    if _EXCLUDE.search(compact):
        return False
    if re.fullmatch(r"(?:电脑)?(?:桌面|屏幕)是什么[？?。]*", compact):
        return False
    if re.search(
        rf"{_SURFACE}(?:上|里|中|的)*.{{0,12}}(?:按钮|控件|图标)(?:在哪|在哪里|的位置)", compact,
    ):
        return True
    if compare_recent_scene(text) and re.search(
        r"(?:屏幕|画面|当前窗口).{0,12}(?:什么|哪些|怎么|有何|了吗|吗[？?]?$)", compact,
    ):
        return True
    return bool(_INSPECT.search(compact))


def current_screen_only(text: str) -> bool:
    if compare_recent_scene(text) and not re.search(r"记忆|历史|上次", text):
        return requests_screen(text)
    return requests_screen(text) and not re.search(r"之前|上次|刚才|以前|记忆|历史|对比", text)
