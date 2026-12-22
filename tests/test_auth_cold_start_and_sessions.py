import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

# Isolate test database before importing application modules
_TMP_DIR = tempfile.mkdtemp(prefix="agnisanket_auth_coldstart_test_")
_TMP_DB = os.path.join(_TMP_DIR, "auth_coldstart_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["DB_URL"] = f"sqlite:///{_TMP_DB}"
os.environ.pop("NEON_DATABASE_URL", None)

sys.path.insert(0, os.getcwd())

from fastapi.testclient import TestClient  # noqa: E402
from api.auth_utils import create_access_token, seed_default_users  # noqa: E402
from api.main import app, invalidate_api_caches  # noqa: E402
from db.database import SessionLocal, init_db  # noqa: E402
from db.models import HotspotCluster, RawHotspot  # noqa: E402


class TestAuthColdStartAndSessions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.db = SessionLocal()
        seed_default_users(cls.db)

        now = datetime.utcnow()
        cluster = HotspotCluster(
            cluster_key="auth_test_cluster_1",
            centroid_lat=21.1458,
            centroid_lon=79.0882,
            avg_frp=48.5,
            max_frp=62.0,
            detection_count=2,
            first_detected=now - timedelta(hours=3),
            last_detected=now - timedelta(hours=1),
            risk_score=74.5,
            nearest_industry_name="Koradi Thermal Power Station",
            dist_to_nearest_industry_km=1.4,
            predicted_class="Possible Industrial Thermal Event",
        )
        cls.db.add(cluster)
        cls.db.flush()
        cls.db.add(
            RawHotspot(
                cluster_id=cluster.id,
                latitude=21.1458,
                longitude=79.0882,
                brightness=338.2,
                frp=62.0,
                confidence=90.0,
                satellite="VIIRS_SNPP_NRT",
                acquisition_date=now - timedelta(hours=1),
            )
        )
        cls.db.commit()
        cls.cluster_id = cluster.id
        invalidate_api_caches()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_01_demo_login_issues_valid_jwt_and_allows_investigation(self):
        for role in ("ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"):
            res = self.client.post("/api/auth/demo-login", json={"role": role})
            self.assertEqual(res.status_code, 200, f"demo-login failed for {role}: {res.text}")
            body = res.json()
            token = body["access_token"]
            self.assertFalse(token.startswith("demo-token-"))
            self.assertEqual(len(token.split(".")), 3)
            self.assertEqual(body["user"]["role"], role)

            me_res = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(me_res.status_code, 200)
            self.assertEqual(me_res.json()["role"], role)

            inv_res = self.client.get(
                f"/api/hotspots/{self.cluster_id}/investigation",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(inv_res.status_code, 200, f"investigation failed for {role}: {inv_res.text}")

    def test_02_expired_or_fake_demo_token_rejected_with_401(self):
        expired_token = create_access_token({"sub": "analyst1", "role": "ANALYST"}, expires_seconds=-600)
        for bad_token in ("demo-token-ANALYST-1700000000", expired_token, "not.a.jwt"):
            headers = {"Authorization": f"Bearer {bad_token}"}
            self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 401)
            self.assertEqual(
                self.client.get(f"/api/hotspots/{self.cluster_id}/investigation", headers=headers).status_code,
                401,
            )

    def test_03_invalid_credentials_and_role_permissions_enforced(self):
        bad_pwd = self.client.post(
            "/api/auth/login",
            json={"username": "analyst1", "password": "wrong-password-123", "role": "ANALYST"},
        )
        self.assertEqual(bad_pwd.status_code, 401)

        analyst_jwt = self.client.post("/api/auth/demo-login", json={"role": "ANALYST"}).json()["access_token"]
        gov_jwt = self.client.post("/api/auth/demo-login", json={"role": "GOVERNMENT_AUTHORITY"}).json()["access_token"]
        admin_jwt = self.client.post("/api/auth/demo-login", json={"role": "ADMIN"}).json()["access_token"]

        # Analyst cannot invoke Gov incident endpoints or Admin endpoints
        self.assertEqual(
            self.client.get(
                "/api/government/incidents",
                headers={"Authorization": f"Bearer {analyst_jwt}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {analyst_jwt}"}).status_code,
            403,
        )

        # Government can access /api/government/incidents, cannot access /api/admin/users
        self.assertEqual(
            self.client.get("/api/government/incidents", headers={"Authorization": f"Bearer {gov_jwt}"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {gov_jwt}"}).status_code,
            403,
        )
        # Admin can access /api/admin/users and /api/government/incidents
        self.assertEqual(
            self.client.get("/api/admin/users", headers={"Authorization": f"Bearer {admin_jwt}"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/government/incidents", headers={"Authorization": f"Bearer {admin_jwt}"}).status_code,
            200,
        )
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)

    def test_04_frontend_auth_cold_start_retry_no_demo_fallback_and_sessions(self):
        with open("frontend/js/app.js", "r", encoding="utf-8") as fh:
            app_js = fh.read()

        # No unsigned demo-token generator anywhere in source
        self.assertNotIn("demo-token-${", app_js)

        start_marker_1 = "function _clearAllSessionAuthStorage()"
        end_marker_1 = "function handleHashRouting()"
        start_marker_2 = "function openDemoAccessModal()"
        end_marker_2 = "// ==========================================================================\n// --- COMPREHENSIVE ADMIN MODULE SUITE"
        auth_slice = (
            app_js[app_js.index(start_marker_1):app_js.index(end_marker_1)]
            + "\n"
            + app_js[app_js.index(start_marker_2):app_js.index(end_marker_2)]
        )

        # Ensure every test token uses a real 3-segment JWT payload
        node_script = r"""
const assert = require("assert");
const vm = require("vm");

function makeJwt(sub, role, expOffsetSec = 3600) {
    const hdr = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
    const pay = Buffer.from(JSON.stringify({
        sub,
        role,
        exp: Math.floor(Date.now() / 1000) + expOffsetSec
    })).toString("base64url");
    return `${hdr}.${pay}.sig_${sub}_${role}`;
}

function makeStorage() {
    const store = new Map();
    return {
        getItem: (k) => (store.has(k) ? store.get(k) : null),
        setItem: (k, v) => store.set(k, String(v)),
        removeItem: (k) => store.delete(k),
        clear: () => store.clear(),
        size: () => store.size,
    };
}

function makeEl(id, extra = {}) {
    const classes = new Set(extra.classes || []);
    return Object.assign({
        id,
        value: "",
        disabled: false,
        innerText: "",
        innerHTML: "",
        style: {},
        className: "",
        classList: {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
        },
        _classes: classes,
    }, extra);
}

async function runHarness() {
    const sessionStorage = makeStorage();
    const localStorage = makeStorage();
    const elements = {
        "demo-auth-status": makeEl("demo-auth-status", { classes: ["hidden"] }),
        "demo-auth-status-icon": makeEl("demo-auth-status-icon"),
        "demo-auth-status-text": makeEl("demo-auth-status-text"),
        "login-error-alert": makeEl("login-error-alert", { classes: ["hidden"] }),
        "login-page": makeEl("login-page", { style: { display: "flex" } }),
        "app-container": makeEl("app-container", { style: { display: "none" } }),
        "login-username": makeEl("login-username"),
        "login-password": makeEl("login-password"),
        "login-role": makeEl("login-role", { value: "ANALYST" }),
        "demo-access-modal": makeEl("demo-access-modal", { classes: ["hidden"], style: {} }),
    };
    const demoButtons = [
        makeEl("btn-demo-analyst"),
        makeEl("btn-demo-gov"),
        makeEl("btn-demo-admin"),
    ];
    const recordedTimeouts = [];
    let fetchHandler = async () => { throw new Error("fetchHandler not set"); };
    const calls = [];
    const toasts = [];
    let authUiUpdates = 0;
    let dashboardRenders = [];

    const context = {
        console,
        JSON,
        Math,
        Date,
        URLSearchParams,
        Promise,
        Error,
        Event: function Event(name) { this.type = name; },
        atob: (s) => Buffer.from(s, "base64").toString("binary"),
        AbortController: class {
            constructor() {
                this.signal = { aborted: false, listeners: [] };
                this.signal.addEventListener = (fn) => this.signal.listeners.push(fn);
            }
            abort() {
                this.signal.aborted = true;
                this.signal.listeners.forEach(fn => fn());
            }
        },
        setTimeout: (fn, ms) => {
            recordedTimeouts.push(ms);
            // Only immediately execute small retry-backoff sleeps; hold abort timers unless triggered by test
            if (ms <= 5000) {
                const t = global.setTimeout(fn, 1);
                return t;
            }
            return { _fn: fn, _ms: ms, _cancelled: false };
        },
        clearTimeout: (id) => {
            if (id && typeof id === "object" && "_cancelled" in id) id._cancelled = true;
            else global.clearTimeout(id);
        },
        API_BASE: "https://agnisanket-1.onrender.com",
        authToken: null,
        currentUser: null,
        isCheckingAuth: false,
        pendingPostAuthHash: null,
        _hotspotsHasLiveLoaded: false,
        _statsHasLiveLoaded: false,
        allClusters: [],
        activeBoomingIncident: null,
        activeBoomingRole: null,
        sessionStorage,
        localStorage,
        window: {
            location: { hash: "#/login" },
            allClusters: [],
        },
        document: {
            getElementById: (id) => elements[id] || null,
            querySelectorAll: (sel) => (sel.includes("demo-access-card") ? demoButtons : []),
            querySelector: () => null,
        },
        fetch: async (url, opts = {}) => {
            calls.push({ url, opts });
            return await fetchHandler(url, opts, calls.length);
        },
        isValidPageForRole: (route, role) => {
            if (role === "ANALYST") return route.startsWith("#/dashboard") || route.startsWith("#/alerts");
            if (role === "GOVERNMENT_AUTHORITY") return route.startsWith("#/command-center");
            if (role === "ADMIN") return route.startsWith("#/admin");
            return false;
        },
        parseRouteHash: (h) => ({ mainRoute: (h || "").replace(/^#\//, "").split("?")[0] }),
        handleHashRouting: () => {},
        renderDashboardView: (h) => dashboardRenders.push(h),
        updateAuthUI: () => { authUiUpdates += 1; },
        updateLoginRoleView: () => {},
        clearUserScopedCaches: async () => {},
        closeInvestigationPanel: () => {},
        dismissBoomingAlertModal: () => {},
        dismissBoomingBanner: () => {},
        showToast: (msg, kind) => toasts.push({ msg, kind }),
    };
    context.window = Object.assign(context.window, {
        location: context.window.location,
        allClusters: context.allClusters,
    });

    vm.createContext(context);
    vm.runInContext(AUTH_SLICE, context);

    // 1. Validate _isValidBackendJwt rejects fake demo-token-* and expired JWTs
    assert.strictEqual(context._isValidBackendJwt(null), false);
    assert.strictEqual(context._isValidBackendJwt("demo-token-ANALYST-1700000"), false);
    assert.strictEqual(context._isValidBackendJwt(makeJwt("analyst1", "ANALYST", -60)), false);
    const validAnalystJwt = makeJwt("analyst1", "ANALYST", 3600);
    assert.strictEqual(context._isValidBackendJwt(validAnalystJwt), true);

    // 2. Background warmUpBackendOnce() shares singleton promise and caches ready state
    calls.length = 0;
    fetchHandler = async (u) => {
        assert.ok(String(u).endsWith("/api/health"));
        await new Promise(r => global.setTimeout(r, 10));
        return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ status: "online" }) };
    };
    const [w1, w2] = await Promise.all([context.warmUpBackendOnce(), context.warmUpBackendOnce()]);
    assert.strictEqual(w1.ok, true);
    assert.strictEqual(w2.ok, true);
    assert.strictEqual(calls.length, 1);
    const w3 = await context.warmUpBackendOnce();
    assert.strictEqual(w3.cached, true);
    assert.strictEqual(calls.length, 1);

    // 2b. Awake backend: single demo-login call succeeds immediately, zero extra calls
    calls.length = 0;
    dashboardRenders.length = 0;
    fetchHandler = async () => ({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({
            access_token: validAnalystJwt,
            user: { username: "analyst1", role: "ANALYST", full_name: "Demo Analyst" }
        })
    });
    const okAwake = await context.launchDemoSession("ANALYST");
    assert.strictEqual(okAwake, true, "okAwake failed: " + elements["demo-auth-status-text"].innerText + " | toasts=" + JSON.stringify(toasts));
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(sessionStorage.getItem("auth_token"), validAnalystJwt);
    assert.strictEqual(context.window.location.hash, "#/dashboard");
    assert.ok(elements["demo-auth-status"].className.includes("hidden"));

    // 3. Cold-start simulation: attempt 1 returns 503/timeout, attempt 2 succeeds with 200
    context.sessionStorage.clear();
    context.authToken = null;
    context.currentUser = null;
    context.window.location.hash = "#/login";
    calls.length = 0;
    recordedTimeouts.length = 0;
    const statusMessages = [];
    fetchHandler = async (_url, _opts, attempt) => {
        if (attempt === 1) {
            return {
                ok: false,
                status: 503,
                headers: { get: () => "application/json" },
                json: async () => ({ detail: "Service starting up" })
            };
        }
        return {
            ok: true,
            status: 200,
            headers: { get: () => "application/json" },
            json: async () => ({
                access_token: validAnalystJwt,
                user: { username: "analyst1", role: "ANALYST" }
            })
        };
    };
    const coldRes = await context.postAuthWithColdStartRetry(
        "https://agnisanket-1.onrender.com/api/auth/demo-login",
        { role: "ANALYST" },
        (mode, msg) => statusMessages.push({ mode, msg })
    );
    assert.strictEqual(coldRes.ok, true);
    assert.strictEqual(calls.length, 2);
    // Timeout schedule waits patiently (35s, 40s) instead of aborting prematurely
    assert.ok(recordedTimeouts.includes(35000));
    assert.ok(recordedTimeouts.includes(40000));
    assert.ok(statusMessages.some(s => s.msg.includes("Connecting to AgniSanket server")));
    assert.ok(statusMessages.some(s => s.msg.includes("Starting server")));

    // 4. Slow 10-30s backend response succeeds on attempt 1 without failing
    calls.length = 0;
    fetchHandler = async () => {
        await new Promise(r => global.setTimeout(r, 40));
        return {
            ok: true,
            status: 200,
            headers: { get: () => "application/json" },
            json: async () => ({
                access_token: validAnalystJwt,
                user: { username: "analyst1", role: "ANALYST" }
            })
        };
    };
    const okSlow = await context.launchDemoSession("ANALYST");
    assert.strictEqual(okSlow, true);
    assert.strictEqual(calls.length, 1);

    // 5. Backend completely unavailable: fails cleanly, NEVER creates demo-token-*, stays on #/login
    context.sessionStorage.clear();
    context.authToken = null;
    context.currentUser = null;
    context.window.location.hash = "#/login";
    calls.length = 0;
    fetchHandler = async () => {
        throw new Error("Failed to fetch");
    };
    const okDown = await context.launchDemoSession("ANALYST");
    assert.strictEqual(okDown, false);
    assert.strictEqual(calls.length, 2);
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);
    assert.strictEqual(sessionStorage.getItem("token"), null);
    assert.strictEqual(context.window.location.hash, "#/login");
    assert.ok(elements["demo-auth-status"].className.includes("error"));

    // 6. Invalid credentials (401) and Unauthorized (403): NO retries (calls === 1), distinct errors
    calls.length = 0;
    elements["login-username"].value = "analyst1";
    elements["login-password"].value = "bad-pass";
    elements["login-role"].value = "ANALYST";
    fetchHandler = async () => ({
        ok: false,
        status: 401,
        headers: { get: () => "application/json" },
        json: async () => ({ detail: "Incorrect username or password" })
    });
    await context.handleLoginSubmit({ preventDefault: () => {} });
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);
    assert.strictEqual(elements["login-error-alert"].classList.contains("hidden"), false);
    assert.ok(elements["login-error-alert"].innerText.includes("Incorrect username or password"));

    calls.length = 0;
    fetchHandler = async () => ({
        ok: false,
        status: 403,
        headers: { get: () => "application/json" },
        json: async () => ({ detail: "Role mismatch" })
    });
    await context.handleLoginSubmit({ preventDefault: () => {} });
    assert.strictEqual(calls.length, 1);
    assert.ok(elements["login-error-alert"].innerText.includes("Role mismatch"));

    // 7. Dashboard refresh validation via /api/auth/me:
    // 7a. Fake demo-token-* rejected before network call
    calls.length = 0;
    sessionStorage.setItem("auth_token", "demo-token-ANALYST-999");
    await context.checkAuthSession();
    assert.strictEqual(calls.length, 0);
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);

    // 7b. Expired JWT rejected before network call
    calls.length = 0;
    sessionStorage.setItem("auth_token", makeJwt("analyst1", "ANALYST", -120));
    await context.checkAuthSession();
    assert.strictEqual(calls.length, 0);
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);

    // 7c. /api/auth/me 401 clears session and flags error
    calls.length = 0;
    sessionStorage.setItem("auth_token", validAnalystJwt);
    fetchHandler = async () => ({
        ok: false,
        status: 401,
        headers: { get: () => "application/json" },
        json: async () => ({ detail: "Token expired" })
    });
    await context.checkAuthSession();
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);
    assert.ok(elements["demo-auth-status-text"].innerText.includes("Session expired"));

    // 7d. Valid JWT + /api/auth/me 200 restores route #/dashboard
    calls.length = 0;
    sessionStorage.setItem("auth_token", validAnalystJwt);
    sessionStorage.setItem("agnisanket_current_page", "#/dashboard");
    context.window.location.hash = "#/dashboard";
    fetchHandler = async () => ({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ username: "analyst1", role: "ANALYST" })
    });
    await context.checkAuthSession();
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(context.currentUser.role, "ANALYST");
    assert.strictEqual(context.window.location.hash, "#/dashboard");

    // 8. Logout + re-login as GOVERNMENT_AUTHORITY
    calls.length = 0;
    await context.handleLogout();
    assert.strictEqual(sessionStorage.getItem("auth_token"), null);
    assert.strictEqual(context.window.location.hash, "#/login");
    const govJwt = makeJwt("gov1", "GOVERNMENT_AUTHORITY", 3600);
    fetchHandler = async () => ({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({
            access_token: govJwt,
            user: { username: "gov1", role: "GOVERNMENT_AUTHORITY" }
        })
    });
    const okGov = await context.launchDemoSession("GOVERNMENT_AUTHORITY");
    assert.strictEqual(okGov, true);
    assert.strictEqual(context.window.location.hash, "#/command-center");
    assert.strictEqual(sessionStorage.getItem("auth_token"), govJwt);

    console.log("FRONTEND_AUTH_HARNESS_OK");
}

runHarness().catch(err => {
    console.error(err);
    process.exit(1);
});
"""
        combined = f"const AUTH_SLICE = {json.dumps(auth_slice)};\n" + node_script
        proc = subprocess.run(
            ["node", "-"],
            input=combined,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("FRONTEND_AUTH_HARNESS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
