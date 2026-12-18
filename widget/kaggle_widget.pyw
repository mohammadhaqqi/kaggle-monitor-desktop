"""Kaggle Monitor: a small see-through, always-on-top Windows widget for all Kaggle accounts.

Shows each account's GPU quota and running notebooks, and pops up a notification on screen
(plus a Windows notification and a sound) when a notebook starts running and when it stops.
Read-only: it never starts, stops or edits anything on Kaggle.

Uses the account checks in ../kaggle_monitor.py. Tokens stay in the accounts folder
(account-NN/access_token) and are only handed to the Kaggle CLI through an environment variable.

Mouse: drag to move, drag the bottom-right corner or Ctrl+wheel to resize, click an account
for its notebooks, right-click (or ••• on hover) for the menu.

Command line: --selftest checks two accounts and exits; --snap PATH saves screenshots and exits;
--test-banner shows a sample notification.
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser
import winreg
from datetime import datetime, timezone

APP_NAME = "Kaggle Monitor"
FROZEN = bool(getattr(sys, "frozen", False))
SCRIPT = sys.executable if FROZEN else os.path.abspath(__file__)
RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
if not FROZEN:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kaggle_monitor as km  # noqa: E402

INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Programs", APP_NAME)
INSTALLED_EXE = os.path.join(INSTALL_DIR, APP_NAME + ".exe")
CFG_DIR = os.path.join(os.environ.get("APPDATA", os.path.dirname(SCRIPT)), "KaggleMonitorWidget")
CFG_FILE = os.path.join(CFG_DIR, "settings.json")
STATE_FILE = os.path.join(CFG_DIR, "notebook_status.json")
LAST_FILE = os.path.join(CFG_DIR, "last_results.json")
DEFAULT_TOKENS = os.path.join(os.path.expanduser("~"), "Documents", "kaggle-monitor", "accounts")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "KaggleMonitorWidget"
NO_WINDOW = 0x08000000
ACTIVE = km.ACTIVE
QUICK_SECS = 120  # re-check running notebooks this often between full checks

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)


# ------------------------------------------------------------------ Kaggle checks
def kernel_status(token, ref):
    try:
        out = " ".join(km.run_cli(token, ["kernels", "status", ref]))
        return out.split('"')[-2].split(".")[-1] if '"' in out else "UNKNOWN"
    except Exception:  # noqa: BLE001 - one notebook failing keeps the rest
        return "UNKNOWN"


ACC_DIR = re.compile(r"^account-(\d+)$")


def account_nums(token_dir):
    """Numbers of the account-NN folders that hold an access_token file."""
    try:
        names = os.listdir(token_dir)
    except OSError:
        return []
    return sorted(int(m.group(1)) for n in names if (m := ACC_DIR.match(n))
                  and os.path.isfile(os.path.join(token_dir, n, "access_token")))


def account_dir(token_dir, num):
    return os.path.join(token_dir, f"account-{num:02d}")


def account_label(token_dir, num):
    """The name the user typed for the account (name.txt), if any."""
    try:
        with open(os.path.join(account_dir(token_dir, num), "name.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def friendly_error(msg):
    msg = str(msg).strip()
    # The CLI ends its "not logged in" help with this line when Kaggle refuses the token.
    if "access_token" in msg or "API token" in msg or "401" in msg or "Unauthorized" in msg:
        return "Kaggle rejected the token (expired, revoked or account blocked)"
    return msg


def test_token(token):
    """(True, GPU hours left) if Kaggle accepts the token, else (False, why)."""
    try:
        rows = km.parse_csv(km.run_cli(token, ["quota", "-v"], timeout=60))
        gpu = next((km.hours(r.get("remaining")) for r in rows if r.get("resource") == "GPU"), None)
        return True, gpu
    except subprocess.TimeoutExpired:
        return False, "Kaggle didn't answer in time. Check the internet connection."
    except Exception as e:  # noqa: BLE001
        return False, friendly_error(e)


def recycle(path):
    """Move a folder to the Recycle Bin (restorable). True on success."""
    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wt.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wt.LPCWSTR)]
    # FO_DELETE; FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    op = SHFILEOPSTRUCTW(None, 3, os.path.abspath(path) + "\0", None, 0x40 | 0x10 | 0x4 | 0x400, False, None, None)
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not os.path.exists(path)


def kaggle_batch(args):
    """Child-process side: run several Kaggle CLI commands in ONE process (one account, its token in
    KAGGLE_API_TOKEN) and print the results as one JSON line. Starting the CLI once instead of ~7 times
    makes an account check several times faster, more so where antivirus scans every program start.

    args: ["account", N] -> quota + the last N notebooks + each one's status; ["status", ref, ...]."""
    import contextlib
    import io
    import builtins
    builtins.exit = builtins.quit = sys.exit  # the CLI calls exit(); a frozen app has no site.py builtins
    real_out = sys.stdout if sys.stdout is not None else open(1, "w", encoding="utf-8", closefd=False)

    def cli(*a):
        buf = io.StringIO()
        code = 0
        sys.argv = ["kaggle", *a]
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                from kaggle.cli import main as kaggle_main
                kaggle_main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
            except Exception as e:  # noqa: BLE001
                buf.write(f"\n{type(e).__name__}: {e}")
                code = 1
        lines = [l for l in buf.getvalue().splitlines() if l.strip() and not l.startswith("Warning:")]
        if code:
            raise RuntimeError(lines[-1][:200] if lines else f"exit {code}")
        return lines

    def status(ref):
        try:
            out = " ".join(cli("kernels", "status", ref))
            return out.split('"')[-2].split(".")[-1] if '"' in out else "UNKNOWN"
        except Exception:  # noqa: BLE001
            return "UNKNOWN"

    res = {}
    try:
        if args[0] == "account":
            res["quota"] = cli("quota", "-v")
            res["list"] = cli("kernels", "list", "--mine", "--sort-by", "dateRun", "--page-size", args[1], "-v")
            refs = [r.get("ref", "") for r in km.parse_csv(res["list"])]
            res["status"] = {r: status(r) for r in refs if r}
        else:
            res["status"] = {r: status(r) for r in args[1:]}
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
    real_out.write(json.dumps(res) + "\n")
    real_out.flush()


def run_batch(token, args, timeout=150):
    """Parent side: one child process (this .exe, or this script) does all of an account's calls."""
    cmd = [sys.executable, "--kaggle-batch", *args] if FROZEN else [sys.executable, SCRIPT, "--kaggle-batch", *args]
    with __import__("tempfile").TemporaryDirectory() as cfg:
        r = subprocess.run(cmd, env=km.cli_env(token, cfg), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    line = next((l for l in reversed(r.stdout.splitlines()) if l.startswith("{")), None)
    if not line:
        err = (r.stderr or r.stdout).replace(token, "***").strip().splitlines()
        raise RuntimeError(err[-1][:200] if err else f"exit {r.returncode}")
    res = json.loads(line.replace(token, "***"))
    if res.get("error"):
        raise RuntimeError(res["error"])
    return res


def check_account(num, token_dir):
    """Quota and the last notebooks of one account (like km.query_account, without the live log)."""
    from pathlib import Path
    label = account_label(token_dir, num)
    acc = {"num": num, "name": label or km.ACCOUNTS.get(num, "?"), "quota": {}, "kernels": [], "error": None,
           "checked": time.time()}
    try:
        token = km.read_token(Path(token_dir), num)
    except OSError:
        acc["error"] = "token file not found"
        return acc
    try:
        res = run_batch(token, ["account", str(km.RECENT)])
        for row in km.parse_csv(res["quota"]):
            acc["quota"][row["resource"]] = {"used": km.hours(row.get("used")),
                                             "remaining": km.hours(row.get("remaining")),
                                             "total": km.hours(row.get("total")),
                                             "refresh": row.get("refreshAt", "")}
        rows = km.parse_csv(res["list"])
        for row in rows:
            ref = row.get("ref", "")
            lr = km.parse_time(row.get("lastRunTime"))
            acc["kernels"].append({"ref": ref, "title": row.get("title", ref),
                                   "last_run": lr.timestamp() if lr else None,
                                   "status": res["status"].get(ref, "UNKNOWN")})
        if rows and "/" in rows[0].get("ref", "") and not label:
            acc["name"] = rows[0]["ref"].split("/")[0]
    except subprocess.TimeoutExpired:
        acc["error"] = "timed out"
    except Exception as e:  # noqa: BLE001
        acc["error"] = friendly_error(e)
    return acc


class Checker:
    """Background thread: checks the accounts one by one, then re-checks running notebooks often."""

    def __init__(self, app):
        self.app, self.q = app, queue.Queue()
        self.wake, self.stopped = threading.Event(), False
        self.progress = None  # (done, total) while a full check runs
        self.next_full = 0.0
        threading.Thread(target=self.run, daemon=True).start()

    def check_now(self):
        self.next_full = 0.0
        self.wake.set()

    def run(self):
        while not self.stopped:
            if time.time() >= self.next_full:
                nums = self.app.ticked_nums()  # only the accounts with a tick
                done, rest = 0, False
                for n in nums:
                    if rest and n in self.app.ticked_nums():
                        self.pause(self.app.gap)  # spread the requests out
                        rest = False
                    if self.stopped:
                        return
                    if n not in self.app.ticked_nums():  # unticked while this round was running
                        continue
                    self.progress = (nums.index(n), len(nums))
                    self.q.put(("account", check_account(n, self.app.tokens)))
                    done, rest = done + 1, True
                self.progress = None
                self.next_at = None
                if done:
                    self.q.put(("done", time.time()))
                self.next_full = time.time() + self.app.interval * 60
            wait = min(QUICK_SECS, max(1.0, self.next_full - time.time()))
            if self.wake.wait(wait):
                self.wake.clear()
                continue
            if time.time() < self.next_full - 5:
                self.quick()

    next_at = None  # when the next account is checked, during a pause between accounts

    def pause(self, secs):
        """Wait between two accounts. A long pause (up to 10 min) still re-checks running notebooks
        every 2 minutes, so a finish isn't noticed late; "Check now" ends the pause."""
        end = time.time() + secs
        self.next_at = end
        last_quick = time.time()
        while not self.stopped:
            left = end - time.time()
            if left <= 0:
                break
            if self.wake.wait(min(left, 5.0)):
                self.wake.clear()
                break
            if time.time() - last_quick >= QUICK_SECS and end - time.time() > 10:
                self.quick()
                last_quick = time.time()
        self.next_at = None

    def quick(self):
        """Status of the notebooks that were running, so a stop is noticed within ~2 minutes."""
        from pathlib import Path
        for num, refs in self.app.active_refs().items():
            try:
                token = km.read_token(Path(self.app.tokens), num)
                self.q.put(("status", num, run_batch(token, ["status", *refs])["status"]))
            except Exception:  # noqa: BLE001 - try again at the next quick check
                continue

    def stop(self):
        self.stopped = True
        self.wake.set()


# ------------------------------------------------------------------ settings, autostart, install
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def pythonw():
    w = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return w if os.path.exists(w) else sys.executable


def launch_command():
    return f'"{SCRIPT}"' if FROZEN else f'"{pythonw()}" "{SCRIPT}"'


def autostart_get():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def autostart_set(on, command=None):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, command or launch_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass


def _run_ps(script):
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=NO_WINDOW)


def shortcut_paths():
    desk = os.path.join(os.path.expanduser("~"), "Desktop")
    try:
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:
            desk = buf.value
    except OSError:
        pass
    start = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs")
    return [os.path.join(desk, APP_NAME + ".lnk"), os.path.join(start, APP_NAME + ".lnk")]


def make_shortcuts(target):
    q = lambda s: s.replace("'", "''")  # noqa: E731
    lines = ["$ws=New-Object -ComObject WScript.Shell"]
    for p in shortcut_paths():
        lines.append(f"$s=$ws.CreateShortcut('{q(p)}');$s.TargetPath='{q(target)}';"
                     f"$s.WorkingDirectory='{q(os.path.dirname(target))}';$s.IconLocation='{q(target)},0';"
                     f"$s.Description='{APP_NAME}';$s.Save()")
    _run_ps(";".join(lines))


def is_installed_copy():
    return FROZEN and os.path.normcase(os.path.abspath(sys.executable)) == os.path.normcase(INSTALLED_EXE)


def install_and_restart():
    src_dir = os.path.dirname(os.path.abspath(sys.executable))
    internal = os.path.join(src_dir, "_internal")
    os.makedirs(INSTALL_DIR, exist_ok=True)
    if os.path.isdir(internal):
        shutil.rmtree(os.path.join(INSTALL_DIR, "_internal"), ignore_errors=True)
        shutil.copytree(internal, os.path.join(INSTALL_DIR, "_internal"))
    shutil.copy2(sys.executable, INSTALLED_EXE)
    make_shortcuts(INSTALLED_EXE)
    if autostart_get():
        autostart_set(True, f'"{INSTALLED_EXE}"')
    subprocess.Popen(["cmd.exe", "/c", "timeout", "/t", "2", "/nobreak", ">nul", "&", "start", "", INSTALLED_EXE],
                     stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, close_fds=True)


def uninstall():
    autostart_set(False)
    for p in shortcut_paths():
        try:
            os.remove(p)
        except OSError:
            pass
    shutil.rmtree(CFG_DIR, ignore_errors=True)
    if is_installed_copy():
        subprocess.Popen(["cmd.exe", "/c", "timeout", "/t", "2", "/nobreak", ">nul", "&",
                          "rmdir", "/s", "/q", INSTALL_DIR],
                         stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, close_fds=True)


# ------------------------------------------------------------------ screen helpers
class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wt.DWORD)]


u32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
u32.MonitorFromPoint.restype = wt.HMONITOR
u32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFO)]


def work_area(x, y):
    mon = u32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    if mon and u32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        r = mi.rcWork
        return r.left, r.top, r.right, r.bottom
    return None


def ago(ts):
    if not ts:
        return ""
    m = max(0, int((time.time() - ts) // 60))
    if m < 1:
        return "now"
    if m < 60:
        return f"{m}m"
    if m < 48 * 60:
        return f"{m // 60}h {m % 60:02d}m"
    return f"{m // 1440}d"


def png_from_window(tkwin, w, h, path):
    """Render a Tk window (PrintWindow) to a PNG; used only for testing."""
    import struct
    import zlib
    gdi = ctypes.windll.gdi32
    hwnd = u32.GetAncestor(tkwin.winfo_id(), 2)
    hdc_win = u32.GetDC(hwnd)
    hdc = gdi.CreateCompatibleDC(hdc_win)
    bmp = gdi.CreateCompatibleBitmap(hdc_win, w, h)
    gdi.SelectObject(hdc, bmp)
    u32.PrintWindow(hwnd, hdc, 2)

    class BIH(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                    ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                    ("x", wt.LONG), ("y", wt.LONG), ("c1", wt.DWORD), ("c2", wt.DWORD)]
    bih = BIH(ctypes.sizeof(BIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi.GetDIBits(hdc, bmp, 0, h, buf, ctypes.byref(bih), 0)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(hdc)
    u32.ReleaseDC(hwnd, hdc_win)
    raw = bytearray()
    for yy in range(h):
        raw.append(0)
        row = buf.raw[yy * w * 4:(yy + 1) * w * 4]
        for xx in range(w):
            b, g, r = row[xx * 4], row[xx * 4 + 1], row[xx * 4 + 2]
            if (r, g, b) == (1, 2, 3):
                r, g, b = 200, 200, 200
            raw += bytes((r, g, b))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


# ------------------------------------------------------------------ UI
BG, LINE, FG, MUTED, TRACK = "#0e121a", "#2a3242", "#f1f4f9", "#9aa6b8", "#232a36"
# Running = green, queued = orange, finished = blue, stopped / error = red.
KAGGLE, RUN, OK, WARN, CRIT = "#20beff", "#3ddc84", "#6aa2ff", "#ffc04a", "#ff7070"
QUEUE = "#ff9f43"
KEY = "#010203"  # transparent color for the rounded corners
BASE_W = 214
RUNNING_S = {"RUNNING"}               # actually running
QUEUED_S = {"QUEUED", "NEW_SCRIPT"}   # waiting for a machine; not counted as running
STATUS_COLOR = {"RUNNING": RUN, "QUEUED": QUEUE, "NEW_SCRIPT": QUEUE, "COMPLETE": OK, "ERROR": CRIT,
                "CANCEL_ACKNOWLEDGED": MUTED, "CANCEL_REQUESTED": MUTED}


STALE_QUEUE = 24 * 3600  # queued longer than this = stuck: no count, no colour, no notification


def stale_queued(k):
    """A notebook sitting in the queue for more than a day: Kaggle will most likely never run it."""
    lr = k.get("last_run")
    return k.get("status") in QUEUED_S and bool(lr) and time.time() - lr > STALE_QUEUE


def counts(kernels):
    """(running, queued) among an account's notebooks; stuck queued ones are left out."""
    ks = kernels or []
    return (sum(1 for k in ks if k.get("status") in RUNNING_S),
            sum(1 for k in ks if k.get("status") in QUEUED_S and not stale_queued(k)))


def round_rect(cv, x0, y0, x1, y1, r, **kw):
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
           x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return cv.create_polygon(pts, smooth=True, **kw)


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def draw_name(c, x, y, text, fill, font, hidden, anchor="w"):
    """Draw a name, or, while `hidden`, a soft bar of the same length in its place (like blurred text)."""
    t = c.create_text(x, y, text=text, fill=fill, font=font, anchor=anchor)
    if not hidden:
        return t
    x0, y0, x1, y1 = c.bbox(t)
    c.delete(t)
    h = (y1 - y0) * 0.42
    bar = mix(BG, fill if fill.startswith("#") else FG, 0.38)
    return round_rect(c, x0 + 1, (y0 + y1) / 2 - h / 2, x1 - 1, (y0 + y1) / 2 + h / 2, h / 2, fill=bar, outline="")


def clip(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


class Floating:
    """Borderless, topmost, see-through Toplevel with a canvas."""

    def __init__(self, app, alpha):
        self.app = app
        self.top = tk.Toplevel(app.root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.attributes("-transparentcolor", KEY)
        self.top.attributes("-alpha", alpha)
        self.top.configure(bg=KEY)
        self.cv = tk.Canvas(self.top, bg=KEY, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)


class Banner(Floating):
    """On-screen notification in the bottom-right corner; click it to open the notebook."""
    BASE_W, BASE_H, SECS = 290, 64, 15

    def __init__(self, app, kind, title, message, url):
        super().__init__(app, 0.97)
        self.kind, self.title, self.message, self.url = kind, title, message, url
        P = app.px
        self.W, self.H = P(self.BASE_W), P(self.BASE_H)
        self.cv.configure(width=self.W, height=self.H, cursor="hand2")
        self.cv.bind("<Button-1>", self.on_click)
        self.draw()
        self.job = None if app.n_sticky else self.top.after(self.SECS * 1000, self.close)

    def draw(self):
        c, P, W, H = self.cv, self.app.px, self.W, self.H
        color = {"start": RUN, "queue": QUEUE, "ok": OK, "fail": CRIT}.get(self.kind, KAGGLE)
        c.delete("all")
        round_rect(c, 1, 1, W - 2, H - 2, P(10), fill=BG, outline=color)
        c.create_rectangle(P(1), P(10), P(5), H - P(10), fill=color, outline="")
        pad = P(14)
        c.create_text(pad, P(16), text=clip(self.title, 38), fill=FG,
                      font=("Segoe UI Semibold", -max(9, P(12))), anchor="w")
        c.create_text(pad, P(35), text=clip(self.message, 46), fill=MUTED,
                      font=("Segoe UI", -max(8, P(10.5))), anchor="w")
        c.create_text(pad, P(51), text="Click to open on Kaggle" if self.url else "", fill=color,
                      font=("Segoe UI", -max(7, P(9.5))), anchor="w")
        c.create_text(W - P(12), P(14), text="✕", fill=MUTED, font=("Segoe UI", -max(8, P(10))), tags=("x",))

    def on_click(self, e):
        hit = any("x" in self.cv.gettags(i) for i in self.cv.find_overlapping(e.x - 4, e.y - 4, e.x + 4, e.y + 4))
        if not hit and self.url:
            webbrowser.open(self.url)
        self.close()

    def close(self):
        if self.job:
            try:
                self.top.after_cancel(self.job)
            except (tk.TclError, ValueError):
                pass
        self.top.destroy()
        if self in self.app.banners:
            self.app.banners.remove(self)
        self.app.stack_banners()


class AccountPopup(Floating):
    """The notebooks of one account, next to the widget."""
    BASE_W = 300

    def __init__(self, app, num):
        super().__init__(app, max(app.alpha, 0.95))
        self.num, self.drag, self.rows = num, None, []
        self.cv.bind("<ButtonPress-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_motion)
        self.cv.bind("<ButtonRelease-1>", lambda e: setattr(self, "drag", None))
        self.cv.bind("<Motion>", self.on_hover)
        self.cv.bind("<Leave>", self.on_leave)
        self.top.bind("<Escape>", lambda e: self.close())
        self.draw()
        self.place()

    def size(self):
        a = self.app.accounts.get(self.num) or {}
        n = max(1, len(a.get("kernels") or []))
        P = self.app.px
        return P(self.BASE_W), P(54 + n * 20 + (18 if a.get("error") else 0) + 22)

    def place(self):
        W, H = self.size()
        root, w = self.app.root, self.app
        wx, wy = root.winfo_x(), root.winfo_y()
        wa = work_area(wx + w.W // 2, wy + 10) or (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
        gap = w.px(6)
        x = wx - W - gap if wx - W - gap >= wa[0] else min(wx + w.W + gap, wa[2] - W)
        y = max(wa[1], min(wy, wa[3] - H))
        self.top.geometry(f"{W}x{H}+{x}+{y}")

    def draw(self):
        c, P = self.cv, self.app.px
        W, H = self.size()
        c.configure(width=W, height=H)
        c.delete("all")
        self.rows = []
        round_rect(c, 1, 1, W - 2, H - 2, P(9), fill=BG, outline=LINE)
        a = self.app.accounts.get(self.num) or {"num": self.num, "name": self.app.name_of(self.num)}
        pad = P(10)
        f_t = ("Segoe UI Semibold", -max(9, P(11.5)))
        f_n = ("Segoe UI", -max(8, P(10.5)))
        f_s = ("Segoe UI", -max(7, P(9.5)))
        f_p = ("Consolas", -max(7, P(9)), "bold")
        t = c.create_text(pad, P(15), text=f"{a['num']}", fill=FG, font=f_t, anchor="w")
        draw_name(c, c.bbox(t)[2] + P(8), P(15), self.app.display_name(a), FG, f_t,
                  hidden=self.app.mask_names and self.app.show_names and not self.head_hover)
        c.create_text(W - pad, P(15), text="✕", fill=MUTED, font=("Segoe UI", -max(8, P(11))), anchor="e", tags=("close",))
        gpu, tpu = (a.get("quota") or {}).get("GPU") or {}, (a.get("quota") or {}).get("TPU") or {}
        q = []
        if gpu.get("remaining") is not None:
            q.append(f"GPU {gpu['remaining']:.1f}h of {gpu.get('total') or 0:.0f}h left")
        if tpu.get("remaining") is not None:
            q.append(f"TPU {tpu['remaining']:.1f}h left")
        sub = " · ".join(q) or ("not checked yet" if not a.get("checked") else "no quota data")
        if a.get("checked"):
            sub += f" · checked {ago(a['checked'])} ago" if ago(a["checked"]) != "now" else " · checked just now"
        c.create_text(pad, P(33), text=sub, fill=MUTED, font=f_s, anchor="w")
        y = P(46)
        if a.get("error"):
            c.create_text(pad, y + P(8), text=clip(friendly_error(a["error"]), 52), fill=CRIT, font=f_s, anchor="w")
            y += P(18)
        kernels = a.get("kernels") or []
        if not kernels:
            c.create_text(pad, y + P(10), text="No notebooks", fill=MUTED, font=f_n, anchor="w")
        for k in kernels:
            cy = y + P(10)
            st = k.get("status") or "?"
            stuck = stale_queued(k)
            col = MUTED if stuck else STATUS_COLOR.get(st, MUTED)  # stuck in the queue: grey, ignored
            label = {"CANCEL_ACKNOWLEDGED": "CANCELLED", "CANCEL_REQUESTED": "CANCELLING"}.get(st, st)
            tid = c.create_text(pad + P(4), cy, text=clip(label, 10), fill=col, font=f_p, anchor="w")
            x0, y0, x1, y1 = c.bbox(tid)
            rid = round_rect(c, x0 - P(4), cy - P(7), x1 + P(4), cy + P(7), P(4), fill=TRACK, outline="")
            c.tag_raise(tid, rid)
            when = ago(k.get("last_run"))
            when = (f"running {when}" if st in RUNNING_S else "stuck >1 day" if stuck
                    else f"queued {when}" if st in QUEUED_S else f"{when} ago") if when else ""
            c.create_text(pad + P(82), cy, text=clip(k.get("title"), 21), fill=FG, font=f_n, anchor="w",
                          tags=(f"k{len(self.rows)}",))
            c.create_text(W - pad, cy, text=when, fill=MUTED, font=f_s, anchor="e")
            self.rows.append((y, y + P(20), k.get("ref")))
            y += P(20)
        c.create_text(pad, H - P(11), text="Click a notebook to open it on Kaggle", fill=MUTED, font=f_s, anchor="w")

    def ref_at(self, e):
        P = self.app.px
        for y0, y1, ref in self.rows:
            if y0 <= e.y < y1 and e.x > P(80) and ref:
                return ref
        return None

    head_hover = False  # mouse on the title line: show the account name there

    def on_hover(self, e):
        close = any("close" in self.cv.gettags(i) for i in self.cv.find_overlapping(e.x - 2, e.y - 2, e.x + 2, e.y + 2))
        self.cv.configure(cursor="hand2" if close or self.ref_at(e) else "")
        head = e.y < self.app.px(26)
        if head != self.head_hover:
            self.head_hover = head
            self.draw()

    def on_leave(self, e):
        if self.head_hover:
            self.head_hover = False
            self.draw()

    def on_press(self, e):
        if any("close" in self.cv.gettags(i) for i in self.cv.find_overlapping(e.x - 3, e.y - 3, e.x + 3, e.y + 3)):
            self.close()
            return
        ref = self.ref_at(e)
        if ref:
            webbrowser.open(f"https://www.kaggle.com/code/{ref}")
            return
        self.drag = (e.x_root - self.top.winfo_x(), e.y_root - self.top.winfo_y())

    def on_motion(self, e):
        if self.drag:
            self.top.geometry(f"+{e.x_root - self.drag[0]}+{e.y_root - self.drag[1]}")

    def refresh(self):
        self.draw()
        W, H = self.size()
        self.top.geometry(f"{W}x{H}")

    def close(self):
        self.top.destroy()
        self.app.popup_win = None
        self.app.draw()


class TokenDialog:
    """Paste a Kaggle API token; it is checked with Kaggle before it is saved."""

    def __init__(self, manage, num=None):
        from tkinter import ttk
        self.m, self.app, self.num = manage, manage.app, num
        self.top = tk.Toplevel(manage.top)
        self.top.title("Replace token" if num else "Add account")
        self.top.attributes("-topmost", True)
        self.top.resizable(False, False)
        self.top.transient(manage.top)
        f = ttk.Frame(self.top, padding=14)
        f.pack(fill="both", expand=True)
        who = f"account {num} ({self.app.name_of(num)})" if num else "a new account"
        ttk.Label(f, text=f"API token for {who}", font=("Segoe UI Semibold", 10)).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, foreground="#555", wraplength=380, justify="left",
                  text="On kaggle.com sign in to that account, open Settings → API and click "
                       "\"Generate New Token\". Copy the token and paste it here (Ctrl+V).").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 8))
        self.token = tk.StringVar()
        self.show = tk.BooleanVar(value=False)
        self.entry = ttk.Entry(f, textvariable=self.token, width=48, show="•")
        self.entry.grid(row=2, column=0, sticky="we")
        ttk.Checkbutton(f, text="Show", variable=self.show,
                        command=lambda: self.entry.configure(show="" if self.show.get() else "•")).grid(row=2, column=1, padx=(6, 0))
        self.name = tk.StringVar(value=account_label(self.app.tokens, num) if num else "")
        ttk.Label(f, text="Name (optional, shown instead of the Kaggle username)").grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 2))
        ttk.Entry(f, textvariable=self.name, width=30).grid(row=4, column=0, sticky="w")
        self.msg = ttk.Label(f, text="", wraplength=380, justify="left")
        self.msg.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        b = ttk.Frame(f)
        b.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        self.ok = ttk.Button(b, text="Check and save", command=self.submit)
        self.ok.pack(side="left")
        ttk.Button(b, text="Cancel", command=self.top.destroy).pack(side="left", padx=(6, 0))
        self.top.bind("<Return>", lambda e: self.submit())
        self.top.bind("<Escape>", lambda e: self.top.destroy())
        self.entry.focus_set()

    def submit(self):
        token = "".join(self.token.get().split())
        if token.startswith("{"):
            try:
                token = json.loads(token).get("key", "")
            except ValueError:
                pass
        if len(token) < 20:
            self.msg.configure(text="Paste the whole token first.", foreground="#b42318")
            return
        self.ok.configure(state="disabled")
        self.msg.configure(text="Checking the token with Kaggle…", foreground="#555")
        result = {}
        threading.Thread(target=lambda: result.update(r=test_token(token)), daemon=True).start()

        def wait():
            if "r" not in result:
                self.top.after(300, wait)
                return
            ok, info = result["r"]
            if not ok:
                self.ok.configure(state="normal")
                self.msg.configure(text=f"Not saved: {info}", foreground="#b42318")
                return
            self.save(token)

        wait()

    def save(self, token):
        nums = account_nums(self.app.tokens)
        num = self.num or (max(nums) + 1 if nums else 1)
        d = account_dir(self.app.tokens, num)
        try:
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "access_token"), "w", encoding="utf-8") as f:
                f.write(token)
            name = self.name.get().strip()
            if name:
                with open(os.path.join(d, "name.txt"), "w", encoding="utf-8") as f:
                    f.write(name)
            elif os.path.exists(os.path.join(d, "name.txt")):
                os.remove(os.path.join(d, "name.txt"))
        except OSError as e:
            self.ok.configure(state="normal")
            self.msg.configure(text=f"Couldn't save: {e}", foreground="#b42318")
            return
        self.app.accounts.pop(num, None)
        self.app.refresh_nums()
        self.app.check_one(num)
        self.app.layout()
        self.m.refresh()
        self.top.destroy()


class ManageWindow:
    """Accounts list: add an account, replace a token, remove accounts (to the Recycle Bin)."""

    def __init__(self, app):
        from tkinter import ttk
        self.app, self.ttk = app, ttk
        self.top = tk.Toplevel(app.root)
        self.top.title("Kaggle Monitor · Accounts")
        self.top.attributes("-topmost", True)
        self.top.minsize(560, 200)
        try:
            self.top.iconbitmap(os.path.join(RES_DIR, "kaggle_monitor.ico"))
        except tk.TclError:
            pass
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        outer = ttk.Frame(self.top, padding=12)
        outer.pack(fill="both", expand=True)
        self.list = ttk.Frame(outer)
        self.list.pack(fill="both", expand=True)
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(12, 0))
        ttk.Button(bar, text="Add account…", command=lambda: TokenDialog(self)).pack(side="left")
        self.rm_bad = ttk.Button(bar, text="Remove all not working…", command=self.remove_bad)
        self.rm_bad.pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Check ticked now", command=lambda: self.app.checker and self.app.checker.check_now()).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Open folder", command=lambda: os.startfile(self.app.tokens)
                   if os.path.isdir(self.app.tokens) else None).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        self.note = ttk.Label(outer, foreground="#555", wraplength=round(900 * app.dpi), justify="left")
        self.note.pack(fill="x", pady=(8, 0))
        self.refresh()
        x, y = app.root.winfo_x(), app.root.winfo_y()
        self.top.geometry(f"+{max(0, x - 600)}+{max(0, y)}")

    def bad(self):
        out = []
        for n in self.app.nums:
            a = self.app.accounts.get(n)
            if a and a.get("error") and not (a.get("quota") or {}).get("GPU"):
                out.append(n)
        return out

    def refresh(self):
        ttk = self.ttk
        for w in self.list.winfo_children():
            w.destroy()
        for col, (text, wdt) in enumerate((("#", 4), ("Account", 20), ("Status", 40))):
            ttk.Label(self.list, text=text, font=("Segoe UI Semibold", 9), width=wdt).grid(row=0, column=col, sticky="w", padx=(0, 8))
        for r, n in enumerate(self.app.nums, start=1):
            a = self.app.accounts.get(n) or {}
            g = ((a.get("quota") or {}).get("GPU") or {}).get("remaining")
            if not a:
                st, color = "Not checked yet", "#555"
            elif a.get("error") and g is None:
                st, color = f"Not working: {clip(friendly_error(a['error']), 64)}", "#b42318"
            else:
                st, color = f"Working · GPU {g:.1f}h left" if g is not None else "Working", "#17773e"
            ttk.Label(self.list, text=str(n)).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Label(self.list, text=clip(self.app.name_of(n), 24)).grid(row=r, column=1, sticky="w")
            ttk.Label(self.list, text=st, foreground=color).grid(row=r, column=2, sticky="w")
            ttk.Button(self.list, text="Replace token…", command=lambda n=n: TokenDialog(self, n)).grid(row=r, column=3, padx=(4, 0))
            ttk.Button(self.list, text="Remove…", command=lambda n=n: self.remove([n])).grid(row=r, column=4, padx=(4, 0))
        if not self.app.nums:
            ttk.Label(self.list, text="No accounts yet. Click \"Add account…\".", foreground="#555").grid(row=1, column=0, columnspan=3, sticky="w", pady=6)
        bad = self.bad()
        self.rm_bad.configure(state="normal" if bad else "disabled",
                              text=f"Remove all not working ({len(bad)})…" if bad else "Remove all not working")
        self.note.configure(text=f"Tokens are kept in {self.app.tokens}. Removed accounts go to the Recycle Bin, "
                                 "so you can restore them from there.")

    def remove(self, nums):
        from tkinter import messagebox
        names = ", ".join(f"{n} ({self.app.name_of(n)})" for n in nums)
        if not messagebox.askyesno("Remove accounts" if len(nums) > 1 else "Remove account",
                                   f"Remove {names}?\n\nThe token folder{'s go' if len(nums) > 1 else ' goes'} "
                                   "to the Recycle Bin. You can restore it from there.",
                                   icon="warning", parent=self.top):
            return
        failed = [n for n in nums if not recycle(account_dir(self.app.tokens, n))]
        self.app.refresh_nums()
        self.app.layout()
        self.app.draw()
        self.refresh()
        if failed:
            messagebox.showerror("Remove account", f"Couldn't remove: {', '.join(map(str, failed))}", parent=self.top)

    def remove_bad(self):
        bad = self.bad()
        if bad:
            self.remove(bad)

    def close(self):
        self.top.destroy()
        self.app.manage_win = None


class Peek(Floating):
    """Accounts window shown right next to the clock-area icon while the mouse rests on it."""

    def __init__(self, app, x, y):
        super().__init__(app, max(app.alpha, 0.95))
        self.top.withdraw()  # don't flash at Windows' default spot before it is placed
        self.x, self.y = x, y
        self.rect = app.tray.icon_rect() if app.tray else None
        self.draw()
        self.top.deiconify()
        self.top.attributes("-topmost", True)

    def where(self):
        """Top-left corner: against the icon, on the side away from the taskbar edge."""
        a = self.app
        W, H, gap = a.W, a.H, a.px(4)
        if self.rect:
            l, t, r, b = self.rect
            cx, cy = (l + r) // 2, (t + b) // 2
        else:
            l = r = cx = self.x
            t = b = cy = self.y
        wa = work_area(cx, cy) or (0, 0, a.root.winfo_screenwidth(), a.root.winfo_screenheight())
        if t >= wa[3] - 1:          # taskbar at the bottom (usual): just above the taskbar, over the icon
            x, y = cx - W // 2, wa[3] - H - gap
        elif b <= wa[1] + 1:        # taskbar at the top: just below it
            x, y = cx - W // 2, wa[1] + gap
        elif l >= wa[2] - 1:        # taskbar on the right: to the left of the icon
            x, y = wa[2] - W - gap, cy - H // 2
        elif r <= wa[0] + 1:        # taskbar on the left: to the right of the icon
            x, y = wa[0] + gap, cy - H // 2
        else:                       # icon inside the ^ box: just above it
            x, y = cx - W // 2, t - H - gap
        x = min(max(wa[0] + gap, x), wa[2] - W - gap)  # keep it on the screen
        y = min(max(wa[1] + gap, y), wa[3] - H - gap) if not (t >= wa[3] - 1 or b <= wa[1] + 1) else y
        return x, y

    def draw(self):
        a = self.app
        self.cv.configure(width=a.W, height=a.H)
        a.render(self.cv, live=False)
        x, y = self.where()
        self.top.geometry(f"{a.W}x{a.H}+{x}+{y}")

    def close(self):
        try:
            self.top.destroy()
        except tk.TclError:
            pass


class GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", ctypes.c_wchar * 128),
                ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", ctypes.c_wchar * 256),
                ("uVersion", wt.UINT), ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", wt.HICON)]


u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.DefWindowProcW.restype = ctypes.c_ssize_t
u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
u32.CreateWindowExW.restype = wt.HWND
u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
u32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
u32.LoadImageW.restype = wt.HANDLE
u32.DestroyIcon.argtypes = [wt.HICON]
u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
u32.FindWindowW.restype = wt.HWND
u32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
u32.DestroyWindow.argtypes = [wt.HWND]
shell32 = ctypes.WinDLL("shell32")
shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
k32.GetModuleHandleW.restype = wt.HMODULE

TRAY_CLASS = "KaggleMonitorTray"
WM_TRAY, WM_SHOW = 0x8000 + 1, 0x8000 + 3  # WM_APP + n


class Tray:
    """Icon next to the clock (notification area), made with the Win32 API directly.

    Its window lives on its own thread; clicks come back to Tk through `events`."""

    def __init__(self):
        self.events, self.hwnd, self.hicon, self.key = queue.Queue(), None, None, None
        self.ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)  # keep a reference: Windows calls it
        self._taskbar_created = u32.RegisterWindowMessageW("TaskbarCreated")
        threading.Thread(target=self._run, daemon=True).start()
        if not self.ready.wait(5) or not self.hwnd:
            raise OSError("tray window not created")

    def _nid(self, flags):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(nid)
        nid.hWnd, nid.uID, nid.uFlags = self.hwnd, 1, flags
        return nid

    def _add(self):
        nid = self._nid(0x1 | 0x2 | 0x4)  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage, nid.hIcon, nid.szTip = WM_TRAY, self.hicon or 0, APP_NAME
        shell32.Shell_NotifyIconW(0, ctypes.byref(nid))  # NIM_ADD
        # Version 4: Windows sends NIN_POPUPOPEN / NIN_POPUPCLOSE when the mouse rests on / leaves the icon,
        # and shows no plain tooltip (no NIF_SHOWTIP), so our own accounts window takes its place.
        v = self._nid(0)
        v.uVersion = 4
        shell32.Shell_NotifyIconW(4, ctypes.byref(v))  # NIM_SETVERSION

    def _once(self, name, gap=0.4):
        """Windows may report one click twice (mouse message + NIN_SELECT); act on the first."""
        now = time.monotonic()
        if now - self._last.get(name, 0) < gap:
            return False
        self._last[name] = now
        return True

    _last = {}

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_TRAY:
            ev = lp & 0xFFFF
            if ev in (0x0202, 0x0400, 0x0401):      # WM_LBUTTONUP, NIN_SELECT, NIN_KEYSELECT
                if self._once("left"):
                    self.events.put(("left",))
            elif ev in (0x0205, 0x007B):            # WM_RBUTTONUP, WM_CONTEXTMENU
                if self._once("right"):
                    self.events.put(("right",))
            elif ev in (0x0406, 0x0200):            # NIN_POPUPOPEN, or WM_MOUSEMOVE over the icon
                # WM_MOUSEMOVE arrives in every Windows version and also inside the ^ overflow box,
                # so the window opens even where NIN_POPUPOPEN never comes. The cursor is the anchor.
                pt = wt.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                self.events.put(("peek", pt.x, pt.y))
            elif ev == 0x0407:                      # NIN_POPUPCLOSE: mouse left the icon
                self.events.put(("unpeek",))
            return 0
        if msg == WM_SHOW:        # a second copy of the app was started: show this one
            self.events.put(("show",))
            return 0
        if msg == self._taskbar_created:  # Explorer restarted: put the icon back
            self._add()
            return 0
        if msg == 0x0010:         # WM_CLOSE
            u32.DestroyWindow(hwnd)
            return 0
        if msg == 0x0002:         # WM_DESTROY
            u32.PostQuitMessage(0)
            return 0
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _run(self):
        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, TRAY_CLASS
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, TRAY_CLASS, APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None)
        if self.hwnd:
            self._add()
        self.ready.set()
        msg = wt.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def set(self, key, ico_path, tip):
        """Change the icon (only when `key` changes) and the hover text."""
        nid = self._nid(0x4)
        if key != self.key and ico_path:
            size = u32.GetSystemMetrics(49)  # SM_CXSMICON: the tray size at this DPI
            h = u32.LoadImageW(None, ico_path, 1, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                old, self.hicon, self.key = self.hicon, h, key
                nid.uFlags |= 0x2
                nid.hIcon = h
            else:
                old = None
        else:
            old = None
        nid.szTip = tip[:127]
        shell32.Shell_NotifyIconW(1, ctypes.byref(nid))  # NIM_MODIFY
        if old:
            u32.DestroyIcon(old)

    def icon_rect(self):
        """(left, top, right, bottom) of the icon on screen, or None if Windows can't say or the
        icon isn't on a screen (it sits in the closed ^ box)."""
        class NOTIFYICONIDENTIFIER(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("guidItem", GUID)]
        ident = NOTIFYICONIDENTIFIER()
        ident.cbSize, ident.hWnd, ident.uID = ctypes.sizeof(ident), self.hwnd, 1
        r = wt.RECT()
        try:
            if shell32.Shell_NotifyIconGetRect(ctypes.byref(ident), ctypes.byref(r)) != 0:
                return None
        except (AttributeError, OSError):
            return None
        cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        if r.right - r.left <= 0 or not u32.MonitorFromPoint(wt.POINT(cx, cy), 0):  # 0: no monitor there
            return None
        return r.left, r.top, r.right, r.bottom

    def stop(self):
        try:
            shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid(0)))  # NIM_DELETE
            u32.PostMessageW(self.hwnd, 0x0010, 0, 0)
        except OSError:
            pass


def tray_icon_file(kind, count):
    """An .ico of the app icon with a coloured badge: green + number running, orange + number queued,
    blue ✓ finished, red ✕ stopped."""
    path = os.path.join(CFG_DIR, f"tray2_{kind}_{count}.ico")  # tray2: the colours changed
    if os.path.exists(path):
        return path
    try:
        from PIL import Image, ImageDraw, ImageFont
        S = 64
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((2, 2, S - 3, S - 3), radius=14, fill=(32, 190, 255))
        try:
            font = ImageFont.truetype("arialbd.ttf", 44 if kind == "plain" else 36)
        except OSError:
            font = ImageFont.load_default()
        d.text((10 if kind == "plain" else 6, 4 if kind == "plain" else 2), "K", font=font, fill="white")
        if kind != "plain":
            col = {"run": (34, 197, 94), "queue": (245, 140, 30), "ok": (52, 110, 235),
                   "fail": (239, 68, 68)}[kind]
            cx, cy, r = 44, 44, 19
            d.ellipse((cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2), fill=(14, 18, 26))
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)
            if kind in ("run", "queue"):
                try:
                    f2 = ImageFont.truetype("arialbd.ttf", 28)
                except OSError:
                    f2 = ImageFont.load_default()
                t = str(min(count, 9))
                b = d.textbbox((0, 0), t, font=f2)
                d.text((cx - (b[2] - b[0]) / 2 - b[0], cy - (b[3] - b[1]) / 2 - b[1]), t, font=f2, fill="white")
            elif kind == "ok":
                d.line((cx - 10, cy + 1, cx - 3, cy + 9, cx + 11, cy - 8), fill="white", width=6, joint="curve")
            else:
                d.line((cx - 8, cy - 8, cx + 8, cy + 8), fill="white", width=6)
                d.line((cx - 8, cy + 8, cx + 8, cy - 8), fill="white", width=6)
        os.makedirs(CFG_DIR, exist_ok=True)
        img.save(path, sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (48, 48), (64, 64)])
        return path
    except Exception as e:  # noqa: BLE001 - fall back to the plain app icon
        log_error(f"tray icon: {e}")
        plain = os.path.join(RES_DIR, "kaggle_monitor.ico")
        return plain if os.path.exists(plain) else None


class Widget:
    def __init__(self, snap=None):
        self.cfg = load_json(CFG_FILE, {})
        c = self.cfg
        self.scale = min(1.8, max(0.5, float(c.get("scale", 1.0))))
        self.alpha = min(1.0, max(0.3, float(c.get("alpha", 0.85))))
        self.interval = int(c.get("interval", 10))
        # Pause between two accounts. 20 s was the old default; an account check is now one fast process.
        self.gap = float(c.get("gap", 3))
        if self.gap == 20 and not c.get("gap_set"):
            self.gap = 3.0
        self.show_names = bool(c.get("names", True))
        self.mask_names = bool(c.get("mask_names", True))  # names hidden until the mouse is on them
        self.running_only = bool(c.get("running_only", False))
        self.n_banner = bool(c.get("n_banner", True))
        self.n_toast = bool(c.get("n_toast", True))
        self.n_sound = bool(c.get("n_sound", True))
        self.n_sticky = bool(c.get("n_sticky", True))  # pop-ups stay until closed
        # Finished / stopped marks shown on the account row until the account is clicked.
        self.alerts = {int(k): v for k, v in (c.get("alerts") or {}).items()}
        # Accounts without a tick are left out of the periodic checks. New accounts start ticked.
        self.unticked = {int(n) for n in c.get("unticked") or []}
        self.tokens = c.get("tokens") or (str(km.DEFAULT_TOKENS) if not FROZEN else DEFAULT_TOKENS)
        # A copy that ships with an "accounts" folder next to the .exe brings its accounts along:
        # on a PC with no accounts yet they are copied to the user's accounts folder once.
        # (next to the .exe for the folder build, or packed inside a one-file .exe)
        seeds = [os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "accounts"),
                 os.path.join(RES_DIR, "accounts")]
        seed = next((s for s in seeds if account_nums(s)), seeds[0])
        if FROZEN and account_nums(seed) and not account_nums(self.tokens):
            try:
                shutil.copytree(seed, self.tokens, dirs_exist_ok=True)
            except OSError as e:
                log_error(f"couldn't copy bundled accounts: {e}")
        self.nums = account_nums(self.tokens)
        self.manage_win = None
        self.accounts = {int(k): v for k, v in load_json(LAST_FILE, {}).items() if int(k) in self.nums}
        self.known = load_json(STATE_FILE, None)  # ref -> last status; None until the first check
        self.last_full = c.get("last_full")
        self.hover, self.mode, self.press = False, None, None
        self.popup_win, self.banners, self.row_hits = None, [], []
        self.peek = None  # accounts window over the clock-area icon
        self.blink = False

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", KEY)
        self.root.attributes("-alpha", self.alpha)
        self.root.configure(bg=KEY)
        try:
            self.root.iconbitmap(default=os.path.join(RES_DIR, "kaggle_monitor.ico"))
        except tk.TclError:
            pass
        self.no_save = False
        self.dpi = self.root.winfo_fpixels("1i") / 96.0
        self.cv = tk.Canvas(self.root, bg=KEY, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<ButtonPress-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_motion)
        self.cv.bind("<ButtonRelease-1>", self.on_release)
        self.cv.bind("<Button-3>", lambda e: self.popup(e.x_root, e.y_root))
        self.cv.bind("<Control-MouseWheel>", lambda e: self.set_scale(self.scale + (0.1 if e.delta > 0 else -0.1)))
        self.cv.bind("<Motion>", self.on_hover_move)
        self.cv.bind("<Enter>", lambda e: self.set_hover(True))
        self.cv.bind("<Leave>", lambda e: self.set_hover(False))
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

        self.layout()
        self.place_initial()
        self.checker = None if snap else Checker(self)
        self.tray = None
        if not snap:
            try:
                self.tray = Tray()
            except OSError as e:
                log_error(f"tray: {e}")
        self.hidden = False
        if self.tray and c.get("hidden"):  # it was minimized to the tray when it last closed
            self.minimize()
        self.pump()
        self.tray_poll()
        self.animate()
        if snap:
            self.root.after(800, lambda: self.snapshot(snap))
        elif "--test-banner" in sys.argv:
            self.root.after(500, self.test_notification)
        elif FROZEN and not is_installed_copy() and not c.get("asked_install"):
            self.root.after(1500, self.offer_install)

    # ---- data from the checker
    def active_refs(self):
        out = {}
        for num, a in list(self.accounts.items()):
            if num not in self.nums or num in self.unticked:
                continue
            refs = [k["ref"] for k in a.get("kernels") or [] if k.get("status") in ACTIVE and not stale_queued(k)]
            if refs:
                out[num] = refs
        return out

    def refresh_nums(self):
        """Pick up account folders added or removed (here or by hand in Explorer)."""
        nums = account_nums(self.tokens)
        if nums == self.nums:
            return False
        self.nums = nums
        if nums and self.unticked - set(nums):  # a removed account's number may be used again
            self.unticked = self.unticked & set(nums)
            self.cfg["unticked"] = sorted(self.unticked)
        for n in [n for n in self.accounts if n not in nums]:
            del self.accounts[n]
        if self.popup_win and self.popup_win.num not in nums:
            self.popup_win.close()
        save_json(LAST_FILE, self.accounts)
        return True

    # ---- ticks: which accounts are checked periodically
    def ticked_nums(self):
        return [n for n in account_nums(self.tokens) if n not in self.unticked]

    def set_ticks(self, nums, on):
        """Tick or untick accounts. A newly ticked one is checked at once; an unticked one keeps its
        last numbers, greyed, with no marks and no notifications."""
        changed = [n for n in nums if (n in self.unticked) == on]
        self.unticked = self.unticked - set(nums) if on else self.unticked | set(nums)
        for n in changed:
            if on:
                self.check_one(n)
            else:
                self.alerts.pop(n, None)
                for k in (self.accounts.get(n) or {}).get("kernels") or []:
                    (self.known or {}).pop(k.get("ref"), None)  # ticking it again starts fresh
        self.cfg["unticked"], self.cfg["alerts"] = sorted(self.unticked), self.alerts
        save_json(CFG_FILE, self.cfg)
        self.layout()
        self.draw()

    def check_one(self, num):
        """Check one account now (after adding it, replacing its token or ticking it)."""
        if self.checker:
            threading.Thread(target=lambda: self.checker.q.put(("account", check_account(num, self.tokens))),
                             daemon=True).start()

    def name_of(self, n):
        a = self.accounts.get(n)
        if a:
            return self.display_name(a)
        if not self.show_names:
            return f"Account {n}"
        return account_label(self.tokens, n) or km.ACCOUNTS.get(n, f"Account {n}")

    # ---- tray (icon next to the clock)
    def minimize(self):
        if not self.tray:
            from tkinter import messagebox
            messagebox.showinfo(APP_NAME, "The icon next to the clock isn't available on this PC.", parent=self.root)
            return
        if self.popup_win:
            self.popup_win.close()
        if self.root.winfo_ismapped():  # remember where it was, to come back to the same spot
            self.cfg.update(x=self.root.winfo_x(), y=self.root.winfo_y())
        self.root.withdraw()
        self.hidden = True
        self.cfg["hidden"] = True
        save_json(CFG_FILE, self.cfg)

    def restore(self):
        if self.peek:
            self.peek.close()
            self.peek = None
        x, y = self.cfg.get("x"), self.cfg.get("y")
        known = isinstance(x, int) and isinstance(y, int) and (x, y) != (0, 0)  # 0,0 came from a hidden window
        wa = work_area(x + 5, y + 5) if known else None
        if wa and wa[0] - 40 <= x <= wa[2] - 30 and wa[1] - 10 <= y <= wa[3] - 30:
            self.root.geometry(f"{self.W}x{self.H}+{x}+{y}")  # Tk forgets the spot of a window hidden at start
        self.root.deiconify()
        if not wa:
            self.move_to("right")
        self.root.attributes("-topmost", True)
        self.root.lift()
        self.hidden = False
        self.cfg["hidden"] = False
        save_json(CFG_FILE, self.cfg)
        self.draw()

    def tray_menu(self):
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Show Kaggle Monitor" if self.hidden else "Hide to the icon", command=self.toggle_hidden)
        busy = bool(self.checker and self.checker.progress)
        m.add_command(label="Checking accounts…" if busy else "Check ticked accounts now",
                      state="disabled" if busy else "normal", command=lambda: self.checker and self.checker.check_now())
        if self.alerts:
            m.add_command(label=f"Clear finished / stopped marks ({len(self.alerts)})", command=self.clear_alerts)
        m.add_separator()
        m.add_command(label="Exit", command=self.quit)
        try:
            m.tk_popup(pt.x, pt.y)
        finally:
            m.grab_release()

    def toggle_hidden(self):
        self.restore() if self.hidden else self.minimize()

    def update_tray(self):
        if not self.tray:
            return
        nums = set(self.nums) - self.unticked
        per = [counts(a.get("kernels")) for n, a in self.accounts.items() if n in nums]
        running, queued = sum(r for r, q in per), sum(q for r, q in per)
        kinds = [v.get("kind") for n, v in self.alerts.items() if n in nums]
        kind = ("fail" if "fail" in kinds else "ok" if "ok" in kinds else "run" if running
                else "queue" if queued else "plain")
        count = running if kind == "run" else queued if kind == "queue" else 0
        tip = [APP_NAME, f"{running} running" if running else "nothing running"]
        if queued:
            tip.append(f"{queued} queued")
        if kinds.count("ok"):
            tip.append(f"{kinds.count('ok')} finished")
        if kinds.count("fail"):
            tip.append(f"{kinds.count('fail')} stopped")
        key = (kind, min(count, 9))
        self.tray.set(key, tray_icon_file(kind, min(count, 9)) if key != self.tray.key else None, " · ".join(tip))

    def tray_poll(self):
        """Icon events, checked often so the hover window opens without delay."""
        while self.tray:
            try:
                ev = self.tray.events.get_nowait()
            except queue.Empty:
                break
            if ev[0] in ("left", "right", "unpeek") and self.peek:
                self.peek.close()
                self.peek = None
            if ev[0] == "left":
                self.toggle_hidden()
            elif ev[0] == "right":
                self.tray_menu()
            elif ev[0] == "show" and self.hidden:
                self.restore()
            elif ev[0] == "peek" and self.hidden:  # visible app window: nothing to add
                if not self.peek:
                    self.peek = Peek(self, ev[1], ev[2])
                    self.peek.opened = time.monotonic()
                self.peek.last = (ev[1], ev[2])  # latest mouse position over the icon
        if self.peek and time.monotonic() - self.peek.opened > 0.4:
            # Close once the mouse is away from both the icon and the window (Windows doesn't always say).
            pt = wt.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            t = self.peek.top
            lx, ly = self.peek.last
            il, it, ir, ib = self.peek.rect or (lx - self.px(16), ly - self.px(16), lx + self.px(16), ly + self.px(16))
            # Stay open while the mouse is over the icon, the window, or the space between them.
            m = self.px(3)
            left = min(il, t.winfo_rootx()) - m
            right = max(ir, t.winfo_rootx() + t.winfo_width()) + m
            top = min(it, t.winfo_rooty()) - m
            bottom = max(ib, t.winfo_rooty() + t.winfo_height()) + m
            if not (left <= pt.x <= right and top <= pt.y <= bottom):
                self.peek.close()
                self.peek = None
        self.root.after(100, self.tray_poll)

    def pump(self):
        if self.tray:
            self.update_tray()
        changed = self.refresh_nums()
        if changed:
            self.layout()
        if self.checker:
            while True:
                try:
                    msg = self.checker.q.get_nowait()
                except queue.Empty:
                    break
                changed = True
                if msg[0] == "account":
                    a = msg[1]
                    old = self.accounts.get(a["num"]) or {}
                    if a.get("error") and not a.get("kernels") and old.get("kernels"):
                        a["kernels"] = old["kernels"]  # a failed check keeps what we knew, without notifying
                        self.accounts[a["num"]] = a
                    else:
                        self.accounts[a["num"]] = a
                        self.compare(a, a.get("kernels") or [])
                elif msg[0] == "status":
                    _, num, statuses = msg
                    a = self.accounts.get(num)
                    if a:
                        for k in a.get("kernels") or []:
                            if k["ref"] in statuses and statuses[k["ref"]] != "UNKNOWN":
                                k["status"] = statuses[k["ref"]]
                        self.compare(a, a.get("kernels") or [])
                elif msg[0] == "done":
                    self.last_full = msg[1]
                    self.cfg["last_full"] = msg[1]
                    save_json(CFG_FILE, self.cfg)
            if changed:
                self.accounts = {n: a for n, a in self.accounts.items() if n in self.nums}
                save_json(LAST_FILE, self.accounts)
                if self.popup_win:
                    self.popup_win.refresh()
                if self.manage_win:
                    self.manage_win.refresh()
                self.layout()
        self.draw()
        self.root.after(400 if changed else 1000, self.pump)

    def compare(self, a, kernels):
        """Notify when a notebook starts running and when it stops (ticked accounts only)."""
        if a["num"] in self.unticked:
            return
        first = self.known is None
        if first:
            self.known = {}
        for k in kernels:
            ref, new = k["ref"], k.get("status")
            if not ref or new in (None, "UNKNOWN", "?"):
                continue
            old = self.known.get(ref)
            self.known[ref] = new
            if first or old == new:
                continue
            url = f"https://www.kaggle.com/code/{ref}"
            # Pop-ups and Windows notifications can't be hovered: with hidden names they say only the number.
            who = f"Account {a['num']}" if self.mask_names or not self.show_names \
                else f"Account {a['num']} · {self.display_name(a)}"
            stuck = old in QUEUED_S and stale_queued({"status": old, "last_run": k.get("last_run")})
            if new in ACTIVE and not stale_queued(k):
                self.alerts.pop(a["num"], None)
            if new in RUNNING_S and old not in RUNNING_S:  # started running (also straight from the queue)
                self.notify("start", f"▶ Running: {k['title']}", f"{who} · running", url)
            elif new in QUEUED_S and old not in ACTIVE:    # sent to Kaggle, waiting in the queue
                if not stale_queued(k):
                    self.notify("queue", f"⏸ Queued: {k['title']}", f"{who} · waiting for a machine", url)
            elif stuck and new not in ACTIVE:
                pass  # left the queue after more than a day stuck there: no notification, no mark
            elif old in ACTIVE and new not in ACTIVE:
                if new == "COMPLETE":
                    self.alerts[a["num"]] = {"kind": "ok", "label": "✓ DONE", "title": k["title"], "at": time.time()}
                    self.notify("ok", f"✓ Finished: {k['title']}", f"{who} · complete", url)
                else:
                    cancel = new.startswith("CANCEL")
                    self.alerts[a["num"]] = {"kind": "fail", "label": "■ STOP" if cancel else "✕ ERROR",
                                             "title": k["title"], "at": time.time()}
                    self.notify("fail", f"■ Stopped: {k['title']}", f"{who} · {'cancelled' if cancel else new.lower()}", url)
        save_json(STATE_FILE, self.known)
        self.cfg["alerts"] = self.alerts
        save_json(CFG_FILE, self.cfg)

    def clear_alerts(self, n=None):
        if n is None:
            self.alerts.clear()
        else:
            self.alerts.pop(n, None)
        self.cfg["alerts"] = self.alerts
        save_json(CFG_FILE, self.cfg)
        self.draw()

    def notify(self, kind, title, message, url):
        if self.n_banner:
            self.banners.append(Banner(self, kind, title, message, url))
            self.banners = self.banners[-4:]
            self.stack_banners()
        if self.n_toast:
            km.windows_toast(title, message, url)
        if self.n_sound:
            try:
                import winsound
                winsound.MessageBeep(0x40 if kind != "fail" else 0x30)
            except (ImportError, RuntimeError):
                pass
        topic = self.ntfy_topic()
        if topic and kind in ("ok", "fail"):
            def send():
                try:
                    body = json.dumps({"topic": topic, "title": title, "message": message,
                                       "priority": 3 if kind == "ok" else 4, "click": url}).encode()
                    req = urllib.request.Request("https://ntfy.sh/", data=body,
                                                 headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=15).close()
                except OSError:
                    pass
            threading.Thread(target=send, daemon=True).start()

    def ntfy_topic(self):
        try:
            with open(os.path.join(os.path.dirname(self.tokens), "notify_topic.txt"), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def stack_banners(self):
        x = self.root.winfo_x() + self.W // 2
        wa = work_area(x, self.root.winfo_y()) or (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight())
        y = wa[3] - self.px(12)
        for b in reversed(self.banners):
            y -= b.H
            b.top.geometry(f"{b.W}x{b.H}+{wa[2] - b.W - self.px(12)}+{y}")
            y -= self.px(8)

    def test_notification(self):
        self.notify("start", "▶ Running: Example notebook", "Account 1 · example · running", "https://www.kaggle.com/")
        self.root.after(1500, lambda: self.notify("ok", "✓ Finished: Example notebook",
                                                  "Account 1 · example · complete", "https://www.kaggle.com/"))

    def display_name(self, a):
        return (a.get("name") or "?") if self.show_names else f"Account {a.get('num')}"

    # ---- geometry
    def px(self, v):
        return round(v * self.scale * self.dpi)

    def visible_accounts(self):
        nums = list(self.nums)
        if self.running_only:
            nums = [n for n in nums if n not in self.unticked and any(counts((self.accounts.get(n) or {}).get("kernels")))]
        return nums

    def layout(self):
        rows = max(1, len(self.visible_accounts()))
        h = 3 + 16 + 2 + 16 + 4 + rows * 15 + 7
        self.W, self.H = self.px(BASE_W), self.px(h)
        self.cv.configure(width=self.W, height=self.H)
        self.root.geometry(f"{self.W}x{self.H}+{self.root.winfo_x()}+{self.root.winfo_y()}")

    def place_initial(self):
        self.root.update_idletasks()
        x, y = self.cfg.get("x"), self.cfg.get("y")
        if isinstance(x, int) and isinstance(y, int) and (x, y) != (0, 0):
            wa = work_area(x + 5, y + 5)
            if wa and wa[0] - 40 <= x <= wa[2] - 30 and wa[1] - 10 <= y <= wa[3] - 30:
                self.root.geometry(f"+{x}+{y}")
                return
        self.move_to("right")

    def move_to(self, where):
        cx, cy = self.root.winfo_x() + self.W // 2, self.root.winfo_y() + self.H // 2
        wa = work_area(cx, cy) or (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight())
        y = wa[1] + (wa[3] - wa[1] - self.H) // 2
        x = wa[0] + (wa[2] - wa[0] - self.W) // 2 if where == "center" else wa[2] - self.W - self.px(12)
        self.root.geometry(f"+{x}+{y}")
        self.save()

    def save(self):
        if self.root.winfo_ismapped():  # a hidden window reports 0,0: keep the last real spot
            self.cfg.update(x=self.root.winfo_x(), y=self.root.winfo_y())
        self.cfg.update(scale=self.scale, alpha=self.alpha,
                        interval=self.interval, gap=self.gap, names=self.show_names, mask_names=self.mask_names,
                        running_only=self.running_only, n_banner=self.n_banner, n_toast=self.n_toast,
                        n_sound=self.n_sound, n_sticky=self.n_sticky, tokens=self.tokens, alerts=self.alerts)
        save_json(CFG_FILE, self.cfg)

    def set_scale(self, s):
        self.scale = round(min(1.8, max(0.5, s)), 2)
        self.layout()
        self.draw()
        self.save()

    def set(self, attr, value):
        if attr == "gap" and self.checker and self.checker.next_at and value < self.gap:
            self.checker.wake.set()  # a shorter pause was chosen: don't sit out the old long one
        setattr(self, attr, value)
        if attr == "alpha":
            self.root.attributes("-alpha", value)
        if attr == "interval" and self.checker:
            self.checker.next_full = min(self.checker.next_full, time.time() + value * 60)
        self.layout()
        self.draw()
        if self.popup_win:
            self.popup_win.refresh()
        self.save()

    def set_hover(self, on):
        if self.mode is None:
            self.hover = on
            self.draw()

    def animate(self):
        self.blink = not self.blink
        if any(counts(a.get("kernels"))[0] for n, a in self.accounts.items() if n not in self.unticked) \
                or (self.checker and self.checker.progress):
            self.draw()
        self.root.after(700, self.animate)

    # ---- drawing
    def draw(self):
        self.render(self.cv, live=True)
        if self.peek:
            self.peek.draw()

    def render(self, c, live):
        """Draw the accounts view on canvas `c`: the widget itself (live: buttons, hover, grip)
        or the window shown over the clock-area icon (not live: picture only)."""
        P, W, H = self.px, self.W, self.H
        hover = self.hover and live
        c.delete("all")
        ticked = [n for n in self.nums if n not in self.unticked]
        kinds = {v.get("kind") for n, v in self.alerts.items() if n in ticked}
        border = CRIT if "fail" in kinds else OK if "ok" in kinds else LINE  # unacknowledged marks tint the frame
        round_rect(c, 1, 1, W - 2, H - 2, P(9), fill=BG, outline=border, width=max(1, P(1.2)) if kinds else 1)
        pad = P(8)
        f_hdr = ("Segoe UI Semibold", -max(7, P(9.5)))
        f_lbl = ("Segoe UI", -max(7, P(10)))
        f_num = ("Consolas", -max(7, P(9.5)))
        f_val = ("Consolas", -max(8, P(10.5)), "bold")
        f_big = ("Segoe UI Semibold", -max(8, P(11)))

        # header
        y = P(3) + P(16) / 2
        prog = self.checker.progress if self.checker else None
        stale = not self.last_full or time.time() - self.last_full > (self.interval + 15) * 60
        dot = (KAGGLE if self.blink else TRACK) if prog else (WARN if stale and not prog else RUN)
        c.create_oval(pad, y - P(2.5), pad + P(5), y + P(2.5), fill=dot, outline="")
        c.create_text(pad + P(10), y, text="KAGGLE", fill=KAGGLE, font=f_hdr, anchor="w")
        if hover:
            c.create_text(W - pad, y, text="✕", fill=MUTED, font=("Segoe UI", -max(8, P(10))), anchor="e", tags=("btn_close",))
            c.create_text(W - pad - P(17), y, text="—", fill=MUTED, font=("Segoe UI", -max(8, P(10))), anchor="e", tags=("btn_min",))
            c.create_text(W - pad - P(34), y, text="•••", fill=MUTED, font=("Segoe UI", -max(7, P(8))), anchor="e", tags=("btn_menu",))
        else:
            nxt = self.checker.next_at if self.checker else None
            if prog and nxt:  # pausing between two accounts: say when the next one is checked
                s = max(0, int(nxt - time.time()))
                status = f"{prog[0] + 1}/{prog[1]} · next in " + (f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s")
            elif prog:
                status = f"checking {prog[0] + 1}/{prog[1]}"
            elif self.nums and not ticked:
                status = "no accounts ticked"
            else:
                status = f"checked {ago(self.last_full)} ago" if self.last_full else "starting…"
            c.create_text(W - pad, y, text=status.replace("checked now ago", "checked just now"),
                          fill=MUTED, font=("Segoe UI", -max(7, P(9))), anchor="e")

        # summary
        y = P(3) + P(16) + P(2)
        accs = [self.accounts.get(n) for n in ticked if self.accounts.get(n)]
        per = [counts(a.get("kernels")) for a in accs]
        running, queued = sum(r for r, q in per), sum(q for r, q in per)
        gpu_left = sum(((a.get("quota") or {}).get("GPU") or {}).get("remaining") or 0 for a in accs)
        cy = y + P(16) / 2
        x = pad
        if running or not queued:
            t = c.create_text(pad, cy, text=f"▶ {running} running" if running else "Nothing running",
                              fill=RUN if running else MUTED, font=f_big, anchor="w")
            x = c.bbox(t)[2] + P(6)
        if queued:  # queued notebooks are waiting for a machine: shown apart, not counted as running
            t = c.create_text(x, cy, text=f"⏸ {queued} queued", fill=QUEUE, font=f_big, anchor="w")
            x = c.bbox(t)[2] + P(6)
        done = sum(1 for n, v in self.alerts.items() if n in ticked and v.get("kind") == "ok")
        failed = sum(1 for n, v in self.alerts.items() if n in ticked and v.get("kind") == "fail")
        for count, sym, col in ((done, "✓", OK), (failed, "✕", CRIT)):
            if count:
                t = c.create_text(x, cy, text=f"{sym}{count}", fill=col, font=f_big, anchor="w")
                x = c.bbox(t)[2] + P(5)
        c.create_text(W - pad, cy, text=f"GPU {gpu_left:.1f}h", fill=FG, font=f_val, anchor="e")
        y += P(16) + P(2)
        c.create_line(pad, y, W - pad, y, fill=LINE)
        y += P(2)

        # accounts
        row_hits = []
        rowh = P(15)
        nums = self.visible_accounts()
        if not nums:
            c.create_text(W / 2, y + rowh / 2, text="No notebooks running" if self.nums
                          else "No accounts · right-click → Accounts", fill=MUTED, font=f_lbl)
        bar_x0, bar_x1 = W - pad - P(70), W - pad - P(40)
        for n in nums:
            a = self.accounts.get(n) or {}
            cy = y + rowh / 2
            off = n in self.unticked  # not checked periodically: greyed, last known numbers, no state
            act, que = (0, 0) if off else counts(a.get("kernels"))
            err = a.get("error")
            alert = None if off else self.alerts.get(n)
            # Row state: running (green), queued (orange), finished (blue) or stopped/error (red);
            # the last two stay until the account is clicked.
            state = "run" if act else "queue" if que else (alert or {}).get("kind")
            tint = {"run": RUN, "queue": QUEUE, "ok": OK, "fail": CRIT}.get(state)
            selected = live and (self.popup_win and self.popup_win.num == n or (hover and self.hover_row == n))
            if tint:
                strength = 0.30 if selected else (0.22 if state != "run" or self.blink else 0.14)
                round_rect(c, pad - P(4), y + P(0.5), W - pad + P(4), y + rowh - P(0.5), P(4),
                           fill=mix(BG, tint, strength), outline="")
                c.create_rectangle(pad - P(4), y + P(3), pad - P(2), y + rowh - P(3), fill=tint, outline="")
            elif selected:
                round_rect(c, pad - P(4), y + P(0.5), W - pad + P(4), y + rowh - P(0.5), P(4), fill=TRACK, outline="")
            # tick box: click it to include the account in the periodic checks or leave it out
            dim = mix(BG, MUTED, 0.55)
            bx, bs = pad, P(8.5)
            by = cy - bs / 2
            over_box = live and hover and self.hover_box == n
            edge = FG if over_box else dim if off else KAGGLE
            c.create_rectangle(bx, by, bx + bs, by + bs, fill=BG if off else KAGGLE, outline=edge,
                               width=max(1, P(0.8)))
            if not off:
                c.create_line(bx + bs * 0.22, cy, bx + bs * 0.43, cy + bs * 0.24, bx + bs * 0.80, cy - bs * 0.24,
                              fill=BG, width=max(1, P(1.5)), capstyle="round", joinstyle="round")
            c.create_text(pad + P(13), cy, text=f"{n:>2}", fill=tint or (dim if off else MUTED), font=f_num, anchor="w")
            name = self.name_of(n)
            # Hidden names: a bar until the mouse is on this row (never shown in the hover window by the clock).
            reveal = live and hover and self.hover_row == n
            draw_name(c, pad + P(30), cy, clip(name, 10 if state else 14),
                      tint or (dim if off and not reveal else MUTED if off or (err and not a.get("quota")) else FG),
                      ("Segoe UI Semibold", -max(7, P(10))) if state else f_lbl,
                      hidden=self.mask_names and self.show_names and not reveal)
            if state:
                if state == "run":
                    label = (f"▶ {act} RUN" if act > 1 else "▶ RUN") + (f" +{que}Q" if que else "")
                elif state == "queue":
                    label = f"⏸ {que} QUEUE" if que > 1 else "⏸ QUEUE"
                else:
                    label = alert.get("label", "")
                c.create_text((bar_x0 - P(8) + bar_x1) / 2, cy, text=label, fill=tint,
                              font=("Segoe UI Semibold", -max(7, P(8.5))))
            g = (a.get("quota") or {}).get("GPU") or {}
            if not a:
                c.create_text(W - pad, cy, text="…", fill=MUTED, font=f_val, anchor="e")
            elif err and not g:
                c.create_text(W - pad, cy, text="error", fill=dim if off else CRIT, font=("Segoe UI", -max(7, P(9.5))), anchor="e")
            elif g.get("total"):
                rem, tot = g.get("remaining") or 0, g["total"]
                col = dim if off else CRIT if rem < 2 else WARN if rem < 6 else KAGGLE
                bw = max(2, P(3.5))
                if not state:
                    c.create_line(bar_x0, cy, bar_x1, cy, fill=TRACK, width=bw, capstyle="round")
                if rem > 0 and not state:
                    c.create_line(bar_x0, cy, bar_x0 + (bar_x1 - bar_x0) * min(1, rem / tot), cy, fill=col,
                                  width=bw, capstyle="round")
                c.create_text(W - pad, cy, text=f"{rem:.1f}h", fill=dim if off else FG, font=f_val, anchor="e")
            row_hits.append((y, y + rowh, n))
            y += rowh

        if not live:
            return
        self.row_hits = row_hits
        if hover or self.mode == "resize":
            gx, gy, g = W - P(4), H - P(4), P(7)
            col = KAGGLE if self.mode == "resize" else MUTED
            c.create_line(gx - g, gy, gx, gy - g, fill=col, width=max(1, P(1.3)), tags=("grip",))
            c.create_line(gx - g / 2, gy, gx, gy - g / 2, fill=col, width=max(1, P(1.3)), tags=("grip",))
            c.create_rectangle(gx - g - P(2), gy - g - P(2), gx + P(2), gy + P(2), outline="", fill="", tags=("grip",))

    hover_row = None
    hover_box = None  # account whose tick box the mouse is on

    def on_box(self, x):
        return x < self.px(8) + self.px(8.5) + self.px(3)

    # ---- mouse
    def tag_at(self, e):
        for item in self.cv.find_overlapping(e.x - 2, e.y - 2, e.x + 2, e.y + 2):
            for t in self.cv.gettags(item):
                if t in ("btn_close", "btn_min", "btn_menu", "grip"):
                    return t
        return None

    def row_at(self, y):
        for y0, y1, n in self.row_hits:
            if y0 <= y < y1:
                return n
        return None

    def on_hover_move(self, e):
        n = self.row_at(e.y)
        self.cv.configure(cursor="hand2" if n or self.tag_at(e) else "")
        box = n if n and self.on_box(e.x) else None
        if n != self.hover_row or box != self.hover_box:
            self.hover_row, self.hover_box = n, box
            self.draw()

    def on_press(self, e):
        t = self.tag_at(e)
        if t == "btn_close":
            self.quit()
        elif t == "btn_min":
            self.mode = None
            self.hover = False
            self.minimize()
        elif t == "btn_menu":
            self.popup(e.x_root, e.y_root)
        elif t == "grip":
            self.mode, self.start = "resize", (e.x_root, e.y_root, self.scale)
        else:
            self.mode, self.start = "drag", (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())
            self.press = (e.x_root, e.y_root, e.y, e.x)

    def on_motion(self, e):
        if self.mode == "drag":
            self.root.geometry(f"+{e.x_root - self.start[0]}+{e.y_root - self.start[1]}")
        elif self.mode == "resize":
            sx, sy, s0 = self.start
            s = round(min(1.8, max(0.5, s0 + ((e.x_root - sx) + (e.y_root - sy)) / 2 / (BASE_W * self.dpi))), 2)
            if s != self.scale:
                self.scale = s
                self.layout()
                self.draw()

    def on_release(self, e):
        clicked, box = None, False
        if self.mode == "drag" and self.press and abs(e.x_root - self.press[0]) + abs(e.y_root - self.press[1]) < 4:
            clicked, box = self.row_at(self.press[2]), self.on_box(self.press[3])
        self.press = None
        if self.mode:
            self.mode = None
            self.save()
            self.draw()
        if clicked and box:
            self.set_ticks([clicked], clicked in self.unticked)
        elif clicked:
            self.toggle_account(clicked)
        elif self.popup_win:
            self.popup_win.place()

    def toggle_account(self, n):
        if n in self.alerts:  # clicking the account acknowledges its finished / stopped mark
            self.clear_alerts(n)
        same = self.popup_win and self.popup_win.num == n
        if self.popup_win:
            self.popup_win.close()
        if not same:
            self.popup_win = AccountPopup(self, n)
        self.draw()

    # ---- menu
    def popup(self, x, y):
        m = tk.Menu(self.root, tearoff=0)
        n = self.row_at(y - self.cv.winfo_rooty())
        if n:  # right-click on an account: its own two commands first
            m.add_command(label=f"Check account {n} now", command=lambda: self.check_one(n))
            off = n in self.unticked
            m.add_command(label=f"Tick account {n} (check it periodically)" if off
                          else f"Untick account {n} (stop checking it)", command=lambda: self.set_ticks([n], off))
            m.add_separator()
        busy = bool(self.checker and self.checker.progress)
        m.add_command(label="Checking accounts…" if busy else "Check ticked accounts now",
                      state="disabled" if busy else "normal", command=lambda: self.checker and self.checker.check_now())
        every = tk.Menu(m, tearoff=0)
        self._iv = tk.IntVar(value=self.interval)
        for v in (5, 10, 15, 30, 60):
            every.add_radiobutton(label=f"{v} minutes", value=v, variable=self._iv, command=lambda v=v: self.set("interval", v))
        m.add_cascade(label="Check every", menu=every)
        pause = tk.Menu(m, tearoff=0)
        self._gv = tk.DoubleVar(value=self.gap)
        for v, label in ((0.0, "None"), (3.0, "3 seconds"), (30.0, "30 seconds"), (60.0, "1 minute"),
                         (120.0, "2 minutes"), (300.0, "5 minutes"), (600.0, "10 minutes")):
            pause.add_radiobutton(label=label, value=v, variable=self._gv,
                                  command=lambda v=v: (self.cfg.update(gap_set=True), self.set("gap", v)))
        m.add_cascade(label="Pause between accounts", menu=pause)
        tm = tk.Menu(m, tearoff=0)
        self._tv = {}
        for i in self.nums:
            self._tv[i] = tk.BooleanVar(value=i not in self.unticked)
            tm.add_checkbutton(label=f"Account {i}", variable=self._tv[i],
                               command=lambda i=i: self.set_ticks([i], self._tv[i].get()))
        tm.add_separator()
        tm.add_command(label="Tick all", command=lambda: self.set_ticks(self.nums, True))
        tm.add_command(label="Untick all", command=lambda: self.set_ticks(self.nums, False))
        m.add_cascade(label=f"Accounts to check ({len([i for i in self.nums if i not in self.unticked])} of "
                            f"{len(self.nums)})", menu=tm)
        m.add_command(label="Accounts (add / remove tokens)…", command=self.open_manage)
        if self.tray:
            m.add_command(label="Minimize to the icon next to the clock", command=self.minimize)
        m.add_separator()
        nm = tk.Menu(m, tearoff=0)
        self._nb, self._nt, self._ns = tk.BooleanVar(value=self.n_banner), tk.BooleanVar(value=self.n_toast), tk.BooleanVar(value=self.n_sound)
        nm.add_checkbutton(label="Pop-up on screen", variable=self._nb, command=lambda: self.set("n_banner", self._nb.get()))
        nm.add_checkbutton(label="Windows notification", variable=self._nt, command=lambda: self.set("n_toast", self._nt.get()))
        nm.add_checkbutton(label="Sound", variable=self._ns, command=lambda: self.set("n_sound", self._ns.get()))
        self._nk = tk.BooleanVar(value=self.n_sticky)
        nm.add_checkbutton(label="Pop-ups stay until I close them", variable=self._nk,
                           command=lambda: self.set("n_sticky", self._nk.get()))
        nm.add_separator()
        nm.add_command(label="Show a test notification", command=self.test_notification)
        m.add_cascade(label="Notifications", menu=nm)
        if self.alerts:
            m.add_command(label=f"Clear finished / stopped marks ({len(self.alerts)})", command=self.clear_alerts)
        self._names = tk.BooleanVar(value=self.show_names)
        m.add_checkbutton(label="Show account names", variable=self._names, command=lambda: self.set("show_names", self._names.get()))
        self._mask = tk.BooleanVar(value=self.mask_names)
        m.add_checkbutton(label="Hide names until the mouse is on them", variable=self._mask,
                          state="normal" if self.show_names else "disabled",
                          command=lambda: self.set("mask_names", self._mask.get()))
        self._ro = tk.BooleanVar(value=self.running_only)
        m.add_checkbutton(label="Only accounts with running or queued notebooks", variable=self._ro,
                          command=lambda: self.set("running_only", self._ro.get()))
        m.add_separator()
        m.add_command(label="Larger", command=lambda: self.set_scale(self.scale + 0.1))
        m.add_command(label="Smaller", command=lambda: self.set_scale(self.scale - 0.1))
        m.add_command(label=f"Reset size (now {self.scale * 100:.0f}%)", command=lambda: self.set_scale(1.0))
        op = tk.Menu(m, tearoff=0)
        self._av = tk.DoubleVar(value=self.alpha)
        for a in (0.4, 0.55, 0.7, 0.85, 1.0):
            op.add_radiobutton(label=f"{a * 100:.0f}%", value=a, variable=self._av, command=lambda a=a: self.set("alpha", a))
        m.add_cascade(label="Opacity", menu=op)
        m.add_command(label="Move to right edge", command=lambda: self.move_to("right"))
        m.add_command(label="Move to center", command=lambda: self.move_to("center"))
        m.add_separator()
        m.add_command(label="Open accounts folder", command=lambda: os.path.isdir(self.tokens) and os.startfile(self.tokens))
        m.add_command(label="Choose accounts folder…", command=self.choose_tokens)
        self._auto = tk.BooleanVar(value=autostart_get())
        m.add_checkbutton(label="Start with Windows", variable=self._auto, command=lambda: autostart_set(self._auto.get()))
        if FROZEN and not is_installed_copy():
            m.add_command(label="Install on this PC…", command=self.do_install)
        if FROZEN:
            m.add_command(label="Uninstall…", command=self.do_uninstall)
        m.add_separator()
        m.add_command(label="Exit", command=self.quit)
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    def open_manage(self):
        if self.manage_win:
            self.manage_win.top.deiconify()
            self.manage_win.top.lift()
        else:
            self.manage_win = ManageWindow(self)

    def choose_tokens(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(parent=self.root, title="Folder with account-01, account-02, …",
                                    initialdir=self.tokens if os.path.isdir(self.tokens) else os.path.expanduser("~"))
        if d:
            self.tokens = os.path.normpath(d)
            self.save()
            if self.checker:
                self.checker.check_now()

    def offer_install(self):
        from tkinter import messagebox
        self.cfg["asked_install"] = True
        save_json(CFG_FILE, self.cfg)
        if messagebox.askyesno(APP_NAME, "Install Kaggle Monitor on this PC?\n\nIt copies the app to your user "
                               "Programs folder and adds Desktop and Start menu shortcuts. No administrator rights "
                               "are needed.\n\nChoose No to just run it from here.", parent=self.root):
            self.do_install()

    def do_install(self):
        from tkinter import messagebox
        try:
            install_and_restart()
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Couldn't install: {e}", parent=self.root)
            return
        self.quit()

    def do_uninstall(self):
        from tkinter import messagebox
        if not messagebox.askyesno(APP_NAME, "Uninstall Kaggle Monitor?\n\nThis removes its shortcuts, the Start "
                                   "with Windows entry and its settings" + (" and the installed app folder."
                                   if is_installed_copy() else ".") + "\nYour accounts folder is not touched.",
                                   icon="warning", parent=self.root):
            return
        uninstall()
        self.no_save = True
        self.quit()

    # ---- test helper
    def snapshot(self, path):
        self.hover = "--hover" in sys.argv
        if "--hover-row" in sys.argv:  # test only: mouse on that account's row
            self.hover = True
            self.hover_row = int(sys.argv[sys.argv.index("--hover-row") + 1])
        if "--demo-untick" in sys.argv:  # test only, not saved: e.g. --demo-untick 3,5
            self.unticked = {int(v) for v in sys.argv[sys.argv.index("--demo-untick") + 1].split(",")}
        if "--demo-queue" in sys.argv:  # test only: account 1 running, account 2 queued (not saved)
            import copy
            self.accounts = copy.deepcopy(self.accounts)
            for n, st in ((1, "RUNNING"), (2, "QUEUED")):
                ks = (self.accounts.get(n) or {}).get("kernels") or []
                if ks:
                    ks[0]["status"] = st
            self.alerts = {}
        if "--demo-ok" in sys.argv:  # test only: how a finished / stopped account looks (not saved)
            self.alerts = {2: {"kind": "ok", "label": "✓ DONE", "title": "Example"}}
        if "--demo-fail" in sys.argv:
            self.alerts = {2: {"kind": "fail", "label": "✕ ERROR", "title": "Example"}}
        if "--account" in sys.argv and not self.popup_win:
            n = int(sys.argv[sys.argv.index("--account") + 1])
            self.popup_win = AccountPopup(self, n)
        if "--banner" in sys.argv and not self.banners:
            self.notify("ok", "✓ Finished: Example notebook", "Account 1 · example · complete", "https://www.kaggle.com/")
            self.root.after(600, lambda: self.snapshot(path))
            return
        if "--manage" in sys.argv and not self.manage_win:
            self.open_manage()
            self.root.after(800, lambda: self.snapshot(path))
            return
        self.draw()
        self.root.update()
        png_from_window(self.root, self.W, self.H, path)
        if self.manage_win:
            t = self.manage_win.top
            png_from_window(t, t.winfo_width(), t.winfo_height(), path.replace(".png", "_manage.png"))
        if self.popup_win:
            pw, ph = self.popup_win.size()
            png_from_window(self.popup_win.top, pw, ph, path.replace(".png", "_account.png"))
        if self.banners:
            b = self.banners[-1]
            png_from_window(b.top, b.W, b.H, path.replace(".png", "_banner.png"))
        print(f"window {self.W}x{self.H}; dpi scale {self.dpi:.2f}", flush=True)
        self.no_save = True
        self.quit()

    def quit(self):
        if self.checker:
            self.checker.stop()
        if getattr(self, "tray", None):
            self.tray.stop()
        if not self.no_save:
            self.save()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ------------------------------------------------------------------ entry
def log_error(text):
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        with open(os.path.join(CFG_DIR, "error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def _excepthook(kind, value, tb):
    import traceback
    log_error("".join(traceback.format_exception(kind, value, tb)))


def run_kaggle_cli(args):
    """The packaged .exe runs the bundled Kaggle CLI when started as `exe -m kaggle ...`."""
    for name, fd in (("stdout", 1), ("stderr", 2)):
        if getattr(sys, name) is None:
            try:
                setattr(sys, name, open(fd, "w", encoding="utf-8", closefd=False))
            except OSError:
                setattr(sys, name, open(os.devnull, "w"))
    import builtins
    builtins.exit = builtins.quit = sys.exit  # the CLI calls exit(); a frozen app has no site.py builtins
    sys.argv = ["kaggle", *args]
    from kaggle.cli import main as kaggle_main
    try:
        kaggle_main()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()


def selftest():
    for n in (1, 2):
        a = check_account(n, km.DEFAULT_TOKENS if not FROZEN else DEFAULT_TOKENS)
        print(n, a["name"], "error:", a["error"], "GPU left:", ((a["quota"].get("GPU") or {}).get("remaining")),
              "notebooks:", [k["status"] for k in a["kernels"]], flush=True)


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--kaggle-batch":
        kaggle_batch(sys.argv[2:])
        return
    if len(sys.argv) > 2 and sys.argv[1] == "-m" and sys.argv[2] == "kaggle":
        run_kaggle_cli(sys.argv[3:])
        return
    sys.excepthook = _excepthook
    threading.excepthook = lambda a: _excepthook(a.exc_type, a.exc_value, a.exc_traceback)
    tk.Tk.report_callback_exception = lambda self, k, v, tb: _excepthook(k, v, tb)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    if "--selftest" in sys.argv:
        selftest()
        return
    snap = sys.argv[sys.argv.index("--snap") + 1] if "--snap" in sys.argv else None
    if not snap:
        k32.CreateMutexW(None, False, "Local\\KaggleMonitorWidget")
        if ctypes.get_last_error() == 183:  # already running (maybe hidden next to the clock): show it
            hwnd = u32.FindWindowW(TRAY_CLASS, None)
            if hwnd:
                u32.PostMessageW(hwnd, WM_SHOW, 0, 0)
            return
    Widget(snap).run()


if __name__ == "__main__":
    main()
