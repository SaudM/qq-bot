"""Smoke-test checks, run INSIDE the lingmou-qqbot container by scripts/release.sh.

The expected values come from the container's (fake) QQBOT_* environment and the templates in
the image, never from literals here. API keys are only compared, never printed.

    docker exec -u hermes -w /opt/hermes <container> /opt/hermes/.venv/bin/python /path/smoke_check.py

Exit code 0 = every check passed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, "/opt/hermes")

import hermes_yaml as yaml  # Hermes ships its own YAML wrapper (no PyYAML in the image)

APP = Path("/opt/lingmou-qqbot")
DATA = Path(os.environ.get("HERMES_HOME", "/opt/data"))
# Sentinels release.sh plants in the data dir between the two boots (must survive the sync).
SENTINELS = json.loads(os.environ.get("LINGMOU_SMOKE_SENTINELS", "{}"))

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


_spec = importlib.util.spec_from_file_location("render_managed_config", APP / "render_managed_config.py")
rmc = importlib.util.module_from_spec(_spec)
sys.modules["render_managed_config"] = rmc
_spec.loader.exec_module(rmc)

GROUPS, OWNER, ORDER, LLM = rmc.read_all_inputs(os.environ)
REJECTS = rmc.read_rejects(os.environ)
OPEN_GROUPS = rmc.read_open_groups(os.environ, GROUPS)
ADMIN_GROUP = rmc.read_admin_group(os.environ, GROUPS)
expected = rmc.render_all(APP / "templates", os.environ)
# The persona every group must get: the template's, with the {{KNOWLEDGE}} line replaced by knowledge.md.
rendered_cfg = yaml.safe_load(expected["config.yaml"])
PERSONA = next(iter(rendered_cfg["platforms"]["qqbot"]["channel_overrides"].values()))["system_prompt"]
KNOWLEDGE = rmc.read_knowledge(APP / "templates")
print(f"(fake env: model={LLM.primary.model}, {len(GROUPS)} groups, {len(OPEN_GROUPS)} open groups, order prefix/days {ORDER.prefix}/{ORDER.max_age_days}, {len(REJECTS)} rejects)")

# ── 1. managed files rendered + synced into /opt/data ──
for name in ("config.yaml", "qq_group_admin.yaml"):
    check(f"sync: {name} == rendered from template + env", (DATA / name).read_text(encoding="utf-8") == expected[name])
img_tree = tree(APP / "plugin")
data_tree = tree(DATA / "plugins/platforms/qqbot")
check("sync: plugins/platforms/qqbot/ == image copy (no extra / stale files)", img_tree == data_tree,
      f"{len(data_tree)} files" if img_tree == data_tree else f"image={sorted(img_tree)} data={sorted(data_tree)}")
check("sync: plugin ships without tests/", not any(k.startswith("tests/") for k in data_tree))
data_overrides = yaml.safe_load((DATA / "config.yaml").read_text(encoding="utf-8"))["platforms"]["qqbot"]["channel_overrides"]
check("sync: placeholder key replaced by the env groups + the private-chat key", rmc.PLACEHOLDER_GROUP not in data_overrides
      and sorted(data_overrides) == sorted(GROUPS + [rmc.DM_PERSONA_KEY]))
for rel, want in SENTINELS.items():
    p = DATA / rel
    if want.startswith("line:"):
        ok = p.is_file() and want[5:] in p.read_text(encoding="utf-8").splitlines()
    else:
        ok = p.is_file() and sha(p) == want
    check(f"untouched: {rel}", ok)

# ── 2. the config Hermes actually reads ──
from hermes_cli.env_loader import load_hermes_dotenv  # noqa: E402

load_hermes_dotenv()
from hermes_cli.config import load_config  # noqa: E402
from hermes_cli.tools_config import _get_platform_tools  # noqa: E402

cfg = load_config()
model = cfg.get("model") or {}
check(f"config: model.default = {LLM.primary.model}", model.get("default") == LLM.primary.model, str(model.get("default")))
check("config: model.provider = custom", model.get("provider") == "custom", str(model.get("provider")))
check(f"config: model.base_url = {LLM.primary.base_url}", model.get("base_url") == LLM.primary.base_url, str(model.get("base_url")))
env_key = os.environ.get("LLM_API_KEY", "")
check("config: model.api_key expands ${LLM_API_KEY}",
      bool(env_key) and model.get("api_key") == env_key, "match" if model.get("api_key") == env_key else "mismatch")
check("config: config.yaml does not store plaintext LLM_API_KEY",
      env_key not in (DATA / "config.yaml").read_text(encoding="utf-8"))
providers = cfg.get("custom_providers") or []
check("config: custom_providers contains primary model",
      any(p.get("base_url") == LLM.primary.base_url and p.get("model") == LLM.primary.model and p.get("key_env") == "LLM_API_KEY" for p in providers))
check("config: agent.reasoning_effort = none", (cfg.get("agent") or {}).get("reasoning_effort") == "none",
      str((cfg.get("agent") or {}).get("reasoning_effort")))
check("config: platform_toolsets.qqbot = []", (cfg.get("platform_toolsets") or {}).get("qqbot") == [])
tools = _get_platform_tools(cfg, "qqbot")
check("config: resolved qqbot toolsets is empty", tools == set(), str(sorted(tools)))
check("config: plugins.enabled has platforms/qqbot", "platforms/qqbot" in ((cfg.get("plugins") or {}).get("enabled") or []))

from gateway.config import Platform, load_gateway_config  # noqa: E402

gw = load_gateway_config()
qq = gw.platforms.get(Platform.QQBOT)
check("gateway: qqbot platform configured", qq is not None)
if qq is not None:
    extra = qq.extra or {}
    check("gateway: qqbot enabled", bool(qq.enabled))
    check("gateway: group_policy = allowlist", extra.get("group_policy") == "allowlist", str(extra.get("group_policy")))
    for key, want in (("group_allow_from", GROUPS), ("group_allowed_chats", GROUPS),
                      ("allow_admin_from", [OWNER]), ("group_allow_admin_from", [OWNER])):
        check(f"gateway: {key} == env", extra.get(key) == want, str(extra.get(key)))
    check("gateway: channel_overrides has exactly the env groups + the private-chat key",
          sorted(qq.channel_overrides) == sorted(GROUPS + [rmc.DM_PERSONA_KEY]), str(sorted(qq.channel_overrides)))
    check("gateway: every group and private chats get the rendered persona",
          all(getattr(qq.channel_overrides.get(g), "system_prompt", None) == PERSONA
              for g in GROUPS + [rmc.DM_PERSONA_KEY]),
          f"{len(PERSONA)} chars, starts {PERSONA[:12]!r}")
    check("gateway: persona carries knowledge.md, no placeholder left",
          KNOWLEDGE in PERSONA and rmc.PLACEHOLDER_KNOWLEDGE not in PERSONA, f"knowledge {len(KNOWLEDGE)} chars")
    check("gateway: QQ app id comes from the (fake) env", str(extra.get("app_id")) == os.environ.get("QQ_APP_ID"),
          str(extra.get("app_id")))

# ── 3. user plugin replaces the bundled qqbot ──
from hermes_cli.plugins import discover_plugins  # noqa: E402
from gateway.platform_registry import platform_registry  # noqa: E402

discover_plugins()
entry = platform_registry.get("qqbot")
factory = getattr(entry, "adapter_factory", None)
check("plugin: qqbot adapter_factory is GroupAdminQQAdapter", getattr(factory, "__name__", "") == "GroupAdminQQAdapter",
      f"{getattr(factory, '__module__', '?')}.{getattr(factory, '__name__', '?')}")
mod_file = getattr(sys.modules.get(getattr(factory, "__module__", ""), None), "__file__", "") or ""
check("plugin: adapter loaded from /opt/data/plugins/platforms/qqbot", mod_file.startswith(str(DATA / "plugins/platforms/qqbot")), mod_file)

from importlib import import_module  # noqa: E402

ga = import_module(factory.__module__.rsplit(".", 1)[0] + ".group_admin")
gcfg = ga.ConfigFile(ga.default_paths()[0]).get()
check("plugin: group-admin owner/groups/order rule == env",
      gcfg.owner_openid == OWNER and set(gcfg.groups) == set(GROUPS)
      and gcfg.order_prefix == ORDER.prefix and gcfg.order_max_age_days == ORDER.max_age_days,
      f"owner={gcfg.owner_openid} groups={sorted(gcfg.groups)} order={gcfg.order_prefix}/{gcfg.order_max_age_days}")
check("plugin: group-admin reject list == env (optional, may be empty)", list(gcfg.reject_keywords) == REJECTS,
      f"{len(gcfg.reject_keywords)} items")
check("plugin: open-review groups == env (optional, may be empty)", set(gcfg.open_groups) == set(OPEN_GROUPS),
      f"{len(gcfg.open_groups)} groups")
check("plugin: admin group == env (optional, may be empty)", gcfg.admin_group == ADMIN_GROUP,
      f"admin_group={'set' if gcfg.admin_group else 'none'}")
kbm = import_module(factory.__module__.rsplit(".", 1)[0] + ".kb_retriever")
kb_cfg = kbm.config_from_env(os.environ)
check("plugin: LMU KB retrieval enabled from env (optional)", kb_cfg.enabled == bool(os.environ.get("LMU_KB_API_KEY")),
      f"enabled={kb_cfg.enabled} kbs={len(kb_cfg.kb_ids)} mode={kb_cfg.mode}")
kb_key = os.environ.get("LMU_KB_API_KEY", "")
check("plugin: LMU_KB_API_KEY not written to config.yaml / qq_group_admin.yaml",
      not kb_key or all(kb_key not in (DATA / n).read_text(encoding="utf-8") for n in ("config.yaml", "qq_group_admin.yaml")))
want_welcome = yaml.safe_load((APP / "templates/qq_group_admin.yaml").read_text(encoding="utf-8"))["welcome_text"].strip("\n")
check("plugin: welcome_text == template (plugin strips surrounding newlines)", gcfg.welcome_text == want_welcome,
      f"{len(gcfg.welcome_text or '')} chars")

print(f"\nsmoke_check: {len(failures)} failure(s)" + (": " + ", ".join(failures) if failures else ""))
sys.exit(1 if failures else 0)
