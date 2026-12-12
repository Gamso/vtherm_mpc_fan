#!/bin/bash
#
# Install the Versatile Thermostat dashboard into the dev Home Assistant config.
#
# The dashboard (https://github.com/bontiv/vtherm_dashboard) loads the UI plugin
# this integration declares (dashboard.py). Installed from its release archive,
# as HACS does (`zip_release`): the repository itself carries no built frontend.
# Pick a release with:
#   DASHBOARD_TAG=v0.4.0 ./scripts/install_vtherm_dashboard.sh
#
# It requires Versatile Thermostat >= 10.6.6 and vtherm_api >= 0.13.1: refresh an
# older VTherm checkout with ./scripts/install_vtherm.sh.

set -e

DASHBOARD_TAG="${DASHBOARD_TAG:-latest}"
DASHBOARD_REPO="${DASHBOARD_REPO:-bontiv/vtherm_dashboard}"

cd "$(dirname "$0")/.."
ROOT="${PWD}"
CACHE="${ROOT}/.vtherm_dashboard_src"
TARGET="${ROOT}/config/custom_components/vtherm_dashboard"

if [ "${DASHBOARD_TAG}" = "latest" ]; then
    URL="https://github.com/${DASHBOARD_REPO}/releases/latest/download/vtherm_dashboard.zip"
else
    URL="https://github.com/${DASHBOARD_REPO}/releases/download/${DASHBOARD_TAG}/vtherm_dashboard.zip"
fi

echo "Downloading the VTherm dashboard (${DASHBOARD_TAG})..."
rm -rf "${CACHE}"
mkdir -p "${CACHE}"
curl -fsSL "${URL}" -o "${CACHE}/vtherm_dashboard.zip"
# The archive has manifest.json at its root.
python3 -m zipfile -e "${CACHE}/vtherm_dashboard.zip" "${CACHE}/vtherm_dashboard"

mkdir -p "${ROOT}/config/custom_components"
rm -rf "${TARGET}"
ln -s "${CACHE}/vtherm_dashboard" "${TARGET}"

# As for VTherm: Home Assistant does not install the requirements of an
# integration dropped in by hand.
python3 - "${CACHE}/vtherm_dashboard/manifest.json" <<'PY'
import json
import subprocess
import sys

manifest = json.load(open(sys.argv[1], encoding="utf-8"))
requirements = manifest.get("requirements", [])
if requirements:
    print("  ->", ", ".join(requirements))
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *requirements])
print(f"VTherm dashboard {manifest['version']} installed at config/custom_components/vtherm_dashboard")
PY
