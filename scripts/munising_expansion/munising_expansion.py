#!/usr/bin/env python3
"""
Munising, Michigan: built-up expansion time series, 1930 to present.

Study area: City of Munising plus Munising Township (Alger County, MI).

Workflow
--------
1. Load the study boundary (a file you supply, or Census TIGER via pygris).
2. Build one common grid (UTM 16N by default) so every epoch lines up pixel for pixel.
3. For each epoch, read imagery (historical GeoTIFF or NAIP from Earth Search STAC),
   reproject and mosaic it onto the grid, then compute per-pixel features:
   stretched brightness, local texture (two window sizes), gradient magnitude,
   and NDVI when a near-infrared band exists.
4. Classify built-up (1) versus not built-up (0) with a Random Forest trained on
   polygons you digitise on each epoch's imagery.
5. Clean each binary mask (opening, minimum patch size).
6. Write outputs (see OUTPUTS below).

OUTPUTS (written to --out)
--------------------------
built_<year>.tif            Binary raster per epoch: 1 built-up, 0 not built-up, 255 no data.
expansion_categories.tif    Categorized raster: code = index of the first epoch in which a
                            pixel was built-up (1 = earliest epoch). 0 = never built-up in any
                            observed epoch. 255 = no data.
expansion_categories.csv    Legend for the categorized raster.
built_count.tif             Number of epochs in which each pixel was built-up.
built_vectors.gpkg          Binary built-up polygons, one layer per epoch (built_<year>).
expansion_zones.gpkg        Vector version of the categorized raster (layer expansion_zones).
expansion_summary.csv       Built-up area, net change, rate, and growth per epoch.
accuracy.json               Classifier metrics per epoch.
expansion_timeseries.png    Built-up area through time.

TRAINING AND VALIDATION FILES
-----------------------------
GeoPackage, GeoJSON or Shapefile of polygons with these fields:
    class  1 = built-up, 0 = not built-up (other values are ignored)
    year   optional; epoch the polygon was digitised from. Leave blank to use it in every epoch.
Training polygons feed the classifier. Validation polygons should be drawn independently
(a different set of locations); they give the honest accuracy. Accuracy from a split
of training pixels is optimistic because neighbouring pixels are spatially correlated.

EXAMPLE
-------
python munising_expansion.py \\
    --source 1930=data/munising_1930.tif \\
    --source 1954=data/munising_1954.tif \\
    --naip 2004,2009,2015,2019,2023 \\
    --training data/training_polygons.gpkg \\
    --validation data/validation_polygons.gpkg \\
    --out outputs/munising

Historical scans must be georeferenced (GeoTIFF with CRS and transform) before use.
Other NAPP or USGS scans can be added with extra --source YEAR=PATH arguments.

REQUIREMENTS
------------
numpy, scipy, pandas, scikit-learn, rasterio, geopandas, shapely, matplotlib,
pystac-client (for NAIP), pygris (only if --boundary is not given).
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import rasterio  # noqa: E402
from rasterio.features import rasterize, shapes  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402
from rasterio.warp import Resampling, reproject  # noqa: E402
from scipy import ndimage  # noqa: E402
from shapely.geometry import shape  # noqa: E402
from shapely.ops import unary_union  # noqa: E402
from sklearn.ensemble import RandomForestClassifier  # noqa: E402
from sklearn.metrics import accuracy_score, cohen_kappa_score, confusion_matrix  # noqa: E402
from sklearn.model_selection import train_test_split  # noqa: E402

DEFAULT_CRS = "EPSG:32616"  # UTM zone 16N, covers Munising
NAIP_STAC_URL = "https://earth-search.aws.element84.com/v1"
NAIP_COLLECTION = "naip"
NOT_BUILT, BUILT, NODATA = 0, 1, 255
SANBORN_MIN_BUILT_SHARE = 0.25  # share of a grid cell's sheet area that must be building fill


@dataclass
class Grid:
    crs: str
    transform: object
    shape: tuple
    res: float
    inside: np.ndarray  # True inside the study area


# ---------------------------------------------------------------------------
# Boundary and grid
# ---------------------------------------------------------------------------

TIGERWEB = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Places_CouSub_ConCity_SubMCD/MapServer"
TIGER_PLACES_LAYER = 4        # Incorporated Places (2026 vintage)
TIGER_COUSUB_LAYER = 22       # County Subdivisions (2020 Census vintage)


def _tiger_features(layer: int, where: str) -> list[dict]:
    """Query TIGERweb and return features as dicts with WGS84 rings."""
    import json
    import urllib.parse
    import urllib.request

    params = {
        "where": where,
        "outFields": "NAME,BASENAME,GEOID",
        "outSR": "4326",
        "returnGeometry": "true",
        "f": "json",
    }
    url = f"{TIGERWEB}/{layer}/query?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=120) as resp:
        data = json.load(resp)
    if "error" in data:
        raise RuntimeError(f"TIGERweb layer {layer} query failed: {data['error']}")
    return data.get("features", [])


def fetch_tiger_boundary(extent: str = "both") -> gpd.GeoDataFrame:
    """City of Munising (place) plus Munising Township (county subdivision).

    Uses the Census TIGERweb REST service. Pass --boundary if this fails.
    """
    from shapely.geometry import Polygon

    def to_geom(feature):
        rings = feature["geometry"]["rings"]
        polys = [Polygon(r) for r in rings]
        return unary_union(polys)

    city = _tiger_features(TIGER_PLACES_LAYER, "BASENAME='Munising' AND STATE='26'")
    twp = []
    if extent == "both":
        twp = _tiger_features(TIGER_COUSUB_LAYER, "BASENAME='Munising' AND STATE='26' AND COUNTY='003'")
    if not city or (extent == "both" and not twp):
        raise RuntimeError(
            f"TIGERweb lookup returned city={len(city)}, township={len(twp)} features. "
            "Pass --boundary with a polygon file instead."
        )
    geom = unary_union([to_geom(f) for f in city + twp])
    return gpd.GeoDataFrame({"name": ["Munising city and township"]}, geometry=[geom], crs=4326)


def load_boundary(path: str | None, extent: str = "both") -> gpd.GeoDataFrame:
    if path:
        return gpd.read_file(path)
    what = "City of Munising" if extent == "city" else "City of Munising + Munising Township"
    print(f"No --boundary given: downloading {what} from TIGER.")
    return fetch_tiger_boundary(extent)


def make_grid(boundary: gpd.GeoDataFrame, res: float, crs: str) -> Grid:
    b = boundary.to_crs(crs)
    minx, miny, maxx, maxy = b.total_bounds
    width = math.ceil((maxx - minx) / res)
    height = math.ceil((maxy - miny) / res)
    transform = from_origin(minx, miny + height * res, res, res)
    inside = rasterize(
        ((g, 1) for g in b.geometry),
        out_shape=(height, width),
        transform=transform,
        fill=0,
        dtype="uint8",
    ).astype(bool)
    print(f"Grid: {width} x {height} px at {res} m ({inside.sum() * res**2 / 1e6:.2f} km2 inside boundary)")
    return Grid(crs, transform, (height, width), res, inside)


# ---------------------------------------------------------------------------
# Reading imagery onto the grid
# ---------------------------------------------------------------------------

def naip_hrefs(year: int, bounds_wgs84: tuple) -> list[str]:
    """Return NAIP COG URLs from Earth Search that intersect the study area in `year`."""
    from pystac_client import Client

    client = Client.open(NAIP_STAC_URL)
    search = client.search(
        collections=[NAIP_COLLECTION],
        bbox=list(bounds_wgs84),
        datetime=f"{year}-01-01T00:00:00Z/{year}-12-31T23:59:59Z",
        max_items=500,
    )
    items = list(search.items())
    hrefs = [it.assets["image"].href for it in items if "image" in it.assets]
    print(f"[{year}] NAIP tiles found: {len(hrefs)}")
    return hrefs


def mosaic_to_grid(sources: list[str], grid: Grid) -> tuple[np.ndarray, np.ndarray]:
    """Reproject each source onto the grid and mosaic (first valid pixel wins).

    Returns (img, filled): img is (bands, rows, cols) float32 with NaN where no imagery
    exists; filled is a boolean mask of covered pixels.
    """
    img = None
    filled = np.zeros(grid.shape, bool)
    for src in sources:
        with rasterio.open(src) as ds:
            nb = ds.count
            if img is None:
                img = np.full((nb, *grid.shape), np.nan, np.float32)
            elif nb != img.shape[0]:
                raise ValueError(f"{src} has {nb} bands; other tiles of this epoch have {img.shape[0]}")
            tmp = np.full((nb, *grid.shape), np.nan, np.float32)
            for b in range(nb):
                reproject(
                    source=rasterio.band(ds, b + 1),
                    destination=tmp[b],
                    src_nodata=ds.nodata,
                    dst_transform=grid.transform,
                    dst_crs=grid.crs,
                    dst_nodata=np.nan,
                    resampling=Resampling.bilinear,
                )
            new = np.isfinite(tmp[0]) & ~filled
            img[:, new] = tmp[:, new]
            filled |= new
    if img is None:
        raise ValueError("No imagery sources for this epoch")
    return img, filled


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------

def stretch(a: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Percentile stretch to 0-1 so films and scanners from different years are comparable."""
    lo, hi = np.nanpercentile(a[valid], [2, 98])
    return np.clip((a - lo) / max(hi - lo, 1e-6), 0, 1).astype(np.float32)


def local_stats(values: np.ndarray, valid_f: np.ndarray, size: int) -> tuple[np.ndarray, np.ndarray]:
    """Local mean and standard deviation over a square window, ignoring no-data pixels."""
    count = np.maximum(ndimage.uniform_filter(valid_f, size=size), 1e-6)
    mean = ndimage.uniform_filter(values * valid_f, size=size) / count
    sq = ndimage.uniform_filter((values**2) * valid_f, size=size) / count
    std = np.sqrt(np.clip(sq - mean**2, 0, None))
    return mean, std


def make_features(img: np.ndarray, valid: np.ndarray, res: float, mode: str = "full") -> np.ndarray:
    """Return (rows, cols, n_features) float32. Window sizes are in pixels."""
    nb = img.shape[0]
    if nb >= 4:  # RGB + NIR (NAIP ordering)
        red, green, blue, nir = (np.nan_to_num(img[i]) for i in range(4))
        ndvi = (nir - red) / np.maximum(nir + red, 1e-6)
        brightness = (red + green + blue) / 3.0
    else:
        ndvi = None
        brightness = np.nan_to_num(img[0] if nb == 1 else img[:3].mean(axis=0))

    bright = stretch(brightness, valid)
    bright = np.where(valid, bright, 0).astype(np.float32)
    valid_f = valid.astype(np.float32)

    _, std_fine = local_stats(bright, valid_f, 3)    # about 3 pixels: edges and texture
    mean_coarse, std_coarse = local_stats(bright, valid_f, 9)  # about 9 pixels: context
    grad = ndimage.gaussian_gradient_magnitude(bright, sigma=1.0)

    if mode == "brightness":
        feats = [bright]  # no texture: tests whether canopy texture drives false built-up
    else:
        feats = [bright, mean_coarse, std_fine, std_coarse, grad]
    if ndvi is not None:
        feats.append(np.where(valid, ndvi, 0).astype(np.float32))
    X = np.stack(feats, axis=-1).astype(np.float32)
    X[~valid] = 0
    return X


# ---------------------------------------------------------------------------
# Training samples
# ---------------------------------------------------------------------------

def load_samples(path: str, crs: str) -> gpd.GeoDataFrame:
    g = gpd.read_file(path).to_crs(crs)
    if "class" not in g.columns:
        raise ValueError(f"{path} needs a 'class' field (1 = built-up, 0 = not built-up)")
    return g


def rasterize_labels(samples: gpd.GeoDataFrame, year: int, grid: Grid) -> np.ndarray | None:
    g = samples
    if "year" in g.columns:
        yrs = pd.to_numeric(g["year"], errors="coerce")
        g = g[yrs.isna() | (yrs == year)]
    g = g[g["class"].isin([0, 1])]
    if g.empty:
        return None
    return rasterize(
        ((geom, int(c)) for geom, c in zip(g.geometry, g["class"])),
        out_shape=grid.shape,
        transform=grid.transform,
        fill=NODATA,
        dtype="uint8",
    )


# ---------------------------------------------------------------------------
# Classification and cleaning
# ---------------------------------------------------------------------------

def fit_predict(X, valid, train_lab, val_lab, args, rng) -> tuple[np.ndarray, dict]:
    nf = X.shape[-1]
    Xf = X.reshape(-1, nf)
    yf = train_lab.ravel()
    tr = valid.ravel() & (yf != NODATA)

    idx_b = np.flatnonzero(tr & (yf == BUILT))
    idx_n = np.flatnonzero(tr & (yf == NOT_BUILT))
    if min(idx_b.size, idx_n.size) < 30:
        raise RuntimeError(
            f"Need at least 30 built-up and 30 not-built-up training pixels; "
            f"found {idx_b.size} and {idx_n.size}."
        )

    def pick(idx):
        return rng.choice(idx, min(args.samples, idx.size), replace=False)

    idx = np.concatenate([pick(idx_b), pick(idx_n)])
    Xtr, Xte, ytr, yte = train_test_split(
        Xf[idx], yf[idx], test_size=0.3, stratify=yf[idx], random_state=args.seed
    )
    rf = RandomForestClassifier(
        n_estimators=args.trees,
        min_samples_leaf=5,
        class_weight="balanced",
        n_jobs=-1,
        random_state=args.seed,
    )
    rf.fit(Xtr, ytr)
    p_te = rf.predict(Xte)
    metrics = {
        "training_pixels_built": int(idx_b.size),
        "training_pixels_not_built": int(idx_n.size),
        "split_accuracy": round(float(accuracy_score(yte, p_te)), 4),
        "split_kappa": round(float(cohen_kappa_score(yte, p_te)), 4),
        "note_split_accuracy": "Optimistic: pixels from the same polygons are spatially correlated.",
    }

    pred = np.full(Xf.shape[0], NODATA, np.uint8)
    vidx = np.flatnonzero(valid.ravel())
    for chunk in np.array_split(vidx, max(1, vidx.size // 1_000_000)):
        pred[chunk] = rf.predict(Xf[chunk])
    pred = pred.reshape(valid.shape)

    if val_lab is not None:
        vm = valid & (val_lab != NODATA)
        if vm.any():
            yt, yp = val_lab[vm], pred[vm]
            metrics["validation_n"] = int(vm.sum())
            metrics["validation_accuracy"] = round(float(accuracy_score(yt, yp)), 4)
            metrics["validation_kappa"] = round(float(cohen_kappa_score(yt, yp)), 4)
            metrics["validation_confusion_[not_built,built]"] = confusion_matrix(
                yt, yp, labels=[NOT_BUILT, BUILT]
            ).tolist()
    return pred, metrics


def clean_mask(pred: np.ndarray, res: float, min_patch_m2: float) -> np.ndarray:
    built = ndimage.binary_opening(pred == BUILT, structure=np.ones((3, 3), bool))
    min_px = math.ceil(min_patch_m2 / res**2)
    lab, n = ndimage.label(built)
    if n:
        sizes = np.bincount(lab.ravel())
        keep = sizes >= min_px
        keep[0] = False
        built = keep[lab]
    out = np.where(built, BUILT, NOT_BUILT).astype(np.uint8)
    out[pred == NODATA] = NODATA
    return out


# ---------------------------------------------------------------------------
# Sanborn fire-insurance sheets (colour rule, no training needed)
# ---------------------------------------------------------------------------

def sanborn_masks(path: str, grid: Grid) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Built-up from a coloured Sanborn sheet.

    Building fills are tinted (yellow, pink, green). Paper, lot lines, and text are
    near-neutral or dark, and the black background is very dark. The rule:
    saturation > 0.12, brightness > 140, and a channel spread > 25. A grid cell is
    built if building fill covers at least SANBORN_MIN_BUILT_SHARE of its sheet area.
    Returns (built_mask, observed, fill_share) on the grid. fill_share is the fraction
    of each cell covered by building fill, used for area-preserving totals.
    """
    from rasterio.warp import reproject

    with rasterio.open(path) as ds:
        rgb = ds.read([1, 2, 3]).astype(np.int16)
        src_tf, src_crs = ds.transform, ds.crs
    mx, mn = rgb.max(0), rgb.min(0)
    sat = (mx - mn) / np.maximum(mx, 1)
    sheet = ndimage.binary_opening(mx > 30, iterations=3)
    sheet = ndimage.binary_erosion(sheet, iterations=5)  # drop the sheet edge
    fill = (sat > 0.12) & (mx > 140) & ((mx - mn) > 25) & sheet
    fill = ndimage.binary_closing(fill, iterations=3)
    fill = ndimage.binary_fill_holes(fill)
    fill = ndimage.binary_opening(fill, iterations=2) & sheet

    def to_grid(arr):
        out = np.zeros(grid.shape, np.float32)
        reproject(
            arr.astype(np.float32), out,
            src_transform=src_tf, src_crs=src_crs,
            dst_transform=grid.transform, dst_crs=grid.crs,
            resampling=Resampling.average,
        )
        return out

    sheet_frac = to_grid(sheet)
    fill_frac = to_grid(fill)
    observed = (sheet_frac >= 0.5) & grid.inside
    built_share = fill_frac / np.maximum(sheet_frac, 1e-6)
    built = observed & (built_share >= SANBORN_MIN_BUILT_SHARE)
    return built, observed, fill_frac


def sanborn_epoch(path: str, grid: Grid):
    """Binary mask for the grid, plus area totals from fractional cover.

    Binary cells overstate or understate area depending on grid origin, so the reported
    built-up area is the sum of fill fractions times cell area. This is independent of
    the cell threshold and of where the grid starts.
    """
    built, observed, fill_frac = sanborn_masks(path, grid)
    cell_ha = grid.res**2 / 1e4
    masks = np.full(grid.shape, NODATA, np.uint8)
    masks[observed] = NOT_BUILT
    masks[built] = BUILT
    fractional_built_ha = float(fill_frac[grid.inside].sum() * cell_ha)
    metrics = {
        "method": "Sanborn colour rule (no training data)",
        "observed_ha": round(float(observed.sum() * cell_ha), 2),
        "built_ha": round(fractional_built_ha, 3),
        "built_cells_ha": round(float(built.sum() * cell_ha), 3),
    }
    print(f"[sanborn] observed {metrics['observed_ha']} ha, built (area from fill share) "
          f"{metrics['built_ha']} ha, built (binary cells) {metrics['built_cells_ha']} ha")
    return masks, observed, metrics


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def write_raster(path: Path, arr: np.ndarray, grid: Grid, nodata=NODATA) -> None:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=arr.shape[0],
        width=arr.shape[1],
        count=1,
        dtype=arr.dtype,
        crs=grid.crs,
        transform=grid.transform,
        nodata=nodata,
        compress="deflate",
    ) as dst:
        dst.write(arr, 1)


def expansion_categories(masks: dict, observed: dict, years: list, grid: Grid) -> tuple[np.ndarray, np.ndarray]:
    """Code = index of the earliest epoch in which a pixel was built-up (1 = earliest epoch).

    Coverage differs by epoch (a Sanborn sheet covers a few hectares, a frame about 2 km2),
    so a code means "first built-up detected in this epoch", not "new since the last epoch".
    Use observed_<year> coverage to judge whether an earlier epoch could have seen it.
    """
    first = np.zeros(grid.shape, np.uint8)
    for i in reversed(range(len(years))):  # earliest epoch written last, so it wins
        first[masks[years[i]] == BUILT] = i + 1

    all_observed = np.ones(grid.shape, bool)
    for y in years:
        all_observed &= observed[y]

    cat = first.copy()
    cat[(first == 0) & ~all_observed] = NODATA
    cat[~grid.inside] = NODATA

    count = np.zeros(grid.shape, np.uint8)
    for y in years:
        count += (masks[y] == BUILT).astype(np.uint8)
    count[~grid.inside] = NODATA
    return cat, count


def category_label(code: int, years: list) -> str:
    if code == 0:
        return "Not built-up in any observed epoch"
    if code == 1:
        return f"Built-up at earliest epoch ({years[0]})"
    return f"First built-up detected in {years[code - 1]}"


def write_zones(cat: np.ndarray, years: list, grid: Grid, path: Path) -> None:
    m = (cat >= 1) & (cat != NODATA)
    recs = [
        {"geometry": shape(geom), "code": int(val)}
        for geom, val in shapes(cat, mask=m, transform=grid.transform)
    ]
    if not recs:
        return
    gdf = gpd.GeoDataFrame(recs, geometry="geometry", crs=grid.crs).dissolve("code", as_index=False)
    gdf["label"] = gdf["code"].map(lambda c: category_label(c, years))
    gdf["first_detected"] = gdf["code"].map(lambda c: years[c - 1])
    gdf["area_ha"] = gdf.geometry.area / 1e4
    gdf.to_file(path, layer="expansion_zones", driver="GPKG")


def write_binary_vectors(masks: dict, years: list, grid: Grid, path: Path) -> None:
    for y in years:
        m = masks[y] == BUILT
        if not m.any():
            continue
        recs = [
            {"geometry": shape(geom)}
            for geom, _ in shapes(m.astype(np.uint8), mask=m, transform=grid.transform)
        ]
        gdf = gpd.GeoDataFrame(recs, geometry="geometry", crs=grid.crs).dissolve()
        gdf["year"] = y
        gdf["area_ha"] = gdf.geometry.area / 1e4
        gdf.to_file(path, layer=f"built_{y}", driver="GPKG")


def write_legend(years: list, path: Path) -> None:
    rows = [{"code": c, "label": category_label(c, years)} for c in range(0, len(years) + 1)]
    pd.DataFrame(rows).to_csv(path, index=False)


def write_summary(masks, observed, years, grid, metrics, out: Path) -> None:
    px_ha = grid.res**2 / 1e4
    study_ha = grid.inside.sum() * px_ha
    base_ha = None
    rows = []
    prev_year, prev_built = None, None
    for y in years:
        built = masks[y] == BUILT
        built_ha = metrics.get(y, {}).get("built_ha", built.sum() * px_ha)
        if base_ha is None:
            base_ha = built_ha
        row = {
            "year": y,
            "built_up_ha": round(built_ha, 2),
            "built_up_pct_of_study_area": round(100 * built_ha / study_ha, 2),
            "observed_ha": round(observed[y].sum() * px_ha, 2),
            "growth_pct_vs_first_epoch": round(100 * (built_ha - base_ha) / base_ha, 1) if base_ha else None,
        }
        if prev_year is None:
            row.update(net_change_ha=None, years_since_previous=None, rate_ha_per_year=None)
        else:
            change = built_ha - prev_built
            dy = y - prev_year
            row.update(
                net_change_ha=round(change, 2),
                years_since_previous=dy,
                rate_ha_per_year=round(change / dy, 2),
            )
        acc = metrics.get(y, {})
        row["split_accuracy"] = acc.get("split_accuracy")
        row["validation_accuracy"] = acc.get("validation_accuracy")
        rows.append(row)
        prev_year, prev_built = y, built_ha
    df = pd.DataFrame(rows)
    df.to_csv(out / "expansion_summary.csv", index=False)

    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(df["year"], df["built_up_ha"], marker="o", color="#1f4e79")
    ax.set_xlabel("Epoch (year)")
    ax.set_ylabel("Built-up area (ha)")
    ax.set_title("Munising built-up area, 1930 to present")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(out / "expansion_timeseries.png", dpi=200)
    plt.close(fig)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def parse_years(text: str) -> list[int]:
    return [int(t) for t in text.split(",") if t.strip()]


def process_epoch(year, sources, grid, training, validation, args, rng):
    img, filled = mosaic_to_grid(sources, grid)
    valid = filled & grid.inside
    cover = valid.sum() / max(grid.inside.sum(), 1)
    print(f"[{year}] imagery covers {cover:.1%} of study area")
    if valid.sum() == 0:
        raise RuntimeError(f"[{year}] no imagery overlaps the study area")
    if cover < 0.9:
        print(f"[{year}] WARNING: less than 90% coverage; unobserved pixels will be no data.")

    X = make_features(img, valid, grid.res, args.features)
    train_lab = rasterize_labels(training, year, grid)
    if train_lab is None:
        raise RuntimeError(f"[{year}] no training polygons for this epoch (check the 'year' field)")
    val_lab = rasterize_labels(validation, year, grid) if validation is not None else None

    pred, metrics = fit_predict(X, valid, train_lab, val_lab, args, rng)
    masks = clean_mask(pred, grid.res, args.min_patch_m2)
    masks[~valid] = NODATA
    print(f"[{year}] split accuracy {metrics['split_accuracy']}"
          + (f", validation accuracy {metrics['validation_accuracy']}" if "validation_accuracy" in metrics else ""))
    return masks, valid, metrics


def run(args) -> None:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(args.seed)

    boundary = load_boundary(args.boundary, args.extent)
    grid = make_grid(boundary, args.resolution, args.crs)
    training = load_samples(args.training, grid.crs) if args.training else None
    validation = load_samples(args.validation, grid.crs) if args.validation else None

    sanborn: dict[int, str] = {}
    for spec in args.sanborn:
        year, _, path = spec.partition("=")
        if not path:
            raise ValueError(f"--sanborn must look like YEAR=PATH, got {spec!r}")
        sanborn[int(year)] = path

    epochs: dict[int, list[str]] = {}
    for spec in args.source:
        year, _, path = spec.partition("=")
        if not path:
            raise ValueError(f"--source must look like YEAR=PATH, got {spec!r}")
        epochs.setdefault(int(year), []).append(path)
    if args.naip:
        bounds = boundary.to_crs(4326).total_bounds
        for y in parse_years(args.naip):
            hrefs = naip_hrefs(y, bounds)
            if hrefs:
                epochs.setdefault(y, []).extend(hrefs)
    if not epochs and not sanborn:
        raise ValueError("No epochs. Give --source, --naip, and/or --sanborn.")
    if epochs and training is None:
        raise ValueError("Imagery epochs need --training polygons.")

    years = sorted(set(epochs) | set(sanborn))
    print(f"Epochs: {years}")

    masks, observed, metrics = {}, {}, {}
    for y in years:
        if y in sanborn:
            m, valid, met = sanborn_epoch(sanborn[y], grid)
        else:
            m, valid, met = process_epoch(y, epochs[y], grid, training, validation, args, rng)
        masks[y], observed[y], metrics[y] = m, valid, met
        write_raster(out / f"built_{y}.tif", m, grid)

    cat, count = expansion_categories(masks, observed, years, grid)
    write_raster(out / "expansion_categories.tif", cat, grid)
    write_raster(out / "built_count.tif", count, grid)
    write_legend(years, out / "expansion_categories.csv")

    gpkg = out / "built_vectors.gpkg"
    if gpkg.exists():
        gpkg.unlink()
    write_binary_vectors(masks, years, grid, gpkg)
    write_zones(cat, years, grid, out / "expansion_zones.gpkg")

    write_summary(masks, observed, years, grid, metrics, out)
    with open(out / "accuracy.json", "w") as fh:
        json.dump({str(k): v for k, v in metrics.items()}, fh, indent=2, default=str)

    print(f"Done. Outputs written to {out.resolve()}")


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Munising built-up expansion time series.")
    p.add_argument("--source", action="append", default=[], metavar="YEAR=PATH",
                   help="Georeferenced historical image. Repeat per epoch, e.g. --source 1930=scans/1930.tif")
    p.add_argument("--naip", metavar="YEARS",
                   help="Comma-separated NAIP years to pull from Earth Search, e.g. 2004,2009,2015,2019,2023")
    p.add_argument("--sanborn", action="append", default=[], metavar="YEAR=PATH",
                   help="Coloured Sanborn sheet, classified by colour rule (no training). Repeatable.")
    p.add_argument("--training", help="Training polygons (class, optional year). Needed for imagery epochs.")
    p.add_argument("--validation", help="Independent validation polygons (same schema).")
    p.add_argument("--boundary", help="Study-area polygon file. Omit to fetch from TIGER.")
    p.add_argument("--extent", choices=["both", "city"], default="both",
                   help="Without --boundary: both = city + township, city = city boundary only.")
    p.add_argument("--crs", default=DEFAULT_CRS, help="Working CRS (default UTM 16N).")
    p.add_argument("--resolution", type=float, default=2.0, help="Pixel size in metres on the common grid.")
    p.add_argument("--min-patch-m2", type=float, default=100.0, help="Drop built-up patches smaller than this.")
    p.add_argument("--samples", type=int, default=20000, help="Max training pixels per class per epoch.")
    p.add_argument("--trees", type=int, default=200, help="Random Forest trees.")
    p.add_argument("--features", choices=["full", "brightness"], default="full",
                   help="full: brightness, texture, gradient. brightness: stretched brightness only.")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", default="munising_expansion_outputs")
    return p.parse_args(argv)


def main(argv=None) -> None:
    run(parse_args(argv))


if __name__ == "__main__":
    main()
