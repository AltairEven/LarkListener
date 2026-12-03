import json
from unittest.mock import patch, MagicMock
from datetime import datetime, timezone, timedelta

import pytest

from lark_listener.binaries import LarkCliError
from lark_listener.fetcher import Fetcher, MessageCategory
from lark_listener.chats import ChatRegistry

TZ = timezone(timedelta(hours=8))


START = datetime(2026, 5, 27, 0, 0, 0, tzinfo=TZ)
END = datetime(2026, 5, 27, 12, 0, 0, tzinfo=TZ)


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr("lark_listener.binaries.time.sleep", lambda _s: None)


def _msg(mid, chat_id="oc_g", content="闲聊", t="1716796800", chat_type="group"):
    return {"message_id": mid, "chat_id": chat_id, "chat_name": "群",
            "sender": {"id": "ou_a", "name": "A"}, "msg_type": "text",
            "content": content, "create_time": t, "chat_type": chat_type}


def _fake_lark(p2p=(), at=(), group=(), unmuted=(), read=(), fail=()):
    """按命令分发的 lark-cli 替身。fail：要失败的命令名集合
    （p2p / at / group / mute / read）。calls 记录各命令的 argv。"""
    calls = {"p2p": [], "at": [], "group": [], "mute": [], "read": []}

    def run(argv, **kw):
        if "+messages-search" in argv:
            kind = ("p2p" if "p2p" in argv else
                    "at" if "--is-at-me" in argv else "group")
            data = {"messages": list({"p2p": p2p, "at": at, "group": group}[kind])}
        elif "batch_query" in argv:
            kind = "mute"
            ids = json.loads(argv[argv.index("--data") + 1])["chat_ids"]
            data = {"items": [{"chat_id": c, "is_muted": c not in unmuted} for c in ids]}
        elif "+messages-read-status" in argv:
            kind = "read"
            ids = argv[argv.index("--message-ids") + 1].split(",")
            data = {"items": [{"message_id": i, "is_read": i in read} for i in ids],
                    "invalid_message_ids": []}
        else:
            raise AssertionError(f"未预期的调用: {argv}")
        calls[kind].append(argv)
        m = MagicMock()
        m.returncode, m.stderr = (1, "boom") if kind in fail else (0, "")
        m.stdout = json.dumps({"ok": True, "data": data})
        return m

    run.calls = calls
    return run


def _fetch(run, keywords=(), special=False, exclude=None, processed=(), max_messages=20,
           unread_only=False):
    with patch("subprocess.run", side_effect=run):
        f = Fetcher(keywords=list(keywords), special_max_messages=max_messages,
                    registry=ChatRegistry(special_enabled=special))
        result = f.fetch(START, END, processed_ids=set(processed),
                         exclude_chat_ids=exclude, unread_only=unread_only)
    return f, result


def _ids(result, cat):
    return [m["message_id"] for m in result[cat]]


# --- 归类与优先级 ---


def test_fetch_p2p_and_at_me():
    run = _fake_lark(p2p=[_msg("p", "oc_p", chat_type="p2p")], at=[_msg("a", content="@你 看一下")])
    _, result = _fetch(run)
    assert _ids(result, MessageCategory.P2P) == ["p"]
    assert _ids(result, MessageCategory.AT_ME) == ["a"]


def test_fetch_at_all_in_unmuted_group():
    m = _msg("all", content="全员通知 @everyone 请查看")
    _, result = _fetch(_fake_lark(at=[m], group=[m], unmuted={"oc_g"}))
    assert _ids(result, MessageCategory.AT_ALL) == ["all"]
    assert _ids(result, MessageCategory.AT_ME) == []


@pytest.mark.parametrize("content", ["全员通知 @everyone 请查看", "@所有人 开会", "@_all"])
def test_fetch_at_all_in_muted_group_skipped(content):
    """"@_all" 是飞书原始 content 的 @所有人 占位符（真实数据，2026-06-11）。"""
    m = _msg("all", content=content)
    _, result = _fetch(_fake_lark(at=[m], group=[m]), keywords=["测试"])
    assert not any(result.values())


def test_fetch_at_all_in_muted_group_rescued_by_keyword():
    m = _msg("all", content="部署完成 @everyone 请验证")
    _, result = _fetch(_fake_lark(at=[m], group=[m]), keywords=["部署"])
    assert _ids(result, MessageCategory.AT_ALL) == []
    assert result[MessageCategory.KEYWORD][0]["matched_keyword"] == "部署"


def test_fetch_at_me_wins_over_keyword():
    m = _msg("m", content="部署 @你")
    _, result = _fetch(_fake_lark(at=[m], group=[m]), keywords=["部署"])
    assert _ids(result, MessageCategory.AT_ME) == ["m"]
    assert _ids(result, MessageCategory.KEYWORD) == []


def test_fetch_each_message_matches_its_own_keyword():
    run = _fake_lark(group=[_msg("m1", content="部署成功"), _msg("m2", content="发布上线")])
    _, result = _fetch(run, keywords=["部署", "发布"])
    assert {m["message_id"]: m["matched_keyword"] for m in result[MessageCategory.KEYWORD]} == {
        "m1": "部署", "m2": "发布"}


def test_fetch_p2p_respects_exclude_and_processed():
    run = _fake_lark(p2p=[_msg("ex", "oc_ex", chat_type="p2p"), _msg("old", "oc_p", chat_type="p2p"),
                          _msg("new", "oc_p", chat_type="p2p")])
    _, result = _fetch(run, exclude={"oc_ex"}, processed={"old"})
    assert _ids(result, MessageCategory.P2P) == ["new"]


def test_fetch_fills_missing_chat_name():
    m = _msg("m", "oc_unnamed", "@你 看下")
    m["chat_name"] = ""
    with patch("lark_listener.fetcher._binaries_get_chat_name", return_value="研发群") as lookup:
        _, result = _fetch(_fake_lark(at=[m], group=[m]))
    assert result[MessageCategory.AT_ME][0]["chat_name"] == "研发群"
    lookup.assert_called_once_with("oc_unnamed")


# --- 抓取：固定三次搜索，群消息本地归类 ---


def test_fetch_makes_three_searches_regardless_of_group_and_keyword_count():
    """改造核心：调用次数与群数、关键词数无关（曾按 10 群/批、每词一次搜索）。"""
    run = _fake_lark(group=[_msg(f"m{i}", chat_id=f"oc_{i:02d}") for i in range(30)],
                     unmuted={f"oc_{i:02d}" for i in range(30)})
    _, result = _fetch(run, keywords=["a", "b", "c"], special=True)
    assert [len(run.calls[k]) for k in ("p2p", "at", "group")] == [1, 1, 1]
    assert len(result[MessageCategory.SPECIAL]) == 30


def test_fetch_refreshes_mute_only_for_active_unexcluded_groups():
    run = _fake_lark(p2p=[_msg("p", chat_id="oc_p2p", chat_type="p2p")],
                     at=[_msg("a", chat_id="oc_at")],
                     group=[_msg("g", chat_id="oc_g"), _msg("x", chat_id="oc_ex")])
    _fetch(run, exclude={"oc_ex"})
    argv, = run.calls["mute"]
    assert json.loads(argv[argv.index("--data") + 1])["chat_ids"] == ["oc_at", "oc_g"]


def test_fetch_special_collects_unmuted_group_messages():
    run = _fake_lark(group=[_msg("m1", "oc_vip"), _msg("m2", "oc_vip"), _msg("m3", "oc_muted")],
                     unmuted={"oc_vip"})
    _, result = _fetch(run, special=True)
    assert _ids(result, MessageCategory.SPECIAL) == ["m1", "m2"]


def test_fetch_topic_group_is_special_when_unmuted():
    """群搜索会返回话题群（chat_type=topic），真实数据 2026-12-03。"""
    run = _fake_lark(group=[_msg("t", "oc_topic", chat_type="topic")], unmuted={"oc_topic"})
    _, result = _fetch(run, special=True)
    assert _ids(result, MessageCategory.SPECIAL) == ["t"]


def test_fetch_at_all_in_muted_topic_group_skipped():
    m = _msg("all", "oc_topic", "@_all", chat_type="topic")
    _, result = _fetch(_fake_lark(at=[m], group=[m]))
    assert not any(result.values())


def test_fetcher_without_registry_still_honours_mute_state():
    """不传 registry 也按真实免打扰状态分流（曾一律按勿扰）。"""
    m = _msg("all", content="@_all")
    with patch("subprocess.run", side_effect=_fake_lark(at=[m], group=[m], unmuted={"oc_g"})):
        result = Fetcher().fetch(START, END, processed_ids=set())
    assert _ids(result, MessageCategory.AT_ALL) == ["all"]


def test_fetch_special_disabled_collects_nothing_without_keyword():
    run = _fake_lark(group=[_msg("m1", "oc_vip")], unmuted={"oc_vip"})
    _, result = _fetch(run, keywords=["部署"])
    assert not any(result.values())


def test_fetch_keyword_in_special_chat_goes_to_special():
    """归类优先级：特别关注 > 关键词。"""
    run = _fake_lark(group=[_msg("m_kw", "oc_vip", "部署完成")], unmuted={"oc_vip"})
    _, result = _fetch(run, keywords=["部署"], special=True)
    assert _ids(result, MessageCategory.KEYWORD) == []
    assert _ids(result, MessageCategory.SPECIAL) == ["m_kw"]


def test_fetch_at_all_in_special_chat_stays_at_all():
    """归类优先级：@所有人 > 特别关注。"""
    m = _msg("m_all", "oc_vip", "@_all")
    run = _fake_lark(at=[m], group=[m], unmuted={"oc_vip"})
    _, result = _fetch(run, special=True)
    assert _ids(result, MessageCategory.AT_ALL) == ["m_all"]
    assert _ids(result, MessageCategory.SPECIAL) == []


def test_fetch_at_me_in_special_chat_not_duplicated():
    m = _msg("m_at", "oc_vip", "@你 看一下")
    run = _fake_lark(at=[m], group=[m], unmuted={"oc_vip"})
    _, result = _fetch(run, special=True)
    assert _ids(result, MessageCategory.AT_ME) == ["m_at"]
    assert _ids(result, MessageCategory.SPECIAL) == []


def test_fetch_special_truncates_to_latest_per_chat(caplog):
    run = _fake_lark(group=[_msg(f"m{i}", "oc_vip", t=str(1716796800 + i)) for i in range(5)],
                     unmuted={"oc_vip"})
    with caplog.at_level("INFO"):
        _, result = _fetch(run, special=True, max_messages=2)
    assert _ids(result, MessageCategory.SPECIAL) == ["m3", "m4"]
    assert "超出上限" in caplog.text  # no silent caps


def test_fetch_group_respects_exclude_and_processed():
    run = _fake_lark(group=[_msg("ex", "oc_ex"), _msg("old", "oc_vip"), _msg("new", "oc_vip")],
                     unmuted={"oc_vip", "oc_ex"})
    _, result = _fetch(run, special=True, exclude={"oc_ex"}, processed={"old"})
    assert _ids(result, MessageCategory.SPECIAL) == ["new"]


def test_fetch_mute_query_failure_degrades_to_muted_without_raising():
    """免打扰查询失败（如缺 im:chat:read）只降级，不中断：关键词/@我/私聊照常。"""
    run = _fake_lark(p2p=[_msg("p", "oc_p", chat_type="p2p")],
                     group=[_msg("k", "oc_vip", "部署完成")], unmuted={"oc_vip"}, fail={"mute"})
    _, result = _fetch(run, keywords=["部署"], special=True)
    assert _ids(result, MessageCategory.P2P) == ["p"]
    assert _ids(result, MessageCategory.KEYWORD) == ["k"]


# --- 关键词本地匹配 ---


def test_keyword_match_is_case_insensitive_and_first_configured_wins():
    run = _fake_lark(group=[_msg("m", content="新版 sdk 部署完成")])
    _, result = _fetch(run, keywords=["SDK", "部署"])
    assert result[MessageCategory.KEYWORD][0]["matched_keyword"] == "SDK"


def test_blank_keyword_matches_nothing():
    _, result = _fetch(_fake_lark(group=[_msg("m")]), keywords=["", "部署"])
    assert _ids(result, MessageCategory.KEYWORD) == []


def test_fetch_survives_malformed_fields():
    """脏字段（content 为 null/dict、create_time 为 null）不得抛：异常发生在 state
    推进之前，会让同一窗口每轮重拉、每轮必炸（毒消息循环）。"""
    bad = [_msg("m1", "oc_vip", content=None, t=None), _msg("m2", "oc_vip", content={"a": 1}),
           _msg("m3", "oc_x", content={"text": "部署"}), _msg("m4", "oc_x", t=None)]
    run = _fake_lark(at=[_msg("a1", content=None), _msg("a2", content=["x"])], group=bad, unmuted={"oc_vip"})
    f, result = _fetch(run, keywords=["部署"], special=True)
    assert _ids(result, MessageCategory.SPECIAL) == ["m1", "m2"]
    assert _ids(result, MessageCategory.AT_ME) == ["a1", "a2"]
    f.fetch_context(result)


# --- 搜索失败必须抛出：静默成空会让窗口推进、消息永久丢失 ---


@pytest.mark.parametrize("which", ["p2p", "at", "group"])
def test_fetch_raises_when_any_search_fails(which):
    with pytest.raises(LarkCliError):
        _fetch(_fake_lark(fail={which}))


# --- 翻页：单次 --page-all 封顶 2000 条，靠 page_token 续拉 ---


def _paged(pages):
    """群搜索按 pages 逐次返回（每项为消息列表），其余搜索为空。"""
    base, seq = _fake_lark(), iter(pages)
    left = [len(pages)]

    def run(argv, **kw):
        m = base(argv, **kw)
        if "+messages-search" in argv and "p2p" not in argv and "--is-at-me" not in argv:
            left[0] -= 1
            m.stdout = json.dumps({"ok": True, "data": {
                "messages": next(seq), "has_more": left[0] > 0, "page_token": "tok"}})
        return m

    run.calls = base.calls
    return run


def test_search_continues_with_page_token_until_exhausted():
    run = _paged([[_msg("m1", "oc_a", "部署")], [_msg("m2", "oc_a", "部署")]])
    _, result = _fetch(run, keywords=["部署"])
    assert _ids(result, MessageCategory.KEYWORD) == ["m1", "m2"]
    first, second = run.calls["group"]
    assert "--page-token" not in first
    assert second[second.index("--page-token") + 1] == "tok"


def test_search_stops_at_call_cap_and_logs(caplog, monkeypatch):
    """防 API 异常时无限翻页；触顶必须留痕（no silent caps）。"""
    monkeypatch.setattr("lark_listener.fetcher._MAX_SEARCH_CALLS", 2)
    run = _paged([[_msg(f"m{i}", "oc_a", "部署")] for i in range(5)])
    _, result = _fetch(run, keywords=["部署"])
    assert _ids(result, MessageCategory.KEYWORD) == ["m0", "m1"]
    assert "上限" in caplog.text


# --- 已读过滤（定时轮询只推未读） ---


def _mixed_run(**kw):
    at = _msg("at_r", "oc_a", "@你")
    return _fake_lark(p2p=[_msg("p_r", "oc_p", chat_type="p2p"), _msg("p_u", "oc_p", chat_type="p2p")],
                      at=[at], group=[at, _msg("k_u", "oc_b", "部署")], **kw)


def test_unread_only_drops_read_messages_in_every_category():
    _, result = _fetch(_mixed_run(read={"p_r", "at_r"}), keywords=["部署"], unread_only=True)
    assert _ids(result, MessageCategory.P2P) == ["p_u"]
    assert _ids(result, MessageCategory.AT_ME) == []
    assert _ids(result, MessageCategory.KEYWORD) == ["k_u"]


def test_default_fetch_keeps_read_messages_and_skips_read_query():
    """手动汇总给全量：不查已读状态。"""
    run = _mixed_run(read={"p_r", "at_r"})
    _, result = _fetch(run, keywords=["部署"])
    assert _ids(result, MessageCategory.P2P) == ["p_r", "p_u"]
    assert run.calls["read"] == []


def test_unread_only_batches_by_api_limit():
    """接口单次最多 50 条。"""
    run = _fake_lark(p2p=[_msg(f"p{i}", "oc_p", chat_type="p2p") for i in range(51)])
    _, result = _fetch(run, unread_only=True)
    assert len(run.calls["read"]) == 2
    assert len(result[MessageCategory.P2P]) == 51


def test_unread_only_query_failure_keeps_everything(caplog):
    """查不出就当未读：宁可多推，不漏推。旧版 lark-cli 没有该命令也走这条。"""
    _, result = _fetch(_mixed_run(read={"p_r"}, fail={"read"}), keywords=["部署"], unread_only=True)
    assert _ids(result, MessageCategory.P2P) == ["p_r", "p_u"]
    assert "已读状态" in caplog.text


def test_unread_only_stops_querying_after_first_failure(caplog):
    """失败多半是持续性的（旧版 CLI、缺授权）：不逐批重试、不逐批刷警告。"""
    run = _fake_lark(p2p=[_msg(f"p{i}", "oc_p", chat_type="p2p") for i in range(120)], fail={"read"})
    _, result = _fetch(run, unread_only=True)
    assert len(run.calls["read"]) == 2  # 首批 + 其一次重试
    assert caplog.text.count("已读状态") == 1 and "120 条" in caplog.text
    assert len(result[MessageCategory.P2P]) == 120


def test_unread_only_no_messages_makes_no_read_query():
    run = _fake_lark()
    _fetch(run, unread_only=True)
    assert run.calls["read"] == []


def test_unread_only_filters_before_special_cap():
    """先去已读再截断：最新几条已读时，更早的未读不该被上限挤掉。"""
    run = _fake_lark(group=[_msg(f"m{i}", "oc_vip", t=str(1716796800 + i)) for i in range(4)],
                     unmuted={"oc_vip"}, read={"m2", "m3"})
    _, result = _fetch(run, special=True, max_messages=2, unread_only=True)
    assert _ids(result, MessageCategory.SPECIAL) == ["m0", "m1"]


# --- fetch_context：从本轮已拉回的消息里取，不再发请求 ---


def test_fetch_context_comes_from_fetched_messages_without_extra_calls():
    run = _fake_lark(group=[_msg("k", "oc_x", "部署", t="500"), _msg("c", "oc_x", t="400"),
                            _msg("other", "oc_y", t="400")])
    f, result = _fetch(run, keywords=["部署"])
    with patch("subprocess.run", side_effect=AssertionError("不该再调 lark-cli")):
        context = f.fetch_context(result)
    assert {cid: [m["message_id"] for m in ms] for cid, ms in context.items()} == {"oc_x": ["c"]}


def test_fetch_context_keeps_latest_per_chat_after_sorting():
    """先按时间排序再截断，保最近 limit 条，与返回顺序无关；命中消息本身不算上下文。"""
    run = _fake_lark(group=[_msg("a", "oc_x", t="300"), _msg("hit", "oc_x", "部署", t="500"),
                            _msg("c", "oc_x", t="900"), _msg("b", "oc_x", t="100")])
    f, result = _fetch(run, keywords=["部署"])
    assert [m["message_id"] for m in f.fetch_context(result, limit=2)["oc_x"]] == ["a", "c"]


def test_fetch_context_includes_read_messages_dropped_from_push():
    """已读消息不推送，但仍给 AI 当上下文（含特别关注群与私聊）。"""
    run = _fake_lark(p2p=[_msg("p_r", "oc_p", chat_type="p2p", t="1"), _msg("p_u", "oc_p", chat_type="p2p", t="2")],
                     group=[_msg("s_r", "oc_vip", t="1"), _msg("s_u", "oc_vip", t="2")],
                     unmuted={"oc_vip"}, read={"p_r", "s_r"})
    f, result = _fetch(run, special=True, unread_only=True)
    context = f.fetch_context(result)
    assert {cid: [m["message_id"] for m in ms] for cid, ms in context.items()} == {
        "oc_p": ["p_r"], "oc_vip": ["s_r"]}


def test_fetch_context_does_not_bring_back_messages_over_special_cap():
    """超出 special max_messages 被丢弃的消息不得换个身份从上下文回来。"""
    run = _fake_lark(group=[_msg(f"m{i}", "oc_vip", t=str(i)) for i in range(5)], unmuted={"oc_vip"})
    f, result = _fetch(run, special=True, max_messages=2)
    assert f.fetch_context(result) == {}


# --- 机器人应用名解析（应用信息 API，2026-06-10 调试定案）---

import lark_listener.fetcher as fetcher_mod
from lark_listener.fetcher import Fetcher as _Fetcher


def _app_name_ok(name):
    m = MagicMock()
    m.returncode = 0
    m.stdout = f'"{name}"\n'
    return m


@patch("lark_listener.fetcher.subprocess.run")
def test_get_app_name_builds_api_command_and_caches(mock_run):
    fetcher_mod._APP_NAME_CACHE.clear()
    mock_run.return_value = _app_name_ok("SDK专家")
    f = _Fetcher()
    assert f._get_app_name("cli_abc") == "SDK专家"
    args = mock_run.call_args[0][0]
    assert "api" in args and "get" in args
    assert "/open-apis/application/v6/applications/cli_abc" in args
    assert "--params" in args  # lang 必填，1.0.50 起经 --params 传 query
    assert "bot" in args       # 仅 tenant_access_token 可调
    # 命中模块级缓存：第二次（哪怕新实例）不再起 subprocess
    f2 = _Fetcher()
    assert f2._get_app_name("cli_abc") == "SDK专家"
    assert mock_run.call_count == 1


@patch("lark_listener.fetcher.subprocess.run")
def test_get_app_name_failure_returns_none_no_retry_within_poll(mock_run):
    """权限未批（210508）等失败 → None 且本实例内不重试；绝不抛。"""
    fetcher_mod._APP_NAME_CACHE.clear()
    mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="210508")
    f = _Fetcher()
    assert f._get_app_name("cli_denied") is None
    assert f._get_app_name("cli_denied") is None
    assert mock_run.call_count == 1  # 实例级失败缓存，本轮不重复打


@patch("lark_listener.fetcher.subprocess.run")
def test_fill_app_sender_names_sets_name_on_app_senders(mock_run):
    fetcher_mod._APP_NAME_CACHE.clear()
    mock_run.return_value = _app_name_ok("文档助手")
    f = _Fetcher()
    result = {cat: [] for cat in MessageCategory}
    result[MessageCategory.P2P] = [
        {"message_id": "m1", "chat_id": "oc_b", "chat_type": "p2p",
         "sender": {"id": "cli_doc", "id_type": "app_id", "sender_type": "app"}},
        {"message_id": "m2", "chat_id": "oc_h", "chat_type": "p2p",
         "sender": {"id": "ou_x", "name": "张三"}},  # 人类发送者不动
    ]
    f._fill_app_sender_names(result)
    assert result[MessageCategory.P2P][0]["sender"]["name"] == "文档助手"
    assert result[MessageCategory.P2P][1]["sender"]["name"] == "张三"
    assert mock_run.call_count == 1  # 只为 app 发送者查询


# --- 二轮 review：_search 对脏响应/脏消息的入口硬化 ---

from unittest.mock import MagicMock as _MM


@patch("lark_listener.fetcher.subprocess.run")
def test_search_handles_null_data(mock_run):
    """`{"ok": true, "data": null}` 不得 AttributeError——该异常会穿透到
    run 循环计入连续出错，使整轮 poll 失败而非按既有策略返回 []。"""
    mock_run.return_value = _MM(returncode=0, stdout='{"ok": true, "data": null}')
    assert Fetcher()._search(START, END, "p2p") == []


@patch("lark_listener.fetcher.subprocess.run")
def test_search_filters_messages_without_id(mock_run):
    """缺 message_id / 非 dict 的脏消息在入口过滤——下游 fetch/analyzer/
    poll_once 多处裸取 message_id，且都发生在 state 推进之前（毒消息冻结窗口）。"""
    payload = json.dumps({"ok": True, "data": {"messages": [
        {"chat_id": "oc_1", "content": "no id"},
        "not-a-dict",
        {"message_id": "m_good", "chat_id": "oc_1", "content": "ok"},
        {"message_id": None, "chat_id": "oc_1"},
    ]}})
    mock_run.return_value = _MM(returncode=0, stdout=payload)
    msgs = Fetcher()._search(START, END, "p2p")
    assert [m["message_id"] for m in msgs] == ["m_good"]
