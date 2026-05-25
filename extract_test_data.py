"""LLM翻訳テスト用のサンプルデータを各PDFから抽出する。

戦略:
- 各PDFから最大30スパンずつ抽出
- できるだけ「溢れが起きそうなスパン（フォント小、テキスト長）」を優先
- JSON で保存してAgent翻訳に渡せるようにする
"""

import json
import sys
from pathlib import Path

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTTextLine, LTChar

sys.path.insert(0, "/sessions/eager-gracious-wozniak/mnt/PDFtransrator")
import pdf_translator as pt


def extract_from_pdf(pdf_path: Path, max_spans: int = 30) -> list[dict]:
    """1PDFから代表的なスパンを抽出してdict化。"""
    spans = []
    for page_idx, layout in enumerate(extract_pages(pdf_path)):
        for line in _walk_lines(layout):
            text = line.get_text().strip()
            if not text or len(text) < 3:
                continue
            font_size = 12.0
            font_name = "default"
            for char in line:
                if isinstance(char, LTChar):
                    font_size = char.size
                    font_name = char.fontname.split("+")[-1] if "+" in char.fontname else char.fontname
                    break
            x0, y0, x1, y1 = line.bbox
            width = x1 - x0
            height = y1 - y0

            # 「溢れリスクスコア」を計算:
            # - 文字数が多いほど高い
            # - ボックスが狭いほど高い
            # - フォントが大きいほど高い (相対的に幅消費が激しい)
            risk = (len(text) * font_size) / max(width, 1.0)

            spans.append({
                "page": page_idx,
                "text": text,
                "bbox": [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)],
                "font_size": round(font_size, 1),
                "font_name": font_name,
                "width_pt": round(width, 1),
                "height_pt": round(height, 1),
                "char_count": len(text),
                "is_cjk": bool(pt._CJK_PATTERN.search(text)),
                "risk_score": round(risk, 2),
            })

    # リスクスコアの降順 + 多様性のために小スコアも混ぜる
    spans.sort(key=lambda s: -s["risk_score"])
    # 上位の半分はリスク高、残り半分はランダム代表
    high_risk = spans[: max_spans // 2]
    rest = spans[max_spans // 2:]
    step = max(1, len(rest) // (max_spans - len(high_risk)))
    sampled_rest = rest[::step][: max_spans - len(high_risk)]

    selected = high_risk + sampled_rest
    # ページ順に並べ直し（読みやすくするため）
    selected.sort(key=lambda s: (s["page"], -s["bbox"][1]))
    # IDを付与
    for i, s in enumerate(selected):
        s["id"] = i
    return selected


def _walk_lines(elem):
    if isinstance(elem, LTTextLine):
        yield elem
        return
    if hasattr(elem, "__iter__"):
        for child in elem:
            yield from _walk_lines(child)


def main():
    pdf_dir = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/pdf")
    out_dir = Path("/sessions/eager-gracious-wozniak/llm_test_data")
    out_dir.mkdir(exist_ok=True)

    targets = [
        ("2026416 第一回講義_s.pdf", "slide", "ja", "en", 25),
        ("veas-article-p137_7.pdf", "paper", "en", "ja", 25),
        ("案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf", "table", "ja", "en", 25),
    ]

    summary = []
    for filename, profile, src, tgt, n in targets:
        path = pdf_dir / filename
        print(f"\n抽出中: {filename} (profile={profile})")
        spans = extract_from_pdf(path, max_spans=n)

        # 各スパンに「翻訳許容文字数」を付与（プロファイル別の期待値）
        ratio = pt.Translator(
            pt.TranslationConfig.for_profile(profile, src_lang=src, tgt_lang=tgt, dry_run=True)
        ).expected_ratio()
        for s in spans:
            s["max_chars_target"] = max(3, int(s["char_count"] * ratio * 1.1))

        out = {
            "source_file": filename,
            "profile": profile,
            "src_lang": src,
            "tgt_lang": tgt,
            "expected_length_ratio": ratio,
            "spans": spans,
        }
        out_path = out_dir / f"{Path(filename).stem}_input.json"
        out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  → {out_path}  ({len(spans)}スパン)")
        summary.append({
            "file": filename,
            "profile": profile,
            "n_spans": len(spans),
            "input_json": str(out_path),
        })

    print("\n=== 抽出完了 ===")
    for s in summary:
        print(f"  {s['file'][:50]:<52} {s['profile']:<8} {s['n_spans']}件")


if __name__ == "__main__":
    main()
