#!/usr/bin/env python3
"""
weekly_helper.py - a local web page that walks through the README's weekly process.

Usage:
    python weekly_helper.py            # opens http://127.0.0.1:8765 in your browser
    python weekly_helper.py --port 9000 --no-browser

Each step from the README gets a card with buttons:
  1. Google Sheet  - pulls each team's GW numbers from the FPL API as paste-ready
                     Weekly Log / Transfer Log rows, and checks the sheet has them.
  2. Fetch picks   - runs script/entries/fpl_entry_team.py for the chosen GW.
  3. Rebuild       - runs build_dashboard_data.py and build_gw_pitch_data.py.
  4. Blog post     - creates posts/<name>.html from the template (pre-filled)
                     and adds a card to index.html.
  5. Git           - shows status, then commits and pushes.

Only listens on 127.0.0.1 and needs no extra packages (step 1's sheet check and
step 3's dashboard build need openpyxl, same as build_dashboard_data.py).
Stop it with Ctrl+C.
"""

import argparse
import glob
import html
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPT_DIR = os.path.join(ROOT, "script")
ENTRIES_DIR = os.path.join(SCRIPT_DIR, "entries", "entries")
DASHBOARD_PATH = os.path.join(ROOT, "fpl_tracker_dashboard.html")
INDEX_PATH = os.path.join(ROOT, "index.html")
POSTS_DIR = os.path.join(ROOT, "posts")
TEMPLATE_PATH = os.path.join(POSTS_DIR, "post-template.html")

ENTRY_TEAM = {3569788: "Claude", 5416382: "ChatGPT", 5421890: "Copilot"}
SHEET_URL = "https://docs.google.com/spreadsheets/d/1w7Ih8neSVFHlLcScYvsrcwzzf4T1iCcGHmbTeYkAGEo/edit"
FPL = "https://fantasy.premierleague.com/api"
CHIPS = {"wildcard": "Wildcard", "freehit": "Free Hit", "bboost": "Bench Boost",
         "3xc": "Triple Captain", "manager": "Assistant Manager"}

TOKEN = secrets.token_urlsafe(24)


# ---------------------------------------------------------------- helpers

def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def find_git():
    found = shutil.which("git")
    if found:
        return found
    # GitHub Desktop bundles its own git; prefer the newest app version.
    desktop = glob.glob(os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "GitHubDesktop", "app-*", "resources", "app", "git", "cmd", "git.exe"))
    desktop.sort(key=lambda p: [int(x) for x in re.findall(r"app-([\d.]+)", p)[0].split(".") if x.isdigit()],
                 reverse=True)
    for c in desktop + [r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"]:
        if os.path.isfile(c):
            return c
    return None


def read(path):
    # newline="" keeps the file's own line endings, so edits don't rewrite every line in git
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def embedded_json(page, start, end):
    m = re.search(re.escape(start) + r"(.*?)" + re.escape(end), page, re.DOTALL)
    if not m:
        return None
    body = m.group(1)
    a, b = body.find("{"), body.rfind("}")
    if a < 0 or b < 0:
        return None
    try:
        return json.loads(body[a:b + 1])
    except ValueError:
        return None


# ---------------------------------------------------------------- data for the page

def get_status(gw):
    """Which of this GW's steps already look done, judged from files on disk."""
    out = {"gw": gw, "git": bool(find_git()),
           "openpyxl": importlib.util.find_spec("openpyxl") is not None}

    out["csv"] = {team: os.path.isfile(os.path.join(ENTRIES_DIR, str(eid), f"GW{gw}.csv"))
                  for eid, team in ENTRY_TEAM.items()}

    dash = read(DASHBOARD_PATH) if os.path.isfile(DASHBOARD_PATH) else ""
    gen = re.search(r'const GENERATED_AT = "([^"]*)"', dash)
    out["generated_at"] = gen.group(1) if gen else None
    data = embedded_json(dash, "/* DATA_START */", "/* DATA_END */") or {}
    out["dash_weekly"] = {team: any(r.get("gw") == gw for r in rows)
                          for team, rows in (data.get("weekly") or {}).items()}
    picks = embedded_json(dash, "/* GW_PICKS_START */", "/* GW_PICKS_END */") or {}
    out["dash_picks"] = {team: str(gw) in weeks for team, weeks in picks.items()}

    post_name = f"gameweek-{gw}.html"
    out["post_name"] = post_name
    out["post_exists"] = os.path.isfile(os.path.join(POSTS_DIR, post_name))
    index = read(INDEX_PATH) if os.path.isfile(INDEX_PATH) else ""
    out["card_exists"] = f'href="posts/{post_name}"' in index
    out["broken_cards"] = re.findall(r'href="(posts/[^"]*-\.html)"', index)
    return out


def get_events():
    boot = fetch_json(f"{FPL}/bootstrap-static/")
    events = boot["events"]
    current = next((e["id"] for e in events if e.get("is_current")), None)
    if current is None:
        current = next((e["id"] for e in events if e.get("is_next")), 1)
    return boot, current


def get_summary(gw):
    boot, current = get_events()
    names = {p["id"]: p["web_name"] for p in boot["elements"]}
    event = next((e for e in boot["events"] if e["id"] == gw), {})
    teams = []
    for eid, team in ENTRY_TEAM.items():
        row = {"team": team, "entry": eid}
        try:
            picks = fetch_json(f"{FPL}/entry/{eid}/event/{gw}/picks/")
        except Exception as e:  # noqa: BLE001
            row["error"] = f"No picks for GW{gw} ({e})"
            teams.append(row)
            continue
        h = picks["entry_history"]
        cap = next((p for p in picks["picks"] if p["is_captain"]), None)
        vice = next((p for p in picks["picks"] if p["is_vice_captain"]), None)
        row.update({
            "points": h["points"],
            "bench": h["points_on_bench"],
            "transfers": h["event_transfers"],
            "cost": h["event_transfers_cost"],
            "chip": CHIPS.get(picks.get("active_chip") or "", picks.get("active_chip") or ""),
            "captain": names.get(cap["element"], "") if cap else "",
            "vice": names.get(vice["element"], "") if vice else "",
            "rank": h["overall_rank"],
            "value": h["value"] / 10,
            "bank": h["bank"] / 10,
            "net": h["points"] - h["event_transfers_cost"],
            "total": h["total_points"],
        })
        moves = []
        try:
            for t in (x for x in fetch_json(f"{FPL}/entry/{eid}/transfers/") if x["event"] == gw):
                moves.append({
                    "date": t["time"][:10],
                    "out": names.get(t["element_out"], str(t["element_out"])),
                    "in": names.get(t["element_in"], str(t["element_in"])),
                    "priceOut": t["element_out_cost"] / 10,
                    "priceIn": t["element_in_cost"] / 10,
                })
        except Exception as e:  # noqa: BLE001
            row["moves_error"] = str(e)
        moves.sort(key=lambda m: m["date"])
        for i, m in enumerate(moves):  # hit cost goes on the first move of the week
            m["cost"] = h["event_transfers_cost"] if i == 0 else 0
        row["moves"] = moves
        teams.append(row)
    return {"gw": gw, "current": current, "finished": bool(event.get("finished")),
            "data_checked": bool(event.get("data_checked")), "teams": teams}


def check_sheet(gw):
    """Download the Google Sheet (same as build_dashboard_data.py) and see what's logged for this GW."""
    sys.path.insert(0, SCRIPT_DIR)
    sys.dont_write_bytecode = True  # don't leave a __pycache__ in script/
    try:
        import build_dashboard_data as bdd  # noqa: PLC0415
    finally:
        sys.path.pop(0)
    data = bdd.build_data(bdd.fetch_workbook())
    out = {}
    for team in data["teams"]:
        rows = [r for r in data["weekly"][team] if r["gw"] == gw]
        out[team] = {"weekly": rows[0] if rows else None,
                     "moves": [m for m in data["moves"][team] if m["gw"] == gw],
                     "captain": [f'{p["player"]} ({p["captain"]})' for p in data["squads"][team] if p["captain"]]}
    return out


# ---------------------------------------------------------------- blog post

def create_post(f):
    gw = str(f["gw"]).strip()
    name = re.sub(r"\.html$", "", f["filename"].strip(), flags=re.I)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("File name can only use letters, numbers, dashes and underscores.")
    filename = name + ".html"
    dest = os.path.join(POSTS_DIR, filename)
    if os.path.exists(dest) and not f.get("overwrite"):
        raise ValueError(f"posts/{filename} already exists. Tick 'overwrite' to replace it.")

    e = html.escape
    page = read(TEMPLATE_PATH)
    page = page.replace("<title>Gameweek X", f"<title>Gameweek {e(gw)}")
    page = page.replace("Gameweek X", f"Gameweek {e(gw)}").replace("GW X", f"GW {e(gw)}")
    page = page.replace("Month DD, YYYY", e(f["date"]))
    page = page.replace("headline goes here", e(f["headline"]))
    page = page.replace('<div class="value">Team name</div>', f'<div class="value">{e(f.get("pill1", ""))}</div>', 1)
    page = page.replace('<div class="value">00</div>', f'<div class="value">{e(f.get("pill2", ""))}</div>', 1)
    page = page.replace('<div class="value">Team name</div>', f'<div class="value">{e(f.get("pill3", ""))}</div>', 1)
    write(dest, page)
    msgs = [f"Created posts/{filename}"]

    if f.get("add_card"):
        index = read(INDEX_PATH)
        href = f'href="posts/{filename}"'
        if href in index:
            msgs.append("index.html already has a card for this post, left it alone.")
        else:
            card = (
                f"    <!-- Gameweek {e(gw)} Post -->\n"
                f'    <a class="post-card" {href}>\n'
                f'      <div class="post-meta">\n'
                f"        <span>Gameweek {e(gw)}</span>\n"
                f'        <span class="dot">&bull;</span>\n'
                f'        <span class="date">{e(f.get("tagline", ""))}</span>\n'
                f"      </div>\n"
                f'      <h2 class="post-title">{e(f.get("card_title", ""))}</h2>\n'
                f'      <p class="post-excerpt">{e(f.get("excerpt", ""))}</p>\n'
                f"    </a>\n"
            )
            if "\r\n" in index:
                card = card.replace("\n", "\r\n")
            # Newest at the top: right after the "POST ENTRY" comment banner, else after the list's opening tag.
            at = index.find("POST ENTRY")
            banner = index.find("<!-- ====", at) if at >= 0 else -1
            if banner >= 0:
                pos = index.find("\n", banner) + 1
            else:
                m = re.search(r'<div class="post-list" id="postList">\s*\n', index)
                if not m:
                    raise ValueError("Couldn't find the post list in index.html; post was created but no card added.")
                pos = m.end()
            write(INDEX_PATH, index[:pos] + card + index[pos:])
            msgs.append("Added a card to the top of index.html's post list.")
    return msgs


# ---------------------------------------------------------------- commands

def command_for(step, body):
    py = [sys.executable, "-u"]
    if step == "fetch":
        ids = ",".join(str(i) for i in ENTRY_TEAM)
        args = ["--all"] if body.get("all") else ["--gw", str(int(body["gw"]))]
        return py + [os.path.join("script", "entries", "fpl_entry_team.py"), "--entry", ids, *args,
                     "--entries-dir", os.path.join("script", "entries", "entries")]
    if step == "build_data":
        return py + [os.path.join("script", "build_dashboard_data.py")]
    if step == "build_picks":
        return py + [os.path.join("script", "build_gw_pitch_data.py")]
    git = find_git()
    if step.startswith("git") and not git:
        raise ValueError("Couldn't find git. Install Git for Windows or GitHub Desktop.")
    if step == "git_status":
        return [git, "status", "--short", "--branch"]
    if step == "git_commit":
        msg = (body.get("message") or "").strip()
        if not msg:
            raise ValueError("Commit message is empty.")
        return [[git, "add", "-A"], [git, "commit", "-m", msg], [git, "push"]]
    raise ValueError(f"Unknown step: {step}")


# ---------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    server_version = "WeeklyHelper"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _authed(self):
        return self._host_ok() and self.headers.get("X-Helper-Token") == TOKEN

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "Forbidden", "text/plain")
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)

        if url.path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN).replace("__SHEET_URL__", SHEET_URL),
                              "text/html; charset=utf-8")

        if url.path.startswith("/site/"):  # read-only preview of the repo's pages
            rel = urllib.parse.unquote(url.path[len("/site/"):])
            full = os.path.realpath(os.path.join(ROOT, rel))
            if not full.startswith(ROOT + os.sep) or not os.path.isfile(full) or "/." in "/" + rel:
                return self._send(404, "Not found", "text/plain")
            ext = os.path.splitext(full)[1].lower()
            ctype = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript",
                     ".json": "application/json", ".png": "image/png", ".jpg": "image/jpeg",
                     ".svg": "image/svg+xml", ".csv": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")
            with open(full, "rb") as fh:
                return self._send(200, fh.read(), ctype)

        if not self._authed():
            return self._send(403, "Forbidden", "text/plain")
        try:
            if url.path == "/api/current":
                _, current = get_events()
                return self._json({"current": current})
            gw = int(q.get("gw", ["0"])[0])
            if url.path == "/api/status":
                return self._json(get_status(gw))
            if url.path == "/api/summary":
                return self._json(get_summary(gw))
            if url.path == "/api/sheet":
                return self._json(check_sheet(gw))
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 500)
        return self._send(404, "Not found", "text/plain")

    def do_POST(self):
        if not self._authed():
            return self._send(403, "Forbidden", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"error": "Bad JSON"}, 400)

        if self.path == "/api/post":
            try:
                return self._json({"messages": create_post(body)})
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/run":
            try:
                cmd = command_for(body.get("step", ""), body)
            except Exception as e:  # noqa: BLE001
                return self._send(400, str(e), "text/plain; charset=utf-8")
            return self._stream(cmd if isinstance(cmd[0], list) else [cmd])

        return self._send(404, "Not found", "text/plain")

    def _stream(self, cmds):
        """Run commands one after another, streaming their output to the page."""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        code = 0
        for cmd in cmds:
            shown = " ".join(os.path.basename(c) if i == 0 else (f'"{c}"' if " " in c else c)
                             for i, c in enumerate(cmd))
            self._out(f"$ {shown}\n")
            try:
                proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8", errors="replace", bufsize=1)
                for line in proc.stdout:
                    self._out(line)
                code = proc.wait()
            except Exception as e:  # noqa: BLE001
                self._out(f"{e}\n")
                code = 1
            if code != 0:
                break
        self._out(f"\n[exit {code}]\n")

    def _out(self, text):
        try:
            self.wfile.write(text.encode("utf-8"))
            self.wfile.flush()
        except OSError:
            pass


# ---------------------------------------------------------------- page

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Weekly Helper</title>
<link href="https://fonts.googleapis.com/css2?family=Rajdhani:wght@500;600;700&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root{
    --bg:#37003c; --bg2:#4d0a56; --bg3:#5e1268; --green:#00ff85; --cyan:#04f5ff;
    --ink:#f4eef7; --dim:#c6b3cf; --faint:#8d7797; --line:rgba(255,255,255,0.12);
    --card:rgba(255,255,255,0.04); --danger:#ff5c72; --gold:#e8c15a;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);font:14.5px/1.55 Inter,system-ui,sans-serif;padding:24px 16px 80px;
    background-image:radial-gradient(circle at 15% 0%,var(--bg3) 0%,transparent 55%),radial-gradient(circle at 100% 30%,var(--bg2) 0%,transparent 45%);
    background-attachment:fixed}
  .wrap{max-width:900px;margin:0 auto}
  h1,h2,.label,button,.chip{font-family:Rajdhani,sans-serif}
  header{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between;
    padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:20px}
  h1{margin:0;font-size:26px;text-transform:uppercase;letter-spacing:.5px}
  h1 span{color:var(--green)}
  .gwpick{display:flex;align-items:center;gap:8px}
  .gwpick input{width:70px;font-size:18px;font-weight:700;text-align:center}
  .links{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:20px}
  a{color:var(--green)}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 18px 16px;margin-bottom:16px}
  .card.done{border-color:rgba(0,255,133,.45)}
  .card-head{display:flex;align-items:center;gap:12px;margin-bottom:6px}
  .num{flex:none;width:30px;height:30px;border-radius:50%;display:grid;place-items:center;font:700 16px Rajdhani,sans-serif;
    background:rgba(255,255,255,.08);color:var(--dim)}
  .card.done .num{background:var(--green);color:var(--bg)}
  h2{margin:0;font-size:19px;text-transform:uppercase;letter-spacing:.3px;flex:1}
  .tick{display:flex;align-items:center;gap:6px;color:var(--faint);font-size:12.5px;cursor:pointer;user-select:none}
  .tick input{accent-color:var(--green);width:16px;height:16px}
  p.help{color:var(--dim);margin:4px 0 12px}
  .row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0}
  button,.btn{font-weight:700;font-size:13.5px;letter-spacing:.4px;text-transform:uppercase;border-radius:8px;padding:8px 14px;
    border:1px solid var(--line);background:transparent;color:var(--ink);cursor:pointer;text-decoration:none;display:inline-block}
  button:hover,.btn:hover{border-color:rgba(255,255,255,.35)}
  button.primary,.btn.primary{background:var(--green);color:var(--bg);border-color:var(--green)}
  button:disabled{opacity:.5;cursor:wait}
  input[type=text],input[type=number],textarea{background:rgba(0,0,0,.25);border:1px solid var(--line);color:var(--ink);
    border-radius:8px;padding:8px 10px;font:inherit;width:100%}
  input:focus,textarea:focus{outline:2px solid var(--cyan);outline-offset:-1px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px 14px}
  .grid label{display:block;font-size:12px;color:var(--faint);font-family:Rajdhani,sans-serif;font-weight:600;
    text-transform:uppercase;letter-spacing:.4px}
  .chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
  .chip{font-size:12.5px;font-weight:600;letter-spacing:.3px;padding:3px 9px;border-radius:999px;border:1px solid var(--line);color:var(--faint)}
  .chip.ok{color:var(--green);border-color:rgba(0,255,133,.4)}
  .chip.no{color:var(--gold);border-color:rgba(232,193,90,.4)}
  .chip.bad{color:var(--danger);border-color:rgba(255,92,114,.45)}
  pre.out{background:rgba(0,0,0,.35);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:10px 0 0;
    max-height:300px;overflow:auto;font:12.5px/1.45 Consolas,ui-monospace,monospace;white-space:pre-wrap;color:var(--dim)}
  pre.out:empty{display:none}
  pre.out.ok{border-color:rgba(0,255,133,.45)} pre.out.err{border-color:rgba(255,92,114,.6)}
  .tablewrap{overflow-x:auto;margin:8px 0}
  table{border-collapse:collapse;font-size:13px;white-space:nowrap}
  th,td{padding:5px 9px;border-bottom:1px solid var(--line);text-align:left}
  th{font-family:Rajdhani,sans-serif;text-transform:uppercase;font-size:11.5px;color:var(--faint);letter-spacing:.4px}
  td.n{text-align:right;font-variant-numeric:tabular-nums}
  .warn{color:var(--gold);font-size:13px;margin:6px 0}
  .err{color:var(--danger)}
  .muted{color:var(--faint);font-size:12.5px}
  .toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--green);color:var(--bg);
    font:700 14px Rajdhani,sans-serif;padding:8px 16px;border-radius:8px;opacity:0;transition:opacity .2s;pointer-events:none}
  .toast.show{opacity:1}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Weekly <span>Helper</span></h1>
    <div class="gwpick">
      <span class="label" style="color:var(--faint);font-weight:600;text-transform:uppercase">Gameweek</span>
      <input type="number" id="gw" min="1" max="38">
      <button id="refresh">Refresh</button>
    </div>
  </header>

  <div class="links">
    <a class="btn" href="__SHEET_URL__" target="_blank" rel="noopener">Open Google Sheet</a>
    <a class="btn" href="/site/fpl_tracker_dashboard.html" target="_blank">Preview dashboard</a>
    <a class="btn" href="/site/index.html" target="_blank">Preview blog</a>
  </div>
  <div id="globalWarn"></div>

  <!-- 1 -->
  <section class="card" data-step="1">
    <div class="card-head"><div class="num">1</div><h2>Update the Google Sheet</h2>
      <label class="tick"><input type="checkbox"> Done</label></div>
    <p class="help">Pull this week's numbers from the FPL API, then copy the rows and paste them into the sheet
      (click the first empty cell in column A). Squad tabs and transfer reasons still need a human.</p>
    <div class="row">
      <button class="primary" id="loadSummary">Load from FPL</button>
      <button id="checkSheet">Check the sheet</button>
    </div>
    <div id="summary"></div>
    <div id="sheetResult"></div>
  </section>

  <!-- 2 -->
  <section class="card" data-step="2">
    <div class="card-head"><div class="num">2</div><h2>Fetch real picks</h2>
      <label class="tick"><input type="checkbox"> Done</label></div>
    <p class="help">Saves each team's picks as <code>GW<span class="gwn"></span>.csv</code> under
      <code>script/entries/entries/</code>.</p>
    <div class="chips" id="csvChips"></div>
    <div class="row">
      <button class="primary" data-run="fetch">Fetch GW<span class="gwn"></span> picks</button>
      <button data-run="fetch" data-all="1">Backfill every GW</button>
    </div>
    <pre class="out"></pre>
  </section>

  <!-- 3 -->
  <section class="card" data-step="3">
    <div class="card-head"><div class="num">3</div><h2>Rebuild the dashboard</h2>
      <label class="tick"><input type="checkbox"> Done</label></div>
    <p class="help">Rewrites the data blocks inside <code>fpl_tracker_dashboard.html</code>. Safe to run again.</p>
    <div class="chips" id="dashChips"></div>
    <div class="row">
      <button class="primary" data-run="build_data,build_picks">Run both</button>
      <button data-run="build_data">Sheet data only</button>
      <button data-run="build_picks">Pitch view only</button>
    </div>
    <pre class="out"></pre>
  </section>

  <!-- 4 -->
  <section class="card" data-step="4">
    <div class="card-head"><div class="num">4</div><h2>Blog post <span class="muted" style="text-transform:none">(optional)</span></h2>
      <label class="tick"><input type="checkbox"> Done</label></div>
    <p class="help">Creates the post from the template with the gameweek, date, headline and stats filled in,
      and adds its card to the top of the homepage. You then write the body in VS Code.</p>
    <div class="chips" id="postChips"></div>
    <div class="grid">
      <div><label>File name</label><input type="text" id="p_filename"></div>
      <div><label>Date</label><input type="text" id="p_date"></div>
      <div style="grid-column:1/-1"><label>Headline (after "Gameweek N:")</label><input type="text" id="p_headline"></div>
      <div><label>Stat: top scorer</label><input type="text" id="p_pill1"></div>
      <div><label>Stat: GW points</label><input type="text" id="p_pill2"></div>
      <div><label>Stat: overall lead</label><input type="text" id="p_pill3"></div>
      <div><label>Card tagline</label><input type="text" id="p_tagline"></div>
      <div><label>Card title</label><input type="text" id="p_card_title"></div>
      <div style="grid-column:1/-1"><label>Card excerpt</label><input type="text" id="p_excerpt"></div>
    </div>
    <div class="row">
      <label class="tick"><input type="checkbox" id="p_add_card" checked> Add card to index.html</label>
      <label class="tick"><input type="checkbox" id="p_overwrite"> Overwrite if it exists</label>
    </div>
    <div class="row">
      <button class="primary" id="createPost">Create post</button>
      <a class="btn" id="previewPost" target="_blank">Preview post</a>
    </div>
    <pre class="out" id="postOut"></pre>
  </section>

  <!-- 5 -->
  <section class="card" data-step="5">
    <div class="card-head"><div class="num">5</div><h2>Commit and push</h2>
      <label class="tick"><input type="checkbox"> Done</label></div>
    <p class="help">Check what changed first. Pushing publishes to GitHub Pages straight away.</p>
    <div class="row"><button data-run="git_status">Show changes</button></div>
    <div class="row"><input type="text" id="commitMsg" style="flex:1;min-width:200px">
      <button class="primary" id="commitBtn">Commit &amp; push</button></div>
    <pre class="out"></pre>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
const TOKEN = "__TOKEN__";
const H = {"X-Helper-Token": TOKEN};
const $ = s => document.querySelector(s);
const gwEl = $("#gw");
let summary = null;

function gw(){ return parseInt(gwEl.value, 10) || 1; }
function esc(s){ return String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function toast(msg){ const t=$("#toast"); t.textContent=msg; t.classList.add("show"); setTimeout(()=>t.classList.remove("show"),1600); }
function store(k,v){ try{ v===undefined ? localStorage.removeItem(k) : localStorage.setItem(k,JSON.stringify(v)); }catch(e){} }
function load(k){ try{ return JSON.parse(localStorage.getItem(k)); }catch(e){ return null; } }

async function api(path){
  const r = await fetch(path, {headers:H});
  const j = await r.json();
  if (!r.ok || j.error) throw new Error(j.error || r.statusText);
  return j;
}
function chip(text, state){ return `<span class="chip ${state}">${esc(text)}</span>`; }

// ---------- done checkboxes, remembered per gameweek
function bindTicks(){
  document.querySelectorAll("section.card").forEach(card => {
    const box = card.querySelector(".card-head input");
    const key = () => `wh-done-${gw()}-${card.dataset.step}`;
    box.onchange = () => { store(key(), box.checked || undefined); card.classList.toggle("done", box.checked); };
    card._sync = () => { box.checked = !!load(key()); card.classList.toggle("done", box.checked); };
  });
}
function syncTicks(){ document.querySelectorAll("section.card").forEach(c => c._sync()); }

// ---------- status chips
async function refreshStatus(){
  document.querySelectorAll(".gwn").forEach(e => e.textContent = gw());
  $("#commitMsg").value = `Gameweek ${gw()} update`;
  syncTicks();
  let s;
  try { s = await api(`/api/status?gw=${gw()}`); } catch(e){ $("#globalWarn").innerHTML = `<p class="warn">${esc(e.message)}</p>`; return; }
  const warns = [];
  if (!s.git) warns.push("Couldn't find git, so step 5 won't work. Install Git for Windows or GitHub Desktop.");
  if (!s.openpyxl) warns.push("openpyxl isn't installed. Run <code>pip install openpyxl</code> for the sheet check and dashboard build.");
  if (s.broken_cards.length) warns.push(`index.html has a card linking to <code>${esc(s.broken_cards.join(", "))}</code>, which looks like a missing gameweek number.`);
  $("#globalWarn").innerHTML = warns.map(w => `<p class="warn">${w}</p>`).join("");

  $("#csvChips").innerHTML = Object.entries(s.csv).map(([t,ok]) => chip(`${t}: ${ok?"GW"+gw()+" saved":"missing"}`, ok?"ok":"no")).join("");
  const dw = Object.entries(s.dash_weekly), dp = Object.entries(s.dash_picks);
  $("#dashChips").innerHTML =
    (dw.length ? dw.map(([t,ok]) => chip(`${t} log: ${ok?"has GW"+gw():"no GW"+gw()}`, ok?"ok":"no")).join("") : chip("No sheet data in dashboard","no")) +
    (dp.length ? dp.map(([t,ok]) => chip(`${t} pitch: ${ok?"has GW"+gw():"no GW"+gw()}`, ok?"ok":"no")).join("") : "") +
    (s.generated_at ? chip(`Last built ${s.generated_at}`, "") : "");
  $("#postChips").innerHTML = chip(`posts/${s.post_name}: ${s.post_exists?"exists":"not yet"}`, s.post_exists?"ok":"no") +
    chip(`Homepage card: ${s.card_exists?"yes":"not yet"}`, s.card_exists?"ok":"no");
  if (!$("#p_filename").dataset.touched) $("#p_filename").value = `gameweek-${gw()}`;
  $("#previewPost").href = `/site/posts/${encodeURIComponent($("#p_filename").value.replace(/\.html$/i,""))}.html`;
}

// ---------- step 1: FPL summary -> paste-ready rows
const WEEKLY_COLS = ["team","gw","points","bench","transfers","cost","chip","captain","vice","rank","value","bank","net","total","notes"];
const WEEKLY_HEAD = ["Team","GW","Points","Bench","Transfers","Hit","Chip","Captain","Vice","Overall rank","Value","Bank","Net","Total","Notes"];
const MOVE_COLS = ["team","gw","date","out","in","priceOut","priceIn","cost","reason","outcome"];
const MOVE_HEAD = ["Team","GW","Date","Out","In","Price out","Price in","Hit","Reason","Outcome"];

function table(head, cols, rows){
  return `<div class="tablewrap"><table><tr>${head.map(h=>`<th>${esc(h)}</th>`).join("")}</tr>` +
    rows.map(r => `<tr>${cols.map(c => `<td class="${typeof r[c]==="number"?"n":""}">${esc(r[c])}</td>`).join("")}</tr>`).join("") +
    `</table></div>`;
}
function tsv(cols, rows){ return rows.map(r => cols.map(c => String(r[c] ?? "").replace(/[\t\n]/g," ")).join("\t")).join("\n"); }
async function copy(text, what){ await navigator.clipboard.writeText(text); toast(`${what} copied`); }

$("#loadSummary").onclick = async (ev) => {
  const b = ev.target; b.disabled = true; $("#summary").innerHTML = `<p class="muted">Asking the FPL API…</p>`;
  try {
    summary = await api(`/api/summary?gw=${gw()}`);
    const ok = summary.teams.filter(t => !t.error);
    const weekly = ok.map(t => ({...t, gw: summary.gw, notes: ""}));
    const moves = ok.flatMap(t => t.moves.map(m => ({...m, team: t.team, gw: summary.gw, reason: "", outcome: ""})));
    let h = "";
    if (!summary.finished) h += `<p class="warn">GW${summary.gw} isn't finished yet, so these points are still live.</p>`;
    else if (!summary.data_checked) h += `<p class="warn">GW${summary.gw} is finished but FPL hasn't confirmed final scores yet (bonus may still change).</p>`;
    summary.teams.filter(t => t.error).forEach(t => h += `<p class="warn">${esc(t.team)}: ${esc(t.error)}</p>`);
    h += `<div class="row"><b style="font-family:Rajdhani;text-transform:uppercase">Weekly Log</b>
          <button id="cpWeekly">Copy rows</button></div>` + table(WEEKLY_HEAD, WEEKLY_COLS, weekly);
    h += `<div class="row"><b style="font-family:Rajdhani;text-transform:uppercase">Transfer Log</b>` +
         (moves.length ? `<button id="cpMoves">Copy rows</button></div>` + table(MOVE_HEAD, MOVE_COLS, moves) +
           `<p class="muted">Hit is put on each team's first move. Fill in Reason yourself.</p>`
                       : `</div><p class="muted">No transfers this gameweek.</p>`);
    h += `<p class="muted">Captain/Vice above are who wore the armband in GW${summary.gw}. The Squad tabs should show who has it now.</p>`;
    $("#summary").innerHTML = h;
    $("#cpWeekly").onclick = () => copy(tsv(WEEKLY_COLS, weekly), "Weekly Log rows");
    if (moves.length) $("#cpMoves").onclick = () => copy(tsv(MOVE_COLS, moves), "Transfer Log rows");
    fillPostStats();
  } catch(e){ $("#summary").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  b.disabled = false;
};

$("#checkSheet").onclick = async (ev) => {
  const b = ev.target; b.disabled = true; $("#sheetResult").innerHTML = `<p class="muted">Downloading the sheet…</p>`;
  try {
    const s = await api(`/api/sheet?gw=${gw()}`);
    let h = `<div class="chips">`;
    for (const [team, r] of Object.entries(s)) {
      h += chip(`${team}: ${r.weekly ? "GW"+gw()+" logged ("+r.weekly.points+" pts)" : "no GW"+gw()+" row"}`, r.weekly?"ok":"no");
      const fpl = summary && summary.gw === gw() && summary.teams.find(t => t.team === team && !t.error);
      if (r.weekly && fpl && Number(r.weekly.points) !== fpl.points)
        h += chip(`${team}: sheet says ${r.weekly.points}, FPL says ${fpl.points}`, "bad");
      if (fpl && fpl.moves.length !== r.moves.length)
        h += chip(`${team}: ${r.moves.length} move(s) logged, FPL shows ${fpl.moves.length}`, "no");
      h += chip(`${team} squad captain: ${r.captain.join(" / ") || "none marked"}`, r.captain.length ? "" : "no");
    }
    $("#sheetResult").innerHTML = h + `</div>`;
  } catch(e){ $("#sheetResult").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  b.disabled = false;
};

// ---------- steps 2, 3, 5: run a command and stream its output
async function run(steps, extra, out){
  out.className = "out"; out.textContent = "";
  for (const step of steps) {
    const r = await fetch("/api/run", {method:"POST", headers:{...H,"Content-Type":"application/json"},
      body: JSON.stringify({step, gw: gw(), ...extra})});
    if (!r.ok) { out.textContent += await r.text(); out.classList.add("err"); return false; }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let text = "";
    for (;;) {
      const {done, value} = await reader.read(); if (done) break;
      const chunk = dec.decode(value, {stream:true}); text += chunk; out.textContent += chunk; out.scrollTop = out.scrollHeight;
    }
    if (!/\[exit 0\]\s*$/.test(text)) { out.classList.add("err"); return false; }
  }
  out.classList.add("ok"); return true;
}
document.querySelectorAll("[data-run]").forEach(b => b.onclick = async () => {
  const card = b.closest("section"), out = card.querySelector("pre.out");
  card.querySelectorAll("button").forEach(x => x.disabled = true);
  const ok = await run(b.dataset.run.split(","), {all: !!b.dataset.all}, out);
  card.querySelectorAll("button").forEach(x => x.disabled = false);
  if (ok && b.classList.contains("primary")) { const box = card.querySelector(".card-head input"); box.checked = true; box.onchange(); }
  refreshStatus();
});
$("#commitBtn").onclick = async () => {
  const msg = $("#commitMsg").value.trim();
  if (!msg) return toast("Add a commit message");
  if (!confirm(`Commit everything and push to GitHub?\n\n"${msg}"`)) return;
  const card = $("#commitBtn").closest("section"), out = card.querySelector("pre.out");
  card.querySelectorAll("button").forEach(x => x.disabled = true);
  const ok = await run(["git_commit"], {message: msg}, out);
  card.querySelectorAll("button").forEach(x => x.disabled = false);
  if (ok) { const box = card.querySelector(".card-head input"); box.checked = true; box.onchange(); }
};

// ---------- step 4: blog post
function fillPostStats(){
  if (!summary) return;
  const ok = summary.teams.filter(t => !t.error);
  if (!ok.length) return;
  const top = [...ok].sort((a,b) => b.net - a.net)[0];
  const lead = [...ok].sort((a,b) => b.total - a.total)[0];
  const set = (id, v) => { const el = $(id); if (!el.dataset.touched) el.value = v; };
  set("#p_pill1", top.team); set("#p_pill2", String(top.net)); set("#p_pill3", lead.team);
}
const POST_FIELDS = ["filename","date","headline","pill1","pill2","pill3","tagline","card_title","excerpt"];
POST_FIELDS.forEach(f => $("#p_"+f).addEventListener("input", e => {
  e.target.dataset.touched = "1";
  if (f === "filename") $("#previewPost").href = `/site/posts/${encodeURIComponent(e.target.value.replace(/\.html$/i,""))}.html`;
}));
$("#createPost").onclick = async () => {
  const body = {gw: gw(), add_card: $("#p_add_card").checked, overwrite: $("#p_overwrite").checked};
  POST_FIELDS.forEach(f => body[f] = $("#p_"+f).value);
  const out = $("#postOut"); out.className = "out";
  const r = await fetch("/api/post", {method:"POST", headers:{...H,"Content-Type":"application/json"}, body: JSON.stringify(body)});
  const j = await r.json();
  if (j.error) { out.textContent = j.error; out.classList.add("err"); return; }
  out.textContent = j.messages.join("\n") + "\n\nNext: open the post in VS Code and write the article body.";
  out.classList.add("ok");
  const box = $("#createPost").closest("section").querySelector(".card-head input"); box.checked = true; box.onchange();
  refreshStatus();
};

// ---------- start
(async () => {
  const d = new Date();
  $("#p_date").value = d.toLocaleDateString("en-US", {month:"long", day:"numeric", year:"numeric"});
  bindTicks();
  const last = load("wh-gw");
  try { gwEl.value = (await api("/api/current")).current; } catch(e) { gwEl.value = last || 1; }
  refreshStatus();
})();
gwEl.onchange = () => { store("wh-gw", gw()); summary = null; $("#summary").innerHTML = ""; $("#sheetResult").innerHTML = ""; refreshStatus(); };
$("#refresh").onclick = refreshStatus;
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="Local web page for the weekly FPL tracker update.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    server = None
    for port in range(args.port, args.port + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit(f"Couldn't find a free port starting at {args.port}.")

    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Weekly helper running at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
