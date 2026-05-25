"""本物のClaude翻訳結果に対してフィットロジックを適用する。

各PDFについて:
  - input.json から元のスパン情報(座標・フォントサイズ等)を読み込む
  - translated.json から実翻訳テキストを読み込む
  - pdf_translator.py のフィットロジックをシミュレートする
  - 結果を最終レポートに出力
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, "/sessions/eager-gracious-wozniak/mnt/PDFtransrator")
sys.path.insert(0, "/sessions/eager-gracious-wozniak")
import pdf_translator as pt
from dry_run_preview import SimulatedRenderer  # フェイクフォント版を流用

TEST_DIR = Path("/sessions/eager-gracious-wozniak/llm_test_data")


def evaluate_pdf(input_path: Path, translated_path: Path) -> dict:
    """1つのPDFについて、実翻訳のフィット結果を評価。"""
    input_data = json.loads(input_path.read_text(encoding="utf-8"))
    trans_data = json.loads(translated_path.read_text(encoding="utf-8"))

    profile = input_data["profile"]
    src = input_data["src_lang"]
    tgt = input_data["tgt_lang"]
    config = pt.TranslationConfig.for_profile(profile, src_lang=src, tgt_lang=tgt, dry_run=True)

    # 入力スパンを TextSpan に変換
    spans_by_page: dict[int, list[pt.TextSpan]] = {}
    span_lookup: dict[int, pt.TextSpan] = {}
    for s in input_data["spans"]:
        ts = pt.TextSpan(
            page_index=s["page"],
            span_id=s["id"],
            text=s["text"],
            bbox=tuple(s["bbox"]),
            font_size=s["font_size"],
            font_name=s["font_name"],
            color=0,
            is_cjk=s["is_cjk"],
        )
        spans_by_page.setdefault(ts.page_index, []).append(ts)
        span_lookup[ts.span_id] = ts

    # 翻訳辞書: id → 訳文
    translations = {t["id"]: t["translation"] for t in trans_data["translations"]}

    # 簡易LayoutAnalyzer（pageサイズは適当に固定 — 既存のスパン分布で代用）
    analyzer = pt.LayoutAnalyzer.__new__(pt.LayoutAnalyzer)
    analyzer.doc = None
    analyzer.spans_by_page = spans_by_page

    # available_expansion をパッチ：他スパンとの相対距離だけ計算
    def patched(span, max_ratio):
        page_w, page_h = 1000, 1000  # 適当に大きく取る
        x0, y0, x1, y1 = span.bbox
        neighbors = [s for s in spans_by_page.get(span.page_index, []) if s.span_id != span.span_id]

        def overlap_y(b): return min(y1, b[3]) - max(y0, b[1])
        def overlap_x(b): return min(x1, b[2]) - max(x0, b[0])

        left = [s for s in neighbors if s.bbox[2] <= x0 and overlap_y(s.bbox) > 0]
        right = [s for s in neighbors if s.bbox[0] >= x1 and overlap_y(s.bbox) > 0]
        above = [s for s in neighbors if s.bbox[3] <= y0 and overlap_x(s.bbox) > 0]
        below = [s for s in neighbors if s.bbox[1] >= y1 and overlap_x(s.bbox) > 0]

        extra_left = x0 - max((s.bbox[2] for s in left), default=0)
        extra_right = min((s.bbox[0] for s in right), default=page_w) - x1
        extra_top = y0 - max((s.bbox[3] for s in above), default=0)
        extra_bottom = min((s.bbox[1] for s in below), default=page_h) - y1
        return (max(0, extra_left * 0.9), max(0, extra_top * 0.9),
                max(0, extra_right * 0.9), max(0, extra_bottom * 0.9))

    analyzer.available_expansion = patched

    renderer = SimulatedRenderer(config, analyzer)

    results = []
    for span_id, span in span_lookup.items():
        translated = translations.get(span_id, "")
        if not translated:
            continue
        result = renderer.fit_translation(span, translated)
        results.append(result)

    # 統計
    stats = {
        "total": len(results),
        "no_adjustment": sum(1 for r in results if "no_adjustment" in r.adjustments),
        "expand_box": sum(1 for r in results if any("expand_box" in a for a in r.adjustments)),
        "shrink_font": sum(1 for r in results if any("shrink_font" in a for a in r.adjustments)),
        "skip_shrink": sum(1 for r in results if any("skip_shrink" in a for a in r.adjustments)),
        "overflow": sum(1 for r in results if r.overflow_warning),
    }

    overflow_details = [
        {
            "id": r.span.span_id,
            "page": r.span.page_index,
            "source": r.span.text[:80],
            "translation": r.translated_text[:80],
            "orig_font_size": r.span.font_size,
            "final_font_size": r.final_font_size,
            "adjustments": r.adjustments,
        }
        for r in results if r.overflow_warning
    ]

    return {
        "file": input_data["source_file"],
        "profile": profile,
        "src": src,
        "tgt": tgt,
        "stats": stats,
        "overflow_details": overflow_details,
        "all_results": [
            {
                "id": r.span.span_id,
                "source": r.span.text,
                "translation": r.translated_text,
                "orig_size": r.span.font_size,
                "final_size": r.final_font_size,
                "adjustments": r.adjustments,
                "overflow": r.overflow_warning,
            }
            for r in results
        ],
    }


def main():
    pairs = [
        ("2026416 第一回講義_s", "slide"),
        ("veas-article-p137_7", "paper"),
        ("案内用_2026_総合科学特論（web3・AI概論）授業計画", "table"),
    ]

    summary = []
    for stem, profile in pairs:
        input_path = TEST_DIR / f"{stem}_input.json"
        trans_path = TEST_DIR / f"{stem}_translated.json"
        if not (input_path.exists() and trans_path.exists()):
            print(f"スキップ: {stem} (ファイルなし)")
            continue
        print(f"\n{'='*72}")
        print(f"  {stem}.pdf  (profile={profile})")
        print(f"{'='*72}")
        result = evaluate_pdf(input_path, trans_path)
        summary.append(result)

        # 個別結果を保存
        out_path = TEST_DIR / f"{stem}_fit_result.json"
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        # 表示
        s = result["stats"]
        pct_clean = 100 * s["no_adjustment"] // max(1, s["total"])
        pct_overflow = 100 * s["overflow"] // max(1, s["total"])
        print(f"  総スパン数:      {s['total']}")
        print(f"  無調整(理想):    {s['no_adjustment']} ({pct_clean}%)")
        print(f"  ボックス拡張:    {s['expand_box']}")
        print(f"  フォント縮小:    {s['shrink_font']}")
        print(f"  縮小スキップ:    {s['skip_shrink']}")
        print(f"  ⚠ 残った溢れ:    {s['overflow']} ({pct_overflow}%)")

        if result["overflow_details"]:
            print(f"\n  --- 溢れの詳細 ---")
            for d in result["overflow_details"]:
                print(f"  [id={d['id']}] p{d['page']}  orig={d['orig_font_size']}pt → final={d['final_font_size']:.1f}pt")
                print(f"    src: {d['source']}")
                print(f"    tgt: {d['translation']}")

    # 全体サマリ
    print()
    print("="*72)
    print(f"  {'ファイル':<46}{'profile':<8}{'spans':>6}{'clean':>7}{'overflow':>10}")
    print("="*72)
    for r in summary:
        s = r["stats"]
        clean_pct = f"{100*s['no_adjustment']//max(1,s['total'])}%"
        ovf = s["overflow"]
        print(f"  {r['file'][:44]:<46}{r['profile']:<8}{s['total']:>6}{clean_pct:>7}{ovf:>10}")

    out = TEST_DIR / "llm_fit_summary.json"
    out.write_text(json.dumps([{"file": r["file"], "profile": r["profile"], "stats": r["stats"], "overflow_details": r["overflow_details"]} for r in summary], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n総合サマリ: {out}")


if __name__ == "__main__":
    main()
