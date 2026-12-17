import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).resolve().parents[2] / "scripts/gateway-diagnostics/update_acceptance.py"
spec = importlib.util.spec_from_file_location("update_acceptance", path)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)


def live(pid, sha, **changes):
    identity = dict(pid=pid, start_time=pid * 100, code_sha=sha)
    status = dict(identity, gateway_state="running", restart_requested=False, served_profiles=["default"],
                  scheduler=dict(status="running", writer_pid=pid),
                  platforms={"chat": dict(state="connected", writer_pid=pid, writer_start_time=pid * 100),
                             "retired": dict(state="disconnected", writer_pid=1)})
    status.update(changes)
    return reader.observe(identity, status, pid)


def test_receipt_requires_live_generation_and_same_routes():
    target = "b" * 40
    before = dict(live(10, "a" * 40), receipt="old")
    after = live(11, target)
    receipt = dict(outcome="success", update_id="new", pre_update=dict(sha=before["sha"]),
                   post_update=dict(sha=target), pm_sync_outcome="ok", pm_exit_code=0,
                   fleet=[dict(pid=11, code_sha=target, state="current")],
                   gateway_restart=dict(killed_pids=[], failed_units=[], incomplete=False, phase_error=None))
    reader.verify(before, after, receipt, target)
    first = dict(before, receipt=None)
    reader.verify(first, after, dict(receipt, gateway_restart=dict(receipt["gateway_restart"], phase_error="")), target)
    with pytest.raises(ValueError, match="receipt"):
        reader.verify(first, after, None, target)
    for change in (dict(gateway_restart=dict(receipt["gateway_restart"], phase_error="failed")), dict(update_id="old"), dict(fleet=[]), dict(pm_exit_code=1),
                   dict(gateway_restart=dict(receipt["gateway_restart"], killed_pids=[10]))):
        with pytest.raises(ValueError):
            reader.verify(before, after, dict(receipt, **change), target)
    for change in (dict(adapters=["other"]), dict(profiles=[]), dict(generation=before["generation"])):
        with pytest.raises(ValueError):
            reader.verify(before, dict(after, **change), receipt, target)


def test_stale_writers_and_pending_restart_cannot_pass():
    for change in (dict(scheduler=dict(writer_pid=10, status="running")), dict(restart_requested=True),
                   dict(platforms={"chat": dict(state="connected", writer_pid=11, writer_start_time=1)})):
        with pytest.raises(ValueError):
            live(11, "b" * 40, **change)


@pytest.mark.parametrize("receipt", [None, dict(update_id="previous", outcome="failed")])
def test_capture_before_first_success(tmp_path, receipt):
    path = tmp_path / "baseline"
    current = live(10, "a" * 40)
    reader.capture(path, current, receipt)
    assert json.loads(path.read_text()) == dict(current, receipt="previous" if receipt else None)
    assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        reader.capture(path, current, receipt)
