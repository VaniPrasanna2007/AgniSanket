import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

# Isolate test database before importing application modules
_TMP_DIR = tempfile.mkdtemp(prefix="agnisanket_resilience_test_")
_TMP_DB = os.path.join(_TMP_DIR, "resilience_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["DB_URL"] = f"sqlite:///{_TMP_DB}"
os.environ.pop("NEON_DATABASE_URL", None)

sys.path.insert(0, os.getcwd())

from fastapi.testclient import TestClient  # noqa: E402
from api.auth_utils import seed_default_users  # noqa: E402
from api.main import app, invalidate_api_caches  # noqa: E402
from db.database import SessionLocal, init_db  # noqa: E402
from db.models import HotspotCluster  # noqa: E402


class TestProductionResilienceAndSorting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.db = SessionLocal()
        seed_default_users(cls.db)

        now = datetime.utcnow()
        # Deterministic priority clusters:
        # c_low_id (id smallest) has lower risk than c_66, c_70, c_70_1
        # c_tie_frp_hi vs c_tie_frp_lo test secondary FRP sort
        # c_tie_date_new vs c_tie_date_old test tertiary observation timestamp sort
        fixtures = [
            HotspotCluster(
                cluster_key="c_sort_low",
                centroid_lat=20.1, centroid_lon=78.1, avg_frp=10.0, max_frp=15.0,
                detection_count=1, first_detected=now - timedelta(hours=10), last_detected=now - timedelta(hours=10),
                risk_score=25.0, predicted_class="Uncertain",
            ),
            HotspotCluster(
                cluster_key="c_sort_66",
                centroid_lat=20.2, centroid_lon=78.2, avg_frp=90.0, max_frp=127.3,
                detection_count=2, first_detected=now - timedelta(hours=8), last_detected=now - timedelta(hours=8),
                risk_score=66.1, nearest_industry_name="NO_NEARBY_INDUSTRIAL_FEATURE",
                predicted_class="Possible Vegetation/Agricultural Fire",
            ),
            HotspotCluster(
                cluster_key="c_sort_70_0",
                centroid_lat=20.3, centroid_lon=78.3, avg_frp=40.0, max_frp=50.0,
                detection_count=3, first_detected=now - timedelta(hours=6), last_detected=now - timedelta(hours=6),
                risk_score=70.0, predicted_class="Possible Industrial Thermal Event",
            ),
            HotspotCluster(
                cluster_key="c_sort_70_1_frp_low",
                centroid_lat=20.4, centroid_lon=78.4, avg_frp=35.0, max_frp=45.0,
                detection_count=4, first_detected=now - timedelta(hours=2), last_detected=now - timedelta(hours=2),
                risk_score=70.1, predicted_class="Possible Industrial Thermal Event",
            ),
            HotspotCluster(
                cluster_key="c_sort_70_1_frp_hi",
                centroid_lat=20.5, centroid_lon=78.5, avg_frp=55.0, max_frp=82.0,
                detection_count=4, first_detected=now - timedelta(hours=5), last_detected=now - timedelta(hours=5),
                risk_score=70.1, predicted_class="Possible Industrial Thermal Event",
            ),
            HotspotCluster(
                cluster_key="c_sort_date_old",
                centroid_lat=20.6, centroid_lon=78.6, avg_frp=30.0, max_frp=40.0,
                detection_count=2, first_detected=now - timedelta(hours=20), last_detected=now - timedelta(hours=20),
                risk_score=55.0, predicted_class="Uncertain",
            ),
            HotspotCluster(
                cluster_key="c_sort_date_new",
                centroid_lat=20.7, centroid_lon=78.7, avg_frp=30.0, max_frp=40.0,
                detection_count=2, first_detected=now - timedelta(hours=1), last_detected=now - timedelta(hours=1),
                risk_score=55.0, predicted_class="Uncertain",
            ),
        ]
        cls.db.add_all(fixtures)
        cls.db.commit()
        cls.ids = {c.cluster_key: c.id for c in fixtures}
        invalidate_api_caches()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_01_backend_health_and_db_failure_distinction(self):
        # Healthy DB
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "online")
        self.assertTrue(body["database_connected"])

        # Simulate DB failure on /api/health and /api/stats
        invalidate_api_caches()
        with patch("api.main.SessionLocal") as mock_sl:
            mock_sess = mock_sl.return_value
            mock_sess.execute.side_effect = RuntimeError("DB connection refused")
            h_bad = self.client.get("/api/health")
            self.assertEqual(h_bad.status_code, 200)
            self.assertEqual(h_bad.json()["status"], "degraded")
            self.assertFalse(h_bad.json()["database_connected"])

        class BrokenDB:
            def query(self, *args, **kwargs):
                raise RuntimeError("Neon connection timeout")
            def close(self):
                pass

        from api.main import get_db
        app.dependency_overrides[get_db] = lambda: BrokenDB()
        try:
            invalidate_api_caches()
            s_bad = self.client.get("/api/stats")
            self.assertEqual(s_bad.status_code, 503)
            self.assertEqual(s_bad.json()["error_type"], "DATABASE_UNAVAILABLE")

            c_bad = self.client.get("/api/hotspots?risk_threshold=0.0")
            self.assertEqual(c_bad.status_code, 503)
            self.assertEqual(c_bad.json()["error_type"], "DATABASE_UNAVAILABLE")
        finally:
            app.dependency_overrides.clear()
            invalidate_api_caches()

    def test_02_backend_hotspots_priority_sorting_preserves_display_id(self):
        invalidate_api_caches()
        res = self.client.get("/api/hotspots?risk_threshold=0.0")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertGreater(len(data), 10)

        # Verify monotonic priority ordering across the ENTIRE returned list
        for i in range(len(data) - 1):
            a, b = data[i], data[i + 1]
            key_a = (
                -float(a["risk_score"] or 0.0),
                -float(a["max_frp"] or 0.0),
                -(datetime.fromisoformat(a["last_detected"]).timestamp() if a.get("last_detected") else 0.0),
                int(a["id"]),
            )
            key_b = (
                -float(b["risk_score"] or 0.0),
                -float(b["max_frp"] or 0.0),
                -(datetime.fromisoformat(b["last_detected"]).timestamp() if b.get("last_detected") else 0.0),
                int(b["id"]),
            )
            self.assertLessEqual(key_a, key_b, f"Priority sort violated at index {i}: {a['id']} vs {b['id']}")

        # Verify specific test ties:
        pos = {row["id"]: idx for idx, row in enumerate(data)}
        self.assertLess(pos[self.ids["c_sort_70_1_frp_hi"]], pos[self.ids["c_sort_70_1_frp_low"]])
        self.assertLess(pos[self.ids["c_sort_70_1_frp_low"]], pos[self.ids["c_sort_70_0"]])
        self.assertLess(pos[self.ids["c_sort_70_0"]], pos[self.ids["c_sort_66"]])
        self.assertLess(pos[self.ids["c_sort_date_new"]], pos[self.ids["c_sort_date_old"]])

        # Verify display_id remains anchored to id ascending (not reassigned by priority order)
        sorted_by_id = sorted(data, key=lambda r: r["id"])
        self.assertEqual([r["display_id"] for r in sorted_by_id], list(range(1, len(sorted_by_id) + 1)))

    def test_03_frontend_api_resilience_sorting_banner_and_virtualization(self):
        subprocess.run(["node", "--check", "frontend/js/app.js"], check=True)
        subprocess.run(["node", "--check", "frontend/js/config.js"], check=True)

        with open("frontend/index.html", "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("Ranked by risk score, peak FRP, latest observation &amp; ID", html)
        self.assertNotIn("Ranked by FRP intensity, NDVI & proximity", html)

        with open("frontend/js/app.js", "r", encoding="utf-8") as f:
            app_js = f.read()

        # Extract exact helpers from app.js to execute under Node.js
        def extract_block(start_marker, end_marker):
            s = app_js.index(start_marker)
            e = app_js.index(end_marker, s)
            return app_js[s:e]

        top_helpers = extract_block("// Strict High-Risk Detection:", "// Analyst Search & Filter State")
        banner_helpers = extract_block("let isLiveApiConnected = false;", "const _inFlightRequests = new Map();")
        fetch_helpers = extract_block("async function fetchWithFallback(", "const ROLE_CONFIGS = {")
        booming_helpers = extract_block("function renderBoomingModalContent(", "function handleBoomingPrimaryAction(")

        node_test = f"""
        const elements = {{}};
        function mkEl(id) {{
            const attrs = {{}};
            const classes = new Set();
            return {{
                id, style: {{}}, innerText: "", innerHTML: "", title: "",
                className: "",
                classList: {{ add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) }},
                setAttribute: (k, v) => {{ attrs[k] = String(v); }},
                getAttribute: (k) => attrs[k] ?? null,
                removeAttribute: (k) => {{ delete attrs[k]; }},
            }};
        }}
        [
            "data-source-badge", "data-source-dot", "data-source-label", "auto-sync-badge",
            "header-system-status-badge", "header-sys-dot", "header-sys-label",
            "dash-system-health-badge", "alerts-system-health-badge", "sat-pipeline-status-pill",
            "dash-svc-firms", "alerts-svc-firms", "dash-svc-db", "alerts-svc-db",
            "dash-svc-stac", "alerts-svc-stac", "dash-svc-ml", "alerts-svc-ml",
            "dash-svc-osm", "alerts-svc-osm",
            "booming-critical-banner", "booming-banner-text", "booming-scope-count",
            "emergency-booming-alert-overlay", "booming-alert-title", "booming-alert-badge",
            "booming-alert-role-hint", "booming-alert-headline", "booming-alert-summary",
            "booming-incident-id", "booming-incident-status", "booming-risk-score",
            "booming-frp", "booming-class", "booming-location", "booming-coords",
            "booming-action-guidance", "btn-booming-primary-action"
        ].forEach(id => elements[id] = mkEl(id));

        const document = {{ getElementById: (id) => elements[id] || null }};
        const window = {{}};
        const sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
        const _inFlightRequests = new Map();
        const API_BASE = "https://agnisanket-1.onrender.com";
        let currentUser = {{ role: "ANALYST", username: "analyst1" }};
        let activeBoomingIncident = null;
        let activeBoomingRole = null;
        let _statsHasLiveLoaded = false;
        let _hotspotsHasLiveLoaded = false;
        function escapeHtml(s) {{ return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}
        function setCachedApiData() {{}}
        function dismissBoomingAlertModal() {{ elements["emergency-booming-alert-overlay"].style.display = "none"; }}
        function playBoomingAlertSound() {{}}

        {top_helpers}
        {banner_helpers}
        {fetch_helpers}
        {booming_helpers}

        (async () => {{
            // 1. Numeric priority sorting checks (C-9, C-19, C-28, C-29 IDs vs risk/FRP/date)
            const list = [
                {{ id: 9, risk_score: 12.0, max_frp: 8.0, last_detected: "2026-12-20T01:00:00Z" }},
                {{ id: 19, risk_score: 70.0, max_frp: 40.0, last_detected: "2026-12-20T01:00:00Z" }},
                {{ id: 28, risk_score: 70.1, max_frp: 30.0, last_detected: "2026-12-20T01:00:00Z" }},
                {{ id: 29, risk_score: 70.1, max_frp: 90.0, last_detected: "2026-12-19T01:00:00Z" }},
                {{ id: 100, risk_score: 66.0, max_frp: 127.3, last_detected: "2026-12-20T05:00:00Z" }},
                {{ id: 5, risk_score: 66.0, max_frp: 127.3, last_detected: "2026-12-20T06:00:00Z" }},
            ];
            const sorted = [...list].sort(compareClustersByPriority);
            const ids = sorted.map(x => x.id);
            if (JSON.stringify(ids) !== JSON.stringify([29, 28, 19, 5, 100, 9])) {{
                throw new Error("Priority sorting mismatch: " + JSON.stringify(ids));
            }}

            // 2. False urgent banner checks: 66 and 70.0 must NEVER trigger; 70.1 MUST trigger; NO_NEARBY sanitized
            checkAndTriggerBoomingAlert([
                {{ id: 1113, display_id: 1113, risk_score: 66.1, max_frp: 127.3, nearest_industry_name: "NO_NEARBY_INDUSTRIAL_FEATURE" }},
                {{ id: 1114, display_id: 1114, risk_score: 70.0, max_frp: 99.0, nearest_industry_name: "Refinery" }}
            ], "ANALYST");
            if (elements["booming-critical-banner"].style.display !== "none") {{
                throw new Error("Banner must stay hidden for risk_score <= 70.0 even with high FRP");
            }}

            checkAndTriggerBoomingAlert([
                {{ id: 1115, display_id: 1115, risk_score: 70.1, max_frp: 50.0, nearest_industry_name: "NO_NEARBY_INDUSTRIAL_FEATURE" }}
            ], "ANALYST");
            if (elements["booming-critical-banner"].style.display !== "block") {{
                throw new Error("Banner must show for risk_score > 70.0");
            }}
            if (elements["booming-banner-text"].innerHTML.includes("NO_NEARBY_INDUSTRIAL_FEATURE")) {{
                throw new Error("Banner leaked internal enum NO_NEARBY_INDUSTRIAL_FEATURE");
            }}
            if (!elements["booming-banner-text"].innerHTML.includes("No Nearby Facility")) {{
                throw new Error("Banner did not sanitize facility display name");
            }}

            // 3. Fetch status checks: GET strips Content-Type, optional endpoint failure doesn't poison live status,
            // 401 doesn't retry or mark offline, 503 DB_UNAVAILABLE distinguishes DB failure, 429 retries cleanly
            let calls = [];
            let scenario = "live_then_optional_fail";
            global.fetch = async (url, opts = {{}}) => {{
                calls.push({{ url, headers: opts.headers || {{}} }});
                if (url.includes("/api/stats") && scenario === "live_then_optional_fail") {{
                    return {{ ok: true, status: 200, headers: {{ get: () => "application/json" }}, json: async () => ({{ total_clusters: 6096 }}) }};
                }}
                if (url.includes("/api/ml/overview")) {{
                    return {{ ok: false, status: 500, headers: {{ get: () => "application/json" }} }};
                }}
                if (url.includes("/api/stats") && scenario === "auth_401") {{
                    return {{ ok: false, status: 401, headers: {{ get: () => "application/json" }} }};
                }}
                if (url.includes("/api/stats") && scenario === "db_503") {{
                    return {{
                        ok: false, status: 503,
                        headers: {{ get: () => "application/json" }},
                        json: async () => ({{ error_type: "DATABASE_UNAVAILABLE", detail: "Neon down" }})
                    }};
                }}
                if (url.includes("/api/hotspots") && scenario === "cold_start_retry") {{
                    const attemptNum = calls.filter(c => c.url.includes("/api/hotspots")).length;
                    if (attemptNum === 1) {{
                        return {{ ok: false, status: 502, headers: {{ get: () => "text/html" }} }};
                    }}
                    return {{ ok: true, status: 200, headers: {{ get: () => "application/json" }}, json: async () => ([{{ id: 1, risk_score: 50 }}]) }};
                }}
                return {{ ok: false, status: 0, headers: {{ get: () => "" }} }};
            }};

            await fetchWithFallback("https://agnisanket-1.onrender.com/api/stats", null, {{ headers: {{ "Authorization": "Bearer abc", "Content-Type": "application/json" }} }});
            if (calls[0].headers["Content-Type"]) throw new Error("GET request must strip Content-Type to avoid OPTIONS preflight");
            _statsHasLiveLoaded = true;
            window._agniFreshness.dataFreshness = "LIVE";
            updateDataSourceBanner(true, "https://agnisanket-1.onrender.com/api/stats");

            // Optional endpoint fail must NOT flip isLiveApiConnected to false!
            await fetchWithFallback("https://agnisanket-1.onrender.com/api/ml/overview", null, {{ noRetry: true }});
            if (!isLiveApiConnected || elements["data-source-label"].innerText !== "Live Satellite Data") {{
                throw new Error("Optional endpoint failure poisoned live status: " + elements["data-source-label"].innerText);
            }}

            // 401 auth failure must NOT retry multiple times or claim Offline
            calls = [];
            scenario = "auth_401";
            _statsHasLiveLoaded = false;
            isLiveApiConnected = false;
            await fetchWithFallback("https://agnisanket-1.onrender.com/api/stats", null);
            if (calls.length !== 1) throw new Error("401 must not retry, got calls=" + calls.length);
            if (elements["data-source-label"].innerText !== "Authentication Required") {{
                throw new Error("Expected Authentication Required label, got " + elements["data-source-label"].innerText);
            }}

            // 503 DB_UNAVAILABLE must report DB Unavailable
            window._agniFreshness.authError = false;
            scenario = "db_503";
            await fetchWithFallback("https://agnisanket-1.onrender.com/api/stats", null, {{ noRetry: true }});
            if (elements["data-source-label"].innerText !== "API Connected (DB Unavailable)") {{
                throw new Error("Expected DB Unavailable label, got " + elements["data-source-label"].innerText);
            }}

            // Cold-start 502 recovers on retry
            window._agniFreshness.dbUnavailable = false;
            scenario = "cold_start_retry";
            calls = [];
            const hs = await fetchWithFallback("https://agnisanket-1.onrender.com/api/hotspots?risk_threshold=0.0", null);
            if (!Array.isArray(hs) || hs.length !== 1 || calls.length < 2) {{
                throw new Error("Cold-start retry failed");
            }}

            console.log("RESILIENCE_NODE_OK");
        }})().catch(err => {{ console.error(err); process.exit(1); }});
        """
        out = subprocess.run(["node", "-"], input=node_test, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, f"Node harness failed:\nSTDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}")
        self.assertIn("RESILIENCE_NODE_OK", out.stdout)


if __name__ == "__main__":
    unittest.main()
