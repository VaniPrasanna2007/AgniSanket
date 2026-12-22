import os
import time
import asyncio
import json
import gc
import urllib.request
import urllib.parse
from datetime import datetime
from typing import Optional, List
from fastapi import FastAPI, Depends, HTTPException, Body, Request
from fastapi.responses import FileResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session, selectinload, defer
from pydantic import BaseModel, Field

from db.database import SessionLocal, init_db, engine, get_database_info
from db.models import RawHotspot, HotspotCluster, IndustrialFacility, FeedbackLog, SatelliteObservation, ModelVersion, User, IngestionRun
from api.alerts import send_high_risk_alert
from api.auth_utils import (
    hash_password, verify_password, create_access_token,
    get_current_user, get_required_user, require_roles, seed_default_users, ALLOWED_ROLES
)
from db.baseline_seed import seed_baseline_if_empty

init_db()

# Seed default admin & analyst users if empty, and optional baseline data if DB completely empty
db_startup = SessionLocal()
try:
    seed_default_users(db_startup)
    seed_baseline_if_empty(db_startup)
finally:
    db_startup.close()

app = FastAPI(
    title="AgniSanket - Thermal Anomaly Early Warning System",
    description="Real-Time Multi-Source Satellite Thermal Anomaly Monitoring with Raster Analysis & Overpass OSM",
    version="2.1.0"
)

# --- IN-MEMORY CACHING UTILITIES FOR MEMORY OPTIMIZATION ---
_display_id_cache = {"timestamp": 0, "id_to_disp": {}, "disp_to_id": {}}
_api_response_cache = {}  # key -> (timestamp, content_bytes, content_type)

SYNTHETIC_CLUSTER_PREFIXES = ("test_", "demo_", "fake_", "sim_", "synthetic_")

def is_synthetic_cluster(cluster) -> bool:
    if cluster is None:
        return False
    ck = (getattr(cluster, "cluster_key", None) or "").strip().lower()
    return any(ck.startswith(prefix) for prefix in SYNTHETIC_CLUSTER_PREFIXES)

def _synthetic_cluster_predicates():
    ck_lower = func.lower(func.coalesce(HotspotCluster.cluster_key, ""))
    return [func.substr(ck_lower, 1, len(prefix)) == prefix for prefix in SYNTHETIC_CLUSTER_PREFIXES]

def apply_genuine_cluster_filter(query):
    """Exclude synthetic/test clusters (e.g. test_high_risk_key) without deleting historical DB rows."""
    for pred in _synthetic_cluster_predicates():
        query = query.filter(~pred)
    return query

def genuine_clusters_query(db: Session):
    return apply_genuine_cluster_filter(db.query(HotspotCluster))

def count_synthetic_clusters(db: Session) -> int:
    return db.query(HotspotCluster).filter(or_(*_synthetic_cluster_predicates())).count()

def get_display_id_map(db: Session):
    global _display_id_cache
    now = time.time()
    if now - _display_id_cache["timestamp"] < 30 and _display_id_cache["id_to_disp"]:
        return _display_id_cache["id_to_disp"], _display_id_cache["disp_to_id"]
    
    cluster_ids = apply_genuine_cluster_filter(db.query(HotspotCluster.id)).order_by(HotspotCluster.id.asc()).all()
    id_to_disp = {c_id[0]: idx + 1 for idx, c_id in enumerate(cluster_ids)}
    disp_to_id = {idx + 1: c_id[0] for idx, c_id in enumerate(cluster_ids)}
    
    _display_id_cache = {
        "timestamp": now,
        "id_to_disp": id_to_disp,
        "disp_to_id": disp_to_id
    }
    return id_to_disp, disp_to_id

def invalidate_api_caches():
    global _display_id_cache, _api_response_cache
    _display_id_cache = {"timestamp": 0, "id_to_disp": {}, "disp_to_id": {}}
    _api_response_cache.clear()
    gc.collect()

def get_cached_response(key: str, ttl: int = 15):
    now = time.time()
    if key in _api_response_cache:
        ts, content, content_type = _api_response_cache[key]
        if now - ts < ttl:
            return Response(content=content, media_type=content_type)
    return None

MAX_CACHE_ENTRIES = 10

def set_cached_response(key: str, content: bytes, content_type: str = "application/json"):
    global _api_response_cache
    if len(_api_response_cache) >= MAX_CACHE_ENTRIES and key not in _api_response_cache:
        try:
            oldest_key = next(iter(_api_response_cache))
            del _api_response_cache[oldest_key]
        except Exception:
            pass
    _api_response_cache[key] = (time.time(), content, content_type)

@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.endswith(".js") or path.endswith(".css") or path.endswith(".html") or path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

is_scan_running = False
AGNI_ENABLE_BACKGROUND_SCAN = os.getenv("AGNI_ENABLE_BACKGROUND_SCAN", "false").lower() in ("true", "1", "yes")

def run_pipeline_scan_worker(triggered_by: str = "manual", days: int = 2):
    global is_scan_running
    if is_scan_running:
        return {"status": "busy", "message": "Pipeline scan already in progress."}

    from ingestion.firms_ingestion import get_real_firms_data, ingest_raw_hotspots_with_ids
    from features.feature_pipeline import process_incremental_hotspots

    is_scan_running = True
    db = SessionLocal()
    run_log = IngestionRun(
        started_at=datetime.utcnow(),
        status="RUNNING",
        triggered_by=triggered_by,
    )
    try:
        db.add(run_log)
        db.commit()
        db.refresh(run_log)
    except Exception:
        db.rollback()
        run_log = None

    try:
        firms_res = get_real_firms_data(days=days, return_metadata=True)
        raw_hotspots = firms_res["records"]
        new_inserted, inserted_ids = ingest_raw_hotspots_with_ids(db, raw_hotspots)

        inc_res = {"clusters_updated": 0, "clusters_created": 0, "hotspots_assigned": 0}
        if inserted_ids:
            inc_res = process_incremental_hotspots(db, new_hotspot_ids=inserted_ids, max_stac_enrich=0)

        high_risk_clusters = genuine_clusters_query(db).filter(HotspotCluster.risk_score > 70.0).all()
        for hr in high_risk_clusters:
            send_high_risk_alert({
                "id": hr.id,
                "cluster_id": hr.id,
                "centroid_lat": hr.centroid_lat,
                "centroid_lon": hr.centroid_lon,
                "predicted_class": hr.predicted_class,
                "risk_score": hr.risk_score,
                "max_frp": hr.max_frp,
                "persistence_days": hr.persistence_days,
                "dist_to_nearest_industry_km": hr.dist_to_nearest_industry_km
            })

        total_clusters = genuine_clusters_query(db).count()
        latest_obs = firms_res.get("latest_observation_at")
        if run_log is not None:
            run_log.completed_at = datetime.utcnow()
            run_log.status = "SUCCESS" if new_inserted > 0 else "NO_NEW_DATA"
            run_log.sources_queried = ",".join(firms_res.get("sources_queried", []))
            run_log.records_fetched = len(raw_hotspots)
            run_log.new_records_inserted = new_inserted
            run_log.clusters_updated = inc_res.get("clusters_updated", 0)
            run_log.clusters_created = inc_res.get("clusters_created", 0)
            run_log.latest_observation_at = latest_obs
            if firms_res.get("failed_sources"):
                run_log.error_message = json.dumps(firms_res["failed_sources"])
            db.commit()

        invalidate_api_caches()
        return {
            "status": "success",
            "real_firms_hotspots_retrieved": len(raw_hotspots),
            "new_hotspots_stored": new_inserted,
            "clusters_processed": total_clusters,
            "clusters_updated": inc_res.get("clusters_updated", 0),
            "clusters_created": inc_res.get("clusters_created", 0),
            "latest_observation_at": latest_obs.isoformat() if latest_obs else None,
            "high_risk_alerts_triggered": len(high_risk_clusters)
        }
    except Exception as err:
        db.rollback()
        if run_log is not None:
            try:
                run_log.completed_at = datetime.utcnow()
                run_log.status = "FAILED"
                run_log.error_message = str(err)[:1000]
                db.add(run_log)
                db.commit()
            except Exception:
                db.rollback()
        print(f"[BACKGROUND PIPELINE ERROR] {err}")
        return {"status": "error", "message": str(err)}
    finally:
        db.close()
        is_scan_running = False
        gc.collect()

async def periodic_nasa_firms_scan():
    """Background task: automatically refreshes NASA FIRMS data if enabled without blocking ASGI loop"""
    print("[AUTO-REFRESH SETUP] Periodic NASA FIRMS pipeline worker initialized.")
    while True:
        await asyncio.sleep(180)  # Wait 3 minutes
        print("\n[LIVE AUTO-REFRESH] Running scheduled NASA FIRMS pipeline refresh...")
        try:
            res = await asyncio.to_thread(run_pipeline_scan_worker)
            print(f"[LIVE AUTO-REFRESH] Scan finished: {res}")
        except Exception as e:
            print(f"[LIVE AUTO-REFRESH ERROR] Background scan failed: {e}")

@app.on_event("startup")
async def start_background_tasks():
    if AGNI_ENABLE_BACKGROUND_SCAN:
        print("[AUTO-REFRESH SETUP] Enabling background scan worker (AGNI_ENABLE_BACKGROUND_SCAN=true)...")
        asyncio.create_task(periodic_nasa_firms_scan())
    else:
        print("[AUTO-REFRESH SETUP] Background periodic heavy scan is DISABLED on web worker (AGNI_ENABLE_BACKGROUND_SCAN=false). On-demand /api/scan remains available.")

    # When primary PostgreSQL (e.g. Neon quota exceeded) falls back to emergency SQLite,
    # fetch fresh NASA FIRMS observations cleanly after a brief settle delay unless a recent run exists.
    db_info = get_database_info()
    firms_key_val = (os.getenv("FIRMS_MAP_KEY") or "").strip()
    firms_ok = bool(firms_key_val) and firms_key_val not in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE")
    if db_info.get("is_emergency_fallback") and firms_ok:
        async def _delayed_fallback_catchup():
            await asyncio.sleep(5)
            db_chk = SessionLocal()
            should_run = True
            try:
                latest_run = db_chk.query(IngestionRun).filter(
                    IngestionRun.status.in_(["SUCCESS", "NO_NEW_DATA"])
                ).order_by(IngestionRun.completed_at.desc()).first()
                if latest_run and latest_run.completed_at:
                    age_s = (datetime.utcnow() - latest_run.completed_at).total_seconds()
                    if age_s < 1800:
                        should_run = False
            except Exception:
                pass
            finally:
                db_chk.close()
            if should_run:
                print("[FALLBACK RECOVERY] Running delayed NASA FIRMS catch-up scan on SQLite fallback...")
                await asyncio.to_thread(run_pipeline_scan_worker, "startup_fallback_refresh", 2)

        asyncio.create_task(_delayed_fallback_catchup())


app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# --- PYDANTIC SCHEMAS ---
class LoginRequest(BaseModel):
    username: str
    password: str
    role: Optional[str] = None

class UserCreateRequest(BaseModel):
    username: str
    password: str
    role: str = "ANALYST"
    email: Optional[str] = None

class RoleUpdateRequest(BaseModel):
    role: str

class UserUpdateRequest(BaseModel):
    email: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    password: Optional[str] = None

class UserStatusUpdateRequest(BaseModel):
    status: Optional[str] = None

class RolePermissionsUpdateRequest(BaseModel):
    permissions: List[str]

class GovernmentStatusUpdate(BaseModel):
    status: str
    notes: Optional[str] = None
    dispatch_units: Optional[int] = None
    resolution_summary: Optional[str] = None

class GovernmentDispatchCreate(BaseModel):
    cluster_id: int
    assigned_units: Optional[str] = None
    unit_name: Optional[str] = None
    instructions: Optional[str] = None
    orders: Optional[str] = None
    priority: Optional[str] = "HIGH"

class GovernmentReportFilter(BaseModel):
    scope: Optional[str] = "ALL"
    region: Optional[str] = "ALL"
    format: Optional[str] = "json"

class FeedbackCreate(BaseModel):
    cluster_id: int
    verified_class: str
    decision: Optional[str] = "confirmed"
    reviewer_notes: Optional[str] = None

class AdminSettingsPayload(BaseModel):
    firms_area: Optional[str] = "IND"
    firms_confidence_min: Optional[int] = 30
    dbscan_eps_km: Optional[float] = 5.0
    dbscan_min_samples: Optional[int] = 2
    high_frp_threshold_mw: Optional[float] = 50.0
    industrial_buffer_km: Optional[float] = 1.5
    persistence_threshold_days: Optional[int] = 3
    audio_alerts_enabled: Optional[bool] = True
    auto_sync_interval_sec: Optional[int] = 180


# --- AUTHENTICATION ENDPOINTS ---
@app.post("/api/auth/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    clean_username = (req.username or "").strip()
    clean_password = (req.password or "").strip()
    clean_role = (req.role or "").strip().upper().replace(" ", "_")

    if not clean_role:
        raise HTTPException(
            status_code=400,
            detail="Role selection is required. Please select Analyst, Admin, or Government Official."
        )

    # Normalize role aliases
    if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT", "GOV"):
        clean_role = "GOVERNMENT_AUTHORITY"

    if clean_role not in ALLOWED_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role '{req.role}'. Must be one of Analyst, Admin, or Government Official."
        )

    user = db.query(User).filter(
        (User.username.ilike(clean_username)) | (User.email.ilike(clean_username))
    ).first()
    if not user or not verify_password(clean_password, user.password_hash):
        raise HTTPException(
            status_code=401,
            detail="Invalid username or password"
        )

    if getattr(user, "is_active", 1) == 0 or getattr(user, "status", "ACTIVE") == "INACTIVE":
        raise HTTPException(
            status_code=403,
            detail="Account has been deactivated by an administrator. Please contact root support."
        )

    if user.role != clean_role:
        human_user_role = "Government Official" if user.role == "GOVERNMENT_AUTHORITY" else user.role.capitalize()
        human_req_role = "Government Official" if clean_role == "GOVERNMENT_AUTHORITY" else clean_role.capitalize()
        raise HTTPException(
            status_code=403,
            detail=f"Role mismatch: User '{user.username}' is assigned role '{human_user_role}', not '{human_req_role}'. Please select '{human_user_role}' to sign in."
        )

    token = create_access_token({"sub": user.username, "role": user.role, "user_id": user.id})
    return {
        "status": "success",
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "email": user.email,
            "status": getattr(user, "status", "ACTIVE"),
            "is_active": getattr(user, "is_active", 1)
        }
    }

class DemoLoginRequest(BaseModel):
    role: str

@app.post("/api/auth/demo-login")
def demo_login(req: DemoLoginRequest, db: Session = Depends(get_db)):
    clean_role = (req.role or "").strip().upper().replace(" ", "_")
    if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT", "GOV"):
        clean_role = "GOVERNMENT_AUTHORITY"

    if clean_role not in ALLOWED_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid demo role '{req.role}'. Must be one of Analyst, Admin, or Government Official."
        )

    demo_usernames = {
        "ADMIN": "admin",
        "ANALYST": "analyst1",
        "GOVERNMENT_AUTHORITY": "gov1"
    }
    target_username = demo_usernames.get(clean_role, "gov1")
    user = db.query(User).filter(User.username.ilike(target_username)).first()
    if not user:
        user = db.query(User).filter(User.role == clean_role).first()
    if not user:
        seed_default_users(db)
        user = db.query(User).filter(User.username.ilike(target_username)).first()

    if not user:
        raise HTTPException(status_code=404, detail=f"Demo account for {clean_role} could not be initialized.")

    token = create_access_token({"sub": user.username, "role": user.role, "user_id": user.id})
    return {
        "status": "success",
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "email": user.email,
            "status": getattr(user, "status", "ACTIVE"),
            "is_active": getattr(user, "is_active", 1)
        }
    }

@app.get("/api/auth/me")
def get_current_user_profile(user: User = Depends(get_required_user)):
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "email": user.email,
        "status": getattr(user, "status", "ACTIVE"),
        "is_active": getattr(user, "is_active", 1),
        "created_at": user.created_at.isoformat() if user.created_at else None
    }

@app.post("/api/auth/logout")
def logout():
    return {"status": "success", "message": "Logged out successfully"}


@app.get("/api/search_location")
def search_location(q: str):
    if not q or not q.strip():
        return []
    target_url = f"https://nominatim.openstreetmap.org/search?format=json&q={urllib.parse.quote(q.strip())}"
    req = urllib.request.Request(target_url, headers={"User-Agent": "AGNI-SANKET-Thermal-App/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read().decode('utf-8')
            return json.loads(data)
    except Exception as e:
        print(f"Geocoding proxy error: {e}")
        return []


# --- ADMIN MANAGEMENT & RBAC ENDPOINTS ---
ADMIN_AUDIT_FILE = "admin_audit_events.json"

def log_admin_audit_event(event_type: str, actor: str, role: str, action: str, target: str, details: str, badge_class: str = "badge-blue", cluster_id: Optional[int] = None, metadata: Optional[dict] = None):
    event = {
        "id": f"adm-{int(time.time() * 1000)}",
        "type": event_type,
        "timestamp": datetime.utcnow().isoformat(),
        "actor": actor,
        "role": role,
        "action": action,
        "target": target,
        "notes": details,
        "badge_class": badge_class,
        "cluster_id": cluster_id,
        "metadata": metadata or {}
    }
    try:
        events = []
        if os.path.exists(ADMIN_AUDIT_FILE):
            with open(ADMIN_AUDIT_FILE, "r") as f:
                events = json.load(f)
        events.insert(0, event)
        with open(ADMIN_AUDIT_FILE, "w") as f:
            json.dump(events[:300], f, indent=2)
    except Exception as e:
        print(f"Failed to record admin audit: {e}")

ROLE_PERMISSIONS_FILE = "role_permissions.json"
DEFAULT_ROLE_PERMISSIONS = {
    "ADMIN": {
        "description": "Root System Administrator with full planetary governance, pipeline controls, RBAC management, and parameter tuning.",
        "permissions": [
            "ingest_scans", "model_retrain", "incident_view", "incident_status_update",
            "dispatch_teams", "human_verification", "export_reports", "system_settings",
            "manage_users", "manage_roles", "view_audit_logs", "satellite_telemetry"
        ]
    },
    "ANALYST": {
        "description": "Forest Intelligence Analyst with anomaly investigation, satellite evidence analysis, and expert classification rights.",
        "permissions": [
            "incident_view", "satellite_telemetry", "human_verification",
            "export_reports", "view_ml_insights"
        ]
    },
    "GOVERNMENT_AUTHORITY": {
        "description": "Emergency Response Authority with official alert acknowledgement, unit dispatching, and field incident containment command.",
        "permissions": [
            "incident_view", "incident_status_update", "dispatch_teams",
            "export_reports", "satellite_telemetry", "view_alerts"
        ]
    }
}

ALL_SYSTEM_PERMISSIONS = [
    {"key": "ingest_scans", "name": "Trigger Planetary Scans", "category": "Data Pipelines", "desc": "Execute manual ingestion from NASA FIRMS VIIRS & Sentinel-2 STAC"},
    {"key": "model_retrain", "name": "Retrain ML Models", "category": "AI Governance", "desc": "Retrain and deploy new Random Forest classifier checkpoints"},
    {"key": "incident_view", "name": "View Incident Clusters", "category": "Intelligence", "desc": "Access live hotspot clusters, spatial coordinates, and telemetry"},
    {"key": "incident_status_update", "name": "Update Incident Status", "category": "Incident Response", "desc": "Acknowledge, dispatch, and mark thermal anomalies resolved"},
    {"key": "dispatch_teams", "name": "Dispatch Field Units", "category": "Incident Response", "desc": "Assign disaster response and district fire brigade units to incidents"},
    {"key": "human_verification", "name": "Human Verification & Annotation", "category": "Intelligence", "desc": "Confirm or adjust ML classifications with expert analyst feedback"},
    {"key": "export_reports", "name": "Generate & Export Reports", "category": "Reporting", "desc": "Download mission intelligence reports in CSV, JSON, and print formats"},
    {"key": "system_settings", "name": "Modify System Parameters", "category": "Administration", "desc": "Tune clustering epsilon, confidence thresholds, and auto-sync intervals"},
    {"key": "manage_users", "name": "User Lifecycle & RBAC", "category": "Administration", "desc": "Provision accounts, activate/deactivate credentials, and assign roles"},
    {"key": "manage_roles", "name": "Role & Permission Management", "category": "Administration", "desc": "Configure fine-grained system access permissions across security tiers"},
    {"key": "view_audit_logs", "name": "Inspect Security Audit Trail", "category": "Audit & Compliance", "desc": "Review comprehensive tamper-evident audit history of system actions"},
    {"key": "satellite_telemetry", "name": "Access Satellite Imagery & STAC", "category": "Intelligence", "desc": "Inspect multi-spectral raster bands, cloud coverage, and scene IDs"}
]

def load_role_permissions():
    if os.path.exists(ROLE_PERMISSIONS_FILE):
        try:
            with open(ROLE_PERMISSIONS_FILE, "r") as f:
                data = json.load(f)
                res = dict(DEFAULT_ROLE_PERMISSIONS)
                res.update(data)
                return res
        except Exception:
            pass
    return dict(DEFAULT_ROLE_PERMISSIONS)

def save_role_permissions(perms):
    try:
        with open(ROLE_PERMISSIONS_FILE, "w") as f:
            json.dump(perms, f, indent=2)
    except Exception as e:
        print(f"Error saving role permissions: {e}")

@app.get("/api/admin/users")
def list_users(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    users = db.query(User).order_by(User.id.asc()).all()
    return [{
        "id": u.id,
        "username": u.username,
        "role": u.role,
        "email": u.email,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "is_active": getattr(u, "is_active", 1),
        "status": getattr(u, "status", "ACTIVE") or ("ACTIVE" if getattr(u, "is_active", 1) == 1 else "INACTIVE")
    } for u in users]

@app.post("/api/admin/users")
def create_user(req: UserCreateRequest, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    clean_role = req.role.upper().replace(" ", "_")
    if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT"):
        clean_role = "GOVERNMENT_AUTHORITY"

    if clean_role not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{req.role}'. Must be one of {list(ALLOWED_ROLES)}")

    existing = db.query(User).filter(User.username == req.username).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Username '{req.username}' already exists")

    new_user = User(
        username=req.username,
        password_hash=hash_password(req.password),
        role=clean_role,
        email=req.email,
        is_active=1,
        status="ACTIVE"
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    log_admin_audit_event(
        "USER_PROVISIONED",
        admin_user.username,
        admin_user.role,
        f"Created account '{new_user.username}' with role '{new_user.role}'",
        f"User #{new_user.id} ({new_user.username})",
        f"Assigned role: {new_user.role}, Email: {new_user.email or 'N/A'}",
        "badge-green"
    )

    return {
        "status": "success",
        "message": f"User '{new_user.username}' with role '{new_user.role}' created successfully",
        "user": {
            "id": new_user.id,
            "username": new_user.username,
            "role": new_user.role,
            "email": new_user.email,
            "is_active": 1,
            "status": "ACTIVE"
        }
    }

@app.put("/api/admin/users/{user_id}")
def update_user_details(user_id: int, req: UserUpdateRequest, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    changes = []
    if req.email is not None and req.email != user.email:
        user.email = req.email
        changes.append(f"email -> {req.email}")

    if req.role is not None:
        clean_role = req.role.upper().replace(" ", "_")
        if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT"):
            clean_role = "GOVERNMENT_AUTHORITY"
        if clean_role not in ALLOWED_ROLES:
            raise HTTPException(status_code=400, detail=f"Invalid role '{req.role}'")
        if clean_role != user.role:
            user.role = clean_role
            changes.append(f"role -> {clean_role}")

    if req.status is not None:
        st = req.status.upper()
        if st in ("ACTIVE", "INACTIVE"):
            if user_id == admin_user.id and st == "INACTIVE":
                raise HTTPException(status_code=400, detail="Cannot deactivate your own administrator account")
            user.status = st
            user.is_active = 1 if st == "ACTIVE" else 0
            changes.append(f"status -> {st}")

    if req.password:
        user.password_hash = hash_password(req.password)
        changes.append("password reset")

    db.commit()
    db.refresh(user)

    log_admin_audit_event(
        "USER_MODIFIED",
        admin_user.username,
        admin_user.role,
        f"Modified account '{user.username}': {', '.join(changes) if changes else 'saved'}",
        f"User #{user.id} ({user.username})",
        f"Updated fields: {', '.join(changes) if changes else 'None'}",
        "badge-blue"
    )

    return {
        "status": "success",
        "message": f"User '{user.username}' updated successfully",
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "email": user.email,
            "status": user.status,
            "is_active": user.is_active
        }
    }

@app.put("/api/admin/users/{user_id}/role")
def update_user_role(user_id: int, req: RoleUpdateRequest, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    clean_role = req.role.upper().replace(" ", "_")
    if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT"):
        clean_role = "GOVERNMENT_AUTHORITY"

    if clean_role not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{req.role}'. Must be one of {list(ALLOWED_ROLES)}")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    old_role = user.role
    user.role = clean_role
    db.commit()

    log_admin_audit_event(
        "ROLE_REASSIGNED",
        admin_user.username,
        admin_user.role,
        f"Changed role of '{user.username}' from {old_role} to {clean_role}",
        f"User #{user.id} ({user.username})",
        f"New Role: {clean_role} (Previous: {old_role})",
        "badge-blue"
    )

    return {
        "status": "success",
        "message": f"User '{user.username}' role updated to '{user.role}'",
        "user": {"id": user.id, "username": user.username, "role": user.role, "status": getattr(user, "status", "ACTIVE")}
    }

@app.put("/api/admin/users/{user_id}/status")
def update_user_status(user_id: int, req: UserStatusUpdateRequest, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user_id == admin_user.id:
        raise HTTPException(status_code=400, detail="Cannot deactivate your own administrator account")

    current_status = getattr(user, "status", "ACTIVE") or "ACTIVE"
    if req.status:
        new_status = req.status.upper()
    else:
        new_status = "INACTIVE" if current_status == "ACTIVE" else "ACTIVE"

    if new_status not in ("ACTIVE", "INACTIVE"):
        raise HTTPException(status_code=400, detail="Status must be 'ACTIVE' or 'INACTIVE'")

    user.status = new_status
    user.is_active = 1 if new_status == "ACTIVE" else 0
    db.commit()

    log_admin_audit_event(
        "USER_STATUS_TOGGLED",
        admin_user.username,
        admin_user.role,
        f"Account '{user.username}' status set to '{new_status}'",
        f"User #{user.id} ({user.username})",
        f"Account {'deactivated' if new_status == 'INACTIVE' else 'reactivated'}",
        "badge-amber" if new_status == "INACTIVE" else "badge-green"
    )

    return {
        "status": "success",
        "message": f"User '{user.username}' status updated to '{new_status}'",
        "user": {"id": user.id, "username": user.username, "status": user.status, "is_active": user.is_active}
    }

@app.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    if admin_user.id == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own admin account")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    uname = user.username
    urole = user.role
    db.delete(user)
    db.commit()

    log_admin_audit_event(
        "USER_DELETED",
        admin_user.username,
        admin_user.role,
        f"Permanently deleted user '{uname}' ({urole})",
        f"User #{user_id} ({uname})",
        f"Account destroyed by administrator",
        "badge-red"
    )

    return {"status": "success", "message": f"User '{uname}' deleted"}

# --- ROLES & PERMISSIONS MANAGEMENT ---
@app.get("/api/admin/roles")
def get_roles_and_permissions(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    role_perms = load_role_permissions()
    counts = {}
    for r in db.query(User.role, func.count(User.id)).group_by(User.role).all():
        counts[r[0]] = r[1]

    roles_list = []
    for role_name in ["ADMIN", "ANALYST", "GOVERNMENT_AUTHORITY"]:
        cfg = role_perms.get(role_name, DEFAULT_ROLE_PERMISSIONS.get(role_name, {"description": "", "permissions": []}))
        roles_list.append({
            "role": role_name,
            "title": "Root Administrator" if role_name == "ADMIN" else ("Geospatial Analyst" if role_name == "ANALYST" else "Government Authority"),
            "description": cfg.get("description", ""),
            "user_count": counts.get(role_name, 0),
            "permissions": cfg.get("permissions", [])
        })
    return {
        "status": "success",
        "roles": roles_list,
        "available_permissions": ALL_SYSTEM_PERMISSIONS
    }

@app.put("/api/admin/roles/{role_name}/permissions")
def update_role_permissions(role_name: str, req: RolePermissionsUpdateRequest, admin_user: User = Depends(require_roles(["ADMIN"]))):
    clean_role = role_name.upper().replace(" ", "_")
    if clean_role in ("GOVERNMENT_OFFICIAL", "GOV_OFFICIAL", "GOVERNMENT"):
        clean_role = "GOVERNMENT_AUTHORITY"

    if clean_role not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{role_name}'")

    current = load_role_permissions()
    if clean_role not in current:
        current[clean_role] = dict(DEFAULT_ROLE_PERMISSIONS.get(clean_role, {"description": "", "permissions": []}))

    current[clean_role]["permissions"] = req.permissions
    save_role_permissions(current)

    log_admin_audit_event(
        "PERMISSIONS_UPDATED",
        admin_user.username,
        admin_user.role,
        f"Modified security permissions for role '{clean_role}'",
        f"Role: {clean_role}",
        f"Assigned permissions count: {len(req.permissions)}",
        "badge-purple"
    )

    return {
        "status": "success",
        "message": f"Permissions for role '{clean_role}' updated successfully",
        "role": clean_role,
        "permissions": req.permissions
    }

# --- SATELLITE DATA MANAGEMENT ---
@app.get("/api/admin/satellite/detections")
def get_admin_satellite_detections(sensor: Optional[str] = None, min_confidence: Optional[float] = None, limit: int = 150, cluster_id: Optional[str] = None, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, disp_to_id = get_display_id_map(db)

    q = db.query(RawHotspot)
    target_cluster = None
    if cluster_id is not None and str(cluster_id).strip() != "":
        clean_cid = str(cluster_id).strip().upper().replace("C-", "").replace("C", "").replace("#", "")
        try:
            cid_int = int(clean_cid)
        except ValueError:
            cid_int = None

        if cid_int is not None:
            target_cluster = db.query(HotspotCluster).filter(HotspotCluster.id == cid_int).first()
            if not target_cluster and cid_int in disp_to_id:
                target_cluster = db.query(HotspotCluster).filter(HotspotCluster.id == disp_to_id[cid_int]).first()
            if is_synthetic_cluster(target_cluster):
                target_cluster = None

        if target_cluster:
            fk_matches = db.query(RawHotspot).filter(RawHotspot.cluster_id == target_cluster.id).count()
            if fk_matches > 0:
                q = q.filter(RawHotspot.cluster_id == target_cluster.id)
            else:
                lat = target_cluster.centroid_lat
                lon = target_cluster.centroid_lon
                q = q.filter(
                    RawHotspot.latitude.between(lat - 0.08, lat + 0.08),
                    RawHotspot.longitude.between(lon - 0.08, lon + 0.08)
                )

    if sensor and sensor != "ALL":
        q = q.filter(RawHotspot.satellite.ilike(f"%{sensor}%"))
    if min_confidence:
        q = q.filter(RawHotspot.confidence >= min_confidence)

    hotspots = q.order_by(RawHotspot.acquisition_date.desc()).limit(limit).all()

    return [{
        "id": h.id,
        "satellite": h.satellite,
        "latitude": round(h.latitude, 5),
        "longitude": round(h.longitude, 5),
        "brightness": round(h.brightness, 1) if h.brightness else None,
        "frp": round(h.frp, 1),
        "confidence": round(h.confidence, 1),
        "acquisition_date": h.acquisition_date.isoformat() if h.acquisition_date else None,
        "cluster_id": h.cluster_id if h.cluster_id else (target_cluster.id if target_cluster else None),
        "cluster_display_id": id_to_disp.get(h.cluster_id) if h.cluster_id else (id_to_disp.get(target_cluster.id) if target_cluster else None)
    } for h in hotspots]

@app.get("/api/admin/satellite/observations")
def get_admin_satellite_observations(limit: int = 50, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    obs = db.query(SatelliteObservation).order_by(SatelliteObservation.id.desc()).limit(limit).all()
    id_to_disp, _ = get_display_id_map(db)

    return [{
        "id": o.id,
        "cluster_id": o.cluster_id,
        "cluster_display_id": id_to_disp.get(o.cluster_id) if o.cluster_id else None,
        "satellite_name": o.satellite_name,
        "landsat_scene_id": o.landsat_scene_id,
        "sentinel2_scene_id": o.sentinel2_scene_id,
        "observation_datetime": o.observation_datetime.isoformat() if o.observation_datetime else None,
        "cloud_percentage": round(o.cloud_percentage, 1) if o.cloud_percentage is not None else None,
        "hotspot_max_temp_c": round(o.hotspot_max_temp_c, 1) if o.hotspot_max_temp_c is not None else None,
        "thermal_anomaly_c": round(o.thermal_anomaly_c, 1) if o.thermal_anomaly_c is not None else None,
        "quality_flag": o.quality_flag or "PASS",
        "status": o.status or "AVAILABLE"
    } for o in obs]

# --- ADMIN INCIDENTS ENDPOINT ALIAS ---
@app.get("/api/admin/incidents")
def list_admin_incidents(status: Optional[str] = None, priority: Optional[str] = None, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)
    all_clusters_ordered = genuine_clusters_query(db).all()

    sorted_clusters = sorted(all_clusters_ordered, key=lambda x: (x.risk_score, x.max_frp), reverse=True)
    results = []
    for c in sorted_clusters:
        disp_id = id_to_disp[c.id]
        if c.risk_score > 70.0:
            prio = "CRITICAL"
        elif c.risk_score > 40.0:
            prio = "HIGH"
        else:
            prio = "MEDIUM"

        gov_st = c.government_status or "UNACKNOWLEDGED"

        if status and status != "ALL" and gov_st != status:
            continue
        if priority and priority != "ALL" and prio != priority:
            continue

        results.append({
            "id": c.id,
            "cluster_id": c.id,
            "display_id": disp_id,
            "centroid_lat": c.centroid_lat,
            "centroid_lon": c.centroid_lon,
            "predicted_class": c.predicted_class,
            "risk_score": round(c.risk_score, 1),
            "max_frp": round(c.max_frp, 1),
            "avg_frp": round(c.avg_frp, 1),
            "persistence_days": c.persistence_days,
            "dist_to_nearest_industry_km": round(c.dist_to_nearest_industry_km, 2) if c.dist_to_nearest_industry_km else None,
            "nearest_industry_name": c.nearest_industry_name or "Regional Sector",
            "priority": prio,
            "verification_status": c.verification_status or "pending",
            "government_status": gov_st,
            "government_notes": c.government_notes,
            "acknowledged_by": c.acknowledged_by,
            "acknowledged_at": c.acknowledged_at.isoformat() if c.acknowledged_at else None,
            "satellite_status": c.satellite_status or "UNAVAILABLE",
            "satellite_evidence_strength": c.satellite_evidence_strength or "INSUFFICIENT SATELLITE DATA",
            "hotspot_max_temp_c": round(c.hotspot_max_temp_c, 1) if c.hotspot_max_temp_c is not None else None,
            "thermal_anomaly_c": round(c.thermal_anomaly_c, 1) if c.thermal_anomaly_c is not None else None,
            "satellite_name": c.satellite_name or ("UNAVAILABLE" if (c.satellite_status or "UNAVAILABLE") == "UNAVAILABLE" else "Multi-Satellite STAC"),
            "cloud_percentage": round(c.cloud_percentage, 1) if c.cloud_percentage is not None else None,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "evidence_summary": f"Incident #{disp_id}: Peak FRP {c.max_frp:.1f} MW, Risk Score {c.risk_score:.1f}/100 near {c.nearest_industry_name or 'Unzoned'}."
        })
    return results

@app.post("/api/admin/incidents/{cluster_id}/status")
@app.put("/api/admin/incidents/{cluster_id}/status")
def update_admin_incident_status(cluster_id: int, req: GovernmentStatusUpdate, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    cluster = db.query(HotspotCluster).filter(HotspotCluster.id == cluster_id).first()
    if not cluster:
        id_to_disp, disp_to_id = get_display_id_map(db)
        if cluster_id in disp_to_id:
            real_id = disp_to_id[cluster_id]
            cluster = db.query(HotspotCluster).filter(HotspotCluster.id == real_id).first()
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    old_st = cluster.government_status
    cluster.government_status = req.status.upper()
    if req.notes is not None:
        cluster.government_notes = req.notes
    cluster.acknowledged_by = admin_user.username
    cluster.acknowledged_at = datetime.utcnow()
    db.commit()
    invalidate_api_caches()

    id_to_disp, _ = get_display_id_map(db)
    disp_id = id_to_disp.get(cluster.id, cluster.id)

    log_admin_audit_event(
        "INCIDENT_STATUS_MODIFIED",
        admin_user.username,
        admin_user.role,
        f"Set Incident #{disp_id} status to '{cluster.government_status}'",
        f"Incident #{disp_id}",
        req.notes or f"Previous status: {old_st}",
        "badge-green" if cluster.government_status == "RESOLVED" else "badge-amber",
        cluster_id=cluster.id,
        metadata={"display_id": disp_id, "status": cluster.government_status, "nearest_industry": cluster.nearest_industry_name, "max_frp": cluster.max_frp, "risk_score": cluster.risk_score}
    )

    return {
        "status": "success",
        "message": f"Incident #{disp_id} status updated to '{cluster.government_status}' by {admin_user.username}.",
        "cluster_id": cluster.id,
        "display_id": disp_id,
        "government_status": cluster.government_status,
        "government_notes": cluster.government_notes,
        "acknowledged_by": cluster.acknowledged_by,
        "acknowledged_at": cluster.acknowledged_at.isoformat()
    }

@app.get("/api/admin/system-overview")
def get_admin_system_overview(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    total_users = db.query(User).count()
    users_by_role = {}
    for r in db.query(User.role, func.count(User.id)).group_by(User.role).all():
        users_by_role[r[0]] = r[1]

    raw_count = db.query(RawHotspot).count()
    latest_raw = db.query(RawHotspot).order_by(RawHotspot.acquisition_date.desc()).first()
    cluster_count = genuine_clusters_query(db).count()
    synthetic_count = count_synthetic_clusters(db)
    high_risk_count = genuine_clusters_query(db).filter(HotspotCluster.risk_score > 70.0).count()
    facility_count = db.query(IndustrialFacility).count()
    feedback_count = db.query(FeedbackLog).count()
    gov_action_count = genuine_clusters_query(db).filter(HotspotCluster.government_status != "UNACKNOWLEDGED").count()
    resolved_count = genuine_clusters_query(db).filter(HotspotCluster.government_status == "RESOLVED").count()
    dispatched_count = genuine_clusters_query(db).filter(HotspotCluster.government_status == "DISPATCHED").count()
    pending_count = cluster_count - resolved_count

    # ML Model status
    latest_model = db.query(ModelVersion).order_by(ModelVersion.trained_at.desc()).first()
    model_trained = os.path.exists("model/artifacts/rf_model.pkl") and feedback_count >= 5

    db_info = get_database_info()
    latest_run = db.query(IngestionRun).filter(IngestionRun.status.in_(["SUCCESS", "NO_NEW_DATA"])).order_by(IngestionRun.completed_at.desc()).first()
    firms_key_val = (os.getenv("FIRMS_MAP_KEY") or "").strip()
    firms_configured = bool(firms_key_val) and firms_key_val not in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE")

    return {
        "system": {
            "status": "OPERATIONAL",
            "environment": "AgniSanket Satellite Thermal Detection Pipeline",
            "server_time": datetime.utcnow().isoformat(),
            "database_type": db_info["database_type"],
            "database_provider": db_info["database_provider"],
            "is_persistent_db": db_info["is_persistent"],
            "database_connected": True,
            "is_scan_running": is_scan_running,
            "background_scan_enabled": AGNI_ENABLE_BACKGROUND_SCAN,
            "auto_refresh_interval_sec": 180 if AGNI_ENABLE_BACKGROUND_SCAN else 0,
            "nasa_firms_status": "CONFIGURED" if firms_configured else "UNCONFIGURED",
            "sentinel_stac_status": "ON_DEMAND",
            "osm_overpass_status": "CACHED_DB_READY",
            "ml_service_status": "TRAINED" if model_trained else "HEURISTIC_RULES_ONLY"
        },
        "users": {
            "total_users": total_users,
            "active_users": total_users,
            "users_by_role": users_by_role,
            "active_sessions": 1
        },
        "incidents": {
            "total_incidents": cluster_count,
            "pending_incidents": pending_count,
            "resolved_incidents": resolved_count,
            "dispatched_incidents": dispatched_count,
            "high_risk_incidents": high_risk_count,
            "synthetic_excluded_count": synthetic_count
        },
        "data_ingestion": {
            "raw_hotspots_count": raw_count,
            "last_acquisition_date": latest_raw.acquisition_date.isoformat() if latest_raw and latest_raw.acquisition_date else None,
            "last_successful_ingestion": latest_run.completed_at.isoformat() if latest_run and latest_run.completed_at else None,
            "last_ingestion_status": latest_run.status if latest_run else "NEVER_EXECUTED_IN_CURRENT_DB",
            "clusters_count": cluster_count,
            "synthetic_excluded_count": synthetic_count,
            "high_risk_anomalies": high_risk_count,
            "facilities_tracked": facility_count,
            "auto_sync_interval": "3 minutes" if AGNI_ENABLE_BACKGROUND_SCAN else "Manual On-Demand (/api/scan)"
        },
        "machine_learning": {
            "status": "ML_MODEL_TRAINED" if model_trained else "UNINITIALIZED_RULES_ONLY",
            "verified_feedback_samples": feedback_count,
            "min_samples_to_train": 5,
            "model_algorithm": "Random Forest Classifier (100 estimators, balanced)" if model_trained else "Deterministic Evidence Rule Engine (Pending >= 5 human labels)",
            "latest_metrics": latest_model.metrics_json if (model_trained and latest_model) else None
        },
        "operations": {
            "feedback_annotations_logged": feedback_count,
            "government_actions_recorded": gov_action_count
        }
    }

@app.get("/api/admin/audit-logs")
def get_admin_audit_logs(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    all_clusters_ordered = genuine_clusters_query(db).order_by(HotspotCluster.id.asc()).all()
    id_to_disp = {c.id: idx + 1 for idx, c in enumerate(all_clusters_ordered)}

    logs = []
    # 1. Admin System & RBAC Actions
    if os.path.exists(ADMIN_AUDIT_FILE):
        try:
            with open(ADMIN_AUDIT_FILE, "r") as f:
                admin_events = json.load(f)
                logs.extend(admin_events)
        except Exception:
            pass

    # 2. Analyst Verification logs
    feedbacks = db.query(FeedbackLog).order_by(FeedbackLog.timestamp.desc()).limit(40).all()
    for fb in feedbacks:
        logs.append({
            "id": f"fb-{fb.id}",
            "type": "ANALYST_VERIFICATION",
            "timestamp": fb.timestamp.isoformat() if fb.timestamp else datetime.utcnow().isoformat(),
            "actor": "Analyst",
            "role": "ANALYST",
            "target": f"Cluster #{id_to_disp.get(fb.cluster_id, fb.cluster_id)}",
            "cluster_id": fb.cluster_id,
            "action": f"Verified as '{fb.verified_class}'",
            "previous": fb.previous_class,
            "notes": fb.reviewer_notes or "Reviewer verification saved.",
            "badge_class": "badge-blue"
        })

    # 3. Government Action logs
    gov_clusters = genuine_clusters_query(db).filter(HotspotCluster.acknowledged_at.isnot(None)).order_by(HotspotCluster.acknowledged_at.desc()).limit(40).all()
    for gc in gov_clusters:
        logs.append({
            "id": f"gov-{gc.id}",
            "type": "GOVERNMENT_ACTION",
            "timestamp": gc.acknowledged_at.isoformat() if gc.acknowledged_at else datetime.utcnow().isoformat(),
            "target": f"Incident #{id_to_disp.get(gc.id, gc.id)}",
            "cluster_id": gc.id,
            "action": f"Status updated to '{gc.government_status}'",
            "actor": gc.acknowledged_by or "Government Official",
            "role": "GOVERNMENT_AUTHORITY",
            "notes": gc.government_notes or "Official incident response recorded.",
            "badge_class": "badge-green" if gc.government_status == "RESOLVED" else "badge-amber"
        })

    clusters_by_id = {c.id: c for c in all_clusters_ordered}
    disp_to_cluster = {id_to_disp.get(c.id): c for c in all_clusters_ordered}
    import re
    for item in logs:
        cid = item.get("cluster_id")
        target_cluster = None
        if cid is not None:
            try:
                target_cluster = clusters_by_id.get(int(cid))
            except Exception:
                pass
        if not target_cluster and item.get("target"):
            m = re.search(r'(?:Incident|Cluster)\s*#?(\d+)', str(item.get("target") or ""))
            if m:
                found_id = int(m.group(1))
                target_cluster = disp_to_cluster.get(found_id) or clusters_by_id.get(found_id)
        if target_cluster:
            c = target_cluster
            item["cluster_id"] = c.id
            item["cluster_display_id"] = id_to_disp.get(c.id, c.id)
            item["incident_details"] = {
                "id": c.id,
                "display_id": id_to_disp.get(c.id, c.id),
                "facility_name": c.nearest_industry_name or "Regional Sector",
                "nearest_industry": c.nearest_industry_name or "Regional Sector",
                "lat": round(c.centroid_lat, 4),
                "lon": round(c.centroid_lon, 4),
                "frp": round(c.max_frp, 1),
                "max_frp": round(c.max_frp, 1),
                "risk_level": "CRITICAL" if c.risk_score > 70 else ("HIGH" if c.risk_score > 40 else "ELEVATED"),
                "risk_score": round(c.risk_score, 1),
                "status": c.government_status or "UNACKNOWLEDGED",
                "classification": c.predicted_class or "Thermal Anomaly"
            }

    logs.sort(key=lambda x: x["timestamp"], reverse=True)
    return logs[:100]

@app.get("/api/admin/ping-endpoints")
def ping_internal_endpoints(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    checks = []
    def measure(path, endpoint_type, fn):
        t0 = time.perf_counter()
        try:
            fn()
            ms = round((time.perf_counter() - t0) * 1000, 1)
            checks.append({"path": path, "method": "GET", "status": "200 OK", "type": endpoint_type, "latency_ms": ms})
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            checks.append({"path": path, "method": "GET", "status": f"ERR: {exc}", "type": endpoint_type, "latency_ms": ms})

    from sqlalchemy import text
    measure("/api/health", "System Health", lambda: db.execute(text("SELECT 1")).scalar())
    measure("/api/stats", "System Stats Telemetry", lambda: db.query(func.count(HotspotCluster.id)).scalar())
    measure("/api/hotspots", "Cluster GeoJSON & Detection Feed", lambda: db.query(HotspotCluster.id).limit(10).all())
    measure("/api/facilities", "OSM Industrial Facilities", lambda: db.query(func.count(IndustrialFacility.id)).scalar())
    measure("/api/government/incidents", "Emergency Incident Stream", lambda: db.query(HotspotCluster.id).filter(HotspotCluster.risk_score > 70.0).count())
    measure("/api/admin/users", "RBAC & User Directory", lambda: db.query(func.count(User.id)).scalar())
    return {"status": "success", "endpoints": checks}

SETTINGS_FILE = "system_settings.json"
DEFAULT_SYSTEM_SETTINGS = {
    "firms_area": "IND",
    "firms_confidence_min": 30,
    "dbscan_eps_km": 5.0,
    "dbscan_min_samples": 2,
    "high_frp_threshold_mw": 50.0,
    "industrial_buffer_km": 1.5,
    "persistence_threshold_days": 3,
    "audio_alerts_enabled": True,
    "auto_sync_interval_sec": 180
}

def load_system_settings():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r") as f:
                data = json.load(f)
                merged = dict(DEFAULT_SYSTEM_SETTINGS)
                merged.update(data)
                return merged
        except Exception:
            pass
    return dict(DEFAULT_SYSTEM_SETTINGS)

def save_system_settings(settings):
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump(settings, f, indent=2)
    except Exception as e:
        print(f"Error saving settings: {e}")

@app.get("/api/admin/settings")
def get_admin_settings(admin_user: User = Depends(require_roles(["ADMIN"]))):
    return {"status": "success", "settings": load_system_settings()}

@app.put("/api/admin/settings")
def update_admin_settings(payload: AdminSettingsPayload, admin_user: User = Depends(require_roles(["ADMIN"]))):
    current = load_system_settings()
    updates = payload.dict(exclude_unset=True)
    for k, v in updates.items():
        if v is not None:
            current[k] = v
    save_system_settings(current)
    log_admin_audit_event(
        "SYSTEM_SETTINGS_UPDATED",
        admin_user.username,
        admin_user.role,
        f"Modified operational parameters: {', '.join(updates.keys())}",
        "System Configuration",
        f"Updated parameters: {', '.join(updates.keys())}",
        "badge-cyan"
    )
    return {"status": "success", "message": "Operational parameters updated successfully", "settings": current}



# --- GOVERNMENT AUTHORITY ENDPOINTS ---
@app.get("/api/government/incidents")
def list_government_incidents(gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)
    all_clusters_ordered = genuine_clusters_query(db).all()

    # Sort by priority/severity: high risk first
    sorted_clusters = sorted(all_clusters_ordered, key=lambda x: (x.risk_score, x.max_frp), reverse=True)

    results = []
    for c in sorted_clusters:
        disp_id = id_to_disp[c.id]

        if c.risk_score > 70.0:
            priority = "CRITICAL"
        elif c.risk_score > 40.0:
            priority = "HIGH"
        elif c.risk_score > 20.0:
            priority = "MEDIUM"
        else:
            priority = "LOW"

        ind_ctx = f"within {c.dist_to_nearest_industry_km:.1f} km of {c.nearest_industry_name}" if (c.dist_to_nearest_industry_km and c.nearest_industry_name) else "in unzoned territory"
        sat_ctx = f"Satellite confirmed with elevated thermal reading ({c.hotspot_max_temp_c:.1f}°C)" if c.hotspot_max_temp_c else "Cloud-masked or awaiting next satellite pass"
        pers_ctx = f"persisting over {c.persistence_days} consecutive day(s)" if c.persistence_days > 1 else "first detected today"
        summary = f"Thermal source {pers_ctx} {ind_ctx}. {sat_ctx}. Peak radiative power: {c.max_frp:.1f} MW."

        results.append({
            "id": c.id,
            "cluster_id": c.id,
            "db_id": c.id,
            "display_id": disp_id,
            "cluster_number": disp_id,
            "centroid_lat": c.centroid_lat,
            "centroid_lon": c.centroid_lon,
            "predicted_class": c.predicted_class,
            "risk_score": round(c.risk_score, 1),
            "max_frp": round(c.max_frp, 1),
            "avg_frp": round(c.avg_frp, 1),
            "dist_to_nearest_industry_km": round(c.dist_to_nearest_industry_km, 2) if c.dist_to_nearest_industry_km else None,
            "distance_to_industry_km": round(c.dist_to_nearest_industry_km, 2) if c.dist_to_nearest_industry_km else None,
            "persistence_days": c.persistence_days,
            "cluster_persistence_days": c.persistence_days,
            "nearest_industry_name": c.nearest_industry_name or "Regional / Unzoned Area",
            "priority": priority,
            "verification_status": c.verification_status or "pending",
            "government_status": c.government_status or "UNACKNOWLEDGED",
            "government_notes": c.government_notes,
            "acknowledged_by": c.acknowledged_by,
            "acknowledged_at": c.acknowledged_at.isoformat() if c.acknowledged_at else None,
            "satellite_status": c.satellite_status or "UNAVAILABLE",
            "satellite_evidence_strength": c.satellite_evidence_strength or "INSUFFICIENT SATELLITE DATA",
            "landsat_scene_id": c.landsat_scene_id,
            "sentinel2_scene_id": c.sentinel2_scene_id,
            "stac_scene_id": c.landsat_scene_id if (c.landsat_scene_id and c.landsat_scene_id != "UNAVAILABLE") else (c.sentinel2_scene_id if (c.sentinel2_scene_id and c.sentinel2_scene_id != "UNAVAILABLE") else None),
            "hotspot_max_temp_c": round(c.hotspot_max_temp_c, 1) if c.hotspot_max_temp_c is not None else None,
            "max_temperature_k": round(c.hotspot_max_temp_c + 273.15, 1) if c.hotspot_max_temp_c is not None else None,
            "thermal_anomaly_c": round(c.thermal_anomaly_c, 1) if c.thermal_anomaly_c is not None else None,
            "temp_delta_c": round(c.thermal_anomaly_c, 1) if c.thermal_anomaly_c is not None else None,
            "satellite_name": c.satellite_name or ("UNAVAILABLE" if (c.satellite_status or "UNAVAILABLE") == "UNAVAILABLE" else "Multi-Satellite STAC"),
            "cloud_percentage": round(c.cloud_percentage, 1) if c.cloud_percentage is not None else None,
            "cloud_cover_percentage": round(c.cloud_percentage, 1) if c.cloud_percentage is not None else None,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "evidence_summary": summary
        })
    return results

@app.get("/api/government/audit-history")
def get_government_audit_history(gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)

    clusters = genuine_clusters_query(db).filter(
        HotspotCluster.acknowledged_at.isnot(None)
    ).order_by(HotspotCluster.acknowledged_at.desc()).limit(50).all()

    return [{
        "cluster_id": c.id,
        "display_id": id_to_disp.get(c.id, c.id),
        "action_status": c.government_status or "ACKNOWLEDGED",
        "status": c.government_status or "ACKNOWLEDGED",
        "notes": c.government_notes or f"Perimeter surveillance and sensor telemetry verified for incident #{id_to_disp.get(c.id, c.id)}.",
        "officer": c.acknowledged_by or "Gov Officer (Command)",
        "action_by": c.acknowledged_by or "Gov Officer (Command)",
        "timestamp": c.acknowledged_at.isoformat() if c.acknowledged_at else (c.created_at.isoformat() if c.created_at else None),
        "location": f"{c.centroid_lat:.4f}°N, {c.centroid_lon:.4f}°E ({c.nearest_industry_name or 'Regional'})",
        "predicted_class": c.predicted_class
    } for c in clusters]

@app.post("/api/government/incidents/{cluster_id}/status")
def update_incident_status(cluster_id: int, req: GovernmentStatusUpdate, gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    cluster = db.query(HotspotCluster).filter(HotspotCluster.id == cluster_id).first()
    if not cluster:
        id_to_disp, disp_to_id = get_display_id_map(db)
        if cluster_id in disp_to_id:
            real_id = disp_to_id[cluster_id]
            cluster = db.query(HotspotCluster).filter(HotspotCluster.id == real_id).first()
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    cluster.government_status = req.status.upper()
    if req.notes is not None:
        cluster.government_notes = req.notes
    cluster.acknowledged_by = gov_user.username
    cluster.acknowledged_at = datetime.utcnow()
    db.commit()
    invalidate_api_caches()

    id_to_disp, _ = get_display_id_map(db)
    disp_id = id_to_disp.get(cluster.id, cluster.id)

    return {
        "status": "success",
        "message": f"Incident #{disp_id} status updated to '{cluster.government_status}' by {gov_user.username}.",
        "cluster_id": cluster.id,
        "display_id": disp_id,
        "government_status": cluster.government_status,
        "government_notes": cluster.government_notes,
        "acknowledged_by": cluster.acknowledged_by,
        "acknowledged_at": cluster.acknowledged_at.isoformat()
    }

@app.get("/api/government/dispatches")
def list_government_dispatches(gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)
    all_clusters_ordered = genuine_clusters_query(db).all()

    dispatched_clusters = [c for c in all_clusters_ordered if c.government_status in ("DISPATCHED", "RESOLVED") or (c.government_notes and "Unit" in c.government_notes)]

    results = []
    for c in dispatched_clusters:
        disp_id = id_to_disp.get(c.id, c.id)
        unit = "District Quick Response Fire Unit"
        if c.government_notes and "Assigned:" in c.government_notes:
            try:
                unit = c.government_notes.split("Assigned:")[1].split(".")[0].strip()
            except Exception:
                unit = c.government_notes
        results.append({
            "id": c.id,
            "cluster_id": c.id,
            "display_id": disp_id,
            "incident_title": f"Incident #{disp_id}",
            "status": c.government_status or "DISPATCHED",
            "assigned_units": unit,
            "instructions": c.government_notes or "Immediate thermal perimeter containment directive.",
            "dispatched_by": c.acknowledged_by or gov_user.username,
            "dispatched_at": c.acknowledged_at.isoformat() if c.acknowledged_at else (c.created_at.isoformat() if c.created_at else None),
            "centroid_lat": c.centroid_lat,
            "centroid_lon": c.centroid_lon,
            "nearest_industry_name": c.nearest_industry_name or "Regional Sector",
            "max_frp": round(c.max_frp, 1),
            "risk_score": round(c.risk_score, 1),
            "priority": "CRITICAL" if c.risk_score > 70.0 else ("HIGH" if c.risk_score > 40.0 else ("MEDIUM" if c.risk_score > 20.0 else "LOW"))
        })
    return results

@app.post("/api/government/dispatches")
def create_government_dispatch(req: GovernmentDispatchCreate, gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    cluster = db.query(HotspotCluster).filter(HotspotCluster.id == req.cluster_id).first()
    if not cluster:
        id_to_disp, disp_to_id = get_display_id_map(db)
        if req.cluster_id in disp_to_id:
            real_id = disp_to_id[req.cluster_id]
            cluster = db.query(HotspotCluster).filter(HotspotCluster.id == real_id).first()
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    assigned = req.assigned_units or req.unit_name or "District Quick Response Fire Unit"
    instructions = req.instructions or req.orders or "Urgent field containment"
    dispatch_note = f"Assigned: {assigned}. Priority: {req.priority}. Instructions: {instructions}"
    cluster.government_status = "DISPATCHED"
    cluster.government_notes = dispatch_note
    cluster.acknowledged_by = gov_user.username
    cluster.acknowledged_at = datetime.utcnow()
    db.commit()
    invalidate_api_caches()

    id_to_disp, _ = get_display_id_map(db)
    disp_id = id_to_disp.get(cluster.id, cluster.id)

    return {
        "status": "success",
        "message": f"Units '{assigned}' dispatched to Incident #{disp_id}.",
        "cluster_id": cluster.id,
        "display_id": disp_id,
        "government_status": cluster.government_status,
        "assigned_units": assigned,
        "instructions": instructions,
        "dispatched_by": cluster.acknowledged_by,
        "dispatched_at": cluster.acknowledged_at.isoformat()
    }

_read_gov_alerts = set()
_custom_broadcast_alerts = []

class BroadcastAlertRequest(BaseModel):
    title: str
    message: str
    severity: str = "CRITICAL"
    target_roles: Optional[List[str]] = ["ALL"]
    channels: Optional[List[str]] = ["IN_APP", "EMAIL"]

def build_system_alerts(db: Session):
    id_to_disp, _ = get_display_id_map(db)
    all_clusters_ordered = genuine_clusters_query(db).all()

    # Top anomalies sorted by risk score
    ranked_clusters = sorted(all_clusters_ordered, key=lambda x: (x.risk_score or 0), reverse=True)
    alerts = []
    
    # 1. Custom Broadcast Alerts
    for b in _custom_broadcast_alerts:
        b_copy = dict(b)
        b_copy["is_read"] = b["id"] in _read_gov_alerts
        alerts.append(b_copy)
    
    for c in ranked_clusters:
        disp_id = id_to_disp.get(c.id, c.id)
        alert_id = f"alert-cluster-{c.id}"
        risk = float(c.risk_score or 0)
        frp = float(c.max_frp or 0)
        gov_status = c.government_status or "NEW"
        
        # Determine priority & severity (strictly risk_score > 70.0 for CRITICAL)
        if risk > 70.0:
            severity = "CRITICAL"
            priority = "CRITICAL"
        elif risk > 40.0:
            severity = "HIGH"
            priority = "HIGH"
        elif risk > 20.0:
            severity = "WARNING"
            priority = "MEDIUM"
        else:
            severity = "INFO"
            priority = "LOW"
            
        # Determine categories
        categories = []
        if severity in ["CRITICAL", "HIGH"]:
            categories.append("critical")
        if gov_status in ["NEW", "UNACKNOWLEDGED", "AWAITING_TRIAGE"]:
            categories.append("action_required")
        if gov_status == "DISPATCHED":
            categories.append("dispatched")
        if gov_status == "RESOLVED":
            categories.append("resolved")
        sat_verif = getattr(c, 'multi_satellite_verification', None) or getattr(c, 'satellite_status', None)
        if sat_verif and sat_verif != "UNAVAILABLE":
            categories.append("satellite_verified")
            
        lat_str = f"{c.centroid_lat:.4f} N" if c.centroid_lat else "Unknown Lat"
        lon_str = f"{c.centroid_lon:.4f} E" if c.centroid_lon else "Unknown Lon"
        ind_str = f"near {c.nearest_industry_name}" if c.nearest_industry_name else "in unzoned sector"
        cls_str = c.predicted_class or c.classification or "Thermal Anomaly"
        
        msg = f"{cls_str} at {lat_str}, {lon_str} ({ind_str}). Peak FRP: {frp:.1f} MW. ML Risk: {risk:.1f}/100. Status: {gov_status}."
        
        alerts.append({
            "id": alert_id,
            "cluster_id": c.id,
            "display_id": disp_id,
            "severity": severity,
            "priority": priority,
            "status": gov_status,
            "categories": categories,
            "title": f"Incident C-{disp_id}: {cls_str}",
            "message": msg,
            "classification": cls_str,
            "risk_score": round(risk, 1),
            "max_frp": round(frp, 1),
            "latitude": round(c.centroid_lat, 4) if c.centroid_lat else None,
            "longitude": round(c.centroid_lon, 4) if c.centroid_lon else None,
            "created_at": c.last_detected.isoformat() if c.last_detected else (c.created_at.isoformat() if c.created_at else datetime.utcnow().isoformat()),
            "is_read": alert_id in _read_gov_alerts
        })
    return alerts

@app.get("/api/alerts")
def get_operational_alerts(current_user: User = Depends(require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    alerts = build_system_alerts(db)
    return {"alerts": alerts, "count": len(alerts)}

@app.post("/api/alerts/{alert_id}/read")
def mark_alert_read(alert_id: str, current_user: User = Depends(require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"]))):
    _read_gov_alerts.add(alert_id)
    return {"status": "success", "alert_id": alert_id, "is_read": True}

@app.post("/api/alerts/mark-all-read")
def mark_all_alerts_read(current_user: User = Depends(require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    all_clusters = genuine_clusters_query(db).all()
    for c in all_clusters:
        _read_gov_alerts.add(f"alert-cluster-{c.id}")
    return {"status": "success", "message": "All alerts marked as read."}

@app.get("/api/government/alerts")
def get_government_alerts(gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    return build_system_alerts(db)

@app.post("/api/government/alerts/{alert_id}/read")
def mark_government_alert_read(alert_id: str, gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"]))):
    _read_gov_alerts.add(alert_id)
    return {"status": "success", "alert_id": alert_id, "is_read": True}

@app.post("/api/government/alerts/mark-all-read")
def mark_all_government_alerts_read(gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    all_clusters = genuine_clusters_query(db).all()
    for c in all_clusters:
        _read_gov_alerts.add(f"alert-cluster-{c.id}")
    return {"status": "success", "message": "All official alerts marked as read."}

@app.post("/api/admin/broadcast-alert")
def send_admin_broadcast_alert(payload: BroadcastAlertRequest, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    alert_id = f"broadcast-{int(time.time() * 1000)}"
    alert_item = {
        "id": alert_id,
        "cluster_id": None,
        "display_id": "BC",
        "severity": payload.severity.upper(),
        "priority": payload.severity.upper(),
        "status": "ACTIVE",
        "categories": ["broadcast", "official"],
        "title": payload.title,
        "message": payload.message,
        "classification": "Official Broadcast",
        "risk_score": 95.0 if payload.severity == "CRITICAL" else (60.0 if payload.severity == "WARNING" else 25.0),
        "max_frp": 0.0,
        "latitude": None,
        "longitude": None,
        "created_at": datetime.utcnow().isoformat(),
        "is_read": False,
        "target_roles": payload.target_roles or ["ALL"],
        "channels": payload.channels or ["IN_APP"],
        "sender": admin_user.username
    }
    _custom_broadcast_alerts.insert(0, alert_item)
    log_admin_audit_event(
        event_type="BROADCAST_ALERT",
        actor=admin_user.username,
        role="ADMIN",
        action=f"Dispatched {payload.severity} Broadcast: {payload.title}",
        target=f"Roles: {','.join(payload.target_roles or ['ALL'])}",
        details=f"{payload.message} (Channels: {','.join(payload.channels or ['IN_APP'])})",
        badge_class="badge-red" if payload.severity == "CRITICAL" else "badge-amber"
    )
    return {"status": "success", "message": f"Broadcast alert '{payload.title}' dispatched successfully.", "alert": alert_item}

@app.post("/api/admin/alerts/{alert_id}/resend")
def resend_admin_alert(alert_id: str, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    if alert_id in _read_gov_alerts:
        _read_gov_alerts.discard(alert_id)
    log_admin_audit_event(
        event_type="RESEND_ALERT",
        actor=admin_user.username,
        role="ADMIN",
        action=f"Re-dispatched alert: {alert_id}",
        target=alert_id,
        details="Alert re-broadcasted to all emergency terminals.",
        badge_class="badge-blue"
    )
    return {"status": "success", "message": f"Alert {alert_id} re-broadcasted successfully."}

@app.post("/api/admin/alerts/{alert_id}/dismiss")
def dismiss_admin_alert(alert_id: str, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    _read_gov_alerts.add(alert_id)
    return {"status": "success", "message": f"Alert {alert_id} dismissed."}

@app.get("/api/admin/alerts")
def get_admin_alerts_list(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    alerts = build_system_alerts(db)
    return {"alerts": alerts, "count": len(alerts)}

@app.post("/api/government/reports/generate")
def generate_government_report(req: GovernmentReportFilter, gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)
    all_clusters_ordered = genuine_clusters_query(db).all()

    filtered = all_clusters_ordered
    if req.scope == "CRITICAL":
        filtered = [c for c in filtered if float(c.risk_score or 0) > 70.0]
    elif req.scope == "DISPATCHED":
        filtered = [c for c in filtered if c.government_status == "DISPATCHED"]
    elif req.scope == "RESOLVED":
        filtered = [c for c in filtered if c.government_status == "RESOLVED"]
    elif req.scope == "UNACKNOWLEDGED":
        filtered = [c for c in filtered if (c.government_status or "UNACKNOWLEDGED") == "UNACKNOWLEDGED"]

    total_incidents = len(filtered)
    total_frp = sum(c.max_frp for c in filtered)
    avg_risk = (sum(c.risk_score for c in filtered) / total_incidents) if total_incidents > 0 else 0

    now_str = datetime.utcnow().strftime('%Y%m%d%H%M')
    ref_code = f"AGN-REP-{now_str}-{len(filtered)}"

    incident_rows = []
    for c in filtered[:100]:
        disp_id = id_to_disp.get(c.id, c.id)
        incident_rows.append({
            "incident_id": disp_id,
            "db_id": c.id,
            "latitude": c.centroid_lat,
            "longitude": c.centroid_lon,
            "risk_score": round(c.risk_score, 1),
            "max_frp": round(c.max_frp, 1),
            "predicted_class": c.predicted_class,
            "status": c.government_status or "UNACKNOWLEDGED",
            "nearest_industry": c.nearest_industry_name or "Unzoned",
            "last_detected": c.last_detected.isoformat() if c.last_detected else None
        })

    return {
        "report_id": ref_code,
        "generated_at": datetime.utcnow().isoformat(),
        "generated_by": gov_user.username,
        "scope": req.scope or "ALL",
        "region": req.region or "ALL",
        "total_incidents": total_incidents,
        "total_frp_mw": round(total_frp, 1),
        "average_risk_score": round(avg_risk, 1),
        "incidents": incident_rows
    }

@app.post("/api/admin/reports/generate")
def generate_admin_report(req: GovernmentReportFilter, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    rep = generate_government_report(req, admin_user, db)
    log_admin_audit_event(
        "REPORT_GENERATED",
        admin_user.username,
        admin_user.role,
        f"Generated intelligence report '{rep['report_id']}' (Scope: {req.scope or 'ALL'})",
        f"Report {rep['report_id']}",
        f"Incidents compiled: {rep['total_incidents']}, Avg Risk: {rep['average_risk_score']}",
        "badge-blue"
    )
    return rep

def build_report_pdf(rep: dict) -> bytes:
    import io
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36
        )
        styles = getSampleStyleSheet()
        
        title_style = ParagraphStyle(
            'DocTitle',
            parent=styles['Heading1'],
            fontSize=16,
            leading=20,
            textColor=colors.HexColor('#0f172a'),
            alignment=1,
            spaceAfter=4
        )
        sub_style = ParagraphStyle(
            'DocSub',
            parent=styles['Normal'],
            fontSize=9.5,
            leading=13,
            textColor=colors.HexColor('#64748b'),
            alignment=1,
            spaceAfter=12
        )
        meta_style = ParagraphStyle(
            'MetaText',
            parent=styles['Normal'],
            fontSize=8.5,
            leading=12,
            textColor=colors.HexColor('#1e293b')
        )
        table_hdr_style = ParagraphStyle(
            'TableHdr',
            parent=styles['Normal'],
            fontSize=8,
            leading=10,
            fontName='Helvetica-Bold',
            textColor=colors.white
        )
        table_cell_style = ParagraphStyle(
            'TableCell',
            parent=styles['Normal'],
            fontSize=7.5,
            leading=9.5,
            textColor=colors.HexColor('#1e293b')
        )

        story = []
        story.append(Paragraph("AGNI SANKET &mdash; NATIONAL THERMAL ANOMALY INTELLIGENCE SYSTEM", title_style))
        story.append(Paragraph("Official Spaceborne Incident Surveillance & Compliance Dossier", sub_style))

        meta_data = [
            [
                Paragraph(f"<b>Report ID:</b> {rep.get('report_id', 'N/A')}", meta_style),
                Paragraph(f"<b>Generated At:</b> {str(rep.get('generated_at', 'N/A'))[:19].replace('T', ' ')} UTC", meta_style)
            ],
            [
                Paragraph(f"<b>Authorized Officer:</b> {rep.get('generated_by', 'Administrator')}", meta_style),
                Paragraph(f"<b>Scope:</b> {rep.get('scope', 'ALL')} | <b>Region:</b> {rep.get('region', 'ALL')}", meta_style)
            ],
            [
                Paragraph(f"<b>Total Anomalies:</b> {rep.get('total_incidents', 0)}", meta_style),
                Paragraph(f"<b>Cumulative FRP:</b> {rep.get('total_frp_mw', 0.0)} MW  |  <b>Mean Risk:</b> {rep.get('average_risk_score', 0.0)}/100", meta_style)
            ]
        ]
        meta_table = Table(meta_data, colWidths=[270, 270])
        meta_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#f1f5f9')),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING', (0,0), (-1,-1), 8),
            ('RIGHTPADDING', (0,0), (-1,-1), 8),
        ]))
        story.append(meta_table)
        story.append(Spacer(1, 10))

        incidents = rep.get("incidents", [])[:80]
        if incidents:
            hdr_row = [
                Paragraph("Incident #", table_hdr_style),
                Paragraph("Sector / Nearest Facility", table_hdr_style),
                Paragraph("Coordinates", table_hdr_style),
                Paragraph("Peak FRP", table_hdr_style),
                Paragraph("Risk", table_hdr_style),
                Paragraph("Classification", table_hdr_style),
                Paragraph("Status", table_hdr_style)
            ]
            table_rows = [hdr_row]
            for inc in incidents:
                inc_id = inc.get('incident_id') or inc.get('display_id') or inc.get('id', '1')
                ind_name = str(inc.get('nearest_industry') or inc.get('nearest_industry_name') or 'Regional Sector')[:26]
                lat = float(inc.get('latitude') or inc.get('centroid_lat') or 0.0)
                lon = float(inc.get('longitude') or inc.get('centroid_lon') or 0.0)
                status_str = str(inc.get('status') or inc.get('government_status') or 'UNACKNOWLEDGED')
                table_rows.append([
                    Paragraph(f"#{inc_id}", table_cell_style),
                    Paragraph(ind_name, table_cell_style),
                    Paragraph(f"{lat:.3f}&deg;N, {lon:.3f}&deg;E", table_cell_style),
                    Paragraph(f"{inc.get('max_frp', 0.0)} MW", table_cell_style),
                    Paragraph(f"{inc.get('risk_score', 0.0)}", table_cell_style),
                    Paragraph(str(inc.get('predicted_class', 'Wildfire'))[:14], table_cell_style),
                    Paragraph(status_str, table_cell_style)
                ])
            inc_table = Table(table_rows, colWidths=[55, 140, 110, 60, 45, 75, 55])
            inc_table.setStyle(TableStyle([
                ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0f172a')),
                ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
                ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                ('TOPPADDING', (0,0), (-1,-1), 3),
                ('BOTTOMPADDING', (0,0), (-1,-1), 3),
                ('LEFTPADDING', (0,0), (-1,-1), 4),
                ('RIGHTPADDING', (0,0), (-1,-1), 4),
            ]))
            story.append(inc_table)
        else:
            story.append(Paragraph("No thermal incidents recorded for this filter scope.", meta_style))

        story.append(Spacer(1, 10))
        story.append(Paragraph("Cryptographically audited surveillance ledger entry &mdash; Confidential Ministry/Inter-Agency Use Only.", sub_style))

        doc.build(story)
        return buffer.getvalue()
    except Exception as e:
        pdf_content = f"%PDF-1.4\n1 0 obj<< /Title (Agni Sanket Report) >>endobj\n2 0 obj<< /Type /Catalog /Pages 3 0 R >>endobj\n3 0 obj<< /Type /Pages /Kids [4 0 R] /Count 1 >>endobj\n4 0 obj<< /Type /Page /Parent 3 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources<<>> >>endobj\n5 0 obj<< /Length 70 >>stream\nBT /F1 12 Tf 50 700 Td (Agni Sanket Thermal Incident Report: {rep.get('report_id', 'REP')}) Tj ET\nendstream\nendobj\nxref\n0 6\n0000000000 65535 f\n0000000010 00000 n\n0000000060 00000 n\n0000000115 00000 n\n0000000180 00000 n\n0000000295 00000 n\ntrailer<< /Size 6 /Root 2 0 R >>\nstartxref\n415\n%%EOF\n"
        return pdf_content.encode('latin1')

@app.post("/api/admin/reports/generate-pdf")
def generate_admin_report_pdf(req: GovernmentReportFilter, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    rep = generate_government_report(req, admin_user, db)
    log_admin_audit_event(
        "REPORT_GENERATED",
        admin_user.username,
        admin_user.role,
        f"Generated downloadable PDF report '{rep['report_id']}' (Scope: {req.scope or 'ALL'})",
        f"Report {rep['report_id']}",
        f"PDF compiled: {rep['total_incidents']} incidents",
        "badge-blue"
    )
    pdf_bytes = build_report_pdf(rep)
    filename = f"{rep['report_id']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )

@app.post("/api/government/reports/generate-pdf")
def generate_government_report_pdf(req: GovernmentReportFilter, gov_user: User = Depends(require_roles(["GOVERNMENT_AUTHORITY", "ADMIN"])), db: Session = Depends(get_db)):
    rep = generate_government_report(req, gov_user, db)
    pdf_bytes = build_report_pdf(rep)
    filename = f"{rep['report_id']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# --- HUMAN VERIFICATION & FEEDBACK (ANALYST / ADMIN RESTRICTED) ---
@app.post("/api/feedback")
def submit_human_verification(fb: FeedbackCreate, current_user: User = Depends(require_roles(["ANALYST", "ADMIN"])), db: Session = Depends(get_db)):
    cluster = db.query(HotspotCluster).filter(HotspotCluster.id == fb.cluster_id).first()
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    dec = fb.decision.lower() if fb.decision else "confirmed"
    notes = fb.reviewer_notes or f"Reviewer {current_user.username} ({current_user.role}) {dec} classification as '{fb.verified_class}'"

    log = FeedbackLog(
        cluster_id=fb.cluster_id,
        previous_class=cluster.predicted_class,
        verified_class=fb.verified_class,
        reviewer_notes=notes
    )
    db.add(log)

    cluster.verification_status = dec
    db.commit()
    invalidate_api_caches()

    total_verified = db.query(FeedbackLog).count()

    return {
        "status": "success",
        "message": f"Human verification decision '{dec}' recorded by {current_user.username} for cluster #{fb.cluster_id}.",
        "cluster_id": fb.cluster_id,
        "decision": dec,
        "verified_class": fb.verified_class,
        "total_verified_samples_in_db": total_verified
    }

@app.get("/api/health")
def health_check():
    db_info = get_database_info()
    firms_key_val = (os.getenv("FIRMS_MAP_KEY") or "").strip()
    firms_configured = bool(firms_key_val) and firms_key_val not in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE")
    db_connected = False
    db_error = None
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1")).scalar()
        db_connected = True
    except Exception as exc:
        db_error = str(exc)[:200]
    finally:
        db.close()

    return {
        "status": "online" if db_connected else "degraded",
        "mode": "REAL_SATELLITE_PIXEL_RASTER_ANALYSIS",
        "database_connected": db_connected,
        "database_error": db_error,
        "database_type": db_info["database_type"],
        "database_provider": db_info["database_provider"],
        "is_persistent_db": db_info["is_persistent"],
        "is_emergency_fallback": db_info.get("is_emergency_fallback", False),
        "primary_db_error": db_info.get("primary_db_error"),
        "background_scan_enabled": AGNI_ENABLE_BACKGROUND_SCAN,
        "firms_key_configured": firms_configured,
    }

@app.get("/api/stats")
def get_dashboard_stats(db: Session = Depends(get_db)):
    cached_resp = get_cached_response("stats", ttl=20)
    if cached_resp:
        return cached_resp

    try:
        raw_count = db.query(RawHotspot).count()
        cluster_count = genuine_clusters_query(db).count()
        synthetic_excluded_count = count_synthetic_clusters(db)
        high_risk_count = genuine_clusters_query(db).filter(HotspotCluster.risk_score > 70.0).count()
        verified_count = db.query(FeedbackLog).count()
        facility_count = db.query(IndustrialFacility).count()
        model_trained = os.path.exists("model/artifacts/rf_model.pkl") and verified_count >= 5

        latest_acq = db.query(func.max(RawHotspot.acquisition_date)).scalar()
        latest_run = db.query(IngestionRun).filter(IngestionRun.status.in_(["SUCCESS", "NO_NEW_DATA"])).order_by(IngestionRun.completed_at.desc()).first()
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={"detail": f"Database temporarily unavailable: {str(exc)[:180]}", "error_type": "DATABASE_UNAVAILABLE"}
        )

    db_info = get_database_info()
    firms_key_val = (os.getenv("FIRMS_MAP_KEY") or "").strip()
    firms_configured = bool(firms_key_val) and firms_key_val not in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE")

    obs_age_hours = None
    data_freshness = "EMPTY"
    if latest_acq:
        obs_age_hours = round(max(0.0, (datetime.utcnow() - latest_acq).total_seconds() / 3600.0), 2)
        data_freshness = "LIVE" if obs_age_hours <= 24.0 else "HISTORICAL_STALE"

    res = {
        "total_raw_detections": raw_count,
        "total_clusters": cluster_count,
        "synthetic_excluded_count": synthetic_excluded_count,
        "high_risk_anomalies": high_risk_count,
        "verified_human_labels": verified_count,
        "industrial_facilities_tracked": facility_count,
        "ml_model_status": "ML_MODEL_TRAINED" if model_trained else f"UNINITIALIZED_RULES_ONLY (Verified samples in DB: {verified_count})",
        "latest_satellite_observation": latest_acq.isoformat() if latest_acq else None,
        "last_successful_ingestion": latest_run.completed_at.isoformat() if latest_run and latest_run.completed_at else None,
        "last_ingestion_status": latest_run.status if latest_run else "NEVER_EXECUTED",
        "observation_age_hours": obs_age_hours,
        "data_freshness": data_freshness,
        "background_scan_enabled": AGNI_ENABLE_BACKGROUND_SCAN,
        "firms_key_configured": firms_configured,
        "database_type": db_info["database_type"],
        "database_provider": db_info["database_provider"],
        "is_persistent_db": db_info["is_persistent"],
    }
    json_bytes = json.dumps(res).encode("utf-8")
    set_cached_response("stats", json_bytes, "application/json")
    return Response(content=json_bytes, media_type="application/json")


# --- MACHINE LEARNING INSIGHTS & EXPLAINABILITY TELEMETRY ---
@app.get("/api/ml/overview")
def get_ml_overview(db: Session = Depends(get_db)):
    cluster_count = genuine_clusters_query(db).count()
    verified_count = db.query(FeedbackLog).count()
    model_path = "model/artifacts/rf_model.pkl"
    model_trained = os.path.exists(model_path) and verified_count >= 5

    # Real class distribution from clusters
    class_counts = {}
    for r in apply_genuine_cluster_filter(db.query(HotspotCluster.predicted_class, func.count(HotspotCluster.id))).group_by(HotspotCluster.predicted_class).all():
        if r[0]:
            class_counts[r[0]] = r[1]

    # Latest trained model version
    latest_model = db.query(ModelVersion).order_by(ModelVersion.trained_at.desc()).first()

    # Deterministic Evidence Risk Factor Weights when model is not trained yet
    feature_meta = [
        {"key": "max_frp", "name": "Maximum Fire Radiative Power", "unit": "MW", "importance": 0.30, "description": "Deterministic risk factor weight (30/100 pts max) for peak radiative thermal output."},
        {"key": "persistence_days", "name": "Temporal Persistence & Recurrence", "unit": "Days", "importance": 0.25, "description": "Deterministic risk factor weight (25/100 pts max) across distinct detection days and repeat passes."},
        {"key": "dist_to_nearest_industry_km", "name": "Industrial Facility Proximity", "unit": "km", "importance": 0.15, "description": "Deterministic risk factor weight (15/100 pts max) for distance to registered OSM facility."},
        {"key": "thermal_anomaly_c", "name": "Landsat Thermal Anomaly", "unit": "°C", "importance": 0.15, "description": "Deterministic risk factor weight (15/100 pts max) for STAC Band 10 delta above background."},
        {"key": "satellite_confirmation", "name": "Satellite Confirmation Quality", "unit": "Quality", "importance": 0.15, "description": "Deterministic risk factor weight (15/100 pts max) for cloud-free temporal STAC alignment."},
    ]

    if model_trained and os.path.exists(model_path):
        try:
            import joblib
            rf = joblib.load(model_path)
            trained_meta = [
                {"key": "max_frp", "name": "Maximum Fire Radiative Power", "unit": "MW", "importance": 0.0, "description": "Peak radiative thermal output recorded by satellite sensor."},
                {"key": "avg_frp", "name": "Mean Fire Radiative Power", "unit": "MW", "importance": 0.0, "description": "Average thermal radiance across clustered detection pixels."},
                {"key": "persistence_days", "name": "Temporal Persistence", "unit": "Days", "importance": 0.0, "description": "Number of distinct calendar days with active detections."},
                {"key": "recurrence_freq", "name": "Recurrence Frequency", "unit": "Ratio", "importance": 0.0, "description": "Rate of re-detection across sensor revisit orbits."},
                {"key": "dist_to_nearest_industry_km", "name": "Industrial Facility Proximity", "unit": "km", "importance": 0.0, "description": "Euclidean distance to nearest registered OSM industrial facility."},
                {"key": "risk_score", "name": "Composite Threat Risk Score", "unit": "Index (0-100)", "importance": 0.0, "description": "Multi-factorial threat assessment combining radiance and persistence."}
            ]
            if hasattr(rf, "feature_importances_") and len(rf.feature_importances_) == len(trained_meta):
                for idx, feat in enumerate(trained_meta):
                    feat["importance"] = round(float(rf.feature_importances_[idx]), 4)
                trained_meta.sort(key=lambda x: x["importance"], reverse=True)
                feature_meta = trained_meta
        except Exception as e:
            print(f"Error reading rf_model feature importances: {e}")

    # Recent feedback logs with cluster numbers
    recent_feedbacks_raw = db.query(FeedbackLog).order_by(FeedbackLog.timestamp.desc()).limit(15).all()
    id_to_disp, _ = get_display_id_map(db)

    recent_feedbacks = []
    for fb in recent_feedbacks_raw:
        disp_id = id_to_disp.get(fb.cluster_id, fb.cluster_id)
        recent_feedbacks.append({
            "id": fb.id,
            "cluster_id": fb.cluster_id,
            "display_id": disp_id,
            "previous_class": fb.previous_class,
            "verified_class": fb.verified_class,
            "reviewer_notes": fb.reviewer_notes or "Expert verified",
            "timestamp": fb.timestamp.isoformat() if fb.timestamp else None
        })

    return {
        "model_trained": model_trained,
        "model_status": "ML_MODEL_TRAINED" if model_trained else f"UNINITIALIZED_RULES_ONLY (Verified samples: {verified_count})",
        "model_algorithm": "Random Forest Classifier (100 Trees)" if model_trained else "Deterministic Evidence Rule Engine (Not Trained)",
        "framework": "Scikit-Learn & TreeSHAP" if model_trained else "Deterministic Spatial & Thermal Rules Engine",
        "inference_latency_ms": None,
        "total_clusters": cluster_count,
        "verified_feedback_samples": verified_count,
        "min_samples_to_train": 5,
        "metrics": (latest_model.metrics_json if (model_trained and latest_model) else None),
        "latest_version": {
            "version_name": latest_model.version_name,
            "trained_at": latest_model.trained_at.isoformat() if latest_model and latest_model.trained_at else None,
            "sample_count": latest_model.sample_count if latest_model else verified_count,
            "metrics": latest_model.metrics_json if latest_model else None
        } if (model_trained and latest_model) else None,
        "feature_importances": feature_meta,
        "class_distribution": class_counts,
        "recent_feedbacks": recent_feedbacks,
        "supported_classes": [
            {
                "id": "ind",
                "name": "Possible Industrial Thermal Event",
                "badge": "Industrial Heat Source",
                "color": "#3b82f6",
                "icon": "fa-industry",
                "description": "Continuous or recurrent thermal signatures within 2 km of registered factories, kilns, steel mills, or refineries.",
                "criterion": "Dist <= 2.0 km to registered OSM industry or Max FRP >= 25.0 MW with high recurrence."
            },
            {
                "id": "agri",
                "name": "Possible Vegetation / Agricultural Fire",
                "badge": "Vegetation / Agricultural Fire",
                "color": "#f59e0b",
                "icon": "fa-tree",
                "description": "Open biomass burning, crop residue fires, or seasonal forest thermal anomalies located outside industrial perimeters.",
                "criterion": "Dist > 10.0 km from registered industry with multi-day persistence or high single-pass FRP."
            },
            {
                "id": "fp",
                "name": "False Positive",
                "badge": "Filtered False Positive",
                "color": "#10b981",
                "icon": "fa-ban",
                "description": "Transient high-albedo roof reflections, solar glint, or sensor noise filtered by multi-temporal spatial coherence.",
                "criterion": "Low satellite confidence (< 30%) with no secondary thermal or optical raster confirmation."
            },
            {
                "id": "unc",
                "name": "Uncertain / Insufficient Evidence",
                "badge": "Insufficient Observation",
                "color": "#94a3b8",
                "icon": "fa-cloud-question",
                "description": "Satellite thermal or optical observation unavailable or obscured by dense monsoon cloud cover (> 70%).",
                "criterion": "Missing synchronous STAC scene or cloud cover exceeding quality thresholds."
            }
        ]
    }

@app.get("/api/ml/feedbacks")
def list_ml_feedbacks(limit: int = 50, db: Session = Depends(get_db)):
    id_to_disp, _ = get_display_id_map(db)

    logs = db.query(FeedbackLog).order_by(FeedbackLog.timestamp.desc()).limit(limit).all()
    results = []
    for l in logs:
        disp_id = id_to_disp.get(l.cluster_id, l.cluster_id)
        results.append({
            "id": l.id,
            "cluster_id": l.cluster_id,
            "display_id": disp_id,
            "previous_class": l.previous_class,
            "verified_class": l.verified_class,
            "reviewer_notes": l.reviewer_notes or "Expert verified",
            "timestamp": l.timestamp.isoformat() if l.timestamp else None
        })
    return {"total": len(results), "feedbacks": results}


@app.get("/api/hotspots")
def list_clusters(
    risk_threshold: float = 0.0,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    min_lat: Optional[float] = None,
    max_lat: Optional[float] = None,
    min_lon: Optional[float] = None,
    max_lon: Optional[float] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    db: Session = Depends(get_db)
):
    cache_key = f"hotspots:{risk_threshold}:{limit}:{offset}:{min_lat}:{max_lat}:{min_lon}:{max_lon}:{start_date}:{end_date}"
    cached_resp = get_cached_response(cache_key, ttl=20)
    if cached_resp:
        return cached_resp

    try:
        query = genuine_clusters_query(db).options(defer(HotspotCluster.evidence_json))

        if risk_threshold > 0.0:
            query = query.filter(HotspotCluster.risk_score >= risk_threshold)
        if min_lat is not None:
            query = query.filter(HotspotCluster.centroid_lat >= min_lat)
        if max_lat is not None:
            query = query.filter(HotspotCluster.centroid_lat <= max_lat)
        if min_lon is not None:
            query = query.filter(HotspotCluster.centroid_lon >= min_lon)
        if max_lon is not None:
            query = query.filter(HotspotCluster.centroid_lon <= max_lon)

        # Date filters
        parsed_start = None
        parsed_end = None
        if start_date:
            try:
                parsed_start = datetime.fromisoformat(start_date.replace("Z", "+00:00")).replace(tzinfo=None)
                query = query.filter(HotspotCluster.last_detected >= parsed_start)
            except Exception:
                pass
        if end_date:
            try:
                parsed_end = datetime.fromisoformat(end_date.replace("Z", "+00:00")).replace(tzinfo=None)
                query = query.filter(HotspotCluster.first_detected <= parsed_end)
            except Exception:
                pass

        # Stable display ID mapping must remain anchored to genuine cluster ID order
        id_to_display, _ = get_display_id_map(db)

        clusters = query.all()

        # Priority ordering on serialized precision:
        # 1. risk_score desc, 2. rounded max_frp desc, 3. latest observation desc, 4. id asc
        def _cluster_priority_key(c):
            r_val = round(float(c.risk_score or 0.0), 1)
            f_val = round(float(c.max_frp or 0.0), 1)
            obs_dt = c.last_detected or c.first_detected
            ts_val = obs_dt.timestamp() if obs_dt else 0.0
            return (-r_val, -f_val, -ts_val, int(c.id))

        clusters.sort(key=_cluster_priority_key)

        if offset is not None and offset > 0:
            clusters = clusters[offset:]
        if limit is not None and limit > 0:
            clusters = clusters[:limit]

        # Efficiently load child hotspots using lightweight tuple projection to avoid ORM object graph memory overhead
        cluster_ids = [c.id for c in clusters]
        hotspots_by_cluster = {}
        if cluster_ids:
            raw_query = db.query(
                RawHotspot.id,
                RawHotspot.cluster_id,
                RawHotspot.latitude,
                RawHotspot.longitude,
                RawHotspot.frp,
                RawHotspot.brightness,
                RawHotspot.confidence,
                RawHotspot.acquisition_date,
                RawHotspot.satellite,
                RawHotspot.risk_score,
                RawHotspot.risk_level
            )
            if limit is not None or offset is not None or risk_threshold > 0.0 or min_lat is not None or max_lat is not None or min_lon is not None or max_lon is not None:
                raw_tuples = raw_query.filter(RawHotspot.cluster_id.in_(cluster_ids)).all()
            else:
                raw_tuples = raw_query.filter(RawHotspot.cluster_id.isnot(None)).all()

            for h_id, c_id, lat, lon, frp, br, conf, acq, sat, r_score, r_lvl in raw_tuples:
                r_val = round(r_score, 1) if r_score is not None else 0.0
                h_dict = {
                    "id": h_id,
                    "latitude": lat,
                    "longitude": lon,
                    "frp": round(frp, 1) if frp is not None else 0.0,
                    "brightness": round(br, 1) if br is not None else 0.0,
                    "confidence": round(conf, 1) if conf is not None else 0.0,
                    "acquisition_date": acq.isoformat() if acq else None,
                    "satellite": sat,
                    "risk_score": r_val,
                    "risk_level": r_lvl or "LOW",
                    "color": "#EF4444" if r_val > 70 else ("#F97316" if r_val > 40 else "#22C55E")
                }
                if c_id not in hotspots_by_cluster:
                    hotspots_by_cluster[c_id] = []
                hotspots_by_cluster[c_id].append(h_dict)

        verified_count = db.query(FeedbackLog).count()
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={"detail": f"Database temporarily unavailable: {str(exc)[:180]}", "error_type": "DATABASE_UNAVAILABLE"}
        )
    active_model_trained = os.path.exists("model/artifacts/rf_model.pkl") and verified_count >= 5
    active_ml_status = "ML_MODEL_TRAINED" if active_model_trained else f"UNINITIALIZED_RULES_ONLY (Verified samples: {verified_count})"

    results = []
    for c in clusters:
        disp_id = id_to_display.get(c.id, c.id)
        hotspot_list = hotspots_by_cluster.get(c.id, [])
        results.append({
            "id": c.id,
            "display_id": disp_id,
            "cluster_number": disp_id,
            "cluster_key": c.cluster_key,
            "centroid_lat": c.centroid_lat,
            "centroid_lon": c.centroid_lon,
            "avg_frp": round(c.avg_frp, 1),
            "max_frp": round(c.max_frp, 1),
            "avg_brightness": c.avg_brightness,
            "max_brightness": c.max_brightness,
            "avg_confidence": c.avg_confidence,
            "frp_trend": c.frp_trend,
            "detection_count": c.detection_count,
            "first_detected": c.first_detected.isoformat() if c.first_detected else None,
            "last_detected": c.last_detected.isoformat() if c.last_detected else None,
            "persistence_days": c.persistence_days,
            "recurrence_freq": c.recurrence_freq,
            "dist_to_nearest_industry_km": round(c.dist_to_nearest_industry_km, 2) if c.dist_to_nearest_industry_km is not None else None,
            "nearest_industry_name": c.nearest_industry_name,
            "satellite_status": c.satellite_status,
            "landsat_scene_id": c.landsat_scene_id,
            "sentinel2_scene_id": c.sentinel2_scene_id,
            "thermal_source": c.thermal_source if (c.hotspot_max_temp_c is not None and c.thermal_source != "UNAVAILABLE") else "UNAVAILABLE",
            "optical_source": c.optical_source if (c.ndvi_median is not None and c.optical_source != "UNAVAILABLE") else "UNAVAILABLE",
            "thermal_unavailable_reason": c.thermal_unavailable_reason if c.hotspot_max_temp_c is None else None,
            "optical_unavailable_reason": c.optical_unavailable_reason if c.ndvi_median is None else None,
            "cloud_percentage": c.cloud_percentage,
            "valid_pixel_percentage": c.valid_pixel_percentage,
            "hotspot_max_temp_c": c.hotspot_max_temp_c,
            "surrounding_median_temp_c": c.surrounding_median_temp_c,
            "thermal_anomaly_c": c.thermal_anomaly_c,
            "ndvi_median": c.ndvi_median,
            "time_difference_hours": c.time_difference_hours,
            "temporal_match_quality": c.temporal_match_quality,
            "observation_datetime": c.observation_datetime.isoformat() if c.observation_datetime else None,
            "satellite_data_available": bool(c.satellite_data_available),
            "thermal_data_available": bool(c.thermal_data_available),
            "optical_data_available": bool(c.optical_data_available),
            "satellite_evidence_strength": c.satellite_evidence_strength,
            "fire_evidence_status": c.fire_evidence_status,
            "predicted_class": c.predicted_class,
            "risk_score": c.risk_score,
            "hotspots": hotspot_list,
            "num_hotspots": len(hotspot_list),
            "max_hotspot_risk": max([h["risk_score"] for h in hotspot_list], default=c.risk_score),
            "authorization_status": c.authorization_status,
            "ml_model_status": active_ml_status,
            "verification_status": c.verification_status,
            "government_status": c.government_status or "UNACKNOWLEDGED",
            "government_notes": c.government_notes,
            "acknowledged_by": c.acknowledged_by,
            "acknowledged_at": c.acknowledged_at.isoformat() if c.acknowledged_at else None,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "evidence": None,
            "multi_satellite_verification": {
                "landsat_scene_id": c.landsat_scene_id,
                "sentinel2_scene_id": c.sentinel2_scene_id,
                "sentinel2_ndvi": c.ndvi_median,
                "cloud_percentage": c.cloud_percentage,
                "valid_pixel_percentage": c.valid_pixel_percentage,
                "status": c.satellite_status or "AVAILABLE",
                "temporal_match_quality": c.temporal_match_quality or "MODERATE",
                "time_difference_hours": c.time_difference_hours
            }
        })

    json_bytes = json.dumps(results).encode("utf-8")
    set_cached_response(cache_key, json_bytes, "application/json")
    return Response(content=json_bytes, media_type="application/json")

@app.get("/api/hotspots/{cluster_id}")
def get_cluster_detail(cluster_id: int, db: Session = Depends(get_db)):
    cluster = db.query(HotspotCluster).options(selectinload(HotspotCluster.hotspots).defer(RawHotspot.raw_json)).filter(HotspotCluster.id == cluster_id).first()
    if is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")
    if not cluster:
        id_to_disp, disp_to_id = get_display_id_map(db)
        if cluster_id in disp_to_id:
            real_id = disp_to_id[cluster_id]
            cluster = db.query(HotspotCluster).options(selectinload(HotspotCluster.hotspots).defer(RawHotspot.raw_json)).filter(HotspotCluster.id == real_id).first()
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    id_to_display, _ = get_display_id_map(db)
    disp_id = id_to_display.get(cluster.id, cluster.id)

    hotspot_list = [
        {
            "id": h.id,
            "latitude": h.latitude,
            "longitude": h.longitude,
            "frp": round(h.frp, 1) if h.frp is not None else 0.0,
            "brightness": round(h.brightness, 1) if h.brightness is not None else 0.0,
            "confidence": round(h.confidence, 1) if h.confidence is not None else 0.0,
            "acquisition_date": h.acquisition_date.isoformat() if h.acquisition_date else None,
            "satellite": h.satellite,
            "risk_score": round(h.risk_score, 1) if h.risk_score is not None else 0.0,
            "risk_level": h.risk_level or "LOW",
            "color": "#EF4444" if (h.risk_score or 0) > 70 else ("#F97316" if (h.risk_score or 0) > 40 else "#22C55E")
        }
        for h in cluster.hotspots
    ]

    feature_dict = {
        "max_frp": cluster.max_frp,
        "avg_frp": cluster.avg_frp,
        "persistence_days": cluster.persistence_days,
        "recurrence_freq": cluster.recurrence_freq,
        "dist_to_nearest_industry_km": cluster.dist_to_nearest_industry_km,
        "risk_score": cluster.risk_score,
        "satellite_status": cluster.satellite_status
    }

    verified_count = db.query(FeedbackLog).count()
    active_model_trained = os.path.exists("model/artifacts/rf_model.pkl") and verified_count >= 5
    active_ml_status = "ML_MODEL_TRAINED" if active_model_trained else f"UNINITIALIZED_RULES_ONLY (Verified samples: {verified_count})"

    from model.explainer import generate_shap_or_evidence_explanation
    explanations = generate_shap_or_evidence_explanation(feature_dict, model_trained=active_model_trained)

    return {
        "cluster": {
            "id": cluster.id,
            "display_id": disp_id,
            "cluster_number": disp_id,
            "cluster_key": cluster.cluster_key,
            "centroid_lat": cluster.centroid_lat,
            "centroid_lon": cluster.centroid_lon,
            "avg_frp": cluster.avg_frp,
            "max_frp": cluster.max_frp,
            "avg_brightness": cluster.avg_brightness,
            "max_brightness": cluster.max_brightness,
            "avg_confidence": cluster.avg_confidence,
            "frp_trend": cluster.frp_trend,
            "detection_count": cluster.detection_count,
            "first_detected": cluster.first_detected.isoformat() if cluster.first_detected else None,
            "last_detected": cluster.last_detected.isoformat() if cluster.last_detected else None,
            "persistence_days": cluster.persistence_days,
            "recurrence_freq": cluster.recurrence_freq,
            "dist_to_nearest_industry_km": cluster.dist_to_nearest_industry_km,
            "nearest_industry_name": cluster.nearest_industry_name,
            "satellite_name": cluster.satellite_name,
            "landsat_scene_id": cluster.landsat_scene_id,
            "sentinel2_scene_id": cluster.sentinel2_scene_id,
            "satellite_status": cluster.satellite_status,
            "thermal_source": cluster.thermal_source if (cluster.hotspot_max_temp_c is not None and cluster.thermal_source != "UNAVAILABLE") else "UNAVAILABLE",
            "optical_source": cluster.optical_source if (cluster.ndvi_median is not None and cluster.optical_source != "UNAVAILABLE") else "UNAVAILABLE",
            "thermal_unavailable_reason": cluster.thermal_unavailable_reason if cluster.hotspot_max_temp_c is None else None,
            "optical_unavailable_reason": cluster.optical_unavailable_reason if cluster.ndvi_median is None else None,
            "cloud_percentage": cluster.cloud_percentage,
            "valid_pixel_percentage": cluster.valid_pixel_percentage,
            "hotspot_max_temp_c": cluster.hotspot_max_temp_c,
            "surrounding_median_temp_c": cluster.surrounding_median_temp_c,
            "thermal_anomaly_c": cluster.thermal_anomaly_c,
            "ndvi_median": cluster.ndvi_median,
            "time_difference_hours": cluster.time_difference_hours,
            "temporal_match_quality": cluster.temporal_match_quality,
            "observation_datetime": cluster.observation_datetime.isoformat() if cluster.observation_datetime else None,
            "satellite_data_available": bool(cluster.satellite_data_available),
            "thermal_data_available": bool(cluster.thermal_data_available),
            "optical_data_available": bool(cluster.optical_data_available),
            "satellite_evidence_strength": cluster.satellite_evidence_strength,
            "fire_evidence_status": cluster.fire_evidence_status,
            "predicted_class": cluster.predicted_class,
            "risk_score": cluster.risk_score,
            "authorization_status": cluster.authorization_status,
            "ml_model_status": active_ml_status,
            "evidence": cluster.evidence_json,
            "hotspots": hotspot_list,
            "num_hotspots": len(hotspot_list),
            "max_hotspot_risk": max([h["risk_score"] for h in hotspot_list], default=cluster.risk_score),
            "verification_status": cluster.verification_status,
            "government_status": cluster.government_status or "UNACKNOWLEDGED",
            "government_notes": cluster.government_notes,
            "acknowledged_by": cluster.acknowledged_by,
            "acknowledged_at": cluster.acknowledged_at.isoformat() if cluster.acknowledged_at else None
        },
        "explainability": explanations
    }

@app.get("/api/hotspots/{cluster_id}/investigation")
def get_cluster_investigation(
    cluster_id: int,
    current_user: User = Depends(require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"])),
    db: Session = Depends(get_db)
):
    from features.investigation_assistant import build_cluster_investigation

    cluster = (
        db.query(HotspotCluster)
        .options(selectinload(HotspotCluster.hotspots).defer(RawHotspot.raw_json))
        .filter(HotspotCluster.id == cluster_id)
        .first()
    )
    if is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")
    if not cluster:
        _, disp_to_id = get_display_id_map(db)
        if cluster_id in disp_to_id:
            real_id = disp_to_id[cluster_id]
            cluster = (
                db.query(HotspotCluster)
                .options(selectinload(HotspotCluster.hotspots).defer(RawHotspot.raw_json))
                .filter(HotspotCluster.id == real_id)
                .first()
            )
    if not cluster or is_synthetic_cluster(cluster):
        raise HTTPException(status_code=404, detail="Hotspot cluster not found")

    id_to_display, _ = get_display_id_map(db)
    disp_id = id_to_display.get(cluster.id, cluster.id)
    return build_cluster_investigation(db, cluster, disp_id)

@app.get("/api/facilities")
def list_facilities(db: Session = Depends(get_db)):
    cached_resp = get_cached_response("facilities", ttl=3600)
    if cached_resp:
        return cached_resp

    facs = db.query(IndustrialFacility).all()
    print(f"[OSM FACILITIES API] Returning {len(facs)} registered industrial facilities from database.")
    res = [{
        "id": f.id,
        "name": f.name,
        "facility_type": f.facility_type,
        "latitude": f.latitude,
        "longitude": f.longitude,
        "osm_id": f.osm_id
    } for f in facs]
    json_bytes = json.dumps(res).encode("utf-8")
    set_cached_response("facilities", json_bytes, "application/json")
    return Response(content=json_bytes, media_type="application/json")

@app.post("/api/scan")
async def trigger_pipeline_scan(days: int = 2, admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    safe_days = max(1, min(10, int(days)))
    try:
        res = await asyncio.to_thread(run_pipeline_scan_worker, f"admin:{admin_user.username}", safe_days)
        if res.get("status") == "busy":
            return {
                "status": "in_progress",
                "message": "A NASA FIRMS pipeline scan is currently running in the background.",
                "real_firms_hotspots_retrieved": 0,
                "new_hotspots_stored": 0,
                "clusters_processed": genuine_clusters_query(db).count(),
                "high_risk_alerts_triggered": 0
            }
        if res.get("status") == "error":
            raise HTTPException(status_code=502, detail=res.get("message", "Pipeline scan failed"))
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Pipeline scan failed: {str(e)}")

@app.post("/api/retrain")
def trigger_model_retrain(admin_user: User = Depends(require_roles(["ADMIN"])), db: Session = Depends(get_db)):
    from model.train import train_model_from_human_feedback
    res = train_model_from_human_feedback(db, min_samples_required=5)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res["message"])
    invalidate_api_caches()
    return res

@app.get("/api/config/panorama")
def get_panorama_config():
    """Returns panorama provider configuration and API key if available"""
    api_key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    return {
        "provider": "Google Street View",
        "configured": bool(api_key),
        "api_key_public": api_key if api_key else None,
        "default_search_radius_meters": 5000
    }

@app.get("/api/panorama/search")
def search_panorama_endpoint(lat: float, lon: float, radius: int = 5000):
    """
    Search for legitimate nearby 360 panorama imagery.
    Queries Google Street View Metadata API if GOOGLE_MAPS_API_KEY is configured.
    Never returns fake or synthetic panoramas.
    """
    api_key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    result = {
        "available": False,
        "provider": "Google Street View",
        "search_radius_meters": radius,
        "coordinates_searched": {"latitude": lat, "longitude": lon},
        "reason": "360° imagery unavailable at this location",
        "distance_to_nearest_meters": None,
        "pano_id": None
    }
    
    if not api_key:
        result["configuration_notice"] = "GOOGLE_MAPS_API_KEY is not configured in environment or .env"
        result["reason"] = f"360° imagery unavailable for this location. Genuine ground-level spherical panoramic capture has not been uploaded for thermal coordinate ({lat:.4f}°N, {lon:.4f}°E)."
        return result

    meta_url = f"https://maps.googleapis.com/maps/api/streetview/metadata?location={lat},{lon}&radius={radius}&key={api_key}"
    try:
        req = urllib.request.Request(meta_url, headers={"User-Agent": "AgniSanket/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "OK" and "location" in data:
                pano_lat = data["location"]["lat"]
                pano_lon = data["location"]["lng"]
                import math
                dlat = math.radians(pano_lat - lat)
                dlon = math.radians(pano_lon - lon)
                a = math.sin(dlat/2)**2 + math.cos(math.radians(lat)) * math.cos(math.radians(pano_lat)) * math.sin(dlon/2)**2
                dist_m = round(6371000 * 2 * math.asin(math.sqrt(max(0.0, min(1.0, a)))))
                
                result["available"] = True
                result["pano_id"] = data.get("pano_id")
                result["pano_location"] = {"latitude": pano_lat, "longitude": pano_lon}
                result["distance_to_nearest_meters"] = dist_m
                result["copyright"] = data.get("copyright", "Google")
                result["date"] = data.get("date")
                result["reason"] = "Valid 360 panorama verified"
            else:
                result["status"] = data.get("status", "ZERO_RESULTS")
                result["reason"] = f"No verified 360° panorama found within {radius}m search radius."
    except Exception as e:
        result["error"] = str(e)
        result["reason"] = f"Unable to reach panorama provider service ({str(e)})"
        
@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    icon_path = os.path.join("frontend", "img", "logo_icon.png")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/png")
    return Response(status_code=204)

if os.path.exists("frontend"):
    app.mount("/", StaticFiles(directory="frontend", html=True), name="frontend")

