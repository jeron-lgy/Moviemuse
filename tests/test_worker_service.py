from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.worker_service import WorkerModelService


class WorkerModelServiceTests(unittest.TestCase):
    def create_model(self, root: Path, model_id: str) -> Path:
        model_dir = root / model_id
        model_dir.mkdir(parents=True)
        for name in ("config.json", "model.bin", "tokenizer.json"):
            (model_dir / name).write_bytes(b"model-data")
        return model_dir

    def test_installed_model_is_detected_and_verified(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.create_model(root, "large-v3-turbo")
            service = WorkerModelService(root)

            model = next(item for item in service.models("large-v3-turbo") if item["id"] == "large-v3-turbo")

            self.assertTrue(model["installed"])
            self.assertTrue(model["verified"])
            self.assertTrue(model["active"])
            self.assertGreater(model["actual_size_bytes"], 0)

    def test_validation_reports_missing_required_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "medium").mkdir()
            (root / "medium" / "config.json").write_text("{}", encoding="utf-8")
            service = WorkerModelService(root)

            result = service.validate("medium")

            self.assertFalse(result["valid"])
            self.assertEqual(result["missing_files"], ["model.bin", "tokenizer.json"])

    def test_active_model_cannot_be_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.create_model(root, "large-v3")
            service = WorkerModelService(root)

            with self.assertRaises(PermissionError):
                service.remove("large-v3", "large-v3")

            self.assertTrue((root / "large-v3").exists())

    def test_inactive_model_can_be_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.create_model(root, "small")
            service = WorkerModelService(root)

            service.remove("small", "large-v3")

            self.assertFalse((root / "small").exists())


if __name__ == "__main__":
    unittest.main()
