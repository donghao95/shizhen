#!/bin/bash
# Build the self-contained store FPK. Signing is the default.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${REPO}/dist"
sign_args=()
suffix=''
case "$#:${1:-}" in
    0:|1:--release) ;;
    1:--nosign) sign_args=(--nosign); suffix='-unsigned' ;;
    *) echo 'usage: build.sh [--release | --nosign]' >&2; exit 1 ;;
esac
PYTHON="${SHIZHEN_BUILD_PYTHON:-${REPO}/.venv/bin/python}"
[ -x "$PYTHON" ] || PYTHON=python3
command -v fnpack >/dev/null || { echo 'fnpack is required' >&2; exit 1; }
WORK=$(mktemp -d)
trap 'rm -rf -- "${WORK:?}"' EXIT
mkdir -p "$OUT"
cp -R "$REPO/packaging/"{cmd,app,config,wizard,manifest,ICON.PNG,ICON_256.PNG} "$WORK/"
mkdir -p "$WORK/frontend" "$WORK/app/server/src" "$WORK/app/server/scripts" "$WORK/app/server/wheels"
cp -R "$REPO/frontend/src" "$WORK/frontend/src"
cp -R "$REPO/frontend/scripts" "$WORK/frontend/scripts"
cp "$REPO/frontend/"{package.json,package-lock.json,index.html,vite.config.js} "$WORK/frontend/"
cp -R "$REPO/src/shizhen" "$WORK/app/server/src/"
find "$WORK/app/server/src" -type d -name '__pycache__' -prune -exec rm -rf {} +
cp "$REPO/scripts/faster_whisper_srt.py" "$WORK/app/server/scripts/"
cp "$REPO/requirements-release.txt" "$REPO/pyproject.toml" "$WORK/app/server/"
mkdir -p "$WORK/src/shizhen"
(cd "$WORK/frontend" && npm ci --no-audit --no-fund && VITE_SHIZHEN_FEED=0 npm run build)
rm -rf -- "$WORK/app/server/src/shizhen/static"
cp -R "$WORK/src/shizhen/static" "$WORK/app/server/src/shizhen/"
rm -rf -- "$WORK/frontend" "$WORK/src"
wheel_source=()
if [[ -n ${SHIZHEN_WHEELHOUSE:-} ]]; then
    wheel_source=(--no-index --find-links "$SHIZHEN_WHEELHOUSE")
fi
"$PYTHON" -m pip download --only-binary=:all: --no-deps --require-hashes "${wheel_source[@]}" \
    --python-version 3.12 --implementation cp --abi cp312 \
    --platform manylinux_2_17_x86_64 --platform manylinux_2_28_x86_64 \
    --dest "$WORK/app/server/wheels" -r "$REPO/requirements-release.txt"
cp "$REPO/LICENSE" "$REPO/THIRD_PARTY_NOTICES.md" "$WORK/app/server/"
"$PYTHON" "$REPO/scripts/check_release.py" "$WORK/app/server" --require-license
find "$WORK" -name '.DS_Store' -delete
find "$WORK" -type d -exec chmod 0755 {} +
find "$WORK" -type f -exec chmod 0644 {} +
chmod 0755 "$WORK/cmd/"*
VERSION=$(sed -n 's/^version[[:space:]]*=[[:space:]]*//p' "$WORK/manifest")
(cd "$WORK" && fnpack build "${sign_args[@]}")
FPKS=("$WORK/"*.fpk)
[ "${#FPKS[@]}" -eq 1 ] && [ -f "${FPKS[0]}" ] || { echo 'expected one FPK' >&2; exit 1; }
PACKAGE_FILE=$(basename "${FPKS[0]}" .fpk)
ARTIFACT="$OUT/${PACKAGE_FILE}-${VERSION}${suffix}.fpk"
install -m 0644 "${FPKS[0]}" "$ARTIFACT"
(cd "$OUT" && sha256sum "$(basename "$ARTIFACT")" > "$(basename "$ARTIFACT").sha256")
echo "built: $ARTIFACT"
