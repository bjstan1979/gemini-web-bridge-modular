package main

import "testing"

func TestComputeVisibleWindowRect(t *testing.T) {
	// 1. Standard 1920x1080 monitor with taskbar (work area 0,0..1920,1040), preserving healthy size
	dst := computeVisibleWindowRect(
		rect{Left: 0, Top: 0, Right: 1920, Bottom: 1040},
		rect{Left: -32000, Top: -32000, Right: -32000 + 1280, Bottom: -32000 + 900},
	)
	if dst.Left != 120 || dst.Top != 60 || dst.Right-dst.Left != 1280 || dst.Bottom-dst.Top != 900 {
		t.Fatalf("unexpected 1080p rect: %+v", dst)
	}

	// 2. High-DPI / compact 1280x680 work area clamps window inside visible monitor bounds
	dstSmall := computeVisibleWindowRect(
		rect{Left: 0, Top: 0, Right: 1280, Bottom: 680},
		rect{Left: -2400, Top: -2400, Right: -2400 + 1280, Bottom: -2400 + 900},
	)
	if dstSmall.Left < 0 || dstSmall.Top < 0 || dstSmall.Right > 1280 || dstSmall.Bottom > 680 {
		t.Fatalf("compact monitor rect escaped work area: %+v", dstSmall)
	}
	if dstSmall.Right-dstSmall.Left < 640 || dstSmall.Bottom-dstSmall.Top < 480 {
		t.Fatalf("compact monitor rect shrank below floor: %+v", dstSmall)
	}

	// 3. Corrupt tiny off-screen rect (e.g. minimized 160x28) restores default dimensions
	dstCorrupt := computeVisibleWindowRect(
		rect{Left: 0, Top: 0, Right: 2560, Bottom: 1400},
		rect{Left: -32000, Top: -32000, Right: -31840, Bottom: -31972},
	)
	if dstCorrupt.Right-dstCorrupt.Left != 1280 || dstCorrupt.Bottom-dstCorrupt.Top != 900 {
		t.Fatalf("corrupt tiny rect not restored to default size: %+v", dstCorrupt)
	}

	// 4. Invalid/empty work area falls back safely to (120, 60, 1280x900)
	dstFallback := computeVisibleWindowRect(rect{}, rect{})
	if dstFallback.Left != 120 || dstFallback.Top != 60 || dstFallback.Right != 1400 || dstFallback.Bottom != 960 {
		t.Fatalf("invalid work area fallback failed: %+v", dstFallback)
	}

	// 5. Non-zero work area origin (e.g. top-docked taskbar at Top=48)
	dstTopBar := computeVisibleWindowRect(
		rect{Left: 0, Top: 48, Right: 1920, Bottom: 1080},
		rect{Left: -2400, Top: -2400, Right: -1120, Bottom: -1500},
	)
	if dstTopBar.Top < 48 || dstTopBar.Bottom > 1080 {
		t.Fatalf("top taskbar work area violated: %+v", dstTopBar)
	}
}
