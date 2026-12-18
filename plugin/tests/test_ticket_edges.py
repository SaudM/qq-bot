"""Ticket edge cases from the #86 acceptance run (12-17): fakes only, nothing reaches QQ or LMU."""
import asyncio

import pytest

from test_group_admin import (
    ADMIN, TEAM_A, TEAM_B, _admin_click, _admin_texts, _click_coro, _confirm, _datas,
    _fixed_rewrite, _open_ticket, _quote, _quote_coro, _ticket_env,
    _to_customers, ga, tmpdir,
)


def test_first_receipt_cannot_recall_second_answer():
    with tmpdir() as t:
        env = _ticket_env(t, rewrite={"reply": "请看快速开始。"})
        number, ticket = _open_ticket(env)
        _quote(env, "看快速开始", ticket)
        [button] = [data for k in env.group_keyboards for data in _datas(k)
                    if data.startswith("tk:recall:")]
        assert button == ga.ticket_data("recall", number, 1)
        _confirm(env)
        _admin_click(env, button)
        assert env.adapter._ga_tickets.get(number)["status"] == "recalled"
        env.adapter._ga_rewrite = _fixed_rewrite(env, "请看接入说明。")
        env.kb.row_id = "second-row"
        _quote(env, "看接入说明", ticket)
        second = dict(env.adapter._ga_tickets.get(number))
        assert second["status"] == "sent" and second["sent_rev"] == 2
        assert len(_to_customers(env)) == 2 and "接入说明" in _to_customers(env)[1][1]
        _admin_click(env, button)
        assert ga.format_stale_button(number) in _admin_texts(env)[-1]
        assert env.adapter._ga_tickets.get(number) == second
        assert len([c for c in env.http.calls if c.get("method") == "DELETE"]) == 1
        assert env.kb.deleted == ["10269"]


def test_two_managers_quote_one_ticket():
    with tmpdir() as t:
        env = _ticket_env(t, roles={TEAM_A: "admin", TEAM_B: "admin"})
        number, ticket = _open_ticket(env)
        replies = {"看快速开始": "请看快速开始。", "看接入说明": "请看接入说明。"}

        async def rewrite(messages):
            env.rewrites.append(messages)
            await asyncio.sleep(0)  # overlap with the other handler while the ticket is open
            return {"reply": next(v for k, v in replies.items() if k in messages[-1]["content"])}

        async def run():
            await asyncio.gather(_quote_coro(env, "看快速开始", ticket, member=TEAM_A),
                                 _quote_coro(env, "看接入说明", ticket, member=TEAM_B))

        env.adapter._ga_rewrite = rewrite
        asyncio.run(run())
        [(_, answer, reply_to)] = _to_customers(env)
        entry = env.adapter._ga_tickets.get(number)
        assert entry["status"] == "sent" and entry["sent_rev"] == entry["rev"] == 1
        assert entry["draft"] == replies[entry["instruction"]] and entry["draft"] in answer
        assert reply_to == entry["msg_id"] and entry["sent_msg_id"]
        assert env.kb.attempts == 0 and len(env.distilled) == 1
        [ok] = [d for k in env.group_keyboards for d in _datas(k) if d.startswith("kc:ok:")]
        _admin_click(env, ok)
        assert len(env.rewrites) == len(env.kb.pushed) == 1
        assert entry["learn_rev"] == 1 and entry["learn_status"] == "learned"


@pytest.mark.parametrize("command, expected", [("通过 3", "没有编号 3 的待审批申请"), ("公告 测试", "公告预览")],
                         ids=["approve", "announce"])
def test_quoted_management_command(command, expected):
    with tmpdir() as t:
        env = _ticket_env(t)
        number, ticket = _open_ticket(env)
        _quote(env, command, ticket)
        assert not env.rewrites and not _to_customers(env)
        assert expected in env.group_sends[-1][1]
        assert env.adapter._ga_tickets.get(number)["status"] == "open"


@pytest.mark.parametrize("text", [
    "https://api.lmuai.ai/v1", "docs.lmuai.com", "https://api.lmuai.com:8443/v1",
    "settings.json", "config.toml", "v1.2",
])
def test_official_or_non_link(text):
    assert not ga.has_offsite_link(text)
    assert "不是官方网址的链接" not in ga.sensitive_reasons(text)


@pytest.mark.parametrize("text", [
    "请打开https://3221225985/x",  # a single decimal IPv4 number (192.0.2.1)
    "请看https://例子.测试/x",
    "https://api.lmuai.ai。outside.example/x",  # IDNA treats U+3002 as a label separator
], ids=["decimal-ip", "unicode-host", "ideographic-dot"])
def test_explicit_external_link_needs_confirmation(text):
    with tmpdir() as t:
        env = _ticket_env(t, rewrite={"reply": text})
        number, ticket = _open_ticket(env)
        _quote(env, text, ticket)
        observed = (ga.has_offsite_link(text), "不是官方网址的链接" in ga.sensitive_reasons(text),
                    env.adapter._ga_tickets.get(number)["status"], len(_to_customers(env)))
        assert observed == (True, True, "drafted", 0)


def test_runtime_error_from_writer_allows_retry():
    with tmpdir() as t:
        env = _ticket_env(t, push_error=RuntimeError("fake writer failure"))
        number, ticket = _open_ticket(env)
        _quote(env, "看快速开始", ticket)
        _confirm(env)
        assert f"可以发「入库 {number}」重新确认" in _admin_texts(env)[-1] and env.kb.attempts == 1
        entry = env.adapter._ga_tickets.get(number)
        assert entry["status"] == "sent" and not entry.get("learned_number")
        assert entry.get("learn_status") not in ("learned", "unverified")
        assert not env.adapter._ga_learned.recent() and not env.kb.pushed


def _hold_first_write(env):
    started, release = asyncio.Event(), asyncio.Event()
    push = env.kb.push_qa

    async def slow_push(question, answer, source):
        if not started.is_set():
            started.set()
            await release.wait()
        return await push(question, answer, source)

    env.kb.push_qa = slow_push
    return started, release


def test_manual_retry_returns_while_first_write_is_pending():
    with tmpdir() as t:
        env = _ticket_env(t)
        number, ticket = _open_ticket(env)

        async def run():
            started, release = _hold_first_write(env)
            await _quote_coro(env, "看快速开始", ticket)
            first = asyncio.create_task(_click_coro(env, _datas(env.group_keyboards[-1])[0]))
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(env.adapter._handle_group_message(
                    {"id": "retry", "group_openid": ADMIN}, "retry", f"入库 {number}",
                    {"member_openid": TEAM_B, "member_role": "admin"}, ""), 1)
                assert "正在处理" in env.group_sends[-1][1]
            finally:
                release.set()
                await first

        asyncio.run(run())
        assert len(env.kb.pushed) == 1


def test_second_answer_learned_after_first_write_is_undone():
    with tmpdir() as t:
        env = _ticket_env(t, rewrite={"reply": "请看快速开始。"})
        number, ticket = _open_ticket(env)

        async def run():
            started, release = _hold_first_write(env)
            await _quote_coro(env, "看快速开始", ticket)
            first = asyncio.create_task(_click_coro(env, _datas(env.group_keyboards[-1])[0]))
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(_click_coro(env, ga.ticket_data("recall", number, 1)), 1)
                assert env.adapter._ga_tickets.get(number)["status"] == "recalled"
                env.adapter._ga_rewrite = _fixed_rewrite(env, "请看接入说明。")
                second = asyncio.create_task(_quote_coro(env, "看接入说明", ticket))
                for _ in range(100):
                    if env.adapter._ga_tickets.get(number).get("sent_rev") == 2:
                        break
                    await asyncio.sleep(0)
                assert env.adapter._ga_tickets.get(number).get("sent_rev") == 2
            finally:
                release.set()
                await first
            await second
            assert len(env.kb.pushed) == 1
            env.kb.row_id = "second-row"
            await _click_coro(env, "kc:ok:2:1:2")

        async def distill(entry):
            return {"question": "如何接入？", "answer": entry["draft"]}

        env.adapter._ga_distill = distill
        asyncio.run(run())
        entry = env.adapter._ga_tickets.get(number)
        assert entry["status"] == "sent" and entry["sent_rev"] == 2
        assert env.kb.deleted == ["10269"]
        assert (entry.get("learn_rev"), entry.get("learn_status"), len(env.kb.pushed)) == (2, "learned", 2)
        assert env.kb.pushed[-1][1] == "请看接入说明。"
