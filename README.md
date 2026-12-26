# ふれあいネット 空き通知

川崎市「ふれあいネット」で、決めた施設の空きを毎日 3 回（7:13・15:13・21:13）、その日から見て「5日後〜1か月後」の範囲で調べ、希望の時間帯が空いていたらスマホにプッシュ通知（ntfy）で知らせます。メールも任意で送れます。GitHub Actions で動きます。

**予約はしません。ログインもしません。** 誰でも見られる「施設空き状況」の画面だけを見ます。予約は通知を見てご自身でどうぞ。

## 大事なこと

- **2027年3月12日 17時で今のふれあいネットは終わり、3月16日から新システムに変わります。** 画面が変わるので、このツールはそのままでは動かなくなります。
- サイトに負担をかけないよう、1日3回・画面ごとに少し待つ作りにしています。パソコン用画面の「複合検索」で1画面に1週間分を出すので、今の設定（テニス22面＋体育館6面×約4週）でも1回あたり140画面ほど、7〜10分で終わる見込みです。回数を増やさないでください。

## 設定

1. **スマホに ntfy アプリを入れる（Android）**
   - Google Play で「ntfy」（作者 Philipp Heckel）を入れて開く。
   - 右下の **＋** を押し、「トピック名」に推測されにくい長い名前を入れて **購読（Subscribe）**。例: `fureai-onoko-7q3k9xw2m4`
   - ntfy.sh のトピックは、**名前を知っている人なら誰でも読めて、送れます。** 短い名前や分かりやすい名前は避けてください。

2. **Settings → Secrets and variables → Actions → New repository secret** で次を登録する。

   | 名前 | 入れるもの |
   |---|---|
   | `NTFY_TOPIC` | 1 で決めたトピック名（必須） |
   | `MAIL_USERNAME` | メールでも受け取りたいときの送信元 Gmail アドレス（任意） |
   | `MAIL_APP_PASSWORD` | その Gmail の「アプリ パスワード」（任意） |
   | `MAIL_TO` | メールの宛先（任意。省略すると `MAIL_USERNAME` 宛） |

   メールの Secrets がなくても動きます。ふれあいネットの利用者番号・パスワード（`FUREAI_ID` など）は使いません。登録してあれば削除して大丈夫です。

3. 調べる施設・日付・時間帯を `config.yml` に書く（下）。

## 調べる予定の書き方

`config.yml` に書きます（チャットで伝えれば Claude が書き換えます）。

```yaml
range:
  from_days: 5      # 実行日の5日後から
  to_months: 1      # 1か月後（来月の同じ日）まで

targets:
  - name: テニス
    building: 等々力テニスコート        # 館名（ふれあいネットの表示どおり）
    facilities: all                     # 館の施設を全部たどる
    facility_match: テニス場            # そのうち名前にこれを含むものだけ見る
    weekday_slots: ["1830"]             # 平日に見る時間帯
    weekend_slots: all                  # 土日は全部
    holiday_as: weekend                 # 平日の祝日は土日扱い
  - name: 体育館
    building: 高津スポーツセンター
    facilities: [大体育室半面Ａ, 大体育室半面Ｂ]   # 施設を名前で指定
    weekday_slots: [夜間]               # weekend_slots を書かない = 土日は見ない
    holiday_as: weekday                 # 平日の祝日も平日扱い（夜間を見る）
```

施設（2026年12月にふれあいネットで確認）:

| 館名 | 施設名 | 時間帯 |
|---|---|---|
| 等々力テニスコート | 等々力テニス場１〜１０ | 0900 1200 1400 1600 1830 |
| 富士見テニスコート | 富士見テニス場１〜１２ | 0900 1100 1300 1500 1700 1830 |
| 高津スポーツセンター | 大体育室半面Ａ／Ｂ | 午前 午後１ 午後２ 夜間 |
| とどろきアリーナ | サブアリーナ半面Ａ／Ｂ | 午前 午後１ 午後２ 夜間 |
| カルッツかわさき | 大体育室（半面Ａ）／（半面Ｂ） | 午前 午後１ 午後２ 夜間 |

祝日は `fureai.py` の `HOLIDAYS` に2027年末まで入れてあります。年末年始（12/29〜1/3）は休館日なので空きは出ません。

## 試し運転

1. **Actions → ふれあいネット空き通知 → Run workflow** で「通知のテストだけする」にチェックして実行 → スマホに「ふれあいネット: 通知のテスト」が届くか確認。
2. チェックを外してもう一度実行 → ログに「等々力テニス場1: 4週ぶん読みました」のように出れば、GitHub からサイトに届いています。希望の時間帯に空きがあれば通知が来ます（通知を押すとふれあいネットが開きます）。
   - 「トップ画面が開けません」や接続エラーなら、海外からのアクセスが断られています。その場合は家の Mac で動かす形に切り替えます。
   - 失敗したら、実行結果ページ下の **Artifacts → screens** に画面の画像が入っています。

## 外部から起動する（時間どおりに動かす）

GitHub の定時実行は遅れたり飛ばされたりするので、無料の cron サービス（cron-job.org）から 7:13・15:13・21:13 に「今すぐ実行」を送ります。
GitHub 側の定時実行は予備として残してあり、前の確認から6時間以内なら何もせず終わります。

1. **トークンを作る（GitHub）**: Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token
   - Repository access: **Only select repositories** → `fureai-auto` だけ
   - Permissions → Repository permissions → **Actions: Read and write**（ほかは触らない。Metadata: Read は自動で付きます）
   - 有効期限を決めて作成し、表示された値をコピー（チャットには貼らないでください）
2. **cron-job.org に登録**: アカウントを作り、CREATE CRONJOB
   - URL: `https://api.github.com/repos/koutnkh0322-droid/fureai-auto/actions/workflows/fureai.yml/dispatches`
   - 実行時刻: タイムゾーン Asia/Tokyo、毎日 7・15・21時の13分
   - ADVANCED: Request method **POST**、Request body `{"ref":"main"}`
   - Headers: `Accept: application/vnd.github+json` / `Authorization: Bearer （トークン）` / `X-GitHub-Api-Version: 2022-11-28`
   - 保存して TEST RUN → 応答が **204** なら成功。Actions に workflow_dispatch の実行が1つ増えます。
3. トークンの期限が切れると外部起動は止まります（予備の定時実行は動き続けます）。期限前に作り直して、cron-job.org の Authorization を差し替えてください。

## 毎日の動き

- 毎日 7:13・15:13・21:13（日本時間）に実行。外部の cron サービスから起動し、GitHub の定時実行は予備です（上）。時間は `.github/workflows/fureai.yml` の `cron` で変えられます（UTC 表記。日本時間 − 9 時間）。
- 同じ空きは1回だけ知らせます（埋まってまた空けば再度）。毎回知らせてほしいときは `config.yml` の `notify_every_time` を `true` に。
- 調べられなかったときも通知します。調べる日付は毎朝自動でずれていきます。
- GitHub は、60日間リポジトリに変更がないと定時実行を止めます。止まったら Actions 画面から再開してください。
