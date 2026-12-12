#!/usr/bin/env python3
"""Bootstrap compact static dso_catalog.json (galaxies, nebulae & star clusters)
from OpenNGC (CC-BY-SA-4.0) and the Sharpless H II catalog (via Siril).

By default, uses local KStars / Siril catalog files when available and falls back
to downloading the upstream OpenNGC and Siril CSVs directly. Pass --download to
always fetch fresh upstream files.
"""

import argparse
import csv
import io
import json
import math
import re
import sqlite3
import urllib.request
from pathlib import Path

DEFAULT_OPENNGC_KSCAT = Path("/usr/share/kstars/OpenNGC.kscat")
DEFAULT_SH2_CSV = Path("/usr/share/siril/catalogue/sh2.csv")
DEFAULT_OUT = Path(__file__).resolve().parent / "dso_catalog.json"

OPENNGC_CSV_URLS = [
    "https://raw.githubusercontent.com/mattiaverga/OpenNGC/master/database_files/NGC.csv",
    "https://raw.githubusercontent.com/mattiaverga/OpenNGC/master/database_files/addendum.csv",
]
SIRIL_SH2_URL = "https://gitlab.com/free-astro/siril/-/raw/master/data/catalogue/sh2.csv"

CATALOG_PREFIX_RE = re.compile(
    r"^(PGC|UGC|NGC|IC|MCG|CGCG|ESO|ARP|VV|HCG|Mrk|M\s*\d|2MASX|IRAS|HIP|HD|SAO|CED|LBN|LDN|Sh2|RCW|Gum|PK|PN|Abell|C\s*\d|Cr|Mel|Tr|St|Be|B\s*\d|MWSC|OCL|GCL|VDB|vdB|DG|GN|HH|LHA|Hen|Wray|Mink|K\s*\d|He\s*\d|J\s*\d)\b",
    re.IGNORECASE,
)

# KStars SQLite integer type codes -> compact overlay type
KSTARS_TYPE_MAP = {
    3: "OC",   # Open cluster
    4: "GC",   # Globular cluster
    5: "N",    # Diffuse / emission / reflection nebula
    6: "PN",   # Planetary nebula
    7: "SNR",  # Supernova remnant
    8: "G",    # Galaxy
    14: "G",   # Galaxy pair / group
}

# Upstream OpenNGC CSV string type codes -> compact overlay type
OPENNGC_CSV_TYPE_MAP = {
    "OCl": "OC",
    "GCl": "GC",
    "Cl+N": "N",
    "Neb": "N",
    "HII": "N",
    "RfN": "N",
    "EmN": "N",
    "PN": "PN",
    "SNR": "SNR",
    "G": "G",
    "GPair": "G",
    "GTrpl": "G",
    "GGroup": "G",
}

# Common astrophotography names missing or mis-ordered in OpenNGC
COMMON_NAME_OVERRIDES = {
    "IC 1805": "Heart Nebula",
    "IC 1848": "Soul Nebula",
    "IC 1795": "Fish Head Nebula",
    "IC 434": "Horsehead Nebula",
    "NGC 2024": "Flame Nebula",
    "NGC 2237": "Rosette Nebula",
    "NGC 2239": "Rosette Nebula",
    "NGC 281": "Pacman Nebula",
    "IC 1590": "Pacman Nebula",
    "Sh2-142": "Wizard Nebula",
    "NGC 7380": "Wizard Nebula",
    "IC 410": "Tadpole Nebula",
    "IC 63": "Ghost of Cassiopeia",
    "IC 2177": "Seagull Nebula",
    "NGC 2174": "Monkey Head Nebula",
    "NGC 2175": "Monkey Head Nebula",
    "NGC 2359": "Thor's Helmet",
    "IC 1396": "Elephant's Trunk Nebula",
    "IC 5070": "Pelican Nebula",
    "IC 5146": "Cocoon Nebula",
    "NGC 7635": "Bubble Nebula",
    "NGC 6888": "Crescent Nebula",
    "NGC 6960": "Western Veil Nebula",
    "NGC 6992": "Eastern Veil Nebula",
    "Sh2-101": "Tulip Nebula",
    "Sh2-103": "Cygnus Loop",
    "Sh2-132": "Lion Nebula",
    "Sh2-157": "Lobster Claw Nebula",
    "Sh2-261": "Lower's Nebula",
    "M 101": "Pinwheel Galaxy",
    "M 100": "Mirror Galaxy",
    "M 74": "Phantom Galaxy",
    "M 77": "Squid Galaxy",
    "NGC 5907": "Knife Edge Galaxy",
    "NGC 247": "Needle's Eye Galaxy",
    "NGC 3521": "Bubble Galaxy",
    "NGC 520": "Flying Ghost Galaxy",
    "NGC 7331": "Deer Lick Group",
}

# Sharpless IDs already represented by a primary OpenNGC nebula
SH2_SKIP = {
    "SH2-190", "SH2-199", "SH2-117", "SH2-220", "SH2-275", "SH2-277",
    "SH2-184", "SH2-252", "SH2-292", "SH2-298", "SH2-236", "SH2-185", "SH2-105",
}


def extract_common_name(long_name: str) -> str:
    if not long_name:
        return ""
    for part in long_name.split(","):
        s = part.strip()
        if not s:
            continue
        if CATALOG_PREFIX_RE.match(s):
            continue
        return s
    return ""


def norm_id(s: str) -> str:
    return re.sub(r"\s+", "", s or "").upper()


def format_catalog_name(raw: str) -> str:
    """Format 'NGC0224' -> 'NGC 224', 'IC1805' -> 'IC 1805', 'M031' -> 'M 31'."""
    m = re.match(r"^(NGC|IC|M)0*(\d+.*)$", (raw or "").strip(), re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()} {m.group(2)}"
    return (raw or "").strip()


def parse_hms_deg(s: str):
    if not s:
        return None
    parts = s.strip().split(":")
    if len(parts) != 3:
        return None
    h, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
    return (h + m / 60.0 + sec / 3600.0) * 15.0


def parse_dms_deg(s: str):
    if not s:
        return None
    s = s.strip()
    sign = -1.0 if s.startswith("-") else 1.0
    parts = s.lstrip("+-").split(":")
    if len(parts) != 3:
        return None
    d, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
    return sign * (d + m / 60.0 + sec / 3600.0)


def parse_float(s):
    if s is None or s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def ang_sep_deg(ra1, dec1, ra2, dec2):
    r1, d1 = math.radians(ra1), math.radians(dec1)
    r2, d2 = math.radians(ra2), math.radians(dec2)
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def fetch_text(url: str) -> str:
    print(f"Downloading {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "deepsky-catalog-builder/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def load_openngc_from_kscat(kscat_path: Path):
    con = sqlite3.connect(str(kscat_path))
    cur = con.cursor()
    objects, seen_ids, nebulae_coords = [], set(), []
    rows = cur.execute(
        """
        SELECT name, long_name, catalog_identifier, type, ra, dec,
               magnitude, major_axis, minor_axis, position_angle
        FROM cat
        WHERE type IN (3, 4, 5, 6, 7, 8, 14)
          AND ra IS NOT NULL AND dec IS NOT NULL
        """
    ).fetchall()

    for name, long_name, cat_id, typ, ra, dec, mag, maj, min_ax, pa in rows:
        t = KSTARS_TYPE_MAP[typ]
        common = COMMON_NAME_OVERRIDES.get(name, extract_common_name(long_name))

        seen_ids.add(norm_id(name))
        if cat_id:
            seen_ids.add(norm_id(cat_id))
        if long_name:
            for part in long_name.split(","):
                seen_ids.add(norm_id(part))

        ra_r = round(float(ra), 4)
        dec_r = round(float(dec), 4)
        mag_r = round(float(mag), 1) if mag is not None and mag < 90 else None
        maj_r = round(float(maj), 1) if maj is not None and maj > 0 else None
        min_r = round(float(min_ax), 1) if min_ax is not None and min_ax > 0 else None
        pa_r = int(round(float(pa))) if pa is not None else None

        objects.append([name, common, t, ra_r, dec_r, mag_r, maj_r, min_r, pa_r])
        if t in ("N", "PN", "SNR"):
            nebulae_coords.append((ra_r, dec_r))
    return objects, seen_ids, nebulae_coords


def load_openngc_from_csv_texts(csv_texts):
    objects, seen_ids, nebulae_coords = [], set(), []
    for text in csv_texts:
        reader = csv.DictReader(io.StringIO(text), delimiter=";")
        for r in reader:
            raw_type = (r.get("Type") or "").strip()
            t = OPENNGC_CSV_TYPE_MAP.get(raw_type)
            if not t:
                continue
            ra = parse_hms_deg(r.get("RA", ""))
            dec = parse_dms_deg(r.get("Dec", ""))
            if ra is None or dec is None:
                continue

            raw_name = (r.get("Name") or "").strip()
            m_num = (r.get("M") or "").strip().lstrip("0")
            disp_name = f"M {m_num}" if m_num else format_catalog_name(raw_name)

            common_raw = (r.get("Common names") or "").strip()
            common = COMMON_NAME_OVERRIDES.get(disp_name, extract_common_name(common_raw))

            seen_ids.add(norm_id(disp_name))
            seen_ids.add(norm_id(raw_name))
            seen_ids.add(norm_id(format_catalog_name(raw_name)))
            for alias_col in ("NGC", "IC", "Identifiers"):
                val = (r.get(alias_col) or "").strip()
                if val:
                    for part in val.split(","):
                        seen_ids.add(norm_id(part))

            v_mag = parse_float(r.get("V-Mag"))
            b_mag = parse_float(r.get("B-Mag"))
            mag = v_mag if v_mag is not None else b_mag
            maj = parse_float(r.get("MajAx"))
            min_ax = parse_float(r.get("MinAx"))
            pa = parse_float(r.get("PosAng"))

            ra_r = round(ra, 4)
            dec_r = round(dec, 4)
            mag_r = round(mag, 1) if mag is not None and mag < 90 else None
            maj_r = round(maj, 1) if maj is not None and maj > 0 else None
            min_r = round(min_ax, 1) if min_ax is not None and min_ax > 0 else None
            pa_r = int(round(pa)) if pa is not None else None

            objects.append([disp_name, common, t, ra_r, dec_r, mag_r, maj_r, min_r, pa_r])
            if t in ("N", "PN", "SNR"):
                nebulae_coords.append((ra_r, dec_r))
    return objects, seen_ids, nebulae_coords


def append_sharpless(sh2_text: str, objects, seen_ids, nebulae_coords) -> int:
    sh2_added = 0
    reader = csv.DictReader(io.StringIO(sh2_text))
    for r in reader:
        sh_name = (r.get("name") or "").strip()
        alias = (r.get("alias") or "").strip()
        if not sh_name:
            continue
        if norm_id(sh_name) in seen_ids or norm_id(sh_name) in SH2_SKIP:
            continue
        if alias and any(norm_id(a) in seen_ids for a in alias.split("/")):
            continue
        try:
            ra_r = round(float(r["ra"]), 4)
            dec_r = round(float(r["dec"]), 4)
        except (ValueError, KeyError):
            continue
        if any(
            abs(dec_r - nd) < 0.05 and ang_sep_deg(ra_r, dec_r, nr, nd) < 0.035
            for nr, nd in nebulae_coords
        ):
            continue
        sh_common = COMMON_NAME_OVERRIDES.get(sh_name, "")
        objects.append([sh_name, sh_common, "N", ra_r, dec_r, None, 15.0, None, None])
        nebulae_coords.append((ra_r, dec_r))
        sh2_added += 1
    return sh2_added


def main():
    ap = argparse.ArgumentParser(description="Build compact dso_catalog.json for deepsky.html")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output JSON path (default: dso_catalog.json)")
    ap.add_argument("--openngc", type=Path, default=DEFAULT_OPENNGC_KSCAT, help="Local OpenNGC .kscat SQLite path")
    ap.add_argument("--sh2", type=Path, default=DEFAULT_SH2_CSV, help="Local Siril sh2.csv path")
    ap.add_argument("--download", action="store_true", help="Download upstream OpenNGC & Siril CSVs instead of using local files")
    args = ap.parse_args()

    if not args.download and args.openngc.exists():
        print(f"Reading OpenNGC from {args.openngc}")
        objects, seen_ids, nebulae_coords = load_openngc_from_kscat(args.openngc)
    else:
        csv_texts = [fetch_text(u) for u in OPENNGC_CSV_URLS]
        objects, seen_ids, nebulae_coords = load_openngc_from_csv_texts(csv_texts)

    if not args.download and args.sh2.exists():
        print(f"Reading Sharpless catalog from {args.sh2}")
        sh2_text = args.sh2.read_text(encoding="utf-8")
    else:
        sh2_text = fetch_text(SIRIL_SH2_URL)
    sh2_added = append_sharpless(sh2_text, objects, seen_ids, nebulae_coords)

    # Sort by prominence so the most famous/brightest/largest objects appear first
    def sort_key(o):
        oid, common, t, ra, dec, mag, maj, min_ax, pa = o
        is_m = 0 if oid.startswith("M ") else 1
        is_neb = 0 if t in ("N", "SNR", "PN") else 1
        has_name = 0 if common else 1
        eff_mag = mag if mag is not None else (9.5 if t in ("N", "SNR") else 15.0)
        eff_maj = maj if maj is not None else 1.0
        score = eff_mag - 2.2 * math.log10(max(eff_maj, 0.5))
        if is_m == 0:
            score -= 6.0
        if has_name == 0:
            score -= 2.5
        if is_neb == 0 and eff_maj >= 15.0:
            score -= 2.0
        return (score, is_m, has_name, oid)

    objects.sort(key=sort_key)

    payload = {
        "fields": ["id", "name", "type", "ra", "dec", "mag", "maj", "min", "pa"],
        "objects": objects,
    }
    args.out.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    counts = {}
    for o in objects:
        counts[o[2]] = counts.get(o[2], 0) + 1
    size_kb = args.out.stat().st_size / 1024
    print(f"Wrote {args.out} ({len(objects)} objects, {size_kb:.1f} KB)")
    print(f"Breakdown: {counts} (Sharpless added: {sh2_added})")


if __name__ == "__main__":
    main()
