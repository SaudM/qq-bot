"""Ticket edge cases from the #86 recheck (12-17, second round): fakes only, nothing reaches QQ or LMU."""
import asyncio

from test_group_admin import (
    ADMIN, TEAM_A, TEAM_B, _click_coro, _fixed_rewrite, _open_ticket, _quote,
    _ticket_env, _to_customers, ga, tmpdir,
)
from test_ticket_edges import _hold_first_write


def test_a_host_glued_to_an_ideographic_dot_is_left_to_a_person():
    """Third round (12-17), revised in the seventh: what follows 。 after a host may be more host. It
    only goes somewhere else when it ends in a real top-level domain ("…lmuai.ai。外站.中国");
    "…lmuai.com。API 文档" makes the host "docs.lmuai.com.api", which no site can have."""
    assert not ga.has_offsite_link("官网是 https://docs.lmuai.com。API 文档请看左侧菜单。")
    for text in ("https://docs.lmuai.com。", "看 https://api.lmuai.ai/v1。然后重试", "官网 https://lmuai.ai。 下一步",
                 "地址：https://api.lmuai.ai，记得带 /v1", "www.lmuai.com。", "https://lmuai.ai。evil?x=1",
                 "https://lmuai.ai。evil:8080"):
        assert not ga.has_offsite_link(text), text
    for text in ("https://api.lmuai.ai。外站.example/x", "https://lmuai.ai。。evil.example", "https://lmuai.ai。外站.中国",
                 "https://lmuai.ai。中国", "https://lmuai.ai。evil.com?x=1"):
        assert ga.has_offsite_link(text), text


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


def _sent(env, number, rev, by):
    env.adapter._ga_tickets.update(number, status="sent", draft=f"请看{rev}号说明。", sent_rev=rev, rev=rev, sent_by=by)


def _collect():
    said = []

    async def respond(text, keyboard=None):
        said.append(text)
    return said, respond


def test_a_late_automatic_learn_does_not_retry_a_failed_or_deleted_version():
    with tmpdir() as t:  # 入库 N failed and finished; the automatic call for the same version comes after
        env = _ticket_env(t, push_error=ga_kb().KbError("pushData inserted nothing"))
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        said, respond = _collect()
        asyncio.run(env.adapter._ga_ticket_learn(number, "小李", respond, retry=True))
        env.kb.push_error = None
        asyncio.run(env.adapter._ga_ticket_learn(number, "小李", respond, rev=1))
        assert env.kb.pushed == [] and "可以稍后再发" in said[-1]
        asyncio.run(env.adapter._ga_ticket_learn(number, "小李", respond, retry=True))  # a person may retry
        assert len(env.kb.pushed) == 1
    with tmpdir() as t:  # written, then deleted; the automatic call comes after
        env = _ticket_env(t)
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        said, respond = _collect()
        asyncio.run(env.adapter._ga_ticket_learn(number, "小李", respond, retry=True))
        asyncio.run(env.adapter._ga_unlearn(1, "小李"))
        asyncio.run(env.adapter._ga_ticket_learn(number, "小李", respond, rev=1))
        assert len(env.kb.pushed) == 1 and env.kb.deleted == ["10269"] and env.adapter._ga_learned.recent() == []


def test_a_newer_version_is_learned_by_its_own_call_and_sender():
    with tmpdir() as t:
        env = _ticket_env(t)
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        said_2, respond_2 = _collect()
        said_3, respond_3 = _collect()
        said_1, respond_1 = _collect()

        async def run():
            started, release = _hold_first_write(env)
            first = asyncio.create_task(env.adapter._ga_ticket_learn(number, "小李", respond_1, rev=1))
            await asyncio.wait_for(started.wait(), 1)
            env.adapter._ga_tickets.update(number, status="recalled")
            _sent(env, number, 2, "小王")
            await env.adapter._ga_ticket_learn(number, "小王", respond_2, rev=2)  # queued
            _sent(env, number, 3, "小赵")  # version 3 is out; its own call has not come yet
            release.set()
            await first
            assert env.adapter._ga_learned.recent() == []  # 2 is outdated, 3 is not learned as 小王's
            await env.adapter._ga_ticket_learn(number, "小赵", respond_3, rev=3)

        asyncio.run(asyncio.wait_for(run(), 5))
        [(learned, row)] = env.adapter._ga_learned.recent()
        assert row["by"] == "小赵" and env.adapter._ga_tickets.get(number)["learn_rev"] == 3
        assert any("已入库" in x for x in said_3) and not any("已入库" in x for x in said_2)


def ga_kb():
    import sys
    return sys.modules[ga.__name__.rsplit(".", 1)[0] + ".kb_retriever"]


def test_third_round_link_table():
    """The 25 inputs of the third acceptance round (12-17): True = needs a person first."""
    drafts = ("https://lmuai.ai。请访问docs.lmuai.com/guide",)  # glued on, ends in .com: a draft
    # glued on, but the host would end in .api / .2 / .https / .v1: no such site (seventh round)
    passes_now = ("https://api.lmuai.ai。API 地址见上。", "https://lmuai.ai。2. 登录",
                  "https://lmuai.ai。https://docs.lmuai.com", "https://api.lmuai.ai。API版本为v1.2。")
    offsite = ("https://api.lmuai.ai。外站.example/x", "https://api.lmuai.ai。com?lang=zh", "https://docs.lmuai.com。外站。example",
               "https://www.lmuai.ai。net:8443/help", "https://api.lmuai.ai。外站.example",
               "https://docs.lmuai.com．outside.example/path", "https://lmuai.ai.example/help")
    passes = ("请看https://api.lmuai.ai。然后重试。", "https://lmuai.ai", "请打开https://api.lmuai.ai/v1。", "https://docs.lmuai.com。", "https://api.lmuai.com:8443/v1。",
              "docs.lmuai.com。", "https://www.lmuai.ai/。", "https://www.lmuai.ai。", "www.lmuai.com。",
              "（https://docs.lmuai.com/guide?lang=zh#start）", "请访问WWW.LMUAI.COM，查看指南。",
              "https://docs.lmuai.com/guide.html。请看输入/输出示例。", "https://api.lmuai.com:443/v1?mode=chat。")
    for text in drafts + offsite:
        assert ga.has_offsite_link(text), text
    for text in passes + passes_now:
        assert not ga.has_offsite_link(text), text
