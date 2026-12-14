import math
import sys
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pvlib.irradiance import get_total_irradiance
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.chain_routes import router
from config import settings
from core import executor
from core.ond_parser import parse_ond
from core.pan_parser import parse_pan
from core.registry import registry
from db.database import Base, get_db
from db.inverter import Inverter
from db.models import ModelRecord, ModelRelation
from db.panel import PVPanel


class ModelChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entries = registry.scan()
        cls.addClassCleanup(cls.shutdown_executor)

    @staticmethod
    def shutdown_executor():
        if executor._pool is not None:
            executor._pool.shutdown(wait=True)
            executor._pool = None

    def setUp(self):
        database = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(database.dispose)
        Base.metadata.create_all(database)
        self.sessions = sessionmaker(bind=database)
        panel_path = settings.MODELS_DIR.parent / "panels_repo" / "DAS-DH96NE.A-450.PAN"
        inverter_path = settings.MODELS_DIR.parent / "inverters_repo" / "Sungrow_SG15RT-20_CQC_V10_PVsyst.6.8.6.OND"
        with self.sessions.begin() as db:
            for model in self.entries.values():
                meta = model["meta"]
                db.add(ModelRecord(name=meta["name"], title=meta["title"], meta_json=meta))
            panel_content = panel_path.read_text(encoding="latin-1")
            db.add(PVPanel(
                filename=panel_path.name, file_path=str(panel_path), raw_content=panel_content,
                **parse_pan(panel_content),
            ))
            db.add(Inverter(
                filename=inverter_path.name, file_path=str(inverter_path),
                **parse_ond(inverter_path.read_text(encoding="latin-1")),
            ))

        def test_db():
            with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = test_db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.config = {
            "timestamp": "2024-06-21T12:00:00+08:00", "latitude": 39.9, "longitude": 116.4,
            "ghi": 850, "air_temperature": 28, "tilt": 25, "azimuth": 180,
            "panel_id": 1, "inverter_id": 1, "modules_per_string": 14, "parallel_strings": 2,
        }

    def plan(self):
        response = self.client.post("/api/chains/plan", json=self.config)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def run_plan(self, plan):
        response = self.client.post("/api/chains/run", json={"config": self.config, "plan_id": plan["plan_id"]})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def test_ghi_to_inverter_matches_isotropic_reference(self):
        plan = self.plan()
        nodes = {node["id"]: node for node in plan["nodes"]}
        self.assertEqual(nodes["decomposition"]["model"], "erbs_model")
        self.assertEqual(nodes["poa"]["model"], "isotropic_model")
        self.assertEqual(nodes["temperature"]["model"], "linear_temp_model")
        self.assertEqual(nodes["inverter"]["model"], "inverter_ond_curve")
        self.assertEqual(nodes["module"]["depends_on"], ["optical", "temperature"])
        self.assertEqual(plan["source_values"]["panel"]["ns"], 48)

        result = self.run_plan(plan)
        trace = {node["id"]: node for node in result["nodes"]}
        poa = trace["poa"]["inputs"]
        reference = get_total_irradiance(
            poa["surface_tilt"], poa["surface_azimuth"], poa["solar_zenith"],
            poa["solar_azimuth"], poa["bni"], poa["ghi"], poa["dhi"], albedo=poa["albedo"],
            model="isotropic",
        )
        self.assertAlmostEqual(trace["poa"]["outputs"]["gti"], reference["poa_global"], places=3)
        mpp = trace["module"]["outputs"]
        self.assertAlmostEqual(result["dc_power_w"], 14 * 2 * mpp["impp"] * mpp["vmpp"], places=5)
        self.assertEqual(result["output_point"], "inverter_outlet")
        self.assertGreater(result["power_w"], 0)
        self.assertLess(result["power_w"], result["dc_power_w"])

    def test_measured_weather_and_cable_losses(self):
        self.config.update(
            dni=735, dhi=145, wind_speed=2.3, dc_resistance_ohm=0.05,
            ac_cable={"length_m": 40, "cross_section_mm2": 6, "voltage_v": 380, "power_factor": 0.98},
        )
        plan = self.plan()
        nodes = {node["id"]: node for node in plan["nodes"]}
        self.assertNotIn("decomposition", nodes)
        self.assertEqual(nodes["poa"]["model"], "hay_model")
        self.assertEqual(nodes["temperature"]["model"], "faiman_temp_model")
        self.assertAlmostEqual(plan["source_values"]["context"]["cross_section_m2"], 6e-6)

        result = self.run_plan(plan)
        trace = {node["id"]: node for node in result["nodes"]}
        self.assertEqual(trace["poa"]["inputs"]["bni"], 735)
        self.assertEqual(result["output_point"], "ac_cable_outlet")
        self.assertGreater(result["dc_loss_w"], 0)
        self.assertGreater(result["ac_loss_w"], 0)
        expected_current = result["inverter_power_w"] / (math.sqrt(3) * 380 * 0.98)
        self.assertAlmostEqual(trace["ac_current"]["outputs"]["i_ac"], expected_current, places=6)
        self.assertAlmostEqual(result["power_w"], result["inverter_power_w"] - result["ac_loss_w"], places=5)

    def test_night_returns_zero_ac_even_if_weather_has_positive_ghi(self):
        self.config["timestamp"] = "2024-06-21T00:00:00+08:00"
        result = self.run_plan(self.plan())
        self.assertFalse(result["is_daytime"])
        self.assertEqual(result["power_w"], 0)
        self.assertEqual(result["dc_power_w"], 0)

    def test_model_conflict_selects_an_available_alternative(self):
        with self.sessions.begin() as db:
            names = {record.name: record.id for record in db.query(ModelRecord)}
            db.add(ModelRelation(
                from_model_id=names["isotropic_model"], to_model_id=names["martin_model"],
                relation_type="conflicts_with",
            ))
        plan = self.plan()
        self.assertEqual(next(node["model"] for node in plan["nodes"] if node["id"] == "poa"), "hay_model")
        self.config["transposition_model"] = "isotropic_model"
        response = self.client.post("/api/chains/plan", json=self.config)
        self.assertEqual(response.status_code, 422)
        self.assertIn("冲突", response.json()["detail"]["message"])

    def test_failed_node_preserves_completed_trace(self):
        self.config["dc_resistance_ohm"] = 1000
        plan = self.plan()
        response = self.client.post("/api/chains/run", json={"config": self.config, "plan_id": plan["plan_id"]})
        self.assertEqual(response.status_code, 502)
        detail = response.json()["detail"]
        self.assertEqual(detail["node"], "dc")
        self.assertEqual(detail["completed"][-1]["id"], "module")

    def test_builtin_rules_mode_handles_incompatible_database_relations(self):
        with self.sessions.begin() as db:
            names = {record.name: record.id for record in db.query(ModelRecord)}
            db.add(ModelRelation(
                from_model_id=names["solar_position"], to_model_id=names["martin_model"],
                relation_type="depends_on",
            ))
        response = self.client.post("/api/chains/plan", json=self.config)
        self.assertEqual(response.status_code, 422)
        self.config["use_database_relations"] = False
        plan = self.plan()
        self.assertTrue(any("内置物理流程" in note for note in plan["notes"]))
        self.assertGreater(self.run_plan(plan)["power_w"], 0)

    def test_validation_and_stale_plan(self):
        self.config["dni"] = 500
        self.assertEqual(self.client.post("/api/chains/plan", json=self.config).status_code, 422)
        del self.config["dni"]
        self.config["temperature_model"] = "faiman_temp_model"
        response = self.client.post("/api/chains/plan", json=self.config)
        self.assertEqual(response.json()["detail"]["node"], "temperature")
        del self.config["temperature_model"]
        plan = self.plan()
        with self.sessions.begin() as db:
            db.get(Inverter, 1).p_aco -= 100
        response = self.client.post("/api/chains/run", json={"config": self.config, "plan_id": plan["plan_id"]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "stale_plan")


if __name__ == "__main__":
    unittest.main()
