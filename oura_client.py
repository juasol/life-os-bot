"""Oura API v2 クライアント（OAuth2 トークン管理つき）

- アクセストークンは JSON ファイル（既定: ./oura_token.json、OURA_TOKEN_FILE で変更可）に保存する。
  git 管理外（.gitignore 済み）・パーミッション 600。
- refresh token は**使い捨て**（Oura 公式: "The refresh token is single-use"）。
  更新のたびに返ってくる新しい refresh token を必ず保存し直す。
- 同時 refresh で使い捨てトークンを二重消費しないよう、更新処理はファイルロック（fcntl）で直列化し、
  ロック取得後にファイルを読み直して「他プロセスが既に更新済みか」を確認する。
- 書き込みは一時ファイル → os.replace のアトミック置換。
- client_id / client_secret / トークンはログに出さない。

仕様の根拠: Oura OpenAPI 1.43（https://cloud.ouraring.com/v2/static/json/openapi-1.43.json）
と https://cloud.ouraring.com/docs/authentication
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator, Optional

logger = logging.getLogger("life-os-bot.oura")

API_BASE = "https://api.ouraring.com"
AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
TOKEN_URL = "https://api.ouraring.com/oauth/token"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TOKEN_FILE = os.path.join(HERE, "oura_token.json")

# アクセストークン期限の何秒前から「期限切れ扱い」で先回り更新するか
EXPIRY_MARGIN_SEC = 300
HTTP_TIMEOUT_SEC = 30


class OuraError(Exception):
    """Oura 連携の一般エラー。"""


class OuraReauthRequired(OuraError):
    """refresh token が無効化された等で、手元PCでの再認可（oura_auth_init.py）が必要。"""


def user_agent() -> str:
    # 公式: 全リクエストに空でない User-Agent が必須（無いと拒否されうる）
    return os.environ.get("OURA_USER_AGENT") or "life-os-bot-oura/1.0"


def token_file() -> str:
    return os.environ.get("OURA_TOKEN_FILE") or DEFAULT_TOKEN_FILE


def _client_credentials() -> tuple[str, str]:
    cid = os.environ.get("OURA_CLIENT_ID", "").strip()
    sec = os.environ.get("OURA_CLIENT_SECRET", "").strip()
    if not cid or not sec:
        raise OuraError("OURA_CLIENT_ID / OURA_CLIENT_SECRET が .env に設定されていません。")
    return cid, sec


# ---------------------------------------------------------------------------
# トークンファイル入出力
# ---------------------------------------------------------------------------
def read_token(path: Optional[str] = None) -> dict:
    path = path or token_file()
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise OuraReauthRequired(
            f"トークンファイルがありません（{os.path.basename(path)}）。"
            "手元PCで oura_auth_init.py を実行して作成し、VM に配置してください。"
        ) from None
    except (OSError, ValueError) as e:
        raise OuraError(f"トークンファイルを読めません: {type(e).__name__}") from None


def write_token_atomic(tok: dict, path: Optional[str] = None) -> None:
    """一時ファイルに書いてから os.replace で置き換える（途中で落ちても壊れない）。"""
    path = path or token_file()
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".oura_token.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(tok, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def token_from_response(resp: dict, prev: Optional[dict] = None) -> dict:
    """/oauth/token の応答を保存形式に変換する（期限は絶対時刻で保持）。"""
    if not resp.get("access_token") or not resp.get("refresh_token"):
        raise OuraError("トークン応答に access_token / refresh_token がありません。")
    now = int(time.time())
    expires_in = int(resp.get("expires_in") or 0)
    tok = {
        "access_token": resp["access_token"],
        "refresh_token": resp["refresh_token"],
        "token_type": resp.get("token_type", "bearer"),
        "expires_in": expires_in,
        "expires_at": now + expires_in if expires_in else 0,
        "obtained_at": now,
    }
    if resp.get("scope"):
        tok["scope"] = resp["scope"]
    elif prev and prev.get("scope"):
        tok["scope"] = prev["scope"]
    return tok


@contextlib.contextmanager
def _file_lock(path: str) -> Iterator[None]:
    """排他ロック（同一VM上の timer / Bot / dashboard の同時 refresh を防ぐ）。"""
    lock_path = path + ".lock"
    fh = open(lock_path, "a+")
    try:
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        try:
            import fcntl
        except ImportError:  # Windows（ローカル実行）ではロックなし
            fcntl = None  # type: ignore[assignment]
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _http(method: str, url: str, *, headers: dict, data: Optional[bytes] = None
          ) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read() or b""


def post_token(form: dict) -> dict:
    """/oauth/token に form を POST し JSON を返す。client 認証は Basic で送る。"""
    import base64

    cid, sec = _client_credentials()
    basic = base64.b64encode(f"{cid}:{sec}".encode()).decode()
    status, _, body = _http(
        "POST", TOKEN_URL,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": user_agent(),
        },
        data=urllib.parse.urlencode(form).encode("utf-8"),
    )
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        payload = {}
    if status != 200:
        # error / error_description だけを出す（本文にトークン類が含まれうるため丸ごとは出さない）
        err = payload.get("error") if isinstance(payload, dict) else None
        desc = payload.get("error_description") if isinstance(payload, dict) else None
        msg = f"トークンエンドポイントが {status} を返しました（error={err}, {desc}）"
        if status in (400, 401) and form.get("grant_type") == "refresh_token":
            raise OuraReauthRequired(msg + "。refresh token が無効です。再認可が必要です。")
        raise OuraError(msg)
    return payload


# ---------------------------------------------------------------------------
# クライアント
# ---------------------------------------------------------------------------
class OuraClient:
    def __init__(self, path: Optional[str] = None):
        self.path = path or token_file()
        self._tok = read_token(self.path)

    # --- token -------------------------------------------------------------
    def _expired(self, tok: dict) -> bool:
        exp = int(tok.get("expires_at") or 0)
        return exp == 0 or time.time() >= exp - EXPIRY_MARGIN_SEC

    def refresh(self, *, force: bool = False) -> None:
        """必要なら refresh する。ロック内でファイルを読み直し、他プロセスの更新を尊重する。"""
        used = self._tok.get("refresh_token")
        with _file_lock(self.path):
            current = read_token(self.path)
            # 他プロセスが既にローテーション済みなら、それを使う（使い捨てトークンの二重消費防止）
            if current.get("refresh_token") != used and not self._expired(current):
                self._tok = current
                logger.info("Oura トークンは他プロセスで更新済みのため再利用します。")
                return
            if not force and not self._expired(current):
                self._tok = current
                return
            resp = post_token({
                "grant_type": "refresh_token",
                "refresh_token": current["refresh_token"],
            })
            new = token_from_response(resp, prev=current)
            write_token_atomic(new, self.path)  # 新しい refresh token を必ず保存し直す
            self._tok = new
            logger.info("Oura アクセストークンを更新しました（有効 %s 秒）。", new.get("expires_in"))

    # --- API ---------------------------------------------------------------
    def get(self, path: str, params: Optional[dict] = None) -> dict:
        if self._expired(self._tok):
            self.refresh()
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})

        for attempt in range(3):
            status, headers, body = _http("GET", url, headers={
                "Authorization": f"Bearer {self._tok['access_token']}",
                "Accept": "application/json",
                "User-Agent": user_agent(),
            })
            if status == 200:
                return json.loads(body or b"{}")
            if status == 401 and attempt == 0:
                logger.info("Oura API が 401。トークンを更新して再試行します。")
                self.refresh(force=True)
                continue
            if status == 429 and attempt < 2:
                wait = min(int(headers.get("Retry-After") or 60), 300)
                logger.warning("Oura API レート制限（429）。%s 秒待って再試行します。", wait)
                time.sleep(wait)
                continue
            if status == 401:
                raise OuraReauthRequired("Oura API が更新後も 401 を返しました。再認可が必要です。")
            if status == 403:
                raise OuraError(
                    f"Oura API 403（{path}）: scope 不足、または Oura メンバーシップ失効の可能性。"
                )
            raise OuraError(f"Oura API {status}（{path}）: {body[:200]!r}")
        raise OuraError(f"Oura API 再試行上限（{path}）")

    def get_collection(self, name: str, start_date: str, end_date: str) -> list[dict]:
        """/v2/usercollection/{name} を next_token でページングしながら全件取得する。"""
        out: list[dict] = []
        token: Optional[str] = None
        for _ in range(100):  # 念のための上限
            page = self.get(f"/v2/usercollection/{name}", {
                "start_date": start_date, "end_date": end_date, "next_token": token,
            })
            out.extend(page.get("data") or [])
            token = page.get("next_token")
            if not token:
                break
        return out

    def check_access(self, days: int = 7) -> list[tuple[str, bool, str]]:
        """使う4エンドポイントを直近 days 日ぶん叩き、(名前, 成功, 件数 or エラー) を返す。

        疎通確認と「daily scope だけで足りるか」の実測を兼ねる。中身（個人の数値）は返さない。
        """
        from datetime import date, timedelta

        end = date.today() + timedelta(days=1)
        start = end - timedelta(days=days)
        out = []
        for name in ("daily_sleep", "daily_readiness", "sleep", "daily_activity"):
            try:
                n = len(self.get_collection(name, start.isoformat(), end.isoformat()))
                out.append((name, True, f"{n}件"))
            except OuraReauthRequired:
                raise
            except OuraError as e:
                out.append((name, False, str(e)))
        return out


def _cli() -> None:
    """動作確認用: python oura_client.py [--force-refresh]"""
    import argparse

    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--force-refresh", action="store_true",
                    help="期限内でも refresh を実行（ローテーションの検証用）")
    a = ap.parse_args()
    c = OuraClient()
    before = c._tok.get("refresh_token")
    if a.force_refresh:
        c.refresh(force=True)
        after = read_token(c.path).get("refresh_token")
        print("refresh token がファイル上で更新された:", before != after)
    print_access_check(c)


def print_access_check(c: "OuraClient") -> bool:
    """check_access の結果を表示し、すべて成功なら True。"""
    ok_all = True
    for name, ok, info in c.check_access():
        print(f"  {'OK ' if ok else 'NG '} {name:<16} {info}")
        ok_all &= ok
    if not ok_all:
        print("  → 403 のものは scope 不足の可能性。OURA_SCOPES に追加して oura_auth_init.py をやり直してください。")
    return ok_all


if __name__ == "__main__":
    _cli()
