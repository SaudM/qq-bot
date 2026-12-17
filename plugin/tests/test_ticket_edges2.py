"""Ticket edge cases from the #86 recheck (12-17, second round): fakes only, nothing reaches QQ or LMU."""
import asyncio

from test_group_admin import (
    ADMIN, TEAM_A, TEAM_B, _click_coro, _fixed_rewrite, _open_ticket, _quote,
    _ticket_env, _to_customers, ga, tmpdir,
)
from test_ticket_edges import _hold_first_write


def test_official_link_before_sentence_starting_with_api():
    text = "官网是 https://docs.lmuai.com。API 文档请看左侧菜单。"
    assert not ga.has_offsite_link(text)


def test_ideographic_dot_before_non_ascii_host_label_needs_confirmation():
    host = "api.lmuai.ai。外站.example"
    assert host.encode("idna").endswith(b".example")
    text = f"请看https://{host}/help"
    with tmpdir() as t:
        env = _ticket_env(t, rewrite={"reply": text})
        number, ticket = _open_ticket(env)
        _quote(env, text, ticket)
        entry = env.adapter._ga_tickets.get(number)
        assert (ga.has_offsite_link(text), entry["status"], len(_to_customers(env))) == (True, "drafted", 0)


def test_queued_answer_uses_second_managers_name_and_reply_target():
    with tmpdir() as t:
        env = _ticket_env(t, roles={TEAM_A: "admin", TEAM_B: "admin"}, rewrite={"reply": "请看快速开始。"})
        number, ticket = _open_ticket(env)

        async def quote(msg_id, member, name, text):
            message = {"id": msg_id, "group_openid": ADMIN, "message_type": 103,
                       "msg_elements": [{"content": ticket}]}
            author = {"member_openid": member, "member_nickname": name, "member_role": "admin"}
            await env.adapter._handle_group_message(message, msg_id, text, author, "")

        async def distill(entry):
            return {"question": "如何接入？", "answer": entry["draft"]}

        async def run():
            started, release = _hold_first_write(env)
            first = asyncio.create_task(quote("msg-a", TEAM_A, "小李", "看快速开始"))
            try:
                await started.wait()
                await _click_coro(env, ga.ticket_data("recall", number, 1))
                env.adapter._ga_rewrite = _fixed_rewrite(env, "请看接入说明。")
                await quote("msg-b", TEAM_B, "小王", "看接入说明")
            finally:
                release.set()
                await first

        env.adapter._ga_distill = distill
        asyncio.run(asyncio.wait_for(run(), 5))
        entry = env.adapter._ga_tickets.get(number)
        assert (entry["learn_rev"], entry["sent_by"]) == (2, "小王")
        [(_, learned)] = env.adapter._ga_learned.recent()
        assert learned["answer"] == "请看接入说明。"
        [reply_to] = [ref for group, text, ref in env.group_sends if group == ADMIN and "已入库（知识" in text]
        assert (learned["by"], reply_to) == ("小王", "msg-b")


def test_deleted_knowledge_is_not_written_back_by_a_queued_learn():
    """Manual 入库 and the automatic one overlap on the same version; the Q&A is deleted while the
    first write's notice goes out: the queued call must not write the same version again."""
    with tmpdir() as t:
        env = _ticket_env(t)
        number, ticket = _open_ticket(env)
        env.adapter._ga_tickets.update(number, status="sent", draft="请看快速开始。", sent_rev=1, rev=1)
        notices = []

        async def respond(text, keyboard=None):
            notices.append(text)
            if "已入库（知识" in text:  # someone deletes it right as the notice arrives
                notices.append(await env.adapter._ga_unlearn(1, "小李"))

        async def run():
            started, release = _hold_first_write(env)
            first = asyncio.create_task(env.adapter._ga_ticket_learn(number, "小李", respond, retry=True))
            await asyncio.wait_for(started.wait(), 1)
            await env.adapter._ga_ticket_learn(number, "小王", respond)  # the automatic one, same version
            release.set()
            await first

        asyncio.run(asyncio.wait_for(run(), 5))
        assert len(env.kb.pushed) == 1 and env.kb.deleted == ["10269"]
        assert any("已从知识库删掉" in n for n in notices) and env.adapter._ga_learned.recent() == []
