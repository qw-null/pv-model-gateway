import importlib.util
import py_compile
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import execute_routes, model_routes
from config import settings
from core import executor
from core.executor import _execute_model
from core.registry import ModelRegistry
from db.database import Base, get_db
from db.models import ModelRecord


class ModelPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.models_dir = Path(self.temp_dir.name) / "models"
        self.models_dir.mkdir()
        self.registry = ModelRegistry()
        for target, attribute, value in [
            (settings, "MODELS_DIR", self.models_dir),
            (model_routes, "registry", self.registry),
            (execute_routes, "registry", self.registry),
        ]:
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)

        def test_db():
            with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(model_routes.router)
        app.include_router(execute_routes.router)
        app.dependency_overrides[get_db] = test_db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def payload(self, version="1.0.0", value=1, name="new_model"):
        meta = {
            "name": name,
            "title": "Test model",
            "version": version,
            "inputs": [],
            "outputs": [{"name": "value", "type": "int"}],
        }
        return {
            "meta_code": f"MODEL_META = {meta!r}\n",
            "model_code": f"def run(inputs: dict) -> dict:\n    return {{'value': {value}}}\n",
        }

    def publish(self, **kwargs):
        response = self.client.post("/api/models/upload", json=self.payload(**kwargs))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def record(self):
        with self.sessions() as db:
            return db.query(ModelRecord).filter_by(name="new_model").first()

    def assert_clean(self):
        self.assertEqual(list(self.models_dir.glob(".publish-*")), [])

    def assert_old_version(self, old_entry, old_source):
        self.assertIs(self.registry.get("new_model"), old_entry)
        self.assertEqual(self.record().version, "1.0.0")
        self.assertEqual((self.models_dir / "new_model" / "model.py").read_text(), old_source)
        self.assertEqual(_execute_model(old_entry["model_path"], {}), {"value": 1})
        self.assert_clean()

    def test_publish_new_model_registers_and_executes_immediately(self):
        response = self.publish()
        entry = self.registry.get("new_model")
        self.assertIsNotNone(entry)
        self.assertEqual(response["data"]["id"], self.record().id)
        self.assertEqual(_execute_model(entry["model_path"], {}), {"value": 1})
        self.assertEqual(self.client.get("/api/models/new_model").status_code, 200)
        self.assert_clean()

    def test_published_model_is_available_through_execution_api(self):
        self.publish()
        try:
            response = self.client.post("/api/run/new_model", json={})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["outputs"], {"value": 1})
        finally:
            if executor._pool is not None:
                executor._pool.shutdown(wait=True)
                executor._pool = None

    def test_reload_loads_unregistered_model_and_surfaces_errors(self):
        model_dir = self.models_dir / "new_model"
        model_dir.mkdir()
        for filename, source in [("meta.py", self.payload()["meta_code"]),
                                 ("model.py", self.payload()["model_code"])]:
            (model_dir / filename).write_text(source)
        self.registry.reload("new_model")
        old_entry = self.registry.get("new_model")
        (model_dir / "meta.py").write_text("MODEL_META = {}")
        with self.assertRaises(ValueError):
            self.registry.reload("new_model")
        self.assertIs(self.registry.get("new_model"), old_entry)

    def test_republish_updates_cached_code_and_preserves_auxiliary_files(self):
        first = self.publish()
        entry = self.registry.get("new_model")
        py_compile.compile(entry["model_path"], doraise=True)
        auxiliary = self.models_dir / "new_model" / "data.txt"
        auxiliary.write_text("model data")
        self.assertTrue(Path(importlib.util.cache_from_source(entry["model_path"])).exists())
        second = self.publish(version="2.0.0", value=2)
        self.assertEqual(first["data"]["id"], second["data"]["id"])
        self.assertEqual(self.registry.get("new_model")["meta"]["version"], "2.0.0")
        self.assertEqual(self.record().version, "2.0.0")
        self.assertEqual(_execute_model(entry["model_path"], {}), {"value": 2})
        self.assertEqual(auxiliary.read_text(), "model data")
        self.assert_clean()

    def test_registration_failure_restores_existing_and_new_models(self):
        for existing in [False, True]:
            with self.subTest(existing=existing):
                if existing:
                    self.publish()
                old_entry = self.registry.get("new_model")
                old_source = self.payload()["model_code"]
                real_reload = self.registry.reload

                def failing_reload(name):
                    real_reload(name)
                    raise RuntimeError("registration failure")

                with patch.object(self.registry, "reload", side_effect=failing_reload):
                    response = self.client.post("/api/models/upload", json=self.payload(version="2.0.0", value=2))
                self.assertEqual(response.status_code, 500)
                if existing:
                    self.assert_old_version(old_entry, old_source)
                else:
                    self.assertIsNone(self.record())
                    self.assertIsNone(self.registry.get("new_model"))
                    self.assertFalse((self.models_dir / "new_model").exists())
                    self.assert_clean()

    def test_database_failure_rolls_back_files_and_registry(self):
        self.publish()
        old_entry = self.registry.get("new_model")
        old_source = self.payload()["model_code"]
        for operation in ["flush", "commit"]:
            with self.subTest(operation=operation):
                with patch.object(self.sessions.class_, operation, side_effect=RuntimeError("database failure")):
                    response = self.client.post("/api/models/upload", json=self.payload(version="2.0.0", value=2))
                self.assertEqual(response.status_code, 500)
                self.assert_old_version(old_entry, old_source)

    def test_partial_write_and_directory_swap_failure_restore_old_model(self):
        self.publish()
        old_entry = self.registry.get("new_model")
        old_source = self.payload()["model_code"]
        write_text = Path.write_text
        rename = Path.rename

        def failing_write(path, *args, **kwargs):
            if path.parent.name == "candidate" and path.name == "model.py":
                raise OSError("disk full")
            return write_text(path, *args, **kwargs)

        def failing_rename(path, target):
            if path.name == "candidate":
                raise OSError("rename failure")
            return rename(path, target)

        for method, replacement in [("write_text", failing_write), ("rename", failing_rename)]:
            with self.subTest(method=method):
                with patch.object(Path, method, replacement):
                    response = self.client.post("/api/models/upload", json=self.payload(version="2.0.0", value=2))
                self.assertEqual(response.status_code, 500)
                self.assert_old_version(old_entry, old_source)

    def test_concurrent_publications_are_serialized(self):
        self.publish()
        entered = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        real_reload = self.registry.reload

        def delayed_reload(name):
            result = real_reload(name)
            if result["meta"]["version"] == "2.0.0":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test timed out")
            return result

        def upload(version, value):
            if version == "3.0.0":
                second_started.set()
            with self.sessions() as db:
                return model_routes.upload_model(model_routes.UploadModelRequest(**self.payload(version, value)), db)

        with patch.object(self.registry, "reload", side_effect=delayed_reload):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(upload, "2.0.0", 2)
                self.assertTrue(entered.wait(5))
                second = executor.submit(upload, "3.0.0", 3)
                try:
                    self.assertTrue(second_started.wait(5))
                    time.sleep(0.05)
                    self.assertFalse(second.done())
                finally:
                    release.set()
                self.assertTrue(first.result(timeout=5)["success"])
                self.assertTrue(second.result(timeout=5)["success"])
        self.assertEqual(self.record().version, "3.0.0")
        self.assertEqual(self.registry.get("new_model")["meta"]["version"], "3.0.0")
        self.assertEqual(_execute_model(self.registry.get("new_model")["model_path"], {}), {"value": 3})
        self.assert_clean()

    def test_invalid_names_leave_no_files_or_records(self):
        for name in ["../outside", "/outside", "..", "new/model", "new\\model", " new_model ", ".publish-hidden"]:
            with self.subTest(name=name):
                response = self.client.post("/api/models/upload", json=self.payload(name=name))
                self.assertEqual(response.status_code, 400)
        self.assertEqual(list(self.models_dir.iterdir()), [])
        self.assertIsNone(self.record())


if __name__ == "__main__":
    unittest.main()
