from __future__ import annotations

import ast
import io
import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

from core.logger import log_event
from perception.model_manifest import load_model_manifest, manifest_entry

# Generic whole-frame / ROI image classification: "what IS this picture", as
# opposed to the anchor-hunting channels ("is this thing on screen, and where").
# It is the deterministic second-stage confirmer behind an expensive or noisy
# first stage — an external vision model's high-recall screening pass, a scene
# reading that needs a tie-break, a task node that must know which of N mutually
# exclusive states a frame shows.
#
# The framework ships no classifier model: like the YOLO channel, the .onnx is
# an asset the integrating project trains and drops in. Everything here — lazy
# onnxruntime session, execution provider filtering, embedded class names, the
# [0,1] NCHW preprocessing — is domain-neutral, so a project-specific classifier
# is a model file plus (optionally) a `classifiers.models.<name>` config block,
# never a subclass and never a second copy of this fallback chain.
#
# Inference runs on onnxruntime only (already a dep via rapidocr) — no PyTorch,
# no ultralytics (whose predict API prints to stdout, which is this project's
# MCP JSON-RPC channel). Models are local, opt-in assets: available() is False
# until the .onnx exists, so every consumer degrades to "no verdict" rather than
# erroring.

#: Where classifier models live. A SUB-DIRECTORY of task/models/ on purpose:
#: YoloRegistry auto-registers every `task/models/*.onnx` by filename (a
#: non-recursive glob), so a classifier dropped in beside the detectors is
#: silently enrolled as a broken "detector" and shows up in list_yolo_classes /
#: detect_objects. A manifest `kind` field could not fix that safely — the
#: manifest is by contract additive and never gates loading, so a typo in it
#: would either hide a real detector or let a classifier through. A directory
#: boundary is enforced by the filesystem and needs no file to be correct.
DEFAULT_CLASSIFIER_DIR = "task/models/classifiers"
#: Fallback square input edge, used only when the ONNX declares a dynamic one.
DEFAULT_INPUT_SIZE = 224
#: How many (label, score) pairs classify() reports. The runner-up is what
#: separates "confidently A" from "a coin flip between A and B", and it comes
#: free from an already-computed vector.
DEFAULT_TOP_K = 3
#: The one execution provider every onnxruntime build ships. Kept as the tail of
#: whatever provider list is configured, so a config written for a GPU box (or a
#: provider that got uninstalled) still runs on plain CPU instead of throwing.
CPU_PROVIDER = "CPUExecutionProvider"
DEFAULT_PROVIDERS: Tuple[str, ...] = (CPU_PROVIDER,)

ImageLike = Union[bytes, bytearray, "object"]


def to_rgb_image(image: ImageLike):
    """PNG bytes / PIL Image / ndarray -> a PIL RGB Image."""
    from PIL import Image

    if isinstance(image, (bytes, bytearray)):
        image = Image.open(io.BytesIO(image))
    if not isinstance(image, Image.Image):
        import numpy as np

        image = Image.fromarray(np.asarray(image))
    return image.convert("RGB")


def resolve_roi(roi: Optional[Sequence[float]],
                size: Tuple[int, int]) -> Optional[Tuple[int, int, int, int]]:
    """Normalise an `[x1, y1, x2, y2]` roi to integer pixels inside `size`.

    Absolute pixels like every other channel in this project — *except* that a
    box whose four values all sit in [0, 1] is read as fractions of the frame.
    That is not guesswork: a 1-pixel-wide crop is never what anyone meant, and
    fractional boxes are what a resolution-independent caller has (the visual
    patrol's regions, a task authored against a 720p phone and replayed on a
    1080p one).

    Returns None for a missing / malformed / empty box, so the caller falls back
    to the whole frame rather than classifying a zero-size crop.
    """
    if roi is None:
        return None
    values = list(roi)
    if len(values) != 4 or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                   for v in values):
        return None
    width, height = size
    if all(0.0 <= float(v) <= 1.0 for v in values):
        x1, y1, x2, y2 = (float(v) for v in values)
        values = [x1 * width, y1 * height, x2 * width, y2 * height]
    x1, y1, x2, y2 = (int(round(float(v))) for v in values)
    x1, x2 = max(0, min(x1, width)), max(0, min(x2, width))
    y1, y2 = max(0, min(y1, height)), max(0, min(y2, height))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def crop_top_band(image, top_frac: float):
    """Keep the bottom `1 - top_frac` of an RGB image (a fixed training crop)."""
    width, height = image.size
    top = int(round(height * float(top_frac)))
    top = max(0, min(top, height - 1))
    return image.crop((0, top, width, height))


class ImageClassifier:
    """Run an image-classification .onnx via onnxruntime; return label + scores.

    Mirrors OcrEngine / YoloDetector: onnxruntime is lazy-imported and the
    session lazily built, so startup stays fast and the channel is optional.
    available() reports False when onnxruntime is missing OR no model file is
    present, and every consumer treats that as "no verdict", never an error.

    predict() returns::

        {"label": <name|None>, "confidence": <float>, "class_id": <int|None>,
         "scores": [{"label": ..., "score": ...}, ...],   # best first, top_k
         "elapsed_ms": <int>, "error": <str>}             # error only on failure

    Coordinates are deliberately absent: a classifier answers "what is this",
    not "where is it" — same contract as the `scene` channel and blank_screen.

    ONNX contract (see task/models/classifiers/README.md):
      * input  [1, 3, H, W] float32, RGB, /255 into [0, 1], NO letterbox and no
        mean/std shift (ultralytics' classify normalisation defaults to
        mean 0 / std 1); H/W read off the model, falling back to input_size;
      * output an N-way probability vector (softmax already applied by the
        export), any of shape (N,) / (1, N);
      * class names in the ONNX metadata under `names` (ultralytics writes a
        stringified dict); otherwise pass class_names, otherwise labels degrade
        to `class_<id>`.

    crop_top_frac: a fixed crop applied before resizing, for models trained on a
    band of the frame rather than the whole thing (a bottom HUD strip, say). It
    MUST match what the training tool did — a differently-framed input at run
    time is a silently wrong model. A per-call `roi` overrides it.

    providers: onnxruntime execution providers, best first. Defaults to CPU only
    — the portable choice needing no extra install. Anything this onnxruntime
    build lacks is dropped with a warning, and CPU always stays as the tail.
    """

    #: `EVT <name> ...` written per inference. A subclass may rename it when it
    #: has an established log contract of its own to keep.
    log_event_name = "classify"

    def __init__(self, logger, model_path: Union[str, Path],
                 class_names: Optional[Union[Sequence[str], Dict[int, str]]] = None,
                 input_size: int = DEFAULT_INPUT_SIZE,
                 crop_top_frac: float = 0.0,
                 providers: Optional[Sequence[str]] = None,
                 name: Optional[str] = None):
        self.logger = logger
        self.model_path = Path(model_path)
        self.name = name or self.model_path.stem
        self.input_size = int(input_size)
        self.crop_top_frac = float(crop_top_frac)
        # None / [] both mean "unconfigured" -> the CPU-only default.
        self.providers: List[str] = (
            [str(p) for p in providers] if providers else list(DEFAULT_PROVIDERS)
        )
        self._import_failed = False
        self._session = None
        self._input_name: Optional[str] = None
        self._size: Tuple[int, int] = (self.input_size, self.input_size)  # (w, h)
        self._class_names: Dict[int, str] = self._coerce_names(class_names)
        self._names_overridden = bool(self._class_names)

    # ---------- availability ----------

    def available(self) -> bool:
        """True only when onnxruntime imports AND a model file is present."""
        if self._import_failed:
            return False
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            self._import_failed = True
            self.logger.warning("onnxruntime not installed; classifier '%s' disabled", self.name)
            return False
        return self.model_path.is_file()

    def class_names(self) -> Dict[int, str]:
        """Class id -> name map (loads the model once to read embedded names).

        Configured names short-circuit the load: there is nothing to read out of
        the ONNX when the caller already said what the classes are.
        """
        if not self._names_overridden and self.available():
            self._ensure_session()
        return dict(self._class_names)

    # ---------- public API ----------

    def predict(self, image: ImageLike, roi: Optional[Sequence[float]] = None,
                top_k: int = DEFAULT_TOP_K) -> Dict:
        """Classify a frame (PIL Image / PNG bytes / ndarray), optionally an roi.

        Never raises: an unavailable channel or a failed inference comes back as
        ``label=None`` / ``confidence=0.0`` (plus an ``error`` string), because a
        classifier is always someone's optional second opinion — it must not be
        able to kill a replay or an MCP call.
        """
        if not self.available():
            return self._empty(f"no classifier model at {self.model_path} "
                               f"(or onnxruntime missing)")
        self._ensure_session()

        started = time.perf_counter()
        try:
            blob = self._preprocess(image, roi=roi)
        except Exception as exc:  # noqa: BLE001 - an undecodable frame is not a crash
            self.logger.warning("classifier '%s' could not read the frame: %s: %s",
                                self.name, type(exc).__name__, exc)
            return self._empty(f"unreadable frame: {type(exc).__name__}: {exc}")
        try:
            output = self._session.run(None, {self._input_name: blob})[0]
        except Exception as exc:  # noqa: BLE001 - surface as no verdict, never crash a run
            self.logger.warning("classifier '%s' inference failed: %s", self.name, exc)
            return self._empty(f"inference failed: {type(exc).__name__}: {exc}")

        import numpy as np

        probs = np.asarray(output, dtype=np.float32).reshape(-1)
        if probs.size == 0:
            return self._empty("model returned an empty score vector")
        order = np.argsort(probs)[::-1]
        keep = order[:max(1, int(top_k))]
        scores = [{"label": self._name_of(int(i)), "score": round(float(probs[int(i)]), 4)}
                  for i in keep]
        best = int(order[0])
        result = {
            "label": self._name_of(best),
            "class_id": best,
            "confidence": round(float(probs[best]), 4),
            "scores": scores,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
        log_event(
            self.logger, self.log_event_name, **{
                "model": self.name,
                "class": result["label"],
                "conf": result["confidence"],
                "top2": (f"{scores[1]['label']}:{scores[1]['score']:.3f}"
                         if len(scores) >= 2 else None),
                "ms": result["elapsed_ms"],
            }
        )
        return result

    @staticmethod
    def _empty(error: Optional[str] = None) -> Dict:
        """The no-verdict result every degraded path returns."""
        result: Dict = {"label": None, "class_id": None, "confidence": 0.0,
                        "scores": [], "elapsed_ms": 0}
        if error:
            result["error"] = error
        return result

    # ---------- session ----------

    def _ensure_session(self) -> None:
        if self._session is not None:
            return
        import onnxruntime as ort

        providers = self._resolve_providers(ort)
        self._session = ort.InferenceSession(os.fspath(self.model_path), providers=providers)
        inp = self._session.get_inputs()[0]
        self._input_name = inp.name
        shape = inp.shape  # typically [1, 3, H, W]; H/W may be dynamic strings/-1
        h = shape[2] if isinstance(shape[2], int) and shape[2] > 0 else self.input_size
        w = shape[3] if isinstance(shape[3], int) and shape[3] > 0 else self.input_size
        self._size = (int(w), int(h))
        if not self._names_overridden:
            self._class_names = self._read_names_from_meta(self._session)
        # Report what ORT actually enabled, not what was asked for: a provider
        # can be present yet refuse the model and silently drop to the next one.
        getter = getattr(self._session, "get_providers", None)
        active = list(getter()) if callable(getter) else providers
        self.logger.info("classifier '%s' loaded: %s (input %dx%d, %d classes, providers: %s)",
                         self.name, self.model_path, self._size[0], self._size[1],
                         len(self._class_names), ", ".join(active))

    def _resolve_providers(self, ort) -> List[str]:
        """Configured providers filtered to what this onnxruntime build has.

        Same portability guard as YoloDetector: an unknown provider name makes
        InferenceSession raise, so drop what's missing (logging it — a silently
        ignored GPU setting looks like "the GPU is just slow") and keep CPU at
        the tail so there is always something left to run on.
        """
        try:
            available = list(ort.get_available_providers())
        except Exception as exc:  # noqa: BLE001 - unexpected ORT build: use CPU
            self.logger.warning("Cannot query onnxruntime providers (%s); using %s",
                                exc, CPU_PROVIDER)
            return [CPU_PROVIDER]

        resolved: List[str] = []
        for name in self.providers:
            if name in resolved:
                continue
            if name not in available:
                self.logger.warning(
                    "classifier '%s' provider %s is not available in this onnxruntime "
                    "install (available: %s); skipping it",
                    self.name, name, ", ".join(available) or "none")
                continue
            resolved.append(name)

        if not resolved:
            self.logger.warning("No configured provider is available for classifier '%s'; "
                                "falling back to %s", self.name, CPU_PROVIDER)
            return [CPU_PROVIDER]
        if CPU_PROVIDER not in resolved:
            resolved.append(CPU_PROVIDER)  # tail fallback, always
        return resolved

    @staticmethod
    def _read_names_from_meta(session) -> Dict[int, str]:
        """ultralytics stores class names as a stringified dict in ONNX metadata."""
        try:
            raw = session.get_modelmeta().custom_metadata_map.get("names")
            if not raw:
                return {}
            parsed = ast.literal_eval(raw)
            return {int(k): str(v) for k, v in parsed.items()}
        except Exception:  # noqa: BLE001 - missing/odd metadata: fall back to ids
            return {}

    def _name_of(self, class_id: int) -> str:
        return self._class_names.get(class_id, f"class_{class_id}")

    # ---------- preprocessing ----------

    def _preprocess(self, image: ImageLike, roi: Optional[Sequence[float]] = None):
        """roi (or the model's fixed crop) -> squash-resize -> /255 -> NCHW RGB.

        No letterbox and no mean/std shift; see the ONNX contract in the class
        docstring. A per-call roi overrides crop_top_frac: the caller is saying
        it knows better where this model should look, and stacking the two would
        crop a crop.
        """
        import numpy as np
        from PIL import Image

        frame = to_rgb_image(image)
        box = resolve_roi(roi, frame.size)
        if box is not None:
            frame = frame.crop(box)
        elif self.crop_top_frac:
            frame = crop_top_band(frame, self.crop_top_frac)
        frame = frame.resize((self._size[0], self._size[1]), Image.BILINEAR)
        arr = np.asarray(frame, dtype=np.float32) / 255.0  # HWC, RGB, [0,1]
        return np.ascontiguousarray(arr.transpose(2, 0, 1)[None])  # NCHW

    # ---------- helpers ----------

    @staticmethod
    def _coerce_names(class_names) -> Dict[int, str]:
        if not class_names:
            return {}
        if isinstance(class_names, dict):
            return {int(k): str(v) for k, v in class_names.items()}
        return {i: str(n) for i, n in enumerate(class_names)}


class ClassifierRegistry:
    """Named image classifiers, one lazily-built session each.

    Discovery mirrors task/templates/ and YoloRegistry: every `*.onnx` under the
    classifier directory registers under its filename stem
    (`state_cls.onnx` -> "state_cls"). config.yaml is optional in this project, so
    a model that was simply dropped in has to work on a machine that never wrote
    a config; `classifiers.models.<name>` exists only to *tune* one
    (input_size / crop_top_frac / providers / classes) or to point it at a path
    outside that directory.

    `builtins` are classifiers the runtime already owns and does not want a
    second session for — an integrating project may hand in one whose model
    lives outside this directory (a legacy path, or a specialised subclass it
    constructs itself). They are registered first and cannot be shadowed by
    discovery or config. The framework itself hands in none: an empty registry
    is the normal state until a model is deployed.

    Unlike YoloRegistry there is no default model: "the" classifier does not
    exist, every call names the one it means.

    Classifiers are constructed eagerly (cheap — no ORT access) but their
    onnxruntime sessions stay lazy, so an unused model costs nothing.
    """

    def __init__(self, logger, config: Optional[Dict] = None,
                 model_dir: Optional[Union[str, Path]] = None,
                 manifest_dir: Optional[Union[str, Path]] = None,
                 builtins: Optional[Dict[str, ImageClassifier]] = None):
        self.logger = logger
        cfg = dict(config or {})
        extra = dict(cfg.pop("models", None) or {})
        root = Path(model_dir or cfg.get("dir") or DEFAULT_CLASSIFIER_DIR)
        self.model_dir = root
        # The manifest lives with the model *collection* (task/models/models.json),
        # one directory up from the classifiers sub-directory.
        self.manifest_dir = Path(manifest_dir) if manifest_dir else root.parent
        # Reading models.json is a small local file read, not model loading —
        # fine to do eagerly here without breaking the lazy-session contract.
        self._manifest: Dict[str, Dict] = load_model_manifest(self.manifest_dir, logger)

        self._classifiers: Dict[str, ImageClassifier] = {}
        for name, clf in (builtins or {}).items():
            self._classifiers[str(name)] = clf
        self._builtins = set(self._classifiers)

        for path in sorted(root.glob("*.onnx")) if root.is_dir() else []:
            if path.stem in self._builtins:
                self.logger.warning(
                    "classifier '%s' is provided by the runtime; ignoring %s",
                    path.stem, path)
                continue
            self._classifiers[path.stem] = self._build(logger, {}, path, path.stem)

        for name, sub in extra.items():
            key = str(name)
            if key in self._builtins:
                self.logger.warning(
                    "classifiers.models.%s is ignored; '%s' is provided by the runtime", key, key)
                continue
            self._classifiers[key] = self._build(
                logger, dict(sub or {}), root / f"{key}.onnx", key)

        self._info: Dict[str, Dict] = {
            name: self._make_info(clf) for name, clf in self._classifiers.items()
        }

    @staticmethod
    def _build(logger, cfg: Dict, default_path: Union[str, Path], name: str) -> ImageClassifier:
        return ImageClassifier(
            logger,
            model_path=cfg.get("model", default_path),
            class_names=cfg.get("classes"),
            input_size=cfg.get("input_size", DEFAULT_INPUT_SIZE),
            crop_top_frac=cfg.get("crop_top_frac", 0.0),
            providers=cfg.get("providers"),
            name=name,
        )

    def _make_info(self, classifier: ImageClassifier) -> Dict:
        """{name, path, manifest} for one registered classifier (manifest may be {})."""
        return {
            "name": classifier.name,
            "path": str(classifier.model_path),
            "manifest": manifest_entry(self._manifest, classifier.model_path, self.manifest_dir),
        }

    def get(self, name: Optional[str]) -> Optional[ImageClassifier]:
        """Classifier for `name`; None (with a warning) when the name is unknown."""
        if not name:
            self.logger.warning("No classifier name given; known: %s",
                                ", ".join(self.names()) or "none")
            return None
        classifier = self._classifiers.get(str(name))
        if classifier is None:
            self.logger.warning("Unknown classifier '%s'; known: %s",
                                name, ", ".join(self.names()) or "none")
        return classifier

    def names(self) -> List[str]:
        return sorted(self._classifiers)

    def available(self) -> Dict[str, bool]:
        return {n: c.available() for n, c in self._classifiers.items()}

    def model_info(self, name: Optional[str] = None) -> Dict:
        """{name, path, manifest} for a registered classifier; {} when unknown.

        `manifest` is the model's models.json entry (version/date/notes/classes),
        or {} when it has none — this never gates classification, it is metadata
        for callers like the classify_frame MCP tool.
        """
        info = self._info.get(str(name)) if name else None
        return dict(info) if info is not None else {}

    def manifest(self) -> Dict[str, Dict]:
        """The raw key -> manifest-entry map, as loaded from models.json."""
        return dict(self._manifest)
