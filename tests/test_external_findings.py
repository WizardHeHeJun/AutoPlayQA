"""The write side of the findings chain, opened from outside the engine.

No device: the only seams an external findings run has are the recorder's
capturer (faked, so evidence bytes say which path produced them) and the frame
file the caller points at (a real PNG in tmp_path). Everything else is the real
FindingsRecorder writing a real report into tmp_path — that is the point of the
channel, so faking it would test nothing.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import pytest
from PIL import Image

import mcp_server
from task.external_findings import (
    DEFAULT_LABEL,
    ExternalFindingsRegistry,
    ExternalFindingsRun,
    RunSealedError,
)
from task.findings import FindingsRecorder

LOGGER = logging.getLogger("test")

PINNED_PNG = b"\x89PNG-from-the-judged-frame"
LIVE_PNG = b"\x89PNG-from-the-live-screen"


class FakeCapturer:
    """Distinguishable bytes per path, so evidence says where it came from."""

    stream_enabled = False

    def encode_png(self, image):
        return PINNED_PNG

    def capture_png_bytes(self, device_id, exact=False):
        return LIVE_PNG


def _recorder_factory(tmp_path, capturer=None, **kwargs):
    def make():
        return FindingsRecorder(
            LOGGER, capturer or FakeCapturer(), None,
            output_dir=str(tmp_path / "findings"), history=False, **kwargs
        )

    return make


def _registry(tmp_path, capturer=None, **kwargs):
    return ExternalFindingsRegistry(LOGGER, _recorder_factory(tmp_path, capturer, **kwargs))


def _frame(tmp_path, name="frame_000123.png"):
    """A monitor-like frame on disk: what the external judge looked at."""
    path = tmp_path / "monitor" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), "navy").save(path)
    return str(path)


def _read(run_dir, relative):
    return (Path(run_dir) / relative).read_bytes()


# ---------- lazy run + accumulation ----------

def test_a_silent_session_leaves_no_directory(tmp_path):
    registry = _registry(tmp_path)
    result = registry.finalize("dev1")

    assert result["ok"] is True
    assert result["run_open"] is False and result["findings_count"] == 0
    assert result["report_path"] is None
    assert not (tmp_path / "findings").exists()


def test_the_run_opens_on_the_first_finding(tmp_path):
    registry = _registry(tmp_path)
    assert not (tmp_path / "findings").exists()

    result = registry.record("dev1", "the progress bar never came back")

    assert result["ok"] is True and result["findings_count"] == 1
    assert result["run_id"] and Path(result["run_dir"]).is_dir()
    assert result["task"] == DEFAULT_LABEL, "the label is the run's task name"


def test_findings_accumulate_into_one_run(tmp_path):
    registry = _registry(tmp_path)
    first = registry.record("dev1", "one")
    second = registry.record("dev1", "two")
    third = registry.record("dev1", "three")

    assert second["run_dir"] == first["run_dir"] == third["run_dir"]
    assert [r["seq"] for r in (first, second, third)] == [1, 2, 3]
    assert third["findings_count"] == 3


def test_each_device_and_label_gets_its_own_run(tmp_path):
    registry = _registry(tmp_path)
    a = registry.record("dev1", "on phone A")
    b = registry.record("dev2", "on phone B")
    other_topic = registry.record("dev1", "another patrol", label="audio_patrol")

    assert len({a["run_dir"], b["run_dir"], other_topic["run_dir"]}) == 3
    assert other_topic["task"] == "audio_patrol"


# ---------- evidence pinning ----------

def test_the_judged_frame_is_the_evidence(tmp_path):
    registry = _registry(tmp_path)
    frame = _frame(tmp_path)

    result = registry.record("dev1", "the panel never repainted", image_path=frame)

    evidence = result["evidence"]
    assert evidence["source"] == "frame" and evidence["fallback_reason"] is None
    assert evidence["image_path"] == frame
    # The pinned frame is what landed in the report, not a re-capture taken
    # after the screen moved on.
    assert _read(result["run_dir"], evidence["files"]["screenshot"]) == PINNED_PNG


def test_a_pinned_frame_always_gets_a_lossless_companion(tmp_path):
    """Monitor frames are downscaled (and lossy under the stream backend), so an
    exact screencap is added even on a backend where the engine's rule would not."""
    registry = _registry(tmp_path)
    assert FakeCapturer.stream_enabled is False

    result = registry.record("dev1", "the panel never repainted", image_path=_frame(tmp_path))

    files = result["evidence"]["files"]
    assert files["screenshot_exact"].endswith("_exact.png")
    assert _read(result["run_dir"], files["screenshot_exact"]) == LIVE_PNG


def test_a_missing_frame_degrades_to_a_live_capture(tmp_path):
    """The monitor's ring may have rotated the frame away before the verdict
    came back: the finding still has to be recorded, and the caller has to know
    the evidence is no longer the frame that was judged."""
    registry = _registry(tmp_path)

    result = registry.record(
        "dev1", "the panel never repainted", image_path=str(tmp_path / "monitor" / "gone.png")
    )

    assert result["ok"] is True and result["findings_count"] == 1
    evidence = result["evidence"]
    assert evidence["source"] == "live_capture"
    assert "not found" in evidence["fallback_reason"]
    assert _read(result["run_dir"], evidence["files"]["screenshot"]) == LIVE_PNG


def test_an_undecodable_frame_degrades_the_same_way(tmp_path):
    registry = _registry(tmp_path)
    broken = tmp_path / "monitor" / "half_written.png"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"not actually a png")

    result = registry.record("dev1", "the panel never repainted", image_path=str(broken))

    assert result["ok"] is True
    assert result["evidence"]["source"] == "live_capture"
    assert "unreadable" in result["evidence"]["fallback_reason"]


def test_no_image_path_is_not_a_fallback(tmp_path):
    registry = _registry(tmp_path)
    result = registry.record("dev1", "something is off")

    assert result["evidence"]["source"] == "live_capture"
    assert result["evidence"]["fallback_reason"] is None


# ---------- payload passthrough ----------

def test_extra_is_stored_verbatim(tmp_path):
    registry = _registry(tmp_path)
    extra = {
        "frames": ["a.png", "b.png"],
        "region": [0.42, 0.55, 0.14, 0.2],
        "confidence": 0.72,
        "judge": "vlm",
        "nested": {"window_k": 5},
    }

    registry.record("dev1", "the panel never repainted", finding_type="render_glitch",
                    severity="warning", extra=extra)
    summary = registry.finalize("dev1")

    report = json.loads(Path(summary["report_path"]).read_text(encoding="utf-8"))
    stored = report["findings"][0]
    assert stored["extra"] == extra
    assert stored["type"] == "render_glitch" and stored["severity"] == "warning"


def test_an_unknown_severity_is_reported_as_stored(tmp_path):
    """The recorder coerces it; the reply must show what actually landed."""
    registry = _registry(tmp_path)
    result = registry.record("dev1", "odd", severity="catastrophic")
    assert result["finding"]["severity"] == "warning"


# ---------- finalize ----------

def test_finalize_writes_a_normal_report(tmp_path):
    registry = _registry(tmp_path)
    registry.record("dev1", "the panel never repainted", image_path=_frame(tmp_path))

    summary = registry.finalize("dev1")

    assert summary["run_open"] is True and summary["findings_count"] == 1
    assert summary["report_path"].endswith("report.json")
    assert summary["report_html_path"].endswith("report.html")
    assert Path(summary["report_html_path"]).is_file()
    report = json.loads(Path(summary["report_path"]).read_text(encoding="utf-8"))
    assert report["task"] == DEFAULT_LABEL and report["device"] == "dev1"
    assert report["status"] == "completed"
    # Evidence paths in the report stay run-relative (self-contained folder).
    assert not Path(report["findings"][0]["evidence"]["screenshot"]).is_absolute()


def test_finalize_is_idempotent_and_replays_the_summary(tmp_path):
    registry = _registry(tmp_path)
    registry.record("dev1", "the panel never repainted")

    first = registry.finalize("dev1")
    second = registry.finalize("dev1")

    assert first["replayed"] is False and second["replayed"] is True
    assert {k: v for k, v in second.items() if k != "replayed"} == \
           {k: v for k, v in first.items() if k != "replayed"}
    # Sealed exactly once: a second finalize must not append a second report or
    # re-push the run to the notifiers.
    report = json.loads(Path(first["report_path"]).read_text(encoding="utf-8"))
    assert len(report["findings"]) == 1


def test_finalize_status_reaches_the_report(tmp_path):
    registry = _registry(tmp_path)
    registry.record("dev1", "the panel never repainted")
    summary = registry.finalize("dev1", status="aborted")

    report = json.loads(Path(summary["report_path"]).read_text(encoding="utf-8"))
    assert report["status"] == "aborted" and summary["status"] == "aborted"


def test_recording_after_a_finalize_starts_a_new_run(tmp_path):
    registry = _registry(tmp_path)
    first = registry.record("dev1", "session one")
    sealed = registry.finalize("dev1")

    second = registry.record("dev1", "session two")

    assert second["run_dir"] != first["run_dir"], "a new session is a new report"
    assert second["seq"] == 1 and second["findings_count"] == 1
    # The first report is untouched by the new session.
    report = json.loads(Path(sealed["report_path"]).read_text(encoding="utf-8"))
    assert [f["message"] for f in report["findings"]] == ["session one"]


def test_a_sealed_run_object_refuses_a_late_record(tmp_path):
    """The registry rotates on this; the run itself must not silently accept a
    finding into a report that has already been written."""
    run = ExternalFindingsRun(LOGGER, "dev1", DEFAULT_LABEL, _recorder_factory(tmp_path)())
    run.record("first")
    run.finalize()

    with pytest.raises(RunSealedError):
        run.record("too late")


def test_the_run_summary_is_pushed_to_the_notifiers(tmp_path):
    """An external finding is a finding: the run must not be the one that stays
    silent when notifiers are configured."""

    class FakeNotifier:
        def __init__(self):
            self.pushed = []

        def should_notify(self, status, finding_count):
            return finding_count >= 1

        def notify_run(self, summary):
            self.pushed.append(summary)
            return True

    notifier = FakeNotifier()
    registry = _registry(tmp_path, notifiers=[notifier])
    registry.record("dev1", "the panel never repainted", finding_type="render_glitch")
    registry.finalize("dev1")

    assert len(notifier.pushed) == 1
    pushed = notifier.pushed[0]
    assert pushed["task"] == DEFAULT_LABEL and pushed["device"] == "dev1"
    assert pushed["findings"][0]["type"] == "render_glitch"


# ---------- concurrency ----------

def test_concurrent_records_all_land_with_unique_sequence_numbers(tmp_path):
    """The MCP tool thread is not the only caller; findings must not interleave
    into the same seq or lose one another's appends."""
    registry = _registry(tmp_path)
    results = []
    barrier = threading.Barrier(8)

    def worker(index):
        barrier.wait()
        results.append(registry.record("dev1", f"finding {index}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    assert sorted(r["seq"] for r in results) == list(range(1, 9))
    assert len({r["run_dir"] for r in results}) == 1, "one run, not eight"
    summary = registry.finalize("dev1")
    assert summary["findings_count"] == 8


# ---------- MCP tool face ----------

@pytest.fixture
def stub_registry(tmp_path, monkeypatch):
    """Point the server's tools at a registry writing into tmp_path.

    Never the real one: its recorder factory reads the configured
    outputs/findings tree and would capture from a real device.
    """
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "_external_findings", registry)
    return registry


@pytest.fixture
def one_device(monkeypatch):
    from core.device_manager import DeviceProfile

    monkeypatch.setattr(
        mcp_server._device_manager, "discover_devices",
        lambda: [DeviceProfile("only-dev", "physical")],
    )


def test_mcp_record_and_finalize_round_trip(tmp_path, stub_registry):
    frame = _frame(tmp_path)
    recorded = mcp_server.record_finding(
        "dev1", "the dialog rendered on top of itself", finding_type="render_glitch",
        severity="warning", image_path=frame, extra={"region": [0.1, 0.2, 0.3, 0.4]},
    )
    assert recorded["ok"] is True and recorded["evidence"]["source"] == "frame"

    sealed = mcp_server.finalize_findings_run("dev1")
    assert sealed["findings_count"] == 1
    report = json.loads(Path(sealed["report_path"]).read_text(encoding="utf-8"))
    assert report["findings"][0]["extra"] == {"region": [0.1, 0.2, 0.3, 0.4]}
    assert mcp_server.finalize_findings_run("dev1")["replayed"] is True


def test_mcp_record_finding_resolves_a_single_device(stub_registry, one_device):
    result = mcp_server.record_finding(message="something is wrong")
    assert result["device_id"] == "only-dev"
    assert mcp_server.finalize_findings_run()["device_id"] == "only-dev"


def test_mcp_record_finding_refuses_an_empty_verdict(stub_registry, one_device):
    result = mcp_server.record_finding(message="   ")
    assert result["ok"] is False and "message is required" in result["error"]


def test_mcp_record_finding_reports_disabled_findings(stub_registry, one_device, monkeypatch):
    monkeypatch.setattr(mcp_server, "_findings", None)
    result = mcp_server.record_finding(message="anything")
    assert result["ok"] is False and "findings are disabled" in result["error"]


def test_mcp_record_finding_answers_instead_of_raising(stub_registry, one_device, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("disk went away")

    monkeypatch.setattr(stub_registry, "record", explode)
    result = mcp_server.record_finding(message="anything")
    assert result["ok"] is False and "disk went away" in result["error"]


def test_mcp_finalize_of_an_unused_label_is_not_an_error(stub_registry, one_device):
    result = mcp_server.finalize_findings_run(label="never_used")
    assert result["ok"] is True and result["run_open"] is False
    assert result["findings_count"] == 0 and result["report_path"] is None
