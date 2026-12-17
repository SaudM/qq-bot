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


B_INPUTS = (  # fifth round (12-17): every one goes to outside.example (WHATWG URL), or to an IP
    "https://docs.lmuai.com,@outside.example/help", "https://docs.lmuai.com;@outside.example/help",
    "https://docs.lmuai.com!@outside.example/help", "https://docs.lmuai.com(@outside.example/help",
    "https://docs.lmuai.com)@outside.example/help", "https://docs.lmuai.com'@outside.example/help",
    "https://docs.lmuai.com，@outside.example/help", "https://docs.lmuai.com；@outside.example/help",
    "https://docs.lmuai.com！@outside.example/help", "https://docs.lmuai.com、@outside.example/help",
    "https://docs.lmuai.com：@outside.example/help", "https://docs.lmuai.com\t@outside.example/help",
    "https://docs.lmuai.com\n@outside.example/help", "https://docs.lmuai.com\r@outside.example/help",
    "https://docs.lmuai.com:443@outside.example/help", "https://docs.lmuai.com%2C@outside.example/help",
    "https://docs.lmuai.com@outside.example/help", "https://docs.lmuai.com。other.example/help",
    "https://192.0.2.1/help", "https://3221225985/help", "https://[2001:db8::1]/help",
    # and a few more of the same kind
    "https://docs.lmuai.com，x.outside.example/help", "https://docs.lmuai.com\t.outside.example/",
    "https://lmuai.ai.outside.example", "看 docs.lmuai.com,@outside.example",
)


def test_fifth_round_links_all_wait_for_a_person():
    for text in B_INPUTS:
        assert "不是官方网址的链接" in ga.sensitive_reasons(text), repr(text)


def test_fifth_round_ordinary_replies_still_go_out():
    for text in ("请打开 https://docs.lmuai.com，然后点登录", "请打开 https://docs.lmuai.com：选择快速开始。",
                 "官网 https://api.lmuai.ai\n下一行说明", "退款请用注册邮箱发到 support@mail.lmuai.ai 并附订单号",
                 "https://docs.lmuai.com/guide.html。请看说明", "请访问WWW.LMUAI.COM，查看指南。",
                 "https://api.lmuai.com:443/v1?mode=chat。", "（https://docs.lmuai.com/guide?lang=zh#start）"):
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), repr(text)


def test_a_failing_save_still_takes_the_recalled_row_out():
    with tmpdir() as t:
        env = _ticket_env(t)
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        update = env.adapter._ga_tickets.update

        def flaky(n, **fields):
            if fields.get("learn_status") == "undone":
                raise OSError("disk full")
            return update(n, **fields)

        env.adapter._ga_tickets.update = flaky
        said = asyncio.run(env.adapter._ga_undo_write(number, "10269", False))
        assert env.kb.deleted == ["10269"] and "删掉了" in said


C_INPUTS = (  # sixth round (12-17): browsers go to an outside host for every one of these
    "{P}\tuser@outside.example", "{P}\nx.outside.example", "{P}\r:443@outside.example", "{P}\t%2eoutside%2eexample",
    "{P}\t\u200b.outside.example", "{P}\r\nx@outside.example", "{P}\tname@example.com/guide",
    "{P}.\u200bexample", "{P}.\u00adexample", "{P}。\ufe0fexample", "{P}.\u2060example",
    "https://lmuai.a\u0131/x", "https://LMUAI.A\u0130/x",
    "{P}%2eoutside%2eexample", "{P}%2Eexample", "{P}%E3%80%82example", "{P}%EF%BC%8Eexample", "{P}.%65xample",
    "{P}.%E4%B8%AD%E5%9B%BD", "{P}，x.%65xample", "{P}，x.\u200bexample", "{P}%2Eoutside%2Eexample:8443/help",
    "{P}%2eexample%2ecom/guide",
    "https:\\\\outside.example/path", "https:/outside.example/path", "https:outside.example/path",
    "https:/\\outside.example/path", "https:\t//outside.example/path", "//outside.example/path",
    "//docs.lmuai.com@outside.example/", "https://lmuai.ai。外站.中国", "https://lmuai.coma.example",
)


def test_sixth_round_links_all_wait_for_a_person():
    for text in C_INPUTS:
        text = text.replace("{P}", "https://docs.lmuai.com")
        assert "不是官方网址的链接" in ga.sensitive_reasons(text), repr(text)


def test_ordinary_replies_with_official_links_go_out():
    for text in ("请打开 https://docs.lmuai.com，然后点登录", "请复制 **https://docs.lmuai.com** 再打开。",
                 "请打开 [https://docs.lmuai.com] 查看。", "看 [常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)。",
                 "地址：https://api.lmuai.ai，记得带 /v1", "Base URL 填 `https://api.lmuai.ai/v1`。",
                 "退款请用注册邮箱发到 support@mail.lmuai.ai 并附订单号", "改 ~/.codex/config.toml 和 settings.json",
                 "国内站 https://api.lmuai.com/v1?mode=chat#top。", "官网 https://lmuai.ai 和 https://docs.lmuai.com/a_b.html",
                 "在 Finder 里打开 Claude.app", "请看https://api.lmuai.ai。然后重试。"):
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), repr(text)
