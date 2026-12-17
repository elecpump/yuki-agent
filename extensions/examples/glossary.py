"""Local, read-only MCP example. Run via Yuki's authorized stdio configuration."""

from mcp.server.fastmcp import FastMCP

server = FastMCP("glossary")
TERMS = {
    "VAD": "语音活动检测，用来判断一段音频里是否有人说话。",
    "OCR": "光学字符识别，把图像中的文字转成可搜索的文本。",
}


@server.tool()
def lookup(term: str) -> str:
    """Look up an abbreviation in a small offline glossary."""
    return TERMS.get(term.strip().upper(), "术语表未收录")


if __name__ == "__main__":
    server.run(transport="stdio")
