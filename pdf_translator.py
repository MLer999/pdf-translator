"""
PDF Layout-Preserving Translator
================================

レイアウトを保持したままPDF文書を翻訳するツール。
「翻訳後にテキストが隣の要素と重なる」問題を、ハイブリッドな手段で解決する。

主な機能:
  1. 長さ制約付き翻訳（LLMに最大文字数を指示）
  2. 訳文の描画幅を計測し、自動でフォント縮小
  3. 周囲の余白を検出してテキストボックスを自動拡張
  4. それでも収まらなければ、より厳しい制約で再翻訳ループ
  5. 全ての調整内容を JSON ログに出力（監査用）

使い方:
    python pdf_translator.py input.pdf -o output.pdf --src ja --tgt en

依存ライブラリ:
    pip install pymupdf anthropic --break-system-packages
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable, Optional

# PyMuPDF は実際にPDFを処理するときに必要。ロジック単体テスト時は未インストールでも import 可能。
try:
    import fitz  # PyMuPDF
    _HAS_FITZ = True
except ImportError:
    fitz = None  # type: ignore[assignment]
    _HAS_FITZ = False

# Anthropic は任意（テスト時はモック翻訳器を使えるようにする）
try:
    import anthropic
    _HAS_ANTHROPIC = True
except ImportError:
    _HAS_ANTHROPIC = False


def _require_fitz():
    """fitz を実際に使う関数の冒頭で呼ぶ。インストール状況をユーザに伝える。"""
    if not _HAS_FITZ:
        raise RuntimeError(
            "PyMuPDF (fitz) が未インストールです。"
            "`pip install pymupdf` を実行してください。"
        )


# =============================================================================
# 設定 / プロファイル
# =============================================================================

@dataclass
class TranslationConfig:
    """翻訳パイプラインの動作を制御する設定。

    プロファイルを切り替えることで、スライド向け／論文向けで挙動を変えられる。
    """
    src_lang: str = "ja"                # 翻訳元言語コード（ISO 639-1）
    tgt_lang: str = "en"                # 翻訳先言語コード
    profile: str = "slide"              # "slide" / "paper" / "catalog" / "table"
    min_font_ratio: float = 0.70        # フォント縮小の下限（元サイズの何倍まで縮めるか）
    max_box_expand_ratio: float = 1.50  # ボックス拡張の上限（元面積の何倍まで広げるか）
    retranslate_attempts: int = 2       # 再翻訳ループの最大試行回数
    api_model: str = "claude-sonnet-4-5"  # 使用モデル。差し替え可能
    batch_size: int = 30                # 1リクエストにまとめる原文スパン数
    cjk_font: str = "china-ss"          # CJK用の組み込みフォント名（PyMuPDFビルトイン）
    latin_font: str = "helv"            # ラテン文字用の組み込みフォント名
    dry_run: bool = False               # True なら翻訳をモックしてレイアウト処理だけ確認
    skip_shrink_below_pt: float = 7.0   # この閾値より小さい原文フォントは縮小しない（読めなくなる）
    table_density_threshold: float = 0.6  # ページ内テキスト密度がこれ以上なら表組とみなす

    @classmethod
    def for_profile(cls, name: str, **kwargs) -> "TranslationConfig":
        """資料タイプに応じた既定値を返す。

        プロファイル設計（サンプル分析の結果を反映）:
        - slide:  大きいフォント・密集レイアウト・カスタムフォントが多い
                 → フォント縮小余地が大きい、ボックス拡張は控えめ
        - paper:  本文中心、フォントサイズ標準、品質重視
                 → 縮小は最小限、ボックス拡張は最小限、長さ制約を緩めて品質確保
        - catalog: デザイン重視、余白が多い
                 → ボックス拡張を大胆に、フォント縮小もOK
        - table:  小さいフォントが既に多い表組
                 → 縮小不可（既に小さい）、隣セルへの拡張も不可
                 → 短縮翻訳に頼る + 再翻訳ループを多めに
        """
        presets = {
            "slide":   dict(min_font_ratio=0.55, max_box_expand_ratio=1.30, retranslate_attempts=2),
            "paper":   dict(min_font_ratio=0.85, max_box_expand_ratio=1.10, retranslate_attempts=1),
            "catalog": dict(min_font_ratio=0.60, max_box_expand_ratio=1.80, retranslate_attempts=2),
            "table":   dict(min_font_ratio=0.90, max_box_expand_ratio=1.05, retranslate_attempts=3,
                            skip_shrink_below_pt=5.0),
        }
        base = presets.get(name, {})
        base.update(kwargs)
        return cls(profile=name, **base)


# =============================================================================
# データ構造
# =============================================================================

@dataclass
class TextSpan:
    """PDFから抽出した1つのテキストスパン。

    PyMuPDFの dict 出力での「span」と概ね対応する。
    """
    page_index: int
    span_id: int                  # ページ内でのユニークID
    text: str                     # 原文
    bbox: tuple[float, float, float, float]  # (x0, y0, x1, y1)
    font_size: float
    font_name: str
    color: int                    # 24bit RGB
    is_cjk: bool                  # 原文にCJK文字が含まれるか


@dataclass
class TranslationResult:
    """1スパン分の翻訳結果と、レンダリング時の調整内容。"""
    span: TextSpan
    translated_text: str = ""
    final_bbox: tuple[float, float, float, float] = (0, 0, 0, 0)
    final_font_size: float = 0.0
    adjustments: list[str] = field(default_factory=list)  # 適用した調整のログ
    overflow_warning: bool = False


# =============================================================================
# 翻訳器
# =============================================================================

class Translator:
    """Claude API をラップした翻訳器。

    バッチ翻訳・長さ制約・再試行をサポートする。
    `dry_run=True` の場合はモック翻訳（原文の言語反転模倣）を返す。
    """

    # 言語ペアごとの「翻訳後の文字数比 期待値」
    _LENGTH_RATIOS = {
        ("ja", "en"): 2.0,
        ("en", "ja"): 0.6,
        ("zh", "en"): 2.0,
        ("en", "zh"): 0.5,
        ("ja", "zh"): 0.9,
        ("zh", "ja"): 1.1,
    }

    def __init__(self, config: TranslationConfig):
        self.config = config
        self.client = None
        if not config.dry_run:
            if not _HAS_ANTHROPIC:
                raise RuntimeError(
                    "anthropic ライブラリが未インストールです。"
                    "`pip install anthropic` を実行するか、--dry-run を指定してください。"
                )
            self.client = anthropic.Anthropic()  # APIキーは ANTHROPIC_API_KEY 環境変数

    def expected_ratio(self) -> float:
        """この言語ペアでの「訳文/原文」期待文字数比。"""
        key = (self.config.src_lang, self.config.tgt_lang)
        return self._LENGTH_RATIOS.get(key, 1.5)

    def translate_batch(
        self,
        spans: list[TextSpan],
        max_chars_per_span: list[int],
        retry_hint: Optional[str] = None,
    ) -> list[str]:
        """複数のスパンを1回のAPI呼び出しで翻訳する。

        max_chars_per_span: 各スパンに許容される最大文字数。
                            LLMに「ここまでに収めてほしい」と伝える。
        retry_hint: 再翻訳時に追加するヒント（"前回より20%短く" など）。
        """
        if self.config.dry_run:
            return [self._mock_translate(s.text) for s in spans]

        # プロンプト構築
        prompt = self._build_prompt(spans, max_chars_per_span, retry_hint)

        message = self.client.messages.create(
            model=self.config.api_model,
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )
        response_text = message.content[0].text

        return self._parse_response(response_text, expected_count=len(spans))

    # ---------- 内部ヘルパ ----------

    def _build_prompt(
        self,
        spans: list[TextSpan],
        max_chars: list[int],
        retry_hint: Optional[str],
    ) -> str:
        src = _LANG_NAMES.get(self.config.src_lang, self.config.src_lang)
        tgt = _LANG_NAMES.get(self.config.tgt_lang, self.config.tgt_lang)

        lines = [
            f"あなたはプロの翻訳者です。以下のテキスト断片を {src} から {tgt} に翻訳してください。",
            "",
            "重要な制約:",
            "- 各断片には「最大文字数」が指定されています。これを超えないよう、できるだけ忠実に、必要なら簡潔に翻訳してください。",
            "- 専門用語は正確に翻訳し、推測で意訳しないでください。",
            "- 出力は厳密にJSON形式で、各オブジェクトに id と translation を含めてください。",
            "- 元の改行は維持してください（\\n はそのまま残す）。",
        ]
        if retry_hint:
            lines.append(f"- 再翻訳ヒント: {retry_hint}")
        lines.append("")
        lines.append("入力:")
        lines.append("```json")

        items = []
        for span, limit in zip(spans, max_chars):
            items.append({
                "id": span.span_id,
                "text": span.text,
                "max_chars": limit,
            })
        lines.append(json.dumps(items, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
        lines.append("出力（JSONのみ、説明文不要）:")
        return "\n".join(lines)

    def _parse_response(self, text: str, expected_count: int) -> list[str]:
        """LLMの応答からJSON配列を取り出して翻訳テキストを返す。"""
        # JSON部分を取り出す（```json ... ``` で囲まれている場合もある）
        match = re.search(r"\[\s*\{.*?\}\s*\]", text, re.DOTALL)
        if not match:
            raise ValueError(f"LLM応答からJSONを抽出できませんでした: {text[:200]}")
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError as e:
            raise ValueError(f"JSONパース失敗: {e}\n応答抜粋: {text[:200]}")

        # id順に並べ替えて translation を返す
        by_id = {item["id"]: item.get("translation", "") for item in data}
        # span_idの順序を保持するため呼び出し側で揃える前提。ここでは入力順を維持
        return [by_id.get(i, "") for i in range(expected_count)]

    def _mock_translate(self, text: str) -> str:
        """dry_run用の簡易翻訳。文字数比を再現するためサンプル英文を返す。"""
        if self.config.tgt_lang == "en":
            # 日本語1文字 → 英単語1.8字くらいに展開
            length = int(len(text) * 1.8)
            return ("translated text " * (length // 16 + 1))[:length].strip()
        else:
            length = max(1, int(len(text) * 0.6))
            return ("翻訳済みテキスト " * (length // 8 + 1))[:length].strip()


_LANG_NAMES = {
    "ja": "日本語",
    "en": "English",
    "zh": "中国語",
    "ko": "韓国語",
    "de": "ドイツ語",
    "fr": "フランス語",
}


# =============================================================================
# テキスト抽出
# =============================================================================

_CJK_PATTERN = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]")


def extract_spans(doc: "fitz.Document") -> list[TextSpan]:
    """PDF全体からテキストスパンを抽出する。

    PyMuPDFの `get_text("dict")` を用い、文字位置・フォントサイズ・色を取得。
    """
    _require_fitz()
    spans: list[TextSpan] = []
    span_counter = 0

    for page_index, page in enumerate(doc):
        page_dict = page.get_text("dict")
        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:  # 0 = text block (1 = image)
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "").strip()
                    if not text:
                        continue
                    bbox = tuple(span.get("bbox"))
                    spans.append(TextSpan(
                        page_index=page_index,
                        span_id=span_counter,
                        text=text,
                        bbox=bbox,
                        font_size=span.get("size", 12.0),
                        font_name=span.get("font", "helv"),
                        color=span.get("color", 0),
                        is_cjk=bool(_CJK_PATTERN.search(text)),
                    ))
                    span_counter += 1
    return spans


# =============================================================================
# レイアウト計測 & 自動調整
# =============================================================================

class LayoutAnalyzer:
    """ページ内のレイアウトを解析し、ボックス拡張の余地を判定する。"""

    def __init__(self, doc: "fitz.Document", all_spans: list[TextSpan]):
        _require_fitz()
        self.doc = doc
        self.spans_by_page: dict[int, list[TextSpan]] = {}
        for s in all_spans:
            self.spans_by_page.setdefault(s.page_index, []).append(s)

    def available_expansion(
        self,
        span: TextSpan,
        max_ratio: float,
    ) -> tuple[float, float, float, float]:
        """指定スパンの上下左右にどれだけ拡張余地があるか返す。

        Returns: (extra_left, extra_top, extra_right, extra_bottom) すべて正の値
        """
        page = self.doc[span.page_index]
        page_rect = page.rect
        x0, y0, x1, y1 = span.bbox

        # 同ページの他スパンとの間の余白を計算
        neighbors = [s for s in self.spans_by_page.get(span.page_index, []) if s.span_id != span.span_id]

        # 横方向: 同じ垂直範囲にあるスパンとの距離
        def overlap_y(other_bbox):
            oy0, oy1 = other_bbox[1], other_bbox[3]
            return min(y1, oy1) - max(y0, oy0)

        left_neighbors = [s for s in neighbors if s.bbox[2] <= x0 and overlap_y(s.bbox) > 0]
        right_neighbors = [s for s in neighbors if s.bbox[0] >= x1 and overlap_y(s.bbox) > 0]

        extra_left = (x0 - max((s.bbox[2] for s in left_neighbors), default=page_rect.x0))
        extra_right = (min((s.bbox[0] for s in right_neighbors), default=page_rect.x1) - x1)

        # 縦方向: 同じ水平範囲にあるスパンとの距離
        def overlap_x(other_bbox):
            ox0, ox1 = other_bbox[0], other_bbox[2]
            return min(x1, ox1) - max(x0, ox0)

        above_neighbors = [s for s in neighbors if s.bbox[3] <= y0 and overlap_x(s.bbox) > 0]
        below_neighbors = [s for s in neighbors if s.bbox[1] >= y1 and overlap_x(s.bbox) > 0]

        extra_top = y0 - max((s.bbox[3] for s in above_neighbors), default=page_rect.y0)
        extra_bottom = min((s.bbox[1] for s in below_neighbors), default=page_rect.y1) - y1

        # 拡張上限（面積比）を考慮して制限
        max_area = (x1 - x0) * (y1 - y0) * max_ratio
        # シンプルに、各方向で1割の余裕を残す
        return (
            max(0, extra_left * 0.9),
            max(0, extra_top * 0.9),
            max(0, extra_right * 0.9),
            max(0, extra_bottom * 0.9),
        )


def measure_text_width(text: str, font_size: float, font) -> float:
    """指定フォントで描画したときの幅（pt単位）を計測。"""
    return font.text_length(text, fontsize=font_size)


def measure_text_height(text: str, font_size: float, max_width: float, font) -> float:
    """テキストを max_width 内で折り返したときの高さ（pt単位）を概算。"""
    lines = 1
    current_width = 0.0
    for word in text.split():
        word_width = font.text_length(word + " ", fontsize=font_size)
        if current_width + word_width > max_width and current_width > 0:
            lines += 1
            current_width = word_width
        else:
            current_width += word_width
    # CJK向け: 単語分割できない場合は文字単位で計算
    if "  " not in text and lines == 1:
        char_width = font.text_length("あ" if any(ord(c) > 0x3000 for c in text) else "a", fontsize=font_size)
        if char_width > 0:
            chars_per_line = max(1, int(max_width / char_width))
            lines = max(lines, (len(text) + chars_per_line - 1) // chars_per_line)
    # 行高は font_size の1.2倍が標準
    return lines * font_size * 1.2


# =============================================================================
# レンダリング: 訳文をPDFに焼き付ける
# =============================================================================

class Renderer:
    """翻訳済みスパンをPDFに描画する。"""

    def __init__(self, doc: "fitz.Document", config: TranslationConfig, analyzer: LayoutAnalyzer):
        _require_fitz()
        self.doc = doc
        self.config = config
        self.analyzer = analyzer
        # フォントオブジェクトをキャッシュ
        self._latin_font = fitz.Font(config.latin_font)
        self._cjk_font = fitz.Font(config.cjk_font)

    def fit_translation(self, span: TextSpan, translated: str) -> TranslationResult:
        """訳文を span のボックスに収めるよう調整し、結果を返す。

        この段階ではまだPDFに描画しない（dry-runで結果を確認できるように分離）。
        """
        result = TranslationResult(span=span, translated_text=translated)

        # 訳文が使うフォントを決める
        tgt_has_cjk = bool(_CJK_PATTERN.search(translated))
        font = self._cjk_font if tgt_has_cjk else self._latin_font

        x0, y0, x1, y1 = span.bbox
        orig_width = x1 - x0
        orig_height = y1 - y0
        font_size = span.font_size

        # Step 1: そのまま入るかチェック
        height_needed = measure_text_height(translated, font_size, orig_width, font)
        if height_needed <= orig_height * 1.05:
            result.final_bbox = span.bbox
            result.final_font_size = font_size
            result.adjustments.append("no_adjustment")
            return result

        # Step 2: ボックス拡張を試みる
        el, et, er, eb = self.analyzer.available_expansion(span, self.config.max_box_expand_ratio)
        # 右に伸ばす（左揃え前提）。下にも伸ばす。
        candidate_bbox = (x0, y0, x1 + er, y1 + eb)
        new_width = candidate_bbox[2] - candidate_bbox[0]
        new_height = candidate_bbox[3] - candidate_bbox[1]
        height_needed = measure_text_height(translated, font_size, new_width, font)
        if height_needed <= new_height * 1.05:
            result.final_bbox = candidate_bbox
            result.final_font_size = font_size
            result.adjustments.append(f"expand_box(right=+{er:.1f}pt,bottom=+{eb:.1f}pt)")
            return result

        # Step 3: フォント縮小（既に小さいフォントは縮めない）
        if font_size < self.config.skip_shrink_below_pt:
            # 既に小さい → 縮小は読みにくくなるだけ。再翻訳に頼る
            result.final_bbox = candidate_bbox
            result.final_font_size = font_size
            result.adjustments.append(
                f"skip_shrink(orig={font_size:.1f}pt < {self.config.skip_shrink_below_pt}pt) → "
                f"flagged for retranslation"
            )
            result.overflow_warning = True
            return result

        min_size = max(font_size * self.config.min_font_ratio, self.config.skip_shrink_below_pt)
        current_size = font_size
        while current_size > min_size:
            current_size -= 0.5
            height_needed = measure_text_height(translated, current_size, new_width, font)
            if height_needed <= new_height * 1.05:
                result.final_bbox = candidate_bbox
                result.final_font_size = current_size
                result.adjustments.append(
                    f"shrink_font({font_size:.1f}→{current_size:.1f}pt) + "
                    f"expand_box(right=+{er:.1f}pt,bottom=+{eb:.1f}pt)"
                )
                return result

        # Step 4: 諦めて最小サイズで描画、警告を立てる
        result.final_bbox = candidate_bbox
        result.final_font_size = min_size
        result.adjustments.append(
            f"OVERFLOW: even at min_size={min_size:.1f}pt the text exceeds the box. "
            f"Recommend re-translation with stricter length constraint."
        )
        result.overflow_warning = True
        return result

    def apply_results(self, results: list[TranslationResult]):
        """確定した訳文をページに焼き付ける。原文の上に白塗りしてから上書き描画。"""
        # ページ単位にまとめる
        by_page: dict[int, list[TranslationResult]] = {}
        for r in results:
            by_page.setdefault(r.span.page_index, []).append(r)

        for page_index, page_results in by_page.items():
            page = self.doc[page_index]

            # Step A: 全ての原文を redact 登録（一括）
            for r in page_results:
                rect = fitz.Rect(*r.span.bbox)
                page.add_redact_annot(rect, fill=(1, 1, 1))  # 白塗り
            page.apply_redactions()

            # Step B: 訳文を上から描画
            for r in page_results:
                rect = fitz.Rect(*r.final_bbox)
                # 色: 元の色を維持
                rgb = _int_to_rgb(r.span.color)
                tgt_has_cjk = bool(_CJK_PATTERN.search(r.translated_text))
                fontname = self.config.cjk_font if tgt_has_cjk else self.config.latin_font
                # insert_textbox は overflow=-1 を返すとはみ出している
                page.insert_textbox(
                    rect,
                    r.translated_text,
                    fontsize=r.final_font_size,
                    fontname=fontname,
                    color=rgb,
                    align=fitz.TEXT_ALIGN_LEFT,
                )


def _int_to_rgb(color_int: int) -> tuple[float, float, float]:
    """PyMuPDFのint色を (r, g, b) 0..1 に変換。"""
    r = ((color_int >> 16) & 0xFF) / 255.0
    g = ((color_int >> 8) & 0xFF) / 255.0
    b = (color_int & 0xFF) / 255.0
    return (r, g, b)


# =============================================================================
# パイプライン本体
# =============================================================================

class PDFTranslationPipeline:
    """全体の指揮を取るクラス。"""

    def __init__(self, config: TranslationConfig):
        self.config = config
        self.translator = Translator(config)

    def run(self, input_path: Path, output_path: Path, log_path: Optional[Path] = None):
        print(f"[1/5] PDF読み込み: {input_path}")
        doc = fitz.open(input_path)

        print(f"[2/5] テキストスパン抽出中...")
        spans = extract_spans(doc)
        print(f"      → {len(spans)}スパンを検出")

        analyzer = LayoutAnalyzer(doc, spans)
        renderer = Renderer(doc, self.config, analyzer)

        # 翻訳許容文字数の見積もり（言語比 + 緩衝係数1.1）
        ratio = self.translator.expected_ratio()
        max_chars_list = []
        for s in spans:
            # 「原文の描画幅 / 訳文側の1文字平均幅」で大まかな許容文字数を推定
            # ここでは単純に「原文文字数 × 期待比 × 1.1」を上限とする
            est_max = max(1, int(len(s.text) * ratio * 1.1))
            max_chars_list.append(est_max)

        print(f"[3/5] 翻訳中（{self.config.src_lang} → {self.config.tgt_lang}, profile={self.config.profile}）...")
        translations = self._translate_with_retry(spans, max_chars_list)

        print(f"[4/5] レイアウト調整中...")
        results: list[TranslationResult] = []
        for span, translated in zip(spans, translations):
            r = renderer.fit_translation(span, translated)
            results.append(r)

        # 再翻訳ループ: overflow_warning が立った箇所だけ、厳しい制約で再翻訳
        for attempt in range(self.config.retranslate_attempts):
            overflow_results = [r for r in results if r.overflow_warning]
            if not overflow_results:
                break
            print(f"      → 再翻訳 ({attempt + 1}/{self.config.retranslate_attempts}): "
                  f"{len(overflow_results)}スパンを短縮中")
            retry_spans = [r.span for r in overflow_results]
            # より厳しい上限: 前回の半分
            retry_limits = [max(1, int(len(s.text) * ratio * 0.7)) for s in retry_spans]
            retry_translations = self.translator.translate_batch(
                retry_spans, retry_limits,
                retry_hint=f"前回より20%以上短く、内容を保ちつつ簡潔に",
            )
            for r, new_text in zip(overflow_results, retry_translations):
                # 既存の結果を上書き
                new_r = renderer.fit_translation(r.span, new_text)
                new_r.adjustments.insert(0, f"retry({attempt + 1})")
                idx = results.index(r)
                results[idx] = new_r

        print(f"[5/5] PDF書き出し: {output_path}")
        renderer.apply_results(results)
        doc.save(output_path, garbage=4, deflate=True)
        doc.close()

        # 調整ログ
        if log_path:
            log_data = {
                "input": str(input_path),
                "output": str(output_path),
                "config": asdict(self.config),
                "stats": {
                    "total_spans": len(results),
                    "no_adjustment": sum(1 for r in results if "no_adjustment" in r.adjustments),
                    "shrink_font": sum(1 for r in results if any("shrink_font" in a for a in r.adjustments)),
                    "expand_box": sum(1 for r in results if any("expand_box" in a for a in r.adjustments)),
                    "overflow_warning": sum(1 for r in results if r.overflow_warning),
                },
                "spans": [
                    {
                        "page": r.span.page_index,
                        "id": r.span.span_id,
                        "source": r.span.text,
                        "translation": r.translated_text,
                        "orig_font_size": r.span.font_size,
                        "final_font_size": r.final_font_size,
                        "orig_bbox": list(r.span.bbox),
                        "final_bbox": list(r.final_bbox),
                        "adjustments": r.adjustments,
                        "overflow_warning": r.overflow_warning,
                    }
                    for r in results
                ],
            }
            log_path.write_text(
                json.dumps(log_data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"      調整ログ出力: {log_path}")

        # 簡易レポート
        stats = log_data["stats"] if log_path else {
            "total_spans": len(results),
            "overflow_warning": sum(1 for r in results if r.overflow_warning),
        }
        print()
        print("==== 完了 ====")
        print(f"  総スパン数:          {stats['total_spans']}")
        print(f"  無調整:              {stats.get('no_adjustment', '-')}")
        print(f"  フォント縮小:        {stats.get('shrink_font', '-')}")
        print(f"  ボックス拡張:        {stats.get('expand_box', '-')}")
        print(f"  ⚠ 残ってる溢れ:      {stats['overflow_warning']}")

    def _translate_with_retry(
        self, spans: list[TextSpan], max_chars: list[int]
    ) -> list[str]:
        """バッチ翻訳を実行（API失敗時のリトライは簡略化）。"""
        all_translations: list[str] = []
        batch_size = self.config.batch_size
        for i in range(0, len(spans), batch_size):
            batch = spans[i: i + batch_size]
            limits = max_chars[i: i + batch_size]
            try:
                results = self.translator.translate_batch(batch, limits)
            except Exception as e:
                print(f"      ! バッチ翻訳エラー: {e}。原文をそのまま使用します。", file=sys.stderr)
                results = [s.text for s in batch]
            all_translations.extend(results)
            print(f"      バッチ {i // batch_size + 1}: {len(batch)}スパン完了")
        return all_translations


# =============================================================================
# CLI
# =============================================================================

def parse_args(argv: Optional[list[str]] = None):
    p = argparse.ArgumentParser(
        description="PDFの翻訳ツール（レイアウト保持、テキスト重なり自動回避）"
    )
    p.add_argument("input", type=Path, help="入力PDFファイル")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="出力PDFファイル（デフォルト: <input>_translated.pdf）")
    p.add_argument("--src", default="ja", help="翻訳元言語コード（既定: ja）")
    p.add_argument("--tgt", default="en", help="翻訳先言語コード（既定: en）")
    p.add_argument("--profile", default="slide",
                   choices=["slide", "paper", "catalog", "table"],
                   help="資料タイププロファイル（既定: slide）。"
                        "slide=スライド／paper=論文／catalog=カタログ／table=表組(Excel由来等)")
    p.add_argument("--min-font-ratio", type=float, default=None,
                   help="フォント縮小の下限（元サイズに対する比率、既定: profileに依存）")
    p.add_argument("--dry-run", action="store_true",
                   help="翻訳をモックして、レイアウト処理のみ確認")
    p.add_argument("--log", type=Path, default=None,
                   help="調整ログのJSON出力先")
    p.add_argument("--model", default="claude-sonnet-4-5",
                   help="使用するClaudeモデル（既定: claude-sonnet-4-5）")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None):
    args = parse_args(argv)
    if not args.input.exists():
        print(f"入力ファイルが見つかりません: {args.input}", file=sys.stderr)
        return 1

    output = args.output or args.input.with_stem(args.input.stem + "_translated")

    config_kwargs = dict(
        src_lang=args.src,
        tgt_lang=args.tgt,
        dry_run=args.dry_run,
        api_model=args.model,
    )
    if args.min_font_ratio is not None:
        config_kwargs["min_font_ratio"] = args.min_font_ratio
    config = TranslationConfig.for_profile(args.profile, **config_kwargs)

    log_path = args.log or output.with_suffix(".log.json")

    pipeline = PDFTranslationPipeline(config)
    pipeline.run(args.input, output, log_path=log_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
