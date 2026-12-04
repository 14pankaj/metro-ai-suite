# SPDX-FileCopyrightText: (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch
import tempfile


SPEC = importlib.util.spec_from_file_location(
    "gas_prepare_model", Path(__file__).resolve().parents[1] / "prepare_model.py"
)
prepare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def dataset(self):
        source = self.root / "source"
        for name in prepare.CLASSES:
            train = source / "train" / name
            train.mkdir(parents=True)
            (train / f"train_{name}.png").write_bytes(b"fixture")
            (source / "val").mkdir(exist_ok=True)
            (source / "val" / f"heldout_{name}.png").write_bytes(b"fixture")
        (source / "val" / "frame_manifest.json").write_text("{}")
        return source

    def test_dataset_preserves_split_and_inference_manifest(self):
        source = self.dataset()
        destination = self.root / "training"
        prepare.prepare_training_data(source, destination)
        for name in prepare.CLASSES:
            self.assertTrue((destination / "val" / name / f"heldout_{name}.png").is_file())
            self.assertTrue((destination / "train" / name / f"train_{name}.png").is_file())
        self.assertTrue((source / "val" / "frame_manifest.json").is_file())
        self.assertEqual(len(list((destination / "val").rglob("*.png"))), 4)

    def test_missing_validation_class_rejected_without_partial_copy(self):
        source = self.dataset()
        (source / "val" / "heldout_Smoke.png").unlink()
        with self.assertRaisesRegex(ValueError, "all four"):
            prepare.prepare_training_data(source, self.root / "training")
        self.assertFalse((self.root / "training").exists())

    def test_missing_classifier_has_actionable_error(self):
        with self.assertRaisesRegex(ValueError, "README.md"):
            prepare.validate_model(self.root / "model.xml")

    def export_fixture(self, names=None, shape=None, probabilities=None):
        try:
            import openvino as ov
            import numpy as np
        except ImportError:
            self.skipTest("OpenVINO is required for IR contract tests")
        parameter = ov.opset13.parameter(shape or [1, 3, 640, 640], np.float32)
        output = ov.opset13.constant(np.array([probabilities or [0.1, 0.2, 0.3, 0.4]], np.float32))
        model = ov.Model([output], [parameter])
        model.set_rt_info(list((names or dict(enumerate(prepare.CLASSES))).values()), ["model_info", "labels"])
        path = self.root / "fixture.xml"
        ov.save_model(model, path, compress_to_fp16=False)
        return path

    def test_valid_classifier_contract(self):
        path = self.export_fixture()
        self.assertEqual(prepare.check_model(path), path)
        self.assertEqual(prepare.validate_model(path), path)

    def test_truncated_weights_rejected(self):
        path = self.export_fixture()
        path.with_suffix(".bin").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "truncated"):
            prepare.check_model(path)

    def test_xml_entities_rejected_before_parsing(self):
        path = self.export_fixture()
        path.write_text('<!DOCTYPE net [<!ENTITY x "unsafe">]><net>&x;</net>')
        with self.assertRaisesRegex(ValueError, "entity declarations"):
            prepare.check_model(path)

    def test_non_utf8_xml_rejected(self):
        path = self.export_fixture()
        path.write_bytes('<!DOCTYPE net><net/>'.encode("utf-16"))
        with self.assertRaises(UnicodeDecodeError):
            prepare.check_model(path)

    def test_wrong_class_order_rejected(self):
        path = self.export_fixture(names=dict(enumerate(reversed(prepare.CLASSES))))
        with self.assertRaisesRegex(ValueError, "class order"):
            prepare.validate_model(path)

    def test_wrong_input_shape_rejected(self):
        path = self.export_fixture(shape=[1, 3, 224, 224])
        with self.assertRaisesRegex(ValueError, "640"):
            prepare.validate_model(path)

    def test_logits_rejected(self):
        path = self.export_fixture(probabilities=[1, 2, 3, 4])
        with self.assertRaisesRegex(ValueError, "probabilities"):
            prepare.validate_model(path)

    def test_install_validates_before_copy_and_refuses_overwrite(self):
        source = self.root / "export.xml"
        source.write_text("fixture")
        source.with_suffix(".bin").write_bytes(b"weights")
        destination = self.root / "installed"
        with patch.object(prepare, "validate_model", side_effect=ValueError("invalid")):
            with self.assertRaisesRegex(ValueError, "invalid"):
                prepare.install_model(source, destination)
        self.assertFalse(destination.exists())
        with patch.object(prepare, "validate_model", return_value=source):
            target = prepare.install_model(source, destination)
            self.assertEqual(target.name, "model.xml")
            self.assertEqual(target.with_suffix(".bin").read_bytes(), b"weights")
            with self.assertRaisesRegex(ValueError, "overwrite"):
                prepare.install_model(source, destination)

    def run_download(self, valid):
        scripts = self.root / "scripts"
        scripts.mkdir()
        script = Path(__file__).resolve().parents[3] / "scripts" / "download_llm_model.sh"
        shutil.copyfile(script, scripts / script.name)
        app = self.root / "apps" / "gas-detection-multimodal"
        app.mkdir(parents=True)
        (app / ".env_gas-detection").write_text("LLM_MODE=fallback\n")
        (app / "prepare_model.py").write_text(
            "import sys\nassert sys.argv[1:] == ['validate']\n"
            f"sys.exit({0 if valid else 1})\n"
        )
        commands = self.root / "bin"
        commands.mkdir()
        docker = commands / "docker"
        docker.write_text("#!/bin/sh\necho 'unexpected docker call' >&2\nexit 99\n")
        docker.chmod(0o755)
        return subprocess.run(
            ["bash", str(scripts / script.name), "--use-case", "gas-detection", "--detector-only"],
            env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}"},
            capture_output=True, text=True, check=False,
        )

    def test_gas_validation_failure_stops_before_download_service(self):
        result = self.run_download(valid=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("unexpected docker", result.stderr)

    def test_gas_detector_only_never_downloads_generic_yolo(self):
        result = self.run_download(valid=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No model-download service is required", result.stdout)
        self.assertNotIn("unexpected docker", result.stderr)


if __name__ == "__main__":
    unittest.main()
