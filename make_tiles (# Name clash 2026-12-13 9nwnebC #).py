"""Cut georeferenced Sanborn sheets (EPSG:3857 GeoTIFFs) into transparent XYZ tiles, one folder per year.
Usage: python3 make_tiles.py <sheet_folder> <out_folder> [minzoom] [maxzoom]
Sheets are found by filename prefix (1897*.tif, 1906*.tif, 1917*.tif). Black (0,0,0) scan margins become transparent."""
import sys, os, glob, math
from multiprocessing import Pool
import numpy as np, rasterio
from rasterio.vrt import WarpedVRT
from rasterio.windows import from_bounds
from rasterio.enums import Resampling
from PIL import Image

SRC, OUT = sys.argv[1], sys.argv[2]
ZMIN = int(sys.argv[3]) if len(sys.argv) > 3 else 14
ZMAX = int(sys.argv[4]) if len(sys.argv) > 4 else 21
YEARS = os.environ.get('YEARS', '1897,1906,1917').split(',')
ORIGIN = 20037508.342789244

def tbounds(z, x, y):
    s = 2 * ORIGIN / 2 ** z
    return (-ORIGIN + x * s, ORIGIN - (y + 1) * s, -ORIGIN + (x + 1) * s, ORIGIN - y * s)

_cache = {}
def open_year(year):
    if year not in _cache:
        v = []
        for f in sorted(glob.glob(os.path.join(SRC, year + '*.tif'))):
            d = rasterio.open(f)
            w = WarpedVRT(d, src_nodata=0, nodata=0, add_alpha=True, resampling=Resampling.average,
                          warp_extras={'UNIFIED_SRC_NODATA': 'YES'})
            v.append((w, d.bounds))
        _cache[year] = v
    return _cache[year]

def do_tile(a):
    year, z, x, y = a
    b = tbounds(z, x, y)
    rgba = np.zeros((4, 256, 256), np.uint8)
    for w, bb in open_year(year):
        if bb.right <= b[0] or bb.left >= b[2] or bb.top <= b[1] or bb.bottom >= b[3]:
            continue
        il, ib, ir, it = max(b[0], bb.left), max(b[1], bb.bottom), min(b[2], bb.right), min(b[3], bb.top)
        res = (b[2] - b[0]) / 256
        c0, c1 = int(round((il - b[0]) / res)), int(round((ir - b[0]) / res))
        r0, r1 = int(round((b[3] - it) / res)), int(round((b[3] - ib) / res))
        if c1 <= c0 or r1 <= r0:
            continue
        win = from_bounds(il, ib, ir, it, transform=w.transform)
        t = w.read(window=win, out_shape=(4, r1 - r0, c1 - c0), resampling=Resampling.average)
        m = t[3] > 0
        sub = rgba[:, r0:r1, c0:c1]
        sub[:, m] = t[:, m]
    if rgba[3].max() == 0:
        return 0
    p = os.path.join(OUT, year, str(z), str(x))
    os.makedirs(p, exist_ok=True)
    Image.fromarray(rgba.transpose(1, 2, 0), 'RGBA').save(os.path.join(p, f'{y}.webp'), quality=82, method=4)
    return 1

def tiles_for(year):
    files = sorted(glob.glob(os.path.join(SRC, year + '*.tif')))
    for z in range(ZMIN, ZMAX + 1):
        s = 2 * ORIGIN / 2 ** z
        seen = set()
        for f in files:
            with rasterio.open(f) as d:
                l, bt, r, tp = d.bounds
            for x in range(int((l + ORIGIN) // s), int((r + ORIGIN) // s) + 1):
                for y in range(int((ORIGIN - tp) // s), int((ORIGIN - bt) // s) + 1):
                    seen.add((x, y))
        for x, y in sorted(seen):
            yield (year, z, x, y)

if __name__ == '__main__':
    for yr in YEARS:
        jobs = list(tiles_for(yr))
        print(yr, len(jobs), 'candidate tiles', flush=True)
        n = 0
        with Pool(4) as p:
            for i, r in enumerate(p.imap_unordered(do_tile, jobs, chunksize=8)):
                n += r
                if i % 500 == 0:
                    print(yr, i, '/', len(jobs), flush=True)
        print(yr, 'done, tiles written:', n, flush=True)
