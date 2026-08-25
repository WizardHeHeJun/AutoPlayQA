"""RecognizerHub dispatch for the `classifier` channel (+ its schema rules).

Model-free: the registry and classifier are stubs returning a canned verdict, so
what is under test is the *gate* — the label match, the confidence threshold,
frame reuse, roi pass-through, and the inert-without-a-model contract — not the
classification itself (that is tests/test_image_classifier.py's job).
"""
from __future__ import annotations

import logging
from typing import List, Optional

import pytest
from PIL import Image

from task.recognizers import DEFAULT_CLASSIFIER_MIN_CONF, RECOGNITION_TYPES, RecognizerHub
from task.task_lint import lint_task
from task.task_loader import TaskValidationError, validate_task

LOGGER = logging.getLogger("test-classifier-channel")


class StubClassifier:
    """Answers with a fixed verdict and records what it was handed."""

    def __init__(self, label="door_open", confidence=0.9, available=True):
        self.label = label
        self.confidence = confidence
        self._available = available
        self.frames: List = []
        self.rois: List[Optional[list]] = []

    def available(self) -> bool:
        return self._available

    def predict(self, image, roi=None, top_k=3):
        self.frames.append(image)
        self.rois.append(roi)
        return {
            "label": self.label, "class_id": 1, "confidence": self.confidence,
            "scores": [{"label": self.label, "score": self.confidence},
                       {"label": "normal", "score": round(1 - self.confidence, 4)}],
            "elapsed_ms": 3,
        }


class StubRegistry:
    def __init__(self, classifiers=None):
        self._classifiers = dict(classifiers or {})
        self.asked: List[Optional[str]] = []

    def get(self, name):
        self.asked.append(name)
        return self._classifiers.get(name)


class CountingCapturer:
    def __init__(self, image=None):
        self.image = image if image is not None else Image.new("RGB", (40, 40))
        self.calls = 0

    def capture_image(self, device_id: str):
        self.calls += 1
        return self.image


def make_hub(registry=None, capturer=None) -> RecognizerHub:
    return RecognizerHub(
        dump_matcher=None, ocr_engine=None,
        screenshot_capturer=capturer or CountingCapturer(), logger=LOGGER,
        classifier_registry=registry,
    )


def hub_with(classifier, capturer=None, name="door_cls"):
    return make_hub(StubRegistry({name: classifier}), capturer)


SPEC = {"type": "classifier", "model": "door_cls", "expected": "door_open"}


# --- dispatch ---------------------------------------------------------------

def test_classifier_is_a_registered_recognition_type():
    assert "classifier" in RECOGNITION_TYPES


def test_matching_label_above_the_gate_hits():
    hit = hub_with(StubClassifier("door_open", 0.82)).recognize("dev1", SPEC)
    assert hit is not None
    assert hit["channel"] == "classifier"
    assert hit["label"] == "door_open"
    assert hit["text"] == "door_open"
    assert hit["score"] == 0.82
    assert hit["model"] == "door_cls"
    # No coordinates: "what is this frame" has no click anchor, same contract as
    # scene / blank_screen.
    assert hit["center"] is None
    # The whole score vector rides along, so a near-miss between two classes is
    # still visible in the report after the fact.
    assert hit["scores"][0] == {"label": "door_open", "score": 0.82}


def test_a_different_label_is_a_miss():
    assert hub_with(StubClassifier("normal", 0.99)).recognize("dev1", SPEC) is None


def test_labels_match_exactly_not_by_prefix():
    """Unlike `scene`, class labels have no dotted hierarchy — a classifier's
    classes are a flat closed set, so prefix matching would just be a typo
    amnesty."""
    assert hub_with(StubClassifier("door_open_wide", 0.99)).recognize("dev1", SPEC) is None
    spec = dict(SPEC, expected="door")
    assert hub_with(StubClassifier("door_open", 0.99)).recognize("dev1", spec) is None


def test_confidence_below_min_conf_is_a_miss():
    hub = hub_with(StubClassifier("door_open", 0.30))
    assert hub.recognize("dev1", SPEC) is None
    assert hub.recognize("dev1", dict(SPEC, min_conf=0.25)) is not None


def test_default_min_conf_is_above_a_two_class_coin_flip():
    """A confirmer that opens at chance level confirms nothing."""
    assert DEFAULT_CLASSIFIER_MIN_CONF > 0.5
    hub = hub_with(StubClassifier("door_open", DEFAULT_CLASSIFIER_MIN_CONF))
    assert hub.recognize("dev1", SPEC) is not None
    hub = hub_with(StubClassifier("door_open", DEFAULT_CLASSIFIER_MIN_CONF - 0.01))
    assert hub.recognize("dev1", SPEC) is None


# --- inert without a model ---------------------------------------------------

def test_no_registry_is_a_miss_not_an_error():
    assert make_hub(None).recognize("dev1", SPEC) is None


def test_unknown_model_name_is_a_miss_not_an_error():
    registry = StubRegistry({"other": StubClassifier()})
    assert make_hub(registry).recognize("dev1", SPEC) is None
    assert registry.asked == ["door_cls"]


def test_undeployed_model_is_a_miss_not_an_error():
    """Same contract as `yolo`: a task written against a classifier that is not
    on this machine falls through to on_timeout instead of erroring."""
    hub = hub_with(StubClassifier("door_open", 1.0, available=False))
    assert hub.recognize("dev1", SPEC) is None


def test_a_failing_classifier_degrades_to_a_miss():
    class BoomClassifier(StubClassifier):
        def predict(self, image, roi=None, top_k=3):
            raise RuntimeError("classifier exploded")

    assert hub_with(BoomClassifier()).recognize("dev1", SPEC) is None


def test_missing_model_or_expected_is_a_miss():
    hub = hub_with(StubClassifier())
    assert hub.recognize("dev1", {"type": "classifier", "expected": "door_open"}) is None
    assert hub.recognize("dev1", {"type": "classifier", "model": "door_cls"}) is None


# --- frame handling ----------------------------------------------------------

def test_a_supplied_frame_is_reused_instead_of_capturing_a_new_one():
    """The two-shot watchdog / findings contract: evidence pins the frame the
    detection ran on, so recognize(image=) must not grab a fresh screenshot."""
    classifier = StubClassifier()
    capturer = CountingCapturer()
    frame = Image.new("RGB", (10, 10))
    hub_with(classifier, capturer).recognize("dev1", SPEC, image=frame)
    assert capturer.calls == 0
    assert classifier.frames == [frame]


def test_without_a_frame_one_is_captured():
    capturer = CountingCapturer()
    hub_with(StubClassifier(), capturer).recognize("dev1", SPEC)
    assert capturer.calls == 1


def test_roi_is_forwarded_to_the_classifier():
    classifier = StubClassifier()
    hub_with(classifier).recognize("dev1", dict(SPEC, roi=[0.1, 0.2, 0.5, 0.6]))
    assert classifier.rois == [[0.1, 0.2, 0.5, 0.6]]


def test_classifier_inside_a_combination_shares_the_one_frame():
    classifier = StubClassifier("door_open", 0.9)
    capturer = CountingCapturer()
    hub = hub_with(classifier, capturer)
    spec = {
        "type": "or",
        "any_of": [
            {"type": "classifier", "model": "door_cls", "expected": "normal"},
            {"type": "classifier", "model": "door_cls", "expected": "door_open"},
        ],
    }
    hit = hub.recognize("dev1", spec)
    assert hit is not None
    assert hit["sub_channel"] == "classifier"
    assert capturer.calls == 1           # one frame for both children
    assert classifier.frames[0] is classifier.frames[1] is capturer.image


# --- task schema validation --------------------------------------------------

def _node_task(recognition, action=None):
    return {
        "entry": "check",
        "nodes": {
            "check": {
                "recognition": recognition,
                "action": action or {"type": "none"},
                "next": [],
                "timeout_ms": 0,
            }
        },
    }


def test_classifier_node_validates():
    validate_task(_node_task(dict(SPEC, min_conf=0.7)))


@pytest.mark.parametrize("recognition", [
    {"type": "classifier", "expected": "door_open"},               # no model
    {"type": "classifier", "model": "door_cls"},                      # no expected
    {"type": "classifier", "model": "", "expected": "door_open"},  # empty model
    dict(SPEC, min_conf=1.5),                                          # out of range
    dict(SPEC, min_conf="high"),                                       # not a number
])
def test_invalid_classifier_recognition_is_rejected(recognition):
    with pytest.raises(TaskValidationError):
        validate_task(_node_task(recognition))


def test_classifier_watchdog_validates():
    """A watchdog forwards any recognition spec, so `classifier` is usable as a
    negative assertion ("this frame must never classify as door_open")."""
    task = _node_task({"type": "always"})
    task["watchdogs"] = [dict(SPEC, severity="error", message="异常画面")]
    validate_task(task)


def test_classifier_watchdog_still_requires_its_fields():
    task = _node_task({"type": "always"})
    task["watchdogs"] = [{"type": "classifier", "expected": "door_open"}]
    with pytest.raises(TaskValidationError):
        validate_task(task)


def test_classifier_popup_recognition_validates():
    task = _node_task({"type": "always"})
    task["popups"] = [{"recognition": dict(SPEC),
                       "action": {"type": "key", "params": {"keycode": 4}}}]
    validate_task(task)


def test_classifier_inside_a_combination_validates():
    validate_task(_node_task({
        "type": "and",
        "all_of": [dict(SPEC), {"type": "ocr", "expected": "关卡"}],
    }))


# --- lint --------------------------------------------------------------------

def test_lint_flags_click_recognized_on_a_classifier_node():
    """W007: the classifier hit carries no coordinates, so `target: recognized`
    is statically doomed — the engine raises ValueError the moment it fires."""
    task = _node_task(dict(SPEC), action={"type": "click", "target": "recognized"})
    hits = [w for w in lint_task(task) if w.rule_id == "W007"]
    assert len(hits) == 1
    assert hits[0].node == "check"


def test_lint_allows_hardcoded_coordinates_on_a_classifier_node():
    """W004 exempts channels that cannot produce an anchor: with no center to
    click, explicit x/y is the only option, not a shortcut."""
    task = _node_task(dict(SPEC),
                      action={"type": "click", "params": {"x": 10, "y": 20}})
    assert [w for w in lint_task(task) if w.rule_id == "W004"] == []
