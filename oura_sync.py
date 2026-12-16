#!/usr/bin/env python3
"""Oura → Google Sheets（oura_daily）同期

直近 N 日（既定3日）を毎回取得し、日付キーで upsert する。確定遅れ（アプリ同期待ち）は
次回以降の実行で自然に上書きされる。

呼び出し元:
  - systemd timer（朝・昼）:  python oura_sync.py --retry
  - refresh_dashboard.py 冒頭: oura_sync.sync()
  - Discord Bot の /oura sync:  oura_sync.sync()（asyncio.to_thread 経由）
  - 初回バックフィル:          python oura_sync.py --days 90

エンドポイントとフィールド（Oura OpenAPI 1.43 で確認済み）:
  daily_sleep     : day, score
  daily_readiness : day, score, temperature_deviation(℃)
  sleep           : day, type, total_sleep_duration / time_in_bed / deep_sleep_duration /
                    rem_sleep_duration / light_sleep_duration / awake_time / latency（すべて秒）,
                    efficiency, bedtime_start, bedtime_end, average_hrv, lowest_heart_rate,
                    average_heart_rate
  daily_activity  : day, steps, active_calories

メイン睡眠の判定:
  type が long_sleep（3時間超）のうち total_sleep_duration 最大の1件。long_sleep が無い日はメイン無し。
  それ以外の有効な睡眠（sleep / late_nap / 2つ目以降の long_sleep）は nap_count / nap_min に集計。
  deleted（ユーザー削除）と rest（誤検出として却下）は除外。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import oura_client
from oura_client import OuraClient, OuraReauthRequired

logger = logging.getLogger("life-os-bot.oura")

JST = ZoneInfo("Asia/Tokyo")
VALID_SLEEP_TYPES = {"long_sleep", "sleep", "late_nap"}

RETRY_INTERVAL_SEC = 30 * 60
RETRY_MAX = 4


# ---------------------------------------------------------------------------
# 整形
# ---------------------------------------------------------------------------
def _min(sec) -> Optional[int]:
    """秒 → 分（0.5 は切り上げ。アプリ表示と合わせる）。

    Oura は30秒単位なので「186.5分」のような値が頻出する。Python の round() は
    0.5 を偶数側に丸める（186.5 → 186）ため、アプリ（187）と1分ずれていた。
    """
    return None if sec is None else int(sec / 60 + 0.5)


def _local_hm(ts) -> str:
    """LocalizedDateTime（例 2026-12-02T23:41:00+09:00）→ "2026-12-02 23:41"（記録時の現地時刻）。"""
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(ts)


def pick_main_sleep(periods: list[dict]) -> tuple[Optional[dict], list[dict]]:
    """その日の sleep ドキュメント群から (メイン睡眠, その他の有効睡眠) を返す。

    メイン睡眠は long_sleep（3時間超）だけから選ぶ（2026-12-16 決定・B案）。
    long_sleep が無い日はメイン無し（睡眠の列は空）とし、短い睡眠はすべて昼寝として数える。
    → 夜の睡眠が未同期・未装着の日に、昼寝が「その日の睡眠」として混ざらないようにする。
    """
    valid = [p for p in periods if p.get("type") in VALID_SLEEP_TYPES]
    if not valid:
        return None, []
    cands = [p for p in valid if p.get("type") == "long_sleep"]
    if not cands:
        return None, valid
    main = max(cands, key=lambda p: p.get("total_sleep_duration") or 0)
    return main, [p for p in valid if p is not main]


def build_rows(daily_sleep: list[dict], readiness: list[dict], sleep: list[dict],
               activity: list[dict], days: list[str], fetched_at: str) -> list[list]:
    by = lambda docs: {d.get("day"): d for d in docs}  # noqa: E731
    ds, rd, ac = by(daily_sleep), by(readiness), by(activity)
    sl: dict[str, list[dict]] = {}
    for p in sleep:
        sl.setdefault(p.get("day"), []).append(p)

    rows = []
    for day in days:
        main, others = pick_main_sleep(sl.get(day, []))
        m = main or {}
        r = rd.get(day, {})
        temp = r.get("temperature_deviation")
        if temp is None and m.get("readiness"):
            temp = (m.get("readiness") or {}).get("temperature_deviation")
        row = [
            day,
            ds.get(day, {}).get("score"),
            r.get("score"),
            _min(m.get("total_sleep_duration")),
            _min(m.get("time_in_bed")),
            m.get("efficiency"),
            _min(m.get("deep_sleep_duration")),
            _min(m.get("rem_sleep_duration")),
            _min(m.get("light_sleep_duration")),
            _min(m.get("awake_time")),
            _min(m.get("latency")),
            _local_hm(m.get("bedtime_start")),
            _local_hm(m.get("bedtime_end")),
            m.get("average_hrv"),
            m.get("lowest_heart_rate"),
            None if m.get("average_heart_rate") is None else round(m["average_heart_rate"], 1),
            None if temp is None else round(temp, 2),
            len(others) if main or others else None,
            sum(_min(p.get("total_sleep_duration")) or 0 for p in others) if others else (0 if main else None),
            ac.get(day, {}).get("steps"),
            ac.get(day, {}).get("active_calories"),
            fetched_at,
        ]
        # 日付と fetched_at 以外がすべて空なら（未同期）書かない
        if any(v not in (None, "") for v in row[1:-1]):
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 同期
# ---------------------------------------------------------------------------
def fetch(client: OuraClient, start: date, end: date) -> dict[str, list[dict]]:
    # 範囲の端の扱いは仕様に明記が無い。実測（2026-12-16）では sleep / daily_activity が
    # start_date の日の分を返さなかったため、前後1日ずつ広げて要求し、day で絞り込む。
    s, e = (start - timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()
    return {
        "daily_sleep": client.get_collection("daily_sleep", s, e),
        "daily_readiness": client.get_collection("daily_readiness", s, e),
        "sleep": client.get_collection("sleep", s, e),
        "daily_activity": client.get_collection("daily_activity", s, e),
    }


def sync(days: int = 3, *, today: Optional[date] = None, write: bool = True) -> dict:
    """直近 days 日を取得して oura_daily に upsert する。結果の要約 dict を返す。

    例外: OuraReauthRequired（再認可が必要） / OuraError / Sheets 側の例外
    """
    import sheets

    today = today or datetime.now(JST).date()
    start = today - timedelta(days=days - 1)
    day_keys = [(start + timedelta(days=i)).isoformat() for i in range(days)]

    client = OuraClient()
    raw = fetch(client, start, today)
    fetched_at = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    rows = build_rows(raw["daily_sleep"], raw["daily_readiness"], raw["sleep"],
                      raw["daily_activity"], day_keys, fetched_at)

    have_today_sleep = any(r[0] == today.isoformat() and r[3] not in (None, "") for r in rows)
    result = {
        "range": f"{day_keys[0]}〜{day_keys[-1]}",
        "fetched": {k: len(v) for k, v in raw.items()},
        "rows": len(rows),
        "today_sleep": have_today_sleep,
        "data": rows,
        "raw_sleep": raw["sleep"],
    }
    if write and rows:
        if sheets._connect() is None:
            raise RuntimeError("スプレッドシートに接続できません（GOOGLE_SHEET_ID / 認証情報）")
        result.update(sheets.upsert_by_date(sheets.WS_OURA, rows))
    logger.info("Oura 同期: %s", {k: v for k, v in result.items() if k not in ("data", "raw_sleep")})
    return result


_TYPE_JA = {"long_sleep": "メインの睡眠(3時間超)", "sleep": "短い睡眠・昼寝(3時間以下)",
            "late_nap": "夕方以降の昼寝(翌日扱い)", "deleted": "削除済み", "rest": "誤検出(却下済み)"}


def _hm(m) -> str:
    if m in (None, ""):
        return "—"
    m = int(m)
    return f"{m // 60}時間{m % 60:02d}分"


def _v(x, unit: str = "") -> str:
    return "—" if x in (None, "") else f"{x}{unit}"


def format_preview(res: dict) -> str:
    """--dry-run 用: 1日ずつ、日本語の項目名で表示する（アプリとの見比べ用）。"""
    import sheets

    H = sheets.WORKSHEETS[sheets.WS_OURA]
    periods: dict[str, list[dict]] = {}
    for p in res.get("raw_sleep", []):
        periods.setdefault(p.get("day"), []).append(p)
    out = []
    for row in res["data"]:
        r = dict(zip(H, row))
        day = r["date"]
        out += [
            "",
            f"===== {day} =====",
            f"  睡眠スコア        : {_v(r['sleep_score'])}",
            f"  Readiness         : {_v(r['readiness_score'])}",
            f"  合計睡眠時間      : {_hm(r['total_sleep_min'])}",
            f"  ベッドにいた時間  : {_hm(r['time_in_bed_min'])}",
            f"  睡眠効率          : {_v(r['efficiency'], '%')}",
            f"  深い / レム / 浅い: {_hm(r['deep_min'])} / {_hm(r['rem_min'])} / {_hm(r['light_min'])}",
            f"  目覚めていた時間  : {_hm(r['awake_min'])}",
            f"  寝つくまで        : {_v(r['latency_min'], '分')}",
            f"  就寝 → 起床       : {_v(r['bedtime_start'])} → {_v(r['bedtime_end'])}",
            f"  HRV(平均)         : {_v(r['avg_hrv'], ' ms')}",
            f"  最低心拍 / 平均心拍: {_v(r['lowest_hr'], ' bpm')} / {_v(r['avg_hr'], ' bpm')}  ※アプリと計算方法が違うためずれることがあります",
            f"  体温の差          : {_v(r['temp_deviation'], ' ℃')}",
            f"  昼寝など          : {_v(r['nap_count'], '回')}（{_hm(r['nap_min'])}）",
            f"  歩数 / 活動カロリー: {_v(r['steps'], '歩')} / {_v(r['active_calories'], ' kcal')}",
            "  この日に記録された睡眠:",
        ]
        ps = sorted(periods.get(day, []), key=lambda p: p.get("bedtime_start") or "")
        if not ps:
            out.append("    （なし。Oura アプリを開くと同期されます）")
        for p in ps:
            out.append(f"    - {_TYPE_JA.get(p.get('type'), p.get('type'))}: "
                       f"{_local_hm(p.get('bedtime_start'))} → {_local_hm(p.get('bedtime_end'))}"
                       f"（睡眠 {_hm(_min(p.get('total_sleep_duration')))}）")
    return "\n".join(out)


BACKFILL_CHUNK_DAYS = 90
BACKFILL_MAX_CHUNKS = 40          # 最大 約10年
BACKFILL_STOP_EMPTY_CHUNKS = 2    # 記録の無い区間が 2 回（約180日）続いたら終わり


def backfill_all(today: Optional[date] = None, log=print) -> dict:
    """記録が無くなるところまで、90日ずつ過去へさかのぼって取り込む。

    一度に何年分も取るとメモリの小さい VM に負担がかかるため、区間ごとに取得→書き込みする。
    リングを長く外していた期間（約180日以上）があると、そこで止まる。
    """
    end = today or datetime.now(JST).date()
    oldest, total, empty = None, 0, 0
    for _ in range(BACKFILL_MAX_CHUNKS):
        res = sync(BACKFILL_CHUNK_DAYS, today=end)
        if res["rows"]:
            empty = 0
            total += res["rows"]
            oldest = min(r[0] for r in res["data"])
            log(f"  {summarize(res).split(' / 今朝')[0]}")
        else:
            empty += 1
            log(f"  {res['range']} 記録なし")
            if empty >= BACKFILL_STOP_EMPTY_CHUNKS:
                break
        end = end - timedelta(days=BACKFILL_CHUNK_DAYS)
    return {"oldest": oldest, "days": total}


def summarize(res: dict) -> str:
    parts = [f"{res['range']} 取得{res['rows']}日分"]
    if "appended" in res:
        parts.append(f"追加{res['appended']}・更新{res['updated']}・変化なし{res['unchanged']}")
    if not res.get("today_sleep"):
        parts.append("今朝の睡眠は未同期（Ouraアプリを開くと反映されます）")
    return " / ".join(parts)


# ---------------------------------------------------------------------------
# 失敗通知（systemd timer から実行されたとき用。Bot 外なので Webhook で送る）
# ---------------------------------------------------------------------------
def notify_discord(text: str) -> None:
    url = os.environ.get("OURA_ALERT_WEBHOOK_URL", "").strip()
    if not url:
        logger.warning("OURA_ALERT_WEBHOOK_URL 未設定のため通知をスキップ: %s", text)
        return
    body = json.dumps({"content": text[:1900]}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": oura_client.user_agent(),
    })
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as e:  # noqa: BLE001
        logger.warning("Discord 通知に失敗: %s", type(e).__name__)


def failure_message(e: Exception) -> str:
    if isinstance(e, OuraReauthRequired):
        return ("⚠️ Oura 同期失敗：**再認可が必要です**。手元PCで `python oura_auth_init.py` を実行し、"
                f"oura_token.json を VM に置き直してください。（{e}）")
    return f"⚠️ Oura 同期失敗：{type(e).__name__}: {e}"


def main() -> int:
    from dotenv import load_dotenv

    os.chdir(os.path.dirname(os.path.abspath(__file__)))  # credentials.json の相対パス解決
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Oura → oura_daily 同期")
    ap.add_argument("--days", type=int, default=3, help="取得日数（初回バックフィルは 90 など）")
    ap.add_argument("--retry", action="store_true",
                    help=f"今日の睡眠が未同期なら {RETRY_INTERVAL_SEC // 60} 分おきに最大 {RETRY_MAX} 回再取得")
    ap.add_argument("--dry-run", action="store_true", help="Sheets に書かず、整形結果を表示")
    ap.add_argument("--backfill-all", action="store_true",
                    help="記録が無くなるところまで90日ずつさかのぼって取り込む（初回のみ）")
    a = ap.parse_args()

    try:
        if a.backfill_all:
            print("さかのぼって取り込みます（90日ずつ。数分かかることがあります）")
            r = backfill_all()
            print(f"完了：いちばん古い記録は {r['oldest'] or 'なし'}（記録のあった日 合計 {r['days']} 日）")
            return 0
        for attempt in range(RETRY_MAX + 1):
            res = sync(a.days, write=not a.dry_run)
            print(summarize(res))
            if not a.retry or res["today_sleep"] or attempt == RETRY_MAX:
                break
            logger.info("今日の睡眠が未同期。%d 分後に再取得します（%d/%d）",
                        RETRY_INTERVAL_SEC // 60, attempt + 1, RETRY_MAX)
            time.sleep(RETRY_INTERVAL_SEC)
        if a.dry_run:
            print(format_preview(res))
            print("\n（--dry-run: スプレッドシートには書き込んでいません）")
        return 0
    except Exception as e:  # noqa: BLE001
        logger.exception("Oura 同期に失敗")
        if not a.dry_run:  # 確認用の実行では Discord に通知しない
            notify_discord(failure_message(e))
        return 2 if isinstance(e, OuraReauthRequired) else 1


if __name__ == "__main__":
    sys.exit(main())
