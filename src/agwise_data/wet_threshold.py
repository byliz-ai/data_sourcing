"""Per-zone wet-day threshold for precipitation bias correction.

Seasonal-forecast rain spreads drizzle over too many days, so the corrected
members carry too few long dry spells. Setting forecast (and hindcast) rain
below a threshold ``t`` (mm/day) to 0 *before* quantile delta mapping lets QDM
map the remaining wet days, which lengthens dry runs. ``t`` can differ by
administrative zone (e.g. province), so it is given as a two-column table:
zone name and threshold. Zones not listed get the default, 0 (no threshold),
unless a ``*`` row sets another one.

Accepted forms (all parsed by :func:`parse_wet_threshold`):

* ``"Northern Region=0;Central Region=0;Southern Region=2"`` (CLI / R)
* ``[("Southern Region", 2.0), ("*", 0.0)]`` or a 2-column array
* a two-column DataFrame (zone, threshold)
* ``{"Southern Region": 2.0}``
* a single number (the same threshold everywhere)
"""

from __future__ import annotations

import hashlib
import json
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd
import xarray as xr

DEFAULT_KEY = "*"


def parse_wet_threshold(value) -> Optional[List[Tuple[str, float]]]:
    """Canonical ``[(zone, mm), ...]`` (sorted, default row last), or None."""
    if value is None:
        return None
    if isinstance(value, (int, float, np.number)):
        rows = [(DEFAULT_KEY, float(value))]
    elif isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            rows = [(DEFAULT_KEY, float(value))]
        except ValueError:
            rows = []
            for item in value.split(";"):
                if not item.strip():
                    continue
                if "=" not in item:
                    raise ValueError(f"wet threshold item '{item}' is not 'zone=mm'")
                zone, mm = item.rsplit("=", 1)
                rows.append((zone.strip(), float(mm)))
    elif isinstance(value, dict):
        rows = [(str(k), float(v)) for k, v in value.items()]
    elif isinstance(value, pd.DataFrame):
        if value.shape[1] != 2:
            raise ValueError("wet threshold table needs exactly two columns: zone, threshold")
        rows = [(str(z), float(t)) for z, t in value.itertuples(index=False)]
    else:
        arr = np.asarray(value, dtype=object)
        if arr.ndim != 2 or arr.shape[1] != 2:
            raise ValueError("wet threshold must be a two-column table (zone, threshold)")
        rows = [(str(z), float(t)) for z, t in arr]
    seen = {}
    for zone, mm in rows:
        if mm < 0 or not np.isfinite(mm):
            raise ValueError(f"wet threshold for '{zone}' must be a finite value >= 0, got {mm}")
        key = zone.casefold()
        if key in seen:
            raise ValueError(f"zone '{zone}' listed twice in the wet threshold table")
        seen[key] = (zone, mm)
    zones = sorted((v for k, v in seen.items() if k != DEFAULT_KEY), key=lambda r: r[0].casefold())
    default = [seen[DEFAULT_KEY]] if DEFAULT_KEY in seen else []
    return zones + default


def is_active(table) -> bool:
    """Whether a parsed table changes anything (any threshold above 0)."""
    return bool(table) and any(mm > 0 for _, mm in table)


def wet_threshold_json(table) -> Optional[str]:
    """Canonical JSON of a parsed table (None for no threshold)."""
    if not is_active(table):
        return None
    return json.dumps([[z, mm] for z, mm in table], separators=(",", ":"))


def wet_threshold_hash(table) -> Optional[str]:
    """Short stable hash of a parsed table, for product names and caching."""
    js = wet_threshold_json(table)
    return None if js is None else hashlib.sha1(js.encode()).hexdigest()[:8]


def threshold_field(table, grid: xr.DataArray, country: Optional[str] = None,
                    admin_level: int = 1, config=None) -> Optional[np.ndarray]:
    """``(lat, lon)`` threshold array on ``grid``'s cells, or None if inactive.

    Each cell centre takes the threshold of the admin unit it falls in
    (point-in-polygon against the geoBoundaries ADM``admin_level`` layer, as
    :func:`agwise_data.api.tag_admin` does); cells outside every listed zone
    get the default. Zone names match ``shapeName`` case-insensitively; a
    listed zone with no matching polygon is an error.
    """
    if not is_active(table):
        return None
    default = dict(table).get(DEFAULT_KEY, 0.0)
    zones = [(z, mm) for z, mm in table if z != DEFAULT_KEY]
    lat = np.asarray(grid["lat"].values, dtype=float)
    lon = np.asarray(grid["lon"].values, dtype=float)
    field = np.full((lat.size, lon.size), default, dtype="float64")
    if not zones:
        return field
    if not country:
        raise ValueError("a per-zone wet threshold needs the country (to load its admin boundaries)")
    import geopandas as gpd

    from . import boundaries
    from .config import Config

    config = config or Config.load()
    gdf = boundaries.load_geometry(config, country, level=admin_level)
    if "shapeName" not in gdf.columns:
        raise ValueError(f"ADM{admin_level} boundaries for {country} have no shapeName column")
    names = gdf["shapeName"].astype(str)
    lookup = {n.casefold(): n for n in names}
    missing = [z for z, _ in zones if z.casefold() not in lookup]
    if missing:
        raise ValueError(
            f"wet threshold zone(s) {missing} not found in ADM{admin_level} of {country}; "
            f"available: {sorted(names.unique())}")
    LON, LAT = np.meshgrid(lon, lat)
    pts = gpd.GeoDataFrame({"_i": np.arange(LAT.size)},
                           geometry=gpd.points_from_xy(LON.ravel(), LAT.ravel()), crs="EPSG:4326")
    right = gdf[["shapeName", "geometry"]].to_crs("EPSG:4326")
    joined = gpd.sjoin(pts, right, how="left", predicate="within")
    joined = joined[~joined["_i"].duplicated(keep="first")].sort_values("_i")
    # cells outside every polygon (lakes, neighbouring countries) have no zone
    cell_zone = joined["shapeName"].fillna("").astype(str).str.casefold().to_numpy()
    flat = field.ravel()
    for zone, mm in zones:
        flat[cell_zone == zone.casefold()] = mm
    return flat.reshape(field.shape)


def apply_threshold(values: np.ndarray, field_rows: np.ndarray) -> np.ndarray:
    """Set ``values (samples, rows, lon) < field_rows (rows, lon)`` to 0, in place."""
    values[values < field_rows[None, :, :]] = 0.0
    return values
