#!/usr/bin/env python3
"""
Idempotent one-time backfill for existing images in live_images.csv:
  - Generates missing thumbs_sm/<stem>.webp (256px WebP for 3D sky overview)
  - Generates missing medium/<stem>.webp    (2048px WebP for fast lightbox viewing)
  - Backfills missing orientation_deg values in live_images.csv from saved WCS files
"""

import argparse
import csv
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from astropy.io import fits
from astropy.wcs import WCS
from PIL import Image, ImageOps


def make_webp(src: Path, dst: Path, max_size: int, quality: int, method: int = 4):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        if max(im.width, im.height) > max_size:
            im.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        im.save(dst, "WEBP", quality=quality, method=method)


def process_image(src: Path, thumb_sm: Path, medium: Path, force: bool):
    did_sm = False
    did_med = False
    if force or not thumb_sm.exists():
        make_webp(src, thumb_sm, 256, 80)
        did_sm = True
    if force or not medium.exists():
        make_webp(src, medium, 2048, 86)
        did_med = True
    return src.name, did_sm, did_med


def main():
    ap = argparse.ArgumentParser(description="Backfill thumbs_sm/, medium/, and orientation_deg for existing images")
    ap.add_argument("--force", action="store_true", help="Regenerate existing WebP files")
    ap.add_argument("--workers", type=int, default=min(12, os.cpu_count() or 4), help="Worker threads")
    args = ap.parse_args()

    base = Path(__file__).resolve().parent
    csv_path = base / "live_images.csv"
    thumbs_sm_dir = base / "thumbs_sm"
    medium_dir = base / "medium"
    thumbs_sm_dir.mkdir(exist_ok=True)
    medium_dir.mkdir(exist_ok=True)

    with open(csv_path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames)
        rows = list(reader)

    t0 = time.time()
    # 1. Backfill missing orientation_deg from WCS
    ori_updated = 0
    for r in rows:
        if r.get("orientation_deg") or not r.get("saved_wcs_file"):
            continue
        wcs_path = base / r["saved_wcs_file"]
        if not wcs_path.exists():
            continue
        try:
            w = WCS(fits.getheader(str(wcs_path)))
            w_px = float(r.get("width_px") or 0)
            h_px = float(r.get("height_px") or 0)
            if w_px <= 0 or h_px <= 0:
                continue
            c0 = w.pixel_to_world(w_px / 2.0, h_px / 2.0)
            cy_up = w.pixel_to_world(w_px / 2.0, max(0.0, h_px / 2.0 - 10.0))
            ori = float((360.0 - c0.position_angle(cy_up).deg) % 360.0)
            r["orientation_deg"] = f"{ori:.6f}"
            ori_updated += 1
        except Exception as e:
            print(f"Warning: couldn't compute orientation for {r.get('file')}: {e}")

    if ori_updated:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        print(f"Backfilled orientation_deg for {ori_updated} rows in {csv_path.name}")

    # 2. Backfill thumbs_sm and medium WebPs
    tasks = []
    for r in rows:
        rel = r.get("file", "")
        if not rel:
            continue
        src = base / rel
        if not src.exists():
            continue
        stem = src.stem
        tasks.append((src, thumbs_sm_dir / f"{stem}.webp", medium_dir / f"{stem}.webp"))

    sm_count = 0
    med_count = 0
    errors = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(process_image, s, sm, med, args.force) for s, sm, med in tasks]
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                name, did_sm, did_med = fut.result()
                if did_sm:
                    sm_count += 1
                if did_med:
                    med_count += 1
            except Exception as e:
                errors += 1
                print(f"Error processing image: {e}")
            if i % 50 == 0 or i == len(tasks):
                print(f"Processed {i}/{len(tasks)} images ({time.time() - t0:.1f}s)", flush=True)

    print(f"Done in {time.time() - t0:.1f}s: generated {sm_count} thumbs_sm, {med_count} medium, {errors} errors")


if __name__ == "__main__":
    main()
