"""Kaggle multi-account monitor (read-only).

Queries every account's weekly GPU/TPU quota and recent notebook runs through
the official Kaggle CLI, then writes a self-contained HTML dashboard and shows a
Windows notification when a notebook starts running and when it finishes.

Never starts, stops, or edits anything on Kaggle. Tokens are passed to the CLI
only through the KAGGLE_API_TOKEN environment variable and are redacted from
anything written to disk or printed.

Usage:
    python kaggle_monitor.py                 # one refresh, writes kaggle_monitor.html
    python kaggle_monitor.py --watch 10      # refresh every 10 minutes until Ctrl+C
    python kaggle_monitor.py --open          # open the page in the browser after refresh
    python kaggle_monitor.py --gap 60        # wait 60 s between two accounts (default 30)
    python kaggle_monitor.py --no-toast      # no Windows notifications on start / finish
    python kaggle_monitor.py --test-toast    # show a sample Windows notification
"""
import argparse
import csv
import html
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_TOKENS = HERE / "accounts"
DEFAULT_OUT = HERE / "kaggle_monitor.html"

# Optional display names, kept OUT of the code: put {"1": "name", "2": "name"} in accounts/names.json
# (git-ignored). Without that file every account shows as "account NN".
def _load_names():
    try:
        with open(DEFAULT_TOKENS / "names.json", encoding="utf-8") as f:
            return {int(k): str(v) for k, v in json.load(f).items()}
    except Exception:
        return {}


ACCOUNTS = _load_names()

RECENT = 5           # notebooks per account whose status is checked
ACTIVE = {"RUNNING", "QUEUED", "NEW_SCRIPT"}


def run_cli(token, args, timeout=90):
    with tempfile.TemporaryDirectory() as cfg:
        r = subprocess.run([sys.executable, "-m", "kaggle", *args], env=cli_env(token, cfg),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
    out = (r.stdout + "\n" + r.stderr).replace(token, "***")
    lines = [l for l in out.splitlines() if l.strip() and not l.startswith("Warning:")]
    if r.returncode != 0:
        raise RuntimeError(lines[-1][:200] if lines else f"exit {r.returncode}")
    return lines


def cli_env(token, cfg):
    env = {k: v for k, v in os.environ.items() if not k.startswith("KAGGLE_")}
    env.update(KAGGLE_API_TOKEN=token, KAGGLE_CONFIG_DIR=cfg, PYTHONIOENCODING="utf-8")
    return env


def fetch_live_log(token, ref, idle=5, cap=60):
    """Tail of a running notebook's log. The live stream replays the whole log
    and then waits for new lines, so stop once it has gone quiet for `idle` s."""
    tail = deque(maxlen=400)
    with tempfile.TemporaryDirectory() as cfg:
        p = subprocess.Popen([sys.executable, "-m", "kaggle", "kernels", "logs", "-f", ref],
                             env=cli_env(token, cfg), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace")
        q = queue.Queue()

        def pump():
            for line in p.stdout:
                q.put(line)
            q.put(None)
        threading.Thread(target=pump, daemon=True).start()
        start = time.time()
        while time.time() - start < cap:
            try:
                # Connecting can take a while; only count silence after the first line.
                line = q.get(timeout=idle if tail else 30)
            except queue.Empty:
                break
            if line is None:
                break
            tail.append(line.replace(token, "***").rstrip())
        p.kill()
        p.wait()
    return parse_log(tail)


TQDM = re.compile(r"\d+%\|.*?\|")


def parse_log(lines):
    """Picks the latest progress bar, the latest [RES] resource line, and recent messages."""
    progress, res, recent = "", None, []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("Warning:"):
            continue
        if line.startswith("[KSID]"):  # left by an older resource_logger.py
            continue
        if line.startswith("[RES]"):
            res = parse_res(line)
        elif TQDM.search(line):
            progress = TQDM.sub(lambda m: m.group(0).split("|")[0] + "|", line)
        else:
            recent.append(line)
    return {"progress": progress, "res": res, "recent": recent[-6:]}


def parse_res(line):
    """'[RES] cpu=45 ram=12.3/31.4 gpu0=78:10.2/15.0' -> dict (see resource_logger.py)."""
    out = {"gpus": []}
    for key, val in re.findall(r"(\w+)=(\S+)", line):
        try:
            if key == "cpu":
                out["cpu"] = float(val)
            elif key == "ram":
                out["ram"] = tuple(map(float, val.split("/")))
            elif key.startswith("gpu"):
                util, mem = val.split(":")
                out["gpus"].append((key, float(util), *map(float, mem.split("/"))))
        except ValueError:
            pass
    return out


def parse_csv(lines):
    return list(csv.DictReader(io.StringIO("\n".join(lines))))


def hours(s):
    try:
        return float(s.rstrip("h"))
    except (ValueError, AttributeError):
        return None


def parse_time(s):
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            pass
    return None


def read_token(token_dir, num):
    return (token_dir / f"account-{num:02d}" / "access_token").read_text("utf-8-sig").strip()


def query_account(num, token_dir):
    acc = {"num": num, "name": ACCOUNTS.get(num, f"account {num:02d}"), "quota": {}, "kernels": [], "error": None}
    try:
        token = read_token(token_dir, num)
    except OSError:
        acc["error"] = "token file not found"
        return acc
    try:
        for row in parse_csv(run_cli(token, ["quota", "-v"])):
            acc["quota"][row["resource"]] = {
                "used": hours(row.get("used")), "remaining": hours(row.get("remaining")),
                "total": hours(row.get("total")), "refresh": row.get("refreshAt", ""),
            }
        rows = parse_csv(run_cli(token, ["kernels", "list", "--mine", "--sort-by", "dateRun",
                                         "--page-size", str(RECENT), "-v"]))
        for row in rows:
            ref = row.get("ref", "")
            k = {"ref": ref, "title": row.get("title", ref), "last_run": parse_time(row.get("lastRunTime")),
                 "status": "?"}
            try:
                out = " ".join(run_cli(token, ["kernels", "status", ref]))
                k["status"] = out.split('"')[-2].split(".")[-1] if '"' in out else out[-40:]
            except Exception as e:  # keep the rest of the account visible
                k["status"] = "UNKNOWN"
                k["error"] = str(e)
            acc["kernels"].append(k)
        running = [k for k in acc["kernels"] if k["status"] == "RUNNING"]
        if running:
            with ThreadPoolExecutor(max_workers=len(running)) as pool:
                for k, live in zip(running, pool.map(lambda k: fetch_live_log(token, k["ref"]), running)):
                    k["live"] = live
        if rows and "/" in rows[0].get("ref", ""):
            acc["name"] = rows[0]["ref"].split("/")[0]
    except subprocess.TimeoutExpired:
        acc["error"] = "timed out"
    except Exception as e:
        acc["error"] = str(e)
    return acc


def fmt_age(dt, now):
    if not dt:
        return ""
    mins = int((now - dt).total_seconds() // 60)
    if mins < 60:
        return f"{mins}m"
    if mins < 48 * 60:
        return f"{mins // 60}h {mins % 60:02d}m"
    return f"{mins // 1440}d"


def bar(pct, label, text):
    pct = max(0.0, min(100.0, pct or 0))
    level = "hi" if pct >= 85 else ""
    return (f'<div class="meter"><span class="ml">{html.escape(label)}</span>'
            f'<div class="bar {level}"><i style="width:{pct:.1f}%"></i></div>'
            f'<span class="mv">{html.escape(text)}</span></div>')


def quota_meter(name, q):
    used, total, rem = q.get("used"), q.get("total"), q.get("remaining")
    if total is None:
        return bar(0, name, "—")
    return bar(100 * (used or 0) / total if total else 0, name,
               f"متبقٍ {rem:.1f}h من {total:.0f}h · مستخدم {used:.1f}h")


def render_live(k):
    e = html.escape
    live = k["live"]
    res = live.get("res")
    if res:
        meters = []
        if "cpu" in res:
            meters.append(bar(res["cpu"], "CPU", f'{res["cpu"]:.0f}%'))
        if "ram" in res:
            u, t = res["ram"]
            meters.append(bar(100 * u / t if t else 0, "RAM", f"{u:.1f}/{t:.0f} GB"))
        for name, util, mu, mt in res["gpus"]:
            label = name.upper().replace("GPU", "GPU ")
            meters.append(bar(util, label, f"{util:.0f}% · VRAM {mu:.1f}/{mt:.0f} GB"))
        usage = "".join(meters)
    else:
        usage = ('<div class="muted small">لا توجد بيانات استخدام لهذا الـnotebook. '
                 'أضف resource_logger.py إلى أول خلية فيه لتظهر نسب CPU وRAM وكل GPU.</div>')
    recent = "\n".join(live["recent"])
    return f'''<div class="live"><div class="lt">▶ {e(k["title"])}</div>{usage}
<div class="prog">{e(live["progress"])}</div>
{f'<pre>{e(recent)}</pre>' if recent else ''}</div>'''


def render(accounts, now, refresh_secs):
    e = html.escape
    total_rem = sum((a["quota"].get("GPU") or {}).get("remaining") or 0 for a in accounts)
    total_run = sum(1 for a in accounts for k in a["kernels"] if k["status"] in ACTIVE)
    refresh_at = next((a["quota"]["GPU"]["refresh"] for a in accounts if a["quota"].get("GPU")), "")
    refresh_utc = parse_time(refresh_at)
    refresh_at = refresh_utc.astimezone().strftime("%Y-%m-%d %H:%M") if refresh_utc else refresh_at
    cards = []
    # Accounts with running notebooks first, then the rest, each by number.
    busy = lambda a: sum(k["status"] in ACTIVE for k in a["kernels"])
    for a in sorted(accounts, key=lambda a: (busy(a) == 0, a["num"])):
        gpu = a["quota"].get("GPU") or {}
        tpu = a["quota"].get("TPU") or {}
        active = [k for k in a["kernels"] if k["status"] in ACTIVE]
        rows = []
        for k in a["kernels"]:
            st = k["status"]
            cls = {"RUNNING": "run", "QUEUED": "run", "NEW_SCRIPT": "run", "COMPLETE": "ok",
                   "ERROR": "err", "CANCEL_ACKNOWLEDGED": "muted", "CANCEL_REQUESTED": "muted"}.get(st, "muted")
            age = fmt_age(k["last_run"], now)
            when = (f"running {age}" if st in ACTIVE else f"started {age} ago") if age else ""
            rows.append(
                f'<tr><td><span class="pill {cls}">{e(st)}</span></td>'
                f'<td><a href="https://www.kaggle.com/code/{e(k["ref"])}" target="_blank">{e(k["title"])}</a></td>'
                f'<td class="num">{e(when)}</td></tr>')
        body = (f'<div class="err">{e(a["error"])}</div>' if a["error"] else "") + (
            f'<table>{"".join(rows)}</table>' if rows else '<div class="muted small">لا توجد notebooks</div>')
        live = "".join(render_live(k) for k in active if k.get("live"))
        running_list = "".join(f'<div class="rk">▶ {e(k["title"])}</div>' for k in active)
        cards.append(f'''
<details class="card{' busy' if active else ''}" data-acc="{a["num"]}">
 <summary>
  <header><span class="n">{a["num"]}</span><span class="user">{e(a["name"])}</span>
    <span class="badge {'run' if active else 'idle'}">{len(active)} running</span><span class="chev">▾</span></header>
  {quota_meter("GPU", gpu)}
  {quota_meter("TPU", tpu)}
  {running_list}
 </summary>
 <div class="more">{live}<h4>آخر notebooks</h4>{body}</div>
</details>''')
    meta = f'<meta http-equiv="refresh" content="{refresh_secs}">' if refresh_secs else ""
    return f'''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">{meta}
<title>Kaggle Monitor</title>
<link rel="manifest" href="manifest.json"><link rel="apple-touch-icon" href="icon-192.png">
<link rel="icon" href="icon-192.png"><meta name="theme-color" content="#20beff">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Kaggle Monitor">
<style>
:root{{--bg:#f6f7f9;--card:#fff;--text:#1d2330;--muted:#6b7280;--line:#e5e7eb;--accent:#2563eb;
--ok:#15803d;--okbg:#dcfce7;--run:#1d4ed8;--runbg:#dbeafe;--err:#b91c1c;--errbg:#fee2e2;--bar:#e5e7eb}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1218;--card:#181c24;--text:#e6e8ec;--muted:#9aa3b2;--line:#2a303b;
--accent:#60a5fa;--ok:#4ade80;--okbg:#14321f;--run:#93c5fd;--runbg:#172a4a;--err:#fca5a5;--errbg:#3b1717;--bar:#2a303b}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,"Segoe UI",Tahoma,sans-serif;padding:16px}}
h1{{font-size:20px;margin:0 0 4px}}.top{{display:flex;flex-wrap:wrap;gap:12px 28px;align-items:baseline;margin-bottom:16px}}
.stat b{{font-size:22px}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(340px,100%),1fr));gap:12px}}
@media (max-width:480px){{body{{padding:12px 12px calc(12px + env(safe-area-inset-bottom))}}.meter{{grid-template-columns:44px 1fr;}}.mv{{grid-column:2;white-space:normal}}}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}}
.card.busy{{border-color:var(--run)}}header{{display:flex;align-items:center;gap:8px;margin-bottom:8px}}
.n{{background:var(--text);color:var(--card);border-radius:6px;padding:0 7px;font-weight:700}}
.user{{font-weight:600;direction:ltr;filter:blur(6px);transition:filter .15s}}.user:hover{{filter:none}}
@media (hover:none){{.card[open] .user{{filter:none}}}}.badge{{margin-inline-start:auto;font-size:12px;padding:1px 8px;border-radius:99px}}
.badge.run{{background:var(--runbg);color:var(--run)}}.badge.idle{{background:var(--bar);color:var(--muted)}}
summary{{list-style:none;cursor:pointer}}summary::-webkit-details-marker{{display:none}}
.chev{{color:var(--muted);transition:transform .15s}}.card[open] .chev{{transform:rotate(180deg)}}
.card[open]{{grid-column:1/-1}}.more{{border-top:1px solid var(--line);margin-top:10px;padding-top:10px}}
h4{{margin:12px 0 0;font-size:13px;color:var(--muted)}}
.meter{{display:grid;grid-template-columns:62px 1fr auto;gap:8px;align-items:center;margin:3px 0}}
.ml{{font-weight:600;font-size:12px}}.mv{{font-size:12px;color:var(--muted);white-space:nowrap}}
.bar.hi i{{background:var(--err)}}.rk{{font-size:12px;color:var(--run);direction:ltr;text-align:left;margin-top:4px}}
.live{{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;margin-bottom:10px}}
.lt{{font-weight:600;direction:ltr;text-align:left;margin-bottom:6px}}
.prog{{direction:ltr;text-align:left;font:12px ui-monospace,Consolas,monospace;margin-top:6px;color:var(--run)}}
pre{{direction:ltr;text-align:left;font:11.5px/1.4 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word;margin:6px 0 0;color:var(--muted)}}
.big{{font-size:18px;font-weight:700}}.bar{{height:6px;background:var(--bar);border-radius:3px;margin:4px 0;overflow:hidden}}
.bar i{{display:block;height:100%;background:var(--accent)}}
.muted{{color:var(--muted)}}.small{{font-size:12px}}table{{width:100%;border-collapse:collapse;margin-top:8px;direction:ltr}}
td{{padding:3px 4px;border-top:1px solid var(--line);vertical-align:top}}td a{{color:var(--text);text-decoration:none}}td a:hover{{text-decoration:underline}}
.num{{text-align:right;white-space:nowrap;color:var(--muted);font-size:12px}}
.pill{{font-size:11px;padding:1px 6px;border-radius:4px;white-space:nowrap}}.pill.ok{{background:var(--okbg);color:var(--ok)}}
.pill.run{{background:var(--runbg);color:var(--run)}}.pill.err{{background:var(--errbg);color:var(--err)}}.pill.muted{{background:var(--bar);color:var(--muted)}}
.err{{background:var(--errbg);color:var(--err);padding:4px 8px;border-radius:6px;font-size:12px;direction:ltr}}</style></head><body>
<div class="top"><div><h1>مراقب حسابات Kaggle</h1>
<div class="muted small">آخر تحديث: {now.astimezone().strftime("%Y-%m-%d %H:%M")} · تجديد الحصة: {e(refresh_at)}</div></div>
<div class="stat"><b>{total_run}</b> <span class="muted">notebook قيد التشغيل</span></div>
<div class="stat"><b>{total_rem:.1f}h</b> <span class="muted">GPU متبقية في كل الحسابات</span></div></div>
<div class="grid">{"".join(cards)}</div>
<p class="muted small">للقراءة فقط. اضغط على أي حساب لعرض تفاصيله. حالة آخر {RECENT} notebooks لكل حساب حسب آخر تشغيل.</p>
<script>
// Keep opened accounts open across the automatic reloads.
try {{
  const open = JSON.parse(localStorage.getItem("km-open") || "[]");
  document.querySelectorAll("details.card").forEach(d => {{
    if (open.includes(d.dataset.acc)) d.open = true;
    d.addEventListener("toggle", () => {{
      const ids = [...document.querySelectorAll("details.card[open]")].map(x => x.dataset.acc);
      try {{ localStorage.setItem("km-open", JSON.stringify(ids)); }} catch (e) {{}}
    }});
  }});
}} catch (e) {{}}
if ("serviceWorker" in navigator && location.protocol !== "file:") navigator.serviceWorker.register("sw.js").catch(() => {{}});
</script>
</body></html>'''


def write_json(path, data):
    """Writes through a temp file so a reader never sees half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def write_status(path, accounts, now, refreshing):
    """Status for the Claude desktop app (kaggle_status.json). Never holds a token."""
    def iso(dt):
        return dt.isoformat() if dt else None
    write_json(path, {
        "updated": iso(now), "refreshing": refreshing, "interval_min": None,
        "accounts": [{**{k: v for k, v in a.items() if k != "kernels"},
                      "kernels": [{**k, "last_run": iso(k["last_run"])} for k in a["kernels"]]}
                     for a in accounts],
    })


def mark_refreshing(path, on):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {"updated": None, "accounts": []}
    data["refreshing"] = on
    data["refresh_started"] = datetime.now(timezone.utc).isoformat() if on else None
    write_json(path, data)


def refresh(token_dir, out, refresh_secs, gap=30):
    """Checks the accounts one after another, waiting `gap` seconds between two
    accounts, so the requests are spread out instead of all arriving at once."""
    now = datetime.now(timezone.utc)
    status = out.with_name("kaggle_status.json")
    mark_refreshing(status, True)
    accounts = []
    # Every account-NN folder with a token (the Kaggle Monitor app adds and removes these).
    nums = sorted(int(p.name[8:]) for p in Path(token_dir).glob("account-*")
                  if p.name[8:].isdigit() and (p / "access_token").is_file())
    for i, n in enumerate(nums):
        if i and gap > 0:
            time.sleep(gap)
        accounts.append(query_account(n, token_dir))
    out.write_text(render(accounts, now, refresh_secs), encoding="utf-8")
    write_status(status, accounts, now, False)
    for a in accounts:
        gpu = a["quota"].get("GPU") or {}
        run = sum(k["status"] in ACTIVE for k in a["kernels"])
        print(f"{a['num']:>2} {a['name']:<16} GPU left {gpu.get('remaining')!s:>6}h  running {run}"
              + (f"  ERROR: {a['error']}" if a["error"] else ""))
    print(f"wrote {out}")
    return accounts


NTFY_TOPIC_FILE = HERE / "notify_topic.txt"


TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:KM_TOAST_XML)))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def windows_toast(title, message, url=""):
    """Shows a Windows notification; clicking it opens `url`. Does nothing off Windows."""
    if os.name != "nt":
        return
    import base64
    from xml.sax.saxutils import quoteattr, escape
    launch = f' activationType="protocol" launch={quoteattr(url)}' if url else ""
    xml = (f'<toast duration="long"{launch}><visual><binding template="ToastGeneric">'
           f'<text>{escape(title)}</text><text>{escape(message)}</text></binding></visual></toast>')
    env = dict(os.environ, KM_TOAST_XML=base64.b64encode(xml.encode("utf-8")).decode())
    try:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST_PS],
                         env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        print(f"toast failed: {e}")


def notify_changes(accounts, state_path, toast=True):
    """Windows notification when a notebook starts running and when it finishes,
    plus a phone alert (via the ntfy app, if notify_topic.txt exists) when it finishes.
    Only the account number, notebook title and status are sent."""
    import json
    import urllib.request
    try:
        before = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = None
    # Keep the last known status of notebooks whose account could not be read this time,
    # so a temporary error does not later look like a fresh start.
    now = dict(before or {})
    now.update({k["ref"]: k["status"] for a in accounts for k in a["kernels"] if k["status"] != "UNKNOWN"})
    state_path.write_text(json.dumps(now), encoding="utf-8")
    if before is None:
        return
    try:
        topic = NTFY_TOPIC_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        topic = ""
    for a in accounts:
        for k in a["kernels"]:
            old, new = before.get(k["ref"]), k["status"]
            url = f"https://www.kaggle.com/code/{k['ref']}"
            if toast and new in ACTIVE and old not in ACTIVE:
                windows_toast(f"▶ بدأ التنفيذ: {k['title']}", f"الحساب {a['num']} ({a['name']}): {new}", url)
                print(f"toast: {k['ref']} started ({new})")
            if old in ACTIVE and new not in ACTIVE and new != "UNKNOWN":
                ok = new == "COMPLETE"
                if toast:
                    windows_toast(f"{'✅ اكتمل' if ok else '❌ توقف'}: {k['title']}",
                                  f"الحساب {a['num']} ({a['name']}): {new}", url)
                    print(f"toast: {k['ref']} -> {new}")
                if not topic:
                    continue
                ok = new == "COMPLETE"
                msg = {"topic": topic, "title": f"{'✅' if ok else '❌'} {k['title']}",
                       "message": f"الحساب {a['num']} ({a['name']}): {new}",
                       "priority": 3 if ok else 4, "click": f"https://www.kaggle.com/code/{k['ref']}"}
                try:
                    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(msg).encode(),
                                                 headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=15).close()
                    print(f"notified: {k['ref']} -> {new}")
                except Exception as e:
                    print(f"notify failed: {e}")


def show_loading(out):
    """Lets the browser open at once: shows the previous page (or a placeholder)
    with a banner, reloading every 10s until the fresh page replaces it."""
    banner = ('<meta http-equiv="refresh" content="10"><div style="background:#2563eb;color:#fff;'
              'padding:8px 12px;border-radius:8px;margin-bottom:12px;font:14px system-ui">'
              'جارٍ تحديث البيانات من Kaggle، حساب بعد حساب (بضع دقائق)…</div>')
    try:
        old = out.read_text(encoding="utf-8")
        old = re.sub(r'<meta http-equiv="refresh"[^>]*>', "", old)
        old = old.replace(banner[banner.index("<div"):], "")  # don't stack banners on repeated starts
        page = old.replace("<body>", "<body>" + banner, 1)
    except OSError:
        page = f'<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>Kaggle Monitor</title></head><body>{banner}</body></html>'
    out.write_text(page, encoding="utf-8")


# Only these files are ever served; the token folder is never reachable.
SERVED = {"manifest.json": "application/manifest+json", "sw.js": "text/javascript",
          "icon-192.png": "image/png", "icon-512.png": "image/png"}


def serve(page, port):
    """Serves the dashboard on 127.0.0.1 only; `tailscale serve` exposes it to your phone over HTTPS."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.split("?")[0].lstrip("/")
            if name in ("", "index.html", page.name):
                path, ctype = page, "text/html; charset=utf-8"
            elif name in SERVED:
                path, ctype = HERE / name, SERVED[name]
            else:
                self.send_error(404)
                return
            try:
                data = path.read_bytes()
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"serving on http://127.0.0.1:{port}/")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tokens", type=Path, default=DEFAULT_TOKENS, help="folder holding account-NN/access_token")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--watch", type=float, metavar="MIN", help="refresh every MIN minutes")
    p.add_argument("--open", action="store_true", help="open the page after the first refresh")
    p.add_argument("--serve", type=int, metavar="PORT", help="also serve the page on 127.0.0.1:PORT")
    p.add_argument("--gap", type=float, default=30, metavar="SEC",
                   help="seconds to wait between two accounts (default 30)")
    p.add_argument("--no-toast", action="store_true", help="no Windows notifications")
    p.add_argument("--test-toast", action="store_true", help="show a sample Windows notification and exit")
    a = p.parse_args()
    if a.test_toast:
        windows_toast("Kaggle Monitor", "تجربة الإشعارات تعمل ✅", "https://www.kaggle.com/")
        return
    refresh_secs = int(a.watch * 60) if a.watch else 0
    if a.serve:
        serve(a.out, a.serve)
    if a.open:
        show_loading(a.out)
        webbrowser.open(f"http://127.0.0.1:{a.serve}/" if a.serve else a.out.as_uri())
    while True:
        accounts = refresh(a.tokens, a.out, refresh_secs, a.gap)
        notify_changes(accounts, a.out.with_name("last_status.json"), toast=not a.no_toast)
        if not a.watch:
            break
        time.sleep(a.watch * 60)


if __name__ == "__main__":
    main()
