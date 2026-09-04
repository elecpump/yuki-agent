import unicodedata

_KEY_STOPWORDS = (
    "用户的",
    "用户",
    "相关",
    "个人",
    "游戏偏好",
    "偏好",
    "信息",
    "事实",
)


def normalize_surface(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(
        char
        for char in normalized
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    )


def normalize_canonical_key(value: str, aliases: dict[str, str] | None = None) -> str:
    normalized = normalize_surface(value)
    for stopword in _KEY_STOPWORDS:
        normalized = normalized.replace(normalize_surface(stopword), "")
    if aliases:
        normalized = aliases.get(normalized, normalized)
    return normalized
