"""Follow-up to #99 (review of #100). All QQ, model and LMU interactions use local fakes."""
import pytest

from test_group_admin import _admin_click, _admin_say, _admin_texts, _open_ticket, _quote, _said, _ticket_env, ga
from test_hardening_99 import _age_roles, _closed_member_api, _qa


def test_unknown_role_hint_names_the_candidate_not_the_ticket(tmp_path):
    """Candidate and ticket numbers drift apart; following the hint must confirm the card that was clicked."""
    env = _ticket_env(tmp_path, roles={})
    _closed_member_api(env)
    n1, t1 = _open_ticket(env, msg_id="Q1")
    _quote(env, "让他用国际站", t1)  # ticket 1 rev 1 -> candidate 1
    _admin_click(env, f"tk:recall:{n1}:1")  # candidate 1 withdrawn
    _quote(env, "让他用国际站，重新建 key", t1)  # ticket 1 rev 2 -> candidate 2
    n2, t2 = _open_ticket(env, msg_id="Q2", question="另一个问题")
    _quote(env, "让他看文档", t2)  # ticket 2 -> candidate 3
    store = env.adapter._ga_candidates
    assert (store.get(3)["ticket"], store.get(3)["state"]) == (n2, "pending") and n2 != 3
    _age_roles(env, ga.ROLE_MEMORY_SECONDS + 1)
    _admin_click(env, f"kc:ok:3:{n2}:1")
    hint = [t for t in _admin_texts(env) if "按钮里没有你" in t][-1]
    assert "确认入库 3" in hint and "不入库 3" in hint
    _admin_say(env, "确认入库 3", role="admin")
    assert [p[2] for p in env.kb.pushed] == [f"qq-bot工单 {n2}"]
    assert store.get(2)["state"] == "pending" and store.get(3)["state"] == "written"


@pytest.mark.parametrize("label,answer", [
    ("长串数字（订单号、账号等）", "订单 12345678."),
    ("长串数字（订单号、账号等）", "Your order 2024081500001."),
    ("长串数字（订单号、账号等）", "uid:1234567."),
    ("电话号码", "座机 0755-12345678."),
    ("电话号码", "手机号码是 138 1234 5678"),
    ("QQ 号或微信号", "我qq是 987654"),
    ("QQ 号或微信号", "QQ是123456"),
    ("QQ 号或微信号", "QQ 号码 12345"),
    ("链接里的凭据", "打开 https://lmuai.ai/reset?token=abc 重设"),
    ("链接里的凭据", "邀请链接 https://docs.lmuai.com/invite?code=AB12CD34"),
])
def test_review_bypasses_are_caught(label, answer):
    assert label in ga.candidate_privacy_problems(_qa(answer))


@pytest.mark.parametrize("answer", [
    "用 claude-3-5-sonnet-20241022 或 claude-sonnet-4-20250514 模型。",
    "上下文最多 1000000 tokens。",
    "手机 1.52.0 版本以上才支持。",
    "价格是 1234567.5 元以内。",
    "到 https://docs.lmuai.com/faq?lang=zh 看。",
])
def test_review_false_positives_are_gone(answer):
    assert ga.candidate_privacy_problems(_qa(answer)) == []


@pytest.mark.parametrize("name,text,hit", [
    ("ai", "到 lmuai.ai 查看。", False),
    ("Tom", "Tomcat 要重启。", False),
    ("Tom", "Tom 的账号已开通。", True),
    ("小红", "小红的账号已开通。", True),
])
def test_nickname_matching(name, text, hit):
    assert bool(ga.candidate_privacy_problems(_qa(text), [name])) == hit


def test_unsafe_version_is_not_distilled_again(tmp_path):
    env = _ticket_env(tmp_path, distilled=_qa("发邮件到 case.user@example.invalid。"))
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert len(env.distilled) == 1
    _admin_say(env, "入库 1", role="admin")
    assert len(env.distilled) == 1 and env.kb.attempts == 0
    assert _said(env, "没法可靠脱敏的内容，不入库")


def test_unsafe_candidate_card_says_why(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    env.adapter._ga_candidates.update(1, state="unsafe")
    _admin_click(env, "kc:ok:1:1:1")
    assert _said(env, "没法可靠脱敏的内容") and env.kb.attempts == 0
