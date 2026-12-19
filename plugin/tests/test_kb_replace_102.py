"""Issue #102: a corrected answer to a question LMU already has must change that row, not be
dropped as a duplicate. All LMU, QQ and model interactions use local fakes."""
import asyncio

import pytest

import test_kb_retriever as tk
from test_group_admin import (
    _admin_click, _admin_say, _admin_texts, _confirm, _datas, _open_ticket, _quote, _said, _ticket_env, ga, kb,
)
from test_ticket_edges import _hold_first_write
from test_group_admin import _click_coro

OK = "kc:ok:1:1:1"
OLD = {"id": "1074", "question": "国内站选不了 Claude 分组怎么办？", "answer": "旧的文档答案。",
       "source": "https://docs.example.invalid/a", "score": 0.99}


class LmuFake:
    """The parts of LmuKbRetriever the adapter uses, with an in-memory table of rows."""

    enabled = True

    def __init__(self, rows=(), *, find_error=None, push_skipped=False, get_error=None, update_error=None):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.find_error, self.push_skipped = find_error, push_skipped
        self.get_error, self.update_error = get_error, update_error
        self.pushed, self.updated, self.deleted, self.attempts = [], [], [], 0

    async def find_same(self, question):
        if self.find_error:
            raise self.find_error
        for row in self.rows.values():
            if row["question"] == question:
                return dict(row, score=0.99)
        return None

    async def get_row(self, row_id):
        if self.get_error:
            raise self.get_error
        row = self.rows.get(row_id)
        return {k: row[k] for k in ("id", "question", "answer", "source")} if row else None

    async def update_row(self, row_id, question, answer, source):
        self.attempts += 1
        if self.update_error:
            raise self.update_error
        self.updated.append((row_id, question, answer, source))
        self.rows[row_id].update(question=question, answer=answer, source=source)

    async def push_qa(self, question, answer, source):
        self.attempts += 1
        if self.push_skipped:
            raise kb.KbWriteSkipped("dropped")
        self.pushed.append((question, answer, source))
        row_id = str(20000 + len(self.pushed))
        self.rows[row_id] = {"id": row_id, "question": question, "answer": answer, "source": source}
        return row_id

    async def delete_row(self, row_id):
        self.deleted.append(row_id)
        self.rows.pop(row_id, None)


def _env(tmp_path, **lmu):
    env = _ticket_env(tmp_path)
    env.kb = env.adapter._kb = LmuFake(**lmu)
    return env


def _card(env, rows=(OLD,), **lmu):
    env.kb.rows = {r["id"]: dict(r) for r in rows}
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    return [t for t in _admin_texts(env) if "待确认入库" in t][-1]


# ── A. replace in place ──

def test_same_question_card_shows_old_answer_and_replaces_in_place(tmp_path):
    env = _env(tmp_path)
    card = _card(env)
    assert "修改知识库已有条目" in card and "原来的答：旧的文档答案。" in card and "替换原来那条" in card
    assert env.adapter._ga_candidates.get(1)["replaces"]["id"] == "1074"
    _confirm(env)
    assert env.kb.pushed == [] and env.kb.deleted == []
    [(row_id, question, answer, source)] = env.kb.updated
    assert row_id == "1074" and question == OLD["question"] and source == "qq-bot工单 1"
    assert env.adapter._ga_candidates.get(1)["state"] == "written"
    learned = env.adapter._ga_learned.get(1)
    assert learned["row_id"] == "1074" and learned["replaced"]["answer"] == "旧的文档答案。"
    assert _said(env, "已替换知识库里原来那条")
    _admin_say(env, "已学知识", role="admin")
    assert _said(env, "（替换了原有知识）")


def test_unlearn_of_a_replacement_restores_the_old_row(tmp_path):
    env = _env(tmp_path)
    _card(env)
    _confirm(env)
    _admin_say(env, "删知识 1", role="admin")
    assert env.kb.deleted == [] and env.kb.updated[-1] == ("1074", OLD["question"], OLD["answer"], OLD["source"])
    assert env.kb.rows["1074"]["answer"] == "旧的文档答案。" and _said(env, "恢复成原来的了")
    assert env.adapter._ga_learned.get(1) is None


def test_unlearn_restore_failure_keeps_the_record(tmp_path):
    env = _env(tmp_path)
    _card(env)
    _confirm(env)
    env.kb.update_error = kb.KbError("fake")
    _admin_say(env, "删知识 1", role="admin")
    assert env.adapter._ga_learned.get(1) is not None and _said(env, "没恢复成原来那条") and not env.kb.deleted


def test_recall_of_a_replacement_restores_the_old_row(tmp_path):
    env = _env(tmp_path)
    _card(env)
    _confirm(env)
    _admin_click(env, "tk:recall:1:1")
    assert env.kb.rows["1074"]["answer"] == "旧的文档答案。" and not env.kb.deleted


def test_recall_during_a_replacement_restores_the_old_row(tmp_path):
    env = _env(tmp_path)
    _card(env)
    started, release = asyncio.Event(), asyncio.Event()
    update = env.kb.update_row

    async def slow_update(*args):
        if not started.is_set():
            started.set()
            await release.wait()
        return await update(*args)

    env.kb.update_row = slow_update

    async def run():
        writing = asyncio.create_task(_click_coro(env, OK))
        await started.wait()
        await _click_coro(env, "tk:recall:1:1")
        release.set()
        await writing

    asyncio.run(asyncio.wait_for(run(), 3))
    assert env.kb.rows["1074"]["answer"] == "旧的文档答案。" and not env.kb.deleted
    assert env.adapter._ga_candidates.get(1)["state"] == "withdrawn"


def test_row_gone_before_confirm_is_written_as_new(tmp_path):
    env = _env(tmp_path)
    _card(env)
    del env.kb.rows["1074"]
    _confirm(env)
    assert env.kb.updated == [] and len(env.kb.pushed) == 1
    assert "replaced" not in env.adapter._ga_learned.get(1)


def test_row_with_another_question_now_is_written_as_new(tmp_path):
    env = _env(tmp_path)
    _card(env)
    env.kb.rows["1074"]["question"] = "完全不同的问题"
    _confirm(env)
    assert env.kb.updated == [] and len(env.kb.pushed) == 1


def test_lookup_failure_before_confirm_fails_cleanly(tmp_path):
    env = _env(tmp_path)
    _card(env)
    env.kb.get_error = kb.KbError("fake")
    _confirm(env)
    assert env.kb.attempts == 0 and env.adapter._ga_candidates.get(1)["state"] == "failed"


def test_lookup_failure_at_preview_still_previews_as_new(tmp_path):
    env = _env(tmp_path, find_error=kb.KbError("fake"))
    card = _card(env, rows=())
    assert "修改知识库已有条目" not in card and "没查到知识库里是否已有同样的问题" in card
    _confirm(env)  # still failing at confirm: never added blindly, can be confirmed again
    assert env.kb.attempts == 0 and env.adapter._ga_candidates.get(1)["state"] == "failed"
    env.kb.find_error = None
    _admin_say(env, "入库 1", role="admin")
    _confirm(env)
    assert len(env.kb.pushed) == 1 and env.kb.updated == []


def test_unrelated_question_is_added(tmp_path):
    env = _env(tmp_path)
    card = _card(env, rows=[dict(OLD, question="完全不同的问题")])
    assert "修改知识库已有条目" not in card
    _confirm(env)
    assert len(env.kb.pushed) == 1 and env.kb.updated == []


# ── B. a write LMU dropped ──

def test_write_dropped_by_lmu_is_reported_as_skipped(tmp_path):
    env = _env(tmp_path, push_skipped=True)
    _card(env, rows=())
    _confirm(env)
    assert env.adapter._ga_candidates.get(1)["state"] == "skipped"
    assert env.adapter._ga_learned.recent() == [] and _said(env, "LMU 收下后没有留下这条")
    _admin_say(env, "入库 1", role="admin")
    assert env.kb.attempts == 1 and _said(env, "没有留下这条")


def _lmu(monkeypatch, searches, queue):
    """A real LmuKbRetriever on a fake HTTP client: pushData takes the row, searchTest never finds it."""

    class Client(tk.WriteClient):
        async def post(self, url, json=None, headers=None, timeout=None):
            if url.endswith(tk.kb.TRAINING_DATA_PATH):
                self.calls.append(("POST", url, json, headers))
                return tk.FakeResponse(queue)
            return await super().post(url, json=json, headers=headers, timeout=timeout)

    client = Client({"code": 200, "data": {"insertLen": 1}}, searches)
    return tk._writer(client, monkeypatch), client


def test_push_qa_raises_skipped_only_when_the_queue_is_empty(monkeypatch):
    retriever, _ = _lmu(monkeypatch, [], {"code": 200, "data": {"qaListLen": 0, "vectorListLen": 0}})
    with pytest.raises(tk.kb.KbWriteSkipped):  # test_kb_retriever loads its own copy of the module
        asyncio.run(retriever.push_qa("q", "a", "s"))
    for queue in ({"code": 200, "data": {"qaListLen": 0, "vectorListLen": 3}}, {"code": 500, "statusText": "no"},
                  {"code": 200, "data": None}):
        retriever, _ = _lmu(monkeypatch, [], queue)
        assert asyncio.run(retriever.push_qa("q", "a", "s")) is None  # still in the queue or unknown: unverified


def test_find_same_uses_lmu_threshold(monkeypatch):
    def search(*hits):
        client = tk.WriteClient(None, [tk.ok(*hits)])
        return asyncio.run(tk._writer(client, monkeypatch).find_same("问")), client

    near = dict(tk.hit("问", 0.97), id="7")
    found, client = search(dict(tk.hit("别的", 0.95), id="6"), near)
    assert found["id"] == "7" and client.calls[0][1].endswith(tk.kb.SEARCH_TEST_PATH)
    assert search(dict(tk.hit("问", 0.95), id="6"))[0] is None
    no_id = tk.hit("问", 0.99)
    del no_id["id"]
    assert search(no_id)[0] is None  # no id: cannot be updated


def test_get_and_update_row(monkeypatch):
    client = tk.WriteClient(None, [{"code": 200, "data": {"id": 9, "question": "q", "answer": "a", "source": "s"}},
                                   {"code": 404, "statusText": "知识条目不存在"}, {"code": 200, "data": None}])
    retriever = tk._writer(client, monkeypatch)
    assert asyncio.run(retriever.get_row("9")) == {"id": "9", "question": "q", "answer": "a", "source": "s"}
    assert asyncio.run(retriever.get_row("9")) is None
    asyncio.run(retriever.update_row("9", "q2", "a2", "qq-bot工单 1"))
    assert client.calls[-1][1].endswith(tk.kb.UPDATE_DATA_PATH)
    assert client.calls[-1][2] == {"dataId": "9", "q": "q2", "a": "a2", "source": "qq-bot工单 1"}


# ── C. the team's answer wins ──

def test_learned_snippet_says_it_wins_over_the_docs():
    block = tk.kb.format_kb_context([tk.hit("问", 0.9, source="qq-bot工单 3"), tk.hit("别的", 0.8)])
    assert block.count(tk.kb.LEARNED_PRIORITY_LINE) == 1


def test_persona_rule_puts_the_team_first():
    import pathlib
    persona = (pathlib.Path(ga.__file__).parent / ".." / "config" / "config.yaml")
    candidates = [persona, pathlib.Path("/opt/lingmou-qqbot/templates/config.yaml")]
    text = next(p.read_text(encoding="utf-8") for p in candidates if p.is_file())
    assert "团队确认过的回答" in text and "以团队确认过的回答为准" in text


# ── Review follow-ups ──

def test_two_replacements_then_undo_the_first_keeps_the_second(tmp_path):
    env = _env(tmp_path)
    _card(env)
    _confirm(env)  # ticket 1 replaces 1074 (learned 1)
    _, ticket = _open_ticket(env, msg_id="Q2")
    env.adapter._ga_rewrite = None
    from test_group_admin import _fixed_rewrite
    env.adapter._ga_rewrite = _fixed_rewrite(env, "第二版答案。")
    env.adapter._ga_distill = _distill_to(env, "第二版答案。")
    _quote(env, "第二版答案", ticket)
    assert "原来的答：" in [t for t in _admin_texts(env) if "待确认入库" in t][-1]
    _confirm(env)  # ticket 2 replaces it again (learned 2)
    assert env.kb.rows["1074"]["answer"] == "第二版答案。"
    assert env.adapter._ga_learned.get(2)["replaced"]["answer"] == "旧的文档答案。"  # the docs, not ticket 1
    _admin_say(env, "删知识 1", role="admin")
    assert env.kb.rows["1074"]["answer"] == "第二版答案。" and _said(env, "没有改回去")
    _admin_say(env, "删知识 2", role="admin")
    assert env.kb.rows["1074"]["answer"] == "旧的文档答案。"


def _distill_to(env, answer):
    async def distill(entry):
        env.distilled.append(dict(entry))
        return {"question": OLD["question"], "answer": answer, "scope": ""}
    return distill


def test_confirm_looks_again_when_the_preview_lookup_failed(tmp_path):
    env = _env(tmp_path, find_error=kb.KbError("fake"))
    _card(env)
    env.kb.find_error = None
    _confirm(env)
    assert env.kb.pushed == [] and env.kb.updated[0][0] == "1074"
    assert env.adapter._ga_learned.get(1)["replaced"]["answer"] == "旧的文档答案。"


def test_candidate_from_before_102_is_replaced_not_added(tmp_path):
    env = _env(tmp_path)
    env.kb.rows = {}
    _, ticket = _open_ticket(env)
    _quote(env, "让他用国际站", ticket)
    store = env.adapter._ga_candidates
    rows = store._load()[store.KEY]
    rows["1"].pop("replaces", None)  # as saved by the previous version
    store._save()
    env.kb.rows = {"1074": dict(OLD)}
    _confirm(env)
    assert env.kb.pushed == [] and env.kb.updated[0][0] == "1074"


def test_recall_after_another_replacement_leaves_the_row(tmp_path):
    env = _env(tmp_path)
    _card(env)
    _confirm(env)
    env.kb.rows["1074"]["answer"] = "后来别人改的。"
    _admin_click(env, "tk:recall:1:1")
    assert env.kb.rows["1074"]["answer"] == "后来别人改的。"


def test_skipped_message_names_other_causes(tmp_path):
    assert "余额不足" in ga.format_learn_skipped_by_lmu(3) and "qq-bot工单 3" in ga.format_learn_skipped_by_lmu(3)


# ── Second review follow-ups ──

def test_unlearn_of_an_added_row_a_later_ticket_replaced_keeps_it(tmp_path):
    env = _env(tmp_path)
    _card(env, rows=())
    _confirm(env)  # ticket 1 adds row 20001 (learned 1)
    [new_id] = list(env.kb.rows)
    _, ticket = _open_ticket(env, msg_id="Q2")
    from test_group_admin import _fixed_rewrite
    env.adapter._ga_rewrite = _fixed_rewrite(env, "第二版答案。")
    env.adapter._ga_distill = _distill_to(env, "第二版答案。")
    _quote(env, "第二版答案", ticket)
    _confirm(env)  # ticket 2 replaces it (learned 2)
    assert env.kb.rows[new_id]["answer"] == "第二版答案。"
    _admin_say(env, "删知识 1", role="admin")
    assert new_id in env.kb.rows and env.kb.deleted == [] and _said(env, "没有删掉")
    _admin_say(env, "删知识 2", role="admin")  # restores ticket 1's answer, the row it replaced
    assert env.kb.rows[new_id]["question"] == OLD["question"] and env.kb.rows[new_id]["answer"] != "第二版答案。"


def test_unlearn_of_a_row_already_gone_just_drops_the_record(tmp_path):
    env = _env(tmp_path)
    _card(env, rows=())
    _confirm(env)
    env.kb.rows.clear()
    _admin_say(env, "删知识 1", role="admin")
    assert env.adapter._ga_learned.get(1) is None and env.kb.deleted == []
    assert _said(env, "已从知识库删掉") and not _said(env, "没有删掉")


def test_pushdata_landing_on_one_of_our_rows_is_restored_not_deleted(tmp_path):
    env = _env(tmp_path)
    _card(env, rows=())
    _confirm(env)  # learned 1, row 20001
    [row_id] = list(env.kb.rows)
    env.kb.find_same = _none  # LMU's own check hits, ours does not

    async def push_onto_existing(question, answer, source):
        env.kb.attempts += 1
        env.kb.rows[row_id].update(answer=answer, source=source)
        return row_id

    env.kb.push_qa = push_onto_existing
    _, ticket = _open_ticket(env, msg_id="Q2")
    env.adapter._ga_distill = _distill_to(env, "LMU 原地升级的更长的答案。" * 3)
    _quote(env, "更长的答案", ticket)
    _confirm(env)  # learned 2
    assert env.adapter._ga_learned.get(2)["replaced"]["answer"] == env.adapter._ga_learned.get(1)["answer"]
    _admin_say(env, "删知识 2", role="admin")
    assert row_id in env.kb.rows and env.kb.deleted == []


async def _none(question):
    return None


def _lmu_drop(monkeypatch, searches, queue):
    retriever, client = _lmu(monkeypatch, searches, queue)
    return retriever


def test_skipped_needs_a_search_that_answered(monkeypatch):
    class Client(tk._Timeouts):
        async def post(self, url, json=None, headers=None, timeout=None):
            if url.endswith(tk.kb.TRAINING_DATA_PATH):
                return tk.FakeResponse({"code": 200, "data": {"qaListLen": 0, "vectorListLen": 0}})
            return await super().post(url, json=json, headers=headers, timeout=timeout)

    client = Client({"code": 200, "data": {"insertLen": 1}}, [], search_raises=TimeoutError("fake"))
    assert asyncio.run(tk._writer(client, monkeypatch).push_qa("q", "a", "s")) is None  # unverified, not "dropped"


def test_row_landing_after_the_last_search_is_found(monkeypatch):
    found = {"id": "77", "question": "q", "answer": "a", "score": 1.0}
    searches = [tk.ok()] * tk.kb.FIND_ATTEMPTS + [tk.ok(found)]
    retriever = _lmu_drop(monkeypatch, searches, {"code": 200, "data": {"qaListLen": 0, "vectorListLen": 0}})
    assert asyncio.run(retriever.push_qa("q", "a", "s")) == "77"
