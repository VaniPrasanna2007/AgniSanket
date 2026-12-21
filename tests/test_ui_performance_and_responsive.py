import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

# Isolate test database before importing application modules
_TMP_DIR = tempfile.mkdtemp(prefix="agnisanket_ui_perf_test_")
_TMP_DB = os.path.join(_TMP_DIR, "ui_perf_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["DB_URL"] = f"sqlite:///{_TMP_DB}"
os.environ.pop("NEON_DATABASE_URL", None)

sys.path.insert(0, os.getcwd())

from fastapi.testclient import TestClient  # noqa: E402
from api.auth_utils import seed_default_users  # noqa: E402
from api.main import app, invalidate_api_caches  # noqa: E402
from db.database import SessionLocal, init_db  # noqa: E402
from db.models import HotspotCluster  # noqa: E402


class TestUiPerformanceAndResponsive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.db = SessionLocal()
        seed_default_users(cls.db)
        now = datetime.utcnow()
        c = HotspotCluster(
            cluster_key="gov_pag_test_1",
            centroid_lat=21.15,
            centroid_lon=79.09,
            avg_frp=42.0,
            max_frp=55.0,
            detection_count=3,
            first_detected=now - timedelta(hours=4),
            last_detected=now - timedelta(hours=1),
            risk_score=64.0,
            nearest_industry_name="Nagpur Industrial Sector",
            dist_to_nearest_industry_km=1.8,
            predicted_class="Possible Industrial Thermal Event",
        )
        cls.db.add(c)
        cls.db.commit()
        cls.cluster_id = c.id
        invalidate_api_caches()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_01_gov_pagination_filtering_sorting_and_select_bounds(self):
        with open("frontend/js/app.js", "r", encoding="utf-8") as fh:
            app_js = fh.read()

        # Extract Gov table rendering + pagination helpers from app.js
        state_slice_start = app_js.index("const GOV_INCIDENTS_PAGE_SIZE = 50;")
        state_slice_end = app_js.index("const API_BASE =")
        gov_fn_start = app_js.index("function _getGovPriorityClass(priority)")
        gov_fn_end = app_js.index("function renderGovIncidentInvestigation(clusterId)")
        import re as _re
        combined_slice = (
            _re.sub(r"\b(?:let|const)\s+", "var ", app_js[state_slice_start:state_slice_end])
            + "\n"
            + app_js[gov_fn_start:gov_fn_end]
        )

        node_script = r"""
const assert = require("assert");
const vm = require("vm");

function makeContainer(id) {
    return {
        id,
        innerHTML: "",
        innerText: "",
        style: {},
        querySelectorAll: () => [],
    };
}

function makePaginationContainer(id) {
    const el = {
        id,
        innerHTML: "",
        style: {},
        _buttons: [],
        querySelectorAll: () => el._buttons,
    };
    return el;
}

const els = {
    "gov-incidents-tbody": makeContainer("gov-incidents-tbody"),
    "gov-incidents-count-badge": makeContainer("gov-incidents-count-badge"),
    "gov-incidents-pagination": makePaginationContainer("gov-incidents-pagination"),
    "gov-live-table-tbody": makeContainer("gov-live-table-tbody"),
    "gov-live-count-badge": makeContainer("gov-live-count-badge"),
    "gov-live-pagination": makePaginationContainer("gov-live-pagination"),
    "gov-inv-cluster-select": makeContainer("gov-inv-cluster-select"),
    "gov-dispatch-incident-select": makeContainer("gov-dispatch-incident-select"),
};

const ctx = {
    Math,
    Number,
    String,
    Array,
    JSON,
    console,
    window: {},
    document: {
        getElementById: (id) => els[id] || null,
    },
    selectedGovIncidentId: null,
    loadGovernmentDashboard: async () => {},
};
vm.createContext(ctx);
vm.runInContext(GOV_SLICE, ctx);

// Build 6,096 records already sorted by descending risk_score
const records = [];
for (let k = 1; k <= 6096; k++) {
    records.push({
        id: k,
        display_id: k,
        centroid_lat: 21.0 + (k % 50) * 0.01,
        centroid_lon: 79.0 + (k % 50) * 0.01,
        max_frp: 30 + (k % 40),
        risk_score: Number((70 - k * 0.01).toFixed(2)),
        priority: k <= 120 ? "HIGH" : "MEDIUM",
        government_status: k === 1500 ? "DISPATCHED" : "UNACKNOWLEDGED",
        nearest_industry_name: `Facility ${k}`,
        predicted_class: "Thermal Event",
    });
}
ctx.govIncidents = records;

// 1. Default page renders strictly 50 rows (not 6,096) in priority order
ctx.renderGovIncidentsTable();
const rowMatches1 = els["gov-incidents-tbody"].innerHTML.match(/class="gov-incident-row /g) || [];
assert.strictEqual(rowMatches1.length, 50);
assert.ok(els["gov-incidents-tbody"].innerHTML.includes("#1<"));
assert.ok(els["gov-incidents-tbody"].innerHTML.includes("#50<"));
assert.ok(!els["gov-incidents-tbody"].innerHTML.includes("#51<"));
assert.strictEqual(els["gov-incidents-count-badge"].innerText, "Showing 1-50 of 6096 (6096 total)");
assert.ok(els["gov-incidents-pagination"].innerHTML.includes("Page 1 of 122"));

// 2. Next page renders 51-100 while preserving order
ctx.govMainPage = 2;
ctx.renderGovIncidentsTable();
const rowMatches2 = els["gov-incidents-tbody"].innerHTML.match(/class="gov-incident-row /g) || [];
assert.strictEqual(rowMatches2.length, 50);
assert.ok(els["gov-incidents-tbody"].innerHTML.includes("#51<"));
assert.ok(els["gov-incidents-tbody"].innerHTML.includes("#100<"));

// 3. Filter works across entire 6,096 dataset even when matching record is #1500
ctx.currentGovFilter = "DISPATCHED";
ctx.govMainPage = 1;
ctx.renderGovIncidentsTable();
const rowMatchesDisp = els["gov-incidents-tbody"].innerHTML.match(/class="gov-incident-row /g) || [];
assert.strictEqual(rowMatchesDisp.length, 1);
assert.ok(els["gov-incidents-tbody"].innerHTML.includes("#1500<"));

// 4. Search works cleanly and Live table also paginates to 50 rows
ctx.currentGovFilter = "ALL";
ctx.govSearchQuery = "";
ctx.govLivePage = 1;
ctx.renderGovLiveIncidentsTable();
const liveMatches = els["gov-live-table-tbody"].innerHTML.match(/<tr>/g) || [];
assert.strictEqual(liveMatches.length, 50);
assert.strictEqual(els["gov-live-count-badge"].innerText, "Showing 1-50 of 6096 (6096 total)");

// 5. Select dropdown capped at 250 + always includes selected item outside top 250
ctx._populateGovIncidentSelect(els["gov-inv-cluster-select"], records, 1500, true);
const optMatches = els["gov-inv-cluster-select"].innerHTML.match(/<option /g) || [];
assert.strictEqual(optMatches.length, 251);
assert.ok(els["gov-inv-cluster-select"].innerHTML.includes('value="1500" selected'));

console.log("GOV_PAGINATION_HARNESS_OK");
"""
        combined = f"const GOV_SLICE = {json.dumps(combined_slice)};\n" + node_script
        proc = subprocess.run(["node", "-"], input=combined, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"Gov pagination harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("GOV_PAGINATION_HARNESS_OK", proc.stdout)

    def test_02_gov_status_workflow_preserved_on_backend(self):
        gov_tok = self.client.post("/api/auth/demo-login", json={"role": "GOVERNMENT_AUTHORITY"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {gov_tok}"}

        res = self.client.post(
            f"/api/government/incidents/{self.cluster_id}/status",
            json={"status": "ACKNOWLEDGED", "notes": "Verified sector containment"},
            headers=headers,
        )
        self.assertEqual(res.status_code, 200)
        list_res = self.client.get("/api/government/incidents", headers=headers)
        self.assertEqual(list_res.status_code, 200)
        found = next((x for x in list_res.json() if x["id"] == self.cluster_id), None)
        self.assertIsNotNone(found)
        self.assertEqual(found["government_status"], "ACKNOWLEDGED")

    def test_03_leaflet_dense_optimization_and_responsive_header_css(self):
        with open("frontend/js/app.js", "r", encoding="utf-8") as fh:
            app_js = fh.read()
        with open("frontend/css/styles.css", "r", encoding="utf-8") as fh:
            styles_css = fh.read()
        with open("frontend/index.html", "r", encoding="utf-8") as fh:
            index_html = fh.read()

        # Leaflet dense protections present cleanly
        self.assertIn("disableClusteringAtZoom: 16", app_js)
        self.assertIn("function _scheduleVisibleRawHotspotDots()", app_js)
        self.assertIn("const MAX_RAW_DOTS = 250;", app_js)
        self.assertIn("function _createFacilityMarker(f)", app_js)
        self.assertIn("function _renderAdminVisibleRawDots(", app_js)
        # Ensure renderAdminMapMarkers does NOT do synchronous L.divIcon per raw dot inside filtered.forEach
        admin_fn_start = app_js.index("function renderAdminMapMarkers(")
        admin_fn_end = app_js.index("function renderAdminFacilityMarkers(")
        admin_slice = app_js[admin_fn_start:admin_fn_end]
        self.assertNotIn("raw-hotspot-marker-wrap", admin_slice)
        self.assertIn("addLayers", admin_slice)

        # Pagination hooks in index.html & responsive header/badge clearance/quick-action rules in styles.css
        self.assertIn('id="gov-incidents-pagination"', index_html)
        self.assertIn('id="gov-live-pagination"', index_html)
        self.assertIn("@media (max-width: 1520px)", styles_css)
        self.assertIn(".gov-pagination-bar", styles_css)
        self.assertIn(".btn-gov-quick-action.ack", styles_css)
        self.assertIn(".btn-gov-quick-action.dispatch", styles_css)
        self.assertIn(".btn-gov-quick-action.details", styles_css)
        self.assertIn("padding: 10px 16px 76px 16px;", styles_css)
        self.assertIn("#gov-view-live-incidents .gov-table-card", styles_css)
        self.assertIn("@media (max-width: 1120px)", styles_css)
        self.assertIn("function _syncInvestigationPanelPosition()", app_js)

    def test_04_gov_and_admin_explicit_id_collision_prevention(self):
        with open("frontend/js/app.js", "r", encoding="utf-8") as fh:
            app_js = fh.read()

        # Verify no single-pass mixed id/display_id matches remain in Gov/Admin views
        self.assertNotIn("x.id === clusterId || x.display_id === clusterId", app_js)
        self.assertNotIn("x.id == clusterId || x.cluster_id == clusterId || x.display_id == clusterId", app_js)

        import re as _re
        state_slice = _re.sub(
            r"\b(?:let|const)\s+",
            "var ",
            app_js[app_js.index("const GOV_INCIDENTS_PAGE_SIZE = 50;"):app_js.index("const API_BASE =")],
        )
        gov_slice = app_js[app_js.index("function findGovIncidentById(dbId)"):app_js.index("// 4. Dispatch Management Controller")]
        admin_helpers_slice = app_js[app_js.index("function findAdminIncidentById(dbId)"):app_js.index("function viewAdminIncidentDetailsFromDash(")]

        node_script = r"""
const assert = require("assert");
const vm = require("vm");

const els = {};
function getEl(id) {
    if (!els[id]) {
        els[id] = {
            id,
            innerText: "",
            innerHTML: "",
            value: "",
            style: {},
            className: "",
            classList: { add: () => {}, remove: () => {}, contains: () => false },
            querySelectorAll: () => [],
        };
    }
    return els[id];
}

const ctx = {
    Math,
    Number,
    String,
    Array,
    JSON,
    console,
    Date,
    window: {},
    document: {
        activeElement: null,
        getElementById: getEl,
        querySelectorAll: () => [],
    },
    adminIncidentsCache: [],
    allClusters: [],
    selectedGovIncidentId: null,
    selectedGovActionStatus: "ACKNOWLEDGED",
    govAuditHistory: [],
    loadGovernmentDashboard: async () => {},
    escapeHtml: (s) => String(s || ""),
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(STATE_SLICE + "\n" + GOV_SLICE + "\n" + ADMIN_SLICE, ctx);

// Shifted Neon IDs ordered by risk score: { id: 6002, display_id: 6001 } appears BEFORE { id: 6001, display_id: 6000 }!
const shiftedSet = [
    {
        id: 6002, display_id: 6001, centroid_lat: 16.7888, centroid_lon: 95.2646,
        max_frp: 13.1, risk_score: 7.7, priority: "LOW", government_status: "UNACKNOWLEDGED",
        nearest_industry_name: "Wrong Neighbor 6001", predicted_class: "Thermal",
    },
    {
        id: 302, display_id: 301, centroid_lat: 8.1616, centroid_lon: 81.3288,
        max_frp: 19.6, risk_score: 35.9, priority: "MEDIUM", government_status: "UNACKNOWLEDGED",
        nearest_industry_name: "Steel Welding Shop", predicted_class: "Industrial",
    },
    {
        id: 10, display_id: 10, centroid_lat: 21.0, centroid_lon: 79.0,
        max_frp: 20.0, risk_score: 22.0, priority: "LOW", government_status: "UNACKNOWLEDGED",
        nearest_industry_name: "Non-shifted Cluster 10", predicted_class: "Thermal",
    },
    {
        id: 6001, display_id: 6000, centroid_lat: 16.565, centroid_lon: 96.474,
        max_frp: 6.7, risk_score: 4.1, priority: "LOW", government_status: "UNACKNOWLEDGED",
        nearest_industry_name: "Target Incident 6000", predicted_class: "Thermal",
    },
    {
        id: 301, display_id: 300, centroid_lat: 8.017, centroid_lon: 80.609,
        max_frp: 9.5, risk_score: 31.2, priority: "MEDIUM", government_status: "UNACKNOWLEDGED",
        nearest_industry_name: "Moragahakanda Hydro Power Plant", predicted_class: "Industrial",
    },
];
ctx.govIncidents = shiftedSet;
ctx.adminIncidentsCache = shiftedSet;

// 1. Clicking Manage on #6000 calls openGovDrawer(6001) -> MUST open #6000 (DB ID 6001), NOT #6001 (DB ID 6002)
ctx.openGovDrawer(6001);
assert.strictEqual(ctx.selectedGovIncidentId, 6001);
assert.strictEqual(getEl("gov-drawer-incident-title").innerText, "Incident #6000");
assert.strictEqual(getEl("gov-drawer-db-id").innerText, 6001);
assert.ok(getEl("gov-drawer-location").innerText.includes("Target Incident 6000"));

// 2. Clicking Manage on #300 calls openGovDrawer(301) -> MUST open #300 (DB ID 301), NOT #301 (DB ID 302)
ctx.openGovDrawer(301);
assert.strictEqual(ctx.selectedGovIncidentId, 301);
assert.strictEqual(getEl("gov-drawer-incident-title").innerText, "Incident #300");
assert.strictEqual(getEl("gov-drawer-db-id").innerText, 301);
assert.ok(getEl("gov-drawer-location").innerText.includes("Moragahakanda Hydro Power Plant"));

// 3. Non-shifted record { id: 10, display_id: 10 } works cleanly
ctx.openGovDrawer(10);
assert.strictEqual(ctx.selectedGovIncidentId, 10);
assert.strictEqual(getEl("gov-drawer-incident-title").innerText, "Incident #10");

// 4. Investigation dossier lookup by DB ID 6001 opens #6000 (Database ID: #6001)
ctx.renderGovIncidentInvestigation(6001);
assert.strictEqual(getEl("gov-inv-id").innerText, "#6000 (Database ID: #6001)");

// 5. Explicit display_id lookup works independently when a display number is genuinely intended
assert.strictEqual(ctx.findGovIncidentByDisplayId(6000).id, 6001);
assert.strictEqual(ctx.findGovIncidentById(6001).display_id, 6000);
assert.strictEqual(ctx.findAdminIncidentById(6001).display_id, 6000);
assert.strictEqual(ctx.findAdminIncidentByDisplayId(6000).id, 6001);

console.log("SHIFTED_ID_COLLISION_HARNESS_OK");
"""
        combined = (
            f"const STATE_SLICE = {json.dumps(state_slice)};\n"
            f"const GOV_SLICE = {json.dumps(gov_slice)};\n"
            f"const ADMIN_SLICE = {json.dumps(admin_helpers_slice)};\n"
            + node_script
        )
        proc = subprocess.run(["node", "-"], input=combined, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"ID collision harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("SHIFTED_ID_COLLISION_HARNESS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
