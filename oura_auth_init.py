#!/usr/bin/env python3
"""Oura 初回認可（手元PCで1回だけ実行。VMには置かなくてよい）

OAuth2 認可コードフロー + PKCE(S256)。
  1. 認可URLを表示（ブラウザで開いて Oura にログイン・許可）
  2. リダイレクト先URL（または code）を受け取る
       - redirect URI が http://localhost:PORT/... なら、このスクリプトが一時サーバで自動受信
       - それ以外（例: https://example.com/callback）なら、ページが開けなくても
         アドレスバーのURLをまるごとコピーして貼り付ける
  3. code → トークン交換し oura_token.json を作成（chmod 600）
  4. 使う4エンドポイント（daily_sleep / daily_readiness / sleep / daily_activity）を叩いて 200 を確認
     （daily scope だけで足りるかの実測を兼ねる。表示するのは件数だけ）

必要な .env:
  OURA_CLIENT_ID, OURA_CLIENT_SECRET, OURA_REDIRECT_URI
  （任意）OURA_SCOPES  既定 "daily"

作成した oura_token.json を VM の OURA_TOKEN_FILE の場所へ scp し chmod 600 にする。
※ 配置後は手元のファイルを削除すること（refresh token は使い捨てで、VM側で更新されると手元の分は無効になる）。
"""

from __future__ import annotations  # Python 3.9 以前でも "str | None" の型注釈で落ちないように

import base64
import hashlib
import http.server
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser

from dotenv import load_dotenv

load_dotenv()

import oura_client  # noqa: E402

DEFAULT_SCOPES = "daily"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]  # 43〜128文字
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
    return verifier, challenge


def is_local_redirect(redirect_uri: str) -> bool:
    u = urllib.parse.urlparse(redirect_uri)
    return u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")


class LocalReceiver:
    """localhost の redirect URI で認可結果を受け取る一時HTTPサーバ。

    ブラウザを開く「前」に起動しておく（既にログイン済みだと即リダイレクトされるため）。
    redirect URI と同じパスで code か error を含むリクエストだけを受け付け、
    favicon など無関係なリクエストは 404 にして待ち続ける。
    """

    def __init__(self, redirect_uri: str):
        u = urllib.parse.urlparse(redirect_uri)
        self.path = u.path or "/"
        self.got: dict = {}
        done = threading.Event()
        self.done = done
        receiver = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                p = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(p.query)
                if p.path != receiver.path or not ("code" in q or "error" in q):
                    self.send_response(404)
                    self.end_headers()
                    return
                receiver.got["url"] = "http://localhost" + self.path
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write("認可を受け取りました。このタブは閉じてOKです。".encode("utf-8"))
                done.set()

            def log_message(self, *a):
                pass

        # ポート使用中などはここで例外 → 呼び出し側で手動貼り付けに切り替える
        self.srv = http.server.HTTPServer((u.hostname, u.port or 80), H)
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.2},
                                       daemon=True)
        self.thread.start()

    def wait(self, timeout: int = 300) -> str | None:
        self.done.wait(timeout)
        self.close()
        return self.got.get("url")

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


def main() -> None:
    client_id = os.environ.get("OURA_CLIENT_ID", "").strip()
    redirect_uri = os.environ.get("OURA_REDIRECT_URI", "").strip()
    scopes = os.environ.get("OURA_SCOPES", DEFAULT_SCOPES).strip()
    if not client_id or not os.environ.get("OURA_CLIENT_SECRET") or not redirect_uri:
        sys.exit(".env に OURA_CLIENT_ID / OURA_CLIENT_SECRET / OURA_REDIRECT_URI を設定してください。")

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    url = oura_client.AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }, quote_via=urllib.parse.quote)

    # 受信サーバはブラウザを開く前に起動する（ログイン済みだと即座にリダイレクトされるため）
    receiver = None
    if is_local_redirect(redirect_uri):
        try:
            receiver = LocalReceiver(redirect_uri)
        except OSError as e:
            print(f"（localhost の受信サーバを起動できませんでした: {e}。URLの手動貼り付けで続けます）")

    print("\n1) 次のURLをブラウザで開き、Oura にログインして許可してください:\n")
    print(url + "\n")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)

    redirected = None
    if receiver is not None:
        print("localhost で受信待ち中…（5分でタイムアウト。届かなければURLを手で貼り付け）")
        redirected = receiver.wait(300)
    if not redirected:
        redirected = input(
            "2) リダイレクト後のアドレスバーのURL（ページがエラーでもOK）か code を貼り付け:\n> "
        ).strip()

    if redirected.startswith("http"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(redirected).query)
        if "error" in q:
            sys.exit(f"認可が拒否されました: {q['error'][0]}")
        if q.get("state", [None])[0] != state:
            sys.exit("state が一致しません（CSRF の可能性）。最初からやり直してください。")
        code = q.get("code", [""])[0]
    else:
        code = redirected
    if not code:
        sys.exit("code が取得できませんでした。")

    resp = oura_client.post_token({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    })
    tok = oura_client.token_from_response(resp)
    if not tok.get("scope"):
        tok["scope"] = scopes  # 応答に scope が無い場合は要求値を記録（参考情報）
    path = oura_client.token_file()
    oura_client.write_token_atomic(tok, path)
    print(f"\n3) トークンを保存しました: {path}（有効 {tok['expires_in']} 秒）")

    print("4) エンドポイントの疎通確認（直近7日）:")
    if not oura_client.print_access_check(oura_client.OuraClient(path)):
        sys.exit(1)
    print("\n次: このファイルを VM に配置（chmod 600）し、手元のコピーは削除してください。")


if __name__ == "__main__":
    main()
