"""Public API of the AgWise data-sourcing layer.

Grouped by what they return (see REFERENCE.md for the full per-function
reference with parameters, outputs and examples):

* **Gridded cubes** → ``{canonical_var: {"nc", "tif", "data"}}``:
  :func:`get_climate`, :func:`get_static` (+ :func:`get_dem`/:func:`get_soil`),
  :func:`get_seasonal`, :func:`get_modis` (+ :func:`get_ndvi`),
  :func:`get_cropmask`, :func:`get_season`, :func:`smooth_ndvi`.
* **Point extraction** → ``pandas.DataFrame``: :func:`extract_points`,
  :func:`extract_growing_season`, :func:`extract_static_points`.
* **Crop-model input files** → ``list`` of written files: :func:`to_dssat`,
  :func:`to_apsim`, :func:`to_wofost`, :func:`to_oryza`,
  :func:`forecast_to_dssat`.
* **Spatial scaffolding** → ``pandas.DataFrame``: :func:`make_grid`,
  :func:`tag_admin`.
* **Seasonal-forecast bias correction** → corrected cubes:
  :func:`bias_correct`.

Performance: all (variable, year) fetches run in a thread pool
(``config.max_workers``) so downloads and CDS queue waits overlap, and small
requests get a *region-scoped* cache (see ``config.fetch_scope``) so a
one-country run fetches only that country's window, not a whole continent.
"""

from __future__ import annotations

import logging
import multiprocessing
import warnings
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

import numpy as np
import pandas as pd
import xarray as xr

from . import boundaries, catalog, drivers, memory, progress, provenance
from . import qc as _qc
from .cache import atomic_write, read_manifest, write_manifest
from .config import (
    Config,
    _cap_dask_scheduler,
    region_domain_name,
    round_region_bbox,
)
from .drivers.base import nc_encoding
from .harmonize import (
    canonical_name,
    legacy_name,
    rainy_days,
    rs_canonical_name,
    rs_short_name,
    short_name,
    static_canonical_name,
    static_derived_from,
    static_has_depth,
    static_short_name,
    time_labels,
    to_monthly,
)
from .spatial import clip_geometry, points_bbox, subset_bbox

logger = logging.getLogger("agwise_data")

_LON_CANDIDATES = ["lon", "longitude", "long", "long2", "x"]
_LAT_CANDIDATES = ["lat", "latitude", "lat2", "y"]


# ---------------------------------------------------------------------------
def _as_variables(variables: Union[str, Sequence[str]]) -> List[str]:
    if isinstance(variables, str):
        variables = [v for v in variables.split(",") if v.strip()]
    return [canonical_name(v) for v in variables]


def _as_years(years: Union[int, Sequence[int]]) -> List[int]:
    if isinstance(years, int):
        return [years]
    out = sorted(int(y) for y in years)
    if not out:
        raise ValueError("No years requested")
    return out


def _source_covers_years(source_id: str, years) -> bool:
    """Does ``source_id``'s catalog temporal extent cover every year in ``years``?

    Used to decide whether a preferred local rainfall source can serve the
    request; if ``years`` is unknown (None/empty) we cannot promise coverage,
    so the caller keeps the safe catalog default.
    """
    if not years:
        return False
    temporal = catalog.get_entry(source_id).get("extent", {}).get("temporal", {})
    start, end = temporal.get("start"), temporal.get("end")
    lo = int(str(start)[:4]) if start else None
    hi = int(str(end)[:4]) if end else None
    ys = [int(y) for y in years]
    if lo is not None and min(ys) < lo:
        return False
    if hi is not None and max(ys) > hi:
        return False
    return True


def _effective_source(variable: str, source, config: Config, years=None):
    """Resolve the source for ``variable``, applying the rainfall preference.

    An explicit ``source`` (a source id, or a mapping that names this variable)
    always wins. Otherwise, for rainfall (``PRCP``) only, honour
    ``config.rainfall_source`` (e.g. local CHIRPS v3 on CGLabs) when it covers
    all requested years — falling back to the catalog default (CHIRPS v2) for
    uncovered years or off-CGLabs. Returns a source id or ``None`` (= default).
    """
    forced = catalog._source_override(source, canonical_name(variable))
    if forced is not None:
        return forced
    pref = getattr(config, "rainfall_source", None)
    if (
        pref
        and canonical_name(variable) == canonical_name("PRCP")
        and _source_covers_years(pref, years)
    ):
        return pref
    return None


def _driver_for(variable: str, source, config: Config, years=None):
    source_id = catalog.source_for(
        variable, _effective_source(variable, source, config, years)
    )
    entry = catalog.get_entry(source_id)
    return drivers.get_driver(entry, config), source_id


def _years_tag(years: Sequence[int]) -> str:
    """``<first>_<last>`` for a contiguous span, plus a digest otherwise.

    A product stem that only encodes the first and last year would make
    ``[2015, 2020]`` collide with ``2015..2020``; a non-contiguous list gets
    a short digest of the exact years so each selection has its own file.
    """
    ys = sorted({int(y) for y in years})
    tag = f"{ys[0]}_{ys[-1]}"
    if ys != list(range(ys[0], ys[-1] + 1)):
        import hashlib

        digest = hashlib.sha1(",".join(map(str, ys)).encode()).hexdigest()[:8]
        tag += f"_y{digest}"
    return tag


def _source_tag(source_id: str, default_id: str) -> str:
    """Stem suffix naming a non-default source (empty for the default).

    Default products keep their historical names; a product built from an
    explicitly requested alternative (``source="chirps"`` where the default
    is ``chirps_v3``) gets its own file instead of colliding with it.
    """
    return "" if source_id == default_id else f"_{source_id}"


def _product_reusable(nc_path: Path, **expect) -> bool:
    """Whether a cached product's sidecar matches what this request expects.

    A product whose manifest records a different value for any ``expect``
    key (e.g. another ``source_id``, because the default source changed) is
    stale and must be rebuilt, as is one whose catalog recipe has changed
    since (:func:`provenance.recipe`). A product without a readable manifest is
    reused, as before (sidecars have been written alongside every product).
    """
    import json

    from .cache import manifest_path

    try:
        meta = json.loads(manifest_path(Path(nc_path)).read_text())
    except (OSError, ValueError):
        return True
    if meta.get("source_id") and meta.get("variable") and not \
            provenance.recipe_current(meta, meta["source_id"], meta["variable"]):
        return False  # the catalog changed how this variable is read
    return all(meta.get(k, v) == v for k, v in expect.items())


def _qc_tag(variable: str, mode: str, overrides) -> str:
    """Stem suffix for non-default QC settings (empty for the default).

    Default-QC products keep their names; ``qc="off"`` or custom
    ``qc_ranges`` get their own file instead of overwriting the shared one.
    """
    if _qc.is_default(variable, mode, overrides):
        return ""
    return "_qcoff" if mode == "off" else f"_qc{_qc.signature(variable, mode, overrides)}"


def _qc_current(
    nc_path: Path, variable: str, mode: str, overrides, report: bool = True
) -> bool:
    """Whether a cached product was built with this request's QC.

    Products from before QC existed (no ``qc_signature`` in the manifest, or
    no ``.qc.json`` report when ``report``) are rebuilt once from the
    harmonized cache.
    """
    nc_path = Path(nc_path)
    if not nc_path.exists():
        return True
    meta = read_manifest(nc_path)
    if not meta:
        return True
    if meta.get("qc_signature") != _qc.signature(variable, mode, overrides):
        return False
    return not report or mode == "off" or _qc.report_path(nc_path).exists()


def _qc_points(series, variable, source_id, mode, overrides, reports, stacklevel=5):
    """Range-check an extracted point series; record its report and warn.

    The default ``stacklevel`` reaches the user's call through
    ``emit_warnings`` -> here -> ``extract_*``.
    """
    out, stats = _qc.apply(series, variable, mode, overrides)
    if stats:
        report = _qc.build_report(
            variable, source_id, mode, _qc.compute(stats), overrides
        )
        reports[report["variable"]] = report
        _qc.emit_warnings(report, stacklevel=stacklevel)
    return out


def _qc_finish(nc_path, variable, source_id, mode, overrides, stats):
    """Compute (if needed), write and announce the product's QC report."""
    if mode == "off":
        return None
    # A separate pass after the write: computing the counts in the write's
    # own dask graph deadlocked on the HDF5 locks (readers vs the writer).
    stats = _qc.compute(stats)
    report = _qc.build_report(variable, source_id, mode, stats, overrides)
    path = _qc.write_report(Path(nc_path), report)
    _qc.emit_warnings(report)
    return path


def _resolve_region(
    config: Config,
    country: Optional[str],
    bbox: Optional[Sequence[float]],
    admin_level: int,
    admin_name: Optional[str],
    geometry=None,
):
    """Returns (gdf_or_None, bbox, region_tag).

    Region priority: an uploaded ``geometry`` (AOI), then ``country``
    (optionally an admin unit), then ``bbox``.
    """
    if geometry is not None:
        gdf = boundaries.load_aoi(geometry)
        return gdf, boundaries.geometry_bbox(gdf), boundaries.aoi_tag(gdf, geometry)
    if country:
        gdf = boundaries.load_geometry(config, country, admin_level, admin_name)
        return (
            gdf,
            boundaries.geometry_bbox(gdf),
            boundaries.region_tag(country, admin_level, admin_name),
        )
    if bbox is not None:
        bbox = tuple(float(v) for v in bbox)
        if len(bbox) != 4:
            raise ValueError("bbox must be (west, south, east, north)")
        return None, bbox, boundaries.region_tag(bbox=bbox)
    raise ValueError("Provide geometry=..., country=... or bbox=(w, s, e, n)")


# ---------------------------------------------------------------------------
def _bbox_area(bbox) -> float:
    w, s, e, n = bbox
    return max(0.0, e - w) * max(0.0, n - s)


def _harmonized_complete(
    config: Config, source_id: str, variable: str, years: List[int], domain: str
) -> bool:
    short = short_name(variable)
    return all(
        config.harmonized_path(source_id, domain, short, y).exists() for y in years
    )


def _effective_domain(
    config: Config,
    source_id: str,
    variable: str,
    years: List[int],
    region_bbox,
    override: Optional[str],
    complete_fn=None,
) -> str:
    """Pick the cache domain for a request.

    Priority: an explicit override; any containing domain whose cache is
    already complete for these years (free reuse, smallest first); a
    region-scoped domain when the request is small (fetch only what is
    needed); the smallest containing domain otherwise. ``complete_fn``
    overrides the cache-completeness test (seasonal files are keyed
    differently from the daily climate files).
    """
    if override:
        return override
    complete = complete_fn or (
        lambda name: _harmonized_complete(config, source_id, variable, years, name)
    )
    include_regions = config.fetch_scope != "domain"
    containing = config.containing_domains(region_bbox, include_regions)
    for name in containing:
        if complete(name):
            return name
    base = containing[0] if containing else "global"
    if config.fetch_scope == "domain":
        return base
    rbox = round_region_bbox(region_bbox)
    if _escalates_to_base(config, rbox):
        return base
    name = region_domain_name(rbox)
    if name not in config.domains:
        config.register_domain(name, rbox)
    return name


def _escalates_to_base(config: Config, rbox) -> bool:
    """Whether a request too big for region scoping falls back to the
    containing domain.

    Escalating multiplies the fetch window (the ``africa`` domain is 6000
    deg^2 — a 30x30 deg request grew 6.7x and pinned the 32 GiB container),
    so a mid-size request between ``region_max_area_deg2`` and the hard
    ``max_fetch_area_deg2`` cap keeps its own region domain and fetches only
    what was asked. Beyond the cap (or with the cap disabled) it escalates,
    and the daily drivers reject an over-cap fetch window with a clear error.
    """
    area = _bbox_area(rbox)
    if area <= config.region_max_area_deg2:
        return False
    cap = config.max_fetch_area_deg2
    return cap <= 0 or area > cap


# Below this many (variable, year) tasks the thread pool is used: a process
# pool's spawn cost (fresh interpreters, ~seconds) only pays off once there are
# many files to read, e.g. a multi-year historical pull.
_PROCESS_MIN_TASKS = 12


def _prefetch(config: Config, tasks: List[tuple]) -> None:
    """Ensure many (driver, variable, year, domain) files, in parallel.

    Downloads and CDS queue waits are I/O bound, so threads overlap them;
    the per-file locks in the cache make duplicate tasks harmless.

    For a LARGE batch (a multi-year historical, ``>= _PROCESS_MIN_TASKS``) the
    files are read across worker PROCESSES instead. Threads cannot parallelize
    local netCDF reads/writes: xarray guards the netCDF/HDF5 backend with a
    single global lock (HDF5 is not thread-safe), so a many-year local read is
    serialized to one file at a time and a thread pool buys nothing. Separate
    processes each hold their own HDF5 lock, so the reads truly overlap. See
    :func:`_prefetch_processes`.

    When the thread pool is used, the inner per-fetch fan-out (``cog_workers``,
    used by the CHIRPS COG/GEE paths) is pinned to 1 for the duration so peak
    concurrency is ``max_workers`` — never the ``max_workers x cog_workers``
    product that could put 30+ window/tile reads and several year-arrays in
    flight at once. A single-task (serial) prefetch keeps the full inner fan-out.
    """
    if config.max_workers <= 1 or len(tasks) <= 1:
        for drv, var, year, dom in progress.track(tasks, desc="Fetching climate"):
            drv.ensure_daily_year(var, year, dom)
        return
    if getattr(config, "read_workers", 0) >= 2 and len(tasks) >= _PROCESS_MIN_TASKS:
        try:
            _prefetch_processes(config, tasks)
            return
        except (BrokenProcessPool, OSError) as exc:
            # A worker died / the pool could not start (restricted sandbox,
            # no spawn) — the thread pool below still does the work correctly.
            logger.warning(
                "parallel-read process pool unavailable (%s) — using threads",
                exc,
            )
    with _pinned_cog_workers(config, 1):
        with ThreadPoolExecutor(max_workers=config.max_workers) as ex:
            futures = [
                ex.submit(drv.ensure_daily_year, var, year, dom)
                for drv, var, year, dom in tasks
            ]
            progress.drain_futures(futures, desc="Fetching climate")


def _read_worker_init() -> None:
    """Initializer for a spawned read-worker process.

    A spawned worker is a fresh interpreter, so re-apply the two settings the
    parent relies on for correct/quiet NFS netCDF access: disable HDF5 file
    locking (NFS) and bound dask's implicit thread pool to one (each worker is
    already one of several processes — it must not also fan out to 40 threads).
    """
    import os as _os

    _os.environ.setdefault("HDF5_USE_FILE_LOCKING", "FALSE")
    _cap_dask_scheduler(1)


def _ensure_year_task(payload):
    """Worker-process task: rebuild the driver and ensure one (variable, year).

    Takes only picklable pieces — the catalog ``entry`` (dict), the ``config``,
    and the task keys — and returns lightweight ``(variable, year, str(path))``.
    The harmonized array is written to the shared cache as a side effect and is
    never returned, so nothing heavy crosses the process boundary. Exceptions
    propagate to the submitting future (surfaced by ``drain_futures``).
    """
    entry, config, variable, year, domain = payload
    driver = drivers.get_driver(entry, config)
    path = driver.ensure_daily_year(variable, year, domain)
    return (variable, year, str(path))


def _read_pool_context():
    """A multiprocessing start method safe from a long-running, threaded parent.

    Never ``fork``: the parent has already run threads (thread pools, dask,
    GDAL/HDF5) and forking a multi-threaded process is a classic child-deadlock
    source — exactly the failure this change removes. ``forkserver`` (Linux)
    forks workers from a clean dedicated server instead of from this process, so
    it avoids that AND the ``__main__`` re-import that ``spawn`` needs (brittle
    under pytest / a REPL). ``spawn`` is the portable fallback.
    """
    methods = multiprocessing.get_all_start_methods()
    for name in ("forkserver", "spawn"):
        if name in methods:
            return multiprocessing.get_context(name)
    return multiprocessing.get_context("spawn")


def _prefetch_processes(config: Config, tasks: List[tuple]) -> None:
    """Ensure many files across worker PROCESSES (see :func:`_prefetch`).

    Each worker gets a clean interpreter with its own HDF5 lock, so the netCDF
    reads/writes truly overlap. Each cache write is already atomic and per-file
    ``FileLock``-guarded, so concurrent processes writing different
    (variable, year) files is safe.
    """
    ctx = _read_pool_context()
    workers = max(1, min(config.read_workers, len(tasks)))
    payloads = [
        (drv.entry, drv.config, var, year, dom) for drv, var, year, dom in tasks
    ]
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=ctx, initializer=_read_worker_init
    ) as ex:
        futures = [ex.submit(_ensure_year_task, p) for p in payloads]
        progress.drain_futures(futures, desc="Fetching climate")


@contextmanager
def _pinned_cog_workers(config: Config, value: int):
    """Temporarily set ``config.cog_workers`` (restore on exit).

    Used to break the nested outer-pool x inner-fan-out multiplier: while an
    outer prefetch pool is active, inner fetches should not each spawn their
    own ``cog_workers`` threads.
    """
    saved = config.cog_workers
    config.cog_workers = value
    try:
        yield
    finally:
        config.cog_workers = saved


def _write_nc_product(da: xr.DataArray, path, encoding: dict) -> None:
    """Write a product NetCDF atomically (temp file + rename).

    A crash mid-write must not leave a half-written or zero-variable ``.nc``
    that a later run treats as a cache hit and fails to open — the failure
    surfaced in a QA run where a broken write poisoned every subsequent call.

    The write runs on dask's synchronous scheduler. With threads, a product
    write that streams from lazily opened harmonized NetCDFs deadlocked now
    and then (about 1 run in 5 of the test suite): reader and writer tasks
    each held one of xarray's netCDF/HDF5 locks and waited for the other.
    HDF5 serializes all netCDF I/O anyway, so threads gained almost nothing.
    """
    import dask

    with atomic_write(Path(path)) as tmp, dask.config.set(scheduler="synchronous"):
        da.to_netcdf(tmp, encoding=encoding)


def _write_tif_product(da: xr.DataArray, path, labels) -> None:
    """Write a product GeoTIFF atomically, preserving the ``.tif`` suffix.

    rioxarray infers the driver from the extension, so the temp file keeps
    ``.tif`` (unlike the NetCDF path, which is format-sniffed by content).
    """
    from .spatial import write_geotiff

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.tmp{path.suffix}")
    try:
        write_geotiff(da, tmp, labels=labels)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _open_product_da(nc_path) -> xr.DataArray:
    """Open a cached product's single data variable.

    A country-clipped product carries a ``spatial_ref`` CRS variable (written
    by rioxarray during the geometry clip), so the NetCDF has more than one
    variable and ``xr.open_dataarray`` would reject it. Pick the one real data
    variable, ignoring the CRS placeholder.
    """
    ds = xr.open_dataset(nc_path)
    names = [v for v in ds.data_vars if v not in ("spatial_ref", "crs")]
    if len(names) != 1:
        raise ValueError(
            f"{nc_path}: expected one data variable, found {list(ds.data_vars)}"
        )
    return ds[names[0]]


def _seasonal_product_stale(nc_path) -> bool:
    """Whether a seasonal product predates the v0.31 daily-label convention.

    Products stamped ``time_label='window_start'`` label each daily step
    with the calendar day it describes; older ones (no stamp) are one day
    late and must be rebuilt locally. An unreadable file also counts as
    stale so it gets rewritten instead of crashing the cache hit.
    """
    try:
        with xr.open_dataset(nc_path) as ds:
            for v in ds.data_vars:
                if v not in ("spatial_ref", "crs"):
                    return ds[v].attrs.get("time_label") != "window_start"
    except Exception:  # noqa: BLE001
        return True
    return True


# ---------------------------------------------------------------------------
def get_climate(
    variables: Union[str, Sequence[str]],
    years: Union[int, Sequence[int]],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    freq: str = "daily",
    source: Optional[str] = None,
    domain: Optional[str] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Fetch, harmonize and cache climate cubes for a region.

    Returns ``{canonical_variable: {"nc": Path, "tif": Path|None,
    "qc": Path|None, "data": xr.DataArray}}``. The NetCDF product is always
    written (it is the cache); ``out_format`` controls the additional GeoTIFF
    export. Products are only recomputed with ``overwrite=True``.

    ``qc`` range-checks the daily values (see :mod:`agwise_data.qc`):
    ``"warn"`` (default) sets physically impossible values to NaN and warns
    about implausible ones, ``"strict"`` sets both to NaN, ``"off"`` skips
    the checks. ``qc_ranges`` overrides the default ranges, e.g.
    ``{"PRCP": {"plausible": [0, 300]}}``. The counts are written to
    ``<product>.qc.json``.
    """
    config = config or Config.load()
    variables = _as_variables(variables)
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    years = _as_years(years)
    if freq not in ("daily", "monthly"):
        raise ValueError("freq must be 'daily' or 'monthly'")
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats

    gdf, region_bbox, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)

    # Plan every variable first, then fetch everything in parallel.
    plans = []
    tasks = []
    for var in variables:
        driver, source_id = _driver_for(var, source, config, years)
        var_domain = _effective_domain(
            config, source_id, var, years, region_bbox, domain
        )
        short = short_name(var)
        default_id = catalog.source_for(
            var, _effective_source(var, None, config, years))
        stem = (f"{freq.capitalize()}_{short}_{_years_tag(years)}"
                f"{_source_tag(source_id, default_id)}"
                f"{_qc_tag(var, qc_mode, qc_ranges)}")
        nc_path = out_root / f"{stem}.nc"
        tif_path = out_root / f"{stem}.tif" if write_tif else None
        stale = not (
            _product_reusable(nc_path, source_id=source_id)
            and _qc_current(nc_path, var, qc_mode, qc_ranges)
        )
        need_nc = overwrite or stale or not nc_path.exists()
        need_tif = write_tif and (overwrite or stale or not tif_path.exists())
        plans.append(
            (var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif)
        )
        if need_nc or need_tif:
            tasks.extend((driver, var, y, var_domain) for y in years)
    _prefetch(config, tasks)

    results: Dict[str, dict] = {}
    for var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif in plans:
        if not need_nc and not need_tif:
            logger.info("Product cache hit: %s", nc_path)
            da = _open_product_da(nc_path)
        else:
            da = driver.open_years(var, years, var_domain)
            da = subset_bbox(da, region_bbox, buffer=0.05)
            if gdf is not None:
                da = clip_geometry(da, gdf).load()  # clip materializes anyway
            # Ranges are daily, so QC runs before any monthly aggregation.
            da, qc_stats = _qc.apply(da, var, qc_mode, qc_ranges)
            if freq == "monthly":
                da = to_monthly(da, var)
            memory.warn_if_over_budget(
                config.mem_budget_bytes, da.sizes, 4, logger,
                f"get_climate {short_name(var)}",
            )

            meta = {
                "source_id": source_id,
                "variable": var,
                "region": tag,
                "years": [years[0], years[-1]],
                "freq": freq,
                "domain": var_domain,
                "qc": qc_mode,
                "qc_signature": _qc.signature(var, qc_mode, qc_ranges),
            }
            if need_nc:
                nc_path.parent.mkdir(parents=True, exist_ok=True)
                _write_nc_product(da, nc_path, {da.name: nc_encoding(da)})
                write_manifest(nc_path, meta)
            if need_tif:
                _write_tif_product(da, tif_path, labels=time_labels(da, freq))
                write_manifest(tif_path, meta)
            _qc_finish(nc_path, var, source_id, qc_mode, qc_ranges, qc_stats)
            # Return the product lazily from disk rather than the loaded cube, so
            # a multi-variable request peaks at one variable, not the sum of all
            # their cubes (the write above streamed the lazy array chunk-by-chunk).
            da = _open_product_da(nc_path) if nc_path.exists() else da.load()

        qc_path = _qc.report_path(nc_path)
        results[var] = {
            "short": short_name(var),
            "source": source_id,
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "qc": qc_path if qc_path.exists() else None,
            "data": da,
        }
    return results


# ---------------------------------------------------------------------------
def _read_points(points, lon_col: Optional[str], lat_col: Optional[str]):
    if isinstance(points, (str, Path)):
        df = pd.read_csv(points)
    else:
        df = points.copy()

    def find(candidates, given, kind):
        if given:
            if given not in df.columns:
                raise ValueError(f"Column '{given}' not in points data")
            return given
        for c in candidates:
            for col in df.columns:
                if col.lower() == c:
                    return col
        raise ValueError(
            f"Could not find a {kind} column (tried {candidates}); "
            f"pass {kind}_col explicitly. Columns: {list(df.columns)}"
        )

    return df, find(_LON_CANDIDATES, lon_col, "lon"), find(_LAT_CANDIDATES, lat_col, "lat")


def _point_series(
    da: xr.DataArray, lons: np.ndarray, lats: np.ndarray
) -> xr.DataArray:
    """Vectorized nearest-neighbour extraction → dims (time, point)."""
    ilon = xr.DataArray(lons, dims="point")
    ilat = xr.DataArray(lats, dims="point")
    return da.sel(lon=ilon, lat=ilat, method="nearest").transpose("time", "point")


def _plan_extraction(
    config: Config,
    variables: List[str],
    years: List[int],
    bbox,
    source: Optional[str],
):
    """Resolve drivers/domains per variable and prefetch all years in parallel."""
    plans = []
    for var in variables:
        driver, source_id = _driver_for(var, source, config, years)
        dom = _effective_domain(config, source_id, var, years, bbox, None)
        plans.append((var, driver, dom))
    _prefetch(
        config, [(drv, var, y, dom) for var, drv, dom in plans for y in years]
    )
    return plans


def extract_points(
    points,
    variables: Union[str, Sequence[str]],
    start: str,
    end: str,
    freq: str = "daily",
    source: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> pd.DataFrame:
    """Long-format climate time series at point locations between two dates.

    ``points`` is a CSV path or DataFrame with longitude/latitude columns
    (auto-detected, or pass ``lon_col``/``lat_col``). ``variables`` are
    climate short/canonical names; ``start``/``end`` are ISO dates; ``freq``
    is ``"daily"`` or ``"monthly"``. Returns a long DataFrame with columns
    ``point, <lon_col>, <lat_col>, time, variable, value`` (one row per point
    x time x variable).

    ``qc``/``qc_ranges`` range-check the extracted daily values as in
    :func:`get_climate`; the per-variable reports are in ``df.attrs["qc"]``.
    """
    config = config or Config.load()
    variables = _as_variables(variables)
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
    start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
    years = list(range(start_ts.year, end_ts.year + 1))

    lons = df[lon_col].to_numpy(dtype=float)
    lats = df[lat_col].to_numpy(dtype=float)
    bbox = points_bbox(lons, lats)
    plans = _plan_extraction(config, variables, years, bbox, source)

    # A monthly request covers whole months: a mid-month start or end must
    # not truncate that month's aggregate.
    if freq == "monthly":
        sel_start = start_ts.to_period("M").to_timestamp()
        sel_end = end_ts.to_period("M").to_timestamp(how="end").normalize()
    else:
        sel_start, sel_end = start_ts, end_ts

    frames = []
    reports: Dict[str, dict] = {}
    for var, driver, dom in plans:
        da = driver.open_years(var, years, dom)
        da = subset_bbox(da, bbox).sel(time=slice(sel_start, sel_end))
        # QC the daily point values, then aggregate (ranges are daily).
        series = _point_series(da, lons, lats).load()
        series = _qc_points(
            series, var, driver.source_id, qc_mode, qc_ranges, reports
        )
        if freq == "monthly":
            series = to_monthly(series, var)

        long = series.to_pandas()  # index=time, columns=point position
        long.columns = df.index
        long = long.reset_index().melt(
            id_vars="time", var_name="point", value_name="value"
        )
        long["variable"] = var
        frames.append(long)

    out = pd.concat(frames, ignore_index=True)
    out = out.merge(
        df[[lon_col, lat_col]], left_on="point", right_index=True, how="left"
    )
    out = out[["point", lon_col, lat_col, "time", "variable", "value"]]
    out.attrs["qc"] = reports
    out.attrs["provenance"] = {
        var: provenance.variable_record(var, driver.source_id)
        for var, driver, _ in plans
    }
    return out


# ---------------------------------------------------------------------------
def extract_growing_season(
    points,
    variables: Union[str, Sequence[str]],
    planting_col: str,
    harvest_col: str,
    legacy_names: bool = True,
    source: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> pd.DataFrame:
    """Per-row growing-season climate for trial data (fertilizer ML format).

    For each row, extracts monthly values from the planting month through
    the harvest month into wide columns ``<VAR>_m1..mN``. For rainfall it
    also computes ``totalRF`` (sum of daily rainfall between the exact
    planting and harvest dates) and ``nrRainyDays`` (days >= 2 mm), exactly
    as the legacy fertilizer pipeline did. Cross-year seasons are handled
    naturally by the continuous time axis.

    With ``legacy_names=True`` columns use the pre-2026 names
    (``Precipitation_m1``, ``TemperatureMax_m1``, ...) so existing ML code
    keeps working; otherwise the AgWise short names (``PRCP_m1``, ...).

    ``qc``/``qc_ranges`` range-check the daily values as in
    :func:`get_climate` (reports in ``df.attrs["qc"]``). Missing rainfall is
    never counted as zero: a season with any missing day gets NaN
    ``totalRF``/``nrRainyDays``.
    """
    config = config or Config.load()
    variables = _as_variables(variables)
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)

    pl = pd.to_datetime(df[planting_col], errors="coerce")
    hv = pd.to_datetime(df[harvest_col], errors="coerce")
    valid = (
        pl.notna()
        & hv.notna()
        & (pl <= hv)
        & df[lon_col].notna()
        & df[lat_col].notna()
    )
    n_invalid = int((~valid).sum())
    if n_invalid:
        warnings.warn(
            f"{n_invalid}/{len(df)} rows skipped (unparseable dates, "
            "planting after harvest, or missing coordinates); their new "
            "columns are left as NaN."
        )
    if valid.sum() == 0:
        raise ValueError("No valid rows to extract")

    sub = df[valid]
    lons = sub[lon_col].to_numpy(dtype=float)
    lats = sub[lat_col].to_numpy(dtype=float)
    pl_v, hv_v = pl[valid], hv[valid]

    years = list(range(int(pl_v.dt.year.min()), int(hv_v.dt.year.max()) + 1))
    bbox = points_bbox(lons, lats)
    plans = _plan_extraction(config, variables, years, bbox, source)

    pl_month = pl_v.dt.to_period("M").dt.to_timestamp()
    hv_month = hv_v.dt.to_period("M").dt.to_timestamp()
    n_months = (
        (hv_v.dt.year - pl_v.dt.year) * 12 + (hv_v.dt.month - pl_v.dt.month) + 1
    ).to_numpy()
    k_max = int(n_months.max())

    out = df.copy()
    new_cols: Dict[str, np.ndarray] = {}
    reports: Dict[str, dict] = {}

    for var, driver, dom in plans:
        prefix = legacy_name(var) if legacy_names else short_name(var)
        daily = driver.open_years(var, years, dom)
        daily = subset_bbox(daily, bbox)
        daily_pts = _point_series(daily, lons, lats).load()
        daily_pts = _qc_points(
            daily_pts, var, driver.source_id, qc_mode, qc_ranges, reports
        )

        monthly_pts = to_monthly(daily_pts, var)
        m_times = pd.DatetimeIndex(monthly_pts["time"].values)
        m_vals = monthly_pts.values  # (time, point)

        cols = np.full((len(sub), k_max), np.nan, dtype="float32")
        i0 = m_times.searchsorted(pl_month.to_numpy())
        i1 = m_times.searchsorted(hv_month.to_numpy())
        for p in range(len(sub)):
            window = m_vals[i0[p] : i1[p] + 1, p]
            cols[p, : len(window)] = window[:k_max]
        for m in range(k_max):
            new_cols[f"{prefix}_m{m + 1}"] = cols[:, m]

        if short_name(var) == "PRCP":
            d_times = pd.DatetimeIndex(daily_pts["time"].values)
            d_vals = daily_pts.values
            total = np.full(len(sub), np.nan, dtype="float32")
            wet = np.full(len(sub), np.nan, dtype="float32")
            j0 = d_times.searchsorted(pl_v.dt.normalize().to_numpy())
            j1 = d_times.searchsorted(hv_v.dt.normalize().to_numpy(), side="right")
            for p in range(len(sub)):
                window = d_vals[j0[p] : j1[p], p]
                # A missing day is unknown rain, not zero rain.
                if window.size and not np.isnan(window).any():
                    total[p] = window.sum()
                    wet[p] = np.sum(window >= 2.0)
            new_cols["totalRF"] = total
            new_cols["nrRainyDays"] = wet

    for name, values in new_cols.items():
        col = pd.Series(np.nan, index=df.index, dtype="float64")
        col.loc[sub.index] = values
        out[name] = col
    out.attrs["qc"] = reports
    out.attrs["provenance"] = {
        var: provenance.variable_record(var, driver.source_id)
        for var, driver, _ in plans
    }
    return out


# ---------------------------------------------------------------------------
# Static layers (soil, DEM): same fetch-once/cache/manifest pattern as the
# climate cubes, but with no time axis (see drivers/static.py).

DEM_DEFAULT_VARS = ["TOPO.ELEV", "TOPO.SLOPE", "TOPO.ASPECT", "TOPO.TPI", "TOPO.TRI"]
SOIL_DEFAULT_VARS = [
    "SOIL.CLAY", "SOIL.SAND", "SOIL.SILT", "SOIL.PH", "SOIL.SOC",
    "SOIL.NITROGEN", "SOIL.CEC", "SOIL.BDOD", "SOIL.CFVO",
]


def _as_static_variables(variables: Union[str, Sequence[str]]) -> List[str]:
    if isinstance(variables, str):
        variables = [v for v in variables.split(",") if v.strip()]
    return [static_canonical_name(v) for v in variables]


def _static_driver_for(variable: str, source: Optional[str], config: Config):
    source_id = catalog.static_source_for(variable, source)
    entry = catalog.get_entry(source_id)
    return drivers.get_driver(entry, config), source_id


def _static_domain(
    config: Config,
    source_id: str,
    variable: str,
    region_bbox,
    override: Optional[str],
) -> str:
    """Pick the cache domain for a static request (no year axis).

    Same priorities as :func:`_effective_domain`: explicit override, then
    any containing domain whose static cache already exists, then a
    region-scoped domain for small requests.
    """
    if override:
        return override
    short = static_short_name(variable)
    include_regions = config.fetch_scope != "domain"
    containing = config.containing_domains(region_bbox, include_regions)
    for name in containing:
        if config.static_path(source_id, name, short).exists():
            return name
    base = containing[0] if containing else "global"
    if config.fetch_scope == "domain":
        return base
    rbox = round_region_bbox(region_bbox)
    if _escalates_to_base(config, rbox):
        return base
    name = region_domain_name(rbox)
    if name not in config.domains:
        config.register_domain(name, rbox)
    return name


def _prefetch_static(config: Config, tasks: List[tuple]) -> None:
    """Ensure many (driver, variable, domain) static files.

    Network-bound layers (soil, DEM elevation) run in parallel. Derived terrain
    variables (slope/aspect/TPI/TRI) are pure local compute off one shared
    elevation cache — running them concurrently only multiplies peak memory
    (each holds a full derivative array) with no I/O to overlap, so they run
    serially, after the parallel batch has populated any parent elevation.
    """
    def _is_derived(var):
        return bool(static_derived_from(static_canonical_name(var)))

    base = [t for t in tasks if not _is_derived(t[1])]
    derived = [t for t in tasks if _is_derived(t[1])]

    if config.max_workers <= 1 or len(base) <= 1:
        for drv, var, dom in progress.track(base, desc="Fetching soil/terrain"):
            drv.ensure_static(var, dom)
    elif base:
        with ThreadPoolExecutor(max_workers=config.max_workers) as ex:
            futures = [
                ex.submit(drv.ensure_static, var, dom) for drv, var, dom in base
            ]
            progress.drain_futures(futures, desc="Fetching soil/terrain")

    for drv, var, dom in progress.track(derived, desc="Deriving terrain"):
        drv.ensure_static(var, dom)


def _depth_tag(depths) -> str:
    """Filesystem tag for a depth subset ('' = all depths)."""
    if depths is None:
        return ""
    depths = [depths] if isinstance(depths, str) else list(depths)
    return "_" + "_".join(d.replace("-", "to").replace("cm", "") for d in depths)


def _subset_depths(da: xr.DataArray, depths) -> xr.DataArray:
    if depths is None or "depth" not in da.dims:
        return da
    depths = [depths] if isinstance(depths, str) else list(depths)
    available = [str(d) for d in da["depth"].values]
    unknown = [d for d in depths if d not in available]
    if unknown:
        raise ValueError(f"Unknown depths {unknown}. Available: {available}")
    return da.sel(depth=depths)


def get_static(
    variables: Union[str, Sequence[str]],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    depths: Optional[Sequence[str]] = None,
    source: Optional[str] = None,
    domain: Optional[str] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Fetch, harmonize and cache static layers (soil, DEM) for a region.

    Returns ``{canonical_variable: {"nc": Path, "tif": Path|None,
    "qc": Path|None, "data": xr.DataArray}}`` like :func:`get_climate`. Soil
    layers carry a ``depth`` dimension (all six SoilGrids depths are cached;
    ``depths`` subsets the returned product). ``TOPO.SLOPE``/``ASPECT``/
    ``TPI``/``TRI`` are derived from the cached elevation, fetched once.
    ``qc``/``qc_ranges`` work as in :func:`get_climate`.
    """
    config = config or Config.load()
    variables = _as_static_variables(variables)
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats

    gdf, region_bbox, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)

    plans = []
    tasks = []
    for var in variables:
        driver, source_id = _static_driver_for(var, source, config)
        var_domain = _static_domain(config, source_id, var, region_bbox, domain)
        short = static_short_name(var)
        default_id = catalog.static_source_for(var, None)
        stem = f"Static_{short}"
        if static_has_depth(var):
            stem += _depth_tag(depths)
        stem += _source_tag(source_id, default_id)
        stem += _qc_tag(var, qc_mode, qc_ranges)
        nc_path = out_root / f"{stem}.nc"
        tif_path = out_root / f"{stem}.tif" if write_tif else None
        stale = not (
            _product_reusable(nc_path, source_id=source_id)
            and _qc_current(nc_path, var, qc_mode, qc_ranges)
        )
        need_nc = overwrite or stale or not nc_path.exists()
        need_tif = write_tif and (overwrite or stale or not tif_path.exists())
        plans.append(
            (var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif)
        )
        if need_nc or need_tif:
            tasks.append((driver, var, var_domain))
    _prefetch_static(config, tasks)

    from .drivers.static import static_nc_encoding

    results: Dict[str, dict] = {}
    for var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif in plans:
        if not need_nc and not need_tif:
            logger.info("Product cache hit: %s", nc_path)
            da = _open_product_da(nc_path)
        else:
            da = driver.open_static(var, var_domain)
            da = subset_bbox(da, region_bbox, buffer=0.05)
            da = _subset_depths(da, depths)
            if gdf is not None:
                da = clip_geometry(da, gdf).load()  # clip materializes anyway
            da, qc_stats = _qc.apply(da, var, qc_mode, qc_ranges)
            memory.warn_if_over_budget(
                config.mem_budget_bytes, da.sizes, 4, logger,
                f"get_static {static_short_name(var)}",
            )

            meta = {
                "source_id": source_id,
                "variable": var,
                "region": tag,
                "domain": var_domain,
                "qc": qc_mode,
                "qc_signature": _qc.signature(var, qc_mode, qc_ranges),
            }
            if "depth" in da.dims:
                meta["depths"] = [str(d) for d in da["depth"].values]
            if need_nc:
                nc_path.parent.mkdir(parents=True, exist_ok=True)
                _write_nc_product(da, nc_path, {da.name: static_nc_encoding(da)})
                write_manifest(nc_path, meta)
            if need_tif:
                labels = (
                    [str(d) for d in da["depth"].values]
                    if "depth" in da.dims
                    else [static_short_name(var)]
                )
                _write_tif_product(da, tif_path, labels=labels)
                write_manifest(tif_path, meta)
            _qc_finish(nc_path, var, source_id, qc_mode, qc_ranges, qc_stats)
            da = _open_product_da(nc_path) if nc_path.exists() else da.load()

        qc_path = _qc.report_path(nc_path)
        results[var] = {
            "short": static_short_name(var),
            "source": source_id,
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "qc": qc_path if qc_path.exists() else None,
            "data": da,
        }
    return results


def get_dem(
    variables: Union[str, Sequence[str], None] = None, **kwargs
) -> Dict[str, dict]:
    """Elevation and terrain derivatives (defaults: ELEV, SLOPE, ASPECT, TPI, TRI)."""
    return get_static(variables or DEM_DEFAULT_VARS, **kwargs)


def get_soil(
    variables: Union[str, Sequence[str], None] = None, **kwargs
) -> Dict[str, dict]:
    """SoilGrids soil properties (default: the fertilizer-module set)."""
    return get_static(variables or SOIL_DEFAULT_VARS, **kwargs)


def get_cropmask(**kwargs) -> Dict[str, dict]:
    """ESA WorldCover cropland mask on the MODIS grid (1 = cropland, NaN else).

    A static layer (no time axis) aligned pixel-for-pixel with the MODIS
    NDVI/EVI composites, so the phenology workflow can mask non-cropland by
    multiplying the composite stack by it. Returns the same
    ``{canonical_variable: {...}}`` structure as :func:`get_static`.
    """
    return get_static("LC.CROPLAND", **kwargs)


# ---------------------------------------------------------------------------
# Seasonal forecasts/hindcasts (SEAS5): Jemal's standardization proposal.

_DEFAULT_SEASONAL_SOURCE = "seas5"


def _seasonal_driver_for(variable: str, source: Optional[str], config: Config):
    source_id = source or _DEFAULT_SEASONAL_SOURCE
    entry = catalog.get_entry(source_id)
    if canonical_name(variable) not in entry.get("variables", {}):
        raise ValueError(
            f"Source '{source_id}' does not provide {canonical_name(variable)}. "
            f"It provides: {sorted(entry.get('variables', {}))}"
        )
    return drivers.get_driver(entry, config), source_id


def _seasonal_complete(
    config: Config,
    source_id: str,
    variable: str,
    init_month: int,
    years: List[int],
    domain: str,
) -> bool:
    short = short_name(variable)
    return all(
        config.seasonal_path(source_id, domain, short, init_month, y).exists()
        for y in years
    )


def _prefetch_seasonal(config: Config, tasks: List[tuple]) -> None:
    """Ensure many (driver, variable, init_month, year, domain) files in
    parallel — CDS queue waits overlap, like the climate prefetch."""
    tasks = list(dict.fromkeys(tasks))
    if config.max_workers <= 1 or len(tasks) <= 1:
        for drv, var, init, year, dom in tasks:
            drv.ensure_seasonal(var, init, year, dom)
        return
    with ThreadPoolExecutor(max_workers=config.max_workers) as ex:
        futures = [
            ex.submit(drv.ensure_seasonal, var, init, year, dom)
            for drv, var, init, year, dom in tasks
        ]
        for fut in futures:
            fut.result()  # propagate the first failure


def get_seasonal(
    variables: Union[str, Sequence[str]],
    init_month: int,
    years: Union[int, Sequence[int]],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    ensemble: str = "members",
    source: Optional[str] = None,
    domain: Optional[str] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Fetch, harmonize and cache seasonal forecast/hindcast cubes.

    One initialization month across ``years`` (hindcast range and/or
    real-time years) — the input the planting-date module bias-corrects
    against the :func:`get_climate` observations. Returns
    ``{canonical_variable: {"nc": Path, "tif": Path|None, "data":
    xr.DataArray}}`` where the data has dims ``(member, time, lat, lon)``
    and ``time`` labels each daily step with the calendar day it describes
    (the 24-hour window start: the first forecast day IS the init date;
    ~7 months per year). ``ensemble="mean"``/``"median"`` reduces the
    member axis (required for GeoTIFF export); the default keeps all
    members. Cached files/products from versions before 0.31 (labeled one
    day late, init + lead) are migrated/rebuilt automatically on first use.
    ``qc``/``qc_ranges`` range-check every member's daily values before any
    ensemble reduction, as in :func:`get_climate` (``"qc"`` in the result).
    """
    config = config or Config.load()
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    variables = _as_variables(variables)
    years = _as_years(years)
    init_month = int(init_month)
    if not 1 <= init_month <= 12:
        raise ValueError(f"init_month must be 1..12, got {init_month}")
    if ensemble not in ("members", "mean", "median"):
        raise ValueError("ensemble must be 'members', 'mean' or 'median'")
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats
    if write_tif and ensemble == "members":
        raise ValueError(
            "GeoTIFF export needs a reduced ensemble: use ensemble='mean' "
            "or 'median' (a members × time cube does not fit raster bands)"
        )

    gdf, region_bbox, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)

    from .drivers.seasonal import seasonal_nc_encoding

    plans = []
    tasks = []
    for var in variables:
        driver, source_id = _seasonal_driver_for(var, source, config)
        var_domain = _effective_domain(
            config, source_id, var, years, region_bbox, domain,
            complete_fn=lambda name, s=source_id, v=var: _seasonal_complete(
                config, s, v, init_month, years, name
            ),
        )
        short = short_name(var)
        stem = f"Seasonal_{short}_i{init_month:02d}_{_years_tag(years)}"
        if ensemble != "members":
            stem += f"_{ensemble}"
        stem += _source_tag(source_id, _DEFAULT_SEASONAL_SOURCE)
        stem += _qc_tag(var, qc_mode, qc_ranges)
        nc_path = out_root / f"{stem}.nc"
        tif_path = out_root / f"{stem}.tif" if write_tif else None
        stale = not (
            _product_reusable(nc_path, source_id=source_id)
            and _qc_current(nc_path, var, qc_mode, qc_ranges)
        )
        need_nc = overwrite or stale or not nc_path.exists()
        need_tif = write_tif and (overwrite or stale or not tif_path.exists())
        # A product written before v0.31 carries window-END daily labels
        # (one day late); rebuild it locally from the (migrated) year cache.
        if not need_nc and _seasonal_product_stale(nc_path):
            logger.info(
                "Rebuilding %s: pre-0.31 time labels (one day late)", nc_path.name
            )
            need_nc = True
            need_tif = write_tif
        plans.append(
            (var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif)
        )
        if need_nc or need_tif:
            tasks.extend((driver, var, init_month, y, var_domain) for y in years)
    _prefetch_seasonal(config, tasks)

    results: Dict[str, dict] = {}
    for var, driver, source_id, var_domain, nc_path, tif_path, need_nc, need_tif in plans:
        if not need_nc and not need_tif:
            logger.info("Product cache hit: %s", nc_path)
            da = _open_product_da(nc_path)
        else:
            da = driver.open_inits(var, init_month, years, var_domain)
            da = subset_bbox(da, region_bbox, buffer=0.05)
            if gdf is not None:
                da = clip_geometry(da, gdf).load()  # clip materializes anyway
            da, qc_stats = _qc.apply(da, var, qc_mode, qc_ranges)
            if ensemble != "members":
                da = getattr(da, ensemble)(dim="member", keep_attrs=True)
            # Stamp the daily-label convention so a cache hit can tell this
            # product from a stale pre-0.31 one (labels one day late).
            da.attrs["time_label"] = "window_start"
            memory.warn_if_over_budget(
                config.mem_budget_bytes, da.sizes, 4, logger,
                f"get_seasonal {short_name(var)}",
            )

            meta = {
                "source_id": source_id,
                "variable": var,
                "region": tag,
                "init_month": init_month,
                "years": [years[0], years[-1]],
                "ensemble": ensemble,
                "domain": var_domain,
                "qc": qc_mode,
                "qc_signature": _qc.signature(var, qc_mode, qc_ranges),
            }
            if need_nc:
                nc_path.parent.mkdir(parents=True, exist_ok=True)
                _write_nc_product(da, nc_path, {da.name: seasonal_nc_encoding(da)})
                write_manifest(nc_path, meta)
            if need_tif:
                _write_tif_product(da, tif_path, labels=time_labels(da, "daily"))
                write_manifest(tif_path, meta)
            _qc_finish(nc_path, var, source_id, qc_mode, qc_ranges, qc_stats)
            da = _open_product_da(nc_path) if nc_path.exists() else da.load()

        qc_path = _qc.report_path(nc_path)
        results[var] = {
            "short": short_name(var),
            "source": source_id,
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "qc": qc_path if qc_path.exists() else None,
            "data": da,
        }
    return results


# ---------------------------------------------------------------------------
# MODIS vegetation-index composites (Terra + Aqua interleaved): the input
# of the planting-date phenology workflow.

_MODIS_SATELLITE_SOURCES = {"terra": "mod13q1", "aqua": "myd13q1"}


def _as_rs_variables(variables: Union[str, Sequence[str]]) -> List[str]:
    if isinstance(variables, str):
        variables = [v for v in variables.split(",") if v.strip()]
    return [rs_canonical_name(v) for v in variables]


def _modis_driver_for(variable: str, source_id: str, config: Config):
    entry = catalog.get_entry(source_id)
    if rs_canonical_name(variable) not in entry.get("variables", {}):
        raise ValueError(
            f"Source '{source_id}' does not provide {rs_canonical_name(variable)}. "
            f"It provides: {sorted(entry.get('variables', {}))}"
        )
    return drivers.get_driver(entry, config)


def _modis_complete(
    config: Config,
    source_id: str,
    variable: str,
    years: List[int],
    domain: str,
) -> bool:
    short = rs_short_name(variable)
    return all(
        config.composite_path(source_id, domain, short, y).exists() for y in years
    )


def _prefetch_modis(config: Config, tasks: List[tuple]) -> None:
    """Ensure many (driver, variable, year, domain) composite files.

    Runs serially: each yearly fetch already parallelizes its per-composite
    GEE pixel pulls (``config.cog_workers``), and Earth Engine rate-limits
    aggressive clients."""
    for drv, var, year, dom in dict.fromkeys(tasks):
        drv.ensure_composite_year(var, year, dom)


def get_modis(
    variables: Union[str, Sequence[str]],
    years: Union[int, Sequence[int]],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    satellite: str = "both",
    source: Union[str, Sequence[str], None] = None,
    domain: Optional[str] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Fetch, harmonize and cache MODIS vegetation-index composite stacks.

    Returns ``{canonical_variable: {"nc": Path, "tif": Path|None, "data":
    xr.DataArray}}`` where the data has dims ``(time, lat, lon)`` and
    ``time`` holds the composite start dates. The default
    ``satellite="both"`` interleaves Terra (MOD13Q1) and Aqua (MYD13Q1)
    into the 46-composites-per-year series the planting-date phenology
    workflow expects; ``"terra"``/``"aqua"`` keep a single satellite
    (23 per year). GeoTIFF band labels carry the composite date
    (``2021_01_17``), so year-based layer selection keeps working.
    """
    config = config or Config.load()
    variables = _as_rs_variables(variables)
    years = _as_years(years)
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats

    if source:
        source_ids = [source] if isinstance(source, str) else list(source)
        suffix = "_" + "-".join(source_ids)
    elif satellite == "both":
        source_ids = list(_MODIS_SATELLITE_SOURCES.values())
        suffix = ""
    elif satellite in _MODIS_SATELLITE_SOURCES:
        source_ids = [_MODIS_SATELLITE_SOURCES[satellite]]
        suffix = f"_{satellite}"
    else:
        raise ValueError(
            f"satellite must be 'both', 'terra' or 'aqua', got '{satellite}'"
        )

    gdf, region_bbox, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)

    from .drivers.modis import composite_nc_encoding

    plans = []
    tasks = []
    for var in variables:
        parts = []
        for sid in source_ids:
            driver = _modis_driver_for(var, sid, config)
            var_domain = _effective_domain(
                config, sid, var, years, region_bbox, domain,
                complete_fn=lambda name, s=sid, v=var: _modis_complete(
                    config, s, v, years, name
                ),
            )
            parts.append((sid, driver, var_domain))
        short = rs_short_name(var)
        stem = f"Composite_{short}_{_years_tag(years)}{suffix}"
        nc_path = out_root / f"{stem}.nc"
        tif_path = out_root / f"{stem}.tif" if write_tif else None
        need_nc = overwrite or not nc_path.exists()
        need_tif = write_tif and (overwrite or not tif_path.exists())
        plans.append((var, parts, nc_path, tif_path, need_nc, need_tif))
        if need_nc or need_tif:
            tasks.extend(
                (driver, var, y, dom) for _, driver, dom in parts for y in years
            )
    _prefetch_modis(config, tasks)

    results: Dict[str, dict] = {}
    for var, parts, nc_path, tif_path, need_nc, need_tif in plans:
        if not need_nc and not need_tif:
            logger.info("Product cache hit: %s", nc_path)
            da = _open_product_da(nc_path)
        else:
            stacks = [
                driver.open_years(var, years, dom) for _, driver, dom in parts
            ]
            da = (
                stacks[0]
                if len(stacks) == 1
                else xr.concat(
                    stacks, dim="time", join="outer",
                    combine_attrs="drop_conflicts",
                )
            )
            da = da.sortby("time")
            da = subset_bbox(da, region_bbox, buffer=0.05)
            if gdf is not None:
                da = clip_geometry(da, gdf).load()  # clip materializes anyway
            memory.warn_if_over_budget(
                config.mem_budget_bytes, da.sizes, 4, logger,
                f"get_modis {rs_short_name(var)}",
            )

            meta = {
                "source_ids": [sid for sid, _, _ in parts],
                "satellite": "custom" if source else satellite,
                "variable": var,
                "region": tag,
                "years": [years[0], years[-1]],
                "n_composites": int(da.sizes["time"]),
                "domains": {sid: dom for sid, _, dom in parts},
            }
            if need_nc:
                nc_path.parent.mkdir(parents=True, exist_ok=True)
                _write_nc_product(da, nc_path, {da.name: composite_nc_encoding(da)})
                write_manifest(nc_path, meta)
            if need_tif:
                _write_tif_product(da, tif_path, labels=time_labels(da, "daily"))
                write_manifest(tif_path, meta)
            da = _open_product_da(nc_path) if nc_path.exists() else da.load()

        results[var] = {
            "short": rs_short_name(var),
            "source": ",".join(sid for sid, _, _ in parts),
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "data": da,
        }
    return results


def get_ndvi(**kwargs) -> Dict[str, dict]:
    """MODIS NDVI composites (Terra + Aqua interleaved by default)."""
    return get_modis(variables=["RS.NDVI"], **kwargs)


def smooth_ndvi(
    years: Union[int, Sequence[int]],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    satellite: str = "both",
    source: Union[str, Sequence[str], None] = None,
    domain: Optional[str] = None,
    cropmask: bool = True,
    cropmask_source: Optional[str] = None,
    window: int = 9,
    polyorder: int = 3,
    gapfill: str = "linear",
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Gap-fill and Savitzky-Golay smooth the MODIS NDVI composite stack.

    Turns the raw NDVI composites — with cloud/QA gaps left as NaN by the
    drivers — into the analysis-ready smoothed time series the planting-date
    phenology workflow needs; the port of the legacy ``get_MODISts_PreProc.R``.
    Per pixel, NaN gaps are filled (``gapfill="linear"`` interpolates along the
    time axis, the default; ``"mean"`` reproduces the legacy per-pixel mean),
    then a Savitzky-Golay filter (``window``/``polyorder``, MODIS defaults 9/3)
    runs along time. With ``cropmask=True`` (default) the ESA WorldCover
    cropland mask (:func:`get_cropmask`) is aligned to the NDVI grid by nearest
    neighbour and non-cropland pixels are set to NaN before smoothing;
    ``cropmask_source`` overrides the cropland source.

    Returns ``{"RS.NDVI": {"short", "source", "nc", "tif", "data"}}`` like
    :func:`get_modis`, with ``data`` the smoothed ``(time, lat, lon)`` cube
    written as a ``Smoothed_NDVI_<y0>_<y1>[_sat]_SG`` product. Non-default
    ``window``/``polyorder`` and a ``"mean"`` gap-fill are appended to the
    product name so they never collide with a default-smoothed cache entry.
    """
    from .smoothing import apply_cropmask, smooth_stack

    config = config or Config.load()
    years = _as_years(years)
    canon = rs_canonical_name("NDVI")
    short = rs_short_name(canon)
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats

    if source:
        source_ids = [source] if isinstance(source, str) else list(source)
        suffix = "_" + "-".join(source_ids)
    elif satellite == "both":
        suffix = ""
    elif satellite in _MODIS_SATELLITE_SOURCES:
        suffix = f"_{satellite}"
    else:
        raise ValueError(
            f"satellite must be 'both', 'terra' or 'aqua', got '{satellite}'"
        )
    if (window, polyorder) != (9, 3):
        suffix += f"_w{window}p{polyorder}"
    if gapfill != "linear":
        suffix += f"_{gapfill}"

    _, _, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)
    stem = f"Smoothed_{short}_{_years_tag(years)}{suffix}_SG"
    nc_path = out_root / f"{stem}.nc"
    tif_path = out_root / f"{stem}.tif" if write_tif else None
    need_nc = overwrite or not nc_path.exists()
    need_tif = write_tif and (overwrite or not tif_path.exists())

    if not need_nc and not need_tif:
        logger.info("Product cache hit: %s", nc_path)
        da = _open_product_da(nc_path)
    else:
        region_kwargs = dict(
            country=country, bbox=bbox, admin_level=admin_level,
            admin_name=admin_name, geometry=geometry, out_dir=out_dir,
            config=config,
        )
        raw = get_modis(
            variables=[canon], years=years, satellite=satellite, source=source,
            domain=domain, **region_kwargs,
        )[canon]["data"]
        if cropmask:
            cm = get_cropmask(source=cropmask_source, domain=domain, **region_kwargs)
            mask = next(iter(cm.values()))["data"]
            raw = apply_cropmask(raw, mask)
        memory.warn_if_over_budget(
            config.mem_budget_bytes, raw.sizes, 4, logger, f"smooth_ndvi {short}"
        )
        da = smooth_stack(
            raw, window=window, polyorder=polyorder, gapfill=gapfill
        ).load()

        meta = {
            "variable": canon,
            "region": tag,
            "years": [years[0], years[-1]],
            "satellite": "custom" if source else satellite,
            "cropmask": bool(cropmask),
            "smoothing": {
                "method": "savitzky_golay",
                "window": int(window),
                "polyorder": int(polyorder),
                "gapfill": gapfill,
            },
            "n_composites": int(da.sizes["time"]),
        }
        if need_nc:
            nc_path.parent.mkdir(parents=True, exist_ok=True)
            _write_nc_product(da, nc_path, {da.name: nc_encoding(da)})
            write_manifest(nc_path, meta)
        if need_tif:
            _write_tif_product(da, tif_path, labels=time_labels(da, "daily"))
            write_manifest(tif_path, meta)

    return {
        canon: {
            "short": short,
            "source": ",".join(
                [source] if isinstance(source, str) else list(source)
            ) if source else satellite,
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "data": da,
        }
    }


# ---------------------------------------------------------------------------
# Season-ready delivery: climate + NDVI already sliced to a planting -> harvest
# window (scope map #2). Not to be confused with get_seasonal (the SEAS5
# forecast). A "season" here is any date range, including one that crosses the
# calendar year (e.g. Rwanda season B, Sep -> Feb): because the underlying time
# axis is continuous, a cross-year slice is just slice(planting, harvest).


def _classify_season_var(variable: str):
    """Return ('rs', canonical) for NDVI/EVI, else ('climate', canonical)."""
    try:
        return "rs", rs_canonical_name(variable)
    except ValueError:
        return "climate", canonical_name(variable)


def _season_dates(planting_date, harvest_date):
    pl = pd.Timestamp(planting_date)
    hv = pd.Timestamp(harvest_date)
    if pd.isna(pl) or pd.isna(hv):
        raise ValueError("planting_date and harvest_date must be valid dates")
    if pl > hv:
        raise ValueError(
            f"planting_date ({pl.date()}) is after harvest_date ({hv.date()})"
        )
    return pl, hv


def _modis_stack_driverlevel(config, var, years, bbox, satellite, source):
    """(time, lat, lon) NDVI/EVI stack from the MODIS drivers, no product write.

    Mirrors the source selection and Terra+Aqua interleave of
    :func:`get_modis` but stays at driver level so point-mode season slices
    do not persist a whole-region composite product.
    """
    if source:
        source_ids = [source] if isinstance(source, str) else list(source)
    elif satellite == "both":
        source_ids = list(_MODIS_SATELLITE_SOURCES.values())
    elif satellite in _MODIS_SATELLITE_SOURCES:
        source_ids = [_MODIS_SATELLITE_SOURCES[satellite]]
    else:
        raise ValueError(
            f"satellite must be 'both', 'terra' or 'aqua', got '{satellite}'"
        )
    parts = []
    tasks = []
    for sid in source_ids:
        driver = _modis_driver_for(var, sid, config)
        dom = _effective_domain(
            config, sid, var, years, bbox, None,
            complete_fn=lambda name, s=sid: _modis_complete(
                config, s, var, years, name
            ),
        )
        parts.append((driver, dom))
        tasks.extend((driver, var, y, dom) for y in years)
    _prefetch_modis(config, tasks)
    stacks = [driver.open_years(var, years, dom) for driver, dom in parts]
    da = stacks[0] if len(stacks) == 1 else xr.concat(
        stacks, dim="time", join="outer", combine_attrs="drop_conflicts"
    )
    return da.sortby("time")


def _season_long_points(
    config, variables, df, lon_col, lat_col, pl_v, hv_v, freq, satellite, source,
    qc_mode="warn", qc_ranges=None,
):
    """Per-point season slice -> long DataFrame (point, lon, lat, time, variable, value).

    ``pl_v``/``hv_v`` are per-row planting/harvest Timestamps (already
    aligned to ``df``); each point keeps only the rows inside its own window,
    so different rows can have different (even cross-year) seasons.
    """
    lons = df[lon_col].to_numpy(dtype=float)
    lats = df[lat_col].to_numpy(dtype=float)
    bbox = points_bbox(lons, lats)
    years = list(range(int(pl_v.dt.year.min()), int(hv_v.dt.year.max()) + 1))
    pl_np = pl_v.dt.normalize().to_numpy()
    hv_np = hv_v.dt.normalize().to_numpy()

    frames = []
    reports: Dict[str, dict] = {}
    prov: Dict[str, dict] = {}
    for var in variables:
        kind, canon = _classify_season_var(var)
        if kind == "rs":
            da = _modis_stack_driverlevel(
                config, canon, years, bbox, satellite, source
            )
            da = subset_bbox(da, bbox, buffer=0.05)
            label = rs_short_name(canon)
            series = _point_series(da, lons, lats).load()  # (time, point)
        else:
            driver, source_id = _driver_for(canon, source, config, years)
            dom = _effective_domain(config, source_id, canon, years, bbox, None)
            _prefetch(config, [(driver, canon, y, dom) for y in years])
            da = driver.open_years(canon, years, dom)
            da = subset_bbox(da, bbox)
            series = _point_series(da, lons, lats).load()  # (time, point)
            series = _qc_points(
                series, canon, source_id, qc_mode, qc_ranges, reports,
                stacklevel=6,
            )
            prov[canon] = provenance.variable_record(canon, source_id)
            if freq == "monthly":
                series = to_monthly(series, canon)
            label = short_name(canon)

        s_times = pd.DatetimeIndex(series["time"].values).normalize().to_numpy()
        vals = series.values  # (time, point)
        for p in range(len(df)):
            in_window = (s_times >= pl_np[p]) & (s_times <= hv_np[p])
            if not in_window.any():
                continue
            times_p = series["time"].values[in_window]
            frames.append(
                pd.DataFrame({
                    "point": df.index[p],
                    lon_col: lons[p],
                    lat_col: lats[p],
                    "time": times_p,
                    "variable": label,
                    "value": vals[in_window, p],
                })
            )
    if not frames:
        raise ValueError(
            "No data fell inside any point's season window; check the "
            "planting/harvest dates against the available years."
        )
    out = pd.concat(frames, ignore_index=True)
    out = out[["point", lon_col, lat_col, "time", "variable", "value"]]
    out.attrs["qc"] = reports
    out.attrs["provenance"] = prov
    return out


def get_season(
    variables: Union[str, Sequence[str]],
    planting_date: Optional[str] = None,
    harvest_date: Optional[str] = None,
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    points=None,
    planting_col: Optional[str] = None,
    harvest_col: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    freq: str = "daily",
    satellite: str = "both",
    source: Union[str, Sequence[str], None] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir: Optional[Path] = None,
    overwrite: bool = False,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
):
    """Climate and/or NDVI already sliced to a growing season.

    The scope-map deliverable so no module fetches whole years and slices
    afterwards. ``variables`` may mix climate names (``PRCP``, ``TMAX``, ...)
    and remote-sensing names (``NDVI``, ``EVI``); each is routed to the right
    source automatically. Seasons that cross the calendar year (Sep -> Feb)
    are handled naturally by the continuous time axis.

    Two modes:

    * **Region** (``country=`` or ``bbox=``): returns
      ``{canonical_variable: {"nc": Path, "tif": Path|None, "data": DataArray}}``
      with each cube sliced to ``[planting_date, harvest_date]`` and written
      as a ``Season_<SHORT>_<plYYYYMMDD>_<hvYYYYMMDD>`` product.
    * **Points** (``points=``): returns a long ``DataFrame`` (``point``,
      lon, lat, ``time``, ``variable``, ``value``) restricted to the season.
      With ``planting_col``/``harvest_col`` each row uses its own dates
      (per-trial seasons); otherwise the scalar ``planting_date``/
      ``harvest_date`` apply to every point.

    ``freq`` (``"daily"``/``"monthly"``) aggregates the climate variables;
    it does not affect the NDVI/EVI composite cadence. This is distinct from
    :func:`get_seasonal`, which fetches SEAS5 seasonal *forecasts*.

    ``qc``/``qc_ranges`` range-check the climate variables as in
    :func:`get_climate` (NDVI/EVI keep the MODIS valid-range mask). Point
    mode puts the reports in ``df.attrs["qc"]``; region mode inherits the
    ``get_climate`` product checks.
    """
    config = config or Config.load()
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    if isinstance(variables, str):
        variables = [v for v in variables.split(",") if v.strip()]
    variables = list(variables)
    if not variables:
        raise ValueError("Provide at least one variable")
    if freq not in ("daily", "monthly"):
        raise ValueError("freq must be 'daily' or 'monthly'")

    # ---- Point mode -------------------------------------------------------
    if points is not None:
        df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
        if planting_col or harvest_col:
            if not (planting_col and harvest_col):
                raise ValueError(
                    "Provide both planting_col and harvest_col, or neither"
                )
            pl_v = pd.to_datetime(df[planting_col], errors="coerce")
            hv_v = pd.to_datetime(df[harvest_col], errors="coerce")
        else:
            pl, hv = _season_dates(planting_date, harvest_date)
            pl_v = pd.Series(pl, index=df.index)
            hv_v = pd.Series(hv, index=df.index)
        bad = (
            pl_v.isna() | hv_v.isna() | (pl_v > hv_v)
            | df[lon_col].isna() | df[lat_col].isna()
        )
        if bad.all():
            raise ValueError(
                "No valid rows (unparseable dates, planting after harvest, "
                "or missing coordinates)"
            )
        if bad.any():
            warnings.warn(
                f"{int(bad.sum())}/{len(df)} rows skipped (unparseable dates, "
                "planting after harvest, or missing coordinates)."
            )
        sub = df[~bad]
        return _season_long_points(
            config, variables, sub, lon_col, lat_col,
            pl_v[~bad], hv_v[~bad], freq, satellite, source,
            qc_mode, qc_ranges,
        )

    # ---- Region mode ------------------------------------------------------
    pl, hv = _season_dates(planting_date, harvest_date)
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc", "tif"):
            raise ValueError(f"Unknown output format '{f}' (use 'nc' and/or 'tif')")
    write_tif = "tif" in formats

    _, _, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)
    years = list(range(pl.year, hv.year + 1))
    tif_labels_freq = "monthly" if freq == "monthly" else "daily"
    region_kwargs = dict(
        country=country, bbox=bbox, admin_level=admin_level,
        admin_name=admin_name, geometry=geometry, out_dir=out_dir,
        config=config,
    )

    results: Dict[str, dict] = {}
    for var in variables:
        kind, canon = _classify_season_var(var)
        short = rs_short_name(canon) if kind == "rs" else short_name(canon)
        if kind == "rs":
            # Same naming rule as get_modis's Composite_* products.
            if source:
                src = "-".join([source] if isinstance(source, str) else source)
            else:
                src = satellite
            src_tag = "" if src == "both" else f"_{src}"
        else:
            src = catalog.source_for(
                canon, _effective_source(canon, source, config, years))
            src_tag = _source_tag(src, catalog.source_for(
                canon, _effective_source(canon, None, config, years)))
            src_tag += _qc_tag(canon, qc_mode, qc_ranges)
        stem = f"Season_{short}_{pl:%Y%m%d}_{hv:%Y%m%d}{src_tag}"
        nc_path = out_root / f"{stem}.nc"
        tif_path = out_root / f"{stem}.tif" if write_tif else None
        stale = not _product_reusable(nc_path, source=src) or (
            kind == "climate"
            and not _qc_current(nc_path, canon, qc_mode, qc_ranges, report=False)
        )
        need_nc = overwrite or stale or not nc_path.exists()
        need_tif = write_tif and (overwrite or stale or not tif_path.exists())

        if not need_nc and not need_tif:
            logger.info("Product cache hit: %s", nc_path)
            da = _open_product_da(nc_path)
        else:
            # Fetch (and cache) the whole-year cubes once via the existing
            # region calls, then slice to the season here.
            if kind == "rs":
                full = get_modis(
                    variables=[canon], years=years, satellite=satellite,
                    source=source, **region_kwargs,
                )[canon]["data"]
            else:
                full = get_climate(
                    variables=[canon], years=years, freq=freq,
                    source=source, qc=qc_mode, qc_ranges=qc_ranges,
                    **region_kwargs,
                )[canon]["data"]
            da = full.sel(time=slice(pl, hv))
            if da.sizes.get("time", 0) == 0:
                raise ValueError(
                    f"No {short} time steps fell inside "
                    f"{pl.date()}..{hv.date()}"
                )
            memory.warn_if_over_budget(
                config.mem_budget_bytes, da.sizes, 4, logger, f"get_season {short}"
            )
            meta = {
                "variable": canon,
                "source": src,
                "region": tag,
                "planting_date": str(pl.date()),
                "harvest_date": str(hv.date()),
                "freq": freq if kind == "climate" else "composite",
                "n_steps": int(da.sizes["time"]),
            }
            if kind == "climate":
                meta["qc"] = qc_mode
                meta["qc_signature"] = _qc.signature(canon, qc_mode, qc_ranges)
            if need_nc:
                nc_path.parent.mkdir(parents=True, exist_ok=True)
                _write_nc_product(da, nc_path, {da.name: nc_encoding(da)})
                write_manifest(nc_path, meta)
            if need_tif:
                _write_tif_product(da, tif_path, labels=time_labels(da, tif_labels_freq))
                write_manifest(tif_path, meta)
            da = _open_product_da(nc_path) if nc_path.exists() else da.load()

        results[canon] = {
            "short": short,
            "kind": kind,
            "nc": nc_path if nc_path.exists() else None,
            "tif": tif_path if (tif_path and tif_path.exists()) else None,
            "data": da,
        }
    return results


# ---------------------------------------------------------------------------
# One trial-point extraction covers a small area, but a national trial set
# can span a whole country; fetching one static window for all of it could
# blow past memory at 30 m. Points are therefore grouped: one window when
# the rounded bbox is small, else per 1x1-degree cell (each cell's window
# is cached and reused by later extractions).
_EXTRACT_ONE_WINDOW_DEG2 = 4.0


def _static_point_cells(lons: np.ndarray, lats: np.ndarray):
    """Group point indices by bbox: one group for a tight cluster, else 1° cells."""
    bbox = round_region_bbox(points_bbox(lons, lats, buffer=0.0), pad=0.0)
    if _bbox_area(bbox) <= _EXTRACT_ONE_WINDOW_DEG2:
        return {tuple(bbox): np.arange(len(lons))}
    cells: Dict[tuple, list] = {}
    for i, (x, y) in enumerate(zip(lons, lats)):
        cell = (float(np.floor(x)), float(np.floor(y)))
        cells.setdefault(
            (cell[0], cell[1], cell[0] + 1.0, cell[1] + 1.0), []
        ).append(i)
    return {box: np.asarray(idx) for box, idx in cells.items()}


# SoilGrids masks urban areas and water bodies (NoData → NaN), so trial
# points in towns land on masked pixels. Decision (Lizeth, 2026-07-04):
# fill those from the nearest unmasked pixel within a bounded search
# radius, and record the donor distance so the fill is traceable.
_M_PER_DEG = 111_320.0


def _neighbour_radius_m(da: xr.DataArray, lat: float) -> float:
    """Distance (m) that reaches all 8 neighbouring pixels of ``da``'s grid.

    The pixel diagonal plus 1 %. The default fill radius (1 km) was set for the
    250 m SoilGrids WCS grid; on the 1 km staged rasters it reached only the 4
    edge neighbours, never the diagonal ones (~1.3 km), so a point at a city edge
    stayed empty even with a valid diagonal neighbour.
    """
    def step(coord):
        v = da[coord].values
        return float(np.abs(np.diff(v)).min()) if v.size > 1 else 0.0

    dy = step("lat") * _M_PER_DEG
    dx = step("lon") * _M_PER_DEG * max(np.cos(np.radians(lat)), 0.01)
    return 1.01 * float(np.hypot(dx, dy))


def _nearest_valid_fill(da: xr.DataArray, lon: float, lat: float, max_m: float):
    """Value(s) of the nearest non-NaN pixel within ``max_m`` meters.

    Returns ``(values, distance_m)`` — values is a per-depth vector when
    the layer has a depth dim — or ``None`` if no valid pixel is in range.
    A pixel only counts as valid when it is finite at *all* depths, so
    every depth column of a filled point comes from the same donor pixel.
    The search radius never drops below the 8 neighbouring pixels
    (:func:`_neighbour_radius_m`), whatever the grid resolution.
    """
    max_m = max(float(max_m), _neighbour_radius_m(da, lat))
    dlat = max_m / _M_PER_DEG
    dlon = max_m / (_M_PER_DEG * max(np.cos(np.radians(lat)), 0.01))
    win = subset_bbox(da, (lon - dlon, lat - dlat, lon + dlon, lat + dlat))
    if win.sizes["lat"] == 0 or win.sizes["lon"] == 0:
        return None
    win = win.transpose(*(d for d in ("depth", "lat", "lon") if d in win.dims))
    win = win.load()
    finite = np.isfinite(win.values)
    valid = finite.all(axis=0) if "depth" in win.dims else finite
    if not valid.any():
        return None
    dy = (win["lat"].values[:, None] - lat) * _M_PER_DEG
    dx = (win["lon"].values[None, :] - lon) * _M_PER_DEG * np.cos(np.radians(lat))
    dist = np.where(valid, np.hypot(dx, dy), np.inf)
    j, i = np.unravel_index(np.argmin(dist), dist.shape)
    if dist[j, i] > max_m:
        return None
    donor = win.isel(lat=j, lon=i).values
    return donor, float(dist[j, i])


_DERIVE_BASE_VARS = {
    "hydraulics": ["SOIL.CLAY", "SOIL.SAND", "SOIL.SOC"],
    "olsen_p": ["SOIL.EXTP"],
}


def extract_static_points(
    points,
    variables: Union[str, Sequence[str]],
    depths: Optional[Sequence[str]] = None,
    source: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    fill_nearest_m: Optional[float] = 1000.0,
    derive: Optional[Union[str, Sequence[str]]] = None,
    calcareous: bool = False,
    qc: str = "warn",
    qc_ranges: Optional[dict] = None,
    config: Optional[Config] = None,
) -> pd.DataFrame:
    """Soil/topography values at point locations (wide format).

    Returns the input data plus one column per static variable —
    ``ELEV``, ``SLOPE``, ... for topography and ``CLAY_0_5cm``,
    ``CLAY_5_15cm``, ... for soil properties (one column per depth).
    This is the static counterpart of :func:`extract_growing_season`:
    the fertilizer module extracts soil and terrain at trial points.

    Points on masked pixels (SoilGrids NoData over urban areas/water) are
    filled from the nearest valid pixel within ``fill_nearest_m`` meters
    (default 1 km, and never less than the 8 neighbouring pixels of the
    source grid — ~1.3 km on the 1 km staged rasters; pass ``None`` or 0 to
    disable). A point whose profile is missing only some depths (the staged
    1 km SoilGrids rasters have such pixels) is filled too, from a donor that
    is complete at every depth. When enabled, each
    variable gets a ``<VAR>_fill_m`` column: 0 where the point's own pixel
    was valid, the donor-pixel distance in meters where it was filled, and
    NaN where no valid pixel was in range (the value stays NaN too).

    ``derive`` adds pedotransfer-derived columns (a name or list of names);
    it pulls in the base variables it needs (fetched if not already asked
    for). Supported:

    * ``"hydraulics"`` — Saxton & Rawls (2006) from CLAY/SAND/SOC: per depth
      ``PWP_<d>``, ``FC_<d>``, ``SAT_<d>`` (cm3/cm3) and ``KS_<d>`` (mm/h).
    * ``"olsen_p"`` — Olsen P (mg/kg) per depth ``OLSENP_<d>`` from Mehlich-3
      ``EXTP`` (``source="isda"``), via ``mehlich3_to_olsen`` (``calcareous``
      selects the calcareous regression).

    ``qc``/``qc_ranges`` range-check the point values as in
    :func:`get_static`; masked pixels are filled like NoData ones (when
    ``fill_nearest_m`` allows). Reports are in ``df.attrs["qc"]``.
    """
    from .writers.soil import saxton_rawls, mehlich3_to_olsen

    config = config or Config.load()
    qc_mode = _qc.resolve_mode(qc)
    _qc.validate_overrides(qc_ranges)
    variables = _as_static_variables(variables)
    derive_kinds = (
        [derive] if isinstance(derive, str)
        else list(derive) if derive else []
    )
    for kind in derive_kinds:
        if kind not in _DERIVE_BASE_VARS:
            raise ValueError(
                f"Unknown derive={kind!r}; supported: "
                f"{sorted(_DERIVE_BASE_VARS)}"
            )
        for base in _DERIVE_BASE_VARS[kind]:
            if base not in variables:
                variables.append(base)
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
    valid = df[lon_col].notna() & df[lat_col].notna()
    if valid.sum() == 0:
        raise ValueError("No rows with valid coordinates")

    sub = df[valid]
    lons = sub[lon_col].to_numpy(dtype=float)
    lats = sub[lat_col].to_numpy(dtype=float)
    cells = _static_point_cells(lons, lats)

    # Resolve (driver, domain) per (variable, cell) and prefetch in parallel.
    plans: Dict[tuple, tuple] = {}
    tasks = []
    for var in variables:
        driver, source_id = _static_driver_for(var, source, config)
        for box in cells:
            dom = _static_domain(config, source_id, var, list(box), None)
            plans[(var, box)] = (driver, dom)
            tasks.append((driver, var, dom))
    _prefetch_static(config, [t for t in dict.fromkeys(tasks)])

    fill_enabled = bool(fill_nearest_m)
    new_cols: Dict[str, np.ndarray] = {}
    reports: Dict[str, dict] = {}
    for var in variables:
        short = static_short_name(var)
        depth_labels = None
        collected: Dict[str, np.ndarray] = {}
        fill_m = np.full(len(sub), np.nan, dtype="float32")
        cell_stats = []
        for box, idx in cells.items():
            driver, dom = plans[(var, box)]
            da = driver.open_static(var, dom)
            da = _subset_depths(da, depths)
            ilon = xr.DataArray(lons[idx], dims="point")
            ilat = xr.DataArray(lats[idx], dims="point")
            vals = da.sel(lon=ilon, lat=ilat, method="nearest").load()
            # Report on the point values; mask the window lazily so a
            # masked point is filled from a valid neighbour, never a bad one.
            vals, stats = _qc.apply(vals, var, qc_mode, qc_ranges)
            cell_stats.append(_qc.compute(stats))
            da, _ = _qc.apply(da, var, qc_mode, qc_ranges)
            if "depth" in vals.dims:
                vals = vals.transpose("depth", "point")
            arr = np.asarray(vals.values, dtype="float32")
            if fill_enabled:
                bad = np.isnan(arr).any(axis=0) if arr.ndim == 2 else np.isnan(arr)
                dist = np.where(bad, np.nan, 0.0).astype("float32")
                for k in np.flatnonzero(bad):
                    hit = _nearest_valid_fill(
                        da, lons[idx][k], lats[idx][k], float(fill_nearest_m)
                    )
                    if hit is not None:
                        donor, d = hit
                        if arr.ndim == 2:
                            arr[:, k] = donor
                        else:
                            arr[k] = donor
                        dist[k] = d
                fill_m[idx] = dist
            if "depth" in vals.dims:
                labels = [str(d) for d in vals["depth"].values]
                if depth_labels is None:
                    depth_labels = labels
                for d, label in enumerate(labels):
                    key = f"{short}_{label.replace('-', '_')}"
                    col = collected.setdefault(
                        key, np.full(len(sub), np.nan, dtype="float32")
                    )
                    col[idx] = arr[d]
            else:
                col = collected.setdefault(
                    short, np.full(len(sub), np.nan, dtype="float32")
                )
                col[idx] = arr
        if fill_enabled:
            collected[f"{short}_fill_m"] = fill_m
        new_cols.update(collected)
        merged = _qc.merge_stats(cell_stats)
        if merged:
            report = _qc.build_report(
                var, driver.source_id, qc_mode, merged, qc_ranges
            )
            reports[var] = report
            _qc.emit_warnings(report, stacklevel=3)

    out = df.copy()
    for name, values in new_cols.items():
        col = pd.Series(np.nan, index=df.index, dtype="float64")
        col.loc[sub.index] = values
        out[name] = col

    def _depth_suffixes(short: str) -> list:
        # depth-tagged columns for a variable, excluding the <short>_fill_m col
        pref = f"{short}_"
        return [
            c[len(pref):] for c in out.columns
            if c.startswith(pref) and c != f"{short}_fill_m"
        ]

    if "hydraulics" in derive_kinds:
        for d in _depth_suffixes("CLAY"):
            if f"SAND_{d}" not in out or f"SOC_{d}" not in out:
                continue
            som = (out[f"SOC_{d}"].to_numpy() / 10.0) * 2.0  # SOC g/kg -> SOM %
            pwp, fc, sat, ks = saxton_rawls(
                out[f"CLAY_{d}"].to_numpy(), out[f"SAND_{d}"].to_numpy(), som
            )
            out[f"PWP_{d}"] = pwp
            out[f"FC_{d}"] = fc
            out[f"SAT_{d}"] = sat
            out[f"KS_{d}"] = ks
    if "olsen_p" in derive_kinds:
        for d in _depth_suffixes("EXTP"):
            out[f"OLSENP_{d}"] = mehlich3_to_olsen(
                out[f"EXTP_{d}"].to_numpy(), calcareous=calcareous
            )
    out.attrs["qc"] = reports
    out.attrs["provenance"] = {
        var: provenance.variable_record(
            var, catalog.static_source_for(var, source))
        for var in variables
    }
    return out


# ---------------------------------------------------------------------------
# Crop-model input assembly (scope map #1): the "last mile" that writes the
# files a crop model reads, so the modules stop re-implementing readGeo_CM.
# The layer already produces the ingredients; these orchestrate season-sliced
# weather (extract) + soil-at-points (extract) + the writers into the engine's
# per-point folder layout.
_CM_WEATHER_VARS = ["TMAX", "TMIN", "SRAD", "PRCP"]
# WOFOST additionally needs relative humidity (-> vapour pressure) and wind.
_WOFOST_WEATHER_VARS = ["TMAX", "TMIN", "SRAD", "PRCP", "RHUM", "WIND"]
_CM_SOIL_VARS = ["CLAY", "SAND", "SILT", "SOC", "NITROGEN", "PH", "CEC", "BDOD"]


def _cm_inputs(
    points, planting_date, harvest_date, planting_col, harvest_col,
    lon_col, lat_col, weather, soil, weather_source, soil_source, config,
    weather_vars=None, need_elev=False, phosphorus=False, coarse=False,
):
    """Resolve the per-point weather (long) and soil (wide) inputs for a writer.

    Fetches them from the layer when not supplied, so a caller can either let
    ``to_dssat``/``to_apsim``/``to_wofost`` source everything or pass
    pre-extracted frames. ``weather_vars`` overrides the weather set fetched
    (WOFOST needs RHUM + WIND on top of the DSSAT/APSIM four). When
    ``need_elev`` is set, elevation at each point is also returned (indexed
    like ``df``) for the writers whose weather header carries it (DSSAT,
    ORYZA); it is best-effort — a fetch failure logs a warning and yields no
    elevation rather than blocking the file generation. ``phosphorus`` also
    extracts Mehlich-3 extractable P (``EXTP``, iSDA) at each point and
    merges the ``EXTP_<depth>`` columns into the soil frame, which is what
    makes the DSSAT writer emit the ``.SOL`` P block (``SLPX`` = Olsen P);
    like elevation, it is only fetched when the soil is being sourced from
    the layer, and a failure warns instead of blocking. ``coarse`` likewise
    adds the coarse-fragment ``CFVO_<depth>`` columns (DSSAT ``SLCF``),
    best-effort, when the soil is sourced from the layer.
    """
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
    sourcing_statics = soil is None  # user is letting us pull from the layer
    if weather is None:
        weather = get_season(
            weather_vars or _CM_WEATHER_VARS, planting_date=planting_date,
            harvest_date=harvest_date, points=df,
            planting_col=planting_col, harvest_col=harvest_col,
            lon_col=lon_col, lat_col=lat_col, source=weather_source, config=config,
        )
    if soil is None:
        soil = extract_static_points(
            df, _CM_SOIL_VARS, lon_col=lon_col, lat_col=lat_col,
            source=soil_source, config=config,
        )
        if phosphorus:
            try:
                # EXTP only exists in iSDA; honour a per-variable override in
                # soil_source but fall back to the default provider when the
                # main soil source (e.g. a bare "soilgrids") lacks it.
                try:
                    p_source = catalog.static_source_for("SOIL.EXTP", soil_source)
                except ValueError:
                    p_source = catalog.static_source_for("SOIL.EXTP", None)
                pcols = extract_static_points(
                    df, ["EXTP"], lon_col=lon_col, lat_col=lat_col,
                    source=p_source, config=config,
                )
                for c in pcols.columns:
                    # only the depth-value columns, not the _fill_m companion
                    if c.startswith("EXTP_") and c != "EXTP_fill_m":
                        soil[c] = pcols[c]
                soil.attrs.setdefault("provenance", {}).update(
                    pcols.attrs.get("provenance") or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Could not extract phosphorus (EXTP) for the .SOL P "
                    "block (%s) — writing soil files without it", exc,
                )
        if coarse:
            try:
                ccols = extract_static_points(
                    df, ["CFVO"], lon_col=lon_col, lat_col=lat_col,
                    source=soil_source, config=config,
                )
                for c in ccols.columns:
                    if c.startswith("CFVO_") and c != "CFVO_fill_m":
                        soil[c] = ccols[c]
                soil.attrs.setdefault("provenance", {}).update(
                    ccols.attrs.get("provenance") or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Could not extract coarse fragments (CFVO) for .SOL SLCF "
                    "(%s) — writing SLCF as -99", exc,
                )
    elif phosphorus and not any(
        str(c).startswith("EXTP_") for c in soil.columns
    ):
        logger.warning(
            "phosphorus=True but the supplied soil frame has no EXTP_<depth> "
            "columns; the .SOL P block will be omitted. Extract them with "
            "extract_static_points(points, ['EXTP'], source='isda')."
        )
    # Elevation enriches the DSSAT/ORYZA weather header. Only fetch it when we
    # are already sourcing point statics from the layer (soil not supplied) —
    # a caller who injected their own soil is in offline/reuse mode and should
    # not trigger a surprise DEM fetch. Best-effort either way.
    elev = None
    if need_elev and sourcing_statics:
        try:
            ecols = extract_static_points(
                df, ["ELEV"], lon_col=lon_col, lat_col=lat_col, config=config,
            )
            elev = ecols["ELEV"]
            soil.attrs.setdefault("provenance", {}).update(
                ecols.attrs.get("provenance") or {})
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch elevation for the weather header (%s) — "
                "writing it as missing", exc,
            )
    return df, lon_col, lat_col, weather, soil, elev


def _point_elev(elev, idx):
    """One point's elevation (float) from the ``_cm_inputs`` elevation series."""
    if elev is None:
        return None
    try:
        val = float(elev.loc[idx])
    except (KeyError, TypeError, ValueError):
        return None
    return None if pd.isna(val) else val


def _point_weather_wide(weather_long: pd.DataFrame, point_id) -> pd.DataFrame:
    """One point's long weather rows -> a wide daily DATE/TMAX/TMIN/SRAD/PRCP frame."""
    grp = weather_long[weather_long["point"] == point_id]
    if grp.empty:
        return grp
    # dropna=False: pivot_table silently DROPS a column whose values are all
    # NaN. That happens per variable when the point's nearest cell is masked
    # on one source's coarse grid but not another's (e.g. AgERA5/SEAS5 TMAX
    # NaN, CHIRPS PRCP fine at a polygon edge) — the variable must survive as
    # a NaN column so the writer can reject the point instead of crashing on
    # a "missing" column.
    wide = grp.pivot_table(
        index="time", columns="variable", values="value", dropna=False
    )
    wide = wide.reset_index().rename(columns={"time": "DATE"})
    wide.columns.name = None
    return wide


def _write_cm_qc_report(out_dir: Path, records: List[dict]) -> Optional[Path]:
    """Write ``<out_dir>/qc_report.json`` for a crop-model run and warn once.

    One record per written point: the weather checks (gap-filled days,
    swapped TMIN/TMAX, SRAD above Ra), the soil texture normalization and the
    post-write validation of every file.
    """
    import json

    from .writers.validate import summarize

    if not records:
        return None
    summary = summarize(records)
    path = Path(out_dir) / "qc_report.json"
    with atomic_write(path) as tmp:
        tmp.write_text(json.dumps(
            {"summary": summary, "points": records}, indent=2, default=str
        ))
    if summary["files_with_problems"]:
        warnings.warn(
            f"{summary['files_with_problems']} written file(s) failed "
            f"post-write validation — see {path}",
            _qc.QCWarning, stacklevel=3,
        )
    return path


def _cm_variables(weather: pd.DataFrame, soil: pd.DataFrame) -> Dict[str, dict]:
    """Per-variable provenance of a crop-model run's weather and soil frames.

    Frames produced by the layer carry ``attrs["provenance"]``; a frame the
    caller built some other way is recorded as ``user-supplied``.
    """
    out: Dict[str, dict] = {}
    wprov = (weather.attrs.get("provenance") or {}) if weather is not None else {}
    if wprov:
        out.update(wprov)
    elif weather is not None and "variable" in weather:
        for v in sorted(weather["variable"].dropna().unique()):
            try:
                out[canonical_name(str(v))] = {"source": "user-supplied"}
            except (KeyError, ValueError):
                out[f"AGRO.{v}"] = {"source": "user-supplied"}
    sprov = (soil.attrs.get("provenance") or {}) if soil is not None else {}
    if sprov:
        out.update(sprov)
    elif soil is not None:
        out["SOIL.*"] = {"source": "user-supplied"}
    for frame in (weather, soil):
        for var, rep in ((frame.attrs.get("qc") or {}) if frame is not None
                         else {}).items():
            if var in out and rep.get("mode"):
                out[var] = {**out[var], "qc": rep["mode"],
                            "qc_signature": rep.get("signature")}
    return out


def _cm_finish(
    function: str, out_dir: Path, written: List[dict], df: pd.DataFrame,
    lon_col: str, lat_col: str, variables: Dict[str, dict],
    parameters: dict, transforms: Sequence[str],
) -> None:
    """Write the run's ``qc_report.json``, ``METHODS.md`` and ``manifest.json``.

    The manifest is deterministic (see :mod:`agwise_data.provenance`): it
    lists every written file with its SHA256, the sources with citations,
    the parameters and the processing steps.
    """
    from .writers.validate import summarize

    records = [w["qc"] for w in written]
    qc_path = _write_cm_qc_report(out_dir, records)
    if not written:
        return
    manifest = provenance.build_run_manifest(
        function, out_dir, written, variables,
        parameters={k: v for k, v in parameters.items() if v is not None},
        points=provenance.points_digest(df, lon_col, lat_col),
        transforms=transforms,
        qc_summary={**summarize(records), "report": "qc_report.json"},
        extra_files=[qc_path] if qc_path else [],
    )
    provenance.write_run(out_dir, manifest)


def _cm_parameters(**params) -> dict:
    """JSON-able run parameters: frames become a marker, paths strings."""
    out = {}
    for k, v in params.items():
        if isinstance(v, pd.DataFrame):
            v = "<DataFrame supplied>"
        elif isinstance(v, Path):
            v = str(v)
        out[k] = v
    return out


def _cm_transforms(weather: pd.DataFrame, soil: pd.DataFrame,
                   extra: Sequence[str] = ()) -> List[str]:
    """The :data:`provenance.TRANSFORMS` keys a crop-model run applied.

    Steps of the extraction are only claimed for frames the layer produced
    (they carry ``attrs["provenance"]``); range QC only when it ran.
    """
    steps = []
    if weather.attrs.get("provenance") or soil.attrs.get("provenance"):
        steps.append("point_nearest")
    if soil.attrs.get("provenance"):
        steps.append("soil_fill")
    if weather.attrs.get("qc") or soil.attrs.get("qc"):
        steps.append("qc_ranges")
    steps += list(extra)
    steps += ["weather_checks", "gapfill", "texture_normalize", "saxton_rawls"]
    return steps


def methods_text(path) -> str:
    """Methods paragraph for a run or product, ready for a report or paper.

    ``path`` is a crop-model ``out_dir`` (or its ``manifest.json``), or a
    cached product (``.nc``/``.tif``) whose ``.meta.json`` sidecar is read.
    Returns the text: the agwise-data version, which variables came from
    which dataset and version, the processing steps, and the full
    references (dataset citations from the catalog plus the method papers).
    The crop-model writers already save it as ``<out_dir>/METHODS.md``.
    """
    return provenance.methods_text(path)


def to_dssat(
    points,
    planting_date: Optional[str] = None,
    harvest_date: Optional[str] = None,
    out_dir=None,
    planting_col: Optional[str] = None,
    harvest_col: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    id_col: Optional[str] = None,
    station_col: Optional[str] = None,
    country: str = "-99",
    weather: Optional[pd.DataFrame] = None,
    soil: Optional[pd.DataFrame] = None,
    weather_source: Optional[str] = None,
    soil_source: Optional[str] = None,
    phosphorus: bool = False,
    calcareous: bool = False,
    config: Optional[Config] = None,
) -> list:
    """Write DSSAT weather + soil files for every point (retires readGeo_CM).

    For each row of ``points`` (a CSV/DataFrame with lon/lat), writes
    ``<out_dir>/EXTE<n>/WHTE<n>.WTH`` and ``<out_dir>/EXTE<n>/SOIL.SOL``.
    Weather is the season slice ``[planting_date, harvest_date]`` (or per-row
    ``planting_col``/``harvest_col``); soil is SoilGrids at the point plus the
    Saxton-Rawls hydraulics. Pass ``weather``/``soil`` to reuse frames you have
    already extracted instead of re-fetching. Returns a list of
    ``{"point", "dir", "wth", "sol", "qc"}`` for the files written; the
    per-point QC records (weather checks, texture normalization, post-write
    validation) also go to ``<out_dir>/qc_report.json``.

    ``phosphorus=True`` also extracts Mehlich-3 extractable P (iSDA ``EXTP``)
    at each point and writes the DSSAT P block (``SLPX`` = Olsen P) into the
    ``.SOL`` — needed to simulate P-fertilizer response in DSSAT;
    ``calcareous`` picks the calcareous Mehlich-3->Olsen regression. The
    block is also written whenever a supplied ``soil`` frame already carries
    ``EXTP_<depth>`` columns (e.g. from ``extract_static_points(...,
    ["EXTP"], source="isda")``). Otherwise the P block is omitted.
    """
    from .writers import dssat as dssat_w
    from .writers import soil as soil_w
    from .writers._common import station_code

    config = config or Config.load()
    out_dir = Path(out_dir) if out_dir else Path.cwd() / "DSSAT"
    params = _cm_parameters(
        planting_date=planting_date, harvest_date=harvest_date,
        planting_col=planting_col, harvest_col=harvest_col,
        weather_source=weather_source, soil_source=soil_source,
        weather=weather, soil=soil, phosphorus=phosphorus,
        calcareous=calcareous, country=country,
    )
    df, lon_col, lat_col, weather, soil, elev = _cm_inputs(
        points, planting_date, harvest_date, planting_col, harvest_col,
        lon_col, lat_col, weather, soil, weather_source, soil_source, config,
        need_elev=True, phosphorus=phosphorus, coarse=True,
    )
    variables = _cm_variables(weather, soil)
    run = weather.attrs.get("agwise_run") or {}
    decl_wth = provenance.declaration(variables, ("AGRO", "TOPO"))
    decl_sol = provenance.declaration(variables, ("SOIL",))

    written = []
    for n, (idx, prow) in enumerate(
        progress.track(df.iterrows(), total=len(df), desc="Writing crop-model files"),
        start=1,
    ):
        wide = _point_weather_wide(weather, idx)
        if wide.empty:
            logger.warning("Point %s has no weather in season; skipped", idx)
            continue
        name = str(prow[station_col]) if station_col else (
            str(prow[id_col]) if id_col else f"P{n:04d}"
        )
        insi = station_code(name)
        d = out_dir / f"EXTE{n:04d}"
        record = {"point": idx, "dir": str(d)}
        try:
            wth = dssat_w.write_wth(
                wide, lat=float(prow[lat_col]), lon=float(prow[lon_col]),
                path=d / f"WHTE{n:04d}.WTH", station=name,
                elev=_point_elev(elev, idx), report=record,
                declaration=decl_wth,
            )
        except ValueError as exc:
            logger.warning("Point %s: %s; skipped", idx, exc)
            continue
        srow = soil.loc[idx]
        if phosphorus and not any(
            str(k).startswith("EXTP_") and k != "EXTP_fill_m" and pd.notna(srow[k])
            for k in srow.index
        ):
            logger.warning(
                "Point %s: no extractable-P (EXTP) value at this location — "
                "its SOIL.SOL is written without the P (SLPX) block", idx,
            )
        sol = soil_w.write_sol(
            srow, lat=float(prow[lat_col]), lon=float(prow[lon_col]),
            path=d / "SOIL.SOL", pedon=f"{insi}{n:05d}", site=name, country=country,
            calcareous=calcareous, report=record, declaration=decl_sol,
        )
        written.append({"point": idx, "dir": d, "wth": wth, "sol": sol,
                        "qc": record, "station": name,
                        "elev": _point_elev(elev, idx), "wth_declaration": decl_wth})
    _cm_finish(
        run.get("function", "to_dssat"), out_dir, written, df, lon_col,
        lat_col, variables, {**params, **run.get("parameters", {})},
        _cm_transforms(
            weather, soil,
            (["olsen_p"] if phosphorus else []) + run.get("transforms", []),
        ),
    )
    return written


def to_apsim(
    points,
    planting_date: Optional[str] = None,
    harvest_date: Optional[str] = None,
    out_dir=None,
    planting_col: Optional[str] = None,
    harvest_col: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    id_col: Optional[str] = None,
    station_col: Optional[str] = None,
    weather: Optional[pd.DataFrame] = None,
    soil: Optional[pd.DataFrame] = None,
    weather_source: Optional[str] = None,
    soil_source: Optional[str] = None,
    config: Optional[Config] = None,
) -> list:
    """Write APSIM weather (.met) + soil-layer table for every point.

    For each row of ``points`` writes ``<out_dir>/EXTE<n>/wth_loc_<n>.met`` and
    ``<out_dir>/EXTE<n>/soil_<n>.csv`` (the per-layer LL15/DUL/SAT/AirDry/KS/
    BD/Carbon/clay/silt/N/PH/CEC table, with Salb/CN2Bare in a header comment)
    — the values ``01_readGeo_CM_zone_APSIM.R`` injects into its apsimx soil
    template. Same weather/soil sourcing and reuse options as :func:`to_dssat`.
    Returns a list of ``{"point", "dir", "met", "soil"}``.
    """
    from .writers import apsim as apsim_w
    from .writers import soil as soil_w

    config = config or Config.load()
    out_dir = Path(out_dir) if out_dir else Path.cwd() / "APSIM"
    params = _cm_parameters(
        planting_date=planting_date, harvest_date=harvest_date,
        planting_col=planting_col, harvest_col=harvest_col,
        weather_source=weather_source, soil_source=soil_source,
        weather=weather, soil=soil,
    )
    df, lon_col, lat_col, weather, soil, _elev = _cm_inputs(
        points, planting_date, harvest_date, planting_col, harvest_col,
        lon_col, lat_col, weather, soil, weather_source, soil_source, config,
    )
    variables = _cm_variables(weather, soil)
    decl_met = provenance.declaration(variables, ("AGRO",))

    written = []
    for n, (idx, prow) in enumerate(
        progress.track(df.iterrows(), total=len(df), desc="Writing crop-model files"),
        start=1,
    ):
        wide = _point_weather_wide(weather, idx)
        if wide.empty:
            logger.warning("Point %s has no weather in season; skipped", idx)
            continue
        name = str(prow[station_col]) if station_col else (
            str(prow[id_col]) if id_col else f"P{n:04d}"
        )
        d = out_dir / f"EXTE{n:04d}"
        record = {"point": idx, "dir": str(d)}
        try:
            met = apsim_w.write_met(
                wide, lat=float(prow[lat_col]), lon=float(prow[lon_col]),
                path=d / f"wth_loc_{n}.met", site=name, report=record,
                declaration=decl_met,
            )
        except ValueError as exc:
            logger.warning("Point %s: %s; skipped", idx, exc)
            continue
        table = soil_w.apsim_soil_table(soil.loc[idx])
        soil_csv = d / f"soil_{n}.csv"
        soil_csv.parent.mkdir(parents=True, exist_ok=True)
        with open(soil_csv, "w") as fh:
            fh.write(
                f"# Salb={table.attrs['Salb']} CN2Bare={table.attrs['CN2Bare']} "
                f"texture={table.attrs['texture']}\n"
            )
            table.to_csv(fh, index=False)
        record["texture"] = soil_w.build_profile(soil.loc[idx])["texture_qc"]
        written.append({"point": idx, "dir": d, "met": met, "soil": soil_csv,
                        "qc": record})
    _cm_finish(
        "to_apsim", out_dir, written, df, lon_col, lat_col, variables, params,
        _cm_transforms(weather, soil),
    )
    return written


def to_wofost(
    points,
    planting_date: Optional[str] = None,
    harvest_date: Optional[str] = None,
    out_dir=None,
    planting_col: Optional[str] = None,
    harvest_col: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    id_col: Optional[str] = None,
    station_col: Optional[str] = None,
    weather: Optional[pd.DataFrame] = None,
    soil: Optional[pd.DataFrame] = None,
    weather_source: Optional[str] = None,
    soil_source: Optional[str] = None,
    config: Optional[Config] = None,
) -> list:
    """Write WOFOST weather + soil-parameter CSVs for every point.

    For each row of ``points`` writes ``<out_dir>/EXTE<n>/weather_<n>.csv`` (the
    WOFOST columns ``date, srad, tmin, tmax, vapr, wind, prec`` with SRAD in
    kJ m-2 day-1 and ``vapr`` the actual vapour pressure in kPa) and
    ``<out_dir>/EXTE<n>/soil_<n>.csv`` (SMW/SMFCF/SM0/K0 from the Saxton-Rawls
    hydraulics averaged over the top metre, plus the WOFOST soil defaults). WOFOST
    reads its weather/soil as R lists, so these tidy CSVs are the deliverable —
    they retire ``WOFOST/grid/5a_prepare_list_weather.r`` + ``5c_prepare_list_soil.r``.
    Weather is sourced with RHUM + WIND on top of the crop-model four. Same
    per-row/scalar season and reuse options as :func:`to_dssat`. Returns a list
    of ``{"point", "dir", "weather", "soil"}``.
    """
    from .writers import soil as soil_w
    from .writers import wofost as wofost_w

    config = config or Config.load()
    out_dir = Path(out_dir) if out_dir else Path.cwd() / "WOFOST"
    params = _cm_parameters(
        planting_date=planting_date, harvest_date=harvest_date,
        planting_col=planting_col, harvest_col=harvest_col,
        weather_source=weather_source, soil_source=soil_source,
        weather=weather, soil=soil,
    )
    df, lon_col, lat_col, weather, soil, _elev = _cm_inputs(
        points, planting_date, harvest_date, planting_col, harvest_col,
        lon_col, lat_col, weather, soil, weather_source, soil_source, config,
        weather_vars=_WOFOST_WEATHER_VARS,
    )

    written = []
    for n, (idx, prow) in enumerate(
        progress.track(df.iterrows(), total=len(df), desc="Writing crop-model files"),
        start=1,
    ):
        wide = _point_weather_wide(weather, idx)
        if wide.empty:
            logger.warning("Point %s has no weather in season; skipped", idx)
            continue
        d = out_dir / f"EXTE{n:04d}"
        record = {"point": idx, "dir": str(d)}
        try:
            wth = wofost_w.write_weather(
                wide, path=d / f"weather_{n}.csv", lat=float(prow[lat_col]),
                report=record,
            )
        except ValueError as exc:
            logger.warning("Point %s: %s; skipped", idx, exc)
            continue
        sol = wofost_w.write_soil(soil.loc[idx], path=d / f"soil_{n}.csv")
        record["texture"] = soil_w.build_profile(soil.loc[idx])["texture_qc"]
        written.append({"point": idx, "dir": d, "weather": wth, "soil": sol,
                        "qc": record})
    _cm_finish(
        "to_wofost", out_dir, written, df, lon_col, lat_col,
        _cm_variables(weather, soil), params,
        _cm_transforms(weather, soil, ["wind_2m", "vapour_pressure"]),
    )
    return written


def to_oryza(
    points,
    planting_date: Optional[str] = None,
    harvest_date: Optional[str] = None,
    out_dir=None,
    planting_col: Optional[str] = None,
    harvest_col: Optional[str] = None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    id_col: Optional[str] = None,
    station_col: Optional[str] = None,
    weather: Optional[pd.DataFrame] = None,
    soil: Optional[pd.DataFrame] = None,
    weather_source: Optional[str] = None,
    soil_source: Optional[str] = None,
    config: Optional[Config] = None,
) -> list:
    """Write ORYZA v3 weather + PADDY soil files for every point.

    For each row of ``points`` writes, under ``<out_dir>/EXTE<n>/``, the CABO
    weather files ``<code><n>.<yyy>`` (one per calendar year the season spans —
    columns ``station, year, day, srad[kJ], tmin, tmax, vapr[kPa], wind, rain``)
    and the 8-layer PADDY ``soil_<n>.sol`` (SoilGrids remapped to ORYZA's fixed
    layers with the Saxton-Rawls hydraulics). Retires ``Oryza/OryzaDataFiles.R``.
    Sources relative humidity + wind on top of the crop-model four. Same per-row/
    scalar season and reuse options as :func:`to_dssat`. Returns a list of
    ``{"point", "dir", "weather": [paths], "soil"}``.
    """
    from .writers import oryza as oryza_w
    from .writers import soil as soil_w
    from .writers._common import station_code

    config = config or Config.load()
    out_dir = Path(out_dir) if out_dir else Path.cwd() / "ORYZA"
    params = _cm_parameters(
        planting_date=planting_date, harvest_date=harvest_date,
        planting_col=planting_col, harvest_col=harvest_col,
        weather_source=weather_source, soil_source=soil_source,
        weather=weather, soil=soil,
    )
    df, lon_col, lat_col, weather, soil, elev = _cm_inputs(
        points, planting_date, harvest_date, planting_col, harvest_col,
        lon_col, lat_col, weather, soil, weather_source, soil_source, config,
        weather_vars=_WOFOST_WEATHER_VARS, need_elev=True,
    )
    variables = _cm_variables(weather, soil)
    decl_wth = provenance.declaration(variables, ("AGRO", "TOPO"), prefix="*")
    decl_sol = provenance.declaration(variables, ("SOIL",), prefix="*")

    written = []
    for n, (idx, prow) in enumerate(
        progress.track(df.iterrows(), total=len(df), desc="Writing crop-model files"),
        start=1,
    ):
        wide = _point_weather_wide(weather, idx)
        if wide.empty:
            logger.warning("Point %s has no weather in season; skipped", idx)
            continue
        name = str(prow[station_col]) if station_col else (
            str(prow[id_col]) if id_col else f"P{n:04d}"
        )
        d = out_dir / f"EXTE{n:04d}"
        record = {"point": idx, "dir": str(d)}
        try:
            wth = oryza_w.write_weather(
                wide, lat=float(prow[lat_col]), lon=float(prow[lon_col]),
                out_dir=d, id_name=name, stn=n,
                elev=_point_elev(elev, idx) or 0.0, report=record,
                declaration=decl_wth,
            )
        except ValueError as exc:
            logger.warning("Point %s: %s; skipped", idx, exc)
            continue
        sol = oryza_w.write_soil(
            soil.loc[idx], path=d / f"soil_{n}.sol", id_name=station_code(name),
            declaration=decl_sol,
        )
        record["texture"] = soil_w.build_profile(soil.loc[idx])["texture_qc"]
        written.append({"point": idx, "dir": d, "weather": wth, "soil": sol,
                        "qc": record})
    _cm_finish(
        "to_oryza", out_dir, written, df, lon_col, lat_col, variables, params,
        _cm_transforms(weather, soil, ["wind_2m", "vapour_pressure"]),
    )
    return written


# ---------------------------------------------------------------------------
# Seasonal-forecast bias correction (scope-map #3): QDM the raw SEAS5 forecast
# against the hindcast-vs-observation bias, producing analysis-ready fields.
# Both input halves already exist (get_seasonal + get_climate); this adds the
# correction. The QDM maths live in forecast.py.
def bias_correct(
    variables: Union[str, Sequence[str]],
    init_month: int,
    forecast_year: int,
    calib_years: Sequence[int],
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    window_days: Optional[int] = None,
    obs_window: str = "calendar",
    wet_threshold=None,
    wet_threshold_admin_level: int = 1,
    wet_threshold_country: Optional[str] = None,
    obs: Optional[dict] = None,
    hind: Optional[dict] = None,
    fcst: Optional[dict] = None,
    source: Optional[str] = None,
    out_format: Union[str, Sequence[str]] = "nc",
    out_dir=None,
    overwrite: bool = False,
    config: Optional[Config] = None,
) -> Dict[str, dict]:
    """Bias-correct a SEAS5 seasonal forecast (QDM) — scope-map #3.

    Learns the model bias from the **hindcast vs observations** over
    ``calib_years`` and applies Quantile Delta Mapping to the ``forecast_year``
    forecast (init month ``init_month``), per variable (additive for
    temperatures, multiplicative for PRCP/SRAD). Returns
    ``{canonical_variable: {"short", "kind", "nc", "data"}}`` with the
    corrected cube ``(member, time, lat, lon)`` on the observation grid, written
    as ``Seasonal_<SHORT>_i<MM>_<fy>_BC``.

    Fetches the three inputs itself (``get_climate`` for obs, ``get_seasonal``
    for hindcast + forecast) unless ``obs``/``hind``/``fcst`` dicts (keyed by
    canonical variable) are supplied — the latter is how it is tested offline.
    ``window_days`` restricts QDM calibration to +/- that many days-of-year of
    each step (``None`` pools the whole season). ``obs_window="season"``
    calibrates on observations from the hindcast's own days only (the default
    ``"calendar"`` uses whole calendar years); its product is written as
    ``..._BC_season`` so it never replaces a default product.
    ``wet_threshold`` (PRCP only) is a two-column zone/threshold table (see
    :mod:`agwise_data.wet_threshold`): rain below each zone's threshold is set
    to 0 in hindcast and forecast before QDM, to restore dry spells. Zones are
    ADM``wet_threshold_admin_level`` units of ``wet_threshold_country``
    (default ``country``); the product gets a ``_wt<hash>`` suffix.
    """
    from . import wet_threshold as _wt
    from . import forecast as _fc

    config = config or Config.load()
    variables = _as_variables(variables)
    calib_years = _as_years(calib_years)
    if obs_window not in ("calendar", "season"):
        raise ValueError("obs_window must be 'calendar' or 'season'")
    wt_table = _wt.parse_wet_threshold(wet_threshold)
    wt_json, wt_hash = _wt.wet_threshold_json(wt_table), _wt.wet_threshold_hash(wt_table)
    # A season crossing the year end needs the year after the last calib year
    obs_years = calib_years + [calib_years[-1] + 1] if obs_window == "season" else calib_years
    formats = [out_format] if isinstance(out_format, str) else list(out_format)
    for f in formats:
        if f not in ("nc",):
            raise ValueError("bias_correct writes NetCDF only (ensemble cube)")

    _, _, tag = _resolve_region(
        config, country, bbox, admin_level, admin_name, geometry
    )
    out_root = Path(out_dir) if out_dir else config.products_dir(tag)
    region = dict(country=country, bbox=bbox, admin_level=admin_level,
                  admin_name=admin_name, geometry=geometry, config=config)

    results: Dict[str, dict] = {}
    for var in variables:
        short = short_name(var)
        if short not in _fc.DEFAULT_KIND:
            raise ValueError(
                f"No bias-correction transform defined for {var} "
                f"(known: {sorted(_fc.DEFAULT_KIND)})"
            )
        kind = _fc.DEFAULT_KIND[short]
        stem = f"Seasonal_{short}_i{init_month:02d}_{forecast_year}_BC"
        if obs_window == "season":
            stem += "_season"
        var_wt = wt_json if short == "PRCP" else None
        if var_wt is not None:
            stem += f"_wt{wt_hash}"
        nc_path = out_root / f"{stem}.nc"

        # Reuse an existing BC product instead of re-fetching + re-running QDM
        # — but only when the caller didn't supply this variable's inputs (a
        # supplied cube may differ from what the product was built from) and
        # the manifest records the same correction parameters (the file stem
        # doesn't encode calib_years/window_days).
        supplied = any((d or {}).get(var) is not None for d in (obs, hind, fcst))
        if (not overwrite and not supplied and nc_path.exists()
                and _bc_product_reusable(nc_path, kind, calib_years, window_days,
                                         obs_window, var_wt)):
            logger.info("Product cache hit: %s", nc_path)
            results[var] = {"short": short, "kind": kind, "nc": nc_path,
                            "data": _open_product_da(nc_path)}
            continue

        obs_da = (obs or {}).get(var)
        if obs_da is None:
            obs_da = get_climate(var, obs_years, freq="daily", source=source,
                                 **region)[var]["data"]
        hind_da = (hind or {}).get(var)
        if hind_da is None:
            hind_da = get_seasonal(var, init_month, calib_years,
                                   ensemble="members", source=source,
                                   **region)[var]["data"]
        fcst_da = (fcst or {}).get(var)
        if fcst_da is None:
            fcst_da = get_seasonal(var, init_month, forecast_year,
                                   ensemble="members", source=source,
                                   **region)[var]["data"]

        field = None
        if var_wt is not None:
            field = _wt.threshold_field(
                wt_table, obs_da, country=wet_threshold_country or country,
                admin_level=wet_threshold_admin_level, config=config)
        corrected = _fc.bias_correct_cube(obs_da, hind_da, fcst_da, kind,
                                          window_days, obs_window,
                                          wet_threshold=field).load()
        corrected.name = corrected.name or short
        # A fetched-inputs recompute also refreshes a stale product (one whose
        # manifest no longer matches); supplied-inputs runs keep the old
        # behaviour of never clobbering an existing file without overwrite=.
        if overwrite or not nc_path.exists() or not supplied:
            from .drivers.seasonal import seasonal_nc_encoding

            _write_nc_product(
                corrected, nc_path,
                {corrected.name: seasonal_nc_encoding(corrected)},
            )
            write_manifest(nc_path, {
                "variable": var, "region": tag, "method": f"qdm-{kind}",
                "init_month": init_month, "forecast_year": forecast_year,
                "calib_years": [calib_years[0], calib_years[-1]],
                "window_days": window_days,
                "obs_window": obs_window,
                "wet_threshold": var_wt,
                "wet_threshold_admin_level": wet_threshold_admin_level if var_wt else None,
                "time_label": "window_start",
            })
            # Hand back the product reopened lazily and drop the dense cube:
            # holding all requested variables' corrected country-scale cubes
            # in this dict at once is what used to OOM the container.
            corrected = _open_product_da(nc_path)
        results[var] = {
            "short": short, "kind": kind,
            "nc": nc_path if nc_path.exists() else None, "data": corrected,
        }
    return results


def _bc_product_reusable(nc_path, kind, calib_years, window_days,
                         obs_window="calendar", wet_threshold=None) -> bool:
    """Whether an existing ``*_BC`` product was built with these parameters.

    Reads the provenance sidecar (``<file>.meta.json``); a missing/unreadable
    manifest or one recording a different method, calibration span or QDM
    window means the product must be recomputed, not reused. A manifest
    without ``time_label`` predates v0.31 — built from forecasts whose daily
    labels ran one day late — so it is recomputed too (locally, from the
    migrated seasonal cache).
    """
    import json

    from .cache import manifest_path

    try:
        meta = json.loads(manifest_path(Path(nc_path)).read_text())
    except (OSError, ValueError):
        return False
    return (
        meta.get("method") == f"qdm-{kind}"
        and meta.get("calib_years") == [calib_years[0], calib_years[-1]]
        and meta.get("window_days") == window_days
        and meta.get("obs_window", "calendar") == obs_window
        and meta.get("wet_threshold") == wet_threshold
        and meta.get("time_label") == "window_start"
    )


_FORECAST_WEATHER_VARS = ["PRCP", "TMAX", "TMIN", "SRAD"]


def forecast_to_dssat(
    points,
    init_month: int,
    forecast_year: int,
    calib_years: Sequence[int],
    out_dir=None,
    ensemble: str = "mean",
    window_days: Optional[int] = None,
    obs_window: str = "calendar",
    wet_threshold=None,
    wet_threshold_admin_level: int = 1,
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    id_col: Optional[str] = None,
    station_col: Optional[str] = None,
    country_name: str = "-99",
    corrected: Optional[dict] = None,
    soil: Optional[pd.DataFrame] = None,
    soil_source: Optional[str] = None,
    weather_source: Optional[str] = None,
    phosphorus: bool = False,
    calcareous: bool = False,
    config: Optional[Config] = None,
) -> list:
    """Bias-corrected seasonal forecast -> DSSAT weather+soil files (#3b).

    Chains :func:`bias_correct` (QDM the PRCP/TMAX/TMIN/SRAD forecast) into the
    :func:`to_dssat` writer: samples the corrected cube at each point, reduces
    the ensemble (``"mean"``/``"median"``, as the reference's single-series
    output does), and writes ``EXTE<n>/WHTE<n>.WTH`` + ``SOIL.SOL``. The
    weather is the forecast season; soil comes from ``extract_static_points``
    (or a provided ``soil`` frame). Pass ``corrected`` (the
    :func:`bias_correct` result) to skip the QDM step — the offline-test path.
    The forecast region can be given explicitly (``country``/``bbox``/
    ``admin_*``/``geometry``); if none is given it is inferred from the points
    (like :func:`to_dssat`). ``phosphorus``/``calcareous`` behave exactly as
    in :func:`to_dssat` (iSDA extractable P -> the ``.SOL`` ``SLPX`` block).
    ``ensemble="members"`` writes the ensemble-mean files as above plus one
    weather file per member at ``members/m<NN>/EXTE<n>/WHTE<n>.WTH`` (same
    site numbering, soil and elevation as the mean files).
    ``wet_threshold``/``wet_threshold_admin_level`` go to :func:`bias_correct`;
    the zones' country is ``country``, else ``country_name`` (ISO3).
    Returns the :func:`to_dssat` manifest.
    """
    config = config or Config.load()
    if ensemble not in ("mean", "median", "members"):
        raise ValueError("ensemble must be 'mean', 'median' or 'members'")
    corrected_given = corrected is not None
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
    lons = df[lon_col].to_numpy(dtype=float)
    lats = df[lat_col].to_numpy(dtype=float)

    if corrected is None:
        # Infer the region from the points when none is given — matching
        # to_dssat/to_apsim/to_wofost/to_oryza. points_bbox adds a ~0.5 deg
        # buffer, which also keeps the coarse SEAS5 AOI above one grid cell.
        if bbox is None and country is None and admin_name is None and geometry is None:
            bbox = list(points_bbox(lons, lats))
        corrected = bias_correct(
            _FORECAST_WEATHER_VARS, init_month, forecast_year, calib_years,
            country=country, bbox=bbox, admin_level=admin_level,
            admin_name=admin_name, geometry=geometry, window_days=window_days,
            obs_window=obs_window, wet_threshold=wet_threshold,
            wet_threshold_admin_level=wet_threshold_admin_level,
            wet_threshold_country=country or (country_name if country_name not in (None, "-99") else None),
            source=weather_source, config=config,
        )

    frames = []
    member_cubes = {}
    prov: Dict[str, dict] = {}
    for var, info in corrected.items():
        cube = info["data"] if isinstance(info, dict) else info
        try:
            sid = _seasonal_driver_for(var, weather_source, config)[1]
            prov[canonical_name(var)] = provenance.variable_record(var, sid)
        except (KeyError, ValueError):
            pass
        short = cube.name or short_name(var)
        if "member" in cube.dims:
            if ensemble == "members":
                member_cubes[short] = cube
            cube = cube.median("member") if ensemble == "median" else cube.mean("member")
        series = _point_series(cube, lons, lats).load()  # (time, point)
        long = series.to_pandas()
        long.columns = df.index
        long = long.reset_index().melt(
            id_vars="time", var_name="point", value_name="value"
        )
        long["variable"] = short
        frames.append(long)
    weather = pd.concat(frames, ignore_index=True)
    weather.attrs["provenance"] = prov
    weather.attrs["agwise_run"] = {
        "function": "forecast_to_dssat",
        "parameters": _cm_parameters(
            init_month=init_month, forecast_year=forecast_year,
            calib_years=[int(y) for y in calib_years], ensemble=ensemble,
            window_days=window_days, obs_window=obs_window,
            wet_threshold=_wet_threshold_json(wet_threshold),
            corrected="<supplied>" if corrected_given else None,
        ),
        "transforms": ["bias_correction"],
    }

    written = to_dssat(
        df, out_dir=out_dir, weather=weather, soil=soil, soil_source=soil_source,
        lon_col=lon_col, lat_col=lat_col, id_col=id_col, station_col=station_col,
        country=country_name, phosphorus=phosphorus, calcareous=calcareous,
        config=config,
    )
    if ensemble == "members":
        if not member_cubes:
            raise ValueError("ensemble='members' needs corrected cubes with a member dim")
        _write_member_wth(written, member_cubes, df, lons, lats, lat_col, lon_col)
    return written


def _wet_threshold_json(value):
    from . import wet_threshold as _wt

    return _wt.wet_threshold_json(_wt.parse_wet_threshold(value))


def _write_member_wth(written, member_cubes, df, lons, lats, lat_col, lon_col):
    """One WTH per ensemble member next to the mean files (``members/m<NN>/``).

    Reuses each mean file's site folder name, station, elevation and header,
    so a member tree can replace the mean WTH files one for one.
    """
    from .writers import dssat as dssat_w

    ilon = xr.DataArray(lons, dims="point")
    ilat = xr.DataArray(lats, dims="point")
    series = {
        short: cube.sel(lon=ilon, lat=ilat, method="nearest")
        .transpose("member", "time", "point").load()
        for short, cube in member_cubes.items()
    }
    first = next(iter(series.values()))
    members = [int(m) for m in first["member"].values]
    times = pd.DatetimeIndex(first["time"].values)
    pos = {idx: i for i, idx in enumerate(df.index)}
    n_written = 0
    for rec in progress.track(written, total=len(written), desc="Writing member weather"):
        p = pos[rec["point"]]
        prow = df.loc[rec["point"]]
        d = Path(rec["dir"])
        for k, m in enumerate(members):
            daily = pd.DataFrame({"DATE": times})
            for short, da in series.items():
                daily[short] = da.values[k, :, p]
            try:
                dssat_w.write_wth(
                    daily, lat=float(prow[lat_col]), lon=float(prow[lon_col]),
                    path=d.parent / "members" / f"m{m:02d}" / d.name / Path(rec["wth"]).name,
                    station=rec["station"], elev=rec["elev"],
                    declaration=[*rec["wth_declaration"], f"! ensemble member {m}"],
                )
                n_written += 1
            except ValueError as exc:
                logger.warning("Point %s member %s: %s; skipped", rec["point"], m, exc)
    logger.info("Member weather: %d files (%d members x %d sites)",
                n_written, len(members), len(written))


# ---------------------------------------------------------------------------
# Spatial scaffolding (scope-map P1): the AOI point-grid generator and the
# field<->geospatial admin-name linker that every module re-implements
# (~105 copies of get_GridCoordinates / extract_geoSpatialPointData). Both are
# thin wrappers over the boundaries the layer already caches (geoBoundaries).
_KM_PER_DEG_LAT = 111.32


def _grid_points(bbox, res_km: float):
    """Regular lon/lat grid over a bbox at ~res_km spacing (cos-lat scaled)."""
    w, s, e, n = bbox
    if res_km <= 0:
        raise ValueError("res_km must be > 0")
    mean_lat = (s + n) / 2.0
    dlat = res_km / _KM_PER_DEG_LAT
    dlon = res_km / (_KM_PER_DEG_LAT * max(np.cos(np.radians(mean_lat)), 1e-6))
    lats = np.arange(s, n + 1e-9, dlat)
    lons = np.arange(w, e + 1e-9, dlon)
    glon, glat = np.meshgrid(lons, lats)
    return glon.ravel(), glat.ravel()


def _grid_points_deg(bbox, res_deg: float):
    """Regular lon/lat grid at a FIXED degree step, legacy-style.

    Reproduces the original modules' hardcoded-degree grids (e.g.
    ``resltn <- 0.05`` in ``check_n_points_in_region.R``): the same step on
    both axes with no cos-latitude correction, and cell centres snapped to
    the global raster origin (multiples of ``res_deg`` offset by half a cell
    — the ``.025/.075`` offsets of a 0.05° raster), so the points line up
    with previously generated fixed-degree outputs. Note the physical
    longitude spacing then varies with latitude — ``res_km`` is the
    corrected (preferred) mode for new work.
    """
    w, s, e, n = bbox
    if res_deg <= 0:
        raise ValueError("res_deg must be > 0")

    def centres(lo, hi):
        first = (np.floor(lo / res_deg) + 0.5) * res_deg
        if first < lo - 1e-9:
            first += res_deg
        return np.arange(first, hi + 1e-9, res_deg)

    glon, glat = np.meshgrid(centres(w, e), centres(s, n))
    return glon.ravel(), glat.ravel()


def _admin_names_for_points(config, country, lons, lats, max_level: int):
    """point-in-polygon admin names per point: {'NAME_1': [...], 'NAME_2': [...]}.

    Each level is an independent geoBoundaries lookup (ADM1 -> NAME_1,
    ADM2 -> NAME_2); a missing/unavailable level yields an all-None column
    with a warning rather than failing the whole call.
    """
    import geopandas as gpd

    pts = gpd.GeoDataFrame(
        {"_i": np.arange(len(lons))},
        geometry=gpd.points_from_xy(lons, lats),
        crs="EPSG:4326",
    )
    out: Dict[str, np.ndarray] = {}
    for lvl in range(1, max_level + 1):
        col = f"NAME_{lvl}"
        try:
            gdf = boundaries.load_geometry(config, country, level=lvl)
        except Exception as exc:  # missing level, network, no shapeName
            warnings.warn(f"Could not load ADM{lvl} for {country} ({exc}); "
                          f"{col} left empty.")
            out[col] = np.array([None] * len(lons), dtype=object)
            continue
        right = gdf[["shapeName", "geometry"]].rename(columns={"shapeName": col})
        joined = gpd.sjoin(pts, right, how="left", predicate="within")
        # overlapping polygons can duplicate a point; keep its first match
        joined = joined[~joined["_i"].duplicated(keep="first")].sort_values("_i")
        out[col] = joined[col].to_numpy()
    return out


def make_grid(
    country: Optional[str] = None,
    bbox: Optional[Sequence[float]] = None,
    admin_level: int = 0,
    admin_name: Optional[str] = None,
    geometry=None,
    res_km: float = 5.0,
    res_deg: Optional[float] = None,
    tag_admin_level: int = 2,
    config: Optional[Config] = None,
) -> pd.DataFrame:
    """Regular point grid clipped to a country/admin boundary (or a bbox).

    Replaces the per-module ``get_GridCoordinates`` / ``getCoordinates``: builds
    a ~``res_km`` grid (default 5 km; use 1.0 or 0.25 for finer AOIs), keeps the
    points inside the requested geometry, and tags each with its admin unit
    names. Returns a DataFrame with ``lon``, ``lat``, ``country`` and (when a
    country is given) ``NAME_1``/``NAME_2`` up to ``tag_admin_level``. With
    ``bbox`` only, returns the full rectangular grid (no clip, no admin tags).

    ``res_km`` spacing is cos-latitude corrected (equal physical distance on
    both axes), so counts and locations deliberately differ from the legacy
    modules' fixed-degree grids. Pass ``res_deg`` instead (e.g. ``0.05``) to
    reproduce the legacy behaviour exactly: a fixed degree step on both axes,
    centres snapped to the global ``res_deg`` raster (the ``.025/.075``
    offsets), no latitude correction — for lining up with outputs generated
    by the original R pipeline. ``res_deg`` overrides ``res_km``.
    """
    config = config or Config.load()
    geom = None
    if geometry is not None:
        gdf = boundaries.load_aoi(geometry)
        region_bbox = boundaries.geometry_bbox(gdf)
        geom = gdf.geometry.union_all() if hasattr(gdf.geometry, "union_all") \
            else gdf.geometry.unary_union
    elif country:
        gdf = boundaries.load_geometry(config, country, admin_level, admin_name)
        region_bbox = boundaries.geometry_bbox(gdf)
        geom = gdf.geometry.union_all() if hasattr(gdf.geometry, "union_all") \
            else gdf.geometry.unary_union
    elif bbox is not None:
        region_bbox = tuple(float(v) for v in bbox)
        if len(region_bbox) != 4:
            raise ValueError("bbox must be (west, south, east, north)")
    else:
        raise ValueError("Provide geometry=..., country=... or bbox=(w, s, e, n)")

    lons, lats = (
        _grid_points_deg(region_bbox, res_deg) if res_deg is not None
        else _grid_points(region_bbox, res_km)
    )
    if geom is not None:
        import geopandas as gpd

        pts = gpd.GeoSeries(gpd.points_from_xy(lons, lats), crs="EPSG:4326")
        inside = pts.within(geom).to_numpy()
        lons, lats = lons[inside], lats[inside]
    if len(lons) == 0:
        raise ValueError("Grid is empty (boundary smaller than res_km?)")

    out = pd.DataFrame({"lon": lons, "lat": lats})
    if country:
        out.insert(0, "country", boundaries.iso3(country))
        if tag_admin_level >= 1:
            names = _admin_names_for_points(
                config, country, lons, lats, tag_admin_level
            )
            for col, vals in names.items():
                out[col] = vals
    return out


def tag_admin(
    points,
    country: str,
    admin_level: int = 2,
    lon_col: Optional[str] = None,
    lat_col: Optional[str] = None,
    config: Optional[Config] = None,
) -> pd.DataFrame:
    """Assign admin unit names to points (the field<->geospatial link).

    The reusable half of the modules' ``extract_geoSpatialPointData``: given
    trial/point coordinates, tag each with ``country`` and ``NAME_1`` (and
    ``NAME_2`` when ``admin_level >= 2``) via point-in-polygon against
    geoBoundaries. Returns the input frame with those columns added.
    """
    config = config or Config.load()
    df, lon_col, lat_col = _read_points(points, lon_col, lat_col)
    lons = df[lon_col].to_numpy(dtype=float)
    lats = df[lat_col].to_numpy(dtype=float)
    names = _admin_names_for_points(config, country, lons, lats, admin_level)
    out = df.copy()
    out["country"] = boundaries.iso3(country)
    for col, vals in names.items():
        out[col] = vals
    return out


__all__ = [
    "get_climate",
    "extract_points",
    "extract_growing_season",
    "rainy_days",
    "get_static",
    "get_dem",
    "get_soil",
    "get_cropmask",
    "get_seasonal",
    "get_modis",
    "get_ndvi",
    "get_season",
    "extract_static_points",
    "to_dssat",
    "to_apsim",
    "to_wofost",
    "to_oryza",
    "make_grid",
    "tag_admin",
    "bias_correct",
    "forecast_to_dssat",
]
