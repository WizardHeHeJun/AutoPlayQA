"""Findings runs opened from *outside* the task engine (MCP `record_finding`).

Why this exists: a visual patrol pipeline does its judging in an external
agent — frames go out over MCP, a vision model decides "that progress bar never
came back", and the verdict comes home as a sentence. A verdict is not a QA
deliverable, though: it becomes one only after it has been through the standard
chain — evidence pinned in a run folder, report.json + report.html, retention,
the export zip, the notifier push. Before this module the only ways into that
chain were `TaskEngine.run` and the monitor sentinel, so an external judgement
had nowhere to land.

Shape of the thing (the sentinel is the precedent, see task/sentinel.py):

* **Its findings are its own run.** Each (device, label) pair gets a *separate*
  `FindingsRecorder` instance. The engine's recorder carries per-run state (run
  dir, timeline, frame history, findings list) for the run it is recording, and
  writing external findings into it would corrupt that report. Same output_dir,
  so `outputs/findings/<date>/<device>/<run>/` and everything downstream
  (smoke-report triage, retention, export, notifiers) treats it like any run.
* **The run is opened lazily and accumulates.** The first `record` for a key
  opens it; every later call with the same key appends to the same run, so a
  patrol session is one report, not one report per frame. A caller that never
  records leaves no directory behind.
* **Evidence is pinned to the judged frame.** `image_path` is normally a frame
  the background monitor already wrote (`outputs/monitor/...`), i.e. the exact
  frame the verdict was formed on. It is loaded and handed to
  `record(image=...)`, and — like the sentinel, and for the same reason: monitor
  frames are downscaled to a 720px short edge and lossy under the stream
  backend — a lossless full-resolution `screenshot_exact` is always taken
  alongside it. A path that has already been rotated out of the monitor's ring
  (or cannot be decoded) degrades to a live exact capture, and the caller is
  told so in the reply rather than silently handed the wrong screen.
* **Finalize is idempotent.** The first call seals the run and every later call
  replays the same summary, so a retried `finalize_findings_run` cannot make a
  report path vanish. Recording again *after* a finalize starts a fresh run
  under the same key — a second patrol session is a second report.

Layer: task. It may import core/ and utils/ and is imported by mcp_server.py;
it must never import mcp_server itself (.claude/rules/project-root.md).
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image

from core.logger import log_event

#: Default findings-run label / task name. An externally-driven visual patrol is
#: the archetypal caller; anything else picks its own label and gets its own run.
DEFAULT_LABEL = "visual_patrol"
DEFAULT_FINDING_TYPE = "visual_patrol"
DEFAULT_SEVERITY = "error"

#: Where the evidence screenshot came from.
SOURCE_FRAME = "frame"           # the caller's image_path, pinned as-is
SOURCE_LIVE_CAPTURE = "live_capture"  # taken now, losslessly, from the device


class RunSealedError(RuntimeError):
    """Raised when a record lands on a run that was finalized meanwhile."""


def _load_frame(path: Optional[str]) -> Tuple[Optional[Image.Image], Optional[str]]:
    """Decode the judged frame; returns (image, fallback_reason).

    Both being None means "no path was asked for" — the caller wants a live
    capture and that is not a fallback. A reason string means a path *was*
    given and could not be used, which the caller has to hear about: the
    evidence in the report is then a shot of whatever the screen settled into,
    not the frame the verdict was formed on.
    """
    if not path:
        return None, None
    file_path = Path(path)
    if not file_path.is_file():
        return None, f"image_path not found: {path}"
    try:
        with Image.open(file_path) as handle:
            # convert() returns a fully loaded copy, so the file handle can
            # close here instead of living on inside a lazily-loaded image.
            return handle.convert("RGB"), None
    except Exception as exc:  # noqa: BLE001 - any decode failure is the same fallback
        return None, f"image_path unreadable: {type(exc).__name__}: {exc}"


def _relative(value: str, run_dir: Path) -> str:
    """Run-dir-relative path when possible (report.json's convention)."""
    try:
        return Path(value).relative_to(run_dir).as_posix()
    except ValueError:
        return value


def _evidence_files(finding: Dict, run_dir: Path) -> Dict:
    """Which evidence channels this finding got, by run-relative path."""
    files: Dict = {}
    for key, value in (finding.get("evidence") or {}).items():
        if isinstance(value, str):
            files[key] = _relative(value, run_dir)
        elif isinstance(value, list):
            files[key] = [_relative(item, run_dir) for item in value if isinstance(item, str)]
    return files


class ExternalFindingsRun:
    """One findings run fed by an external judge, for one (device, label)."""

    def __init__(self, logger, device_id: str, label: str, recorder) -> None:
        self.logger = logger
        self.device_id = device_id
        self.label = label
        self.recorder = recorder
        # One lock per run rather than one for the registry: `record` does
        # device I/O (the lossless companion capture), and two devices being
        # patrolled in parallel must not serialize on each other. Everything
        # that touches *this* run goes through it, because FindingsRecorder is
        # not thread-safe (seq numbering + list append + shared run dir).
        self._lock = threading.RLock()
        self._opened = False
        self._finalized = False
        self._summary: Optional[Dict] = None

    @property
    def finalized(self) -> bool:
        with self._lock:
            return self._finalized

    # ---------- recording ----------

    def record(self, message: str, finding_type: str = DEFAULT_FINDING_TYPE,
               severity: str = DEFAULT_SEVERITY, image_path: Optional[str] = None,
               extra: Optional[Dict] = None, node: Optional[str] = None) -> Dict:
        """File one finding; opens the run on first use. Raises RunSealedError
        when this run has already been finalized (the registry rotates then)."""
        # Decoding happens outside the lock: it is pure file I/O on the caller's
        # path and has nothing to do with the run's state.
        image, fallback_reason = _load_frame(image_path)
        if fallback_reason:
            self.logger.warning(
                "record_finding on %s: %s; falling back to a live exact capture",
                self.device_id, fallback_reason,
            )

        with self._lock:
            if self._finalized:
                raise RunSealedError(
                    f"findings run '{self.label}' on {self.device_id} is already finalized"
                )
            self._ensure_open()
            # image= pins the evidence to the frame the verdict was formed on,
            # the same rule the engine and the sentinel follow. force_exact=True
            # for the sentinel's reason: that frame is a downscaled monitor
            # frame (and lossy under the stream backend), fine as a "what was
            # judged" thumbnail but poor QA evidence — so a lossless
            # full-resolution shot is always added beside it, whatever the
            # capture backend. With no pinned frame the recorder already takes
            # an exact capture on its own.
            finding = self.recorder.record(
                finding_type, severity, message, node=node,
                screenshot=True, extra=extra, image=image, force_exact=True,
            )
            run_dir = Path(self.recorder.run_dir)
            result = {
                "ok": True,
                "device_id": self.device_id,
                "label": self.label,
                "task": self.label,
                "run_id": run_dir.name,
                "run_dir": str(run_dir),
                "seq": finding.get("seq"),
                "findings_count": len(self.recorder.findings),
                "finding": {
                    "seq": finding.get("seq"),
                    "type": finding.get("type"),
                    # The recorder coerces an unknown severity, so report what
                    # actually landed in the report rather than what was asked.
                    "severity": finding.get("severity"),
                    "message": finding.get("message"),
                    "time": finding.get("time"),
                },
                "evidence": {
                    "source": SOURCE_LIVE_CAPTURE if image is None else SOURCE_FRAME,
                    "image_path": image_path,
                    "fallback_reason": fallback_reason,
                    "files": _evidence_files(finding, run_dir),
                },
            }
        log_event(
            self.logger, "external_finding", device=self.device_id, label=self.label,
            type=finding.get("type"), severity=finding.get("severity"),
            source=result["evidence"]["source"],
        )
        return result

    def _ensure_open(self) -> None:
        """Open the findings run lazily — a caller that records nothing leaves
        no directory. Caller holds the lock."""
        if self._opened:
            return
        self.recorder.open_run(self.device_id, self.label)
        self._opened = True

    # ---------- sealing ----------

    def finalize(self, status: str = "completed") -> Dict:
        """Write report.json / report.html and return the run summary.

        Idempotent in the useful sense (the sentinel's rule): the run is sealed
        exactly once and every later call replays the same summary, so a retried
        finalize answers with the same report paths instead of a report that
        quietly disappears on the second call.
        """
        with self._lock:
            if self._finalized:
                return dict(self._summary or {}, replayed=True)
            self._finalized = True
            if not self._opened:
                # Nothing was ever recorded: no run dir, nothing to report.
                self._summary = {
                    "ok": True,
                    "device_id": self.device_id,
                    "label": self.label,
                    "task": self.label,
                    "run_open": False,
                    "status": status,
                    "findings_count": 0,
                    "findings": [],
                    "run_dir": None,
                    "report_path": None,
                    "report_html_path": None,
                    "export_path": None,
                }
                return dict(self._summary, replayed=False)

            findings, summary = self.recorder.finalize(status=status)
            self._summary = {
                "ok": True,
                "device_id": self.device_id,
                "label": self.label,
                "task": self.label,
                "run_open": True,
                "status": status,
                "findings_count": len(findings),
                "findings": [
                    {
                        "seq": f.get("seq"),
                        "type": f.get("type"),
                        "severity": f.get("severity"),
                        "message": f.get("message"),
                    }
                    for f in findings
                ],
                "counts": summary.get("counts", {}),
                "run_dir": summary.get("run_dir"),
                "report_path": summary.get("report_path"),
                "report_html_path": summary.get("report_html_path"),
                "export_path": summary.get("export_path"),
            }
            sealed = dict(self._summary, replayed=False)
        self.logger.info(
            "external findings run '%s' on %s sealed with %d finding(s) -> %s",
            self.label, self.device_id, sealed["findings_count"], sealed.get("run_dir"),
        )
        return sealed

    # ---------- introspection ----------

    def stats(self) -> Dict:
        with self._lock:
            return {
                "device_id": self.device_id,
                "label": self.label,
                "run_open": self._opened,
                "finalized": self._finalized,
                "findings_count": len(self.recorder.findings) if self._opened else 0,
                "run_dir": str(self.recorder.run_dir) if self._opened else None,
            }


class ExternalFindingsRegistry:
    """Keeps one `ExternalFindingsRun` per (device, label), built on demand.

    `recorder_factory` makes a fresh `FindingsRecorder` per run — the caller
    (mcp_server) owns the wiring decisions (output dir, logcat tail, export dir,
    notifiers), this layer only owns the run lifecycle.
    """

    def __init__(self, logger, recorder_factory: Callable[[], object]) -> None:
        self.logger = logger
        self._recorder_factory = recorder_factory
        # Guards the key -> run map only. It is never held across a record or a
        # finalize, both of which do I/O under the run's own lock.
        self._lock = threading.Lock()
        self._runs: Dict[Tuple[str, str], ExternalFindingsRun] = {}

    # ---------- the two tool faces ----------

    def record(self, device_id: str, message: str,
               finding_type: str = DEFAULT_FINDING_TYPE, severity: str = DEFAULT_SEVERITY,
               label: str = DEFAULT_LABEL, image_path: Optional[str] = None,
               extra: Optional[Dict] = None, node: Optional[str] = None) -> Dict:
        """Append one finding to this key's run, opening it if needed."""
        run = self._get_or_open(device_id, label)
        try:
            return run.record(
                message, finding_type=finding_type, severity=severity,
                image_path=image_path, extra=extra, node=node,
            )
        except RunSealedError:
            # A concurrent finalize sealed it between lookup and record. The
            # next session gets its own report, so rotate and file it there.
            run = self._get_or_open(device_id, label, replace=run)
            return run.record(
                message, finding_type=finding_type, severity=severity,
                image_path=image_path, extra=extra, node=node,
            )

    def finalize(self, device_id: str, label: str = DEFAULT_LABEL,
                 status: str = "completed") -> Dict:
        """Seal this key's run. Answers even when there is nothing to seal, so a
        caller cleaning up after itself never has to special-case that."""
        with self._lock:
            run = self._runs.get((device_id, label))
        if run is None:
            return {
                "ok": True,
                "device_id": device_id,
                "label": label,
                "task": label,
                "run_open": False,
                "status": status,
                "findings_count": 0,
                "findings": [],
                "run_dir": None,
                "report_path": None,
                "report_html_path": None,
                "export_path": None,
                "replayed": False,
                "note": "no findings run was open for this device/label",
            }
        return run.finalize(status=status)

    # ---------- introspection ----------

    def open_runs(self) -> List[Dict]:
        """Stats for every run this process is holding (sealed ones included)."""
        with self._lock:
            runs = list(self._runs.values())
        return [run.stats() for run in runs]

    # ---------- internals ----------

    def _get_or_open(self, device_id: str, label: str,
                     replace: Optional[ExternalFindingsRun] = None) -> ExternalFindingsRun:
        """The live run for this key, made (or replaced) as needed.

        A finalized run is rotated out rather than reused: recording after a
        finalize means a new patrol session, and a new session gets its own
        report. `replace` guards the race — only swap out the run the caller
        actually found sealed, never one another thread just installed.
        """
        key = (device_id, label)
        with self._lock:
            existing = self._runs.get(key)
            if existing is not None and not existing.finalized:
                if replace is None or existing is not replace:
                    return existing
            run = ExternalFindingsRun(
                self.logger, device_id, label, self._recorder_factory()
            )
            self._runs[key] = run
            return run
