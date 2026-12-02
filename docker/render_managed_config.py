"""Render the managed Hermes config from the templates in the image plus deploy-time env vars.

Run by docker/stage2-hook at every container boot (as root, before any s6 service starts):

    /opt/hermes/.venv/bin/python -I render_managed_config.py --templates DIR --out DIR

Inputs (environment, normally from the compose ``env_file: .env``):
    QQBOT_GROUP_OPENIDS     group openids, comma separated (one or more)
    QQBOT_OWNER_OPENID      the group owner's openid (exactly one)
    QQBOT_APPROVE_KEYWORDS  join-request auto-approve keywords, comma separated (one or more)
    QQBOT_REJECT_KEYWORDS   optional: join-request auto-reject list, comma separated (may be empty)

What gets filled in (by structure, via ruamel round-trip so comments and the persona block survive):
    config.yaml  platforms.qqbot.group_allow_from / group_allowed_chats  <- every group
                 platforms.qqbot.allow_admin_from / group_allow_admin_from <- the owner
                 platforms.qqbot.channel_overrides: the single template entry keyed
                 ``__ALL_GROUPS__`` is replaced by one copy per group, after the line
                 ``{{KNOWLEDGE}}`` in its system_prompt is replaced by templates/knowledge.md
    qq_group_admin.yaml  owner_openid, groups, approve_keywords, reject_keywords

Any missing / empty / malformed variable, a missing or empty knowledge.md, or a persona without
exactly one ``{{KNOWLEDGE}}`` line -> exit code 2, a Chinese message on stderr, and nothing written
to --out. The hook then stops the container.
"""

from __future__ import annotations

import argparse
import copy
import io
import os
import re
import sys
from pathlib import Path
from typing import Mapping

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, LiteralScalarString

PLACEHOLDER_GROUP = "__ALL_GROUPS__"
# A line of its own in the persona; replaced by the whole knowledge file.
PLACEHOLDER_KNOWLEDGE = "{{KNOWLEDGE}}"
CONFIG_NAME = "config.yaml"
GROUP_ADMIN_NAME = "qq_group_admin.yaml"
KNOWLEDGE_NAME = "knowledge.md"
# Same shape the plugin accepts for openids (group_admin_adapter._OPENID_RE).
_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

ENV_GROUPS = "QQBOT_GROUP_OPENIDS"
ENV_OWNER = "QQBOT_OWNER_OPENID"
ENV_KEYWORDS = "QQBOT_APPROVE_KEYWORDS"
ENV_REJECTS = "QQBOT_REJECT_KEYWORDS"  # optional
ENV_HELP = {
    ENV_GROUPS: "机器人生效的 QQ 群 openid，多个用英文逗号分隔",
    ENV_OWNER: "群主的 QQ openid，收入群审批通知、唯一能用全部斜杠命令的人",
    ENV_KEYWORDS: "入群自动通过的关键词，多个用英文逗号分隔",
}


class RenderError(Exception):
    """Bad deploy-time input or a broken template. ``str()`` is the Chinese message, one problem per line."""


def _split_list(raw: str) -> list[str]:
    seen: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def read_inputs(env: Mapping[str, str]) -> tuple[list[str], str, list[str]]:
    """Validate the three variables; collect every problem before raising."""
    problems: list[str] = []
    groups = _split_list(env.get(ENV_GROUPS, ""))
    owners = _split_list(env.get(ENV_OWNER, ""))
    owner = owners[0] if len(owners) == 1 else ""
    keywords = _split_list(env.get(ENV_KEYWORDS, ""))

    for name, empty in ((ENV_GROUPS, not groups), (ENV_OWNER, not owners), (ENV_KEYWORDS, not keywords)):
        if empty:
            problems.append(f"缺少必填环境变量 {name}：{ENV_HELP[name]}。没填，或者只填了空白和逗号")
    bad_groups = [g for g in groups if not _OPENID_RE.match(g)]
    if bad_groups:
        problems.append(f"{ENV_GROUPS} 里有 {len(bad_groups)} 个值不是合法的 openid（只能包含字母、数字、_ 和 -）")
    if len(owners) > 1:
        problems.append(f"{ENV_OWNER} 只能填一个 openid，不能用逗号分隔多个")
    elif owner and not _OPENID_RE.match(owner):
        problems.append(f"{ENV_OWNER} 不是合法的 openid（只能包含字母、数字、_ 和 -）")
    if problems:
        raise RenderError("\n".join(problems))
    return groups, owner, keywords


def read_rejects(env: Mapping[str, str]) -> list[str]:
    """The optional reject list; unset or blank means an empty list, never an error."""
    return _split_list(env.get(ENV_REJECTS, ""))


def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096  # never re-wrap the persona or comments
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _quoted_seq(values: list[str]) -> CommentedSeq:
    seq = CommentedSeq(DoubleQuotedScalarString(v) for v in values)
    seq.fa.set_block_style()
    return seq


def _fill_seq(parent: CommentedMap, key: str, values: list[str], where: str) -> None:
    """Replace ``parent[key]`` (an empty list in the template) with ``values``, keeping its comments."""
    if key not in parent or not isinstance(parent[key], list):
        raise RenderError(f"模板 {where} 缺少列表字段 {key}，模板被改坏了")
    if len(parent[key]) != 0:
        raise RenderError(f"模板 {where} 的 {key} 应该是空列表 []，部署相关的值只能从环境变量来")
    new = _quoted_seq(values)
    old = parent[key]
    if getattr(old, "ca", None) is not None and old.ca.comment:
        new.ca.comment = old.ca.comment
    parent[key] = new


def read_knowledge(templates: Path) -> str:
    """Load knowledge.md: BOM, trailing spaces and surrounding blank lines dropped (they would force
    the persona out of YAML block style). Missing or blank -> RenderError."""
    path = templates / KNOWLEDGE_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RenderError(f"缺少知识文件 {KNOWLEDGE_NAME}（官方文档精选问答 + 链接目录），镜像打包不完整") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise RenderError(f"读不了知识文件 {KNOWLEDGE_NAME}：{type(exc).__name__}") from None
    text = "\n".join(line.rstrip() for line in raw.lstrip("\ufeff").splitlines()).strip("\n")
    if not text.strip():
        raise RenderError(f"知识文件 {KNOWLEDGE_NAME} 是空的，机器人没有可依据的文档知识")
    if PLACEHOLDER_KNOWLEDGE in text:
        raise RenderError(f"知识文件 {KNOWLEDGE_NAME} 里不能出现占位符 {PLACEHOLDER_KNOWLEDGE}")
    return text


def inject_knowledge(prompt: str, knowledge: str, where: str) -> str:
    """Replace the single ``{{KNOWLEDGE}}`` line of the persona with the knowledge text."""
    lines = prompt.split("\n")
    hits = [i for i, line in enumerate(lines) if line.strip() == PLACEHOLDER_KNOWLEDGE]
    if len(hits) != 1 or prompt.count(PLACEHOLDER_KNOWLEDGE) != 1:
        raise RenderError(f"模板 {where} 的 system_prompt 里必须有且只有一行 {PLACEHOLDER_KNOWLEDGE}（知识接入点），"
                          f"现在有 {prompt.count(PLACEHOLDER_KNOWLEDGE)} 处")
    i = hits[0]
    return "\n".join(lines[:i] + knowledge.split("\n") + lines[i + 1:])


def render_config(text: str, groups: list[str], owner: str, knowledge: str) -> str:
    y = _yaml()
    cfg = y.load(text)
    try:
        qq = cfg["platforms"]["qqbot"]
    except (KeyError, TypeError):
        raise RenderError(f"模板 {CONFIG_NAME} 缺少 platforms.qqbot，模板被改坏了") from None
    where = f"{CONFIG_NAME} platforms.qqbot"
    _fill_seq(qq, "allow_admin_from", [owner], where)
    _fill_seq(qq, "group_allow_admin_from", [owner], where)
    _fill_seq(qq, "group_allow_from", groups, where)
    _fill_seq(qq, "group_allowed_chats", groups, where)

    overrides = qq.get("channel_overrides")
    if not isinstance(overrides, dict) or list(overrides.keys()) != [PLACEHOLDER_GROUP]:
        raise RenderError(f"模板 {where}.channel_overrides 必须只有一项，键为 {PLACEHOLDER_GROUP}（所有群共用的人设）")
    persona = overrides[PLACEHOLDER_GROUP]
    if not isinstance(persona, dict) or not persona.get("system_prompt"):
        raise RenderError(f"模板 {where}.channel_overrides.{PLACEHOLDER_GROUP} 缺少 system_prompt（人设）")
    persona["system_prompt"] = LiteralScalarString(
        inject_knowledge(str(persona["system_prompt"]), knowledge, f"{where}.channel_overrides.{PLACEHOLDER_GROUP}"))
    rendered = CommentedMap()
    for gid in groups:
        rendered[DoubleQuotedScalarString(gid)] = copy.deepcopy(persona)
    if getattr(overrides, "ca", None) is not None and overrides.ca.comment:
        rendered.ca.comment = overrides.ca.comment
    qq["channel_overrides"] = rendered

    buf = io.StringIO()
    y.dump(cfg, buf)
    return buf.getvalue()


def render_group_admin(text: str, groups: list[str], owner: str, keywords: list[str],
                       rejects: list[str] = ()) -> str:
    y = _yaml()
    ga = y.load(text)
    if not isinstance(ga, dict):
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 不是 YAML 映射，模板被改坏了")
    if "owner_openid" not in ga or str(ga["owner_openid"] or "") != "":
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 的 owner_openid 应该是空字符串，群主只能从环境变量来")
    ga["owner_openid"] = DoubleQuotedScalarString(owner)
    _fill_seq(ga, "groups", groups, GROUP_ADMIN_NAME)
    _fill_seq(ga, "approve_keywords", keywords, GROUP_ADMIN_NAME)
    _fill_seq(ga, "reject_keywords", list(rejects), GROUP_ADMIN_NAME)
    if not isinstance(ga.get("welcome_text"), str):
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 缺少 welcome_text（欢迎语）")
    buf = io.StringIO()
    y.dump(ga, buf)
    return buf.getvalue()


def render_all(templates: Path, env: Mapping[str, str]) -> dict[str, str]:
    groups, owner, keywords = read_inputs(env)
    knowledge = read_knowledge(templates)
    return {
        CONFIG_NAME: render_config((templates / CONFIG_NAME).read_text(encoding="utf-8"), groups, owner, knowledge),
        GROUP_ADMIN_NAME: render_group_admin(
            (templates / GROUP_ADMIN_NAME).read_text(encoding="utf-8"), groups, owner, keywords, read_rejects(env)),
    }


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--templates", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    try:
        files = render_all(args.templates, os.environ if env is None else env)
    except RenderError as exc:
        for line in str(exc).splitlines():
            print(f"[lingmou-render] 错误：{line}", file=sys.stderr)
        print("[lingmou-render] 缺环境变量的，请在 docker-compose.yml 同目录的 .env 里填好后，用 docker compose up -d 重新启动；"
              "模板或知识文件有问题的，需要修好后重新出包。", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        tmp = args.out / f".{name}.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(args.out / name)
    groups, _owner, keywords = read_inputs(os.environ if env is None else env)
    rejects = read_rejects(os.environ if env is None else env)
    # Counts only: openids, keywords and the reject list are deployment data, keep them out of the log.
    print(f"[lingmou-render] 已生成 {CONFIG_NAME}、{GROUP_ADMIN_NAME}：{len(groups)} 个群，1 个群主，{len(keywords)} 个关键词，"
          f"{len(rejects)} 项拒绝名单，人设已接入 {KNOWLEDGE_NAME}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
