"""画像ベースで翻訳PDFを生成する。

戦略:
  1. 原PDFを高DPI画像にレンダリング (pdftoppm)
  2. 各テキストスパンの領域を白塗り
  3. 訳文をPILで描画（フィットロジック: 縮小/折返し）
  4. 画像PDFとして出力
"""

import json
import subprocess
import sys
import re
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import pdfplumber

# CJK対応フォント（フォールバック含む）
CJK_FONT_PATH = "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"
LATIN_FONT_PATH = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
LATIN_BOLD_FONT_PATH = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"

DPI = 200  # 1ptあたり 200/72 ≒ 2.78 px

_CJK_PATTERN = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]")


def pt_to_px(pt: float, dpi: int = DPI) -> int:
    return int(round(pt * dpi / 72.0))


def render_pdf_pages_to_images(pdf_path: Path, out_dir: Path, dpi: int = DPI) -> list[Path]:
    """pdftoppmでPDF全ページをPNG化。"""
    out_dir.mkdir(exist_ok=True, parents=True)
    out_prefix = out_dir / "page"
    cmd = ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(out_prefix)]
    subprocess.run(cmd, check=True)
    return sorted(out_dir.glob("page-*.png"))


def measure_text_width(text: str, font: ImageFont.FreeTypeFont) -> int:
    bbox = font.getbbox(text)
    return bbox[2] - bbox[0]


def wrap_text_to_width(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """テキストを max_width 内で折り返す（単語境界優先、CJKは文字単位）。"""
    if measure_text_width(text, font) <= max_width:
        return [text]
    words = text.split(" ")
    lines = []
    cur = ""
    for w in words:
        candidate = w if not cur else cur + " " + w
        if measure_text_width(candidate, font) <= max_width:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    # それでも超える行は文字単位で分割
    final = []
    for line in lines:
        if measure_text_width(line, font) <= max_width:
            final.append(line)
            continue
        chunk = ""
        for c in line:
            if measure_text_width(chunk + c, font) <= max_width:
                chunk += c
            else:
                if chunk:
                    final.append(chunk)
                chunk = c
        if chunk:
            final.append(chunk)
    return final


def fit_text(text: str, max_width: int, max_height: int, orig_font_size_px: int,
             min_font_ratio: float = 0.6, font_path: str = LATIN_FONT_PATH) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """テキストが (max_width, max_height) に収まるフォントを探す。"""
    size_px = orig_font_size_px
    min_size = max(8, int(orig_font_size_px * min_font_ratio))
    while size_px >= min_size:
        font = ImageFont.truetype(font_path, size_px)
        lines = wrap_text_to_width(text, font, max_width)
        line_height = int(size_px * 1.15)
        total_height = line_height * len(lines)
        if total_height <= max_height:
            return font, lines
        size_px -= 1
    # 縮小限界まで小さくしてもダメだった場合は最小サイズで返す
    font = ImageFont.truetype(font_path, min_size)
    lines = wrap_text_to_width(text, font, max_width)
    return font, lines


def cluster_spans_into_lines(spans: list[dict]) -> list[list[dict]]:
    """同じ行（Y座標が近い）にあるスパンを「セル単位」でクラスタリング。

    手順:
    1. Y座標で行にざっくり分ける（同じテキストラインに属するスパン）
    2. 各行内で、X方向にあまりに離れているスパンは別の「セル」とみなして分割
       （表組のセル境界）。閾値は文字幅の2.5倍。
    """
    if not spans:
        return []
    # Step 1: Y-行ベースのグルーピング
    sorted_y = sorted(spans, key=lambda s: (s["y0"] + s["y1"]) / 2)
    y_lines: list[list[dict]] = [[sorted_y[0]]]
    for s in sorted_y[1:]:
        last_line = y_lines[-1]
        last_cy = sum((c["y0"] + c["y1"]) / 2 for c in last_line) / len(last_line)
        s_cy = (s["y0"] + s["y1"]) / 2
        last_size = max(c["font_size"] for c in last_line)
        if abs(s_cy - last_cy) <= last_size * 0.6:
            last_line.append(s)
        else:
            y_lines.append([s])

    # Step 2: 各Y行内をX方向のギャップでセグメント分割
    clusters: list[list[dict]] = []
    for line in y_lines:
        line.sort(key=lambda s: s["x0"])
        current = [line[0]]
        for s in line[1:]:
            prev = current[-1]
            gap = s["x0"] - prev["x1"]
            char_w_est = (prev["x1"] - prev["x0"]) / max(1, len(prev["text"]))
            # 「文字幅×2.5」以上空いていたら別セル
            if gap > char_w_est * 2.5 and gap > prev["font_size"] * 1.5:
                clusters.append(current)
                current = [s]
            else:
                current.append(s)
        if current:
            clusters.append(current)
    return clusters


def whiteout_all_chars(page_image: Image.Image, pdf_path: Path, page_idx: int,
                        pdf_page_width: float, pdf_page_height: float,
                        page_offset: tuple[float, float] = (0.0, 0.0)):
    """ページ内の全文字（pdfplumber.chars）に白い矩形を描いて消す。"""
    img_w, img_h = page_image.size
    scale_x = img_w / pdf_page_width
    scale_y = img_h / pdf_page_height
    ox, oy = page_offset  # PDF bbox の左上オフセット
    draw = ImageDraw.Draw(page_image)

    with pdfplumber.open(pdf_path) as pdf:
        chars = pdf.pages[page_idx].chars
    for c in chars:
        x0 = int((c["x0"] - ox) * scale_x)
        y0 = int((c["top"] - oy) * scale_y)
        x1 = int((c["x1"] - ox) * scale_x)
        y1 = int((c["bottom"] - oy) * scale_y)
        size = c.get("size", 10)
        pad_x = max(1, int(size * scale_x * 0.05))
        pad_y = max(2, int(size * scale_y * 0.3))
        draw.rectangle(
            (x0 - pad_x, y0 - pad_y, x1 + pad_x, y1 + pad_y),
            fill=(255, 255, 255),
        )


def overlay_translations_on_page(
    page_image: Image.Image,
    page_data: dict,
    translations: dict[int, str],
    pdf_page_width: float,
    pdf_page_height: float,
    pdf_path: Path = None,
    page_idx: int = 0,
    page_offset: tuple[float, float] = (0.0, 0.0),
) -> Image.Image:
    """1ページにおいて、原文を白塗りし訳文を描画する。"""
    img_w, img_h = page_image.size
    scale_x = img_w / pdf_page_width
    scale_y = img_h / pdf_page_height
    ox, oy = page_offset

    # Step0: pdfplumber.chars を使って全文字レベルで白塗り（取りこぼし対策）
    if pdf_path is not None:
        whiteout_all_chars(page_image, pdf_path, page_idx, pdf_page_width, pdf_page_height, page_offset)

    draw = ImageDraw.Draw(page_image)
    spans = page_data["spans"]

    # Step1: 単語クラスタリングで補強の白塗り（隙間まで埋める）
    line_clusters = cluster_spans_into_lines(spans)
    for cluster in line_clusters:
        # クラスタ内の全スパンを覆う1つの矩形を作る
        cx0 = (min(s["x0"] for s in cluster) - ox) * scale_x
        cy0 = (min(s["y0"] for s in cluster) - oy) * scale_y
        cx1 = (max(s["x1"] for s in cluster) - ox) * scale_x
        cy1 = (max(s["y1"] for s in cluster) - oy) * scale_y
        # 大きめのパディング
        max_size = max(s["font_size"] for s in cluster)
        pad_x = 3
        pad_y = max(3, int(max_size * scale_y * 0.4))
        draw.rectangle(
            (int(cx0) - pad_x, int(cy0) - pad_y, int(cx1) + pad_x, int(cy1) + pad_y),
            fill=(255, 255, 255),
        )

    # Step2: 個別スパン位置に訳文を描画
    rects = []
    for s in spans:
        sid = s["id"]
        if sid not in translations:
            continue
        x0 = int((s["x0"] - ox) * scale_x)
        y0 = int((s["y0"] - oy) * scale_y)
        x1 = int((s["x1"] - ox) * scale_x)
        y1 = int((s["y1"] - oy) * scale_y)
        rect = (x0, y0, x1, y1)
        rects.append((s, rect))

    # 訳文を描画
    for s, rect in rects:
        sid = s["id"]
        text = translations.get(sid, "")
        if not text:
            continue
        x0, y0, x1, y1 = rect
        box_w = x1 - x0
        box_h = y1 - y0

        # 元のフォントサイズをピクセル化
        orig_font_px = pt_to_px(s["font_size"])

        # 右側に少し拡張する（隣接スパンと衝突しない範囲で）
        # スパン間の最近接距離を求める（同ページ、同じ行付近）
        max_extra = find_horizontal_room(s, spans, scale_x, img_w)
        eff_width = box_w + max_extra

        font, lines = fit_text(
            text,
            max_width=eff_width,
            max_height=box_h + 3,  # 縦方向も少し許容
            orig_font_size_px=orig_font_px,
            min_font_ratio=0.55,
            font_path=LATIN_FONT_PATH,
        )

        # 描画
        line_h = int(font.size * 1.15)
        # ベースライン微調整（PILの描画基準点は左上）
        ty = y0
        for line in lines:
            draw.text((x0, ty), line, font=font, fill=(0, 0, 0))
            ty += line_h

    return page_image


def find_horizontal_room(span: dict, all_spans: list[dict], scale_x: float, img_w: int) -> int:
    """spanの右側にあるどのくらい余白があるか（ピクセル単位）。"""
    sy0, sy1 = span["y0"], span["y1"]
    sx1 = span["x1"]
    # 同じ垂直範囲（行）にある右隣スパンを探す
    candidates = []
    for other in all_spans:
        if other["id"] == span["id"]:
            continue
        # y方向で重なりあり
        oy0, oy1 = other["y0"], other["y1"]
        if min(sy1, oy1) - max(sy0, oy0) <= 0:
            continue
        # 右側にある
        if other["x0"] < sx1:
            continue
        candidates.append(other["x0"])
    if not candidates:
        # 行の右端まで
        right_limit = img_w / scale_x  # PDF座標でのページ右端
    else:
        right_limit = min(candidates)
    extra_pt = max(0, right_limit - sx1 - 2)  # 2pt余裕
    return int(extra_pt * scale_x)


def main():
    ## 入力
    full_data_path = Path("/sessions/eager-gracious-wozniak/full_extraction/案内用_2026_総合科学特論（web3・AI概論）授業計画_all.json")
    translations_path = Path("/sessions/eager-gracious-wozniak/full_extraction/table_translations.json")
    pdf_path = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/pdf/案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf")
    output_pdf = Path("/sessions/eager-gracious-wozniak/mnt/PDFtransrator/translated_案内用_授業計画_EN.pdf")

    full_data = json.loads(full_data_path.read_text(encoding="utf-8"))
    trans_data = json.loads(translations_path.read_text(encoding="utf-8"))
    translations = {t["id"]: t["translation"] for t in trans_data["translations"]}

    print(f"PDFをレンダリング中: {pdf_path.name}")
    img_dir = Path("/sessions/eager-gracious-wozniak/page_images")
    image_paths = render_pdf_pages_to_images(pdf_path, img_dir)
    print(f"  → {len(image_paths)}ページレンダリング完了")

    # ページのbbox オフセット（負の余白がある PDF 対策）
    page_offsets = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            bbox = page.bbox  # (x0, top, x1, bottom) of the cropped page
            page_offsets.append((bbox[0], bbox[1]))

    print(f"翻訳を画像に焼き込み中...")
    output_images = []
    for page_idx, (img_path, page_data) in enumerate(zip(image_paths, full_data["pages"])):
        print(f"  ページ {page_idx + 1}/{len(image_paths)}: {len(page_data['spans'])}スパン")
        img = Image.open(img_path).convert("RGB")
        offset = page_offsets[page_idx]
        result = overlay_translations_on_page(
            img, page_data, translations,
            pdf_page_width=page_data["page_width"],
            pdf_page_height=page_data["page_height"],
            pdf_path=pdf_path,
            page_idx=page_idx,
            page_offset=offset,
        )
        output_images.append(result)

    print(f"PDF出力中: {output_pdf}")
    output_images[0].save(
        output_pdf,
        format="PDF",
        save_all=True,
        append_images=output_images[1:],
        resolution=DPI,
    )
    print(f"完了: {output_pdf}")
    print(f"ファイルサイズ: {output_pdf.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main()
