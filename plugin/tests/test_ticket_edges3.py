"""Ticket edge cases from the #86 fourth acceptance round (12-17): fakes only."""
import asyncio

from test_group_admin import _open_ticket, _quote, _ticket_env, _to_customers, ga, tmpdir
from test_ticket_edges import _hold_first_write
from test_ticket_edges2 import _collect, _sent


def test_link_allowlist_fourth_round():
    """Only a plain-ASCII official host (optional port) passes; user info, odd dots, non-ASCII
    labels or anything unreadable in the host goes to a person first."""
    offsite = ("https://demo@lmuai.ai。outside.example/x", "https://demo@docs.lmuai.com。outside.example/x",
               "https://文档.lmuai.ai。outside.example/x", "https://demo@lmuai.ai｡outside.example/x",
               "https://lmuai.ai%2eevil.example/x", "https://lmuai.ai:@evil.example/x", "http://lmuai.ai.evil.example",
               "请看 evil.com 的说明", "https://xn--lmuai-abc.ai/x")
    passes = ("https://docs.lmuai.com．", "https://docs.lmuai.com｡", "https://docs.lmuai.com． 然后", "https://docs.lmuai.com。；然后",
              "https://docs.lmuai.com/manual/guide.html。请看这里", "https://docs.lmuai.com/guide.en.html。继续",
              "https://docs.lmuai.com。】", "https://docs.lmuai.com。！", "https://docs.lmuai.com。？",
              "https://docs.lmuai.com/path/file_name.html。更多", "请访问 www.lmuai.com，查看指南", "看 docs.lmuai.com/a_b.html")
    for text in offsite:
        assert ga.has_offsite_link(text) and "不是官方网址的链接" in ga.sensitive_reasons(text), text
    for text in passes:
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), text  # through NFKC, as in the ticket flow


def test_an_offsite_link_in_the_rewrite_waits_for_a_person():
    for link in ("https://demo@lmuai.ai。outside.example/x", "https://文档.lmuai.ai。outside.example/x"):
        with tmpdir() as t:
            env = _ticket_env(t, rewrite={"reply": f"参考 {link}"})
            number, ticket = _open_ticket(env)
            _quote(env, "请提供参考链接", ticket)
            assert env.adapter._ga_tickets.get(number)["status"] == "drafted" and _to_customers(env) == [], link


def test_a_queued_newer_version_survives_an_error_in_the_older_write():
    with tmpdir() as t:
        env = _ticket_env(t)
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        said, respond = _collect()

        async def run():
            started, release = _hold_first_write(env)
            first = asyncio.create_task(env.adapter._ga_ticket_learn(number, "小李", respond, rev=1))
            await asyncio.wait_for(started.wait(), 1)
            _sent(env, number, 2, "小王")
            await env.adapter._ga_ticket_learn(number, "小王", respond, rev=2)  # queued behind version 1
            first.cancel()  # the older write dies (cancelled, or an unexpected error)
            try:
                await first
            except asyncio.CancelledError:
                pass
            release.set()
            for _ in range(200):
                if env.adapter._ga_learned.recent():
                    break
                await asyncio.sleep(0)

        asyncio.run(asyncio.wait_for(run(), 5))
        [(_, row)] = env.adapter._ga_learned.recent()
        assert row["by"] == "小王" and env.adapter._ga_tickets.get(number)["learn_rev"] == 2
