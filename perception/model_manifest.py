from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict, Optional, Union

from core.logger import LOGGER_NAME

# Version bookkeeping for the local model assets under task/models/.
#
# Split out of yolo_detector.py because the manifest is a property of the model
# *directory*, not of the detector: the YOLO registry, the image-classifier
# registry and anything else that ships an .onnx read the same file. One reader
# means one set of failure semantics — additive metadata that NEVER gates
# whether a model loads.

#: Version-tracking manifest that lives next to the .onnx files (see
#: task/models/README.md). Purely additive metadata — never gates loading.
MODEL_MANIFEST_NAME = "models.json"


def load_model_manifest(models_dir: Union[str, Path],
                        logger: Optional[logging.Logger] = None) -> Dict[str, Dict]:
    """Read task/models/models.json: model key -> {version, date, notes, ...}.

    Keys are the model file's path relative to this directory: a bare filename
    for a model sitting in it (`yolo.onnx`), a posix sub-path for one in a
    sub-directory (`classifiers/state_cls.onnx`).

    Purely additive metadata for the registries' model_info()/manifest() — it
    never gates whether a model loads. A missing file is the common case (fresh
    clone before anyone wrote one, or a tmp test dir) and only logs at DEBUG; a
    file that exists but fails to parse is an authoring mistake worth a WARNING.
    Either way this never raises — a hand-edited JSON typo must not take a
    perception channel down.
    """
    log = logger if logger is not None else logging.getLogger(LOGGER_NAME)
    path = Path(models_dir) / MODEL_MANIFEST_NAME
    if not path.is_file():
        log.debug("No model manifest at %s", path)
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Model manifest at %s is unreadable (%s); ignoring", path, exc)
        return {}
    if not isinstance(data, dict):
        log.warning("Model manifest at %s is not a JSON object; ignoring", path)
        return {}
    return data


def manifest_entry(manifest: Dict[str, Dict], model_path: Union[str, Path],
                   root: Union[str, Path]) -> Dict:
    """This model file's manifest entry, or {} when it has none.

    Tries the root-relative posix path first (`classifiers/state_cls.onnx`) and
    falls back to the bare filename, so a model in a sub-directory can be
    described precisely while models sitting directly in task/models/ keep
    their historical bare-filename keys.
    """
    keys = []
    try:
        keys.append(Path(model_path).resolve().relative_to(Path(root).resolve()).as_posix())
    except (ValueError, OSError):
        pass  # outside the model root (config pointed elsewhere): filename only
    keys.append(Path(model_path).name)
    for key in keys:
        entry = manifest.get(key)
        if isinstance(entry, dict):
            return dict(entry)
    return {}
