# -*- coding: utf-8 -*-
"""Cross-platform native vector PDF cover renderer and A4 2-up ticket compositor."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import platform
import shutil
import struct
import subprocess
from typing import Sequence

import pymupdf

A4_W, A4_H = 595.28, 841.89
HALF_H = A4_H / 2.0
IMG_DEFAULT_DPI = 300.0
CN_DIGITS = "零壹贰叁肆伍陆柒捌玖"

# Column X boundaries (pt) preserving left binding margin per reimbursement manual
COL_SEQ_X0, COL_DATE_X0, COL_DESC_X0, COL_AMT_X0 = 38.5, 72.2, 165.3, 439.6
DIGIT_W = 11.76
COL_CNT_X0 = COL_AMT_X0 + DIGIT_W * 8  # 533.68
TABLE_X1 = 578.5
PER_BLOCK = 7
AMT_HEADERS = ("十", "万", "千", "百", "十", "元", "角", "分")


@dataclass(frozen=True)
class CoverLine:
    date_span: str
    content: str
    amount: float
    ticket_count: int


@dataclass
class FontPair:
    regular: pymupdf.Font
    bold: pymupdf.Font
    has_true_bold: bool
    reg_buffer: bytes | None = None
    bold_buffer: bytes | None = None


def ttc_to_ttf(data: bytes, index: int = 0) -> bytes:
    """Unpack a single TrueType font face from a .ttc collection in pure Python."""
    if len(data) < 16 or data[:4] != b"ttcf":
        return data
    _, _, num_fonts = struct.unpack_from(">4sII", data, 0)
    idx = index if 0 <= index < num_fonts else 0
    offset = struct.unpack_from(">I", data, 12 + idx * 4)[0]
    _, num_tables = struct.unpack_from(">4sH", data, offset)
    header_len = 12 + num_tables * 16
    out = bytearray(data[offset : offset + header_len])
    records = []
    for i in range(num_tables):
        t_tag, csum, t_off, t_len = struct.unpack_from(">4sIII", data, offset + 12 + i * 16)
        records.append((i, t_tag, csum, data[t_off : t_off + t_len]))
    for i, t_tag, csum, blob in records:
        new_off = len(out)
        out.extend(blob)
        pad = (4 - (len(out) % 4)) % 4
        if pad:
            out.extend(b"\x00" * pad)
        struct.pack_into(">4sIII", out, 12 + i * 16, t_tag, csum, new_off, len(blob))
    return bytes(out)


def _find_linux_cjk_serif() -> Path | None:
    for p in (
        Path("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc"),
        Path("/usr/share/fonts/noto-cjk/NotoSerifCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
        Path("/usr/share/fonts/wps-office/simsun.ttc"),
    ):
        if p.is_file():
            return p
    fc = shutil.which("fc-match")
    if fc:
        try:
            res = subprocess.run([fc, "serif:lang=zh-cn", "-f", "%{file}"], capture_output=True, text=True, timeout=2, check=False)
            matched = Path(res.stdout.strip())
            if res.returncode == 0 and matched.is_file():
                return matched
        except Exception:
            pass
    return None


CJK_PROBE_CHARS = "费用报销单零壹贰叁肆伍陆柒捌玖拾佰仟万亿元角分"


def _supports_cjk(font: pymupdf.Font) -> bool:
    return all(font.has_glyph(ord(ch)) > 0 for ch in CJK_PROBE_CHARS)


def _try_load_cjk_font(path: Path, index: int = 0) -> tuple[pymupdf.Font, bytes] | None:
    if not path.is_file():
        return None
    try:
        buf = ttc_to_ttf(path.read_bytes(), index)
        font = pymupdf.Font(fontbuffer=buf)
    except Exception:
        return None
    return (font, buf) if _supports_cjk(font) else None


def load_fonts(custom_font: Path | None = None) -> FontPair:
    """Auto-detect system Songti/SimSun across Windows/macOS/Linux with built-in CJK fallback."""
    if custom_font and custom_font.is_file():
        buf = ttc_to_ttf(custom_font.read_bytes(), 0)
        f = pymupdf.Font(fontbuffer=buf)
        return FontPair(f, f, False, buf, None)

    sys_name = platform.system()
    if sys_name == "Darwin":
        songti = Path("/System/Library/Fonts/Supplemental/Songti.ttc")
        reg = _try_load_cjk_font(songti, 6)
        bold = _try_load_cjk_font(songti, 1)
        if reg and bold:
            return FontPair(reg[0], bold[0], True, reg[1], bold[1])
        excel = _try_load_cjk_font(Path("/Applications/Microsoft Excel.app/Contents/Resources/DFonts/Simsun.ttc"))
        if excel:
            return FontPair(excel[0], excel[0], False, excel[1], None)

    if sys_name == "Windows":
        for name in ("simsun.ttc", "SIMSUN.TTC", "stsong.ttf", "STSONG.TTF"):
            loaded = _try_load_cjk_font(Path("C:/Windows/Fonts") / name)
            if loaded:
                return FontPair(loaded[0], loaded[0], False, loaded[1], None)

    linux_font = _find_linux_cjk_serif()
    if linux_font:
        loaded = _try_load_cjk_font(linux_font)
        if loaded:
            return FontPair(loaded[0], loaded[0], False, loaded[1], None)

    builtin = pymupdf.Font("china-ss")
    return FontPair(builtin, builtin, False, None, None)


def digits_of(amount: float) -> list[str]:
    """Split amount into 8 columns [十万, 万, 千, 百, 十, 元, 角, 分] with leading ￥."""
    if amount < 0:
        raise ValueError(f"金额不能为负数: {amount}")
    cents = int(round(amount * 100))
    if cents > 99999999:
        raise ValueError(f"单联金额超过上限 999,999.99 元: {amount:.2f}")
    s = str(cents).zfill(8)
    out, started = [""] * 8, False
    for i, ch in enumerate(s):
        if i >= 5 or ch != "0":
            out[i] = ch
            started = True
        elif started:
            out[i] = "0"
    blanks = [i for i, v in enumerate(out) if v == ""]
    if blanks:
        out[blanks[-1]] = "￥"
    else:
        out[0] = f"￥{out[0]}"
    return out


def to_capital_slots(amount: float) -> str:
    """Format anti-tamper uppercase RMB slots: '× 万 × 仟 陆 佰 零 拾 零 元 零 角 零 分'."""
    if amount < 0:
        raise ValueError(f"金额不能为负数: {amount}")
    cents = int(round(amount * 100))
    if cents > 99999999:
        raise ValueError(f"金额超过上限 999,999.99 元: {amount:.2f}")
    if cents > 9999999:
        units = ("拾", "万", "仟", "佰", "拾", "元", "角", "分")
        return " ".join(f"{CN_DIGITS[int(ch)]} {u}" for ch, u in zip(str(cents).zfill(8), units))

    units = ("万", "仟", "佰", "拾", "元", "角", "分")
    started, parts = False, []
    for i, (ch, u) in enumerate(zip(str(cents).zfill(7), units)):
        d = int(ch)
        if not started and d == 0 and i < 4:
            parts.append(f"× {u}")
        else:
            started = True
            parts.append(f"{CN_DIGITS[d]} {u}")
    return " ".join(parts)


def _wrap_two_lines(text: str, font: pymupdf.Font, size: float, max_w: float) -> list[str]:
    line1 = ""
    for i, ch in enumerate(text):
        if font.text_length(line1 + ch, fontsize=size) > max_w and line1:
            return [line1, text[i:]]
        line1 += ch
    return [text]


class _PageTextHelper:
    def __init__(self, page: pymupdf.Page, fonts: FontPair) -> None:
        self.page, self.fonts = page, fonts
        if fonts.reg_buffer:
            page.insert_font(fontname="F_REG", fontbuffer=fonts.reg_buffer)
            self.reg_name = "F_REG"
        else:
            self.reg_name = "china-ss"
        if fonts.bold_buffer:
            page.insert_font(fontname="F_BOLD", fontbuffer=fonts.bold_buffer)
            self.bold_name = "F_BOLD"
        else:
            self.bold_name = self.reg_name

    def draw(self, rect: pymupdf.Rect, text: str, size: float = 10.5, bold: bool = False, align: str = "center", min_size: float = 7.0, pad_x: float = 3.0) -> None:
        if not text:
            return
        font = self.fonts.bold if bold else self.fonts.regular
        fname = self.bold_name if bold else self.reg_name
        avail_w = max(4.0, rect.width - 2 * pad_x)
        lines, cur_size = text.split("\n"), size
        max_w = max(font.text_length(line, fontsize=cur_size) for line in lines)
        if max_w > avail_w:
            scaled = cur_size * avail_w / max_w
            if scaled >= min_size or len(lines) > 1:
                cur_size = max(min_size, round(scaled, 2))
            else:
                cur_size = min_size
                lines = _wrap_two_lines(text, font, cur_size, avail_w)

        line_h = cur_size * 1.22
        block_h = line_h * (len(lines) - 1) + cur_size * (font.ascender - font.descender)
        base_y = rect.y0 + (rect.height - block_h) / 2.0 + cur_size * font.ascender
        fake_bold = bold and not self.fonts.has_true_bold
        for idx, line in enumerate(lines):
            lw = font.text_length(line, fontsize=cur_size)
            x = rect.x0 + pad_x if align == "left" else (rect.x1 - pad_x - lw if align == "right" else rect.x0 + (rect.width - lw) / 2.0)
            self.page.insert_text(
                pymupdf.Point(x, base_y + idx * line_h), line, fontname=fname, fontsize=cur_size,
                color=(0, 0, 0), render_mode=2 if fake_bold else 0, border_width=0.025 if fake_bold else 0,
            )


def _draw_table_grid(page: pymupdf.Page, t_y0: float, hdr_h: float, body_y0: float, row_h: float, tot_y0: float, t_y1: float) -> None:
    shape = page.new_shape()
    shape.draw_rect(pymupdf.Rect(COL_SEQ_X0 - 1.8, t_y0 - 1.8, TABLE_X1 + 1.8, t_y1 + 1.8))
    shape.finish(color=(0, 0, 0), width=0.8)
    shape.draw_rect(pymupdf.Rect(COL_SEQ_X0, t_y0, TABLE_X1, t_y1))
    shape.finish(color=(0, 0, 0), width=0.6)

    shape.draw_line(pymupdf.Point(COL_AMT_X0, t_y0 + hdr_h), pymupdf.Point(COL_CNT_X0, t_y0 + hdr_h))
    shape.draw_line(pymupdf.Point(COL_SEQ_X0, body_y0), pymupdf.Point(TABLE_X1, body_y0))
    for i in range(1, PER_BLOCK + 1):
        y = body_y0 + i * row_h
        shape.draw_line(pymupdf.Point(COL_SEQ_X0, y), pymupdf.Point(TABLE_X1, y))

    for vx, y_end in ((COL_DATE_X0, tot_y0), (COL_DESC_X0, tot_y0), (COL_AMT_X0, t_y1), (COL_CNT_X0, t_y1)):
        shape.draw_line(pymupdf.Point(vx, t_y0), pymupdf.Point(vx, y_end))
    for j in range(1, 8):
        vx = COL_AMT_X0 + j * DIGIT_W
        shape.draw_line(pymupdf.Point(vx, t_y0 + hdr_h), pymupdf.Point(vx, t_y1))
    shape.finish(color=(0, 0, 0), width=0.5)
    shape.commit()


def _draw_form_block(page: pymupdf.Page, txt: _PageTextHelper, y_origin: float, lines: Sequence[CoverLine], dept: str, person: str, made_date: str) -> None:
    txt.draw(pymupdf.Rect(COL_SEQ_X0, y_origin, TABLE_X1, y_origin + 22.0), "费  用  报  销  单", size=16.5, bold=True)
    tw = txt.fonts.bold.text_length("费  用  报  销  单", fontsize=16.5) + 14.0
    tx0 = COL_SEQ_X0 + (TABLE_X1 - COL_SEQ_X0 - tw) / 2.0
    ul = page.new_shape()
    for dy in (22.5, 24.3):
        ul.draw_line(pymupdf.Point(tx0, y_origin + dy), pymupdf.Point(tx0 + tw, y_origin + dy))
    ul.finish(color=(0, 0, 0), width=0.7)
    ul.commit()

    meta_y = y_origin + 32.0
    txt.draw(pymupdf.Rect(COL_SEQ_X0, meta_y, COL_DESC_X0 + 40, meta_y + 16.0), f"部门：{dept}", size=10.5, bold=bool(dept), align="left", pad_x=2.0)
    txt.draw(pymupdf.Rect(COL_DESC_X0 + 42, meta_y, COL_AMT_X0, meta_y + 16.0), f"制单日期：{made_date}", size=10.0, align="left", pad_x=2.0)

    t_y0, hdr_h, row_h, tot_h = y_origin + 52.0, 19.6, 20.6, 29.4
    body_y0 = t_y0 + hdr_h * 2
    tot_y0 = body_y0 + PER_BLOCK * row_h
    t_y1 = tot_y0 + tot_h
    _draw_table_grid(page, t_y0, hdr_h, body_y0, row_h, tot_y0, t_y1)

    txt.draw(pymupdf.Rect(COL_SEQ_X0, t_y0, COL_DATE_X0, body_y0), "序\n号", size=10.8, bold=True)
    txt.draw(pymupdf.Rect(COL_DATE_X0, t_y0, COL_DESC_X0, body_y0), "发生日期", size=10.8, bold=True)
    txt.draw(pymupdf.Rect(COL_DESC_X0, t_y0, COL_AMT_X0, body_y0), "报销内容", size=10.8, bold=True)
    txt.draw(pymupdf.Rect(COL_AMT_X0, t_y0, COL_CNT_X0, t_y0 + hdr_h), "人民币金额", size=10.5, bold=True)
    for j, ch in enumerate(AMT_HEADERS):
        gx0 = COL_AMT_X0 + j * DIGIT_W
        txt.draw(pymupdf.Rect(gx0, t_y0 + hdr_h, gx0 + DIGIT_W, body_y0), ch, size=9.5, bold=True, pad_x=0.5)
    txt.draw(pymupdf.Rect(COL_CNT_X0, t_y0, TABLE_X1, body_y0), "单据\n数量", size=10.5, bold=True)

    for idx, item in enumerate(lines):
        ry0, ry1 = body_y0 + idx * row_h, body_y0 + (idx + 1) * row_h
        txt.draw(pymupdf.Rect(COL_SEQ_X0, ry0, COL_DATE_X0, ry1), str(idx + 1), size=10.5)
        txt.draw(pymupdf.Rect(COL_DATE_X0, ry0, COL_DESC_X0, ry1), item.date_span, size=10.0, min_size=7.4, pad_x=2.5)
        txt.draw(pymupdf.Rect(COL_DESC_X0, ry0, COL_AMT_X0, ry1), item.content, size=10.5, min_size=7.2, pad_x=4.0)
        for j, d in enumerate(digits_of(item.amount)):
            txt.draw(pymupdf.Rect(COL_AMT_X0 + j * DIGIT_W, ry0, COL_AMT_X0 + (j + 1) * DIGIT_W, ry1), d, size=9.0, pad_x=0.2)
        txt.draw(pymupdf.Rect(COL_CNT_X0, ry0, TABLE_X1, ry1), str(item.ticket_count), size=10.5)

    sub_total = round(sum(x.amount for x in lines), 2)
    txt.draw(pymupdf.Rect(COL_SEQ_X0, tot_y0, COL_DESC_X0 - 8.0, t_y1), "合计人民币（大写）：", size=10.5, align="left", pad_x=3.5)
    txt.draw(pymupdf.Rect(COL_DESC_X0 - 10.0, tot_y0, COL_AMT_X0, t_y1), to_capital_slots(sub_total), size=10.5, bold=True, min_size=8.0, pad_x=3.0)
    for j, d in enumerate(digits_of(sub_total)):
        txt.draw(pymupdf.Rect(COL_AMT_X0 + j * DIGIT_W, tot_y0, COL_AMT_X0 + (j + 1) * DIGIT_W, t_y1), d, size=9.0, pad_x=0.2)
    txt.draw(pymupdf.Rect(COL_CNT_X0, tot_y0, TABLE_X1, t_y1), str(sum(x.ticket_count for x in lines)), size=10.5)
    txt.draw(pymupdf.Rect(COL_DATE_X0 + 25.0, t_y1 + 8.0, COL_AMT_X0, t_y1 + 24.0), f"报销人：{person}", size=10.0, bold=bool(person), align="left", pad_x=2.0)


def render_cover_doc(lines: Sequence[CoverLine], dept: str, person: str, made_date: str, fonts: FontPair) -> tuple[pymupdf.Document, bool]:
    if not lines:
        raise ValueError("没有可生成的报销明细行")
    if len(lines) > PER_BLOCK * 2:
        raise ValueError(f"合并后共 {len(lines)} 行明细，超过单张两联上限（{PER_BLOCK * 2} 行），请拆分报销单")

    doc = pymupdf.open()
    both = len(lines) > PER_BLOCK
    page = doc.new_page(width=A4_W, height=A4_H if both else HALF_H)
    txt = _PageTextHelper(page, fonts)
    _draw_form_block(page, txt, 38.0, lines[:PER_BLOCK], dept, person, made_date)
    if both:
        cut = page.new_shape()
        cut.draw_line(pymupdf.Point(24.0, HALF_H), pymupdf.Point(A4_W - 24.0, HALF_H))
        cut.finish(color=(0.55, 0.55, 0.55), width=0.5, dashes="[4 3] 0")
        cut.commit()
        _draw_form_block(page, txt, HALF_H + 30.0, lines[PER_BLOCK:], dept, person, made_date)
    return doc, both


def _centered_slot_rect(slot_idx: int, rw: float, rh: float, pad: float = 0.0) -> pymupdf.Rect:
    scale = min(1.0, (A4_W - 2 * pad) / rw, (HALF_H - 2 * pad) / rh)
    w, h = rw * scale, rh * scale
    x0 = (A4_W - w) / 2.0
    y0 = slot_idx * HALF_H + (HALF_H - h) / 2.0
    return pymupdf.Rect(x0, y0, x0 + w, y0 + h)


def _place_slot(sheet: pymupdf.Page, slot_idx: int, item: tuple) -> None:
    if item[0] == "pdf":
        _, src_doc, pno = item
        sw, sh = src_doc[pno].rect.width, src_doc[pno].rect.height
        rot = 90 if sh > sw else 0
        rw, rh = (sh, sw) if rot else (sw, sh)
        sheet.show_pdf_page(_centered_slot_rect(slot_idx, rw, rh, 0.0), src_doc, pno, rotate=rot)
    else:
        _, img_path, (sw, sh) = item
        rot = 90 if sh > sw else 0
        rw, rh = (sh, sw) if rot else (sw, sh)
        sheet.insert_image(_centered_slot_rect(slot_idx, rw, rh, 10.0), filename=str(img_path), rotate=rot)


def compose_bundle_pdf(
    lines: Sequence[CoverLine],
    ticket_paths: Sequence[Path],
    out_pdf: Path,
    dept: str = "",
    person: str = "",
    made_date: str = "",
    custom_font: Path | None = None,
) -> dict[str, int]:
    """Build final printable A4 portrait PDF (cover + 2-up tickets) directly in memory."""
    cover_doc, both_blocks = render_cover_doc(lines, dept, person, made_date, load_fonts(custom_font))
    out = pymupdf.open()
    open_docs: list[pymupdf.Document] = [cover_doc]
    slots: list[tuple] = []

    if both_blocks:
        out.new_page(width=A4_W, height=A4_H).show_pdf_page(pymupdf.Rect(0, 0, A4_W, A4_H), cover_doc, 0)
    else:
        slots.append(("pdf", cover_doc, 0))

    ticket_pages = 0
    for raw_path in ticket_paths:
        p = Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"找不到票据文件: {p}")
        if p.suffix.lower() == ".pdf":
            src = pymupdf.open(str(p))
            open_docs.append(src)
            for pno in range(len(src)):
                slots.append(("pdf", src, pno))
                ticket_pages += 1
        else:
            pix = pymupdf.Pixmap(str(p))
            xdpi = pix.xres if pix.xres and pix.xres >= 200 else IMG_DEFAULT_DPI
            ydpi = pix.yres if pix.yres and pix.yres >= 200 else IMG_DEFAULT_DPI
            slots.append(("img", p, (pix.width * 72.0 / xdpi, pix.height * 72.0 / ydpi)))
            ticket_pages += 1

    try:
        for i in range(0, len(slots), 2):
            sheet = out.new_page(width=A4_W, height=A4_H)
            for slot_idx, item in enumerate(slots[i : i + 2]):
                _place_slot(sheet, slot_idx, item)
        out.subset_fonts()
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        out.save(str(out_pdf), deflate=True, garbage=4)
        total_sheets = len(out)
    finally:
        out.close()
        for d in open_docs:
            d.close()

    return {"cover_blocks": 2 if both_blocks else 1, "ticket_pages": ticket_pages, "total_sheets": total_sheets}
