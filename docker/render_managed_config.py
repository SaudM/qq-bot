"""Render the managed Hermes config from the templates in the image plus deploy-time env vars.

Run by docker/stage2-hook at every container boot (as root, before any s6 service starts):

    /opt/hermes/.venv/bin/python -I render_managed_config.py --templates DIR --out DIR

Inputs (environment, normally from the compose ``env_file: .env``):
    QQBOT_GROUP_OPENIDS     group openids, comma separated (one or more)
    QQBOT_OWNER_OPENID      the group owner's openid (exactly one)
    QQBOT_ORDER_PREFIX      optional: order-number prefix for review groups (issue #64; template default)
    QQBOT_ORDER_MAX_AGE_DAYS optional: an order dated within this many days passes (1-365; template default)
    QQBOT_APPROVE_KEYWORDS  no longer used (issue #64): a value only prints a reminder to remove it
    QQBOT_REJECT_KEYWORDS   optional: join-request auto-reject list, comma separated (may be empty)
    QQBOT_OPEN_GROUP_OPENIDS optional: groups (each also in QQBOT_GROUP_OPENIDS) whose join requests
                            pass without a keyword unless the reject list or risk tips say otherwise
    QQBOT_ADMIN_GROUP_OPENID optional: the team's group (one, NOT in QQBOT_GROUP_OPENIDS) that gets the
                            owner's notices and takes the owner's commands (issue #62)
    LLM_BASE_URL            primary LLM API base URL (http:// or https://)
    LLM_MODEL               primary LLM model name
    LLM_API_KEY             primary LLM API key (validated non-empty; referenced via ${LLM_API_KEY})
    LLM_API_MODE            optional: primary LLM api_mode (default: chat_completions)
    LLM_FALLBACK_BASE_URL   optional: fallback LLM API base URL (set together with MODEL & API_KEY)
    LLM_FALLBACK_MODEL      optional: fallback LLM model name
    LLM_FALLBACK_API_KEY    optional: fallback LLM API key (referenced via key_env)
    LLM_FALLBACK_API_MODE   optional: fallback LLM api_mode
    LMU_KB_API_URL / LMU_KB_API_KEY / LMU_KB_IDS  optional, all three or none: LMU knowledge-base
                            retrieval (issue #16); LMU_KB_MODE / _TOP_K / _MIN_SCORE / _TIMEOUT_MS /
                            _MAX_CHARS optional. Only validated here (rules in plugin/kb_retriever.py);
                            nothing is written: the plugin reads them from the environment

What gets filled in (by structure, via ruamel round-trip so comments and the persona block survive):
    config.yaml  model.default / model.base_url / model.api_mode, custom_providers <- LLM_*
                 platforms.qqbot.group_allow_from / group_allowed_chats  <- every group
                 platforms.qqbot.allow_admin_from / group_allow_admin_from <- the owner
                 platforms.qqbot.channel_overrides: the single template entry keyed
                 ``__ALL_GROUPS__`` is replaced by one copy per group plus one for private
                 chats (``__QQ_DM__``), after the line
                 ``{{KNOWLEDGE}}`` in its system_prompt is replaced by templates/knowledge.md
    qq_group_admin.yaml  owner_openid, groups, open_groups, reject_keywords, admin_group; order_prefix and
                         order_max_age_days are overwritten only when their variable is set

Any missing / empty / malformed variable, a missing or empty knowledge.md, or a persona without
exactly one ``{{KNOWLEDGE}}`` line -> exit code 2, a Chinese message on stderr, and nothing written
to --out. The hook then stops the container.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import io
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, LiteralScalarString


def _load_kb_rules():
    """plugin/kb_retriever.py, the one place the LMU_KB_* rules live: next to this file in the
    image (/opt/lingmou-qqbot/plugin/), one level up in the repo (docker/../plugin/)."""
    here = Path(__file__).resolve().parent
    for path in (here / "plugin" / "kb_retriever.py", here.parent / "plugin" / "kb_retriever.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("lingmou_kb_rules", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ImportError("plugin/kb_retriever.py not found next to render_managed_config.py")


kb_rules = _load_kb_rules()

PLACEHOLDER_GROUP = "__ALL_GROUPS__"
# Private chats get the same persona under this key; the plugin tags every C2C message with it
# (plugin/group_admin_adapter.py DM_PERSONA_KEY).
DM_PERSONA_KEY = "__QQ_DM__"
# A line of its own in the persona; replaced by the whole knowledge file.
PLACEHOLDER_KNOWLEDGE = "{{KNOWLEDGE}}"
CONFIG_NAME = "config.yaml"
GROUP_ADMIN_NAME = "qq_group_admin.yaml"
KNOWLEDGE_NAME = "knowledge.md"
# Same shape the plugin accepts for openids (group_admin_adapter._OPENID_RE).
_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

ENV_GROUPS = "QQBOT_GROUP_OPENIDS"
ENV_OWNER = "QQBOT_OWNER_OPENID"
ENV_OLD_KEYWORDS = "QQBOT_APPROVE_KEYWORDS"  # no longer used (issue #64)
ENV_ORDER_PREFIX = "QQBOT_ORDER_PREFIX"  # optional
ENV_ORDER_DAYS = "QQBOT_ORDER_MAX_AGE_DAYS"  # optional
# Same rules the plugin applies (group_admin.ORDER_PREFIX_RE / MAX_ORDER_MAX_AGE_DAYS).
_ORDER_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MAX_ORDER_DAYS = 365
ENV_REJECTS = "QQBOT_REJECT_KEYWORDS"  # optional
ENV_OPEN_GROUPS = "QQBOT_OPEN_GROUP_OPENIDS"  # optional
ENV_ADMIN_GROUP = "QQBOT_ADMIN_GROUP_OPENID"  # optional (issue #62)

ENV_LLM_BASE_URL = "LLM_BASE_URL"
ENV_LLM_MODEL = "LLM_MODEL"
ENV_LLM_API_KEY = "LLM_API_KEY"
ENV_LLM_API_MODE = "LLM_API_MODE"  # optional, default chat_completions
DEFAULT_LLM_API_MODE = "chat_completions"

ENV_LLM_FALLBACK_BASE_URL = "LLM_FALLBACK_BASE_URL"
ENV_LLM_FALLBACK_MODEL = "LLM_FALLBACK_MODEL"
ENV_LLM_FALLBACK_API_KEY = "LLM_FALLBACK_API_KEY"
ENV_LLM_FALLBACK_API_MODE = "LLM_FALLBACK_API_MODE"

ENV_HELP = {
    ENV_GROUPS: "机器人生效的 QQ 群 openid，多个用英文逗号分隔",
    ENV_OWNER: "群主的 QQ openid，收入群审批通知、唯一能用全部斜杠命令的人",
    ENV_LLM_BASE_URL: "大模型接口地址（Base URL，需以 http:// 或 https:// 开头）",
    ENV_LLM_MODEL: "大模型名称（例如 deepseek-v4-flash）",
    ENV_LLM_API_KEY: "大模型接口 API Key",
}


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    base_url: str
    model: str
    key_env: str
    api_mode: str = ""


@dataclass(frozen=True)
class LlmConfig:
    primary: ProviderSpec
    fallback: ProviderSpec | None = None


class RenderError(Exception):
    """Bad deploy-time input or a broken template. ``str()`` is the Chinese message, one problem per line."""


def _split_list(raw: str) -> list[str]:
    seen: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def _validate_http_url(url: str, var_name: str, problems: list[str]) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        problems.append(f"{var_name} 不是合法的 HTTP(S) 地址（需以 http:// 或 https:// 开头并包含主机名）")
        return ""
    return parsed.hostname or parsed.netloc


def _provider_name_from_url(url: str, default_name: str) -> str:
    host = (urlparse(url).hostname or "").strip()
    if not host:
        return default_name
    return host[0].upper() + host[1:]


def read_llm_config(env: Mapping[str, str], problems: list[str] | None = None) -> LlmConfig:
    """Read and validate primary (required) and optional fallback LLM settings."""
    own_problems = problems is None
    errs: list[str] = [] if problems is None else problems

    base_url = str(env.get(ENV_LLM_BASE_URL, "")).strip()
    model = str(env.get(ENV_LLM_MODEL, "")).strip()
    api_key = str(env.get(ENV_LLM_API_KEY, "")).strip()
    api_mode = str(env.get(ENV_LLM_API_MODE, "")).strip() or DEFAULT_LLM_API_MODE

    for name, empty in (
        (ENV_LLM_BASE_URL, not base_url),
        (ENV_LLM_MODEL, not model),
        (ENV_LLM_API_KEY, not api_key),
    ):
        if empty:
            errs.append(f"缺少必填环境变量 {name}：{ENV_HELP[name]}")
    if base_url:
        _validate_http_url(base_url, ENV_LLM_BASE_URL, errs)

    fb_url = str(env.get(ENV_LLM_FALLBACK_BASE_URL, "")).strip()
    fb_model = str(env.get(ENV_LLM_FALLBACK_MODEL, "")).strip()
    fb_key = str(env.get(ENV_LLM_FALLBACK_API_KEY, "")).strip()
    fb_mode = str(env.get(ENV_LLM_FALLBACK_API_MODE, "")).strip()

    fallback: ProviderSpec | None = None
    if any((fb_url, fb_model, fb_key)):
        missing_fb = [
            name for name, val in (
                (ENV_LLM_FALLBACK_BASE_URL, fb_url),
                (ENV_LLM_FALLBACK_MODEL, fb_model),
                (ENV_LLM_FALLBACK_API_KEY, fb_key),
            ) if not val
        ]
        if missing_fb:
            errs.append(f"备用大模型配置不完整，若启用备用模型需同时填写：{', '.join(missing_fb)}")
        else:
            _validate_http_url(fb_url, ENV_LLM_FALLBACK_BASE_URL, errs)

    if own_problems and errs:
        raise RenderError("\n".join(errs))

    primary_name = _provider_name_from_url(base_url, "Primary")
    primary = ProviderSpec(
        name=primary_name,
        base_url=base_url,
        model=model,
        key_env=ENV_LLM_API_KEY,
        api_mode=api_mode,
    )
    if fb_url and fb_model and fb_key:
        fb_name = _provider_name_from_url(fb_url, "Fallback")
        if fb_name == primary_name:
            fb_name = f"{fb_name}-fallback"
        fallback = ProviderSpec(
            name=fb_name,
            base_url=fb_url,
            model=fb_model,
            key_env=ENV_LLM_FALLBACK_API_KEY,
            api_mode=fb_mode,
        )
    return LlmConfig(primary=primary, fallback=fallback)


def read_inputs(env: Mapping[str, str]) -> tuple[list[str], str]:
    """Validate the two required QQBOT_* variables; collect every problem before raising."""
    problems: list[str] = []
    groups = _split_list(env.get(ENV_GROUPS, ""))
    owners = _split_list(env.get(ENV_OWNER, ""))
    owner = owners[0] if len(owners) == 1 else ""

    for name, empty in ((ENV_GROUPS, not groups), (ENV_OWNER, not owners)):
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
    return groups, owner


@dataclass(frozen=True)
class OrderRule:
    """Overrides from .env for the template's order_prefix / order_max_age_days; None = keep it."""
    prefix: str | None = None
    max_age_days: int | None = None


def read_order_rule(env: Mapping[str, str], problems: list[str]) -> OrderRule:
    """QQBOT_ORDER_PREFIX / QQBOT_ORDER_MAX_AGE_DAYS, both optional (blank = the template value)."""
    prefix = str(env.get(ENV_ORDER_PREFIX, "") or "").strip() or None
    if prefix is not None and not _ORDER_PREFIX_RE.match(prefix):
        problems.append(f"{ENV_ORDER_PREFIX} 只能是 1～32 个字母、数字、_ 或 -")
        prefix = None
    raw_days = str(env.get(ENV_ORDER_DAYS, "") or "").strip()
    days = None
    if raw_days:
        if raw_days.isdigit() and 1 <= int(raw_days) <= MAX_ORDER_DAYS:
            days = int(raw_days)
        else:
            problems.append(f"{ENV_ORDER_DAYS} 要填 1～{MAX_ORDER_DAYS} 的整数（天数）")
    return OrderRule(prefix, days)


def read_all_inputs(env: Mapping[str, str]) -> tuple[list[str], str, OrderRule, LlmConfig]:
    """Validate QQBOT_* and LLM_* variables together so every missing item is reported at once."""
    problems: list[str] = []
    try:
        groups, owner = read_inputs(env)
    except RenderError as exc:
        problems.extend(str(exc).splitlines())
        groups, owner = [], ""
    else:
        for check in (read_open_groups, read_admin_group):
            try:
                check(env, groups)
            except RenderError as exc:
                problems.extend(str(exc).splitlines())
    order = read_order_rule(env, problems)
    llm = read_llm_config(env, problems)
    problems.extend(kb_rules.config_problems(env))
    if problems:
        raise RenderError("\n".join(problems))
    return groups, owner, order, llm


def read_open_groups(env: Mapping[str, str], groups: list[str]) -> list[str]:
    """The optional open-review groups; unset or blank means none. Each must also be in groups."""
    open_groups = _split_list(env.get(ENV_OPEN_GROUPS, ""))
    problems: list[str] = []
    bad = [g for g in open_groups if not _OPENID_RE.match(g)]
    if bad:
        problems.append(f"{ENV_OPEN_GROUPS} 里有 {len(bad)} 个值不是合法的 openid（只能包含字母、数字、_ 和 -）")
    missing = [g for g in open_groups if _OPENID_RE.match(g) and g not in groups]
    if missing:
        problems.append(f"{ENV_OPEN_GROUPS} 里有 {len(missing)} 个群没写进 {ENV_GROUPS}：开放审批的群也必须是机器人生效的群")
    if problems:
        raise RenderError("\n".join(problems))
    return open_groups


def read_admin_group(env: Mapping[str, str], groups: list[str]) -> str:
    """The optional admin group (issue #62); unset or blank means none. One openid, not a customer group:
    the bot would answer questions, review join requests and count spam there."""
    values = _split_list(env.get(ENV_ADMIN_GROUP, ""))
    if not values:
        return ""
    if len(values) > 1:
        raise RenderError(f"{ENV_ADMIN_GROUP} 只能填一个群 openid，不能用逗号分隔多个")
    group = values[0]
    if not _OPENID_RE.match(group):
        raise RenderError(f"{ENV_ADMIN_GROUP} 不是合法的 openid（只能包含字母、数字、_ 和 -）")
    if group in groups:
        raise RenderError(f"{ENV_ADMIN_GROUP} 不能同时写在 {ENV_GROUPS} 里：负责人群是团队内部群，"
                          "写进客户群会在里面回答问题、审批入群")
    return group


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


def _provider_map(spec: ProviderSpec) -> CommentedMap:
    entry = CommentedMap()
    entry["name"] = spec.name
    entry["base_url"] = spec.base_url
    entry["key_env"] = spec.key_env
    entry["model"] = spec.model
    if spec.api_mode:
        entry["api_mode"] = spec.api_mode
    return entry


def _fill_llm(cfg: CommentedMap, llm: LlmConfig) -> None:
    model_cfg = cfg.get("model")
    if not isinstance(model_cfg, dict):
        raise RenderError(f"模板 {CONFIG_NAME} 缺少 model 节，模板被改坏了")
    if "default" not in model_cfg or str(model_cfg["default"] or "") != "":
        raise RenderError(f"模板 {CONFIG_NAME} 的 model.default 应该是空字符串，模型名称只能从环境变量来")
    if "base_url" not in model_cfg or str(model_cfg["base_url"] or "") != "":
        raise RenderError(f"模板 {CONFIG_NAME} 的 model.base_url 应该是空字符串，接口地址只能从环境变量来")
    expected_ref = f"${{{ENV_LLM_API_KEY}}}"
    if str(model_cfg.get("api_key") or "") != expected_ref:
        raise RenderError(f"模板 {CONFIG_NAME} 的 model.api_key 必须是 {expected_ref}，不能写入明文密钥")
    if "custom_providers" not in cfg or not isinstance(cfg["custom_providers"], list):
        raise RenderError(f"模板 {CONFIG_NAME} 缺少列表字段 custom_providers，模板被改坏了")
    if len(cfg["custom_providers"]) != 0:
        raise RenderError(f"模板 {CONFIG_NAME} 的 custom_providers 应该是空列表 []，模型提供商只能从环境变量来")

    model_cfg["default"] = llm.primary.model
    model_cfg["base_url"] = llm.primary.base_url
    model_cfg["api_mode"] = llm.primary.api_mode

    providers = CommentedSeq()
    if llm.fallback is not None:
        providers.append(_provider_map(llm.fallback))
    providers.append(_provider_map(llm.primary))
    providers.fa.set_block_style()
    old_providers = cfg["custom_providers"]
    if getattr(old_providers, "ca", None) is not None and old_providers.ca.comment:
        providers.ca.comment = old_providers.ca.comment
    cfg["custom_providers"] = providers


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


def render_config(text: str, groups: list[str], owner: str, knowledge: str, llm: LlmConfig) -> str:
    y = _yaml()
    cfg = y.load(text)
    if not isinstance(cfg, dict):
        raise RenderError(f"模板 {CONFIG_NAME} 不是 YAML 映射，模板被改坏了")
    _fill_llm(cfg, llm)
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
    rendered[DoubleQuotedScalarString(DM_PERSONA_KEY)] = copy.deepcopy(persona)
    if getattr(overrides, "ca", None) is not None and overrides.ca.comment:
        rendered.ca.comment = overrides.ca.comment
    qq["channel_overrides"] = rendered

    buf = io.StringIO()
    y.dump(cfg, buf)
    return buf.getvalue()


def render_group_admin(text: str, groups: list[str], owner: str, rejects: list[str] = (),
                       open_groups: list[str] = (), order: OrderRule = OrderRule(), admin_group: str = "") -> str:
    y = _yaml()
    ga = y.load(text)
    if not isinstance(ga, dict):
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 不是 YAML 映射，模板被改坏了")
    if "owner_openid" not in ga or str(ga["owner_openid"] or "") != "":
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 的 owner_openid 应该是空字符串，群主只能从环境变量来")
    ga["owner_openid"] = DoubleQuotedScalarString(owner)
    _fill_seq(ga, "groups", groups, GROUP_ADMIN_NAME)
    _fill_seq(ga, "open_groups", list(open_groups), GROUP_ADMIN_NAME)
    _fill_seq(ga, "reject_keywords", list(rejects), GROUP_ADMIN_NAME)
    if "admin_group" not in ga or str(ga["admin_group"] or "") != "":
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 的 admin_group 应该是空字符串，负责人群只能从环境变量来")
    ga["admin_group"] = DoubleQuotedScalarString(admin_group)
    if "approve_keywords" in ga:
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 里还有 approve_keywords：#64 以后按订单号日期审批，这一项要删掉")
    if not _ORDER_PREFIX_RE.match(str(ga.get("order_prefix") or "")):
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 缺少 order_prefix（订单号前缀），或者格式不对")
    days = ga.get("order_max_age_days")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_ORDER_DAYS:
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 的 order_max_age_days 要是 1～{MAX_ORDER_DAYS} 的整数")
    if order.prefix is not None:
        ga["order_prefix"] = DoubleQuotedScalarString(order.prefix)
    if order.max_age_days is not None:
        ga["order_max_age_days"] = order.max_age_days
    if not isinstance(ga.get("welcome_text"), str):
        raise RenderError(f"模板 {GROUP_ADMIN_NAME} 缺少 welcome_text（欢迎语）")
    buf = io.StringIO()
    y.dump(ga, buf)
    return buf.getvalue()


def render_all(templates: Path, env: Mapping[str, str]) -> dict[str, str]:
    groups, owner, order, llm = read_all_inputs(env)
    knowledge = read_knowledge(templates)
    return {
        CONFIG_NAME: render_config((templates / CONFIG_NAME).read_text(encoding="utf-8"), groups, owner, knowledge, llm),
        GROUP_ADMIN_NAME: render_group_admin(
            (templates / GROUP_ADMIN_NAME).read_text(encoding="utf-8"), groups, owner, read_rejects(env),
            read_open_groups(env, groups), order, read_admin_group(env, groups)),
    }


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--templates", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    effective_env = os.environ if env is None else env
    try:
        files = render_all(args.templates, effective_env)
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
    groups, _owner, _order, llm = read_all_inputs(effective_env)
    order_days = _yaml().load(files[GROUP_ADMIN_NAME])["order_max_age_days"]
    rejects = read_rejects(effective_env)
    open_count = len(read_open_groups(effective_env, groups))
    admin_note = "通知发到负责人群" if read_admin_group(effective_env, groups) else "通知私聊群主"
    fallback_count = 1 if llm.fallback is not None else 0
    kb_cfg = kb_rules.config_from_env(effective_env)
    kb_note = (f"知识库检索已开启（{len(kb_cfg.kb_ids)} 个知识库，{kb_cfg.mode}）" if kb_cfg.enabled
               else "知识库检索未开启")
    # Never print openids, keywords, reject items, or API keys to logs.
    print(f"[lingmou-render] 已生成 {CONFIG_NAME}、{GROUP_ADMIN_NAME}：模型 {llm.primary.model}（{llm.primary.base_url}，"
          f"备用 {fallback_count} 个），{len(groups)} 个群（其中 {open_count} 个开放审批），1 个群主，售后群订单号 {order_days} 天内自动通过，"
          f"{len(rejects)} 项拒绝名单，{admin_note}，人设已接入 {KNOWLEDGE_NAME}，{kb_note}")
    if _split_list(effective_env.get(ENV_OLD_KEYWORDS, "")):
        print(f"[lingmou-render] 提醒：{ENV_OLD_KEYWORDS} 已经不用了（#64，售后群改成按订单号日期审批），"
              f"填了也不生效，可以从 .env 里删掉", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
