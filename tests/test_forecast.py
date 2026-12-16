"""Tests for seasonal-forecast bias correction (QDM), scope-map #3.

Network-free: the QDM maths are checked on synthetic samples with a known
injected bias, and the bias_correct API is driven through its obs/hind/fcst
injection path (no get_climate/get_seasonal fetch). The key property: the
systematic model bias is removed while the forecast's own anomaly is kept.
"""

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from agwise_data.api import bias_correct, forecast_to_dssat
from agwise_data.forecast import bias_correct_cube, obs_on_hindcast_days, quantile_delta_map


# --------------------------------------------------------------------------
# pure QDM
# --------------------------------------------------------------------------
def test_qdm_additive_removes_bias_keeps_anomaly():
    rng = np.random.default_rng(0)
    obs = rng.normal(20, 2, 3000)
    hind = rng.normal(23, 2, 3000)          # model warm bias +3
    fcst = rng.normal(24, 2, 800)           # +1 anomaly above hind mean
    bc = quantile_delta_map(fcst, obs, hind, "additive")
    assert abs(bc.mean() - 21.0) < 0.4      # obs mean + preserved +1 anomaly


def test_qdm_multiplicative_no_negatives():
    rng = np.random.default_rng(1)
    obs = rng.gamma(2, 2, 3000)
    hind = rng.gamma(2, 2, 3000) * 1.5      # 1.5x wet bias
    fcst = rng.gamma(2, 2, 800) * 1.5 * 1.2  # +20% forecast anomaly
    bc = quantile_delta_map(fcst, obs, hind, "multiplicative")
    assert (bc >= 0).all()
    assert abs(bc.mean() - obs.mean() * 1.2) < obs.mean() * 0.15


def test_qdm_too_few_samples_returns_unchanged():
    vals = np.array([5.0, np.nan, 7.0])
    out = quantile_delta_map(vals, np.array([1.0]), np.array([2.0]), "additive")
    assert np.isnan(out[1]) and out[0] == 5.0 and out[2] == 7.0


def test_qdm_bad_kind_raises():
    with pytest.raises(ValueError, match="additive.*multiplicative"):
        quantile_delta_map(np.array([1.0, 2.0]), np.arange(5.0), np.arange(5.0),
                           kind="nope")


# --------------------------------------------------------------------------
# cube-level (with regrid)
# --------------------------------------------------------------------------
def _cubes(kind="additive"):
    rng = np.random.default_rng(2)
    t_o = pd.date_range("2001-02-02", periods=150, freq="D")
    lat = np.array([-2.0, -1.9]); lon = np.array([30.0, 30.1])
    obs = xr.DataArray(rng.normal(20, 2, (150, 2, 2)),
                       coords={"time": t_o, "lat": lat, "lon": lon},
                       dims=("time", "lat", "lon"), name="TMAX")
    latc = np.array([-2.05, -1.85]); lonc = np.array([29.95, 30.15])
    hind = xr.DataArray(rng.normal(23, 2, (4, 150, 2, 2)),
                        coords={"member": np.arange(4), "time": t_o,
                                "lat": latc, "lon": lonc},
                        dims=("member", "time", "lat", "lon"), name="TMAX")
    t_f = pd.date_range("2021-02-02", periods=150, freq="D")
    fcst = xr.DataArray(rng.normal(24, 2, (4, 150, 2, 2)),
                        coords={"member": np.arange(4), "time": t_f,
                                "lat": latc, "lon": lonc},
                        dims=("member", "time", "lat", "lon"), name="TMAX")
    return obs, hind, fcst


def test_bias_correct_cube_regrids_and_corrects():
    obs, hind, fcst = _cubes()
    out = bias_correct_cube(obs, hind, fcst, "additive")
    # regridded onto the obs grid
    assert list(out["lat"].values) == list(obs["lat"].values)
    assert dict(out.sizes) == {"member": 4, "time": 150, "lat": 2, "lon": 2}
    assert abs(float(out.mean()) - 21.0) < 0.6  # bias removed, +1 anomaly kept


def test_bias_correct_cube_window():
    obs, hind, fcst = _cubes()
    out = bias_correct_cube(obs, hind, fcst, "additive", window_days=20)
    assert dict(out.sizes)["time"] == 150
    assert abs(float(out.mean()) - 21.0) < 0.8


def test_bias_correct_cube_single_cell_source_not_all_nan():
    """A coarse forecast that is a single cell (small AOI on the 1° SEAS5 grid)
    must still downscale onto the fine obs grid — linear interp alone would
    leave every obs cell NaN (no extrapolation), dropping all points."""
    obs, hind, fcst = _cubes()
    # collapse hind/fcst to a single coarse cell whose centre sits outside the
    # obs grid's centre range, so linear interp yields all-NaN without the
    # nearest fallback.
    hind1 = hind.isel(lat=[0], lon=[0])
    fcst1 = fcst.isel(lat=[0], lon=[0])
    out = bias_correct_cube(obs, hind1, fcst1, "additive")
    assert dict(out.sizes) == {"member": 4, "time": 150, "lat": 2, "lon": 2}
    assert not bool(np.isnan(out).all())          # was 100% NaN before the fix
    assert float(np.isfinite(out).mean()) > 0.99  # every obs cell filled


# --------------------------------------------------------------------------
# bias_correct API (injection path, no network)
# --------------------------------------------------------------------------
def test_bias_correct_api_injection(config):
    obs, hind, fcst = _cubes()
    res = bias_correct(
        ["TMAX"], init_month=2, forecast_year=2021, calib_years=[2001],
        bbox=[30.0, -2.0, 30.1, -1.9],
        obs={"AGRO.TMAX": obs}, hind={"AGRO.TMAX": hind}, fcst={"AGRO.TMAX": fcst},
        config=config,
    )
    info = res["AGRO.TMAX"]
    assert info["kind"] == "additive"
    assert info["nc"].name == "Seasonal_TMAX_i02_2021_BC.nc"
    assert info["nc"].exists()
    assert abs(float(info["data"].mean()) - 21.0) < 0.6


def _rain_cubes():
    """Wet Nov-Mar, dry rest of year; the model is unbiased within the season."""
    rng = np.random.default_rng(3)
    t_o = pd.date_range("2001-01-01", "2003-12-31", freq="D")
    lat = np.array([-2.0, -1.9]); lon = np.array([30.0, 30.1])
    wet = np.isin(t_o.month, [11, 12, 1, 2, 3])
    mean = np.where(wet, 6.0, 0.3)[:, None, None]
    obs = xr.DataArray(rng.gamma(2, 1, (t_o.size, 2, 2)) * mean / 2,
                       coords={"time": t_o, "lat": lat, "lon": lon},
                       dims=("time", "lat", "lon"), name="PRCP")
    latc = np.array([-2.05, -1.85]); lonc = np.array([29.95, 30.15])
    t_h = pd.DatetimeIndex(np.concatenate([
        pd.date_range(f"{y}-11-01", f"{y + 1}-03-31", freq="D") for y in (2001, 2002)]))
    hind = xr.DataArray(rng.gamma(2, 1, (4, t_h.size, 2, 2)) * 3.0,
                        coords={"member": np.arange(4), "time": t_h,
                                "lat": latc, "lon": lonc},
                        dims=("member", "time", "lat", "lon"), name="PRCP")
    t_f = pd.date_range("2021-11-01", "2022-03-31", freq="D")
    fcst = xr.DataArray(rng.gamma(2, 1, (4, t_f.size, 2, 2)) * 3.0,
                        coords={"member": np.arange(4), "time": t_f,
                                "lat": latc, "lon": lonc},
                        dims=("member", "time", "lat", "lon"), name="PRCP")
    return obs, hind, fcst


def test_obs_on_hindcast_days():
    obs, hind, _ = _rain_cubes()
    sub = obs_on_hindcast_days(obs, hind)
    assert sub.sizes["time"] == np.unique(hind["time"].values).size
    assert set(pd.DatetimeIndex(sub["time"].values).month) == {11, 12, 1, 2, 3}


def test_bias_correct_cube_obs_window_season():
    obs, hind, fcst = _rain_cubes()
    cal = bias_correct_cube(obs, hind, fcst, "multiplicative")
    sea = bias_correct_cube(obs, hind, fcst, "multiplicative", obs_window="season")
    # observed wet-season mean is 6 mm/day: dry-season obs drag "calendar" down
    assert abs(float(sea.mean()) - 6.0) < 0.5
    assert float(cal.mean()) < 4.0
    with pytest.raises(ValueError, match="obs_window"):
        bias_correct_cube(obs, hind, fcst, "multiplicative", obs_window="year")


def test_bias_correct_api_obs_window_season(config):
    obs, hind, fcst = _rain_cubes()
    kw = dict(init_month=11, forecast_year=2021, calib_years=[2001, 2002],
              bbox=[30.0, -2.0, 30.1, -1.9], config=config)
    inputs = dict(obs={"AGRO.PRCP": obs}, hind={"AGRO.PRCP": hind},
                  fcst={"AGRO.PRCP": fcst})
    cal = bias_correct(["PRCP"], **kw, **inputs)["AGRO.PRCP"]
    sea = bias_correct(["PRCP"], obs_window="season", **kw, **inputs)["AGRO.PRCP"]
    # separate products, so a season run never replaces the default one
    assert cal["nc"].name == "Seasonal_PRCP_i11_2021_BC.nc"
    assert sea["nc"].name == "Seasonal_PRCP_i11_2021_BC_season.nc"
    assert float(sea["data"].mean()) > float(cal["data"].mean()) + 1.0
    from agwise_data.api import _bc_product_reusable
    assert _bc_product_reusable(sea["nc"], "multiplicative", [2001, 2002], None, "season")
    assert not _bc_product_reusable(sea["nc"], "multiplicative", [2001, 2002], None)
    assert _bc_product_reusable(cal["nc"], "multiplicative", [2001, 2002], None)


def test_bias_correct_cube_chunked_matches_unchunked():
    """Row-chunking bounds peak memory at country scale; regrid + QDM are
    pointwise in the target cells, so 1-row chunks must reproduce the
    whole-grid result exactly."""
    import agwise_data.forecast as fc

    obs, hind, fcst = _cubes()
    whole = fc._bias_correct_cube_vectorized(obs, hind, fcst, "additive",
                                             chunk_rows=64)
    rowed = fc._bias_correct_cube_vectorized(obs, hind, fcst, "additive",
                                             chunk_rows=1)
    assert dict(rowed.sizes) == dict(whole.sizes)
    xr.testing.assert_allclose(rowed, whole)


def test_bias_correct_cube_vectorized_matches_per_pixel_qdm():
    """The vectorized whole-season path must reproduce quantile_delta_map
    applied independently at every pixel (the pre-vectorization semantics)."""
    import agwise_data.forecast as fc

    for kind in ("additive", "multiplicative"):
        obs, hind, fcst = _cubes()
        out = bias_correct_cube(obs, hind, fcst, kind)
        hind_r = fc._regrid_to(hind, obs)
        fcst_r = fc._regrid_to(fcst, obs)
        M, T = fcst_r.sizes["member"], fcst_r.sizes["time"]
        for y in range(obs.sizes["lat"]):
            for x in range(obs.sizes["lon"]):
                ref = quantile_delta_map(
                    fcst_r.values[:, :, y, x].ravel(),
                    obs.values[:, y, x],
                    hind_r.values[:, :, y, x].ravel(),
                    kind,
                ).reshape(M, T).astype("float32")
                np.testing.assert_array_equal(out.values[:, :, y, x], ref)


def test_bias_correct_reuses_matching_product(config, monkeypatch, tmp_path):
    """A second bias_correct with the same parameters reuses the written BC
    product (no fetch, no QDM); different calib_years must recompute and
    refresh the product instead of returning the stale file."""
    import agwise_data.api as api

    obs, hind, fcst = _cubes()
    kw = dict(init_month=2, forecast_year=2021, bbox=[30.0, -2.0, 30.1, -1.9],
              out_dir=tmp_path / "BC", config=config)
    res1 = bias_correct(["TMAX"], calib_years=[2001],
                        obs={"AGRO.TMAX": obs}, hind={"AGRO.TMAX": hind},
                        fcst={"AGRO.TMAX": fcst}, **kw)

    def boom(*a, **k):
        raise AssertionError("must not fetch on a product cache hit")

    monkeypatch.setattr(api, "get_climate", boom)
    monkeypatch.setattr(api, "get_seasonal", boom)
    res2 = bias_correct(["TMAX"], calib_years=[2001], **kw)
    assert np.allclose(res2["AGRO.TMAX"]["data"].values,
                       res1["AGRO.TMAX"]["data"].values, equal_nan=True)

    # different calibration -> manifest mismatch -> refetch + rewrite
    fetched = {"climate": 0, "seasonal": 0}

    def fake_climate(var, years, **k):
        fetched["climate"] += 1
        return {var: {"data": obs}}

    def fake_seasonal(var, init_month, years, **k):
        fetched["seasonal"] += 1
        # the hindcast call passes the calib list; the forecast call an int
        return {var: {"data": hind if isinstance(years, (list, tuple)) else fcst}}

    monkeypatch.setattr(api, "get_climate", fake_climate)
    monkeypatch.setattr(api, "get_seasonal", fake_seasonal)
    res3 = bias_correct(["TMAX"], calib_years=[2001, 2002], **kw)
    assert fetched["climate"] == 1 and fetched["seasonal"] == 2
    assert api._bc_product_reusable(
        res3["AGRO.TMAX"]["nc"], "additive", [2001, 2002], None
    )


def test_bc_product_from_pre_v031_forecasts_not_reused(tmp_path):
    """A BC product whose manifest lacks ``time_label`` was computed from
    forecasts labeled one day late (pre-v0.31); it must be recomputed."""
    import agwise_data.api as api
    from agwise_data.cache import write_manifest

    nc = tmp_path / "Seasonal_TMAX_i02_2021_BC.nc"
    nc.write_bytes(b"")
    meta = {"method": "qdm-additive", "calib_years": [2001, 2001],
            "window_days": None}
    write_manifest(nc, meta)
    assert not api._bc_product_reusable(nc, "additive", [2001], None)
    write_manifest(nc, {**meta, "time_label": "window_start"})
    assert api._bc_product_reusable(nc, "additive", [2001], None)


def test_bias_correct_unknown_variable_raises(config):
    # RHUM is a valid climate variable but has no defined BC transform
    with pytest.raises(ValueError, match="No bias-correction transform"):
        bias_correct(["RHUM"], init_month=2, forecast_year=2021,
                     calib_years=[2001], bbox=[30.0, -2.0, 30.1, -1.9],
                     obs={}, hind={}, fcst={}, config=config)


# --------------------------------------------------------------------------
# forecast_to_dssat (#3b) — corrected-cube injection, no network
# --------------------------------------------------------------------------
def _soil_frame(index):
    import pandas as pd
    depths = ["0_5cm", "5_15cm", "15_30cm", "30_60cm", "60_100cm", "100_200cm"]
    clay = [34, 43, 49, 54, 40, 39]; sand = [43, 34, 28, 27, 40, 41]
    silt = [23, 23, 21, 19, 20, 20]; soc = [36, 20, 16, 12, 3, 2]
    nit = [2.8, 2, 1.6, .9, .8, .7]; ph = [6.1, 6.1, 6.1, 6.1, 7.4, 7.6]
    cec = [29, 27, 27, 28, 28, 28]; bd = [1.3, 1.3, 1.3, 1.4, 1.45, 1.46]
    row = {}
    for i, d in enumerate(depths):
        row[f"CLAY_{d}"] = clay[i]; row[f"SAND_{d}"] = sand[i]
        row[f"SILT_{d}"] = silt[i]; row[f"SOC_{d}"] = soc[i]
        row[f"NITROGEN_{d}"] = nit[i]; row[f"PH_{d}"] = ph[i]
        row[f"CEC_{d}"] = cec[i]; row[f"BDOD_{d}"] = bd[i]
    return pd.DataFrame([row for _ in index], index=index)


def _corrected_weather():
    rng = np.random.default_rng(3)
    t = pd.date_range("2021-02-02", periods=90, freq="D")
    lat = np.array([-2.0, -1.9]); lon = np.array([30.0, 30.1])
    dims = ("member", "time", "lat", "lon"); shape = (4, 90, 2, 2)
    coords = {"member": np.arange(4), "time": t, "lat": lat, "lon": lon}
    means = {"PRCP": (0, 15), "TMAX": (26, 31), "TMIN": (13, 17), "SRAD": (15, 22)}
    out = {}
    for short, (lo, hi) in means.items():
        da = xr.DataArray(rng.uniform(lo, hi, shape), coords=coords, dims=dims,
                          name=short)
        out[f"AGRO.{short}"] = {"data": da, "short": short}
    return out


def test_forecast_to_dssat_injection(tmp_path):
    import pandas as pd
    pts = pd.DataFrame({"lon": [30.02, 30.08], "lat": [-1.98, -1.92],
                        "site": ["A", "B"]})
    res = forecast_to_dssat(
        pts, init_month=2, forecast_year=2021, calib_years=[2001],
        out_dir=tmp_path / "FC_DSSAT", ensemble="mean", station_col="site",
        corrected=_corrected_weather(), soil=_soil_frame(pts.index),
    )
    assert len(res) == 2
    for n, r in enumerate(res, start=1):
        assert r["wth"].name == f"WHTE{n:04d}.WTH" and r["wth"].exists()
        assert r["sol"].exists()
    # the .WTH carries the forecast season dates (2021, DOY 33 = Feb 2)
    data = [ln for ln in res[0]["wth"].read_text().splitlines() if ln[:2].isdigit()]
    assert data[0].startswith("2021")


def test_forecast_to_dssat_infers_region_from_points(tmp_path, monkeypatch):
    # With no region given, the forecast region is inferred from the points
    # (like to_dssat), instead of erroring "Provide geometry/country/bbox".
    import pandas as pd
    import agwise_data.api as api
    pts = pd.DataFrame({"lon": [30.02, 30.08], "lat": [-1.98, -1.92],
                        "site": ["A", "B"]})
    captured = {}

    def fake_bias_correct(variables, init_month, forecast_year, calib_years, **kw):
        captured.update(kw)
        return _corrected_weather()

    monkeypatch.setattr(api, "bias_correct", fake_bias_correct)
    res = forecast_to_dssat(
        pts, init_month=2, forecast_year=2021, calib_years=[2001],
        out_dir=tmp_path / "FC_INFER", station_col="site",
        soil=_soil_frame(pts.index),
    )
    bbox = captured["bbox"]
    assert bbox is not None, "region should be inferred from points"
    w, s, e, n = bbox
    assert w < pts["lon"].min() and e > pts["lon"].max()   # buffered around points
    assert s < pts["lat"].min() and n > pts["lat"].max()
    assert len(res) == 2


def test_forecast_to_dssat_members(tmp_path):
    import pandas as pd
    pts = pd.DataFrame({"lon": [30.02, 30.08], "lat": [-1.98, -1.92],
                        "site": ["A", "B"]})
    out = tmp_path / "FC_MEM"
    res = forecast_to_dssat(
        pts, init_month=2, forecast_year=2021, calib_years=[2001],
        out_dir=out, ensemble="members", station_col="site",
        corrected=_corrected_weather(), soil=_soil_frame(pts.index),
    )
    n_members = _corrected_weather()["AGRO.PRCP"]["data"].sizes["member"]

    def rows(f):
        return [ln.split() for ln in f.read_text().splitlines() if ln[:2].isdigit()]

    for r in res:
        mean = np.array(rows(r["wth"]), float)
        files = sorted((out / "members").glob(f"m*/{r['dir'].name}/{r['wth'].name}"))
        assert len(files) == n_members
        mem = np.array([rows(f) for f in files], float)
        assert mem.shape[1:] == mean.shape
        assert (mem[:, :, 0] == mean[:, 0]).all()               # same dates
        assert np.abs(mem[:, :, 1:].mean(0) - mean[:, 1:]).max() < 0.11  # mean of members
        assert mem[:, :, 4].std(0).max() > 0                     # members differ
    # station, coordinates, elevation as in the mean file (TAV/AMP differ)
    hdr = lambda f: [ln for ln in f.read_text().splitlines() if ln.startswith("  ")][0].split()[:4]
    assert hdr(files[0]) == hdr(res[-1]["wth"])


def test_forecast_to_dssat_bad_ensemble(tmp_path):
    import pandas as pd
    pts = pd.DataFrame({"lon": [30.02], "lat": [-1.98]})
    with pytest.raises(ValueError, match="ensemble must be"):
        forecast_to_dssat(pts, init_month=2, forecast_year=2021,
                          calib_years=[2001], ensemble="nope",
                          corrected=_corrected_weather(),
                          soil=_soil_frame(pts.index), out_dir=tmp_path / "x")


# --------------------------------------------------------------------------
# per-zone wet-day threshold before QDM
# --------------------------------------------------------------------------
def test_parse_wet_threshold_forms():
    from agwise_data.wet_threshold import parse_wet_threshold, wet_threshold_hash

    want = [("Central Region", 0.0), ("Southern Region", 2.0)]
    assert parse_wet_threshold("Southern Region=2;Central Region=0") == want
    assert parse_wet_threshold({"Southern Region": 2, "Central Region": 0}) == want
    assert parse_wet_threshold([["Southern Region", 2], ["Central Region", 0]]) == want
    assert parse_wet_threshold(pd.DataFrame({"z": ["Southern Region", "Central Region"],
                                             "t": [2, 0]})) == want
    assert parse_wet_threshold(1.5) == [("*", 1.5)]
    assert parse_wet_threshold(None) is None
    # same table in any order -> same hash; all-zero table is "no threshold"
    assert wet_threshold_hash(parse_wet_threshold("Central Region=0;Southern Region=2")) == \
        wet_threshold_hash(parse_wet_threshold("Southern Region=2;Central Region=0"))
    assert wet_threshold_hash(parse_wet_threshold("A=0;B=0")) is None
    with pytest.raises(ValueError, match="twice"):
        parse_wet_threshold("A=1;a=2")
    with pytest.raises(ValueError, match=">= 0"):
        parse_wet_threshold("A=-1")
    with pytest.raises(ValueError, match="zone=mm"):
        parse_wet_threshold("A=1;B")


def _two_zone_boundaries(monkeypatch):
    """ADM1 'West' (lon < 30.05) and 'East' over the _rain_cubes obs grid."""
    import geopandas as gpd
    from shapely.geometry import box

    from agwise_data import boundaries

    gdf = gpd.GeoDataFrame({"shapeName": ["West", "East"]},
                           geometry=[box(29.9, -2.1, 30.05, -1.8), box(30.05, -2.1, 30.2, -1.8)],
                           crs="EPSG:4326")
    monkeypatch.setattr(boundaries, "load_geometry", lambda config, country, level=0, admin_name=None: gdf)


def test_threshold_field_by_zone(monkeypatch, config):
    from agwise_data.wet_threshold import parse_wet_threshold, threshold_field

    _two_zone_boundaries(monkeypatch)
    obs, _, _ = _rain_cubes()
    f = threshold_field(parse_wet_threshold("east=2"), obs, country="XXX", config=config)
    assert f.shape == (2, 2)
    assert (f[:, 0] == 0).all() and (f[:, 1] == 2).all()        # lon 30.0 West, 30.1 East
    f2 = threshold_field(parse_wet_threshold("East=2;*=0.5"), obs, country="XXX", config=config)
    assert (f2[:, 0] == 0.5).all()
    assert threshold_field(parse_wet_threshold("East=0"), obs, country="XXX", config=config) is None
    with pytest.raises(ValueError, match="not found"):
        threshold_field(parse_wet_threshold("North=2"), obs, country="XXX", config=config)


def test_threshold_field_cells_outside_zones(monkeypatch, config):
    import geopandas as gpd
    from shapely.geometry import box

    from agwise_data import boundaries
    from agwise_data.wet_threshold import parse_wet_threshold, threshold_field

    gdf = gpd.GeoDataFrame({"shapeName": ["West"]}, geometry=[box(29.9, -2.1, 30.05, -1.8)], crs="EPSG:4326")
    monkeypatch.setattr(boundaries, "load_geometry", lambda config, country, level=0, admin_name=None: gdf)
    obs, _, _ = _rain_cubes()
    f = threshold_field(parse_wet_threshold("West=3;*=1"), obs, country="XXX", config=config)
    assert (f[:, 0] == 3).all() and (f[:, 1] == 1).all()        # east cells lie outside every zone


def _same_grid_rain(obs_dry=0.3):
    """Obs with a dry-day share; drizzly forecast/hindcast on the same grid (no regrid change)."""
    rng = np.random.default_rng(5)
    lat = np.array([-2.0, -1.9]); lon = np.array([30.0, 30.1])
    t_h = pd.DatetimeIndex(np.concatenate([
        pd.date_range(f"{y}-11-01", f"{y + 1}-03-31", freq="D") for y in (2001, 2002)]))
    o = rng.gamma(2, 1, (t_h.size, 2, 2)) * 3.0
    o[rng.random(o.shape) < obs_dry] = 0.0
    obs = xr.DataArray(o, coords={"time": t_h, "lat": lat, "lon": lon}, dims=("time", "lat", "lon"))
    mk = lambda t: xr.DataArray(rng.gamma(2, 1, (4, t.size, 2, 2)) * 3.0 + 0.2,
                                coords={"member": np.arange(4), "time": t, "lat": lat, "lon": lon},
                                dims=("member", "time", "lat", "lon"))
    return obs, mk(t_h), mk(pd.date_range("2021-11-01", "2022-03-31", freq="D"))


def test_bias_correct_cube_wet_threshold_zeroes_below_t():
    obs, hind, fcst = _same_grid_rain(obs_dry=0.3)
    base = bias_correct_cube(obs, hind, fcst, "multiplicative")
    assert np.array_equal(base.values, bias_correct_cube(obs, hind, fcst, "multiplicative",
                                                         wet_threshold=None).values, equal_nan=True)
    field = np.array([[0.0, 1.5], [0.0, 1.5]])                    # threshold in the east only
    thr = bias_correct_cube(obs, hind, fcst, "multiplicative", wet_threshold=field)
    assert np.array_equal(thr.isel(lon=0).values, base.isel(lon=0).values)   # west untouched
    # forecast days below t become dry: their quantile lies inside the observed dry share
    below = fcst.isel(lon=1).values < 1.5
    assert below.mean() > 0.05 and (thr.isel(lon=1).values[below] < 1.0).all()
    with pytest.raises(NotImplementedError):
        bias_correct_cube(obs, hind, fcst, "multiplicative", window_days=20, wet_threshold=field)


def test_bias_correct_cube_wet_threshold_too_high_rewets():
    """Known limit (no keep-dry yet): when the threshold zeroes a larger share of
    days than the observed dry share, the zero block's quantile maps to observed
    rain and those days come back wet - the fitting pipeline must flag this."""
    obs, hind, fcst = _same_grid_rain(obs_dry=0.05)
    field = np.full((2, 2), 4.0)                                  # zeroes ~40% of days
    thr = bias_correct_cube(obs, hind, fcst, "multiplicative", wet_threshold=field)
    base = bias_correct_cube(obs, hind, fcst, "multiplicative")
    assert float((thr < 1.0).mean()) < float((base < 1.0).mean()) + 0.02


def test_bias_correct_api_wet_threshold_product(monkeypatch, config):
    _two_zone_boundaries(monkeypatch)
    obs, hind, fcst = _rain_cubes()
    kw = dict(init_month=11, forecast_year=2021, calib_years=[2001, 2002],
              bbox=[30.0, -2.0, 30.1, -1.9], obs_window="season", config=config)
    inputs = dict(obs={"AGRO.PRCP": obs}, hind={"AGRO.PRCP": hind}, fcst={"AGRO.PRCP": fcst})
    plain = bias_correct(["PRCP"], **kw, **inputs)["AGRO.PRCP"]
    wt = bias_correct(["PRCP"], wet_threshold="East=4", wet_threshold_country="XXX",
                      **kw, **inputs)["AGRO.PRCP"]
    assert plain["nc"].name == "Seasonal_PRCP_i11_2021_BC_season.nc"
    assert wt["nc"].name.startswith("Seasonal_PRCP_i11_2021_BC_season_wt")
    from agwise_data.api import _bc_product_reusable
    from agwise_data.wet_threshold import parse_wet_threshold, wet_threshold_json
    js = wet_threshold_json(parse_wet_threshold("East=4"))
    assert _bc_product_reusable(wt["nc"], "multiplicative", [2001, 2002], None, "season", js)
    assert not _bc_product_reusable(wt["nc"], "multiplicative", [2001, 2002], None, "season")
    assert not _bc_product_reusable(plain["nc"], "multiplicative", [2001, 2002], None, "season", js)
    # an all-zero table is the plain product
    zero = bias_correct(["PRCP"], wet_threshold="East=0", wet_threshold_country="XXX",
                        **kw, **inputs)["AGRO.PRCP"]
    assert zero["nc"].name == plain["nc"].name
