import threading
import time

from app.state import State


def test_ordinary_stop_does_not_abort_created_order_payment_wait():
    state = State()
    state.request_stop()
    timer = threading.Timer(0.01, lambda: state.confirm_payment(True))
    timer.start()
    try:
        assert state.wait_payment_confirm(
            timeout_seconds=0.2,
            stop_on_request=False,
            is_abort_requested=lambda: False,
        ) is True
    finally:
        timer.cancel()


def test_system_shutdown_aborts_created_order_payment_wait():
    state = State()
    shutdown = threading.Event()
    timer = threading.Timer(0.01, shutdown.set)
    timer.start()
    started = time.time()
    try:
        assert state.wait_payment_confirm(
            timeout_seconds=1,
            stop_on_request=False,
            is_abort_requested=shutdown.is_set,
        ) is False
        assert time.time() - started < 0.5
    finally:
        timer.cancel()
