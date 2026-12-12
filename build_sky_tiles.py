#!/usr/bin/env python3
"""
Build a progressive equirectangular WebP tile pyramid (sky_tiles/) from
a scanline ZIP-compressed float16 EXR sky map (e.g. starmap_2020_64k.exr).

Levels generated (tile_size = 1024):
  L0: sky_tiles/base.webp   (2048 x 1024 monolithic base sphere)
  L1: sky_tiles/L1/x_y.webp (4 x 2   ->  4096 x  2048)
  L2: sky_tiles/L2/x_y.webp (8 x 4   ->  8192 x  4096)
  L3: sky_tiles/L3/x_y.webp (16 x 8  -> 16384 x  8192)
  L4: sky_tiles/L4/x_y.webp (32 x 16 -> 32768 x 16384)
  L5: sky_tiles/L5/x_y.webp (64 x 32 -> 65536 x 32768)

Streams the EXR in 1024-scanline strips so peak RAM stays ~1-2 GB.
Downsamples in linear float32 space before tone mapping to sRGB.
"""

import argparse
import json
import os
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image


def parse_exr_header(f):
    magic, version = struct.unpack("<II", f.read(8))
    if magic != 0x01312F76:
        raise ValueError(f"Not an OpenEXR file (magic={hex(magic)})")
    if version & 0x200:
        raise ValueError("Tiled EXR not supported by this streaming reader")

    x_min = y_min = x_max = y_max = 0
    channels = []
    compression = None

    while True:
        name = bytearray()
        while True:
            c = f.read(1)
            if not c or c == b"\x00":
                break
            name.extend(c)
        if not name:
            break
        atype = bytearray()
        while True:
            c = f.read(1)
            if not c or c == b"\x00":
                break
            atype.extend(c)
        size = struct.unpack("<I", f.read(4))[0]
        val = f.read(size)

        if name == b"dataWindow":
            x_min, y_min, x_max, y_max = struct.unpack("<4i", val)
        elif name == b"compression":
            compression = val[0]
        elif name == b"channels":
            pos = 0
            while pos < len(val) and val[pos] != 0:
                end = val.index(0, pos)
                cname = val[pos:end].decode("ascii")
                ptype = struct.unpack("<I", val[end + 1 : end + 5])[0]
                channels.append((cname, ptype))
                pos = end + 17

    if compression != 3:
        raise ValueError(f"Expected ZIP (3) compression, got {compression}")

    width = x_max - x_min + 1
    height = y_max - y_min + 1
    n_blocks = (height + 15) // 16
    offsets = struct.unpack(f"<{n_blocks}Q", f.read(8 * n_blocks))

    # Determine RGB channel order (EXR stores channels alphabetically: B, G, R)
    chan_names = [c[0] for c in channels]
    r_idx = chan_names.index("R")
    g_idx = chan_names.index("G")
    b_idx = chan_names.index("B")
    return width, height, offsets, len(channels), (r_idx, g_idx, b_idx)


def decode_zip_block(raw_compressed, width, height, by, n_chans, rgb_idx):
    raw = zlib.decompress(raw_compressed)
    d = np.frombuffer(raw, dtype=np.uint8).astype(np.int32)
    d[1:] -= 128
    arr = (np.cumsum(d) & 0xFF).astype(np.uint8)

    half = (len(arr) + 1) // 2
    out = np.empty_like(arr)
    out[0::2] = arr[:half]
    out[1::2] = arr[half:]

    n_lines = min(16, height - by)
    block = np.frombuffer(out.tobytes(), dtype="<f2").reshape(n_lines, n_chans, width)
    # Reorder to (n_lines, width, 3) float32 in R, G, B order
    r_i, g_i, b_i = rgb_idx
    rgb = np.stack((block[:, r_i, :], block[:, g_i, :], block[:, b_i, :]), axis=-1)
    return rgb.astype(np.float32)


def read_strip(exr_path, width, height, offsets, n_chans, rgb_idx, y0, strip_h, pool):
    b0 = y0 // 16
    b1 = min(len(offsets), (y0 + strip_h + 15) // 16)
    compressed_blocks = []
    with open(exr_path, "rb") as f:
        for b in range(b0, b1):
            f.seek(offsets[b])
            by, psize = struct.unpack("<ii", f.read(8))
            compressed_blocks.append((by, f.read(psize)))

    futures = [
        pool.submit(decode_zip_block, comp, width, height, by, n_chans, rgb_idx)
        for by, comp in compressed_blocks
    ]
    blocks = [fut.result() for fut in futures]
    return np.concatenate(blocks, axis=0)


def linear_to_u8(linear_rgb, gain=1.15, gamma=2.2):
    # Match NASA SVS starmap.jpg brightness & Milky Way glow
    scaled = np.clip(linear_rgb * gain, 0.0, 1.0)
    encoded = np.power(scaled, 1.0 / gamma)
    return (encoded * 255.0 + 0.5).astype(np.uint8)


def downsample_2x(arr):
    h, w, c = arr.shape
    return arr.reshape(h // 2, 2, w // 2, 2, c).mean(axis=(1, 3))


def save_webp(img_u8, path: Path, quality: int, method: int = 4):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.fromarray(img_u8, mode="RGB")
    im.save(path, "WEBP", quality=quality, method=method)


def emit_level_row(strip_lin, level, y_tile, out_dir: Path, tile_size: int, quality: int, gain: float, gamma: float, pool, resume: bool):
    cols = strip_lin.shape[1] // tile_size
    level_dir = out_dir / f"L{level}"
    level_dir.mkdir(parents=True, exist_ok=True)

    futs = []
    for x in range(cols):
        dst = level_dir / f"{x}_{y_tile}.webp"
        if resume and dst.exists():
            continue
        tile_lin = strip_lin[:, x * tile_size : (x + 1) * tile_size, :]
        tile_u8 = linear_to_u8(tile_lin, gain=gain, gamma=gamma)
        futs.append(pool.submit(save_webp, tile_u8, dst, quality))
    for fut in futs:
        fut.result()


def main():
    ap = argparse.ArgumentParser(description="Build progressive WebP sky tile pyramid from 64k EXR")
    ap.add_argument("--input", type=Path, default=Path("starmap_2020_64k.exr"), help="Input EXR file")
    ap.add_argument("--out", type=Path, default=Path("sky_tiles"), help="Output directory")
    ap.add_argument("--tile-size", type=int, default=1024, help="Tile width/height in px (default: 1024)")
    ap.add_argument("--max-level", type=int, default=5, choices=[1, 2, 3, 4, 5], help="Max zoom level (5=64k, 4=32k)")
    ap.add_argument("--quality", type=int, default=82, help="WebP quality (default: 82)")
    ap.add_argument("--gain", type=float, default=1.15, help="Linear exposure gain (default: 1.15)")
    ap.add_argument("--gamma", type=float, default=2.2, help="Display gamma (default: 2.2)")
    ap.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 4), help="Worker threads")
    ap.add_argument("--resume", action="store_true", help="Skip tiles that already exist")
    args = ap.parse_args()

    t0 = time.time()
    with open(args.input, "rb") as f:
        width, height, offsets, n_chans, rgb_idx = parse_exr_header(f)

    tile_size = args.tile_size
    if width != 65536 or height != 32768:
        raise ValueError(f"Expected 65536x32768 EXR, got {width}x{height}")

    print(f"Input: {args.input} ({width}x{height}), max_level=L{args.max_level}, workers={args.workers}")
    args.out.mkdir(parents=True, exist_ok=True)

    # Buffers for accumulating half-height rows into full tile-height strips at coarser levels
    # level -> (half_strip or None, next_y_tile)
    pending = {lvl: None for lvl in range(1, 5)}
    y_counts = {lvl: 0 for lvl in range(1, 5)}
    l1_rows = []  # collect L1 (2 rows of 1024 x 4096) to build L0 base.webp (2048 x 1024)

    n_strips = height // tile_size  # 32 strips of 1024 scanlines

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for y5 in range(n_strips):
            ts = time.time()
            strip5 = read_strip(
                args.input, width, height, offsets, n_chans, rgb_idx,
                y5 * tile_size, tile_size, pool
            )
            if args.max_level >= 5:
                emit_level_row(strip5, 5, y5, args.out, tile_size, args.quality, args.gain, args.gamma, pool, args.resume)

            # Cascade down L4 -> L3 -> L2 -> L1
            cur = downsample_2x(strip5)
            del strip5

            for lvl in (4, 3, 2, 1):
                if pending[lvl] is None:
                    pending[lvl] = cur
                    break
                full_strip = np.concatenate((pending[lvl], cur), axis=0)
                pending[lvl] = None
                y_idx = y_counts[lvl]
                y_counts[lvl] += 1

                if args.max_level >= lvl:
                    emit_level_row(full_strip, lvl, y_idx, args.out, tile_size, args.quality, args.gain, args.gamma, pool, args.resume)

                if lvl == 1:
                    l1_rows.append(downsample_2x(full_strip))
                    del full_strip
                else:
                    cur = downsample_2x(full_strip)
                    del full_strip

            elapsed = time.time() - t0
            print(f"Strip {y5 + 1:2d}/{n_strips} done ({time.time() - ts:.1f}s, total {elapsed:.1f}s)", flush=True)

        # Build L0 base.webp (2048 x 1024)
        base_lin = np.concatenate(l1_rows, axis=0)
        base_u8 = linear_to_u8(base_lin, gain=args.gain, gamma=args.gamma)
        base_path = args.out / "base.webp"
        save_webp(base_u8, base_path, quality=88, method=6)
        print(f"Wrote {base_path} ({base_u8.shape[1]}x{base_u8.shape[0]}, {base_path.stat().st_size / 1024:.1f} KB)")

    levels_meta = []
    for lvl in range(1, args.max_level + 1):
        cols = 2 ** (lvl + 1)
        rows = 2 ** lvl
        levels_meta.append({
            "level": lvl,
            "cols": cols,
            "rows": rows,
            "width": cols * tile_size,
            "height": rows * tile_size,
        })

    meta = {
        "tileSize": tile_size,
        "base": "base.webp",
        "maxLevel": args.max_level,
        "format": "webp",
        "levels": levels_meta,
    }
    meta_path = args.out / "meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Done in {time.time() - t0:.1f}s -> {meta_path}")


if __name__ == "__main__":
    main()
