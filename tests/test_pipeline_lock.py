import threading

from app.state import State


def test_start_pipeline_rejects_duplicate_running_pipeline(monkeypatch):
    from app import pipeline

    started = threading.Event()
    release = threading.Event()

    def fake_run_pipeline(config):
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(pipeline, "_run_pipeline", fake_run_pipeline)
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None

    try:
        assert pipeline.start_pipeline({"pipeline": {"target_balance": 1}}) is True
        assert started.wait(timeout=1)
        assert pipeline.is_pipeline_running() is True
        assert pipeline.start_pipeline({"pipeline": {"target_balance": 2}}) is False
    finally:
        with pipeline._pipeline_start_lock:
            thread = pipeline._pipeline_thread
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        with pipeline._pipeline_start_lock:
            pipeline._pipeline_thread = None


def test_start_pipeline_allows_restart_after_thread_exits(monkeypatch):
    from app import pipeline

    calls = []

    def fake_run_pipeline(config):
        calls.append(config)

    monkeypatch.setattr(pipeline, "_run_pipeline", fake_run_pipeline)
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None

    assert pipeline.start_pipeline({"run": 1}) is True
    with pipeline._pipeline_start_lock:
        thread = pipeline._pipeline_thread
    if thread is not None:
        thread.join(timeout=2)

    assert pipeline.is_pipeline_running() is False
    assert pipeline.start_pipeline({"run": 2}) is True
    with pipeline._pipeline_start_lock:
        thread = pipeline._pipeline_thread
    if thread is not None:
        thread.join(timeout=2)

    assert calls == [{"run": 1}, {"run": 2}]
    with pipeline._pipeline_start_lock:
        pipeline._pipeline_thread = None


def test_stop_preserves_terminal_status_even_while_worker_is_alive(monkeypatch):
    from types import SimpleNamespace
    from app import pipeline

    state = State()
    state.set_status("stopped", "已停止")
    monkeypatch.setattr(pipeline, "get_state", lambda: state)
    monkeypatch.setattr(pipeline, "_pipeline_thread", SimpleNamespace(is_alive=lambda: True))

    assert pipeline.request_pipeline_stop() is True
    assert state.get_status()["status"] == "stopped"
    assert state.get_status()["step"] == "已停止"


def test_stop_signal_before_worker_runs_survives_startup(monkeypatch):
    from app import pipeline

    state = State()
    entered = threading.Event()
    proceed = threading.Event()
    observed = []

    def run(_config):
        entered.set()
        assert proceed.wait(3)
        observed.append(state.is_stop_requested())

    monkeypatch.setattr(pipeline, "get_state", lambda: state)
    monkeypatch.setattr(pipeline, "_run_pipeline", run)
    monkeypatch.setattr(pipeline, "_pipeline_thread", None)
    assert pipeline.start_pipeline({}) is True
    worker = pipeline._pipeline_thread
    try:
        assert entered.wait(3)
        assert pipeline.request_pipeline_stop() is True
        assert state.get_status()["step"] == "STOPPING_AFTER_CHECKOUT"
    finally:
        proceed.set()
        worker.join(3)
    assert observed == [True]
    assert state.get_status()["status"] == "stopped"
