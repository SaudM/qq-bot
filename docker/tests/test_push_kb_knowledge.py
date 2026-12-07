"""scripts/push_kb_knowledge.py (issue #16): parsing only, no network."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _find(*candidates: Path) -> Path:
    return next(p for p in candidates if p.is_file())


SCRIPT = _find(HERE.parent / "push_kb_knowledge.py", HERE.parents[1] / "scripts" / "push_kb_knowledge.py")
KNOWLEDGE = _find(HERE.parent / "templates" / "knowledge.md", HERE.parents[1] / "config" / "knowledge.md")
_spec = importlib.util.spec_from_file_location("push_kb_knowledge", SCRIPT)
pkk = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pkk
_spec.loader.exec_module(pkk)


def test_parse_pairs_and_link_directory():
    text = "\n".join([
        "## 精选问答", "", "问：怎么退款？", "答：发邮件 [a](https://x.invalid/a)，见 [退款](https://x.invalid/refund)",
        "", "问：没有答案的问", "不是答", "", "## 链接目录", "",
        "- CC Switch：一键导入 → https://x.invalid/cc", "- 不是目录项", ""])
    assert pkk.parse_knowledge(text) == [
        {"q": "怎么退款？", "a": "发邮件 [a](https://x.invalid/a)，见 [退款](https://x.invalid/refund)",
         "source": "https://x.invalid/refund"},
        {"q": "CC Switch：一键导入", "a": "教程链接：https://x.invalid/cc", "source": "https://x.invalid/cc"},
    ]


def test_shipped_knowledge_parses_into_qa_and_links():
    text = KNOWLEDGE.read_text(encoding="utf-8")
    items = pkk.parse_knowledge(text)
    assert len(items) == text.count("\n问：") + text.count(" → http")
    assert all(it["q"] and it["a"] and it["source"].startswith("https://") for it in items)


def test_read_env_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# c\nLMU_KB_API_URL="https://kb.invalid"\nLMU_KB_IDS=abc\n\nBROKEN\n', encoding="utf-8")
    env = pkk.read_env(f)
    assert env["LMU_KB_API_URL"] == "https://kb.invalid" and env["LMU_KB_IDS"] == "abc"
