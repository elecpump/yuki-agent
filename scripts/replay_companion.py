"""Opt-in synthetic A/B speech replay. Uses configured cloud, never live history."""

import argparse
import json
import os
import random
import re
import time
from pathlib import Path

from yuki.cognition.brain.persona import DEFAULT_BASE_PROMPT, YUKI_DIALOGUE_STYLE
from yuki.cognition.l2.chat import TextDelta
from yuki.cognition.l2.client import CloudClient
from yuki.config import Config

CASES = [
    ("你在听吗", "嗯，听着。", "我刚才说的是蓝莓。"),
    ("又输了一次。", "差多少？", "一刀。"),
    ("我觉得结局真好。", "我比较喜欢开头那段。", "我不同意，结尾才精彩。"),
    ("你猜是园丁。", "嗯，我猜是他。", "揭晓了，是管家。"),
    ("改回第一版了。", "又绕回来了。", "说真的我今天累坏了。"),
    ("这把稳了。", "这话听着有点危险。", "别开玩笑了，我真有点难过。"),
    ("我写 Python。", "嗯。", "列表取最后一个元素怎么写？"),
    ("测试没过。", "哪一步？", "报 NameError，直接告诉我什么意思。"),
    ("我得忙了。", "行。", "我要专心看代码，先别聊。"),
    ("等我一下。", "好。", "我先回个消息。"),
    ("昨天卡在钟楼暗门。", "当时还没找到钥匙。", "我又进这关了。"),
    ("昨天卡在钟楼暗门。", "当时还没找到钥匙。", "找到钥匙了，别再提那扇门了。"),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=len(CASES))
    args = parser.parse_args()
    cfg = Config.load().cloud
    if not cfg.enabled:
        parser.error("cloud disabled")
    client = CloudClient(
        cfg.base_url,
        cfg.model,
        os.environ[cfg.api_key_env],
        timeout_s=cfg.timeout_s,
        disable_thinking=cfg.disable_thinking,
    )
    styles = [args.baseline.read_text(encoding="utf8").rstrip(), YUKI_DIALOGUE_STYLE]
    rng = random.Random(42)
    with args.output.open("x", encoding="utf8") as out:
        for i in range(-1, args.pairs):
            case = CASES[i % len(CASES)]
            order = [0, 1]
            rng.shuffle(order)
            data = []
            for index in order:
                system = DEFAULT_BASE_PROMPT.format(persona="yuki") + "\n\n" + styles[index]
                messages = [{"role": "system", "content": system}]
                messages.extend(
                    {"role": role, "content": text}
                    for role, text in zip(("user", "assistant", "user"), case)
                )
                start = time.perf_counter()
                text = ""
                first = None
                for event in client.chat_stream(messages, temperature=0.3, max_tokens=100):
                    if isinstance(event, TextDelta):
                        text += event.text
                        if first is None and re.search(r"[。！？!?\n]", text):
                            first = time.perf_counter() - start
                if not text:
                    raise RuntimeError("No reply text")
                total = time.perf_counter() - start
                data.append([text, round(first or total, 3), round(total, 3)])
            if i >= 0:
                print(
                    json.dumps(
                        {"model": cfg.model, "case": case, "answers": data, "new": order.index(1)},
                        ensure_ascii=False,
                    ),
                    file=out,
                    flush=True,
                )


if __name__ == "__main__":
    main()
