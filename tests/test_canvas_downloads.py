"""Regression guards for Canvas-artifact downloading.

Gemini's Canvas / inline-preview panel is not a `<generated-file>` card and has
no download anchor: the only way out is the panel's "导出" (Export) dropdown,
and that hand-off goes through chrome.downloads, which page scripts cannot
observe. These tests pin the three pieces that make the path work so a refactor
cannot silently drop Canvas support again:

1. the content script collects Canvas panels as `canvas-file` items,
2. the injected capture code triggers the export and defers to the service
   worker instead of waiting on in-page hooks it can never see,
3. the service worker snapshots existing downloads before clicking and resolves
   the artifact from chrome.downloads afterwards.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOM_JS = REPO_ROOT / "extension" / "src" / "content" / "bridge-dom.js"
WS_JS = REPO_ROOT / "extension" / "src" / "background" / "bridge-ws.js"
MANIFEST = REPO_ROOT / "extension" / "manifest.json"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_manifest_grants_downloads_permission() -> None:
    """Canvas export is only observable through chrome.downloads."""
    manifest = json.loads(_read(MANIFEST))
    assert "downloads" in manifest.get("permissions", []), (
        "The extension must request the 'downloads' permission, otherwise Canvas "
        "exports are invisible to the service worker."
    )


def test_content_script_collects_canvas_panels() -> None:
    src = _read(DOM_JS)
    assert "collectCanvasFilesInRoot" in src
    assert "canvas-file" in src, "Canvas panels must be reported as kind='canvas-file'."
    # Only panels that actually expose an export control are Canvas artifacts.
    assert 'button[aria-label*="导出"]' in src
    # Canvas items must use their own id namespace so they never collide with
    # <generated-file> card ids minted by the same page.
    assert "gwb_cv_" in src


def test_generated_file_ids_are_namespaced_per_session() -> None:
    """Stale data-gwb-file-id attributes survive an extension reload."""
    src = _read(DOM_JS)
    assert "GENERATED_FILE_ID_NS" in src
    # Ids minted by a previous session must be re-tagged instead of reused.
    assert "indexOf(want) !== 0" in src


def test_canvas_capture_defers_to_service_worker() -> None:
    src = _read(WS_JS)
    # The injected function cannot see chrome.downloads, so it must hand off.
    assert "canvasExportTriggered" in src
    assert "snapshotDownloadIds" in src
    assert "waitForNewDownload" in src
    # Baseline is taken before the click; otherwise the new download is already
    # part of the snapshot and can never be detected.
    baseline_before_click = src.index("const baselineDownloadIds = await snapshotDownloadIds();")
    click_export = src.index("if (item.kind === 'canvas-file')")
    assert baseline_before_click < click_export, (
        "The download baseline must be captured before the export click."
    )


def test_canvas_export_skips_cloud_drive_and_prefers_local_download() -> None:
    src = _read(WS_JS)
    # Cloud Drive upload is offered in the same menu; picking it would silently
    # produce no local artifact.
    assert "云端硬盘" in src
    assert "download_" in src


def test_only_gemini_originated_downloads_are_claimed() -> None:
    """A Canvas export must not be confused with an unrelated user download."""
    src = _read(WS_JS)
    assert "isGeminiOriginatedDownload" in src
    assert "gemini" in src.lower()
    # Foreign downloads inside the wait window must be reported, not silently
    # grabbed and shipped back as Gemini's artifact.
    assert "foreign_download" in src


def test_collapsed_artifacts_are_reachable() -> None:
    """Gemini hides earlier answers, and unexpanded Canvas panels, with
    display:none. Their artifacts must still be listable and downloadable --
    otherwise /download silently reports "no matching generated files"."""
    src = _read(DOM_JS)
    assert "includeCollapsed" in src

    # Both collectors must honour the flag, not just the <generated-file> one.
    canvas = src[src.index("function collectCanvasFilesInRoot"):]
    canvas = canvas[:canvas.index("\n  function ", 10)]
    assert "includeCollapsed" in canvas, "the Canvas collector must honour includeCollapsed"

    # The service worker defaults to including collapsed turns.
    ws = _read(WS_JS)
    assert "msg.includeCollapsed === undefined ? true : !!msg.includeCollapsed" in ws
