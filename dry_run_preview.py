"""ドライラン用シミュレーター。

PyMuPDFが入らない環境でも、pdfminer.sixで実PDFを解析し、
pdf_translator.py が実行されたら何が起きるかをシミュレーションする。

実機（PyMuPDFあり）での挙動と完全一致はしないが、以下の予測ができる:
  - 翻訳後にどのスパンが溢れそうか
  - フォント縮小／ボックス拡張で対処できるか
  - 再翻訳が必要そうな箇所はどこか
"""

import json
import sys
from dataclasses import asdict
from pathlib import Path
from collections import Counter

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTTextLine, LTChar

sys.path.insert(0, "/sessions/eager-gracious-wozniak/mnt/PDFtransrator")
import pdf_translator as pt


def extract_via_pdfminer(pdf_path: Path) -> list[pt.TextSpan]:
    """pdfminerでテキストスパンを抽出（PyMuPDFの代替）。

    pdfminerはLTTextLine単位なので、これを1スパンとして扱う。
    実際のPyMuPDFはもっと細かいspan単位だが、シミュレーション目的では十分。
    """
    spans = []
    counter = 0
    for page_idx, layout in enumerate(extract_pages(pdf_path)):
        for line in _walk_lines(layout):
            text = line.get_text().strip()
            if not text:
                continue
            # 行のフォントサイズと名前を取得（1文字目を代表値とする）
            font_size = 12.0
            font_name = "default"
            color = 0
            for char in line:
                if isinstance(char, LTChar):
                    font_size = char.size
                    font_name = char.fontname.split("+")[-1] if "+" in char.fontname else char.fontname
                    break
            x0, y0, x1, y1 = line.bbox
            # pdfminerはbbox原点が左下なので、PyMuPDF系の左上原点に揃えるならyを反転する必要があるが、
            # 同ページ内の相対位置だけ使うのでこのままで良い
            spans.append(pt.TextSpan(
                page_index=page_idx,
                span_id=counter,
                text=text,
                bbox=(x0, y0, x1, y1),
                font_size=font_size,
                font_name=font_name,
                color=color,
                is_cjk=bool(pt._CJK_PATTERN.search(text)),
            ))
            counter += 1
    return spans


def _walk_lines(elem):
    """LTTextLineノードのみ再帰的に拾う。"""
    if isinstance(elem, LTTextLine):
        yield elem
        return
    if hasattr(elem, "__iter__"):
        for child in elem:
            yield from _walk_lines(child)


class FakeFont:
    """フォント幅計算の簡易シミュレーター。

    PyMuPDFのfitz.Fontの代替。CJKは固定幅(0.55 × fontsize)、
    ラテンは平均値(0.50 × fontsize)で近似する。
    """
    def __init__(self, is_cjk_font: bool):
        self.is_cjk_font = is_cjk_font

    def text_length(self, text: str, fontsize: float) -> float:
        # CJK文字は全角、それ以外は半角と扱う
        cjk_count = sum(1 for c in text if pt._CJK_PATTERN.search(c))
        latin_count = len(text) - cjk_count
        return cjk_count * fontsize * 1.0 + latin_count * fontsize * 0.5


class SimulatedRenderer:
    """SimplifiedなRenderer。Rendererのfit_translationを再実装する。"""
    def __init__(self, config: pt.TranslationConfig, analyzer: pt.LayoutAnalyzer):
        self.config = config
        self.analyzer = analyzer
        self._latin_font = FakeFont(is_cjk_font=False)
        self._cjk_font = FakeFont(is_cjk_font=True)

    def fit_translation(self, span: pt.TextSpan, translated: str) -> pt.TranslationResult:
        result = pt.TranslationResult(span=span, translated_text=translated)
        tgt_has_cjk = bool(pt._CJK_PATTERN.search(translated))
        font = self._cjk_font if tgt_has_cjk else self._latin_font

        x0, y0, x1, y1 = span.bbox
        orig_width = x1 - x0
        orig_height = y1 - y0
        font_size = span.font_size

        height_needed = pt.measure_text_height(translated, font_size, orig_width, font)
        if height_needed <= orig_height * 1.05:
            result.final_bbox = span.bbox
            result.final_font_size = font_size
            result.adjustments.append("no_adjustment")
            return result

        el, et, er, eb = self.analyzer.available_expansion(span, self.config.max_box_expand_ratio)
        candidate_bbox = (x0, y0, x1 + er, y1 + eb)
        new_width = candidate_bbox[2] - candidate_bbox[0]
        new_height = candidate_bbox[3] - candidate_bbox[1]
        height_needed = pt.measure_text_height(translated, font_size, new_width, font)
        if height_needed <= new_height * 1.05:
            result.final_bbox = candidate_bbox
            result.final_font_size = font_size
            result.adjustments.append(f"expand_box(right=+{er:.1f}pt,bottom=+{eb:.1f}pt)")
            return result

        if font_size < self.config.skip_shrink_below_pt:
            result.final_bbox = candidate_bbox
            result.final_font_size = font_size
            result.adjustments.append(
                f"skip_shrink(orig={font_size:.1f}pt) → flagged for retranslation"
            )
            result.overflow_warning = True
            return result

        min_size = max(font_size * self.config.min_font_ratio, self.config.skip_shrink_below_pt)
        current_size = font_size
        while current_size > min_size:
            current_size -= 0.5
            height_needed = pt.measure_text_height(translated, current_size, new_width, font)
            if height_needed <= new_height * 1.05:
                result.final_bbox = candidate_bbox
                result.final_font_size = current_size
                result.adjustments.append(
                    f"shrink_font({font_size:.1f}→{current_size:.1f}pt) + "
                    f"expand_box(right=+{er:.1f}pt,bottom=+{eb:.1f}pt)"
                )
                return result

        result.final_bbox = candidate_bbox
        result.final_font_size = min_size
        result.adjustments.append(
            f"OVERFLOW: even at min_size={min_size:.1f}pt the text exceeds the box"
        )
        result.overflow_warning = True
        return result


def run_dry_run(pdf_path: Path, profile: str, src: str, tgt: str) -> dict:
    """1つのPDFに対してドライランを実行する。"""
    print(f"\n{'='*72}")
    print(f"  {pdf_path.name}")
    print(f"  profile={profile}, {src}→{tgt}")
    print(f"{'='*72}")

    config = pt.TranslationConfig.for_profile(
        profile, src_lang=src, tgt_lang=tgt, dry_run=True,
    )
    translator = pt.Translator(config)

    print(f"[1/4] PDFからスパン抽出中（pdfminerで代替）...")
    spans = extract_via_pdfminer(pdf_path)
    print(f"      → {len(spans)}スパンを検出")
    if not spans:
        return {"file": pdf_path.name, "error": "no spans extracted"}

    analyzer = pt.LayoutAnalyzer.__new__(pt.LayoutAnalyzer)  # fitz初期化を回避
    analyzer.doc = None  # 使わない
    analyzer.spans_by_page = {}
    for s in spans:
        analyzer.spans_by_page.setdefault(s.page_index, []).append(s)
    # available_expansion はページ矩形を使うので、固定値で代用
    # pdfminerからページサイズを取得
    page_rects = {}
    for page_idx, layout in enumerate(extract_pages(pdf_path)):
        page_rects[page_idx] = (0, 0, layout.width, layout.height)

    # analyzerのavailable_expansionをパッチ（doc.x.rectを使わない）
    _orig_available = analyzer.available_expansion

    def patched_available(span, max_ratio):
        page_rect = page_rects.get(span.page_index, (0, 0, 595, 842))
        x0, y0, x1, y1 = span.bbox
        neighbors = [s for s in analyzer.spans_by_page.get(span.page_index, []) if s.span_id != span.span_id]

        def overlap_y(other_bbox):
            return min(y1, other_bbox[3]) - max(y0, other_bbox[1])

        def overlap_x(other_bbox):
            return min(x1, other_bbox[2]) - max(x0, other_bbox[0])

        left_neighbors = [s for s in neighbors if s.bbox[2] <= x0 and overlap_y(s.bbox) > 0]
        right_neighbors = [s for s in neighbors if s.bbox[0] >= x1 and overlap_y(s.bbox) > 0]
        above_neighbors = [s for s in neighbors if s.bbox[3] <= y0 and overlap_x(s.bbox) > 0]
        below_neighbors = [s for s in neighbors if s.bbox[1] >= y1 and overlap_x(s.bbox) > 0]

        extra_left = x0 - max((s.bbox[2] for s in left_neighbors), default=page_rect[0])
        extra_right = min((s.bbox[0] for s in right_neighbors), default=page_rect[2]) - x1
        extra_top = y0 - max((s.bbox[3] for s in above_neighbors), default=page_rect[1])
        extra_bottom = min((s.bbox[1] for s in below_neighbors), default=page_rect[3]) - y1
        return (max(0, extra_left * 0.9), max(0, extra_top * 0.9),
                max(0, extra_right * 0.9), max(0, extra_bottom * 0.9))

    analyzer.available_expansion = patched_available

    renderer = SimulatedRenderer(config, analyzer)

    print(f"[2/4] モック翻訳中（dry_run）...")
    ratio = translator.expected_ratio()
    max_chars = [max(1, int(len(s.text) * ratio * 1.1)) for s in spans]
    translations = translator.translate_batch(spans, max_chars)

    print(f"[3/4] レイアウト調整シミュレーション中...")
    results = [renderer.fit_translation(s, t) for s, t in zip(spans, translations)]

    # 再翻訳ループ
    for attempt in range(config.retranslate_attempts):
        overflows = [r for r in results if r.overflow_warning]
        if not overflows:
            break
        retry_spans = [r.span for r in overflows]
        retry_limits = [max(1, int(len(s.text) * ratio * 0.7)) for s in retry_spans]
        retry_translations = translator.translate_batch(retry_spans, retry_limits, "短く")
        for r, new_t in zip(overflows, retry_translations):
            new_r = renderer.fit_translation(r.span, new_t)
            new_r.adjustments.insert(0, f"retry({attempt + 1})")
            idx = results.index(r)
            results[idx] = new_r

    print(f"[4/4] 統計集計中...")
    stats = {
        "total_spans": len(results),
        "no_adjustment": sum(1 for r in results if "no_adjustment" in r.adjustments),
        "shrink_font": sum(1 for r in results if any("shrink_font" in a for a in r.adjustments)),
        "expand_box": sum(1 for r in results if any("expand_box" in a for a in r.adjustments)),
        "skip_shrink": sum(1 for r in results if any("skip_shrink" in a for a in r.adjustments)),
        "retry": sum(1 for r in results if any("retry" in a for a in r.adjustments)),
        "overflow_warning": sum(1 for r in results if r.overflow_warning),
    }

    print()
    print(f"  ===== 結果サマリ =====")
    print(f"  総スパン数:          {stats['total_spans']}")
    print(f"  無調整(理想):        {stats['no_adjustment']}  ({100*stats['no_adjustment']//max(1,stats['total_spans'])}%)")
    print(f"  ボックス拡張:        {stats['expand_box']}")
    print(f"  フォント縮小:        {stats['shrink_font']}")
    print(f"  縮小スキップ(小pt):  {stats['skip_shrink']}")
    print(f"  再翻訳が走った:      {stats['retry']}")
    print(f"  ⚠ 残った溢れ:        {stats['overflow_warning']}")

    # 溢れた箇所のサンプル表示
    overflows = [r for r in results if r.overflow_warning]
    if overflows:
        print()
        print(f"  --- 残った溢れの例（最大5件） ---")
        for r in overflows[:5]:
            print(f"  p{r.span.page_index} bbox={[round(v,1) for v in r.span.bbox]} "
                  f"({r.span.font_size:.1f}pt)")
            print(f"     原文:  {r.span.text[:60]}")
            print(f"     訳文:  {r.translated_text[:60]}")
            print(f"     調整:  {r.adjustments}")

    return {
        "file": pdf_path.name,
        "profile": profile,
        "src": src,
        "tgt": tgt,
        "stats": stats,
        "overflows": [
            {
                "page": r.span.page_index,
                "id": r.span.span_id,
                "source": r.span.text[:200],
                "translation": r.translated_text[:200],
                "orig_font_size": round(r.span.font_size, 1),
                "adjustments": r.adjustments,
            }
            for r in overflows
        ],
    }


def main():
    pdf_dir = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/pdf")
    out_dir = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/dryrun_results")
    out_dir.mkdir(exist_ok=True)

    # 3つのサンプルに対して、推奨プロファイルでドライラン
    targets = [
        ("2026416 第一回講義_s.pdf", "slide", "ja", "en"),
        ("veas-article-p137_7.pdf", "paper", "en", "ja"),
        ("案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf", "table", "ja", "en"),
    ]

    all_results = []
    for filename, profile, src, tgt in targets:
        pdf_path = pdf_dir / filename
        if not pdf_path.exists():
            print(f"見つかりません: {pdf_path}")
            continue
        try:
            result = run_dry_run(pdf_path, profile, src, tgt)
            all_results.append(result)
            # 個別の詳細ログも保存
            log_path = out_dir / f"{pdf_path.stem}_{profile}.log.json"
            log_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            import traceback
            traceback.print_exc()
            all_results.append({"file": filename, "error": str(e)})

    # サマリJSON
    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(all_results, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    print("="*72)
    print(f"  全結果サマリ: {summary_path}")
    print("="*72)
    print(f"{'ファイル':<50}{'profile':<10}{'spans':>8}{'溢れ':>8}")
    for r in all_results:
        if "error" in r:
            print(f"  {r['file']:<48} ERROR: {r['error']}")
            continue
        s = r["stats"]
        print(f"  {r['file'][:48]:<48}{r['profile']:<10}{s['total_spans']:>8}{s['overflow_warning']:>8}")


if __name__ == "__main__":
    main()
