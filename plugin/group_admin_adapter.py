"""QQAdapter subclass that adds group join-request review and new-member welcome.

Everything else (C2C, group @-messages, buttons, sending) is inherited from the bundled
adapter unchanged. Hooks used, none of which copy bundled logic:
- ``_send_ws_auth``: OR GROUP_MEMBER_EVENT (1<<24) into the Identify intents;
- ``_dispatch_payload``: after the bundled dispatch, route GROUP_ADD_ROBOT / GROUP_JOIN_REQUEST /
  GROUP_MEMBER_ADD to the handlers below; on READY / RESUMED, fetch the join requests filed while
  offline (``join_request_list``) and run them through the same handler;
- ``_handle_group_message``: log the group_openid of @-messages the group ACL drops;
- ``_handle_c2c_message``: take the owner's "通过 N" / "拒绝 N" and "公告 …" / "确认发送 码" / "取消"
  (issue #13) before the agent sees them;
- ``_ga_group_turn`` / ``_handle_c2c_message``: append LMU knowledge-base snippets (``<kb_context>``,
  issue #16) to the end of a question when ``LMU_KB_*`` is configured; the persona is untouched;
- ``_on_interaction``: take clicks on the owner notice's 通过 / 拒绝 buttons (``ga:...`` data) and on a
  private follow-up's 已解决 / 还没解决 (``wk:...``, issue #48); every other click goes to the bundled
  handler unchanged.

With ``admin_group`` set (issue #62), the owner's notices go to that team group instead (``_ga_notify``,
falling back to the owner's DM), and anyone there may click the buttons or @ the bot with the owner's
commands (``_ga_admin_group_message``), except 公告 / 公告全体 / 移出黑名单, which need the group's owner
or an admin; the owner gets a private message when someone joins it. The group is not a customer group,
so the agent never sees it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote
from weakref import WeakValueDictionary

import httpx

from plugins.platforms.qqbot.adapter import QQAdapter
from plugins.platforms.qqbot.constants import DEFAULT_API_TIMEOUT
from plugins.platforms.qqbot.keyboards import parse_interaction_event

from . import group_admin as ga
from . import question_digest as qd
from . import kb_retriever as kb

logger = logging.getLogger(__name__)

GROUP_MEMBER_EVENT_INTENT = 1 << 24
# REST calls this plugin makes itself (approve/decline, kick, blacklist, recall, private and group sends with
# QQ's error code). QQ unified the API host on api.bot.qq.com (changelog 20260810, issue #51); the bundled
# adapter's own calls (_api_request, message sending) still use its constants.API_BASE until Hermes moves.
API_BASE = "https://api.bot.qq.com"
# channel_overrides key holding the persona for private chats (C2C has no fixed chat id to key on);
# every C2C message carries it as parent_chat_id, which Hermes checks after the chat id.
DM_PERSONA_KEY = "__QQ_DM__"
BOT_SPEAKER = "灵眸小助手"
_MENTION_TOKEN_RE = re.compile(r"<@!?[A-Za-z0-9_-]+>")
_LEADING_AT_RE = re.compile(r"^@\S+\s*")
# PUT /interactions/{id} result codes (QQ: 0 成功, 4 没有权限).
INTERACTION_OK, INTERACTION_NO_PERMISSION = 0, 4
_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _short_ids(exc: Any, *openids: str) -> str:
    """*exc* as text with each full openid cut to its first 8 characters (QQ errors carry the request path)."""
    text = str(exc)
    for openid in openids:
        if openid and len(openid) > 8:
            text = text.replace(openid, openid[:8] + "…")
    return text


class _ReviewHTTPError(RuntimeError):
    def __init__(self, status: int, detail: Any):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status


class _Keyboard:
    """A ready ``keyboard`` dict in the shape the bundled senders expect (``.to_dict()``)."""

    def __init__(self, payload: dict):
        self._payload = payload

    def to_dict(self) -> dict:
        return self._payload


def _neutralize_kb_tags_in_event(d: dict) -> dict:
    """Copy of a QQ message event with ``<kb_context>`` tags neutralized in ``content`` and in the
    quoted message (``msg_elements[].content``), which the bundled adapter folds into the text."""
    out = dict(d)
    if isinstance(d.get("content"), str):
        out["content"] = kb.neutralize_tags(d["content"])
    elements = d.get("msg_elements")
    if isinstance(elements, list):
        out["msg_elements"] = [{**e, "content": kb.neutralize_tags(e["content"])}
                               if isinstance(e, dict) and isinstance(e.get("content"), str) else e
                               for e in elements]
    return out


_ACTIVE_ADAPTER = None  # the running GroupAdminQQAdapter (one per process: one AppID, one instance)


def reset_idle_group_session(event=None, session_store=None, **_kwargs):
    """``pre_gateway_dispatch`` hook (issue #87): when a group member's Hermes session has been idle
    longer than ``session_idle_minutes``, start a new one before this message is handled, so old
    answers (and old refusals) are not carried along forever. Never blocks or rewrites the message."""
    adapter = _ACTIVE_ADAPTER
    source = getattr(event, "source", None)
    platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", None))
    if adapter is None or session_store is None or platform != "qqbot" or getattr(source, "chat_type", "") != "group":
        return None
    try:
        minutes = adapter._ga_config().session_idle_minutes
        if minutes <= 0 or str(getattr(event, "text", "") or "").lstrip().startswith("/"):
            return None
        key = session_store._generate_session_key(source)  # the gateway's own key (as in gateway/session_api.py)
        entry = session_store.lookup_by_session_key(key)
        updated = getattr(entry, "updated_at", None)
        if entry is None or updated is None:
            return None
        idle = time.time() - updated.timestamp()
        if idle < minutes * 60:
            return None
        session_store.reset_session(key)
        logger.info("[%s] Group session idle %d min; starting a new one: group=%s member=%s",
                    adapter._log_tag, int(idle // 60), str(getattr(source, "chat_id", ""))[:8],
                    str(getattr(source, "user_id", ""))[:8])
    except Exception:  # never stand in the way of the answer
        logger.exception("[QQBot] Idle session reset failed; answering in the old session")
    return None


class GroupAdminQQAdapter(QQAdapter):
    """Bundled QQAdapter + GROUP_MEMBER_EVENT handling (config: ~/.hermes/qq_group_admin.yaml)."""

    _GA_EVENTS = {
        "GROUP_ADD_ROBOT": "_ga_on_add_robot",
        "GROUP_JOIN_REQUEST": "_ga_on_join_request",
        "GROUP_MEMBER_ADD": "_ga_on_member_add",
        "GROUP_MEMBER_REMOVE": "_ga_on_member_remove",  # left or removed: QQ does not say which (#66)
        # a group admin turned the bot's messages off / on in its profile page: check the settings again
        "GROUP_MSG_REJECT": "_ga_on_msg_setting_change",
        "GROUP_MSG_RECEIVE": "_ga_on_msg_setting_change",
        "C2C_MSG_REJECT": "_ga_on_c2c_reject",  # the user turned the bot's proactive messages off (#48)
        "C2C_MSG_RECEIVE": "_ga_on_c2c_receive",
    }

    def __init__(self, config, *, ga_config_path: Optional[Path] = None,
                 ga_pending_path: Optional[Path] = None):
        super().__init__(config)
        global _ACTIVE_ADAPTER
        _ACTIVE_ADAPTER = self  # for the pre_gateway_dispatch hook (issue #87), which gets no adapter
        default_config, default_pending = ga.default_paths()
        self._ga_config_file = ga.ConfigFile(ga_config_path or default_config)
        self._ga_pending = ga.PendingStore(ga_pending_path or default_pending)
        self._ga_kicks = ga.KickStore(Path(ga_pending_path or default_pending).parent / ga.KICK_FILENAME)
        self._ga_support = ga.SupportStore()
        self._ga_tickets = ga.TicketStore(Path(ga_pending_path or default_pending).parent / ga.TICKETS_FILENAME)
        self._ga_learned = ga.LearnedStore(Path(ga_pending_path or default_pending).parent / ga.LEARNED_FILENAME)
        self._ga_digest = ga.DigestState(Path(ga_pending_path or default_pending).parent / ga.DIGEST_FILENAME)
        # #86 review: every state change of one ticket (draft, send, drop, recall) runs under its own
        # lock, so checks and changes never interleave; learning runs after it, once per sent version
        self._ga_ticket_locks: dict = {}  # ticket number -> asyncio.Lock
        self._ga_candidates = ga.CandidateStore(self._ga_tickets.path.parent / ga.CANDIDATES_FILENAME)
        self._ga_interrupted = self._ga_candidates.recover()
        directory = self._ga_tickets.path.parent
        self._ga_question_log = qd.QuestionLog(directory / qd.LOG)
        self._ga_question_digest = qd.DigestState(directory / qd.STATE)
        self._ga_topics = qd.TopicStore(directory / qd.TOPICS)
        self._ga_question_cache = None
        self._ga_question_lock = asyncio.Lock()
        if self._ga_topics.path.exists():
            self._ga_refresh_topics(time.time(), startup=True)
        self._ga_distilling: set = set()  # (ticket, sent rev), independent of recall and newer versions
        self._ga_candidate_locks = WeakValueDictionary()  # candidate number -> asyncio.Lock
        # (admin group, member) -> (member_role, monotonic time) from their last message: a button click
        # carries no role, and the member API may be closed to the bot (issue #83). Memory only.
        self._ga_roles: dict = {}
        self._ga_feedback_path = Path(ga_pending_path or default_pending).parent / ga.FEEDBACK_FILENAME
        self._ga_at_all = ga.AtAllQuota(Path(ga_pending_path or default_pending).parent / ga.BROADCAST_FILENAME)
        self._ga_self_check_store = ga.SelfCheckStore(
            Path(ga_pending_path or default_pending).parent / ga.SELF_CHECK_FILENAME)
        self._ga_self_check_lock = asyncio.Lock()
        self._ga_spam_stats = ga.SpamStats(Path(ga_pending_path or default_pending).parent / ga.SPAM_STATS_FILENAME)
        self._ga_joined: dict = {}  # (group, member) -> join time, memory only (issue #46)
        self._ga_wakeups = ga.WakeupStore(Path(ga_pending_path or default_pending).parent / ga.WAKEUP_FILENAME)
        self._ga_wakeup_loop_started = False
        self._ga_leaves = ga.LeaveLog(Path(ga_pending_path or default_pending).parent / ga.LEAVES_FILENAME)
        self._ga_blacklist = ga.Blacklist(Path(ga_pending_path or default_pending).parent / ga.BLACKLIST_FILENAME)
        self._ga_draft: Optional[ga.BroadcastDraft] = None  # the owner's broadcast waiting for 确认发送
        # ("review" | "kick", N) -> {"actor", "word"}: who closed N, for "已由 … 处理" (issue #62). Memory only.
        self._ga_handled: dict = {}
        self._ga_failure_noticed: dict = {}  # failure kind -> monotonic time of the last notice (issue #80)
        # (kind, N) -> actor while a command on N runs: one command per N at a time (issue #62 review)
        self._ga_inflight: dict = {}
        self._ga_author_fields_logged = False
        self._ga_group_names: dict[str, str] = {}
        self._ga_tasks: set = set()
        self._ga_sync_running = False
        self._ga_chat = ga.ChatMemory()
        self._ga_cards_pending: set = set()
        self._ga_cards_sent: dict = {}  # (chat id, doc key) -> when its tutorial card went out (#6)
        self._ga_bot_ids: dict[str, str] = {}  # group -> the bot's member_openid there
        self._ga_full_mode_logged = False
        self._ga_quote_ok = True  # False after QQ refused a quoted reply once
        self._ga_names: dict = {}  # (group, member) -> (expiry, nickname or ""), see _ga_nickname
        self._ga_name_lookup_warned = False
        logger.info("[%s] Using user plugin adapter GroupAdminQQAdapter (group review/welcome)", self._log_tag)
        self._ga_config()
        self._kb = kb.LmuKbRetriever(kb.config_from_env(os.environ))
        c = self._kb.cfg
        if c.enabled:
            logger.info("[%s] [KB] LMU knowledge base retrieval on: mode=%s kbs=%d top_k=%d min_score=%.2f "
                        "timeout_ms=%d max_chars=%d", self._log_tag, c.mode, len(c.kb_ids), c.top_k, c.min_score,
                        c.timeout_ms, c.max_chars)
        else:
            logger.info("[%s] [KB] LMU knowledge base retrieval off (LMU_KB_* not set)", self._log_tag)

    def _ga_config(self) -> ga.GroupAdminConfig:
        return self._ga_config_file.get()

    # ── Gateway hooks ──

    async def _send_ws_auth(self, name: str, payload: dict[str, Any], sent_msg: str, *log_args) -> bool:
        if name == "Identify" and isinstance(payload.get("d"), dict):
            d = dict(payload["d"])
            d["intents"] = int(d.get("intents") or 0) | GROUP_MEMBER_EVENT_INTENT
            payload = {**payload, "d": d}
            logger.info("[%s] Identify intents=%d (includes GROUP_MEMBER_EVENT 1<<24)", self._log_tag, d["intents"])
        return await super()._send_ws_auth(name, payload, sent_msg, *log_args)

    def _dispatch_payload(self, payload: dict[str, Any]) -> None:
        d = payload.get("d")
        if payload.get("t") == "INTERACTION_CREATE" and isinstance(d, dict):
            # A passive reply to a click needs the packet's event id, not d["id"] (the interaction id).
            d.setdefault("_ga_event_id", str(payload.get("id") or ""))
            d.setdefault("_ga_received", time.monotonic())
        super()._dispatch_payload(payload)  # seq tracking, READY, messages; ours log "Unhandled" at DEBUG there
        event_type = payload.get("t")
        if payload.get("op") != 0:
            return
        if event_type in self._GA_EVENTS:
            self._ga_spawn(self._ga_on_event(event_type, payload.get("d"), payload.get("id")))
        elif event_type == "GROUP_MESSAGE_CREATE":  # "获取群内全部消息" mode; the bundled adapter drops it
            self._ga_spawn(self._ga_on_full_group_message(payload.get("d")))
        elif event_type in ("READY", "RESUMED"):
            if event_type == "READY":  # a new session; RESUMED continues the old one (issue #42)
                self._ga_spawn(self._ga_self_check())
            if self._ga_interrupted:
                interrupted, self._ga_interrupted = self._ga_interrupted, []
                self._ga_spawn(self._ga_report_interrupted(interrupted))
            self._ga_start_wakeup_loop()  # private follow-ups (issue #48), started once
            if not self._ga_sync_running:
                # Requests filed while we were offline are not pushed again; fetch them (issue #3).
                self._ga_sync_running = True
                self._ga_spawn(self._ga_sync_pending_join_requests())

    def _ga_spawn(self, coro) -> None:
        task = self._create_task(coro)
        if task is not None:  # keep a strong ref until done
            self._ga_tasks.add(task)
            task.add_done_callback(self._ga_tasks.discard)

    async def _ga_on_event(self, event_type: str, d: Any, event_id: Optional[str] = None) -> None:
        if not isinstance(d, dict):
            return
        if event_id and self._dedup.is_duplicate(f"group-admin:{event_id}"):
            logger.debug("[%s] Duplicate %s event %s", self._log_tag, event_type, event_id)
            return
        try:
            await getattr(self, self._GA_EVENTS[event_type])(d)
        except Exception:
            logger.exception("[%s] Group admin handler for %s failed", self._log_tag, event_type)

    async def _handle_group_message(self, d, msg_id, content, author, timestamp) -> None:
        content = kb.neutralize_tags(content)  # nobody may fake a <kb_context> block (persona rule 11)
        group_openid = str(d.get("group_openid", ""))
        member = str(author.get("member_openid", ""))
        mentions = [m for m in (d.get("mentions") if isinstance(d, dict) else None) or [] if isinstance(m, dict)]
        if ga.mentions_everyone(mentions, content) and not ga.mention_targets(
                mentions, content, await self._ga_bot_openid(group_openid))[0]:
            # @全体成员 without @ing the bot: QQ marks it is_you (checked 2026-12-15); not a question for us
            logger.info("[%s] Group @-message ignored: @全体成员 without @ing the bot: group=%s", self._log_tag,
                        group_openid[:8])
            return
        cfg = self._ga_config()
        if cfg.active and cfg.admin_group and group_openid == cfg.admin_group:
            # issue #62: commands only, never handed to the agent (the group is not in the group ACL either)
            await self._ga_admin_group_message(cfg, group_openid, msg_id, content, author, ga.quoted_text(d),
                                               mentions)
            return
        if group_openid and not self._is_group_allowed(group_openid, member):
            logger.info("[%s] Group @-message dropped by group ACL (group_policy=%s): group_openid=%s",
                        self._log_tag, self._group_policy, group_openid)
            await super()._handle_group_message(d, msg_id, content, author, timestamp)
            return
        if group_openid and not author.get("bot"):  # "仅@机器人的消息" mode: only @ messages get counted
            self._ga_watch_spam(d, group_openid, member, content)
        await self._ga_group_turn(d, msg_id, content, author, timestamp)

    # ── Continuous chat: GROUP_MESSAGE_CREATE, recent messages as context, follow-ups without @ ──

    _GA_QUOTE_MATCH_MIN_CHARS = 4
    _GA_MENTION_MATCH_SECONDS = 24 * 3600  # #118: only an @ to the asker, no quote: tickets of the last day

    @staticmethod
    def _ga_match_text(text: Any) -> str:
        return re.sub(r"\s+", "", str(text or "")).casefold()

    def _ga_direct_ticket_match(self, d: dict, group_openid: str, mentions) -> Optional[tuple]:
        """Return ``(ticket number, ref|quote|mention)`` for an open group ticket."""
        rows = []
        for number in reversed(self._ga_tickets.numbers()):
            entry = self._ga_tickets.get(number)
            if (entry and entry.get("scene", "group") == "group" and entry.get("status") == "open"
                    and entry.get("group_openid") == group_openid):
                rows.append((number, entry))
        if not rows:
            return None

        reference = ga.message_scene_index(d, "ref_msg_idx")
        if reference:
            for number, entry in rows:
                if entry.get("msg_idx") and entry["msg_idx"] == reference:
                    return number, "ref"

        quoted = self._ga_match_text(ga.quoted_text(d))
        if len(quoted) >= self._GA_QUOTE_MATCH_MIN_CHARS:  # a short quote like 「好」 matches too much
            for number, entry in rows:
                question = self._ga_match_text(entry.get("question"))
                if question and (question in quoted or quoted in question):
                    return number, "quote"

        mentioned = set()
        for mention in mentions or ():
            if not isinstance(mention, dict):
                continue
            for key in ("member_openid", "user_openid", "openid"):
                value = str(mention.get(key) or "")
                if value:
                    mentioned.add(value)
        if mentioned:
            recent = time.time() - self._GA_MENTION_MATCH_SECONDS  # an @ alone may be small talk
            for number, entry in rows:  # ticket numbers are monotonic, so this is the newest one
                if entry.get("member_openid") in mentioned and float(entry.get("opened_at") or 0) >= recent:
                    return number, "mention"
        return None

    def _ga_direct_reply_text(self, content: str) -> str:
        """The whole first message a team member sends for the ticket; later ones do not count (the
        ticket is no longer open). The card lets the team edit it."""
        return ga.clean_draft(self._ga_strip_mentions(content)).strip()

    async def _ga_answer_direct_group_ticket(self, number: int, content: str, author: dict, match: str) -> bool:
        """Mark one open ticket as answered by a team member in its customer group."""
        async with self._ga_ticket_lock(number):
            entry = self._ga_tickets.get(number) or {}
            if entry.get("status") != "open" or entry.get("scene", "group") != "group":
                return False
            draft = self._ga_direct_reply_text(content)
            if not draft:
                return False
            actor = ga.display_name(author) or f"（{str(author.get('member_openid') or '')[:8]}）"
            rev = int(entry.get("rev") or 0) + 1
            now = time.time()
            self._ga_tickets.update(number, instruction=draft, draft=draft, rev=rev, status="sent",
                                    sent_by=actor, sent_at=now, sent_msg_id="", sent_rev=rev,
                                    sent_via="group_direct", learned_number=None, learn_status="", learn_rev=None)
        logger.info("[%s] Ticket %d answered directly in group=%s by member=%s (match=%s)", self._log_tag,
                    number, str(entry.get("group_openid") or "")[:8], str(author.get("member_openid") or "")[:8],
                    match)
        if self._kb.enabled:
            async def respond(text: str, keyboard=None) -> None:
                await self._ga_notify(text, keyboard, what=f"Ticket {number} direct group reply")
            await self._ga_candidate_create(number, rev, actor, respond)
        return True

    async def _ga_on_full_group_message(self, d: Any) -> None:
        """Every group message in "获取群内全部消息" mode. Kept in memory as context; answered when it
        @s the bot, or when its sender @'d the bot within ``chat_window_seconds`` and does not @
        someone else now. The same message may also arrive as GROUP_AT_MESSAGE_CREATE: the shared
        message-id dedup lets only the first one through."""
        if not isinstance(d, dict):
            return
        msg_id = str(d.get("id") or "")
        if not msg_id or self._dedup.is_duplicate(msg_id):
            return
        group_openid = str(d.get("group_openid") or "")
        author = d.get("author") if isinstance(d.get("author"), dict) else {}
        member = str(author.get("member_openid") or "")
        cfg = self._ga_config()
        if group_openid and cfg.active and cfg.admin_group and group_openid == cfg.admin_group:
            # issue #62: in "获取群内全部消息" mode QQ sends only this event, @-messages included; take the
            # ones that @ the bot as commands, ignore the team's chat
            content = kb.neutralize_tags(d.get("content")).strip()
            self._ga_remember_role(group_openid, member, author)  # for button clicks (issue #83)
            if not author.get("bot"):
                addressed, _, mentions = await self._ga_mentions(d, group_openid, content)
                quoted = ga.quoted_text(d)
                if addressed or quoted:  # without an @, only a quoted reply to a ticket counts (issue #85)
                    await self._ga_admin_group_message(cfg, group_openid, msg_id, content, author, quoted, mentions,
                                                       quote_only=not addressed)
            return
        if not group_openid or not self._is_group_allowed(group_openid, member) or author.get("bot"):
            return
        content = kb.neutralize_tags(d.get("content")).strip()
        self._ga_remember_name(group_openid, member, ga.display_name(author))  # for 最近退群 (#66)
        self._ga_watch_spam(d, group_openid, member, content)
        addressed, to_others, mentions = await self._ga_mentions(d, group_openid, content)
        if not addressed and str(author.get("member_role") or "") in ga.ADMIN_GROUP_MANAGER_ROLES:
            direct = self._ga_direct_ticket_match(d, group_openid, mentions)
            if direct is not None and await self._ga_answer_direct_group_ticket(direct[0], content, author, direct[1]):
                self._ga_chat.record(group_openid, ga.display_name(author), self._ga_strip_mentions(content), time.time())
                return
        if not self._ga_full_mode_logged:
            self._ga_full_mode_logged = True
            logger.info("[%s] Receiving all group messages (GROUP_MESSAGE_CREATE): fields=%s mention_fields=%s",
                        self._log_tag, sorted(d), sorted({k for m in mentions for k in m}))
        now = time.time()
        if addressed or (not to_others and self._ga_chat.in_window(group_openid, member, now)):
            await self._ga_group_turn(d, msg_id, self._ga_strip_mentions(content), author,
                                      str(d.get("timestamp") or ""), addressed=addressed)
            return
        if to_others:
            self._ga_chat.close_window(group_openid, member)
        self._ga_chat.record(group_openid, ga.display_name(author), self._ga_strip_mentions(content), now)

    async def _ga_mentions(self, d: dict, group_openid: str, content: str) -> tuple:
        """``(addressed, to_others, mentions)`` for a GROUP_MESSAGE_CREATE: does it @ the bot, does it
        @ someone else."""
        mentions = [m for m in d.get("mentions") or [] if isinstance(m, dict)]
        addressed, to_others = ga.mention_targets(mentions, content, await self._ga_bot_openid(group_openid))
        return addressed, to_others, mentions  # @全体成员 counts as someone else, not the bot (#78)

    def _ga_watch_spam(self, d: dict, group_openid: str, member: str, content: str) -> None:
        """Count one group message for 群统计 (issue #46): links, contact lead-offs, images, people
        who joined lately. Never acts on the message; logs only kinds and 8-character id prefixes."""
        rules = self._ga_config().spam_watch
        if rules is None:
            return
        try:
            now = time.time()
            joined = self._ga_joined.get((group_openid, member))
            newbie = joined is not None and now - joined <= rules.new_member_hours * 3600
            kinds = ga.classify_message(self._ga_strip_mentions(content), d.get("attachments"), rules,
                                        new_member=newbie)
            self._ga_spam_stats.record(group_openid, kinds, now)
            if kinds:
                logger.info("[%s] Spam watch: group=%s member=%s kinds=%s", self._log_tag, group_openid[:8],
                            member[:8], ",".join(kinds))
        except Exception as exc:  # counting must never get in the way of answering
            logger.warning("[%s] Spam watch failed: %s", self._log_tag, exc)

    async def _ga_spam_stats_reply(self) -> str:
        cfg = self._ga_config()
        now = time.time()
        try:
            self._ga_spam_stats.flush(now)
        except Exception as exc:
            logger.warning("[%s] Spam stats: could not save: %s", self._log_tag, exc)
        if cfg.spam_watch is None:
            return "群统计没有开：qq_group_admin.yaml 里没有 spam_watch，或者 enabled 是 false。"
        rows = [(await self._ga_group_label(g), self._ga_spam_stats.recent(g, now)) for g in sorted(cfg.groups)]
        return ga.format_spam_stats(rows)

    @staticmethod
    def _ga_strip_mentions(content: str) -> str:
        return _LEADING_AT_RE.sub("", _MENTION_TOKEN_RE.sub("", content or "").strip()).strip()

    async def _ga_group_turn(self, d, msg_id, content, author, timestamp, *, addressed: bool = True) -> None:
        """Hand one group message to the agent: panel command -> question, recent messages above it,
        and (re)open the sender's follow-up window. Slash commands go through untouched. *addressed*:
        the message @s the bot (False: a follow-up inside the window, without @).

        Issue #87: a message with nothing to read (empty, only emoji, 「暂不能查看该消息内容」) never
        reaches the model; when it @s the bot it gets a short ask-again reply. A 「好的」「谢谢」 inside
        the window without @ closes the window and gets no answer."""
        cfg = self._ga_config()
        group_openid = str(d.get("group_openid") or "")
        member = str(author.get("member_openid") or "")
        now = time.time()
        if ga.nothing_to_read(self._ga_strip_mentions(content), bool(d.get("attachments"))):
            logger.info("[%s] Group message with nothing to read not answered: group=%s addressed=%s",
                        self._log_tag, group_openid[:8], addressed)
            if addressed:
                try:
                    await self._send_group_text(group_openid, ga.NOTHING_TO_READ_REPLY, reply_to=msg_id)
                except Exception as exc:
                    logger.warning("[%s] Could not ask for the message again: %s", self._log_tag, exc)
            return
        if not addressed and not d.get("attachments") and ga.is_closing(content):
            logger.info("[%s] Closing words in the follow-up window; window closed: group=%s", self._log_tag,
                        group_openid[:8])
            self._ga_chat.close_window(group_openid, member)
            self._ga_chat.record(group_openid, ga.display_name(author), content, now)
            return
        question = ga.resolve_command_alias(content, cfg.command_aliases) or content
        text = question
        if not question.lstrip().startswith("/"):  # slash commands: no context, not remembered as chat
            text = ga.with_context(question, self._ga_chat.recent(group_openid, cfg.chat_context_messages, now))
            self._ga_chat.open_window(group_openid, member, cfg.chat_window_seconds, now)
            self._ga_chat.record(group_openid, ga.display_name(author), question, now)
            text = await self._ga_with_kb(question, text)
        await super()._handle_group_message(d, msg_id, text, author, timestamp)

    async def _ga_with_kb(self, question: str, text: str) -> str:
        """*text* plus the knowledge-base block for *question* (issue #16), or *text* unchanged. The
        question is looked up with API keys masked; a failure never blocks the answer."""
        try:
            block = await self._kb.fetch_context_block(ga.redact_secrets(question))
        except Exception:
            logger.exception("[%s] [KB] lookup crashed; answering without it", self._log_tag)
            block = ""
        return f"{text}\n\n{block}" if block else text

    @staticmethod
    def _ga_question(text: Any) -> str:
        """The bare question of an agent turn: no chat context above it, no snippets below it."""
        return ga.question_part(kb.strip_kb_context(str(text or "")))

    _GA_SELF_CHECK_GAP = 2.0  # seconds between groups; bot_state allows 30 requests a minute

    async def _ga_self_check(self, *, manual: bool = False) -> str:
        """Check the bot's settings in every configured group (``bot_state``, issue #42): admin role,
        proactive messages, message scope. One INFO line when all is well. An automatic run (READY,
        GROUP_MSG_REJECT / RECEIVE) tells the owner only when the problems changed since the last
        reminder (fingerprint on disk); *manual* (the owner's 自检) always returns the report."""
        async with self._ga_self_check_lock:
            cfg = self._ga_config()
            if not cfg.active:
                return "机器人自检：没有配置群主或群，跳过。"
            results = []
            for i, group_openid in enumerate(sorted(cfg.groups)):
                if i:
                    await asyncio.sleep(self._GA_SELF_CHECK_GAP)
                state, error = None, ""
                try:
                    state = await self._api_request("GET", f"/v2/groups/{quote(group_openid, safe='')}/bot_state")
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                if isinstance(state, dict):
                    self._ga_bot_ids[group_openid] = str(state.get("member_openid") or "")
                    logger.info("[%s] Group %s message setting: %s", self._log_tag, group_openid,
                                state.get("recv_msg_setting", "?"))
                problems = ga.check_bot_state(state, error, want_all_messages=cfg.chat_window_seconds > 0)
                results.append((group_openid, await self._ga_group_label(group_openid), problems))
            if cfg.admin_group:  # issue #62: only "主动在群聊内发言" matters there
                if results:
                    await asyncio.sleep(self._GA_SELF_CHECK_GAP)
                state, error = None, ""
                try:
                    state = await self._api_request("GET",
                                                    f"/v2/groups/{quote(cfg.admin_group, safe='')}/bot_state")
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                if isinstance(state, dict):
                    self._ga_bot_ids[cfg.admin_group] = str(state.get("member_openid") or "")
                results.append((cfg.admin_group,
                                f"{ga.ADMIN_GROUP_LABEL} {await self._ga_group_label(cfg.admin_group)}",
                                ga.check_admin_group_state(state, error)))
            bad = [(g, problems) for g, _label, problems in results if problems]
            if bad:
                logger.warning("[%s] Self-check: %d of %d groups need attention: %s", self._log_tag, len(bad),
                               len(results), "; ".join(f"{g}={','.join(p.key for p in problems)}"
                                                       for g, problems in bad))
            else:
                logger.info("[%s] Self-check: %d groups OK", self._log_tag, len(results))
            fingerprint = ga.self_check_fingerprint(results)
            previous = self._ga_self_check_store.load()
            if not manual and previous.get("fingerprint") != fingerprint and (bad or previous.get("problems")):
                if not await self._ga_notify(ga.format_self_check_report(results, recovered=not bad),
                                             what="Self-check report"):
                    # Not saved: the next automatic run (READY, GROUP_MSG_*) tries the reminder again.
                    logger.warning("[%s] Self-check: could not tell the owner, will retry next time", self._log_tag)
                    return ""
            try:
                self._ga_self_check_store.save(fingerprint, bool(bad))
            except Exception as exc:
                logger.warning("[%s] Self-check: could not save the result: %s", self._log_tag, exc)
            if manual:
                return ga.format_self_check_report(results, manual=True)
            return ""

    async def _ga_on_msg_setting_change(self, d: dict) -> None:
        logger.info("[%s] Message setting changed in group_openid=%s; checking again", self._log_tag,
                    d.get("group_openid", ""))
        await self._ga_self_check()

    async def _ga_bot_openid(self, group_openid: str) -> str:
        """The bot's own member_openid in *group_openid* (GET /v2/groups/{id}/bot_state), cached."""
        if group_openid not in self._ga_bot_ids:
            try:
                data = await self._api_request("GET", f"/v2/groups/{quote(group_openid, safe='')}/bot_state")
            except Exception as exc:
                logger.debug("[%s] bot_state lookup failed for %s: %s", self._log_tag, group_openid, exc)
                return ""
            self._ga_bot_ids[group_openid] = str((data or {}).get("member_openid") or "")
            logger.info("[%s] Group %s message setting: %s", self._log_tag, group_openid,
                        (data or {}).get("recv_msg_setting", "?"))
        return self._ga_bot_ids[group_openid]

    async def _ingest(self, d, msg_id, content, attachments, timestamp, *, chat_id, qq_chat_type,
                      verbose=False, **source_kwargs) -> None:
        """Private chats carry the persona key (see DM_PERSONA_KEY). API keys (``sk-...``) are masked
        before a message reaches Hermes (issue #23): the text, the quoted message and the raw event
        Hermes keeps, so a key a user pastes by mistake is not stored in the session or sent to the
        model. Logs only how many were masked."""
        if qq_chat_type == "c2c":
            source_kwargs.setdefault("parent_chat_id", DM_PERSONA_KEY)
        clean_d, in_event = ga.redact_event(d) if isinstance(d, dict) else (d, 0)
        if isinstance(clean_d, dict):
            clean_d = _neutralize_kb_tags_in_event(clean_d)
        # The text is the event's content (maybe without the @-prefix): count it once, plus the quote.
        in_quote = in_event - (ga.count_secrets(d.get("content")) if isinstance(d, dict) else 0)
        masked = ga.count_secrets(content) + in_quote
        if masked:
            logger.info("[%s] Masked %d API key(s) in a %s message before handing it over", self._log_tag,
                        masked, qq_chat_type)
        await super()._ingest(clean_d, msg_id, ga.redact_secrets(content), attachments, timestamp, chat_id=chat_id,
                              qq_chat_type=qq_chat_type, verbose=verbose, **source_kwargs)

    async def _handle_c2c_message(self, d, msg_id, content, author, timestamp) -> None:
        content = kb.neutralize_tags(content)  # nobody may fake a <kb_context> block (persona rule 11)
        content = ga.resolve_command_alias(content, self._ga_config().command_aliases) or content
        user_openid = str(author.get("user_openid", ""))
        cfg = self._ga_config()
        is_owner = bool(cfg.active and user_openid and user_openid == cfg.owner_openid
                        and self._is_dm_intake_allowed(user_openid))
        command = ga.parse_owner_command(content)
        if command is not None and is_owner:
            await self._ga_run_owner_command(command, user_openid, msg_id)
            return
        if is_owner and ga.is_learned_list_command(content):
            await self._ga_reply_owner(user_openid, ga.format_learned_list(self._ga_learned.recent()), msg_id)
            return
        if is_owner and ga.parse_unlearn_command(content) is not None:  # before tickets: it may quote one (#86 review)
            await self._ga_reply_owner(user_openid, await self._ga_unlearn(ga.parse_unlearn_command(content), "owner"),
                                       msg_id)
            return
        decision = ga.parse_candidate_command(content) if is_owner else None
        if decision is not None:  # 确认入库 C / 不入库 C (#99)
            logger.info("[%s] Owner candidate %s %d", self._log_tag, decision[0], decision[1])
            await self._ga_candidate_text(decision[0], decision[1], f"owner_dm:{user_openid}", "群主", user_openid,
                                          self._ga_message_responder(("c2c", user_openid), msg_id))
            return
        question = qd.command(content) if is_owner else None
        if question:
            await self._ga_question_command(question, "群主", self._ga_message_responder(("c2c", user_openid), msg_id),
                                            None if cfg.admin_group else msg_id)
            return
        ticket = ga.parse_ticket_command(content, ga.quoted_text(d)) if is_owner else None
        if ticket is not None:
            logger.info("[%s] Owner ticket command (not sent to agent): %s %d", self._log_tag, ticket.op,
                        ticket.number)
            target = ("c2c", user_openid)
            await self._ga_ticket_command(ticket, "群主", self._ga_message_responder(target, msg_id),
                                          preview_reply_to=None if cfg.admin_group else msg_id)
            return
        if is_owner and ga.is_self_check_command(content):
            logger.info("[%s] Owner self-check command intercepted (not sent to agent)", self._log_tag)
            await self._ga_reply_owner(user_openid, await self._ga_self_check(manual=True), msg_id)
            return
        if is_owner and ga.is_leaves_command(content):
            logger.info("[%s] Owner leaves command intercepted (not sent to agent)", self._log_tag)
            await self._ga_send_leaves(("c2c", user_openid), msg_id)
            return
        if is_owner and ga.is_blacklist_command(content):
            logger.info("[%s] Owner blacklist command intercepted (not sent to agent)", self._log_tag)
            await self._ga_reply_owner(user_openid, await self._ga_blacklist_reply(), msg_id)
            return
        if is_owner and ga.is_spam_stats_command(content):
            logger.info("[%s] Owner spam stats command intercepted (not sent to agent)", self._log_tag)
            await self._ga_reply_owner(user_openid, await self._ga_spam_stats_reply(), msg_id)
            return
        if is_owner and await self._ga_broadcast_step(cfg, content, ("c2c", user_openid), user_openid, "群主",
                                                      msg_id):
            return
        if await self._ga_wakeup_intake(cfg, user_openid, content, msg_id):
            return
        if user_openid and self._is_dm_intake_allowed(user_openid) \
                and ga.nothing_to_read(content, bool(d.get("attachments"))):
            # Issue #87, private chats too: only a face / emoji / 「暂不能查看该消息内容」 -> ask again, no model call
            logger.info("[%s] Private message with nothing to read not answered: user=%s", self._log_tag,
                        user_openid[:8])
            try:
                await self._send_c2c_text(user_openid, ga.NOTHING_TO_READ_REPLY, reply_to=msg_id)
            except Exception as exc:
                logger.warning("[%s] Could not ask for the private message again: %s", self._log_tag, exc)
            return
        if content and not content.lstrip().startswith("/") and self._kb.enabled \
                and user_openid and self._is_dm_intake_allowed(user_openid):
            content = await self._ga_with_kb(content, content)
        await super()._handle_c2c_message(d, msg_id, content, author, timestamp)

    # ── No server files in replies ──
    # Hermes uploads any server file a reply names (a bare absolute path, or a MEDIA:<path> tag) as an
    # attachment, unless it is on a short system/credential denylist. The plugin's own data files
    # (tickets, join requests, reject list) are not on that list, and this bot never needs to send a
    # local file (guide cards use URLs). So a reply never carries one: the path or tag is taken out of
    # the text and nothing is uploaded. Seen 12-19: the model wrote a user's cached screenshot path in
    # raw tool-call markup and the screenshot went back to the user.

    @staticmethod
    def extract_media(content: str) -> tuple[list, str]:
        found, cleaned = QQAdapter.extract_media(content)
        if found:
            logger.warning("Reply named %d MEDIA file(s); not delivered", len(found))
        return [], cleaned

    @staticmethod
    def extract_local_files(content: str) -> tuple[list, str]:
        found, cleaned = QQAdapter.extract_local_files(content)
        if found:
            logger.warning("Reply named %d local file(s); not delivered", len(found))
        return [], cleaned

    _GA_FOLLOWUPS_KEY = "_ga_followups"
    _GA_FEEDBACK_KEY = "_ga_feedback"

    async def send_final_ledgered(self, event, session_key, text_content, metadata, *, reply_to,
                                  is_ephemeral_response=False):
        """Final agent answers only: pick "猜你想问" prompts (issue #9) and hand them to ``send``
        through *metadata*. Slash-command replies (the question starts with "/"), ephemeral
        replies, and everything sent outside this path (review notices, welcome, system notices)
        get none. The answer text itself is never changed, except that a Hermes failure reply is
        swapped for a short Chinese one (issue #80, ``_ga_send_failure_reply``)."""
        detail = ga.failure_detail(text_content) if text_content else None
        if detail is not None:
            return await self._ga_send_failure_reply(event, session_key, text_content, detail, metadata,
                                                     reply_to, is_ephemeral_response)
        source = getattr(event, "source", None)
        if getattr(source, "chat_type", "") == "group" and text_content and not ga.is_refusal(text_content):
            # a refusal is not kept as context (issue #87): seen above the next question, it invites another
            self._ga_chat.record(str(source.chat_id), BOT_SPEAKER, kb.neutralize_tags(text_content), time.time())
        try:
            prompts = self._ga_followup_prompts(self._ga_question(getattr(event, "text", "")), text_content,
                                                is_ephemeral_response)
            if prompts:
                metadata = {**(metadata or {}), self._GA_FOLLOWUPS_KEY: prompts}
        except Exception:
            logger.exception("[%s] Follow-up suggestions failed; sending the answer without them", self._log_tag)
        feedback = None
        try:
            feedback = self._ga_feedback_for(event, text_content, is_ephemeral_response)
            if feedback:
                metadata = {**(metadata or {}), self._GA_FEEDBACK_KEY: feedback}
        except Exception:
            logger.exception("[%s] Feedback buttons failed; sending the answer without them", self._log_tag)
        result = await super().send_final_ledgered(event, session_key, text_content, metadata, reply_to=reply_to,
                                                   is_ephemeral_response=is_ephemeral_response)
        if not is_ephemeral_response and result[0].success:
            try:
                cfg = self._ga_config()
                if cfg.question_digest and text_content:
                    text = getattr(event, "text", "") or ""
                    self._ga_question_log.append(cfg, source, self._ga_question(text), text_content,
                                                 "<kb_context>" in text, feedback[0] if feedback else "", time.time())
            except Exception as exc:
                logger.warning("Question log: append failed (%s)", type(exc).__name__)
            await self._ga_send_guide_card(event, text_content, reply_to)
        return result

    async def _ga_send_guide_card(self, event, answer: str, reply_to: Optional[str]) -> None:
        """Issue #6: when *answer* cites a configured tutorial, one 图文卡片 after it (passive reply to the
        same question; no card without a message id, for slash commands, or within the cooldown for
        the same page in the same chat). A failed card is only logged; the answer is already out."""
        rules = self._ga_config().guide_cards
        source = getattr(event, "source", None)
        chat_type = getattr(source, "chat_type", "")
        chat_id = str(getattr(source, "chat_id", "") or "")
        if (rules is None or not reply_to or chat_type not in ("group", "dm", "c2c") or not chat_id
                or self._ga_question(getattr(event, "text", "")).lstrip().startswith("/")):
            return
        picked = ga.pick_guide_card(answer, rules)
        if picked is None:
            return
        card, url = picked
        key, now = (chat_id, ga.doc_key(card.url)), time.time()
        if key in self._ga_cards_pending or now - self._ga_cards_sent.get(key, 0.0) < rules.cooldown_seconds:
            return
        kind = "group" if chat_type == "group" else "c2c"
        body = {"msg_type": 8, "msg_id": reply_to, "msg_seq": self._next_msg_seq(reply_to),
                "card": ga.guide_card_body(card, url, rules.cover)}
        self._ga_cards_pending.add(key)
        try:
            await self._post_message(self._messages_path(kind, chat_id), body)
        except Exception as exc:
            logger.warning("[%s] Guide card for %s to %s=%s failed: %s", self._log_tag, ga.doc_key(card.url), kind,
                           chat_id[:8], exc)
            return
        finally:
            self._ga_cards_pending.discard(key)
        self._ga_cards_sent[key] = time.time()
        if len(self._ga_cards_sent) > 2000:  # keep the map small: drop entries past any cooldown
            self._ga_cards_sent = {k: t for k, t in self._ga_cards_sent.items() if now - t < rules.cooldown_seconds}
        logger.info("[%s] Guide card sent: %s to %s=%s", self._log_tag, ga.doc_key(card.url), kind, chat_id[:8])

    async def _ga_send_failure_reply(self, event, session_key, failure_text: str, detail: str, metadata,
                                     reply_to, is_ephemeral_response):
        """A failed turn (issue #80): the customer gets a short Chinese reply, the failure copy goes to
        the log only (secrets masked), and the owner (or the admin group) hears about it, once per kind
        per ``FAILURE_NOTICE_SECONDS``. Not remembered as chat context; no buttons."""
        source = getattr(event, "source", None)
        chat_id = str(getattr(source, "chat_id", source) or "")
        group = getattr(source, "chat_type", "") == "group" or self._guess_chat_type(chat_id) == "group"
        image = any(str(t or "").startswith("image") for t in getattr(event, "media_types", None) or [])
        logger.warning("[%s] Model failure reply replaced for %s=%s%s: %s", self._log_tag,
                       "group" if group else "c2c", chat_id[:8], " (question had an image)" if image else "",
                       ga.excerpt(detail or failure_text, 300))
        result = await super().send_final_ledgered(event, session_key, ga.failure_reply(group=group, image=image),
                                                   metadata, reply_to=reply_to,
                                                   is_ephemeral_response=is_ephemeral_response)
        try:
            await self._ga_failure_notice(ga.failure_kind(detail, failure_text, image), chat_id, group, detail)
        except Exception:
            logger.exception("[%s] Model failure notice failed", self._log_tag)
        return result

    async def _ga_failure_notice(self, kind: str, chat_id: str, group: bool, detail: str) -> None:
        now = time.monotonic()
        last = self._ga_failure_noticed.get(kind)
        if last is not None and now - last < ga.FAILURE_NOTICE_SECONDS:
            return
        self._ga_failure_noticed[kind] = now
        where = await self._ga_group_label(chat_id) if group else f"私聊（openid 前 8 位 {chat_id[:8]}）"
        await self._ga_notify(ga.format_failure_notice(kind, where, detail), what="Model failure notice")

    def _ga_feedback_for(self, event, answer: str, ephemeral: bool) -> Optional[tuple]:
        """``(qa_id, allowed openids)`` for a final group or private answer (#5, #114), else None.
        Only the asker and the owner may click; slash commands and ephemeral replies get none."""
        source = getattr(event, "source", None)
        question = self._ga_question(getattr(event, "text", ""))
        chat_type = getattr(source, "chat_type", "")
        if (ephemeral or chat_type not in ("group", "dm") or not answer or not answer.strip()
                or not question.strip() or question.lstrip().startswith("/")):
            return None
        chat_id, member = str(source.chat_id or ""), str(getattr(source, "user_id", "") or "")
        if not chat_id or not member:
            return None
        owner = self._ga_config().owner_openid
        # Hermes uses "dm" for both C2C and guild DMs. Only C2C is addressed by user openid.
        private = chat_type == "dm"
        if private and (member == owner or chat_id != member or self._guess_chat_type(chat_id) != "c2c"):
            return None
        raw = getattr(event, "raw_message", None)
        name = ga.display_name(raw.get("author")) if isinstance(raw, dict) else ""
        msg_idx = ga.message_scene_index(raw) if isinstance(raw, dict) else ""
        qa_id = self._ga_support.add("" if private else chat_id, member, name, question, answer, time.time(),
                                     msg_id=str(getattr(event, "message_id", "") or ""),
                                     scene="c2c" if private else "group", msg_idx=msg_idx)
        return qa_id, [member, owner]

    def _ga_followup_prompts(self, question: str, answer: str, ephemeral: bool) -> list:
        if ephemeral or not answer or not answer.strip() or question.lstrip().startswith("/"):
            return []
        rules = self._ga_config().followups
        return ga.pick_followup_prompts(question, answer, rules) if rules else []

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None):
        content = self._ga_mask_outgoing(chat_id, content)  # before chunking: a key on a chunk edge too
        meta = metadata if isinstance(metadata, dict) else {}
        prompts, feedback = meta.get(self._GA_FOLLOWUPS_KEY), meta.get(self._GA_FEEDBACK_KEY)
        chat_type = self._guess_chat_type(chat_id)
        rows = (ga.followup_keyboard(prompts).get("content", {}).get("rows", []) if prompts else [])
        if feedback:
            rows = rows + [ga.feedback_row(*feedback, private=chat_type == "c2c")]
        keyboard = {"content": {"rows": rows}} if rows else {}
        if not keyboard or chat_type not in ("group", "c2c") or not content or not content.strip():
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if not await self._ensure_connected():
            return self._NOT_CONNECTED
        chunks = self.truncate_message(self.format_message(content), self.MAX_MESSAGE_LENGTH)
        result = None
        for chunk in chunks[:-1]:  # same as the bundled send(); the buttons go on the last chunk
            result = await self._send_chunk(chat_id, chunk, reply_to)
            if not result.success:
                return result
            reply_to = None
        sender = self._text_sender(chat_type, keyboard_ok=True)
        try:
            return await sender(chat_id, chunks[-1], reply_to, keyboard=_Keyboard(keyboard))
        except Exception as exc:  # e.g. buttons not allowed here: never lose the answer for them
            logger.warning("[%s] Answer with buttons to %s failed (%s); sending without buttons",
                           self._log_tag, chat_id, exc)
        return await self._send_chunk(chat_id, chunks[-1], reply_to)

    def _ga_mask_outgoing(self, chat_id: str, content: Any) -> Any:
        """Mask API keys (``sk-...``) in every text the bot sends (issue #52). Inbound text is
        masked in ``_ingest`` (#23), but Hermes adds the description of a user's screenshot after
        that, so a key in a screenshot can reach the model and be repeated in its answer. Logs only
        how many were masked."""
        if not isinstance(content, str) or "sk-" not in content:
            return content
        masked = ga.count_secrets(content)
        if not masked:
            return content
        logger.info("[%s] Masked %d API key(s) in an outgoing message%s", self._log_tag, masked,
                    f" to {chat_id}" if chat_id else "")
        return ga.redact_secrets(content)

    # ── Event handlers ──

    # ── Quote the question in passive replies (issue #11) ──

    def _build_text_body(self, content: str, reply_to: Optional[str] = None) -> dict[str, Any]:
        """Passive replies quote the message they answer (``ignore_get_message_error``: still sent
        when that message was recalled). The bundled body adds message_reference only without
        markdown; if QQ ever refuses it with markdown, ``_send_text_to`` drops it.

        ``message_id`` is the event's message id (``ROBOT1.0_…``), not the ``REFIDX_…`` msg_idx the
        API docs describe: checked by hand (issue #43), the quote shows above the answer in group and
        private chats on Mac QQ (2026-12-08) and iOS QQ (2026-12-09). If it stops showing, switch to
        the msg_idx from the event's ``message_scene.ext`` (plan in #43)."""
        body = super()._build_text_body(self._ga_mask_outgoing("", content), reply_to)
        if reply_to and self._ga_quote_ok and "message_reference" not in body:
            body["message_reference"] = {"message_id": reply_to, "ignore_get_message_error": True}
        return body

    async def _send_text_to(self, chat_type, target_id, content, reply_to=None, keyboard=None):
        try:
            return await super()._send_text_to(chat_type, target_id, content, reply_to, keyboard)
        except Exception as exc:
            if not (reply_to and self._ga_quote_ok and "[400]" in str(exc)):
                raise
            self._ga_quote_ok = False  # try once without the quote; if that works, stop quoting
            try:
                result = await super()._send_text_to(chat_type, target_id, content, reply_to, keyboard)
            except Exception:
                self._ga_quote_ok = True  # the quote was not the problem
                raise
            logger.warning("[%s] QQ refused a quoted reply (%s); replies are sent without quoting from now on",
                           self._log_tag, exc)
            return result

    async def _ga_on_add_robot(self, d: dict) -> None:
        logger.info("[%s] Bot added to group: group_openid=%s op_member_openid=%s",
                    self._log_tag, d.get("group_openid", ""), d.get("op_member_openid", ""))

    _GA_AUTO_APPROVE_RETRY_DELAY = 2.5  # seconds

    async def _ga_on_join_request(self, d: dict) -> None:
        group_openid = str(d.get("group_openid") or "")
        member_openid = str(d.get("member_openid") or "")
        cfg = self._ga_config()
        if not cfg.covers(group_openid):
            logger.info("[%s] GROUP_JOIN_REQUEST ignored (group not configured): group_openid=%s member_openid=%s",
                        self._log_tag, group_openid, member_openid)
            return
        key = ga.request_key(d)
        # The startup sync and a live (or replayed) event can carry the same application; handle it once.
        if key and self._dedup.is_duplicate(f"group-admin-request:{key}"):
            logger.debug("[%s] Join request from member_openid=%s already handled", self._log_tag, member_openid)
            return
        self._ga_remember_name(group_openid, member_openid, ga.display_name(d))
        ban_number = self._ga_blacklist.find(member_openid) if member_openid != cfg.owner_openid else None
        if ban_number is not None:  # issue #66: before everything else, open groups included
            if d.get("auto_approved") is not None:
                await self._ga_warn_auto_approved_banned(cfg, d, ban_number)
            else:
                await self._ga_auto_reject_banned(cfg, d, ban_number)
            return
        open_group = cfg.is_open(group_openid)
        decision = ga.decide_join_request(d, cfg.order_prefix, cfg.order_max_age_days, cfg.reject_keywords,
                                          open_group)
        reject_index = ga.find_reject(d, cfg.reject_keywords)
        if decision == ga.ALREADY_APPROVED:
            strategy = (d.get("auto_approved") or {}).get("strategy_id", "") if isinstance(
                d.get("auto_approved"), dict) else ""
            logger.info("[%s] Join request already auto-approved by platform: group_openid=%s member_openid=%s "
                        "strategy_id=%s", self._log_tag, group_openid, member_openid, strategy)
            if reject_index is not None:
                await self._ga_warn_auto_approved_reject(cfg, d, reject_index)
            return
        if decision == ga.REJECT:
            await self._ga_auto_reject(cfg, d, reject_index)
            return
        if decision == ga.APPROVE:
            for attempt in range(2):
                try:
                    await self._ga_review(group_openid, member_openid, d.get("join_request_id"), "approve")
                    break
                except Exception as exc:
                    server_error = isinstance(exc, _ReviewHTTPError) and 500 <= exc.status <= 599
                    retryable = server_error or isinstance(exc, (httpx.TimeoutException, httpx.TransportError))
                    if attempt == 0 and retryable:
                        await asyncio.sleep(self._GA_AUTO_APPROVE_RETRY_DELAY)
                        continue
                    # Issue #105: report the final QQ error, not "no recent order number".
                    detail = str(exc) or type(exc).__name__
                    retried = " (retried once)" if attempt else ""
                    logger.warning("[%s] Auto approval failed for member_openid=%s (%s)%s; forwarding to owner",
                                   self._log_tag, member_openid, detail, retried)
                    error = detail[:80]
                    passed = "开放审批的群" if open_group else "订单号有效"
                    await self._ga_forward_to_owner(
                        cfg, d, f"auto approval failed: {error}{retried}",
                        note_for=lambda n: ga.format_auto_approve_failed_note(n, passed, error))
                    return
            logger.info("[%s] Join request approved by %s%s: group_openid=%s member_openid=%s",
                        self._log_tag, "open group" if open_group else "recent order",
                        " after 1 retry" if attempt else "", group_openid, member_openid)
            self._ga_pending.discard_member(group_openid, member_openid)
            return
        reason = "risk_tips" if str(d.get("risk_tips") or "").strip() else "no recent order number"
        await self._ga_forward_to_owner(cfg, d, reason)

    _GA_SYNC_PAGE_SIZE = 100  # API maximum
    _GA_SYNC_MAX_PAGES = 20
    _GA_SYNC_GROUP_GAP = 0.2  # seconds between groups, to stay clear of rate limits

    async def _ga_sync_pending_join_requests(self) -> None:
        """After READY / RESUMED: fetch every configured group's unhandled join requests
        (``GET /v2/groups/{group}/join_request_list``) and run each through the normal decision
        chain. Applications already pending (same member and apply_at; join_request_id differs per
        fetch) are skipped, so the owner is not notified again. A failing group is logged and skipped."""
        try:
            cfg = self._ga_config()
            if not cfg.active:
                return
            for i, group_openid in enumerate(sorted(cfg.groups)):
                if i:
                    await asyncio.sleep(self._GA_SYNC_GROUP_GAP)
                try:
                    items = await self._ga_fetch_join_requests(group_openid)
                except Exception as exc:
                    logger.warning("[%s] Join request sync failed for group_openid=%s: %s",
                                   self._log_tag, group_openid, exc)
                    continue
                handled = skipped = 0
                for item in items:
                    d = {**item, "group_openid": group_openid}  # list items carry no group_openid
                    number = self._ga_pending.find_request(ga.entry_from_event(d))
                    if number is not None:  # owner already has it; keep the newest request id
                        self._ga_pending.refresh_request_id(number, str(d.get("join_request_id") or ""))
                        skipped += 1
                        continue
                    handled += 1
                    try:
                        await self._ga_on_join_request(d)
                    except Exception:
                        logger.exception("[%s] Synced join request failed: group_openid=%s member_openid=%s",
                                         self._log_tag, group_openid, d.get("member_openid", ""))
                logger.info("[%s] Join request sync: group_openid=%s fetched=%d handled=%d already_pending=%d",
                            self._log_tag, group_openid, len(items), handled, skipped)
        finally:
            self._ga_sync_running = False

    async def _ga_fetch_join_requests(self, group_openid: str) -> list:
        items: list = []
        cursor = ""
        for _ in range(self._GA_SYNC_MAX_PAGES):
            path = f"/v2/groups/{quote(group_openid, safe='')}/join_request_list?limit={self._GA_SYNC_PAGE_SIZE}"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            data = await self._api_request("GET", path) or {}
            page = data.get("list") or []
            items += [item for item in page if isinstance(item, dict)]
            next_cursor = str(data.get("next_cursor") or "")
            if not next_cursor or next_cursor == cursor or not page:
                return items
            cursor = next_cursor
        logger.warning("[%s] Join request sync for group_openid=%s stopped after %d pages",
                       self._log_tag, group_openid, self._GA_SYNC_MAX_PAGES)
        return items

    async def _ga_auto_reject(self, cfg: ga.GroupAdminConfig, d: dict, index: int) -> None:
        """Decline (no blacklist), drop any pending entry, tell the owner. On API failure the request
        goes to the owner instead, never approved. Logs carry the list position, not the item."""
        entry = await self._ga_entry(d)
        group_openid, member_openid = entry["group_openid"], entry["member_openid"]
        item = cfg.reject_keywords[index]
        try:
            await self._ga_review(group_openid, member_openid, d.get("join_request_id"), "decline",
                                  reject_reason=ga.AUTO_REJECT_REASON)
        except Exception as exc:
            logger.warning("[%s] Auto-reject failed for member_openid=%s (reject list #%d, %s); forwarding to owner",
                           self._log_tag, member_openid, index + 1, exc)
            await self._ga_forward_to_owner(cfg, d, f"reject list #{index + 1}, auto-reject failed",
                                            note_for=lambda n: f"命中拒绝名单：{item}\n命中拒绝名单，自动拒绝失败，请回复 拒绝 {n}")
            return
        cleared = self._ga_pending.discard_member(group_openid, member_openid)
        logger.info("[%s] Join request auto-rejected (reject list #%d): group_openid=%s member_openid=%s%s",
                    self._log_tag, index + 1, group_openid, member_openid,
                    f" (pending #{cleared} cleared)" if cleared is not None else "")
        text = ga.format_reject_notice(entry, item, await self._ga_group_label(group_openid))
        await self._ga_notify(text, what=f"Auto-reject notice for member_openid={member_openid}")

    async def _ga_warn_auto_approved_reject(self, cfg: ga.GroupAdminConfig, d: dict, index: int) -> None:
        """QQ let someone on the reject list in. Ask the owner, with [踢出] [踢出并拉黑] [忽略] buttons
        (issue #7); nothing is removed until the owner picks one. Logs only the list number."""
        entry = await self._ga_entry(d)
        number = 0
        if entry["group_openid"] and entry["member_openid"] and entry["member_openid"] != cfg.owner_openid:
            number = self._ga_kicks.add(entry["group_openid"], entry["member_openid"], entry["username"], index)
        logger.warning("[%s] Auto-approved join request hits reject list #%d: group_openid=%s member_openid=%s; "
                       "owner asked to choose (removal #%d)", self._log_tag, index + 1, entry["group_openid"],
                       entry["member_openid"], number)
        text = ga.format_auto_approved_reject_notice(entry, cfg.reject_keywords[index],
                                                     await self._ga_group_label(entry["group_openid"]), number)
        await self._ga_notify(text, self._ga_kick_keyboard(number) if number else None,
                              what=f"Removal #{number} notice")

    async def _ga_auto_reject_banned(self, cfg: ga.GroupAdminConfig, d: dict, ban_number: int) -> None:
        """A blacklisted member applied (issue #66): decline, tell the owner. On API failure the
        request goes to the owner instead, never approved."""
        entry = await self._ga_entry(d)
        group_openid, member_openid = entry["group_openid"], entry["member_openid"]
        try:
            await self._ga_review(group_openid, member_openid, d.get("join_request_id"), "decline",
                                  reject_reason=ga.AUTO_REJECT_REASON)
        except Exception as exc:
            logger.warning("[%s] Auto-reject failed for member_openid=%s (blacklist #%d, %s); forwarding to owner",
                           self._log_tag, member_openid, ban_number, exc)
            await self._ga_forward_to_owner(cfg, d, f"blacklist #{ban_number}, auto-reject failed",
                                            note_for=lambda n: f"在机器人黑名单里（编号 {ban_number}），"
                                                               f"自动拒绝失败，请回复 拒绝 {n}")
            return
        cleared = self._ga_pending.discard_member(group_openid, member_openid)
        logger.info("[%s] Join request auto-rejected (blacklist #%d): group_openid=%s member_openid=%s%s",
                    self._log_tag, ban_number, group_openid, member_openid,
                    f" (pending #{cleared} cleared)" if cleared is not None else "")
        text = ga.format_banned_reject_notice(entry, ban_number, await self._ga_group_label(group_openid))
        await self._ga_notify(text, what=f"Auto-reject notice for member_openid={member_openid}")

    async def _ga_warn_auto_approved_banned(self, cfg: ga.GroupAdminConfig, d: dict, ban_number: int) -> None:
        """QQ let a blacklisted member in (issue #66): same [踢出] [踢出并拉黑] [忽略] notice as #7."""
        entry = await self._ga_entry(d)
        number = 0
        if entry["group_openid"] and entry["member_openid"]:
            number = self._ga_kicks.add(entry["group_openid"], entry["member_openid"], entry["username"], -1)
        logger.warning("[%s] Auto-approved join request is on the blacklist #%d: group_openid=%s member_openid=%s; "
                       "owner asked to choose (removal #%d)", self._log_tag, ban_number, entry["group_openid"],
                       entry["member_openid"], number)
        text = ga.format_auto_approved_banned_notice(entry, ban_number,
                                                     await self._ga_group_label(entry["group_openid"]), number)
        await self._ga_notify(text, self._ga_kick_keyboard(number) if number else None,
                              what=f"Removal #{number} notice")

    async def _ga_forward_to_owner(self, cfg: ga.GroupAdminConfig, d: dict, reason: str, note_for=None) -> None:
        entry = await self._ga_entry(d)
        number, is_new = self._ga_pending.upsert(entry)
        text = ga.format_owner_notice(number, entry, await self._ga_group_label(entry["group_openid"]),
                                      note=note_for(number) if note_for else "")
        logger.info("[%s] Join request #%d (%s, %s) forwarded to owner: group_openid=%s member_openid=%s",
                    self._log_tag, number, reason, "new" if is_new else "re-applied, same number",
                    entry["group_openid"], entry["member_openid"])
        await self._ga_notify(text, self._ga_review_keyboard(number), what=f"Join request #{number} notice")

    @staticmethod
    def _ga_review_keyboard(number: int) -> "_Keyboard":
        """[✅ 通过] [❌ 拒绝]: callback buttons in one group (a click greys the other), one click each.
        ``permission.type = 2`` (anyone): in production C2C, QQ rejects ``type = 0`` +
        ``specify_user_ids`` before any INTERACTION_CREATE is sent, even for the owner (issue #31).
        The notice goes only to the owner's DM or the admin group (issue #62), and ``_on_interaction``
        checks the click itself: ``scene == "c2c"`` with ``operator == owner_openid``, or
        ``scene == "group"`` in the admin group; a click from any other group gets code 4. Group
        feedback buttons keep ``type = 0`` (``feedback_row``), which works in groups."""
        def button(op: str, label: str, visited: str, style: int) -> dict:
            return {"id": op, "group_id": f"ga-{number}",
                    "render_data": {"label": label, "visited_label": visited, "style": style},
                    "action": {"type": 1, "data": ga.button_data(op, number), "click_limit": 1,
                               "permission": {"type": 2},
                               "unsupport_tips": f"请回复：通过 {number} / 拒绝 {number}"}}
        return _Keyboard({"content": {"rows": [{"buttons": [button("approve", "✅ 通过", "已通过", 1),
                                                            button("decline", "❌ 拒绝", "已拒绝", 0)]}]}})

    @staticmethod
    def _ga_kick_keyboard(number: int) -> "_Keyboard":
        """[🚫 踢出] [⛔ 踢出并拉黑] [忽略] for removal N (issue #7). Same rules as
        ``_ga_review_keyboard``: one group, one click, ``permission.type = 2`` with the operator (the
        owner's DM or the admin group) checked in ``_on_interaction``."""
        def button(op: str, label: str, visited: str, style: int) -> dict:
            return {"id": op, "group_id": f"ga-kick-{number}",
                    "render_data": {"label": label, "visited_label": visited, "style": style},
                    "action": {"type": 1, "data": ga.button_data(op, number), "click_limit": 1,
                               "permission": {"type": 2},
                               "unsupport_tips": f"请回复：踢出 {number} / 踢出拉黑 {number} / 忽略 {number}"}}
        return _Keyboard({"content": {"rows": [{"buttons": [button("kick", "🚫 踢出", "已踢出", 1),
                                                            button("ban", "⛔ 踢出并拉黑", "已踢出并拉黑", 1),
                                                            button("ignore", "忽略", "已忽略", 0)]}]}})

    async def _ga_on_member_add(self, d: dict) -> None:
        group_openid = str(d.get("group_openid") or "")
        member_openid = str(d.get("member_openid") or "")
        cfg = self._ga_config()
        if cfg.active and cfg.admin_group and group_openid == cfg.admin_group:
            await self._ga_on_admin_group_join(cfg, group_openid, member_openid)
            return
        if not cfg.covers(group_openid):
            logger.info("[%s] GROUP_MEMBER_ADD ignored (group not configured): group_openid=%s",
                        self._log_tag, group_openid)
            return
        self._ga_count_member_change(group_openid, "joined")
        if member_openid:  # for 群统计's "新人发言" (issue #46)
            self._ga_joined.pop((group_openid, member_openid), None)
            self._ga_joined[(group_openid, member_openid)] = time.time()
            while len(self._ga_joined) > ga.NEW_MEMBER_MAX:
                del self._ga_joined[next(iter(self._ga_joined))]
        cleared = self._ga_pending.discard_member(group_openid, member_openid)
        if cleared is not None:
            logger.info("[%s] Pending join request #%d cleared: member joined", self._log_tag, cleared)
        if member_openid and not self._ga_known_name(group_openid, member_openid):
            # QQ can no longer look the nickname up once the member has left (issue #66)
            self._ga_spawn(self._ga_nickname(group_openid, member_openid))
        text = cfg.welcome_text.strip()
        if not text:
            logger.info("[%s] No welcome_text configured; skipping welcome", self._log_tag)
            return
        if self._markdown_support and _OPENID_RE.match(member_openid):
            # Group @-mention syntax works in markdown messages only (QQ docs: 文本交互).
            text = f'<qqbot-at-user id="{member_openid}" /> {text}'
        if cfg.welcome_buttons:
            try:
                await self._send_group_text(group_openid, text,  # active message: no msg_id
                                            keyboard=_Keyboard(ga.welcome_keyboard(cfg.welcome_buttons)))
                logger.info("[%s] Welcome with buttons sent: group_openid=%s member_openid=%s",
                            self._log_tag, group_openid, member_openid)
                return
            except Exception as exc:  # e.g. custom buttons not enabled for this bot
                logger.warning("[%s] Welcome with buttons to group_openid=%s failed (%s); sending without buttons",
                               self._log_tag, group_openid, exc)
        try:
            await self._send_group_text(group_openid, text)  # active message: no msg_id
            logger.info("[%s] Welcome sent: group_openid=%s member_openid=%s",
                        self._log_tag, group_openid, member_openid)
        except Exception as exc:
            logger.warning("[%s] Welcome to group_openid=%s failed: %s", self._log_tag, group_openid, exc)

    async def _ga_on_admin_group_join(self, cfg: ga.GroupAdminConfig, group_openid: str, member_openid: str) -> None:
        """Someone joined the admin group (issue #62 review): they can approve, kick and blacklist from
        now on, so the owner hears about it in a private message (not in the group, which the newcomer
        reads). No welcome, no statistics."""
        if not member_openid or member_openid == cfg.owner_openid:
            return
        name = await self._ga_nickname(group_openid, member_openid)
        if name:
            self._ga_remember_name(group_openid, member_openid, name)
        if not cfg.owner_openid:
            logger.warning("[%s] Admin group: member=%s joined, no owner_openid to tell", self._log_tag,
                           member_openid[:8])
            return
        try:
            await self._send_c2c_text(cfg.owner_openid, ga.format_admin_group_join(name, member_openid))
            logger.info("[%s] Admin group: member=%s joined, owner told", self._log_tag, member_openid[:8])
        except Exception as exc:
            logger.warning("[%s] Admin group: member=%s joined, could not tell the owner: %s", self._log_tag,
                           member_openid[:8], exc)

    async def _ga_on_member_remove(self, d: dict) -> None:
        """Someone left or was removed (issues #66, #50): remember them for 最近退群, count the leave for
        群统计 and drop their pending removal, if any (there is nobody left to kick). Nothing is sent.
        user_openid may be empty in this event and is not used."""
        group_openid = str(d.get("group_openid") or "")
        member_openid = str(d.get("member_openid") or "")
        # #99: someone who left (or was removed from) the admin group loses the role their messages showed
        self._ga_roles.pop((group_openid, member_openid), None)
        if not self._ga_config().covers(group_openid) or not member_openid:
            logger.info("[%s] GROUP_MEMBER_REMOVE ignored (group not configured or no member): group=%s",
                        self._log_tag, group_openid[:8])
            return
        self._ga_count_member_change(group_openid, "left")
        try:
            left_at = float(d.get("timestamp"))
        except (TypeError, ValueError):
            left_at = time.time()
        number = self._ga_leaves.add(group_openid, member_openid, self._ga_known_name(group_openid, member_openid),
                                     left_at)
        logger.info("[%s] Member left: group=%s member=%s (leave #%d)",
                    self._log_tag, group_openid[:8], member_openid[:8], number)
        cleared = self._ga_kicks.discard_member(group_openid, member_openid)
        if cleared is not None:
            logger.info("[%s] Pending removal #%d cleared: member left", self._log_tag, cleared)

    def _ga_count_member_change(self, group_openid: str, change: str) -> None:
        """A join or leave for 群统计 (issue #50), only while spam_watch is on, like the messages."""
        if self._ga_config().spam_watch is None:
            return
        try:
            self._ga_spam_stats.record_member(group_openid, change, time.time())
        except Exception as exc:  # counting must never get in the way of the event itself
            logger.warning("[%s] Member count failed: %s", self._log_tag, exc)

    def _ga_remember_name(self, group_openid: str, member_openid: str, name: str) -> None:
        """Keep a nickname seen in an event, so 最近退群 can show it after the member left."""
        if not (group_openid and member_openid and name):
            return
        key = (group_openid, member_openid)
        self._ga_names.pop(key, None)
        self._ga_names[key] = (time.monotonic() + self._GA_NAME_TTL, name)
        while len(self._ga_names) > self._GA_NAME_CACHE_MAX:
            self._ga_names.pop(next(iter(self._ga_names)))

    def _ga_known_name(self, group_openid: str, member_openid: str) -> str:
        """A nickname seen before (expired cache entries still count: the person is the same), else
        the one stored with a pending request or removal, else ""."""
        hit = self._ga_names.get((group_openid, member_openid))
        if hit is not None and hit[1]:
            return hit[1]
        for store in (self._ga_pending, self._ga_kicks):
            for number in store.numbers():
                entry = store.get(number) or {}
                if entry.get("group_openid") == group_openid and entry.get("member_openid") == member_openid:
                    name = ga.clean_name(entry.get("username"))
                    if name:
                        return name
        return ""

    # ── Blacklist (issue #66) ──

    async def _ga_group_labels(self, entries) -> dict:
        return {g: await self._ga_group_label(g) for g in {str(e.get("group_openid") or "") for e in entries}}

    @staticmethod
    def _ga_leaves_keyboard(numbers) -> Optional["_Keyboard"]:
        """[⛔ 拉黑 N] per recent leave, two per row (at most 5 rows), same rules as the review buttons."""
        def button(number: int) -> dict:
            return {"id": f"bl-{number}", "group_id": f"ga-bl-{number}",
                    "render_data": {"label": f"⛔ 拉黑 {number}", "visited_label": f"已拉黑 {number}", "style": 0},
                    "action": {"type": 1, "data": ga.button_data("blacklist", number), "click_limit": 1,
                               "permission": {"type": 2}, "unsupport_tips": f"请回复：拉黑 {number}"}}
        numbers = list(numbers)[:2 * ga.MAX_BUTTON_ROWS]
        if not numbers:
            return None
        rows = [{"buttons": [button(n) for n in numbers[i:i + 2]]} for i in range(0, len(numbers), 2)]
        return _Keyboard({"content": {"rows": rows}})

    async def _ga_send_leaves(self, target: tuple, msg_id: str) -> None:
        """最近退群 with [⛔ 拉黑 N] buttons, to the owner's DM or the admin group (*target*)."""
        owner = self._ga_config().owner_openid
        rows = self._ga_leaves.recent(time.time())
        banned = {e["member_openid"]: self._ga_blacklist.find(e["member_openid"]) for _, e in rows}
        banned = {k: v for k, v in banned.items() if v is not None}
        text = ga.format_leaves(rows, await self._ga_group_labels([e for _, e in rows]), banned)
        keyboard = self._ga_leaves_keyboard(n for n, e in rows
                                            if e["member_openid"] not in banned and e["member_openid"] != owner)
        await self._ga_reply(target, text, msg_id, keyboard=keyboard)

    # ── Admin group (issue #62) ──

    async def _ga_admin_group_message(self, cfg: ga.GroupAdminConfig, group_openid: str, msg_id: str,
                                      content: str, author: dict, quoted: str = "", mentions=(),
                                      quote_only: bool = False) -> None:
        """An @-message in the admin group: the owner's commands, run for whoever sent them; anything
        else gets the command list. Nothing here reaches the agent. 公告 / 公告全体 / 移出黑名单 need
        the admin group's owner or an admin (issue #62 review); the rest is open to every member."""
        if author.get("bot"):
            return
        if not self._ga_author_fields_logged:  # which fields QQ sends, to check member_role (names only)
            self._ga_author_fields_logged = True
            logger.info("[%s] Admin group message author fields=%s", self._log_tag, sorted(author))
        member = str(author.get("member_openid") or "")
        self._ga_remember_role(group_openid, member, author)  # for button clicks (issue #83)
        text = self._ga_strip_mentions(content)
        target = ("group", group_openid)
        actor = await self._ga_actor(group_openid, member, author)
        by = f"admin group member={member[:8]}"
        # #86 review: an explicit command (删知识 N, 通过 N, 公告 …) is that command even when it quotes a
        # message about a ticket; only other words in a quote count as the reply to the ticket
        question = qd.command(text)
        if question:
            if not quote_only and await self._ga_manager_ok(group_openid, member, author, question[0], target, msg_id):
                await self._ga_question_command(question, actor, self._ga_message_responder(target, msg_id), msg_id)
            return
        explicit = ga.is_admin_group_command(text)
        ticket = ga.parse_ticket_command(text, quoted, strict=quote_only)
        if explicit and ticket is not None and ticket.quoted:
            ticket = None
        if quote_only and ticket is None and not explicit:
            return  # not @ing the bot: only a quoted reply to a ticket, or a command, is for us (issue #85)
        if ticket is not None:
            logger.info("[%s] Admin group ticket command: %s %d by member=%s", self._log_tag, ticket.op,
                        ticket.number, member[:8])
            may_answer, role = await self._ga_may_answer(group_openid, member, author)
            if may_answer:
                await self._ga_ticket_command(ticket, actor, self._ga_message_responder(target, msg_id),
                                              preview_reply_to=msg_id)
            elif quote_only:  # a plain member quoting a ticket to talk about it: just chat
                logger.info("[%s] Admin group ticket quote by a plain member ignored: member=%s", self._log_tag,
                            member[:8])
            else:
                logger.info("[%s] Admin group %s refused: member=%s role=%s", self._log_tag, ga.TICKET_SEND_WHAT,
                            member[:8], role or "unknown")
                await self._ga_reply(target, ga.format_manager_only(ga.TICKET_SEND_WHAT, role), msg_id)
            return
        decision = ga.parse_candidate_command(text)
        if decision is not None:
            # #99: a text message carries the sender's role as it is now, unlike a click
            if await self._ga_manager_ok(group_openid, member, author, "处理入库候选", target, msg_id):
                logger.info("[%s] Admin group candidate %s %d by member=%s", self._log_tag, decision[0], decision[1],
                            member[:8])
                await self._ga_candidate_text(decision[0], decision[1], f"admin_group:{group_openid}", actor, member,
                                              self._ga_message_responder(target, msg_id))
            return
        command = ga.parse_owner_command(text)
        if command is not None:
            logger.info("[%s] Admin group command (not sent to agent): %s %d by member=%s", self._log_tag,
                        command.word, command.number, member[:8])
            if command.op == "unblacklist" and not await self._ga_manager_ok(group_openid, member, author,
                                                                             "移出黑名单", target, msg_id):
                return
            reply = await self._ga_execute_owner_command(command, actor=actor, by=by)
            await self._ga_reply(target, ga.handled_by(actor, reply), msg_id)
            return
        request = ga.parse_broadcast_command(text)
        if request is not None and not await self._ga_manager_ok(
                group_openid, member, author, "公告全体" if request.at_all else "公告", target, msg_id):
            return
        if ga.is_guide_command(text):
            logger.info("[%s] Admin group guide command by member=%s", self._log_tag, member[:8])
            reply = ga.ADMIN_GROUP_GUIDE
        elif ga.is_self_check_command(text):
            reply = await self._ga_self_check(manual=True)
        elif ga.is_leaves_command(text):
            logger.info("[%s] Admin group leaves command by member=%s", self._log_tag, member[:8])
            await self._ga_send_leaves(target, msg_id)
            return
        elif ga.is_blacklist_command(text):
            reply = await self._ga_blacklist_reply()
        elif ga.is_learned_list_command(text):
            reply = ga.format_learned_list(self._ga_learned.recent())
        elif ga.parse_unlearn_command(text) is not None:
            if not await self._ga_manager_ok(group_openid, member, author, "删知识", target, msg_id):
                return
            reply = await self._ga_unlearn(ga.parse_unlearn_command(text), actor)
        elif ga.is_spam_stats_command(text):
            reply = await self._ga_spam_stats_reply()
        elif await self._ga_broadcast_step(cfg, text, target, member, actor, msg_id):
            return
        else:
            logger.info("[%s] Admin group message is not a command; sent the command list", self._log_tag)
            reply = ga.ADMIN_GROUP_HELP
        await self._ga_reply(target, reply, msg_id)

    async def _ga_member_role(self, group_openid: str, member_openid: str, author: dict) -> str:
        """``member_role`` of a member of the admin group: from the message's author (QQ sends it there,
        checked 2026-12-14), else from ``GET /v2/groups/{group}/members/{member}``; "" when neither says
        (then the caller refuses). Never a role remembered from earlier messages (#86 review: 公告,
        移出黑名单 and the other commands check the role as it is now)."""
        role = str(author.get("member_role") or "")
        if role or not member_openid:
            self._ga_remember_role(group_openid, member_openid, author)
            return role
        return await self._ga_lookup_role(group_openid, member_openid)

    async def _ga_lookup_role(self, group_openid: str, member_openid: str) -> str:
        try:
            data = await self._api_request(
                "GET", f"/v2/groups/{quote(group_openid, safe='')}/members/{quote(member_openid, safe='')}")
        except Exception as exc:
            logger.info("[%s] Admin group role lookup failed for member=%s: %s", self._log_tag, member_openid[:8], exc)
            return ""
        data = data if isinstance(data, dict) else {}
        return str(data.get("member_role") or data.get("role") or "")

    def _ga_remember_role(self, group_openid: str, member_openid: str, author: dict) -> None:
        role = str((author or {}).get("member_role") or "")
        if group_openid and member_openid and role:
            self._ga_roles[(group_openid, member_openid)] = (role, time.monotonic())

    async def _ga_manager_ok(self, group_openid: str, member_openid: str, author: dict, what: str,
                             target: tuple, msg_id: str) -> bool:
        """True when the sender may run *what* (the admin group's owner or an admin); otherwise says
        why it did not run. An unknown role counts as "no"."""
        role = await self._ga_member_role(group_openid, member_openid, author)
        if role in ga.ADMIN_GROUP_MANAGER_ROLES:
            return True
        logger.info("[%s] Admin group %s refused: member=%s role=%s", self._log_tag, what, member_openid[:8],
                    role or "unknown")
        await self._ga_reply(target, ga.format_manager_only(what, role), msg_id)
        return False

    async def _ga_blacklist_reply(self) -> str:
        rows = self._ga_blacklist.entries()
        return ga.format_blacklist(rows, await self._ga_group_labels([e for _, e in rows[:ga.BLACKLIST_REPORT_MAX]]))

    def _ga_ban(self, entry: dict, source: str) -> Optional[tuple]:
        """Put the member of *entry* on the blacklist; ``(number, is_new)``, None for the owner."""
        member_openid = str(entry.get("member_openid") or "")
        if not member_openid or member_openid == self._ga_config().owner_openid:
            return None
        number, is_new = self._ga_blacklist.add(str(entry.get("group_openid") or ""), member_openid,
                                                ga.clean_name(entry.get("username")), source)
        logger.info("[%s] Blacklist #%d %s: member_openid=%s (%s)", self._log_tag, number,
                    "added" if is_new else "already there", member_openid, source)
        return number, is_new

    async def _ga_execute_blacklist_command(self, command: ga.OwnerCommand, by: str = "owner") -> str:
        """拉黑 N (N: a recent leave) / 移出黑名单 N (N: a blacklist entry)."""
        number = command.number
        if command.op == "unblacklist":
            entry = self._ga_blacklist.pop(number)
            if entry is None:
                return f"黑名单里没有编号 {number}（可以发「{ga.BLACKLIST_COMMAND}」查看）。"
            logger.info("[%s] Blacklist #%d removed by %s: member_openid=%s", self._log_tag, number, by,
                        entry.get("member_openid"))
            return f"已移出黑名单 {number}：{ga.who(entry)}。以后他申请入群按正常规则审批。"
        entry = self._ga_leaves.get(number)
        if entry is None:
            return f"没有编号 {number} 的退群记录（只保留 30 天，可以发「{ga.LEAVES_COMMAND}」查看）。"
        result = self._ga_ban(entry, "leave")
        if result is None:
            return f"编号 {number} 是群主本人，不会拉黑。"
        ban_number, is_new = result
        if not is_new:
            return f"{ga.who(entry)} 已经在黑名单里了（黑名单编号 {ban_number}）。"
        return f"已拉黑 {number}：{ga.who(entry)}（黑名单编号 {ban_number}）。以后他申请入群会被自动拒绝。"

    # ── Owner commands ──

    async def _ga_run_owner_command(self, command: ga.OwnerCommand, owner_openid: str, msg_id: str) -> None:
        logger.info("[%s] Owner command intercepted (not sent to agent): %s %d",
                    self._log_tag, command.word, command.number)
        reply = await self._ga_execute_owner_command(command)
        try:
            await self._send_c2c_text(owner_openid, reply, reply_to=msg_id)
        except Exception as exc:
            logger.warning("[%s] Could not reply to owner: %s", self._log_tag, exc)

    # ── Owner broadcast (issue #13) ──

    async def _ga_broadcast_step(self, cfg: ga.GroupAdminConfig, content: str, target: tuple, author_id: str,
                                 author_name: str, msg_id: str) -> bool:
        """One message in the broadcast flow, from the owner's DM or the admin group (*target*, issue
        #62); True when it was ours (never handed to the agent). 公告 / 公告全体 <正文> makes a draft
        (replacing an older one) and previews it; 确认发送 <码> (or the bare code) sends it to every
        configured group, but only for whoever drafted it; 取消 drops it (anyone may stop a broadcast).
        Without a live draft, 确认发送 <码> is still ours (answered "nothing to confirm"); 取消 and a bare
        code go to the agent, and so does a bare code that is not the draft's."""
        now = time.time()
        author = (target[0], author_id)
        request = ga.parse_broadcast_command(content)
        if request is not None:
            reply = ga.broadcast_problem(request)
            if not reply and request.at_all:
                used = [g for g in sorted(cfg.groups) if self._ga_at_all.used_today(g, now)]
                if used:
                    reply = (f"有 {len(used)} 个群今天已经 @全体成员 过（每群每天只能 1 次），这次没有生成公告。"
                             "请改用「公告 正文」发普通公告。")
            if not reply:
                self._ga_draft = ga.BroadcastDraft(ga.new_confirm_code(), request.at_all, request.body, now,
                                                   author=author, author_name=author_name)
                reply = ga.format_broadcast_preview(self._ga_draft, len(cfg.groups))
                if target[0] == "group":
                    reply += f"\n只有起草人 {author_name} 能确认，别人看到问题可以回复「取消」。"
                logger.info("[%s] Broadcast draft %s created: at_all=%s groups=%d chars=%d by=%s", self._log_tag,
                            self._ga_draft.code, request.at_all, len(cfg.groups), len(request.body),
                            "owner" if target[0] == "c2c" else f"admin group member={author_id[:8]}")
            await self._ga_reply(target, reply, msg_id)
            return True
        parsed = ga.parse_broadcast_reply(content)
        if parsed is None:
            return False
        kind, code = parsed
        draft = self._ga_draft
        if kind == "code":
            if draft is None or code != draft.code:
                return False
            kind = "confirm"
        if draft is not None and draft.expired(now):
            self._ga_draft = None
            await self._ga_reply(target, "公告已超时作废，没有发送。需要的话请重新发「公告 正文」。", msg_id)
            return True
        if kind == "cancel":
            if draft is None:
                return False
            self._ga_draft = None
            logger.info("[%s] Broadcast draft %s cancelled by %s", self._log_tag, draft.code,
                        "owner" if target[0] == "c2c" else f"admin group member={author_id[:8]}")
            await self._ga_reply(target, ga.handled_by(author_name if target[0] == "group" else "",
                                                        "公告已取消，没有发送。"), msg_id)
            return True
        if draft is None:
            await self._ga_reply(target, "没有待确认的公告（可能已发送、取消或超时）。", msg_id)
            return True
        if code != draft.code:
            await self._ga_reply(target, f"确认码不对，公告没有发送。请回复「确认发送 {draft.code}」或「取消」。", msg_id)
            return True
        if draft.author != author:
            logger.info("[%s] Broadcast draft %s: confirm refused, not the author", self._log_tag, draft.code)
            await self._ga_reply(target, f"只有起草人 {draft.author_name or '群主'} 能确认这条公告，公告没有发送。", msg_id)
            return True
        self._ga_draft = None
        reply = await self._ga_send_broadcast(cfg, draft)
        await self._ga_reply(target, reply, msg_id)
        return True

    async def _ga_send_broadcast(self, cfg: ga.GroupAdminConfig, draft: ga.BroadcastDraft) -> str:
        """Active message to every configured group, ``BROADCAST_GAP_SECONDS`` apart; returns the
        summary for the owner. A group's @全体成员 quota is only used up by a successful send; failing
        to record it is logged and reported, and never stops the remaining groups (issue #44)."""
        text = ga.broadcast_text(draft.body, draft.at_all)
        results = []
        quota_unsaved = False
        for index, group_openid in enumerate(sorted(cfg.groups)):
            if index:
                await asyncio.sleep(ga.BROADCAST_GAP_SECONDS)
            error = ""
            try:
                await self._send_group_text(group_openid, text)  # active message: no msg_id
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                logger.warning("[%s] Broadcast %s to group_openid=%s failed: %s", self._log_tag, draft.code,
                               group_openid, exc)
            else:
                if draft.at_all:
                    try:
                        self._ga_at_all.mark(group_openid, time.time())
                    except Exception as exc:
                        quota_unsaved = True
                        logger.warning("[%s] Broadcast %s: could not record @all use for group_openid=%s: %s",
                                       self._log_tag, draft.code, group_openid, exc)
            results.append((await self._ga_group_label(group_openid), error))
        failed = sum(1 for _label, err in results if err)
        logger.info("[%s] Broadcast %s sent: at_all=%s ok=%d failed=%d", self._log_tag, draft.code, draft.at_all,
                    len(results) - failed, failed)
        return ga.format_broadcast_result(draft.at_all, results, quota_unsaved)

    async def _ga_reply_owner(self, owner: str, text: str, msg_id: str) -> None:
        await self._ga_reply(("c2c", owner), text, msg_id)

    async def _ga_reply(self, target: tuple, text: str, msg_id: str, keyboard=None) -> None:
        """Passive reply to a command: *target* is ``("c2c", owner openid)`` or ``("group", admin group)``
        (issue #62). Buttons are dropped (same text) when QQ refuses them."""
        kind, openid = target
        if kind == "group":
            text = ga.for_admin_group(text)
        sender = self._send_group_text if kind == "group" else self._send_c2c_text
        if keyboard is not None:
            try:
                await sender(openid, text, reply_to=msg_id, keyboard=keyboard)
                return
            except Exception as exc:  # e.g. custom buttons not enabled for this bot
                logger.warning("[%s] Reply with buttons failed (%s); sending without buttons", self._log_tag, exc)
        try:
            await sender(openid, text, reply_to=msg_id)
        except Exception as exc:
            logger.warning("[%s] Could not reply to %s: %s", self._log_tag,
                           "the admin group" if kind == "group" else "owner", exc)

    async def _ga_notify(self, text: str, keyboard=None, *, what: str) -> bool:
        """An active notice for whoever handles the groups: the admin group when one is configured
        (issue #62), else, or when that send fails, the owner's DM. Buttons are dropped (same text)
        when QQ refuses them. True when the notice reached someone; failures are logged as *what*."""
        cfg = self._ga_config()
        targets = []
        if cfg.admin_group:
            targets.append(("group", cfg.admin_group, ga.for_admin_group(text)))
        if cfg.owner_openid:
            targets.append(("c2c", cfg.owner_openid, text))
        for kind, target, body in targets:
            sender = self._send_group_text if kind == "group" else self._send_c2c_text
            if keyboard is not None:
                try:
                    await sender(target, body, keyboard=keyboard)
                    return True
                except Exception as exc:  # e.g. custom buttons not enabled for this bot
                    logger.warning("[%s] %s with buttons failed (%s); sending plain text", self._log_tag, what, exc)
            try:
                await sender(target, body)
                return True
            except Exception as exc:
                if kind == "group":
                    logger.warning("[%s] %s to the admin group failed (%s); sending it to the owner instead",
                                   self._log_tag, what, exc)
                else:
                    logger.warning("[%s] Could not send %s to the owner: %s", self._log_tag, what, exc)
        if not targets:
            logger.warning("[%s] %s not sent: no admin group or owner configured", self._log_tag, what)
        return False

    async def _ga_actor(self, group_openid: str, member_openid: str, author: Optional[dict] = None) -> str:
        """How the admin group sees who clicked or sent a command: the nickname, else the openid prefix."""
        name = ga.display_name(author) if author else ""
        if not name and group_openid and member_openid:
            name = self._ga_known_name(group_openid, member_openid) or await self._ga_nickname(group_openid,
                                                                                                member_openid)
        if name:
            self._ga_remember_name(group_openid, member_openid, name)
            return name
        return f"（{member_openid[:8]}）" if member_openid else "（未知）"

    async def _on_interaction(self, d: Any) -> None:
        """Clicks on our review buttons are handled here; all others go to the bundled handler."""
        try:
            event = parse_interaction_event(d) if isinstance(d, dict) else None
        except Exception:
            event = None
        if event is not None and event.button_data.startswith(ga.FEEDBACK_PREFIX):
            await self._ga_on_feedback_click(d, event)
            return
        if event is not None and event.button_data.startswith(ga.CANDIDATE_PREFIX):
            await self._ga_on_candidate_click(d, event)
            return
        if event is not None and event.button_data.startswith(ga.TICKET_PREFIX):
            await self._ga_on_ticket_click(d, event)
            return
        if event is not None and event.button_data.startswith(ga.WAKEUP_PREFIX):
            await self._ga_on_wakeup_click(d, event)
            return
        if event is None or not event.button_data.startswith(ga.BUTTON_PREFIX):
            await super()._on_interaction(d)
            return
        if not event.id or self._dedup.is_duplicate(f"group-admin-click:{event.id}"):
            return
        command = ga.parse_button_data(event.button_data)
        cfg = self._ga_config()
        operator = event.operator_openid
        group_openid = str(event.group_openid or "")
        in_admin_group = bool(event.scene == "group" and cfg.admin_group and group_openid == cfg.admin_group)
        # The owner's DM, or anyone in the admin group (issue #62); never a customer group.
        allowed = (command is not None and cfg.active and bool(operator)
                   and ((event.scene == "c2c" and operator == cfg.owner_openid) or in_admin_group))
        # ACK first: the client shows an error if this takes more than ~3 s
        code = INTERACTION_OK if allowed else INTERACTION_NO_PERMISSION
        try:
            await self._acknowledge_interaction(event.id, code)
        except Exception as exc:
            logger.warning("[%s] Failed to ACK interaction %s: %s", self._log_tag, event.id, exc)
        else:
            received = d.get("_ga_received")
            logger.info("[%s] Interaction %s (type=%d) ACKed with code %d%s", self._log_tag, event.id, event.type, code,
                        f" {1000 * (time.monotonic() - received):.0f} ms after receipt"
                        if isinstance(received, float) else "")
        if not allowed:
            logger.warning("[%s] Review button click refused: scene=%s operator=%s data=%r",
                           self._log_tag, event.scene, operator, event.button_data)
            return
        if in_admin_group:
            actor = await self._ga_actor(group_openid, operator)
            logger.info("[%s] Admin group review button: %s %d by member=%s", self._log_tag, command.word,
                        command.number, operator[:8])
            reply = await self._ga_execute_owner_command(command, actor=actor,
                                                         by=f"admin group member={operator[:8]}")
            await self._ga_reply_to_click(group_openid, str(d.get("_ga_event_id") or ""),
                                          ga.handled_by(actor, reply), chat_type="group")
            return
        logger.info("[%s] Owner review button: %s %d", self._log_tag, command.word, command.number)
        reply = await self._ga_execute_owner_command(command)
        await self._ga_reply_to_click(operator, str(d.get("_ga_event_id") or ""), reply)

    async def _ga_reply_to_click(self, openid: str, event_id: str, text: str, chat_type: str = "c2c") -> None:
        """Passive reply to a button click (``event_id``), falling back to an active message."""
        if event_id:
            body = self._build_text_body(text)
            body["event_id"] = event_id
            try:
                await self._post_message(self._messages_path(chat_type, openid), body)
                return
            except Exception as exc:
                logger.warning("[%s] Passive reply to click failed (%s); sending active message",
                               self._log_tag, exc)
        try:
            sender = self._send_group_text if chat_type == "group" else self._send_c2c_text
            await sender(openid, text)
        except Exception as exc:
            logger.warning("[%s] Could not reply to click: %s", self._log_tag, exc)

    async def _ga_on_feedback_click(self, d: dict, event) -> None:
        """[👍 已解决] / [🙋 转人工] under a group or private answer. ACK first; only the
        asker or the owner; one escalation per answer; expired answers get a short hint."""
        if not event.id or self._dedup.is_duplicate(f"group-admin-click:{event.id}"):
            return
        parsed = ga.parse_feedback_data(event.button_data)
        cfg = self._ga_config()
        now = time.time()
        record = self._ga_support.get(parsed[1], now) if parsed else None
        operator = event.operator_openid
        private = event.scene == "c2c"
        target = operator if private else str(event.group_openid or "")
        allowed = parsed is not None and event.scene in ("group", "c2c") and bool(operator)
        if record is not None:
            allowed = (allowed and record["scene"] == event.scene
                       and operator in (record["member_openid"], cfg.owner_openid))
        try:
            await self._acknowledge_interaction(event.id, INTERACTION_OK if allowed else INTERACTION_NO_PERMISSION)
        except Exception as exc:
            logger.warning("[%s] Failed to ACK interaction %s: %s", self._log_tag, event.id, exc)
        if not allowed:
            logger.warning("[%s] Feedback click refused: scene=%s operator=%s data=%r",
                           self._log_tag, event.scene, operator, event.button_data)
            return
        event_id = str(d.get("_ga_event_id") or "")
        kind, qa_id = parsed
        if record is None:
            logger.info("[%s] Feedback click on expired answer %s", self._log_tag, qa_id)
            await self._ga_reply_to_click(target, event_id, ga.DM_EXPIRED_REPLY if private else ga.EXPIRED_REPLY,
                                          chat_type=event.scene)
            return
        if record["resolved"] or record["escalated"]:
            logger.info("[%s] Feedback %s on answer %s ignored (already %s)", self._log_tag, kind, qa_id,
                        "escalated" if record["escalated"] else "resolved")
            return
        if cfg.question_digest:
            try:
                self._ga_question_log.feedback(qa_id, kind)
            except Exception as exc:
                logger.warning("Question log: feedback failed (%s)", type(exc).__name__)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))
        row = {"ts": stamp, "group_openid": record["group_openid"], "qa_id": qa_id,
               "question_len": record["question_len"]}
        if private:
            row["scene"] = "c2c"
        if kind == "ok":
            record["resolved"] = True
            ga.append_feedback(self._ga_feedback_path, {**row, "status": "resolved"})
            logger.info("[%s] Answer %s marked resolved", self._log_tag, qa_id)
            return
        record["escalated"] = True
        if private and not record["username"]:
            record["username"] = ga.clean_name(await self._ga_user_name(record["member_openid"]))
        if not private:
            row["question"] = qd.mask(record["question"], cfg.order_prefix)  # group question is masked in feedback only
        ga.append_feedback(self._ga_feedback_path, {**row, "status": "escalated"})
        try:
            number = self._ga_tickets.add(record, now)
            logger.info("[%s] Ticket %d opened for answer %s", self._log_tag, number, qa_id)
        except Exception as exc:  # the ticket still goes out, only without a number to answer it by
            number = 0
            logger.warning("[%s] Could not save the ticket for answer %s: %s", self._log_tag, qa_id, exc)
        ticket = ga.format_ticket(record, await self._ga_ticket_label(record),
                                  ga.beijing_time(now), number)  # Beijing time: the container runs in UTC
        reached = await self._ga_notify(ticket, what=f"Ticket for answer {qa_id}")
        if reached:
            logger.info("[%s] Answer %s escalated to the %s", self._log_tag, qa_id,
                        "admin group" if cfg.admin_group else "owner")
        failed = ga.DM_ESCALATE_FAILED_REPLY if private else ga.ESCALATE_FAILED_REPLY
        await self._ga_reply_to_click(target, event_id, ga.ESCALATED_REPLY if reached else failed, chat_type=event.scene)

    # ── Team replies to tickets (issues #83, #85) ──

    async def _ga_ticket_label(self, entry: dict) -> str:
        if entry.get("scene") == "c2c":
            return ga.who(entry)
        return await self._ga_group_label(entry.get("group_openid", ""))

    def _ga_message_responder(self, target: tuple, msg_id: str):
        """How a ticket command answers a message: a passive reply in the admin group or the owner's DM."""
        async def respond(text: str, keyboard=None) -> None:
            await self._ga_reply(target, text, msg_id, keyboard=keyboard)
        return respond

    def _ga_click_responder(self, target: tuple, event_id: str):
        """How a ticket command answers a button click: a reply to the click; a message with buttons
        goes out as a new message (a click reply cannot carry buttons)."""
        async def respond(text: str, keyboard=None) -> None:
            if keyboard is not None:
                await self._ga_reply(target, text, "", keyboard=keyboard)
                return
            kind, openid = target
            await self._ga_reply_to_click(openid, event_id, ga.for_admin_group(text) if kind == "group" else text,
                                          chat_type=kind)
        return respond

    @staticmethod
    def _ga_ticket_buttons(number: int, rev: Optional[int], buttons, tips: str) -> "_Keyboard":
        """One row of ticket buttons ``[(op, label, visited, style)]`` for version *rev* of ticket
        *number* (for ``unlearn``, *number* is the learned number). ``permission.type = 2`` like the
        review buttons (#31): ``_ga_on_ticket_click`` checks who clicked."""
        row = [{"id": f"tk-{op}", "group_id": f"tk-{number}-{rev or 0}-{buttons[0][0]}",
                "render_data": {"label": label, "visited_label": visited, "style": style},
                "action": {"type": 1, "data": ga.ticket_data(op, number, rev), "click_limit": 1,
                           "permission": {"type": 2}, "unsupport_tips": tips}}
               for op, label, visited, style in buttons]
        return _Keyboard({"content": {"rows": [{"buttons": row}]}})

    def _ga_draft_keyboard(self, number: int, rev: int) -> "_Keyboard":
        ref = ga.ticket_ref(number, rev)  # #99: the text form names the version too
        return self._ga_ticket_buttons(number, rev, [("send", "✅ 发送", "已发送", 1), ("drop", "❌ 不发", "不发", 0)],
                                       f"请回复：发送 {ref} / 不发 {ref}")

    def _ga_recall_keyboard(self, number: int, rev: int) -> "_Keyboard":
        return self._ga_ticket_buttons(number, rev, [("recall", "↩️ 撤回", "已撤回", 0)],
                                       f"请回复：撤回 {ga.ticket_ref(number, rev)}")

    def _ga_forget_keyboard(self, learned: int) -> "_Keyboard":
        return self._ga_ticket_buttons(learned, None, [("unlearn", "🗑 删掉", "已删掉", 0)],
                                       f"请回复：删知识 {learned}")

    def _ga_ticket_lock(self, number: int) -> asyncio.Lock:
        lock = self._ga_ticket_locks.get(number)
        if lock is None:
            lock = self._ga_ticket_locks[number] = asyncio.Lock()
        return lock

    async def _ga_may_answer(self, group_openid: str, member_openid: str, author: dict) -> tuple:
        """``(may answer tickets, role)`` for someone in the admin group: only its owner and admins. The
        role comes from the message (``_ga_member_role``)."""
        role = await self._ga_member_role(group_openid, member_openid, author)
        return role in ga.ADMIN_GROUP_MANAGER_ROLES, role

    async def _ga_click_role(self, group_openid: str, member_openid: str) -> str:
        """The role of whoever clicked a ticket button: a click carries none and the member API is
        closed to this bot, so the role seen in their own message within ``ROLE_MEMORY_SECONDS``
        stands in; else the API; "" (refused) when neither says. Only ticket buttons use this."""
        seen = self._ga_roles.get((group_openid, member_openid))
        if seen is not None and time.monotonic() - seen[1] <= ga.ROLE_MEMORY_SECONDS:
            return seen[0]
        return await self._ga_lookup_role(group_openid, member_openid)

    async def _ga_on_ticket_click(self, d: dict, event) -> None:
        """[✅ 发送 / ❌ 不发] under a draft, [↩️ 撤回] under a receipt, [🗑 删掉] under a learned Q&A: in the
        admin group only its owner or an admin; in a DM only the owner."""
        if not event.id or self._dedup.is_duplicate(f"group-admin-click:{event.id}"):
            return
        cfg = self._ga_config()
        command = ga.parse_ticket_data(event.button_data)
        operator = str(event.operator_openid or "")
        group_openid = str(event.group_openid or "")
        in_admin_group = bool(event.scene == "group" and cfg.admin_group and group_openid == cfg.admin_group)
        allowed = (command is not None and cfg.active and bool(operator)
                   and ((event.scene == "c2c" and operator == cfg.owner_openid) or in_admin_group))
        try:
            await self._acknowledge_interaction(event.id, INTERACTION_OK if allowed else INTERACTION_NO_PERMISSION)
        except Exception as exc:
            logger.warning("[%s] Failed to ACK interaction %s: %s", self._log_tag, event.id, exc)
        if not allowed:
            logger.warning("[%s] Ticket button click refused: scene=%s operator=%s data=%r", self._log_tag,
                           event.scene, operator[:8], event.button_data)
            return
        event_id = str(d.get("_ga_event_id") or "")
        target = ("group", group_openid) if in_admin_group else ("c2c", operator)
        respond = self._ga_click_responder(target, event_id)
        actor = "群主"
        if in_admin_group:
            role = await self._ga_click_role(group_openid, operator)
            if role not in ga.ADMIN_GROUP_MANAGER_ROLES:
                logger.info("[%s] Admin group ticket button refused: member=%s role=%s", self._log_tag, operator[:8],
                            role or "unknown")
                await respond(ga.format_manager_only(ga.TICKET_SEND_WHAT, role) if role else
                              ga.format_click_role_unknown(command))
                return
            actor = await self._ga_actor(group_openid, operator)
        logger.info("[%s] Ticket button: %s %d by %s", self._log_tag, command.op, command.number,
                    f"admin group member={operator[:8]}" if in_admin_group else "owner")
        await self._ga_ticket_command(command, actor, respond)

    async def _ga_ticket_command(self, command: ga.TicketCommand, actor: str, respond,
                                 *, preview_reply_to=None) -> None:
        """A reply to ticket N, or 发送 / 不发 / 撤回 / 入库 N / [🗑 删掉], already checked to come from the
        admin group's owner or an admin (or the owner in a DM). *respond* answers them.

        #86 review: draft, send, drop and recall of one ticket run one at a time under its lock and
        look at the ticket as it is once they hold it; a button made for an older version (a draft
        that has since been redone, a reply that has since been recalled) does nothing. Learning
        runs after the lock is released (so 撤回 never waits for it), once per sent version."""
        if command.op == "unlearn":  # [🗑 删掉]: the button carries the learned number
            await respond(await self._ga_unlearn(command.number, actor))
            return
        number = command.number
        if self._ga_tickets.get(number) is None:
            await respond(f"没有编号 {number} 的工单（工单只留最近 30 天）。")
            return
        if command.op == "learn":
            await self._ga_candidate_again(number, actor, respond, preview_reply_to)
            return
        async with self._ga_ticket_lock(number):
            entry = self._ga_tickets.get(number) or {}
            current = self._ga_unversioned_refused(command, entry)
            if current:
                logger.info("[%s] Ticket %d bare %s refused: redrafted, rev %d", self._log_tag, number, command.op,
                            current)
                word = {"send": "发送", "drop": "不发"}[command.op]
                await respond(ga.format_needs_version(word, number, current))
                return
            stale = self._ga_stale_click(command, entry)
            if stale:
                logger.info("[%s] Ticket %d %s %s for rev %s ignored: %s", self._log_tag, number, command.op,
                            "text" if command.typed else "button", command.rev, stale)
                await respond(ga.format_stale_text(number) if command.typed else ga.format_stale_button(number))
                return
            if command.op == "recall":
                await self._ga_ticket_recall(number, entry, actor, respond)
                return
            if entry.get("status") == "sent":
                await respond(f"工单 {number} 已经由 {entry.get('sent_by') or '别人'} 回复过了。")
                return
            if command.op == "drop":
                if entry.get("status") != "drafted":
                    await respond(f"工单 {number} 没有待发的草稿。")
                    return
                self._ga_tickets.update(number, status="open", draft="", dropped_by=actor)
                logger.info("[%s] Ticket %d draft dropped", self._log_tag, number)
                await respond(f"工单 {number} 的草稿不发了。")
                return
            label = await self._ga_ticket_label(entry)
            if not entry.get("msg_id"):
                logger.info("[%s] Ticket %d %s: missing question id", self._log_tag, number, command.op)
                await respond(ga.format_ticket_missing_id(number, entry, label))
                return
            if command.op == "send":
                if entry.get("status") != "drafted" or not entry.get("draft"):
                    await respond(f"工单 {number} 还没有要发的回答。引用工单回一句要告诉客户的话。")
                    return
                sent = await self._ga_ticket_send(number, entry, label, actor, respond)
            else:
                sent = await self._ga_ticket_reply(number, entry, label, command.text, actor, respond)
            sent_rev = int((self._ga_tickets.get(number) or {}).get("sent_rev") or 0) if sent else None
        if sent and self._kb.enabled:
            await self._ga_candidate_create(number, sent_rev, actor, respond)

    @staticmethod
    def _ga_unversioned_refused(command: ga.TicketCommand, entry: dict) -> int:
        """A bare 发送 N / 不发 N (no version) is only clear while the ticket has had one draft (#99):
        after a redraft the sender may have read an older one. The version to name, else 0. A bare
        撤回 N stays allowed: it can only mean the reply that is out now, and the 2 minutes are short."""
        if command.rev is not None or command.op not in ("send", "drop"):
            return 0
        current = int(entry.get("rev") or 0)
        return current if current > 1 else 0

    @staticmethod
    def _ga_stale_click(command: ga.TicketCommand, entry: dict) -> str:
        """Why a button click, or a text command that named its version, no longer applies ("" when
        it does). Bare text commands are checked by ``_ga_unversioned_refused`` first."""
        if command.rev is None:
            return ""
        if command.op in ("send", "drop"):
            if entry.get("status") != "drafted":
                return f"status {entry.get('status')}"
            if int(entry.get("rev") or 0) != command.rev:
                return f"current draft is rev {entry.get('rev')}"
        if command.op == "recall" and (entry.get("status") != "sent" or int(entry.get("sent_rev") or 0) != command.rev):
            return f"status {entry.get('status')}, sent rev {entry.get('sent_rev')}"
        return ""

    async def _ga_ticket_reply(self, number: int, entry: dict, label: str, text: str, actor: str,
                               respond) -> bool:
        """Someone's words for ticket N: an answer is rewritten and sent (or drafted), anything else is
        not. Runs under the ticket's lock; True when a reply went out."""
        instruction = text[:ga.TICKET_INSTRUCTION_MAX]
        sensitive = bool(ga.sensitive_reasons(instruction))  # confirmed by a person anyway: no is-it-an-answer check
        try:
            result = await self._ga_rewrite(ga.rewrite_messages(entry, instruction, is_answer=sensitive))
        except Exception as exc:
            logger.warning("[%s] Ticket %d rewrite failed: %s", self._log_tag, number, type(exc).__name__)
            await respond(ga.DM_TICKET_REWRITE_FAILED if entry.get("scene") == "c2c" else ga.TICKET_REWRITE_FAILED)
            return False
        if "not_answer" in result and not sensitive:
            logger.info("[%s] Ticket %d: reply is not an answer, not sent", self._log_tag, number)
            await respond(ga.format_not_answer(number, result["not_answer"]))
            return False
        draft = result.get("reply") or ga.clean_draft(instruction)  # the model still said no: the words as given
        rev = int(entry.get("rev") or 0) + 1  # a new version: buttons of the old draft stop working
        reasons = ga.sensitive_reasons(instruction, draft)
        entry = self._ga_tickets.update(number, instruction=instruction, draft=draft, drafted_by=actor, rev=rev,
                                        status="drafted" if reasons else entry.get("status", "open")) or entry
        if not reasons:
            return await self._ga_ticket_send(number, entry, label, actor, respond)
        logger.info("[%s] Ticket %d drafted for confirmation as rev %d (sensitive: %s)", self._log_tag, number, rev,
                    ",".join(reasons))
        await respond(ga.format_ticket_draft(number, entry, label, draft, "涉及" + "、".join(reasons)),
                      keyboard=self._ga_draft_keyboard(number, rev))
        return False

    async def _ga_llm_text(self, task: str, messages: list, max_tokens: int = 800) -> str:
        """One call to the main model through Hermes' auxiliary client: the reply's content only
        (never the model's reasoning)."""
        from agent.auxiliary_client import async_call_llm
        response = await asyncio.wait_for(
            async_call_llm(task=task, messages=messages, temperature=0.3, max_tokens=max_tokens, timeout=30.0),
            timeout=45.0)
        return str(getattr(response.choices[0].message, "content", "") or "")

    async def _ga_rewrite(self, messages: list) -> dict:
        """``{"reply": words for the asker}`` or ``{"not_answer": why}`` (see ``ga.parse_rewrite``)."""
        return ga.parse_rewrite(await self._ga_llm_text("qq_ticket_reply", messages))

    @staticmethod
    def _ga_ticket_target(entry: dict) -> tuple[str, str]:
        if entry.get("scene") == "c2c":
            return "c2c", entry["member_openid"]
        return "group", entry.get("group_openid", "")

    async def _ga_send_quoted(self, scene: str, target: str, text: str, quote_id: str):
        """Send an active message and return (result, quoted). Never set passive msg_id."""
        path = self._messages_path(scene, target)
        body = self._build_text_body(text, None)
        reference = {"message_id": quote_id, "ignore_get_message_error": True}
        try:
            return await self._post_message(path, {**body, "message_reference": reference}), True
        except RuntimeError as exc:
            if not str(exc).startswith("QQ Bot API error [400]"):
                raise
            logger.warning("[%s] QQ refused active quote for %s=%s [400]; retrying without quote",
                           self._log_tag, "user" if scene == "c2c" else "group", target[:8])
        return await self._post_message(path, body), False

    async def _ga_ticket_send(self, number: int, entry: dict, label: str, actor: str, respond) -> bool:
        """Post ticket N's current draft in the original chat (under the ticket's lock); True when it
        went out. Learning is the caller's next step, after the lock."""
        draft = entry.get("draft", "")
        scene, target = self._ga_ticket_target(entry)
        private = scene == "c2c"
        member = entry.get("member_openid", "")
        text = draft
        if not private and self._markdown_support and _OPENID_RE.match(member):
            text = f'<qqbot-at-user id="{member}" /> {draft}'
        age = time.time() - float(entry.get("asked_at") or 0)
        active = age >= ga.TICKET_REPLY_SECONDS - ga.TICKET_REPLY_MARGIN_SECONDS
        try:
            if active:
                result, quoted = await self._ga_send_quoted(scene, target, text, entry["msg_id"])
                mode = "active, quoted" if quoted else "active, no quote"
            else:
                sender = self._send_c2c_text if private else self._send_group_text
                result = await sender(target, text, reply_to=entry["msg_id"])
                mode = "passive"
            if getattr(result, "success", True) is False:
                raise RuntimeError("QQ 未确认发送成功")
        except Exception as exc:
            logger.warning("[%s] Ticket %d reply to %s=%s failed: %s", self._log_tag, number,
                           "user" if private else "group", target[:8], _short_ids(exc, target))
            if private:
                await respond(f"工单 {number} 的回答没发出去。请直接私聊回复 {label}。")
            else:
                await respond(f"工单 {number} 的回答没发出去（{str(exc)[:80]}）。请直接到「{label}」回复 {ga.who(entry)}。")
            return False
        sent_id = str(getattr(result, "message_id", "") or "")
        rev = int(entry.get("rev") or 0)
        entry = self._ga_tickets.update(number, status="sent", sent_by=actor, sent_at=time.time(),
                                        sent_msg_id=sent_id, sent_rev=rev, learned_number=None,
                                        learn_status="", learn_rev=None) or entry
        if not private:
            self._ga_chat.record(target, BOT_SPEAKER, kb.neutralize_tags(draft), time.time())
        logger.info("[%s] Ticket %d reply (rev %d) sent to %s=%s (%s)", self._log_tag, number, rev,
                    "user" if private else "group", target[:8], mode)
        await respond(ga.format_ticket_sent(number, entry, label, draft, actor, active_age=age if active else None),
                      keyboard=self._ga_recall_keyboard(number, rev) if sent_id else None)
        return True

    async def _ga_ticket_recall(self, number: int, entry: dict, actor: str, respond) -> None:
        if entry.get("status") != "sent":
            await respond(f"工单 {number} 还没有发出去的回答。")
            return
        if entry.get("sent_via") == "group_direct":
            await respond(f"工单 {number} 是 {entry.get('sent_by') or '团队成员'} 在群里直接回的，机器人撤不了，请到群里自己撤回")
            return
        scene, target = self._ga_ticket_target(entry)
        recalled = await self._ga_recall_message(scene, target, entry.get("sent_msg_id", ""))
        if not recalled:
            late = time.time() - float(entry.get("sent_at") or 0) >= ga.TICKET_RECALL_SECONDS
            label = await self._ga_ticket_label(entry)
            hint = f"请私聊 {label} 发一条更正。" if scene == "c2c" else f"请到「{label}」发一条更正。"
            await respond(f"工单 {number} 的回答没撤回（{'已经超过 2 分钟' if late else 'QQ 没让撤回'}），{hint}")
            return
        self._ga_tickets.update(number, status="recalled", recalled_by=actor)
        logger.info("[%s] Ticket %d reply recalled", self._log_tag, number)
        rev = int(entry.get("sent_rev") or 0)
        store = self._ga_candidates
        tail = " 待确认入库的候选已作废，不会写入。" if store.withdraw_pending(number) else ""
        candidate = store.for_ticket(number, rev)
        row = store.current(candidate) if candidate else None
        if row and row["state"] == "writing":  # do not wait for the candidate lock
            tail += " 它正在写进知识库，写完会马上删掉。"
        elif (row and row["state"] == "unverified") or entry.get("learn_status") == "unverified":
            tail += ga.format_recall_check(number)
        elif entry.get("learned_number") and int(entry.get("learn_rev") or 0) == rev:
            learned = int(entry["learned_number"])
            saved = self._ga_learned.get(learned)
            if saved and saved["ticket"] == number and (not row or row.get("learned") == learned):
                tail += " " + await self._ga_unlearn(learned, actor)
            else:
                tail += ga.format_recall_check(number)
        await respond(f"工单 {number} 的回答已撤回。{tail}".strip())

    # ── Learning from team replies (issues #25, #85, #98) ──

    async def _ga_distill(self, entry: dict) -> dict:
        text = await self._ga_llm_text("qq_ticket_learn", ga.distill_messages(entry), max_tokens=800)
        return ga.parse_distilled(text, self._ga_config().order_prefix)

    async def _ga_report_interrupted(self, interrupted: list) -> None:
        """The admin group, or the owner's DM without one (#99): wherever the candidates are handled."""
        for candidate, ticket in interrupted:
            row = self._ga_candidates.get(candidate) or {}
            notice = ga.format_candidate_restart(candidate, ticket)
            if row.get("origin") == "topic":
                notice = notice.replace("工单", "补答")
            if not await self._ga_notify(notice,
                                         what=f"candidate {candidate} restart notice"):
                logger.warning("Candidate %d restart notice failed", candidate)

    def _ga_candidate_privacy(self, entry: dict, qa: dict) -> list:
        """What in a candidate cannot be reliably removed (#99): the deterministic rules plus the
        asker's and the replier's nicknames."""
        names = [entry.get("username"), entry.get("sent_by"), entry.get("drafted_by"), qa.get("by")]
        return ga.candidate_privacy_problems(qa, [n for n in names if n and not str(n).startswith("（")])

    def _ga_candidate_session(self) -> str:
        cfg = self._ga_config()
        return f"admin_group:{cfg.admin_group}" if cfg.admin_group else f"owner_dm:{cfg.owner_openid}"

    async def _ga_candidate_create(self, number: int, rev: int, actor: str, respond, *,
                                   manual: bool = False, reply_to=None) -> None:
        """Distill a snapshot of the sent version once. No ticket lock during the model call."""
        entry = self._ga_tickets.get(number) or {}
        if not self._kb.enabled or not self._ga_still_sent(number, rev) or not entry.get("draft"):
            return
        if (not manual and entry.get("learn_tried_rev") == rev) or entry.get("candidate_rev") == rev:
            return
        key = (number, rev)
        if key in self._ga_distilling:
            if manual:
                await respond(f"工单 {number} 正在整理通用问答，请稍等。")
            return
        self._ga_tickets.update(number, learn_tried_rev=rev)
        self._ga_distilling.add(key)
        try:
            qa = await self._ga_distill(dict(entry))
        except Exception as exc:
            logger.warning("Ticket %d distill failed: %s", number, type(exc).__name__)
            if self._ga_still_sent(number, rev):
                await respond(f"工单 {number} 没整理成通用问答（{type(exc).__name__}），没入库。可以稍后再发：入库 {number}")
            return
        finally:
            self._ga_distilling.discard(key)
        if not self._ga_still_sent(number, rev):
            logger.info("Ticket %d rev %d withdrawn during distillation", number, rev)
            return
        await self._ga_prepare_candidate(number, rev, actor, respond, entry, qa, reply_to)

    def _ga_candidate_valid(self, origin, number, rev):
        if origin == "topic":
            return self._ga_topics.eligible(number, rev)
        return origin == "ticket" and self._ga_still_sent(number, rev)

    async def _ga_prepare_candidate(self, number, rev, actor, respond, entry, qa, reply_to, *, origin="ticket"):
        topic = origin == "topic"
        label = "Topic" if topic else "Ticket"
        if "skip" in qa:
            if topic:
                await respond(f"问题 {number} 的回答不适合作为通用问答，没入库，可以重新补答。")
            else:
                self._ga_tickets.update(number, learn_status="not_general")
                logger.info("Ticket %d not written into the knowledge base: not general", number)
                await respond(ga.format_learn_skipped_by_model(number, qa["skip"]))
            return
        problems = self._ga_candidate_privacy(entry, qa)
        if problems:
            logger.info("%s %d not written into the knowledge base: unsafe (%s)", label, number, ",".join(problems))
            if topic:
                await respond(f"问题 {number} 的问答里有{'、'.join(problems)}，没法可靠脱敏，不入库，请重新补答。")
            else:
                self._ga_tickets.update(number, learn_status="unsafe", learn_rev=rev)
                await respond(ga.format_candidate_unsafe(number, problems))
            return
        qa = dict(qa)
        if not topic and entry.get("sent_via") == "group_direct":
            qa["source_note"] = f"来自 {entry.get('sent_by') or '团队成员'} 在群里的直接回复"
        try:  # #102: a question LMU already has would be dropped as a duplicate; change that row instead
            same = await self._kb.find_same(qa["question"])
        except Exception as exc:
            logger.info("%s %d: same-question lookup failed (%s); previewing as new", label, number, type(exc).__name__)
            same, qa["same_unknown"] = None, True
        if same:
            qa["replaces"] = {k: same.get(k) or "" for k in ("id", "question", "answer", "source")}
            logger.info("%s %d: knowledge base already has this question (row %s, score %.3f)", label, number,
                        same["id"], same.get("score") or 0)
        session = self._ga_candidate_session()
        if not self._kb.enabled or not self._ga_candidate_valid(origin, number, rev):
            logger.info("%s %d rev %d no longer eligible for preview", label, number, rev)
            return
        candidate = self._ga_candidates.add(number, rev, qa, entry.get("sent_by") or actor, session, time.time(),
                                            origin=origin)
        if topic:
            self._ga_topics.update(number, candidate=candidate)
        else:
            # Keep a marker even after trimming the candidate: never reopen a closed decision.
            self._ga_tickets.update(number, candidate_rev=rev)
        logger.info("Candidate %d created for %s %d rev %d", candidate, origin, number, rev)
        await self._ga_candidate_preview(candidate, reply_to)

    async def _ga_candidate_preview(self, number: int, reply_to=None) -> None:
        """One destination and no buttonless fallback. The saved session binds every copy of the card."""
        row = self._ga_candidates.current(number)
        if not row or row["state"] != "pending" or not self._kb.enabled:
            return
        kind, target = row["session"].split(":", 1)
        ticket, rev = row["ticket"], row["rev"]
        ref = f"q{ticket}" if row.get("origin") == "topic" else str(ticket)
        buttons = [{"id": f"kc-{op}", "group_id": f"kc-{number}",
                    "render_data": {"label": label, "visited_label": "已点击", "style": style},
                    "action": {"type": 1, "data": f"kc:{op}:{number}:{ref}:{rev}", "click_limit": 1,
                               "permission": {"type": 2}, "unsupport_tips": "请使用支持按钮的 QQ 客户端"}}
                   for op, label, style in (("ok", "✅ 确认入库", 1), ("no", "❌ 不入库", 0))]
        keyboard = _Keyboard({"content": {"rows": [{"buttons": buttons}]}})
        sender = self._send_group_text if kind == "admin_group" else self._send_c2c_text
        try:
            if not target or row["session"] != self._ga_candidate_session():
                raise ValueError("invalid preview session")
            result = await sender(target, ga.format_candidate(number, ticket, rev, row),
                                  reply_to=reply_to, keyboard=keyboard)
            if getattr(result, "success", True) is False:
                raise RuntimeError("preview refused")
        except Exception as exc:
            logger.warning("Candidate %d preview send failed (%s)", number, type(exc).__name__)
            return
        self._ga_candidates.update(number, message_id=str(getattr(result, "message_id", "") or ""))

    async def _ga_candidate_again(self, ticket: int, actor: str, respond, reply_to=None) -> None:
        """入库 N can request a preview, never authorize a write."""
        if not self._kb.enabled:
            await respond(ga.CANDIDATE_NO_KB)
            return
        entry = self._ga_tickets.get(ticket) or {}
        rev = int(entry.get("sent_rev") or 0)
        store = self._ga_candidates
        number = store.for_ticket(ticket, rev)
        row = store.current(number) if number else None
        still_sent = self._ga_still_sent(ticket, rev) and entry.get("draft")
        if row and row["state"] == "withdrawn":
            await respond(ga.format_candidate_already(number, row, manual=True))
        elif row and row["state"] == "unverified" or (not row and entry.get("learn_status") == "unverified"
                                                       and entry.get("learn_rev") == rev):
            # #99: a write whose outcome is unknown (also after a recall) must be checked by hand, never
            # reported as "not sent"
            await respond(ga.format_candidate_already(number, row or dict(
                ticket=ticket, state="unverified", learned=entry.get("learned_number"))))
        elif entry.get("learn_status") == "deleted" and entry.get("learn_rev") == rev:
            await respond(f"工单 {ticket} 这一版的知识已删除，不会再写入。")
        elif entry.get("learn_status") == "unsafe" and entry.get("learn_rev") == rev:
            await respond(ga.format_candidate_already(number, dict(ticket=ticket, state="unsafe")))
        elif not still_sent and row and row["state"] not in ("pending", "failed"):
            await respond(ga.format_candidate_already(number, row, manual=True))
        elif not still_sent and entry.get("status") == "recalled":
            await respond(f"工单 {ticket} 的回答已撤回，不会入库。")
        elif not still_sent:
            await respond(f"工单 {ticket} 还没有发出去的回答，发出去以后才能入库。")
        elif row:
            if row["state"] not in ("pending", "failed"):
                await respond(ga.format_candidate_already(number, row, manual=True))
            elif row["session"] != self._ga_candidate_session():
                await respond(ga.CANDIDATE_WRONG_SESSION)
            else:
                # No await between reading the state and re-arming a definite failure.
                if row["state"] == "failed":
                    store.update(number, state="pending", decided_by="", decided_at=None)
                await self._ga_candidate_preview(number, reply_to)
        elif entry.get("learned_number") and entry.get("learn_rev") == rev:  # pre-#98 or trimmed
            state = "unverified" if entry.get("learn_status") == "unverified" else "written"
            await respond(ga.format_candidate_already(number, dict(ticket=ticket, state=state,
                                                                   learned=entry["learned_number"])))
        elif entry.get("candidate_rev") == rev:
            await respond(f"工单 {ticket} 这一版的候选记录已清理，不会重复写入。")
        else:
            await self._ga_candidate_create(ticket, rev, actor, respond, manual=True, reply_to=reply_to)

    async def _ga_on_candidate_click(self, d: dict, event) -> None:
        if not event.id or self._dedup.is_duplicate(f"group-admin-click:{event.id}"):
            return
        command = ga.parse_candidate_data(event.button_data)
        cfg = self._ga_config()
        operator = str(event.operator_openid or "")
        group = str(event.group_openid or "")
        in_group = event.scene == "group" and group and group == cfg.admin_group
        owner = event.scene == "c2c" and operator == cfg.owner_openid
        allowed = command and cfg.active and operator and (in_group or owner)
        try:
            await self._acknowledge_interaction(event.id, INTERACTION_OK if allowed else INTERACTION_NO_PERMISSION)
        except Exception:
            logger.warning("Candidate button ACK failed")
        if not allowed:
            logger.warning("Candidate button click refused: scene=%s operator=%s", event.scene, operator[:8])
            return
        target = ("group", group) if in_group else ("c2c", operator)
        session = f"admin_group:{group}" if in_group else f"owner_dm:{operator}"
        respond = self._ga_click_responder(target, str(d.get("_ga_event_id") or ""))
        actor = "群主"
        if in_group:
            role = await self._ga_click_role(group, operator)
            if role not in ga.ADMIN_GROUP_MANAGER_ROLES:
                logger.info("Candidate button click refused: role=%s operator=%s", role or "unknown", operator[:8])
                await respond(ga.format_manager_only("处理入库候选", role) if role else
                              ga.CANDIDATE_UNKNOWN_ROLE.format(command.number))
                return
            actor = await self._ga_actor(group, operator)
        bound = command.origin, command.ticket, command.rev
        await self._ga_candidate_decide(command.op, command.number, bound, session, actor, operator, respond)

    async def _ga_candidate_text(self, op: str, number: int, session: str, actor: str, operator: str,
                                 respond) -> None:
        """确认入库 C / 不入库 C (#99), from someone already checked to be a manager right now (the role
        in their message). Same checks as the card's buttons, bound to the candidate's own version."""
        row = self._ga_candidates.get(number)
        bound = (row.get("origin", "ticket"), row["ticket"], row["rev"]) if row else None
        await self._ga_candidate_decide(op, number, bound, session, actor, operator, respond)

    async def _ga_candidate_decide(self, op: str, number: int, bound: Optional[tuple], session: str, actor: str,
                                   operator: str, respond) -> None:
        if not bound or not self._ga_candidates.get(number):
            await respond(f"候选 {number} 不存在或已失效。")
            return
        origin, ticket, rev = bound
        topic = origin == "topic"
        stale = f"补答 {ticket} 的候选已失效。" if topic else ga.format_stale_button(ticket)
        keyboard = None
        lock = self._ga_candidate_locks.setdefault(number, asyncio.Lock())
        async with lock:
            row = self._ga_candidates.current(number)
            if not row or (row.get("origin", "ticket"), row["ticket"], row["rev"]) != bound:
                logger.warning("Candidate button click refused: mismatched candidate %d", number)
                text = stale
            elif row["session"] != session or self._ga_candidate_session() != session:
                logger.warning("Candidate button click refused: wrong session for candidate %d", number)
                text = ga.CANDIDATE_WRONG_SESSION
            elif row["state"] == "written" and not self._ga_learned.get(row["learned"]):
                text = f"候选 {number} 已处理，知识 {row['learned']} 已删除或不在本地记录中，不会再写入。"
            elif row["state"] != "pending":
                if (topic and row["state"] == "expired" and self._ga_topics.eligible(ticket, rev)
                        and self._ga_topics.get(ticket).get("candidate") == number):
                    self._ga_topics.update(ticket, state="open")
                text = ga.format_candidate_already(number, row)
            elif (not self._ga_candidate_valid(origin, ticket, rev)
                  or topic and self._ga_topics.get(ticket).get("candidate") != number):
                self._ga_candidates.update(number, state="withdrawn")
                text = stale
            elif op == "no":
                self._ga_candidates.update(number, state="rejected", decided_by=actor, decided_at=time.time())
                logger.info("Candidate %d rejected by %s", number, operator[:8])
                if topic:
                    self._ga_topics.update(ticket, state="open")
                    text = f"候选 {number} 不入库。问题 {ticket} 可以重新补答。"
                else:
                    text = ga.format_candidate_rejected(number)
            elif not self._kb.enabled:
                text = ga.CANDIDATE_NO_KB
            else:
                self._ga_candidates.update(number, state="writing", decided_by=actor, decided_at=time.time())
                logger.info("Candidate %d confirmed by %s", number, operator[:8])
                text, keyboard = await self._ga_candidate_write(number, row)
        await respond(text, keyboard=keyboard)

    async def _ga_candidate_write(self, number: int, row: dict) -> tuple:
        """Only called by a confirmed click under the candidate lock, after persisting writing."""
        ticket, rev = row["ticket"], row["rev"]
        store = self._ga_candidates
        origin = row.get("origin", "ticket")
        topic = origin == "topic"
        if not self._ga_candidate_valid(origin, ticket, rev):
            store.update(number, state="withdrawn")
            return ga.format_stale_button(ticket), None
        problems = self._ga_candidate_privacy({} if topic else self._ga_tickets.get(ticket) or {}, row)
        if problems:  # a candidate saved before #99, or one the rules have since learned to catch
            store.update(number, state="unsafe")
            if topic:
                self._ga_topics.update(ticket, state="open")
                return f"补答 {ticket} 没法可靠脱敏，不入库，请重新补答。", None
            self._ga_tickets.update(ticket, learn_status="unsafe", learn_rev=rev)
            logger.warning("Candidate %d not written: unsafe (%s)", number, ",".join(problems))
            return ga.format_candidate_unsafe(ticket, problems), None
        source = f"{kb.TOPIC_SOURCE_PREFIX if topic else kb.LEARNED_SOURCE_PREFIX} {ticket}"
        replaced = None
        try:
            replaced = await self._ga_replace_target(row)
            if replaced:
                await self._kb.update_row(replaced["id"], row["question"], row["answer"], source)
                row_id = replaced["id"]
                logger.info("Candidate %d replaced row %s in place", number, row_id)
            else:
                row_id = await self._kb.push_qa(row["question"], row["answer"], source)
                replaced = self._ga_known_overwrite(row_id)
        except kb.KbWriteUnknown:
            row_id = None
        except kb.KbWriteSkipped:
            logger.warning("Candidate %d not kept by LMU (duplicate, or its embedding failed)", number)
            store.update(number, state="skipped")
            if topic:
                self._ga_topics.update(ticket, state="open")
                return ga.format_learn_skipped_by_lmu(ticket).replace("工单", "补答"), None
            self._ga_tickets.update(ticket, learn_status="skipped", learn_rev=rev)
            return ga.format_learn_skipped_by_lmu(ticket), None
        except Exception as exc:
            logger.warning("Candidate %d write failed (%s)", number, type(exc).__name__)
            if topic:
                # QQ limits each button to one click. Reissue the same candidate with the original TTL.
                store.update(number, state="pending", decided_by="", decided_at=None, message_id="")
                await self._ga_candidate_preview(number)
                return f"补答 {ticket} 没写进知识库，请再点一次确认入库。", None
            if not self._ga_still_sent(ticket, rev):
                store.update(number, state="withdrawn")
                return ga.format_stale_button(ticket), None
            store.update(number, state="failed")
            return ga.format_candidate_already(number, row), None
        if not topic and not self._ga_still_sent(ticket, rev):
            removed, text = await self._ga_undo_write(ticket, rev, row_id, replaced, row["answer"])
            store.update(number, state="withdrawn" if removed else "unverified", row_id=row_id or "")
            if not removed:  # #99: the ticket remembers it too, should the candidate be trimmed
                self._ga_tickets.update(ticket, learn_status="unverified", learn_rev=rev)
            return text, None
        learned = self._ga_learned.add(row["question"], row["answer"], row_id or "", 0 if topic else ticket,
                                       row["decided_by"], time.time(), replaced=replaced, topic=ticket if topic else 0)
        if topic:
            self._ga_topics.update(ticket, state="answered", learned=learned, closed_at=time.time(),
                                   unverified=not row_id)
        else:
            self._ga_tickets.update(ticket, learn_status="learned" if row_id else "unverified",
                                    learned_number=learned, learn_rev=rev)
        store.update(number, state="written" if row_id else "unverified", learned=learned, row_id=row_id or "")
        if not row_id:
            logger.warning("Candidate %d write unconfirmed (learned %d)", number, learned)
            if topic:
                return ga.format_candidate_already(number, row), None
            return ga.format_learn_unknown(ticket, learned, row), None
        logger.info("Candidate %d written into the knowledge base as learned %d (row %s)", number, learned, row_id)
        text = ga.format_learned_replaced(ticket, learned, row) if replaced else ga.format_learned(ticket, learned, row, True)
        return (text.replace("工单", "补答", 1) if topic else text), self._ga_forget_keyboard(learned)

    async def _ga_replace_target(self, row: dict) -> Optional[dict]:
        """The row this candidate changes in place (#102), read again just before writing: None when
        the preview found none, or when that row is gone or now holds another question (then it
        is written as a new row). Raises KbError when LMU cannot say (the write then fails cleanly)."""
        planned = row.get("replaces")
        if not isinstance(planned, dict) or not planned.get("id"):
            # no row seen at preview (lookup failed, or a candidate from before #102): look once more, or
            # pushData may fold this into an existing row that 删知识 would then delete
            same = await self._kb.find_same(row["question"])
            if not same:
                return None
            planned = {k: same.get(k) or "" for k in ("id", "question", "answer", "source")}
        current = await self._kb.get_row(planned["id"])
        if current is None or kb._lmu_text(current["question"]) != kb._lmu_text(planned.get("question")):
            logger.info("Row %s changed since the preview; writing as a new row", planned["id"])
            return None
        return self._ga_original_of(current)

    @staticmethod
    def _ga_learned_source(entry):
        if entry.get("topic"):
            return f"{kb.TOPIC_SOURCE_PREFIX} {entry['topic']}"
        return f"{kb.LEARNED_SOURCE_PREFIX} {entry.get('ticket')}"

    def _ga_known_overwrite(self, row_id: Optional[str]) -> Optional[dict]:
        """pushData can land on an existing row: LMU itself rewrites a near-duplicate in place when the
        new text is 15% longer (generateVector). When that row is one of ours, keep what it held so
        删知识 restores it instead of deleting the row (#102 review)."""
        if not row_id:
            return None
        for _, entry in self._ga_learned.recent(ga.LEARNED_MAX_ENTRIES):
            if str(entry.get("row_id")) == str(row_id):
                replaced = entry.get("replaced")
                original = replaced if isinstance(replaced, dict) else {
                    "question": entry.get("question"), "answer": entry.get("answer"),
                    "source": self._ga_learned_source(entry)}
                logger.info("Row %s was an existing row LMU rewrote in place", row_id)
                return dict(original, id=str(row_id))
        return None

    def _ga_original_of(self, current: dict) -> dict:
        """What 删知识 should restore when *current* is overwritten: if *current* is itself one of our
        replacements, the content it replaced (so undoing any of them never brings back an answer
        the team already replaced); otherwise *current* as it is."""
        for _, entry in self._ga_learned.recent(ga.LEARNED_MAX_ENTRIES):
            replaced = entry.get("replaced")
            if (isinstance(replaced, dict) and str(entry.get("row_id")) == str(current["id"])
                    and kb._lmu_text(entry.get("answer")) == kb._lmu_text(current["answer"])):
                return dict(replaced, id=current["id"])
        return current

    async def _ga_remove_row(self, row_id: str, replaced: Optional[dict], answer: str = "") -> bool:
        """Take a learned row out again: a replaced row gets its old content back, a new one is
        deleted. A replaced row that no longer holds *answer* (a later ticket replaced it again) is
        left as it is: False. So is an added row a later ticket replaced (#102 review): deleting it
        would delete that ticket's answer. A row already gone counts as removed. Raises KbError when
        LMU refuses or cannot say."""
        current = await self._kb.get_row(row_id)
        if current is None:
            return True
        if kb._lmu_text(current["answer"]) != kb._lmu_text(answer):
            logger.info("Row %s no longer holds this answer; left as it is", row_id)
            return False
        if not replaced:
            await self._kb.delete_row(row_id)
            return True
        await self._kb.update_row(row_id, replaced["question"], replaced["answer"], replaced.get("source") or "")  # LMU stores an empty one as 手动修改
        return True

    def _ga_still_sent(self, number: int, rev: int) -> bool:
        entry = self._ga_tickets.get(number) or {}
        return entry.get("status") == "sent" and int(entry.get("sent_rev") or 0) == rev

    async def _ga_undo_write(self, number: int, rev: int, row_id: Optional[str],
                             replaced: Optional[dict] = None, answer: str = "") -> tuple:
        """Compensate only the interrupted write. A newer reply may already have its own row. A row
        that was changed in place (#102) gets its old content back."""
        if row_id:
            try:
                if not await self._ga_remove_row(row_id, replaced, answer):
                    raise kb.KbError("row replaced again since")
            except Exception as exc:
                logger.warning("Ticket %d: could not delete recalled row (%s)", number, type(exc).__name__)
            else:
                if (self._ga_tickets.get(number) or {}).get("sent_rev") == rev:
                    try:
                        self._ga_tickets.update(number, learn_status="undone")
                    except Exception as exc:
                        logger.warning("Ticket %d: could not save learn_status=undone (%s)", number, type(exc).__name__)
                logger.info("Ticket %d: row written during the recall %s again", number,
                            "restored" if replaced else "deleted")
                return True, (f"工单 {number} 的回答已经撤回，知识库里那条也恢复成原来的了。" if replaced else
                              f"工单 {number} 的回答已经撤回，刚写进知识库的那条也删掉了。")
        logger.warning("Ticket %d: a row may be left in the knowledge base after the recall", number)
        return False, f"工单 {number} 的回答已经撤回。" + ga.format_recall_check(number)

    async def _ga_unlearn(self, learned: int, by: str) -> str:
        entry = self._ga_learned.get(learned)
        if entry is None:
            return f"没有编号 {learned} 的知识（发「{ga.LEARNED_LIST_COMMAND}」看编号）。"
        if not entry.get("row_id"):
            return f"知识 {learned} 写入时没查到它在知识库里的编号，请到 LMU 后台删（来源是「{self._ga_learned_source(entry)}」）。"
        replaced = entry.get("replaced") if isinstance(entry.get("replaced"), dict) else None
        try:
            restored = await self._ga_remove_row(entry["row_id"], replaced, entry.get("answer") or "")
        except Exception as exc:
            logger.warning("Learned %d %s failed (%s)", learned, "restore" if replaced else "delete",
                           type(exc).__name__)
            if replaced:
                return (f"知识 {learned} 没恢复成原来那条。请到 LMU 后台按来源「{self._ga_learned_source(entry)}」找到它，改回原来的答案。")
            if entry.get("topic"):
                return f"知识 {learned} 没删掉，请到 LMU 后台按来源「{self._ga_learned_source(entry)}」核对。"
            return f"知识 {learned} 没删掉。" + ga.format_recall_check(entry["ticket"])
        self._ga_learned.pop(learned)
        ticket = self._ga_tickets.get(int(entry.get("ticket") or 0)) if entry.get("ticket") else None
        if ticket is not None and ticket.get("learned_number") == learned:
            self._ga_tickets.update(int(entry["ticket"]), learned_number=None, learn_status="deleted")
        logger.info("[%s] Learned %d %s by %s", self._log_tag, learned,
                    "restored to the row it replaced" if replaced else "deleted from the knowledge base",
                    "owner" if by == "群主" else "admin group")
        if not restored:
            return f"知识 {learned} 已撤销。知识库里那条后来又被别的工单改过，保留现在的内容，没有{'改回去' if replaced else '删掉'}。"
        return f"知识 {learned} 已撤销，知识库里那条恢复成原来的了。" if replaced else f"知识 {learned} 已从知识库删掉。"

    # ── Frequently asked questions (#89) ──

    async def _ga_group_questions(self, rows, cfg):
        raw = await self._ga_llm_text("qq_question_digest", qd.messages(rows), max_tokens=12000)
        return qd.classify(raw, rows, cfg.order_prefix)

    async def _ga_question_digest_tick(self, now):
        cfg = self._ga_config()
        rules = cfg.question_digest
        if not rules:
            return
        self._ga_question_log.prune(now, rules.keep_days)
        self._ga_refresh_topics(now)
        week = ga.digest_week(now)
        if not week:
            return
        state = self._ga_question_digest.load(week)
        if state.get("week") == week or state["attempts"] >= 3 or now < state.get("retry_at", 0):
            return
        if "numbers" not in state:
            monday, start, end = qd.week_window(now)
            rows = self._ga_question_log.recent(start, end)
            try:
                groups = await self._ga_group_questions(rows, cfg) if rows else []
            except Exception as exc:
                state["attempts"] += 1
                state["retry_at"] = now + 1800
                self._ga_question_digest.pending(state)
                logger.warning("Question digest: grouping failed (%s), attempt %d/3, %s", type(exc).__name__,
                               state["attempts"], "giving up this week" if state["attempts"] == 3 else "retry in 30 min")
                return
            previous = (monday - timedelta(days=7)).isoformat()
            state["numbers"] = self._ga_topics.select(groups, previous, now, rules)
            self._ga_question_digest.pending(state)
        report = self._ga_topics.report(state["numbers"], "上周")
        if report:
            if not await self._ga_notify(report, what="Weekly question digest"):
                return
            logger.info("Weekly question digest sent: %d topics", len(state["numbers"]))
        self._ga_question_digest.save(week)

    async def _ga_current_questions(self):
        async with self._ga_question_lock:
            cfg = self._ga_config()
            rules = cfg.question_digest
            if not rules:
                return "高频问题周报没打开。"
            now = time.time()
            monday, _, start = qd.week_window(now)
            cached = self._ga_question_cache
            if cached and cached[0] == monday and 0 <= now - cached[1] < 600:
                return cached[2]
            self._ga_question_log.prune(now, rules.keep_days)
            rows = self._ga_question_log.recent(start, now, inclusive=True)
            if not rows:
                report = "本周还没有问题记录。"
            else:
                try:
                    groups = await self._ga_group_questions(rows, cfg)
                except Exception as exc:
                    logger.warning("Question digest: manual grouping failed (%s)", type(exc).__name__)
                    report = "这次没能归类，请 10 分钟后再试。"
                else:
                    numbers = self._ga_topics.select(groups, monday.isoformat(), now, rules)
                    report = self._ga_topics.report(numbers, "本周") or "本周还没有符合条件的高频问题。"
            self._ga_question_cache = monday, time.time(), report
            return report

    def _ga_refresh_topics(self, now, *, startup=False):
        """Repair an interrupted distillation on restart. Never reopen an uncertain LMU write."""
        for n in self._ga_topics.numbers():
            topic = self._ga_topics.get(n)
            if topic["state"] != "answering":
                continue
            candidate = topic.get("candidate")
            if not candidate and not startup:  # still distilling
                continue
            row = self._ga_candidates.current(candidate) if candidate else None
            if row and (row.get("origin"), row["ticket"], row["rev"]) != ("topic", n, topic["rev"]):
                row = None
            if not row or row["state"] in ("expired", "rejected", "unsafe", "skipped", "withdrawn"):
                self._ga_topics.update(n, state="open", candidate=None)
            elif row["state"] in ("written", "unverified"):
                self._ga_topics.update(n, state="answered", closed_at=now, learned=row.get("learned"),
                                       unverified=row["state"] == "unverified")
        rules = self._ga_config().question_digest
        if rules:
            self._ga_topics.prune(now, rules.keep_days)

    async def _ga_question_command(self, command, actor, respond, reply_to):
        op, n, draft = command
        if op == "高频问题":
            await respond(await self._ga_current_questions())
            return
        self._ga_refresh_topics(time.time())
        topic = self._ga_topics.get(n)
        if not topic:
            await respond(f"没有编号 {n} 的高频问题。")
        elif topic["state"] == "answered":
            if topic.get("unverified"):
                await respond(f"补答 {n} 写入结果待核对，请到 LMU 后台按来源「qq-bot补答 {n}」核对，不要重复入库。")
            else:
                await respond(f"问题 {n} 已经补答过了（知识 {topic['learned']}）。")
        elif topic["state"] == "skipped":
            await respond(f"问题 {n} 已跳过。")
        elif op == "跳过":
            candidate = topic.get("candidate") if topic["state"] == "answering" else None
            row = self._ga_candidates.get(candidate) if candidate else None
            if row and row["state"] == "writing":
                await respond(f"问题 {n} 正在写入，不能跳过。")
                return
            self._ga_topics.update(n, state="skipped", closed_at=time.time())
            if row and row["state"] in ("pending", "failed"):
                self._ga_candidates.update(candidate, state="withdrawn")
            await respond(f"问题 {n} 已跳过。")
        elif topic["state"] == "answering":
            await respond(f"问题 {n} 正在等确认入库。")
            candidate = topic.get("candidate")
            if candidate and not (self._ga_candidates.get(candidate) or {}).get("message_id"):
                await self._ga_candidate_preview(candidate, reply_to)
        elif not draft:
            await respond(f"请发「补答 {n} 要告诉用户的话」。")
        elif not self._kb.enabled:
            await respond(ga.CANDIDATE_NO_KB)
        else:
            rev = topic["rev"] + 1
            self._ga_topics.update(n, state="answering", rev=rev, candidate=None)
            entry = dict(question="\n".join([topic["title"], *topic["samples"]]), draft=draft, drafted_by=actor)
            try:
                try:
                    qa = await self._ga_distill(entry)
                except Exception as exc:
                    logger.warning("Topic %d distill failed (%s)", n, type(exc).__name__)
                    await respond(f"问题 {n} 没整理成通用问答，没入库，请稍后重新补答。")
                    return
                if self._ga_topics.eligible(n, rev):
                    await self._ga_prepare_candidate(n, rev, actor, respond, entry, qa, reply_to, origin="topic")
            finally:
                if self._ga_topics.eligible(n, rev) and not topic.get("candidate"):
                    self._ga_topics.update(n, state="open")

    async def _ga_digest_tick(self, now: float) -> None:
        """Monday 10:00 (Beijing) or the first round after it: last week's learned Q&As to the admin
        group, once a week. Nothing learned: nothing sent (the week still counts as done)."""
        week = ga.digest_week(now)
        if week is None or not self._kb.enabled or week == self._ga_digest.last():
            return
        start, end = ga.digest_window(week)
        rows = [(n, e) for n, e in self._ga_learned.since(start) if float(e.get("at") or 0) < end]
        if rows:
            if not await self._ga_notify(ga.format_weekly_digest(rows), what="Weekly learned digest"):
                return  # #86 review: not marked done, the next round tries again
            logger.info("[%s] Weekly learned digest sent: %d entries", self._log_tag, len(rows))
        self._ga_digest.save(week)

    @staticmethod
    def _ga_command_kind(command: ga.OwnerCommand) -> str:
        """Which numbering N belongs to: a join request, a removal, a recent leave or a blacklist entry."""
        if command.op in ga.KICK_OPS:
            return "kick"
        if command.op in ga.BLACKLIST_OPS:
            return command.op  # 拉黑 N: a recent leave; 移出黑名单 N: a blacklist entry
        return "review"

    async def _ga_execute_owner_command(self, command: ga.OwnerCommand, actor: str = "群主",
                                        by: str = "owner") -> str:
        """Approve / decline pending request N, or act on removal N; returns the reply for the owner.
        With an admin group (issue #62), *actor* is remembered with N, so a second click on the same
        notice says who did it. One command per N at a time (issue #62 review): a click on N while
        another one for N still waits for QQ is answered "正在处理" and not run, so two people cannot
        kick and ignore, or approve and decline, the same N at once. *by* names the actor in logs."""
        key = (self._ga_command_kind(command), command.number)
        busy = self._ga_inflight.get(key)
        if busy is not None:
            logger.info("[%s] %s %d refused (%s): %s #%d is still being handled", self._log_tag, command.word,
                        command.number, by, key[0], command.number)
            return ga.format_in_progress(command.number, busy)
        self._ga_inflight[key] = actor
        try:
            return await self._ga_run_one_command(command, actor, by)
        finally:
            self._ga_inflight.pop(key, None)

    async def _ga_run_one_command(self, command: ga.OwnerCommand, actor: str, by: str) -> str:
        if command.op in ga.KICK_OPS:
            reply = await self._ga_execute_kick_command(command, by)
            if self._ga_kicks.get(command.number) is None:
                self._ga_note_handled("kick", command, actor, reply)
            return reply
        if command.op in ga.BLACKLIST_OPS:
            return await self._ga_execute_blacklist_command(command, by)
        entry = self._ga_pending.get(command.number)
        if entry is None and ("review", command.number) in self._ga_handled:
            return ga.format_already_handled(command.number, self._ga_handled[("review", command.number)], "review")
        ban_number = (self._ga_blacklist.find(str(entry.get("member_openid") or ""))
                      if entry is not None and command.op == "approve" else None)
        if entry is None:
            reply = f"没有编号 {command.number} 的待审批申请（可能已处理）。"
        elif ban_number is not None:
            # Blacklisted after this request was filed (issue #66 review): an old 通过 button must not let
            # them in. The request stays pending; 拒绝 N still works.
            logger.info("[%s] Join request #%d not approved: member is on blacklist #%d", self._log_tag,
                        command.number, ban_number)
            reply = (f"{ga.who(entry)} 在机器人黑名单里（编号 {ban_number}），没有通过 {command.number}。"
                     f"确实要通过的话，先回复「移出黑名单 {ban_number}」再通过。")
        else:
            who = ga.who(entry)
            try:
                await self._ga_review(entry.get("group_openid", ""), entry.get("member_openid", ""),
                                      entry.get("join_request_id"), command.op)
            except Exception as exc:
                logger.warning("[%s] %s #%d failed: %s", self._log_tag, command.op, command.number, exc)
                reply = f"{command.word} {command.number} 失败：{exc}"
            else:
                self._ga_pending.pop(command.number)
                logger.info("[%s] Join request #%d %s by %s", self._log_tag, command.number, command.op, by)
                reply = f"已{command.word} {command.number}：{who}"
                self._ga_remember_handled(("review", command.number), actor, f"已{command.word}")
        return reply

    _GA_HANDLED_MAX = 500

    def _ga_note_handled(self, kind: str, command: ga.OwnerCommand, actor: str, reply: str) -> None:
        """Remember who closed removal N, unless it was not there in the first place or was the owner."""
        key = (kind, command.number)
        if key in self._ga_handled or reply.startswith(("没有编号", "编号")):
            return
        self._ga_remember_handled(key, actor, {"kick": "已踢出", "ban": "已踢出并拉黑",
                                               "ignore": "已忽略"}.get(command.op, "已处理"))

    def _ga_remember_handled(self, key: tuple, actor: str, word: str) -> None:
        if not self._ga_config().admin_group:
            return  # only the owner acts: keep the old "（可能已处理）" reply
        self._ga_handled.pop(key, None)
        self._ga_handled[key] = {"actor": actor, "word": word}
        while len(self._ga_handled) > self._GA_HANDLED_MAX:
            self._ga_handled.pop(next(iter(self._ga_handled)))

    async def _ga_execute_kick_command(self, command: ga.OwnerCommand, by: str = "owner") -> str:
        """踢出 / 踢出拉黑 / 忽略 removal N (issue #7). A failed kick keeps N so the owner can retry; a
        kick that worked closes N even when blacklisting then fails. Never removes the owner."""
        number = command.number
        entry = self._ga_kicks.get(number)
        if entry is None and ("kick", number) in self._ga_handled:
            return ga.format_already_handled(number, self._ga_handled[("kick", number)], "kick")
        if entry is None:
            return f"没有编号 {number} 的待处理成员（可能已处理）。"
        who = ga.who(entry)
        if command.op == "ignore":
            self._ga_kicks.pop(number)
            logger.info("[%s] Removal #%d ignored by %s", self._log_tag, number, by)
            return f"已忽略 {number}：{who}，不踢出。"
        group_openid = str(entry.get("group_openid") or "")
        member_openid = str(entry.get("member_openid") or "")
        if member_openid == self._ga_config().owner_openid:
            self._ga_kicks.pop(number)
            logger.warning("[%s] Removal #%d refused: target is the owner", self._log_tag, number)
            return f"编号 {number} 是群主本人，不会踢出。"
        try:
            await self._ga_remove_member(group_openid, member_openid)
        except Exception as exc:
            logger.warning("[%s] Removal #%d (%s) failed: member_openid=%s %s",
                           self._log_tag, number, command.op, member_openid, exc)
            return f"踢出 {number} 失败：{ga.explain_kick_error(exc)}"
        self._ga_kicks.pop(number)
        logger.info("[%s] Removal #%d: member_openid=%s removed by %s", self._log_tag, number, member_openid, by)
        banned = self._ga_ban(entry, command.op)  # kicked by the team: on the bot's blacklist (issue #66)
        bot_note = f"已加入机器人黑名单（编号 {banned[0]}），再申请入群会被自动拒绝。" if banned else ""
        if command.op != "ban":
            return f"已踢出 {number}：{who}。{bot_note}"
        try:
            await self._ga_blacklist_member(group_openid, member_openid)
        except Exception as exc:
            logger.warning("[%s] Removal #%d blacklist failed: member_openid=%s %s",
                           self._log_tag, number, member_openid, exc)
            return f"已踢出 {number}：{who}。{bot_note}但 QQ 群黑名单拉黑失败：{ga.explain_kick_error(exc)}"
        logger.info("[%s] Removal #%d: member_openid=%s blacklisted", self._log_tag, number, member_openid)
        return f"已踢出并拉黑 {number}：{who}。{bot_note}"

    # ── REST helpers ──

    # ── Private-chat follow-up (issue #48) ──

    _GA_WAKEUP_TICK_SECONDS = 60
    _GA_WAKEUP_PRUNE_SECONDS = 3600

    async def _ga_wakeup_intake(self, cfg: ga.GroupAdminConfig, openid: str, content: str, msg_id: str) -> bool:
        """Every private message from an allowed user: move the recall anchor; take "不用了" and a
        typed "已解决 / 还没解决" for a follow-up of theirs (True = handled, the agent does not see it);
        queue a follow-up when the question matches ``wakeup_followup.keywords``. Never raises."""
        try:
            # Off: nothing is recorded or intercepted, even for follow-ups left from when it was on.
            if cfg.wakeup is None or not openid or not self._is_dm_intake_allowed(openid):
                return False
            now = time.time()
            store = self._ga_wakeups
            store.touch(openid, now)
            if store.has_followup(openid):
                if ga.is_wakeup_stop(content):
                    store.opt_out(openid)
                    logger.info("[%s] Wakeup: user=%s asked for no more follow-ups", self._log_tag, openid[:8])
                    await self._send_c2c_text(openid, ga.WAKEUP_STOP_REPLY, reply_to=msg_id)
                    return True
                kind = ga.wakeup_text_answer(content)
                record = store.take_sent(openid, None, now) if kind else None
                if record is not None:
                    await self._ga_wakeup_answer(cfg, openid, kind, record, msg_id=msg_id)
                    return True
            if cfg.wakeup is not None and ga.wakeup_matches(content, cfg.wakeup):
                wakeup_id = store.schedule(openid, content, now, cfg.wakeup.delay_seconds)
                if wakeup_id:
                    due = store.get(openid).get("task", {}).get("due") or now
                    logger.info("[%s] Wakeup follow-up %s queued: user=%s due=%s (Beijing)", self._log_tag,
                                wakeup_id, openid[:8], time.strftime("%m-%d %H:%M", time.gmtime(due + 8 * 3600)))
        except Exception:
            logger.exception("[%s] Wakeup follow-up intake failed; message handled normally", self._log_tag)
        return False

    def _ga_start_wakeup_loop(self) -> None:
        if not self._ga_wakeup_loop_started:
            self._ga_wakeup_loop_started = True
            self._ga_spawn(self._ga_wakeup_loop())

    async def _ga_wakeup_loop(self) -> None:
        """Every minute: send the follow-ups that are due. Runs for the adapter's lifetime; the queue
        lives in the JSON file, so a restart picks it up again."""
        last_prune = 0.0
        while True:
            await asyncio.sleep(self._GA_WAKEUP_TICK_SECONDS)
            try:
                await self._ga_digest_tick(time.time())  # issue #85: weekly learned digest
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[%s] Weekly learned digest failed", self._log_tag)
            try:
                await self._ga_question_digest_tick(time.time())
            except Exception as exc:
                logger.warning("Weekly question digest failed (%s)", type(exc).__name__)
            try:
                if self._ga_config().wakeup is None:  # off: no rounds, no file writes
                    continue
                now = time.time()
                if now - last_prune >= self._GA_WAKEUP_PRUNE_SECONDS:
                    self._ga_wakeups.prune(now)
                    last_prune = now
                await self._ga_wakeup_tick(now)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[%s] Wakeup follow-up round failed", self._log_tag)

    async def _ga_wakeup_tick(self, now: float) -> None:
        if self._ga_config().wakeup is None:
            return
        for n, (openid, task) in enumerate(self._ga_wakeups.due(now)):
            if n:
                await asyncio.sleep(0.5)
            await self._ga_send_wakeup(openid, task, now)

    async def _ga_send_wakeup(self, openid: str, task: dict, now: float) -> None:
        """POST one recall message (``is_wakeup``) with [已解决] [还没解决]; without the buttons if QQ
        refuses them. A QQ error (e.g. 40034122 period used up, 40034123 not supported, 40054013 the
        user refuses messages) drops the task; network errors are retried on later rounds."""
        wakeup_id = str(task.get("id") or "")
        text = ga.format_wakeup_message(str(task.get("question") or ""))
        body = self._build_text_body(text)
        body["is_wakeup"] = True
        try:
            try:
                await self._ga_post_c2c_message(openid, {
                    **body, "keyboard": _Keyboard({"content": {"rows": ga.wakeup_keyboard_rows(wakeup_id)}}).to_dict()})
            except ga.QQApiError as exc:
                if exc.code in ga.WAKEUP_FINAL_CODES:
                    raise
                logger.warning("[%s] Wakeup follow-up %s with buttons failed (%s); sending without buttons",
                               self._log_tag, wakeup_id, exc)
                await self._ga_post_c2c_message(openid, {
                    **self._build_text_body(text + "\n回复「已解决」或「还没解决」即可。"), "is_wakeup": True})
        except Exception as exc:
            final = isinstance(exc, ga.QQApiError) and exc.code is not None
            dropped = self._ga_wakeups.mark_failed(openid, final=final)
            reason = ga.WAKEUP_FINAL_CODES.get(exc.code) if isinstance(exc, ga.QQApiError) else None
            extra = f" {reason}" if reason and reason not in str(exc) else ""
            logger.warning("[%s] Wakeup follow-up %s to user=%s failed (%s%s); %s", self._log_tag, wakeup_id,
                           openid[:8], exc, extra, "dropped" if dropped else "will retry")
            return
        self._ga_wakeups.mark_sent(openid, now)
        logger.info("[%s] Wakeup follow-up %s sent: user=%s", self._log_tag, wakeup_id, openid[:8])

    async def _ga_post_c2c_message(self, openid: str, body: dict) -> dict:
        """POST /v2/users/{openid}/messages; HTTP >= 400 or a non-zero ``code`` raises ``ga.QQApiError``
        with QQ's code (the bundled ``_api_request`` keeps only the message text)."""
        client = self._require_http_client()
        resp = await client.post(f"{API_BASE}/v2/users/{quote(openid, safe='')}/messages",
                                 headers=await self._auth_headers(), json=body, timeout=DEFAULT_API_TIMEOUT)
        try:
            data = resp.json()
        except Exception:
            data = None
        if not isinstance(data, dict):
            data = {}
        code = data.get("code") or data.get("err_code")
        if resp.status_code >= 400 or code:
            detail = data.get("message") or ("" if data else (getattr(resp, "text", "") or "")[:200])
            raise ga.QQApiError(f"HTTP {resp.status_code}: {detail}", code=code)
        return data

    async def _ga_on_wakeup_click(self, d: dict, event) -> None:
        """[✅ 已解决] / [🙋 还没解决] under a follow-up. Only the user it was sent to (C2C)."""
        if not event.id or self._dedup.is_duplicate(f"group-admin-click:{event.id}"):
            return
        parsed = ga.parse_wakeup_data(event.button_data)
        operator = str(event.operator_openid or "")
        allowed = parsed is not None and event.scene == "c2c" and bool(operator)
        try:
            await self._acknowledge_interaction(event.id, INTERACTION_OK if allowed else INTERACTION_NO_PERMISSION)
        except Exception as exc:
            logger.warning("[%s] Failed to ACK interaction %s: %s", self._log_tag, event.id, exc)
        if not allowed:
            logger.warning("[%s] Wakeup click refused: scene=%s data=%r", self._log_tag, event.scene,
                           event.button_data)
            return
        kind, wakeup_id = parsed
        event_id = str(d.get("_ga_event_id") or "")
        record = self._ga_wakeups.take_sent(operator, wakeup_id, time.time())
        if record is None:
            logger.info("[%s] Wakeup click on unknown or expired follow-up %s", self._log_tag, wakeup_id)
            await self._ga_reply_to_click(operator, event_id, ga.WAKEUP_EXPIRED_REPLY)
            return
        await self._ga_wakeup_answer(self._ga_config(), operator, kind, record, event_id=event_id)

    async def _ga_wakeup_answer(self, cfg: ga.GroupAdminConfig, openid: str, kind: str, record: dict, *,
                                event_id: str = "", msg_id: str = "") -> None:
        now = time.time()
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "scene": "c2c",
               "wakeup_id": record.get("id"), "question_len": len(str(record.get("question") or ""))}
        if kind == "ok":
            ga.append_feedback(self._ga_feedback_path, {**row, "status": "wakeup_resolved"})
            logger.info("[%s] Wakeup follow-up %s: resolved", self._log_tag, record.get("id"))
            reply = ga.WAKEUP_RESOLVED_REPLY
        else:
            ga.append_feedback(self._ga_feedback_path, {**row, "status": "wakeup_escalated",
                                                        "question": record.get("question")})
            ticket = ga.format_wakeup_ticket(record, await self._ga_user_name(openid), openid)
            if await self._ga_notify(ticket, what=f"Wakeup ticket {record.get('id')}"):
                logger.info("[%s] Wakeup follow-up %s: not resolved, ticket sent to the %s", self._log_tag,
                            record.get("id"), "admin group" if cfg.admin_group else "owner")
            reply = ga.WAKEUP_HUMAN_REPLY
        if event_id or not msg_id:
            await self._ga_reply_to_click(openid, event_id, reply)
        else:
            try:
                await self._send_c2c_text(openid, reply, reply_to=msg_id)
            except Exception as exc:
                logger.warning("[%s] Could not answer user=%s about follow-up: %s", self._log_tag, openid[:8], exc)

    async def _ga_user_name(self, openid: str) -> str:
        """``username`` from GET /v2/users/{openid}/info, or "" (the ticket then shows the openid prefix)."""
        try:
            data = await self._api_request("GET", f"/v2/users/{quote(openid, safe='')}/info")
            return str((data or {}).get("username") or "")
        except Exception as exc:
            logger.info("[%s] User info lookup for %s failed: %s", self._log_tag, openid[:8], _short_ids(exc, openid))
            return ""

    async def _ga_on_c2c_reject(self, d: dict) -> None:
        openid = str(d.get("openid") or "")
        if openid and self._ga_config().wakeup is not None:  # off: do not keep anyone's openid
            self._ga_wakeups.opt_out(openid)
            logger.info("[%s] Wakeup: user=%s turned proactive messages off; no follow-ups", self._log_tag, openid[:8])

    async def _ga_on_c2c_receive(self, d: dict) -> None:
        openid = str(d.get("openid") or "")
        if openid and self._ga_config().wakeup is not None:
            self._ga_wakeups.opt_in(openid)
            logger.info("[%s] Wakeup: user=%s turned proactive messages on", self._log_tag, openid[:8])

    async def _ga_post_group_api(self, group_openid: str, suffix: str, body: dict) -> dict:
        """POST /v2/groups/{group}/{suffix}; returns the JSON body. HTTP >= 400, or a non-zero
        ``code`` in the body, raises ``ga.QQApiError``."""
        if not group_openid:
            raise ga.QQApiError("missing group_openid")
        client = self._require_http_client()
        resp = await client.post(f"{API_BASE}/v2/groups/{quote(group_openid, safe='')}/{suffix}",
                                 headers=await self._auth_headers(), json=body, timeout=DEFAULT_API_TIMEOUT)
        try:
            data = resp.json()
        except Exception:
            data = None
        if not isinstance(data, dict):
            data = {}
        code = data.get("code") or data.get("err_code")
        if resp.status_code >= 400 or code:
            detail = data.get("message") or ("" if data else (getattr(resp, "text", "") or "")[:200])
            raise ga.QQApiError(f"HTTP {resp.status_code}: {detail}", code=code)
        return data

    async def _ga_remove_member(self, group_openid: str, member_openid: str) -> None:
        """POST /v2/groups/{group}/batch_remove_members with one openid."""
        if not member_openid:
            raise ga.QQApiError("missing member_openid")
        data = await self._ga_post_group_api(group_openid, "batch_remove_members",
                                             {"member_openids": [member_openid]})
        result = data.get("remove_members_result")
        if result not in (None, "", "success"):
            raise ga.QQApiError(f"remove_members_result={result}")

    async def _ga_blacklist_member(self, group_openid: str, member_openid: str) -> None:
        """POST /v2/groups/{group}/member_blacklist op=add; only works once the member is out."""
        data = await self._ga_post_group_api(group_openid, "member_blacklist",
                                             {"op": "add", "member_openids": [member_openid]})
        if member_openid in (data.get("fail_openids") or []):
            raise ga.QQApiError("QQ 返回该成员拉黑失败（fail_openids）")

    async def _ga_review(self, group_openid: str, member_openid: str, join_request_id: Any, op: str,
                         reject_reason: str = "") -> None:
        """POST /v2/groups/{group}/approval_join_request/{member}; op approve|decline, never blacklists
        (add_to_member_blacklist is never sent). Uses the adapter's HTTP client and token; any 2xx
        (body may be ``{}``) is success."""
        if not group_openid or not member_openid:
            raise RuntimeError("missing group_openid or member_openid")
        body: dict[str, Any] = {"op": op}
        if join_request_id:
            body["join_request_id"] = str(join_request_id)
        if reject_reason and op == "decline":
            body["reject_reason"] = reject_reason
        path = f"/v2/groups/{quote(group_openid, safe='')}/approval_join_request/{quote(member_openid, safe='')}"
        client = self._require_http_client()
        resp = await client.post(f"{API_BASE}{path}", headers=await self._auth_headers(), json=body,
                                 timeout=DEFAULT_API_TIMEOUT)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("message")
            except Exception:
                detail = (resp.text or "")[:200]
            raise _ReviewHTTPError(resp.status_code, detail)

    async def _ga_recall_group_message(self, group_openid: str, message_id: str) -> bool:
        """DELETE /v2/groups/{group}/messages/{id} (issue #13). True on any 2xx (the body may be
        empty); False, with a warning, on 403 / 404 (no permission, too old, already gone) or any
        other failure. Never raises, so callers can tidy up best-effort."""
        if not group_openid or not message_id:
            return False
        path = f"/v2/groups/{quote(group_openid, safe='')}/messages/{quote(str(message_id), safe='')}"
        try:
            client = self._require_http_client()
            resp = await client.request("DELETE", f"{API_BASE}{path}", headers=await self._auth_headers(),
                                        timeout=DEFAULT_API_TIMEOUT)
        except Exception as exc:
            logger.warning("[%s] Recall of message %s in group_openid=%s failed: %s", self._log_tag, message_id,
                           group_openid, exc)
            return False
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("message")
            except Exception:
                detail = (resp.text or "")[:200]
            logger.warning("[%s] Recall of message %s in group_openid=%s refused: HTTP %d %s", self._log_tag,
                           message_id, group_openid, resp.status_code, detail)
            return False
        logger.info("[%s] Recalled message %s in group_openid=%s", self._log_tag, message_id, group_openid)
        return True

    async def _ga_recall_message(self, scene: str, target: str, message_id: str) -> bool:
        """Group: ``_ga_recall_group_message``; private (#114): DELETE /v2/users/{openid}/messages/{id},
        same rules (True on any 2xx, never raises)."""
        if scene != "c2c":
            return await self._ga_recall_group_message(target, message_id)
        if not target or not message_id:
            return False
        path = f"/v2/users/{quote(target, safe='')}/messages/{quote(str(message_id), safe='')}"
        try:
            client = self._require_http_client()
            resp = await client.request("DELETE", f"{API_BASE}{path}", headers=await self._auth_headers(),
                                        timeout=DEFAULT_API_TIMEOUT)
        except Exception as exc:
            logger.warning("[%s] Recall of a private message to user=%s failed: %s", self._log_tag, target[:8], _short_ids(exc, target))
            return False
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("message")
            except Exception:
                detail = (resp.text or "")[:200]
            logger.warning("[%s] Recall of a private message to user=%s refused: HTTP %d %s", self._log_tag,
                           target[:8], resp.status_code, detail)
            return False
        logger.info("[%s] Recalled a private message to user=%s", self._log_tag, target[:8])
        return True

    _GA_NAME_TTL = 1800  # seconds a looked-up nickname is kept
    _GA_NAME_MISS_TTL = 300  # seconds a failed lookup is remembered, so QQ is not asked again and again
    _GA_NAME_CACHE_MAX = 1000

    async def _ga_entry(self, d: dict) -> dict:
        """``entry_from_event`` plus, when the event carries no nickname, one looked-up nickname."""
        entry = ga.entry_from_event(d)
        if not entry["username"] and entry["group_openid"] and entry["member_openid"]:
            entry["username"] = await self._ga_nickname(entry["group_openid"], entry["member_openid"])
        return entry

    async def _ga_nickname(self, group_openid: str, member_openid: str) -> str:
        """Nickname from ``GET /v2/groups/{group}/members/{member}`` (issue #11), cached in memory.
        Any failure (no permission, not a member yet, network) gives "" and is cached for a short
        while; it never blocks the notice. The first failure is logged at INFO, later ones at DEBUG."""
        key = (group_openid, member_openid)
        now = time.monotonic()
        hit = self._ga_names.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        try:
            data = await self._api_request(
                "GET", f"/v2/groups/{quote(group_openid, safe='')}/members/{quote(member_openid, safe='')}")
            name = ga.display_name(data) or ga.display_name((data or {}).get("user"))
        except Exception as exc:
            log = logger.debug if self._ga_name_lookup_warned else logger.info
            self._ga_name_lookup_warned = True
            log("[%s] Nickname lookup failed, showing the openid instead: %s", self._log_tag, exc)
            name = ""
        self._ga_names.pop(key, None)
        self._ga_names[key] = (now + (self._GA_NAME_TTL if name else self._GA_NAME_MISS_TTL), name)
        while len(self._ga_names) > self._GA_NAME_CACHE_MAX:
            self._ga_names.pop(next(iter(self._ga_names)))  # oldest first
        return name

    async def _ga_group_label(self, group_openid: str) -> str:
        """The group name when /v2/groups/{id}/info answers, else the bare openid."""
        name = self._ga_group_names.get(group_openid, "")
        if not name:
            try:
                data = await self._api_request("GET", f"/v2/groups/{quote(group_openid, safe='')}/info")
                name = str((data or {}).get("group_name") or "").strip()
            except Exception as exc:
                logger.debug("[%s] Group info lookup failed for %s: %s", self._log_tag, group_openid, exc)
            name = ga.clean_group_label(name)  # #99: QQ's name goes into Markdown notices
            if name:
                self._ga_group_names[group_openid] = name
        return name or group_openid  # the openid only when the group name is unknown
