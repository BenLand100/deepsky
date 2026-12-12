#!/bin/bash
set -euo pipefail

# Optional local config (gitignored): set DEPLOY_DIR, GA_MEASUREMENT_ID, GA_ALLOWED_HOSTS
if [[ -f deploy.env ]]; then
  # shellcheck disable=SC1091
  source deploy.env
fi

DEPLOY_DIR="${DEPLOY_DIR:-/var/lib/deepsky}"
GA_MEASUREMENT_ID="${GA_MEASUREMENT_ID:-}"
GA_ALLOWED_HOSTS="${GA_ALLOWED_HOSTS:-}"

mkdir -p "$DEPLOY_DIR"

ASSETS=(live_images.csv dso_catalog.json sky_tiles images medium thumbs thumbs_sm patches)
if [[ -f starmap.jpg ]]; then
  ASSETS+=(starmap.jpg)
fi

rsync -aP --delete --exclude 'index.html' --exclude 'index.html.tmp' "${ASSETS[@]}" "$DEPLOY_DIR/"

TMP_HTML="$DEPLOY_DIR/index.html.tmp"
if [[ -n "$GA_MEASUREMENT_ID" ]]; then
  sed \
    -e "s|<meta name=\"ga-measurement-id\" content=\"[^\"]*\">|<meta name=\"ga-measurement-id\" content=\"${GA_MEASUREMENT_ID}\">|" \
    -e "s|<meta name=\"ga-allowed-hosts\" content=\"[^\"]*\">|<meta name=\"ga-allowed-hosts\" content=\"${GA_ALLOWED_HOSTS}\">|" \
    deepsky.html > "$TMP_HTML"
else
  cp deepsky.html "$TMP_HTML"
fi
mv -f "$TMP_HTML" "$DEPLOY_DIR/index.html"
