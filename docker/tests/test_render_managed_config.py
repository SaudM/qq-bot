"""Unit tests for docker/render_managed_config.py. Fake values only.

Runs in the image's test stage (``/opt/lingmou-qqbot/tests``) and from a checkout (``docker/tests``):
    /opt/hermes/.venv/bin/python -m pytest -q docker/tests
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

HERE = Path(__file__).resolve().parent
_RENDERER = HERE.parent / "render_managed_config.py"
TEMPLATES = next(p for p in (HERE.parent / "templates", HERE.parents[1] / "config") if (p / "config.yaml").is_file())

_spec = importlib.util.spec_from_file_location("render_managed_config", _RENDERER)
rmc = importlib.util.module_from_spec(_spec)
sys.modules["render_managed_config"] = rmc
_spec.loader.exec_module(rmc)

G1 = "FAKEGROUP0000000000000000000000A1"
G2 = "FAKEGROUP0000000000000000000000B2"
OWNER = "FAKEOWNER00000000000000000000000"
ENV = {rmc.ENV_GROUPS: f"{G1},{G2}", rmc.ENV_OWNER: OWNER, rmc.ENV_KEYWORDS: "order_,vip-"}

_safe = YAML(typ="safe")


def load(text: str):
    return _safe.load(text)


def template(name: str):
    return load((TEMPLATES / name).read_text(encoding="utf-8"))


@pytest.fixture()
def rendered():
    return rmc.render_all(TEMPLATES, ENV)


# ── templates in the repo carry no deployment values ──

def test_templates_have_empty_deploy_fields():
    q = template("config.yaml")["platforms"]["qqbot"]
    for key in ("allow_admin_from", "group_allow_admin_from", "group_allow_from", "group_allowed_chats"):
        assert q[key] == [], key
    assert list(q["channel_overrides"]) == [rmc.PLACEHOLDER_GROUP]
    ga = template("qq_group_admin.yaml")
    assert ga["owner_openid"] == "" and ga["groups"] == [] and ga["approve_keywords"] == []


# ── config.yaml ──

def test_config_acl_filled_by_structure(rendered):
    q = load(rendered["config.yaml"])["platforms"]["qqbot"]
    assert q["allow_admin_from"] == [OWNER]
    assert q["group_allow_admin_from"] == [OWNER]
    assert q["group_allow_from"] == [G1, G2]
    assert q["group_allowed_chats"] == [G1, G2]
    assert q["group_policy"] == "allowlist"


def test_every_group_gets_the_same_persona(rendered):
    persona = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]
    overrides = load(rendered["config.yaml"])["platforms"]["qqbot"]["channel_overrides"]
    assert list(overrides) == [G1, G2]
    assert overrides[G1] == persona and overrides[G2] == persona
    assert persona["system_prompt"].startswith("# 身份\n")


def test_config_everything_else_unchanged(rendered):
    tpl, out = template("config.yaml"), load(rendered["config.yaml"])
    tq, oq = tpl.pop("platforms"), out.pop("platforms")
    assert tpl == out  # model, agent, tools, plugins, telemetry ...
    assert out["model"]["default"] == "deepseek-v4-flash" and out["agent"]["reasoning_effort"] == "none"
    assert out["platform_toolsets"] == {"qqbot": []}
    changed = {"allow_admin_from", "group_allow_admin_from", "group_allow_from", "group_allowed_chats", "channel_overrides"}
    assert {k: v for k, v in tq["qqbot"].items() if k not in changed} == {k: v for k, v in oq["qqbot"].items() if k not in changed}
    assert set(tq) == set(oq) == {"qqbot"}


def test_comments_and_block_scalar_survive(rendered):
    text = rendered["config.yaml"]
    assert "# 斜杠命令门控" in text
    assert "system_prompt: |" in text
    assert rmc.PLACEHOLDER_GROUP not in text.split("channel_overrides:", 1)[1]


# ── qq_group_admin.yaml ──

def test_group_admin_filled(rendered):
    tpl, out = template("qq_group_admin.yaml"), load(rendered["qq_group_admin.yaml"])
    assert out["owner_openid"] == OWNER
    assert out["groups"] == [G1, G2]
    assert out["approve_keywords"] == ["order_", "vip-"]
    assert out["welcome_text"] == tpl["welcome_text"]
    assert set(out) == set(tpl)


def test_plugin_parses_rendered_group_admin(rendered, tmp_path):
    """The plugin's own parser must accept what we write (only when the plugin is importable)."""
    ga_path = HERE.parent / "plugin" / "group_admin.py"
    if not ga_path.is_file():
        ga_path = HERE.parents[1] / "plugin" / "group_admin.py"
    spec = importlib.util.spec_from_file_location("ga_under_render_test", ga_path)
    ga = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ga  # dataclasses look the module up while decorating
    try:
        spec.loader.exec_module(ga)
    except ImportError:
        pytest.skip("plugin imports Hermes modules that are not on this interpreter")
    (tmp_path / "qq_group_admin.yaml").write_text(rendered["qq_group_admin.yaml"], encoding="utf-8")
    cfg = ga.ConfigFile(tmp_path / "qq_group_admin.yaml").get()
    assert cfg.owner_openid == OWNER and set(cfg.groups) == {G1, G2}
    assert list(cfg.approve_keywords) == ["order_", "vip-"]
    assert cfg.active


# ── input parsing ──

def test_whitespace_duplicates_and_empty_items():
    groups, owner, keywords = rmc.read_inputs({
        rmc.ENV_GROUPS: f" {G1} ,{G2},{G1},, ", rmc.ENV_OWNER: f"  {OWNER}\n", rmc.ENV_KEYWORDS: " order_ ,,order_"})
    assert groups == [G1, G2] and owner == OWNER and keywords == ["order_"]


def test_numeric_looking_openid_stays_a_string():
    out = rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_GROUPS: "12345E10,0012"})
    q = load(out["config.yaml"])["platforms"]["qqbot"]
    assert q["group_allow_from"] == ["12345E10", "0012"]
    assert list(q["channel_overrides"]) == ["12345E10", "0012"]


@pytest.mark.parametrize("name", [rmc.ENV_GROUPS, rmc.ENV_OWNER, rmc.ENV_KEYWORDS])
@pytest.mark.parametrize("value", [None, "", "   ", " , ,"])
def test_missing_or_blank_variable_is_refused(name, value):
    env = dict(ENV)
    if value is None:
        env.pop(name)
    else:
        env[name] = value
    with pytest.raises(rmc.RenderError, match=f"缺少必填环境变量 {name}"):
        rmc.read_inputs(env)


def test_all_missing_variables_reported_together():
    with pytest.raises(rmc.RenderError) as exc:
        rmc.read_inputs({})
    msg = str(exc.value)
    assert all(f"缺少必填环境变量 {n}" in msg for n in (rmc.ENV_GROUPS, rmc.ENV_OWNER, rmc.ENV_KEYWORDS))


@pytest.mark.parametrize("env_patch, needle", [
    ({rmc.ENV_GROUPS: f"{G1},bad group"}, rmc.ENV_GROUPS),
    ({rmc.ENV_OWNER: f"{OWNER},{G1}"}, "只能填一个"),
    ({rmc.ENV_OWNER: "bad/owner"}, rmc.ENV_OWNER),
])
def test_malformed_values_are_refused(env_patch, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.read_inputs({**ENV, **env_patch})


def test_template_with_committed_values_is_refused(tmp_path):
    """Guard against someone putting real openids back into the repo template."""
    for name in ("config.yaml", "qq_group_admin.yaml"):
        (tmp_path / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("group_allow_from: []", f'group_allow_from: ["{G1}"]'),
                   encoding="utf-8")
    with pytest.raises(rmc.RenderError, match="group_allow_from 应该是空列表"):
        rmc.render_all(tmp_path, ENV)


# ── CLI ──

def test_main_success_logs_counts_not_values(tmp_path, capsys):
    out = tmp_path / "out"
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(out)], env=ENV) == 0
    printed = capsys.readouterr()
    assert "2 个群" in printed.out and "2 个关键词" in printed.out
    for secret_ish in (G1, G2, OWNER, "order_"):
        assert secret_ish not in printed.out + printed.err
    assert sorted(p.name for p in out.iterdir()) == ["config.yaml", "qq_group_admin.yaml"]


def test_main_failure_writes_nothing_and_explains_in_chinese(tmp_path, capsys):
    out = tmp_path / "out"
    env = {k: v for k, v in ENV.items() if k != rmc.ENV_OWNER}
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(out)], env=env) == 2
    err = capsys.readouterr().err
    assert f"缺少必填环境变量 {rmc.ENV_OWNER}" in err and ".env" in err
    assert not out.exists()
