"""CLI tool to test link extraction and cleaning against real share text or URLs.

Usage:
    python -m ocean_helper_bot.features.link_cleaner.check "分享文案或链接" [...]
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from ocean_helper_bot.features.link_cleaner.handler import extract_urls
from ocean_helper_bot.features.link_cleaner.rules import RuleStore
from ocean_helper_bot.features.link_cleaner.service import clean_links


async def _run(inputs: list[str], *, proxy_url: str | None, store: RuleStore | None) -> None:
    for index, text in enumerate(inputs, start=1):
        urls = extract_urls(text)
        print(f"[{index}] 提取: {urls or '(无链接)'}")
        if not urls:
            continue
        cleaned = await clean_links(urls, proxy_url=proxy_url, store=store)
        if cleaned:
            for item in cleaned:
                print(f"    -> {item}")
        else:
            print("    -> (无需修改或解析失败，不回复)")


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="使用当前规则实测链接提取与清洗结果")
    parser.add_argument("inputs", nargs="*", help="待测试的链接或分享文案（留空则从标准输入按行读取）")
    parser.add_argument("--proxy", default=os.environ.get("PROXY_URL", "").strip() or None, help="HTTP/SOCKS5 代理地址")
    parser.add_argument("--db", default=None, help="可选：指定 SQLite 规则库路径（默认使用内置规则）")
    args = parser.parse_args(argv)

    items = args.inputs
    if not items:
        items = [line.strip() for line in sys.stdin if line.strip()]
    if not items:
        parser.print_help()
        return

    store = RuleStore(Path(args.db)) if args.db else None
    asyncio.run(_run(items, proxy_url=args.proxy, store=store))


if __name__ == "__main__":
    main()
