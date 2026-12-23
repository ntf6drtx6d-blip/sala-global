# pvgis_client.py
import os, json, time, math, hashlib
from pathlib import Path

# External deps used at runtime by main/simulate; keep imports local in request functions
# so the module can be imported even if requests isn't installed yet.

# ---------- Simple location parser (coords-first) ----------
def parse_location_input(city_or_coords: str, country: str = "") -> dict:
    """
    Accepts either 'lat, lon' or a city name. For robustness in offline/scripted use
    we fully support coordinates. If a city name (no comma) is given, we return an error
    so the caller can prompt the user to enter coordinates.
    Returns dict with keys: lat, lon, name, display, label, country.
    """
    s = (city_or_coords or "").strip()
    ctry = (country or "").strip()

    def _mk(lat, lon, name=None, display=None):
        lab = f"{lat:.4f}, {lon:.4f}"
        return {"lat": float(lat), "lon": float(lon),
                "name": name, "display": display, "label": lab,
                "country": ctry}

    if "," in s:
        parts = [p.strip() for p in s.split(",")]
        if len(parts) == 2:
            try:
                lat = float(parts[0]); lon = float(parts[1])
                return _mk(lat, lon)
            except Exception:
                pass
    # If we got here, treat as unsupported city-only input
    raise ValueError("Please enter coordinates as 'lat, lon' (e.g., 45.043, 1.490).")

class PvgisUnavailable(RuntimeError):
    """PVGIS itself is not answering - refused, unreachable or serving an
    error page. Separate from a bad request or an unexpected payload,
    because nothing about the study caused it and nothing in the study can
    fix it: the only honest thing to tell the user is that the external
    solar database is down."""


# ---------- Local cache helpers used by simulate.py ----------
from utils import CACHE_PATH as _CACHE_PATH  # ~/.pvgis_cache.json

def load_cache() -> dict:
    try:
        if _CACHE_PATH.exists():
            return json.loads(_CACHE_PATH.read_text())
    except Exception:
        pass
    return {}

def save_cache(cache: dict):
    try:
        _CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
    except Exception:
        pass

# ---------- Robust PVGIS HTTP helpers ----------
def _pvgis_session():
    import requests
    from urllib3.util import Retry
    from requests.adapters import HTTPAdapter

    s = requests.Session()
    retries = Retry(
        total=6, read=6, connect=6,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"])
    )
    s.headers.update({
        "User-Agent": "S4GA-PVCalc/1.0 (+contact: supportsales@solutions4ga.com)",
        "Accept": "application/json, */*;q=0.1",
    })
    s.mount("https://", HTTPAdapter(max_retries=retries))
    s.mount("http://", HTTPAdapter(max_retries=retries))
    return s

def _cache_file_for(key: str) -> Path:
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    base = Path.home() / ".cache" / "s4ga_pvgis"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{h}.json"

# A year, not a month. PVGIS answers are multi-year climatology: the figure
# for one location and configuration changes only when JRC publishes a new
# dataset, which happens about once a year. A 30-day life meant that a
# fortnight of JRC downtime - 22-24 October, and again 23 December to
# 3 January - aged out the very answers the cache existed to protect.
PVGIS_CACHE_TTL_HOURS = 8760


def _db_cache_available() -> bool:
    """Checked per call rather than remembered: a database that is briefly
    unreachable must not switch the durable cache off for the life of the
    process. Without DATABASE_URL (local runs, scripts) there is nothing to
    try, and skipping is cheaper than an exception per request."""
    return bool(os.getenv("DATABASE_URL", "").strip())


def _db_cache_get(key: str, ttl_hours: int):
    """Best effort: no database just means no durable cache."""
    if not _db_cache_available():
        return None
    try:
        from core.db import pvgis_cache_get

        return pvgis_cache_get(key, ttl_hours)
    except Exception:
        return None


def _db_cache_put(key: str, payload: dict):
    if not _db_cache_available():
        return
    try:
        from core.db import pvgis_cache_put

        pvgis_cache_put(key, payload)
    except Exception:
        pass


def _cached_get_json(url: str, params: dict, ttl_hours: int = PVGIS_CACHE_TTL_HOURS):
    key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    cp = _cache_file_for(key)

    # serve cached
    if cp.exists():
        age_h = (time.time() - cp.stat().st_mtime) / 3600.0
        if age_h < ttl_hours:
            try:
                return json.loads(cp.read_text())
            except Exception:
                pass

    # Then the database, which outlives the container. Copied back to the
    # file so the rest of this study reads it without a round trip.
    stored = _db_cache_get(key, ttl_hours)
    if stored:
        try:
            cp.write_text(json.dumps(stored))
        except Exception:
            pass
        return stored

    import requests

    s = _pvgis_session()
    try:
        r = s.get(url, params=params, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        # Refused, rate-limited, broken or unreachable is PVGIS being down.
        # A 400 is our own malformed request, and that must keep its own
        # error so a real bug is not reported as an outage.
        if status is None or status in (401, 403, 408, 429) or status >= 500:
            raise PvgisUnavailable(
                f"PVGIS did not answer ({status or e.__class__.__name__}) at {url}."
            ) from e
        raise
    try:
        data = r.json()
    except Exception as e:
        # PVGIS sometimes returns an HTML error page with 200 OK
        head = r.text[:300].lower()
        if "<html" in head or "rate limit" in head or "error" in head:
            raise PvgisUnavailable("PVGIS returned an error page instead of data.") from e
        raise

    # write cache (best effort)
    try:
        cp.write_text(json.dumps(data))
    except Exception:
        pass
    _db_cache_put(key, data)

    return data

# ---------- PVcalc: monthly Wh/day for given PV size, tilt, aspect ----------
def _parse_monthly_wh_per_day_from_pvgis(data: dict):
    """
    Parse PVcalc JSON and return a list of 12 values (Wh/day) for the configured system.
    PVcalc monthly output contains 'E_d' [kWh/day]. Convert to Wh/day.
    """
    try:
        monthly = data["outputs"]["monthly"]
    except Exception:
        # Some versions nest under outputs.monthly.fixed or similar; try to find a monthly list
        monthly = None
        out = data.get("outputs", {})
        for v in out.values():
            if isinstance(v, list) and len(v) == 12 and isinstance(v[0], dict):
                monthly = v; break
    if not monthly or len(monthly) != 12:
        raise ValueError("Unexpected PVcalc JSON: monthly array missing/invalid")

    wh = []
    for m in sorted(monthly, key=lambda row: int(row.get("month", 99))):
        # Try common keys in PVcalc monthly output
        # E_d: average daily energy production [kWh/day]
        ed = m.get("E_d")
        if ed is None:
            ed = m.get("E_d_fixed") or m.get("E_d_tot")
        val = float(ed) * 1000.0 if ed is not None else 0.0
        wh.append(max(0.0, val))
    return wh

def pvcalc_monthly_wh_per_day(lat, lon, pv_wp, tilt_deg, aspect_deg):
    """
    Calls PVGIS PVcalc and returns a list of 12 floats: Wh/day for the *given PV size*.
    Arguments:
      - pv_wp: PV size in Wp (e.g., 185) — we pass peakpower in kW to PVcalc.
      - tilt_deg: plane tilt [deg]; aspect: azimuth [deg], 0=south, 90=west, -90=east.
    Uses dataset order: env S4GA_PVGIS_DATASET -> SARAH3 -> SARAH2 -> ERA5.
    Uses system losses from env S4GA_PVCALC_LOSS (default 14%).
    """
    base_url = "https://re.jrc.ec.europa.eu/api/v5_3/PVcalc"

    # Dataset preference
    order = []
    env_ds = os.getenv("S4GA_PVGIS_DATASET")
    if env_ds: order.append(env_ds)
    for d in ("PVGIS-SARAH3", "PVGIS-SARAH2", "PVGIS-ERA5"):
        if d not in order: order.append(d)

    # Inputs
    peak_kw = max(0.05, float(pv_wp) / 1000.0)
    angle = float(tilt_deg)
    aspect = float(aspect_deg)
    loss = float(os.getenv("S4GA_PVCALC_LOSS", "14"))

    common = dict(
        lat=float(lat), lon=float(lon),
        peakpower=peak_kw, loss=loss,
        angle=angle, aspect=aspect,
        usehorizon=1, mountingplace="free",
        optimalangles=0, outputformat="json",
    )

    last_err = None
    for raddb in order:
        try:
            data = _cached_get_json(base_url, {**common, "raddatabase": raddb}, ttl_hours=PVGIS_CACHE_TTL_HOURS)
            return _parse_monthly_wh_per_day_from_pvgis(data)
        except Exception as e:
            last_err = e
            continue
    if isinstance(last_err, PvgisUnavailable):
        # Every dataset failed the same way: the service is down, not the
        # dataset choice. Keep the type so the UI can say so.
        raise last_err
    raise RuntimeError(f"PVGIS PVcalc failed for datasets {order}. Last error: {last_err}")

# ---------- SHScalc: monthly off-grid metrics (needs f_e) ----------
def _parse_shs_monthly(data: dict):
    """
    Parse SHScalc JSON into a list[12] of dicts that include at least 'f_e'.
    The API returns per-month metrics; field names vary slightly by version.
    We normalize to include 'f_e' as a percentage in the 0..100 range.

    PVGIS SHScalc JSON returns `f_e` as a percentage. Values below 1.0 are still
    percentages (for example 0.85 means 0.85%, not 85%). Only values derived from
    empty_battery_days / days are fractions and need conversion to percent.
    """
    try:
        monthly = data["outputs"]["monthly"]
    except Exception:
        monthly = None
        out = data.get("outputs", {})
        for v in out.values():
            if isinstance(v, list) and len(v) == 12 and isinstance(v[0], dict):
                monthly = v; break
    if not monthly or len(monthly) != 12:
        raise ValueError("Unexpected SHScalc JSON: monthly array missing/invalid")

    norm = []
    for m in monthly:
        fe = None
        fe_is_fraction = False
        for k in ("f_e", "f_b", "f_loss", "f_def", "f_deficit"):
            if k in m:
                fe = m[k]; break
        if fe is None:
            # derive from 'empty_battery_days' if present
            ebd = m.get("empty_battery_days")
            days = m.get("n_days") or m.get("days") or 30
            fe = float(ebd) / float(days) if ebd is not None else 0.0
            fe_is_fraction = ebd is not None
        try:
            fe = float(fe)
        except Exception:
            fe = 0.0
        if fe_is_fraction and 0.0 <= fe <= 1.0:
            fe *= 100.0
        nm = dict(m)
        nm["f_e"] = fe
        norm.append(nm)
    return sorted(norm, key=lambda row: int(row.get("month", 99)))

def shs_monthly(lat, lon, pv_wp, batt_wh, cons_wh_day, tilt_deg, aspect_deg, cutoff_pct=30):
    """
    Calls PVGIS SHScalc and returns a list of 12 dicts incl. 'f_e' per month.
    Arguments:
      - pv_wp: Wp (peak power in W)  → SHScalc 'peakpower' expects W
      - batt_wh: battery capacity in Wh → SHScalc 'batterysize'
      - cons_wh_day: consumption Wh/day → SHScalc 'consumptionday'
      - tilt_deg / aspect_deg as for PVcalc
      - cutoff_pct: battery cutoff (%), default 30 matching SALA lead-acid fixture data
    """
    base_url = "https://re.jrc.ec.europa.eu/api/v5_3/SHScalc"

    order = []
    env_ds = os.getenv("S4GA_PVGIS_DATASET")
    if env_ds: order.append(env_ds)
    for d in ("PVGIS-SARAH3", "PVGIS-SARAH2", "PVGIS-ERA5"):
        if d not in order: order.append(d)

    common = dict(
        lat=float(lat), lon=float(lon),
        peakpower=max(1.0, float(pv_wp)),              # W
        batterysize=max(10.0, float(batt_wh)),         # Wh
        consumptionday=max(0.0, float(cons_wh_day)),   # Wh/day
        cutoff=max(0.0, min(90.0, float(cutoff_pct))),
        angle=float(tilt_deg),
        aspect=float(aspect_deg),
        usehorizon=1,
        outputformat="json",
    )

    last_err = None
    for raddb in order:
        try:
            data = _cached_get_json(base_url, {**common, "raddatabase": raddb}, ttl_hours=PVGIS_CACHE_TTL_HOURS)
            return _parse_shs_monthly(data)
        except Exception as e:
            last_err = e
            continue
    if isinstance(last_err, PvgisUnavailable):
        # Every dataset failed the same way: the service is down, not the
        # dataset choice. Keep the type so the UI can say so.
        raise last_err
    raise RuntimeError(f"PVGIS SHScalc failed for datasets {order}. Last error: {last_err}")


# ---------- MRcalc (avtemp=1): monthly average temperature for a location ----------
def _parse_monthly_avg_temp_from_mrcalc(data: dict) -> list:
    """
    Parse MRcalc JSON (called with avtemp=1) into 12 monthly average
    temperatures (deg C), averaged across every year PVGIS returns
    (matches core/avlite_fs.py's existing MRcalc-averaging pattern for
    irradiance). Field is 'T2m' per PVGIS's documented multi-year monthly
    output.
    """
    try:
        rows = data["outputs"]["monthly"]
    except Exception:
        raise ValueError("Unexpected MRcalc JSON: monthly array missing")

    by_month = {m: [] for m in range(1, 13)}
    for row in rows:
        month = int(row.get("month", 0))
        temp = row.get("T2m")
        if temp is not None and 1 <= month <= 12:
            by_month[month].append(float(temp))

    out = []
    for m in range(1, 13):
        vals = by_month[m]
        if not vals:
            raise ValueError(f"No MRcalc T2m values for month {m}")
        out.append(sum(vals) / len(vals))
    return out


def monthly_avg_temperature_c(lat, lon) -> list:
    """
    Returns 12 floats: average ambient temperature (deg C) by calendar
    month for this location, via PVGIS MRcalc (avtemp=1). This is a
    location-only property (independent of device/tilt/aspect), cached on
    disk like the other PVGIS calls, so it costs one extra network call
    per study location, not per device.
    """
    base_url = "https://re.jrc.ec.europa.eu/api/v5_3/MRcalc"
    params = dict(
        lat=float(lat), lon=float(lon),
        horirrad=1, avtemp=1,
        outputformat="json",
    )
    data = _cached_get_json(base_url, params, ttl_hours=PVGIS_CACHE_TTL_HOURS)
    return _parse_monthly_avg_temp_from_mrcalc(data)


def annual_avg_temperature_c(lat, lon) -> float:
    """Simple annual mean of the 12 monthly averages - the input the
    calendar-aging model uses."""
    monthly = monthly_avg_temperature_c(lat, lon)
    return sum(monthly) / len(monthly)
