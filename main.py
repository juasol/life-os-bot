"""life-os-bot — 個人用の人生管理 Discord BOT

チャンネル名で機能を振り分ける。スプレッドシート連携は sheets.py（現在スタブ）に委譲。

必要な環境変数:
    DISCORD_TOKEN      Discord BOT トークン
    ANTHROPIC_API_KEY  Claude API キー
    GOOGLE_SHEET_ID    スプレッドシート ID（シート連携実装後に使用）
"""

import asyncio
import base64
import calendar
import json
import logging
import os
import re
import sys
import tempfile
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiohttp
import discord
from anthropic import AsyncAnthropic
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

import sheets

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
load_dotenv()

DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID")  # シート連携実装後に使用

# Claude モデル（用途に応じて使い分け。コスト節約のため単純処理は FAST=Haiku）
#   FAST  : Haiku 4.5   ($1/$5 per 1M)  … 抽出・分類・短文生成
#   SMART : Sonnet 4.6  ($3/$15 per 1M) … 品質重視の文章・複雑な推論・tool use
MODEL_FAST = os.environ.get("CLAUDE_MODEL_FAST", "claude-haiku-4-5")
MODEL_SMART = os.environ.get("CLAUDE_MODEL_SMART", "claude-sonnet-4-6")

JST = ZoneInfo("Asia/Tokyo")

# 多重起動防止用 PID ファイル（Windows でも動くよう OS の一時ディレクトリを使う）
PID_FILE = os.path.join(tempfile.gettempdir(), "life-os-bot.pid")

# チャンネル名 → 機能のマッピング（.env の CHANNEL_* で上書き可能。未設定なら既定値）
CH_WEIGHT = os.environ.get("CHANNEL_WEIGHT", "体重")
CH_TODO = os.environ.get("CHANNEL_TODO", "今日やること")
CH_REVIEW = os.environ.get("CHANNEL_REVIEW", "振り返り")
CH_MONEY = os.environ.get("CHANNEL_MONEY", "お金")
CH_IDEA = os.environ.get("CHANNEL_IDEA", "アイデア")
CH_ARTICLE = os.environ.get("CHANNEL_ARTICLE", "気になる記事")
CH_ASSISTANT = os.environ.get("CHANNEL_ASSISTANT", "AI秘書")
CH_REPORT = os.environ.get("CHANNEL_REPORT", "レポート")
CH_PROFILE = os.environ.get("CHANNEL_PROFILE", "プロフィール")
CH_HABIT = os.environ.get("CHANNEL_HABIT", "習慣")
# 健康トラッカー
CH_SLEEP = os.environ.get("CHANNEL_SLEEP", "睡眠")
CH_STOOL = os.environ.get("CHANNEL_STOOL", "便")
CH_GUT = os.environ.get("CHANNEL_GUT", "腸")
CH_MEAL = os.environ.get("CHANNEL_MEAL", "食事")
CH_COFFEE = os.environ.get("CHANNEL_COFFEE", "コーヒー")
CH_FOCUS = os.environ.get("CHANNEL_FOCUS", "集中")
CH_MOOD = os.environ.get("CHANNEL_MOOD", "気分")

# BOT が自動で話しかけるチャンネル（ユーザー入力を処理する／しないは別途分岐）
AUTO_POST_CHANNELS = {CH_WEIGHT, CH_TODO, CH_REVIEW}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler("bot.log", encoding="utf-8"),  # bot.log に出力
        logging.StreamHandler(),                            # コンソールにも出力
    ],
)
logger = logging.getLogger("life-os-bot")

# ---------------------------------------------------------------------------
# クライアント初期化
# ---------------------------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True  # メッセージ本文を読むために必須
intents.reactions = True  # ✅ リアクション検知のために有効化
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)  # スラッシュコマンド（/oura sync）

claude = AsyncAnthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None


# ---------------------------------------------------------------------------
# ユーティリティ
# ---------------------------------------------------------------------------
def find_channels_by_name(name: str) -> list[discord.TextChannel]:
    """全ギルドから指定名のテキストチャンネルを探す。

    Discord はチャンネル名のラテン文字を小文字化する（例: "AI秘書" → "ai秘書"）ため、
    大文字小文字を無視して比較する。
    """
    target = name.lower()
    found = []
    for guild in client.guilds:
        for channel in guild.text_channels:
            if channel.name.lower() == target:
                found.append(channel)
    return found


async def download_attachment(attachment: discord.Attachment) -> tuple[bytes, str]:
    """添付ファイルをダウンロードし、(バイト列, media_type) を返す。"""
    data = await attachment.read()
    media_type = attachment.content_type or "image/png"
    # content_type に charset などが付く場合があるので前半だけ使う
    media_type = media_type.split(";")[0].strip()
    return data, media_type


async def claude_text(prompt: str, system: str | None = None, max_tokens: int = 1024,
                      model: str | None = None) -> str:
    """Claude にテキストプロンプトを投げて返答テキストを得る。model 未指定なら FAST。"""
    if claude is None:
        return "（ANTHROPIC_API_KEY が未設定のため Claude を呼び出せません）"
    kwargs = {
        "model": model or MODEL_FAST,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        kwargs["system"] = system
    resp = await claude.messages.create(**kwargs)
    return "".join(block.text for block in resp.content if block.type == "text").strip()


async def claude_vision(image_bytes: bytes, media_type: str, prompt: str,
                        max_tokens: int = 1024, model: str | None = None) -> str:
    """画像 + プロンプトを Claude に投げて返答テキストを得る。model 未指定なら FAST。"""
    if claude is None:
        return "（ANTHROPIC_API_KEY が未設定のため Claude を呼び出せません）"
    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    resp = await claude.messages.create(
        model=model or MODEL_FAST,
        max_tokens=max_tokens,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                },
                {"type": "text", "text": prompt},
            ],
        }],
    )
    return "".join(block.text for block in resp.content if block.type == "text").strip()


def _extract_json(s: str) -> str:
    """文字列中から最初の { ... } までを取り出す（コードフェンス対策）。"""
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        return s[start:end + 1]
    return s


async def format_idea(text: str) -> dict:
    """アイデアのテキストを Claude で整形し、title/category/content の dict を返す。

    パース失敗時は {"title": text[:20], "category": "その他", "content": text} を返す。
    """
    fallback = {"title": text[:20], "category": "その他", "content": text}
    if claude is None:
        return fallback

    prompt = (
        "次のアイデアのメモを整理し、JSON だけを出力してください（前後に説明文は不要）。\n"
        "形式:\n"
        "{\n"
        '  "title": "アイデアを一言で表すタイトル（20字以内）",\n'
        '  "category": "ビジネス / 生活改善 / 趣味・創作 / 学び / その他 のいずれか",\n'
        '  "content": "アイデアの内容を整理・補足した文章（箇条書き可、元の意図を保ちつつ読みやすく）"\n'
        "}\n\n"
        f"メモ:\n{text}"
    )
    try:
        raw = await claude_text(prompt)
        data = json.loads(_extract_json(raw))
        return {
            "title": (str(data.get("title")).strip() or text[:20]) if data.get("title") else text[:20],
            "category": (str(data.get("category")).strip() or "その他") if data.get("category") else "その他",
            "content": (str(data.get("content")).strip() or text) if data.get("content") else text,
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("format_idea のJSONパースに失敗、フォールバックします: %s", e)
        return fallback


# ---------------------------------------------------------------------------
# スケジュール送信（JST 7:00 / 22:00）
# ---------------------------------------------------------------------------
@tasks.loop(time=time(hour=7, minute=0, tzinfo=JST))
async def morning_post():
    today_str = datetime.now(JST).strftime("%Y-%m-%d")
    key = f"morning-{today_str}"
    if key in _fired_today:
        return
    _fired_today.add(key)
    logger.info("朝の定期投稿を実行")

    # 体重チャンネル
    for ch in find_channels_by_name(CH_WEIGHT):
        await ch.send("おはようございます！今日の体重を教えてください")

    # 今日やることチャンネル（AI生成のパーソナライズ挨拶）
    tasks_list = sheets.get_incomplete_tasks()
    today = date.today()
    yesterday = today - timedelta(days=1)

    # 1) 直近1週間（8日分）の体重変化＝最初と最後の差
    weight_change = None
    weight_rows = sheets._rows_by_period(sheets.WS_WEIGHT, today - timedelta(days=7), today)
    if len(weight_rows) >= 2:
        weight_rows.sort(key=lambda r: sheets._parse_date(r[0]) or date.min)
        try:
            weight_change = round(float(weight_rows[-1][1]) - float(weight_rows[0][1]), 1)
        except (IndexError, ValueError):
            weight_change = None

    # 2) 昨日の振り返り
    diary_entries = sheets.get_diary_by_period(yesterday, yesterday)
    yesterday_diary = "\n".join(e["content"] for e in diary_entries if e.get("content")) or None

    # 3) 昨日保存した記事の数
    yesterday_articles = len(sheets._rows_by_period(sheets.WS_ARTICLE, yesterday, yesterday))

    # 4) コンテキストにまとめて挨拶を生成
    context = {
        "weight_change": weight_change,
        "yesterday_diary": yesterday_diary,
        "yesterday_articles": yesterday_articles,
    }
    greeting = await generate_morning_greeting(tasks_list, context, profile=_profile_cache)

    # 5) 今日やることチャンネルに送信
    for ch in find_channels_by_name(CH_TODO):
        await ch.send(greeting)


@tasks.loop(time=time(hour=22, minute=0, tzinfo=JST))
async def night_post():
    today_str = datetime.now(JST).strftime("%Y-%m-%d")
    key = f"night-{today_str}"
    if key in _fired_today:
        return
    _fired_today.add(key)
    logger.info("夜の定期投稿を実行")
    for ch in find_channels_by_name(CH_REVIEW):
        await ch.send("今日はどんな1日でしたか？記録を取るので雑談ベースで教えてください")


@tasks.loop(time=time(hour=21, minute=0, tzinfo=JST))
async def monthly_report_post():
    # 毎日21時に起動し、その日が月末日のときだけレポートを送る
    now = datetime.now(JST)
    last_day = calendar.monthrange(now.year, now.month)[1]
    if now.day != last_day:
        return
    key = f"monthly-{now.year}-{now.month}"
    if key in _fired_today:
        return
    _fired_today.add(key)
    logger.info("月末レポートを実行: %d年%d月", now.year, now.month)
    await send_monthly_report(now.year, now.month)
    # 体調ログの月次レポートも同時に送る
    start, end = sheets._month_range(now.year, now.month)
    await send_health_report(start, end, f"{now.year}年{now.month}月")


@tasks.loop(time=time(hour=21, minute=0, tzinfo=JST))
async def weekly_habit_report_post():
    # 毎日21時に起動し、日曜日のときだけ直近7日間の習慣レポートを送る
    now = datetime.now(JST)
    if now.weekday() != 6:  # 0=月 ... 6=日
        return
    key = f"habit-{now.strftime('%Y-%m-%d')}"
    if key in _fired_today:
        return
    _fired_today.add(key)
    logger.info("週次の習慣レポートを実行")
    start = (now - timedelta(days=6)).date()  # 今日を含む直近7日間
    stats = sheets.get_habit_stats(start, now.date())
    report = await generate_habit_report(stats, "直近7日間", 7)
    for ch in find_channels_by_name(CH_HABIT):
        await ch.send(report)


@tasks.loop(time=time(hour=21, minute=0, tzinfo=JST))
async def weekly_health_report_post():
    # 毎日21時に起動し、日曜日のときだけ直近7日間の体調レポートを送る
    now = datetime.now(JST)
    if now.weekday() != 6:  # 0=月 ... 6=日
        return
    key = f"health-{now.strftime('%Y-%m-%d')}"
    if key in _fired_today:
        return
    _fired_today.add(key)
    logger.info("週次の体調レポートを実行")
    start = (now - timedelta(days=6)).date()  # 今日を含む直近7日間
    await send_health_report(start, now.date(), "直近7日間")


@morning_post.before_loop
@night_post.before_loop
@monthly_report_post.before_loop
@weekly_habit_report_post.before_loop
@weekly_health_report_post.before_loop
async def _before_scheduled():
    await client.wait_until_ready()


# ---------------------------------------------------------------------------
# 各チャンネルのハンドラ
# ---------------------------------------------------------------------------
async def handle_weight(message: discord.Message):
    # 画像が添付されていれば Claude のビジョンで数値を読み取る
    images = [a for a in message.attachments
              if (a.content_type or "").startswith("image/")]
    if images:
        data, media_type = await download_attachment(images[0])
        result = await claude_vision(
            data, media_type,
            "この画像（体重計の表示やスクリーンショット）から体重の数値だけを読み取り、"
            "kg 単位の数字のみを返してください。例: 65.2  数値が読み取れない場合は "
            "'不明' とだけ返してください。",
        )
        value = _parse_weight(result)
        if value is None:
            await message.reply(f"画像から体重を読み取れませんでした（読み取り結果: {result}）")
            return
        sheets.add_weight(value)
        await message.reply(f"体重 {value}kg を記録しました")
        return

    # テキストの数値
    value = _parse_weight(message.content)
    if value is not None:
        sheets.add_weight(value)
        await message.reply(f"体重 {value}kg を記録しました")
    else:
        await message.reply("体重の数値（例: 65.2）または画像を送ってください")


def _parse_weight(text: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    if not m:
        return None
    try:
        v = float(m.group())
    except ValueError:
        return None
    # 妥当な体重レンジでフィルタ（誤読防止）
    if 20.0 <= v <= 300.0:
        return v
    return None


def _is_junk_task(t: str) -> bool:
    """Claude が「タスクなし」の意味で返すプレースホルダー文字列かを判定する。"""
    norm = (t or "").strip().strip("（）()【】[]「」『』 　").strip().lower()
    return norm in {
        "", "なし", "無し", "空行", "タスクなし", "特になし", "特に無し",
        "none", "n/a", "na", "-",
    }


def _parse_leading_date(text: str):
    """メッセージ先頭の日付を解釈し (date, 残り本文) を返す。日付が無ければ (None, text)。

    対応: "YYYY-MM-DD" / "YYYY/MM/DD" / "M/D" / "M月D日"（先頭のみ）。
    年を省略した場合は当年。ただし当年だと未来日になる場合は前年とみなす。
    """
    t = (text or "").lstrip()

    # 年あり: YYYY-MM-DD / YYYY/MM/DD
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ \t　]*(.*)$", t, re.DOTALL)
    if m:
        try:
            d = date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None, text
        rest = m[4].strip()
        return (d, rest) if rest else (None, text)

    # 年なし: M/D または M月D日
    m = re.match(r"^(\d{1,2})[/月](\d{1,2})日?[ \t　]*(.*)$", t, re.DOTALL)
    if m:
        today = datetime.now(JST).date()
        try:
            d = date(today.year, int(m[1]), int(m[2]))
        except ValueError:
            return None, text
        if d > today:  # 当年だと未来 → 前年の同日とみなす
            try:
                d = date(today.year - 1, int(m[1]), int(m[2]))
            except ValueError:
                return None, text
        rest = m[3].strip()
        return (d, rest) if rest else (None, text)

    return None, text


async def handle_review(message: discord.Message):
    """通常モードの振り返り：送られた文章をそのまま記録して締める。"""
    raw = message.content.strip()
    if not raw:
        return

    # 先頭に日付があれば、その日付の振り返りとして記録（例: "6/18 ..." / "2026-06-15 ..."）
    entry_date, text = _parse_leading_date(raw)
    if not text:  # 日付だけで本文が無い場合は通常扱い
        entry_date, text = None, raw

    await _finalize_review(message, text, entry_date)


async def _finalize_review(message: discord.Message, text: str, entry_date=None):
    """日記記録 → タスク抽出 → バックログ提示 → note/X案内、をまとめて行う。

    通常モード・対話モードの両方から呼ばれる共通の締め処理。
    """
    when = datetime(entry_date.year, entry_date.month, entry_date.day) if entry_date else None
    # 日記として記録
    sheets.add_diary(text, when=when)

    # 明日のタスクに相当する内容を抽出 → バックログ（実行予定日なし）で追加
    extracted = await claude_text(
        f"以下は今日の振り返りの文章です。この中から『明日やるべきタスク』に相当する"
        f"具体的な行動だけを抽出してください。タスクが複数あれば1行に1つずつ。"
        f"タスクが1つも無ければ、何も書かず NONE とだけ返してください。"
        f"『空行』『タスクなし』などのプレースホルダー文字は絶対に書かないでください。"
        f"前置きや説明も不要です。\n\n"
        f"---\n{text}\n---",
    )
    if extracted.strip().upper() != "NONE":
        for line in extracted.splitlines():
            t = line.strip().lstrip("・-*0123456789.)　 ").strip()
            if t and not _is_junk_task(t):
                sheets.add_task(t)  # scheduled_date なし＝バックログ

    # 記録の確認メッセージ（過去日付ならその日付を明示）
    confirm = (f"📅 {entry_date.strftime('%Y-%m-%d')} の振り返りとして記録しました。"
               if entry_date else "記録しました")

    # バックログを取得し、明日やるものを番号で選んでもらう
    backlog = sheets.get_backlog_tasks()
    if backlog:
        body = "\n".join(f"{i + 1}. {b['content']}" for i, b in enumerate(backlog))
        reply_text = (
            f"{confirm}\n\n"
            f"📋 バックログに {len(backlog)} 件あります：\n"
            f"{body}\n\n"
            "明日やるものを番号で返信してください（例: 1,2）\n"
            "なければ「なし」と返信してください。"
        )
    else:
        reply_text = confirm

    # note記事・Xポスト生成の案内を末尾に付ける
    reply_text += (
        "\n\n──────────────\n"
        f"{NOTE_EMOJI} note記事を作る　{X_EMOJI} Xポストを作る"
    )
    sent = await message.reply(reply_text)

    if backlog:
        pending_task_selections[message.channel.id] = backlog

    # 📝 / 🐦 リアクションで note記事 / Xポストを生成できるよう登録
    pending_content_generations[sent.id] = text
    for emoji in (NOTE_EMOJI, X_EMOJI):
        try:
            await sent.add_reaction(emoji)
        except discord.HTTPException as e:
            logger.warning("リアクション付与に失敗: %s", e)


# ---------------------------------------------------------------------------
# 振り返り：対話（ヒアリング）モード
# ---------------------------------------------------------------------------
REVIEW_DIALOG_SYSTEM = (
    "あなたは1日の振り返りをやさしく聞き出すインタビュアーです。"
    "ユーザーの1日について、共感しながら1回につき1つだけ短い質問を返してください。"
    "気分・出来事・学び・明日やりたいこと などを自然に引き出します。"
    "2〜4往復して十分に聞けたと判断したら、それ以上質問せず、1行目に必ず [[まとめ]] とだけ書き、"
    "続けて会話全体を一人称の自然な日記としてまとめてください。前置きや説明は不要です。"
)
MAX_REVIEW_DIALOG_TURNS = 6


async def _claude_chat(system: str, messages: list[dict], model: str | None = None,
                       max_tokens: int = 1024) -> str:
    """会話履歴つきで Claude を呼び、返答テキストを得る。"""
    if claude is None:
        return ""
    resp = await claude.messages.create(
        model=model or MODEL_FAST, max_tokens=max_tokens,
        system=system, messages=messages,
    )
    return "".join(b.text for b in resp.content if b.type == "text").strip()


async def start_review_dialog(message: discord.Message):
    text = message.content.strip()
    if not text:
        return
    if claude is None:  # APIが無ければ対話できないので通常処理
        await handle_review(message)
        return
    _review_dialogs[message.channel.id] = [{"role": "user", "content": text}]
    await _run_review_dialog_turn(message)


async def continue_review_dialog(message: discord.Message):
    hist = _review_dialogs.get(message.channel.id)
    if hist is None:
        await handle_review(message)
        return
    hist.append({"role": "user", "content": message.content.strip()})
    await _run_review_dialog_turn(message)


async def _run_review_dialog_turn(message: discord.Message):
    cid = message.channel.id
    hist = _review_dialogs.get(cid, [])
    user_turns = sum(1 for m in hist if m["role"] == "user")

    async with message.channel.typing():
        # 長引いたら会話全体を日記化して自動で締める
        if user_turns >= MAX_REVIEW_DIALOG_TURNS:
            transcript = "\n".join(
                f'{"あなた" if m["role"] == "user" else "AI"}: {m["content"]}' for m in hist
            )
            diary = await claude_text(
                "次の振り返り会話を、一人称の自然な日記にまとめてください。前置きは不要です。\n\n"
                + transcript,
                model=MODEL_SMART, max_tokens=1024,
            )
            _review_dialogs.pop(cid, None)
            await _finalize_review(message, diary or transcript)
            return

        resp_text = await _claude_chat(REVIEW_DIALOG_SYSTEM, hist, model=MODEL_SMART, max_tokens=1024)

    if "[[まとめ]]" in resp_text:
        # AIが締めると判断 → 日記を確定
        diary = resp_text.split("[[まとめ]]", 1)[1].strip()
        _review_dialogs.pop(cid, None)
        if not diary:
            diary = "\n".join(m["content"] for m in hist if m["role"] == "user")
        await _finalize_review(message, diary)
    else:
        # まだ聞き取り中 → 質問を返して継続
        hist.append({"role": "assistant", "content": resp_text})
        _review_dialogs[cid] = hist[-16:]  # 履歴を制限
        await message.reply(resp_text or "…もう少し聞かせてください。")


async def dispatch_review(message: discord.Message):
    """振り返りチャンネルの入力を、モード切替／番号選択／対話／通常に振り分ける。"""
    text = message.content.strip()
    cid = message.channel.id

    # モード切替キーワード（継続。設定はシートに保存）
    if text in ("対話", "対話モード", "ヒアリング", "対話形式"):
        _set_review_style("dialog")
        await message.reply(
            "🗣️ 対話モードに切り替えました。次の振り返りから、こちらが質問しながら深掘りします。"
            "（「通常」で戻せます）"
        )
        return
    if text in ("通常", "通常モード", "シンプル", "これまで通り", "これまで同様"):
        _set_review_style("simple")
        await message.reply(
            "📝 通常モードに切り替えました。送った文章をそのまま記録します。（「対話」で対話モードに）"
        )
        return

    # 番号選択待ち（バックログの明日タスク選択）
    if cid in pending_task_selections:
        if _looks_like_selection(text):
            await handle_task_selection(message)
            return
        pending_task_selections.pop(cid, None)  # 選択以外は新しい振り返りとして続行

    # 対話進行中なら継続
    if cid in _review_dialogs:
        await continue_review_dialog(message)
        return

    # 新規：モードに応じて開始
    if _review_style == "dialog":
        await start_review_dialog(message)
    else:
        await handle_review(message)


def _set_review_style(style: str) -> None:
    global _review_style
    _review_style = style
    try:
        sheets.set_setting("review_style", style)
    except Exception as e:  # noqa: BLE001
        logger.warning("振り返りスタイルの保存に失敗: %s", e)


async def handle_task_selection(message: discord.Message):
    """振り返り後、番号で選ばれたバックログを翌日のタスクに設定する。"""
    backlog = pending_task_selections.pop(message.channel.id, None)
    if backlog is None:
        return

    text = message.content.strip()
    if text in ("なし", "ナシ", "無し", "0"):
        await message.reply("了解です！")
        return

    # カンマ・スペース・読点で分割
    parts = re.split(r"[,\s、，]+", text)
    rows: list[int] = []
    names: list[str] = []
    seen: set[int] = set()
    for p in parts:
        p = p.strip()
        if not p.isdigit():
            continue
        idx = int(p) - 1
        if 0 <= idx < len(backlog) and idx not in seen:
            seen.add(idx)
            rows.append(backlog[idx]["row"])
            names.append(backlog[idx]["content"])

    if not rows:
        # 有効な番号が無ければ選択待ちを維持して再入力を促す
        pending_task_selections[message.channel.id] = backlog
        await message.reply("番号が読み取れませんでした。例: 1,2 のように返信してください（なければ「なし」）。")
        return

    tomorrow = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    sheets.schedule_tasks(rows, tomorrow)
    body = "\n".join(f"・{n}" for n in names)
    await message.reply(f"✅ 明日のタスクに設定しました！\n{body}")


async def handle_money(message: discord.Message):
    images = [a for a in message.attachments
              if (a.content_type or "").startswith("image/")]

    text = message.content.strip()

    today_str = datetime.now(JST).strftime("%Y-%m-%d")
    instruction = (
        "支出の情報から『金額（整数の円）』『ジャンル』『備考』『負担者』『日付』を抽出してください。"
        "ジャンルは 食費 / 日用品 / 交通費 / 交際費 / 娯楽 / 医療 / 衣服 / 住居 / 通信 / その他 "
        "から最も近いものを1つ選んでください。備考は店名や品目など簡潔に。"
        "負担者は、家計・家族共用・世帯の支出（家賃/光熱費/日用品のまとめ買い/家族の外食 など、"
        "または文中に『家』『家用』『家族』『共用』等がある）なら『家』、"
        "それ以外（本人個人の支出）やどちらとも判断できない場合は『自分』としてください。"
        f"日付はレシートや明細に印字された支払日を YYYY-MM-DD 形式で。今日は {today_str} です。"
        "年が印字されていなければ最も自然な直近の年を補ってください。"
        "日付が読み取れない場合のみ『不明』としてください。"
        "必ず次の形式の1行だけで返してください: 金額|ジャンル|備考|負担者|日付  "
        f"例: 1200|食費|ランチ|自分|{today_str}  例: 8000|住居|電気代|家|2026-10-15  "
        "読み取れない場合は: 0|その他|不明|自分|不明"
    )

    if images:
        data, media_type = await download_attachment(images[0])
        hint = f"\n\nユーザーのメモ（負担者・日付の判断に使う）: {text}" if text else ""
        result = await claude_vision(
            data, media_type,
            "この画像はレシートまたは支払いのスクリーンショットです。" + instruction + hint,
        )
    else:
        if not text:
            await message.reply("支出の内容（テキストまたは画像）を送ってください")
            return
        result = await claude_text(f"次の支出メモから情報を抽出してください。{instruction}\n\n{text}")

    amount, genre, note, payer, date_str = _parse_expense(result)
    if amount is None:
        await message.reply(f"金額を読み取れませんでした（解析結果: {result}）")
        return
    when = _resolve_expense_date(date_str)
    eff_date = (when or datetime.now(JST)).strftime("%Y-%m-%d")
    sheets.add_expense(amount, genre, note, payer=payer, when=when)
    detail = " / ".join(x for x in (genre, note) if x)
    await message.reply(f"記録しました（{eff_date} / [{payer}] {amount:,}円 / {detail}）")


def _parse_expense(result: str) -> tuple[int | None, str, str, str, str]:
    line = (result or "").strip().splitlines()[0] if result.strip() else ""
    if "|" not in line:
        return None, "", "", "自分", ""
    fields = [f.strip() for f in line.split("|")]
    amount_str = fields[0] if len(fields) > 0 else ""
    genre = fields[1] if len(fields) > 1 else ""
    note = fields[2] if len(fields) > 2 else ""
    payer = fields[3] if len(fields) > 3 else ""
    date_str = fields[4] if len(fields) > 4 else ""
    payer = "家" if payer == "家" else "自分"  # 想定外の値は自分に寄せる
    digits = re.sub(r"[^\d]", "", amount_str)
    if not digits or int(digits) == 0:
        return None, genre, note, payer, date_str
    return int(digits), genre or "その他", note or "不明", payer, date_str


def _resolve_expense_date(date_str: str) -> datetime | None:
    """抽出した日付文字列を datetime に変換する。

    読み取れない／未来日（OCR誤読など）の場合は None を返し、呼び出し側で今日扱いにする。
    """
    try:
        d = datetime.strptime((date_str or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None
    if d.date() > datetime.now(JST).date():  # 未来日付は今日に寄せる
        return None
    return d


async def handle_idea(message: discord.Message):
    text = message.content.strip()
    if not text:
        await message.reply("アイデアの内容を送ってください")
        return

    result = await format_idea(text)
    title = result["title"]
    category = result["category"]
    content = result["content"]

    sheets.add_idea(title, category, content)

    reply = (
        "💡 記録しました！\n\n"
        f"**{title}**\n"
        f"カテゴリ：{category}\n\n"
        f"{content}\n\n"
        "──────────────\n"
        "📋 タスクに追加しますか？ → ✅を押してください"
    )
    sent = await message.reply(reply)
    # ✅ が押されたときにタスク化できるよう、返信メッセージ(reply.id)とタイトルを紐付ける
    pending_idea_tasks[sent.id] = title
    try:
        await sent.add_reaction(TASK_EMOJI)
    except discord.HTTPException as e:
        logger.warning("リアクション付与に失敗: %s", e)


async def handle_article(message: discord.Message):
    url = _extract_url(message.content)
    if not url:
        await message.reply("記事の URL を送ってください")
        return

    title, page_text = await fetch_page(url)
    if page_text is None:
        await message.reply(f"ページを取得できませんでした: {url}")
        return

    summary = await claude_text(
        f"次の記事を日本語で3〜5行に要約してください。要点を箇条書きで。\n\n"
        f"タイトル: {title}\n\n本文:\n{page_text[:6000]}",
        model=MODEL_SMART,
    )
    sheets.add_article(url, summary)
    await message.reply(f"【{title}】\n{summary}")


def _extract_url(text: str) -> str | None:
    m = re.search(r"https?://\S+", text or "")
    return m.group() if m else None


async def fetch_page(url: str) -> tuple[str, str | None]:
    """URL からタイトルと本文テキストを取得する。"""
    headers = {"User-Agent": "Mozilla/5.0 (life-os-bot)"}
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                resp.raise_for_status()
                html = await resp.text()
    except Exception as e:  # noqa: BLE001
        logger.warning("ページ取得失敗 %s: %s", url, e)
        return url, None

    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else url
    # スクリプト・スタイルを除去して本文テキストを抽出
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = " ".join(soup.get_text(separator=" ").split())
    return title, text


SECRETARY_SYSTEM = (
    "あなたは個人用の人生管理AIアシスタントです。\n"
    "ユーザーのスプレッドシートデータを参照・編集できます。\n"
    "質問に答えるだけでなく、データの追加・修正もツールを使って実行してください。"
)

# Claude に見せるツール定義（名前はツール名、内部で sheets の各関数にディスパッチ）
SECRETARY_TOOLS = [
    {
        "name": "record_expense",
        "description": "支出を家計簿に新規追加する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "amount": {"type": "integer", "description": "金額（円）"},
                "category": {"type": "string", "description": "ジャンル（食費/日用品/交通費/交際費/娯楽/医療/衣服/住居/通信/その他 など）"},
                "description": {"type": "string", "description": "備考（店名や品目）"},
                "payer": {"type": "string", "enum": ["自分", "家"], "description": "負担者。家計・家族共用の支出なら『家』、本人個人の支出なら『自分』（省略時は自分）"},
                "date": {"type": "string", "description": "日付 YYYY-MM-DD（省略時は今日）"},
            },
            "required": ["amount", "category", "description"],
        },
    },
    {
        "name": "update_expense",
        "description": "既存の支出を修正する。日付と現在の備考で対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "対象支出の日付 YYYY-MM-DD"},
                "current_description": {"type": "string", "description": "対象支出の現在の備考（D列）"},
                "amount": {"type": "integer", "description": "新しい金額（円）"},
                "category": {"type": "string", "description": "新しいジャンル"},
                "description": {"type": "string", "description": "新しい備考"},
            },
            "required": ["date", "current_description", "amount", "category", "description"],
        },
    },
    {
        "name": "delete_expense",
        "description": "支出を削除する。日付と備考で対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "対象支出の日付 YYYY-MM-DD"},
                "description": {"type": "string", "description": "対象支出の備考（D列）"},
            },
            "required": ["date", "description"],
        },
    },
    {
        "name": "add_task",
        "description": "タスクをバックログ（実行予定日なし）に追加する。",
        "input_schema": {
            "type": "object",
            "properties": {"task": {"type": "string", "description": "タスクの内容"}},
            "required": ["task"],
        },
    },
    {
        "name": "complete_task",
        "description": "タスクを完了にする。内容で対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {"content": {"type": "string", "description": "対象タスクの内容"}},
            "required": ["content"],
        },
    },
    {
        "name": "update_task",
        "description": "タスクの内容を修正する。現在の内容で対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "old_content": {"type": "string", "description": "現在のタスク内容"},
                "new_content": {"type": "string", "description": "新しいタスク内容"},
            },
            "required": ["old_content", "new_content"],
        },
    },
    {
        "name": "delete_task",
        "description": "タスクを削除する。内容で対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {"content": {"type": "string", "description": "対象タスクの内容"}},
            "required": ["content"],
        },
    },
    {
        "name": "record_idea",
        "description": "アイデアを新規追加する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "アイデアのタイトル"},
                "category": {"type": "string", "description": "カテゴリ（ビジネス/生活改善/趣味・創作/学び/その他）"},
                "content": {"type": "string", "description": "アイデアの内容"},
            },
            "required": ["title", "category", "content"],
        },
    },
    {
        "name": "update_idea",
        "description": "既存のアイデアを修正する。タイトルで対象を特定する。",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "対象アイデアのタイトル（特定用。更新後も同じタイトル）"},
                "category": {"type": "string", "description": "新しいカテゴリ"},
                "content": {"type": "string", "description": "新しい内容"},
            },
            "required": ["title", "category", "content"],
        },
    },
    {
        "name": "get_period_analysis",
        "description": "指定期間の振り返り日記を取得して、傾向や気づきを分析・レポートする材料にする。",
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "開始日 YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "終了日 YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    },
]


def _period_diary_text(start_date: str, end_date: str) -> str:
    """指定期間の振り返り日記をテキストで返す（get_period_analysis ツールの実体）。"""
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return "日付は YYYY-MM-DD 形式で指定してください。"
    picked = []
    for r in sheets.get_recent_diary(limit=0):  # limit=0 で全件
        d = sheets._parse_date(r.get("日付"))
        if d and start <= d <= end:
            picked.append(f"{r.get('日付')}: {r.get('本文')}")
    if not picked:
        return f"{start_date}〜{end_date} の振り返り日記はありませんでした。"
    return f"{start_date}〜{end_date} の振り返り日記:\n" + "\n".join(picked)


def _run_secretary_tool(name: str, inp: dict) -> str:
    """ツール名と入力を受け取り、sheets を操作して結果テキストを返す。"""
    try:
        if name == "record_expense":
            when = None
            if inp.get("date"):
                try:
                    when = datetime.strptime(inp["date"], "%Y-%m-%d")
                except ValueError:
                    when = None
            payer = "家" if inp.get("payer") == "家" else "自分"
            sheets.add_expense(int(inp["amount"]), inp.get("category", ""),
                               inp.get("description", ""), payer=payer, when=when)
            return f"支出を記録しました（負担者: {payer}）。"

        if name == "update_expense":
            row = sheets.find_expense_row(inp["date"], inp["current_description"])
            if row is None:
                return "該当する支出が見つかりませんでした。"
            sheets.update_expense_row(row, int(inp["amount"]), inp["description"], inp["category"])
            return "支出を更新しました。"

        if name == "delete_expense":
            row = sheets.find_expense_row(inp["date"], inp["description"])
            if row is None:
                return "該当する支出が見つかりませんでした。"
            sheets.delete_expense_row(row)
            return "支出を削除しました。"

        if name == "add_task":
            sheets.add_task(inp["task"])  # バックログ
            return "タスクをバックログに追加しました。"

        if name == "complete_task":
            ok = sheets.complete_task_by_content(inp["content"])
            return "タスクを完了にしました。" if ok else "該当するタスクが見つかりませんでした。"

        if name == "update_task":
            ok = sheets.update_task_by_content(inp["old_content"], inp["new_content"])
            return "タスクを更新しました。" if ok else "該当するタスクが見つかりませんでした。"

        if name == "delete_task":
            ok = sheets.delete_task_by_content(inp["content"])
            return "タスクを削除しました。" if ok else "該当するタスクが見つかりませんでした。"

        if name == "record_idea":
            sheets.add_idea(inp["title"], inp.get("category", ""), inp.get("content", ""))
            return "アイデアを記録しました。"

        if name == "update_idea":
            row = sheets.find_idea_row(inp["title"])
            if row is None:
                return "該当するアイデアが見つかりませんでした。"
            sheets.update_idea_row(row, inp["title"], inp.get("category", ""), inp.get("content", ""))
            return "アイデアを更新しました。"

        if name == "get_period_analysis":
            return _period_diary_text(inp["start_date"], inp["end_date"])

        return f"未知のツールです: {name}"
    except Exception as e:  # noqa: BLE001
        logger.exception("ツール実行エラー (%s): %s", name, e)
        return f"ツール実行中にエラーが発生しました: {e}"


async def answer_secretary_question(question: str, image_bytes: bytes | None = None,
                                    media_type: str = "image/jpeg", profile: str = "",
                                    history: list[dict] | None = None) -> str:
    """tool use 対応の AI秘書。スプレッドシートを参照・編集しながら回答する。

    history: 直前までの会話（[{"role", "content"}, ...] のテキスト往復）。文脈を引き継ぐ。
    """
    if claude is None:
        return "（ANTHROPIC_API_KEY が未設定のため回答できません）"

    # 現在日時（日本時間）をシステムプロンプトに注入する。
    # datetime.now(JST) は環境のTZ設定に関係なく必ずJSTを返すので確実。
    # これが無いと「今日」を推測で解釈し、前日などの記録を持ち出してしまう。
    now = datetime.now(JST)
    weekday_ja = "月火水木金土日"[now.weekday()]
    date_line = (
        f"【現在日時】{now.strftime('%Y年%m月%d日')}（{weekday_ja}）"
        f"{now.strftime('%H:%M')} 日本時間（JST）です。\n"
        "ユーザーは日本在住です。「今日」「昨日」「今」などの時間表現はすべて"
        "この日本時間を基準に解釈してください。スプレッドシートの日付（YYYY-MM-DD）も"
        "すべて日本時間として扱ってください。\n\n"
    )

    # プロフィール＋現在日時をシステムプロンプト冒頭に注入
    system_prompt = _profile_prefix(profile) + date_line + SECRETARY_SYSTEM

    # コンテキストデータ（各シートのダンプ＋アイデア一覧）
    context = sheets.dump_for_assistant()
    ideas = sheets.get_recent_ideas()
    ideas_lines = [f"- {i.get('日付')} [{i.get('カテゴリ')}] {i.get('タイトル')}: {i.get('内容')}"
                   for i in ideas]
    ideas_text = "\n".join(ideas_lines) if ideas_lines else "（アイデアはまだありません）"

    user_content: list[dict] = []
    if image_bytes is not None:
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")
        user_content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64},
        })
    user_content.append({
        "type": "text",
        "text": (
            f"{question}\n\n"
            f"# 参考データ（スプレッドシート）\n{context}\n\n"
            f"# アイデア一覧\n{ideas_text}"
        ),
    })

    # 過去の会話履歴（テキスト往復）を先頭に付けて文脈を引き継ぐ
    messages: list[dict] = list(history or [])
    messages.append({"role": "user", "content": user_content})

    for _ in range(8):  # ツール往復の上限
        resp = await claude.messages.create(
            model=MODEL_SMART,
            max_tokens=2048,
            system=system_prompt,
            tools=SECRETARY_TOOLS,
            messages=messages,
        )
        if resp.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": resp.content})
            tool_results = []
            for block in resp.content:
                if block.type == "tool_use":
                    result = _run_secretary_tool(block.name, block.input)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })
            messages.append({"role": "user", "content": tool_results})
            continue
        # end_turn など: 最終テキストを返す
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    return "（ツール実行の繰り返しが上限に達しました。もう一度お試しください）"


async def handle_secretary(message: discord.Message):
    question = message.content.strip()
    cid = message.channel.id

    # 会話をリセットするキーワード
    if question in ("リセット", "reset", "クリア", "新しい会話"):
        _secretary_history.pop(cid, None)
        await message.reply("🔄 会話履歴をリセットしました。新しい会話を始めます。")
        return

    image_bytes = None
    media_type = "image/jpeg"
    images = [a for a in message.attachments
              if (a.content_type or "").startswith("image/")]
    if images:
        image_bytes, media_type = await download_attachment(images[0])

    if not question and image_bytes is None:
        return

    history = _secretary_history.get(cid, [])
    try:
        async with message.channel.typing():
            answer = await answer_secretary_question(
                question, image_bytes=image_bytes, media_type=media_type,
                profile=_profile_cache, history=history,
            )
        # 会話履歴を更新（フル回答を保存。直近 MAX_SECRETARY_TURNS 往復に制限）
        _secretary_history[cid] = (history + [
            {"role": "user", "content": question or "（画像を送信）"},
            {"role": "assistant", "content": answer},
        ])[-MAX_SECRETARY_TURNS * 2:]

        # Discord の2000字制限に配慮して表示だけ切り詰める
        display = answer if len(answer) <= 1990 else answer[:1990] + "…"
        await message.reply(display or "（回答が空でした）")
    except Exception as e:  # noqa: BLE001
        logger.exception("AI秘書でエラー: %s", e)
        await message.reply(f"処理中にエラーが発生しました：{e}")


async def handle_profile(message: discord.Message):
    global _profile_cache
    content = message.content.strip()
    if not content:
        return
    _profile_cache = content
    await message.reply("✅ プロフィールを更新しました！次回から全機能に反映されます。")


async def handle_habit(message: discord.Message):
    text = message.content.strip()
    if not text:
        return
    habit = await extract_habit(text)
    if not habit:
        await message.reply("習慣の名前を読み取れませんでした。もう一度送ってください。")
        return
    sheets.record_habit(habit)
    await message.reply(f"✅ {habit} を記録しました！")


# ---------------------------------------------------------------------------
# 健康トラッカーのハンドラ
# ---------------------------------------------------------------------------
async def handle_mood(message: discord.Message):
    # 例: "7 仕事が捗った" / "score:7 note:仕事が捗った"
    text = message.content.strip()
    m = re.search(r"\d+", text)
    if not m:
        await message.reply("1〜10のスコアを入れてください（例: 7 仕事が捗った）")
        return
    score = int(m.group())
    if not 1 <= score <= 10:
        await message.reply("スコアは1〜10で入れてください")
        return
    note = text[m.end():].strip().lstrip(":：").replace("note", "").strip(' 　"「」')
    sheets.record_mood(score, note)
    await message.reply(f"✅ 気分 {score}/10 を記録しました！" + (f"（{note}）" if note else ""))


async def handle_stool(message: discord.Message):
    m = re.search(r"[1-7]", message.content)
    if not m:
        await message.reply("ブリストルスケール 1〜7 の数値を送ってください")
        return
    sheets.record_stool(int(m.group()))
    await message.reply(f"✅ ブリストル {m.group()} を記録しました！")


async def handle_gut(message: discord.Message):
    # 例: "3 4 2"（ガス 膨満感 腹痛、各1-5）
    nums = re.findall(r"[1-5]", message.content)
    if len(nums) < 3:
        await message.reply("ガス・膨満感・腹痛を各1〜5で送ってください（例: 3 4 2）")
        return
    gas, bloating, pain = (int(n) for n in nums[:3])
    sheets.record_gut(gas, bloating, pain)
    await message.reply(f"✅ 腸: ガス{gas}/膨満{bloating}/腹痛{pain} を記録しました！")


async def handle_focus(message: discord.Message):
    # 例: "3 4"（午前 午後、各1-5）
    nums = re.findall(r"[1-5]", message.content)
    if len(nums) < 2:
        await message.reply("午前・午後の集中力を各1〜5で送ってください（例: 3 4）")
        return
    am, pm = int(nums[0]), int(nums[1])
    sheets.record_focus(am, pm)
    await message.reply(f"✅ 集中: 午前{am}/午後{pm} を記録しました！")


# 睡眠の記録で「前日扱い」にする深夜の境目（この時刻より前の書き込みは前日の睡眠とみなす）
SLEEP_LATE_POST_CUTOFF_HOUR = 4


def _sleep_entry_date(text: str, now: datetime) -> tuple[date, str, str]:
    """睡眠の記録を何日の分として保存するかを決める。(日付, 日付を除いた本文, 理由) を返す。

    日付は「起きた日」に統一する（Oura の day と同じ基準。日付キーで突き合わせるため）。
      C: 先頭に日付があればそれを使う（例: "12/16 01:14 07:24 1"）
      B: 日付が無く、0:00〜3:59 の書き込みなら前日（起きた日のうちに書きそびれて日付をまたいだ場合）
      それ以外は書き込んだ日
    """
    d, rest = _parse_leading_date(text)
    if d is not None:
        return d, rest, "指定"
    if now.hour < SLEEP_LATE_POST_CUTOFF_HOUR:
        return now.date() - timedelta(days=1), text, "深夜のため前日"
    return now.date(), text, "当日"


async def handle_sleep(message: discord.Message):
    # 例: "23:30 7:00 2"（就寝 起床 中途覚醒回数）/ "12/16 01:14 07:24 1"（日付を指定）
    entry_date, body, how = _sleep_entry_date(message.content, datetime.now(JST))
    times = re.findall(r"\d{1,2}:\d{2}", body)
    if len(times) < 2:
        await message.reply("就寝・起床時刻を送ってください（例: 23:30 7:00 2 ／ 日付指定: 12/16 23:30 7:00 2）")
        return
    rest = re.sub(r"\d{1,2}:\d{2}", "", body)
    awak = re.findall(r"\d+", rest)
    awakenings = int(awak[0]) if awak else 0
    sheets.record_sleep(times[0], times[1], awakenings,
                        when=datetime.combine(entry_date, time(0, 0)))
    note = "（深夜の書き込みのため前日の分として記録）" if how == "深夜のため前日" else ""
    await message.reply(
        f"✅ {entry_date.month}/{entry_date.day} の睡眠 {times[0]}→{times[1]}"
        f"（中途覚醒{awakenings}回）を記録しました！{note}"
    )


async def handle_coffee(message: discord.Message):
    # 例: "9:00 空腹"
    text = message.content.strip()
    tm = re.search(r"\d{1,2}:\d{2}", text)
    time_str = tm.group() if tm else datetime.now(JST).strftime("%H:%M")
    fasting = "空腹時" if ("空腹" in text or "空きっ腹" in text) else "非空腹時"
    sheets.record_coffee(time_str, fasting)
    await message.reply(f"✅ コーヒー {time_str}（{fasting}）を記録しました！")


async def handle_meal(message: discord.Message):
    # 食事内容 → Claude で FODMAP 高/低 を判定
    text = message.content.strip()
    if not text:
        return
    result = await claude_text(
        "次の食事内容が低FODMAP・高FODMAPのどちらに近いか判定し、"
        "『高』か『低』の1文字だけ返してください。\n\n"
        f"食事: {text}",
        max_tokens=10,
    )
    fodmap = "高" if "高" in result else "低"
    sheets.record_meal(text, fodmap)
    await message.reply(f"✅ 食事を記録しました！（FODMAP: {fodmap}）")


# ---------------------------------------------------------------------------
# プロフィール注入用ヘルパー
# ---------------------------------------------------------------------------
def _profile_prefix(profile: str) -> str:
    """プロンプト冒頭に差し込むプロフィールブロックを返す（空なら空文字）。"""
    p = (profile or "").strip()
    if not p:
        return ""
    return f"# ユーザーのプロフィール（以下を踏まえて応答してください）\n{p}\n\n"


# ---------------------------------------------------------------------------
# 月末レポート
# ---------------------------------------------------------------------------
async def generate_monthly_report(current: dict, prev: dict, year: int, month: int,
                                  profile: str = "") -> str:
    """当月／前月のデータから統計テキストを組み立て、Claude のコメントを添えて返す。

    current / prev のキー: expense, ideas, articles, tasks_done, first_weight, last_weight
    """
    lines = []
    lines.append(
        f"・支出：{current['expense']:,}円"
        f"（前月比 {current['expense'] - prev['expense']:+,}円）"
    )
    # 負担者ごとの内訳（キーが無い旧データ互換のため .get で参照）
    self_exp = current.get("expense_self", 0)
    home_exp = current.get("expense_home", 0)
    if self_exp or home_exp:
        lines.append(f"　└ 自分：{self_exp:,}円 ／ 家：{home_exp:,}円")

    fw, lw = current["first_weight"], current["last_weight"]
    if fw is not None and lw is not None:
        lines.append(f"・体重：{fw}kg → {lw}kg（{lw - fw:+.1f}kg）")
    elif lw is not None:
        lines.append(f"・体重：{lw}kg")
    else:
        lines.append("・体重：記録なし")

    lines.append(f"・完了タスク：{current['tasks_done']}件（前月 {prev['tasks_done']}件）")
    lines.append(f"・アイデア：{current['ideas']}件（前月 {prev['ideas']}件）")
    lines.append(f"・記事：{current['articles']}件（前月 {prev['articles']}件）")
    stats = "\n".join(lines)

    comment = await claude_text(
        _profile_prefix(profile)
        + "次は個人の月次活動サマリーです。データを踏まえて、ねぎらいと前向きな気づきを"
        "2〜3行の日本語コメントにしてください。前置きや見出しは不要です。\n\n" + stats,
    )
    return f"📊 **{year}年{month}月のレポート**\n\n{stats}\n\n{comment}"


async def generate_period_analysis(entries: list[dict], start_str: str, end_str: str) -> str:
    """期間の日記エントリを分析し、悩み・キーワード・AI分析の3セクションで返す。"""
    if not entries:
        return f"{start_str}〜{end_str} の振り返り日記はありませんでした。"
    body = "\n".join(f"{e.get('date')}: {e.get('content')}" for e in entries)
    return await claude_text(
        f"以下は {start_str}〜{end_str} の振り返り日記です。これを分析し、"
        "次の形式で日本語で出力してください（各セクションの見出しは必ず付ける）：\n"
        "【最近の悩み・課題】\n（箇条書き）\n"
        "【よく出てくるキーワード・テーマ】\n（箇条書き）\n"
        "【AI分析】\n（2〜3行）\n\n"
        f"---\n{body}\n---",
        max_tokens=2048,
        model=MODEL_SMART,
    )


async def generate_morning_greeting(tasks: list[str], context: dict, profile: str = "") -> str:
    """朝の通知をパーソナライズして生成する。

    context: weight_change(float|None) / yesterday_diary(str|None) / yesterday_articles(int)
    """
    # API が無い場合のフォールバック（朝の通知が止まらないように）
    if claude is None:
        if tasks:
            body = "\n".join(f"・{t}" for t in tasks)
            return f"おはようございます。\n本日の優先タスクはこちらです。\n{body}"
        return "おはようございます。\n今日のタスクはありません。"

    facts = []
    wc = context.get("weight_change")
    if wc is not None:
        facts.append(f"直近1週間の体重変化は {wc:+.1f}kg")
    if context.get("yesterday_diary"):
        facts.append(f"昨日の振り返り: {context['yesterday_diary']}")
    if context.get("yesterday_articles"):
        facts.append(f"昨日保存した記事は {context['yesterday_articles']} 件")
    facts_text = "\n".join(f"- {f}" for f in facts) if facts else "（特になし）"

    task_text = "\n".join(f"- {t}" for t in tasks) if tasks else "（タスクなし）"

    return await claude_text(
        _profile_prefix(profile)
        + "次の情報をもとに、朝の通知メッセージを作ってください。\n"
        "条件:\n"
        "・「おはようございます。」で始める\n"
        "・体重変化や昨日の実績があれば1〜2文で自然に触れる（無い情報には触れない）\n"
        "・「本日の優先タスクはこちらです。」に続けてタスクを箇条書き\n"
        "・タスクが無ければ「今日のタスクはありません」と書く\n"
        "・全体200字以内、フレンドリーに\n\n"
        f"# 昨日までの情報\n{facts_text}\n\n"
        f"# 今日のタスク\n{task_text}",
        max_tokens=512,
    )


async def generate_note_article(diary_content: str, profile: str = "") -> str:
    """振り返り日記をもとに note に投稿できる記事を生成する。"""
    if claude is None:
        return "（ANTHROPIC_API_KEY が未設定のため生成できません）"
    return await claude_text(
        _profile_prefix(profile)
        + "以下は個人の振り返り日記です。これをもとに note に投稿できる記事を書いてください。\n"
        "条件:\n"
        "・冒頭に「# タイトル」形式でタイトルを付ける\n"
        "・800〜1200字程度\n"
        "・日記口調ではなく、読者に向けた記事として書く\n"
        "・体験や気づきを、読者が共感・活用できる形に昇華する\n\n"
        f"---\n{diary_content}\n---",
        max_tokens=2048,
        model=MODEL_SMART,
    )


async def generate_x_posts(diary_content: str, profile: str = "") -> str:
    """振り返り日記をもとに X のポスト案を3つ生成する。"""
    if claude is None:
        return "（ANTHROPIC_API_KEY が未設定のため生成できません）"
    return await claude_text(
        _profile_prefix(profile)
        + "以下は個人の振り返り日記です。これをもとに X（旧Twitter）のポスト案を3つ作ってください。\n"
        "条件:\n"
        "・各投稿は140字以内\n"
        "・気づき・学び・面白い視点を短くまとめる\n"
        "・ハッシュタグは付けない\n"
        "・1. 2. 3. と番号付きで3案\n\n"
        f"---\n{diary_content}\n---",
        max_tokens=1024,
        model=MODEL_SMART,
    )


async def extract_habit(text: str) -> str:
    """メッセージから習慣名を抽出し、10文字以内の名詞形で返す。例:「筋トレした」→「筋トレ」"""
    t = (text or "").strip()
    if not t:
        return ""
    if claude is None:
        return t[:10]
    result = await claude_text(
        "次のメッセージから習慣の名前を抽出し、10文字以内の名詞形で返してください。"
        "余計な語・記号・説明は付けず、習慣名のみを返すこと。例:「筋トレした」→「筋トレ」\n\n"
        f"メッセージ: {t}",
        max_tokens=50,
    )
    name = result.strip().splitlines()[0].strip() if result.strip() else ""
    return (name or t)[:10]


async def generate_habit_report(stats: dict[str, int], period: str, days: int) -> str:
    """習慣の達成状況からレポート文を生成する。habit が無ければ定型文を返す。"""
    if not stats:
        return "記録はまだありません。"

    lines = []
    for habit, count in sorted(stats.items(), key=lambda x: x[1], reverse=True):
        rate = count / days * 100 if days else 0
        lines.append(f"・{habit}：{count}回（達成率 {rate:.0f}%）")
    body = "\n".join(lines)

    if claude is None:
        return f"📊 習慣レポート（{period}）\n\n{body}"

    comment = await claude_text(
        "次は習慣トラッカーの集計結果です。継続をねぎらい、前向きな気づきを"
        "2〜3行の日本語コメントにしてください。前置きや見出しは不要です。\n\n" + body,
    )
    return f"📊 習慣レポート（{period}）\n\n{body}\n\n{comment}"


def _fmt_minutes(m) -> str:
    """分数を「X時間Y分」に整形。None は「記録なし」。"""
    if m is None:
        return "記録なし"
    h, mm = divmod(int(round(m)), 60)
    return f"{h}時間{mm:02d}分"


def _num(x) -> str:
    """平均値の表示。None は「—」。"""
    return "—" if x is None else str(x)


def _build_health_lines(stats: dict) -> list[str]:
    """体調ログ集計 dict から、各トラッカー1行の要約リストを組み立てる。

    記録が無いトラッカーは行を作らない（＝全て空なら空リスト）。
    """
    lines: list[str] = []

    s = stats.get("sleep") or {}
    if s.get("days"):
        parts = [f"平均睡眠 {_fmt_minutes(s.get('avg_minutes'))}"]
        if s.get("avg_awakenings") is not None:
            parts.append(f"中途覚醒 平均{s['avg_awakenings']}回")
        lines.append(f"😴 睡眠：{' ／ '.join(parts)}（{s['days']}日）")

    st = stats.get("stool") or {}
    if st.get("days"):
        avg = st.get("avg_bristol")
        detail = f"平均ブリストル {avg}" if avg is not None else "記録あり"
        lines.append(f"💩 便通：{detail}（{st['days']}日）")

    g = stats.get("gut") or {}
    if g.get("days"):
        lines.append(
            f"🌀 腸：ガス{_num(g.get('avg_gas'))} ／ 膨満{_num(g.get('avg_bloating'))} "
            f"／ 腹痛{_num(g.get('avg_pain'))}（5段階平均・{g['days']}日）"
        )

    m = stats.get("meal") or {}
    if m.get("count"):
        lines.append(f"🍽️ 食事：{m['count']}件（うち高FODMAP {m.get('high_fodmap', 0)}件）")

    c = stats.get("coffee") or {}
    if c.get("count"):
        lines.append(f"☕ コーヒー：{c['count']}杯（うち空腹時 {c.get('fasting', 0)}杯）")

    f = stats.get("focus") or {}
    if f.get("days"):
        lines.append(
            f"🎯 集中：午前{_num(f.get('avg_am'))} ／ 午後{_num(f.get('avg_pm'))}"
            f"（5段階平均・{f['days']}日）"
        )

    mo = stats.get("mood") or {}
    if mo.get("days"):
        lines.append(f"🙂 気分：平均{_num(mo.get('avg_score'))}/10（{mo['days']}日）")

    return lines


async def generate_health_report(stats: dict, period: str, profile: str = "") -> str:
    """体調ログ集計からレポート文を生成する。記録が無ければ定型文を返す。"""
    lines = _build_health_lines(stats)
    if not lines:
        return f"🩺 体調レポート（{period}）\n\n記録はまだありません。"
    body = "\n".join(lines)

    if claude is None:
        return f"🩺 体調レポート（{period}）\n\n{body}"

    comment = await claude_text(
        _profile_prefix(profile)
        + "次は個人の体調ログ（睡眠・便通・腸の調子・食事・カフェイン・集中・気分）の"
        f"集計（{period}）です。数値から読み取れる傾向・気になる点・"
        "生活改善のヒントを、親しみやすいトーンで3〜4行の日本語にまとめてください。"
        "前置きや見出しは不要。断定的な医療診断は避けてください。\n\n" + body,
        max_tokens=512,
        model=MODEL_SMART,
    )
    return f"🩺 体調レポート（{period}）\n\n{body}\n\n{comment}"


def _split_message(text: str, limit: int = 1900) -> list[str]:
    """Discord の文字数制限を超えないよう、text を limit 字ずつに分割する。"""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def _collect_month_stats(year: int, month: int) -> dict:
    """月末レポート用に、指定月の各種集計を dict で返す。"""
    first_w, last_w = sheets.get_monthly_weight_change(year, month)
    by_payer = sheets.get_monthly_expense_by_payer(year, month)
    return {
        "expense": sheets.get_monthly_expense_total(year, month),
        "expense_self": by_payer.get("自分", 0),
        "expense_home": by_payer.get("家", 0),
        "ideas": sheets.get_monthly_count(sheets.WS_IDEA, year, month),
        "articles": sheets.get_monthly_count(sheets.WS_ARTICLE, year, month),
        "tasks_done": sheets.get_completed_tasks_monthly(year, month),
        "first_weight": first_w,
        "last_weight": last_w,
    }


async def send_monthly_report(year: int, month: int) -> None:
    """当月と前月を集計し、レポートを生成して CHANNEL_REPORT に送信する。"""
    current = _collect_month_stats(year, month)
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    prev = _collect_month_stats(prev_year, prev_month)

    report = await generate_monthly_report(current, prev, year, month, profile=_profile_cache)
    for ch in find_channels_by_name(CH_REPORT):
        await ch.send(report)


async def send_health_report(start: date, end: date, period: str) -> None:
    """体調ログを期間集計し、レポートを生成して CHANNEL_REPORT に送信する。"""
    stats = sheets.get_health_stats(start, end)
    report = await generate_health_report(stats, period, profile=_profile_cache)
    for ch in find_channels_by_name(CH_REPORT):
        for chunk in _split_message(report):
            await ch.send(chunk)


async def handle_report(message: discord.Message):
    """「レポート」チャンネルでキーワードに応じて体調レポートを即時生成する。

    定期送信（日曜21時／月末21時）を待たずに、その場で確認できる。
      体調 / 週次        → 直近7日間
      月次 / 今月         → 今月（1日〜今日の途中経過）
      先月               → 先月（1ヶ月分）
    """
    text = message.content.strip()
    today = datetime.now(JST).date()

    if "oura" in text.lower():
        await message.reply("💍 Oura のデータを同期します…")
        await message.channel.send(await run_oura_sync())
        return

    if "先月" in text:
        py, pm = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        start, end = sheets._month_range(py, pm)
        await message.reply(f"🩺 先月（{py}年{pm}月）の体調レポートを作成します…少々お待ちください")
        await send_health_report(start, end, f"{py}年{pm}月")
        return

    if any(k in text for k in ("月次", "今月", "月間")):
        start, _ = sheets._month_range(today.year, today.month)
        await message.reply(f"🩺 今月（{today.year}年{today.month}月）の体調レポートを作成します…少々お待ちください")
        await send_health_report(start, today, f"{today.year}年{today.month}月（途中経過）")
        return

    # 既定: 週次（直近7日間）
    start = today - timedelta(days=6)
    await message.reply("🩺 直近7日間の体調レポートを作成します…少々お待ちください")
    await send_health_report(start, today, "直近7日間")


# ---------------------------------------------------------------------------
# Oura 同期（/oura sync・「レポート」チャンネルで "oura"）
# ---------------------------------------------------------------------------
async def run_oura_sync(days: int = 3) -> str:
    """oura_sync.sync をスレッドで実行し、Discord 向けの短い結果文を返す。"""
    import oura_sync

    try:
        res = await asyncio.to_thread(oura_sync.sync, days)
        return "✅ Oura 同期：" + oura_sync.summarize(res)
    except Exception as e:  # noqa: BLE001
        logger.exception("Oura 同期に失敗: %s", e)
        return oura_sync.failure_message(e)


oura_group = app_commands.Group(name="oura", description="Oura Ring 連携")


@oura_group.command(name="sync", description="Oura のデータを再取得して oura_daily を更新")
@app_commands.describe(days="取得する日数（既定3、最大90）")
async def oura_sync_command(interaction: discord.Interaction,
                            days: app_commands.Range[int, 1, 90] = 3):
    app = await client.application_info()
    owner_ids = {app.owner.id} | ({m.id for m in app.team.members} if app.team else set())
    if interaction.user.id not in owner_ids:
        await interaction.response.send_message("このコマンドは BOT のオーナーのみ使えます。", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await interaction.followup.send(await run_oura_sync(days), ephemeral=True)


tree.add_command(oura_group)


# チャンネル名（小文字に正規化）→ ハンドラ
# Discord がラテン文字を小文字化するため、キーも小文字で持つ。
HANDLERS = {
    name.lower(): handler
    for name, handler in {
        CH_WEIGHT: handle_weight,
        CH_REVIEW: handle_review,
        CH_MONEY: handle_money,
        CH_IDEA: handle_idea,
        CH_ARTICLE: handle_article,
        CH_ASSISTANT: handle_secretary,
        CH_REPORT: handle_report,
        CH_PROFILE: handle_profile,
        CH_HABIT: handle_habit,
        CH_SLEEP: handle_sleep,
        CH_STOOL: handle_stool,
        CH_GUT: handle_gut,
        CH_MEAL: handle_meal,
        CH_COFFEE: handle_coffee,
        CH_FOCUS: handle_focus,
        CH_MOOD: handle_mood,
        # CH_TODO はユーザー入力不要なのでハンドラなし
    }.items()
}


# ---------------------------------------------------------------------------
# イベント
# ---------------------------------------------------------------------------
# BOT返信メッセージID → タスク文字列（アイデアのタイトル）
# メモリ保持のため、BOT を再起動すると過去の返信の ✅ は無効になる（起動後のアイデアのみ有効）。
pending_idea_tasks: dict[int, str] = {}
TASK_EMOJI = "✅"

# 振り返りチャンネルID → 提示したバックログ一覧（[{"row", "content"}, ...]）
# このチャンネルからの次の発言は handle_task_selection で番号選択として処理する。
pending_task_selections: dict[int, list[dict]] = {}

# 振り返りのBOT返信メッセージID → 整形済み日記内容
# 📝/🐦 リアクションで note記事 / Xポストを生成する。
pending_content_generations: dict[int, str] = {}
NOTE_EMOJI = "📝"
X_EMOJI = "🐦"

# 当日に実行済みの定期通知キー（"morning-2026-06-11" など）。重複送信を防ぐ。
_fired_today: set[str] = set()

# 「プロフィール」チャンネルの最新内容（全機能のプロンプトに注入する）
_profile_cache: str = ""

# AI秘書チャンネルID → 会話履歴（[{"role", "content"}, ...]）。文脈を引き継ぐ。
# メモリ保持のため BOT 再起動でリセット。直近 MAX_SECRETARY_TURNS 往復を保持。
_secretary_history: dict[int, list[dict]] = {}
MAX_SECRETARY_TURNS = 10

# 振り返りのスタイル："simple"（通常）/ "dialog"（対話ヒアリング）。設定シートに永続化。
_review_style: str = "simple"
# 進行中の対話（振り返りチャンネルID → 会話履歴）。メモリ保持。
_review_dialogs: dict[int, list[dict]] = {}


async def load_profile() -> None:
    """「プロフィール」チャンネルの最新メッセージ（BOT以外）を _profile_cache に読み込む。"""
    global _profile_cache
    channels = find_channels_by_name(CH_PROFILE)
    if not channels:
        return
    try:
        async for msg in channels[0].history(limit=50):
            if client.user and msg.author.id == client.user.id:
                continue  # BOT自身の確認返信は無視
            if msg.content.strip():
                _profile_cache = msg.content.strip()
                logger.info("プロフィールを読み込みました（%d文字）", len(_profile_cache))
                return
    except Exception as e:  # noqa: BLE001
        logger.exception("プロフィールの読み込みに失敗: %s", e)


async def load_review_style() -> None:
    """振り返りスタイルを設定シートから読み込む（再起動後も保持）。"""
    global _review_style
    try:
        style = sheets.get_setting("review_style", "simple")
        _review_style = "dialog" if style == "dialog" else "simple"
        logger.info("振り返りスタイル: %s", _review_style)
    except Exception as e:  # noqa: BLE001
        logger.warning("振り返りスタイルの読み込みに失敗: %s", e)


@client.event
async def on_ready():
    logger.info("ログインしました: %s (id=%s)", client.user, client.user.id)
    await load_profile()
    await load_review_style()
    # スラッシュコマンドをギルド単位で同期（グローバル同期は反映に時間がかかるため）
    for guild in client.guilds:
        try:
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)
        except discord.HTTPException as e:
            logger.warning("スラッシュコマンド同期に失敗 (%s): %s", guild.name, e)
    if not morning_post.is_running():
        morning_post.start()
    if not night_post.is_running():
        night_post.start()
    if not monthly_report_post.is_running():
        monthly_report_post.start()
    if not weekly_habit_report_post.is_running():
        weekly_habit_report_post.start()
    if not weekly_health_report_post.is_running():
        weekly_health_report_post.start()


def _looks_like_selection(text: str) -> bool:
    """振り返りの番号選択っぽい入力か判定する（数字＋区切り、または「なし」系）。"""
    t = (text or "").strip()
    if t in ("なし", "ナシ", "無し", "0"):
        return True
    return bool(re.fullmatch(r"[\d,\s、，]+", t))


@client.event
async def on_message(message: discord.Message):
    # BOT 自身（や他の BOT）のメッセージは無視
    if message.author.bot:
        return
    # DM は対象外
    if message.guild is None:
        return

    channel_name = getattr(message.channel, "name", None)
    # Discord はラテン文字を小文字化するため、小文字に正規化して照合する。
    handler = HANDLERS.get((channel_name or "").lower())
    if handler is None:
        return

    try:
        # 振り返りチャンネルはモード切替・番号選択・対話・通常を専用ディスパッチャで振り分ける
        if handler is handle_review:
            await dispatch_review(message)
        else:
            await handler(message)
    except Exception as e:  # noqa: BLE001
        logger.exception("ハンドラでエラー (%s): %s", channel_name, e)
        await message.reply("処理中にエラーが発生しました。ログを確認してください。")


@client.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """リアクションを検知して処理する（✅:アイデア→タスク / 📝🐦:note・Xポスト生成）。"""
    # BOT 自身のリアクションは無視
    if client.user and payload.user_id == client.user.id:
        return
    emoji = str(payload.emoji)

    # --- アイデア返信の ✅ → タスク追加 ---
    if emoji == TASK_EMOJI and payload.message_id in pending_idea_tasks:
        # 二重追加を防ぐため、先に取り出して除去する
        title = pending_idea_tasks.pop(payload.message_id)
        try:
            # 実行予定日＝翌日をセット（翌朝の「今日のやること」に表示される）
            tomorrow = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
            sheets.add_task(title, scheduled_date=tomorrow)
        except Exception as e:  # noqa: BLE001
            logger.exception("リアクションからのタスク追加に失敗: %s", e)
            return
        channel = client.get_channel(payload.channel_id)
        if channel is not None:
            try:
                await channel.send(
                    f"✅ {title} をタスクに追加しました！"
                    "明日の朝から『今日のやること』に表示されます。"
                )
            except discord.HTTPException as e:
                logger.warning("タスク追加の通知送信に失敗: %s", e)
        return

    # --- 振り返り返信の 📝 / 🐦 → note記事 / Xポスト生成 ---
    if emoji in (NOTE_EMOJI, X_EMOJI) and payload.message_id in pending_content_generations:
        diary = pending_content_generations[payload.message_id]  # 再生成できるよう保持
        channel = client.get_channel(payload.channel_id)
        if channel is None:
            return
        try:
            async with channel.typing():
                if emoji == NOTE_EMOJI:
                    header = "📝 **note記事案**\n\n"
                    content = await generate_note_article(diary, profile=_profile_cache)
                else:
                    header = "🐦 **Xポスト案**\n\n"
                    content = await generate_x_posts(diary, profile=_profile_cache)
            for chunk in _split_message(header + content, 1900):
                await channel.send(chunk)
        except Exception as e:  # noqa: BLE001
            logger.exception("コンテンツ生成エラー: %s", e)
            try:
                await channel.send(f"生成中にエラーが発生しました：{e}")
            except discord.HTTPException:
                pass
        return


# ---------------------------------------------------------------------------
# エントリポイント
# ---------------------------------------------------------------------------
def _is_process_running(pid: int) -> bool:
    """指定 PID のプロセスが生きているかを判定する（Windows / POSIX 両対応）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # 存在するが権限が無い
        return True


def main():
    if not DISCORD_TOKEN:
        raise SystemExit("環境変数 DISCORD_TOKEN が設定されていません。")
    if not ANTHROPIC_API_KEY:
        logger.warning("ANTHROPIC_API_KEY が未設定です。Claude 連携機能は動作しません。")
    # log_handler=None で discord.py 独自のロガー設定を無効化し、
    # ルートロガー（bot.log + コンソール）に集約する
    client.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    # --- 多重起動防止（PIDファイル）---
    if os.path.exists(PID_FILE):
        old_pid = None
        try:
            with open(PID_FILE, encoding="utf-8") as f:
                old_pid = int(f.read().strip())
        except (ValueError, OSError):
            old_pid = None
        if old_pid and _is_process_running(old_pid):
            print(f"すでに起動中です (PID={old_pid})。")
            sys.exit(1)
        # 死んでいる場合は古いファイルが残っているだけなので続行

    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    try:
        main()
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
