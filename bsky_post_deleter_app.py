# bsky_post_deleter_app.py — 自分のPDSを PLC から検出して認証・削除 / 1秒ベース & 賢いバックオフ
import os
import json
import re
import time
import threading
import unicodedata
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional

from flask import Flask, request, render_template_string, redirect, url_for, jsonify, send_from_directory
import requests
from werkzeug.utils import secure_filename
from email.utils import parsedate_to_datetime  # Retry-After(日付)解析

# ====== 基本設定 ======
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB
LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

INTERVAL_SEC = 1  # 1秒ベース（レートに応じて自動で待つ）
JST = timezone(timedelta(hours=9))

# 読み取り系/ハンドル解決は AppView を使う（認証不要）
APPVIEW_BASE = "https://public.api.bsky.app/xrpc"

# ====== 状態と制御フラグ ======
pause_event = threading.Event()
cancel_event = threading.Event()
state_lock = threading.Lock()

run_state: Dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "ok": 0,
    "ng": 0,
    "current_uri": None,
    "current_text": "",
    "phase": "idle",  # idle / processing / waiting / paused / canceled / finished / error
    "wait_until": 0.0,
    "started_at": None,
    "log_filename": None,
    "message": "",
}

# ====== HTML ======
HTML = """
<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <title>Bluesky Post Deleter GUI</title>
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <style>
    :root { --accent:#6b5cff; --danger:#e63b3b; --muted:#666; }
    body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif; margin: 24px; color: #222; }
    h1 { font-size: 20px; margin-bottom: 12px; }
    form { display: grid; gap: 12px; max-width: 900px; }
    label { font-weight: 600; }
    input[type=text], input[type=password] { width: 100%; padding: 10px; border: 1px solid #ccc; border-radius: 8px; }
    input[type=file] { padding: 6px 0; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .btns { display: flex; flex-wrap: wrap; gap: 8px; }
    button { padding: 10px 14px; border: none; border-radius: 8px; cursor: pointer; font-weight: 700; }
    .check { background: #eef6ff; color: #114488; }
    .run { background: #ffefef; color: #882222; }
    .ctrl { background: var(--accent); color: #fff; }
    .ctrl.stop { background: var(--danger); }
    .msg { padding: 10px 12px; border-radius: 8px; background: #f8f8f8; white-space: pre-wrap; }
    .muted { color: var(--muted); font-size: 12px; }
    .panel { margin-top: 20px; padding: 12px; border: 1px solid #eee; border-radius: 8px; }
    .status-line { margin: 6px 0; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .progress-wrap { margin: 10px 0; }
    progress { width: 100%; height: 16px; }
    .countdown { font-weight: 700; }
    .log-link { margin-top: 8px; }
    .kbd { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: #f1f1f1; padding: 2px 6px; border-radius: 6px; }
    .flex { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  </style>
</head>
<body>
  <h1>Bluesky Post Deleter GUI</h1>
  <p class="muted">identifier は <b>ハンドル（例: name.bsky.social）か DID</b> を推奨。<b>App Password</b> を使ってね（通常パスワードは不可）。</p>
  {% if message %}<div class="msg">{{ message }}</div>{% endif %}
  <form id="main-form" action="{{ url_for('handle') }}" method="post" enctype="multipart/form-data">
    <div class="row">
      <div>
        <label>Identifier（handle or DID）</label>
        <input type="text" name="identifier" required placeholder="example.bsky.social / did:plc:xxxx" value="{{ identifier or '' }}">
      </div>
      <div>
        <label>App Password</label>
        <input type="password" name="password" required placeholder="xxxx-xxxx-xxxx-xxxx" value="{{ password or '' }}">
      </div>
    </div>

    <label>posts.js（Fetcher で作成したファイル）</label>
    <input type="file" name="posts_js" accept=".js,application/json">

    <div class="btns">
      <button class="check" type="submit" name="action" value="check">接続確認</button>
      <button class="run" type="submit" name="action" value="run">実行（削除）</button>
    </div>
  </form>

  <div class="panel">
    <div class="flex">
      <button class="ctrl" id="btn-pause">一時停止</button>
      <button class="ctrl" id="btn-resume">再開</button>
      <button class="ctrl stop" id="btn-cancel">キャンセル</button>
    </div>

    <div id="status-view">
      <div class="status-line">状態: <b id="st-phase">idle</b> / 実行中: <b id="st-running">false</b></div>
      <div class="status-line">進捗: <span id="st-done">0</span> / <span id="st-total">0</span>（OK: <span id="st-ok">0</span> / NG: <span id="st-ng">0</span>）</div>
      <div class="progress-wrap"><progress id="st-progress" value="0" max="100"></progress></div>
      <div class="status-line">進捗率: <b id="st-pct">0%</b></div>
      <div class="status-line">残り時間(推定): <b id="st-eta">-</b></div>
      <div class="status-line mono">現在: URI <span id="st-uri">-</span> / <span id="st-text">-</span></div>
      <div class="status-line">待機: <span class="countdown" id="st-wait">-</span></div>
      <div class="status-line">ログ: <span id="st-log">-</span> <span id="st-loglink" class="log-link"></span></div>
      <div class="status-line muted">注: 1件ごとに {{ interval_sec }} 秒待機（429等で自動調整）。posts.js は <span class="kbd">window.BSKY.posts.part0 = [...];</span> を想定。</div>
    </div>
  </div>

<script>
const $ = (sel) => document.querySelector(sel);

function fmtText(s, n=80) {
  if (!s) return "-";
  s = String(s).replaceAll("\\n", " ").trim();
  return s.length > n ? s.slice(0, n) + "…" : s;
}

async function postControl(cmd) {
  try {
    const res = await fetch("{{ url_for('control') }}", {
      method: "POST",
      headers: {"Content-Type":"application/x-www-form-urlencoded"},
      body: "cmd=" + encodeURIComponent(cmd)
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
  } catch(e) { console.error(e); }
}

$("#btn-pause").addEventListener("click", () => postControl("pause"));
$("#btn-resume").addEventListener("click", () => postControl("resume"));
$("#btn-cancel").addEventListener("click", () => postControl("cancel"));

async function poll() {
  try {
    const res = await fetch("{{ url_for('status') }}?_=" + Date.now());
    if (!res.ok) throw new Error("HTTP " + res.status);
    const s = await res.json();

    $("#st-phase").textContent = s.phase;
    $("#st-running").textContent = s.running;
    $("#st-done").textContent = s.done;
    $("#st-total").textContent = s.total;
    $("#st-ok").textContent = s.ok;
    $("#st-ng").textContent = s.ng;
    $("#st-uri").textContent = s.current_uri || "-";
    $("#st-text").textContent = fmtText(s.current_text || "-", 120);

    $("#st-pct").textContent = (s.pct ?? 0) + "%";
    $("#st-progress").value = s.pct ?? 0;
    $("#st-progress").max = 100;

    $("#st-eta").textContent = s.eta_hms || "-";

    if (s.phase === "waiting" && s.wait_remaining >= 0) {
      $("#st-wait").textContent = s.wait_remaining + " 秒";
    } else if (s.phase === "paused") {
      $("#st-wait").textContent = "一時停止中";
    } else {
      $("#st-wait").textContent = "-";
    }

    $("#st-log").textContent = s.log_filename || "-";
    if (s.log_filename) {
      $("#st-loglink").innerHTML = ' - <a href="{{ url_for("download_log", filename="__F__") }}".replace("__F__", encodeURIComponent(s.log_filename)) target="_blank">ダウンロード</a>';
    } else {
      $("#st-loglink").textContent = "";
    }
  } catch(e) {
    console.error(e);
  } finally {
    setTimeout(poll, 1200);
  }
}
poll();
</script>
</body>
</html>
"""

# ====== 入力クレンジング ======
INVISIBLE = r"[\u200B-\u200F\u202A-\u202E\u2066-\u2069]"

def clean_identifier(s: str) -> str:
    if not s:
        return ""
    s = s.strip()
    s = re.sub(INVISIBLE, "", s)
    s = unicodedata.normalize("NFC", s)
    return s

# ====== PDS 自動検出（AppView + PLC） ======
def resolve_handle_to_did(handle: str) -> str:
    # GET /xrpc/com.atproto.identity.resolveHandle（AppView・認証不要）
    r = requests.get(f"{APPVIEW_BASE}/com.atproto.identity.resolveHandle",
                     params={"handle": handle}, timeout=15)
    r.raise_for_status()
    return r.json()["did"]  # 例: did:plc:xxxx
# Docs: https://docs.bsky.app/docs/api/com-atproto-identity-resolve-handle

def fetch_did_doc_via_plc(did: str) -> dict:
    # PLCディレクトリで DID Doc を取得
    r = requests.get(f"https://plc.directory/{did}", timeout=15)
    if r.status_code != 200:
        r = requests.get(f"https://web.plc.directory/did/{did}", timeout=15)
    r.raise_for_status()
    return r.json()
# Docs: https://web.plc.directory/spec/v0.1/did-plc

def find_pds_endpoint_from_diddoc(doc: dict) -> str:
    # DID Doc の service[] から id '#atproto_pds' の serviceEndpoint を使う
    for svc in doc.get("service", []):
        sid = svc.get("id") or ""
        if sid.endswith("#atproto_pds") or sid == "#atproto_pds":
            ep = svc.get("serviceEndpoint")
            if ep:
                return ep.rstrip("/")
    raise RuntimeError("PDS endpoint not found in DID document")
# Spec note: serviceEndpoint under #atproto_pds is the PDS base. https://atproto.com/specs/did

# ====== 認証 / 削除 / リフレッシュ ======
def create_session(pds_base: str, identifier: str, app_password: str) -> Dict[str, Any]:
    url = f"{pds_base}/xrpc/com.atproto.server.createSession"
    r = requests.post(url, json={"identifier": identifier, "password": app_password}, timeout=20)
    r.raise_for_status()
    return r.json()  # {accessJwt, refreshJwt, did, handle, ...}

def refresh_session(pds_base: str, refresh_jwt: str) -> Dict[str, Any]:
    url = f"{pds_base}/xrpc/com.atproto.server.refreshSession"
    r = requests.post(url, headers={"Authorization": f"Bearer {refresh_jwt}"}, timeout=20)
    r.raise_for_status()
    return r.json()

def delete_post(pds_base: str, access_jwt: str, repo_did: str, rkey: str) -> requests.Response:
    url = f"{pds_base}/xrpc/com.atproto.repo.deleteRecord"
    headers = {"Authorization": f"Bearer {access_jwt}"}
    body = {"repo": repo_did, "collection": "app.bsky.feed.post", "rkey": rkey}
    return requests.post(url, json=body, headers=headers, timeout=20)
# Delete is PDS直・要認証: https://docs.bsky.app/docs/api/com-atproto-repo-delete-record

# ====== ログ ======
def open_log() -> str:
    ts = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    filename = f"deleted_bsky_{ts}.log"
    path = os.path.join(LOG_DIR, filename)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"# Bluesky Post Deleter Log {ts}\n")
        f.write("# timezone: JST(+09:00)\n")
        f.write("# format: <response_at_iso>\t<uri>\t<status>\t<created_at_iso>\t<text(head)>\n")
    return filename

def append_log(filename: str, uri: str, status: str, text_head: str,
               response_at: Optional[datetime] = None,
               created_at_iso: Optional[str] = None):
    path = os.path.join(LOG_DIR, filename)
    head = (text_head or "").replace("\n", " ").strip()[:120]
    now_iso = (response_at or datetime.now(JST)).isoformat(timespec="seconds")
    created = created_at_iso or ""
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{now_iso}\t{uri}\t{status}\t{created}\t{head}\n")

# ====== レート制御（バックオフ & ポイント見張り） ======
def parse_retry_after_seconds(resp: requests.Response) -> Optional[int]:
    ra = resp.headers.get("Retry-After")
    if not ra: return None
    try:
        return max(1, int(ra))
    except ValueError:
        try:
            dt = parsedate_to_datetime(ra)  # tz-aware
            return max(1, int(dt.timestamp() - time.time()))
        except Exception:
            return 10

def parse_rate_limit_headers_seconds(resp: requests.Response) -> Optional[int]:
    hdr = resp.headers
    now = int(time.time())
    rem = hdr.get("RateLimit-Remaining") or hdr.get("X-RateLimit-Remaining") or hdr.get("ratelimit-remaining")
    rst = hdr.get("RateLimit-Reset") or hdr.get("X-RateLimit-Reset") or hdr.get("ratelimit-reset")
    try:
        rem_i = int(rem) if rem is not None else None
        rst_i = int(rst) if rst is not None else None
    except ValueError:
        rem_i, rst_i = None, None
    if rem_i is not None and rst_i is not None and rem_i <= 0:
        return max(3, min(300, rst_i - now + 1))
    return None

def smart_backoff(resp: requests.Response, fallback: int = 8):
    ra = parse_retry_after_seconds(resp)
    if ra: time.sleep(ra); return
    wait = parse_rate_limit_headers_seconds(resp)
    if wait: time.sleep(wait); return
    if resp.status_code in (429, 503):
        time.sleep(fallback); return

# Blueskyコンテンツポイント（DELETE=1）。ゆるいガード。
SAFE_HOURLY_DELETE = 4500   # 実上限 5000/h
SAFE_DAILY_DELETE  = 32000  # 実上限 35000/d
hour_start_ts = int(time.time() // 3600) * 3600
day_start_ts  = int(time.time() // 86400) * 86400
hour_count = 0
day_count  = 0

def tick_and_maybe_sleep_for_points():
    global hour_start_ts, day_start_ts, hour_count, day_count
    now = int(time.time())
    if now - hour_start_ts >= 3600:
        hour_start_ts = (now // 3600) * 3600
        hour_count = 0
    if now - day_start_ts >= 86400:
        day_start_ts = (now // 86400) * 86400
        day_count = 0
    if hour_count >= SAFE_HOURLY_DELETE:
        time.sleep(30)
    if day_count >= SAFE_DAILY_DELETE:
        time.sleep(120)

# ====== posts.js パース ======
def parse_posts_js(file_bytes: bytes) -> List[Dict[str, str]]:
    text = file_bytes.decode("utf-8", errors="replace").strip()
    prefix = "window.BSKY.posts.part0 = "
    if text.startswith(prefix):
        text = text[len(prefix):]
    while text and text[0] not in "[{":
        text = text[1:]
    data = json.loads(text)

    items = []
    for item in data:
        if isinstance(item, dict) and "post" in item:
            p = item["post"]
            uri = p.get("uri")
            rkey = p.get("rkey") or (uri.split("/")[-1] if uri and "/" in uri else None)
            did = p.get("did")
            ttext = p.get("text") or ""
            created_at = p.get("created_at")
            if uri and rkey:
                items.append({"uri": uri, "rkey": rkey, "did": did, "text": ttext, "created_at": created_at})

    items.sort(key=lambda x: x.get("created_at") or "")
    return items

# ====== 実処理 ======
def delete_posts_incremental(pds_base: str, access_jwt: str, refresh_jwt: Optional[str], repo_did: str, posts: List[Dict[str, str]]):
    global hour_count, day_count
    with state_lock:
        run_state.update({
            "running": True, "phase": "processing", "message": "",
            "total": len(posts), "done": 0, "ok": 0, "ng": 0,
            "current_uri": None, "current_text": "",
            "started_at": time.time(),
            "wait_until": 0.0,
            "log_filename": open_log(),
        })
        log_name = run_state["log_filename"]

    try:
        for item in posts:
            if cancel_event.is_set():
                with state_lock: run_state["phase"] = "canceled"
                break

            while pause_event.is_set() and not cancel_event.is_set():
                with state_lock: run_state["phase"] = "paused"
                time.sleep(0.5)

            if cancel_event.is_set():
                with state_lock: run_state["phase"] = "canceled"
                break

            uri = item["uri"]; rkey = item["rkey"]
            ttext = item.get("text", "")
            created_at_iso = item.get("created_at")

            with state_lock:
                run_state["phase"] = "processing"
                run_state["current_uri"] = uri
                run_state["current_text"] = ttext

            # リトライ＋バックオフ＋トークン更新
            max_attempts = 5
            backoff = 5
            for attempt in range(1, max_attempts + 1):
                resp = delete_post(pds_base, access_jwt, repo_did=repo_did, rkey=rkey)
                response_at = datetime.now(JST)

                if resp.status_code == 200:
                    with state_lock: run_state["ok"] += 1
                    append_log(log_name, uri, "OK", ttext, response_at, created_at_iso)
                    hour_count += 1; day_count += 1
                    break

                if resp.status_code in (401, 403) and refresh_jwt:
                    try:
                        sess2 = refresh_session(pds_base, refresh_jwt)
                        access_jwt = sess2.get("accessJwt", access_jwt)
                        refresh_jwt = sess2.get("refreshJwt", refresh_jwt)
                        resp = delete_post(pds_base, access_jwt, repo_did=repo_did, rkey=rkey)
                        if resp.status_code == 200:
                            with state_lock: run_state["ok"] += 1
                            append_log(log_name, uri, "OK", ttext, response_at, created_at_iso)
                            hour_count += 1; day_count += 1
                            break
                    except Exception:
                        pass

                if resp.status_code in (429, 503) and attempt < max_attempts:
                    smart_backoff(resp, fallback=backoff)
                    backoff = min(int(backoff * 1.7), 90)
                    continue

                with state_lock: run_state["ng"] += 1
                append_log(log_name, uri, f"NG({resp.status_code})", ttext, response_at, created_at_iso)
                break

            with state_lock:
                run_state["done"] += 1

            # アイテム間待機（UI 反映）
            wait_until = time.time() + INTERVAL_SEC
            with state_lock:
                run_state["phase"] = "waiting"
                run_state["wait_until"] = wait_until

            while True:
                if cancel_event.is_set():
                    with state_lock: run_state["phase"] = "canceled"; break
                if pause_event.is_set():
                    with state_lock: run_state["phase"] = "paused"
                    time.sleep(0.5); continue
                if time.time() >= wait_until:
                    break
                time.sleep(0.2)

            if cancel_event.is_set():
                break

            if run_state["done"] % 100 == 0:
                time.sleep(5)

            tick_and_maybe_sleep_for_points()

        with state_lock:
            if run_state["phase"] not in ("canceled", "error"):
                run_state["phase"] = "finished"
    except Exception as e:
        with state_lock:
            run_state["phase"] = "error"
            run_state["message"] = f"{type(e).__name__}: {e}"
    finally:
        with state_lock:
            run_state["running"] = False
        pause_event.clear()
        cancel_event.clear()

# ====== ルーティング ======
@app.route("/", methods=["GET"])
def index():
    return render_template_string(HTML, message=None, interval_sec=INTERVAL_SEC)

@app.route("/handle", methods=["POST"])
def handle():
    identifier = clean_identifier(request.form.get("identifier", ""))
    password   = clean_identifier(request.form.get("password", ""))
    action     = request.form.get("action")

    if not all([identifier, password]):
        return render_template_string(HTML, message="identifier と App Password は必須だよ！", interval_sec=INTERVAL_SEC)

    # PDS検出：identifier が DID ならそのまま、ハンドルなら resolveHandle → PLC
    try:
        if identifier.startswith("did:"):
            did = identifier
        else:
            # メールっぽい文字列は PDS 検出できないため、ハンドルを指定してもらう
            if "@" in identifier and not identifier.startswith("@") and not identifier.endswith(".bsky.social"):
                raise RuntimeError("メールアドレスでは PDS を特定できないよ。ハンドル（例: name.bsky.social）か DID を使ってね。")
            did = resolve_handle_to_did(identifier)  # AppView
        did_doc = fetch_did_doc_via_plc(did)
        pds_base = find_pds_endpoint_from_diddoc(did_doc)  # 例: https://bsky.social
        # 認証（PDS直・App Password）
        sess = create_session(pds_base, identifier, password)
    except Exception as e:
        return render_template_string(HTML, message=f"認証/解決エラー: {type(e).__name__}: {e}", interval_sec=INTERVAL_SEC)

    access_jwt  = sess.get("accessJwt")
    refresh_jwt = sess.get("refreshJwt")
    repo_did    = sess.get("did")

    if action == "check":
        msg = f"OK！ ログインできたよ。{sess.get('handle','')}（{repo_did} / PDS: {pds_base}）"
        return render_template_string(HTML, message=msg, identifier=identifier, password=password, interval_sec=INTERVAL_SEC)

    if action == "run":
        f = request.files.get("posts_js")
        if not f or f.filename == "":
            return render_template_string(HTML, message="posts.js を選んでね。", interval_sec=INTERVAL_SEC)

        _ = secure_filename(f.filename)
        file_bytes = f.read()

        try:
            posts = parse_posts_js(file_bytes)
        except Exception as e:
            return render_template_string(HTML, message=f"posts.js の解析でエラー: {e}", interval_sec=INTERVAL_SEC)

        if not posts:
            return render_template_string(HTML, message="posts.js から投稿を見つけられなかったよ…。", interval_sec=INTERVAL_SEC)

        # 自分以外の DID は弾く（安全）
        posts = [p for p in posts if not p.get("did") or p["did"] == repo_did]

        with state_lock:
            run_state.update({"running": True, "phase": "processing", "message": ""})
        t = threading.Thread(target=delete_posts_incremental, args=(pds_base, access_jwt, refresh_jwt, repo_did, posts), daemon=True)
        t.start()

        return render_template_string(HTML, message="削除を開始したよ！パネルで進捗を見てね。", interval_sec=INTERVAL_SEC)

    return redirect(url_for("index"))

@app.route("/control", methods=["POST"])
def control():
    cmd = request.form.get("cmd")
    if cmd == "pause":
        pause_event.set()
    elif cmd == "resume":
        pause_event.clear()
    elif cmd == "cancel":
        cancel_event.set()
    return "ok"

@app.route("/status")
def status():
    with state_lock:
        s = dict(run_state)

    wait_remaining = -1
    if s.get("phase") == "waiting":
        wait_remaining = max(0, int(s.get("wait_until", 0) - time.time()))
    if s.get("phase") == "paused":
        wait_remaining = -1

    total = int(s.get("total") or 0)
    done = int(s.get("done") or 0)
    started_at = s.get("started_at")
    now = time.time()

    pct = int((done / total) * 100) if total > 0 else 0

    eta_seconds = 0
    if total > 0 and done < total and started_at:
        elapsed = max(0.0, now - float(started_at))
        avg = max(INTERVAL_SEC, elapsed / done) if done > 0 else INTERVAL_SEC
        items_left = total - done
        eta_seconds = int(items_left * avg)
        if wait_remaining and wait_remaining > 0:
            eta_seconds += wait_remaining

    def seconds_to_hms(sec: int) -> str:
        h = sec // 3600
        m = (sec % 3600) // 60
        s2 = sec % 60
        if h > 0: return f"{h}時間{m}分{s2}秒"
        if m > 0: return f"{m}分{s2}秒"
        return f"{s2}秒"

    return jsonify({
        "running": s.get("running"),
        "total": total,
        "done": done,
        "ok": s.get("ok"),
        "ng": s.get("ng"),
        "current_uri": s.get("current_uri"),
        "current_text": s.get("current_text"),
        "phase": s.get("phase"),
        "wait_remaining": wait_remaining,
        "log_filename": s.get("log_filename"),
        "message": s.get("message"),
        "pct": pct,
        "eta_seconds": eta_seconds,
        "eta_hms": seconds_to_hms(eta_seconds),
    })

@app.route("/logs/<path:filename>")
def download_log(filename):
    return send_from_directory(LOG_DIR, filename, as_attachment=True)

if __name__ == "__main__":
    app.run(debug=True)
