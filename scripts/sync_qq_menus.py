#!/usr/bin/env python3
"""Sync config/qq_menus.yaml to the QQ open platform (issue #10): the C2C bottom menu
(GET/PUT /v2/menu) and the quick-command panels (GET/POST/PUT/DELETE /v2/panels).

    python3 scripts/sync_qq_menus.py --env deploy/.env --dry-run   # show the diff, change nothing
    python3 scripts/sync_qq_menus.py --env deploy/.env             # apply only what differs

Credentials: QQ_APP_ID / QQ_CLIENT_SECRET from --env (a .env file) or the environment. The secret
and the access token are never printed. Only panels whose remark is ``lingmou-qqbot:<key>`` are
touched; panels made by hand on the web console are left alone. Without a ``menu`` section the
menu is not touched. A group panel's ``groups`` (issue #45) is ``all`` (every group), ``open``
(QQBOT_OPEN_GROUP_OPENIDS) or ``review`` (QQBOT_GROUP_OPENIDS minus the open ones); the openids come
from the same .env, never from the repository. Run it by hand when the file changes (PUT /v2/menu allows 5 calls a minute),
not on every container start.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "qq_menus.yaml"
API_BASE = os.environ.get("QQ_API_BASE", "https://api.sgroup.qq.com")  # same host as the bot adapter
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
REMARK_PREFIX = "lingmou-qqbot:"
SCOPES = ("group", "c2c")

# QQ limits (1 Chinese character counts as 2).
MENU_MAX_ITEMS, SUB_MENU_MAX_ITEMS = 10, 5
MENU_NAME_MAX, SUB_MENU_NAME_MAX = 10, 14
MAX_PANELS, PANEL_MAX_ITEMS = 20, 20
PANEL_NAME_MAX, PANEL_DESC_MAX, REMARK_MAX = 14, 30, 255
TARGET_BATCH = 20  # group_openids per POST /v2/panels or PUT /v2/panels/{id}/target
GROUP_ROLES = ("all", "open", "review")
ENV_GROUPS, ENV_OPEN_GROUPS = "QQBOT_GROUP_OPENIDS", "QQBOT_OPEN_GROUP_OPENIDS"


class ConfigError(ValueError):
    pass


class ApiError(RuntimeError):
    pass


def qq_len(text: str) -> int:
    return sum(1 if ord(ch) < 128 else 2 for ch in text)


def _text(item: dict, key: str, where: str, limit: Optional[int] = None, required: bool = True) -> str:
    value = item.get(key)
    if value is None or str(value).strip() == "":
        if required:
            raise ConfigError(f"{where} 缺少 {key}")
        return ""
    value = str(value).strip()
    if limit is not None and qq_len(value) > limit:
        raise ConfigError(f"{where} 的 {key}「{value}」有 {qq_len(value)} 个字符，最多 {limit} 个（1 个汉字算 2 个）")
    return value


def _link(item: dict, where: str) -> str:
    link = _text(item, "link", where)
    if not link.startswith("https://") or any(ch.isspace() for ch in link):
        raise ConfigError(f"{where} 的 link 必须是 https:// 开头的网址")
    return link


def _menu_entry(item: Any, where: str, *, top: bool) -> dict:
    if not isinstance(item, dict):
        raise ConfigError(f"{where} 必须是一个映射")
    kind = _text(item, "type", where)
    allowed = ("link", "send_message", "menu") if top else ("link", "send_message")
    if kind not in allowed:
        raise ConfigError(f"{where} 的 type 只能是 {' / '.join(allowed)}，现在是 {kind}")
    out = {"name": _text(item, "name", where, MENU_NAME_MAX if top else SUB_MENU_NAME_MAX), "type": kind}
    if kind == "link":
        out["link"] = _link(item, where)
    elif kind == "send_message":
        out["send_message"] = _text(item, "send_message", where)
    else:
        subs = item.get("sub_menu_items")
        if not isinstance(subs, list) or not subs:
            raise ConfigError(f"{where} 是 menu，要有 sub_menu_items")
        if len(subs) > SUB_MENU_MAX_ITEMS:
            raise ConfigError(f"{where} 有 {len(subs)} 个二级菜单，最多 {SUB_MENU_MAX_ITEMS} 个")
        out["sub_menu_items"] = [_menu_entry(sub, f"{where} 第 {n} 个二级菜单", top=False)
                                 for n, sub in enumerate(subs, 1)]
    return out


def parse_menu(raw: Any) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise ConfigError("menu 要写成 {items: [...]}")
    items = raw["items"]
    if len(items) > MENU_MAX_ITEMS:
        raise ConfigError(f"menu 有 {len(items)} 项，最多 {MENU_MAX_ITEMS} 项")
    return {"items": [_menu_entry(item, f"menu 第 {n} 项", top=True) for n, item in enumerate(items, 1)]}


def _panel_item(item: Any, where: str) -> dict:
    if not isinstance(item, dict):
        raise ConfigError(f"{where} 必须是一个映射")
    kind = _text(item, "type", where)
    if kind not in ("command", "link"):
        raise ConfigError(f"{where} 的 type 只能是 command / link，现在是 {kind}")
    out = {"name": _text(item, "name", where, PANEL_NAME_MAX), "type": kind}
    if kind == "command" and any(ch.isspace() for ch in out["name"]):
        # QQ sends only the part before the first space ("Claude Code" -> "/Claude", issue #73),
        # so the command_aliases entry would never match.
        raise ConfigError(f"{where} 的 name 是指令，不能有空格：QQ 只会发空格前面那段（现在是 {out['name']}）")
    desc = _text(item, "desc", where, PANEL_DESC_MAX, required=False)
    if desc:
        out["desc"] = desc
    if kind == "link":
        out["link"] = _link(item, where)
    if item.get("only_admin"):
        out["only_admin"] = True
    return out


def parse_panels(raw: Any) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("panels 要写成列表")
    if len(raw) > MAX_PANELS:
        raise ConfigError(f"panels 有 {len(raw)} 个，一个机器人最多 {MAX_PANELS} 个")
    panels, keys = [], set()
    for n, panel in enumerate(raw, 1):
        where = f"panels 第 {n} 个"
        if not isinstance(panel, dict):
            raise ConfigError(f"{where} 必须是一个映射")
        key = _text(panel, "key", where)
        if key in keys:
            raise ConfigError(f"{where} 的 key「{key}」重复了")
        keys.add(key)
        scope = _text(panel, "scope", where)
        if scope not in SCOPES:
            raise ConfigError(f"{where} 的 scope 只能是 {' / '.join(SCOPES)}，现在是 {scope}")
        items = panel.get("items")
        if not isinstance(items, list) or not items:
            raise ConfigError(f"{where} 要有 items")
        if len(items) > PANEL_MAX_ITEMS:
            raise ConfigError(f"{where} 有 {len(items)} 项，最多 {PANEL_MAX_ITEMS} 项")
        remark = REMARK_PREFIX + key
        if qq_len(remark) > REMARK_MAX:
            raise ConfigError(f"{where} 的 key 太长")
        groups = str(panel.get("groups") or "all").strip()
        if groups not in GROUP_ROLES:
            raise ConfigError(f"{where} 的 groups 只能是 {' / '.join(GROUP_ROLES)}，现在是 {groups}")
        if groups != "all" and scope != "group":
            raise ConfigError(f"{where} 的 groups 只对 scope: group 有用，私聊面板不按用户分")
        panels.append({"key": key, "scope": scope, "groups": groups, "panel": {
            "items": [_panel_item(item, f"{where} 第 {m} 项") for m, item in enumerate(items, 1)],
            "remark": remark}})
    return panels


def load_yaml(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    try:
        from ruamel.yaml import YAML
        return YAML(typ="safe").load(text)
    except ImportError:
        import yaml  # PyYAML
        return yaml.safe_load(text)


def parse_config(data: Any) -> tuple:
    """``(menu or None, panels)``; menu None means "leave the remote menu alone"."""
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层要是映射（menu、panels）")
    menu = parse_menu(data["menu"]) if data.get("menu") is not None else None
    return menu, parse_panels(data.get("panels"))


# ── QQ API ──

Transport = Callable[[str, str, Optional[dict], dict], tuple]  # (method, url, body, headers) -> (status, json)


def urllib_transport(method: str, url: str, body: Optional[dict], headers: dict) -> tuple:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read().decode("utf-8", "replace"), exc.code
    try:
        return status, json.loads(raw) if raw.strip() else {}
    except ValueError:
        return status, {"message": raw[:200]}


class QQApi:
    def __init__(self, app_id: str, secret: str, transport: Transport = urllib_transport, base: str = API_BASE):
        self._app_id, self._secret, self._transport, self._base = app_id, secret, transport, base.rstrip("/")
        self._token: Optional[str] = None
        self.calls: list = []  # (method, path), for the summary and tests

    def _scrub(self, text: str) -> str:
        for secret in (self._secret, self._token):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _ensure_token(self) -> str:
        if self._token is None:
            status, data = self._transport("POST", TOKEN_URL, {"appId": self._app_id, "clientSecret": self._secret}, {})
            token = (data or {}).get("access_token") if status < 400 else None
            if not token:
                raise ApiError(self._scrub(f"换 access token 失败（HTTP {status}）：{(data or {}).get('message', '')}，"
                                           "检查 QQ_APP_ID / QQ_CLIENT_SECRET 和 IP 白名单"))
            self._token = token
        return self._token

    def request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        headers = {"Authorization": f"QQBot {self._ensure_token()}"}
        self.calls.append((method, path.split("?")[0]))
        status, data = self._transport(method, self._base + path, body, headers)
        if status >= 400:
            detail = (data or {}).get("message") or data
            raise ApiError(self._scrub(f"{method} {path.split('?')[0]} 失败（HTTP {status}）：{detail}"))
        return data or {}

    def list_panels(self, scope: str) -> list:
        records, cursor = [], ""
        for _ in range(50):
            data = self.request("GET", f"/v2/panels?scope={scope}&limit=50" + (f"&cursor={cursor}" if cursor else ""))
            records += [r for r in data.get("records") or [] if isinstance(r, dict)]
            cursor = str(data.get("next_cursor") or "")
            if data.get("is_end", True) or not cursor:
                break
        return records


# ── Diff and plan ──

def _norm_menu(menu: Any) -> list:
    def entry(item: dict) -> dict:
        out = {k: item[k] for k in ("name", "type", "link", "send_message") if item.get(k)}
        if item.get("sub_menu_items"):
            out["sub_menu_items"] = [entry(sub) for sub in item["sub_menu_items"]]
        return out
    items = (menu or {}).get("items") if isinstance(menu, dict) else None
    return [entry(item) for item in items or [] if isinstance(item, dict)]


def _norm_items(items: Any) -> list:
    out = []
    for item in items or []:
        if isinstance(item, dict):
            row = {k: item[k] for k in ("name", "desc", "type", "link") if item.get(k)}
            if item.get("only_admin"):
                row["only_admin"] = True
            out.append(row)
    return out


def _short(openid: str) -> str:
    return openid[:8]


def _short_list(openids) -> str:
    return "、".join(_short(o) for o in openids)


def _target_actions(key: str, panel_id: str, have: set, want: set) -> list:
    """PUT /v2/panels/{id}/target add / del, at most TARGET_BATCH openids per call."""
    actions = []
    for op, word, openids in (("add", "加上", sorted(want - have)), ("del", "去掉", sorted(have - want))):
        for i in range(0, len(openids), TARGET_BATCH):
            batch = openids[i:i + TARGET_BATCH]
            actions.append((f"面板 {key} 关联的群：{word} {len(batch)} 个（{_short_list(batch)}）", "PUT",
                            f"/v2/panels/{panel_id}/target", {"op": op, "group_openids": batch}))
    return actions


def plan(api: QQApi, menu: Optional[dict], panels: list) -> list:
    """Actions ``(description, method, path, body)``; empty when everything already matches. Panels
    with ``group_openids`` (resolved from ``groups``) are ``target_type: specific``; the list call
    does not return their groups, so each is read once with GET /v2/panels/{id}."""
    actions = []
    if menu is not None:
        remote = api.request("GET", "/v2/menu").get("menu") or {}
        if _norm_menu(remote) != _norm_menu(menu):
            actions.append((f"私聊菜单：{len(_norm_menu(remote))} 项 → {len(menu['items'])} 项（整体覆盖）",
                            "PUT", "/v2/menu", {"menu": menu}))
    wanted = {p["key"]: p for p in panels}
    seen = set()
    for scope in SCOPES:
        for record in api.list_panels(scope):
            remark = str((record.get("panel") or {}).get("remark") or "")
            if not remark.startswith(REMARK_PREFIX):
                continue  # made by hand on the console: not ours
            key, panel_id = remark[len(REMARK_PREFIX):], str(record.get("panel_id") or "")
            want = wanted.get(key)
            want_type = "specific" if want is not None and want.get("group_openids") is not None else "all"
            if want is None or key in seen or want["scope"] != record.get("scope", scope) \
                    or record.get("target_type", "all") != want_type or want.get("group_openids") == []:
                reason = ("配置里没有了" if want is None else "重复" if key in seen else
                          f"没有要挂的群（groups: {want['groups']}）" if want.get("group_openids") == [] else
                          "scope 变了，删掉重建" if want["scope"] != record.get("scope", scope) else
                          "生效范围变了（全部群 / 指定群），删掉重建")
                actions.append((f"删除面板 {key}（{scope}，{reason}）", "DELETE", f"/v2/panels/{panel_id}", None))
                continue
            seen.add(key)
            if _norm_items((record.get("panel") or {}).get("items")) != _norm_items(want["panel"]["items"]):
                actions.append((f"修改面板 {key}（{scope}，{len(want['panel']['items'])} 项）", "PUT",
                                f"/v2/panels/{panel_id}", {"panel": want["panel"]}))
            if want_type == "specific":
                detail = api.request("GET", f"/v2/panels/{panel_id}")
                have = {str(g) for g in detail.get("group_openids") or []}
                actions += _target_actions(key, panel_id, have, set(want["group_openids"]))
    for key, want in wanted.items():
        if key in seen or want.get("group_openids") == []:
            continue
        body = {"scope": want["scope"], "target_type": "all", "panel": want["panel"]}
        where = "全部群" if want["scope"] == "group" else "全部私聊"
        if want.get("group_openids") is not None:
            body.update(target_type="specific", group_openids=want["group_openids"])
            where = f"{len(want['group_openids'])} 个群（{_short_list(want['group_openids'])}）"
        actions.append((f"新建面板 {key}（{want['scope']}，{len(want['panel']['items'])} 项，{where}）", "POST",
                        "/v2/panels", body))
    return actions


def resolve_groups(panels: list, env: dict) -> list:
    """Fill ``group_openids`` for panels with ``groups: open / review`` from the .env (issue #45).
    Raises ConfigError (in Chinese) when the variables needed are missing or do not fit together."""
    def split(name: str) -> list:
        return [part.strip() for part in str(env.get(name) or "").split(",") if part.strip()]
    roles = {p["groups"] for p in panels}
    if roles <= {"all"}:
        return panels
    groups, open_groups = split(ENV_GROUPS), split(ENV_OPEN_GROUPS)
    if not groups:
        raise ConfigError(f"面板按群分（groups: open / review）要用 {ENV_GROUPS}，--env 指定的 .env 里没有")
    stray = [g for g in open_groups if g not in groups]
    if stray:
        raise ConfigError(f"{ENV_OPEN_GROUPS} 里有 {len(stray)} 个群不在 {ENV_GROUPS} 里（{_short_list(stray)}）")
    if "all" in roles:
        raise ConfigError("有面板按群分（groups: open / review）时，不要再留 groups: all 的群面板：同一个群同时挂两个"
                          "面板时 QQ 怎么显示没有文档")
    targets = {"open": [g for g in groups if g in open_groups], "review": [g for g in groups if g not in open_groups]}
    out = []
    for panel in panels:
        if panel["groups"] == "all":
            out.append(panel)
            continue
        chosen = targets[panel["groups"]]  # may be empty, e.g. a bot without a presale group: not created
        if len(chosen) > TARGET_BATCH:
            raise ConfigError(f"面板 {panel['key']} 要挂 {len(chosen)} 个群，新建时一次最多 {TARGET_BATCH} 个，"
                              "脚本还不支持更多")
        out.append({**panel, "group_openids": chosen})
    return out


def masked(body: Any) -> Any:
    """*body* with every openid list cut to 8-character prefixes, for printing."""
    if isinstance(body, dict):
        return {k: ([_short(str(v)) + "…" for v in value] if k.endswith("_openids") and isinstance(value, list)
                    else masked(value)) for k, value in body.items()}
    if isinstance(body, list):
        return [masked(v) for v in body]
    return body


# ── CLI ──

def read_env_file(path: Path) -> dict:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def main(argv: Optional[list] = None, transport: Transport = urllib_transport, out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(description="把 config/qq_menus.yaml 同步到 QQ 开放平台（私聊菜单 + 指令面板）")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="配置文件，默认 config/qq_menus.yaml")
    parser.add_argument("--env", type=Path, help="读 QQ_APP_ID / QQ_CLIENT_SECRET（面板按群分时还有 QQBOT_GROUP_OPENIDS、"
                        "QQBOT_OPEN_GROUP_OPENIDS）的 .env 文件；不给就用环境变量")
    parser.add_argument("--dry-run", action="store_true", help="只查询并打印差异，不做任何修改")
    args = parser.parse_args(argv)

    def say(text: str) -> None:
        print(text, file=out)

    try:
        menu, panels = parse_config(load_yaml(args.config))
    except (ConfigError, OSError) as exc:
        say(f"配置有误，没有同步：{exc}")
        return 2
    env = {**os.environ, **(read_env_file(args.env) if args.env else {})}
    app_id, secret = env.get("QQ_APP_ID", "").strip(), env.get("QQ_CLIENT_SECRET", "").strip()
    if not app_id or not secret:
        say("缺少 QQ_APP_ID 或 QQ_CLIENT_SECRET（用 --env 指定 .env 文件，或设环境变量）")
        return 2
    try:
        panels = resolve_groups(panels, env)
    except ConfigError as exc:
        say(f"配置有误，没有同步：{exc}")
        return 2
    api = QQApi(app_id, secret, transport)
    try:
        actions = plan(api, menu, panels)
        if not actions:
            say("和线上一致，不用改。")
            return 0
        say(("要做的改动（--dry-run，没有执行）：" if args.dry_run else "要做的改动：")
            + "".join(f"\n  - {desc}" for desc, *_ in actions))
        if args.dry_run:
            for desc, method, path, body in actions:
                if body is not None:
                    say(f"\n{method} {path}\n{json.dumps(masked(body), ensure_ascii=False, indent=2)}")
            return 0
        for desc, method, path, body in actions:
            api.request(method, path, body)
            say(f"已完成：{desc}")
    except ApiError as exc:
        say(f"同步失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
