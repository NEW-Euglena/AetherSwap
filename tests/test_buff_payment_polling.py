from types import SimpleNamespace

import pytest

from app import pipeline_steps, state as state_module
from app.state import State


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now


class Condition:
    def __init__(self, clock):
        self.clock = clock

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def wait(self, timeout):
        self.clock.now += timeout

    def notify_all(self):
        pass


@pytest.fixture
def payment_state(monkeypatch):
    clock = Clock()
    state = State()
    state._confirm = Condition(clock)
    monkeypatch.setattr(state_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    return state, clock


def test_payment_reads_immediately_then_every_five_seconds(payment_state):
    state, clock = payment_state
    reads = []

    def read():
        reads.append(clock.now)
        return len(reads) == 3

    assert state.wait_payment_confirm(payment_checker=read) is True
    assert reads == [0, 5, 10]


def test_poll_window_is_capped_and_never_writes(payment_state):
    state, clock = payment_state
    reads = []
    assert state.wait_payment_confirm(
        timeout_seconds=3600, payment_checker=lambda: reads.append(clock.now)
    ) is False
    assert reads == list(range(0, 300, 5))


def test_payment_result_returning_after_timeout_no_longer_confirms_order(payment_state):
    state, clock = payment_state

    def read():
        clock.now = 301
        return True

    assert state.wait_payment_confirm(payment_checker=read) is False


def test_manual_confirmation_before_wait_is_preserved_then_reset_for_new_order(payment_state):
    state, _clock = payment_state
    state.set_pending_payment({"order_id": "first"})
    state.confirm_payment(True)
    assert state.wait_payment_confirm(timeout_seconds=0) is True
    state.set_pending_payment({"order_id": "second"})
    assert state.wait_payment_confirm(timeout_seconds=0) is False


def test_payment_wait_retries_read_failure_without_sending_courtesy_reminder(payment_state):
    state, clock = payment_state
    reads = []

    def read():
        reads.append(clock.now)
        if len(reads) == 1:
            raise TimeoutError("临时超时")
        return True

    assert pipeline_steps._do_payment_notify_and_wait(
        {"name": "测试"}, {}, 10, 1, "https://pay.invalid", "wechat", "first", 0,
        state.set_pending_payment, state.wait_payment_confirm, state.confirm_payment,
        lambda: False, None, payment_checker=read,
    ) is True
    assert reads == [0, 5]
    assert state.get_pending_payment() is None


def test_mail_reply_after_checkout_finishes_cannot_confirm_next_order(monkeypatch, payment_state):
    state, _clock = payment_state
    workers = []
    replies = []
    monkeypatch.setattr(
        pipeline_steps, "threading",
        SimpleNamespace(
            Event=pipeline_steps.threading.Event, Lock=pipeline_steps.threading.Lock,
            Thread=lambda target, **_kwargs: SimpleNamespace(start=lambda: workers.append(target)),
        ),
    )
    monkeypatch.setattr(pipeline_steps, "wait_email_command", lambda *_args, **_kwargs: "success")
    assert pipeline_steps._do_payment_notify_and_wait(
        {"name": "测试"}, {"notify": {"email_user": "demo", "email_pass": "demo"}},
        10, 1, "https://pay.invalid", "wechat", "first", 0, state.set_pending_payment,
        lambda **_kwargs: False, replies.append, lambda: False, None,
    ) is False
    state.set_pending_payment({"order_id": "next"})
    workers[0]()
    assert replies == []
    assert state.get_pending_payment()["order_id"] == "next"
