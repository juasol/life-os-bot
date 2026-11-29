#!/usr/bin/env python3
"""Life OS bot の健康関連データ（Googleスプレッドシート）を CSV(UTF-8) で exports/ に書き出す。

既存の sheets.py の接続（credentials.json + GOOGLE_SHEET_ID）をそのまま使う。
スプレッドシートは読み取りのみ。書き込みは一切しない。

使い方:
    python export_health_csv.py
"""

import csv
import os

from dotenv import load_dotenv

load_dotenv()  # .env の GOOGLE_SHEET_ID / GOOGLE_CREDENTIALS_JSON を読む

import sheets  # noqa: E402  （.env 読み込み後に import）

OUT_DIR = "exports"

# 健康関連のワークシート（体調ログ＋体重）
TARGETS = [
    sheets.WS_WEIGHT,   # 体重
    sheets.WS_SLEEP,    # 睡眠
    sheets.WS_STOOL,    # 便
    sheets.WS_GUT,      # 腸
    sheets.WS_MEAL,     # 食事
    sheets.WS_COFFEE,   # コーヒー
    sheets.WS_FOCUS,    # 集中
    sheets.WS_MOOD,     # 気分
]


def main() -> None:
    if sheets._connect() is None:
        raise SystemExit(
            "スプレッドシートに接続できませんでした。"
            "credentials.json と .env の GOOGLE_SHEET_ID を確認してください。"
        )

    os.makedirs(OUT_DIR, exist_ok=True)
    summary: list[tuple[str, int]] = []

    for name in TARGETS:
        ws = sheets._ws(name)
        values = ws.get_all_values() if ws is not None else []
        path = os.path.join(OUT_DIR, f"{name}.csv")
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            # utf-8-sig = BOM付き。Excelでそのまま開いても文字化けしない。
            writer = csv.writer(f)
            writer.writerows(values)
        data_rows = max(0, len(values) - 1)  # 1行目はヘッダー
        summary.append((name, data_rows))

    print(f"\n出力先: {os.path.abspath(OUT_DIR)}\n")
    print(f"  {'タブ'.ljust(8)}  データ行数")
    print(f"  {'-' * 8}  {'-' * 10}")
    for name, rows in summary:
        print(f"  {name.ljust(8)}  {rows:>6,}")
    total = sum(r for _, r in summary)
    print(f"\n合計 {total:,} 行を書き出しました。")


if __name__ == "__main__":
    main()
