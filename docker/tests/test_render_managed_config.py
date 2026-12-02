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
    assert ga["reject_keywords"] == []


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
    assert overrides[G1] == overrides[G2]
    assert set(overrides[G1]) == set(persona)  # only system_prompt changes
    assert overrides[G1]["system_prompt"].startswith("# 身份\n")
    assert overrides[G1]["system_prompt"].endswith(persona["system_prompt"].rsplit("# 规则\n", 1)[1])


# ── knowledge.md -> persona ──

def _knowledge_file() -> str:
    return (TEMPLATES / rmc.KNOWLEDGE_NAME).read_text(encoding="utf-8")


def _copy_templates(dst: Path, knowledge: str | None = None, persona_patch=None) -> Path:
    for name in ("config.yaml", "qq_group_admin.yaml"):
        (dst / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    if knowledge is not None:
        (dst / rmc.KNOWLEDGE_NAME).write_text(knowledge, encoding="utf-8")
    if persona_patch is not None:
        cfg = dst / "config.yaml"
        cfg.write_text(persona_patch(cfg.read_text(encoding="utf-8")), encoding="utf-8")
    return dst


def test_fallback_phrase_is_the_same_everywhere():
    """Every 「这个我回答不了…」 in the persona is the full fallback, with both docs sites."""
    prompt = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]["system_prompt"]
    full = "这个我回答不了，请 @群主 或 @管理员，或者查看官方文档 docs.lmuai.ai（国内站 docs.lmuai.com）"
    assert prompt.count("这个我回答不了") == prompt.count(full) >= 2


def test_template_persona_has_exactly_one_knowledge_line():
    prompt = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]["system_prompt"]
    lines = prompt.split("\n")
    assert [l.strip() for l in lines].count(rmc.PLACEHOLDER_KNOWLEDGE) == 1
    assert prompt.count(rmc.PLACEHOLDER_KNOWLEDGE) == 1
    # the knowledge sits in its own section, before the rules
    i = lines.index(rmc.PLACEHOLDER_KNOWLEDGE)
    assert lines[i - 1].startswith("# 官方文档知识") and prompt.index(rmc.PLACEHOLDER_KNOWLEDGE) < prompt.index("# 规则")


def test_knowledge_replaces_the_placeholder_line(rendered):
    tpl = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]["system_prompt"]
    prompt = load(rendered["config.yaml"])["platforms"]["qqbot"]["channel_overrides"][G1]["system_prompt"]
    knowledge = rmc.read_knowledge(TEMPLATES)
    before, after = tpl.split(rmc.PLACEHOLDER_KNOWLEDGE + "\n", 1)
    assert prompt == before + knowledge + "\n" + after
    assert rmc.PLACEHOLDER_KNOWLEDGE not in rendered["config.yaml"]
    assert "## 精选问答" in prompt and "## 链接目录" in prompt


def test_repo_knowledge_file_is_sane():
    text = _knowledge_file()
    assert text.strip() and rmc.PLACEHOLDER_KNOWLEDGE not in text
    # every Q&A answer ends with a source link into the official docs
    answers = [l for l in text.splitlines() if l.startswith("答：")]
    assert answers and all("](https://docs.lmuai.ai/cn/docs/" in a or "](https://docs.lmuai.com/docs/" in a for a in answers)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    assert cjk <= 6000, f"knowledge.md 有 {cjk} 个汉字，超过 6000，每次 @ 都会发给模型"


def test_rendered_persona_stays_a_literal_block(tmp_path):
    """Trailing spaces / BOM / CRLF in knowledge.md must not push the persona out of `|` style."""
    messy = "\ufeff\n\n## 精选问答  \r\n问：甲？ \r\n答：乙。\t \r\n\n"
    out = rmc.render_all(_copy_templates(tmp_path, messy), ENV)["config.yaml"]
    assert "system_prompt: |" in out
    prompt = load(out)["platforms"]["qqbot"]["channel_overrides"][G1]["system_prompt"]
    assert "\n## 精选问答\n问：甲？\n答：乙。\n\n# 规则" in prompt


@pytest.mark.parametrize("knowledge", [None, "", "  \n\n \t\n", "\ufeff\n"])
def test_missing_or_empty_knowledge_is_refused(tmp_path, knowledge):
    with pytest.raises(rmc.RenderError, match=f"知识文件 {rmc.KNOWLEDGE_NAME}"):
        rmc.render_all(_copy_templates(tmp_path, knowledge), ENV)


def test_knowledge_containing_the_placeholder_is_refused(tmp_path):
    with pytest.raises(rmc.RenderError, match="不能出现占位符"):
        rmc.render_all(_copy_templates(tmp_path, "问：x\n" + rmc.PLACEHOLDER_KNOWLEDGE), ENV)


@pytest.mark.parametrize("patch", [
    lambda t: t.replace("          " + rmc.PLACEHOLDER_KNOWLEDGE + "\n", ""),                       # removed
    lambda t: t.replace(rmc.PLACEHOLDER_KNOWLEDGE, rmc.PLACEHOLDER_KNOWLEDGE + "\n          " + rmc.PLACEHOLDER_KNOWLEDGE),  # twice
    lambda t: t.replace(rmc.PLACEHOLDER_KNOWLEDGE, "知识见下：" + rmc.PLACEHOLDER_KNOWLEDGE),          # not its own line
], ids=["missing", "twice", "inline"])
def test_persona_without_a_single_knowledge_line_is_refused(tmp_path, patch):
    with pytest.raises(rmc.RenderError, match="有且只有一行"):
        rmc.render_all(_copy_templates(tmp_path, _knowledge_file(), patch), ENV)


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
    assert out["reject_keywords"] == []  # QQBOT_REJECT_KEYWORDS not set: empty list, not an error
    assert out["welcome_text"] == tpl["welcome_text"]
    assert set(out) == set(tpl)


FAKE_REJECTS = "10000000001, fake.reject@example.invalid ,,10000000001"


def test_reject_list_is_optional_and_filled_from_env():
    for value in (None, "", "  ", " , ,"):
        env = dict(ENV) if value is None else {**ENV, rmc.ENV_REJECTS: value}
        out = load(rmc.render_all(TEMPLATES, env)["qq_group_admin.yaml"])
        assert out["reject_keywords"] == [], value
    out = rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_REJECTS: FAKE_REJECTS})["qq_group_admin.yaml"]
    assert load(out)["reject_keywords"] == ["10000000001", "fake.reject@example.invalid"]
    assert '- "10000000001"' in out  # quoted: stays a string, never an int


def test_plugin_parses_rendered_reject_list(tmp_path):
    ga_path = HERE.parent / "plugin" / "group_admin.py"
    if not ga_path.is_file():
        ga_path = HERE.parents[1] / "plugin" / "group_admin.py"
    spec = importlib.util.spec_from_file_location("ga_under_render_reject_test", ga_path)
    ga = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ga
    try:
        spec.loader.exec_module(ga)
    except ImportError:
        pytest.skip("plugin imports Hermes modules that are not on this interpreter")
    for env, want in ((ENV, ()), ({**ENV, rmc.ENV_REJECTS: FAKE_REJECTS}, ("10000000001", "fake.reject@example.invalid"))):
        (tmp_path / "qq_group_admin.yaml").write_text(rmc.render_all(TEMPLATES, env)["qq_group_admin.yaml"], encoding="utf-8")
        cfg = ga.ConfigFile(tmp_path / "qq_group_admin.yaml").get()
        assert cfg.reject_keywords == want and cfg.active


def test_template_with_committed_reject_value_is_refused(tmp_path):
    for name in ("config.yaml", "qq_group_admin.yaml", rmc.KNOWLEDGE_NAME):
        (tmp_path / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    ga_file = tmp_path / "qq_group_admin.yaml"
    ga_file.write_text(ga_file.read_text(encoding="utf-8").replace("reject_keywords: []", 'reject_keywords: ["x"]'),
                       encoding="utf-8")
    with pytest.raises(rmc.RenderError, match="reject_keywords 应该是空列表"):
        rmc.render_all(tmp_path, ENV)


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
    for name in ("config.yaml", "qq_group_admin.yaml", rmc.KNOWLEDGE_NAME):
        (tmp_path / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("group_allow_from: []", f'group_allow_from: ["{G1}"]'),
                   encoding="utf-8")
    with pytest.raises(rmc.RenderError, match="group_allow_from 应该是空列表"):
        rmc.render_all(tmp_path, ENV)


# ── CLI ──

def test_main_success_logs_counts_not_values(tmp_path, capsys):
    out = tmp_path / "out"
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(out)], env={**ENV, rmc.ENV_REJECTS: FAKE_REJECTS}) == 0
    printed = capsys.readouterr()
    assert "2 个群" in printed.out and "2 个关键词" in printed.out and "2 项拒绝名单" in printed.out
    for secret_ish in (G1, G2, OWNER, "order_", "10000000001", "fake.reject@example.invalid"):
        assert secret_ish not in printed.out + printed.err
    assert sorted(p.name for p in out.iterdir()) == ["config.yaml", "qq_group_admin.yaml"]


def test_main_failure_writes_nothing_and_explains_in_chinese(tmp_path, capsys):
    out = tmp_path / "out"
    env = {k: v for k, v in ENV.items() if k != rmc.ENV_OWNER}
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(out)], env=env) == 2
    err = capsys.readouterr().err
    assert f"缺少必填环境变量 {rmc.ENV_OWNER}" in err and ".env" in err
    assert not out.exists()


def test_main_missing_knowledge_exits_2_and_writes_nothing(tmp_path, capsys):
    """Same exit path as a missing variable: code 2, Chinese reason on stderr, --out untouched."""
    out = tmp_path / "out"
    (tmp_path / "tpl").mkdir()
    templates = _copy_templates(tmp_path / "tpl")  # config.yaml + qq_group_admin.yaml, no knowledge.md
    assert rmc.main(["--templates", str(templates), "--out", str(out)], env=ENV) == 2
    err = capsys.readouterr().err
    assert f"缺少知识文件 {rmc.KNOWLEDGE_NAME}" in err and "重新出包" in err
    assert not out.exists()
