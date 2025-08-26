# Bluesky Posts ツールセット

**Bluesky（AT Protocol）** の投稿を取得し、アーカイブ互換形式（`posts.js`）を生成するツールと、その `posts.js` を使って投稿を削除する GUI ツールのセットです。  

これ↓のブルースカイ版です。
https://github.com/mossaw/Tweet-Deleter-GUI/


公式ドキュメント
https://docs.bsky.app/docs/category/http-reference
---

## 内容

- `bsky_fetch_posts_app.py`  
  認証不要の AppView API（`public.api.bsky.app`）から投稿を取得し、削除ツールが読める `window.BSKY.posts.part0 = [...]` 形式の **`posts.js`** を生成します。  
  → 末尾にセミコロンは付けません（純 JSON パーサで安全）。

- `bsky_post_deleter_app.py`  
  `posts.js` を読み込み、**自分のPDSを自動検出**して `createSession`（App Password 必須）→ `deleteRecord` により **1件ずつ削除**します。  
  一時停止 / 再開 / キャンセル、進捗・ETA・ログ出力、**1秒ベース + 自動バックオフ** に対応。

- `requirements.txt`  
  必要な Python ライブラリ一覧。`Flask` と `requests` が主です。

---

## システム要件

- Python 3.9+ 推奨  
- 対応OS：macOS / Linux / Windows

### 依存ライブラリのインストール

```bash
pip install -r requirements.txt
```

---

## セットアップ（Bluesky 側）

1. App Password を作成（Bluesky アプリの設定 → App Passwords）  
   ※ 通常のパスワードでは API 認証できません。

2. ハンドル（例: `yourname.bsky.social`）または DID を把握しておく。

---

## 使い方

### 1. 投稿の取得（`bsky_fetch_posts_app.py`）

```bash
python bsky_fetch_posts_app.py
```

- ブラウザで `http://127.0.0.1:5000/` を開く  
- ハンドル（または DID）と「取得件数」を入力  
- AppView を直接利用するため、**認証は不要**  
- ゼロ幅や BiDi 文字などの不可視文字は自動除去  
- ドメイン無しなら `.bsky.social` を補完

「取得してダウンロード」を押すと `posts.js` が保存されます。

#### フォーマット例（古い順に整列）：

```js
window.BSKY.posts.part0 = [
  {
    "post": {
      "uri": "at://did:.../app.bsky.feed.post/xxxxx",
      "rkey": "xxxxx",
      "did": "did:plc:....",
      "text": "本文",
      "created_at": "2025-01-01T00:00:00.000Z"
    }
  },
  ...
]
```

※ 末尾にセミコロンは付きません。

---

### 2. 投稿の削除（`bsky_post_deleter_app.py`）

```bash
python bsky_post_deleter_app.py
```

- ブラウザで `http://127.0.0.1:5000/` を開く  
- Identifier（ハンドル or DID）と App Password を入力し、「接続確認」  

ツールは以下のように **自動でPDSを検出**：

1. ハンドル → DID  
2. DID → PLC の DIDドキュメント  
3. #atproto_pds の `serviceEndpoint` を取得

あとは `posts.js` を選択して「実行（削除）」！

#### 特徴：

- 1件ごとに削除（通常は1秒間隔）  
- レート制限（429/503 など）に応じて **自動バックオフ**  
- 長時間処理では `refreshSession` によりトークンを更新  
- GUI 上で **一時停止 / 再開 / キャンセル** が可能  
- ログは `logs/` に **TSV形式** で保存

---

## レート制限（要点）

- **コンテンツ書き込みポイント制（PDS）**  
  - DELETE = 1pt  
  - 上限：5,000 pt/h、35,000 pt/day  

→ 本ツールでは安全マージン（例: 4,500/h, 32,000/d）を確保して軽く休止  
→ HTTPヘッダ（Retry-After, RateLimit-*）を見て **自動スローダウン**

参考
https://docs.bsky.app/docs/advanced-guides/rate-limits

---

## トラブルシュート

- **「handle must be a valid handle」**  
  → ハンドル末尾に不可視文字が含まれている可能性。再入力で対応してみてね！

- **「パスワード違う」/ 認証失敗**  
  → 通常パスワードではNG！**App Password** を使ってるか確認しよう。  
  → Identifier に **メールアドレスは使えない**。**ハンドル or DID** を使ってね！

- **`posts.js` が読み込めない / Extra data エラー**  
  → `window... = [ ... ]` の **右側だけを JSON** として扱う方法でもOK！

---

## ⚠️ 注意点
### 🔒 このツールの利用範囲について
本ツールは、**個人がローカル環境で自己責任のもと使用すること**を想定しています。  
インターネット上の**公開サーバーでの運用**や、**第三者へのサービス提供**などは、セキュリティ上のリスクを伴うため**推奨されません**。
- ✅ ローカルPCで動かす  
- ❌ クラウド/VPS上で公開運用する  
---
- 自己責任で使用してください。削除は取り消せません。  
- API の仕様変更により動作しなくなる可能性があります。  
- 本ツールは **Bluesky / atproto 非公式ツール**です。

---

## ライセンス / 免責事項

> 本ツールの使用によって生じたいかなる損害や不利益について、作者は責任を負いません。  
> 利用者自身の責任で使用してください。
