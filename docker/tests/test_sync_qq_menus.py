"""Unit tests for scripts/sync_qq_menus.py (issue #10). No network: a fake transport plays the QQ API.

Runs from a checkout (``docker/tests``) and in the image's test stage, where the Dockerfile copies the
script and config/qq_menus.yaml next to the tests' parent directory.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _find(*candidates: Path) -> Path:
    return next(p for p in candidates if p.is_file())


SCRIPT = _find(HERE.parent / "sync_qq_menus.py", HERE.parents[1] / "scripts" / "sync_qq_menus.py")
SHIPPED = _find(HERE.parent / "qq_menus.yaml", HERE.parents[1] / "config" / "qq_menus.yaml")

_spec = importlib.util.spec_from_file_location("sync_qq_menus", SCRIPT)
sqm = importlib.util.module_from_spec(_spec)
sys.modules["sync_qq_menus"] = sqm
_spec.loader.exec_module(sqm)

SECRET, TOKEN = "fake-secret-0000", "fake-token-1111"

CONFIG = """
menu:
  items:
    - {name: "官方文档", type: link, link: "https://docs.example.invalid"}
panels:
  - key: g
    scope: group
    items:
      - {name: "怎么开通", desc: "开通", type: command}
"""


class FakeQQ:
    """Remote state + recorded calls. ``fail`` maps (method, path-prefix) -> (status, body)."""

    def __init__(self, menu=None, panels=None, fail=None):
        self.menu = menu or {}
        self.panels = panels or []  # records as returned by GET /v2/panels
        self.fail = fail or {}
        self.calls = []

    def __call__(self, method, url, body, headers):
        if url == sqm.TOKEN_URL:
            return (200, {"access_token": TOKEN, "expires_in": 7200}) if body["clientSecret"] == SECRET else (
                401, {"message": "invalid appid or secret"})
        assert headers["Authorization"] == f"QQBot {TOKEN}"
        path = url[len(sqm.API_BASE):]
        self.calls.append((method, path.split("?")[0], copy.deepcopy(body)))
        for (m, prefix), answer in self.fail.items():
            if m == method and path.startswith(prefix):
                return answer
        if method == "GET" and path == "/v2/menu":
            return 200, {"menu": self.menu}
        if method == "GET" and path.startswith("/v2/panels?"):
            scope = path.split("scope=")[1].split("&")[0]
            return 200, {"records": [r for r in self.panels if r["scope"] == scope], "is_end": True}
        return 200, {}

    def writes(self):
        return [(m, p) for m, p, _ in self.calls if m != "GET"]


def run(tmp_path, fake, *args, config=CONFIG):
    cfg = tmp_path / "qq_menus.yaml"
    cfg.write_text(config, encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text(f"QQ_APP_ID=1\nQQ_CLIENT_SECRET={SECRET}\n", encoding="utf-8")
    out = io.StringIO()
    code = sqm.main(["--config", str(cfg), "--env", str(env), *args], transport=fake, out=out)
    return code, out.getvalue()


def _record(key="g", scope="group", items=None, panel_id="P1", target_type="all"):
    return {"panel_id": panel_id, "scope": scope, "target_type": target_type, "panel": {
        "items": items if items is not None else [{"name": "怎么开通", "desc": "开通", "type": "command"}],
        "remark": f"lingmou-qqbot:{key}", "version": 1}}


IN_SYNC_MENU = {"items": [{"name": "官方文档", "type": "link", "link": "https://docs.example.invalid"}]}


# ── config validation ──

def test_shipped_config_is_valid():
    menu, panels = sqm.parse_config(sqm.load_yaml(SHIPPED))
    assert menu and 1 <= len(menu["items"]) <= sqm.MENU_MAX_ITEMS
    assert panels and all(p["scope"] in sqm.SCOPES for p in panels)


def test_qq_length_counts_chinese_as_two():
    assert sqm.qq_len("Claude Code") == 11 and sqm.qq_len("官方文档") == 8 and sqm.qq_len("a中") == 3


@pytest.mark.parametrize("bad, message", [
    ({"menu": {"items": [{"name": "超过十个字符的名", "type": "link", "link": "https://x.invalid"}]}}, "最多 10 个"),
    ({"menu": {"items": [{"name": "a", "type": "link", "link": "http://x.invalid"}]}}, "https://"),
    ({"menu": {"items": [{"name": "a", "type": "switch"}]}}, "type 只能是"),
    ({"menu": {"items": [{"name": "a", "type": "link", "link": "https://x.invalid"}] * 11}}, "最多 10 项"),
    ({"menu": {"items": [{"name": "a", "type": "menu", "sub_menu_items": [
        {"name": "b", "type": "menu"}]}]}}, "type 只能是 link / send_message"),
    ({"menu": {"items": [{"name": "a", "type": "menu", "sub_menu_items": [
        {"name": "b", "type": "link", "link": "https://x.invalid"}] * 6}]}}, "最多 5 个"),
    ({"panels": [{"key": "g", "scope": "group", "items": [{"name": "超过十四个字符的名字", "type": "command"}]}]},
     "最多 14 个"),
    ({"panels": [{"key": "g", "scope": "group", "items": [{"name": "a", "type": "command", "desc": "说" * 16}]}]},
     "最多 30 个"),
    ({"panels": [{"key": "g", "scope": "guild", "items": [{"name": "a", "type": "command"}]}]}, "scope 只能是"),
    ({"panels": [{"key": "g", "scope": "group", "items": [{"name": "a", "type": "link"}]}]}, "缺少 link"),
    ({"panels": [{"key": "g", "scope": "group", "items": [{"name": "a", "type": "command"}]}] * 2}, "重复"),
    ({"panels": [{"key": "g", "scope": "group", "items": []}]}, "要有 items"),
])
def test_bad_config_is_refused_before_any_call(tmp_path, bad, message):
    fake = FakeQQ()
    code, out = run(tmp_path, fake, config=json.dumps(bad, ensure_ascii=False))
    assert code == 2 and message in out and fake.calls == []


# ── plan and apply ──

def test_dry_run_only_reads(tmp_path):
    fake = FakeQQ()
    code, out = run(tmp_path, fake, "--dry-run")
    assert code == 0 and fake.writes() == []
    assert "私聊菜单" in out and "新建面板 g" in out and "没有执行" in out


def test_in_sync_makes_no_writes(tmp_path):
    fake = FakeQQ(menu=IN_SYNC_MENU, panels=[_record()])
    code, out = run(tmp_path, fake)
    assert code == 0 and fake.writes() == [] and "不用改" in out


def test_missing_remote_is_created_with_right_payloads(tmp_path):
    fake = FakeQQ()
    code, _ = run(tmp_path, fake)
    assert code == 0 and fake.writes() == [("PUT", "/v2/menu"), ("POST", "/v2/panels")]
    bodies = {(m, p): b for m, p, b in fake.calls}
    assert bodies[("PUT", "/v2/menu")] == {"menu": IN_SYNC_MENU}
    assert bodies[("POST", "/v2/panels")] == {"scope": "group", "target_type": "all", "panel": {
        "items": [{"name": "怎么开通", "type": "command", "desc": "开通"}], "remark": "lingmou-qqbot:g"}}


def test_changed_panel_is_updated_stale_ours_deleted_others_untouched(tmp_path):
    hand_made = {"panel_id": "H", "scope": "group", "panel": {"items": [{"name": "x", "type": "command"}],
                                                              "remark": "运营手工建的"}}
    fake = FakeQQ(menu=IN_SYNC_MENU, panels=[
        _record(items=[{"name": "旧的", "type": "command"}]), _record(key="old", panel_id="P2"), hand_made])
    code, out = run(tmp_path, fake)
    assert code == 0
    assert sorted(fake.writes()) == [("DELETE", "/v2/panels/P2"), ("PUT", "/v2/panels/P1")]
    assert "/v2/panels/H" not in str(fake.calls)


def test_scope_change_deletes_and_recreates(tmp_path):
    fake = FakeQQ(menu=IN_SYNC_MENU, panels=[_record(scope="c2c")])
    code, _ = run(tmp_path, fake)
    assert code == 0 and fake.writes() == [("DELETE", "/v2/panels/P1"), ("POST", "/v2/panels")]


def test_menu_section_absent_leaves_remote_menu_alone(tmp_path):
    fake = FakeQQ(menu={"items": [{"name": "别人的", "type": "link", "link": "https://x.invalid"}]}, panels=[_record()])
    code, _ = run(tmp_path, fake, config="panels:" + CONFIG.split("panels:")[1])
    assert code == 0 and ("GET", "/v2/menu", None) not in fake.calls and fake.writes() == []


def test_api_error_is_readable_and_leaks_no_credentials(tmp_path):
    fake = FakeQQ(fail={("PUT", "/v2/menu"): (403, {"message": f"无权限 {TOKEN}"})})
    code, out = run(tmp_path, fake)
    assert code == 1 and "同步失败：PUT /v2/menu 失败（HTTP 403）：无权限" in out
    assert TOKEN not in out and SECRET not in out


def test_bad_credentials_message(tmp_path):
    fake = FakeQQ()
    cfg = tmp_path / "c.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text("QQ_APP_ID=1\nQQ_CLIENT_SECRET=wrong-secret\n", encoding="utf-8")
    out = io.StringIO()
    code = sqm.main(["--config", str(cfg), "--env", str(env)], transport=fake, out=out)
    assert code == 1 and "换 access token 失败" in out.getvalue() and "wrong-secret" not in out.getvalue()


def test_every_shipped_panel_command_has_an_alias():
    """QQ sends a panel command as "/<name>"; the bot only understands it via command_aliases."""
    group_admin = _find(HERE.parent / "templates" / "qq_group_admin.yaml",
                        HERE.parents[1] / "config" / "qq_group_admin.yaml")
    aliases = {"".join(str(k).lstrip("/").split()).lower()
               for k in (sqm.load_yaml(group_admin).get("command_aliases") or {})}
    _, panels = sqm.parse_config(sqm.load_yaml(SHIPPED))
    commands = {"".join(item["name"].split()).lower()
                for p in panels for item in p["panel"]["items"] if item["type"] == "command"}
    assert commands and commands <= aliases, commands - aliases


def test_missing_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("QQ_APP_ID", raising=False)
    monkeypatch.delenv("QQ_CLIENT_SECRET", raising=False)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    out = io.StringIO()
    assert sqm.main(["--config", str(cfg)], transport=FakeQQ(), out=out) == 2
    assert "缺少 QQ_APP_ID" in out.getvalue()
