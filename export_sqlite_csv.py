#!/usr/bin/env python3
"""SQLite の全テーブルをテーブルごとに CSV(UTF-8) で exports/ に書き出す。

使い方:
    python export_sqlite_csv.py <database.sqlite> [出力先ディレクトリ]

仕様:
    - 既存DBは読み取り専用（mode=ro）で開く。DBは一切変更しない。
    - 各テーブルを exports/<テーブル名>.csv に出力（UTF-8、1行目=列名）。
    - 日時などの値は変換せず、保存されているまま書き出す。
    - .schema 相当（CREATE 文一式）を exports/schema.txt に保存する。
    - 完了後、各CSVの行数と列名を一覧表示する。
"""

import csv
import os
import sqlite3
import sys


def _ro_connect(db_path: str) -> sqlite3.Connection:
    """DBを読み取り専用で開く。存在しなければ mode=ro が例外を投げる（新規作成しない）。"""
    uri = f"file:{os.path.abspath(db_path)}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _safe_filename(name: str) -> str:
    """テーブル名をファイル名に使えるよう、問題になる文字を '_' に置換する。"""
    return "".join(c if c not in '<>:"/\\|?*' else "_" for c in name)


def _cell(value) -> object:
    """CSV へ書く値を整える。None は空文字、BLOB は 16進表現にする（値は変換して保持）。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    return value


def export(db_path: str, out_dir: str = "exports") -> None:
    if not os.path.exists(db_path):
        sys.exit(f"エラー: DBファイルが見つかりません: {db_path}")

    os.makedirs(out_dir, exist_ok=True)
    conn = _ro_connect(db_path)
    try:
        cur = conn.cursor()

        # ユーザーテーブルの一覧（sqlite_ 内部表は除外）
        cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
        tables = [r[0] for r in cur.fetchall()]

        # .schema 相当（テーブル/インデックス/トリガ/ビューの CREATE 文）を保存
        schema_path = os.path.join(out_dir, "schema.txt")
        cur.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 "
            "WHEN 'trigger' THEN 2 ELSE 3 END, name"
        )
        with open(schema_path, "w", encoding="utf-8", newline="") as f:
            for (sql,) in cur.fetchall():
                f.write(sql.rstrip() + ";\n")

        # テーブルごとに CSV 出力し、行数と列名を控える
        summary: list[tuple[str, int, list[str]]] = []
        for table in tables:
            # 列名は PRAGMA から取得（識別子を安全に引用）
            cur.execute(f'PRAGMA table_info("{table}")')
            columns = [r[1] for r in cur.fetchall()]

            csv_path = os.path.join(out_dir, _safe_filename(table) + ".csv")
            rows = 0
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(columns)  # 1行目=列名
                cur.execute(f'SELECT * FROM "{table}"')
                for row in cur:  # カーソルを逐次読み（大きな表でもメモリを圧迫しない）
                    writer.writerow([_cell(v) for v in row])
                    rows += 1
            summary.append((table, rows, columns))
    finally:
        conn.close()

    # 結果一覧を表示
    print(f"\n出力先: {os.path.abspath(out_dir)}")
    print(f"スキーマ: {os.path.abspath(schema_path)}")
    if not summary:
        print("\n書き出せるユーザーテーブルはありませんでした。")
        return
    print(f"\n{len(summary)} テーブルを書き出しました:\n")
    name_w = max(len(t) for t, _, _ in summary)
    print(f"  {'テーブル'.ljust(name_w)}  {'行数':>8}  列名")
    print(f"  {'-' * name_w}  {'-' * 8}  {'-' * 20}")
    for table, rows, columns in summary:
        print(f"  {table.ljust(name_w)}  {rows:>8,}  {', '.join(columns)}")


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(
            "使い方: python export_sqlite_csv.py <database.sqlite> [出力先ディレクトリ]"
        )
    db_path = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "exports"
    export(db_path, out_dir)


if __name__ == "__main__":
    main()
