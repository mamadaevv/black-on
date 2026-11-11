"""Black Screen Dim — гасит все мониторы чёрным безрамочным окном (Windows).

Для КАЖДОГО подключённого монитора создаётся отдельное borderless topmost окно.
Закрывается только рабочая область монитора (rcWork), поэтому панель задач
остаётся видимой — на ней кнопка программы и иконка в трее.
Яркость гасится и восстанавливается на ВСЕХ мониторах.

Экстренный выход (любой из способов):
  * ESC — глобально, через low-level keyboard hook;
  * Alt+F4 — тоже перехватывается хуком и завершает программу;
  * кнопка на панели задач — клик = немедленный выход (или ПКМ -> «Закрыть»).
Клавиша Windows всегда пропускается (Пуск, Win+R, Win+Tab и т.д.).
Мышь блокируется везде, КРОМЕ полосы панели задач и открытых меню: там курсор
снова видим, панель задач и трей доступны для клика.
Флаг --cover-taskbar закрывает и панель задач (полный блэкаут, выход — ESC/Alt+F4).
Подробный лог пишется в %TEMP%\\black_screen_dim.log.
"""

import ctypes
import ctypes.wintypes as wt
import logging
import os
import sys
import tempfile
import threading
import time

import screen_brightness_control as sbc

_original_brightness = None

LOG = logging.getLogger("black_screen_dim")

# По умолчанию чёрные окна закрывают монитор целиком (включая панель задач).
# Флаг --keep-taskbar оставляет незакрашенной полосу панели задач (тогда там
# видны кнопка программы и трей, и мышь в этой полосе не блокируется).
KEEP_TASKBAR = "--keep-taskbar" in sys.argv[1:]

# Через сколько секунд без движения мыши снова прятать курсор.
CURSOR_IDLE_SEC = 2.0


# --------------------------------------------------------------------------
# Keyboard hook: name a virtual-key code for log messages
# --------------------------------------------------------------------------
def _key_name(vk: int, scan: int) -> str:
    names = {
        0x08: "BACK", 0x09: "TAB", 0x0D: "ENTER", 0x1B: "ESC", 0x20: "SPACE",
        0x25: "LEFT", 0x26: "UP", 0x27: "RIGHT", 0x28: "DOWN",
        0x5B: "LWIN", 0x5C: "RWIN", 0x5D: "APP", 0x70: "F1", 0x71: "F2",
        0x72: "F3", 0x73: "F4", 0x74: "F5", 0x75: "F6", 0x76: "F7", 0x77: "F8",
        0x78: "F9", 0x79: "F10", 0x7A: "F11", 0x7B: "F12", 0x12: "LMENU",
        0x13: "CAPITAL", 0x14: "CAPS LOCK", 0x10: "SHIFT", 0x21: "PRIOR",
    }
    name = names.get(vk)
    if name:
        return name
    if 0x30 <= vk <= 0x39:
        return f"NUM{vk - 0x30}"
    if 0x41 <= vk <= 0x5A:
        return f"A{chr(vk)}"
    return f"VK{vk:02X}"


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
def setup_logging():
    log_path = os.path.join(tempfile.gettempdir(), "black_screen_dim.log")
    try:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[
                logging.FileHandler(log_path, encoding="utf-8"),
                logging.StreamHandler(sys.stderr),
            ],
        )
    except Exception:
        logging.basicConfig(level=logging.INFO)
    LOG.info("log file: %s", log_path)
    return log_path


# --------------------------------------------------------------------------
# Brightness — every monitor
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Brightness — hybrid: fast native DDC/CI (dxva2) with per-monitor WMI fallback
# --------------------------------------------------------------------------
class BrightnessController:
    """Controls brightness on every monitor. Prefers the native DDC/CI API
    (dxva2.dll, sub-ms) and falls back per monitor to screen_brightness_control
    (WMI) for panels that don't expose DDC/CI (e.g. laptop internal screens)."""

    PHYSICAL_MONITOR = None  # ctypes struct, set on Windows

    def __init__(self):
        self.targets = []   # [("native", handle, (lo,cur,hi)), ("wmi", idx)]
        self.saved = None

    @staticmethod
    def _native():
        return sys.platform == "win32" and hasattr(ctypes.windll, "dxva2")

    def _open_physical(self, hmon):
        dx = ctypes.windll.dxva2
        arr = (BrightnessController.PHYSICAL_MONITOR * 1)()
        if not dx.GetPhysicalMonitorsFromHMONITOR(int(hmon), 1, arr):
            return None
        return arr[0].hPhysicalMonitor

    def _read_native(self, handle):
        dx = ctypes.windll.dxva2
        lo = wt.DWORD(); cur = wt.DWORD(); hi = wt.DWORD()
        if not dx.GetMonitorBrightness(int(handle), ctypes.byref(lo), ctypes.byref(cur), ctypes.byref(hi)):
            return None
        return (lo.value, cur.value, hi.value)

    def _write_native(self, handle, value):
        try:
            dx = ctypes.windll.dxva2
            res = {}

            def _t():
                try:
                    res["v"] = bool(
                        dx.SetMonitorBrightness(int(handle), wt.DWORD(int(value)))
                    )
                except Exception as e:
                    res["e"] = e

            th = threading.Thread(target=_t, daemon=True)
            th.start()
            th.join(timeout=2.0)
            if th.is_alive():
                LOG.warning("native SetMonitorBrightness timed out (monitor in standby?)")
                return False
            if "e" in res:
                LOG.warning("native write failed: %r", res["e"])
                return False
            return res.get("v", False)
        except Exception as e:
            LOG.warning("native write error: %r", e)
            return False

    def _close_native(self, handle):
        try:
            dx = ctypes.windll.dxva2
            arr = (BrightnessController.PHYSICAL_MONITOR * 1)()
            arr[0].hPhysicalMonitor = handle
            res = {}

            def _t():
                try:
                    res["v"] = dx.DestroyPhysicalMonitors(1, arr)
                except Exception as e:
                    res["e"] = e

            th = threading.Thread(target=_t, daemon=True)
            th.start()
            th.join(timeout=2.0)
            if th.is_alive():
                return
            if "e" in res:
                LOG.warning("native close failed: %r", res["e"])
        except Exception as e:
            LOG.warning("native close error: %r", e)

    def _build(self):
        self.targets = []
        if self._native():
            for i, hmon in enumerate(enum_monitor_handles()):
                handle = None
                try:
                    handle = self._open_physical(hmon)
                except Exception as e:
                    LOG.warning("native open failed: %r", e)
                    handle = None
                if handle is not None:
                    try:
                        r = self._read_native(handle)
                    except Exception as e:
                        LOG.warning("native read failed: %r", e)
                        r = None
                    if r is not None:
                        self.targets.append(("native", handle, r))
                        continue
                    try:
                        self._close_native(handle)
                    except Exception:
                        pass
                self.targets.append(("wmi", i))
        if not self.targets:
            LOG.warning("no monitors via native; brightness control disabled")
        LOG.info("brightness targets: %s", [t[0] for t in self.targets])

    def save(self):
        self._build()
        values = []
        for t in self.targets:
            if t[0] == "native":
                _, handle, (lo, cur, hi) = t
                values.append(cur)
            else:
                idx = t[1]
                try:
                    v = sbc.get_brightness(display=idx, method="wmi")
                except Exception as e:
                    LOG.warning("wmi get display %d failed: %r", idx, e)
                    v = None
                if isinstance(v, list):
                    v = v[0] if v else None
                values.append(v)
        self.saved = values
        LOG.info("saved brightness: %s", values)
        return values

    def dim(self):
        for t in self.targets:
            if t[0] == "native":
                _, handle, (lo, cur, hi) = t
                ok = self._write_native(handle, lo)
                LOG.info("native dim -> %s (%s)", lo, "ok" if ok else "FAIL")
            else:
                idx = t[1]
                try:
                    sbc.set_brightness(0, display=idx, method="wmi")
                    LOG.info("wmi dim display %d", idx)
                except Exception as e:
                    LOG.warning("wmi dim display %d failed: %r", idx, e)

    def undim(self):
        """Вернуть сохранённую яркость, НЕ закрывая handles — чтобы можно было
        временно показать экран (Диспетчер задач, меню «Пуск») и снова погасить."""
        if self.saved is None:
            return
        for t, val in zip(self.targets, self.saved):
            if val is None:
                continue
            if t[0] == "native":
                _, handle, _ = t
                ok = self._write_native(handle, val)
                LOG.info("native undim %s (%s)", val, "ok" if ok else "FAIL")
            else:
                idx = t[1]
                try:
                    sbc.set_brightness(int(val), display=idx, method="wmi")
                    LOG.info("wmi undim display %d -> %s", idx, val)
                except Exception as e:
                    LOG.warning("wmi undim display %d failed: %r", idx, e)

    def restore(self):
        """Окончательное восстановление яркости и закрытие handles."""
        if self.saved is None:
            self.close()
            return
        self.undim()
        self.close()

    def close(self):
        for t in self.targets:
            if t[0] == "native":
                try:
                    self._close_native(t[1])
                except Exception:
                    pass


# --------------------------------------------------------------------------
# Win32 overlay — one borderless topmost window per monitor
# --------------------------------------------------------------------------
if sys.platform == "win32":
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32
    try:
        shcore = ctypes.windll.shcore
    except Exception:
        shcore = None


    WS_POPUP = 0x80000000
    WS_VISIBLE = 0x10000000
    WS_SYSMENU = 0x00080000
    WS_MINIMIZEBOX = 0x00020000
    WS_EX_APPWINDOW = 0x00040000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TOOLWINDOW = 0x00000080
    SWP_SHOWWINDOW = 0x0040
    HWND_TOPMOST = -1
    WM_PAINT = 0x000F
    WM_ERASEBKGND = 0x0014
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_TIMER = 0x0113
    WM_KEYDOWN_LL = 0x0100
    VK_ESCAPE = 0x1B
    VK_LWIN = 0x5B          # клавиша Windows — всегда пропускаем
    VK_RWIN = 0x5C
    VK_F4 = 0x73
    VK_MENU = 0x12
    VK_LMENU = 0xA4
    VK_RMENU = 0xA5
    LLKHF_ALTDOWN = 0x0020  # в KBDLLHOOKSTRUCT.flags — нажат Alt
    WM_KEYUP_LL = 0x0101
    WM_SYSKEYDOWN_LL = 0x0104
    WM_SYSKEYUP_LL = 0x0105
    WH_KEYBOARD_LL = 13
    WH_MOUSE_LL = 14
    GWL_EXSTYLE = -20
    HWND_BOTTOM = 1
    HWND_NOTOPMOST = -2
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    WM_SIZE = 0x0005
    WM_SYSCOMMAND = 0x0112
    WM_LBUTTONUP = 0x0202
    WM_CONTEXTMENU = 0x007B
    WM_COMMAND = 0x0111
    SC_MINIMIZE = 0xF020
    SC_RESTORE = 0xF120
    SIZE_MINIMIZED = 1
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    IDI_APPLICATION = 32512
    MONITORINFOF_PRIMARY = 0x00000001
    TASKBAR_FALLBACK_PX = 48       # резервная полоса, если панель задач авто-скрыта
    MOUSE_NUDGE_TAG = 0x42424242
    DT_CENTER = 0x00000001
    DT_VCENTER = 0x00000004
    DT_SINGLELINE = 0x00000020
    TRANSPARENT = 1
    DEFAULT_GUI_FONT = 17
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_DISPLAY_REQUIRED = 0x00000002

    LRESULT = ctypes.c_int64
    HMONITOR = ctypes.c_void_p
    HHOOK = ctypes.c_void_p
    HCURSOR = ctypes.c_void_p
    ULONG_PTR = ctypes.c_void_p
    UINT_PTR = ctypes.c_void_p

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wt.BOOL, HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
    )
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("style", wt.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", wt.INT),
            ("cbWndExtra", wt.INT),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", HCURSOR),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm", wt.HICON),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wt.HDC),
            ("fErase", wt.BOOL),
            ("rcPaint", wt.RECT),
            ("fRestore", wt.BOOL),
            ("fIncUpdate", wt.BOOL),
            ("rgbReserved", wt.BYTE * 32),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD),
            ("scanCode", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("rcMonitor", wt.RECT),
            ("rcWork", wt.RECT),
            ("dwFlags", wt.DWORD),
        ]


        _fields_ = [
            ("pt", wt.POINT),
            ("mouseData", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    # --- prototypes (64-bit safe) ---
    user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), MONITORENUMPROC, wt.LPARAM]
    user32.EnumDisplayMonitors.restype = wt.BOOL
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wt.ATOM
    user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        wt.INT, wt.INT, wt.INT, wt.INT, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wt.HWND
    user32.ShowWindow.argtypes = [wt.HWND, wt.INT]
    user32.ShowWindow.restype = wt.BOOL
    user32.UpdateWindow.argtypes = [wt.HWND]
    user32.UpdateWindow.restype = wt.BOOL
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, wt.INT, wt.INT, wt.INT, wt.INT, wt.UINT]
    user32.SetWindowPos.restype = wt.BOOL
    user32.SetTimer.argtypes = [wt.HWND, UINT_PTR, wt.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = UINT_PTR
    user32.KillTimer.argtypes = [wt.HWND, UINT_PTR]
    user32.KillTimer.restype = wt.BOOL
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = wt.BOOL
    user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wt.HDC
    user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.EndPaint.restype = wt.BOOL
    user32.InvalidateRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]
    user32.InvalidateRect.restype = wt.BOOL
    user32.PostQuitMessage.argtypes = [wt.INT]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.GetMessageW.restype = wt.LONG
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.TranslateMessage.restype = wt.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = wt.LONG
    user32.SetWindowsHookExW.argtypes = [wt.INT, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.SetWindowsHookExW.restype = HHOOK
    user32.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = [HHOOK]
    user32.UnhookWindowsHookEx.restype = wt.BOOL
    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.DestroyWindow.restype = wt.BOOL
    user32.ShowCursor.argtypes = [wt.BOOL]
    user32.ShowCursor.restype = wt.INT
    user32.mouse_event.argtypes = [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    user32.mouse_event.restype = None
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.SetProcessDPIAware.argtypes = []
    user32.SetProcessDPIAware.restype = wt.BOOL
    gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
    gdi32.DeleteObject.restype = wt.BOOL
    gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
    gdi32.SetTextColor.restype = wt.COLORREF
    gdi32.SetBkMode.argtypes = [wt.HDC, wt.INT]
    gdi32.SetBkMode.restype = wt.INT
    gdi32.GetStockObject.argtypes = [wt.INT]
    gdi32.GetStockObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, wt.INT, ctypes.POINTER(wt.RECT), wt.UINT]
    user32.DrawTextW.restype = wt.INT
    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HINSTANCE
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wt.DWORD
    kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
    kernel32.SetThreadExecutionState.restype = wt.DWORD
    # --- мониторы / иконки ---
    HMONITOR_PTR = ctypes.POINTER(MONITORINFO)
    user32.GetMonitorInfoW.argtypes = [HMONITOR, HMONITOR_PTR]
    user32.GetMonitorInfoW.restype = wt.BOOL
    user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, wt.INT, wt.INT, wt.UINT]
    user32.LoadImageW.restype = ctypes.c_void_p          # HICON/HANDLE
    user32.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
    user32.LoadIconW.restype = ctypes.c_void_p
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, wt.INT]
    user32.GetClassNameW.restype = wt.INT
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL

    # --- native DDC/CI brightness (dxva2) ---
    class PHYSICAL_MONITOR(ctypes.Structure):
        _fields_ = [
            ("hPhysicalMonitor", wt.HANDLE),
            ("szPhysicalMonitorDescription", ctypes.c_wchar * 128),
        ]

    try:
        dx = ctypes.windll.dxva2
        dx.GetPhysicalMonitorsFromHMONITOR.argtypes = [
            HMONITOR, wt.DWORD, ctypes.POINTER(PHYSICAL_MONITOR)]
        dx.GetPhysicalMonitorsFromHMONITOR.restype = wt.BOOL
        dx.GetMonitorBrightness.argtypes = [
            wt.HANDLE, ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD)]
        dx.GetMonitorBrightness.restype = wt.BOOL
        dx.SetMonitorBrightness.argtypes = [wt.HANDLE, wt.DWORD]
        dx.SetMonitorBrightness.restype = wt.BOOL
        dx.DestroyPhysicalMonitors.argtypes = [
            wt.DWORD, ctypes.POINTER(PHYSICAL_MONITOR)]
        dx.DestroyPhysicalMonitors.restype = wt.BOOL
        BrightnessController.PHYSICAL_MONITOR = PHYSICAL_MONITOR
    except Exception as e:
        LOG.warning("dxva2 init failed: %r", e)

    _hwnds = []
    _hint_active = True
    _hook_id = None
    _hint_text = "ESC or Alt+F4 - exit  |  taskbar button - exit  |  input locked"
    _monitors = []          # [(rcMonitor, rcWork, is_primary), ...]
    _escape_band = False    # есть ли свободная от оверлеев полоса (панель задач)
    _cursor_shown = True
    _last_mouse_move = 0.0   # время последнего настоящего движения мыши
    _alt_down = False       # сами отслеживаем Alt (для Alt+F4)

    def enum_monitor_rects():
        """Возвращает [(rcMonitor, rcWork, is_primary), ...] в device-координатах.

        rcWork — часть монитора БЕЗ панели задач и других appbar'ов. Её мы и
        закрываем чёрным, оставляя полосу панели задач видимой и доступной.
        """
        infos = []

        def cb(hmon, hdc, lprect, lparam):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                m = (mi.rcMonitor.left, mi.rcMonitor.top,
                     mi.rcMonitor.right, mi.rcMonitor.bottom)
                w = (mi.rcWork.left, mi.rcWork.top,
                     mi.rcWork.right, mi.rcWork.bottom)
                infos.append((m, w, bool(mi.dwFlags & MONITORINFOF_PRIMARY)))
            else:
                r = lprect.contents
                rect = (r.left, r.top, r.right, r.bottom)
                infos.append((rect, rect, True))
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
        return infos

    def enum_monitor_handles():
        handles = []

        def cb(hmon, hdc, lprect, lparam):
            handles.append(hmon)
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
        return handles

    # ------------------------------------------------------------------
    # «Полоса спасения»: панель задач / трей
    # ------------------------------------------------------------------
    def _rect_area(r):
        return max(0, r[2] - r[0]) * max(0, r[3] - r[1])

    def _point_in_rect(x, y, r):
        return r[0] <= x < r[2] and r[1] <= y < r[3]

    def _in_free_band(x, y):
        """Точка внутри монитора, но вне чёрных окон — т.е. на панели задач."""
        for m_rect, w_rect, _primary in _monitors:
            if not _point_in_rect(x, y, m_rect):
                continue
            return not _point_in_rect(x, y, w_rect)
        return False

    def _foreground_is_menu():
        """Открыто какое-то контекстное меню (класс #32768) — ввод не блокируем,
        иначе до пунктов меню над чёрным полем нельзя дотянуться мышью."""
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        buf = ctypes.create_unicode_buffer(64)
        if user32.GetClassNameW(hwnd, buf, 64):
            return buf.value == "#32768"
        return False

    def _input_allowed(x, y):
        if _foreground_is_menu():       # меню кнопки панели задач и т.п.
            return True
        return _escape_band and _in_free_band(x, y)

    def _set_cursor(shown):
        global _cursor_shown
        if shown == _cursor_shown:
            return
        try:
            ret = user32.ShowCursor(bool(shown))
            _cursor_shown = shown
            LOG.info("_set_cursor(%s) -> ShowCursor returned %d", shown, ret)
        except Exception as e:
            LOG.warning("_set_cursor error: %r", e)

    def _cursor_idle_check():
        """Курсор виден, пока мышь двигают; прячем через CURSOR_IDLE_SEC простоя.
        Вызывается из таймера в основном потоке (ShowCursor — счётчик процесса)."""
        if not _cursor_shown:
            return
        if time.time() - _last_mouse_move >= CURSOR_IDLE_SEC:
            _set_cursor(False)

    # ------------------------------------------------------------------
    # Иконка
    # ------------------------------------------------------------------
    def _icon_dir():
        try:
            if getattr(sys, "frozen", False):
                base = getattr(sys, "_MEIPASS", None) or os.path.dirname(sys.executable)
                return base
        except Exception:
            pass
        try:
            return os.path.dirname(os.path.abspath(__file__))
        except Exception:
            return os.getcwd()

    def _load_icon(size=0):
        """icon.ico рядом со скриптом/exe -> ресурс #1 exe -> системная иконка."""
        try:
            for name in ("icon.ico", "black_screen_dim.ico"):
                path = os.path.join(_icon_dir(), name)
                if os.path.exists(path):
                    h = user32.LoadImageW(None, path, IMAGE_ICON, size, size,
                                          LR_LOADFROMFILE)
                    if h:
                        LOG.info("icon loaded: %s (%spx)", path, size)
                        return h
            if getattr(sys, "frozen", False):
                hinst = kernel32.GetModuleHandleW(None)
                for rid in (1, 32512):
                    h = user32.LoadImageW(hinst, rid, IMAGE_ICON, size, size, 0)
                    if h:
                        LOG.info("icon loaded from exe resource #%s", rid)
                        return h
        except Exception as e:
            LOG.warning("icon load error: %r", e)
        return user32.LoadIconW(None, IDI_APPLICATION) or 0

    def _wndproc(hwnd, msg, wparam, lparam):
        global _hint_active
        if msg == WM_PAINT:
            # Background (black) is erased by DefWindowProc via the class brush.
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            if _hint_active:
                gdi32.SetTextColor(hdc, 0xFFFFFF)
                gdi32.SetBkMode(hdc, TRANSPARENT)
                font = gdi32.GetStockObject(DEFAULT_GUI_FONT)
                old = gdi32.SelectObject(hdc, font)
                buf = ctypes.create_unicode_buffer(_hint_text)
                user32.DrawTextW(
                    hdc, buf, -1, ctypes.byref(ps.rcPaint),
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                )
                if old:
                    gdi32.SelectObject(hdc, old)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_TIMER:
            if wparam == 1:
                _hint_active = False
                user32.KillTimer(hwnd, 1)
                for h in _hwnds:
                    user32.InvalidateRect(h, None, True)
                return 0
            if wparam == 2 and _hwnds and hwnd == _hwnds[0]:
                _cursor_idle_check()
                # держим фокус на первом (видимом в панели задач) окне: тогда
                # клик по кнопке = «свернуть» = выход, а не просто активация
                if not _foreground_is_menu():
                    if user32.GetForegroundWindow() != hwnd:
                        user32.SetForegroundWindow(hwnd)
                return 0
            return 0
        if msg == WM_SYSCOMMAND:
            # клик по нашей кнопке на панели задач (minimize/restore) = выход
            cmd = int(wparam) & 0xFFF0
            if cmd in (SC_MINIMIZE, SC_RESTORE):
                LOG.info("taskbar button activated (%#x) -> exit", cmd)
                user32.PostQuitMessage(0)
                return 0
        if msg in (WM_DESTROY, WM_CLOSE):
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _low_level_keyboard_proc(nCode, wParam, lParam):
        global _alt_down
        if nCode >= 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            # Любая нажатая клавиша (или отпускание) = немедленный выход из режима
            # блокировки: убираем чёрный экран и отпускаем ввод системе.
            if wParam in (WM_KEYDOWN_LL, WM_SYSKEYDOWN_LL, WM_KEYUP_LL, WM_SYSKEYUP_LL):
                keyname = _key_name(kb.vkCode, kb.scanCode)
                LOG.info("%s pressed -> exit", keyname)
                user32.PostQuitMessage(0)
                return user32.CallNextHookEx(_hook_id, nCode, wParam, lParam)
        return user32.CallNextHookEx(_hook_id, nCode, wParam, lParam)

    _mouse_hook_id = None

    def _low_level_mouse_proc(nCode, wParam, lParam):
        global _last_mouse_move
        if nCode >= 0:
            ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            # allow only our own idle-keepalive nudge (tagged dwExtraInfo);
            # block every real mouse event (moves, clicks, wheel)
            if int(ms.dwExtraInfo) == MOUSE_NUDGE_TAG:
                return user32.CallNextHookEx(_mouse_hook_id, nCode, wParam, lParam)
            # «полоса спасения» — панель задач и трей: ввод пропускаем, курсор
            # делаем видимым, чтобы можно было экстренно завершить программу
            if _input_allowed(ms.pt.x, ms.pt.y):
                _set_cursor(True)
                return user32.CallNextHookEx(_mouse_hook_id, nCode, wParam, lParam)
            # движение мыши: сбрасываем таймер простоя и показываем курсор;
            # само движение чёрный экран не убирает.
            if wParam in (WM_MOUSEMOVE, WM_NCMOUSEMOVE):
                _last_mouse_move = time.time()
                _set_cursor(True)
                return 1  # движение блокируем, но чёрный экран не снимаем
            # клик мыши = немедленный выход (любая кнопка или колесо)
            if wParam in (WM_LBUTTONDOWN, WM_LBUTTONDBLCLK, WM_RBUTTONDOWN,
                          WM_MBUTTONDOWN, WM_XBUTTONDOWN, WM_MOUSEWHEEL,
                          WM_MOUSEHWHEEL):
                LOG.info("mouse click -> exit")
                user32.PostQuitMessage(0)
                return user32.CallNextHookEx(_mouse_hook_id, nCode, wParam, lParam)
            return 1  # всё остальное блокируем

    def run_overlay():
        global _hwnds, _hook_id, _mouse_hook_id, _monitors, _escape_band
        # Per-monitor V2 DPI awareness: device-coord rects map 1:1 to each
        # monitor regardless of mixed DPI / where the primary sits.
        if shcore is not None:
            try:
                shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE_V2
            except Exception as e:
                LOG.warning("SetProcessDpiAwareness failed: %r", e)
                user32.SetProcessDPIAware()
        else:
            user32.SetProcessDPIAware()

        monitors = enum_monitor_rects()
        LOG.info("monitors found: %s", monitors)
        if not monitors:
            LOG.warning("no monitors enumerated, falling back to primary")
            w = user32.GetSystemMetrics(0)  # SM_CXSCREEN
            h = user32.GetSystemMetrics(1)  # SM_CYSCREEN
            monitors = [((0, 0, w, h), (0, 0, w, h), True)]
        _monitors = monitors

        # Окна рисуются на ВЁСЬ монитор (rcMonitor). rcWork используется только
        # для вычисления «полосы спасения»: если панель задач видна и не авто-скрыта,
        # она остаётся доступной для клика (и курсор не блокируется в её полосе).
        # WS_EX_APPWINDOW/WS_SYSMENU первого окна нужны для кнопки в панели задач;
        # они влияют только на rcWork, поэтому для рисования всегда берём rcMonitor.
        rects = [m_rect for (m_rect, _w, _p) in monitors]

        if not KEEP_TASKBAR:
            _escape_band = False
        else:
            # полоса спасения = видимая часть панели задач (rcWork != rcMonitor)
            _escape_band = any(r != m for (r, m) in zip(rects, monitors))
            if not _escape_band:
                # Панель задач авто-скрыта (rcWork == rcMonitor) — резервируем
                # полосу снизу на основном мониторе, иначе мышь заблокирована везде.
                idx = next((i for i, mi in enumerate(monitors) if mi[2]), 0)
                l, t, r, b = m_rect
                rects[idx] = (l, t, r, max(t + 1, b - TASKBAR_FALLBACK_PX))
                _escape_band = True
                LOG.info("taskbar band not detected; reserved %d px on monitor %d",
                         TASKBAR_FALLBACK_PX, idx)
        LOG.info("overlay rects: %s (escape band: %s)", rects, _escape_band)

        wndproc = WNDPROC(_wndproc)
        cls_name = "BlackScreenDimCls"
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.hbrBackground = gdi32.CreateSolidBrush(0x000000)
        wc.lpszClassName = cls_name
        hicon = _load_icon(32)
        hicon_sm = _load_icon(16) or hicon
        wc.hIcon = hicon
        wc.hIconSm = hicon_sm
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            LOG.error("RegisterClassExW failed: %d", kernel32.GetLastError())
            return

        owner = 0
        for i, (left, top, right, bottom) in enumerate(rects):
            w = right - left
            h = bottom - top
            # Первое окно — обычное, оно же кнопка в панели задач; остальные
            # делаем owned (подчинёнными) ему, чтобы кнопка была ровно одна.
            ex_style = WS_EX_TOPMOST | (WS_EX_APPWINDOW if i == 0 else WS_EX_TOOLWINDOW)
            style = WS_POPUP | WS_VISIBLE
            if i == 0:
                # системное меню + minimize — чтобы пункт «Закрыть» в меню
                # кнопки панели задач был активен, а клик по кнопке гасил окно
                style |= WS_SYSMENU | WS_MINIMIZEBOX
            hwnd = user32.CreateWindowExW(
                ex_style,
                cls_name, "Black Screen Dim",
                style,
                left, top, w, h,
                owner, 0, hinst, 0,
            )
            if not hwnd:
                LOG.error("CreateWindowExW failed for %s: %d",
                          (left, top, right, bottom), kernel32.GetLastError())
                continue
            if i == 0:
                owner = hwnd
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.UpdateWindow(hwnd)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, left, top, w, h, SWP_SHOWWINDOW)
            user32.SetTimer(hwnd, 1, 1000, None)
            if i == 0:
                user32.SetTimer(hwnd, 2, 500, None)  # kursor po prostoyu + fokus
            _hwnds.append(hwnd)
        LOG.info("created %d overlay window(s)", len(_hwnds))

        # hide cursor (хук вернёт его в полосе панели задач)
        _set_cursor(False)
        # global ESC hook (also blocks all other keyboard input)
        kb_proc = HOOKPROC(_low_level_keyboard_proc)
        _hook_id = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_proc, hinst, 0)
        if not _hook_id:
            LOG.warning("SetWindowsHookExW failed: %d", kernel32.GetLastError())
        # global mouse hook: block all real mouse input
        mouse_proc = HOOKPROC(_low_level_mouse_proc)
        _mouse_hook_id = user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_proc, hinst, 0)
        if not _mouse_hook_id:
            LOG.warning("mouse hook failed: %d", kernel32.GetLastError())

        # keep display awake while running (prevents monitor standby, which would
        # make ESC's first press get swallowed by the wake and a ~30s DDC hang)
        sees = kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED
        )
        LOG.info("SetThreadExecutionState -> %s", sees)

        # belt-and-suspenders: emit a tiny (invisible) mouse move every 30s so the
        # OS and any monitor hardware idle timer never trip during long idle.
        _activity_stop = threading.Event()

        def _activity():
            while not _activity_stop.wait(30):
                try:
                    tag = ctypes.c_void_p(MOUSE_NUDGE_TAG)
                    user32.mouse_event(0x0001, 1, 0, 0, tag)
                    user32.mouse_event(0x0001, 0xFFFFFFFF, 0, 0, tag)
                except Exception:
                    pass

        at = threading.Thread(target=_activity, daemon=True)
        at.start()

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if _hook_id:
            user32.UnhookWindowsHookEx(_hook_id)
        if _mouse_hook_id:
            user32.UnhookWindowsHookEx(_mouse_hook_id)
            _mouse_hook_id = None
        _activity_stop.set()
        at.join(timeout=1)
        kernel32.SetThreadExecutionState(ES_CONTINUOUS)  # allow display sleep again
        for h in _hwnds:
            user32.DestroyWindow(h)
        _set_cursor(True)


def _dim_and_save(bc):
    bc.save()
    bc.dim()


def main():
    setup_logging()
    LOG.info("starting Black Screen Dim")
    # Show the black overlay FIRST so the screen goes black immediately.
    # Brightness saving/dimming runs in the background, invisible behind it.
    bc = BrightnessController()
    dim_thread = threading.Thread(target=_dim_and_save, args=(bc,), daemon=True)
    dim_thread.start()
    try:
        if sys.platform == "win32":
            run_overlay()
        else:
            LOG.warning("non-Windows platform; nothing to display")
    except Exception as e:
        LOG.exception("overlay error: %r", e)
    finally:
        dim_thread.join(timeout=10)
        bc.restore()
        LOG.info("exiting")


if __name__ == "__main__":
    main()
