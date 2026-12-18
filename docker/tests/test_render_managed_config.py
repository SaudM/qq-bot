"""Unit tests for docker/render_managed_config.py. Fake values only.

Runs in the image's test stage (``/opt/lingmou-qqbot/tests``) and from a checkout (``docker/tests``):
    /opt/hermes/.venv/bin/python -m pytest -q docker/tests
"""

from __future__ import annotations

import importlib.util
import re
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
LLM_URL = "https://primary.example.invalid"
LLM_MODEL = "fake-primary-model"
LLM_KEY = "sk-fake-primary-secret-key"
FB_URL = "https://fallback.example.invalid"
FB_MODEL = "fake-fallback-model"
FB_KEY = "sk-fake-fallback-secret-key"
ENV = {
    rmc.ENV_GROUPS: f"{G1},{G2}",
    rmc.ENV_OWNER: OWNER,
    rmc.ENV_LLM_BASE_URL: LLM_URL,
    rmc.ENV_LLM_MODEL: LLM_MODEL,
    rmc.ENV_LLM_API_KEY: LLM_KEY,
}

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
    cfg = template("config.yaml")
    assert cfg["model"]["default"] == ""
    assert cfg["model"]["base_url"] == ""
    assert cfg["model"]["api_key"] == "${LLM_API_KEY}"
    assert cfg["custom_providers"] == []
    q = cfg["platforms"]["qqbot"]
    for key in ("allow_admin_from", "group_allow_admin_from", "group_allow_from", "group_allowed_chats"):
        assert q[key] == [], key
    assert list(q["channel_overrides"]) == [rmc.PLACEHOLDER_GROUP]
    ga = template("qq_group_admin.yaml")
    assert ga["owner_openid"] == "" and ga["groups"] == [] and "approve_keywords" not in ga
    assert ga["reject_keywords"] == [] and ga["open_groups"] == []


# ── config.yaml ──

def test_config_acl_filled_by_structure(rendered):
    q = load(rendered["config.yaml"])["platforms"]["qqbot"]
    assert q["allow_admin_from"] == [OWNER]
    assert q["group_allow_admin_from"] == [OWNER]
    assert q["group_allow_from"] == [G1, G2]
    assert q["group_allowed_chats"] == [G1, G2]
    assert q["group_policy"] == "allowlist"


def test_hermes_diagnostic_statuses_are_not_sent_to_qq(rendered):
    """Issue #80: "❌ … rejected the request: HTTP …" statuses must not reach customers."""
    display = load(rendered["config.yaml"])["display"]
    assert display["platforms"]["qqbot"]["suppress_warning_notifications"] is True


def test_every_group_gets_the_same_persona(rendered):
    persona = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]
    overrides = load(rendered["config.yaml"])["platforms"]["qqbot"]["channel_overrides"]
    assert list(overrides) == [G1, G2, rmc.DM_PERSONA_KEY]  # private chats share the persona
    assert overrides[G1] == overrides[G2] == overrides[rmc.DM_PERSONA_KEY]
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


def test_every_refusal_starts_with_the_prefix_the_plugin_drops_from_context():
    """Issue #87: the plugin keeps the bot's own refusals out of the chat context by this prefix, so
    every refusal case of rule 2 must start with it, and the old catch-all fallback is gone."""
    prompt = template("config.yaml")["platforms"]["qqbot"]["channel_overrides"][rmc.PLACEHOLDER_GROUP]["system_prompt"]
    rule2 = prompt[prompt.index("2. 整个问题在知识里都找不到依据"):prompt.index("3. 回答用中文")]
    cases = [line.split("：", 1)[1] for line in rule2.splitlines()[1:] if line.strip().startswith("- ")]
    assert len(cases) == 3 and all(case.startswith("这个我回答不了") for case in cases)
    assert "「🙋 转人工」" in cases[0] and "请求 ID" in cases[1] and "不在灵眸客服的范围内" in cases[2]
    assert "这个我回答不了，请 @群主 或 @管理员，或者查看官方文档" not in prompt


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
    tpl.pop("model"), tpl.pop("custom_providers")
    om, op = out.pop("model"), out.pop("custom_providers")
    assert tpl == out  # agent, tools, plugins, telemetry ...
    assert om == {
        "default": LLM_MODEL,
        "provider": "custom",
        "base_url": LLM_URL,
        "api_key": "${LLM_API_KEY}",
        "api_mode": "chat_completions",
    }
    assert op == [{
        "name": "Primary.example.invalid",
        "base_url": LLM_URL,
        "key_env": "LLM_API_KEY",
        "model": LLM_MODEL,
        "api_mode": "chat_completions",
    }]
    assert LLM_KEY not in rendered["config.yaml"]
    assert out["agent"]["reasoning_effort"] == "none"
    assert out["platform_toolsets"] == {"qqbot": []}
    changed = {"allow_admin_from", "group_allow_admin_from", "group_allow_from", "group_allowed_chats", "channel_overrides"}
    assert {k: v for k, v in tq["qqbot"].items() if k not in changed} == {k: v for k, v in oq["qqbot"].items() if k not in changed}
    assert set(tq) == set(oq) == {"qqbot"}


def test_llm_with_fallback_and_custom_api_mode():
    env = {
        **ENV,
        rmc.ENV_LLM_API_MODE: "responses",
        rmc.ENV_LLM_FALLBACK_BASE_URL: FB_URL,
        rmc.ENV_LLM_FALLBACK_MODEL: FB_MODEL,
        rmc.ENV_LLM_FALLBACK_API_KEY: FB_KEY,
    }
    raw = rmc.render_all(TEMPLATES, env)["config.yaml"]
    assert LLM_KEY not in raw and FB_KEY not in raw
    cfg = load(raw)
    assert cfg["model"]["api_mode"] == "responses"
    assert cfg["custom_providers"] == [
        {
            "name": "Fallback.example.invalid",
            "base_url": FB_URL,
            "key_env": "LLM_FALLBACK_API_KEY",
            "model": FB_MODEL,
        },
        {
            "name": "Primary.example.invalid",
            "base_url": LLM_URL,
            "key_env": "LLM_API_KEY",
            "model": LLM_MODEL,
            "api_mode": "responses",
        },
    ]


@pytest.mark.parametrize("name", [rmc.ENV_LLM_BASE_URL, rmc.ENV_LLM_MODEL, rmc.ENV_LLM_API_KEY])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_blank_llm_variable_is_refused(name, value):
    env = dict(ENV)
    if value is None:
        env.pop(name)
    else:
        env[name] = value
    with pytest.raises(rmc.RenderError, match=f"缺少必填环境变量 {name}"):
        rmc.read_all_inputs(env)


@pytest.mark.parametrize("bad_url", ["api.lmuai.com", "ftp://api.lmuai.com", "https://"])
def test_invalid_llm_base_url_is_refused(bad_url):
    with pytest.raises(rmc.RenderError, match=f"{rmc.ENV_LLM_BASE_URL} 不是合法的 HTTP"):
        rmc.read_all_inputs({**ENV, rmc.ENV_LLM_BASE_URL: bad_url})


def test_partial_fallback_llm_config_is_refused():
    with pytest.raises(rmc.RenderError, match="备用大模型配置不完整"):
        rmc.read_all_inputs({**ENV, rmc.ENV_LLM_FALLBACK_BASE_URL: FB_URL})


@pytest.mark.parametrize("patch, needle", [
    (lambda t: t.replace('default: ""', 'default: "leaked-model"'), "model.default 应该是空字符串"),
    (lambda t: t.replace('base_url: ""', 'base_url: "https://leaked.invalid"'), "model.base_url 应该是空字符串"),
    (lambda t: t.replace("api_key: ${LLM_API_KEY}", "api_key: sk-plaintext"), "model.api_key 必须是"),
    (lambda t: t.replace("custom_providers: []", "custom_providers:\n  - name: x"), "custom_providers 应该是空列表"),
])
def test_llm_template_guardrails(tmp_path, patch, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.render_all(_copy_templates(tmp_path, _knowledge_file(), patch), ENV)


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
    assert "approve_keywords" not in out  # issue #64
    assert (out["order_prefix"], out["order_max_age_days"]) == (tpl["order_prefix"], tpl["order_max_age_days"])
    assert out["reject_keywords"] == []  # QQBOT_REJECT_KEYWORDS not set: empty list, not an error
    assert out["welcome_text"] == tpl["welcome_text"]
    assert out["welcome_buttons"] == tpl["welcome_buttons"]  # kept as written (issue #4)
    assert out["followups"] == tpl["followups"]  # kept as written (issue #9)
    assert out["guide_cards"] == tpl["guide_cards"]  # kept as written (issue #6)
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


# ── open-review groups (#37) ──

def test_open_groups_optional_and_filled_from_env():
    for value in (None, "", "  ", " , ,"):
        env = dict(ENV) if value is None else {**ENV, rmc.ENV_OPEN_GROUPS: value}
        assert load(rmc.render_all(TEMPLATES, env)["qq_group_admin.yaml"])["open_groups"] == [], value
    out = rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_OPEN_GROUPS: f" {G2} ,,{G2}"})
    assert load(out["qq_group_admin.yaml"])["open_groups"] == [G2]
    assert load(out["qq_group_admin.yaml"])["groups"] == [G1, G2]
    assert out["config.yaml"] == rmc.render_all(TEMPLATES, ENV)["config.yaml"]  # ACL and persona unchanged


@pytest.mark.parametrize("value, needle", [
    ("FAKEGROUP0000000000000000000000C3", "1 个群没写进 QQBOT_GROUP_OPENIDS"),
    (f"{G1},bad openid!", "1 个值不是合法的 openid"),
])
def test_open_groups_outside_groups_or_malformed_are_refused(value, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.read_all_inputs({**ENV, rmc.ENV_OPEN_GROUPS: value})


def test_open_group_problem_reported_with_llm_problems():
    env = {k: v for k, v in ENV.items() if k != rmc.ENV_LLM_MODEL}
    with pytest.raises(rmc.RenderError) as exc:
        rmc.read_all_inputs({**env, rmc.ENV_OPEN_GROUPS: "FAKEGROUP0000000000000000000000C3"})
    assert rmc.ENV_OPEN_GROUPS in str(exc.value) and rmc.ENV_LLM_MODEL in str(exc.value)


def test_template_with_committed_open_group_is_refused(tmp_path):
    for name in ("config.yaml", "qq_group_admin.yaml", rmc.KNOWLEDGE_NAME):
        (tmp_path / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    ga_file = tmp_path / "qq_group_admin.yaml"
    ga_file.write_text(ga_file.read_text(encoding="utf-8").replace("open_groups: []", f'open_groups: ["{G1}"]'),
                       encoding="utf-8")
    with pytest.raises(rmc.RenderError, match="open_groups 应该是空列表"):
        rmc.render_all(tmp_path, ENV)


def test_plugin_parses_rendered_open_groups(tmp_path):
    ga_path = HERE.parent / "plugin" / "group_admin.py"
    if not ga_path.is_file():
        ga_path = HERE.parents[1] / "plugin" / "group_admin.py"
    spec = importlib.util.spec_from_file_location("ga_under_render_open_test", ga_path)
    ga = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ga
    try:
        spec.loader.exec_module(ga)
    except ImportError:
        pytest.skip("plugin imports Hermes modules that are not on this interpreter")
    (tmp_path / "qq_group_admin.yaml").write_text(
        rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_OPEN_GROUPS: G2})["qq_group_admin.yaml"], encoding="utf-8")
    cfg = ga.ConfigFile(tmp_path / "qq_group_admin.yaml").get()
    assert cfg.active and cfg.is_open(G2) and not cfg.is_open(G1)


# ── admin group (#62) ──

ADMIN = "FAKEADMINGROUP000000000000000C3"


def test_admin_group_optional_and_filled_from_env():
    for value in (None, "", "  ", " , "):
        env = dict(ENV) if value is None else {**ENV, rmc.ENV_ADMIN_GROUP: value}
        assert load(rmc.render_all(TEMPLATES, env)["qq_group_admin.yaml"])["admin_group"] == "", value
    out = rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_ADMIN_GROUP: f" {ADMIN} "})
    assert load(out["qq_group_admin.yaml"])["admin_group"] == ADMIN
    assert load(out["qq_group_admin.yaml"])["groups"] == [G1, G2]  # not a customer group
    assert out["config.yaml"] == rmc.render_all(TEMPLATES, ENV)["config.yaml"]  # ACL and persona unchanged


@pytest.mark.parametrize("value, needle", [
    (G1, "不能同时写在 QQBOT_GROUP_OPENIDS 里"),
    (f"{ADMIN},{G2}", "只能填一个群 openid"),
    ("bad openid!", "不是合法的 openid"),
])
def test_admin_group_in_groups_or_malformed_is_refused(value, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.read_all_inputs({**ENV, rmc.ENV_ADMIN_GROUP: value})


def test_template_with_committed_admin_group_is_refused(tmp_path):
    for name in ("config.yaml", "qq_group_admin.yaml", rmc.KNOWLEDGE_NAME):
        (tmp_path / name).write_text((TEMPLATES / name).read_text(encoding="utf-8"), encoding="utf-8")
    ga_file = tmp_path / "qq_group_admin.yaml"
    ga_file.write_text(ga_file.read_text(encoding="utf-8").replace('admin_group: ""', f'admin_group: "{ADMIN}"'),
                       encoding="utf-8")
    with pytest.raises(rmc.RenderError, match="admin_group 应该是空字符串"):
        rmc.render_all(tmp_path, ENV)


def test_main_says_where_notices_go(tmp_path, capsys):
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path)], env={**ENV, rmc.ENV_ADMIN_GROUP: ADMIN}) == 0
    out = capsys.readouterr().out
    assert "通知发到负责人群" in out and ADMIN not in out
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path)], env=ENV) == 0
    assert "通知私聊群主" in capsys.readouterr().out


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
    assert (cfg.order_prefix, cfg.order_max_age_days) == ("sub2_", 30)  # the shipped defaults (issue #64)
    assert cfg.active
    rows = cfg.welcome_buttons  # the shipped buttons pass the plugin's validation
    assert [len(r) for r in rows] == [2, 2, 1, 1]
    assert all(b.url.startswith("https://docs.lmuai.ai/") for r in rows for b in r if b.url)

    def width(text):  # on a phone, half a row holds about 5 Chinese characters, a third only 1
        return sum(1 if ord(c) < 128 else 2 for c in text)

    for row in rows:  # labels must fit their share of the row (a CJK character counts as 2)
        assert len(row) <= 2, [b.label for b in row]  # 3 in a row is unreadable on a phone
        limit = {1: 32, 2: 10}[len(row)]
        assert all(width(b.label) <= limit for b in row), [b.label for b in row]
    assert len(cfg.followups) == len(template("qq_group_admin.yaml")["followups"])  # every shipped rule is valid
    assert all(1 <= len(rule.prompts) <= 3 for rule in cfg.followups)
    # issue #6: every shipped tutorial card is valid, and each one is a page of knowledge.md's link list
    cards = cfg.guide_cards.cards
    assert len(cards) == len(template("qq_group_admin.yaml")["guide_cards"]["cards"]) >= 1
    listed = {ga.doc_key(m) for m in re.findall(r" → (https://\S+)", rmc.read_knowledge(TEMPLATES))}
    assert all(ga.doc_key(c.url) in listed for c in cards), [c.url for c in cards if ga.doc_key(c.url) not in listed]


# ── input parsing ──

def test_whitespace_duplicates_and_empty_items():
    groups, owner = rmc.read_inputs({rmc.ENV_GROUPS: f" {G1} ,{G2},{G1},, ", rmc.ENV_OWNER: f"  {OWNER}\n"})
    assert groups == [G1, G2] and owner == OWNER


def test_numeric_looking_openid_stays_a_string():
    out = rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_GROUPS: "12345E10,0012"})
    q = load(out["config.yaml"])["platforms"]["qqbot"]
    assert q["group_allow_from"] == ["12345E10", "0012"]
    assert list(q["channel_overrides"]) == ["12345E10", "0012", rmc.DM_PERSONA_KEY]


@pytest.mark.parametrize("name", [rmc.ENV_GROUPS, rmc.ENV_OWNER])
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
    assert all(f"缺少必填环境变量 {n}" in msg for n in (rmc.ENV_GROUPS, rmc.ENV_OWNER))


# ── order rule (issue #64) ──

def test_order_rule_env_overrides_template():
    out = load(rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_ORDER_PREFIX: " ord-x_ ", rmc.ENV_ORDER_DAYS: "7"})[
        "qq_group_admin.yaml"])
    assert (out["order_prefix"], out["order_max_age_days"]) == ("ord-x_", 7)
    out = load(rmc.render_all(TEMPLATES, {**ENV, rmc.ENV_ORDER_PREFIX: " ", rmc.ENV_ORDER_DAYS: ""})[
        "qq_group_admin.yaml"])
    assert (out["order_prefix"], out["order_max_age_days"]) == ("sub2_", 30)  # blank = template value


@pytest.mark.parametrize("env_patch, needle", [
    ({rmc.ENV_ORDER_PREFIX: "bad prefix"}, rmc.ENV_ORDER_PREFIX),
    ({rmc.ENV_ORDER_PREFIX: "x" * 33}, rmc.ENV_ORDER_PREFIX),
    ({rmc.ENV_ORDER_DAYS: "0"}, rmc.ENV_ORDER_DAYS),
    ({rmc.ENV_ORDER_DAYS: "366"}, rmc.ENV_ORDER_DAYS),
    ({rmc.ENV_ORDER_DAYS: "30天"}, rmc.ENV_ORDER_DAYS),
    ({rmc.ENV_ORDER_DAYS: "-1"}, rmc.ENV_ORDER_DAYS),
])
def test_bad_order_rule_is_refused(env_patch, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.render_all(TEMPLATES, {**ENV, **env_patch})


def test_template_with_approve_keywords_or_bad_order_fields_is_refused():
    text = (TEMPLATES / "qq_group_admin.yaml").read_text(encoding="utf-8")
    for broken in (text + "\napprove_keywords: []\n", text.replace('order_prefix: "sub2_"', 'order_prefix: ""'),
                   text.replace("order_max_age_days: 30", "order_max_age_days: 0")):
        with pytest.raises(rmc.RenderError):
            rmc.render_group_admin(broken, [G1], OWNER)


def test_old_approve_keywords_only_warns(tmp_path, capsys):
    env = {**ENV, rmc.ENV_OLD_KEYWORDS: "order_,vip-"}
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path / "out")], env=env) == 0
    err = capsys.readouterr().err
    assert rmc.ENV_OLD_KEYWORDS in err and "不生效" in err and "order_" not in err
    assert "approve_keywords" not in load((tmp_path / "out" / "qq_group_admin.yaml").read_text(encoding="utf-8"))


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
    env = {
        **ENV,
        rmc.ENV_REJECTS: FAKE_REJECTS,
        rmc.ENV_LLM_FALLBACK_BASE_URL: FB_URL,
        rmc.ENV_LLM_FALLBACK_MODEL: FB_MODEL,
        rmc.ENV_LLM_FALLBACK_API_KEY: FB_KEY,
    }
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(out)], env=env) == 0
    printed = capsys.readouterr()
    assert "2 个群（其中 0 个开放审批）" in printed.out and "售后群订单号 30 天内自动通过" in printed.out and "2 项拒绝名单" in printed.out
    assert LLM_MODEL in printed.out and "备用 1 个" in printed.out
    for secret_ish in (G1, G2, OWNER, "order_", "10000000001", "fake.reject@example.invalid", LLM_KEY, FB_KEY):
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


# ── LMU knowledge base (issue #16): validated here, never written ──

KB_KEY = "sk-fake-kb-key-0000000000000000"
KB_ENV = {"LMU_KB_API_URL": "https://kb.example.invalid", "LMU_KB_API_KEY": KB_KEY,
          "LMU_KB_IDS": "a" * 24 + ",bbbbbbbbbbbbbbbbbbbbbbbb"}


def test_kb_unset_or_complete_renders_the_same_files_without_the_key():
    plain = rmc.render_all(TEMPLATES, ENV)
    with_kb = rmc.render_all(TEMPLATES, {**ENV, **KB_ENV, "LMU_KB_MODE": "hybrid", "LMU_KB_MIN_SCORE": "0.5"})
    assert with_kb == plain
    assert all(KB_KEY not in text and "kb.example.invalid" not in text for text in with_kb.values())


@pytest.mark.parametrize("patch, needle", [
    ({"LMU_KB_API_KEY": ""}, "现在缺 LMU_KB_API_KEY"),
    ({"LMU_KB_IDS": "", "LMU_KB_API_URL": ""}, "现在缺 LMU_KB_API_URL、LMU_KB_IDS"),
    ({"LMU_KB_IDS": "short"}, "24 位小写十六进制"),
    ({"LMU_KB_MODE": "x"}, "search_test 或 hybrid"),
    ({"LMU_KB_TOP_K": "99"}, "LMU_KB_TOP_K 要在 1～10"),
])
def test_kb_half_filled_or_invalid_is_refused(patch, needle):
    with pytest.raises(rmc.RenderError, match=needle):
        rmc.read_all_inputs({**ENV, **KB_ENV, **patch})


def test_kb_problem_reported_together_with_others():
    env = {k: v for k, v in ENV.items() if k != rmc.ENV_OWNER}
    with pytest.raises(rmc.RenderError) as exc:
        rmc.read_all_inputs({**env, "LMU_KB_API_KEY": KB_KEY})
    assert rmc.ENV_OWNER in str(exc.value) and "现在缺 LMU_KB_API_URL、LMU_KB_IDS" in str(exc.value)
    assert KB_KEY not in str(exc.value)


def test_main_logs_kb_state_but_never_the_key(tmp_path, capsys):
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path / "a")], env=ENV) == 0
    assert "知识库检索未开启" in capsys.readouterr().out
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path / "b")], env={**ENV, **KB_ENV}) == 0
    printed = capsys.readouterr()
    assert "知识库检索已开启（2 个知识库，search_test）" in printed.out
    assert KB_KEY not in printed.out + printed.err and "aaaaaaaaaaaaaaaaaaaaaaaa" not in printed.out
    assert all(KB_KEY not in p.read_text(encoding="utf-8") for p in (tmp_path / "b").iterdir())
    assert rmc.main(["--templates", str(TEMPLATES), "--out", str(tmp_path / "c")],
                    env={**ENV, "LMU_KB_API_KEY": KB_KEY}) == 2
    printed = capsys.readouterr()
    assert "LMU_KB_API_URL" in printed.err and KB_KEY not in printed.out + printed.err
    assert not (tmp_path / "c").exists()
