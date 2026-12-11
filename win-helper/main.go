//go:build windows

// gwb-win-helper: Zero-dependency native Windows helper for Gemini Web Bridge CLI on WSL.
//
// Replaces the PowerShell + inline C# resident worker with a tiny (~2MB) native Win32
// binary communicating via newline-delimited JSON over stdin/stdout (~1ms startup,
// zero PowerShell cold start, zero C# runtime compilation, zero shell-escaping bugs).
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"
	"unsafe"
)

var (
	modUser32   = syscall.NewLazyDLL("user32.dll")
	modKernel32 = syscall.NewLazyDLL("kernel32.dll")
	modNtdll    = syscall.NewLazyDLL("ntdll.dll")
	modShell32  = syscall.NewLazyDLL("shell32.dll")

	procEnumWindows              = modUser32.NewProc("EnumWindows")
	procGetWindowThreadProcessId = modUser32.NewProc("GetWindowThreadProcessId")
	procShowWindow               = modUser32.NewProc("ShowWindow")
	procSetWindowPos             = modUser32.NewProc("SetWindowPos")
	procGetWindowRect            = modUser32.NewProc("GetWindowRect")
	procSetForegroundWindow      = modUser32.NewProc("SetForegroundWindow")
	procIsWindowVisible          = modUser32.NewProc("IsWindowVisible")
	procIsIconic                 = modUser32.NewProc("IsIconic")
	procGetWindowLongPtrW        = modUser32.NewProc("GetWindowLongPtrW")
	procSetWindowLongPtrW        = modUser32.NewProc("SetWindowLongPtrW")
	procGetWindowTextLengthW     = modUser32.NewProc("GetWindowTextLengthW")
	procGetWindowTextW           = modUser32.NewProc("GetWindowTextW")
	procGetClassNameW            = modUser32.NewProc("GetClassNameW")
	procGetWindow                = modUser32.NewProc("GetWindow")
	procPostMessageW             = modUser32.NewProc("PostMessageW")
	procGetForegroundWindow      = modUser32.NewProc("GetForegroundWindow")
	procAttachThreadInput        = modUser32.NewProc("AttachThreadInput")
	procBringWindowToTop         = modUser32.NewProc("BringWindowToTop")
	procAllowSetForegroundWindow = modUser32.NewProc("AllowSetForegroundWindow")
	procIsWindow                 = modUser32.NewProc("IsWindow")
	procSystemParametersInfoW    = modUser32.NewProc("SystemParametersInfoW")

	procCreateToolhelp32Snapshot  = modKernel32.NewProc("CreateToolhelp32Snapshot")
	procProcess32FirstW           = modKernel32.NewProc("Process32FirstW")
	procProcess32NextW            = modKernel32.NewProc("Process32NextW")
	procOpenProcess               = modKernel32.NewProc("OpenProcess")
	procTerminateProcess          = modKernel32.NewProc("TerminateProcess")
	procWaitForSingleObject       = modKernel32.NewProc("WaitForSingleObject")
	procReadProcessMemory         = modKernel32.NewProc("ReadProcessMemory")
	procCloseHandle               = modKernel32.NewProc("CloseHandle")
	procGetCurrentThreadId        = modKernel32.NewProc("GetCurrentThreadId")
	procNtQueryInformationProcess = modNtdll.NewProc("NtQueryInformationProcess")
	procShellExecuteW             = modShell32.NewProc("ShellExecuteW")
)

const (
	th32csSnapProcess  = 0x00000002
	processQueryLimit  = 0x1000
	processVmRead      = 0x0010
	processTerminate   = 0x0001
	processSynchronize = 0x00100000
	waitObject0        = 0x00000000
	waitTimeout        = 0x00000102
	waitFailed         = 0xFFFFFFFF

	gwlStyle       = ^uintptr(15) // -16
	gwlExStyle     = ^uintptr(19) // -20
	wsCaption      = 0x00C00000
	wsExToolWindow = 0x00000080
	wsExAppWindow  = 0x00040000

	swHide          = 0
	swShowNoActive  = 4
	swShowMinimized = 2
	swRestore       = 9

	swpNoSize       = 0x0001
	swpNoMove       = 0x0002
	swpNoZOrder     = 0x0004
	swpNoActivate   = 0x0010
	swpFrameChanged = 0x0020
	swpShowWindow   = 0x0040
	hwndTop         = uintptr(0)
	hwndBottom      = uintptr(1)
	hwndTopMost     = ^uintptr(0) // -1
	hwndNoTopMost   = ^uintptr(1) // -2
	spiGetWorkArea  = 0x0030

	gwOwner = 4
	wmClose = 0x0010
)

type processEntry32W struct {
	Size            uint32
	Usage           uint32
	ProcessID       uint32
	DefaultHeapID   uintptr
	ModuleID        uint32
	Threads         uint32
	ParentProcessID uint32
	PriClassBase    int32
	Flags           uint32
	ExeFile         [260]uint16
}

type processBasicInformation struct {
	Reserved1       uintptr
	PebBaseAddress  uintptr
	Reserved2       [2]uintptr
	UniqueProcessId uintptr
	Reserved3       uintptr
}

type unicodeString struct {
	Length        uint16
	MaximumLength uint16
	Buffer        uintptr
}

type rpcRequest struct {
	Op           string   `json:"op"`
	ProfileDir   string   `json:"profile_dir"`
	ProfilesRoot string   `json:"profiles_root"`
	Action       string   `json:"action"`
	Exe          string   `json:"exe"`
	Args         []string `json:"args"`
	WindowStyle  string   `json:"window_style"`
	Path         string   `json:"path"`
	Hwnd         int64    `json:"hwnd"`
}

func readProcessCommandLine(pid uint32) string {
	h, _, _ := procOpenProcess.Call(uintptr(processQueryLimit|processVmRead), 0, uintptr(pid))
	if h == 0 {
		return ""
	}
	defer procCloseHandle.Call(h)

	var pbi processBasicInformation
	var retLen uint32
	status, _, _ := procNtQueryInformationProcess.Call(
		h,
		0, // ProcessBasicInformation
		uintptr(unsafe.Pointer(&pbi)),
		unsafe.Sizeof(pbi),
		uintptr(unsafe.Pointer(&retLen)),
	)
	if status != 0 || pbi.PebBaseAddress == 0 {
		return ""
	}

	// On 64-bit Windows, PEB.ProcessParameters is at offset 0x20.
	var procParamsPtr uintptr
	var readBytes uintptr
	r1, _, _ := procReadProcessMemory.Call(
		h,
		pbi.PebBaseAddress+0x20,
		uintptr(unsafe.Pointer(&procParamsPtr)),
		unsafe.Sizeof(procParamsPtr),
		uintptr(unsafe.Pointer(&readBytes)),
	)
	if r1 == 0 || procParamsPtr == 0 {
		return ""
	}

	// On 64-bit Windows, RTL_USER_PROCESS_PARAMETERS.CommandLine is at offset 0x70.
	var cmdUS unicodeString
	r2, _, _ := procReadProcessMemory.Call(
		h,
		procParamsPtr+0x70,
		uintptr(unsafe.Pointer(&cmdUS)),
		unsafe.Sizeof(cmdUS),
		uintptr(unsafe.Pointer(&readBytes)),
	)
	if r2 == 0 || cmdUS.Length < 2 || cmdUS.Buffer == 0 || cmdUS.Length > 32768 {
		return ""
	}

	bufLen := int(cmdUS.Length / 2)
	if bufLen < 1 {
		return ""
	}
	buf := make([]uint16, bufLen)
	readLen := bufLen * 2 // ReadProcessMemory takes a byte count; never exceed the buffer.
	r3, _, _ := procReadProcessMemory.Call(
		h,
		cmdUS.Buffer,
		uintptr(unsafe.Pointer(&buf[0])),
		uintptr(readLen),
		uintptr(unsafe.Pointer(&readBytes)),
	)
	if r3 == 0 || readBytes < 2 {
		return ""
	}
	nUnits := int(readBytes / 2)
	if nUnits > len(buf) {
		nUnits = len(buf)
	}
	return string(utf16.Decode(buf[:nUnits]))
}

// extractUserDataDir pulls the --user-data-dir value out of a Chrome/Edge command line.
// Handles both the quoted and unquoted forms and trims trailing separators so callers can
// compare the scope exactly instead of relying on substring tricks.
func extractUserDataDir(cmd string) string {
	marker := "--user-data-dir="
	i := -1
	for j := 0; j+len(marker) <= len(cmd); j++ {
		if strings.EqualFold(cmd[j:j+len(marker)], marker) {
			i = j
			break
		}
	}
	if i < 0 {
		return ""
	}
	wholeQuoted := i > 0 && cmd[i-1] == '"'
	rest := cmd[i+len(marker):]
	if wholeQuoted {
		if j := strings.Index(rest, "\""); j >= 0 {
			rest = rest[:j]
		}
	} else if strings.HasPrefix(rest, "\"") {
		rest = rest[1:]
		if j := strings.Index(rest, "\""); j >= 0 {
			rest = rest[:j]
		}
	} else if j := strings.IndexAny(rest, " \t"); j >= 0 {
		rest = rest[:j]
	}
	return strings.TrimRight(strings.TrimSpace(rest), `\/`)
}

// listBrowsers returns every Edge/Chrome process with the command line the helper reads from
// its PEB plus the parsed --user-data-dir. Diagnostic only: lets us prove which process owns a
// window instead of guessing from PowerShell output.
func listBrowsers() []map[string]any {
	snap, _, _ := procCreateToolhelp32Snapshot.Call(th32csSnapProcess, 0)
	if snap == 0 || snap == ^uintptr(0) {
		return []map[string]any{}
	}
	defer procCloseHandle.Call(snap)

	out := []map[string]any{}
	var pe processEntry32W
	pe.Size = uint32(unsafe.Sizeof(pe))
	r, _, _ := procProcess32FirstW.Call(snap, uintptr(unsafe.Pointer(&pe)))
	for r != 0 {
		exeName := strings.ToLower(syscall.UTF16ToString(pe.ExeFile[:]))
		if exeName == "msedge.exe" || exeName == "chrome.exe" {
			cmd := readProcessCommandLine(pe.ProcessID)
			out = append(out, map[string]any{
				"pid":           pe.ProcessID,
				"exe":           exeName,
				"is_child":      strings.Contains(strings.ToLower(cmd), "--type="),
				"user_data_dir": extractUserDataDir(cmd),
				"command_line":  cmd,
			})
		}
		r, _, _ = procProcess32NextW.Call(snap, uintptr(unsafe.Pointer(&pe)))
	}
	return out
}

// findBrowserPIDs returns main Windows Edge/Chrome PIDs whose --user-data-dir matches a scope:
//   - profileDir:   the exact profile directory (a single account).
//   - profilesRoot: any profile nested under the given root directory.
//
// Matching is done on the parsed --user-data-dir value, NOT on a raw substring of the whole
// command line. Two traps that this avoids:
//   - strings.Contains(x, "") is always true, so an empty scope would match every browser on
//     the machine, including the user's own Chrome (which has no --user-data-dir at all).
//   - a plain prefix match lets "...\\pro2" also match "...\\pro2old".
//
// Renderer/utility children ("--type=...") are skipped so callers only see main processes that
// own a real top-level window.
func findBrowserPIDs(profileDir string, profilesRoot string) ([]uint32, error) {
	scope := strings.TrimRight(strings.TrimSpace(profileDir), `\/`)
	rootScope := strings.TrimRight(strings.TrimSpace(profilesRoot), `\/`)
	if scope == "" && rootScope == "" {
		return nil, fmt.Errorf("missing profile scope")
	}
	lowerScope := strings.ToLower(scope)
	lowerRoot := strings.ToLower(rootScope)

	snap, _, _ := procCreateToolhelp32Snapshot.Call(th32csSnapProcess, 0)
	if snap == 0 || snap == ^uintptr(0) {
		return nil, fmt.Errorf("process snapshot failed")
	}
	defer procCloseHandle.Call(snap)

	var pe processEntry32W
	pe.Size = uint32(unsafe.Sizeof(pe))
	r, _, _ := procProcess32FirstW.Call(snap, uintptr(unsafe.Pointer(&pe)))
	var pids []uint32
	for r != 0 {
		exeName := strings.ToLower(syscall.UTF16ToString(pe.ExeFile[:]))
		if exeName == "msedge.exe" || exeName == "chrome.exe" {
			cmd := readProcessCommandLine(pe.ProcessID)
			if cmd != "" && !strings.Contains(strings.ToLower(cmd), "--type=") {
				dir := strings.ToLower(extractUserDataDir(cmd))
				matched := false
				if dir != "" {
					if lowerScope != "" && (dir == lowerScope || strings.HasPrefix(dir, lowerScope+`\`)) {
						matched = true
					}
					if !matched && lowerRoot != "" && (dir == lowerRoot || strings.HasPrefix(dir, lowerRoot+`\`)) {
						matched = true
					}
				}
				if matched {
					pids = append(pids, pe.ProcessID)
				}
			}
		}
		r, _, _ = procProcess32NextW.Call(snap, uintptr(unsafe.Pointer(&pe)))
	}
	if pids == nil {
		pids = []uint32{}
	}
	return pids, nil
}

func getWindowText(hwnd uintptr) string {
	n, _, _ := procGetWindowTextLengthW.Call(hwnd)
	if n == 0 {
		return ""
	}
	buf := make([]uint16, n+1)
	procGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), n+1)
	return syscall.UTF16ToString(buf)
}

func getClassName(hwnd uintptr) string {
	buf := make([]uint16, 128)
	n, _, _ := procGetClassNameW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), 128)
	if n == 0 {
		return ""
	}
	return syscall.UTF16ToString(buf[:n])
}

// Package-level EnumWindows callback registered once for the lifetime of the
// resident helper. Go's Windows runtime allocates syscall.NewCallback entries
// from a fixed-size (~2000) global table that is never freed; allocating a new
// callback per call would panic with "runtime: too many callback functions".
// main() processes stdin requests synchronously on one goroutine, so sharing
// enumPidSet / enumHwnds during procEnumWindows.Call is race-free.
var (
	enumPidSet map[uint32]struct{}
	enumHwnds  []uintptr
	enumWinCB  = syscall.NewCallback(enumWindowsProc)
)

func enumWindowsProc(hwnd, _ uintptr) uintptr {
	var pid uint32
	procGetWindowThreadProcessId.Call(hwnd, uintptr(unsafe.Pointer(&pid)))
	if _, ok := enumPidSet[pid]; !ok {
		return 1
	}
	owner, _, _ := procGetWindow.Call(hwnd, gwOwner)
	if owner != 0 {
		return 1
	}
	if getClassName(hwnd) != "Chrome_WidgetWin_1" {
		return 1
	}
	style, _, _ := procGetWindowLongPtrW.Call(hwnd, gwlStyle)
	if (style & wsCaption) != wsCaption {
		return 1
	}
	title := getWindowText(hwnd)
	if title == "" {
		return 1
	}
	low := strings.ToLower(title)
	if strings.Contains(low, "uiproxy") || strings.Contains(low, "default ime") || strings.Contains(low, "msctfime") {
		return 1
	}
	enumHwnds = append(enumHwnds, hwnd)
	return 1
}

func findWindowsForPIDs(pids []uint32) []uintptr {
	if len(pids) == 0 {
		return nil
	}
	pidSet := make(map[uint32]struct{}, len(pids))
	for _, p := range pids {
		pidSet[p] = struct{}{}
	}
	enumPidSet = pidSet
	enumHwnds = nil
	defer func() {
		enumPidSet = nil
		enumHwnds = nil
	}()
	procEnumWindows.Call(enumWinCB, 0)
	if len(enumHwnds) == 0 {
		return nil
	}
	out := make([]uintptr, len(enumHwnds))
	copy(out, enumHwnds)
	return out
}

func getPrimaryWorkArea() rect {
	var work rect
	ok, _, _ := procSystemParametersInfoW.Call(spiGetWorkArea, 0, uintptr(unsafe.Pointer(&work)), 0)
	if ok == 0 {
		return rect{}
	}
	return work
}

func setTaskbarVisible(hwnd uintptr, showOnTaskbar bool) {
	ex, _, _ := procGetWindowLongPtrW.Call(hwnd, gwlExStyle)
	if showOnTaskbar {
		ex = (ex &^ wsExToolWindow) | wsExAppWindow
	} else {
		ex = (ex &^ wsExAppWindow) | wsExToolWindow
	}
	procShowWindow.Call(hwnd, swHide)
	procSetWindowLongPtrW.Call(hwnd, gwlExStyle, ex)
	if showOnTaskbar {
		procShowWindow.Call(hwnd, swRestore)
	} else {
		procShowWindow.Call(hwnd, swShowNoActive)
	}
}

func handleVisibility(profileDir string, profilesRoot string, action string) map[string]any {
	pids, err := findBrowserPIDs(profileDir, profilesRoot)
	if err != nil {
		return map[string]any{
			"ok":      false,
			"windows": 0,
			"hidden":  false,
			"error":   err.Error(),
		}
	}
	hwnds := findWindowsForPIDs(pids)
	if len(hwnds) == 0 {
		return map[string]any{
			"ok":      false,
			"windows": 0,
			"hidden":  false,
			"error":   "No matching Gemini browser window found.",
		}
	}

	isHidden := false
	for _, h := range hwnds {
		var r rect
		procGetWindowRect.Call(h, uintptr(unsafe.Pointer(&r)))
		vis, _, _ := procIsWindowVisible.Call(h)
		mini, _, _ := procIsIconic.Call(h)
		if vis == 0 || mini != 0 || r.Left <= -2400 || r.Top <= -2400 {
			isHidden = true
			break
		}
	}

	act := strings.ToLower(strings.TrimSpace(action))
	if act == "toggle" {
		if isHidden {
			act = "show"
		} else {
			act = "hide"
		}
	}

	nowHidden := isHidden
	if act == "hide" {
		for _, h := range hwnds {
			setTaskbarVisible(h, false)
			off := int32(-32000)
			procSetWindowPos.Call(h, hwndBottom, uintptr(uint32(off)), uintptr(uint32(off)), 0, 0, swpNoSize|swpNoActivate)
		}
		nowHidden = true
	} else if act == "show" {
		work := getPrimaryWorkArea()
		for _, h := range hwnds {
			setTaskbarVisible(h, true)
			var cur rect
			procGetWindowRect.Call(h, uintptr(unsafe.Pointer(&cur)))
			dst := computeVisibleWindowRect(work, cur)
			// Explicitly restore Z-order out of HWND_BOTTOM (no SWP_NOZORDER) and place inside primary work area.
			procSetWindowPos.Call(
				h,
				hwndTop,
				uintptr(uint32(dst.Left)),
				uintptr(uint32(dst.Top)),
				uintptr(uint32(dst.Right-dst.Left)),
				uintptr(uint32(dst.Bottom-dst.Top)),
				swpShowWindow|swpFrameChanged,
			)
			if !restoreFocus(int64(h)) {
				// Bypass Windows foreground lock with a transient TOPMOST -> NOTOPMOST Z-order bump.
				procSetWindowPos.Call(h, hwndTopMost, 0, 0, 0, 0, swpNoMove|swpNoSize|swpShowWindow)
				procSetWindowPos.Call(h, hwndNoTopMost, 0, 0, 0, 0, swpNoMove|swpNoSize|swpShowWindow)
				restoreFocus(int64(h))
			}
		}
		nowHidden = false
	}

	return map[string]any{
		"ok":      true,
		"windows": len(hwnds),
		"hidden":  nowHidden,
		"error":   "",
	}
}

func handleLaunchBrowser(req rpcRequest) map[string]any {
	exe := strings.TrimSpace(req.Exe)
	if exe == "" {
		return map[string]any{"ok": false, "error": "Missing exe path"}
	}
	base := strings.ToLower(filepath.Base(exe))
	if base != "msedge.exe" && base != "chrome.exe" {
		return map[string]any{"ok": false, "error": "Only msedge.exe or chrome.exe may be launched"}
	}
	cmd := exec.Command(exe, req.Args...)
	attr := &syscall.SysProcAttr{}
	if strings.EqualFold(req.WindowStyle, "Hidden") {
		attr.HideWindow = true
	}
	cmd.SysProcAttr = attr
	if err := cmd.Start(); err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
		_ = cmd.Process.Release()
	}
	return map[string]any{"ok": true, "pid": pid}
}

func handleStopBrowsers(profileDir string, profilesRoot string) map[string]any {
	pids, err := findBrowserPIDs(profileDir, profilesRoot)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	hwnds := findWindowsForPIDs(pids)
	for _, h := range hwnds {
		procPostMessageW.Call(h, wmClose, 0, 0)
	}

	// Hold terminate-capable handles: waiting on a handle avoids PID reuse races,
	// and inaccessible handles are treated as already gone (no false force-kills).
	type browserProc struct {
		pid    uint32
		handle uintptr
	}
	handles := []browserProc{}
	for _, pid := range pids {
		h, _, _ := procOpenProcess.Call(uintptr(processTerminate|processSynchronize), 0, uintptr(pid))
		if h != 0 {
			handles = append(handles, browserProc{pid: pid, handle: h})
		}
	}
	defer func() {
		for _, p := range handles {
			procCloseHandle.Call(p.handle)
		}
	}()

	// Give WM_CLOSE up to ~3s total across all handles to close gracefully.
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		remaining := false
		for _, p := range handles {
			wait, _, _ := procWaitForSingleObject.Call(p.handle, 0)
			if code := uint32(wait); code == waitTimeout {
				remaining = true
			}
		}
		if !remaining {
			return map[string]any{"ok": true, "closed_windows": len(hwnds), "pids": pids, "force_killed": []uint32{}}
		}
		time.Sleep(100 * time.Millisecond)
	}

	forceKilled := []uint32{}
	for _, p := range handles {
		wait, _, _ := procWaitForSingleObject.Call(p.handle, 0)
		if code := uint32(wait); code == waitObject0 {
			continue
		}
		r, _, _ := procTerminateProcess.Call(p.handle, 1)
		if r != 0 {
			forceKilled = append(forceKilled, p.pid)
		}
	}
	return map[string]any{"ok": true, "closed_windows": len(hwnds), "pids": pids, "force_killed": forceKilled}
}

func getForegroundHwnd() int64 {
	h, _, _ := procGetForegroundWindow.Call()
	return int64(h)
}

func restoreFocus(hwndVal int64) bool {
	if hwndVal <= 0 {
		return false
	}
	target := uintptr(hwndVal)
	valid, _, _ := procIsWindow.Call(target)
	if valid == 0 {
		return false
	}
	curFg, _, _ := procGetForegroundWindow.Call()
	if curFg == target {
		return true
	}
	var curPid, targetPid uint32
	var fgTid uintptr
	if curFg != 0 {
		fgTid, _, _ = procGetWindowThreadProcessId.Call(curFg, uintptr(unsafe.Pointer(&curPid)))
	}
	targetTid, _, _ := procGetWindowThreadProcessId.Call(target, uintptr(unsafe.Pointer(&targetPid)))
	myTid, _, _ := procGetCurrentThreadId.Call()

	attachedFg := false
	attachedTarget := false
	if fgTid != 0 && fgTid != myTid {
		r, _, _ := procAttachThreadInput.Call(myTid, fgTid, 1)
		attachedFg = r != 0
	}
	if targetTid != 0 && targetTid != myTid {
		r, _, _ := procAttachThreadInput.Call(myTid, targetTid, 1)
		attachedTarget = r != 0
	}
	defer func() {
		if attachedTarget {
			procAttachThreadInput.Call(myTid, targetTid, 0)
		}
		if attachedFg {
			procAttachThreadInput.Call(myTid, fgTid, 0)
		}
	}()

	procAllowSetForegroundWindow.Call(^uintptr(0)) // ASFW_ANY (-1)
	procBringWindowToTop.Call(target)
	procSetForegroundWindow.Call(target)
	afterFg, _, _ := procGetForegroundWindow.Call()
	return afterFg == target
}

func handleOpenPath(target string) map[string]any {
	p := strings.TrimSpace(target)
	if p == "" {
		return map[string]any{"ok": false, "error": "Empty path"}
	}
	verbPtr, err := syscall.UTF16PtrFromString("open")
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	pathPtr, err := syscall.UTF16PtrFromString(p)
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	ret, _, _ := procShellExecuteW.Call(0, uintptr(unsafe.Pointer(verbPtr)), uintptr(unsafe.Pointer(pathPtr)), 0, 0, 1)
	if ret <= 32 {
		return map[string]any{"ok": false, "error": fmt.Sprintf("ShellExecuteW failed (code=%d)", ret)}
	}
	return map[string]any{"ok": true}
}

func writeJSON(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		_, _ = fmt.Fprintln(os.Stdout, `{"ok":false,"error":"marshal failed"}`)
		return
	}
	_, _ = fmt.Fprintln(os.Stdout, string(b))
}

func main() {
	writeJSON(map[string]any{"ready": true, "backend": "native-go"})

	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var req rpcRequest
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			writeJSON(map[string]any{"ok": false, "error": "invalid json: " + err.Error()})
			continue
		}
		switch req.Op {
		case "quit":
			writeJSON(map[string]any{"ok": true})
			return
		case "ping":
			writeJSON(map[string]any{"ok": true, "pong": true, "backend": "native-go"})
		case "find_browser_pids":
			pids, err := findBrowserPIDs(req.ProfileDir, req.ProfilesRoot)
			if err != nil {
				writeJSON(map[string]any{"ok": false, "error": err.Error()})
				continue
			}
			writeJSON(map[string]any{"ok": true, "pids": pids})
		case "list_browsers":
			writeJSON(map[string]any{"ok": true, "browsers": listBrowsers()})
		case "visibility":
			writeJSON(handleVisibility(req.ProfileDir, req.ProfilesRoot, req.Action))
		case "launch_browser":
			writeJSON(handleLaunchBrowser(req))
		case "stop_browsers":
			writeJSON(handleStopBrowsers(req.ProfileDir, req.ProfilesRoot))
		case "open_path":
			writeJSON(handleOpenPath(req.Path))
		case "get_foreground_hwnd":
			writeJSON(map[string]any{"ok": true, "hwnd": getForegroundHwnd()})
		case "restore_focus":
			restored := restoreFocus(req.Hwnd)
			writeJSON(map[string]any{"ok": true, "restored": restored})
		default:
			writeJSON(map[string]any{"ok": false, "error": "unsupported op: " + req.Op})
		}
	}
	if err := scanner.Err(); err != nil {
		fmt.Fprintln(os.Stderr, "stdin scanner error:", err)
		os.Exit(1)
	}
}
