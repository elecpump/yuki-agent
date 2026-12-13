import re

_NEWS = re.compile(r"新闻|快讯|媒体报道|头条|资讯|\b(?:news|headlines)\b", re.IGNORECASE)
_LOOKUP = re.compile(
    r"联网|上网|搜一下|搜一搜|搜索|查一查|查一下|帮我查|实时|https?://|"
    r"(?:打开|访问|读取|浏览|看看).{0,45}(?:官网|首页|主页|网页|网站|链接|网址)|"
    r"(?:今天|明天|现在|最新).{0,20}(?:多少|价格|行情|预报|汇率|天气)|"
    r"\b(?:search online|look up|browse the web)\b",
    re.IGNORECASE,
)
_FOLLOWUP = re.compile(
    r"关键词|关键字|查好|搜到|查到|结果呢|换个|再试|重新查|接着查|继续搜|来源|"
    r"链接|网页|打开|核实|验证|查得|查完|搜完|刚才.{0,8}(搜|查)|"
    r"^(?:好[的啊]?|可以|继续|试试|那.{1,12}呢|.{1,10}呢)[。！!？?]*$"
)


def requests_news(text: str) -> bool:
    return bool(_NEWS.search(text))


def requests_web(text: str) -> bool:
    return bool(_LOOKUP.search(text) or requests_news(text))


def web_followup(text: str) -> bool:
    return bool(_FOLLOWUP.search(text.strip()))
