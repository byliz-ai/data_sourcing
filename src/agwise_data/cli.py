"""Command-line interface.

The CLI is the language-agnostic entry point: the R wrapper (r/agwise_data.R)
and any shell/cron job call it and parse the JSON line it prints last.

Examples::

    agwise-data get --vars PRCP,TMAX --country Kenya --years 2015:2024 \
        --freq monthly --format nc,tif
    agwise-data extract --points trials.csv --vars PRCP,TMAX \
        --planting-col Pl_date --harvest-col Hv_date --out trials_climate.csv
    agwise-data catalog list
    agwise-data catalog stac chirps
    agwise-data cache info
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Optional


def _parse_years(text: str):
    """'2015:2024' → range; '2020' → [2020]; '2018,2020' → list."""
    text = text.strip()
    if ":" in text:
        a, b = text.split(":", 1)
        return list(range(int(a), int(b) + 1))
    if "," in text:
        return [int(y) for y in text.split(",") if y.strip()]
    return [int(text)]


def _parse_source(text: str):
    """A source override: a plain source id, or a per-variable mapping.

    ``"agera5"`` → forced for every variable. ``"PRCP=chirps_v3"`` or
    ``"PRCP=chirps_v3,TMAX=agera5"`` → a ``{variable: source}`` mapping, so a
    call can mix sources (e.g. local rainfall + AgERA5 temperature) instead of
    forcing one source for variables it does not provide.
    """
    text = text.strip()
    if "=" not in text:
        return text
    mapping = {}
    for pair in text.split(","):
        if not pair.strip():
            continue
        var, _, src = pair.partition("=")
        mapping[var.strip()] = src.strip()
    return mapping


def _emit(payload: dict) -> None:
    print(json.dumps(payload, default=str))


def _add_region_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--country", help="Country name or ISO3 code")
    p.add_argument("--admin-level", type=int, default=0, dest="admin_level")
    p.add_argument("--admin-name", dest="admin_name", help="Admin unit name (needs --admin-level)")
    p.add_argument(
        "--bbox",
        help="west,south,east,north (alternative to --country)",
    )
    p.add_argument(
        "--aoi",
        help="Path to your own area file (shapefile/GeoJSON/…) to clip to "
        "(alternative to --country/--bbox)",
    )


def _add_wet_threshold_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--wet-threshold", dest="wet_threshold", default=None,
                   help="PRCP wet-day threshold before QDM, as 'Zone A=0;Zone B=2' "
                        "(zone name = mm/day; '*' sets the default for unlisted zones, "
                        "else 0) or one number for everywhere")
    p.add_argument("--wet-threshold-admin-level", dest="wet_threshold_admin_level",
                   type=int, default=1, help="Admin level of the threshold zones (default 1)")


def _add_qc_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--qc", choices=["warn", "strict", "off"], default="warn",
        help="Range checks: warn (default: impossible values -> NaN, warn on "
             "implausible), strict (both -> NaN) or off",
    )
    p.add_argument(
        "--qc-ranges", dest="qc_ranges", type=_parse_qc_ranges,
        help='Override QC ranges: JSON, e.g. \'{"PRCP": {"plausible": [0, 300]}}\', '
             "or a path to a JSON/YAML file with that mapping",
    )


def _parse_qc_ranges(value: str) -> dict:
    path = Path(value)
    if path.is_file():
        import yaml

        return yaml.safe_load(path.read_text())  # JSON is valid YAML
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"--qc-ranges is neither a file nor valid JSON: {exc}"
        )


def _csv_output(df, out_path: Path) -> dict:
    """CSV output record; the frame's QC reports go to ``<csv>.qc.json``."""
    record = {"csv": str(out_path), "rows": len(df), "qc": None}
    reports = df.attrs.get("qc")
    if reports:
        from .qc import write_report

        record["qc"] = str(write_report(out_path, reports))
    return record


def cmd_get(args) -> dict:
    from .api import get_climate

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = get_climate(
        variables=args.vars,
        years=_parse_years(args.years),
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        freq=args.freq,
        source=args.source,
        domain=args.domain,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
        qc=args.qc,
        qc_ranges=args.qc_ranges,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
                "qc": str(info["qc"]) if info.get("qc") else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_extract(args) -> dict:
    from .api import extract_growing_season, extract_points

    out_path = Path(args.out)
    if args.planting_col and args.harvest_col:
        df = extract_growing_season(
            points=args.points,
            variables=args.vars,
            planting_col=args.planting_col,
            harvest_col=args.harvest_col,
            legacy_names=not args.agwise_names,
            source=args.source,
            lon_col=args.lon_col,
            lat_col=args.lat_col,
            qc=args.qc,
            qc_ranges=args.qc_ranges,
        )
    elif args.start and args.end:
        df = extract_points(
            points=args.points,
            variables=args.vars,
            start=args.start,
            end=args.end,
            freq=args.freq,
            source=args.source,
            lon_col=args.lon_col,
            lat_col=args.lat_col,
            qc=args.qc,
            qc_ranges=args.qc_ranges,
        )
    else:
        raise SystemExit(
            "extract needs either --planting-col/--harvest-col (growing-season "
            "mode) or --start/--end (time-series mode)"
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    return {"ok": True, "outputs": [_csv_output(df, out_path)]}


def cmd_get_static(args) -> dict:
    from .api import get_static

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    depths = (
        [d.strip() for d in args.depths.split(",") if d.strip()]
        if args.depths
        else None
    )
    results = get_static(
        variables=args.vars,
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        depths=depths,
        source=args.source,
        domain=args.domain,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
        qc=args.qc,
        qc_ranges=args.qc_ranges,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
                "qc": str(info["qc"]) if info.get("qc") else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_get_seasonal(args) -> dict:
    from .api import get_seasonal

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = get_seasonal(
        variables=args.vars,
        init_month=args.init_month,
        years=_parse_years(args.years),
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        ensemble=args.ensemble,
        source=args.source,
        domain=args.domain,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
        qc=args.qc,
        qc_ranges=args.qc_ranges,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
                "qc": str(info["qc"]) if info.get("qc") else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_get_modis(args) -> dict:
    from .api import get_modis

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = get_modis(
        variables=args.vars,
        years=_parse_years(args.years),
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        satellite=args.satellite,
        source=args.source,
        domain=args.domain,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_get_season(args) -> dict:
    from .api import get_season

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    if args.points:
        df = get_season(
            variables=args.vars,
            planting_date=args.planting_date,
            harvest_date=args.harvest_date,
            points=args.points,
            planting_col=args.planting_col,
            harvest_col=args.harvest_col,
            lon_col=args.lon_col,
            lat_col=args.lat_col,
            freq=args.freq,
            satellite=args.satellite,
            source=args.source,
            qc=args.qc,
            qc_ranges=args.qc_ranges,
        )
        if not args.out:
            raise SystemExit("point mode (--points) needs --out for the CSV")
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(out_path, index=False)
        return {"ok": True, "outputs": [_csv_output(df, out_path)]}

    results = get_season(
        variables=args.vars,
        planting_date=args.planting_date,
        harvest_date=args.harvest_date,
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        freq=args.freq,
        satellite=args.satellite,
        source=args.source,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
        qc=args.qc,
        qc_ranges=args.qc_ranges,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "kind": info["kind"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_smooth_ndvi(args) -> dict:
    from .api import smooth_ndvi

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = smooth_ndvi(
        years=_parse_years(args.years),
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        satellite=args.satellite,
        source=args.source,
        domain=args.domain,
        cropmask=not args.no_cropmask,
        cropmask_source=args.cropmask_source,
        window=args.window,
        polyorder=args.polyorder,
        gapfill=args.gapfill,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_get_cropmask(args) -> dict:
    from .api import get_cropmask

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = get_cropmask(
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        domain=args.domain,
        out_format=[f.strip() for f in args.format.split(",")],
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
    )
    return {
        "ok": True,
        "outputs": [
            {
                "variable": var,
                "short": info["short"],
                "source": info["source"],
                "nc": str(info["nc"]) if info["nc"] else None,
                "tif": str(info["tif"]) if info["tif"] else None,
            }
            for var, info in results.items()
        ],
    }


def cmd_extract_static(args) -> dict:
    from .api import extract_static_points

    depths = (
        [d.strip() for d in args.depths.split(",") if d.strip()]
        if args.depths
        else None
    )
    derive = (
        [d.strip() for d in args.derive.split(",") if d.strip()]
        if args.derive
        else None
    )
    df = extract_static_points(
        points=args.points,
        variables=args.vars,
        depths=depths,
        source=args.source,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        fill_nearest_m=args.fill_nearest_m or None,
        derive=derive,
        calcareous=args.calcareous,
        qc=args.qc,
        qc_ranges=args.qc_ranges,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    return {"ok": True, "outputs": [_csv_output(df, out_path)]}


def _cm_qc_report(res) -> Optional[str]:
    """Path of the run's ``qc_report.json`` (next to the per-point folders)."""
    if not res:
        return None
    path = Path(res[0]["dir"]).parent / "qc_report.json"
    return str(path) if path.exists() else None


def _cm_provenance(res) -> dict:
    """Paths of the run's ``manifest.json`` and ``METHODS.md``."""
    out = {"manifest": None, "methods": None}
    if res:
        root = Path(res[0]["dir"]).parent
        for key, name in (("manifest", "manifest.json"), ("methods", "METHODS.md")):
            if (root / name).exists():
                out[key] = str(root / name)
    return out


def cmd_methods(args) -> dict:
    from .provenance import methods_text

    text = methods_text(args.path)
    if args.out:
        Path(args.out).write_text(text + "\n")
    return {"ok": True, "methods": text, "out": args.out}


def cmd_to_dssat(args) -> dict:
    from .api import to_dssat

    res = to_dssat(
        points=args.points,
        planting_date=args.planting_date,
        harvest_date=args.harvest_date,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        planting_col=args.planting_col,
        harvest_col=args.harvest_col,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        id_col=args.id_col,
        station_col=args.station_col,
        country=args.country or "-99",
        weather_source=args.weather_source,
        soil_source=args.soil_source,
        phosphorus=args.phosphorus,
        calcareous=args.calcareous,
    )
    return {
        "ok": True,
        "n_points": len(res),
        "qc_report": _cm_qc_report(res),
        **_cm_provenance(res),
        "outputs": [
            {"point": str(r["point"]), "dir": str(r["dir"]),
             "qc_ok": all(v["ok"] for v in r.get("qc", {}).get("validation", {}).values()),
             "wth": str(r["wth"]), "sol": str(r["sol"])}
            for r in res
        ],
    }


def cmd_to_apsim(args) -> dict:
    from .api import to_apsim

    res = to_apsim(
        points=args.points,
        planting_date=args.planting_date,
        harvest_date=args.harvest_date,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        planting_col=args.planting_col,
        harvest_col=args.harvest_col,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        id_col=args.id_col,
        station_col=args.station_col,
        weather_source=args.weather_source,
        soil_source=args.soil_source,
    )
    return {
        "ok": True,
        "n_points": len(res),
        "qc_report": _cm_qc_report(res),
        **_cm_provenance(res),
        "outputs": [
            {"point": str(r["point"]), "dir": str(r["dir"]),
             "qc_ok": all(v["ok"] for v in r.get("qc", {}).get("validation", {}).values()),
             "met": str(r["met"]), "soil": str(r["soil"])}
            for r in res
        ],
    }


def cmd_to_wofost(args) -> dict:
    from .api import to_wofost

    res = to_wofost(
        points=args.points,
        planting_date=args.planting_date,
        harvest_date=args.harvest_date,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        planting_col=args.planting_col,
        harvest_col=args.harvest_col,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        id_col=args.id_col,
        station_col=args.station_col,
        weather_source=args.weather_source,
        soil_source=args.soil_source,
    )
    return {
        "ok": True,
        "n_points": len(res),
        "qc_report": _cm_qc_report(res),
        **_cm_provenance(res),
        "outputs": [
            {"point": str(r["point"]), "dir": str(r["dir"]),
             "qc_ok": all(v["ok"] for v in r.get("qc", {}).get("validation", {}).values()),
             "weather": str(r["weather"]), "soil": str(r["soil"])}
            for r in res
        ],
    }


def cmd_to_oryza(args) -> dict:
    from .api import to_oryza

    res = to_oryza(
        points=args.points,
        planting_date=args.planting_date,
        harvest_date=args.harvest_date,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        planting_col=args.planting_col,
        harvest_col=args.harvest_col,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        id_col=args.id_col,
        station_col=args.station_col,
        weather_source=args.weather_source,
        soil_source=args.soil_source,
    )
    return {
        "ok": True,
        "n_points": len(res),
        "qc_report": _cm_qc_report(res),
        **_cm_provenance(res),
        "outputs": [
            {"point": str(r["point"]), "dir": str(r["dir"]),
             "qc_ok": all(v["ok"] for v in r.get("qc", {}).get("validation", {}).values()),
             "weather": [str(w) for w in r["weather"]], "soil": str(r["soil"])}
            for r in res
        ],
    }


def cmd_bias_correct(args) -> dict:
    from .api import bias_correct

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    results = bias_correct(
        variables=args.vars,
        init_month=args.init_month,
        forecast_year=args.forecast_year,
        calib_years=_parse_years(args.calib_years),
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        window_days=args.window_days,
        obs_window=args.obs_window,
        wet_threshold=args.wet_threshold,
        wet_threshold_admin_level=args.wet_threshold_admin_level,
        source=args.source,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        overwrite=args.overwrite,
    )
    return {
        "ok": True,
        "outputs": [
            {"variable": var, "short": info["short"], "kind": info["kind"],
             "nc": str(info["nc"]) if info["nc"] else None}
            for var, info in results.items()
        ],
    }


def cmd_forecast_to_dssat(args) -> dict:
    from .api import forecast_to_dssat

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    res = forecast_to_dssat(
        points=args.points,
        init_month=args.init_month,
        forecast_year=args.forecast_year,
        calib_years=_parse_years(args.calib_years),
        out_dir=Path(args.out_dir) if args.out_dir else None,
        ensemble=args.ensemble,
        window_days=args.window_days,
        obs_window=args.obs_window,
        wet_threshold=args.wet_threshold,
        wet_threshold_admin_level=args.wet_threshold_admin_level,
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
        id_col=args.id_col,
        station_col=args.station_col,
        country_name=args.country_name or "-99",
        soil_source=args.soil_source,
        weather_source=args.weather_source,
        phosphorus=args.phosphorus,
        calcareous=args.calcareous,
    )
    return {
        "ok": True,
        "n_points": len(res),
        "qc_report": _cm_qc_report(res),
        **_cm_provenance(res),
        "outputs": [
            {"point": str(r["point"]), "dir": str(r["dir"]),
             "qc_ok": all(v["ok"] for v in r.get("qc", {}).get("validation", {}).values()),
             "wth": str(r["wth"]), "sol": str(r["sol"])}
            for r in res
        ],
    }


def cmd_make_grid(args) -> dict:
    from .api import make_grid

    bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
    df = make_grid(
        country=args.country,
        bbox=bbox,
        admin_level=args.admin_level,
        admin_name=args.admin_name,
        geometry=args.aoi,
        res_km=args.res_km,
        res_deg=args.res_deg,
        tag_admin_level=args.tag_admin_level,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    return {"ok": True, "outputs": [{"csv": str(out_path), "rows": len(df)}]}


def cmd_tag_admin(args) -> dict:
    from .api import tag_admin

    df = tag_admin(
        points=args.points,
        country=args.country,
        admin_level=args.admin_level,
        lon_col=args.lon_col,
        lat_col=args.lat_col,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    return {"ok": True, "outputs": [{"csv": str(out_path), "rows": len(df)}]}


def cmd_catalog(args) -> dict:
    from . import catalog
    from .stac import to_stac_collection

    if args.action == "list":
        return {"ok": True, "sources": catalog.list_sources()}
    if not args.source_id:
        raise SystemExit(f"catalog {args.action} needs a source id")
    if args.action == "show":
        return {"ok": True, "entry": catalog.get_entry(args.source_id)}
    if args.action == "stac":
        return {"ok": True, "collection": to_stac_collection(args.source_id)}
    raise SystemExit(f"Unknown catalog action '{args.action}'")


def cmd_cache(args) -> dict:
    from .config import Config

    config = Config.load()
    if args.action == "path":
        return {"ok": True, "root": str(config.root)}
    files = sorted(
        p
        for p in config.root.rglob("*")
        if p.is_file() and not p.name.endswith((".meta.json", ".lock", ".tmp"))
    )
    if args.action == "ls":
        return {
            "ok": True,
            "root": str(config.root),
            "files": [str(p.relative_to(config.root)) for p in files],
        }
    if args.action == "info":
        total = sum(p.stat().st_size for p in files)
        return {
            "ok": True,
            "root": str(config.root),
            "n_files": len(files),
            "total_gb": round(total / 1e9, 2),
        }
    raise SystemExit(f"Unknown cache action '{args.action}'")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agwise-data",
        description="AgWise data access layer: fetch, harmonize and cache climate data.",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p_get = sub.add_parser("get", help="Fetch a harmonized climate cube for a region")
    p_get.add_argument("--vars", required=True, help="e.g. PRCP,TMAX or AGRO.PRCP")
    p_get.add_argument("--years", required=True, help="e.g. 2015:2024")
    _add_region_args(p_get)
    p_get.add_argument("--freq", choices=["daily", "monthly"], default="monthly")
    p_get.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_get.add_argument("--source", type=_parse_source,
                       help="Override source: an id (all vars) or per-variable "
                            "'PRCP=chirps_v3,TMAX=agera5'")
    p_get.add_argument("--domain", help="Cache domain (default: auto)")
    p_get.add_argument("--out-dir", dest="out_dir")
    p_get.add_argument("--overwrite", action="store_true")
    _add_qc_args(p_get)
    p_get.set_defaults(func=cmd_get)

    p_ex = sub.add_parser("extract", help="Extract values at point locations")
    p_ex.add_argument("--points", required=True, help="CSV with lon/lat columns")
    p_ex.add_argument("--vars", required=True)
    p_ex.add_argument("--out", required=True, help="Output CSV path")
    p_ex.add_argument("--planting-col", dest="planting_col")
    p_ex.add_argument("--harvest-col", dest="harvest_col")
    p_ex.add_argument("--start", help="ISO date (time-series mode)")
    p_ex.add_argument("--end", help="ISO date (time-series mode)")
    p_ex.add_argument("--freq", choices=["daily", "monthly"], default="daily")
    p_ex.add_argument("--lon-col", dest="lon_col")
    p_ex.add_argument("--lat-col", dest="lat_col")
    p_ex.add_argument(
        "--agwise-names",
        action="store_true",
        help="Use PRCP_m1 style columns instead of legacy Precipitation_m1",
    )
    p_ex.add_argument("--source", type=_parse_source,
                      help="Source id (all vars) or per-variable "
                           "'PRCP=chirps_v3,TMAX=agera5'")
    _add_qc_args(p_ex)
    p_ex.set_defaults(func=cmd_extract)

    p_se = sub.add_parser(
        "get-seasonal",
        help="Fetch seasonal forecast/hindcast cubes (SEAS5) for a region",
    )
    p_se.add_argument("--vars", required=True, help="e.g. PRCP,TMAX or AGRO.PRCP")
    p_se.add_argument(
        "--init-month", dest="init_month", type=int, required=True,
        help="Initialization month (1-12)",
    )
    p_se.add_argument("--years", required=True, help="e.g. 1993:2016 (hindcast range)")
    _add_region_args(p_se)
    p_se.add_argument(
        "--ensemble", choices=["members", "mean", "median"], default="members",
        help="Keep all members or reduce the ensemble axis",
    )
    p_se.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_se.add_argument("--source", help="Override the seasonal source (default seas5)")
    p_se.add_argument("--domain", help="Cache domain (default: auto)")
    p_se.add_argument("--out-dir", dest="out_dir")
    p_se.add_argument("--overwrite", action="store_true")
    _add_qc_args(p_se)
    p_se.set_defaults(func=cmd_get_seasonal)

    p_mo = sub.add_parser(
        "get-modis",
        help="Fetch MODIS vegetation-index composites (Terra+Aqua) for a region",
    )
    p_mo.add_argument("--vars", default="NDVI", help="e.g. NDVI,EVI or RS.NDVI")
    p_mo.add_argument("--years", required=True, help="e.g. 2020:2023")
    _add_region_args(p_mo)
    p_mo.add_argument(
        "--satellite", choices=["both", "terra", "aqua"], default="both",
        help="both interleaves MOD13Q1+MYD13Q1 (46 composites/year)",
    )
    p_mo.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_mo.add_argument("--source", help="Override the source ids (advanced)")
    p_mo.add_argument("--domain", help="Cache domain (default: auto)")
    p_mo.add_argument("--out-dir", dest="out_dir")
    p_mo.add_argument("--overwrite", action="store_true")
    p_mo.set_defaults(func=cmd_get_modis)

    p_sm = sub.add_parser(
        "smooth-ndvi",
        help="Gap-fill + Savitzky-Golay smooth the MODIS NDVI stack (crop-masked)",
    )
    p_sm.add_argument("--years", required=True, help="e.g. 2020:2023")
    _add_region_args(p_sm)
    p_sm.add_argument(
        "--satellite", choices=["both", "terra", "aqua"], default="both",
        help="both interleaves MOD13Q1+MYD13Q1 (46 composites/year)",
    )
    p_sm.add_argument(
        "--no-cropmask", dest="no_cropmask", action="store_true",
        help="Skip the cropland mask (smooth every pixel)",
    )
    p_sm.add_argument(
        "--cropmask-source", dest="cropmask_source",
        help="Override the cropland source (advanced)",
    )
    p_sm.add_argument(
        "--window", type=int, default=9,
        help="Savitzky-Golay window length (odd, default 9)",
    )
    p_sm.add_argument(
        "--polyorder", type=int, default=3,
        help="Savitzky-Golay polynomial order (default 3)",
    )
    p_sm.add_argument(
        "--gapfill", choices=["linear", "mean"], default="linear",
        help="gap-fill before smoothing: linear interpolation (default) or "
             "legacy per-pixel mean",
    )
    p_sm.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_sm.add_argument("--source", help="Override the NDVI source ids (advanced)")
    p_sm.add_argument("--domain", help="Cache domain (default: auto)")
    p_sm.add_argument("--out-dir", dest="out_dir")
    p_sm.add_argument("--overwrite", action="store_true")
    p_sm.set_defaults(func=cmd_smooth_ndvi)

    p_sn = sub.add_parser(
        "get-season",
        help="Climate/NDVI sliced to a planting->harvest season (cross-year OK)",
    )
    p_sn.add_argument("--vars", required=True, help="e.g. PRCP,TMAX,NDVI (climate + RS)")
    p_sn.add_argument(
        "--planting-date", dest="planting_date",
        help="Season start ISO date (region mode, or scalar point mode)",
    )
    p_sn.add_argument(
        "--harvest-date", dest="harvest_date",
        help="Season end ISO date (region mode, or scalar point mode)",
    )
    _add_region_args(p_sn)
    p_sn.add_argument("--points", help="CSV with lon/lat columns (point mode)")
    p_sn.add_argument("--out", help="Output CSV path (point mode)")
    p_sn.add_argument(
        "--planting-col", dest="planting_col",
        help="Per-row planting date column (point mode; needs --harvest-col)",
    )
    p_sn.add_argument("--harvest-col", dest="harvest_col")
    p_sn.add_argument("--lon-col", dest="lon_col")
    p_sn.add_argument("--lat-col", dest="lat_col")
    p_sn.add_argument("--freq", choices=["daily", "monthly"], default="daily")
    p_sn.add_argument(
        "--satellite", choices=["both", "terra", "aqua"], default="both",
        help="MODIS satellite selection for NDVI/EVI variables",
    )
    p_sn.add_argument("--format", default="nc", help="nc, tif or nc,tif (region mode)")
    p_sn.add_argument("--source", help="Override the default source for the variables")
    p_sn.add_argument("--out-dir", dest="out_dir")
    p_sn.add_argument("--overwrite", action="store_true")
    _add_qc_args(p_sn)
    p_sn.set_defaults(func=cmd_get_season)

    p_cm = sub.add_parser(
        "get-cropmask",
        help="Fetch the ESA WorldCover cropland mask (aligned to the MODIS grid)",
    )
    _add_region_args(p_cm)
    p_cm.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_cm.add_argument("--domain", help="Cache domain (default: auto)")
    p_cm.add_argument("--out-dir", dest="out_dir")
    p_cm.add_argument("--overwrite", action="store_true")
    p_cm.set_defaults(func=cmd_get_cropmask)

    p_gs = sub.add_parser(
        "get-static", help="Fetch harmonized static layers (soil, DEM) for a region"
    )
    p_gs.add_argument(
        "--vars", required=True, help="e.g. ELEV,SLOPE or CLAY,PH or SOIL.CLAY"
    )
    _add_region_args(p_gs)
    p_gs.add_argument("--depths", help="e.g. 0-5cm,5-15cm (soil layers only)")
    p_gs.add_argument("--format", default="nc", help="nc, tif or nc,tif")
    p_gs.add_argument("--source", type=_parse_source,
                      help="Override source: an id (all vars) or per-variable "
                           "'PRCP=chirps_v3,TMAX=agera5'")
    p_gs.add_argument("--domain", help="Cache domain (default: auto)")
    p_gs.add_argument("--out-dir", dest="out_dir")
    p_gs.add_argument("--overwrite", action="store_true")
    _add_qc_args(p_gs)
    p_gs.set_defaults(func=cmd_get_static)

    p_es = sub.add_parser(
        "extract-static", help="Extract soil/topography values at point locations"
    )
    p_es.add_argument("--points", required=True, help="CSV with lon/lat columns")
    p_es.add_argument("--vars", required=True)
    p_es.add_argument("--out", required=True, help="Output CSV path")
    p_es.add_argument("--depths", help="e.g. 0-5cm,5-15cm (soil layers only)")
    p_es.add_argument("--lon-col", dest="lon_col")
    p_es.add_argument("--lat-col", dest="lat_col")
    p_es.add_argument("--source", type=_parse_source,
                      help="Soil source id (all vars) or per-variable "
                           "'CLAY=isda,SOC=soilgrids'")
    p_es.add_argument(
        "--fill-nearest-m",
        dest="fill_nearest_m",
        type=float,
        default=1000.0,
        help="Fill masked (NaN) pixels from the nearest valid pixel within "
        "this many meters; 0 disables (default: 1000)",
    )
    p_es.add_argument(
        "--derive",
        help="Add pedotransfer columns: hydraulics (PWP/FC/SAT/KS) and/or "
        "olsen_p (Olsen P from Mehlich-3 EXTP). Comma-separated.",
    )
    p_es.add_argument(
        "--calcareous",
        action="store_true",
        help="Use the calcareous Mehlich-3->Olsen P regression (derive=olsen_p)",
    )
    _add_qc_args(p_es)
    p_es.set_defaults(func=cmd_extract_static)

    def _add_cropmodel_args(p, engine):
        p.add_argument("--points", required=True, help="CSV with lon/lat columns")
        p.add_argument("--out-dir", dest="out_dir",
                       help=f"Output root (default: ./{engine})")
        p.add_argument("--planting-date", dest="planting_date",
                       help="Season start ISO date (scalar mode)")
        p.add_argument("--harvest-date", dest="harvest_date",
                       help="Season end ISO date (scalar mode)")
        p.add_argument("--planting-col", dest="planting_col",
                       help="Per-row planting date column")
        p.add_argument("--harvest-col", dest="harvest_col")
        p.add_argument("--lon-col", dest="lon_col")
        p.add_argument("--lat-col", dest="lat_col")
        p.add_argument("--id-col", dest="id_col", help="Point identifier column")
        p.add_argument("--station-col", dest="station_col",
                       help="Station/place-name column (used for the 4-char code)")
        p.add_argument("--weather-source", dest="weather_source", type=_parse_source,
                       help="Source id (all weather vars) or per-variable "
                            "'PRCP=chirps_v3' (rest keep their defaults)")
        p.add_argument("--soil-source", dest="soil_source", type=_parse_source)

    def _add_phosphorus_args(p):
        p.add_argument(
            "--phosphorus",
            action="store_true",
            help="Also extract Mehlich-3 P (iSDA EXTP) at each point and "
                 "write the DSSAT P block (SLPX = Olsen P) into the .SOL",
        )
        p.add_argument(
            "--calcareous",
            action="store_true",
            help="Use the calcareous Mehlich-3->Olsen P regression",
        )

    p_dssat = sub.add_parser(
        "to-dssat",
        help="Write DSSAT weather (.WTH) + soil (.SOL) files for trial/AOI points",
    )
    _add_cropmodel_args(p_dssat, "DSSAT")
    p_dssat.add_argument("--country", help="Country name for the soil profile header")
    _add_phosphorus_args(p_dssat)
    p_dssat.set_defaults(func=cmd_to_dssat)

    p_apsim = sub.add_parser(
        "to-apsim",
        help="Write APSIM weather (.met) + soil-layer table for trial/AOI points",
    )
    _add_cropmodel_args(p_apsim, "APSIM")
    p_apsim.set_defaults(func=cmd_to_apsim)

    p_wofost = sub.add_parser(
        "to-wofost",
        help="Write WOFOST weather + soil-parameter CSVs for trial/AOI points",
    )
    _add_cropmodel_args(p_wofost, "WOFOST")
    p_wofost.set_defaults(func=cmd_to_wofost)

    p_oryza = sub.add_parser(
        "to-oryza",
        help="Write ORYZA v3 weather (CABO) + PADDY soil files for trial/AOI points",
    )
    _add_cropmodel_args(p_oryza, "ORYZA")
    p_oryza.set_defaults(func=cmd_to_oryza)

    p_bc = sub.add_parser(
        "bias-correct",
        help="QDM bias-correct a SEAS5 forecast against hindcast-vs-obs",
    )
    p_bc.add_argument("--vars", required=True, help="e.g. PRCP,TMAX,TMIN,SRAD")
    p_bc.add_argument("--init-month", dest="init_month", type=int, required=True,
                      help="Forecast initialization month (1-12)")
    p_bc.add_argument("--forecast-year", dest="forecast_year", type=int,
                      required=True, help="Target forecast year to correct")
    p_bc.add_argument("--calib-years", dest="calib_years", required=True,
                      help="Hindcast calibration years, e.g. 1993:2016")
    _add_region_args(p_bc)
    p_bc.add_argument("--window-days", dest="window_days", type=int, default=None,
                      help="DOY half-window for calibration (default: whole season)")
    p_bc.add_argument("--obs-window", dest="obs_window", choices=["calendar", "season"],
                      default="calendar",
                      help="Observations to calibrate on: whole calendar years (default) "
                           "or the hindcast season's days only")
    _add_wet_threshold_args(p_bc)
    p_bc.add_argument("--source", help="Override the seasonal source (default seas5)")
    p_bc.add_argument("--out-dir", dest="out_dir")
    p_bc.add_argument("--overwrite", action="store_true")
    p_bc.set_defaults(func=cmd_bias_correct)

    p_f2d = sub.add_parser(
        "forecast-to-dssat",
        help="Bias-corrected SEAS5 forecast -> DSSAT weather+soil files at points",
    )
    p_f2d.add_argument("--points", required=True, help="CSV with lon/lat columns")
    p_f2d.add_argument("--init-month", dest="init_month", type=int, required=True)
    p_f2d.add_argument("--forecast-year", dest="forecast_year", type=int, required=True)
    p_f2d.add_argument("--calib-years", dest="calib_years", required=True,
                       help="Hindcast calibration years, e.g. 1993:2016")
    _add_region_args(p_f2d)
    p_f2d.add_argument("--out-dir", dest="out_dir", help="Output root (default ./DSSAT)")
    p_f2d.add_argument("--ensemble", choices=["mean", "median", "members"], default="mean",
                       help="Reduce the forecast ensemble to one weather series; "
                            "'members' also writes one weather file per member")
    p_f2d.add_argument("--window-days", dest="window_days", type=int, default=None)
    p_f2d.add_argument("--obs-window", dest="obs_window", choices=["calendar", "season"],
                       default="calendar")
    _add_wet_threshold_args(p_f2d)
    p_f2d.add_argument("--lon-col", dest="lon_col")
    p_f2d.add_argument("--lat-col", dest="lat_col")
    p_f2d.add_argument("--id-col", dest="id_col")
    p_f2d.add_argument("--station-col", dest="station_col")
    p_f2d.add_argument("--country-name", dest="country_name",
                       help="Country label for the soil profile header")
    p_f2d.add_argument("--soil-source", dest="soil_source", type=_parse_source)
    p_f2d.add_argument("--weather-source", dest="weather_source", type=_parse_source)
    _add_phosphorus_args(p_f2d)
    p_f2d.set_defaults(func=cmd_forecast_to_dssat)

    p_grid = sub.add_parser(
        "make-grid",
        help="Regular AOI point grid clipped to a country/admin boundary",
    )
    _add_region_args(p_grid)
    p_grid.add_argument("--out", required=True, help="Output CSV path")
    p_grid.add_argument("--res-km", dest="res_km", type=float, default=5.0,
                        help="Grid spacing in km (default 5; 1 or 0.25 for AOIs)")
    p_grid.add_argument("--res-deg", dest="res_deg", type=float, default=None,
                        help="Legacy fixed-degree spacing (e.g. 0.05): no "
                             "cos-latitude correction, centres snapped to the "
                             "global raster offsets; overrides --res-km")
    p_grid.add_argument("--tag-admin-level", dest="tag_admin_level", type=int,
                        default=2, help="Tag NAME_1..NAME_<n> (0 = none)")
    p_grid.set_defaults(func=cmd_make_grid)

    p_tag = sub.add_parser(
        "tag-admin",
        help="Assign country/NAME_1/NAME_2 admin names to points (field↔geo link)",
    )
    p_tag.add_argument("--points", required=True, help="CSV with lon/lat columns")
    p_tag.add_argument("--country", required=True, help="Country name or ISO3")
    p_tag.add_argument("--out", required=True, help="Output CSV path")
    p_tag.add_argument("--admin-level", dest="admin_level", type=int, default=2,
                       help="Deepest admin level to tag (1 or 2)")
    p_tag.add_argument("--lon-col", dest="lon_col")
    p_tag.add_argument("--lat-col", dest="lat_col")
    p_tag.set_defaults(func=cmd_tag_admin)

    p_me = sub.add_parser(
        "methods",
        help="Methods paragraph (sources, versions, steps, references) for a "
             "crop-model run folder, its manifest.json or a cached product",
    )
    p_me.add_argument("path", help="Run out_dir, manifest.json, or product .nc/.tif")
    p_me.add_argument("--out", help="Also write the text to this file")
    p_me.set_defaults(func=cmd_methods)

    p_cat = sub.add_parser("catalog", help="Inspect the dataset catalog")
    p_cat.add_argument("action", choices=["list", "show", "stac"])
    p_cat.add_argument("source_id", nargs="?")
    p_cat.set_defaults(func=cmd_catalog)

    p_cache = sub.add_parser("cache", help="Inspect the shared cache")
    p_cache.add_argument("action", choices=["path", "ls", "info"])
    p_cache.set_defaults(func=cmd_cache)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        payload = args.func(args)
    except Exception as exc:  # let the JSON line carry the failure too
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        raise
    _emit(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
