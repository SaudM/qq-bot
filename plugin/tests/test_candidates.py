"""Issue #98. All QQ, model and LMU interactions use local fakes."""
import asyncio
from dataclasses import replace
import json
import logging
import time

import pytest

from test_group_admin import (
    ADMIN, GROUP, KEY, LEARNED_QA, MEMBER, OTHER_GROUP, TEAM_A, TEAM_B, TEAM_C,
    _admin_click, _admin_say, _admin_texts, _answer, _click, _click_coro, _click_payload,
    _confirm, _datas, _open_ticket, _quote, _quote_coro, _said, _ticket_env, _to_customers, ga, kb,
)
from test_ticket_edges import _hold_first_write


OK, NO = "kc:ok:1:1:1", "kc:no:1:1:1"


def preview(tmp_path, **kwargs):
    env = _ticket_env(tmp_path, **kwargs)
    number, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    assert number == 1 and env.kb.attempts == 0
    return env


def test_preview_exact_content_buttons_and_confirmation(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    order = "sub2_20261201aB3kX9mQ"
    qa = ga.parse_distilled(json.dumps({"question": f"怎么处理订单 {order}？", "answer": f"检查 {KEY}",
                                        "scope": f"国际站 {order} {KEY}"}), "sub2_")
    env = preview(tmp_path, distilled=qa, roles={TEAM_B: "owner"})
    store = env.adapter._ga_candidates
    row = store.get(1)
    assert store.path.name == "qq_learn_candidates.json" and store.path.stat().st_mode & 0o777 == 0o600
    assert row["message_id"] == f"sent-{len(env.group_sends)}"
    assert row["state"] == "pending" and row["expires_at"] - row["created_at"] == 86400
    assert row["session"] == f"admin_group:{ADMIN}" and row["by"] == "小李"
    assert env.adapter._ga_learned.since(0) == [] and env.adapter._ga_learned.recent() == []
    group, text, ref = env.group_sends[-1]
    assert group == ADMIN and not ref and not env.c2c
    assert "📚 待确认入库 · 工单 1 · 第 1 版（尚未写入）" in text
    assert "问：怎么处理订单 （订单号）？\n答：检查 sk-***\n适用范围：国际站 （订单号） sk-***" in text
    assert order not in text and KEY not in text and text.count("适用范围：") == 1
    keyboard = env.group_keyboards[-1]
    [buttons] = keyboard["content"]["rows"]
    assert _datas(keyboard) == [OK, NO]
    assert [b["render_data"]["label"] for b in buttons["buttons"]] == ["✅ 确认入库", "❌ 不入库"]
    assert all(b["action"]["permission"] == {"type": 2} and b["action"]["click_limit"] == 1
               for b in buttons["buttons"])
    env.adapter._ga_remember_name(ADMIN, TEAM_B, "小王")
    _confirm(env, operator=TEAM_B)
    assert env.kb.pushed == [(qa["question"], qa["answer"] + "\n适用范围：" + qa["scope"], "qq-bot工单 1")]
    assert row["state"] == "written" and row["learned"] == 1 and row["row_id"] == "10269"
    assert row["decided_at"] and row["decided_by"] == env.adapter._ga_learned.get(1)["by"] == "小王"
    assert len(_to_customers(env)) == 1 and "入库" not in _to_customers(env)[0][1]
    assert "Candidate 1 created for ticket 1 rev 1" in caplog.text and "Candidate 1 confirmed by" in caplog.text
    assert all(token not in caplog.text for token in (KEY, order, "怎么处理订单", "国际站", TEAM_B))


def test_no_candidate_for_resolved_customer_or_unconfigured_kb(tmp_path):
    env = _ticket_env(tmp_path)
    qa = _answer(env, "怎么开通？", "先注册。")
    _click(env, f"qa:ok:{qa}", operator=MEMBER, scene_code=1)
    assert not env.distilled and not env.adapter._ga_candidates.numbers() and env.kb.attempts == 0
    env.kb.enabled = False
    number, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    _admin_say(env, f"入库 {number}", role="admin")
    assert not env.distilled and not env.adapter._ga_candidates.numbers() and env.kb.attempts == 0
    assert _said(env, "没有配置知识库")
    assert not any(d.startswith("kc:") for k in env.group_keyboards for d in _datas(k))
    env.kb.enabled = True
    _admin_say(env, f"入库 {number}", role="admin")
    assert env.kb.attempts == 0 and _datas(env.group_keyboards[-1]) == [OK, NO]


def test_draft_send_needs_an_independent_confirmation(tmp_path):
    env = _ticket_env(tmp_path, rewrite={"reply": "请查看 https://outside.example/ 的说明。"})
    _, ticket = _open_ticket(env)
    _quote(env, "看说明", ticket)
    assert not env.distilled and not _to_customers(env)
    _admin_click(env, "tk:send:1:1")
    assert len(_to_customers(env)) == 1 and env.kb.attempts == 0
    _confirm(env)
    assert env.kb.attempts == 1


def test_decisions_require_role_session_and_exact_version(tmp_path):
    env = preview(tmp_path, roles={TEAM_B: "member"})
    _admin_click(env, OK, operator=TEAM_B)
    _admin_click(env, NO, operator=TEAM_C)
    assert _said(env, "普通成员") and _said(env, "按钮里没有你在负责人群的身份")
    _admin_say(env, "入库 1", member=TEAM_B, role="member")
    assert "只有负责人群的群主和管理员" in env.group_sends[-1][1]
    _admin_click(env, OK, group=GROUP)
    assert env.acks[-1][1] == 4
    _click(env, OK)
    assert _said(env, ga.CANDIDATE_WRONG_SESSION)
    for data in ("kc:ok:1:2:1", "kc:ok:1:1:2", "kc:ok:2:1:1", "kc:ok:1:1", "kc:edit:1:1:1"):
        _admin_click(env, data)
    cfg = replace(env.adapter._ga_config(), admin_group=OTHER_GROUP)
    env.adapter._ga_config = lambda: cfg
    _admin_click(env, OK)
    assert env.acks[-1][1] == 4
    env.adapter._ga_remember_role(OTHER_GROUP, TEAM_A, {"member_role": "admin"})
    _admin_click(env, OK, group=OTHER_GROUP)
    assert ga.CANDIDATE_WRONG_SESSION in _admin_texts(env)[-1]
    assert env.adapter._ga_candidates.get(1)["state"] == "pending" and env.kb.attempts == 0


@pytest.mark.parametrize("state", ["rejected", "expired", "withdrawn"])
def test_closed_candidate_cannot_be_reopened(tmp_path, state):
    env = preview(tmp_path)
    store = env.adapter._ga_candidates
    if state == "rejected":
        _admin_click(env, NO)
        assert _said(env, "已经发给客户的回复不受影响") and store.get(1)["decided_at"]
    elif state == "expired":
        store.update(1, expires_at=time.time() - 1)
        _admin_click(env, OK)
        assert _said(env, "已超过 24 小时")
    else:
        _admin_click(env, "tk:recall:1:1")
        assert _said(env, "待确认入库的候选已作废")
    _admin_say(env, "入库 1", role="admin")
    assert "改稿重发" in env.group_sends[-1][1]
    _admin_click(env, OK)
    assert store.get(1)["state"] == state and len(env.distilled) == 1
    assert env.kb.attempts == 0 and env.kb.deleted == []
    if state == "withdrawn":
        _admin_say(env, "回复 1 看接入说明", role="admin")
        assert _datas(env.group_keyboards[-1])[0] == "kc:ok:2:1:2"
        _admin_click(env, OK)
        assert env.kb.attempts == 0 and _said(env, ga.format_stale_button(1))
        _admin_click(env, "kc:ok:2:1:2")
        assert env.kb.attempts == 1


def test_preview_failure_no_fallback_and_reissue_same_candidate(tmp_path, caplog):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)
    send = env.adapter._send_group_text

    async def fail_card(group, text, **kwargs):
        if "待确认入库" in text:
            raise RuntimeError("fake private details")
        return await send(group, text, **kwargs)

    env.adapter._send_group_text = fail_card
    _quote(env, "用国际站", ticket)
    row = env.adapter._ga_candidates.get(1)
    assert row["state"] == "pending" and not row["message_id"] and not env.c2c
    assert not _said(env, "待确认入库") and env.kb.attempts == 0
    assert "Candidate 1 preview send failed" in caplog.text and "fake private details" not in caplog.text
    env.adapter._send_group_text = send
    ids = []
    for _ in range(2):
        msg = _admin_say(env, "入库 1", role="admin")
        assert env.group_sends[-1][2] == msg and _datas(env.group_keyboards[-1]) == [OK, NO]
        ids.append(row["message_id"])
    assert ids[0] != ids[1] and len(env.distilled) == 1 and env.kb.attempts == 0
    _admin_click(env, OK)
    _admin_click(env, OK)
    assert env.kb.attempts == 1


@pytest.mark.parametrize("first,second", [(OK, OK), (OK, NO), (NO, OK)])
def test_concurrent_decisions_and_qq_replay(tmp_path, first, second):
    env = preview(tmp_path, roles={TEAM_B: "admin"})
    payload = _click_payload(first, TEAM_A)

    async def run():
        started, release = _hold_first_write(env)
        a = asyncio.create_task(env.adapter._on_interaction(payload))
        if first == OK:
            await started.wait()
            saved = ga.CandidateStore(env.adapter._ga_candidates.path)
            assert saved.get(1)["state"] == "writing"
        b = asyncio.create_task(_click_coro(env, second, operator=TEAM_B))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(a, b)
        before = len(env.acks)
        await env.adapter._on_interaction(payload)
        assert len(env.acks) == before

    asyncio.run(asyncio.wait_for(run(), 3))
    assert env.kb.attempts == int(first == OK)
    assert env.adapter._ga_candidates.get(1)["state"] == ("written" if first == OK else "rejected")
    restarted = _ticket_env(tmp_path)
    restarted.adapter._kb = env.kb
    asyncio.run(restarted.adapter._on_interaction(payload))
    _admin_click(restarted, OK)
    assert env.kb.attempts == int(first == OK)


def test_interrupted_write_recovered_once_at_startup(tmp_path, caplog):
    env = preview(tmp_path)
    env.adapter._ga_candidates.update(1, state="writing")
    restarted = _ticket_env(tmp_path)
    adapter = restarted.adapter
    assert ga.CandidateStore(adapter._ga_candidates.path).get(1)["state"] == "unverified"

    async def run():
        adapter._dispatch_payload({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "S"}})
        adapter._dispatch_payload({"op": 0, "t": "RESUMED", "s": 2, "d": {}})
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(run())
    assert "Candidate 1 write interrupted by restart" in caplog.text
    assert sum("上次写入时服务重启" in text and "qq-bot工单 1" in text for text in _admin_texts(restarted)) == 1
    _admin_click(restarted, OK)
    _admin_say(restarted, "入库 1", role="admin")
    assert "待核对" in restarted.group_sends[-1][1] and restarted.kb.attempts == 0 and not restarted.distilled


def test_recall_during_distillation_discards_result(tmp_path):
    env = _ticket_env(tmp_path)
    _, ticket = _open_ticket(env)

    async def distill(entry):
        await _click_coro(env, "tk:recall:1:1")
        return LEARNED_QA

    env.adapter._ga_distill = distill
    asyncio.run(_quote_coro(env, "用国际站", ticket))
    assert not env.adapter._ga_candidates.numbers() and not _said(env, "待确认入库") and env.kb.attempts == 0


@pytest.mark.parametrize("result", [RuntimeError("fake"), {"skip": "仅个案"}])
def test_only_manual_retry_can_distill_again(tmp_path, result):
    env = preview(tmp_path, distilled=result)
    assert not env.adapter._ga_candidates.numbers()
    asyncio.run(env.adapter._ga_candidate_create(1, 1, "小李", None))
    assert len(env.distilled) == 1

    async def distill(entry):
        return LEARNED_QA

    env.adapter._ga_distill = distill
    _admin_say(env, "入库 1", role="admin")
    assert env.kb.attempts == 0 and _datas(env.group_keyboards[-1]) == [OK, NO]


@pytest.mark.parametrize("during", [True, False])
def test_recall_delete_failure_requires_manual_check(tmp_path, during):
    env = preview(tmp_path, delete_error=RuntimeError("fake private details"))
    other = env.adapter._ga_learned.add("另一个问题", "无关回答", "other", 2, "小王", time.time())
    if during:
        async def run():
            started, release = _hold_first_write(env)
            writing = asyncio.create_task(_click_coro(env, OK))
            await started.wait()
            await _click_coro(env, "tk:recall:1:1")
            release.set()
            await writing

        asyncio.run(asyncio.wait_for(run(), 3))
        assert env.adapter._ga_candidates.get(1)["state"] == "unverified"
    else:
        _confirm(env)
        _admin_click(env, "tk:recall:1:1")
        assert env.adapter._ga_learned.get(2)["row_id"] == "10269"
    assert env.adapter._ga_learned.get(other)["row_id"] == "other"
    assert _said(env, "请到 LMU 后台按来源「qq-bot工单 1」查一下，有就删掉")
    assert not _said(env, "fake private details") and env.kb.attempts == 1


def test_unknown_write_recall_never_guesses_a_row(tmp_path):
    env = preview(tmp_path, push_error=kb.KbWriteUnknown("unknown"))
    _confirm(env)
    _admin_click(env, "tk:recall:1:1")
    assert _said(env, "请到 LMU 后台按来源「qq-bot工单 1」查一下，有就删掉")
    assert not env.kb.deleted and env.kb.attempts == 1


def test_store_trims_only_finished_candidates(tmp_path, monkeypatch):
    monkeypatch.setattr(ga, "CANDIDATE_MAX_ENTRIES", 2)
    store = ga.CandidateStore(tmp_path / ga.CANDIDATES_FILENAME)

    def add(ticket):
        return store.add(ticket, 1, LEARNED_QA, "小李", "admin_group:test", time.time())

    add(1)
    store.update(1, state="writing")
    add(2)
    add(3)
    assert store.numbers() == [1, 2, 3]
    store.update(2, state="rejected")
    assert add(4) == 4
    assert ga.CandidateStore(store.path).numbers() == [1, 3, 4]
