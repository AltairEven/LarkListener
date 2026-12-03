import json
from unittest.mock import patch, MagicMock

from lark_listener.chats import ChatClass, ChatRegistry, classify_chat


# --- classify_chat 纯函数 ---

def test_classify_p2p_always_normal():
    assert classify_chat("oc_x", "p2p", {"oc_x"}, True) is ChatClass.NORMAL
    assert classify_chat("oc_x", "p2p", set(), True) is ChatClass.NORMAL


def test_classify_muted_group():
    assert classify_chat("oc_a", "group", {"oc_b"}, True) is ChatClass.MUTED
    assert classify_chat("oc_a", "group", set(), False) is ChatClass.MUTED


def test_classify_unmuted_group_normal_when_special_disabled():
    assert classify_chat("oc_a", "group", {"oc_a"}, False) is ChatClass.NORMAL


def test_classify_unmuted_group_special_when_enabled():
    assert classify_chat("oc_a", "group", {"oc_a"}, True) is ChatClass.SPECIAL


def test_classify_topic_group_same_as_group():
    """话题群（chat_type=topic）也是群：同样有免打扰/特别关注之分。"""
    assert classify_chat("oc_t", "topic", {"oc_t"}, True) is ChatClass.SPECIAL
    assert classify_chat("oc_t", "topic", set(), True) is ChatClass.MUTED


# --- ChatRegistry.refresh：只查本轮有消息的群 ---

import pytest


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr("lark_listener.binaries.time.sleep", lambda _s: None)


def _mute_api(muted: dict, fail_if=lambda ids: False):
    """模拟 chat.user_setting batch_query：按请求的 chat_ids 回 is_muted，
    不在 muted 里的群视为非成员（不出现在 items）。"""
    def run(argv, **kw):
        ids = json.loads(argv[argv.index("--data") + 1])["chat_ids"]
        m = MagicMock()
        m.returncode, m.stderr = 0, ""
        if fail_if(ids):
            m.returncode, m.stdout = 1, ""
        else:
            m.stdout = json.dumps({"ok": True, "data": {"items": [
                {"chat_id": c, "is_muted": muted[c], "is_mute_at_all": False}
                for c in ids if c in muted]}})
        return m
    return run


@patch("subprocess.run")
def test_refresh_classifies_requested_groups(mock_run):
    mock_run.side_effect = _mute_api({"oc_vip": False, "oc_quiet": True})
    reg = ChatRegistry(special_enabled=True)
    assert reg.refresh({"oc_vip", "oc_quiet", "oc_left"}) is True
    assert reg.classify("oc_vip", "group") is ChatClass.SPECIAL
    assert reg.classify("oc_quiet", "group") is ChatClass.MUTED
    # 已退群（接口不返回）→ 按勿扰
    assert reg.classify("oc_left", "group") is ChatClass.MUTED
    assert reg.special_chat_ids() == ["oc_vip"]


@patch("subprocess.run")
def test_refresh_batches_by_api_limit(mock_run):
    """接口单次最多 10 个群。"""
    mock_run.side_effect = _mute_api({f"oc_{i:02d}": False for i in range(11)})
    reg = ChatRegistry(special_enabled=True)
    assert reg.refresh({f"oc_{i:02d}" for i in range(11)}) is True
    assert len(reg.special_chat_ids()) == 11
    assert mock_run.call_count == 2


@patch("subprocess.run")
def test_refresh_no_chats_makes_no_call(mock_run):
    assert ChatRegistry().refresh(set()) is True
    mock_run.assert_not_called()


@patch("subprocess.run")
def test_refresh_picks_up_newly_muted_group(mock_run):
    reg = ChatRegistry(special_enabled=True)
    mock_run.side_effect = _mute_api({"oc_a": False})
    reg.refresh({"oc_a"})
    mock_run.side_effect = _mute_api({"oc_a": True})
    reg.refresh({"oc_a"})
    assert reg.classify("oc_a", "group") is ChatClass.MUTED


@patch("subprocess.run")
def test_refresh_failure_keeps_last_result(mock_run, caplog):
    reg = ChatRegistry(special_enabled=True)
    mock_run.side_effect = _mute_api({"oc_vip": False})
    assert reg.refresh({"oc_vip"}) is True
    mock_run.side_effect = _mute_api({}, fail_if=lambda ids: True)
    assert reg.refresh({"oc_vip"}) is False
    assert reg.classify("oc_vip", "group") is ChatClass.SPECIAL
    assert "免打扰" in caplog.text


@patch("subprocess.run")
def test_refresh_first_failure_degrades_to_muted(mock_run):
    mock_run.side_effect = _mute_api({}, fail_if=lambda ids: True)
    reg = ChatRegistry(special_enabled=True)
    assert reg.refresh({"oc_any"}) is False
    assert reg.classify("oc_any", "group") is ChatClass.MUTED
    assert reg.special_chat_ids() == []


@patch("subprocess.run")
def test_refresh_one_failed_batch_does_not_affect_others(mock_run):
    """一批失败只降级这一批，不拖累其余群。"""
    ids = {f"oc_{i:02d}" for i in range(20)}
    mock_run.side_effect = _mute_api({c: False for c in ids},
                                     fail_if=lambda chunk: "oc_00" in chunk)
    reg = ChatRegistry(special_enabled=True)
    assert reg.refresh(ids) is False
    assert reg.classify("oc_00", "group") is ChatClass.MUTED
    assert reg.classify("oc_19", "group") is ChatClass.SPECIAL


def test_special_chat_ids_empty_when_disabled():
    reg = ChatRegistry(special_enabled=False)
    reg._unmuted = {"oc_vip"}
    assert reg.special_chat_ids() == []
    assert reg.classify("oc_vip", "group") is ChatClass.NORMAL
