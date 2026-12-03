# SPDX-FileCopyrightText: (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""Gas deployment must stop before Docker when classifier artifacts are absent."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SETUP = Path(__file__).resolve().parents[2] / "setup.sh"


class GasClassifierPreflightTests(unittest.TestCase):
    def test_missing_classifier_stops_before_docker(self):
        for existing_files, expected_error in [
            ([], "trained gas image classifier is missing (model.xml)"),
            (["model.xml"], "trained gas image classifier is missing (model.bin)"),
            (["model.xml", "model.bin"], "Invalid classifier XML"),
        ]:
            with self.subTest(expected_error=expected_error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                app = root / "apps" / "gas-detection-multimodal"
                model_dir = app / "models" / "image"
                model_dir.mkdir(parents=True)
                (app / ".env_gas-detection").write_text("LLM_MODE=fallback\n", encoding="utf-8")
                shutil.copyfile(
                    SETUP.parent / "apps/gas-detection-multimodal/prepare_model.py",
                    app / "prepare_model.py",
                )
                for name in existing_files:
                    (model_dir / name).write_text("test artifact", encoding="utf-8")
                bin_dir = root / "bin"
                bin_dir.mkdir()
                docker = bin_dir / "docker"
                docker.write_text(
                    "#!/bin/sh\nprintf 'UNEXPECTED_DOCKER_CALL\\n'\nexit 99\n",
                    encoding="utf-8",
                )
                docker.chmod(0o755)
                result = subprocess.run(
                    ["bash", str(SETUP), "--use-case", "gas-detection"],
                    cwd=root,
                    env={"PATH": f"{bin_dir}:{os.defpath}", "LLM_MODE": "fallback"},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(expected_error, result.stderr)
                self.assertNotIn("UNEXPECTED_DOCKER_CALL", result.stdout + result.stderr)
