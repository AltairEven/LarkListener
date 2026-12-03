from __future__ import annotations

import logging
import subprocess
from datetime import datetime
from enum import Enum
from typing import Any, Optional

from lark_listener.binaries import (LarkCliError, lark_cli, lark_cli_json,
                                    get_chat_name as _binaries_get_chat_name)
from lark_listener.chats import ChatClass, ChatRegistry
from lark_listener.common import chunked

logger = logging.getLogger("lark_listener")


class MessageCategory(Enum):
    P2P = "p2p"
    AT_ME = "at_me"
    KEYWORD = "keyword"
    AT_ALL = "at_all"
    SPECIAL = "special"


# 单次 --page-all 最多拉 40 页 × 50 = 2000 条（实测约 80 秒），超出的凭
# page_token 续拉；_MAX_SEARCH_CALLS 是防 API 异常时无限翻页的保险丝。
_SEARCH_TIMEOUT = 180
_MAX_SEARCH_CALLS = 10

# +messages-read-status 单次最多查询的消息数（接口限制）。
_READ_BATCH = 50


# 机器人应用名的模块级成功缓存（app_id → app_name）：应用名基本不变，
# 守护进程生命周期内每个 app 只查一次。
_APP_NAME_CACHE: dict[str, str] = {}


def _sent_at(msg: dict) -> str:
    return str(msg.get("create_time") or "")


class Fetcher:
    def __init__(self, keywords: Optional[list[str]] = None,
                 registry=None, special_max_messages: int = 20):
        self.keywords = keywords or []
        self.registry = registry or ChatRegistry()
        self.special_max_messages = special_max_messages
        # 实例级失败记录：权限未批（210508）等失败本轮不重试，下轮新实例再试。
        self._app_name_failed: set[str] = set()
        # 本轮拉回的全部消息（含未入选、已读的），fetch_context 的取材来源。
        self._pool: list[dict[str, Any]] = []

    def fetch(
        self,
        start: datetime,
        end: datetime,
        processed_ids: set[str],
        exclude_chat_ids: Optional[set[str]] = None,
        unread_only: bool = False,
    ) -> dict[MessageCategory, list[dict[str, Any]]]:
        """拉取窗口内消息并归类。固定三次搜索，与群数、关键词数无关：
        私聊 / @我 / 群全量；关键词与特别关注在群全量里本地归类。
        任一搜索失败抛 LarkCliError——绝不当成「没有消息」推进窗口。"""
        seen_ids: set[str] = set(processed_ids)
        _exclude = exclude_chat_ids or set()
        result = {cat: [] for cat in MessageCategory}

        p2p_msgs = self._search(start, end, "p2p")
        # @我 单独搜：实测按 mentions 本地判断会漏。
        at_msgs = self._search(start, end, "group", is_at_me=True)
        group_msgs = self._search(start, end, "group")
        self._pool = p2p_msgs + group_msgs
        self.registry.refresh({m["chat_id"] for m in at_msgs + group_msgs
                               if m.get("chat_id")} - _exclude)

        def fresh(msgs):
            for msg in msgs:
                if msg["message_id"] not in seen_ids and msg.get("chat_id") not in _exclude:
                    yield msg

        def claim(cat, msg):
            result[cat].append(msg)
            seen_ids.add(msg["message_id"])

        # Priority order: P2P > AT_ME > AT_ALL > SPECIAL > KEYWORD
        for msg in fresh(p2p_msgs):
            claim(MessageCategory.P2P, msg)

        for msg in fresh(at_msgs):
            content = str(msg.get("content") or "")
            # "@_all" 是飞书原始 content 的 @所有人 占位符（搜索 API 的
            # is_at_me 把 @所有人 也算「@我」返回）。
            is_at_all = ("@everyone" in content or "@所有人" in content
                         or "@all" in content or "@_all" in content)
            if is_at_all and self._classify(msg) is ChatClass.MUTED:
                # 勿扰群 @所有人：仅命中关键词才收——跳过且不标 seen，
                # 留给下面的关键词匹配捞（命中即归关键词区）。
                continue
            claim(MessageCategory.AT_ALL if is_at_all else MessageCategory.AT_ME, msg)

        for msg in fresh(group_msgs):
            if self._classify(msg) is ChatClass.SPECIAL:
                claim(MessageCategory.SPECIAL, msg)
                continue
            text = str(msg.get("content") or "").lower()
            keyword = next((k for k in self.keywords if k and k.lower() in text), None)
            if keyword:
                msg["matched_keyword"] = keyword
                claim(MessageCategory.KEYWORD, msg)

        if unread_only:
            self._drop_read(result)
        self._cap_special(result)

        # Fill in missing chat names for group messages
        self._fill_chat_names(result)
        # Fill in bot app names for app senders (p2p bot chats have no other name source)
        self._fill_app_sender_names(result)

        return result

    def _drop_read(self, result: dict[MessageCategory, list[dict[str, Any]]]) -> None:
        """去掉当前用户已读的消息。查不出状态的（调用失败、旧版 lark-cli 没有该
        命令、接口不支持）一律算未读——宁可多推，不漏推。"""
        ids = [m["message_id"] for msgs in result.values() for m in msgs]
        read: set[str] = set()
        for n, chunk in enumerate(chunked(ids, _READ_BATCH)):
            try:
                data = lark_cli_json("im", "+messages-read-status",
                                     "--message-ids", ",".join(chunk),
                                     "--as", "user", "--format", "json", timeout=30)
            except LarkCliError as e:
                # 失败多半是持续性的（旧版 CLI、缺授权）：不再试后面的批次。
                logger.warning("已读状态查询失败，%d 条消息按未读处理：%s",
                               len(ids) - n * _READ_BATCH, e)
                break
            read |= {i.get("message_id") for i in data.get("items") or []
                     if isinstance(i, dict) and i.get("is_read") is True}
        if read:
            logger.info("跳过 %d 条已读消息", len(read))
        for cat, msgs in result.items():
            result[cat] = [m for m in msgs if m["message_id"] not in read]

    def _cap_special(self, result: dict[MessageCategory, list[dict[str, Any]]]) -> None:
        """特别关注群每群只留最近 special_max_messages 条。"""
        by_chat: dict[str, list] = {}
        for m in result[MessageCategory.SPECIAL]:
            by_chat.setdefault(m["chat_id"], []).append(m)
        kept: list[dict[str, Any]] = []
        dropped_ids: set[str] = set()
        for cid, msgs in by_chat.items():
            msgs.sort(key=_sent_at)
            dropped = msgs[:-self.special_max_messages]
            if dropped:
                # no silent caps：截断必须留痕
                logger.info("特别关注群 %s 本轮 %d 条超出上限 %d，丢弃最早 %d 条",
                            cid, len(msgs), self.special_max_messages, len(dropped))
                dropped_ids |= {m["message_id"] for m in dropped}
            kept += msgs[-self.special_max_messages:]
        result[MessageCategory.SPECIAL] = kept
        # 同步移出上下文来源：被上限丢弃的消息不得换个身份进 AI prompt。
        self._pool = [m for m in self._pool if m["message_id"] not in dropped_ids]

    def fetch_context(
        self,
        categorized: dict[MessageCategory, list[dict[str, Any]]],
        limit: int = 20,
    ) -> dict[str, list[dict[str, Any]]]:
        """各命中会话在本轮窗口内的其余消息（每会话最近 limit 条），供 AI 参考。
        直接取自 fetch 已拉回的消息，不再发请求；已读未推的消息也由此成为上下文。"""
        matched_ids: dict[str, set[str]] = {}
        for msgs in categorized.values():
            for msg in msgs:
                if msg.get("chat_id"):
                    matched_ids.setdefault(msg["chat_id"], set()).add(msg["message_id"])

        context: dict[str, list[dict[str, Any]]] = {}
        for m in sorted(self._pool, key=_sent_at):
            chat_id = m.get("chat_id")
            if chat_id in matched_ids and m["message_id"] not in matched_ids[chat_id]:
                context.setdefault(chat_id, []).append(m)
        return {cid: msgs[-limit:] for cid, msgs in context.items()}

    def _classify(self, msg: dict) -> ChatClass:
        return self.registry.classify(msg.get("chat_id") or "",
                                      msg.get("chat_type", ""))

    def _fill_chat_names(self, result: dict[MessageCategory, list[dict[str, Any]]]):
        """Look up chat names for group messages missing chat_name."""
        missing_ids: set[str] = set()
        for cat in (MessageCategory.AT_ME, MessageCategory.AT_ALL,
                    MessageCategory.KEYWORD, MessageCategory.SPECIAL):
            for msg in result[cat]:
                if not msg.get("chat_name") and msg.get("chat_id"):
                    missing_ids.add(msg["chat_id"])

        if not missing_ids:
            return

        # Batch lookup chat names
        name_map: dict[str, str] = {}
        for chat_id in missing_ids:
            name = self._get_chat_name(chat_id)
            if name:
                name_map[chat_id] = name

        # Apply names back
        for cat in (MessageCategory.AT_ME, MessageCategory.AT_ALL,
                    MessageCategory.KEYWORD, MessageCategory.SPECIAL):
            for msg in result[cat]:
                if not msg.get("chat_name") and msg.get("chat_id") in name_map:
                    msg["chat_name"] = name_map[msg["chat_id"]]

    def _fill_app_sender_names(self, result: dict[MessageCategory, list[dict[str, Any]]]):
        """给机器人（app）发送者补名字：app 发送者的消息天然没有 sender.name，
        p2p 机器人会话的标题会因此退化。真名只存在于应用信息 API；
        未授权/失败时静默跳过（notifier 有可读回退），best-effort 不抛。"""
        for msgs in result.values():
            for m in msgs:
                sender = m.get("sender", {})
                if sender.get("name"):
                    continue
                if sender.get("sender_type") != "app" and sender.get("id_type") != "app_id":
                    continue
                app_id = sender.get("id", "")
                if not app_id:
                    continue
                name = self._get_app_name(app_id)
                if name:
                    sender["name"] = name

    def _get_app_name(self, app_id: str) -> Optional[str]:
        """查机器人应用名（应用信息 API，bot 身份，需 admin:app.info:readonly）。

        该接口仅收 tenant_access_token（user token 报 99991668）；lang 为必填
        query 参数，须经 --params 传递（lark-cli ≥1.0.50，直接拼 ?lang= 会被丢弃）。
        成功进模块级缓存；失败记实例级缓存（本轮不重试），绝不抛。"""
        if app_id in _APP_NAME_CACHE:
            return _APP_NAME_CACHE[app_id]
        if app_id in self._app_name_failed:
            return None
        try:
            proc = subprocess.run(
                lark_cli("api", "get",
                         f"/open-apis/application/v6/applications/{app_id}",
                         "--params", '{"lang":"zh_cn"}',
                         "--as", "bot",
                         "--jq", ".data.app.app_name"),
                capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0:
                name = proc.stdout.strip().strip('"')
                if name and name != "null":
                    _APP_NAME_CACHE[app_id] = name
                    return name
        except Exception:
            pass
        self._app_name_failed.add(app_id)
        return None

    def _get_chat_name(self, chat_id: str) -> Optional[str]:
        """Get chat name via lark-cli, delegating to binaries.get_chat_name."""
        return _binaries_get_chat_name(chat_id) or None

    def _search(
        self,
        start: datetime,
        end: datetime,
        chat_type: str,
        is_at_me: bool = False,
    ) -> list[dict[str, Any]]:
        """搜索窗口内某类会话的消息（自动续翻页）。失败抛 LarkCliError。"""
        args = [
            "im", "+messages-search",
            "--chat-type", chat_type,
            "--start", start.replace(microsecond=0).isoformat(),
            "--end", end.replace(microsecond=0).isoformat(),
            "--format", "json",
            "--page-all", "--page-size", "50",
            "--no-reactions",
        ]
        if is_at_me:
            args.append("--is-at-me")

        found: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(_MAX_SEARCH_CALLS):
            data = lark_cli_json(*args, *(["--page-token", page_token] if page_token else []),
                                 timeout=_SEARCH_TIMEOUT)
            msgs = data.get("messages", data.get("items"))
            # 入口统一过滤缺 message_id / 非 dict 的脏消息：下游 fetch/analyzer/
            # poll_once 多处裸取 message_id，且都发生在 state 推进之前——一条脏
            # 消息会让 last_poll_time 冻结、同窗每轮重拉（毒消息循环）。
            found += [m for m in (msgs if isinstance(msgs, list) else [])
                      if isinstance(m, dict) and m.get("message_id")]
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return found
        logger.warning("消息搜索（%s）达到翻页上限，仅取到 %d 条，窗口内其余消息被忽略",
                       chat_type, len(found))
        return found
