# Industrial Incident Investigation Assistant — Architecture & Integration Guide

## 1. Feature Overview
The **Industrial Incident Investigation Assistant** provides geospatial analysts, government officials, and administrators with an evidence-grounded, read-only investigation view for any genuine satellite-detected thermal cluster in **AgniSanket**.

It answers five operational questions directly from verified system data without claiming that satellite thermal detections automatically confirm an industrial fire:
1. **What exactly did the satellite detect?** — Separates cluster-level summaries from individual NASA FIRMS detections (`RawHotspot` rows), keeping FRP (`MW`) distinct from brightness temperature (`K`).
2. **Where and when was the thermal anomaly observed?** — Reports cluster centroid coordinates, constituent detection coordinates, UTC timestamps, and observation duration.
3. **Why did AgniSanket assign this risk score?** — Exposes the real 5-factor formula from `features/risk_engine.py` (`calculate_evidence_risk_score`), enforces the strict **High Risk: `risk_score > 70.0`** boundary, and flags limitations if a historical record differs from the current formula.
4. **Is the anomaly located near an industrial facility?** — Queries cached OpenStreetMap `IndustrialFacility` records (no live Overpass calls during investigation reads) to display facility name, type, distance, compass bearing/direction, or an explicit notice when no facility exists within 50 km.
5. **What should an analyst verify before escalating the incident?** — Produces deterministic, rule-based verification steps and a dynamic summary stating that the detection has not been independently confirmed as an industrial fire.

---

## 2. Tooling Transparency (IBM Bob & Session Notes)
- **AgniSanket Runtime**: The Investigation Assistant runs purely on AgniSanket's FastAPI backend, Neon PostgreSQL database, rule-based risk engine (`features/risk_engine.py`), and frontend HTML/CSS/JavaScript. It does **not** invoke IBM Bob as a live production inference service or chatbot.
- **Development Context**: This feature, its tests, and this documentation were implemented and verified in the IDE agent session (**Antigravity**). If you review, extend, or re-run checks inside **IBM Bob** for hackathon submission, append your IBM Bob session verification notes below rather than attributing unrun steps retroactively.

---

## 3. Files Added and Modified

| File | Change Type | Purpose |
|---|---|---|
| `features/investigation_assistant.py` | **Added** | Builds structured satellite evidence, risk explanation, OSM facility proximity, verification recommendations, and dynamic summary from existing ORM models and `calculate_evidence_risk_score`. |
| `api/main.py` | **Modified** | Added read-only `GET /api/hotspots/{cluster_id}/investigation` protected by `require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"])` with synthetic-cluster `404` filtering. |
| `frontend/index.html` | **Modified** | Added `#btn-drawer-investigate` in `#detail-drawer` and the non-blocking `#incident-investigation-panel` container with sections A–E. |
| `frontend/css/styles.css` | **Modified** | Added responsive desktop and mobile (`<= 768px`) styles for `.inv-assistant-panel` and `.btn-drawer-investigate` with no full-screen map-blocking backdrop. |
| `frontend/js/app.js` | **Modified** | Added `openInvestigationPanel`, `closeInvestigationPanel`, `renderInvestigationPanelPayload`, `renderInvestigationError`, popup trigger, `AbortController` timeout, duplicate-request guard, session-bounded cache, and logout cleanup. |
| `tests/test_investigation_assistant.py` | **Added** | Isolated `unittest` + Node.js harness covering valid/multi-observation/incomplete clusters, facility proximity/non-match, `69.9` / `70.0` / `70.1` boundaries, `404` synthetic/missing IDs, `401`/`403` RBAC, timeouts, caching, and mobile CSS. |
| `docs/IBM_BOB_INTEGRATION.md` | **Added** | Architecture, integration, verification, and demo guide. |

---

## 4. How the Feature Works

### Backend (`GET /api/hotspots/{cluster_id}/investigation`)
1. Authenticates the caller via `require_roles(["ANALYST", "GOVERNMENT_AUTHORITY", "ADMIN"])`.
2. Resolves `HotspotCluster` by primary key `id` (or `display_id` via `get_display_id_map(db)`), eagerly loading constituent `RawHotspot` rows with `RawHotspot.raw_json` deferred.
3. Rejects missing clusters and synthetic clusters (`is_synthetic_cluster`, e.g. `test_high_risk_key`) with `HTTP 404`.
4. Computes the 5-factor breakdown via `calculate_evidence_risk_score(...)` (`0–30` FRP, `0–25` persistence & recurrence, `0–15` Landsat thermal anomaly, `0–15` STAC confirmation, `0–15` OSM proximity) and checks strict `risk_score > 70.0`.
5. Enriches facility metadata and compass bearing from `evidence_json["osm_facility"]` or a bounded SQL window on `IndustrialFacility`.

### Frontend (`openInvestigationPanel` / `#incident-investigation-panel`)
- Fetches investigation JSON **only on explicit user click** (**Investigate Anomaly** button in the detail drawer or **Investigate** in a Leaflet cluster popup).
- Preserves Leaflet map panning/zooming/clicking while open (no blocking modal overlay) and preserves `selectedClusterId` when closed (`×` or `Escape`).
- Uses `AbortController` (`10s` timeout), in-flight request deduplication, and bounded in-memory caching without altering `AgniSanketCacheDB` IndexedDB hotspot storage.

---

## 5. Verification & Tests Performed
Run from the repository root:
```bash
python -m unittest tests.test_investigation_assistant -v
python -m unittest tests.test_production_integrity -v
python test_auth_and_rbac.py
node --check frontend/js/app.js && node --check frontend/js/config.js
```

---

## 6. 60-Second Hackathon Demo Walkthrough
1. **Sign in** to AgniSanket as an Analyst (`analyst1`) on the dashboard.
2. **Select any genuine hotspot cluster** on the Leaflet map or incident queue to open the right-hand detail drawer.
3. Click **Investigate Anomaly** in the drawer action bar (or **Investigate** in the map popup).
4. Walk judges through sections **A–E**:
   - **A. Satellite Evidence**: Point out NASA FIRMS individual detections listed separately from cluster averages/peaks.
   - **B. Risk Score Explanation**: Show exact rule-engine points (`0–100`) and the strict `risk_score > 70.0` High-Risk threshold.
   - **C. Industrial Proximity Analysis**: Show the nearest OpenStreetMap facility, distance, and compass direction (or explicit non-match notice).
   - **D & E. Recommendations & Summary**: Highlight the evidence-based verification checklist and non-overclaiming summary.
5. **Pan/zoom the Leaflet map** while the panel remains open, then press `Esc` (or `×`) to close the panel while keeping the selected cluster active.

---

## 7. Limitations & Future Improvements
- **Secondary STAC Imagery**: Clusters ingested during fast incremental scans (`max_stac_enrich=0`) have `satellite_status="UNAVAILABLE"` until enriched; the panel reports this honestly as unavailable rather than interpolating thermal surface temperatures.
- **Historical Risk Formula Alignment**: Legacy clusters scored before the 5-factor formula update display `exact_contributions_available=false` with an explicit limitation note.
- **Future Enhancements**: Optional on-demand STAC Landsat/Sentinel-2 scene enrichment trigger and exportable investigation dossier PDF.
