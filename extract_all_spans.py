"""PDF全体から全テキストスパンを抽出（翻訳PDF生成用）。"""

import json
import sys
from pathlib import Path

import pdfplumber

PDF_DIR = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/pdf")


def extract_all_from_pdf(pdf_path: Path, max_pages: int = None) -> dict:
    """pdfplumberで全テキストスパンを取得。"""
    pages_data = []
    with pdfplumber.open(pdf_path) as pdf:
        n_pages = len(pdf.pages) if max_pages is None else min(max_pages, len(pdf.pages))
        for page_idx in range(n_pages):
            page = pdf.pages[page_idx]
            # 単語単位で取得（行ベース取得もできるが、座標精度のため）
            words = page.extract_words(
                keep_blank_chars=False,
                use_text_flow=True,
                extra_attrs=["fontname", "size"],
            )
            page_spans = []
            for i, w in enumerate(words):
                page_spans.append({
                    "id": len(page_spans),
                    "text": w["text"],
                    "x0": round(w["x0"], 2),
                    "y0": round(w["top"], 2),  # pdfplumberは上原点
                    "x1": round(w["x1"], 2),
                    "y1": round(w["bottom"], 2),
                    "font_size": round(float(w.get("size", 12)), 1),
                    "font_name": w.get("fontname", "default"),
                })
            pages_data.append({
                "page_index": page_idx,
                "page_width": round(page.width, 1),
                "page_height": round(page.height, 1),
                "spans": page_spans,
            })
    return {
        "file": pdf_path.name,
        "n_pages": len(pages_data),
        "pages": pages_data,
    }


def main():
    out_dir = Path("/sessions/eager-gracious-wozniak/full_extraction")
    out_dir.mkdir(exist_ok=True)

    targets = [
        ("案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf", None),  # 1ページなので全部
        ("2026416 第一回講義_s.pdf", 3),                          # 最初の3ページのみ
    ]

    for filename, max_pages in targets:
        pdf_path = PDF_DIR / filename
        print(f"\n抽出中: {filename}")
        data = extract_all_from_pdf(pdf_path, max_pages=max_pages)
        total = sum(len(p["spans"]) for p in data["pages"])
        print(f"  ページ数: {data['n_pages']}, 総スパン数: {total}")

        out = out_dir / f"{Path(filename).stem}_all.json"
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  → {out}")


if __name__ == "__main__":
    main()
