"""#89. Fake QQ events, model responses and LMU writes only."""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from test_group_admin import (
    ADMIN, FAIL_NONRETRYABLE, GROUP, KEY, LEARNED_QA, MEMBER, OWNER, TEAM_B,
    _admin_click, _admin_say, _answer, _click, _datas, _open_ticket, _quote, _ticket_env, ga, gaa, kb,
)

qd = gaa.qd
DUE = 1797818400  # 2026-12-21 10:00 in Beijing
MIDNIGHT = DUE - 36000
OK, NO = "kc:ok:1:q1:1", "kc:no:1:q1:1"


def setup_env(path, *, rules=ga.QuestionDigestRules(min_count=1), **kw):
    env = _ticket_env(path, **kw)
    cfg = replace(env.adapter._ga_config(), question_digest=rules, order_prefix="xyz_")
    env.adapter._ga_config = lambda: cfg
    env.adapter._ga_llm_text = AsyncMock(return_value=groups(("测试报错", [1])))
    return env


def groups(*pairs):
    return json.dumps({"topics": [{"title": title, "ids": ids, "count": 999, "refused": 999} for title, ids in pairs]})


def question(at, q="测试报错", **kw):
    return dict(dict(at=at, q=q, asker="fake", kb=False, refused=False, human=False, resolved=False), **kw)


def seed(env, title="测试报错"):
    a = env.adapter
    group = qd.classify(groups((title, [1])), [question(0, "样例")], "")
    return a._ga_topics.select(group, "2026-12-14", time.time(), a._ga_config().question_digest)[0]


def say(env, text):
    _admin_say(env, text, role="admin")
    return env.group_sends[-1][1]


def tick(a, now=DUE):
    asyncio.run(a._ga_question_digest_tick(now))


def test_config(tmp_path, caplog):
    assert ga.parse_config({}).question_digest is None
    assert ga.parse_question_digest({"enabled": False}) is None
    assert ga.parse_question_digest({"enabled": True}) == ga.QuestionDigestRules(30, 3, 10)
    cfg = ga.parse_question_digest(dict(enabled=True, keep_days=92, min_count=0, max_topics=24))
    assert cfg == ga.QuestionDigestRules(90, 1, 20)
    assert caplog.text.count("out of range") == 3
    assert ga.parse_question_digest(dict(enabled=True, keep_days=0, min_count=60, max_topics=-1)) == ga.QuestionDigestRules(1, 50, 1)
    path = tmp_path / "config.yaml"
    with caplog.at_level(logging.INFO):
        for enabled in (True, False):
            path.write_text(json.dumps({"question_digest": {"enabled": enabled}}))
            ga.ConfigFile(path).get()
    assert "question_digest=on" in caplog.text and "question_digest=off" in caplog.text


def test_final_questions_masks_and_exclusions(tmp_path, caplog):
    env = setup_env(tmp_path)
    caplog.set_level(logging.INFO)
    log = env.adapter._ga_question_log
    secrets = [KEY, "xyz_20261201aB3kX9mQ", "13800000000", "fake@demo.invalid", "123456789123",
               "WX:fake_user", "?token=private"]
    raw = " ".join(secrets) + " support@mail.lmuai.ai 2026-12-18 " + "字" * 320
    wrapped = ga.CONTEXT_HEADER + "闲聊" + ga.QUESTION_HEADER + raw + "\n\n<kb_context>资料</kb_context>"
    qa = _answer(env, wrapped, ga.REFUSAL_PREFIX + "，答案原文")
    _answer(env, "私聊问题", "答案原文", chat_type="dm")
    _answer(env, " /命令", "答案原文")
    _answer(env, "群主的问题", "答案原文", user=OWNER)
    _answer(env, "失败", FAIL_NONRETRYABLE)
    _answer(env, "临时", "答案原文", ephemeral=True)
    _answer(env, "  ", "答案原文")
    assert log.path.stat().st_mode & 0o777 == 0o600
    content = log.path.read_text()
    assert all(s not in content for s in secrets + ["闲聊", "资料", MEMBER, GROUP, "答案原文"])
    assert "私聊问题" not in caplog.text and "答案原文" not in caplog.text
    group, dm = list(log.rows())
    assert group["chat"] == "group" and group["group"] == GROUP[:8] and group["qa_id"] == qa
    assert group["asker"] == hashlib.sha256(MEMBER.encode()).hexdigest()[:12]
    assert group["refused"] and group["kb"] and not group["resolved"] and not group["human"]
    assert len(group["q"]) == 300 and "（订单号）" in group["q"] and "（已打码）" in group["q"]
    assert "support@mail.lmuai.ai" in group["q"] and "2026-12-18" in group["q"] and "private" not in group["q"]
    assert dm["chat"] == "c2c" and dm["group"] == "" and len(dm["qa_id"]) == 8 and not dm["kb"] and not dm["refused"]


def test_off_and_logging_failure(tmp_path, caplog):
    env = setup_env(tmp_path, rules=None)
    a = env.adapter
    _answer(env, "问题", "答案")
    tick(a)
    assert "没打开" in say(env, "高频问题")
    assert not a._ga_question_log.path.exists() and not a._ga_question_digest.path.exists()
    cfg = replace(a._ga_config(), question_digest=ga.QuestionDigestRules())
    a._ga_config = lambda: cfg
    assert "没有问题记录" in say(env, "高频问题")
    a._ga_question_log.path.mkdir()
    _answer(env, "问题", "最终回复")
    assert env.group_sends[-1][1] == "最终回复" and "append failed" in caplog.text


def test_feedback_retention_and_counts(tmp_path):
    env = setup_env(tmp_path)
    log = env.adapter._ga_question_log
    log.rewrite([question(time.time() - 31 * qd.DAY)])
    for kind in ("ok", "human"):
        qa = _answer(env, "测试报错", "回答")
        _click(env, f"qa:{kind}:{qa}", operator=MEMBER, scene_code=1)
    rows = list(log.rows())
    assert len(rows) == 2 and rows[0]["resolved"] and rows[1]["human"]
    [stats] = qd.classify(groups(("测试", [1, 1, 2, 3, -1, True, "1"]), ("别的", [1])), rows, "")
    assert stats == dict(title="测试", samples=["测试报错"], count=2, people=1, refused=0, human=1, resolved=1, kb_miss=2)


def test_selection_sort_cutoff_dedup_and_limit(tmp_path):
    rows = [question(i, f"样例{i}", asker=str(i % 2), kb=True) for i in range(1, 18)]
    for i in (1, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12):
        rows[i-1]["kb"] = False
    rows[3]["refused"] = True
    rows[4]["human"] = True
    rows[12]["refused"] = True
    rows[14]["human"] = True
    raw = groups(("Ａ 题？", [1, 2]), ("B", [4, 5]), ("已处理", [6, 7]), ("跳过", [8, 9]),
                 ("半数", [10, 14]), ("单条", [11]), ("再一条", [12]), ("无命中", [3, 16]),
                 ("C 13800000000", [13, 15, 17, 999, 4]))
    stats = qd.classify(raw, rows, "")
    store = qd.TopicStore(tmp_path / qd.TOPICS)
    rules = ga.QuestionDigestRules(min_count=2, max_topics=3)
    store.select([t for t in stats if t["title"] in ("已处理", "跳过")], "old", 1, rules)
    store.update(1, state="answered", title="已，处 理")
    store.update(2, state="skipped", title="跳过！")
    ids = store.select(stats, "week", 2, rules)
    assert ids == [3, 4, 5]
    assert [store.get(n)["title"] for n in ids] == ["C （已打码）", "B", "A 题？"]
    assert store.get(3)["people"] == 1 and store.get(3)["count"] == 3
    assert store.get(3)["human"] == store.get(3)["refused"] == 1
    more = store.select(stats, "week", 3, replace(rules, max_topics=10))
    assert more == [3, 4, 5, 6] and store.get(6)["title"] == "半数"
    store.update(4, state="answering")
    store.prune(61 * qd.DAY, 30)
    assert store.numbers() == [3, 4, 5, 6]
    assert store.select(stats[:1], "later", 62 * qd.DAY, rules) == [7]


def test_monday_midnight_window_once_and_300_limit(tmp_path):
    env = setup_env(tmp_path)
    a = env.adapter
    start = MIDNIGHT - 7 * qd.DAY
    a._ga_question_log.rewrite([question(start - 1, "之前"), question(start, "开头"),
                                question(MIDNIGHT - 1, "最后"), question(MIDNIGHT, "之后")])
    tick(a, DUE - 1)
    a._ga_llm_text.assert_not_called()
    tick(a)
    tick(a, DUE + 60)
    a._ga_llm_text.assert_awaited_once()
    task, messages = a._ga_llm_text.call_args.args
    assert task == "qq_question_digest" and messages[1]["content"] == "1. 开头\n2. 最后"
    [(dest, report, _)] = env.group_sends
    assert dest == ADMIN and "1. 测试报错" in report and "上周" in report
    assert a._ga_question_digest.last() == "2026-12-21"
    assert a._ga_topics.get(1)["week"] == "2026-12-14"
    a._ga_question_log.rewrite(question(i) for i in range(310))
    recent = a._ga_question_log.recent(0, 310)
    assert len(recent) == 300 and recent[0]["at"] == 10


def test_no_match_and_retry_model_or_notify(tmp_path):
    env = setup_env(tmp_path)
    a = env.adapter
    a._ga_question_log.rewrite([question(MIDNIGHT - 60, kb=True)])
    tick(a)
    assert not env.group_sends and a._ga_question_digest.last() == "2026-12-21"
    next_week = DUE + 7 * qd.DAY
    a._ga_question_log.rewrite([question(DUE)])
    a._ga_llm_text = AsyncMock(side_effect=[TimeoutError(), "not JSON", '{"topics":{}}'])
    for seconds in (0, 1799, 1800, 3599, 3600, 7200):
        tick(a, next_week + seconds)
    assert a._ga_llm_text.await_count == 3 and not a._ga_question_digest.last()
    assert not env.group_sends
    due = next_week + 7 * qd.DAY
    a._ga_question_log.rewrite([question(next_week)])
    a._ga_llm_text = AsyncMock(return_value=groups(("题", [1])))
    a._ga_notify = AsyncMock(side_effect=[False, True])
    tick(a, due)
    assert not a._ga_question_digest.last()
    tick(a, due + 60)
    assert a._ga_notify.await_count == 2 and a._ga_question_digest.last() == "2027-01-04"
    assert a._ga_topics.numbers() == [1] and a._ga_llm_text.await_count == 1


def test_commands_permissions_cache_and_reuse(tmp_path):
    env = setup_env(tmp_path)
    a = env.adapter
    a._ga_question_log.rewrite([question(time.time())])
    for command in ("高频问题", "补答 1 内容", "跳过 1"):
        _admin_say(env, command, member=TEAM_B, role="member")
        assert "只有负责人群的群主和管理员" in env.group_sends[-1][1]
    a._ga_llm_text.assert_not_called()
    first = say(env, "高频问题")
    assert "本周" in first and first == say(env, "高频问题")
    a._ga_llm_text.assert_awaited_once()
    week, now, text = a._ga_question_cache
    a._ga_question_cache = (week, now - 601, text)
    a._ga_llm_text.return_value = groups(("测试 报错！", [1]))
    assert "1. " in say(env, "高频问题") and a._ga_topics.numbers() == [1]
    assert a._ga_llm_text.await_count == 2
    assert "已跳过" in say(env, "跳过 1")
    assert "已跳过" in say(env, "补答 1 内容") and not env.distilled


def test_preview_permissions_write_once_unlearn(tmp_path):
    env = setup_env(tmp_path)
    seed(env)
    a = env.adapter
    assert "📚 待确认入库 · 补答 1" in say(env, "补答 1 内容")
    assert env.distilled[0]["question"] == "测试报错\n样例" and env.distilled[0]["draft"] == "内容"
    assert _datas(env.group_keyboards[-1]) == [OK, NO]
    assert "正在等确认入库" in say(env, "补答 1 新内容")
    _admin_click(env, OK, operator=TEAM_B)
    _click(env, OK)
    _admin_click(env, "kc:ok:1:1:1")
    _admin_click(env, "kc:ok:1:q1:2")
    assert a._ga_candidates.for_ticket(1, 1) is None and not a._ga_candidates.withdraw_pending(1)
    assert env.kb.attempts == 0
    _admin_click(env, OK)
    _admin_click(env, OK)
    assert env.kb.attempts == 1 and env.kb.pushed[0][2] == "qq-bot补答 1"
    assert a._ga_topics.get(1)["state"] == "answered"
    assert all("已经补答过了（知识 1）" in say(env, cmd) for cmd in ("补答 1 内容", "跳过 1"))
    learned = a._ga_learned.get(1)
    assert learned["ticket"] == 0 and learned["topic"] == 1
    assert learned["question"] in say(env, "已学知识")
    assert learned["question"] in ga.format_weekly_digest(a._ga_learned.since(0))
    assert kb.LEARNED_PRIORITY_LINE in kb.format_kb_context([dict(learned, source="qq-bot补答 1")])
    say(env, "删知识 1")
    assert env.kb.deleted == ["10269"] and a._ga_learned.get(1) is None


def test_old_ticket_and_topic_isolation(tmp_path):
    env = setup_env(tmp_path)
    seed(env)
    _, ticket = _open_ticket(env)
    _quote(env, "给他通用答案", ticket)
    store = env.adapter._ga_candidates
    store.get(1).pop("origin")
    store._save()
    assert ga.CandidateStore(store.path).for_ticket(1, 1) == 1
    _admin_click(env, OK)
    assert not env.kb.attempts
    say(env, "补答 1 新答复")
    say(env, "入库 1")
    assert _datas(env.group_keyboards[-1])[0] == "kc:ok:1:1:1"
    _admin_click(env, "kc:ok:1:1:1")
    assert env.kb.pushed[0][2] == "qq-bot工单 1" and store.get(2)["state"] == "pending"
    assert env.adapter._ga_topics.get(1)["state"] == "answering"


def test_reject_expire_retry_and_skip(tmp_path):
    env = setup_env(tmp_path)
    seed(env)
    a = env.adapter
    topic = a._ga_topics.get(1)
    say(env, "补答 1 答案")
    _admin_click(env, NO)
    assert topic["state"] == "open"
    say(env, "补答 1 再答")
    a._ga_candidates.update(2, expires_at=time.time()-1)
    _admin_click(env, "kc:ok:2:q1:2")
    assert topic["state"] == "open"
    say(env, "补答 1 又答")
    assert topic["rev"] == 3
    _admin_click(env, OK)
    say(env, "跳过 1")
    _admin_click(env, "kc:ok:3:q1:3")
    assert topic["state"] == "skipped" and not env.kb.attempts


@pytest.mark.parametrize("distilled,expected", [
    ({"skip": "个案"}, "不适合"), (dict(LEARNED_QA, answer="13800000000"), "没法可靠脱敏"),
    (ValueError(), "没整理成")])
def test_not_safe_or_not_general(tmp_path, distilled, expected):
    env = setup_env(tmp_path, distilled=distilled)
    seed(env)
    env.kb.enabled = False
    assert ga.CANDIDATE_NO_KB in say(env, "补答 1 答案")
    assert env.adapter._ga_topics.get(1)["rev"] == 0
    env.kb.enabled = True
    assert expected in say(env, "补答 1 答案")
    assert env.adapter._ga_topics.get(1)["state"] == "open" and not env.adapter._ga_candidates.numbers()


def test_owner_dm_retry(tmp_path):
    env = setup_env(tmp_path, admin=False, push_error=RuntimeError())
    seed(env)
    env.c2c_message("补答 1 答案")
    assert "待确认入库" in env.c2c[-1][1] and env.c2c[-1][0] == OWNER
    _click(env, OK)
    assert env.adapter._ga_topics.get(1)["state"] == "answering" and not env.kb.pushed
    env.kb.push_error = None
    _click(env, OK)
    assert env.adapter._ga_topics.get(1)["state"] == "answered" and len(env.kb.pushed) == 1


def test_replacement_and_restore(tmp_path):
    env = setup_env(tmp_path)
    seed(env)
    old = dict(id="fake-row", question=LEARNED_QA["question"], answer="旧答案", source="测试文档")
    env.kb.find_same = AsyncMock(return_value=old)
    env.kb.get_row = AsyncMock(side_effect=[old, dict(old, answer=LEARNED_QA["answer"])])
    env.kb.update_row = AsyncMock()
    assert "修改知识库已有条目" in say(env, "补答 1 内容")
    env.kb.update_row.assert_not_called()
    say(env, "确认入库 1")
    assert env.kb.update_row.call_args.args[-1] == "qq-bot补答 1"
    assert "恢复成原来" in say(env, "删知识 1")
    assert env.kb.update_row.call_args.args[-2:] == ("旧答案", "测试文档")

def test_dismissal_outlives_trimmed_topic_without_keeping_samples(tmp_path):
    store = qd.TopicStore(tmp_path / qd.TOPICS)
    rules = ga.QuestionDigestRules(keep_days=90, min_count=1)
    stats = qd.classify(groups(("隐藏题", [1])), [question(0)], "")
    assert store.select(stats, "old", 1, rules) == [1]
    store.update(1, state="skipped", closed_at=2)
    store.prune(61 * qd.DAY, 90)
    reloaded = qd.TopicStore(store.path)
    assert not reloaded.numbers() and "隐藏题" not in store.path.read_text()
    assert not reloaded.select(stats, "later", 70 * qd.DAY, rules)
    assert reloaded.select(stats, "latest", 91 * qd.DAY, rules) == [2]

def test_pending_restart_and_unknown_write_do_not_reopen(tmp_path):
    env = setup_env(tmp_path)
    seed(env)
    say(env, "补答 1 内容")
    restarted = env.make_adapter()
    assert restarted._ga_topics.get(1)["state"] == "answering"
    restarted._ga_candidates.update(1, state="writing")
    again = env.make_adapter()
    assert again._ga_topics.get(1)["unverified"]
    assert again._ga_candidates.get(1)["state"] == "unverified"
    assert "None" not in ga.format_candidate_already(1, again._ga_candidates.get(1))


def test_expiry_without_click_and_failed_write_unknown(tmp_path):
    env = setup_env(tmp_path, push_error=kb.KbWriteUnknown())
    seed(env)
    a = env.adapter
    say(env, "补答 1 内容")
    a._ga_candidates.update(1, expires_at=time.time() - 1)
    tick(a, time.time())
    assert a._ga_topics.get(1)["state"] == "open"
    say(env, "补答 1 内容")
    _admin_click(env, "kc:ok:2:q1:2")
    assert "待核对" in say(env, "补答 1 内容")
    _admin_click(env, "kc:ok:2:q1:2")
    assert env.kb.attempts == 1 and a._ga_learned.get(1)["topic"] == 1


def test_manual_and_weekly_reuse_one_topic(tmp_path, monkeypatch):
    env = setup_env(tmp_path, admin=False)
    a = env.adapter
    a._ga_question_log.rewrite([question(MIDNIGHT - 100)])
    monkeypatch.setattr(gaa.time, "time", lambda: MIDNIGHT - 60)
    env.c2c_message("高频问题")
    assert "本周" in env.c2c[-1][1]
    tick(a)
    assert "上周" in env.c2c[-1][1] and env.c2c[-1][0] == OWNER
    assert a._ga_topics.numbers() == [1]


def test_topic_command_accepts_a_colon_or_comma():
    assert qd.command("补答 12：让他换国际站") == ("补答", 12, "让他换国际站")
    assert qd.command("补答12，让他换国际站") == ("补答", 12, "让他换国际站")
    assert qd.command("补答 12 让他换国际站") == ("补答", 12, "让他换国际站")
    assert qd.command("跳过 12") == ("跳过", 12, "")
    assert qd.command("跳过 12 好的") is None and qd.command("补答") is None


def test_validity_checks_the_origin_not_just_the_number(tmp_path):
    env = setup_env(tmp_path)
    a = env.adapter
    n = seed(env)
    a._ga_topics.update(n, state="answering", rev=1)
    assert a._ga_candidate_valid("topic", n, 1)
    assert not a._ga_candidate_valid("ticket", n, 1)  # no ticket n was sent, even though topic n is eligible
    assert not a._ga_candidate_valid("other", n, 1)
