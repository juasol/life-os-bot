# Oura Ring 連携（からだログ）

Oura API v2 から日次データを取り、Google Sheets の `oura_daily` シートに日付キーで upsert する。
ダッシュボード（`refresh_dashboard.py`）は `oura_daily` を読み、手入力の「睡眠」シートと日付で結合して表示する。
既存の手入力「睡眠」シートは変更しない。

| ファイル | 役割 | 置き場所 |
|---|---|---|
| `oura_auth_init.py` | 初回認可（PKCE）→ `oura_token.json` 作成 | 手元PCで実行（VMでは使わない） |
| `oura_client.py` | API 呼び出し・トークン自動更新（ロック＋アトミック書き込み） | VM |
| `oura_sync.py` | 直近3日を取得 → 整形 → `oura_daily` に upsert | VM |
| `deploy/oura-sync.{service,timer}` | 1日2回（7:40 / 12:10 JST）の定期実行 | VM の `/etc/systemd/system/` |
| `deploy/install_oura_timer.sh` | 上の定期実行を1行で設定する | VM で `bash deploy/install_oura_timer.sh` |

## 用語集（このドキュメントとやり取りで使う言い方）

専門用語は、なるべく右の「やさしい言い方」で書く。

| 専門用語 | やさしい言い方 | 意味 |
|---|---|---|
| VM（GCE の仮想マシン） | **Bot のサーバー** | Google Cloud の上で Bot が動いているパソコン（`life-os-bot`） |
| リポジトリ | **Bot のフォルダ** | `life-os-bot` フォルダ。サーバーでは `/home/lifehack_k/life-os-bot` |
| ブランチ／チェックアウト | **Oura 対応版**に入れ替える | Oura 連携の変更が入った版（`feature/oura-sync`） |
| ホームフォルダ（`~`） | **最初の場所** | SSH の画面を開いたときにいる場所 |
| `.env` | **設定ファイル** | Client ID などを書くファイル。GitHub には上がらない |
| アクセストークン／`oura_token.json` | **Oura の合鍵ファイル** | Bot が Oura のデータを読むための鍵。自分しか読めない設定（`-rw-------`）にする |
| refresh（トークン更新） | **合鍵の更新** | 期限（約30日）が来たら新しい合鍵と交換すること。古い合鍵は使えなくなる |
| コマンド | **命令** | 黒い画面に入力するもの |
| scope | **読んでよいデータの種類** | 今回は「毎日」（`daily`）だけ |
| systemd timer | **自動取り込みの予約** | 1日2回（7:40 / 12:10）自動で取り込む仕組み |
| Webhook | **通知用の URL** | 失敗したときに Discord のチャンネルへ知らせるための URL。チャットに貼らない |
| upsert | **上書き追加** | 同じ日付の行があれば上書き、無ければ追加（行が増えない） |
| バックフィル | **過去分の取り込み** | 過去の記録をまとめて取り込むこと |
| dry-run | **確認用の実行** | スプレッドシートに書かずに、画面に表示するだけの実行 |

---

## 手順0 仕様確認の結果（2026-12-03、OpenAPI **1.43** で確認）

> 指示にあった `openapi-1.37.json` は 404 で、現行版は `https://cloud.ouraring.com/v2/static/json/openapi-1.43.json`。

**使用エンドポイント・フィールド**（記憶ではなく spec から転記）

| エンドポイント | 使うフィールド | 単位 |
|---|---|---|
| `daily_sleep` | `day`, `score` | 0–100 |
| `daily_readiness` | `day`, `score`, `temperature_deviation` | ℃ |
| `sleep` | `day`, `type`, `total_sleep_duration`, `time_in_bed`, `deep_sleep_duration`, `rem_sleep_duration`, `light_sleep_duration`, `awake_time`, `latency`, `efficiency`, `bedtime_start`, `bedtime_end`, `average_hrv`, `lowest_heart_rate`, `average_heart_rate` | 時間系は**秒**（シートには分で保存） |
| `daily_activity` | `day`, `steps`, `active_calories` | 歩 / kcal |

クエリは `start_date` / `end_date`（`YYYY-MM-DD`）と `next_token`（ページング）。範囲の端の扱いは仕様に書かれていない。実測（2026-12-16）で `sleep` と `daily_activity` が **`start_date` の日の分を返さなかった**ため、**前後1日ずつ広げて要求し、`day` で絞り込む**。

時間（秒）→ 分の変換は **0.5 を切り上げ**（Oura は30秒単位で、Python の `round()` だとアプリ表示と1分ずれたため。2026-12-16 実測）。

**確認事項への回答**

1. **`day` は起床日か就寝日か** — spec の記述は "Day that the sleep belongs to" だけで、明示はない。
   ただし `late_nap` の定義に「睡眠日の切り替わり（18時）より後に終わった昼寝は翌日のスコアに入る」とあり、
   **18時区切り＝夜の睡眠は起床日に属する**と読める。→ **確定: 起床日**（2026-12-16 実測。`12-11 23:25 → 12-12 06:07` の睡眠が `day=2026-12-12` で返った）。
2. **メイン睡眠の判別** — `sleep.type` の enum は `deleted` / `sleep` / `long_sleep` / `late_nap` / `rest`。
   - `long_sleep` = 3時間超で自動的に日次スコアに入る睡眠、`sleep` = 15分〜3時間の確認済み睡眠/昼寝、
     `late_nap` = 18時以降に終わった昼寝（翌日のスコアに入る）、`deleted` = ユーザー削除、`rest` = 誤検出として却下。
   - **実装（2026-12-16 B案に決定）**: メイン睡眠は `long_sleep` の中で `total_sleep_duration` が最大の1件だけ。
     **`long_sleep` が無い日はメイン無し**（睡眠の列は空）とし、短い睡眠はすべて `nap_count` / `nap_min` に集計。
     夜の睡眠が未同期・未装着の日に、昼寝が「その日の睡眠」として混ざるのを防ぐため。`deleted` と `rest` は除外。
3. **`sleep` エンドポイントの scope** — spec の各エンドポイントには scope が書かれていない（security は `OAuth2: []` のみ）。
   scope 一覧で `daily` = "Daily summaries of sleep, activity and readiness"。   → **`daily` のみを要求する（決定）。足りるかは初回認可時の疎通確認で実測**。
   `personal`（性別・年齢・身長・体重）はこのシステムで使わないため要求しない。
   疎通確認は `personal_info` ではなく、実際に使う4エンドポイントを叩いて行う。

**その他、spec で分かったこと**

- scope は現在 **9種類**（`heart_health` が追加）。今回は `daily` のみ要求。scope を後から足すときは `OURA_SCOPES` を変えて `oura_auth_init.py` をやり直す。
- refresh token は**使い捨て**（"The refresh token is single-use"）と認証ドキュメントに明記。
- PKCE は `code_challenge_method=S256` のみ。`code_verifier` は 43〜128 文字。
- User-Agent ヘッダーは全リクエストで必須（無いと拒否されうる）。
- `lowest_heart_rate` / `average_heart_rate` は 30秒サンプルからの値で、**アプリ表示（5分集計）とは異なる**と spec に明記。
  → アプリとの照合ではこの2つはずれる前提で見る（ダッシュボードにも注記）。
- 429 のときは `Retry-After` に従う（実装済み、最大 300 秒）。

---

## 手順1 アプリ登録と初回認可（手元PCで1回）

1. https://cloud.ouraring.com/oauth/applications でアプリを登録。
   - Redirect URI はまず `http://localhost:8765/callback` を試す。
     登録できなければ `https://example.com/callback` など適当な HTTPS を登録（リダイレクト先が開けなくてもよい）。
2. 手元の `.env` に `OURA_CLIENT_ID` / `OURA_CLIENT_SECRET` / `OURA_REDIRECT_URI`（登録値と**完全一致**）を設定。
3. `python oura_auth_init.py`
   - localhost の場合は自動で受信。それ以外はリダイレクト後の**アドレスバーのURLを丸ごと貼り付け**。
   - `oura_token.json` が作られ、4エンドポイントすべてに `OK` と出れば成功（`NG` で 403 なら scope 不足）。
4. VM へ配置して手元のコピーを消す（refresh token は使い捨て。VM で一度更新されると手元の分は無効）:
   ```bash
   scp oura_token.json VM:~/life-os-bot/oura_token.json
   ssh VM 'chmod 600 ~/life-os-bot/oura_token.json'
   rm oura_token.json   # 手元PC
   ```
5. VM の `.env` に `OURA_CLIENT_ID` / `OURA_CLIENT_SECRET`（必要なら `OURA_ALERT_WEBHOOK_URL`）を追加。

## 手順2〜4 動作確認（VM）

```bash
cd ~/life-os-bot && git pull
.venv/bin/python oura_client.py                  # 4エンドポイントすべて OK
.venv/bin/python oura_client.py --force-refresh  # refresh token がファイル上で更新された: True
.venv/bin/python oura_sync.py --dry-run          # シートに書かず整形結果を表示
.venv/bin/python oura_sync.py                    # 直近3日を upsert
.venv/bin/python oura_sync.py                    # もう一度 → 「追加0」になる（重複しない）
.venv/bin/python oura_sync.py --days 90          # 初回バックフィル（遡れる期間を実測）
```

## 手順5 定期実行（VM）

```bash
cd ~/life-os-bot
bash deploy/install_oura_timer.sh          # 自動取り込みの予約（ユーザー名・フォルダ・Python は自動で調べる）
sudo systemctl start oura-sync.service     # 手動で1回
journalctl -u oura-sync.service -n 50
sudo systemctl restart life-os-bot         # Bot 側の /oura sync を有効化（サービス名は環境に合わせる）
```

- 失敗時は `OURA_ALERT_WEBHOOK_URL`（Discord チャンネルの Webhook）に短い通知。再認可が必要なときはそう明記される。
- Bot からの手動再取得: スラッシュコマンド `/oura sync`（BOT オーナーのみ、`days` で日数指定可）、
  または「レポート」チャンネルに `oura` と書く。

## 手順6 ダッシュボード

`python refresh_dashboard.py` は冒頭で直近3日を同期してから生成する（トークンが無いPCでは警告だけ出して既存データで生成）。
同期を飛ばすときは `--no-oura-sync`。生成HTMLは生体データを含むので**非公開のまま**扱う。

追加したグラフ: 睡眠ステージ日別積み上げ／睡眠スコア・Readiness／HRV／安静時心拍（最低）／中途覚醒の体感 vs 測定。
相関には Oura 項目を追加し、常に n と「相関であり因果ではない」を表示。**n<21日は「参考値」**と表示する。
「主な相関」の一覧からは「睡眠時間（手入力）× Oura 睡眠時間」を外している（同じ睡眠を2通りで測った組なので似ていて当然。散布図では選べる）。

### からだログの更新

**ふだんは何もしなくてよい。** からだログ（https://claude.ai/artifact/QCg56PQjorewoGRvspC5q1 ・非公開）は、
開いたときに Claude の Google Sheets 連携（開いた本人の権限）でスプレッドシートの最新を読み直す。
最初の1回だけ「Google Sheets の読み取りを許可するか」を聞かれるので「許可」。
ページ上部の点が緑で「スプレッドシートの最新を表示中」なら最新。読めないときは保存時点のデータで表示し、理由と「再読み込み」ボタンを出す。

読めないときの順番（ページ下の「データの更新について」にも同じ内容）:

1. 「再読み込み」を押す。許可を求められたら「許可」
2. claude.ai の 設定 → コネクタ で Google Sheets が接続済みか確認
3. 最後の手段（手動）: Bot のサーバーで `cd ~/life-os-bot` → `python3 refresh_dashboard.py`、
   SSH 画面の「ファイルをダウンロード」で `/home/lifehack_k/life-os-bot/dashboard/health_dashboard.html` を取り、
   Claude のチャットに添付して「からだログ更新して」（グラフの作りを変えたときもこの手順で再公開する）

---

## `oura_daily` の列

| 列 | 内容 | 出典 |
|---|---|---|
| date | YYYY-MM-DD（Oura の `day`） | — |
| sleep_score / readiness_score | 0–100 | daily_sleep / daily_readiness |
| total_sleep_min / time_in_bed_min | メイン睡眠（分） | sleep |
| efficiency | % | sleep |
| deep_min / rem_min / light_min / awake_min / latency_min | 分 | sleep |
| bedtime_start / bedtime_end | 現地時刻 "YYYY-MM-DD HH:MM" | sleep |
| avg_hrv / lowest_hr / avg_hr | ms / bpm（心拍はアプリ表示と算出方法が異なる） | sleep |
| temp_deviation | ℃ | daily_readiness |
| nap_count / nap_min | メイン以外の有効な睡眠 | sleep |
| steps / active_calories | 歩 / kcal | daily_activity |
| fetched_at | 最終取得時刻（JST） | — |

upsert のルール: 日付が既にあれば更新、無ければ追記。新しく取れた値が空のセルは既存値を残す。
fetched_at 以外が同じなら書き込まない。値は RAW で書く（Sheets による日付・時刻の自動変換を避ける）。

## 実データでの検証チェックリスト（未確認事項）

- [x] localhost redirect URI が登録・利用できるか → **可**（`http://localhost:8765/callback` で自動受信できた。2026-12-16）
- [x] `day` が起床日か → **起床日**（2026-12-16、日付をまたいで寝た夜で確認）
- [x] `daily` scope だけで `/sleep` が 200 になるか → **なる**（4エンドポイントとも 200。2026-12-16）
- [x] バックフィルで何日前まで遡れるか → **2024-06-12 まで**（`--backfill-all` の結果の最古日。2026-12-16）
- [x] 自動取り込みの予約（timer）と失敗通知（Webhook）→ **動作確認済み**（2026-12-16）
- [ ] 昼寝がある日の `nap_count` と、アプリでの昼寝の扱いが一致するか
- [x] 直近1日の睡眠スコア・Readiness・合計睡眠・ステージ・HRV がアプリ表示と一致するか（2026-12-16）
  → 一致。ステージで1分ずれた件は丸め方の違いで、修正済み。平均心拍・体温はアプリが少ない桁で表示しているだけ
- [ ] 歩数・活動カロリーが前日分でアプリと一致するか（当日分は Oura のサーバーへの反映が遅れるため比較対象外。
  アプリの大きい kcal は合計消費カロリーで、シートの `active_calories` とは別物）
- [ ] アクセストークンの `expires_in`（実際の有効期間）を確認し、期限切れ後も timer が自動更新し続けるか
  → `expires_in` は **2591999 秒（約30日）**と確認済み（2026-12-16）。自動更新の継続は運用で確認
- [ ] 手入力「睡眠」シートの日付が起床日基準か（体感 vs 測定・相関の結合キーの前提）

## 手入力「睡眠」チャンネルの日付（2026-12-16 決定・B+C案）

Oura の `day`（起床日）と日付キーで突き合わせるため、手入力の睡眠も**起床日**で記録する。
- **B**: 日付を書かずに **0:00〜3:59** に書き込んだ場合は、**前日の分**として記録する（起きた日のうちに書きそびれた場合）
- **C**: 先頭に日付を書けば、その日の分として記録する（例: `12/16 01:14 07:24 1`、`2026-12-16 …`、`12月16日 …`）
- Bot の返事に記録した日付を表示する。シートの列構成と過去の記録は変更しない
- 反映は Bot の再起動後（手順5）
