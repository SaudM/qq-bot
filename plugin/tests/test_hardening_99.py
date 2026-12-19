"""Issue #99: hardening before #86 ships. All QQ, model and LMU interactions use local fakes."""
import asyncio
import logging
import time

import pytest

from test_group_admin import (
    ADMIN, GROUP, LEARNED_QA, TEAM_A, TEAM_B,
    _admin_click, _admin_say, _admin_texts, _confirm, _datas, _fixed_rewrite, _open_ticket, _quote,
    _said, _ticket_env, _to_customers, ga,
)
from test_ticket_edges import _hold_first_write
from test_group_admin import _click_coro


OK, NO = "kc:ok:1:1:1", "kc:no:1:1:1"


def _qa(answer, question="国内站选不了 Claude 分组怎么办？", scope=""):
    return {"question": question, "answer": answer, "scope": scope}


# ── 1. Deterministic privacy check of a candidate ──

UNSAFE = [
    ("邮箱", "请发邮件到 case.user@example.invalid 处理。"),
    ("电话号码", "可以打 +1 555 123 4567 联系。"),
    ("电话号码", "手机 13812345678 已登记。"),
    ("不是官方网址的链接", "看这里 https://private.example/path?token=abc"),
    ("长串数字（订单号、账号等）", "工单 ticket 987654321 已处理。"),
    ("QQ 号或微信号", "加 QQ号 12345 详聊。"),
    ("账号 ID 或密钥", "他的 ID 是 FAKE0PENID00000000000000000000001。"),
]


@pytest.mark.parametrize("label,answer", UNSAFE)
def test_privacy_rules_catch_each_kind(label, answer):
    assert label in ga.candidate_privacy_problems(_qa(answer))


@pytest.mark.parametrize("answer", [
    "到 https://docs.lmuai.com/faq 查看。",
    "有问题发邮件到 support@mail.lmuai.ai。",
    "升级到 1.52.0 版本再试。",
    "返回 429 时稍等一分钟再试。",
    "在国际站重新建 key。",
    "2026-12-18 起国际站支持 Claude，2026年12月1日之前建的 key 要重建。",
    "用 Claude 3.5 Sonnet 或 gpt-4o-mini 模型，按 sk-*** 格式填。",
    "box 和 wxpay 都不是联系方式。",
    "在群里 @机器人 提问，或者 @ 群主。",
    "还不行就联系群主或管理员。",
])
def test_privacy_rules_keep_ordinary_answers(answer):
    assert ga.candidate_privacy_problems(_qa(answer), ["群主", "管理员"]) == []


def test_privacy_rules_still_catch_links_and_mails_next_to_mentions():
    assert "邮箱" in ga.candidate_privacy_problems(_qa("@机器人 或发到 a.b@example.invalid"))
    assert "不是官方网址的链接" in ga.candidate_privacy_problems(_qa("@机器人 https://x.example/a"))
    assert "不是官方网址的链接" in ga.candidate_privacy_problems(_qa("看 user@x.example 的说明"))


def test_privacy_rules_catch_known_names():
    assert ga.candidate_privacy_problems(_qa("小红的账号已开通。"), ["小红"]) == ["提问人或回答人的昵称"]
    assert ga.candidate_privacy_problems(_qa("账号已开通。"), ["小红"]) == []
    assert ga.candidate_privacy_problems(_qa("A 已开通。"), ["A"]) == []  # one letter would match too much


@pytest.mark.parametrize("label,answer", UNSAFE + [("提问人或回答人的昵称", "小红的账号要到国际站重建。")])
def test_unsafe_candidate_is_never_stored_shown_or_written(tmp_path, caplog, label, answer):
    caplog.set_level(logging.INFO)
    env = _ticket_env(tmp_path, distilled=_qa(answer))
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert len(_to_customers(env)) == 1  # the customer's reply is not affected
    assert env.adapter._ga_candidates.numbers() == []
    assert not env.adapter._ga_candidates.path.exists() or answer not in env.adapter._ga_candidates.path.read_text()
    assert not _said(env, "待确认入库") and env.kb.attempts == 0
    assert _said(env, label) and _said(env, "没法可靠脱敏，不入库")
    assert env.adapter._ga_tickets.get(1)["learn_status"] == "unsafe"
    assert answer not in caplog.text and "unsafe" in caplog.text


def test_unsafe_candidate_saved_before_the_fix_is_not_written(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    store = env.adapter._ga_candidates
    rows = store._load()[store.KEY]
    rows["1"]["answer"] = "发邮件到 case.user@example.invalid。"  # as if stored by an older version
    store._save()
    _confirm(env)
    assert env.kb.attempts == 0 and store.get(1)["state"] == "unsafe"
    assert _said(env, "没法可靠脱敏") and not env.adapter._ga_learned.recent()


def test_safe_candidate_still_previews_and_writes(tmp_path):
    env = _ticket_env(tmp_path, distilled=_qa("到 https://docs.lmuai.com/faq 查看，升级到 1.52.0。"))
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert _datas(env.group_keyboards[-1]) == [OK, NO]
    _confirm(env)
    assert env.kb.attempts == 1


# ── 2. A click's role: short memory, refreshed by messages, dropped on leave ──

def _closed_member_api(env):
    api = env.adapter._api_request

    async def api_request(method, path, body=None, timeout=None):
        if "/members/" in path:
            raise RuntimeError("QQ Bot API error [400] 应用无接口访问权限")
        return await api(method, path, body, timeout)

    env.adapter._api_request = api_request


def _age_roles(env, seconds):
    env.adapter._ga_roles = {k: (role, at - seconds) for k, (role, at) in env.adapter._ga_roles.items()}


def test_role_memory_is_ten_minutes():
    assert ga.ROLE_MEMORY_SECONDS == 600


def test_expired_role_refuses_the_write_and_asks_for_text(tmp_path):
    env = _ticket_env(tmp_path, roles={})
    _closed_member_api(env)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    _age_roles(env, ga.ROLE_MEMORY_SECONDS + 1)
    _admin_click(env, OK)
    assert env.kb.attempts == 0 and env.adapter._ga_candidates.get(1)["state"] == "pending"
    assert _said(env, "请 @我 发「确认入库 1」或「不入库 1」")


def test_demoted_manager_who_speaks_loses_button_rights_at_once(tmp_path):
    env = _ticket_env(tmp_path, roles={})
    _closed_member_api(env)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)  # TEAM_A speaks as an admin
    _admin_say(env, "收到", role="member")  # then speaks again after being demoted
    _admin_click(env, OK)
    assert env.kb.attempts == 0 and env.adapter._ga_candidates.get(1)["state"] == "pending"


def test_leaving_the_admin_group_drops_the_remembered_role(tmp_path):
    env = _ticket_env(tmp_path, roles={})
    _closed_member_api(env)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert (ADMIN, TEAM_A) in env.adapter._ga_roles
    asyncio.run(env.adapter._ga_on_member_remove({"group_openid": ADMIN, "member_openid": TEAM_A}))
    assert (ADMIN, TEAM_A) not in env.adapter._ga_roles
    _admin_click(env, OK)
    assert env.kb.attempts == 0


def test_text_confirmation_uses_the_role_in_the_message(tmp_path):
    env = _ticket_env(tmp_path, roles={})
    _closed_member_api(env)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    _admin_say(env, "确认入库 1", member=TEAM_B, name="测试乙", role="member")
    assert env.kb.attempts == 0 and _said(env, "处理入库候选")
    _admin_say(env, "确认入库 1", member=TEAM_B, name="测试乙")  # no role in the message: refused
    assert env.kb.attempts == 0
    _admin_say(env, "确认入库 1", member=TEAM_B, name="测试乙", role="admin")
    assert env.kb.attempts == 1 and env.adapter._ga_candidates.get(1)["state"] == "written"
    _admin_say(env, "确认入库 1", role="admin")
    assert env.kb.attempts == 1  # never twice


def test_text_rejection_and_missing_candidate(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    _admin_say(env, "不入库 1", role="owner")
    assert env.adapter._ga_candidates.get(1)["state"] == "rejected"
    _admin_say(env, "确认入库 1", role="owner")
    _admin_say(env, "确认入库 9", role="owner")
    assert env.kb.attempts == 0 and _said(env, "候选 9 不存在或已失效")


def test_text_confirmation_from_another_session_is_refused(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    owner = env.adapter._ga_config().owner_openid
    asyncio.run(env.adapter._handle_c2c_message({"id": "c-1"}, "c-1", "确认入库 1", {"user_openid": owner}, ""))
    assert env.kb.attempts == 0 and any(ga.CANDIDATE_WRONG_SESSION in t for _, t, _ in env.c2c)


def test_owner_dm_text_confirmation_without_admin_group(tmp_path):
    env = _ticket_env(tmp_path, admin=False)
    owner = env.adapter._ga_config().owner_openid
    _, ticket = _open_ticket(env)
    asyncio.run(env.adapter._handle_c2c_message(
        {"id": "c-1", "message_type": 103, "msg_elements": [{"content": ticket}]}, "c-1", "让他用国际站",
        {"user_openid": owner}, ""))
    assert any("待确认入库" in t for _, t, _ in env.c2c)
    asyncio.run(env.adapter._handle_c2c_message({"id": "c-2"}, "c-2", "确认入库 1", {"user_openid": owner}, ""))
    assert env.kb.attempts == 1


# ── 3. Text commands bound to a version ──

def _two_drafts(env):
    """Version 1 (100) seen by TEAM_A, then version 2 (1000) by TEAM_B. Returns the ticket number."""
    number, ticket = _open_ticket(env)
    env.adapter._ga_rewrite = _fixed_rewrite(env, "退款 100 元。")
    _quote(env, "退款 100 元", ticket)
    first = env.group_sends[-1][1]
    assert f"发送 {number}-1 / 不发 {number}-1" in first
    env.adapter._ga_rewrite = _fixed_rewrite(env, "退款 1000 元。")
    _quote(env, "退款 1000 元", first, member=TEAM_B, name="测试乙")
    assert f"发送 {number}-2 / 不发 {number}-2" in env.group_sends[-1][1]
    assert env.adapter._ga_tickets.get(number)["rev"] == 2
    return number


def test_bare_send_after_a_redraft_is_refused(tmp_path):
    env = _ticket_env(tmp_path, roles={TEAM_A: "admin", TEAM_B: "admin"})
    number = _two_drafts(env)
    _admin_say(env, f"发送 {number}", role="admin")
    assert not _to_customers(env) and _said(env, f"请回复「发送 {number}-2」")
    _admin_say(env, f"不发 {number}", role="admin")
    assert env.adapter._ga_tickets.get(number)["status"] == "drafted"


def test_old_version_text_is_stale_and_current_one_sends_once(tmp_path):
    env = _ticket_env(tmp_path, roles={TEAM_A: "admin", TEAM_B: "admin"})
    number = _two_drafts(env)
    _admin_say(env, f"发送 {number}-1", role="admin")
    _admin_say(env, f"不发 {number}-1", role="admin")
    assert not _to_customers(env) and _said(env, f"这是工单 {number} 之前那一版，已经失效")
    assert env.adapter._ga_tickets.get(number)["status"] == "drafted"
    _admin_say(env, f"发送 {number}-2", role="admin")
    _admin_say(env, f"发送 {number}-2", role="admin")
    sent = _to_customers(env)
    assert len(sent) == 1 and "1000" in sent[0][1]


def test_bare_send_still_works_without_a_redraft(tmp_path):
    env = _ticket_env(tmp_path, rewrite={"reply": "已经给你退款了。"})
    number, ticket = _open_ticket(env)
    _quote(env, "跟他说退款了", ticket)
    _admin_say(env, f"发送 {number}", role="admin")
    assert len(_to_customers(env)) == 1


def test_button_tips_and_unknown_role_name_the_version(tmp_path):
    env = _ticket_env(tmp_path, roles={}, rewrite={"reply": "已经给你退款了。"})
    _closed_member_api(env)
    number, ticket = _open_ticket(env)
    _quote(env, "跟他说退款了", ticket)
    [row] = env.group_keyboards[-1]["content"]["rows"]
    assert {b["action"]["unsupport_tips"] for b in row["buttons"]} == {f"请回复：发送 {number}-1 / 不发 {number}-1"}
    env.adapter._ga_roles.clear()
    _admin_click(env, ga.ticket_data("send", number, 1))
    assert _said(env, f"请 @我 发：发送 {number}-1")


def test_bare_recall_after_a_redraft_still_works(tmp_path):
    env = _ticket_env(tmp_path, roles={TEAM_A: "admin", TEAM_B: "admin"})
    number = _two_drafts(env)
    _admin_say(env, f"发送 {number}-2", role="admin")
    _admin_say(env, f"撤回 {number}-1", role="admin")
    assert env.adapter._ga_tickets.get(number)["status"] == "sent"
    _admin_say(env, f"撤回 {number}", role="admin")
    assert env.adapter._ga_tickets.get(number)["status"] == "recalled"


def test_versioned_recall_and_parsing():
    assert ga.parse_ticket_command("发送 12-2") == ga.TicketCommand("send", 12, rev=2, typed=True)
    assert ga.parse_ticket_command("撤回12－3") == ga.TicketCommand("recall", 12, rev=3, typed=True)
    assert ga.parse_ticket_command("发送 12") == ga.TicketCommand("send", 12)
    assert ga.parse_ticket_command("入库 12-2") is None


# ── 4. Restart notice without an admin group ──

def test_interrupted_write_notice_goes_to_the_owner_without_admin_group(tmp_path):
    env = _ticket_env(tmp_path, admin=False)
    owner = env.adapter._ga_config().owner_openid
    _, ticket = _open_ticket(env)
    asyncio.run(env.adapter._handle_c2c_message(
        {"id": "c-1", "message_type": 103, "msg_elements": [{"content": ticket}]}, "c-1", "让他用国际站",
        {"user_openid": owner}, ""))
    env.adapter._ga_candidates.update(1, state="writing")
    restarted = _ticket_env(tmp_path, admin=False)

    async def run():
        restarted.adapter._dispatch_payload({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "S"}})
        restarted.adapter._dispatch_payload({"op": 0, "t": "RESUMED", "s": 2, "d": {}})
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(run())
    notices = [t for o, t, _ in restarted.c2c if o == owner and "上次写入时服务重启" in t]
    assert len(notices) == 1


# ── 5. 入库 N after a recall whose write is unresolved ──

def _last_reply(env):
    """The bot's answer to the last admin-group message (clicks answer through env.posts instead)."""
    return [t for g, t, _ in env.group_sends if g == ADMIN][-1]


def test_learn_after_unresolved_recall_says_check_by_hand(tmp_path):
    env = _ticket_env(tmp_path, delete_error=RuntimeError("fake"))
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)

    async def run():
        started, release = _hold_first_write(env)
        writing = asyncio.create_task(_click_coro(env, OK))
        await started.wait()
        await _click_coro(env, "tk:recall:1:1")
        release.set()
        await writing

    asyncio.run(asyncio.wait_for(run(), 3))
    assert env.adapter._ga_candidates.get(1)["state"] == "unverified"
    _admin_say(env, "入库 1", role="admin")
    last = _last_reply(env)
    assert "待核对" in last and "还没有发出去" not in last and env.kb.attempts == 1
    store = env.adapter._ga_candidates  # the candidate trimmed later: the ticket still remembers
    del store._load()[store.KEY]["1"]
    store._save()
    _admin_say(env, "入库 1", role="admin")
    last = _last_reply(env)
    assert "待核对" in last and "还没有发出去" not in last and env.kb.attempts == 1


def test_learn_after_plain_recall_says_recalled(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    _admin_click(env, "tk:recall:1:1")
    _admin_say(env, "入库 1", role="admin")
    last = _last_reply(env)
    assert "已失效" in last and "还没有发出去" not in last and env.kb.attempts == 0


def test_learn_after_recall_without_a_candidate_says_recalled(tmp_path):
    env = _ticket_env(tmp_path, distilled={"skip": "仅个案"})
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert not env.adapter._ga_candidates.numbers()
    _admin_click(env, "tk:recall:1:1")
    _admin_say(env, "入库 1", role="admin")
    last = _last_reply(env)
    assert "已撤回，不会入库" in last and "还没有发出去" not in last and env.kb.attempts == 0


# ── 6. Group names in Markdown notices ──

def test_group_label_is_escaped(tmp_path):
    env = _ticket_env(tmp_path)
    api = env.adapter._api_request

    async def api_request(method, path, body=None, timeout=None):
        if path.endswith("/info"):
            return {"group_name": "测试[点我](https://x.example)\n<qqbot-at-everyone />"}
        return await api(method, path, body, timeout)

    env.adapter._api_request = api_request
    env.adapter._ga_group_names.clear()
    env.adapter._ga_rewrite = _fixed_rewrite(env, "已经给你退款了。")
    number, ticket = _open_ticket(env)
    _quote(env, "跟他说退款了", ticket)
    _admin_say(env, f"发送 {number}", role="admin")
    texts = _admin_texts(env)
    assert texts and all("](" not in t and "<qqbot-at-everyone" not in t and "https://x.example" not in t
                         for t in texts)
    label = asyncio.run(env.adapter._ga_group_label(GROUP))
    assert "\n" not in label and len(label) <= 40


def test_clean_group_label_limits():
    assert ga.clean_group_label("  售后  群 \n 1 ") == "售后 群 1"
    assert len(ga.clean_group_label("群" * 100)) == 40
    assert ga.clean_group_label("") == ""


def test_candidate_command_parsing():
    assert ga.parse_candidate_command("确认入库 3") == ("ok", 3)
    assert ga.parse_candidate_command("确认入库候选3") == ("ok", 3)
    assert ga.parse_candidate_command(" 不入库 12 ") == ("no", 12)
    assert ga.parse_candidate_command("入库 3") is None
    assert ga.parse_candidate_command("确认入库 0") is None
    assert ga.is_admin_group_command("确认入库 3")
