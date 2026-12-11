#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="$SCRIPT_DIR/bin"
mkdir -p "$OUT_DIR"
GO_BIN="$(command -v go || true)"
if [[ -z "$GO_BIN" && -x "/mnt/c/Program Files/Go/bin/go.exe" ]]; then
  GO_BIN="/mnt/c/Program Files/Go/bin/go.exe"
fi
if [[ -z "$GO_BIN" ]]; then
  echo "go compiler not found" >&2
  exit 1
fi
if [[ "$GO_BIN" == *.exe ]]; then
  WIN_TMP="$(/mnt/c/Windows/System32/cmd.exe /c echo %TEMP% < /dev/null 2>/dev/null | tr -d '\r\n')"
  STAGE_DIR="$(wslpath -u "$WIN_TMP")/gwb-win-helper-build-$$"
  trap 'rm -rf "$STAGE_DIR"' EXIT
  mkdir -p "$STAGE_DIR"
  # Copy every non-test Go source (window_bounds.go etc.) so new files are always compiled.
  cp "$SCRIPT_DIR/go.mod" "$STAGE_DIR/"
  for src in "$SCRIPT_DIR"/*.go; do
    case "$src" in
      *_test.go) continue ;;
    esac
    cp "$src" "$STAGE_DIR/"
  done
  (cd "$STAGE_DIR" && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 "$GO_BIN" build -trimpath -ldflags="-s -w -H=windowsgui" -o gwb-win-helper.exe . < /dev/null)
  cp "$STAGE_DIR/gwb-win-helper.exe" "$OUT_DIR/gwb-win-helper.exe"
else
  cd "$SCRIPT_DIR"
  CGO_ENABLED=0 GOOS=windows GOARCH=amd64 "$GO_BIN" build -trimpath -ldflags="-s -w -H=windowsgui" -o "$OUT_DIR/gwb-win-helper.exe" . < /dev/null
fi
chmod +x "$OUT_DIR/gwb-win-helper.exe"
ls -lh "$OUT_DIR/gwb-win-helper.exe"
