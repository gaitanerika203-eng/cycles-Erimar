# SPDX-License-Identifier: Apache-2.0
import os
import queue
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("ERIMAR_CYCLES_API_TOKEN", "test-token-" + "x" * 48)

import app as cycles_app
from fastapi.testclient import TestClient
from app import save_scene_upload, validate_xml


class ScenePackageTests(unittest.TestCase):
    def test_accepts_valid_xml_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scene = root / "scene.xml"
            scene.write_text('<cycles><camera width="64" height="64" /></cycles>', encoding="utf-8")
            validate_xml(scene, root)

    def test_rejects_entity_declarations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scene = root / "scene.xml"
            scene.write_text('<!DOCTYPE x [<!ENTITY hi "x">]><cycles>&hi;</cycles>', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DOCTYPE and ENTITY"):
                validate_xml(scene, root)

    def test_rejects_traversal_asset_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scene = root / "scene.xml"
            scene.write_text('<cycles><image_texture filename="../secret.png" /></cycles>', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "absolute or traversing"):
                validate_xml(scene, root)

    def test_extracts_zip_with_one_scene_and_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "bundle.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("scene.xml", '<cycles><image_texture filename="textures/albedo.png" /></cycles>')
                archive.writestr("textures/albedo.png", b"texture")
            job_dir = root / "job"
            job_dir.mkdir()
            scene = save_scene_upload("scene.zip", package.read_bytes(), job_dir)
            self.assertEqual(scene.name, "scene.xml")
            self.assertTrue((job_dir / "textures" / "albedo.png").is_file())

    def test_rejects_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "bundle.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("../outside.txt", "bad")
            job_dir = root / "job"
            job_dir.mkdir()
            with self.assertRaisesRegex(ValueError, "unsafe path"):
                save_scene_upload("scene.zip", package.read_bytes(), job_dir)

    def test_rejects_blend_files_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "not supported"):
                save_scene_upload("scene.blend", b"blend", Path(tmp))

    def test_authenticated_api_submits_and_returns_a_render_job(self):
        previous = {key: getattr(cycles_app, key) for key in ("DATA", "JOBS", "DB", "BIN", "work", "stopping")}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cycles_app.DATA = root / "data"
                cycles_app.JOBS = cycles_app.DATA / "jobs"
                cycles_app.DB = cycles_app.DATA / "jobs.sqlite3"
                fake_cycles = root / "fake-cycles"
                fake_cycles.write_text(
                    "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                    "out = Path(sys.argv[sys.argv.index('--output') + 1])\nout.write_bytes(b'fake-png')\n",
                    encoding="utf-8",
                )
                fake_cycles.chmod(0o755)
                cycles_app.BIN = str(fake_cycles)
                cycles_app.work = queue.Queue()
                cycles_app.stopping = threading.Event()
                headers = {"Authorization": f"Bearer {cycles_app.TOKEN}"}
                with TestClient(cycles_app.app) as client:
                    self.assertEqual(client.get("/healthz").status_code, 200)
                    self.assertEqual(client.get("/v1/capabilities").status_code, 401)
                    capabilities = client.get("/v1/capabilities", headers=headers)
                    self.assertEqual(capabilities.status_code, 200)
                    self.assertFalse(capabilities.json()["blender_blend_files"])
                    submitted = client.post(
                        "/v1/jobs", headers=headers,
                        files={"scene": ("scene.xml", b"<cycles><camera width='64' height='64'/></cycles>", "application/xml")},
                        data={"samples": "4", "width": "64", "height": "64", "threads": "1"},
                    )
                    self.assertEqual(submitted.status_code, 202, submitted.text)
                    job_id = submitted.json()["job_id"]
                    status = None
                    for _ in range(80):
                        response = client.get(f"/v1/jobs/{job_id}", headers=headers)
                        status = response.json()["status"]
                        if status in {"completed", "failed"}:
                            break
                        time.sleep(0.05)
                    self.assertEqual(status, "completed")
                    result = client.get(f"/v1/jobs/{job_id}/result", headers=headers)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.content, b"fake-png")
        finally:
            for key, value in previous.items():
                setattr(cycles_app, key, value)


if __name__ == "__main__":
    unittest.main()
