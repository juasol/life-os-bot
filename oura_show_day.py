#!/usr/bin/env python3
"""Oura API が返した1日分の「睡眠スコア」と、その内訳（contributors）を表示する。

シートの値がアプリと違うように見えるとき、Oura 側の値なのか取り込みの問題なのかを確かめる用。
トークンの中身は表示しない。

使い方（Bot のサーバーで）:
    python3 oura_show_day.py 2026-12-13
"""
from __future__ import annotations

import datetime as dt
import sys

from dotenv import load_dotenv

load_dotenv()

from oura_client import OuraClient  # noqa: E402

LABEL = {
    "deep_sleep": "深い睡眠", "efficiency": "睡眠効率", "latency": "寝つき",
    "rem_sleep": "レム睡眠", "restfulness": "安らかさ", "timing": "タイミング",
    "total_sleep": "合計睡眠",
}


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("使い方: python3 oura_show_day.py YYYY-MM-DD")
    day = dt.date.fromisoformat(sys.argv[1])
    c = OuraClient()
    s, e = (day - dt.timedelta(days=1)).isoformat(), (day + dt.timedelta(days=1)).isoformat()
    for r in c.get_collection("daily_sleep", s, e):
        if r.get("day") != day.isoformat():
            continue
        print(f"{day} の睡眠スコア（Oura API）: {r.get('score')}")
        for k, v in (r.get("contributors") or {}).items():
            print(f"  {LABEL.get(k, k):<8}: {v}")
    print("睡眠の区間:")
    for r in c.get_collection("sleep", s, e):
        if r.get("day") != day.isoformat():
            continue
        print(f"  {r.get('type'):<10} {r.get('bedtime_start', '')[:16]} 〜 {r.get('bedtime_end', '')[:16]}"
              f"  睡眠 {round((r.get('total_sleep_duration') or 0) / 60)}分")


if __name__ == "__main__":
    main()
