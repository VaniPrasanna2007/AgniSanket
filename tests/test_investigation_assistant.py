import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

# Isolate test database before importing application modules
_TMP_DIR = tempfile.mkdtemp(prefix="agnisanket_inv_test_")
_TMP_DB = os.path.join(_TMP_DIR, "investigation_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["DB_URL"] = f"sqlite:///{_TMP_DB}"
os.environ.pop("NEON_DATABASE_URL", None)

sys.path.insert(0, os.getcwd())

from fastapi.testclient import TestClient  # noqa: E402
from api.auth_utils import hash_password, seed_default_users  # noqa: E402
from api.main import app, invalidate_api_caches  # noqa: E402
from db.database import SessionLocal, init_db  # noqa: E402
from db.models import HotspotCluster, IndustrialFacility, RawHotspot, User  # noqa: E402
from features.risk_engine import calculate_evidence_risk_score  # noqa: E402


class TestInvestigationAssistant(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.db = SessionLocal()
        seed_default_users(cls.db)

        # Inactive user for 403 check
        inactive = User(
            username="inactive_analyst",
            password_hash=hash_password("Inactive123!"),
            role="ANALYST",
            email="inactive@example.com",
            is_active=0,
            status="INACTIVE",
        )
        cls.db.add(inactive)

        # Cached OSM facility near cluster 1 & cluster 2
        fac = IndustrialFacility(
            name="Korba Thermal Power Station",
            facility_type="power_plant",
            latitude=22.3850,
            longitude=82.6850,
            osm_id="way/123456",
        )
        cls.db.add(fac)

        now = datetime.utcnow()
        t1 = now - timedelta(hours=36)
        t2 = now - timedelta(hours=18)
        t3 = now - timedelta(hours=4)

        # 1. Valid multi-observation cluster near industrial facility (risk_score > 70.0)
        risk_high = calculate_evidence_risk_score(
            max_frp=75.0,
            persistence_days=3,
            detection_count=3,
            dist_to_nearest_industry_km=1.2,
            satellite_status="AVAILABLE",
            temporal_match_quality="STRONG",
            thermal_anomaly_c=12.0,
            cloud_percentage=10.0,
            satellite_data_available=1,
        )
        c_multi = HotspotCluster(
            cluster_key="c_inv_test_multi",
            centroid_lat=22.3950,
            centroid_lon=82.6900,
            avg_frp=48.3,
            max_frp=75.0,
            avg_brightness=332.5,
            max_brightness=348.2,
            avg_confidence=86.0,
            frp_trend=32.0,
            detection_count=3,
            first_detected=t1,
            last_detected=t3,
            persistence_days=3,
            recurrence_freq=1.0,
            dist_to_nearest_industry_km=1.2,
            nearest_industry_name="Korba Thermal Power Station",
            satellite_name="Landsat-8 / Sentinel-2",
            landsat_scene_id="LC08_L2SP_142045_TEST",
            sentinel2_scene_id="S2A_MSIL2A_TEST",
            satellite_status="AVAILABLE",
            cloud_percentage=10.0,
            valid_pixel_percentage=90.0,
            hotspot_max_temp_c=46.5,
            surrounding_median_temp_c=34.5,
            thermal_anomaly_c=12.0,
            ndvi_median=0.18,
            time_difference_hours=2.5,
            temporal_match_quality="STRONG",
            observation_datetime=t3,
            satellite_data_available=1,
            thermal_data_available=1,
            optical_data_available=1,
            satellite_evidence_strength="STRONG SATELLITE EVIDENCE",
            fire_evidence_status="EVIDENCE_AVAILABLE",
            predicted_class="Possible Industrial Thermal Event",
            risk_score=risk_high["risk_score"],
            evidence_json={"risk_breakdown": risk_high["evidence"]},
            government_status="UNACKNOWLEDGED",
        )

        # 2. Boundary cluster with risk_score == 69.9 (below 70.0)
        c_below_70 = HotspotCluster(
            cluster_key="c_inv_test_69_9",
            centroid_lat=22.4200,
            centroid_lon=82.7200,
            avg_frp=38.0,
            max_frp=50.0,
            detection_count=2,
            first_detected=t2,
            last_detected=t3,
            persistence_days=2,
            dist_to_nearest_industry_km=5.3,
            nearest_industry_name="Korba Thermal Power Station",
            satellite_status="AVAILABLE",
            risk_score=69.9,
            predicted_class="Possible Industrial Thermal Event",
        )

        # 3. Boundary cluster with risk_score == 70.0 (MUST NOT be high risk)
        c_exact_70 = HotspotCluster(
            cluster_key="c_inv_test_70_0",
            centroid_lat=22.4500,
            centroid_lon=82.7500,
            avg_frp=40.0,
            max_frp=52.0,
            detection_count=3,
            first_detected=t2,
            last_detected=t3,
            persistence_days=2,
            dist_to_nearest_industry_km=8.1,
            nearest_industry_name="Korba Thermal Power Station",
            satellite_status="AVAILABLE",
            risk_score=70.0,
            predicted_class="Possible Industrial Thermal Event",
        )

        # 4. Boundary cluster with risk_score == 70.1 (MUST be high risk)
        c_above_70 = HotspotCluster(
            cluster_key="c_inv_test_70_1",
            centroid_lat=23.1000,
            centroid_lon=81.1000,
            avg_frp=45.0,
            max_frp=60.0,
            detection_count=4,
            first_detected=t2,
            last_detected=t3,
            persistence_days=3,
            satellite_status="AVAILABLE",
            risk_score=70.1,
            predicted_class="Possible Vegetation/Agricultural Fire",
        )

        # 5. Incomplete satellite fields + no nearby facility + high raw FRP with risk <= 70
        c_incomplete = HotspotCluster(
            cluster_key="c_inv_test_incomplete",
            centroid_lat=5.0000,
            centroid_lon=65.0000,
            avg_frp=88.0,
            max_frp=95.0,
            avg_brightness=None,
            max_brightness=None,
            avg_confidence=None,
            detection_count=1,
            first_detected=None,
            last_detected=t3,
            persistence_days=1,
            dist_to_nearest_industry_km=None,
            nearest_industry_name="NO_NEARBY_INDUSTRIAL_FEATURE",
            satellite_status="UNAVAILABLE",
            thermal_unavailable_reason="Cloud cover exceeded 70% threshold",
            optical_unavailable_reason="No coincident Sentinel-2 scene",
            temporal_match_quality="INVALID",
            satellite_data_available=0,
            thermal_data_available=0,
            optical_data_available=0,
            risk_score=52.0,
            predicted_class="Insufficient Evidence",
        )

        # 6. Synthetic cluster (reuse existing test_high_risk_key from baseline or create if absent)
        c_synth = cls.db.query(HotspotCluster).filter(HotspotCluster.cluster_key == "test_high_risk_key").first()
        clusters_to_add = [c_multi, c_below_70, c_exact_70, c_above_70, c_incomplete]
        if c_synth is None:
            c_synth = HotspotCluster(
                cluster_key="test_high_risk_key",
                centroid_lat=20.0,
                centroid_lon=78.0,
                avg_frp=99.0,
                max_frp=99.0,
                detection_count=5,
                risk_score=95.0,
            )
            clusters_to_add.append(c_synth)

        cls.db.add_all(clusters_to_add)
        cls.db.flush()

        cls.db.add_all([
            RawHotspot(
                latitude=22.3940, longitude=82.6890, brightness=320.1, frp=30.0, confidence=80.0,
                acquisition_date=t1, satellite="VIIRS_SNPP", cluster_id=c_multi.id, risk_score=48.0, risk_level="MEDIUM",
            ),
            RawHotspot(
                latitude=22.3955, longitude=82.6905, brightness=335.0, frp=40.0, confidence=88.0,
                acquisition_date=t2, satellite="VIIRS_NOAA20", cluster_id=c_multi.id, risk_score=58.0, risk_level="MEDIUM",
            ),
            RawHotspot(
                latitude=22.3960, longitude=82.6910, brightness=348.2, frp=75.0, confidence=90.0,
                acquisition_date=t3, satellite="MODIS", cluster_id=c_multi.id, risk_score=76.0, risk_level="HIGH",
            ),
        ])
        cls.db.commit()

        cls.c_multi_id = c_multi.id
        cls.c_below_70_id = c_below_70.id
        cls.c_exact_70_id = c_exact_70.id
        cls.c_above_70_id = c_above_70.id
        cls.c_incomplete_id = c_incomplete.id
        cls.c_synth_id = c_synth.id

        invalidate_api_caches()
        cls.client = TestClient(app)
        cls.analyst_tok = cls._login("analyst1", "Analyst123!", "ANALYST")
        cls.gov_tok = cls._login("gov1", "GovAuth123!", "GOVERNMENT_AUTHORITY")
        cls.admin_tok = cls._login("admin", "AdminPassword123!", "ADMIN")

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    @classmethod
    def _login(cls, username, password, role):
        res = cls.client.post("/api/auth/login", json={"username": username, "password": password, "role": role})
        assert res.status_code == 200, res.text
        return res.json()["access_token"]

    def _get_inv(self, cluster_id, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.get(f"/api/hotspots/{cluster_id}/investigation", headers=headers)

    def test_01_and_02_valid_multi_observation_cluster_and_evidence_separation(self):
        res = self._get_inv(self.c_multi_id, self.analyst_tok)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()

        ev = body["satellite_evidence"]
        self.assertEqual(ev["data_source"], "NASA FIRMS")
        self.assertIn("not surface temperature", ev["measurement_notes"])

        cs = ev["cluster_summary"]
        self.assertEqual(cs["cluster_id"], self.c_multi_id)
        self.assertEqual(cs["detection_count"], 3)
        self.assertEqual(cs["linked_raw_detections_count"], 3)
        self.assertEqual(cs["max_frp_mw"], 75.0)
        self.assertGreater(cs["observation_period_hours"], 30.0)
        self.assertTrue(cs["last_detected_utc"].endswith("Z"))
        self.assertEqual(set(cs["satellites_observed"]), {"MODIS", "VIIRS_NOAA20", "VIIRS_SNPP"})

        dets = ev["individual_detections"]
        self.assertEqual(len(dets), 3)
        self.assertEqual(dets[0]["satellite"], "MODIS")
        self.assertEqual(dets[0]["frp_mw"], 75.0)
        self.assertEqual(dets[-1]["frp_mw"], 30.0)

        self.assertGreater(len(body["recommendations"]), 0)
        self.assertIn("not been independently confirmed as an industrial fire", body["investigation_summary"])
        self.assertIn("Korba Thermal Power Station", body["investigation_summary"])

    def test_03_and_05_incomplete_satellite_fields_and_no_nearby_facility(self):
        res = self._get_inv(self.c_incomplete_id, self.analyst_tok)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()

        ev = body["satellite_evidence"]
        cs = ev["cluster_summary"]
        self.assertIsNone(cs["avg_brightness_k"])
        self.assertIsNone(cs["max_brightness_k"])
        self.assertIsNone(cs["avg_confidence_pct"])
        self.assertIsNone(cs["observation_period_hours"])
        self.assertEqual(ev["individual_detections"], [])
        self.assertIn("brightness_k", ev["missing_fields"])
        self.assertIn("individual_detections", ev["missing_fields"])

        prox = body["industrial_proximity"]
        self.assertFalse(prox["facility_found"])
        self.assertIsNone(prox["facility_name"])
        self.assertIsNone(prox["distance_km"])
        self.assertIn("No matching industrial facility", prox["geographic_relationship"])

        # High FRP (95 MW) alone with risk_score=52.0 must NEVER be high risk
        risk = body["risk_explanation"]
        self.assertFalse(risk["is_high_risk"])
        self.assertEqual(risk["risk_tier"], "MEDIUM")
        self.assertFalse(risk["exact_contributions_available"])
        self.assertIsNotNone(risk["limitation_note"])

    def test_04_cluster_near_industrial_facility(self):
        res = self._get_inv(self.c_multi_id, self.analyst_tok)
        self.assertEqual(res.status_code, 200)
        prox = res.json()["industrial_proximity"]
        self.assertTrue(prox["facility_found"])
        self.assertEqual(prox["facility_name"], "Korba Thermal Power Station")
        self.assertEqual(prox["facility_type"], "power_plant")
        self.assertEqual(prox["osm_id"], "way/123456")
        self.assertEqual(prox["distance_km"], 1.2)
        self.assertIsNotNone(prox["bearing_deg"])
        self.assertIsNotNone(prox["cardinal_direction"])
        self.assertIn("OpenStreetMap", prox["source"])
        self.assertIn("does not establish", prox["causation_disclaimer"])

    def test_06_07_08_risk_score_thresholds_below_equal_above_70(self):
        r_below = self._get_inv(self.c_below_70_id, self.analyst_tok).json()["risk_explanation"]
        self.assertEqual(r_below["risk_score"], 69.9)
        self.assertEqual(r_below["risk_tier"], "MEDIUM")
        self.assertFalse(r_below["is_high_risk"])

        r_exact = self._get_inv(self.c_exact_70_id, self.analyst_tok).json()["risk_explanation"]
        self.assertEqual(r_exact["risk_score"], 70.0)
        self.assertEqual(r_exact["risk_tier"], "MEDIUM")
        self.assertFalse(r_exact["is_high_risk"])

        r_above = self._get_inv(self.c_above_70_id, self.analyst_tok).json()["risk_explanation"]
        self.assertEqual(r_above["risk_score"], 70.1)
        self.assertEqual(r_above["risk_tier"], "HIGH")
        self.assertTrue(r_above["is_high_risk"])

        # Exact 5-factor breakdown check on c_multi
        r_multi = self._get_inv(self.c_multi_id, self.analyst_tok).json()["risk_explanation"]
        self.assertTrue(r_multi["exact_contributions_available"])
        self.assertIsNone(r_multi["limitation_note"])
        self.assertEqual(len(r_multi["factors"]), 5)
        self.assertEqual(sum(f["max_points"] for f in r_multi["factors"]), 100.0)

    def test_09_invalid_and_excluded_cluster_ids_return_404(self):
        self.assertEqual(self._get_inv(999999, self.analyst_tok).status_code, 404)
        self.assertEqual(self._get_inv(self.c_synth_id, self.analyst_tok).status_code, 404)

    def test_10_authentication_and_rbac_enforcement(self):
        # Missing token -> 401
        self.assertEqual(self._get_inv(self.c_multi_id, None).status_code, 401)
        # Invalid token -> 401
        self.assertEqual(self._get_inv(self.c_multi_id, "invalid.jwt.token").status_code, 401)
        # Inactive user -> 403
        from api.auth_utils import create_access_token
        inactive_tok = create_access_token({"sub": "inactive_analyst", "role": "ANALYST"})
        self.assertEqual(self._get_inv(self.c_multi_id, inactive_tok).status_code, 403)
        # Allowed roles -> 200
        self.assertEqual(self._get_inv(self.c_multi_id, self.analyst_tok).status_code, 200)
        self.assertEqual(self._get_inv(self.c_multi_id, self.gov_tok).status_code, 200)
        self.assertEqual(self._get_inv(self.c_multi_id, self.admin_tok).status_code, 200)

    def test_11_12_13_14_frontend_panel_dedup_error_mobile_and_nonblocking(self):
        # 1. JS syntax validation
        subprocess.run(["node", "--check", "frontend/js/app.js"], check=True)

        with open("frontend/index.html", "r", encoding="utf-8") as f:
            html = f.read()
        with open("frontend/css/styles.css", "r", encoding="utf-8") as f:
            css = f.read()
        with open("frontend/js/app.js", "r", encoding="utf-8") as f:
            app_js = f.read()

        # Verify Investigate Anomaly button & panel exist, and panel has no blocking backdrop
        self.assertIn('id="btn-drawer-investigate"', html)
        self.assertIn('id="incident-investigation-panel"', html)
        self.assertNotIn("inv-assistant-backdrop", html)

        # Verify mobile responsiveness rule for investigation panel
        self.assertIn(".inv-assistant-panel", css)
        self.assertRegex(css, r"@media\s*\(max-width:\s*768px\)\s*\{[^}]*\.inv-assistant-panel")

        # Functional Node.js test for openInvestigationPanel, closeInvestigationPanel,
        # backend timeout/failure handling, duplicate-request guard, and repeated open/close
        start = app_js.index("// --- INDUSTRIAL INCIDENT INVESTIGATION ASSISTANT CONTROLLER ---")
        end = app_js.index("// --- INVESTIGATION, SATELLITE EVIDENCE & 3D VIEWER EVENT LISTENERS ---")
        inv_block = app_js[start:end]

        node_script = f"""
        const elements = {{}};
        function mkEl(id) {{
            const classes = new Set(["hidden"]);
            return {{
                id,
                style: {{}},
                attributes: {{}},
                textContent: "",
                innerHTML: "",
                classList: {{
                    add: (c) => classes.add(c),
                    remove: (c) => classes.delete(c),
                    contains: (c) => classes.has(c),
                }},
                setAttribute: function(k, v) {{ this.attributes[k] = String(v); }},
                getAttribute: function(k) {{ return this.attributes[k] ?? null; }},
            }};
        }}
        [
            "incident-investigation-panel", "inv-loading-state", "inv-error-state",
            "inv-error-msg", "inv-panel-title", "inv-panel-subtitle", "inv-panel-risk-badge",
            "inv-sat-evidence-content", "inv-risk-explanation-content", "inv-risk-method-badge",
            "inv-proximity-content", "inv-recommendations-content", "inv-summary-content"
        ].forEach(id => elements[id] = mkEl(id));

        const document = {{ getElementById: (id) => elements[id] || null }};
        const window = {{ selectedClusterId: 101 }};
        let selectedClusterId = 101;
        const API_BASE = "http://localhost:8000";
        function escapeHtml(s) {{ return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}
        function getAuthHeaders() {{ return {{ Authorization: "Bearer test" }}; }}
        function normalizeClusterObject(c) {{ return c; }}
        function resolveCluster(id) {{ return id == 101 ? {{ id: 101, display_id: 1 }} : null; }}

        let fetchMode = "ok";
        let fetchCount = 0;
        async function fetch(url, opts) {{
            fetchCount++;
            if (fetchMode === "abort") {{
                const e = new Error("Aborted");
                e.name = "AbortError";
                throw e;
            }}
            if (fetchMode === "500") {{
                return {{ ok: false, status: 500, headers: {{ get: () => "application/json" }} }};
            }}
            return {{
                ok: true,
                status: 200,
                headers: {{ get: () => "application/json" }},
                json: async () => ({{
                    cluster_id: 101, display_id: 1, government_status: "UNACKNOWLEDGED",
                    satellite_evidence: {{
                        data_source: "NASA FIRMS", measurement_notes: "FRP in MW",
                        cluster_summary: {{ cluster_id: 101, display_id: 1, centroid_lat: 22.39, centroid_lon: 82.69, detection_count: 2, persistence_days: 1, max_frp_mw: 40, avg_frp_mw: 30, satellites_observed: ["VIIRS_SNPP"] }},
                        secondary_satellite_verification: {{ satellite_status: "UNAVAILABLE", satellite_evidence_strength: "INSUFFICIENT SATELLITE DATA" }},
                        individual_detections: [], missing_fields: []
                    }},
                    risk_explanation: {{ risk_score: 70.0, risk_tier: "MEDIUM", is_high_risk: false, threshold_rule: "Strict > 70.0", exact_contributions_available: true, factors: [] }},
                    industrial_proximity: {{ facility_found: false, geographic_relationship: "No matching facility", source: "OpenStreetMap", causation_disclaimer: "No causation" }},
                    recommendations: [],
                    investigation_summary: "Dynamic summary."
                }})
            }};
        }}

        {inv_block}

        (async () => {{
            // Case A: Backend 500 error shows error banner
            fetchMode = "500";
            await openInvestigationPanel(101);
            if (elements["inv-error-state"].style.display !== "flex") throw new Error("Expected error banner on 500");

            // Case B: Timeout / AbortError shows error banner
            fetchMode = "abort";
            await openInvestigationPanel(101, true);
            if (!elements["inv-error-msg"].textContent.includes("timed out")) throw new Error("Expected timeout message");

            // Case C: Valid load + repeated open/close uses cache and preserves selectedClusterId
            fetchMode = "ok";
            fetchCount = 0;
            await openInvestigationPanel(101, true);
            if (fetchCount !== 1) throw new Error("Expected 1 fetch on initial load");
            if (elements["incident-investigation-panel"].classList.contains("hidden")) throw new Error("Panel should be visible");
            closeInvestigationPanel(false);
            if (!elements["incident-investigation-panel"].classList.contains("hidden")) throw new Error("Panel should be hidden");
            if (selectedClusterId !== 101) throw new Error("Closing panel must preserve selectedClusterId");
            await new Promise(r => setTimeout(r, 260));
            await openInvestigationPanel(101, false);
            if (fetchCount !== 1) throw new Error("Reopening cached cluster should not trigger duplicate API request");
            console.log("NODE_HARNESS_OK");
        }})().catch(err => {{ console.error(err); process.exit(1); }});
        """
        out = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
        self.assertIn("NODE_HARNESS_OK", out.stdout)


if __name__ == "__main__":
    unittest.main()
