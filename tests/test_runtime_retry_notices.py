"""运行时上下文(停止/审批/工作区)与重试、通知(纯单元)。"""

import threading

import httpx
import httpx2
import openai
import pytest

from graphcode.agent import retry
from graphcode.common import notices, runtime
from graphcode.settings import DEFAULT_CWD, DEFAULT_REASONING_EFFORT, MAX_NOTICES_PER_SESSION


# ---------------------------------------------------------------- StopSignal
def test_stop_signal_manual_survives_queue_interrupt_cancel():
    sig = runtime.StopSignal()
    sig.request("manual")
    sig.request("queue_interrupt")
    sig.cancel_queue_interrupt()  # 撤销插队不该把用户的「停止」一起吃掉
    assert sig.manual is True
    assert sig.event.is_set()
    sig.clear()
    assert sig.manual is False
    assert not sig.event.is_set()


def test_stop_signal_queue_interrupt_alone_clears_event():
    sig = runtime.StopSignal()
    sig.request("queue_interrupt")
    assert sig.event.is_set()
    sig.cancel_queue_interrupt()
    assert not sig.event.is_set()


def test_stop_signal_rejects_unknown_source():
    with pytest.raises(ValueError):
        runtime.StopSignal().request("whatever")


def test_is_cancelled_reflects_stop_event():
    event = threading.Event()
    runtime.set_stop_event(event)
    assert runtime.is_cancelled() is False
    event.set()
    assert runtime.is_cancelled() is True
    runtime.set_stop_event(None)
    assert runtime.is_cancelled() is False


# ---------------------------------------------------------------- abandon box
def test_should_abandon_true_only_once():
    runtime.set_abandon_box([True])
    assert runtime.should_abandon() is True
    assert runtime.should_abandon() is False
    runtime.set_abandon_box(None)
    assert runtime.should_abandon() is False


# ---------------------------------------------------------------- 审批开关
def test_approval_switch_defaults_to_required_in_cli():
    runtime.set_approval_switch(None)
    assert runtime.is_approval_required() is True


def test_approval_switch_reads_live_object():
    switch = runtime.ApprovalSwitch(False)
    runtime.set_approval_switch(switch)
    assert runtime.is_approval_required() is False
    switch.enabled = True  # 运行中途翻转,下次判定立即生效
    assert runtime.is_approval_required() is True


def test_forced_approval_only_matches_its_id():
    runtime.set_forced_approval({"id": "c1", "rule": "tool"})
    assert runtime.forced_approval("c1") == {"id": "c1", "rule": "tool"}
    assert runtime.forced_approval("c2") is None
    assert runtime.forced_approval("") is None
    runtime.set_forced_approval(None)
    assert runtime.forced_approval("c1") is None


# ---------------------------------------------------------------- 工作区与思考强度
def test_resolve_workspace_validates(tmp_path):
    assert runtime.resolve_workspace("") == ("", "")
    assert runtime.resolve_workspace(None) == ("", "")
    target = tmp_path / "proj"
    target.mkdir()
    resolved, err = runtime.resolve_workspace(str(target))
    assert err == "" and resolved == str(target.resolve())
    _, err = runtime.resolve_workspace(str(tmp_path / "missing"))
    assert "不存在" in err
    file = tmp_path / "f.txt"
    file.write_text("x")
    _, err = runtime.resolve_workspace(str(file))
    assert "不是目录" in err


def test_workspace_falls_back_to_default_cwd():
    runtime.set_workspace(None)
    assert runtime.workspace() == DEFAULT_CWD


def test_reasoning_effort_unknown_value_falls_back():
    runtime.set_reasoning_effort("weird")
    assert runtime.current_reasoning_effort() == DEFAULT_REASONING_EFFORT
    runtime.set_reasoning_effort("max")
    assert runtime.current_reasoning_effort() == "max"


# ---------------------------------------------------------------- 重试
def test_retryable_error_classification():
    request = httpx2.Request("POST", "https://example.com/v1/chat")
    assert retry.retryable_error(openai.APIConnectionError(request=request))
    assert retry.retryable_error(httpx.ConnectError("x"))
    assert retry.retryable_error(httpx.ReadTimeout("x"))
    assert not retry.retryable_error(ValueError("x"))


def test_stream_with_retry_retries_before_first_chunk(monkeypatch):
    monkeypatch.setattr(retry, "wait_before_retry", lambda attempt: True)
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        if calls["n"] == 1:
            def broken():
                raise httpx.ReadTimeout("timeout")
                yield  # pragma: no cover
            return broken()
        return iter([1, 2, 3])

    assert list(retry.stream_with_retry(factory)) == [1, 2, 3]
    assert calls["n"] == 2


def test_stream_with_retry_does_not_retry_after_emitting(monkeypatch):
    monkeypatch.setattr(retry, "wait_before_retry", lambda attempt: True)
    calls = {"n": 0}

    def factory():
        calls["n"] += 1

        def broken():
            yield 1
            raise httpx.ReadTimeout("timeout")

        return broken()

    got = []
    with pytest.raises(httpx.ReadTimeout):
        for item in retry.stream_with_retry(factory):
            got.append(item)
    assert got == [1]
    assert calls["n"] == 1  # 已经吐过 chunk,不能再换一次


def test_stream_with_retry_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(retry, "wait_before_retry", lambda attempt: True)
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        raise httpx.ConnectError("down")
        yield  # pragma: no cover

    with pytest.raises(httpx.ConnectError):
        list(retry.stream_with_retry(factory))
    assert calls["n"] == retry.MODEL_RETRIES + 1


def test_stream_with_retry_stops_when_cancelled(monkeypatch):
    monkeypatch.setattr(retry, "wait_before_retry", lambda attempt: True)
    event = threading.Event()
    event.set()
    runtime.set_stop_event(event)

    def factory():
        raise httpx.ConnectError("down")
        yield  # pragma: no cover

    # 已取消:重试循环直接放弃(把最后一次错误抛出去)
    with pytest.raises(httpx.ConnectError):
        list(retry.stream_with_retry(factory))
    runtime.set_stop_event(None)


# ---------------------------------------------------------------- 通知
def test_publish_take_and_dedupe(sid):
    notices.publish(sid, {"id": "j1:exit", "message": "done"})
    notices.publish(sid, {"id": "j1:exit", "message": "done"})  # 同 id 只留一条
    notices.publish(sid, {"id": "j2:exit", "message": "done"})
    taken = notices.take(sid)
    assert [e["id"] for e in taken] == ["j1:exit", "j2:exit"]
    assert notices.take(sid) == []


def test_publish_ignores_empty_session():
    notices.publish("", {"id": "x"})


def test_notice_buffer_is_bounded(sid):
    for i in range(MAX_NOTICES_PER_SESSION + 5):
        notices.publish(sid, {"id": f"n{i}"})
    taken = notices.take(sid)
    assert len(taken) == MAX_NOTICES_PER_SESSION
    assert taken[0]["id"] == "n5"  # 最旧的被丢


def test_restore_keeps_order_and_new_ones_after(sid):
    notices.publish(sid, {"id": "a"})
    events = notices.take(sid)
    notices.publish(sid, {"id": "b"})
    notices.restore(sid, events)
    assert [e["id"] for e in notices.take(sid)] == ["a", "b"]


def test_restore_empty_is_noop(sid):
    notices.restore(sid, [])
    assert notices.take(sid) == []


def test_subscribe_receives_live_events_and_unsubscribe(sid):
    got = []
    sub = notices.subscribe(sid, got.append)
    notices.publish(sid, {"id": "a"})
    assert [e["id"] for e in got] == ["a"]
    notices.unsubscribe(sid, sub)
    notices.publish(sid, {"id": "b"})
    assert [e["id"] for e in got] == ["a"]


def test_unsubscribe_wrong_id_keeps_subscription(sid):
    got = []
    sub = notices.subscribe(sid, got.append)
    notices.unsubscribe(sid, sub + 1)
    notices.publish(sid, {"id": "a"})
    assert [e["id"] for e in got] == ["a"]


def test_clear_drops_pending_and_subscriber(sid):
    got = []
    notices.subscribe(sid, got.append)
    notices.publish(sid, {"id": "a"})
    notices.clear(sid)
    assert notices.take(sid) == []
    notices.publish(sid, {"id": "b"})
    assert [e["id"] for e in got] == ["a"]
