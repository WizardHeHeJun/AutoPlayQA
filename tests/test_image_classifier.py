"""Generic ONNX image classifier + its named registry.

Device-free and model-free: onnxruntime is a fake injected into sys.modules and
the "model" is a stub file, so what is under test is the *plumbing* — lazy
session building, the inert-without-a-model contract, roi/crop preprocessing,
score ordering, discovery and manifest lookup — never a real inference.
"""
from __future__ import annotations

import json
import logging
import sys
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from perception.image_classifier import (
    CPU_PROVIDER,
    DEFAULT_CLASSIFIER_DIR,
    ClassifierRegistry,
    ImageClassifier,
    resolve_roi,
)

LOGGER = logging.getLogger("test-image-classifier")

DML = "DmlExecutionProvider"
NAMES = {0: "normal", 1: "door_open"}


# --- fakes -------------------------------------------------------------------

class _FakeSession:
    """Returns a fixed probability vector and records the blob it was fed."""

    def __init__(self, probs, names=None, enabled=None):
        self._out = np.asarray([probs], dtype=np.float32)  # (1, nc)
        self._names = names
        self._enabled = enabled
        self.blobs = []

    def run(self, output_names, feed):
        self.blobs.append(next(iter(feed.values())))
        return [self._out]

    def get_inputs(self):
        return [SimpleNamespace(name="images", shape=[1, 3, 224, 224])]

    def get_modelmeta(self):
        meta = {"names": str(self._names)} if self._names else {}
        return SimpleNamespace(custom_metadata_map=meta)

    def get_providers(self):
        return list(self._enabled or [CPU_PROVIDER])


class _FakeOrt:
    def __init__(self, probs, available=(CPU_PROVIDER,), names=None):
        self._probs = probs
        self._available = list(available)
        self._names = names
        self.requested = None
        self.sessions = 0

    def get_available_providers(self):
        return list(self._available)

    def InferenceSession(self, path, providers=None):  # noqa: N802 - ORT's name
        self.sessions += 1
        self.requested = list(providers or [])
        return _FakeSession(self._probs, names=self._names, enabled=self.requested)


def _model_file(tmp_path, name="door_cls.onnx"):
    path = tmp_path / name
    path.write_bytes(b"stub")  # makes available() True without a real model
    return path


def _wired(monkeypatch, tmp_path, probs=(0.2, 0.8), providers=None,
           available=(CPU_PROVIDER,), names=None, **kwargs):
    """A classifier over a stub model with a fake onnxruntime behind it."""
    ort = _FakeOrt(probs, available=available, names=names)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    clf = ImageClassifier(LOGGER, model_path=_model_file(tmp_path),
                          providers=providers, **kwargs)
    return clf, ort


# --- availability / inertness ------------------------------------------------

def test_available_false_without_a_model_file():
    clf = ImageClassifier(LOGGER, model_path="task/models/classifiers/nope.onnx")
    assert clf.available() is False


def test_predict_is_inert_without_a_model():
    """No model deployed is a no-verdict, not an exception: a task node using
    this channel must fall through to on_timeout, not blow up mid-replay."""
    clf = ImageClassifier(LOGGER, model_path="task/models/classifiers/nope.onnx")
    result = clf.predict(Image.new("RGB", (40, 40)))
    assert result["label"] is None
    assert result["confidence"] == 0.0
    assert result["scores"] == []
    assert "nope.onnx" in result["error"]


def test_missing_onnxruntime_disables_the_channel(monkeypatch, tmp_path):
    import builtins

    real_import = builtins.__import__

    def no_ort(name, *args, **kwargs):
        if name == "onnxruntime":
            raise ImportError("no onnxruntime here")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    monkeypatch.setattr(builtins, "__import__", no_ort)
    clf = ImageClassifier(LOGGER, model_path=_model_file(tmp_path))
    assert clf.available() is False
    assert clf.predict(Image.new("RGB", (40, 40)))["label"] is None


# --- lazy loading ------------------------------------------------------------

def test_session_is_not_built_until_the_first_predict(monkeypatch, tmp_path):
    """Same lazy contract as OcrEngine.ensure_loaded / YoloDetector: startup
    must not pay for a channel nobody calls."""
    clf, ort = _wired(monkeypatch, tmp_path)
    assert ort.sessions == 0
    assert clf.available() is True
    assert ort.sessions == 0          # availability is a file check, not a load
    clf.predict(Image.new("RGB", (40, 40)))
    assert ort.sessions == 1


def test_session_is_built_once_and_reused(monkeypatch, tmp_path):
    clf, ort = _wired(monkeypatch, tmp_path)
    for _ in range(3):
        clf.predict(Image.new("RGB", (40, 40)))
    assert ort.sessions == 1


# --- verdict shape -----------------------------------------------------------

def test_predict_reports_argmax_with_top_k_scores(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, probs=(0.1, 0.7, 0.2), names={0: "a", 1: "b", 2: "c"})
    result = clf.predict(Image.new("RGB", (40, 40)))
    assert result["label"] == "b"
    assert result["class_id"] == 1
    assert result["confidence"] == pytest.approx(0.7)
    # Best first, so the runner-up is readable: "confidently b" vs "b/c coin flip".
    assert [s["label"] for s in result["scores"]] == ["b", "c", "a"]
    assert result["scores"][0]["score"] == pytest.approx(0.7)


def test_top_k_limits_the_score_vector(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, probs=(0.1, 0.7, 0.2), names={0: "a", 1: "b", 2: "c"})
    assert len(clf.predict(Image.new("RGB", (40, 40)), top_k=1)["scores"]) == 1


def test_class_names_come_from_onnx_metadata(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, probs=(0.2, 0.8), names=NAMES)
    assert clf.class_names() == NAMES
    assert clf.predict(Image.new("RGB", (40, 40)))["label"] == "door_open"


def test_explicit_class_names_win_over_metadata(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, probs=(0.2, 0.8), names=NAMES,
                    class_names=["zero", "one"])
    assert clf.predict(Image.new("RGB", (40, 40)))["label"] == "one"


def test_unnamed_classes_degrade_to_ids(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, probs=(0.2, 0.8))
    assert clf.predict(Image.new("RGB", (40, 40)))["label"] == "class_1"


def test_a_failing_inference_is_a_no_verdict_not_a_crash(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path)
    clf._ensure_session()
    clf._session.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    result = clf.predict(Image.new("RGB", (40, 40)))
    assert result["label"] is None
    assert "boom" in result["error"]


def test_an_undecodable_frame_is_a_no_verdict_not_a_crash(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path)
    result = clf.predict(b"this is not a png")
    assert result["label"] is None
    assert "unreadable frame" in result["error"]


# --- preprocessing -----------------------------------------------------------

def test_preprocess_shape_and_range(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path)
    clf._ensure_session()
    blob = clf._preprocess(Image.new("RGB", (1080, 2448), "white"))
    assert blob.shape == (1, 3, 224, 224)
    assert blob.dtype == np.float32
    assert 0.0 <= blob.min() and blob.max() <= 1.0
    assert blob.max() == pytest.approx(1.0)  # white -> 255/255


def test_png_bytes_are_accepted(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path)
    path = tmp_path / "frame.png"
    Image.new("RGB", (80, 60), "green").save(path)
    assert clf.predict(path.read_bytes())["label"] is not None


def test_roi_crops_before_resizing(monkeypatch, tmp_path):
    """Only the roi reaches the model: a frame that is black except inside the
    box must come through as a solid non-black tensor."""
    clf, _ = _wired(monkeypatch, tmp_path)
    frame = Image.new("RGB", (100, 100), "black")
    frame.paste(Image.new("RGB", (20, 20), "white"), (40, 40))
    clf.predict(frame, roi=[40, 40, 60, 60])
    assert clf._session.blobs[-1].min() == pytest.approx(1.0)


def test_fractional_roi_means_the_same_box(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path)
    frame = Image.new("RGB", (100, 100), "black")
    frame.paste(Image.new("RGB", (20, 20), "white"), (40, 40))
    clf.predict(frame, roi=[0.4, 0.4, 0.6, 0.6])
    assert clf._session.blobs[-1].min() == pytest.approx(1.0)


def test_crop_top_frac_keeps_the_lower_band(monkeypatch, tmp_path):
    clf, _ = _wired(monkeypatch, tmp_path, crop_top_frac=0.5)
    frame = Image.new("RGB", (100, 100), "white")
    frame.paste(Image.new("RGB", (100, 50), "black"), (0, 0))  # dark upper half
    clf.predict(frame)
    assert clf._session.blobs[-1].min() == pytest.approx(1.0)  # upper half cropped off


def test_an_explicit_roi_overrides_the_models_fixed_crop(monkeypatch, tmp_path):
    """roi and crop_top_frac do not stack — cropping a crop would frame the
    model somewhere neither the author nor the training tool intended."""
    clf, _ = _wired(monkeypatch, tmp_path, crop_top_frac=0.5)
    frame = Image.new("RGB", (100, 100), "black")
    frame.paste(Image.new("RGB", (100, 40), "white"), (0, 0))  # bright UPPER band
    clf.predict(frame, roi=[0, 0, 100, 40])
    assert clf._session.blobs[-1].min() == pytest.approx(1.0)


@pytest.mark.parametrize("roi", [None, [1, 2, 3], "0,0,1,1", [10, 10, 10, 10],
                                 [50, 10, 10, 50], [True, 0, 1, 1]])
def test_malformed_roi_falls_back_to_the_whole_frame(roi):
    assert resolve_roi(roi, (100, 100)) is None


def test_roi_is_clamped_to_the_frame():
    assert resolve_roi([-20, -20, 500, 500], (100, 80)) == (0, 0, 100, 80)


# --- execution providers -----------------------------------------------------

def test_providers_default_to_cpu_only(monkeypatch, tmp_path):
    clf, ort = _wired(monkeypatch, tmp_path, available=(DML, CPU_PROVIDER))
    clf._ensure_session()
    assert ort.requested == [CPU_PROVIDER]


def test_configured_provider_gets_a_cpu_tail(monkeypatch, tmp_path):
    clf, ort = _wired(monkeypatch, tmp_path, providers=[DML], available=(DML, CPU_PROVIDER))
    clf._ensure_session()
    assert ort.requested == [DML, CPU_PROVIDER]


def test_unavailable_provider_is_dropped_with_a_warning(monkeypatch, tmp_path, caplog):
    clf, ort = _wired(monkeypatch, tmp_path, providers=[DML], available=(CPU_PROVIDER,))
    with caplog.at_level(logging.WARNING):
        clf._ensure_session()
    assert ort.requested == [CPU_PROVIDER]
    assert any(DML in record.getMessage() for record in caplog.records)


# --- registry ----------------------------------------------------------------

def _registry(tmp_path, config=None, builtins=None, manifest=None):
    models = tmp_path / "models"
    classifiers = models / "classifiers"
    classifiers.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        (models / "models.json").write_text(json.dumps(manifest), encoding="utf-8")
    return classifiers, ClassifierRegistry(
        LOGGER, config, model_dir=classifiers, builtins=builtins,
    )


def test_registry_discovers_models_by_filename_stem(tmp_path):
    classifiers, _ = _registry(tmp_path)
    (classifiers / "door_cls.onnx").write_bytes(b"stub")
    (classifiers / "art_cls.onnx").write_bytes(b"stub")
    _, registry = _registry(tmp_path)
    assert registry.names() == ["art_cls", "door_cls"]
    assert registry.get("door_cls").model_path.name == "door_cls.onnx"


def test_registry_is_empty_and_harmless_without_a_directory(tmp_path):
    registry = ClassifierRegistry(LOGGER, model_dir=tmp_path / "not_created")
    assert registry.names() == []
    assert registry.get("door_cls") is None
    assert registry.model_info("door_cls") == {}


def test_unknown_and_empty_names_are_a_warning_not_an_error(tmp_path, caplog):
    _, registry = _registry(tmp_path)
    with caplog.at_level(logging.WARNING):
        assert registry.get("nope") is None
        assert registry.get(None) is None
        assert registry.get("") is None


def test_builtins_are_registered_and_never_shadowed(tmp_path):
    """An integrating project may hand in a classifier the runtime already owns
    (a model at a legacy path, or a specialised subclass): a second registration
    would open a second onnxruntime session for the same file."""
    classifiers, _ = _registry(tmp_path)
    (classifiers / "legacy_cls.onnx").write_bytes(b"stub")
    existing = ImageClassifier(LOGGER, model_path="task/models/legacy_cls.onnx",
                               name="legacy_cls")
    _, registry = _registry(tmp_path, builtins={"legacy_cls": existing})
    assert registry.get("legacy_cls") is existing
    _, shadowed = _registry(tmp_path, config={"models": {"legacy_cls": {"input_size": 64}}},
                            builtins={"legacy_cls": existing})
    assert shadowed.get("legacy_cls") is existing


def test_the_framework_registers_no_builtin_classifier():
    """bootstrap hands in no builtins: an empty registry is a legal state, and
    every consumer must treat "no such model" as a miss rather than an error."""
    registry = ClassifierRegistry(LOGGER, {}, model_dir="does/not/exist")
    assert registry.names() == []
    assert registry.available() == {}
    assert registry.get("anything") is None


def test_config_tunes_a_discovered_model(tmp_path):
    classifiers, _ = _registry(tmp_path)
    (classifiers / "door_cls.onnx").write_bytes(b"stub")
    _, registry = _registry(tmp_path, config={
        "models": {"door_cls": {"input_size": 320, "crop_top_frac": 0.25,
                                "classes": ["normal", "door_open"]}}})
    clf = registry.get("door_cls")
    assert clf.input_size == 320
    assert clf.crop_top_frac == 0.25
    assert clf.class_names() == NAMES


def test_config_can_register_a_model_outside_the_directory(tmp_path):
    outside = tmp_path / "elsewhere.onnx"
    outside.write_bytes(b"stub")
    _, registry = _registry(tmp_path, config={"models": {"custom": {"model": str(outside)}}})
    assert registry.get("custom").model_path == outside
    assert registry.get("custom").available() is True


# --- manifest ----------------------------------------------------------------

ENTRY = {"kind": "classifier", "version": "v1", "date": "2026-08-21",
         "notes": "door-state confirmer", "classes": ["normal", "door_open"]}


def test_manifest_entry_is_read_by_subdirectory_path(tmp_path):
    classifiers, _ = _registry(tmp_path)
    (classifiers / "door_cls.onnx").write_bytes(b"stub")
    _, registry = _registry(tmp_path, manifest={"classifiers/door_cls.onnx": ENTRY})
    assert registry.model_info("door_cls")["manifest"] == ENTRY
    assert registry.model_info("door_cls")["name"] == "door_cls"


def test_manifest_falls_back_to_the_bare_filename(tmp_path):
    """Models sitting directly in task/models/ (a builtin at a legacy path) keep
    their historical bare-filename manifest keys."""
    _, registry = _registry(tmp_path, manifest={"legacy_cls.onnx": ENTRY},
                            builtins={"legacy_cls": ImageClassifier(
                                LOGGER, model_path=tmp_path / "models" / "legacy_cls.onnx")})
    assert registry.model_info("legacy_cls")["manifest"] == ENTRY


def test_a_missing_manifest_never_gates_a_model(tmp_path):
    classifiers, _ = _registry(tmp_path)
    (classifiers / "door_cls.onnx").write_bytes(b"stub")
    _, registry = _registry(tmp_path)          # no models.json written
    assert registry.get("door_cls").available() is True
    assert registry.model_info("door_cls")["manifest"] == {}
    assert registry.manifest() == {}


def test_a_broken_manifest_never_gates_a_model(tmp_path, caplog):
    classifiers = tmp_path / "models" / "classifiers"
    classifiers.mkdir(parents=True)
    (classifiers / "door_cls.onnx").write_bytes(b"stub")
    (tmp_path / "models" / "models.json").write_text("{ not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        registry = ClassifierRegistry(LOGGER, model_dir=classifiers)
    assert registry.get("door_cls").available() is True
    assert registry.model_info("door_cls")["manifest"] == {}


# --- deployment location -----------------------------------------------------

def test_classifiers_live_below_the_yolo_model_directory():
    """A sub-directory is what keeps YoloRegistry's `task/models/*.onnx` glob
    (non-recursive) from enrolling a classifier as a broken detector. Enforced
    by the filesystem, not by a manifest field that could be mistyped."""
    from perception.yolo_detector import DEFAULT_MODEL_PATH as YOLO_MODEL_PATH
    from pathlib import Path

    assert Path(DEFAULT_CLASSIFIER_DIR).parent == Path(YOLO_MODEL_PATH).parent
    assert Path(DEFAULT_CLASSIFIER_DIR) != Path(YOLO_MODEL_PATH).parent
