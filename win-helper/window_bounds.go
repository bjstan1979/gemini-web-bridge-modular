package main

// rect mirrors Win32 RECT (left, top, right, bottom).
type rect struct {
	Left, Top, Right, Bottom int32
}

const (
	defaultWindowLeft   int32 = 120
	defaultWindowTop    int32 = 60
	defaultWindowWidth  int32 = 1280
	defaultWindowHeight int32 = 900
	minWindowWidth      int32 = 640
	minWindowHeight     int32 = 480
	workAreaMargin      int32 = 40
)

// computeVisibleWindowRect returns a guaranteed-on-screen rectangle inside the
// primary monitor's work area. If the current window size is healthy and fits
// inside the work area, its size is preserved; otherwise it is clamped to fit.
func computeVisibleWindowRect(work rect, cur rect) rect {
	workW := work.Right - work.Left
	workH := work.Bottom - work.Top
	if workW <= 0 || workH <= 0 {
		return rect{
			Left:   defaultWindowLeft,
			Top:    defaultWindowTop,
			Right:  defaultWindowLeft + defaultWindowWidth,
			Bottom: defaultWindowTop + defaultWindowHeight,
		}
	}

	w := cur.Right - cur.Left
	if w < minWindowWidth || w > workW {
		w = defaultWindowWidth
		if workW > workAreaMargin {
			maxW := workW - workAreaMargin
			if w > maxW {
				w = maxW
			}
		} else if w > workW {
			w = workW
		}
		if w < minWindowWidth && workW >= minWindowWidth {
			w = minWindowWidth
		}
	}

	h := cur.Bottom - cur.Top
	if h < minWindowHeight || h > workH {
		h = defaultWindowHeight
		if workH > workAreaMargin {
			maxH := workH - workAreaMargin
			if h > maxH {
				h = maxH
			}
		} else if h > workH {
			h = workH
		}
		if h < minWindowHeight && workH >= minWindowHeight {
			h = minWindowHeight
		}
	}

	xOffset := defaultWindowLeft
	if availX := workW - w; availX < xOffset {
		xOffset = availX / 2
	}
	if xOffset < 0 {
		xOffset = 0
	}

	yOffset := defaultWindowTop
	if availY := workH - h; availY < yOffset {
		yOffset = availY / 2
	}
	if yOffset < 0 {
		yOffset = 0
	}

	left := work.Left + xOffset
	top := work.Top + yOffset
	return rect{
		Left:   left,
		Top:    top,
		Right:  left + w,
		Bottom: top + h,
	}
}
