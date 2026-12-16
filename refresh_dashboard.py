#!/usr/bin/env python3
"""健康ダッシュボードを最新データで作り直す（ワンコマンド）。

手順:
    0. Oura の直近3日を同期して oura_daily を最新にする（oura_sync.sync。トークンが無い環境では警告のみ）
    1. スプレッドシートの健康タブを読む（既存の sheets.py の接続を再利用・読み取りのみ）
    2. dashboard/template.html のプレースホルダ __DATA__ に流し込む
    3. dashboard/health_dashboard.html を書き出す（※個人データを含むので gitignore 済み）
       Claude のページとして開くと、表示時に Google Sheets 連携でシートの最新を読み直す（読めなければ埋め込んだデータで表示）

使い方:
    python refresh_dashboard.py               # Oura 同期してから生成
    python refresh_dashboard.py --no-oura-sync # 同期せずにシートの内容だけで生成

出力した HTML を Artifact として（再）公開するのは Claude 側の操作。
"""

import io
import json
import os
import re
import sys

from dotenv import load_dotenv

load_dotenv()  # .env の GOOGLE_SHEET_ID / GOOGLE_CREDENTIALS_JSON を読む

import sheets  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "dashboard", "template.html")
OUT = os.path.join(HERE, "dashboard", "health_dashboard.html")

# 健康関連のワークシート（体調ログ＋体重）
TABS = [
    sheets.WS_WEIGHT, sheets.WS_SLEEP, sheets.WS_STOOL, sheets.WS_GUT,
    sheets.WS_MEAL, sheets.WS_COFFEE, sheets.WS_FOCUS, sheets.WS_MOOD,
    sheets.WS_OURA,  # Oura Ring（自動取得）。手入力「睡眠」とは日付キーでテンプレート側で結合
]


def sync_oura() -> None:
    """Oura の直近3日を oura_daily に反映する。失敗してもダッシュボード生成は続ける。"""
    try:
        import oura_sync

        res = oura_sync.sync(3)
        print("Oura 同期:", oura_sync.summarize(res))
    except Exception as e:  # noqa: BLE001
        print(f"⚠ Oura 同期をスキップ（{type(e).__name__}: {e}）。シート上の既存データで生成します。")


def collect() -> dict:
    """各タブの {header, rows} を集めて返す（空行は除外）。"""
    if sheets._connect() is None:
        raise SystemExit(
            "スプレッドシートに接続できませんでした。"
            "credentials.json（または GOOGLE_CREDENTIALS_JSON）と GOOGLE_SHEET_ID を確認してください。"
        )
    data: dict = {}
    for name in TABS:
        ws = sheets._ws(name)
        values = ws.get_all_values() if ws is not None else []
        header = values[0] if values else []
        rows = [r for r in values[1:] if any(str(c).strip() for c in r)]
        data[name] = {"header": header, "rows": rows}
    return data


def main() -> None:
    if "--no-oura-sync" not in sys.argv:
        sync_oura()
    data = collect()
    blob = json.dumps(data, ensure_ascii=False)
    if "</script" in blob.lower():
        raise SystemExit("データ内に </script> が含まれており安全に埋め込めません。")

    with io.open(TEMPLATE, encoding="utf-8") as f:
        tpl = f.read()
    if "__DATA__" not in tpl:
        raise SystemExit("テンプレートにプレースホルダ __DATA__ が見つかりません。")

    # ページを開いたときに最新を読みに行くスプレッドシート（ID は権限がないと開けない番号で、秘密ではない）
    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", sheet_id):
        sheet_id = "__SHEET_ID__"  # 不明なら自動読み込みは無効（保存時点のデータで表示）
    html = tpl.replace('"__SHEET_ID__"', json.dumps(sheet_id)).replace("__DATA__", blob)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with io.open(OUT, "w", encoding="utf-8") as f:
        f.write(html)

    total = sum(len(d["rows"]) for d in data.values())
    print("ダッシュボードを更新しました。")
    for name in TABS:
        print(f"  {name.ljust(8)} {len(data[name]['rows']):>5} 行")
    print(f"  合計 {total} 行")
    print(f"\n出力: {OUT}")
    print("→ この HTML を Claude に『ダッシュボードを更新して』と伝えて再公開してください。")


if __name__ == "__main__":
    main()
