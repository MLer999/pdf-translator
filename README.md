# PDF Layout-Preserving Translator

レイアウトを保持したままPDFを翻訳するツール。`pdf-slide-translator` 等で起こりがちな「翻訳後のテキストが隣接要素と重なる」問題を、ハイブリッドなアプローチで自動回避します。

## 課題と解決方針

[PROPOSAL.md](./PROPOSAL.md) に詳しく書いていますが、要点は次の通りです。

訳文が原文より長くなって重なる問題に対し、4段階で段階的に対処します。

1. LLMに最大文字数を指示して翻訳（長さ制約付き翻訳）
2. それでも長い場合、周囲の余白を検出してテキストボックスを自動拡張
3. それでも収まらない場合、フォントを段階的に縮小（下限あり）
4. それでも溢れる箇所だけ、より厳しい制約で再翻訳

これでも残った溢れは「警告」としてログ出力し、人手レビューに回せます。

## 必要環境

- Python 3.10+
- `pymupdf`（PDF操作）
- `anthropic`（Claude API。`--dry-run` を使えば不要）

```bash
pip install pymupdf anthropic --break-system-packages
```

Claude APIを使う場合は環境変数 `ANTHROPIC_API_KEY` を設定してください。

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

## 使い方

### 基本

```bash
python pdf_translator.py input.pdf -o output.pdf --src ja --tgt en
```

### プロファイル指定

資料の種類に応じて挙動を切り替えられます。

```bash
# スライド向け（フォント縮小重視、密集レイアウト想定）
python pdf_translator.py slide.pdf --profile slide

# 論文向け（フォント縮小は最小限、品質重視）
python pdf_translator.py paper.pdf --profile paper

# カタログ向け（柔軟性重視、ボックス拡張多め）
python pdf_translator.py catalog.pdf --profile catalog
```

### ドライラン（APIキー不要）

実際の翻訳をモックして、レイアウト処理だけ確認できます。設計の検証用です。

```bash
python pdf_translator.py input.pdf --dry-run
```

### 調整ログ

どのスパンにどんな調整が入ったかをJSONで確認できます。

```bash
python pdf_translator.py input.pdf --log adjustments.json
```

ログには以下が含まれます。

```json
{
  "stats": {
    "total_spans": 142,
    "no_adjustment": 89,
    "shrink_font": 28,
    "expand_box": 21,
    "overflow_warning": 4
  },
  "spans": [
    {
      "source": "機械学習の概要",
      "translation": "Overview of Machine Learning",
      "orig_font_size": 18.0,
      "final_font_size": 14.5,
      "adjustments": ["shrink_font(18.0→14.5pt) + expand_box(right=+12.3pt,bottom=+0.0pt)"]
    }
  ]
}
```

## 全オプション

| オプション | 既定 | 説明 |
|---|---|---|
| `input` | 必須 | 入力PDFファイル |
| `-o`, `--output` | `<入力>_translated.pdf` | 出力PDFファイル |
| `--src` | `ja` | 翻訳元言語コード |
| `--tgt` | `en` | 翻訳先言語コード |
| `--profile` | `slide` | `slide` / `paper` / `catalog` |
| `--min-font-ratio` | profile依存 | フォント縮小の下限（元サイズ比） |
| `--dry-run` | False | API呼び出しなしでテスト |
| `--log` | `<出力>.log.json` | 調整ログ出力先 |
| `--model` | `claude-sonnet-4-5` | 使用するClaudeモデル |

## アーキテクチャ

```
pdf_translator.py
├── TranslationConfig    # 設定／プロファイル
├── Translator           # Claude APIラッパー（バッチ翻訳・長さ制約・再試行）
├── extract_spans()      # PyMuPDFでテキストとbbox/フォント抽出
├── LayoutAnalyzer       # ページ内の余白を検出（ボックス拡張用）
├── Renderer             # 訳文をbboxに収めるロジック + PDF書き戻し
└── PDFTranslationPipeline  # 全体の指揮
```

## 制限事項と既知の問題

- **画像内のテキスト**：ラスタライズされた画像中の文字には対応していません。OCR前処理（Tesseract、PaddleOCR等）を別途行う必要があります。
- **複雑なフォント代替**：原本のフォントが特殊な場合、字幅計測がズレる可能性があります。
- **縦書き → 横書き**：方向転換は未対応。縦書き原文は読めますが、訳文は横書きになります。
- **数式・コード**：そのまま翻訳されるとレイアウトが崩れることがあります。`--profile paper` のフォント縮小最小限設定を推奨。

## 拡張ポイント

将来追加したい機能は [PROPOSAL.md](./PROPOSAL.md) の「5. 拡張ポイント」を参照してください。

- 視覚モデル（VLM）による図表内テキスト解析
- 用語集（glossary）対応
- ローカルLLM対応（OpenAI互換APIへの切り替え）
- WebUI

## ライセンス

このプロトタイプは自由に改変・流用可能です。
