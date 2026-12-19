"""Ticket edge cases from the #86 fourth acceptance round (12-17): fakes only."""
import asyncio

from test_group_admin import ADMIN, TEAM_A, _click_coro, _open_ticket, _quote, _ticket_env, _to_customers, ga, tmpdir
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


def test_a_newer_version_survives_an_error_in_the_older_write():
    with tmpdir() as t:
        env = _ticket_env(t)
        number, _ = _open_ticket(env)
        _sent(env, number, 1, "小李")
        said, respond = _collect()

        async def run():
            started, release = _hold_first_write(env)
            await env.adapter._ga_candidate_create(number, 1, "小李", respond)
            first = asyncio.create_task(_click_coro(env, "kc:ok:1:1:1"))
            await asyncio.wait_for(started.wait(), 1)
            _sent(env, number, 2, "小王")
            await env.adapter._ga_candidate_create(number, 2, "小王", respond)
            first.cancel()  # the older write dies (cancelled, or an unexpected error)
            try:
                await first
            except asyncio.CancelledError:
                pass
            release.set()
            assert env.kb.attempts == 0
            env.adapter._ga_remember_name(ADMIN, TEAM_A, "小王")
            await _click_coro(env, "kc:ok:2:1:2")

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
        env.kb.rows["10269"] = ("q", "a", "s")
        removed, said = asyncio.run(env.adapter._ga_undo_write(number, 1, "10269", None, "a"))
        assert removed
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
                 "请看https://api.lmuai.ai。然后重试。"):
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), repr(text)


# Seventh round (12-17): text glued on after an official host, read the way a browser does.
P = "https://docs.lmuai.com"
GLUED_OUTSIDE = (
    "https://lmuai.ai。中国", P + "。中国", P + "。公司?go=1", P + "．网络#top", P + "｡香港", P + "。中国。",
    "https://api.lmuai.ai。中国#start", "https://lmuai.com。台灣",
    P + "，测试.com", P + "；测试.net/help", P + "！测试.org", P + "、测试.cn", P + "）测试.com/a",
    P + "。外站，测试.com", P + "。外站；测试.net", P + "。外站！测试.cn", P + "。外站（测试）.com",
    "https://lmuai.ai。示例，中文.de/help",
    P + "\n\n.com", P + "\n\n.x.de/help", P + "\n\n.outside.example", "https://lmuai.ai\n\n.net", P + "\r\n\t.com",
    "https://lmuai.ai+test.de", "https://lmuai.ai(test).app", "outside.app", "outside.de/help", "测试.com", "x.中国",
    "support@mail.lmuai.ai。中国", "support@mail.lmuai.ai\n.com",
    P + "\U0001f98a.com/guide", P + "☁.net/login", "outside。com", "outside．com",
)
GLUED_FINE = (
    "官网是 https://lmuai.com。API 文档在左侧。", "请看 https://docs.lmuai.com。输入/输出示例在第二节。",
    "官网 https://lmuai.ai\n文档：https://docs.lmuai.com", "官网 https://lmuai.ai\nhttps://docs.lmuai.com 是帮助中心。",
    "请打开 https://docs.lmuai.com。2. 点击右上角的登录。", P + "\ncn", "请把截图发到 support@mail.lmuai.ai。谢谢",
    "改 ~/.codex/config.toml、auth.json 和 .env", "Node.js 版本要 18 以上", "重启电脑。中国大陆用户请先开代理。", "请先退出。App 重新打开后再试。", "https://lmuai.com。東京",  # .東京 is not a top-level domain
)
# Fine to a reader but on a real top-level domain (.app .dev .md) or an address: a draft, accepted.
GLUED_DRAFT = ("双击 Claude.app 打开客户端。", "请重新加载 .env.dev 文件。", "请填写自己的邮箱，例如 user@example.com。",
               "看 CLAUDE.md")


def test_seventh_round_glued_text():
    for text in GLUED_OUTSIDE + GLUED_DRAFT:
        assert "不是官方网址的链接" in ga.sensitive_reasons(text), repr(text)
    for text in GLUED_FINE:
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), repr(text)


def test_link_parts_without_a_domain_still_need_a_look():
    """Each of these is caught only by the //, :/, \\\\, @ or %xx sign (the seventh round's mutation
    test removed that sign and nothing failed)."""
    for text in ("//intranet/help", "user@intranet", "outside%2ehost", "\\\\server\\share", "abc:/intranet"):
        assert "不是官方网址的链接" in ga.sensitive_reasons(text), repr(text)


def test_top_level_domains_come_from_the_iana_list():
    assert {"com", "cn", "app", "de", "中国", "xn--fiqs8s", "example"} <= ga.TLDS
    assert not {"json", "toml", "env", "js", "api", "txt"} & ga.TLDS


# Eighth round (12-17): line breaks inside an address (browsers drop them), and text glued on
# in front of a bare official host. Left on purpose (no chat client makes these a link, and
# catching them would flag ordinary Chinese sentences): a Chinese word, 。 and a top-level domain
# with no ASCII before it ("资料。中国"), a Chinese word right before a bare official host
# ("请访问lmuai.ai"), and IPs written as one number or in hex without http(s)://.
EIGHTH_OUTSIDE = (
    P + "\npany/start", P + "\nmunity", "https://lmuai.ai\nrforce/help", "https://lmuai.ai\nrtel", P + "\nm\nbank",
    "support@mail.lmuai.ai\nrforce/contact", "support@mail.lmuai.ai\ng", "demo.ap\np/faq", "tool\n.dev/faq",
    "outside.\ncn", "élmuai.com", "\U0001f642lmuai.ai/help", "docs.lmuai.com\npany", "xdocs-lmuai.com",
    P + ".\U000e0100com/path", P + ".中\U000e0100国",
)


def test_eighth_round_line_breaks_and_glued_prefixes():
    for text in EIGHTH_OUTSIDE:
        assert "不是官方网址的链接" in ga.sensitive_reasons(text), repr(text)
    for text in ("请访问 lmuai.ai 查看", "请访问lmuai.ai", "文档在docs.lmuai.com/guide", "官网：lmuai.com，文档：docs.lmuai.com", "（lmuai.ai）", "请看https://lmuai.ai",
                 "https://lmuai.ai\n然后重试", "https://lmuai.com\n\n中国用户请先开代理"):
        assert "不是官方网址的链接" not in ga.sensitive_reasons(text), repr(text)
