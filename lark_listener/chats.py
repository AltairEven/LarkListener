from __future__ import annotations

import json
import logging
from enum import Enum

from lark_listener.binaries import LarkCliError, lark_cli_json
from lark_listener.common import chunked

logger = logging.getLogger("lark_listener")

# chat.user_setting batch_query 单次最多查询的群数（接口限制）。
MUTE_BATCH = 10


class ChatClass(Enum):
    MUTED = "muted"        # 已免打扰的群：@所有人 仅命中关键词才收
    NORMAL = "normal"      # 未免打扰的群（特别关注关闭时）与 p2p：@所有人 全收
    SPECIAL = "special"    # 特别关注群：窗口内全量收


def classify_chat(
    chat_id: str,
    chat_type: str,
    unmuted_group_ids: set,
    special_enabled: bool,
) -> ChatClass:
    """分类纯函数核。不在 unmuted_group_ids 里的群（含查询失败、状态未知的）
    一律按勿扰处理（宁可少收不误收）。话题群（topic）按群处理。p2p 恒 NORMAL——mute 不影响私聊行为（spec §1）。"""
    if chat_type == "p2p":
        return ChatClass.NORMAL
    if chat_id not in unmuted_group_ids:
        return ChatClass.MUTED
    return ChatClass.SPECIAL if special_enabled else ChatClass.NORMAL


def query_muted(chat_ids: list) -> dict:
    """查一批群（≤ MUTE_BATCH）的免打扰状态：chat_id -> 是否免打扰。
    已退出的群不在结果里；失败抛 LarkCliError。"""
    data = lark_cli_json("im", "chat.user_setting", "batch_query",
                         "--data", json.dumps({"chat_ids": chat_ids}),
                         "--as", "user", "--format", "json", timeout=30)
    return {it["chat_id"]: bool(it.get("is_muted"))
            for it in data.get("items") or []
            if isinstance(it, dict) and it.get("chat_id")}


class ChatRegistry:
    """群免打扰状态注册表：每轮只查本轮有消息的群（产出时查询＝等效实时，
    spec §2）。不拉全量群列表——群多时（数千个）既慢又会被翻页上限截断，
    截断的群被静默误判为勿扰。"""

    def __init__(self, special_enabled: bool = False):
        self.special_enabled = special_enabled
        self._unmuted: set = set()

    def refresh(self, chat_ids) -> bool:
        """查询给定群的免打扰状态。失败的批次保留上次已知状态（从未查到过的
        按勿扰），有任一批失败返回 False。"""
        ok = True
        for chunk in chunked(sorted(chat_ids), MUTE_BATCH):
            try:
                status = query_muted(chunk)
            except LarkCliError as e:
                logger.warning("免打扰状态查询失败，%d 个群沿用上次已知状态（未知按勿扰）：%s",
                               len(chunk), e)
                ok = False
                continue
            for chat_id, muted in status.items():
                (self._unmuted.discard if muted else self._unmuted.add)(chat_id)
        return ok

    def classify(self, chat_id: str, chat_type: str) -> ChatClass:
        return classify_chat(chat_id, chat_type, self._unmuted, self.special_enabled)

    def special_chat_ids(self) -> list:
        """已知的特别关注群 id 列表（开关关闭或无数据时为空）。"""
        return list(self._unmuted) if self.special_enabled else []
