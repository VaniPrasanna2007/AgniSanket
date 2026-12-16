import gc
from datetime import datetime
from sqlalchemy.orm import Session
from db.database import SessionLocal, init_db
from db.models import RawHotspot, HotspotCluster, IndustrialFacility, FeedbackLog
from ingestion.satellite_verification import verify_hotspot_stac_satellite
from ingestion.osm_enrichment import get_nearest_industrial_facility
from features.risk_engine import (
    calculate_evidence_risk_score,
    get_satellite_evidence_strength,
    calculate_individual_hotspot_risk_score,
)
from model.classifier import classify_cluster_evidence


def _bulk_update_raw_hotspots(db: Session, mappings: list[dict], batch_size: int = 1000):
    if not mappings:
        return
    for i in range(0, len(mappings), batch_size):
        db.bulk_update_mappings(RawHotspot, mappings[i : i + batch_size])


def process_incremental_hotspots(
    db: Session,
    new_hotspot_ids: list[int] | None = None,
    kms_per_radian: float = 6371.0,
    eps_km: float = 3.5,
    min_samples: int = 1,
    max_stac_enrich: int = 0,
) -> dict:
    """
    Incrementally assigns newly ingested RawHotspots into existing HotspotClusters (within eps_km)
    or forms new DBSCAN clusters ONLY from unmatched new hotspots.
    - Preserves all existing historical clusters, STAC observations, and government actions.
    - Uses lightweight tuple projections and bulk mappings for 512 MB RAM safety.
    - Wraps DB writes in a transaction with rollback on error.
    """
    raw_query = db.query(
        RawHotspot.id,
        RawHotspot.latitude,
        RawHotspot.longitude,
        RawHotspot.frp,
        RawHotspot.brightness,
        RawHotspot.confidence,
        RawHotspot.acquisition_date,
    )
    if new_hotspot_ids is not None:
        if len(new_hotspot_ids) == 0:
            return {"clusters_updated": 0, "clusters_created": 0, "hotspots_assigned": 0}
        raw_tuples = raw_query.filter(RawHotspot.id.in_(new_hotspot_ids)).all()
    else:
        raw_tuples = raw_query.filter(
            RawHotspot.cluster_id.is_(None),
            RawHotspot.ingested_at.isnot(None),
        ).all()

    if not raw_tuples:
        return {"clusters_updated": 0, "clusters_created": 0, "hotspots_assigned": 0}

    import numpy as np
    import pandas as pd
    from sklearn.cluster import DBSCAN
    from sklearn.neighbors import BallTree

    df = pd.DataFrame(
        [
            {
                "id": r[0],
                "latitude": float(r[1]),
                "longitude": float(r[2]),
                "frp": float(r[3] or 0.0),
                "brightness": float(r[4]) if r[4] is not None else None,
                "confidence": float(r[5] or 0.0),
                "acquisition_date": r[6],
            }
            for r in raw_tuples
        ]
    )

    existing_clusters = db.query(HotspotCluster).all()
    existing_keys = {c.cluster_key for c in existing_clusters if c.cluster_key}
    real_existing = [c for c in existing_clusters if not str(c.cluster_key or "").startswith("test_")]
    cached_facilities = db.query(IndustrialFacility).all()
    verified_count = db.query(FeedbackLog).count()

    facility_tree = None
    if cached_facilities:
        fac_coords_rad = np.radians([[f.latitude, f.longitude] for f in cached_facilities])
        facility_tree = BallTree(fac_coords_rad, metric="haversine")

    matched_rows_by_cid: dict[int, list[dict]] = {}
    unmatched_indices: list[int] = []

    if real_existing:
        cluster_coords_rad = np.radians([[c.centroid_lat, c.centroid_lon] for c in real_existing])
        tree = BallTree(cluster_coords_rad, metric="haversine")
        new_coords_rad = np.radians(df[["latitude", "longitude"]].values)
        dists_rad, idxs = tree.query(new_coords_rad, k=1)
        dists_km = dists_rad[:, 0] * kms_per_radian
        eps_rad_km = eps_km

        for row_idx, (d_km, c_idx) in enumerate(zip(dists_km, idxs[:, 0])):
            if d_km <= eps_rad_km:
                target_c = real_existing[int(c_idx)]
                matched_rows_by_cid.setdefault(target_c.id, []).append(df.iloc[row_idx].to_dict())
            else:
                unmatched_indices.append(row_idx)
    else:
        unmatched_indices = list(range(len(df)))

    clusters_by_id = {c.id: c for c in real_existing}
    raw_update_mappings: list[dict] = []
    clusters_updated = 0
    clusters_created = 0

    try:
        # 1. Incrementally update matched existing clusters without wiping STAC/government fields
        for cid, rows in matched_rows_by_cid.items():
            c_obj = clusters_by_id[cid]
            new_cnt = len(rows)
            old_cnt = int(c_obj.detection_count or 1)
            total_cnt = old_cnt + new_cnt

            new_frps = [r["frp"] for r in rows]
            c_obj.avg_frp = round(((float(c_obj.avg_frp or 0.0) * old_cnt) + sum(new_frps)) / total_cnt, 2)
            c_obj.max_frp = max(float(c_obj.max_frp or 0.0), max(new_frps))

            new_confs = [r["confidence"] for r in rows if r["confidence"] is not None]
            if new_confs:
                old_conf = float(c_obj.avg_confidence or new_confs[0])
                c_obj.avg_confidence = round(((old_conf * old_cnt) + sum(new_confs)) / total_cnt, 1)

            new_br = [r["brightness"] for r in rows if r["brightness"] is not None]
            if new_br:
                c_obj.max_brightness = max(float(c_obj.max_brightness or 0.0), max(new_br))

            acq_dates = [r["acquisition_date"] for r in rows if r["acquisition_date"] is not None]
            if acq_dates:
                min_acq = min(acq_dates)
                max_acq = max(acq_dates)
                if not c_obj.first_detected or min_acq < c_obj.first_detected:
                    c_obj.first_detected = min_acq
                if not c_obj.last_detected or max_acq > c_obj.last_detected:
                    c_obj.last_detected = max_acq
                if c_obj.first_detected and c_obj.last_detected:
                    span_days = max(1, (c_obj.last_detected.date() - c_obj.first_detected.date()).days + 1)
                    c_obj.persistence_days = max(int(c_obj.persistence_days or 1), span_days)

            c_obj.detection_count = total_cnt
            c_obj.recurrence_freq = round(total_cnt / max(1, int(c_obj.persistence_days or 1)), 2)

            risk_data = calculate_evidence_risk_score(
                max_frp=c_obj.max_frp,
                persistence_days=c_obj.persistence_days,
                detection_count=c_obj.detection_count,
                dist_to_nearest_industry_km=c_obj.dist_to_nearest_industry_km,
                satellite_status=c_obj.satellite_status or "UNAVAILABLE",
                temporal_match_quality=c_obj.temporal_match_quality or "INVALID",
                thermal_anomaly_c=c_obj.thermal_anomaly_c,
                cloud_percentage=c_obj.cloud_percentage,
                satellite_data_available=int(c_obj.satellite_data_available or 0),
            )
            c_obj.risk_score = risk_data["risk_score"]
            cls_res = classify_cluster_evidence(db, {
                "centroid_lat": c_obj.centroid_lat,
                "centroid_lon": c_obj.centroid_lon,
                "avg_frp": c_obj.avg_frp,
                "max_frp": c_obj.max_frp,
                "persistence_days": c_obj.persistence_days,
                "recurrence_freq": c_obj.recurrence_freq,
                "dist_to_nearest_industry_km": c_obj.dist_to_nearest_industry_km,
                "satellite_status": c_obj.satellite_status or "UNAVAILABLE",
                "satellite_evidence_strength": c_obj.satellite_evidence_strength or "INSUFFICIENT SATELLITE DATA",
                "fire_evidence_status": c_obj.fire_evidence_status or "INSUFFICIENT_DATA",
                "risk_score": c_obj.risk_score,
            }, verified_count=verified_count)
            c_obj.predicted_class = cls_res["predicted_class"]
            c_obj.ml_model_status = cls_res["ml_model_status"]
            clusters_updated += 1

            for r in rows:
                ind_risk = calculate_individual_hotspot_risk_score(
                    frp=r["frp"],
                    brightness=r["brightness"],
                    confidence=r["confidence"],
                    dist_to_nearest_industry_km=c_obj.dist_to_nearest_industry_km,
                    satellite_data_available=int(c_obj.satellite_data_available or 0),
                    cloud_percentage=c_obj.cloud_percentage,
                    temporal_match_quality=c_obj.temporal_match_quality or "INVALID",
                    thermal_anomaly_c=c_obj.thermal_anomaly_c,
                )
                raw_update_mappings.append({
                    "id": int(r["id"]),
                    "cluster_id": cid,
                    "risk_score": ind_risk["risk_score"],
                    "risk_level": ind_risk["risk_level"],
                })

        # 2. Cluster remaining unmatched new detections using DBSCAN
        if unmatched_indices:
            un_df = df.iloc[unmatched_indices].copy().reset_index(drop=True)
            coords_rad = np.radians(un_df[["latitude", "longitude"]].values)
            dbscan = DBSCAN(eps=eps_km / kms_per_radian, min_samples=min_samples, metric="haversine")
            un_df["cluster_label"] = dbscan.fit_predict(coords_rad)

            grouped = list(un_df.groupby("cluster_label"))
            new_cluster_pairs = []

            for _, group in grouped:
                centroid_lat = float(group["latitude"].mean())
                centroid_lon = float(group["longitude"].mean())
                avg_frp = float(group["frp"].mean())
                max_frp = float(group["frp"].max())
                avg_brightness = round(float(group["brightness"].mean()), 2) if group["brightness"].notnull().any() else None
                max_brightness = round(float(group["brightness"].max()), 2) if group["brightness"].notnull().any() else None
                avg_confidence = round(float(group["confidence"].mean()), 1) if group["confidence"].notnull().any() else None

                dates = pd.to_datetime(group["acquisition_date"])
                first_detected = dates.min().to_pydatetime()
                last_detected = dates.max().to_pydatetime()
                distinct_days = len(dates.dt.date.unique())
                persistence_days = max(1, distinct_days)
                detection_count = len(group)
                recurrence_freq = round(detection_count / persistence_days, 2)

                if len(group) > 1:
                    sorted_g = group.sort_values("acquisition_date")
                    frp_trend = round(float(sorted_g.iloc[-1]["frp"] - sorted_g.iloc[0]["frp"]), 2)
                else:
                    frp_trend = 0.0

                base_key = f"c_{round(centroid_lat, 3)}_{round(centroid_lon, 3)}"
                cluster_key = base_key
                if cluster_key in existing_keys:
                    cluster_key = f"{base_key}_{int(group['id'].iloc[0])}"
                suffix_i = 1
                while cluster_key in existing_keys:
                    cluster_key = f"{base_key}_{int(group['id'].iloc[0])}_{suffix_i}"
                    suffix_i += 1
                existing_keys.add(cluster_key)

                if facility_tree is not None:
                    f_dist_rad, f_idx = facility_tree.query(np.radians([[centroid_lat, centroid_lon]]), k=1)
                    d_km = round(float(f_dist_rad[0][0] * kms_per_radian), 2)
                    nearest_fac = cached_facilities[int(f_idx[0][0])]
                    if d_km <= 50.0:
                        dist_km = d_km
                        facility_name = nearest_fac.name
                        facility = {
                            "name": nearest_fac.name,
                            "facility_type": nearest_fac.facility_type,
                            "latitude": nearest_fac.latitude,
                            "longitude": nearest_fac.longitude,
                            "osm_id": nearest_fac.osm_id,
                            "distance_km": d_km,
                        }
                    else:
                        dist_km = None
                        facility_name = "NO_NEARBY_INDUSTRIAL_FEATURE"
                        facility = {"name": facility_name, "distance_km": None}
                else:
                    dist_km = None
                    facility_name = "NO_NEARBY_INDUSTRIAL_FEATURE"
                    facility = {"name": facility_name, "distance_km": None}

                sat_info = {
                    "status": "UNAVAILABLE",
                    "satellite_name": "UNAVAILABLE",
                    "landsat_scene_id": "UNAVAILABLE",
                    "sentinel2_scene_id": "UNAVAILABLE",
                    "thermal_source": "UNAVAILABLE",
                    "optical_source": "UNAVAILABLE",
                    "thermal_unavailable_reason": "Synchronous STAC pixel verification deferred to keep ingestion within memory limits",
                    "optical_unavailable_reason": "Synchronous STAC pixel verification deferred to keep ingestion within memory limits",
                    "observation_datetime": None,
                    "cloud_percentage": None,
                    "valid_pixel_percentage": None,
                    "hotspot_max_temp_c": None,
                    "surrounding_median_temp_c": None,
                    "thermal_anomaly_c": None,
                    "ndvi_median": None,
                    "time_difference_hours": None,
                    "temporal_match_quality": "INVALID",
                    "satellite_data_available": 0,
                    "thermal_data_available": 0,
                    "optical_data_available": 0,
                }

                c_obj = HotspotCluster(
                    cluster_key=cluster_key,
                    centroid_lat=centroid_lat,
                    centroid_lon=centroid_lon,
                    avg_frp=avg_frp,
                    max_frp=max_frp,
                    avg_brightness=avg_brightness,
                    max_brightness=max_brightness,
                    avg_confidence=avg_confidence,
                    frp_trend=frp_trend,
                    detection_count=detection_count,
                    first_detected=first_detected,
                    last_detected=last_detected,
                    persistence_days=persistence_days,
                    recurrence_freq=recurrence_freq,
                    dist_to_nearest_industry_km=dist_km,
                    nearest_industry_name=facility_name,
                    satellite_name=sat_info["satellite_name"],
                    landsat_scene_id=sat_info["landsat_scene_id"],
                    sentinel2_scene_id=sat_info["sentinel2_scene_id"],
                    thermal_source=sat_info["thermal_source"],
                    optical_source=sat_info["optical_source"],
                    thermal_unavailable_reason=sat_info["thermal_unavailable_reason"],
                    optical_unavailable_reason=sat_info["optical_unavailable_reason"],
                    satellite_status=sat_info["status"],
                    temporal_match_quality=sat_info["temporal_match_quality"],
                    satellite_data_available=0,
                    thermal_data_available=0,
                    optical_data_available=0,
                    satellite_evidence_strength="INSUFFICIENT SATELLITE DATA",
                    fire_evidence_status="INSUFFICIENT_DATA",
                    authorization_status="NOT_FOUND_IN_AVAILABLE_REGISTRY",
                )
                new_cluster_pairs.append((c_obj, last_detected, group, facility, sat_info))

            # Optional bounded STAC enrichment on top-FRP new clusters
            if max_stac_enrich > 0 and new_cluster_pairs:
                ranked = sorted(new_cluster_pairs, key=lambda x: x[0].max_frp, reverse=True)
                for c_obj, last_dt, _, _, sat_info in ranked[:max_stac_enrich]:
                    try:
                        fetched = verify_hotspot_stac_satellite(c_obj.centroid_lat, c_obj.centroid_lon, last_dt)
                        sat_info.update(fetched)
                        c_obj.satellite_name = fetched.get("satellite_name")
                        c_obj.landsat_scene_id = fetched.get("landsat_scene_id")
                        c_obj.sentinel2_scene_id = fetched.get("sentinel2_scene_id")
                        c_obj.thermal_source = fetched.get("thermal_source")
                        c_obj.optical_source = fetched.get("optical_source")
                        c_obj.thermal_unavailable_reason = fetched.get("thermal_unavailable_reason")
                        c_obj.optical_unavailable_reason = fetched.get("optical_unavailable_reason")
                        c_obj.satellite_status = fetched.get("status", "UNAVAILABLE")
                        c_obj.cloud_percentage = fetched.get("cloud_percentage")
                        c_obj.valid_pixel_percentage = fetched.get("valid_pixel_percentage")
                        c_obj.hotspot_max_temp_c = fetched.get("hotspot_max_temp_c")
                        c_obj.surrounding_median_temp_c = fetched.get("surrounding_median_temp_c")
                        c_obj.thermal_anomaly_c = fetched.get("thermal_anomaly_c")
                        c_obj.ndvi_median = fetched.get("ndvi_median")
                        c_obj.time_difference_hours = fetched.get("time_difference_hours")
                        c_obj.temporal_match_quality = fetched.get("temporal_match_quality", "INVALID")
                        obs_str = fetched.get("observation_datetime")
                        c_obj.observation_datetime = datetime.fromisoformat(obs_str.replace("Z", "+00:00")).replace(tzinfo=None) if obs_str else None
                        c_obj.satellite_data_available = int(fetched.get("satellite_data_available") or 0)
                        c_obj.thermal_data_available = int(fetched.get("thermal_data_available") or 0)
                        c_obj.optical_data_available = int(fetched.get("optical_data_available") or 0)
                    except Exception as stac_err:
                        print(f"[SATELLITE WARNING] Bounded STAC lookup skipped: {stac_err}")

            # Score, classify, and persist new clusters
            for c_obj, _, group, facility, sat_info in new_cluster_pairs:
                sat_ev = get_satellite_evidence_strength(
                    thermal_data_available=c_obj.thermal_data_available,
                    optical_data_available=c_obj.optical_data_available,
                    temporal_match_quality=c_obj.temporal_match_quality,
                    cloud_percentage=c_obj.cloud_percentage,
                    thermal_anomaly_c=c_obj.thermal_anomaly_c,
                )
                c_obj.satellite_evidence_strength = sat_ev
                c_obj.fire_evidence_status = "EVIDENCE_AVAILABLE" if sat_ev in ("STRONG SATELLITE EVIDENCE", "MODERATE SATELLITE EVIDENCE") else "INSUFFICIENT_DATA"

                risk_data = calculate_evidence_risk_score(
                    max_frp=c_obj.max_frp,
                    persistence_days=c_obj.persistence_days,
                    detection_count=c_obj.detection_count,
                    dist_to_nearest_industry_km=c_obj.dist_to_nearest_industry_km,
                    satellite_status=c_obj.satellite_status,
                    temporal_match_quality=c_obj.temporal_match_quality,
                    thermal_anomaly_c=c_obj.thermal_anomaly_c,
                    cloud_percentage=c_obj.cloud_percentage,
                    satellite_data_available=c_obj.satellite_data_available,
                )
                c_obj.risk_score = risk_data["risk_score"]
                c_obj.evidence_json = {
                    "risk_breakdown": risk_data["evidence"],
                    "stac_satellite": sat_info,
                    "osm_facility": facility,
                }
                cls_res = classify_cluster_evidence(db, {
                    "centroid_lat": c_obj.centroid_lat,
                    "centroid_lon": c_obj.centroid_lon,
                    "avg_frp": c_obj.avg_frp,
                    "max_frp": c_obj.max_frp,
                    "persistence_days": c_obj.persistence_days,
                    "recurrence_freq": c_obj.recurrence_freq,
                    "dist_to_nearest_industry_km": c_obj.dist_to_nearest_industry_km,
                    "satellite_status": c_obj.satellite_status,
                    "satellite_evidence_strength": c_obj.satellite_evidence_strength,
                    "fire_evidence_status": c_obj.fire_evidence_status,
                    "risk_score": c_obj.risk_score,
                }, verified_count=verified_count)
                c_obj.predicted_class = cls_res["predicted_class"]
                c_obj.ml_model_status = cls_res["ml_model_status"]
                db.add(c_obj)
                clusters_created += 1

            db.flush()

            for c_obj, _, group, _, _ in new_cluster_pairs:
                for _, row in group.iterrows():
                    ind_risk = calculate_individual_hotspot_risk_score(
                        frp=float(row["frp"]),
                        brightness=float(row["brightness"]) if pd.notnull(row["brightness"]) else None,
                        confidence=float(row["confidence"]),
                        dist_to_nearest_industry_km=c_obj.dist_to_nearest_industry_km,
                        satellite_data_available=int(c_obj.satellite_data_available or 0),
                        cloud_percentage=c_obj.cloud_percentage,
                        temporal_match_quality=c_obj.temporal_match_quality,
                        thermal_anomaly_c=c_obj.thermal_anomaly_c,
                    )
                    raw_update_mappings.append({
                        "id": int(row["id"]),
                        "cluster_id": c_obj.id,
                        "risk_score": ind_risk["risk_score"],
                        "risk_level": ind_risk["risk_level"],
                    })

        _bulk_update_raw_hotspots(db, raw_update_mappings)
        db.commit()
        gc.collect()

        return {
            "clusters_updated": clusters_updated,
            "clusters_created": clusters_created,
            "hotspots_assigned": len(raw_update_mappings),
        }
    except Exception:
        db.rollback()
        raise


def process_hotspot_features(
    db: Session,
    kms_per_radian: float = 6371.0,
    eps_km: float = 3.5,
    min_samples: int = 1,
    max_clusters: int = None,
) -> int:
    """
    Groups real accumulated DB raw FIRMS hotspots into spatial DBSCAN clusters,
    performs satellite raster analysis (Landsat LST thermal & Sentinel-2 NDVI) where missing,
    queries cached OSM industrial facilities, computes historical persistence, and updates cluster records.
    Uses 0% synthetic/mock data and lightweight tuple/bulk-mapping memory patterns.
    """
    raw_tuples = db.query(
        RawHotspot.id,
        RawHotspot.latitude,
        RawHotspot.longitude,
        RawHotspot.frp,
        RawHotspot.brightness,
        RawHotspot.confidence,
        RawHotspot.acquisition_date,
    ).all()
    if not raw_tuples:
        print("No raw hotspots found in database to process.")
        return 0

    print(f"Processing spatial DBSCAN clustering and real raster pixel analysis on {len(raw_tuples)} raw FIRMS hotspots...")

    data = [
        {
            "id": r[0],
            "latitude": r[1],
            "longitude": r[2],
            "frp": r[3],
            "brightness": r[4],
            "confidence": r[5],
            "acquisition_date": r[6],
        }
        for r in raw_tuples
    ]

    import numpy as np
    import pandas as pd
    from sklearn.cluster import DBSCAN

    df = pd.DataFrame(data)
    coords_rad = np.radians(df[["latitude", "longitude"]].values)
    epsilon = eps_km / kms_per_radian

    dbscan = DBSCAN(eps=epsilon, min_samples=min_samples, metric="haversine")
    df["cluster_label"] = dbscan.fit_predict(coords_rad)

    cluster_groups = list(df.groupby("cluster_label"))
    if max_clusters:
        cluster_groups = cluster_groups[:max_clusters]

    total_groups = len(cluster_groups)
    print(f"\n[CLUSTERING PIPELINE] DBSCAN partitioned {len(raw_tuples)} hotspots into {total_groups} clusters.")
    print(f"[CLUSTERING PIPELINE] Stage 1: Creating and saving basic clusters immediately...")

    existing_clusters_by_key = {c.cluster_key: c for c in db.query(HotspotCluster).all()}
    cached_facilities = db.query(IndustrialFacility).all()
    print(f"[OSM ENRICHMENT] Loaded {len(cached_facilities)} cached industrial facilities from database.")

    staged_clusters = []
    cluster_hotspot_map = {}

    for _, group in cluster_groups:
        centroid_lat = float(group["latitude"].mean())
        centroid_lon = float(group["longitude"].mean())
        avg_frp = float(group["frp"].mean())
        max_frp = float(group["frp"].max())

        avg_brightness = round(float(group["brightness"].mean()), 2) if "brightness" in group and group["brightness"].notnull().any() else None
        max_brightness = round(float(group["brightness"].max()), 2) if "brightness" in group and group["brightness"].notnull().any() else None
        avg_confidence = round(float(group["confidence"].mean()), 1) if "confidence" in group and group["confidence"].notnull().any() else None

        dates = pd.to_datetime(group["acquisition_date"])
        first_detected = dates.min().to_pydatetime()
        last_detected = dates.max().to_pydatetime()

        distinct_days = len(dates.dt.date.unique())
        persistence_days = max(1, distinct_days)
        detection_count = len(group)
        recurrence_freq = round(detection_count / persistence_days, 2)

        if len(group) > 1:
            sorted_g = group.sort_values("acquisition_date")
            frp_trend = round(float(sorted_g.iloc[-1]["frp"] - sorted_g.iloc[0]["frp"]), 2)
        else:
            frp_trend = 0.0

        cluster_key = f"c_{round(centroid_lat, 3)}_{round(centroid_lon, 3)}"
        c_obj = existing_clusters_by_key.get(cluster_key)

        base_risk = min(99.0, max(15.0, round(float(max_frp * 1.4 + persistence_days * 4.0 + (detection_count * 2.0)), 1)))

        if c_obj:
            c_obj.centroid_lat = centroid_lat
            c_obj.centroid_lon = centroid_lon
            c_obj.avg_frp = avg_frp
            c_obj.max_frp = max_frp
            c_obj.avg_brightness = avg_brightness
            c_obj.max_brightness = max_brightness
            c_obj.avg_confidence = avg_confidence
            c_obj.frp_trend = frp_trend
            c_obj.detection_count = detection_count
            c_obj.first_detected = first_detected
            c_obj.last_detected = last_detected
            c_obj.persistence_days = persistence_days
            c_obj.recurrence_freq = recurrence_freq
            if not c_obj.risk_score:
                c_obj.risk_score = base_risk
            if not c_obj.predicted_class:
                c_obj.predicted_class = "HIGH_CONFIDENCE_WILDFIRE" if base_risk > 70 else "SUSPECTED_THERMAL_ANOMALY"
        else:
            c_obj = HotspotCluster(
                cluster_key=cluster_key,
                centroid_lat=centroid_lat,
                centroid_lon=centroid_lon,
                avg_frp=avg_frp,
                max_frp=max_frp,
                avg_brightness=avg_brightness,
                max_brightness=max_brightness,
                avg_confidence=avg_confidence,
                frp_trend=frp_trend,
                detection_count=detection_count,
                first_detected=first_detected,
                last_detected=last_detected,
                persistence_days=persistence_days,
                recurrence_freq=recurrence_freq,
                risk_score=base_risk,
                predicted_class="HIGH_CONFIDENCE_WILDFIRE" if base_risk > 70 else "SUSPECTED_THERMAL_ANOMALY",
                authorization_status="UNKNOWN",
                satellite_status="PROCESSING_ENRICHMENT",
                satellite_evidence_strength="INSUFFICIENT_DATA",
                fire_evidence_status="PROCESSING",
            )
            db.add(c_obj)
            existing_clusters_by_key[cluster_key] = c_obj

        staged_clusters.append((c_obj, last_detected, group))
        cluster_hotspot_map[c_obj] = group["id"].tolist()

    db.commit()
    print(f"[CLUSTERING PIPELINE] Successfully created/saved {len(staged_clusters)} basic clusters to database!")

    initial_updates = []
    for c_obj, h_ids in cluster_hotspot_map.items():
        r_score = float(c_obj.risk_score or 0.0)
        r_lvl = "HIGH" if r_score > 70 else ("MEDIUM" if r_score > 40 else "LOW")
        for hid in h_ids:
            initial_updates.append({"id": int(hid), "cluster_id": c_obj.id, "risk_score": r_score, "risk_level": r_lvl})
    _bulk_update_raw_hotspots(db, initial_updates)
    db.commit()
    print(f"[CLUSTERING PIPELINE] Linked constituent hotspots. All {len(staged_clusters)} clusters are now LIVE for API requests.\n")

    print(f"[CLUSTERING PIPELINE] Stage 2: Running feature enrichment (OSM proximity & satellite raster)...")
    clusters_matched_industry = 0
    clusters_no_nearby_industry = 0
    cluster_count = 0
    final_updates = []

    for idx, (c_obj, last_detected, _) in enumerate(staged_clusters, 1):
        centroid_lat = c_obj.centroid_lat
        centroid_lon = c_obj.centroid_lon
        max_frp = c_obj.max_frp
        avg_frp = c_obj.avg_frp
        persistence_days = c_obj.persistence_days
        detection_count = c_obj.detection_count
        recurrence_freq = c_obj.recurrence_freq

        facility = get_nearest_industrial_facility(
            db, centroid_lat, centroid_lon,
            cached_facilities=cached_facilities,
            allow_live_query=False,
        )
        dist_km = facility.get("distance_km")
        facility_name = facility.get("name", "NO_NEARBY_INDUSTRIAL_FEATURE")

        if dist_km is not None:
            clusters_matched_industry += 1
        else:
            clusters_no_nearby_industry += 1

        c_obj.dist_to_nearest_industry_km = dist_km
        c_obj.nearest_industry_name = facility_name

        if c_obj.landsat_scene_id and c_obj.landsat_scene_id != "UNAVAILABLE" and c_obj.hotspot_max_temp_c is not None:
            sat_evidence = c_obj.satellite_evidence_strength or "MODERATE SATELLITE EVIDENCE"
            fire_evidence_status = c_obj.fire_evidence_status or "EVIDENCE_AVAILABLE"
        else:
            try:
                sat_info = verify_hotspot_stac_satellite(centroid_lat, centroid_lon, last_detected)
            except Exception as sat_err:
                print(f"[SATELLITE WARNING] Cluster #{c_obj.id} STAC query skipped due to error: {sat_err}")
                sat_info = {
                    "status": "UNAVAILABLE",
                    "satellite_name": "Multi-Satellite STAC",
                    "landsat_scene_id": "UNAVAILABLE",
                    "sentinel2_scene_id": "UNAVAILABLE",
                    "thermal_source": "UNAVAILABLE",
                    "optical_source": "UNAVAILABLE",
                    "thermal_unavailable_reason": str(sat_err),
                    "optical_unavailable_reason": str(sat_err),
                    "thermal_asset_used": None,
                    "observation_datetime": None,
                    "cloud_percentage": None,
                    "valid_pixel_percentage": None,
                    "hotspot_max_temp_c": None,
                    "hotspot_mean_temp_c": None,
                    "surrounding_median_temp_c": None,
                    "thermal_anomaly_c": None,
                    "ndvi_median": None,
                    "time_difference_hours": None,
                    "temporal_match_quality": "INVALID",
                    "quality_flag": "RASTER_UNAVAILABLE",
                    "satellite_data_available": 0,
                    "thermal_data_available": 0,
                    "optical_data_available": 0,
                }

            sat_evidence = get_satellite_evidence_strength(
                thermal_data_available=sat_info["thermal_data_available"],
                optical_data_available=sat_info["optical_data_available"],
                temporal_match_quality=sat_info["temporal_match_quality"],
                cloud_percentage=sat_info.get("cloud_percentage"),
                thermal_anomaly_c=sat_info.get("thermal_anomaly_c"),
            )

            fire_evidence_status = "INSUFFICIENT_DATA"
            if sat_evidence in ["STRONG SATELLITE EVIDENCE", "MODERATE SATELLITE EVIDENCE"]:
                fire_evidence_status = "EVIDENCE_AVAILABLE"

            risk_data = calculate_evidence_risk_score(
                max_frp=max_frp,
                persistence_days=persistence_days,
                detection_count=detection_count,
                dist_to_nearest_industry_km=dist_km,
                satellite_status=sat_info["status"],
                temporal_match_quality=sat_info["temporal_match_quality"],
                thermal_anomaly_c=sat_info.get("thermal_anomaly_c"),
                cloud_percentage=sat_info.get("cloud_percentage"),
                satellite_data_available=sat_info["satellite_data_available"],
            )

            obs_dt = datetime.fromisoformat(sat_info["observation_datetime"].replace("Z", "+00:00")).replace(tzinfo=None) if sat_info.get("observation_datetime") else None
            c_obj.satellite_name = sat_info.get("satellite_name")
            c_obj.landsat_scene_id = sat_info.get("landsat_scene_id")
            c_obj.sentinel2_scene_id = sat_info.get("sentinel2_scene_id")
            c_obj.thermal_source = sat_info.get("thermal_source")
            c_obj.optical_source = sat_info.get("optical_source")
            c_obj.thermal_unavailable_reason = sat_info.get("thermal_unavailable_reason")
            c_obj.optical_unavailable_reason = sat_info.get("optical_unavailable_reason")
            c_obj.satellite_status = sat_info["status"]
            c_obj.cloud_percentage = sat_info.get("cloud_percentage")
            c_obj.valid_pixel_percentage = sat_info.get("valid_pixel_percentage")
            c_obj.hotspot_max_temp_c = sat_info.get("hotspot_max_temp_c")
            c_obj.surrounding_median_temp_c = sat_info.get("surrounding_median_temp_c")
            c_obj.thermal_anomaly_c = sat_info.get("thermal_anomaly_c")
            c_obj.ndvi_median = sat_info.get("ndvi_median")
            c_obj.time_difference_hours = sat_info.get("time_difference_hours")
            c_obj.temporal_match_quality = sat_info["temporal_match_quality"]
            c_obj.observation_datetime = obs_dt
            c_obj.satellite_data_available = sat_info["satellite_data_available"]
            c_obj.thermal_data_available = sat_info["thermal_data_available"]
            c_obj.optical_data_available = sat_info["optical_data_available"]
            c_obj.satellite_evidence_strength = sat_evidence
            c_obj.fire_evidence_status = fire_evidence_status
            c_obj.risk_score = risk_data["risk_score"]
            c_obj.evidence_json = {
                "risk_breakdown": risk_data["evidence"],
                "stac_satellite": sat_info,
                "osm_facility": facility,
            }

        cluster_feature_dict = {
            "centroid_lat": centroid_lat,
            "centroid_lon": centroid_lon,
            "avg_frp": avg_frp,
            "max_frp": max_frp,
            "persistence_days": persistence_days,
            "recurrence_freq": recurrence_freq,
            "dist_to_nearest_industry_km": dist_km,
            "satellite_status": c_obj.satellite_status,
            "satellite_evidence_strength": sat_evidence,
            "fire_evidence_status": fire_evidence_status,
            "risk_score": c_obj.risk_score,
        }
        classification_res = classify_cluster_evidence(db, cluster_feature_dict)
        c_obj.predicted_class = classification_res["predicted_class"]
        c_obj.ml_model_status = classification_res["ml_model_status"]

        r_score = float(c_obj.risk_score or 0.0)
        r_lvl = "HIGH" if r_score > 70 else ("MEDIUM" if r_score > 40 else "LOW")
        for hid in cluster_hotspot_map.get(c_obj, []):
            final_updates.append({"id": int(hid), "cluster_id": c_obj.id, "risk_score": r_score, "risk_level": r_lvl})

        cluster_count += 1
        if idx % 100 == 0 or idx == total_groups:
            _bulk_update_raw_hotspots(db, final_updates)
            final_updates.clear()
            db.commit()
            pct = round(idx / total_groups * 100.0, 1)
            print(f"[FEATURE ENRICHMENT PROGRESS] Enriched {idx}/{total_groups} clusters ({pct}%)...")

    if final_updates:
        _bulk_update_raw_hotspots(db, final_updates)
    db.commit()
    gc.collect()

    print(f"\n==================== [CLUSTERING & ENRICHMENT COMPLETE] ====================")
    print(f"[PIPELINE SUMMARY] Total Clusters Processed   : {cluster_count}")
    print(f"[PIPELINE SUMMARY] Clusters Matched Industry  : {clusters_matched_industry}")
    print(f"[PIPELINE SUMMARY] Clusters No Nearby Industry: {clusters_no_nearby_industry}")
    print(f"[PIPELINE SUMMARY] Facilities in Database     : {len(cached_facilities)}")
    print(f"============================================================================\n")
    return cluster_count


if __name__ == "__main__":
    init_db()
    db = SessionLocal()
    try:
        res = process_incremental_hotspots(db)
        print(f"\n--- INCREMENTAL FEATURE PIPELINE RESULT ---\n{res}")
    finally:
        db.close()
