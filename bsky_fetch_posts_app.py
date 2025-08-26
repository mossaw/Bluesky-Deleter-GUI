# bsky_fetch_posts_app.py  — AppView直・認証不要版
import io
import json
import time
import re
import unicodedata
from typing import Dict, Any, List, Optional

from flask import Flask, request, render_template_string, send_file
import requests

app = Flask(__name__)

# 読み取り用は AppView に直アクセス（公式推奨）
# Public endpoints which don't require authentication can be made directly against:
# https://public.api.bsky.app/xrpc
APPVIEW_BASE = "https://public.api.bsky.app/xrpc"

# 参照: getAuthorFeed は認証不要（AppViewでOK）
# https://docs.bsky.app/docs/api/app-bsky-feed-get-author-feed

HTML = """
<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <title>Bluesky Posts Fetcher（認証不要・互換フォーマット）</title>
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <style>
    body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif; margin: 24px; color: #222; }
    form { display: grid; gap: 12px; max-width: 860px; }
    label { font-weight: 600; }
    input, select { width: 100%; padding: 10px; border: 1px solid #ccc; border-radius: 8px; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .btns { display: flex; gap: 8px; flex-wrap: wrap; }
    button { padding: 10px 14px; border: none; border-radius: 8px; cursor: pointer; font-weight: 700; background: #6b5cff; color: #fff; }
    .msg { padding: 10px 12px; border-radius: 8px; background: #f8f8f8; white-space: pre-wrap; }
    .muted { color: #666; font-size: 12px; }
  </style>
</head>
<body>
  <h1>Bluesky Posts Fetcher（認証不要・互換フォーマット）</h1>
  <p class="muted">削除ツールが読む <code>window.BSKY.posts.part0 = [...]</code> 形式で出力するよ（古い順で安定化）。</p>
  {% if message %}<div class="msg">{{ message }}</div>{% endif %}

  <form action="/" method="post">
    <div class="row">
      <div>
        <label>ユーザー名（handle か DID）</label>
        <input type="text" name="handle" required placeholder="example.bsky.social / did:plc:xxxx" value="{{ handle or '' }}">
        <div class="muted">@ は不要。ドメイン無しなら自動で <code>.bsky.social</code> を補うよ。</div>
      </div>
      <div>
        <label>取得件数（合計）</label>
        <input type="number" name="total_count" min="1" max="2000" step="1" value="{{ total_count or 200 }}">
        <div class="muted">1度に最大100件。ページングで指定数まで集めるよ。</div>
      </div>
    </div>

    <div class="btns">
      <button type="submit" name="action" value="check">接続確認</button>
      <button type="submit" name="action" value="fetch">取得してダウンロード</button>
    </div>
  </form>
</body>
</html>
"""

# ---- 入力クレンジング＆正規化 ----
INVISIBLE = r"[\u200B-\u200F\u202A-\u202E\u2066-\u2069]"

def clean_handle(s: str) -> str:
    if not s:
        return ""
    s = s.strip()
    s = re.sub(INVISIBLE, "", s)           # ゼロ幅/BiDi除去
    s = unicodedata.normalize("NFC", s)    # 正規化
    return s

def normalize_actor_input(s: str):
    """
    - 前後空白/不可視制御文字を除去
    - 先頭の @ は外す
    - DID はそのまま返す
    - それ以外は小文字化＆ドメインが無ければ .bsky.social を付与
    戻り値: (actor_str, is_did)
    """
    s = clean_handle(s or "")
    if not s:
        return "", False
    if s.startswith("@"):
        s = s[1:]
    if s.startswith("did:"):
        return s, True
    s = s.lower()
    if "." not in s:
        s = s + ".bsky.social"
    return s, False

# ---- API（AppView直） ----
def get_author_feed(actor: str, cursor: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
    url = f"{APPVIEW_BASE}/app.bsky.feed.getAuthorFeed"
    params = {"actor": actor, "limit": min(100, max(1, limit))}
    if cursor: params["cursor"] = cursor
    r = requests.get(url, params=params, timeout=30)
    # AppViewは認証不可なので Authorization は付けない（公式記述）
    # Public endpoints → https://public.api.bsky.app を使う
    if r.status_code in (429, 503):
        # 軽い待機でリトライ（AppViewは寛容だが一応）
        time.sleep(3)
        r = requests.get(url, params=params, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"getAuthorFeed {r.status_code}: {r.text[:300]}")
    return r.json()

# ---- posts.js 変換（削除ツール互換） ----
def to_archive_items_for_bsky(feed_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    window.BSKY.posts.part0 = [
      {"post":{
         "uri":"at://did:.../app.bsky.feed.post/xxxxx",
         "rkey":"xxxxx",
         "did":"did:plc:....",
         "text":"...",
         "created_at":"2025-01-01T00:00:00.000Z"
      }}, ...
    ]
    """
    out: List[Dict[str, Any]] = []
    for item in feed_items:
        p = item.get("post") or {}
        uri = p.get("uri") or ""
        record = p.get("record") or {}
        text = record.get("text") or ""
        created_at = record.get("createdAt")
        rkey = uri.split("/")[-1] if "/" in uri else ""
        did = ""
        try:
            did = uri.split("/")[2]
            if did.startswith("at://"):
                did = did.replace("at://", "")
        except Exception:
            pass
        out.append({"post": {"uri": uri, "rkey": rkey, "did": did, "text": text, "created_at": created_at}})
    return out

def to_posts_js(part0: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    buf.write("window.BSKY.posts.part0 = ")
    buf.write(json.dumps(part0, ensure_ascii=False))
    buf.write("\n")  # 末尾セミコロン無し（純JSONパーサに優しい）
    return buf.getvalue().encode("utf-8")

# ---- Flask ----
@app.route("/", methods=["GET", "POST"])
def index():
    ctx = {"message": None, "handle": "", "total_count": 200}
    if request.method == "POST":
        raw = request.form.get("handle", "")
        actor, is_did = normalize_actor_input(raw)
        total_count = int(request.form.get("total_count") or 200)
        action = request.form.get("action")
        ctx.update({"handle": raw, "total_count": total_count})

        if not actor:
            ctx["message"] = "ハンドルは必須だよ！"
            return render_template_string(HTML, **ctx)

        if action == "check":
            # AppViewは認証不要＆“存在確認”は素直に1ページ叩いて判定
            try:
                pack = get_author_feed(actor=actor, limit=1)
                feed = pack.get("feed", [])
                who = actor
                if feed and "post" in feed[0]:
                    who = feed[0]["post"].get("author", {}).get("handle", actor)
                ctx["message"] = f"OK！ {who} の取得ができるよ。"
            except Exception as e:
                ctx["message"] = f"取得エラー: {type(e).__name__}: {e}"
            return render_template_string(HTML, **ctx)

        if action == "fetch":
            try:
                items: List[Dict[str, Any]] = []
                cursor = None
                for _ in range(50):  # 安全上限（最大 ~5000件相当だが total_count で止まる）
                    pack = get_author_feed(actor=actor, cursor=cursor, limit=100)
                    page = pack.get("feed", [])
                    if not page:
                        break
                    items.extend(page)
                    if len(items) >= total_count:
                        break
                    cursor = pack.get("cursor")
                    time.sleep(0.6)
                    if not cursor:
                        break

                # created_at 昇順（古い順）にソートして安定化
                items_sorted = sorted(
                    items[:total_count],
                    key=lambda x: (x.get("post", {}).get("record", {}).get("createdAt") or "")
                )

                part0 = to_archive_items_for_bsky(items_sorted)
                js_bytes = to_posts_js(part0)
                return send_file(
                    io.BytesIO(js_bytes),
                    mimetype="application/javascript; charset=utf-8",
                    as_attachment=True,
                    download_name="posts.js"
                )
            except Exception as e:
                ctx["message"] = f"取得エラー: {type(e).__name__}: {e}"
                return render_template_string(HTML, **ctx)

    return render_template_string(HTML, **ctx)

if __name__ == "__main__":
    app.run(debug=True)
