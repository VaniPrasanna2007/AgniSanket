import os
import sys
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

# Isolate test database before importing application modules
_TMP_DIR = tempfile.mkdtemp(prefix="agnisanket_test_")
_TMP_DB = os.path.join(_TMP_DIR, "test_suite.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["DB_URL"] = f"sqlite:///{_TMP_DB}"
os.environ.pop("NEON_DATABASE_URL", None)

sys.path.insert(0, os.getcwd())

import pandas as pd
from fastapi.testclient import TestClient
from db.database import SessionLocal, init_db
from db.models import RawHotspot, HotspotCluster, IndustrialFacility, IngestionRun, User
from api.main import app, invalidate_api_caches
from api.auth_utils import seed_default_users
from ingestion.firms_ingestion import parse_and_clean_firms_dataframe, ingest_raw_hotspots_with_ids
from features.feature_pipeline import process_incremental_hotspots


class TestProductionIntegrity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.db = SessionLocal()
        seed_default_users(cls.db)

        # Seed deterministic test fixtures ONLY inside isolated test DB
        fac = IndustrialFacility(
            name="Test Thermal Power Plant",
            facility_type="power_plant",
            latitude=22.5000,
            longitude=80.5000,
            osm_id="node/999001",
        )
        cls.db.add(fac)

        # Boundary clusters for strict > 70.0 rule:
        # 1) risk_score == 70.0 -> MUST NOT be high risk / CRITICAL
        # 2) risk_score == 70.1 -> MUST be high risk / CRITICAL
        # 3) risk_score == 55.0 with max_frp == 85.0 -> MUST NOT be high risk / CRITICAL (FRP >= 50 rule eliminated)
        now = datetime.utcnow()
        stale_dt = now - timedelta(hours=72)
        c_70 = HotspotCluster(
            cluster_key="c_22.500_80.500",
            centroid_lat=22.5000,
            centroid_lon=80.5000,
            avg_frp=35.0,
            max_frp=45.0,
            detection_count=4,
            first_detected=stale_dt,
            last_detected=stale_dt,
            persistence_days=2,
            risk_score=70.0,
            predicted_class="Possible Industrial Thermal Event",
            satellite_status="AVAILABLE",
            government_status="UNACKNOWLEDGED",
        )
        c_70_1 = HotspotCluster(
            cluster_key="c_23.100_81.100",
            centroid_lat=23.1000,
            centroid_lon=81.1000,
            avg_frp=50.0,
            max_frp=60.0,
            detection_count=5,
            first_detected=stale_dt,
            last_detected=stale_dt,
            persistence_days=3,
            risk_score=70.1,
            predicted_class="Possible Industrial Thermal Event",
            satellite_status="AVAILABLE",
            government_status="UNACKNOWLEDGED",
        )
        c_frp_only = HotspotCluster(
            cluster_key="c_24.100_82.100",
            centroid_lat=24.1000,
            centroid_lon=82.1000,
            avg_frp=65.0,
            max_frp=85.0,
            detection_count=2,
            first_detected=stale_dt,
            last_detected=stale_dt,
            persistence_days=1,
            risk_score=55.0,
            predicted_class="Possible Vegetation/Agricultural Fire",
            satellite_status="UNAVAILABLE",
            government_status="UNACKNOWLEDGED",
        )
        cls.db.add_all([c_70, c_70_1, c_frp_only])
        cls.db.flush()

        cls.db.add(
            RawHotspot(
                latitude=23.1000,
                longitude=81.1000,
                brightness=330.0,
                frp=60.0,
                confidence=90.0,
                acquisition_date=stale_dt,
                satellite="N20",
                cluster_id=c_70_1.id,
                risk_score=70.1,
                risk_level="HIGH",
            )
        )
        cls.db.commit()
        cls.c_70_id = c_70.id
        cls.c_70_1_id = c_70_1.id
        cls.c_frp_id = c_frp_only.id
        invalidate_api_caches()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def _login(self, username, password, role):
        res = self.client.post("/api/auth/login", json={"username": username, "password": password, "role": role})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["access_token"]

    def test_01_strict_high_risk_threshold_across_all_endpoints(self):
        """Ensure risk_score == 70.0 and FRP>=50 (with risk<=70) are NEVER treated as strict high risk; only risk_score > 70.0 qualifies."""
        invalidate_api_caches()
        stats = self.client.get("/api/stats").json()
        self.assertEqual(stats["high_risk_anomalies"], 1, f"Expected strictly 1 high-risk (>70.0) cluster, got {stats}")

        analyst_tok = self._login("analyst1", "Analyst123!", "ANALYST")
        alerts_res = self.client.get("/api/alerts", headers={"Authorization": f"Bearer {analyst_tok}"}).json()
        alerts_by_cid = {a["cluster_id"]: a for a in alerts_res["alerts"] if a.get("cluster_id") is not None}
        self.assertEqual(alerts_by_cid[self.c_70_1_id]["severity"], "CRITICAL")
        self.assertNotEqual(alerts_by_cid[self.c_70_id]["severity"], "CRITICAL")
        self.assertNotEqual(alerts_by_cid[self.c_frp_id]["severity"], "CRITICAL")

        gov_tok = self._login("gov1", "GovAuth123!", "GOVERNMENT_AUTHORITY")
        gov_incs = self.client.get("/api/government/incidents", headers={"Authorization": f"Bearer {gov_tok}"}).json()
        inc_by_id = {x["id"]: x for x in gov_incs}
        self.assertEqual(inc_by_id[self.c_70_1_id]["priority"], "CRITICAL")
        self.assertNotEqual(inc_by_id[self.c_70_id]["priority"], "CRITICAL")
        self.assertNotEqual(inc_by_id[self.c_frp_id]["priority"], "CRITICAL")
        self.assertIsNone(inc_by_id[self.c_frp_id]["stac_scene_id"])

        rep = self.client.post("/api/government/reports/generate", json={"scope": "CRITICAL"}, headers={"Authorization": f"Bearer {gov_tok}"}).json()
        self.assertEqual(rep["total_incidents"], 1)
        self.assertEqual(rep["incidents"][0]["db_id"], self.c_70_1_id)

    def test_02_stale_data_not_mislabeled_as_live_freshness(self):
        """Ensure >24h old observation timestamps are reported as HISTORICAL_STALE, never LIVE."""
        invalidate_api_caches()
        stats = self.client.get("/api/stats").json()
        self.assertEqual(stats["data_freshness"], "HISTORICAL_STALE")
        self.assertGreater(stats["observation_age_hours"], 24.0)
        self.assertIsNotNone(stats["latest_satellite_observation"])

    def test_03_ml_honesty_when_untrained(self):
        """Ensure uninitialized rules mode reports None metrics and TRANSPARENT_EVIDENCE_BREAKDOWN even if stale pkl exists."""
        ml = self.client.get("/api/ml/overview").json()
        self.assertFalse(ml["model_trained"])
        self.assertIn("UNINITIALIZED_RULES_ONLY", ml["model_status"])
        self.assertIsNone(ml["metrics"])
        self.assertIsNone(ml["latest_version"])

        det = self.client.get(f"/api/hotspots/{self.c_70_1_id}").json()
        self.assertEqual(det["explainability"]["explainer_type"], "TRANSPARENT_EVIDENCE_BREAKDOWN")
        self.assertIn("UNINITIALIZED_RULES_ONLY", det["cluster"]["ml_model_status"])

    def test_04_firms_validation_dedup_and_incremental_clustering(self):
        """Verify FIRMS dataframe validation rejects invalid coordinates/FRP and ingestion deduplicates deterministically."""
        df = pd.DataFrame([
            {"latitude": 21.12345, "longitude": 79.12345, "bright_ti4": 335.2, "frp": 42.5, "confidence": "h", "acq_date": "2026-12-16", "acq_time": "0830", "satellite": "N20"},
            {"latitude": 999.0, "longitude": 79.12345, "bright_ti4": 335.2, "frp": 42.5, "confidence": "h", "acq_date": "2026-12-16", "acq_time": "0830", "satellite": "N20"},
            {"latitude": 21.5, "longitude": 79.5, "bright_ti4": 320.0, "frp": -5.0, "confidence": "n", "acq_date": "2026-12-16", "acq_time": "0830", "satellite": "N20"},
        ])
        records = parse_and_clean_firms_dataframe(df, "VIIRS_NOAA20_NRT")
        self.assertEqual(len(records), 1, "Invalid lat/negative FRP rows must be rejected")

        cnt1, ids1 = ingest_raw_hotspots_with_ids(self.db, records)
        self.assertEqual(cnt1, 1)
        cnt2, ids2 = ingest_raw_hotspots_with_ids(self.db, records)
        self.assertEqual(cnt2, 0, "Duplicate ingestion of identical coordinate + timestamp must insert 0 rows")
        self.assertEqual(ids2, [])

        before_clusters = self.db.query(HotspotCluster).count()
        inc_res = process_incremental_hotspots(self.db, new_hotspot_ids=ids1, max_stac_enrich=0)
        self.assertEqual(inc_res["hotspots_assigned"], 1)
        self.assertEqual(inc_res["clusters_created"], 1)

        # Verify total clusters increased by 1 without losing any previous clusters
        self.assertEqual(self.db.query(HotspotCluster).count(), before_clusters + 1)

    def test_05_overlapping_scan_prevention(self):
        """Verify /api/scan returns in_progress cleanly when a scan lock is active."""
        import api.main as main_mod
        admin_tok = self._login("admin", "AdminPassword123!", "ADMIN")
        orig = main_mod.is_scan_running
        main_mod.is_scan_running = True
        try:
            res = self.client.post("/api/scan", headers={"Authorization": f"Bearer {admin_tok}"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["status"], "in_progress")
        finally:
            main_mod.is_scan_running = orig

    def test_06_government_dispatch_and_rbac_enforcement(self):
        """Verify Analysts are blocked from government dispatch and Government Officials persist dispatches cleanly."""
        analyst_tok = self._login("analyst1", "Analyst123!", "ANALYST")
        gov_tok = self._login("gov1", "GovAuth123!", "GOVERNMENT_AUTHORITY")

        blocked = self.client.post(
            "/api/government/dispatches",
            json={"cluster_id": self.c_70_1_id, "assigned_units": "Unit A"},
            headers={"Authorization": f"Bearer {analyst_tok}"},
        )
        self.assertEqual(blocked.status_code, 403)

        ok = self.client.post(
            "/api/government/dispatches",
            json={"cluster_id": self.c_70_1_id, "assigned_units": "Unit Test Alpha", "instructions": "Inspect thermal site"},
            headers={"Authorization": f"Bearer {gov_tok}"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["government_status"], "DISPATCHED")

        dispatches = self.client.get("/api/government/dispatches", headers={"Authorization": f"Bearer {gov_tok}"}).json()
        self.assertTrue(any(d["cluster_id"] == self.c_70_1_id and d["status"] == "DISPATCHED" for d in dispatches))

    def test_07_frontend_freshness_config_and_no_fabricated_strings(self):
        """Verify frontend config.js targets Render production and app.js/index.html lack fabricated timeline/metrics."""
        with open("frontend/js/config.js", "r", encoding="utf-8") as f:
            cfg = f.read()
        self.assertIn("https://agnisanket-1.onrender.com", cfg)
        self.assertNotIn('return "";', cfg, "config.js must not silently default deployed static hosts to empty string")

        with open("frontend/js/app.js", "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertNotIn('S2B_MSIL2A_20260908T051649_N0500_R019', app_js)
        self.assertNotIn('S2B_MSIL2A_20241018T050729_R019', app_js)
        self.assertNotIn('? document.getElementById("stat-raw-hotspots").innerText : "8,983"', app_js)
        self.assertEqual(len(re.findall(r'^function renderReportsViewData\(', app_js, re.M)), 1, "Duplicate renderReportsViewData must not exist")
        self.assertIn("window._agniFreshness", app_js)

        with open("frontend/index.html", "r", encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn("08 Sep 2026 (Live)", html)
        self.assertIn("reports-shift-summary-tbody", html)

    def test_08_synthetic_cluster_excluded_but_preserved_in_db(self):
        """Verify test_high_risk_key stays preserved in DB while excluded from genuine production APIs."""
        syn = self.db.query(HotspotCluster).filter(HotspotCluster.cluster_key == "test_high_risk_key").first()
        self.assertIsNotNone(syn, "Baseline DB must preserve test_high_risk_key rather than deleting historical rows")

        stats = self.client.get("/api/stats").json()
        self.assertGreaterEqual(stats.get("synthetic_excluded_count", 0), 1)
        total_raw_rows = self.db.query(HotspotCluster).count()
        self.assertLess(stats["total_clusters"], total_raw_rows)

        hotspots = self.client.get("/api/hotspots?risk_threshold=0.0").json()
        self.assertEqual(len(hotspots), stats["total_clusters"])
        self.assertFalse(any(h["id"] == syn.id or h.get("cluster_key") == "test_high_risk_key" for h in hotspots))

        detail = self.client.get(f"/api/hotspots/{syn.id}")
        self.assertEqual(detail.status_code, 404)

        analyst_tok = self._login("analyst1", "Analyst123!", "ANALYST")
        gov_tok = self._login("gov1", "GovAuth123!", "GOVERNMENT_AUTHORITY")
        alerts = self.client.get("/api/alerts", headers={"Authorization": f"Bearer {analyst_tok}"}).json()["alerts"]
        self.assertFalse(any(a.get("cluster_id") == syn.id for a in alerts))

        incidents = self.client.get("/api/government/incidents", headers={"Authorization": f"Bearer {gov_tok}"}).json()
        self.assertFalse(any(i.get("cluster_id") == syn.id for i in incidents))

        dispatches = self.client.get("/api/government/dispatches", headers={"Authorization": f"Bearer {gov_tok}"}).json()
        self.assertFalse(any(d.get("cluster_id") == syn.id for d in dispatches))

        rep = self.client.post("/api/government/reports/generate", json={"scope": "ALL"}, headers={"Authorization": f"Bearer {gov_tok}"}).json()
        self.assertFalse(any(i.get("cluster_id") == syn.id for i in rep.get("incidents", [])))

    def test_09_scheduled_workflow_security_and_structure(self):
        """Verify GitHub Actions scheduled FIRMS workflow uses secrets safely and prevents overlapping runs."""
        wf_path = os.path.join(".github", "workflows", "scheduled_firms_scan.yml")
        self.assertTrue(os.path.exists(wf_path), "Scheduled workflow must exist")
        with open(wf_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("cron:", content)
        self.assertIn("workflow_dispatch:", content)
        self.assertIn("concurrency:", content)
        self.assertIn("secrets.AGNISANKET_ADMIN_USERNAME", content)
        self.assertIn("secrets.AGNISANKET_ADMIN_PASSWORD", content)
        self.assertIn("::add-mask::", content)
        self.assertIn("Bearer {token}", content)
        self.assertNotIn("AdminPassword123!", content)
        self.assertNotIn("eyJ", content)

        # Verify embedded Python blocks inside YAML compile cleanly
        import textwrap
        blocks = re.findall(r"python3 - <<'PYEOF'\n(.*?)\n\s*PYEOF", content, re.S)
        self.assertGreaterEqual(len(blocks), 2)
        for idx, blk in enumerate(blocks):
            compile(textwrap.dedent(blk), f"scheduled_firms_scan_block_{idx}.py", "exec")

    def test_10_frontend_indexeddb_cache_integrity(self):
        """Verify frontend uses compact, versioned, user-scoped IndexedDB caching instead of localStorage blobs."""
        import subprocess
        with open("frontend/js/app.js", "r", encoding="utf-8") as f:
            app_js = f.read()

        for sym in [
            "AGNI_IDB_NAME",
            "AGNI_CACHE_SCHEMA_VERSION",
            "compactHotspotClustersForCache",
            "expandHotspotClustersFromCache",
            "getIdbCache",
            "setIdbCache",
            "clearUserScopedCaches",
            "getCacheUserScope",
            "QuotaExceededError",
        ]:
            self.assertIn(sym, app_js, f"Missing IndexedDB cache symbol {sym} in app.js")

        # Ensure fetchWithFallback does not write /api/hotspots directly to localStorage
        self.assertNotIn('if (apiUrl.includes("/api/hotspots")) setCachedApiData("agnisanket_cache_hotspots"', app_js)

        # Functional compaction round-trip test via Node.js
        m_comp = re.search(r"function compactHotspotClustersForCache\(clusters\)\s*\{.*?\n\}", app_js, re.S)
        m_exp = re.search(r"function expandHotspotClustersFromCache\(compactList\)\s*\{.*?\n\}", app_js, re.S)
        self.assertIsNotNone(m_comp)
        self.assertIsNotNone(m_exp)
        js_harness = f"""
        {m_comp.group(0)}
        {m_exp.group(0)}
        const sample = [{{
            id: 2015, display_id: 2014, cluster_key: "c_22.007_70.797",
            centroid_lat: 22.007, centroid_lon: 70.797, max_frp: 72.36, avg_frp: 40.0,
            avg_confidence: 85, detection_count: 2, persistence_days: 1,
            dist_to_nearest_industry_km: 1.2, nearest_industry_name: "Refinery",
            predicted_class: "Possible Industrial Thermal Event", risk_score: 75.5,
            government_status: "UNACKNOWLEDGED", first_detected: "2026-12-16T09:11:00",
            last_detected: "2026-12-16T09:11:00", satellite_status: "UNAVAILABLE",
            hotspots: [{{ id: 11080, latitude: 22.007, longitude: 70.797, frp: 72.36, brightness: 340.1, confidence: 85, acquisition_date: "2026-12-16T09:11:00", satellite: "N21", risk_score: 75.5, risk_level: "HIGH", color: "#EF4444" }}]
        }}];
        const rawBytes = Buffer.byteLength(JSON.stringify(sample));
        const compact = compactHotspotClustersForCache(sample);
        const compactBytes = Buffer.byteLength(JSON.stringify(compact));
        const expanded = expandHotspotClustersFromCache(compact);
        if (compactBytes >= rawBytes) throw new Error("Compaction did not shrink payload");
        if (expanded[0].id !== 2015 || expanded[0].risk_score !== 75.5 || expanded[0].hotspots[0].color !== "#EF4444") {{
            throw new Error("Round-trip expansion lost required fields");
        }}
        console.log(JSON.stringify({{ rawBytes, compactBytes }}));
        """
        out = subprocess.run(["node", "-e", js_harness], capture_output=True, text=True, check=True)
        res = json.loads(out.stdout.strip())
        self.assertLess(res["compactBytes"], res["rawBytes"])

    def test_11_session_auth_status_and_incremental_render(self):
        """Verify sessionStorage-scoped auth, restricted backend popup, honest status badges, and incremental rendering."""
        with open("frontend/js/app.js", "r", encoding="utf-8") as f:
            app_js = f.read()
        with open("frontend/js/config.js", "r", encoding="utf-8") as f:
            cfg_js = f.read()
        with open("frontend/index.html", "r", encoding="utf-8") as f:
            html = f.read()

        # Session auth must use sessionStorage, not localStorage
        self.assertIn('sessionStorage.getItem("auth_token")', app_js)
        self.assertNotIn('localStorage.setItem("auth_token"', app_js)
        self.assertNotIn('localStorage.setItem("current_user"', app_js)
        self.assertNotIn('localStorage.setItem("agnisanket_current_page"', app_js)
        self.assertIn("updateSystemHealthBadges", app_js)
        self.assertIn("_activeHotspotRenderToken", app_js)
        self.assertIn("createDocumentFragment", app_js)

        # Config popup must be restricted and removed from #data-source-badge
        self.assertNotIn('onclick="openBackendConfigModal()"', html)
        self.assertIn("isAuthorizedDebug", cfg_js)

        # Misleading static badges/counters removed from index.html
        self.assertNotIn("100% HEALTH", html)
        self.assertNotIn("100% Operational", html)
        self.assertNotIn("608 Clusters", html)
        self.assertNotIn("Trained (Active)", html)
        self.assertNotIn("94.8%", html)


if __name__ == "__main__":
    unittest.main()
