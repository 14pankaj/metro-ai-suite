# SPDX-FileCopyrightText: (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Validate/install a locally trained four-class Ultralytics OpenVINO classifier."""

import argparse
from pathlib import Path
import shutil
import sys
# The stdlib-only preflight bounds UTF-8 input and rejects DTD/entities below.
import xml.etree.ElementTree as ET  # nosec B405


CLASSES = ["Mixture", "NoGas", "Perfume", "Smoke"]
MODEL_DIR = Path(__file__).resolve().parent / "models" / "image"


def check_model(path):
    """Check installed IR structure using only the standard library."""
    path = Path(path)
    weights = path.with_suffix(".bin")
    if not path.is_file() or not weights.is_file() or weights.stat().st_size == 0:
        raise ValueError(
            f"Missing gas classifier pair: {path} and {weights}. "
            "Follow apps/gas-detection-multimodal/README.md model preparation; "
            "generic YOLO detectors are not gas classifiers."
        )
    if path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("Classifier XML exceeds the 20 MiB size limit")
    content = path.read_bytes().decode("utf-8")
    if "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
        raise ValueError("XML document type/entity declarations are not supported")
    try:
        # DTD/entities were rejected before parsing; UTF-16 cannot bypass the check.
        root = ET.fromstring(content)  # nosec B314
        parameters = root.findall("./layers/layer[@type='Parameter']")
        results = root.findall("./layers/layer[@type='Result']")
        if len(parameters) != 1 or len(results) != 1:
            raise ValueError("Expected one classifier input and output")
        shape = [int(d.text) for d in parameters[0].findall("./output/port/dim")]
        output = [int(d.text) for d in results[0].findall("./input/port/dim")]
        if shape != [1, 3, 640, 640] or output != [1, 4]:
            raise ValueError("Expected classifier shapes [1,3,640,640] and [1,4]")
        data = parameters[0].find("data")
        if data is None or data.get("element_type") != "f32":
            raise ValueError("Classifier input must be float32")
        labels = root.find("./rt_info/model_info/labels")
        if (
            labels is None
            or labels.get("value", "").split() != CLASSES
        ):
            raise ValueError(f"Expected classifier metadata with class order {CLASSES}")
        for constant in root.findall("./layers/layer[@type='Const']/data"):
            offset, size = int(constant.get("offset", "-1")), int(constant.get("size", "-1"))
            if offset < 0 or size < 0 or offset + size > weights.stat().st_size:
                raise ValueError("Classifier BIN is truncated or has invalid weight offsets")
    except (ET.ParseError, SyntaxError, TypeError) as exc:
        raise ValueError("Invalid classifier XML/metadata") from exc
    return path


def validate_model(path):
    """Check the export contract, not its accuracy or provenance."""
    path = check_model(path)
    import numpy as np
    import openvino as ov

    model = ov.Core().read_model(path, path.with_suffix(".bin"))
    if len(model.inputs) != 1 or len(model.outputs) != 1:
        raise ValueError("Gas classifier must have exactly one input and one output")
    if list(model.input().shape) != [1, 3, 640, 640]:
        raise ValueError("Gas classifier input must be static NCHW [1,3,640,640]")
    if model.input().element_type != ov.Type.f32 or list(model.output().shape) != [1, 4]:
        raise ValueError("Expected float32 input and four-class [1,4] output")
    try:
        labels = model.get_rt_info(["model_info", "labels"]).value
    except RuntimeError as exc:
        raise ValueError("Missing Ultralytics class-label metadata") from exc
    if (labels.split() if isinstance(labels, str) else list(labels)) != CLASSES:
        raise ValueError(f"Expected classifier metadata with class order {CLASSES}")
    compiled = ov.Core().compile_model(model, "CPU")
    for level in (0.0, 0.5, 1.0):
        output = np.asarray(compiled([np.full((1, 3, 640, 640), level, np.float32)])[0])
        if (
            not np.isfinite(output).all()
            or (output < 0).any()
            or (output > 1).any()
            or not np.allclose(output.sum(axis=-1), 1, atol=1e-4)
        ):
            raise ValueError("Classifier must emit normalized probabilities, not logits")
    return path


def install_model(source, destination=MODEL_DIR):
    source = validate_model(source)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "model.xml"
    if source.resolve() != target.resolve():
        if target.exists() or target.with_suffix(".bin").exists():
            raise ValueError("Refusing to overwrite an installed model; archive it first")
        shutil.copyfile(source.with_suffix(".bin"), target.with_suffix(".bin"))
        shutil.copyfile(source, target)
    return target


def prepare_training_data(source, destination):
    """Copy the prepared flat validation split into an ImageFolder layout."""
    source, destination = Path(source), Path(destination)
    files = []
    for name in CLASSES:
        images = sorted((source / "train" / name).glob("*"))
        images = [p for p in images if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
        if not images:
            raise ValueError(f"No training images for {name}")
        files.extend((p, Path("train") / name / p.name) for p in images)
    counts = dict.fromkeys(CLASSES, 0)
    for image in sorted((source / "val").glob("*")):
        if image.suffix.lower() not in {".jpg", ".jpeg", ".png"} or not image.is_file():
            continue
        name = image.stem.rsplit("_", 1)[-1]
        if name not in CLASSES:
            raise ValueError(f"Unknown validation image class: {image.name}")
        counts[name] += 1
        files.append((image, Path("val") / name / image.name))
    if not all(counts.values()):
        raise ValueError("Validation images must include all four gas classes")
    if destination.exists():
        raise ValueError("Training destination already exists; choose a new directory")
    for image, relative in files:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Stdlib-only installed artifact preflight")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("validate", help="Validate models/image/model.xml before deployment")
    install = commands.add_parser("install", help="Install a trusted, locally trained OpenVINO export")
    install.add_argument("source", type=Path, help="Path to exported XML (matching BIN required)")
    dataset = commands.add_parser("dataset", help="Prepare ImageFolder layout without modifying inference data")
    dataset.add_argument("source", type=Path, help="Prepared datasets/gas_detection/images directory")
    dataset.add_argument("destination", type=Path, help="New training dataset directory")
    args = parser.parse_args()
    if not args.check and args.command is None:
        parser.error("Specify --check or a preparation command")
    try:
        if args.check:
            check_model(MODEL_DIR / "model.xml")
            print("Gas classifier artifact contract checked; run validate for CPU inference probes.")
        elif args.command == "dataset":
            prepare_training_data(args.source, args.destination)
        elif args.command == "install":
            print(f"Installed gas classifier: {install_model(args.source)}")
        else:
            validate_model(MODEL_DIR / "model.xml")
            print("Gas classifier contract validated (accuracy/provenance not certified).")
    except (ValueError, RuntimeError, OSError, ImportError) as exc:
        print(f"Gas model preparation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
