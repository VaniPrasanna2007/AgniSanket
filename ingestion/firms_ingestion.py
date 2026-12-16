from __future__ import annotations

import os
import io
import math
import requests
from datetime import datetime
from dotenv import load_dotenv
from sqlalchemy.orm import Session
from db.database import SessionLocal, init_db
from db.models import RawHotspot

# Load environment variables from .env or .env.example
load_dotenv(dotenv_path=".env")
if not os.getenv("FIRMS_MAP_KEY") or os.getenv("FIRMS_MAP_KEY") in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE"):
    load_dotenv(dotenv_path=".env.example")

DEFAULT_FIRMS_SOURCES = ["VIIRS_SNPP_NRT", "VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT", "MODIS_NRT"]


def _get_firms_map_key(map_key: str = None) -> str:
    key = (map_key or os.getenv("FIRMS_MAP_KEY") or "").strip()
    if not key or key in ("your_firms_map_key_here", "YOUR_NASA_FIRMS_MAP_KEY_HERE"):
        raise ValueError(
            "FIRMS_MAP_KEY missing or invalid in environment variables. "
            "Set a valid NASA FIRMS MAP_KEY in environment configuration."
        )
    return key


def format_bbox(bbox_str: str = None) -> str:
    """Format bbox string into integer bounds required by NASA FIRMS Area API."""
    raw_bbox = bbox_str or os.getenv("BBOX", "68.7,8.0,97.25,35.5")
    try:
        parts = [float(p.strip()) for p in raw_bbox.split(",")]
        if len(parts) == 4:
            min_lon = int(math.floor(parts[0]))
            min_lat = int(math.floor(parts[1]))
            max_lon = int(math.ceil(parts[2]))
            max_lat = int(math.ceil(parts[3]))
            return f"{min_lon},{min_lat},{max_lon},{max_lat}"
    except Exception:
        pass
    return "68,8,98,36"


def get_real_firms_data(
    map_key: str = None,
    days: int = 2,
    sources: list = None,
    return_metadata: bool = False,
):
    """
    Fetches real active fire detections directly from official NASA FIRMS Area API.
    Uses 0% synthetic/mock data. Never logs the API MAP_KEY.
    """
    key = _get_firms_map_key(map_key)
    target_sources = list(sources) if sources else list(DEFAULT_FIRMS_SOURCES)
    bbox_formatted = format_bbox()
    all_records = []
    source_counts = {}
    failed_sources = {}

    days_capped = min(max(1, int(days)), 10)
    print(f"\n==================== [NASA FIRMS INGESTION INITIATED] ====================")
    print(f"[FIRMS PIPELINE] Requested Days       : {days} (Capped: {days_capped})")
    print(f"[FIRMS PIPELINE] Geographic Bounds    : {bbox_formatted} [MinLon,MinLat,MaxLon,MaxLat]")
    print(f"[FIRMS PIPELINE] Target Satellites    : {', '.join(target_sources)}")
    print(f"==========================================================================\n")

    import pandas as pd

    for src in target_sources:
        url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{src}/{bbox_formatted}/{days_capped}"
        redacted_url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/***REDACTED***/{src}/{bbox_formatted}/{days_capped}"
        print(f"[FIRMS PIPELINE] Fetching source '{src}' from {redacted_url} ...")
        try:
            res = requests.get(url, timeout=25)
            if res.status_code in (401, 403):
                raise ValueError(f"NASA FIRMS API authentication failed (HTTP {res.status_code}) for {src}.")
            if res.status_code == 429:
                failed_sources[src] = "HTTP 429 rate limited"
                print(f"[FIRMS PIPELINE WARNING] Source {src} rate limited (HTTP 429).")
                continue
            if res.status_code != 200:
                failed_sources[src] = f"HTTP {res.status_code}"
                print(f"[FIRMS PIPELINE WARNING] Source {src} returned HTTP {res.status_code}.")
                continue

            content = res.text.strip()
            if "Invalid MAP_KEY" in content or content.startswith("Error"):
                raise ValueError(f"NASA FIRMS API Key Error: {content[:200]}")

            if len(content.splitlines()) <= 1:
                source_counts[src] = 0
                print(f"[FIRMS PIPELINE] NASA FIRMS returned 0 active hotspots for source {src}.")
                continue

            df = pd.read_csv(io.StringIO(content))
            records = parse_and_clean_firms_dataframe(df, src)
            source_counts[src] = len(records)
            print(f"[FIRMS PIPELINE] Source '{src}': Parsed {len(records)} active hotspot records.")
            all_records.extend(records)

        except ValueError:
            raise
        except Exception as e:
            failed_sources[src] = str(e)
            print(f"[FIRMS PIPELINE WARNING] Error querying NASA FIRMS source {src}: {e}")

    if len(failed_sources) == len(target_sources):
        raise RuntimeError(f"All NASA FIRMS sources failed: {failed_sources}")

    if all_records:
        all_dates = [r["acquisition_date"] for r in all_records if r.get("acquisition_date")]
        actual_start = min(all_dates).strftime("%Y-%m-%d %H:%M:%S") if all_dates else "N/A"
        actual_end = max(all_dates).strftime("%Y-%m-%d %H:%M:%S") if all_dates else "N/A"
    else:
        actual_start, actual_end = "N/A", "N/A"

    print(f"\n==================== [NASA FIRMS INGESTION SUMMARY] ====================")
    print(f"[FIRMS PIPELINE] Total Records Fetched: {len(all_records)}")
    print(f"[FIRMS PIPELINE] Actual Date Range    : {actual_start} to {actual_end}")
    print(f"[FIRMS PIPELINE] Geographic Bounds    : {bbox_formatted}")
    print(f"[FIRMS PIPELINE] Source Counts        : {source_counts}")
    if failed_sources:
        print(f"[FIRMS PIPELINE] Failed Sources       : {failed_sources}")
    print(f"========================================================================\n")

    if return_metadata:
        return {
            "records": all_records,
            "source_counts": source_counts,
            "failed_sources": failed_sources,
            "sources_queried": target_sources,
            "bbox": bbox_formatted,
            "latest_observation_at": max((r["acquisition_date"] for r in all_records if r.get("acquisition_date")), default=None),
        }
    return all_records


def parse_and_clean_firms_dataframe(df, default_source: str = "VIIRS_SNPP_NRT") -> list:
    """Parses real NASA FIRMS CSV dataframe into validated dictionary records."""
    import pandas as pd

    records = []
    for _, row in df.iterrows():
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            if not (math.isfinite(lat) and math.isfinite(lon)):
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue

            frp = float(row["frp"]) if "frp" in row and pd.notnull(row["frp"]) else 0.0
            if not math.isfinite(frp) or frp < 0.0:
                continue

            brightness = None
            if "bright_ti4" in row and pd.notnull(row["bright_ti4"]):
                b_val = float(row["bright_ti4"])
                if math.isfinite(b_val):
                    brightness = b_val
            elif "brightness" in row and pd.notnull(row["brightness"]):
                b_val = float(row["brightness"])
                if math.isfinite(b_val):
                    brightness = b_val

            conf_val = row.get("confidence", "80")
            conf_lower = str(conf_val).strip().lower()
            if conf_lower in ("n", "nominal"):
                confidence = 80.0
            elif conf_lower in ("h", "high"):
                confidence = 95.0
            elif conf_lower in ("l", "low"):
                confidence = 50.0
            else:
                try:
                    confidence = float(conf_val)
                    if not math.isfinite(confidence):
                        confidence = 75.0
                    confidence = min(100.0, max(0.0, confidence))
                except Exception:
                    confidence = 75.0

            acq_date_str = str(row["acq_date"]).strip()
            acq_time_raw = str(row.get("acq_time", "0000")).strip()
            if "." in acq_time_raw:
                acq_time_raw = acq_time_raw.split(".")[0]
            acq_time_str = acq_time_raw.zfill(4)
            hours = int(acq_time_str[:2])
            minutes = int(acq_time_str[2:4])
            if not (0 <= hours <= 23 and 0 <= minutes <= 59):
                continue

            dt = pd.to_datetime(acq_date_str).to_pydatetime()
            dt = dt.replace(hour=hours, minute=minutes, second=0, microsecond=0, tzinfo=None)

            satellite = str(row.get("satellite", default_source)).strip() or default_source
            daynight = str(row.get("daynight", "D")).strip()

            records.append({
                "latitude": lat,
                "longitude": lon,
                "brightness": brightness,
                "frp": frp,
                "confidence": confidence,
                "acquisition_date": dt,
                "satellite": satellite,
                "source_feed": default_source,
                "daynight": daynight,
                "raw_json": row.to_json()
            })
        except Exception as err:
            print(f"Error parsing FIRMS row: {err}")
            continue

    return records


def ingest_raw_hotspots_with_ids(db: Session, records: list) -> tuple[int, list[int]]:
    """
    Persists real FIRMS records into DB without wiping historical data.
    Uses deterministic set-based deduplication matching (latitude, longitude, acquisition_date).
    Returns (inserted_count, inserted_ids) with atomic commit/rollback.
    """
    if not records:
        print("[FIRMS PIPELINE] 0 records to insert.")
        return 0, []

    min_date = min((r["acquisition_date"] for r in records if r.get("acquisition_date")), default=None)
    existing_query = db.query(RawHotspot.latitude, RawHotspot.longitude, RawHotspot.acquisition_date)
    if min_date:
        existing_query = existing_query.filter(RawHotspot.acquisition_date >= min_date)

    existing_set = set(
        (round(float(row[0]), 5), round(float(row[1]), 5), row[2])
        for row in existing_query.all()
    )

    now_utc = datetime.utcnow()
    new_objects = []
    for r in records:
        key = (round(float(r["latitude"]), 5), round(float(r["longitude"]), 5), r["acquisition_date"])
        if key not in existing_set:
            existing_set.add(key)
            new_objects.append(RawHotspot(
                latitude=r["latitude"],
                longitude=r["longitude"],
                brightness=r.get("brightness"),
                frp=r["frp"],
                confidence=r["confidence"],
                acquisition_date=r["acquisition_date"],
                ingested_at=now_utc,
                source_feed=r.get("source_feed"),
                satellite=r["satellite"],
                raw_json=r.get("raw_json")
            ))

    inserted_ids = []
    if new_objects:
        try:
            db.add_all(new_objects)
            db.flush()
            inserted_ids = [obj.id for obj in new_objects]
            db.commit()
        except Exception:
            db.rollback()
            raise

    inserted_count = len(inserted_ids)
    total_in_db = db.query(RawHotspot).count()
    print(f"\n[FIRMS PIPELINE PERSISTENCE] New Raw Hotspots Inserted: {inserted_count}")
    print(f"[FIRMS PIPELINE PERSISTENCE] Total Raw Hotspots in DB : {total_in_db}\n")
    return inserted_count, inserted_ids


def ingest_raw_hotspots(db: Session, records: list) -> int:
    """Backward-compatible wrapper returning count of newly ingested raw hotspots."""
    count, _ = ingest_raw_hotspots_with_ids(db, records)
    return count


if __name__ == "__main__":
    init_db()
    db = SessionLocal()
    try:
        hotspots = get_real_firms_data(days=2)
        count = ingest_raw_hotspots(db, hotspots)
        print(f"\n=======================================================")
        print(f"--- NASA FIRMS API TEST SUCCESSFUL ---")
        print(f"Total Real Hotspots Retrieved from NASA: {len(hotspots)}")
        print(f"New Real Hotspots Stored in Database: {count}")
        print(f"Total Hotspots in DB Table: {db.query(RawHotspot).count()}")
        if hotspots:
            print("\nSample Real Hotspot Record from NASA FIRMS:")
            print({k: v for k, v in hotspots[0].items() if k != "raw_json"})
        print(f"=======================================================\n")
    except Exception as e:
        print(f"\n--- FIRMS VERIFICATION FAILED ---")
        print(f"Error: {e}")
    finally:
        db.close()
