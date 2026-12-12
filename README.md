# Deep Sky

This is a single-page gallery for Deep Sky images that displays the images on a celestial sphere, allowing the viewer to navigate interactively and appreciate relative sizes of images.
It is based on Three.js in realtime and leverages local `solve-field` or Astrometry.net for platesolving.
See [https://ben.land/deepsky/](https://ben.land/deepsky/) for a live demo.

## Quick Start / Bootstrapping

To stand up your own instance from a fresh clone:

1. **Install Python dependencies** (and optionally local `astrometry.net` + index files if you want local solving instead of `--api-key`):
   ```bash
   pip install -r requirements.txt
   # Optional for local platesolving (Debian/Ubuntu):
   # sudo apt install astrometry.net astrometry-data-tycho2
   ```
2. **Add a sky background** from [NASA SVS #4851](https://svs.gsfc.nasa.gov/4851/):
   - *Fast setup*: download a JPEG star map (`starmap_2020_8k.jpg` or `16k`) and save it as `starmap.jpg` in the repo root.
   - *Full 64k progressive zoom*: download `starmap_2020_64k.exr` and run `./build_sky_tiles.py` (see below).
3. **Build the Deep Sky Object overlay catalog** (pure Python stdlib, auto-downloads OpenNGC + Sharpless if not installed locally):
   ```bash
   ./build_dso_catalog.py
   ```
4. **Add your first image** (auto-creates `images/`, `wcs/`, `patches/`, `thumbs/`, `thumbs_sm/`, `medium/`, and `live_images.csv`):
   ```bash
   ./add_image.py path/to/image.jpg
   # Or via Astrometry.net API without local solve-field:
   ./add_image.py --api-key <key> path/to/image.jpg
   ```
5. **Preview locally**:
   ```bash
   python3 -m http.server
   # Open http://localhost:8000/deepsky.html
   ```
6. **Customize site metadata** (optional): edit the `<title>`, canonical/OpenGraph tags, copyright, and help text in `deepsky.html` for your own site.

## Performance & Progressive Zoom

The client uses frustum-aware lazy loading and multi-resolution progressive zoom to keep initial load fast and GPU memory bounded with purely static hosting:

- **Progressive 64k Sky Background (`sky_tiles/`)**: Streams a 6-level WebP tile pyramid (`2048×1024` base up to `65536×32768`) generated from NASA SVS's 64k EXR star map, loading only the visible tiles for the current FOV (with automatic fallback to `starmap.jpg` if `sky_tiles/` is absent).
- **Frustum & Scale-Based Patch LOD**: Renders placeholder outlines immediately from `live_images.csv`, then lazily loads curved WCS patch meshes (`patches/`) and progresses patch textures from `thumbs_sm/` (`256px` WebP) → `thumbs/` (`1024px` JPEG) → `medium/` (`2048px` WebP) → full-res `images/` as you zoom in, with LRU texture eviction.
- **Progressive Lightbox & Permalinks**: Opens immediately with the cached thumbnail, swaps in `medium/` (`2048px` WebP), and loads the full-resolution original when zooming past `2×` or clicking the resolution badge. Sky views (`#v=...`), gallery filters (`#gallery&...`), and individual 2D lightbox views (`#img=...`, optional `&dso=1`) are directly linkable via URL hash.
- **Deep Sky Object Overlays (`dso_catalog.json`)**: Toggleable galaxy, nebula, and star-cluster annotations on both the 3D sky map (default on, filtered to objects near your photographed images) and the 2D lightbox (default off, projected directly onto each image's WCS patch grid).

## Adding Images

Each image's derived assets are generated per-image and additively — no bundle or atlas rebuild is required.

Use `add_image.py` to platesolve an image, generate its WCS, curved patch JSON, and multi-resolution thumbnails (`thumbs/`, `thumbs_sm/`, `medium/`), and append (or update) it in `live_images.csv`:
```bash
./add_image.py path/to/image.jpg
```
By default `add_image.py` solves locally via `solve-field`; pass `--api-key <key>` (or `--api-fallback --api-key <key>`) to use Astrometry.net.

For batch ingestion from `./stage/` with automatic metadata extraction from Siril/PixInsight session folders, use `stage_add.py`:
```bash
./stage_add.py --api-fallback --api-key <key>
```

If migrating an existing catalog that only has `images/`, `thumbs/`, and `wcs/`, run the idempotent backfill script once to generate `thumbs_sm/`, `medium/`, and any missing `orientation_deg` entries in `live_images.csv`:
```bash
./backfill_assets.py
```

## Building the Progressive Sky Tile Pyramid

Download the 64k EXR star map (`starmap_2020_64k.exr`) from NASA SVS #4851 and run the one-time streaming tile builder:
```bash
./build_sky_tiles.py --input starmap_2020_64k.exr --out sky_tiles
```
This streams the EXR band-by-band in pure Python (`zlib` + `numpy` + `Pillow`) and writes `sky_tiles/base.webp`, `sky_tiles/L1`–`L5`, and `sky_tiles/meta.json`. Do not deploy the raw `.exr` file to your web host.

## Building the Deep Sky Object Overlay Catalog

Generate `dso_catalog.json` (galaxies, nebulae, and star clusters for both the 3D sky map and 2D lightbox annotations) using pure Python stdlib:
```bash
./build_dso_catalog.py
```
If KStars (`/usr/share/kstars/OpenNGC.kscat`) and Siril (`/usr/share/siril/catalogue/sh2.csv`) are installed locally it reads them directly; otherwise it automatically downloads the upstream OpenNGC and Sharpless CSVs (pass `--download` to always fetch upstream).

## Optional Google Analytics (GA4)

Google Analytics is **disabled by default** in `deepsky.html` so forks and local previews never load `gtag.js` or send hits. To enable it on your own deployment without committing your Measurement ID, create a gitignored `deploy.env` file:
```bash
DEPLOY_DIR=/var/lib/deepsky
GA_MEASUREMENT_ID=G-XXXXXXXXXX
GA_ALLOWED_HOSTS=example.com,www.example.com
```
`install.sh` stamps those values into the deployed `index.html` `<meta>` tags. When configured and served on an allowed host (and never on `localhost` / `127.0.0.1`), `deepsky.html` loads `gtag.js` lazily and sends clean custom events (`view_image`, `open_gallery`, `close_gallery`, `toggle_dso`, `load_full_res`, `share_link`, and debounced `filter_images`). Keep GA4's *"Include hash"* History Change option **off** so pan/zoom hash updates don't inflate pageviews.

## Hosting

You can preview locally with `python3 -m http.server` and open `http://localhost:8000/deepsky.html`, or sync the following static files to your host:
```
deepsky.html live_images.csv dso_catalog.json starmap.jpg sky_tiles images medium thumbs thumbs_sm patches
```
optionally renaming `deepsky.html` to `index.html` as desired (see `install.sh` for an `rsync` deployment script). No databases or backend services are required.

## Credits

Background image is from NASA/Goddard Space Flight Center Scientific Visualization Studio ([SVS 4851](https://svs.gsfc.nasa.gov/4851/)). Gaia DR2: ESA/Gaia/DPAC. Constellation figures based on those developed for the IAU by Alan MacRobert of Sky and Telescope magazine (Roger Sinnott and Rick Fienberg).

Deep sky object overlays use the [OpenNGC](https://github.com/mattiaverga/OpenNGC) database by Mattia Verga ([CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)) and the Sharpless H II catalog (S. Sharpless 1959, *ApJS* 4, 257) sourced via [Siril](https://siril.org/).
