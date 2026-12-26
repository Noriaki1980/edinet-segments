# edinet-segments

EDINET（金融庁）の有価証券報告書XBRLから、日本株のセグメント情報（事業別の売上・セグメント利益、地域別の売上）を抽出し、
`data/seg/<証券コード>.txt` に書き出します。Excel（Stock_Analysis_Tool の Segment シート）は、ティッカーが `.T` のとき
このファイルを WEBSERVICE 関数で自動で読み込みます。

## セットアップ（初回のみ）

1. **EDINET APIキーを発行**：EDINET の「API利用登録」でアカウントを作り、APIキー（Subscription-Key）を発行。
2. **GitHubに公開リポジトリを作成**：名前は `edinet-segments`（別名でも可。その場合はExcelのURLも合わせる）。
   このフォルダの中身をそのまま push。
   - Excel の WEBSERVICE は認証できないため、**公開（Public）リポジトリ**にする必要があります。中身は公開開示情報のみです。
3. **APIキーを登録**：リポジトリの Settings → Secrets and variables → Actions → New repository secret
   - Name: `EDINET_API_KEY`　Value: 発行したキー
4. **初回実行**：Actions タブ → *Update EDINET segments* → *Run workflow*（tickers 欄は空でOK）。
   - 初回は過去9年分の書類一覧を新しい順にスキャンして索引（`data/edinet_index.csv`）を作ります。1回75分の上限があり、
     残りは毎朝の定期実行（07:17 JST）で続きから進みます。ソニーの直近の有報は初回で見つかります。過去分は索引が埋まるにつれて揃います。
5. **Excel**：Segment シート C133 の URL の `YOUR-GITHUB-USER` を自分の GitHub ユーザー名に置き換える。
   - `https://raw.githubusercontent.com/<ユーザー名>/edinet-segments/main/data/seg/`
   - COVER の Ticker を `6758.T` にすると、Segment の137・158行目が EDINET データに切り替わります（K133 に状態表示）。

## 対象銘柄（全上場企業）

- 2時間ごとの自動実行で、目録（`data/edinet_index.csv`）にある**全上場企業**のファイルを作ります（`--all`）。
  1回の実行は最大約5時間で、未作成の会社（現在も上場中の会社を優先、上場廃止済みは最後）から順に進み、続きは次の実行で再開します。
- そろったあとは、新しい有報が出た会社だけを作り直します（それ以外はダウンロードしません）。
- `tickers.txt` の銘柄は毎回**最優先**で処理し、診断ファイル（`data/diag/<コード>.txt`）も出力します。よく見る銘柄はここに入れておくと確実です。
- 単一セグメントの会社は、見出し行だけのファイル（`no segment breakdown in the annual report (single segment)`）を出力します。
- 進み具合は `data/seg/_status.txt`（`companies built: 済/全体`）で確認できます。

## 出力形式（data/seg/6758.txt）

```
#|6758|ソニーグループ株式会社|IFRS|JPY|updated 2026-12-15 · latest FYE 2026-03-31 · 9 FYs
B|2026|Game & Network Services|<売上>|<セグメント利益>|2026-03-31
G|2026|Japan|<売上>||2026-03-31
```

- `B` = 事業別（OperatingSegmentsAxis）、`G` = 地域別。年度ラベルは**決算期末の年**（2026年3月期 = 2026）。
  Excel 側の年度が期首の年（2025）で付いている場合は、Segment!J133（FY label shift）を `1` にします。
- 金額は円（Excel 側で百万円に換算）。売上は「外部顧客への売上高」を優先。合計行（報告セグメント計・連結合計）は除外し、
  調整額はマイナスの行として残します（Excel の控除項目の処理で扱われます）。
- 各年度は、その年度を当期とする有報の値（当初報告値）を使い、ない年度だけ翌年の有報の前期列で補います。推計値は使いません。
- セグメント名は英語ラベル（なければ日本語）。日本語にしたい場合は workflow の `SEG_LABEL_LANG: ja`。

## 注意

- 有報は年1回のため、データは決算期末から約3か月遅れます。四半期のセグメント情報は対象外です。
- XBRL の要素名は会社によって異なるため、売上・利益の要素は名前から自動判定しています。Actions のログに会社ごとの
  判定結果（`elements=...`）が出るので、違和感があればそのログを確認してください。
- オフラインの自己テスト：`python tests/test_pipeline.py`（EDINET形式の合成データで抽出ロジックを検証）。
