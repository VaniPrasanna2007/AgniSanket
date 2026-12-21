from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from db.models import FeedbackLog, HotspotCluster, IndustrialFacility, RawHotspot
from features.risk_engine import calculate_evidence_risk_score
from ingestion.osm_enrichment import haversine_distance

CARDINAL_16 = [
    "N", "NNE", "NE", "ENE",
    "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW",
    "W", "WNW", "NW", "NNW",
]


def _format_utc(dt: datetime | None) -> str | None:
    """Format naive or aware datetime as an explicit UTC ISO-8601 string."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_bearing_and_direction(
    lat_from: float, lon_from: float, lat_to: float, lon_to: float
) -> tuple[float, str]:
    """Compute initial compass bearing (deg) and 16-point direction from point A to point B."""
    phi1 = math.radians(lat_from)
    phi2 = math.radians(lat_to)
    dlon = math.radians(lon_to - lon_from)
    y = math.sin(dlon) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlon)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    idx = int((bearing + 11.25) // 22.5) % 16
    return round(bearing, 1), CARDINAL_16[idx]


def _build_satellite_evidence(
    cluster: HotspotCluster, hotspots: list[RawHotspot], display_id: int
) -> dict[str, Any]:
    """Separate cluster-level aggregate telemetry from individual FIRMS detections."""
    sorted_hs = sorted(
        hotspots,
        key=lambda h: h.acquisition_date or datetime.min,
        reverse=True,
    )

    individual_detections = []
    satellites_observed = set()
    missing_detection_fields = set()

    for h in sorted_hs:
        sat_name = (h.satellite or "").strip() or None
        if sat_name:
            satellites_observed.add(sat_name)
        else:
            missing_detection_fields.add("satellite")

        if h.brightness is None:
            missing_detection_fields.add("brightness_k")
        if h.acquisition_date is None:
            missing_detection_fields.add("acquisition_date")

        r_score = round(float(h.risk_score), 1) if h.risk_score is not None else None
        individual_detections.append({
            "detection_id": h.id,
            "data_source": "NASA FIRMS",
            "satellite": sat_name,
            "source_feed": h.source_feed,
            "latitude": round(float(h.latitude), 5),
            "longitude": round(float(h.longitude), 5),
            "acquisition_time_utc": _format_utc(h.acquisition_date),
            "frp_mw": round(float(h.frp), 2) if h.frp is not None else None,
            "brightness_k": round(float(h.brightness), 2) if h.brightness is not None else None,
            "confidence_pct": round(float(h.confidence), 1) if h.confidence is not None else None,
            "individual_risk_score": r_score,
            "individual_risk_level": h.risk_level or (
                "HIGH" if (r_score or 0.0) > 70.0 else ("MEDIUM" if (r_score or 0.0) > 40.0 else "LOW")
            ),
        })

    obs_period_hours = None
    if cluster.first_detected and cluster.last_detected:
        obs_period_hours = round(
            max(0.0, (cluster.last_detected - cluster.first_detected).total_seconds() / 3600.0),
            2,
        )

    missing_cluster_fields = []
    if cluster.avg_brightness is None and cluster.max_brightness is None:
        missing_cluster_fields.append("brightness_k")
    if cluster.avg_confidence is None:
        missing_cluster_fields.append("avg_confidence_pct")
    if not cluster.first_detected or not cluster.last_detected:
        missing_cluster_fields.append("observation_period")
    if not individual_detections:
        missing_cluster_fields.append("individual_detections")
    if not bool(cluster.thermal_data_available):
        missing_cluster_fields.append("stac_landsat_thermal")
    if not bool(cluster.optical_data_available):
        missing_cluster_fields.append("stac_sentinel2_optical")

    has_thermal = bool(cluster.thermal_data_available) and cluster.hotspot_max_temp_c is not None
    has_optical = bool(cluster.optical_data_available) and cluster.ndvi_median is not None

    return {
        "data_source": "NASA FIRMS",
        "measurement_notes": (
            "Fire Radiative Power (FRP, MW) measures radiant heat energy output per unit time, "
            "not surface temperature. Brightness temperature (K) is sensor channel radiance, and "
            "cluster metrics summarize grouped detections rather than a single satellite pass."
        ),
        "cluster_summary": {
            "cluster_id": cluster.id,
            "display_id": display_id,
            "cluster_key": cluster.cluster_key,
            "centroid_lat": round(float(cluster.centroid_lat), 5),
            "centroid_lon": round(float(cluster.centroid_lon), 5),
            "detection_count": int(cluster.detection_count or len(individual_detections) or 0),
            "linked_raw_detections_count": len(individual_detections),
            "satellites_observed": sorted(satellites_observed),
            "first_detected_utc": _format_utc(cluster.first_detected),
            "last_detected_utc": _format_utc(cluster.last_detected),
            "observation_period_hours": obs_period_hours,
            "persistence_days": int(cluster.persistence_days or 1),
            "recurrence_freq_per_day": round(float(cluster.recurrence_freq), 2)
            if cluster.recurrence_freq is not None
            else None,
            "avg_frp_mw": round(float(cluster.avg_frp), 2) if cluster.avg_frp is not None else None,
            "max_frp_mw": round(float(cluster.max_frp), 2) if cluster.max_frp is not None else None,
            "frp_trend_mw": round(float(cluster.frp_trend), 2) if cluster.frp_trend is not None else None,
            "avg_brightness_k": round(float(cluster.avg_brightness), 2)
            if cluster.avg_brightness is not None
            else None,
            "max_brightness_k": round(float(cluster.max_brightness), 2)
            if cluster.max_brightness is not None
            else None,
            "avg_confidence_pct": round(float(cluster.avg_confidence), 1)
            if cluster.avg_confidence is not None
            else None,
        },
        "secondary_satellite_verification": {
            "satellite_status": cluster.satellite_status or "UNAVAILABLE",
            "satellite_name": cluster.satellite_name,
            "landsat_scene_id": cluster.landsat_scene_id if has_thermal else None,
            "sentinel2_scene_id": cluster.sentinel2_scene_id if has_optical else None,
            "observation_datetime_utc": _format_utc(cluster.observation_datetime),
            "temporal_match_quality": cluster.temporal_match_quality or "INVALID",
            "time_difference_hours": round(float(cluster.time_difference_hours), 2)
            if cluster.time_difference_hours is not None
            else None,
            "cloud_percentage": round(float(cluster.cloud_percentage), 1)
            if cluster.cloud_percentage is not None
            else None,
            "valid_pixel_percentage": round(float(cluster.valid_pixel_percentage), 1)
            if cluster.valid_pixel_percentage is not None
            else None,
            "hotspot_max_temp_c": round(float(cluster.hotspot_max_temp_c), 2) if has_thermal else None,
            "surrounding_median_temp_c": round(float(cluster.surrounding_median_temp_c), 2)
            if cluster.surrounding_median_temp_c is not None
            else None,
            "thermal_anomaly_c": round(float(cluster.thermal_anomaly_c), 2)
            if cluster.thermal_anomaly_c is not None
            else None,
            "ndvi_median": round(float(cluster.ndvi_median), 3) if has_optical else None,
            "thermal_unavailable_reason": None if has_thermal else cluster.thermal_unavailable_reason,
            "optical_unavailable_reason": None if has_optical else cluster.optical_unavailable_reason,
            "satellite_evidence_strength": cluster.satellite_evidence_strength or "INSUFFICIENT SATELLITE DATA",
        },
        "individual_detections": individual_detections,
        "missing_fields": sorted(set(missing_cluster_fields) | missing_detection_fields),
        "data_completeness_note": (
            "All primary FIRMS and secondary STAC fields are present."
            if not (missing_cluster_fields or missing_detection_fields)
            else "Some satellite fields are unavailable in the current record and are marked null/unavailable rather than estimated."
        ),
    }


def _build_risk_explanation(db: Session, cluster: HotspotCluster) -> dict[str, Any]:
    """Explain the cluster risk_score using the real implemented rule-engine formula."""
    stored_score = round(float(cluster.risk_score or 0.0), 1)
    is_high_risk = stored_score > 70.0
    if is_high_risk:
        risk_tier = "HIGH"
    elif stored_score > 40.0:
        risk_tier = "MEDIUM"
    else:
        risk_tier = "LOW"

    recomputed = calculate_evidence_risk_score(
        max_frp=cluster.max_frp,
        persistence_days=cluster.persistence_days,
        detection_count=cluster.detection_count,
        dist_to_nearest_industry_km=cluster.dist_to_nearest_industry_km,
        satellite_status=cluster.satellite_status or "UNAVAILABLE",
        temporal_match_quality=cluster.temporal_match_quality or "INVALID",
        thermal_anomaly_c=cluster.thermal_anomaly_c,
        cloud_percentage=cluster.cloud_percentage,
        satellite_data_available=int(cluster.satellite_data_available or 0),
    )
    computed_score = round(float(recomputed["risk_score"]), 1)
    ev = recomputed["evidence"]

    stored_ev = (cluster.evidence_json or {}).get("risk_breakdown") if isinstance(cluster.evidence_json, dict) else None
    if isinstance(stored_ev, dict) and "frp_contribution" in stored_ev:
        stored_sum = round(
            float(stored_ev.get("frp_contribution", 0.0))
            + float(stored_ev.get("recurrence_contribution", 0.0))
            + float(stored_ev.get("thermal_anomaly_contribution", 0.0))
            + float(stored_ev.get("satellite_confirmation_contribution", 0.0))
            + float(stored_ev.get("proximity_contribution", 0.0)),
            1,
        )
        if abs(min(100.0, stored_sum) - stored_score) <= 0.2:
            ev = stored_ev
            computed_score = min(100.0, stored_sum)

    exact_match = abs(computed_score - stored_score) <= 0.2

    prox_km = cluster.dist_to_nearest_industry_km
    if prox_km is None:
        prox_measured = "No nearby OSM facility (<= 50 km)"
    else:
        prox_measured = f"{round(float(prox_km), 2)} km ({ev.get('proximity_type', 'UNKNOWN')})"

    factors = [
        {
            "key": "frp_intensity",
            "label": "Thermal Intensity (Max FRP)",
            "points": round(float(ev.get("frp_contribution", 0.0)), 1) if exact_match else None,
            "max_points": 30.0,
            "measured_value": f"{round(float(cluster.max_frp), 1)} MW" if cluster.max_frp is not None else "Unavailable",
            "formula_basis": "min(30.0, (max_frp / 80.0) * 30.0)",
            "status": "CONTRIBUTED" if (exact_match and float(ev.get("frp_contribution", 0.0)) > 0) else ("QUALITATIVE_ONLY" if not exact_match else "ZERO"),
            "explanation": "Scales linearly up to 30 points at 80.0 MW max FRP; high FRP alone cannot exceed 30 points.",
        },
        {
            "key": "persistence_recurrence",
            "label": "Observation Persistence & Spatial Clustering",
            "points": round(float(ev.get("recurrence_contribution", 0.0)), 1) if exact_match else None,
            "max_points": 25.0,
            "measured_value": f"{int(cluster.persistence_days or 1)} day(s), {int(cluster.detection_count or 1)} detection(s)",
            "formula_basis": "min(15.0, (persistence_days / 7.0) * 15.0) + min(10.0, (detection_count / 15.0) * 10.0)",
            "status": "CONTRIBUTED" if (exact_match and float(ev.get("recurrence_contribution", 0.0)) > 0) else ("QUALITATIVE_ONLY" if not exact_match else "ZERO"),
            "explanation": "Combines distinct active calendar days (up to 15 pts) and grouped DBSCAN detection count (up to 10 pts).",
        },
        {
            "key": "thermal_anomaly",
            "label": "Landsat Thermal Surface Anomaly",
            "points": round(float(ev.get("thermal_anomaly_contribution", 0.0)), 1) if exact_match else None,
            "max_points": 15.0,
            "measured_value": f"+{round(float(cluster.thermal_anomaly_c), 2)} °C"
            if cluster.thermal_anomaly_c is not None
            else "Unavailable",
            "formula_basis": "min(15.0, (thermal_anomaly_c / 15.0) * 15.0) when > 0",
            "status": (
                "QUALITATIVE_ONLY"
                if not exact_match
                else ("CONTRIBUTED" if float(ev.get("thermal_anomaly_contribution", 0.0)) > 0 else "ZERO_UNAVAILABLE")
            ),
            "explanation": (
                "Derived from Landsat surface temperature excess above surrounding median; missing/unverified scenes contribute 0 points."
            ),
        },
        {
            "key": "satellite_confirmation",
            "label": "Secondary Satellite Confirmation",
            "points": round(float(ev.get("satellite_confirmation_contribution", 0.0)), 1) if exact_match else None,
            "max_points": 15.0,
            "measured_value": f"{cluster.satellite_status or 'UNAVAILABLE'} / match={cluster.temporal_match_quality or 'INVALID'}",
            "formula_basis": "STRONG=15, MODERATE=10, WEAK=5 when satellite_data_available and cloud <= 70%",
            "status": (
                "QUALITATIVE_ONLY"
                if not exact_match
                else ("CONTRIBUTED" if float(ev.get("satellite_confirmation_contribution", 0.0)) > 0 else "ZERO_UNAVAILABLE")
            ),
            "explanation": "Awards points only when coincident STAC verification passes temporal match and cloud-cover checks.",
        },
        {
            "key": "industrial_proximity",
            "label": "Industrial Proximity (OSM)",
            "points": round(float(ev.get("proximity_contribution", 0.0)), 1) if exact_match else None,
            "max_points": 15.0,
            "measured_value": prox_measured,
            "formula_basis": "<=2 km: 15 pts; <=10 km: 8 pts; >10 km: 2 pts; none: 0 pts",
            "status": (
                "QUALITATIVE_ONLY"
                if not exact_match
                else ("CONTRIBUTED" if float(ev.get("proximity_contribution", 0.0)) > 0 else "ZERO_NO_FACILITY")
            ),
            "explanation": "Reflects distance to the nearest cached OpenStreetMap industrial feature within 50 km.",
        },
    ]

    verified_count = db.query(FeedbackLog).count()
    active_model_trained = os.path.exists("model/artifacts/rf_model.pkl") and verified_count >= 5
    ml_status = (
        f"ML_MODEL_TRAINED (Verified samples: {verified_count})"
        if active_model_trained
        else f"UNINITIALIZED_RULES_ONLY (Verified samples: {verified_count})"
    )

    limitation_note = None
    if not exact_match:
        limitation_note = (
            f"Exact historical point breakdown is unavailable because the stored cluster risk score ({stored_score}) "
            f"differs from the current 5-factor formula output ({computed_score}). Qualitative factor context is shown without inventing back-fitted weights."
        )

    return {
        "risk_score": stored_score,
        "risk_tier": risk_tier,
        "is_high_risk": is_high_risk,
        "high_risk_threshold": 70.0,
        "threshold_rule": "Strict HIGH RISK requires risk_score > 70.0 (70.0 is MEDIUM; high FRP alone does not elevate tier).",
        "scoring_method": "RULE_BASED_EVIDENCE_ENGINE",
        "ml_model_status": ml_status,
        "predicted_class": cluster.predicted_class or "Pending",
        "exact_contributions_available": exact_match,
        "formula_reference_score": computed_score,
        "limitation_note": limitation_note,
        "factors": factors,
    }


def _build_industrial_proximity(db: Session, cluster: HotspotCluster) -> dict[str, Any]:
    """Resolve nearest cached OSM industrial facility and geographic relationship without live Overpass calls."""
    evidence_fac = (
        cluster.evidence_json.get("osm_facility")
        if isinstance(cluster.evidence_json, dict)
        else None
    )

    fac_name = None
    fac_type = None
    fac_lat = None
    fac_lon = None
    fac_osm_id = None
    dist_km = cluster.dist_to_nearest_industry_km

    if isinstance(evidence_fac, dict):
        raw_name = evidence_fac.get("name")
        if raw_name and raw_name != "NO_NEARBY_INDUSTRIAL_FEATURE":
            fac_name = raw_name
            fac_type = evidence_fac.get("facility_type")
            fac_lat = evidence_fac.get("latitude")
            fac_lon = evidence_fac.get("longitude")
            fac_osm_id = evidence_fac.get("osm_id")
            if dist_km is None and evidence_fac.get("distance_km") is not None:
                dist_km = evidence_fac.get("distance_km")

    if not fac_name and cluster.nearest_industry_name and cluster.nearest_industry_name != "NO_NEARBY_INDUSTRIAL_FEATURE":
        fac_name = cluster.nearest_industry_name

    # Enrich facility_type / coordinates from cached IndustrialFacility table using targeted indexed/bounded queries
    matched_row: IndustrialFacility | None = None
    if fac_name and (fac_lat is None or fac_lon is None or not fac_type):
        matched_row = db.query(IndustrialFacility).filter(IndustrialFacility.name == fac_name).first()

    if matched_row is None and (not fac_name or fac_lat is None or fac_lon is None):
        # Bounded ~55 km coordinate window (~0.55 deg) avoids full-table scan
        lat_pad = 0.55
        lon_pad = 0.65
        candidates = (
            db.query(IndustrialFacility)
            .filter(
                IndustrialFacility.latitude.between(cluster.centroid_lat - lat_pad, cluster.centroid_lat + lat_pad),
                IndustrialFacility.longitude.between(cluster.centroid_lon - lon_pad, cluster.centroid_lon + lon_pad),
            )
            .all()
        )
        best_dist = float("inf")
        for cand in candidates:
            d = haversine_distance(cluster.centroid_lat, cluster.centroid_lon, cand.latitude, cand.longitude)
            if d < best_dist:
                best_dist = d
                matched_row = cand
        if matched_row is not None and best_dist <= 50.0:
            if not fac_name:
                fac_name = matched_row.name
                dist_km = round(best_dist, 2)
        else:
            matched_row = None

    if matched_row is not None:
        fac_type = fac_type or matched_row.facility_type
        fac_lat = fac_lat if fac_lat is not None else matched_row.latitude
        fac_lon = fac_lon if fac_lon is not None else matched_row.longitude
        fac_osm_id = fac_osm_id or matched_row.osm_id
        if dist_km is None and fac_lat is not None and fac_lon is not None:
            computed_d = round(
                haversine_distance(cluster.centroid_lat, cluster.centroid_lon, float(fac_lat), float(fac_lon)),
                2,
            )
            if computed_d <= 50.0:
                dist_km = computed_d

    if not fac_name or fac_name == "NO_NEARBY_INDUSTRIAL_FEATURE" or dist_km is None:
        return {
            "facility_found": False,
            "facility_name": None,
            "facility_type": None,
            "osm_id": None,
            "distance_km": None,
            "proximity_band": "NO_NEARBY_INDUSTRIAL_FEATURE",
            "bearing_deg": None,
            "cardinal_direction": None,
            "geographic_relationship": "No matching industrial facility was identified within 50 km in the available OpenStreetMap dataset.",
            "source": "OpenStreetMap (cached IndustrialFacility dataset)",
            "causation_disclaimer": "Absence of a mapped OSM feature does not rule out unmapped industrial activity; conversely, proximity alone never establishes causation.",
        }

    dist_rounded = round(float(dist_km), 2)
    if dist_rounded <= 2.0:
        band = "REGISTERED_INDUSTRIAL_SITE (<= 2.0 km)"
    elif dist_rounded <= 10.0:
        band = "NEARBY_INDUSTRIAL_PERIPHERY (2.0–10.0 km)"
    else:
        band = "FAR_INDUSTRIAL_LOCATION (> 10.0 km)"

    bearing_deg = None
    direction = None
    if fac_lat is not None and fac_lon is not None:
        bearing_deg, direction = _compute_bearing_and_direction(
            float(fac_lat), float(fac_lon), float(cluster.centroid_lat), float(cluster.centroid_lon)
        )
        if dist_rounded < 0.05:
            relationship = f"Co-located (< 0.05 km) with {fac_name}"
        else:
            relationship = f"Hotspot centroid lies {dist_rounded} km {direction} ({bearing_deg}°) of {fac_name}"
    else:
        relationship = f"Hotspot centroid is {dist_rounded} km from {fac_name} (facility coordinates unavailable for bearing)"

    return {
        "facility_found": True,
        "facility_name": fac_name,
        "facility_type": fac_type or "industrial",
        "osm_id": fac_osm_id,
        "distance_km": dist_rounded,
        "proximity_band": band,
        "bearing_deg": bearing_deg,
        "cardinal_direction": direction,
        "geographic_relationship": relationship,
        "source": "OpenStreetMap (cached IndustrialFacility dataset)",
        "causation_disclaimer": "Spatial proximity indicates distance in OpenStreetMap records only and does not establish that the facility caused the thermal anomaly.",
    }


def _build_recommendations(
    cluster: HotspotCluster,
    sat_ev: dict[str, Any],
    risk_exp: dict[str, Any],
    prox: dict[str, Any],
) -> list[dict[str, str]]:
    """Build deterministic evidence-based verification recommendations."""
    cs = sat_ev["cluster_summary"]
    sec = sat_ev["secondary_satellite_verification"]
    recs: list[dict[str, str]] = []

    det_cnt = cs["detection_count"]
    pers_days = cs["persistence_days"]
    if det_cnt <= 1 and pers_days <= 1:
        recs.append({
            "id": "persistence_check",
            "priority": "HIGH",
            "title": "Verify multi-pass persistence before escalation",
            "detail": (
                "Only 1 satellite detection over 1 day is currently grouped in this cluster. "
                "Monitor subsequent VIIRS/MODIS overpasses to distinguish transient heat from sustained activity."
            ),
            "evidence_basis": f"detection_count={det_cnt}, persistence_days={pers_days}",
        })
    else:
        recs.append({
            "id": "persistence_check",
            "priority": "MEDIUM",
            "title": "Review temporal recurrence across passes",
            "detail": (
                f"Cluster combines {det_cnt} detections across {pers_days} calendar day(s). "
                "Compare FRP trend and acquisition timestamps to determine whether thermal output is episodic or continuous."
            ),
            "evidence_basis": f"detection_count={det_cnt}, persistence_days={pers_days}, frp_trend_mw={cs['frp_trend_mw']}",
        })

    if prox["facility_found"]:
        recs.append({
            "id": "infrastructure_crosscheck",
            "priority": "HIGH" if (prox["distance_km"] or 999) <= 2.0 else "MEDIUM",
            "title": "Cross-check coordinates against nearby industrial infrastructure",
            "detail": (
                f"Compare cluster centroid ({cs['centroid_lat']}, {cs['centroid_lon']}) with {prox['facility_name']} "
                f"({prox['facility_type']}, {prox['distance_km']} km) to check for routine flaring, kilns, or furnaces."
            ),
            "evidence_basis": f"nearest_facility={prox['facility_name']}, distance_km={prox['distance_km']}",
        })
    else:
        recs.append({
            "id": "infrastructure_crosscheck",
            "priority": "MEDIUM",
            "title": "Inspect local land-use and unmapped facilities",
            "detail": (
                "No industrial facility was found within 50 km in cached OpenStreetMap data. "
                "Inspect high-resolution base imagery to check for unmapped sites or non-industrial land cover."
            ),
            "evidence_basis": "facility_found=false",
        })

    ndvi = sec["ndvi_median"]
    if ndvi is not None:
        veg_note = (
            f"Sentinel-2 NDVI median is {ndvi}, indicating vegetated surroundings where agricultural/biomass burning must be ruled out."
            if ndvi >= 0.3
            else f"Sentinel-2 NDVI median is {ndvi} (low vegetation cover); still verify surrounding land cover for non-industrial burning."
        )
        recs.append({
            "id": "non_industrial_check",
            "priority": "MEDIUM",
            "title": "Rule out vegetation or non-industrial burning",
            "detail": veg_note,
            "evidence_basis": f"ndvi_median={ndvi}",
        })
    else:
        recs.append({
            "id": "non_industrial_check",
            "priority": "MEDIUM",
            "title": "Rule out vegetation, agricultural, or waste burning",
            "detail": (
                "Sentinel-2 optical NDVI is currently unavailable for this cluster. "
                "Evaluate seasonal land-use context to exclude crop residue or open biomass burning."
            ),
            "evidence_basis": "ndvi_median=unavailable",
        })

    avg_conf = cs["avg_confidence_pct"]
    cloud_pct = sec["cloud_percentage"]
    sat_status = sec["satellite_status"]
    quality_bits = []
    if sat_status != "AVAILABLE":
        quality_bits.append(f"secondary STAC verification is {sat_status}")
    if cloud_pct is not None and cloud_pct > 50.0:
        quality_bits.append(f"cloud cover is {cloud_pct}%")
    if avg_conf is not None and avg_conf < 60.0:
        quality_bits.append(f"mean FIRMS confidence is {avg_conf}%")
    quality_detail = (
        "Secondary/observation quality notes: " + "; ".join(quality_bits) + ". "
        if quality_bits
        else "Review acquisition timestamps and viewing geometry in FIRMS detections. "
    )
    recs.append({
        "id": "quality_and_timing",
        "priority": "MEDIUM",
        "title": "Review satellite observation quality and acquisition timing",
        "detail": (
            f"{quality_detail}Latest detection occurred at {cs['last_detected_utc'] or 'unknown UTC time'}; "
            "NASA FIRMS provides periodic orbital passes rather than continuous monitoring."
        ),
        "evidence_basis": f"satellite_status={sat_status}, avg_confidence_pct={avg_conf}",
    })

    gov_st = cluster.government_status or "UNACKNOWLEDGED"
    if risk_exp["is_high_risk"]:
        esc_detail = (
            f"Calculated risk score is {risk_exp['risk_score']}/100 (> 70.0 HIGH threshold; government status: {gov_st}). "
            "Corroborate coordinates, persistence, and facility context before requesting ground verification or formal escalation."
        )
    else:
        esc_detail = (
            f"Calculated risk score is {risk_exp['risk_score']}/100 ({risk_exp['risk_tier']}, <= 70.0 threshold; "
            f"government status: {gov_st}). Continue monitoring or seek independent verification before escalating."
        )
    recs.append({
        "id": "ground_verification",
        "priority": "HIGH" if risk_exp["is_high_risk"] else "LOW",
        "title": "Coordinate ground-level verification only when evidence warrants",
        "detail": esc_detail,
        "evidence_basis": f"risk_score={risk_exp['risk_score']}, is_high_risk={risk_exp['is_high_risk']}, gov_status={gov_st}",
    })

    return recs


def _build_investigation_summary(
    cluster: HotspotCluster,
    display_id: int,
    sat_ev: dict[str, Any],
    risk_exp: dict[str, Any],
    prox: dict[str, Any],
) -> str:
    """Construct a factual, dynamic investigation summary from real cluster attributes."""
    cs = sat_ev["cluster_summary"]
    sats = ", ".join(cs["satellites_observed"]) if cs["satellites_observed"] else "NASA FIRMS sensor"
    det_cnt = cs["detection_count"]
    det_word = "detection" if det_cnt == 1 else "detections"
    last_utc = cs["last_detected_utc"] or "an unspecified UTC timestamp"

    frp_part = (
        f"with peak FRP of {cs['max_frp_mw']} MW"
        if cs["max_frp_mw"] is not None
        else "with FRP measurement unavailable"
    )

    if prox["facility_found"]:
        prox_part = (
            f"The nearest mapped OpenStreetMap facility is {prox['facility_name']} "
            f"({prox['facility_type']}, {prox['distance_km']} km away), which may warrant cross-checking."
        )
    else:
        prox_part = (
            "No matching industrial facility was identified within 50 km in the available OpenStreetMap dataset."
        )

    return (
        f"NASA FIRMS ({sats}) recorded {det_cnt} thermal {det_word} grouped into Cluster C-{display_id} "
        f"near ({cs['centroid_lat']}°, {cs['centroid_lon']}°), most recently at {last_utc} {frp_part}. "
        f"AgniSanket's rule-based assessment assigned a risk score of {risk_exp['risk_score']}/100 "
        f"({risk_exp['risk_tier']}; high-risk threshold > 70.0). {prox_part} "
        f"This satellite thermal anomaly has not been independently confirmed as an industrial fire."
    )


def build_cluster_investigation(
    db: Session, cluster: HotspotCluster, display_id: int
) -> dict[str, Any]:
    """Assemble the full read-only Industrial Incident Investigation payload for a genuine cluster."""
    hotspots = list(cluster.hotspots or [])
    satellite_evidence = _build_satellite_evidence(cluster, hotspots, display_id)
    risk_explanation = _build_risk_explanation(db, cluster)
    industrial_proximity = _build_industrial_proximity(db, cluster)
    recommendations = _build_recommendations(
        cluster, satellite_evidence, risk_explanation, industrial_proximity
    )
    summary = _build_investigation_summary(
        cluster, display_id, satellite_evidence, risk_explanation, industrial_proximity
    )

    return {
        "cluster_id": cluster.id,
        "display_id": display_id,
        "cluster_key": cluster.cluster_key,
        "verification_status": cluster.verification_status or "pending",
        "government_status": cluster.government_status or "UNACKNOWLEDGED",
        "generated_at_utc": _format_utc(datetime.utcnow()),
        "satellite_evidence": satellite_evidence,
        "risk_explanation": risk_explanation,
        "industrial_proximity": industrial_proximity,
        "recommendations": recommendations,
        "investigation_summary": summary,
    }
