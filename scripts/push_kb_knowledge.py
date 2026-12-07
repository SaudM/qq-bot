#!/usr/bin/env python3
"""Load config/knowledge.md into an LMU knowledge base (issue #16): every 问/答 pair and every
link-directory line becomes one entry, written with ``POST /api/openapi/kb/pushData`` in
``index`` mode (each q is embedded as is).

    python3 scripts/push_kb_knowledge.py --env <.env> --dry-run   # print what would be written
    python3 scripts/push_kb_knowledge.py --env <.env>             # write

Needs LMU_KB_API_URL, LMU_KB_API_KEY and LMU_KB_IDS (the first ID is written to), from --env or
the environment. Safe to re-run: LMU skips entries whose q and a are already there, so
``insertLen`` counts only new or changed ones. An entry whose text changed is added as a new
one; the old one stays until it is deleted in the console. The key is never printed.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "config" / "knowledge.md"
PUSH_PATH = "/api/openapi/kb/pushData"
BATCH = 50
_LINK_RE = re.compile(r"\((https?://[^)\s]+)\)")
_DIR_RE = re.compile(r"^- (.+?) → (https?://\S+)\s*$")


def parse_knowledge(text: str) -> list:
    """``[{"q", "a", "source"}]``: 问/答 pairs (source = the last link in the answer: knowledge.md
    ends every answer with its source) and
    link-directory lines ``- 名称：说明 → URL``."""
    items: list = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("问：") and i + 1 < len(lines) and lines[i + 1].startswith("答："):
            answer = lines[i + 1][2:].strip()
            links = _LINK_RE.findall(answer)
            items.append({"q": line[2:].strip(), "a": answer, "source": links[-1] if links else ""})
            continue
        m = _DIR_RE.match(line)
        if m:
            items.append({"q": m.group(1).strip(), "a": f"教程链接：{m.group(2)}", "source": m.group(2)})
    return items


def read_env(path) -> dict:
    env = dict(os.environ)
    if path:
        for raw in Path(path).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def push(url: str, key: str, kb_id: str, data: list) -> int:
    body = json.dumps({"kbId": kb_id, "mode": "index", "data": data}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + PUSH_PATH, data=body, method="POST",
                                 headers={"apikey": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 200:
        raise RuntimeError(f"code={payload.get('code')} {payload.get('statusText') or payload.get('message')}")
    return int((payload.get("data") or {}).get("insertLen") or 0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", help=".env file with LMU_KB_*")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    items = parse_knowledge(KNOWLEDGE.read_text(encoding="utf-8"))
    qa = sum(1 for it in items if not it["a"].startswith("教程链接："))
    print(f"{KNOWLEDGE.name}：{len(items)} 条（问答 {qa}，链接目录 {len(items) - qa}）")
    if args.dry_run:
        for it in items:
            print(f"- {it['q']}  [{it['source'] or '无来源'}]")
        return 0
    env = read_env(args.env)
    url, key = env.get("LMU_KB_API_URL", "").strip(), env.get("LMU_KB_API_KEY", "").strip()
    ids = [i.strip() for i in env.get("LMU_KB_IDS", "").split(",") if i.strip()]
    if not (url and key and ids):
        print("缺 LMU_KB_API_URL / LMU_KB_API_KEY / LMU_KB_IDS", file=sys.stderr)
        return 2
    total = 0
    for start in range(0, len(items), BATCH):
        total += push(url, key, ids[0], items[start:start + BATCH])
    print(f"已提交到知识库 #1：进入向量化队列 {total} 条（已有的相同问答不重复计）。几秒到几十秒后可检索。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
