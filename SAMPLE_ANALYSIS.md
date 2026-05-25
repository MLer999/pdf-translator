# サンプルPDFの分析結果と推奨設定

ご提供いただいた3つのサンプルPDFを `pdfminer.six` で分析しました（PyMuPDFが手元環境でインストール不可だったため代用）。それぞれ性格が大きく異なる、よい検証セットになっています。

## サマリ

| ファイル | タイプ | ページ | サイズ | 文字数(5P) | CJK率 | 主要フォント | 主要pt | 推奨profile |
|---|---|---|---|---|---|---|---|---|
| `2026416 第一回講義_s.pdf` | Canvaスライド | 35 | 1440×810pt (16:9) | 205 | 57% | Corporate-Logo-Bold, NotoSansJP-Bold, rounded-mplus-1p-regular | 20-51 | **slide** |
| `veas-article-p137_7.pdf` | 学術論文 | 22 | 439×666pt (B5) | 11834 | 0.2% | Brill-Roman/Italic/Bold | 8-16 | **paper** |
| `案内用_2026_..._授業計画.pdf` | Excel→PDF 表組 | 1 | 841×595pt (A4横) | 1884 | 89% | MS-PGothic, MS-Gothic, BIZ-UDPGothic | **5-8** | **table** ⚠ |

## 各ファイルの特徴と推奨コマンド

### ① Canvaスライド「2026416 第一回講義_s.pdf」

**特徴**：
- 大きな見出し（49pt級）と小さな注釈が混在する典型的なスライド
- 1ページあたりFigure（図要素）が3個・画像が2個と密度が高い
- カスタムフォント（Corporate-Logo-Bold等）を多用 → 字幅計算がズレやすい
- **pdf-slide-translator で問題が起きやすい代表的なケース**

**推奨コマンド（日→英）**：
```bash
python pdf_translator.py "pdf\2026416 第一回講義_s.pdf" --profile slide --src ja --tgt en -o out_slide.pdf --log slide.log.json
```

**予想される挙動**：
- 大きな見出しはフォント縮小余地が十分（49pt→25pt程度まで縮められる）
- 図中テキストはボックス拡張の余地が周囲の図要素に阻まれる箇所がある
- 一部の小さい注釈は再翻訳ループで短縮される可能性

---

### ② 学術論文「veas-article-p137_7.pdf」

**特徴**：
- 英語のみ（Vienna Journal of East Asian Studies）
- 本文密度が非常に高い（5ページで11834文字、本文10-11pt）
- B5サイズ。Brill出版の専門フォント

**推奨コマンド（英→日）**：
```bash
python pdf_translator.py "pdf\veas-article-p137_7.pdf" --profile paper --src en --tgt ja -o out_paper.pdf --log paper.log.json
```

**予想される挙動**：
- 英→日は通常文字数が**減る**ので、テキスト重なりは少ない
- 逆に「ボックスがスカスカ」になりがち（これは別問題、許容範囲）
- ただし、英語の専門用語が長いカナ語に展開される箇所（例：transcription→「トランスクリプション」）で局所的に伸びる
- 脚注の小さいフォント（8pt）は `--profile paper` の `min_font_ratio=0.85` で守られる

---

### ③ Excel由来の表組「案内用_..._授業計画.pdf」⚠️ 最難関

**特徴**：
- **元々フォントが5-8ptと非常に小さい** → フォント縮小不可
- 表組レイアウト：各セルが独立ボックスで、隣接セルにボックス拡張できない
- 日本語89% → 英訳すると確実に伸びる
- これがおそらく今の問題で**最も困るケース**

**推奨コマンド（日→英）**：
```bash
python pdf_translator.py "pdf\案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf" --profile table --src ja --tgt en -o out_table.pdf --log table.log.json
```

**新規追加した `table` プロファイルの方針**：
- フォント縮小はほぼしない（`min_font_ratio=0.90`、5pt未満は縮小禁止）
- ボックス拡張も最小限（`max_box_expand_ratio=1.05`、隣セルを壊さない）
- **代わりに再翻訳ループを3回まで実施**して、訳文の文字数を強引に圧縮する
- これでも収まらない箇所は `overflow_warning` ログに残り、`OVERFLOW` ラベルで識別可能

---

## 実行前の準備（Windows）

PowerShell またはコマンドプロンプトで：

```powershell
# 1. 必要パッケージのインストール
pip install pymupdf anthropic

# 2. APIキー設定（Claudeを使う場合）
$env:ANTHROPIC_API_KEY = "sk-ant-..."

# 3. 作業フォルダに移動
cd C:\Users\jkjgn\Documents\claudecode\PDFtransrator

# 4. まずドライランで動作確認（APIキー不要）
python pdf_translator.py "pdf\案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf" --profile table --dry-run -o test_dryrun.pdf

# 5. 本番実行
python pdf_translator.py "pdf\案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf" --profile table --src ja --tgt en -o out_table.pdf --log table.log.json
```

---

## 結果の見方

各実行で `--log` 指定すると、JSONで詳細レポートが出力されます。

```json
{
  "stats": {
    "total_spans": 142,         ← 翻訳した全テキスト断片数
    "no_adjustment": 89,        ← そのまま入った（理想）
    "shrink_font": 28,          ← フォント縮小で対処
    "expand_box": 21,           ← ボックス拡張で対処
    "overflow_warning": 4       ← それでも溢れた箇所（人手レビュー対象）
  }
}
```

`overflow_warning` が多い場合は：
1. `--profile` を変えて再実行
2. ログ内の該当spanの `source` を確認し、原文側で改行を増やす等の手当て
3. 必要なら手動で訳文を短くしてPDF再生成

---

## 既知のリスク

1. **Canvaのカスタムフォント**：`Corporate-Logo-Bold` 等は PyMuPDF からは標準フォントへフォールバックされるため、字幅計算に最大10〜15%の誤差が出る可能性があります。`min_font_ratio` を保守的に設定済み。
2. **論文の数式・脚注番号**：そのまま翻訳されると意味が変わる場合あり。`paper` プロファイルは品質重視で控えめに動作させていますが、結果のJSONで該当spanを確認することを推奨。
3. **画像内のテキスト**：例えば Canvaスライドの図中のフラットな文字（画像化されたタイトル等）は翻訳されません。OCR前処理が別途必要です。
