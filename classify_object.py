#!/usr/bin/env python3
"""Classify deep-sky images into fine-grained astronomical object types.

Uses upstream OpenNGC CSVs (NGC.csv + addendum.csv, cached locally under
.cache/openngc/) for exact nebula subtypes and galaxy Hubble morphology, with
graceful offline fallback to dso_catalog.json plus catalog-prefix, common-name,
and coordinate matching.

Can be imported by add_image.py / stage_add.py or run directly to backfill
the `object_type` column in live_images.csv:

    python3 classify_object.py --dry-run
    python3 classify_object.py --backfill
"""

import argparse
import csv
import io
import json
import math
import re
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / ".cache" / "openngc"
DSO_CATALOG_PATH = BASE_DIR / "dso_catalog.json"
DEFAULT_CSV_PATH = BASE_DIR / "live_images.csv"

OPENNGC_URLS = {
    "NGC.csv": "https://raw.githubusercontent.com/mattiaverga/OpenNGC/master/database_files/NGC.csv",
    "addendum.csv": "https://raw.githubusercontent.com/mattiaverga/OpenNGC/master/database_files/addendum.csv",
}

# Canonical object type ordering for deterministic multi-type strings
TYPE_ORDER = [
    "Spiral Galaxy",
    "Interacting / Peculiar Galaxy",
    "Galaxy Group / Pair",
    "Elliptical Galaxy",
    "Lenticular Galaxy",
    "Irregular Galaxy",
    "Emission Nebula",
    "Reflection Nebula",
    "Dark Nebula",
    "Planetary Nebula",
    "Supernova Remnant",
    "Globular Cluster",
    "Open Cluster",
    "Supernova",
    "Widefield / Other",
]
_TYPE_RANK = {t: i for i, t in enumerate(TYPE_ORDER)}

# Curated astrophotography overrides where raw catalog types are too generic
# or miss dual-nature / famous interacting targets.
CATALOG_OVERRIDES = {
    # Dual-nature / reflection / dark nebulae
    "M45": ["Open Cluster", "Reflection Nebula"],
    "IC405": ["Emission Nebula", "Reflection Nebula"],
    "SH2-229": ["Emission Nebula", "Reflection Nebula"],
    "IC63": ["Reflection Nebula"],
    "SH2-185": ["Reflection Nebula"],
    "B33": ["Dark Nebula"],
    "M78": ["Reflection Nebula"],
    "NGC2068": ["Reflection Nebula"],
    "NGC7023": ["Reflection Nebula"],
    "NGC1333": ["Reflection Nebula"],
    "IC2118": ["Reflection Nebula"],
    # Supernova remnants often cataloged under Sharpless or generic Neb
    "SH2-103": ["Supernova Remnant"],
    "SH2-248": ["Supernova Remnant"],
    "IC443": ["Supernova Remnant"],
    "NGC6960": ["Supernova Remnant"],
    "NGC6992": ["Supernova Remnant"],
    "NGC6995": ["Supernova Remnant"],
    "M1": ["Supernova Remnant"],
    # Famous interacting / group galaxies
    "M51": ["Spiral Galaxy", "Interacting / Peculiar Galaxy"],
    "NGC5194": ["Spiral Galaxy", "Interacting / Peculiar Galaxy"],
    "NGC4038": ["Interacting / Peculiar Galaxy"],
    "NGC4039": ["Interacting / Peculiar Galaxy"],
    "NGC520": ["Interacting / Peculiar Galaxy"],
    "M82": ["Irregular Galaxy", "Interacting / Peculiar Galaxy"],
    "NGC3034": ["Irregular Galaxy", "Interacting / Peculiar Galaxy"],
    "HCG92": ["Galaxy Group / Pair"],
    "NGC7331": ["Spiral Galaxy", "Galaxy Group / Pair"],
    "NGC4631": ["Spiral Galaxy", "Galaxy Group / Pair"],
    "NGC691": ["Galaxy Group / Pair"],
}

# Fallback mapping from compact dso_catalog.json codes when OpenNGC CSVs are unavailable
DSO_COMPACT_TYPE_MAP = {
    "G": "Spiral Galaxy",
    "N": "Emission Nebula",
    "PN": "Planetary Nebula",
    "SNR": "Supernova Remnant",
    "OC": "Open Cluster",
    "GC": "Globular Cluster",
}


def norm_id(s: str) -> str:
    """Normalize a catalog ID like 'M 031' or 'NGC 0224' -> 'M31', 'NGC224'."""
    s = re.sub(r"\s+", "", (s or "").strip()).upper()
    m = re.match(r"^(NGC|IC|M)0*(\d+.*)$", s)
    if m:
        return f"{m.group(1)}{m.group(2)}"
    m = re.match(r"^SH2-0*(\d+.*)$", s)
    if m:
        return f"SH2-{m.group(1)}"
    m = re.match(r"^B0*(\d+.*)$", s)
    if m:
        return f"B{m.group(1)}"
    return s


def parse_hms_deg(s: str):
    if not s:
        return None
    parts = s.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        return None
    return (h + m / 60.0 + sec / 3600.0) * 15.0


def parse_dms_deg(s: str):
    if not s:
        return None
    s = s.strip()
    sign = -1.0 if s.startswith("-") else 1.0
    parts = s.lstrip("+-").split(":")
    if len(parts) != 3:
        return None
    try:
        d, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        return None
    return sign * (d + m / 60.0 + sec / 3600.0)


def ang_sep_deg(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    r1, d1 = math.radians(ra1), math.radians(dec1)
    r2, d2 = math.radians(ra2), math.radians(dec2)
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def map_openngc_type(raw_type: str, hubble: str = "") -> str | None:
    """Map OpenNGC Type + Hubble morphology to our fine-grained object type."""
    t = (raw_type or "").strip()
    h = (hubble or "").strip()
    hl = h.lower()

    if t == "PN":
        return "Planetary Nebula"
    if t == "SNR":
        return "Supernova Remnant"
    if t == "RfN":
        return "Reflection Nebula"
    if t == "DrkN":
        return "Dark Nebula"
    if t in ("HII", "EmN", "Neb", "Cl+N"):
        return "Emission Nebula"
    if t == "OCl":
        return "Open Cluster"
    if t == "GCl":
        return "Globular Cluster"
    if t in ("GPair", "GTrpl", "GGroup"):
        return "Galaxy Group / Pair"
    if t == "G":
        if "pec" in hl or "ring" in hl:
            return "Interacting / Peculiar Galaxy"
        if re.match(r"^e\b|^e\d|^e-", hl) or hl == "e":
            return "Elliptical Galaxy"
        if re.match(r"^s[ab]*0", hl):
            return "Lenticular Galaxy"
        if re.match(r"^i", hl):
            return "Irregular Galaxy"
        if re.match(r"^s", hl):
            return "Spiral Galaxy"
        return "Spiral Galaxy"
    return None


def download_openngc(cache_dir: Path = CACHE_DIR, force: bool = False) -> bool:
    """Download OpenNGC NGC.csv and addendum.csv into cache_dir. Returns True on success."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ok = True
    for fname, url in OPENNGC_URLS.items():
        dest = cache_dir / fname
        if dest.exists() and dest.stat().st_size > 0 and not force:
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "deepsky-classifier/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            dest.write_bytes(data)
        except Exception as e:
            print(f"Warning: could not download {url}: {e}")
            ok = False
    return ok


class ObjectClassifier:
    """Lookup-backed classifier for deep-sky targets."""

    def __init__(self, cache_dir: Path = CACHE_DIR, dso_catalog_path: Path = DSO_CATALOG_PATH, allow_download: bool = False):
        self.by_id: dict[str, str] = {}
        self.spatial: list[tuple[float, float, str, float, str]] = []  # (ra, dec, type, mag, id)

        if allow_download:
            download_openngc(cache_dir, force=False)

        loaded_openngc = self._load_openngc(cache_dir)
        self._load_dso_catalog(dso_catalog_path, fill_only=loaded_openngc)

    def _load_openngc(self, cache_dir: Path) -> bool:
        loaded = False
        for fname in ("NGC.csv", "addendum.csv"):
            p = cache_dir / fname
            if not p.exists():
                continue
            loaded = True
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f, delimiter=";")
                for r in reader:
                    obj_type = map_openngc_type(r.get("Type", ""), r.get("Hubble", ""))
                    if not obj_type:
                        continue
                    ids = []
                    raw_name = (r.get("Name") or "").strip()
                    if raw_name:
                        ids.append(norm_id(raw_name))
                    m_num = (r.get("M") or "").strip().lstrip("0")
                    if m_num:
                        ids.append(f"M{m_num}")
                    for col in ("NGC", "IC", "Identifiers"):
                        val = (r.get(col) or "").strip()
                        if val:
                            for part in val.split(","):
                                nid = norm_id(part)
                                if nid:
                                    ids.append(nid)
                    for nid in ids:
                        self.by_id.setdefault(nid, obj_type)

                    ra = parse_hms_deg(r.get("RA", ""))
                    dec = parse_dms_deg(r.get("Dec", ""))
                    if ra is not None and dec is not None:
                        mag = 99.0
                        for mcol in ("V-Mag", "B-Mag"):
                            try:
                                mv = float(r.get(mcol, ""))
                                if mv < 90:
                                    mag = mv
                                    break
                            except ValueError:
                                pass
                        primary_id = f"M{m_num}" if m_num else norm_id(raw_name)
                        self.spatial.append((ra, dec, obj_type, mag, primary_id))
        return loaded

    def _load_dso_catalog(self, path: Path, fill_only: bool = False):
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        for o in data.get("objects", []):
            raw_id, _name, compact_t, ra, dec, mag = o[0], o[1], o[2], o[3], o[4], o[5]
            obj_type = DSO_COMPACT_TYPE_MAP.get(compact_t)
            if not obj_type:
                continue
            nid = norm_id(raw_id)
            if nid:
                self.by_id.setdefault(nid, obj_type)
            if not fill_only and ra is not None and dec is not None:
                self.spatial.append((float(ra), float(dec), obj_type, float(mag) if mag is not None else 99.0, nid))

    def _classify_token(self, token: str) -> list[str]:
        nid = norm_id(token)
        if not nid:
            return []
        if nid in CATALOG_OVERRIDES:
            return list(CATALOG_OVERRIDES[nid])
        if nid in self.by_id:
            return [self.by_id[nid]]
        # Prefix-based rules for non-OpenNGC catalogs
        if re.match(r"^SN\d{4}", nid):
            return ["Supernova"]
        if re.match(r"^SH2-\d+", nid) or re.match(r"^LBN\d+", nid) or re.match(r"^RCW\d+", nid) or re.match(r"^GUM\d+", nid):
            return ["Emission Nebula"]
        if re.match(r"^B\d+", nid) or re.match(r"^LDN\d+", nid):
            return ["Dark Nebula"]
        if re.match(r"^VDB\d+", nid):
            return ["Reflection Nebula"]
        if re.match(r"^HCG\d+", nid) or re.match(r"^ACO\d+", nid):
            return ["Galaxy Group / Pair"]
        if re.match(r"^ARP\d+", nid) or re.match(r"^VV\d+", nid):
            return ["Interacting / Peculiar Galaxy"]
        if re.match(r"^PK\d+", nid) or re.match(r"^PN", nid):
            return ["Planetary Nebula"]
        return []

    def _classify_name(self, common_name: str) -> list[str]:
        s = (common_name or "").strip().lower()
        if not s:
            return []
        types = []
        if "meteor" in s or "big dipper" in s or "ursa major" in s or "constellation" in s:
            return ["Widefield / Other"]
        if "markarian" in s or "leo triplet" in s or "quintet" in s or "galaxy group" in s or "galaxies" in s or re.search(r"\bgroup\b", s):
            types.append("Galaxy Group / Pair")
        if "supernova" in s:
            types.append("Supernova")
        if "planetary" in s:
            types.append("Planetary Nebula")
        if "supernova remnant" in s or "veil" in s or "cygnus loop" in s or "jellyfish" in s or "crab nebula" in s:
            types.append("Supernova Remnant")
        if "globular" in s:
            types.append("Globular Cluster")
        if "open cluster" in s or "beehive" in s or "pleiades" in s:
            types.append("Open Cluster")
        if "horsehead" in s or "dark nebula" in s:
            types.append("Dark Nebula")
        if "reflection" in s:
            types.append("Reflection Nebula")
        return types

    def _classify_spatial(self, ra_deg: float, dec_deg: float, max_sep_deg: float = 0.5) -> list[str]:
        best = None
        for ra, dec, obj_type, mag, obj_id in self.spatial:
            if abs(dec - dec_deg) > max_sep_deg:
                continue
            sep = ang_sep_deg(ra_deg, dec_deg, ra, dec)
            if sep <= max_sep_deg:
                # Prefer bright, nearby catalog objects
                score = sep + max(0.0, mag - 6.0) * 0.02
                if best is None or score < best[0]:
                    best = (score, obj_id, obj_type)
        if best is None:
            return []
        _, obj_id, obj_type = best
        if obj_id in CATALOG_OVERRIDES:
            return list(CATALOG_OVERRIDES[obj_id])
        return [obj_type]

    def classify(
        self,
        catalog_identifier: str = "",
        common_name: str = "",
        ra_deg: float | None = None,
        dec_deg: float | None = None,
    ) -> str:
        """Return canonical '; '-separated object type label(s) for an image."""
        found: list[str] = []

        # 1. Explicit non-DSO / widefield common-name checks first
        cn_low = (common_name or "").strip().lower()
        if any(k in cn_low for k in ("meteor", "big dipper", "ursa major")):
            return "Widefield / Other"

        # 2. Classify each catalog_identifier token
        cid = (catalog_identifier or "").strip()
        tokens = [t.strip() for t in re.split(r"[/,]", cid) if t.strip()]
        for tok in tokens:
            found.extend(self._classify_token(tok))

        # Multiple galaxies in one frame (e.g. M81 / M82, M65 / M66 / NGC3628) -> also a Galaxy Group / Pair
        galaxy_tokens = 0
        for tok in tokens:
            tok_types = self._classify_token(tok)
            if any("Galaxy" in t for t in tok_types):
                galaxy_tokens += 1
        if galaxy_tokens >= 2 and "Galaxy Group / Pair" not in found:
            found.append("Galaxy Group / Pair")

        # 3. Supplement with common_name hints (e.g. Markarian's Chain, Leo Triplet, Supernova)
        if not found or any(k in cn_low for k in ("group", "triplet", "chain", "quintet", "supernova")):
            for t in self._classify_name(common_name):
                if t not in found:
                    found.append(t)

        # 4. Spatial fallback if still unclassified
        if not found and ra_deg is not None and dec_deg is not None:
            found.extend(self._classify_spatial(ra_deg, dec_deg))

        if not found:
            return "Widefield / Other"

        # Deduplicate and order canonically
        unique = sorted(set(found), key=lambda t: _TYPE_RANK.get(t, 999))
        return "; ".join(unique)


_DEFAULT_CLASSIFIER: ObjectClassifier | None = None


def classify_image(
    catalog_identifier: str = "",
    common_name: str = "",
    ra_deg: float | None = None,
    dec_deg: float | None = None,
    allow_download: bool = False,
) -> str:
    """Convenience function for add_image.py / stage_add.py."""
    global _DEFAULT_CLASSIFIER
    if _DEFAULT_CLASSIFIER is None:
        _DEFAULT_CLASSIFIER = ObjectClassifier(allow_download=allow_download)
    return _DEFAULT_CLASSIFIER.classify(
        catalog_identifier=catalog_identifier,
        common_name=common_name,
        ra_deg=ra_deg,
        dec_deg=dec_deg,
    )


def main():
    ap = argparse.ArgumentParser(description="Classify deep-sky images and optionally backfill live_images.csv")
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV_PATH, help="Path to live_images.csv")
    ap.add_argument("--download", action="store_true", help="Download/refresh upstream OpenNGC CSVs into .cache/openngc/")
    ap.add_argument("--backfill", action="store_true", help="Write object_type column into live_images.csv")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing non-empty object_type values during backfill")
    ap.add_argument("--dry-run", action="store_true", help="Print unique target classifications without modifying CSV")
    args = ap.parse_args()

    if args.download:
        download_openngc(CACHE_DIR, force=True)

    clf = ObjectClassifier(cache_dir=CACHE_DIR, dso_catalog_path=DSO_CATALOG_PATH, allow_download=False)

    with open(args.csv, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    if "object_type" not in fieldnames:
        fieldnames.append("object_type")

    summary: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}
    updated = 0

    for r in rows:
        existing = (r.get("object_type") or "").strip()
        if existing and not args.overwrite:
            ot = existing
        else:
            ra = float(r["center_ra_deg"]) if r.get("center_ra_deg") else None
            dec = float(r["center_dec_deg"]) if r.get("center_dec_deg") else None
            ot = clf.classify(
                catalog_identifier=r.get("catalog_identifier", ""),
                common_name=r.get("common_name", ""),
                ra_deg=ra,
                dec_deg=dec,
            )
            r["object_type"] = ot
            updated += 1
        summary[(r.get("catalog_identifier", "").strip(), r.get("common_name", "").strip())] = ot
        for part in ot.split(";"):
            p = part.strip()
            if p:
                counts[p] = counts.get(p, 0) + 1

    print("Object type distribution across images (multi-type images counted in each):")
    for t in TYPE_ORDER:
        if t in counts:
            print(f"  {counts[t]:3d}  {t}")
    for t, c in sorted(counts.items()):
        if t not in _TYPE_RANK:
            print(f"  {c:3d}  {t}")

    if args.dry_run or not args.backfill:
        print(f"\nUnique targets ({len(summary)}):")
        for (cid, cname), ot in sorted(summary.items()):
            print(f"  {cid or '(none)':22s} | {cname or '(none)':38s} -> {ot}")

    if args.backfill and not args.dry_run:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for r in rows:
                writer.writerow({k: r.get(k, "") for k in fieldnames})
        print(f"\nUpdated {updated} rows in {args.csv}")


if __name__ == "__main__":
    main()
