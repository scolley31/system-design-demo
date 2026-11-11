"""產生 YouTube 系統設計簡報（.pptx）。

Part A（系統設計）：依「Design YouTube」PDF 的順序 — 需求 → 實體與 API → high-level design 一步步長出來
（每張圖配「為什麼 / 替代方案」說明）→ 深入探討（DAG、可續傳上傳、擴展）→ 決策收斂。不提實作名稱。
Part B（本 demo 的實作與驗證）：元件對應、compose / AWS 架構、觸發、DAG、HLS / ABR、資料模型、實測、k6、限制。
執行：../Messenger/.venv/bin/python build_ppt.py（或 pip install python-pptx && python build_ppt.py）

壓測數字只放在下方 LOADTEST 一個地方；AWS 月成本只放在 AWS_COST（None = 不顯示金額）。
"""

from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.shapes import MSO_CONNECTOR
from pptx.oxml.ns import qn

# ====================================================================================
# k6 壓測數字（唯一來源）。measured=False → 投影片顯示場景設定 +「數字見 loadtest/README.md」。
# 有實測後：measured=True，rows 每列 = (場景, 設定, p50 / p95, 吞吐, 結果)
# ====================================================================================
LOADTEST = {
    "measured": True,
    "env": "本機 M1 Max · Docker Desktop 10 CPU / 16GB · k6 0.54（跑在 compose 網路內）",
    "rows": [
        # (場景, 設定, segment TTFB p50 / p95 或 延遲, 吞吐, 結果)
        ("watch · 冷 CDN", "50 VU 全速播放 30s · 先清空 nginx 快取", "0.78 / 4.9 ms", "22,361 seg/s", "命中 99.94% · 回源 360 次"),
        ("watch · 繞過 CDN", "同上 · segment 直打 MinIO", "5.0 / 16.4 ms", "9,531 seg/s", "−53% · MinIO 467% CPU"),
        ("watch · 1000 觀眾", "每 4s 一段（即時播放）· 90s", "p95 1.4 ms", "2.05 Gbps", "起播 p95 8ms · 0 卡頓"),
        ("hot video", "100 VU 打同一支：POST /view + GET", "p95 38 / 52 ms", "1,934 views/s", "DB +116,173 完全一致"),
        ("upload + 處理", "8 支 45.6MB 同時上傳 · 2 worker", "API p95 < 35 ms", "≈ 6s / 支", "51s 全部 READY"),
    ],
    "notes": "壓測抓到並已修正 3 個 bug：觀看數倒退（改獨立累計計數）、nginx 無 keepalive → 502（吞吐 3.5×）、Vary 打碎 CDN 快取（回源 4×）。",
}

# AWS 月成本（infra/README.md）
AWS_COST = "約 $190–200 / 月（worker 縮到 0）；4 台 worker 常駐約 $300（Spot）"

# ---- palette ----
INK = RGBColor(0x0F, 0x17, 0x2A)
MUTED = RGBColor(0x64, 0x74, 0x8B)
ACCENT = RGBColor(0x25, 0x63, 0xEB)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
LIGHT = RGBColor(0xF1, 0xF5, 0xF9)
CLIENT = RGBColor(0x64, 0x74, 0x8B)
GATEWAY = RGBColor(0x0E, 0xA5, 0xE9)
APP = RGBColor(0x25, 0x63, 0xEB)
DB = RGBColor(0x05, 0x96, 0x69)
CACHE = RGBColor(0xDC, 0x26, 0x26)
CDN = RGBColor(0x7C, 0x3A, 0xED)
ANALYTICS = RGBColor(0xD9, 0x77, 0x06)
GREEN = RGBColor(0x05, 0x96, 0x69)
RED = RGBColor(0xDC, 0x26, 0x26)
AMBER = RGBColor(0xD9, 0x77, 0x06)
RED_BG = RGBColor(0xFE, 0xE2, 0xE2)
GREEN_BG = RGBColor(0xDC, 0xFC, 0xE7)
AMBER_BG = RGBColor(0xFE, 0xF3, 0xC7)
CJK = "PingFang TC"

prs = Presentation()
prs.slide_width = Inches(13.333)
prs.slide_height = Inches(7.5)
BLANK = prs.slide_layouts[6]
SW, SH = prs.slide_width, prs.slide_height


def _font(run, size, color, bold=False):
    run.font.size = Pt(size)
    run.font.color.rgb = color
    run.font.bold = bold
    run.font.name = CJK
    rPr = run._r.get_or_add_rPr()
    ea = rPr.makeelement(qn("a:ea"), {"typeface": CJK})
    rPr.append(ea)


def textbox(slide, x, y, w, h, lines, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    for i, (text, size, color, bold, *rest) in enumerate(lines):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.space_after = Pt(rest[0] if rest else 4)
        r = p.add_run()
        r.text = text
        _font(r, size, color, bold)
    return tb


def box(slide, x, y, w, h, text, fill, fg=WHITE, size=12, bold=True, shape=MSO_SHAPE.ROUNDED_RECTANGLE):
    sp = slide.shapes.add_shape(shape, x, y, w, h)
    sp.fill.solid()
    sp.fill.fore_color.rgb = fill
    sp.line.color.rgb = fill
    sp.shadow.inherit = False
    tf = sp.text_frame
    tf.word_wrap = True
    tf.margin_top = Pt(2)
    tf.margin_bottom = Pt(2)
    tf.margin_left = Pt(3)
    tf.margin_right = Pt(3)
    for i, ln in enumerate(text.split("\n")):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.CENTER
        r = p.add_run()
        r.text = ln
        _font(r, size, fg, bold if i == 0 else False)
    return sp


def line(slide, x1, y1, x2, y2, color=MUTED, width=1.75):
    cn = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x1, y1, x2, y2)
    cn.line.color.rgb = color
    cn.line.width = Pt(width)
    return cn


def arrow(slide, x1, y1, x2, y2, color=MUTED, width=1.75):
    cn = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x1, y1, x2, y2)
    cn.line.color.rgb = color
    cn.line.width = Pt(width)
    ln = cn.line._get_or_add_ln()
    ln.append(ln.makeelement(qn("a:tailEnd"), {"type": "triangle", "w": "med", "len": "med"}))
    return cn


def header(slide, kicker, title):
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(0.18), SH)
    bar.fill.solid(); bar.fill.fore_color.rgb = ACCENT; bar.line.fill.background(); bar.shadow.inherit = False
    textbox(slide, Inches(0.55), Inches(0.35), Inches(12), Inches(1.1),
            [(kicker, 13, ACCENT, True, 2), (title, 30, INK, True)])


def bullets(slide, x, y, w, h, items, size=15, gap=7):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame; tf.word_wrap = True
    for i, it in enumerate(items):
        lvl = 0
        if isinstance(it, tuple):
            it, lvl = it
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(gap)
        p.level = lvl
        r = p.add_run()
        prefix = "•  " if lvl == 0 else "–  "
        r.text = prefix + it
        _font(r, size if lvl == 0 else size - 1, INK if lvl == 0 else MUTED, False)
    return tb


def card(slide, x, y, w, h, fill=LIGHT):
    c = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, w, h)
    c.fill.solid(); c.fill.fore_color.rgb = fill; c.line.color.rgb = fill; c.shadow.inherit = False
    return c


def codebox(slide, x, y, w, h, code, size=11):
    sp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, w, h)
    sp.fill.solid(); sp.fill.fore_color.rgb = LIGHT; sp.line.color.rgb = LIGHT; sp.shadow.inherit = False
    tf = sp.text_frame; tf.word_wrap = True
    tf.margin_left = Pt(12); tf.margin_right = Pt(6); tf.margin_top = Pt(8)
    for i, line in enumerate(code.split("\n")):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(1); p.alignment = PP_ALIGN.LEFT
        r = p.add_run(); r.text = line if line else " "
        r.font.size = Pt(size); r.font.name = "Menlo"
        r.font.color.rgb = MUTED if line.strip().startswith("#") or line.strip().startswith("--") else INK
    return sp


def table(slide, rows, x, y, w, h, widths, size=12, head_size=13, first_col_accent=True, cell_fill=None):
    """rows[0] 是表頭。widths 為每欄 inch。cell_fill(r, c, text) 可覆寫底色。"""
    ncol = len(rows[0])
    tbl = slide.shapes.add_table(len(rows), ncol, x, y, w, h).table
    for i, cw in enumerate(widths):
        tbl.columns[i].width = Inches(cw)
    for r in range(len(rows)):
        for c in range(ncol):
            cell = tbl.cell(r, c)
            cell.margin_top = Pt(2); cell.margin_bottom = Pt(2); cell.margin_left = Pt(8); cell.margin_right = Pt(6)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.fill.solid()
            fill = None
            if cell_fill and r:
                fill = cell_fill(r, c, rows[r][c])
            cell.fill.fore_color.rgb = ACCENT if r == 0 else (fill or (WHITE if r % 2 else LIGHT))
            p = cell.text_frame.paragraphs[0]
            run = p.add_run(); run.text = rows[r][c]
            color = WHITE if r == 0 else (ACCENT if (c == 0 and first_col_accent) else INK)
            _font(run, size if r else head_size, color, r == 0 or c == 0)
    return tbl


def strip_rows(slide, items, y0=Inches(1.85), rh=Inches(1.0), gap=Inches(0.2), title_size=15, body_size=12.5):
    """左側色條 + 淺底卡片的列。items = [(title, body, strip_color)]"""
    cy = y0
    for title, body, strip in items:
        st = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.6), cy, Inches(0.12), rh)
        st.fill.solid(); st.fill.fore_color.rgb = strip; st.line.fill.background(); st.shadow.inherit = False
        bg = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.72), cy, Inches(12.0), rh)
        bg.fill.solid(); bg.fill.fore_color.rgb = LIGHT; bg.line.fill.background(); bg.shadow.inherit = False
        textbox(slide, Inches(0.95), cy + Inches(0.1), Inches(11.6), rh - Inches(0.15),
                [(title, title_size, INK, True, 4), (body, body_size, MUTED, False)])
        cy += rh + gap


def flow(slide, steps, x0, y, bw, bh, gp, size=11):
    """水平步驟框 + 箭頭。steps = [(title, body, color)]"""
    for i, (t, d, color) in enumerate(steps):
        x = x0 + i * (bw + gp)
        box(slide, x, y, bw, bh, t + ("\n" + d if d else ""), color, WHITE, size)
        if i < len(steps) - 1:
            arrow(slide, x + bw, y + bh / 2, x + bw + gp, y + bh / 2)


def label(slide, x, y, w, text, size=10, color=MUTED, align=PP_ALIGN.LEFT, h=Inches(0.3)):
    return textbox(slide, x, y, w, h, [(text, size, color, False, 0)], align=align)


def column_cards(slide, cols, x0=Inches(0.6), y0=Inches(1.75), cw=Inches(3.9), gap=Inches(0.225),
                 head_h=Inches(0.6), body_h=Inches(3.6), size=12.5, head_size=15, item_gap=8):
    """色塊標題 + 淺底卡片 + bullets 的欄。cols = [(title, color, items)]"""
    for i, (title, color, items) in enumerate(cols):
        x = x0 + i * (cw + gap)
        box(slide, x, y0, cw, head_h, title, color, WHITE, head_size)
        card(slide, x, y0 + head_h + Inches(0.1), cw, body_h)
        bullets(slide, x + Inches(0.18), y0 + head_h + Inches(0.25), cw - Inches(0.36), body_h - Inches(0.25),
                items, size=size, gap=item_gap)


def explain(slide, x, y, w, h, sections, size=12.5, title_size=14, fill=LIGHT, gap_after=9):
    """說明面板：淺底卡片 + 多段（小標 + bullets）。sections = [(title, color, [items])]"""
    card(slide, x, y, w, h, fill)
    lines = []
    for title, color, items in sections:
        lines.append((title, title_size, color, True, 3))
        for j, it in enumerate(items):
            lines.append(("•  " + it, size, INK, False, gap_after if j == len(items) - 1 else 3))
    textbox(slide, x + Inches(0.2), y + Inches(0.15), w - Inches(0.35), h - Inches(0.25), lines)


def tag(slide, x, y, text, fill=AMBER, w=Inches(0.62)):
    return box(slide, x, y, w, Inches(0.28), text, fill, WHITE, 10.5)


# ---- HLD 共用格線：slide 5 → 7 → 9 同位置、同顏色，系統逐步長大 ----
HC = [Inches(0.45), Inches(2.45), Inches(4.45), Inches(6.45)]
HR = [Inches(1.95), Inches(3.6), Inches(5.25)]
HW = Inches(1.5); HH = Inches(1.0); CLW = Inches(1.35)
NODES = {
    "client": (0, 0, "Client\n瀏覽器 / App", CLIENT),
    "vs": (1, 0, "Video Service\nstateless", APP),
    "meta": (2, 0, "Metadata DB\n（NoSQL）", DB),
    "raw": (1, 1, "Blob storage\n原始影片", CACHE),
    "proc": (2, 1, "Video\nProcessing", ANALYTICS),
    "out": (3, 1, "Blob storage\nsegments +\nmanifest", CACHE),
    "cdn": (3, 2, "CDN\n邊緣節點", CDN),
}
PANEL_X = Inches(8.3); PANEL_W = Inches(4.6)


def hld(slide, keys, new=()):
    pos = {}
    for k in keys:
        col, row, text, color = NODES[k]
        if k == "client":
            x, y, w, h = HC[0], HR[0], CLW, HR[2] + HH - HR[0]
        else:
            x, y, w, h = HC[col], HR[row], HW, HH
        box(slide, x, y, w, h, text, color, WHITE, 12.5)
        if k in new:
            tag(slide, x + w - Inches(0.5), y - Inches(0.16), "新增")
        pos[k] = (x, y, w, h)
    return pos


def rmid(p):
    return p[0] + p[2], p[1] + p[3] / 2


def lmid(p):
    return p[0], p[1] + p[3] / 2


def cl(row):
    """client 右緣、第 row 列的中點"""
    return HC[0] + CLW, HR[row] + HH / 2


def h_arrow(slide, a, b, color=MUTED):
    (x1, y1), (x2, _) = rmid(a), lmid(b)
    arrow(slide, x1, y1, x2, y1, color=color)


# ====================================================================================
# Part A — 系統設計
# ====================================================================================

# ============ A1: Title ============
s = prs.slides.add_slide(BLANK)
bg = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, SW, SH)
bg.fill.solid(); bg.fill.fore_color.rgb = INK; bg.line.fill.background(); bg.shadow.inherit = False
logo = box(s, Inches(0.9), Inches(2.0), Inches(1.9), Inches(1.35), "", RED)
tri = s.shapes.add_shape(MSO_SHAPE.ISOSCELES_TRIANGLE, Inches(1.62), Inches(2.37), Inches(0.62), Inches(0.62))
tri.rotation = 90; tri.fill.solid(); tri.fill.fore_color.rgb = WHITE; tri.line.fill.background(); tri.shadow.inherit = False
textbox(s, Inches(0.9), Inches(3.7), Inches(11.8), Inches(3.0), [
    ("Design YouTube", 44, WHITE, True, 6),
    ("System Design：上傳數十 GB 的影片，在低頻寬下也能流暢觀看", 22, RGBColor(0xCB, 0xD5, 0xE1), False, 18),
    ("Part A  系統設計 — 需求 → API → High-level design（一步步長出來）→ 深入探討", 15, MUTED, False, 4),
    ("Part B  本 demo 的實作與驗證 — 可跑的原型、端到端驗證、k6 壓測、AWS 部署", 15, MUTED, False),
])

# ============ A2: Requirements ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 01 需求", "需求與粗估")
column_cards(s, [
    ("功能性需求", APP, [
        "使用者可以上傳影片",
        "使用者可以觀看（串流）影片",
        ("不在範圍：搜尋、留言、推薦", 1),
    ]),
    ("非功能性需求", DB, [
        "高可用：可用性優先於一致性",
        "支援大型影片：單支可達數十 GB",
        "低頻寬下也要低延遲地播放",
        "可水平擴展：~1M 上傳 / 日、~100M 觀看 / 日",
    ]),
    ("粗估（back-of-envelope）", ANALYTICS, [
        "上傳：1M / 天 ≈ 12 支/秒",
        "觀看：100M / 天 ≈ 1,160 次/秒（平均），尖峰再乘數倍",
        "metadata：每年 ≈ 365M 筆",
        "讀遠多於寫（約 100 : 1）→ 觀看路徑要能被快取",
    ]),
], body_h=Inches(3.85), size=14, item_gap=12)
box(s, Inches(0.6), Inches(6.45), Inches(12.15), Inches(0.62),
    "這些數字直接決定後面的設計：365M 筆 / 年 → 可水平分割的 DB；數十 GB → 不能經過 service；低頻寬 → 多畫質 + 分段",
    INK, WHITE, 13.5)

# ============ A3: Entities & API ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 02 核心實體與 API", "兩個實體、兩支 API")
textbox(s, Inches(0.6), Inches(1.6), Inches(5), Inches(0.4), [("核心實體", 15, INK, True)])
for i, (name, color, body) in enumerate([
    ("Video", CACHE, "影片本體：原始檔，以及處理後的多種格式 segments\n→ 大型二進位資料"),
    ("VideoMetadata", DB, "title、description、上傳者、長度、解析度、格式、狀態、影片 / manifest 的位置\n→ 小而結構化的資料"),
]):
    y = Inches(2.05) + i * Inches(1.75)
    box(s, Inches(0.6), y, Inches(1.9), Inches(1.5), name, color, WHITE, 15)
    card(s, Inches(2.55), y, Inches(3.25), Inches(1.5))
    textbox(s, Inches(2.7), y + Inches(0.12), Inches(3.0), Inches(1.3), [(body, 13, INK, False)],
            anchor=MSO_ANCHOR.MIDDLE)
textbox(s, Inches(6.2), Inches(1.6), Inches(6), Inches(0.4), [("API", 15, INK, True)])
codebox(s, Inches(6.2), Inches(2.05), Inches(6.55), Inches(1.0),
        "POST /videos/presign_url\n  Request: { VideoMetadata }  →  presigned_url", size=13)
label(s, Inches(6.2), Inches(3.12), Inches(6.55),
      "上傳：API 不帶影片本體，只拿一個上傳用的 URL（為什麼 → HLD ②）", 12.5, INK, h=Inches(0.35))
codebox(s, Inches(6.2), Inches(3.8), Inches(6.55), Inches(1.0),
        "GET /videos/:videoId\n  →  VideoMetadata（含 manifest URL）", size=13)
label(s, Inches(6.2), Inches(4.87), Inches(6.55),
      "觀看：回傳 manifest 的 URL，而不是整支影片（為什麼 → HLD ③④）", 12.5, INK, h=Inches(0.35))
box(s, Inches(0.6), Inches(5.75), Inches(12.15), Inches(1.15),
    "PDF 最初的直覺版本是 POST /videos/upload（請求裡直接帶影片）\n"
    "推導完 high-level design 後改成「先跟 service 要 presigned URL」— 下面一步步說明為什麼", AMBER, WHITE, 14)

# ============ A4: Terms ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 03 先備名詞", "影片串流的幾個名詞")
box(s, Inches(0.5), Inches(2.0), Inches(1.4), Inches(2.2), "原始影片\n（上傳的\n那一個檔）", CLIENT, WHITE, 12.5)
fmt = [("1080p · 5 Mbps", GREEN), ("720p · 2.8 Mbps", GREEN), ("240p · 0.4 Mbps", AMBER)]
for i, (nm, col) in enumerate(fmt):
    y = Inches(2.0) + i * Inches(0.8)
    box(s, Inches(2.4), y, Inches(1.6), Inches(0.6), nm, col, WHITE, 11.5)
    arrow(s, Inches(1.9), Inches(3.1), Inches(2.4), y + Inches(0.3), width=1.2)
    for j, sg in enumerate(["seg 1", "seg 2", "seg 3", "…"]):
        box(s, Inches(4.15) + j * Inches(0.78), y, Inches(0.7), Inches(0.6), sg,
            ANALYTICS if sg != "…" else LIGHT, WHITE if sg != "…" else MUTED, 11, bold=False)
label(s, Inches(2.4), Inches(1.62), Inches(1.6), "多種 format", 11.5, MUTED, PP_ALIGN.CENTER)
label(s, Inches(4.15), Inches(1.62), Inches(3.0), "每種都切成數秒一段", 11.5, MUTED, PP_ALIGN.CENTER)
box(s, Inches(2.4), Inches(4.65), Inches(4.85), Inches(0.95),
    "manifest（索引）\nprimary 列出各畫質 → media manifest 列出每段 URL", RED, WHITE, 12)
arrow(s, Inches(4.8), Inches(4.65), Inches(4.8), Inches(4.2), color=RED)
label(s, Inches(0.5), Inches(5.85), Inches(7.0),
      "本設計用 video format 泛指 codec + container", 12.5, MUTED, h=Inches(0.35))
explain(s, Inches(7.75), Inches(1.6), Inches(5.1), Inches(5.4), [
    ("Codec（編解碼器）", APP, ["壓縮 / 解壓縮影像的演算法，如 H.264、MPEG-4；決定畫質與檔案大小"]),
    ("Container（容器）", APP, ["裝影像、聲音與 metadata 的檔案格式，如 mp4、avi"]),
    ("Bitrate（位元率）", APP, ["每秒傳輸多少 bits（kbps / Mbps）；解析度越高越大"]),
    ("Segment（片段）", ANALYTICS, ["幾秒長、可獨立播放的小段；串流不送整支大檔"]),
    ("Manifest（清單檔）", RED, ["文字檔，列出各 segment 的 URL，是播放器串流時的「索引」"]),
], size=14, title_size=15.5, gap_after=14)

# ============ A4b: H.264 ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 03 先備名詞 · CODEC", "H.264（AVC）：影片怎麼壓縮")
LX = Inches(0.6)
textbox(s, LX, Inches(1.65), Inches(7.4), Inches(0.35), [("為什麼一定要壓縮：1080p、30 fps", 14, INK, True)])
box(s, LX, Inches(2.05), Inches(7.3), Inches(0.42), "未壓縮 ≈ 746 Mbps（1920×1080×1.5 bytes×30）", RED, WHITE, 12)
box(s, LX, Inches(2.57), Inches(0.12), Inches(0.42), "", GREEN, WHITE, 10)
label(s, LX + Inches(0.22), Inches(2.6), Inches(7.0), "H.264 ≈ 5 Mbps，約 1/150（本 demo 的 1080p 目標位元率）", 12.5, GREEN)

textbox(s, LX, Inches(3.2), Inches(7.4), Inches(0.35), [("幀類型與 GOP：每 2 秒一個 IDR、segment 從 IDR 開始", 14, INK, True)])
pattern = "IBBPBBPBIBBPBBPB"
fw, fg_ = Inches(0.42), Inches(0.04)
for i, f in enumerate(pattern):
    x = LX + i * (fw + fg_)
    color = {"I": RED, "P": APP, "B": CLIENT}[f]
    box(s, x, Inches(3.95), fw, Inches(0.5), f, color, WHITE, 13)
gop_w = 8 * (fw + fg_) - fg_
for k in range(2):
    gx = LX + k * 8 * (fw + fg_)
    line(s, gx, Inches(3.78), gx + gop_w, Inches(3.78), ACCENT, 1.5)
    label(s, gx, Inches(3.5), gop_w, f"GOP {k + 1}（2s）", 11, ACCENT, PP_ALIGN.CENTER)
seg_w = 16 * (fw + fg_) - fg_
line(s, LX, Inches(4.6), LX + seg_w, Inches(4.6), AMBER, 2)
label(s, LX, Inches(4.63), seg_w, "一個 segment（4s）＝ 2 個 GOP、從 IDR 開始 → 可從任一段開始播、在段落之間換畫質", 11, AMBER, PP_ALIGN.CENTER)
label(s, LX, Inches(5.0), Inches(7.4), "I：完整畫面、可獨立解碼    P：只存跟前面畫面的差    B：參考前後畫面，最省", 11.5, INK)

textbox(s, LX, Inches(5.5), Inches(7.4), Inches(0.35), [("manifest 裡的 CODECS 字串怎麼讀", 14, INK, True)])
table(s, [("avc1.4d401f", "意思"), ("avc1", "H.264"), ("4d", "Main profile（Baseline / Main / High）"),
          ("40", "constraint flags"), ("1f", "Level 3.1：解碼器要撐得住的解析度 / 位元率等級")],
      LX, Inches(5.9), Inches(7.3), Inches(1.3), [1.6, 5.7], size=11, head_size=11.5)

explain(s, PANEL_X, Inches(1.65), PANEL_W, Inches(5.6), [
    ("H.264 是什麼", ACCENT, ["ITU-T 與 ISO 共同制定（2003），又叫 AVC / MPEG-4 Part 10",
                            "幾乎所有瀏覽器、手機、電視都有硬體解碼 → 相容性最好的選擇"]),
    ("怎麼省下 99% 的資料", GREEN, ["畫面內：切成區塊 → 轉換 + 量化，丟掉人眼不敏感的細節",
                               "畫面間：運動補償，只存「跟參考畫面比移動多少 + 剩下的差」",
                               "最後再用熵編碼（CABAC）壓一次"]),
    ("跟串流有關的設定", AMBER, ["位元率決定畫質與檔案大小 → ABR 的每一階就是一個位元率",
                            "keyframe 間隔要固定，segment 才能對齊、各畫質一起切換"]),
    ("替代方案", RED, ["H.265 / VP9 / AV1：同畫質省 30–50%，但編碼更慢、授權或瀏覽器支援不一",
                     "常見做法：H.264 保底，熱門影片再多編一份 AV1 / VP9"]),
], size=12, title_size=13.5, gap_after=7)

# ============ A4c: MP4 ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 03 先備名詞 · CONTAINER", "MP4：把影像、聲音、時間軸裝在一起")
textbox(s, LX, Inches(1.65), Inches(7.4), Inches(0.35), [("一般 MP4（整支一個檔案）", 14, INK, True)])
card(s, LX, Inches(2.05), Inches(7.3), Inches(1.15), RED_BG)
label(s, LX + Inches(0.12), Inches(2.08), Inches(2), "video.mp4", 11, RED)
box(s, LX + Inches(0.15), Inches(2.4), Inches(0.9), Inches(0.65), "ftyp\n檔案類型", CLIENT, WHITE, 11)
box(s, LX + Inches(1.15), Inches(2.4), Inches(2.6), Inches(0.65), "moov\n整支的軌道、codec 參數、每一幀的位置", APP, WHITE, 11)
box(s, LX + Inches(3.85), Inches(2.4), Inches(3.3), Inches(0.65), "mdat\n所有壓縮後的影像 + 聲音", GREEN, WHITE, 11)
label(s, LX, Inches(3.25), Inches(7.4), "moov 描述整支影片 → 一定要先拿到 moov 才能播；不適合切成一段一段", 11.5, RED)

textbox(s, LX, Inches(3.75), Inches(7.4), Inches(0.35), [("fragmented MP4（fMP4）：串流用", 14, INK, True)])
card(s, LX, Inches(4.15), Inches(1.8), Inches(1.15), AMBER_BG)
label(s, LX + Inches(0.1), Inches(4.18), Inches(1.7), "init.mp4", 11, AMBER)
box(s, LX + Inches(0.1), Inches(4.5), Inches(0.55), Inches(0.65), "ftyp", CLIENT, WHITE, 10.5)
box(s, LX + Inches(0.72), Inches(4.5), Inches(0.98), Inches(0.65), "moov\n只有 codec 參數", APP, WHITE, 10)
for k in range(3):
    sx = LX + Inches(1.95) + k * Inches(1.8)
    card(s, sx, Inches(4.15), Inches(1.7), Inches(1.15), GREEN_BG)
    label(s, sx + Inches(0.1), Inches(4.18), Inches(1.6), f"seg_0000{k}.m4s", 11, GREEN)
    box(s, sx + Inches(0.1), Inches(4.5), Inches(0.6), Inches(0.65), "moof\n這段的索引", APP, WHITE, 9.5)
    box(s, sx + Inches(0.77), Inches(4.5), Inches(0.83), Inches(0.65), "mdat\n4 秒資料", GREEN, WHITE, 10)
label(s, LX, Inches(5.35), Inches(7.4), "每段自帶索引（moof）→ 可以單獨下載、單獨解碼；換畫質 = 改抓另一個畫質的下一段", 11.5, GREEN)

table(s, [("", "決定什麼", "例子"), ("Codec", "影像 / 聲音怎麼壓縮", "H.264、H.265、AV1 / AAC、Opus"),
          ("Container", "壓好的資料怎麼裝、怎麼對時間", "MP4 / fMP4、MPEG-TS、WebM")],
      LX, Inches(5.85), Inches(7.3), Inches(1.0), [1.3, 2.6, 3.4], size=11.5, head_size=11.5)

explain(s, PANEL_X, Inches(1.65), PANEL_W, Inches(5.6), [
    ("Container 是什麼", ACCENT, ["裝 codec 壓好的資料：影像軌、音軌、字幕，加上時間戳與索引",
                                "MP4 = ISO Base Media File Format（ISO/IEC 14496-12/14），由一層層 box 組成"]),
    ("三個主要 box", GREEN, ["ftyp：檔案類型與相容性",
                          "moov：metadata（有哪些軌道、codec 參數、每個 sample 的位置與時間）",
                          "mdat：實際的壓縮資料"]),
    ("為什麼串流用 fMP4", AMBER, ["init segment 只放 codec 參數，之後每段 = moof + mdat",
                               "HLS 與 DASH 可共用同一份 fMP4 segment（CMAF）→ 只差 manifest"]),
    ("替代方案", RED, ["MPEG-TS：HLS 傳統格式，每 188 bytes 一個封包標頭 → 額外開銷較大",
                     "WebM：常搭配 VP9 / AV1"]),
], size=12, title_size=13.5, gap_after=7)

# ============ A5: HLD 1 — what / where to store ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 04 HIGH-LEVEL DESIGN ①", "上傳：要存什麼、存在哪")
p = hld(s, ["client", "vs", "meta", "raw"])
x1, y1 = cl(0); arrow(s, x1, y1, p["vs"][0], y1)
label(s, x1, y1 - Inches(0.32), HC[1] - x1, "上傳", 11, MUTED, PP_ALIGN.CENTER)
h_arrow(s, p["vs"], p["meta"], DB)
cx_ = p["vs"][0] + HW / 2
arrow(s, cx_, HR[0] + HH, cx_, HR[1], color=CACHE)
label(s, cx_ + Inches(0.08), HR[0] + HH + Inches(0.17), Inches(1.9), "影片檔（數 GB）", 11, CACHE)
box(s, HC[2], HR[1] + Inches(0.05), HC[3] + HW - HC[2], Inches(0.9),
    "metadata：小、結構化、要查詢\n→ 放 DB", GREEN_BG, INK, 13)
box(s, HC[1], HR[2], HC[3] + HW - HC[1], Inches(0.9),
    "影片：大、二進位、只需整段讀寫\n→ 放 Blob storage（S3 / GCS / Azure Blob）", RED_BG, INK, 13)
explain(s, PANEL_X, Inches(1.75), PANEL_W, Inches(5.25), [
    ("Metadata → 可水平分割的 NoSQL", DB, [
        "~1M 上傳 / 日 → 一年 ~365M 筆",
        "單機 DB 撐不住 → 選可水平分割的 NoSQL（如 Cassandra / DynamoDB）",
        "存取模式簡單：幾乎都是用 video_id 取一筆",
    ]),
    ("影片 → Blob storage，不放 DB", CACHE, [
        "DB 擅長結構化查詢，不適合大型 BLOB",
        "100MB 的 BLOB 會拖垮查詢、備份與 replication",
        "經驗法則：> 10MB 且不需要 SQL 查詢 → blob storage",
    ]),
    ("還沒解決", AMBER, ["影片要怎麼「送進」blob storage？→ 下一頁"]),
], size=13.5, title_size=15, gap_after=11)

# ============ A6: HLD 2 — how to store ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 04 HIGH-LEVEL DESIGN ②", "上傳：影片怎麼送進 Blob storage")
textbox(s, Inches(0.45), Inches(1.6), Inches(7.5), Inches(0.4), [("✗  做法 A：client 傳給 service，service 再轉傳", 14.5, RED, True)])
yA = Inches(2.1)
box(s, Inches(0.45), yA, Inches(1.5), Inches(0.85), "Client", CLIENT, WHITE, 13)
box(s, Inches(3.25), yA, Inches(1.8), Inches(0.85), "Video Service", APP, WHITE, 13)
box(s, Inches(6.35), yA, Inches(1.6), Inches(0.85), "Blob storage", CACHE, WHITE, 13)
arrow(s, Inches(1.95), yA + Inches(0.425), Inches(3.25), yA + Inches(0.425), color=RED, width=2.5)
arrow(s, Inches(5.05), yA + Inches(0.425), Inches(6.35), yA + Inches(0.425), color=RED, width=2.5)
label(s, Inches(1.95), yA + Inches(0.05), Inches(1.3), "數十 GB", 11, RED, PP_ALIGN.CENTER)
label(s, Inches(5.05), yA + Inches(0.05), Inches(1.3), "再傳一次", 11, RED, PP_ALIGN.CENTER)
label(s, Inches(0.45), yA + Inches(0.95), Inches(7.5),
      "每支影片的 bytes 都流過 service：頻寬、記憶體、連線被占住數十分鐘", 12, RED, h=Inches(0.35))

textbox(s, Inches(0.45), Inches(3.75), Inches(7.5), Inches(0.4), [("✓  做法 B：presigned URL，client 直傳（採用）", 14.5, GREEN, True)])
yB = Inches(4.25)
box(s, Inches(0.45), yB, Inches(1.5), Inches(2.25), "Client", CLIENT, WHITE, 13)
box(s, Inches(3.25), yB, Inches(1.8), Inches(0.85), "Video Service", APP, WHITE, 13)
box(s, Inches(6.35), yB, Inches(1.6), Inches(0.85), "Metadata DB", DB, WHITE, 13)
box(s, Inches(3.25), yB + Inches(1.4), Inches(4.7), Inches(0.85), "Blob storage（S3）", CACHE, WHITE, 13)
arrow(s, Inches(1.95), yB + Inches(0.25), Inches(3.25), yB + Inches(0.25), color=APP)
arrow(s, Inches(3.25), yB + Inches(0.62), Inches(1.95), yB + Inches(0.62), color=APP)
label(s, Inches(1.95), yB - Inches(0.08), Inches(1.3), "① 要上傳", 11, APP, PP_ALIGN.CENTER)
label(s, Inches(1.95), yB + Inches(0.64), Inches(1.3), "② 簽好的 URL", 11, APP, PP_ALIGN.CENTER)
arrow(s, Inches(5.05), yB + Inches(0.425), Inches(6.35), yB + Inches(0.425), color=DB)
label(s, Inches(5.05), yB + Inches(0.05), Inches(1.3), "建立紀錄", 11, DB, PP_ALIGN.CENTER)
arrow(s, Inches(1.95), yB + Inches(1.825), Inches(3.25), yB + Inches(1.825), color=GREEN, width=2.5)
label(s, Inches(1.95), yB + Inches(1.45), Inches(1.3), "③ 直接 PUT", 11, GREEN, PP_ALIGN.CENTER)
explain(s, PANEL_X, Inches(1.75), PANEL_W, Inches(5.25), [
    ("Presigned URL 是什麼", APP, [
        "server 用自己的雲端憑證，替「某一個物件、某個操作、限定時間」簽好的網址",
        "client 拿著它就能直接對 S3 上傳 / 下載，不需要帳號或金鑰",
    ]),
    ("為什麼直傳", GREEN, [
        "影片 bytes 不經過 service：頻寬與長連線都交給 S3",
        "service 只發 URL、寫 metadata → 保持 stateless、好擴展",
        "S3 本身就為大量上傳而設計",
    ]),
    ("數十 GB 一次傳不完？", AMBER, ["切成 chunk 用 multipart upload，中斷可續傳 → 深入 2"]),
], size=13.5, title_size=15, gap_after=11)

# ============ A7: HLD 3 — watching needs post-processing ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 04 HIGH-LEVEL DESIGN ③", "觀看：不能下載整支 → 上傳後要做後處理")
p = hld(s, ["client", "vs", "meta", "raw", "proc", "out"], new=("proc", "out"))
x1, y1 = cl(0); arrow(s, x1, y1, p["vs"][0], y1)
h_arrow(s, p["vs"], p["meta"], DB)
x1, y1 = cl(1); arrow(s, x1, y1, p["raw"][0], y1, color=GREEN, width=2.25)
label(s, x1, y1 - Inches(0.32), HC[1] - x1, "直傳", 11, GREEN, PP_ALIGN.CENTER)
h_arrow(s, p["raw"], p["proc"], ANALYTICS)
h_arrow(s, p["proc"], p["out"], ANALYTICS)
pcx = p["proc"][0] + HW / 2
arrow(s, pcx, HR[1], pcx, HR[0] + HH, color=DB)
label(s, pcx + Inches(0.08), HR[0] + HH + Inches(0.17), Inches(1.4), "更新狀態", 11, DB)
label(s, HC[1], HR[1] + HH + Inches(0.06), Inches(3.4), "上傳完成 → 觸發處理", 11, ANALYTICS)
flow(s, [
    ("切成 segments", "", ANALYTICS),
    ("轉成多種 formats", "", ANALYTICS),
    ("產生 manifest", "", RED),
], HC[1], HR[2] + Inches(0.15), Inches(1.6), Inches(0.7), Inches(0.4), size=12)
explain(s, PANEL_X, Inches(1.75), PANEL_W, Inches(5.25), [
    ("為什麼不能直接給原檔", RED, [
        "下載整支 = 離線下載，不是串流：要等很久才能開始看",
        "原檔可能是任何 codec / 解析度，不一定每台裝置都能播",
        "原檔數 GB，手機網路下根本抓不動",
    ]),
    ("所以上傳完成後觸發後處理", ANALYTICS, [
        "切成數秒一段的 segments → 可以邊抓邊播",
        "轉碼成多種 formats（解析度 / bitrate）→ 不同裝置與網路都能播",
        "產生 manifest，把結果寫到另一個 blob 位置",
    ]),
    ("處理是非同步的", AMBER, ["上傳 API 立刻返回；處理完才把 metadata 標為可播放"]),
], size=13.5, title_size=15, gap_after=11)

# ============ A8: HLD 4 — ABR ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 04 HIGH-LEVEL DESIGN ④", "自適應位元率串流（Adaptive Bitrate）")
flow(s, [
    ("① metadata", "manifest URL", APP),
    ("② manifest", "列出各畫質", RED),
    ("③ 選畫質", "依網路 / 設定", AMBER),
    ("④ 邊播邊抓", "持續抓下一段", ANALYTICS),
    ("⑤ 量網速", "隨時換畫質", GREEN),
], Inches(0.45), Inches(1.75), Inches(1.36), Inches(1.05), Inches(0.19), size=11.5)
label(s, Inches(0.45), Inches(3.15), Inches(7.5), "每個 segment 下載的畫質（示意）", 12.5, INK)
qual = [1080, 1080, 720, 480, 360, 240, 240, 360, 720, 1080]
hmap = {1080: 1.9, 720: 1.45, 480: 1.05, 360: 0.8, 240: 0.6}
cmap = {1080: GREEN, 720: GREEN, 480: AMBER, 360: AMBER, 240: RED}
base = Inches(5.75); bx0 = Inches(0.75); bw = Inches(0.66); bg_ = Inches(0.08)
for i, q in enumerate(qual):
    hh = Inches(hmap[q])
    box(s, bx0 + i * (bw + bg_), base - hh, bw, hh, f"{q}", cmap[q], WHITE, 11)
line(s, Inches(0.6), base, bx0 + 10 * (bw + bg_), base, color=INK, width=1.25)
for t, a, b_, col in (("頻寬充足", 0, 2, GREEN_BG), ("網路變差 → 改抓低畫質", 2, 6, RED_BG), ("恢復 → 升回", 6, 10, GREEN_BG)):
    x = bx0 + a * (bw + bg_)
    box(s, x, base + Inches(0.1), (b_ - a) * (bw + bg_) - bg_, Inches(0.42), t, col, INK, 12, bold=False)
label(s, Inches(0.45), Inches(6.45), Inches(7.6), "畫質掉了但沒有停下來轉圈 → 播放不中斷", 12.5, INK, h=Inches(0.35))
explain(s, PANEL_X, Inches(1.75), PANEL_W, Inches(5.25), [
    ("Client 變成主動的一環", APP, [
        "server 不必知道每個使用者的網速：client 自己量、自己挑",
        "每抓完一段就更新頻寬估計，下一段可以換畫質",
    ]),
    ("為什麼值得這麼複雜", GREEN, [
        "低頻寬也能低延遲起播：先抓小的、低畫質的段",
        "網路波動時降畫質，而不是卡住",
    ]),
    ("依賴前面的決策", AMBER, [
        "影片已分段 + 已轉成多種 formats + 有 manifest",
        "業界標準協定：HLS / DASH",
    ]),
], size=13.5, title_size=15, gap_after=11)

# ============ A9: HLD full picture ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 04 HIGH-LEVEL DESIGN 全貌", "加上 CDN：完整的 high-level design")
p = hld(s, ["client", "vs", "meta", "raw", "proc", "out", "cdn"], new=("cdn",))
x1, y1 = cl(0); arrow(s, x1, y1, p["vs"][0], y1, color=APP)
label(s, x1, y1 - Inches(0.32), HC[1] - x1, "①④", 11.5, APP, PP_ALIGN.CENTER)
h_arrow(s, p["vs"], p["meta"], DB)
x1, y1 = cl(1); arrow(s, x1, y1, p["raw"][0], y1, color=GREEN, width=2.25)
label(s, x1, y1 - Inches(0.32), HC[1] - x1, "②", 11.5, GREEN, PP_ALIGN.CENTER)
h_arrow(s, p["raw"], p["proc"], ANALYTICS)
h_arrow(s, p["proc"], p["out"], ANALYTICS)
label(s, HC[1] + HW, HR[1] + Inches(0.12), HC[2] - HC[1] - HW, "③", 11.5, ANALYTICS, PP_ALIGN.CENTER)
pcx = p["proc"][0] + HW / 2
arrow(s, pcx, HR[1], pcx, HR[0] + HH, color=DB)
ocx = p["out"][0] + HW / 2
arrow(s, ocx, HR[1] + HH, ocx, HR[2], color=CDN)
label(s, ocx + Inches(0.08), HR[1] + HH + Inches(0.17), Inches(0.9), "回源", 11, CDN)
x1, y1 = cl(2); arrow(s, p["cdn"][0], y1, x1, y1, color=CDN, width=2.25)
label(s, x1, y1 - Inches(0.34), p["cdn"][0] - x1, "⑤ manifest + segments（就近）", 11.5, CDN, PP_ALIGN.CENTER)
explain(s, PANEL_X, Inches(1.75), PANEL_W, Inches(5.25), [
    ("資料怎麼流", INK, [
        "① 上傳請求：建 metadata、拿 presigned URL",
        "② 影片直傳 Blob storage，不經過 service",
        "③ 上傳完成觸發後處理：切段 + 多格式轉碼 + manifest，完成後更新 metadata",
        "④ 觀看：取 metadata，拿到 manifest URL",
        "⑤ 播放器經 CDN 逐段抓，依網速換畫質",
    ]),
    ("為什麼加 CDN", CDN, [
        "離資料中心遠的使用者起播慢、串流不穩",
        "segment 是靜態檔 → 非常適合在邊緣快取",
    ]),
    ("關鍵", AMBER, ["影片 bytes 上傳、觀看都不經過 Video Service → 它只處理小請求，容易擴展"]),
], size=13.5, title_size=15, gap_after=12)

# ============ A10: Deep dive 1 — DAG ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 05 深入 1", "後處理 pipeline 是一張 DAG")
dy = Inches(1.75)
box(s, Inches(0.5), dy + Inches(0.45), Inches(1.25), Inches(1.15), "原始影片", CLIENT, WHITE, 12.5)
arrow(s, Inches(1.75), dy + Inches(1.02), Inches(2.1), dy + Inches(1.02))
box(s, Inches(2.1), dy + Inches(0.45), Inches(1.25), Inches(1.15), "切段", ANALYTICS, WHITE, 12.5)
gx = Inches(3.8); gl = Inches(1.05); cx0 = gx + gl + Inches(0.08); cwd = Inches(0.78); cgp = Inches(0.07)
rowsg = [("1080p", APP), ("720p", APP), ("240p", APP), ("音訊", DB)]
for i, (nm, col) in enumerate(rowsg):
    yy = dy + i * Inches(0.5)
    box(s, gx, yy, gl, Inches(0.42), nm, col, WHITE, 11)
    if nm == "音訊":
        box(s, cx0, yy, 4 * (cwd + cgp) - cgp, Inches(0.42), "整條一次轉", DB, WHITE, 11, bold=False)
    else:
        for j, sg in enumerate(["seg 1", "seg 2", "seg 3", "…"]):
            box(s, cx0 + j * (cwd + cgp), yy, cwd, Inches(0.42), sg,
                ANALYTICS if sg != "…" else LIGHT, WHITE if sg != "…" else MUTED, 11, bold=False)
arrow(s, Inches(3.35), dy + Inches(1.02), gx, dy + Inches(1.02))
gend = cx0 + 4 * (cwd + cgp) - cgp
arrow(s, gend, dy + Inches(1.02), Inches(9.05), dy + Inches(1.02))
box(s, Inches(9.05), dy + Inches(0.45), Inches(1.6), Inches(1.15), "產生\nmanifest", RED, WHITE, 12.5)
arrow(s, Inches(10.65), dy + Inches(1.02), Inches(11.0), dy + Inches(1.02))
box(s, Inches(11.0), dy + Inches(0.45), Inches(1.75), Inches(1.15), "標記完成\n（可播放）", GREEN, WHITE, 12.5)
label(s, gx, dy + Inches(2.0), gend - gx, "每段 × 每格式彼此獨立 → 平行（fan-out）", 11.5, ANALYTICS, PP_ALIGN.CENTER)
label(s, gend - Inches(0.1), dy + Inches(0.6), Inches(1.0), "全完成", 10.5, MUTED, PP_ALIGN.CENTER)
column_cards(s, [
    ("為什麼是 DAG", APP, [
        "步驟有先後：先切段才能轉碼，全部轉完才能產 manifest",
        "相依只往一個方向、沒有環",
        "同一層彼此獨立 → 可以平行",
    ]),
    ("為什麼要編排工具", AMBER, [
        "如 Temporal：某段失敗只重試那段",
        "worker 掛掉 → 任務自動重排到別台",
        "進度 durable：重啟後從中斷處繼續",
        "自寫 queue + DB 排程也行，但重試 / 逾時 / 狀態都得自己做",
    ]),
    ("分段轉碼的取捨", DB, [
        "整支一次轉：最簡單，但 1 小時影片 = 一個跑數十分鐘、無法分散的任務",
        "分段：每個任務幾秒，加機器就變快",
        "代價：每段參數一致、段首是 keyframe；音訊分段編會有接縫雜音 → 整條另外轉",
    ]),
], y0=Inches(4.2), head_h=Inches(0.5), body_h=Inches(2.25), size=13, head_size=14.5, item_gap=5)

# ============ A11: Deep dive 2 — resumable upload ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 05 深入 2", "可續傳上傳：multipart upload + server 記錄 chunk 狀態")
lx = {"c": Inches(1.2), "a": Inches(4.25), "s": Inches(7.25)}
for k, name, col in (("c", "Client", CLIENT), ("a", "Video Service", APP), ("s", "Blob storage（S3）", CACHE)):
    box(s, lx[k] - Inches(0.95), Inches(1.6), Inches(1.9), Inches(0.45), name, col, WHITE, 12.5)
    line(s, lx[k], Inches(2.05), lx[k], Inches(7.05), color=RGBColor(0xCB, 0xD5, 0xE1), width=1.5)
msgs = [
    ("c", "a", "① 要上傳（metadata、大小）", APP),
    ("a", "s", "CreateMultipartUpload", CACHE),
    ("s", "a", "UploadId", MUTED),
    ("a", "c", "每個 part 的 presigned URL", MUTED),
    ("c", "s", "② PUT part n（可平行）", CACHE),
    ("s", "c", "ETag", MUTED),
    ("c", "a", "③ 回報 part n 的 ETag", APP),
    ("a", "s", "ListParts 比對 → 記錄", CACHE),
    None,
    ("c", "a", "④ 全部傳完", APP),
    ("a", "s", "CompleteMultipartUpload", CACHE),
]
my = Inches(2.5); step = Inches(0.4); extra = 0
for i, m in enumerate(msgs):
    yy = my + i * step + extra
    if m is None:
        extra = Inches(0.15)
        box(s, Inches(0.45), yy - Inches(0.2), Inches(7.55), Inches(0.36),
            "…中斷 → 重新取得 metadata → 跳過已完成的 part…", AMBER_BG, AMBER, 11.5)
        continue
    f, t, txt, col = m
    arrow(s, lx[f], yy, lx[t], yy, color=col, width=1.5)
    if (f, t) in (("c", "s"), ("s", "c")):
        x1, x2 = lx["c"], lx["a"]
    else:
        x1, x2 = min(lx[f], lx[t]), max(lx[f], lx[t])
    label(s, x1, yy - Inches(0.3), x2 - x1, txt, 11, col, PP_ALIGN.CENTER)
explain(s, PANEL_X, Inches(1.6), PANEL_W, Inches(5.45), [
    ("server 記錄每個 chunk 的狀態", DB, [
        "part 編號、ETag、大小 → 存進 metadata",
        "ETag：S3 為每個 part 產生的指紋（類似 checksum）",
        "以 ListParts 驗過的為準：client 回報不可信",
    ]),
    ("中斷之後", AMBER, [
        "重新取得 VideoMetadata → 找出已完成的 chunk → 跳過，只傳剩下的",
        "狀態在 server，所以換頁面、換裝置都能續傳",
    ]),
    ("完成時", GREEN, [
        "用 server 記錄的 (partNumber, ETag) 呼叫 Complete → S3 組成最終物件",
        "更新 metadata 的最終位置",
    ]),
], size=13, title_size=14.5, gap_after=12)

# ============ A12: Deep dive 3 — scale ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 05 深入 3", "擴展：每個元件怎麼撐 1M 上傳 / 100M 觀看")


def stack(slide, x, y, w, h, text, color, n=3, size=12):
    off = Inches(0.08)
    for k in range(n - 1, 0, -1):
        box(slide, x + off * k, y - off * k, w, h, "", color)
    return box(slide, x, y, w, h, text, color, WHITE, size)


ra, rb, rc = Inches(2.05), Inches(3.75), Inches(5.45); rh3 = Inches(0.95)
for yy, t, col in ((ra, "① API 與 metadata", APP), (rb, "② 後處理", ANALYTICS), (rc, "③ 觀看", CDN)):
    label(s, Inches(0.45), yy - Inches(0.42), Inches(4), t, 12.5, col)
box(s, Inches(0.45), ra, Inches(0.95), rh3, "Client", CLIENT, WHITE, 12)
box(s, Inches(1.75), ra, Inches(0.75), rh3, "LB", GATEWAY, WHITE, 12)
stack(s, Inches(2.85), ra, Inches(1.35), rh3, "Video\nService ×N", APP)
box(s, Inches(4.75), ra, Inches(1.1), rh3, "Cache\nhot keys", RED, WHITE, 12)
stack(s, Inches(6.25), ra, Inches(1.55), rh3, "Metadata\n依 video_id 分片", DB, size=11.5)
arrow(s, Inches(1.4), ra + rh3 / 2, Inches(1.75), ra + rh3 / 2)
arrow(s, Inches(2.5), ra + rh3 / 2, Inches(2.85), ra + rh3 / 2)
arrow(s, Inches(4.2), ra + rh3 / 2, Inches(4.75), ra + rh3 / 2)
arrow(s, Inches(5.85), ra + rh3 / 2, Inches(6.25), ra + rh3 / 2)
box(s, Inches(0.45), rb, Inches(1.3), rh3, "Blob\n原始影片", CACHE, WHITE, 12)
box(s, Inches(2.15), rb, Inches(1.6), rh3, "Queue\n吸收上傳尖峰", AMBER, WHITE, 12)
stack(s, Inches(4.15), rb, Inches(1.6), rh3, "Workers ×N\n依 queue 擴縮", ANALYTICS, size=11.5)
box(s, Inches(6.25), rb, Inches(1.55), rh3, "Blob\nsegments", CACHE, WHITE, 12)
arrow(s, Inches(1.75), rb + rh3 / 2, Inches(2.15), rb + rh3 / 2)
arrow(s, Inches(3.75), rb + rh3 / 2, Inches(4.15), rb + rh3 / 2)
arrow(s, Inches(5.75), rb + rh3 / 2, Inches(6.25), rb + rh3 / 2)
box(s, Inches(0.45), rc, Inches(1.3), rh3, "遠方的\n使用者", CLIENT, WHITE, 12)
box(s, Inches(2.6), rc, Inches(1.8), rh3, "CDN 邊緣節點\n（就近）", CDN, WHITE, 12)
box(s, Inches(6.25), rc, Inches(1.55), rh3, "Blob\n（origin）", CACHE, WHITE, 12)
arrow(s, Inches(1.75), rc + Inches(0.3), Inches(2.6), rc + Inches(0.3))
arrow(s, Inches(2.6), rc + Inches(0.65), Inches(1.75), rc + Inches(0.65), color=GREEN)
label(s, Inches(1.75), rc + Inches(0.67), Inches(0.85), "HIT", 11, GREEN, PP_ALIGN.CENTER)
arrow(s, Inches(4.4), rc + Inches(0.3), Inches(6.25), rc + Inches(0.3), color=CDN)
arrow(s, Inches(6.25), rc + Inches(0.65), Inches(4.4), rc + Inches(0.65), color=CDN)
label(s, Inches(4.4), rc + Inches(0.67), Inches(1.85), "MISS：回源、快取", 11, CDN, PP_ALIGN.CENTER)
explain(s, PANEL_X, Inches(1.6), PANEL_W, Inches(5.45), [
    ("Video Service", APP, ["stateless（只發 URL、查 metadata）→ LB 後面水平加機器"]),
    ("Video Metadata", DB, [
        "NoSQL，以 video_id 當 partition key → 平均分散",
        "熱門影片（hot key）：加 replica 或在 DB 前加 cache",
    ]),
    ("Video Processing", ANALYTICS, [
        "內部 queue 吸收上傳高峰",
        "queue 中的 job 數 = auto-scaling 指標",
    ]),
    ("Blob storage + CDN", CDN, [
        "S3 本身可擴展、支援多區域，但離資料中心遠的人仍然慢",
        "CDN 就近回應；沒快取才回源拉取再快取",
    ]),
], size=13, title_size=14.5, gap_after=10)

# ============ A13: Decision summary ============
s = prs.slides.add_slide(BLANK)
header(s, "PART A · 06 收斂", "三大設計決策與取捨")
cards = [
    ("① 數十 GB 怎麼上傳", APP, "presigned URL 直傳\n+ multipart 可續傳", [
        "service 只發 URL、驗證並記錄每個 chunk",
        "斷線 / 換裝置 → 依 server 記錄續傳",
        "✗ 經過 service 轉傳：頻寬與連線卡在 service",
        "取捨：client 邏輯變多（切 chunk、回報 ETag）",
    ]),
    ("② 怎麼變成可串流格式", ANALYTICS, "DAG 後處理\n每段 × 每格式平行", [
        "切段 → 平行轉碼 → manifest → 完成",
        "編排工具負責重試、重排、durable 進度",
        "✗ 整支一次轉：不能平行、失敗整支重來",
        "取捨：段落參數要一致、音訊另外處理",
    ]),
    ("③ 低頻寬 + 1 億次觀看 / 日", CDN, "自適應位元率串流\n+ CDN + cache", [
        "多畫質 + manifest，播放器依網速切換",
        "segment 是靜態檔 → CDN 就近快取",
        "✗ 漸進式下載整支：不能隨網路調畫質",
        "取捨：儲存多份格式、處理成本變高",
    ]),
]
cw = Inches(3.9); gp = Inches(0.3); x0 = Inches(0.5); y = Inches(1.75)
for i, (title, color, choice, items) in enumerate(cards):
    x = x0 + i * (cw + gp)
    box(s, x, y, cw, Inches(0.6), title, color, WHITE, 15)
    box(s, x, y + Inches(0.68), cw, Inches(0.8), choice, GREEN, WHITE, 13)
    card(s, x, y + Inches(1.57), cw, Inches(3.0))
    bullets(s, x + Inches(0.2), y + Inches(1.72), cw - Inches(0.4), Inches(2.8), items, size=13.5, gap=11)
    if i < 2:
        arrow(s, x + cw, y + Inches(0.3), x + cw + gp, y + Inches(0.3))
box(s, Inches(0.5), Inches(6.5), Inches(12.3), Inches(0.6),
    "貫穿全部：service 保持 stateless、可用性優先於一致性（觀看數、快取可以晚幾秒）", INK, WHITE, 13.5)

# ====================================================================================
# Part B — 本 demo 的實作與驗證
# ====================================================================================

# ============ B0: Section divider ============
s = prs.slides.add_slide(BLANK)
bg = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, SW, SH)
bg.fill.solid(); bg.fill.fore_color.rgb = INK; bg.line.fill.background(); bg.shadow.inherit = False
box(s, Inches(0.9), Inches(2.3), Inches(1.6), Inches(0.6), "PART B", ACCENT, WHITE, 18)
textbox(s, Inches(0.9), Inches(3.1), Inches(11.8), Inches(3.0), [
    ("本 demo 的實作與驗證", 40, WHITE, True, 10),
    ("把 Part A 的每個元件換成能跑的東西：docker compose 一鍵啟動、AWS 用 Terraform 部署", 18, RGBColor(0xCB, 0xD5, 0xE1), False, 8),
    ("FastAPI · DynamoDB · MinIO / S3 · Temporal + ffmpeg · HLS + hls.js · nginx / CloudFront · Redis · k6", 14, MUTED, False),
])

# ============ B1: Mapping ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 實作對應", "HLD 的每個元件在 demo 裡用什麼實現")
rows = [
    ("HLD 元件", "本 demo（docker compose）", "AWS（Terraform）"),
    ("Client", "瀏覽器 + hls.js（Safari 原生 HLS）", "同左，經 CloudFront"),
    ("Video Service", "FastAPI api ×2（nginx 後面，stateless）", "api ASG + ALB"),
    ("Metadata DB（NoSQL）", "DynamoDB Local", "DynamoDB on-demand"),
    ("Cache（hot key）", "Redis：metadata cache-aside、觀看數計數", "ElastiCache Redis"),
    ("Blob storage", "MinIO（S3 API）：raw / media 兩個 bucket", "S3（raw 私有、media 只給 CDN 讀）"),
    ("上傳完成 → 觸發處理", "MinIO bucket notification → webhook", "S3 → EventBridge → SQS"),
    ("Video Processing + 編排", "Temporal + ffmpeg worker ×2", "Temporal（EC2 + RDS）· worker ASG"),
    ("CDN", "nginx proxy_cache", "CloudFront + OAC"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(4.4), [3.2, 4.75, 4.2], size=12.5, head_size=13)
box(s, Inches(0.6), Inches(6.25), Inches(12.15), Inches(0.75),
    "同一個 image、同一套 code path，只換 env；api / trigger / worker 是同一個 image 的三個 ROLE", APP, WHITE, 13.5)

# ============ B2: compose architecture ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · COMPOSE", "demo 架構（docker compose）")
cx = [Inches(0.4 + 2.15 * i) for i in range(6)]
cwid = Inches(1.8); bh = Inches(0.85)
yA = Inches(1.75); yB = Inches(2.95); yC = Inches(4.2)
box(s, cx[0], yA, cwid, bh, "觀看者\nhls.js 播放器", CLIENT, WHITE, 12)
box(s, cx[0], yB, cwid, yC + bh - yB, "上傳者\nFile.slice\n8MB part\n4 路平行", CLIENT, WHITE, 12)
box(s, cx[1], yA, cwid, bh, "nginx「CDN」/v/*\nproxy_cache", CDN, WHITE, 12)
box(s, cx[1], yB, cwid, bh, "nginx :8070\n/、/v1/*、/api/*", GATEWAY, WHITE, 12)
box(s, cx[2], yB, cwid, bh, "api-1 / api-2\nstateless", APP, WHITE, 12)
box(s, cx[3], yB, cx[4] + cwid - cx[3], bh, "DynamoDB（videos · parts · tasks）\nRedis（metadata 快取 · 觀看數）", DB, WHITE, 12)
box(s, cx[5], yA, cwid, bh, "MinIO tube-media\nHLS · 縮圖", CACHE, WHITE, 12)
box(s, cx[2], yC, cwid, bh, "MinIO tube-raw\n原片（multipart）", CACHE, WHITE, 12)
box(s, cx[3], yC, cwid, bh, "trigger\nwebhook / SQS", ANALYTICS, WHITE, 12)
box(s, cx[4], yC, cwid, bh, "Temporal\n+ Postgres", AMBER, WHITE, 12)
box(s, cx[5], yC, cwid, bh, "worker-1 / worker-2\nffmpeg", ANALYTICS, WHITE, 12)
arrow(s, cx[0] + cwid, yA + bh / 2, cx[1], yA + bh / 2)
arrow(s, cx[1] + cwid, yA + bh / 2, cx[5], yA + bh / 2, color=CDN)
label(s, cx[2], yA + bh / 2 - Inches(0.34), cx[5] - cx[2], "MISS 才回源 · segment immutable", 10.5, CDN, PP_ALIGN.CENTER)
arrow(s, cx[0] + cwid, yB + bh / 2, cx[1], yB + bh / 2)
arrow(s, cx[1] + cwid, yB + bh / 2, cx[2], yB + bh / 2)
arrow(s, cx[2] + cwid, yB + bh / 2, cx[3], yB + bh / 2, color=DB)
arrow(s, cx[2] + cwid / 2, yB + bh, cx[2] + cwid / 2, yC, color=CACHE)
label(s, cx[2] + cwid / 2 + Inches(0.05), yB + bh + Inches(0.02), Inches(1.1), "multipart API", 9.5, CACHE)
arrow(s, cx[0] + cwid, yC + bh / 2, cx[2], yC + bh / 2, color=CACHE)
label(s, cx[0] + cwid, yC + bh / 2 - Inches(0.33), cx[2] - cx[0] - cwid, "PUT part（presigned）", 10, CACHE, PP_ALIGN.CENTER)
arrow(s, cx[2] + cwid, yC + bh / 2, cx[3], yC + bh / 2, color=ANALYTICS)
label(s, cx[2] + cwid - Inches(0.25), yC + bh + Inches(0.02), Inches(1.4), "ObjectCreated", 9.5, ANALYTICS)
arrow(s, cx[3] + cwid, yC + bh / 2, cx[4], yC + bh / 2, color=AMBER)
arrow(s, cx[4] + cwid, yC + bh / 2, cx[5], yC + bh / 2, color=AMBER)
label(s, cx[4] + cwid - Inches(0.05), yC + bh + Inches(0.02), Inches(0.6), "poll", 9.5, AMBER)
arrow(s, cx[5] + cwid / 2, yC, cx[5] + cwid / 2, yA + bh, color=CACHE)
label(s, cx[5] + cwid / 2 + Inches(0.05), yB + Inches(0.2), Inches(0.75), "寫 HLS", 10, CACHE)
bullets(s, Inches(0.5), Inches(5.4), Inches(12.4), Inches(1.9), [
    "上傳：client 跟 api 拿 presigned URL → bytes 直傳 tube-raw；api 只做 CreateMultipartUpload / ListParts / Complete",
    "處理：CompleteMultipartUpload → MinIO 事件 → trigger 啟動 workflow（id = video_id）→ worker 用 presigned GET（HTTP Range）讀原片",
    "觀看：GET /v1/videos/{id}（Redis → DynamoDB）拿 manifest_url → 播放器經 CDN 抓 master.m3u8 / segment",
    "api / trigger / worker 是同一個 image 的三個 ROLE；ROLE=all 時三個角色同一個 process（本機開發）",
], size=12, gap=4)

# ============ B3: Upload implementation ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 上傳", "上傳的實際 API 與續傳實測")
rows = [
    ("Method · Path", "做什麼（對應深入 2 的步驟）"),
    ("POST /v1/videos", "建 metadata（UPLOADING）+ CreateMultipartUpload → video_id, upload_id, part_size 8MB"),
    ("POST /v1/videos/{id}/parts/presign", "每個 part 的 presigned UploadPart URL（本地簽章、不打 S3）"),
    ("PUT presigned URL", "瀏覽器 File.slice、4 路平行直傳 MinIO / S3，讀回應的 ETag"),
    ("POST /v1/videos/{id}/parts", "回報 ETag → server ListParts 比對 → 寫 parts 表"),
    ("GET /v1/videos/{id}/upload", "續傳用：server 已驗證的 part 清單"),
    ("POST /v1/videos/{id}/complete", "用 server 記錄的 ETag 呼叫 CompleteMultipartUpload → UPLOADED（不在這裡啟動處理）"),
    ("GET /v1/videos/{id}", "metadata（Redis cache-aside）+ manifest_url（CDN 路徑）"),
]
table(s, rows, Inches(0.6), Inches(1.5), Inches(12.15), Inches(3.4), [3.6, 8.55], size=11.5, head_size=12)
textbox(s, Inches(0.6), Inches(5.12), Inches(12.2), Inches(0.4),
        [("實測（90s 1080p，66MB，8 個 part）：傳 4 個 →「模擬中斷」→ 重選同一個檔案", 13.5, INK, True)])
px = Inches(0.6); pw = Inches(0.9); pg = Inches(0.1); py = Inches(5.6); ph = Inches(0.7)
for i in range(8):
    done = i < 4
    box(s, px + i * (pw + pg), py, pw, ph, f"part {i + 1}\n" + ("已驗證" if done else "續傳"),
        GREEN if done else CLIENT, WHITE, 11)
ax_ = px + 8 * (pw + pg) + Inches(0.05)
arrow(s, ax_, py + ph / 2, ax_ + Inches(0.4), py + ph / 2, color=AMBER)
box(s, ax_ + Inches(0.45), py, Inches(3.65), ph, "server 記得 4 個（33.6MB）\n只傳 5–8，再 complete", AMBER, WHITE, 11.5)
label(s, Inches(0.6), py + ph + Inches(0.08), Inches(12.2),
      "錯的 ETag → rejected · part 沒傳完就 complete → 409 · presigned URL 過期（403）→ 重新 presign 那個 part · AWS lifecycle 1 天後 abort 未完成的 multipart", 11)

# ============ B4: Trigger ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 觸發", "上傳完成怎麼觸發處理：物件儲存事件")
textbox(s, Inches(0.6), Inches(1.6), Inches(6), Inches(0.4), [("compose", 14, INK, True)])
flow(s, [
    ("tube-raw", "CompleteMultipart\nUpload", CACHE),
    ("MinIO notification", "queue_dir：trigger 掛掉\n事件先存磁碟", CDN),
    ("webhook", "POST /internal/s3-events\nBearer token", GATEWAY),
    ("trigger", "start_workflow\nid = video_id", ANALYTICS),
    ("Temporal", "ProcessVideo", AMBER),
], Inches(0.6), Inches(2.0), Inches(2.25), Inches(1.0), Inches(0.225), size=11)
textbox(s, Inches(0.6), Inches(3.2), Inches(6), Inches(0.4), [("AWS", 14, INK, True)])
flow(s, [
    ("S3 raw", "ObjectCreated", CACHE),
    ("EventBridge", "rule：Object Created", CDN),
    ("SQS", "長輪詢\n成功才刪訊息", GATEWAY),
    ("trigger", "start_workflow\nid = video_id", ANALYTICS),
    ("Temporal", "ProcessVideo", AMBER),
], Inches(0.6), Inches(3.6), Inches(2.25), Inches(1.0), Inches(0.225), size=11)
column_cards(s, [
    ("為什麼用事件", APP, [
        "上傳與處理解耦：任何方式寫進 raw bucket 的原片都會被處理",
        "trigger 暫時掛掉，事件不會掉（MinIO queue_dir / SQS）",
    ]),
    ("at-least-once → 必須冪等", DB, [
        "workflow_id = video_id + REJECT_DUPLICATE",
        "重複事件 → WorkflowAlreadyStartedError → 記為 duplicate",
        "smoke：重送同一個事件 → duplicate，不會處理兩次",
    ]),
], y0=Inches(4.95), cw=Inches(5.95), gap=Inches(0.25), head_h=Inches(0.5), body_h=Inches(1.45),
    size=12.5, head_size=14, item_gap=6)

# ============ B5: DAG ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · TEMPORAL DAG", "DAG 實際長什麼樣（Temporal + ffmpeg）")
rows_ = [("240p", True), ("360p", True), ("…", None), ("1080p", True), ("audio", False), ("thumbnail", False)]
ry0 = Inches(1.95); rstep = Inches(0.66); rh_ = Inches(0.5)
mid = ry0 + rstep * 2.5 + rh_ / 2
box(s, Inches(0.4), mid - Inches(0.55), Inches(1.4), Inches(1.1), "probe\nffprobe\n長度 / 解析度 / 音訊", CLIENT, WHITE, 11)
cell_x = Inches(3.05); cellw = Inches(0.78); cellg = Inches(0.08)
pkx = Inches(7.65); pkw = Inches(1.55)
mfx = Inches(9.6); mfw = Inches(1.5); fnx = Inches(11.4); fnw = Inches(1.55)
for i, (nm, kind) in enumerate(rows_):
    yy = ry0 + i * rstep
    if kind is None:
        label(s, Inches(2.1), yy + Inches(0.05), Inches(6.5), "…（480p / 720p 同上；只產生 ≤ 原片高度的畫質）", 10.5, MUTED)
        continue
    box(s, Inches(2.1), yy, Inches(0.85), rh_, nm, APP if kind else (DB if nm == "audio" else CDN), WHITE, 10.5)
    arrow(s, Inches(1.8), mid, Inches(2.1), yy + rh_ / 2, color=MUTED, width=1.2)
    if kind:
        for j, sl in enumerate(["seg 0", "seg 1", "seg 2", "…", "seg 22"]):
            box(s, cell_x + j * (cellw + cellg), yy, cellw, rh_, sl, ANALYTICS if sl != "…" else LIGHT,
                WHITE if sl != "…" else MUTED, 10, bold=False)
        endx = cell_x + 5 * (cellw + cellg) - cellg
        arrow(s, endx, yy + rh_ / 2, pkx, yy + rh_ / 2, width=1.2)
        box(s, pkx, yy, pkw, rh_, f"package {nm}", GREEN, WHITE, 10.5)
        arrow(s, pkx + pkw, yy + rh_ / 2, mfx, mid, color=GREEN, width=1.2)
    elif nm == "audio":
        box(s, cell_x, yy, cell_x + 5 * (cellw + cellg) - cellg - cell_x, rh_, "整條 AAC 128k（一次編完）", DB, WHITE, 10.5)
        arrow(s, cell_x + 5 * (cellw + cellg) - cellg, yy + rh_ / 2, pkx, yy + rh_ / 2, width=1.2)
        box(s, pkx, yy, pkw, rh_, "package audio", GREEN, WHITE, 10.5)
        arrow(s, pkx + pkw, yy + rh_ / 2, mfx, mid, color=GREEN, width=1.2)
    else:
        box(s, cell_x, yy, Inches(1.6), rh_, "thumb.jpg", CDN, WHITE, 10.5)
        line(s, cell_x + Inches(1.6), yy + rh_ / 2, pkx + pkw, yy + rh_ / 2, color=CDN, width=1.2)
        arrow(s, pkx + pkw, yy + rh_ / 2, mfx, mid, color=CDN, width=1.2)
box(s, mfx, mid - Inches(0.55), mfw, Inches(1.1), "master\nmanifest\n實算 BANDWIDTH", AMBER, WHITE, 11)
arrow(s, mfx + mfw, mid, fnx, mid)
box(s, fnx, mid - Inches(0.65), fnw, Inches(1.3), "finalize\nREADY\n清快取\n刪 work/", RED, WHITE, 11)
label(s, cell_x, ry0 - Inches(0.36), Inches(4.3), "fan-out：每段 × 每畫質一個 activity（平行）", 11, ANALYTICS, PP_ALIGN.CENTER)
label(s, pkx - Inches(0.6), ry0 - Inches(0.36), Inches(2.8), "fan-in：該畫質全部段落完成", 11, GREEN, PP_ALIGN.CENTER)
rows = [
    ("影片（本機 Docker，2 worker × 4 併發）", "DAG 節點", "事件 → READY"),
    ("30s 1080p", "51", "9.6 s"),
    ("90s 1080p（23 段 × 5 畫質 = 115 個 transcode）", "126", "23.1 s"),
    ("90s 1080p · 處理中 kill worker-1（4 個 activity 跑到一半）", "126（4 個重試）", "25.7 s"),
]
table(s, rows, Inches(0.6), Inches(5.95), Inches(12.15), Inches(1.2), [7.15, 2.4, 2.6], size=11.5, head_size=11.5,
      cell_fill=lambda r, c, t: (AMBER_BG if r == 3 else None))

# ============ B6: HLS + ABR ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · HLS / ABR", "HLS manifest 實例與 ABR 實測")
label(s, Inches(0.6), Inches(1.5), Inches(7), "master.m3u8（90s 1080p 實際產出，節錄）", 12, INK)
codebox(s, Inches(0.6), Inches(1.82), Inches(7.3), Inches(2.3), """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",URI="audio/index.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=479278,RESOLUTION=428x240
240p/index.m3u8
#  … 360p / 480p / 720p …
#EXT-X-STREAM-INF:BANDWIDTH=5144868,RESOLUTION=1920x1080
1080p/index.m3u8""", size=11.5)
card(s, Inches(8.15), Inches(1.5), Inches(4.6), Inches(2.62))
bullets(s, Inches(8.3), Inches(1.62), Inches(4.35), Inches(2.45), [
    "5 種畫質 240p～1080p，4s fMP4 segment + 獨立音軌",
    "BANDWIDTH 用實際 segment 大小算（peak），不是目標 bitrate",
    "segment immutable → 快取 1 年；master 60s",
], size=13.5, gap=8)
textbox(s, Inches(0.6), Inches(4.35), Inches(12.2), Inches(0.4),
        [("實測（Playwright + Chrome）：1080p 播放中把頻寬限到 400 kbps", 14, INK, True)])
tl = [("1080p", "不限速", GREEN, 2.3), ("360p", "限速 400 kbps", AMBER, 2.3), ("240p", "buffer 保持正值", RED, 2.6),
      ("720p / 1080p", "解除限速", GREEN, 2.6)]
tx = Inches(0.6); ty = Inches(4.85)
for i, (q, d, col, w) in enumerate(tl):
    box(s, tx, ty, Inches(w), Inches(0.85), q + "\n" + d, col, WHITE, 13)
    tx += Inches(w)
    if i < len(tl) - 1:
        arrow(s, tx, ty + Inches(0.425), tx + Inches(0.15), ty + Inches(0.425))
        tx += Inches(0.15)
label(s, Inches(11.0), ty + Inches(0.25), Inches(1.8), "沒有卡住", 13, GREEN, PP_ALIGN.CENTER)
label(s, Inches(0.6), Inches(5.95), Inches(12.2),
      "限速是真的：播放器送 X-Throttle-Bps → nginx limit_rate 在網路層限速，hls.js 量到的是真實下載速度", 12, h=Inches(0.35))
label(s, Inches(0.6), Inches(6.35), Inches(12.2),
      "DEBUG_OVERLAY=1 把畫質名稱燒進畫面；統計面板顯示每個 segment 的畫質 / 大小 / 耗時 / CDN HIT·MISS", 12, h=Inches(0.35))

# ============ B7: Data model ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 資料模型", "資料模型：DynamoDB metadata + 物件儲存")
rows = [
    ("表", "Key", "存什麼"),
    ("videos", "video_id", "title、上傳者、status、大小 / part 規劃、probe 結果、renditions、manifest、views"),
    ("parts", "video_id + part_number", "etag、size、verified_at — 可續傳上傳的 chunk 狀態"),
    ("tasks", "video_id + task", "status、worker、attempt、耗時 — DAG 節點（給 UI；編排狀態在 Temporal）"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(1.6), [1.5, 3.0, 7.65], size=12, head_size=12.5)
steps = [("UPLOADING", "", CLIENT), ("UPLOADED", "", GATEWAY), ("QUEUED", "", AMBER), ("PROCESSING", "", ANALYTICS), ("READY", "", GREEN)]
flow(s, steps, Inches(0.6), Inches(3.4), Inches(1.75), Inches(0.5), Inches(0.3), size=11.5)
box(s, Inches(10.95), Inches(3.4), Inches(1.8), Inches(0.5), "FAILED / ABORTED", RED, WHITE, 11)
label(s, Inches(0.6), Inches(3.98), Inches(12.2), "狀態轉換都用 DynamoDB 條件更新（status IN (...)）→ 重複事件 / 重試不會讓狀態倒退", 12, h=Inches(0.35))
codebox(s, Inches(0.6), Inches(4.5), Inches(7.6), Inches(2.5), """tube-raw/raw/{video_id}/source      # 原片
tube-media/v/{video_id}/master.m3u8  # 快取 60s
tube-media/v/{video_id}/{240p…1080p}/
    index.m3u8 · init.mp4 · seg_*.m4s  # 1 年
tube-media/v/{video_id}/audio/ · thumb.jpg
tube-media/work/{video_id}/          # 中間產物""", size=11.5)
card(s, Inches(8.45), Inches(4.5), Inches(4.3), Inches(2.5))
bullets(s, Inches(8.6), Inches(4.63), Inches(4.05), Inches(2.3), [
    "video_id 當 partition key 水平分割",
    "首頁 feed GSI 是單一 partition：demo 夠用，正式版分桶",
    "work/ finalize 時刪，另有 lifecycle 2 天兜底",
], size=12, gap=6)

# ============ B8: AWS ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · AWS", "AWS 部署（Terraform：infra/）")
ax = [Inches(0.4 + 1.85 * i) for i in range(7)]
aw = Inches(1.5); bh = Inches(0.85)
yA = Inches(1.7); yB = Inches(2.85); yC = Inches(4.1)
box(s, ax[0], yA, aw, yB + bh - yA, "Browser\nhttps\nhls.js", CLIENT, WHITE, 11)
box(s, ax[1], yA, aw, yB + bh - yA, "CloudFront\n/ → ALB\n/v/* → S3", CDN, WHITE, 11)
arrow(s, ax[0] + aw, yA + (yB + bh - yA) / 2, ax[1], yA + (yB + bh - yA) / 2)
box(s, ax[2], yA, aw, bh, "ALB", GATEWAY, WHITE, 12)
box(s, ax[3], yA, aw, bh, "api ASG\nstateless", APP, WHITE, 11)
box(s, ax[4], yA, ax[5] + aw - ax[4], bh, "DynamoDB on-demand\nElastiCache Redis", DB, WHITE, 11)
arrow(s, ax[1] + aw, yA + bh / 2, ax[2], yA + bh / 2)
arrow(s, ax[2] + aw, yA + bh / 2, ax[3], yA + bh / 2)
arrow(s, ax[3] + aw, yA + bh / 2, ax[4], yA + bh / 2, color=DB)
box(s, ax[6], yB, aw, bh, "S3 media\n只允許 OAC", CACHE, WHITE, 11)
arrow(s, ax[1] + aw, yB + bh / 2, ax[6], yB + bh / 2, color=CDN)
label(s, ax[2], yB + bh / 2 - Inches(0.33), ax[6] - ax[2], "/v/*（OAC）· segment 快取 1 年 · master 60s", 10.5, CDN, PP_ALIGN.CENTER)
box(s, ax[1], yC, aw, bh, "S3 raw\n私有 · lifecycle", CACHE, WHITE, 11)
box(s, ax[2], yC, aw, bh, "EventBridge\nObjectCreated", CDN, WHITE, 11)
box(s, ax[3], yC, aw, bh, "SQS\nat-least-once", GATEWAY, WHITE, 11)
box(s, ax[4], yC, aw, bh, "trigger\n長輪詢", ANALYTICS, WHITE, 11)
box(s, ax[5], yC, aw, bh, "Temporal EC2\n+ RDS Postgres", AMBER, WHITE, 10.5)
box(s, ax[6], yC, aw, bh, "worker ASG\nmin 0 · Spot", ANALYTICS, WHITE, 11)
box(s, ax[0], yC, aw, bh, "Browser\n上傳", CLIENT, WHITE, 11)
arrow(s, ax[0] + aw, yC + bh / 2, ax[1], yC + bh / 2, color=CACHE)
for i in range(1, 6):
    arrow(s, ax[i] + aw, yC + bh / 2, ax[i + 1], yC + bh / 2, color=AMBER if i >= 4 else MUTED)
label(s, ax[0], yC + bh + Inches(0.02), Inches(1.9), "presigned PUT（直傳）", 9.5, CACHE)
arrow(s, ax[6] + aw / 2, yC, ax[6] + aw / 2, yB + bh, color=CACHE)
label(s, ax[5], yC + bh + Inches(0.02), Inches(3.3), "依 Temporal backlog 擴縮 worker", 9.5, AMBER, PP_ALIGN.RIGHT)
arrow(s, ax[3] + aw / 2, yA + bh, ax[1] + aw, yC + Inches(0.15), color=CACHE, width=1.2)
label(s, ax[2] + Inches(0.3), yB + bh + Inches(0.02), Inches(1.6), "multipart API", 9.5, CACHE)
aws_notes = [
    "同一個 image、只換 env：不設 S3_ENDPOINT / DYNAMO_ENDPOINT = 連 AWS；設了 SQS_QUEUE_URL = trigger 長輪詢 SQS",
    "media bucket 不公開：只有 CloudFront（OAC）讀得到；raw bucket 只收 presigned PUT，未完成的 multipart 1 天後 abort",
    "轉碼算力最貴：worker ASG 依 Temporal backlog 擴縮、閒置縮到 0、用 Spot（被收回 = heartbeat 逾時 → 重排，跟 kill worker 同一條路）",
]
if AWS_COST:
    aws_notes.append("成本：" + AWS_COST)
bullets(s, Inches(0.4), Inches(5.35), Inches(12.5), Inches(1.9), aws_notes, size=12, gap=5)

# ============ B9: Verified ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 驗證", "端到端驗證結果（本機 Docker）")
rows = [
    ("情境", "結果"),
    ("pytest（11 項）", "畫質梯 / 分段 / manifest / part 規劃 / 事件解析 + Temporal workflow（time-skipping）全部通過"),
    ("上傳 4 個 part →「斷線」→ 續傳", "server 記得 4 個（33.6MB），只傳剩下 4 個；錯的 ETag 被拒、沒傳完就 complete → 409"),
    ("30s 1080p：事件 → READY", "9.6s；51 個節點；5 種畫質 + 音軌，每種 8 個 segment、共 30.00s"),
    ("90s 1080p：事件 → READY", "23.1s；126 個節點"),
    ("處理中 kill worker-1", "25.7s 照樣 READY；4 個跑到一半的 activity 由 worker-2 重試完成"),
    ("重送同一個「上傳完成」事件", "duplicate（workflow id = video_id），不會處理兩次"),
    ("CDN · metadata", "同一個 segment：MISS → HIT · 第二次 GET 命中 Redis"),
    ("觀看數", "Redis INCR ×7 → 5s 後批次寫回 → DynamoDB views = 7"),
    ("Playwright：模擬中斷 → 重選檔案", "從 4/8 個 part 接著傳完，DAG 即時顯示"),
    ("Playwright：播放中限速 400 kbps", "1080p → 360p → 240p，buffer 保持正值；解除後 → 720p；手動選 240p 生效"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(4.4), [3.9, 8.25], size=11.5, head_size=12.5,
      cell_fill=lambda r, c, t: GREEN_BG if c == 1 else None)
codebox(s, Inches(0.6), Inches(6.15), Inches(12.15), Inches(1.05), """pytest -q tests
python scripts/smoke.py --sample /tmp/s90.mp4 --kill-worker      # 不帶參數 = 自動產生 30s 1080p 跑端到端""", size=11.5)

# ============ B10: Load test ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · K6 壓測", "k6 壓測（loadtest/）")
if LOADTEST["measured"]:
    rows = [("場景", "設定", "p50 / p95", "吞吐", "結果")] + list(LOADTEST["rows"])
    widths = [1.9, 3.75, 1.95, 1.6, 2.95]
else:
    rows = [("場景", "設定", "結果")] + [(r[0], r[1], r[4]) for r in LOADTEST["rows"]]
    widths = [2.2, 6.4, 3.55]
table(s, rows, Inches(0.6), Inches(1.5), Inches(12.15), Inches(2.6), widths, size=11.5, head_size=12,
      cell_fill=(None if LOADTEST["measured"] else (lambda r, c, t: AMBER_BG if c == 2 else None)))
label(s, Inches(0.6), Inches(4.2), Inches(12.2), "環境：" + LOADTEST["env"], 11)
textbox(s, Inches(0.6), Inches(4.6), Inches(12.2), Inches(0.4), [("壓測抓到並已修正的 3 個 bug", 14, INK, True)])
column_cards(s, [
    ("① 觀看數倒退", RED, [
        "顯示值 = 快取的 views + 待寫回量 → flush 後快取還是舊的",
        "修正：獨立累計計數 views:total（只 INCR）",
        "24,254 次倒退 → 0",
    ]),
    ("② nginx 沒有 keepalive → 502", AMBER, [
        "每個請求開新 TCP → 臨時 port 用完",
        "修正：upstream keepalive（重用連線）",
        "7,505 個 502 → 0；吞吐 3.5×",
    ]),
    ("③ Vary 打碎 CDN 快取", CDN, [
        "Vary: Origin, Accept-Encoding → 同一段存 8 份",
        "修正：CDN 忽略 Vary",
        "回源 1,440 → 360（4×）",
    ]),
], y0=Inches(5.05), cw=Inches(3.9), gap=Inches(0.225), head_h=Inches(0.45), body_h=Inches(1.55),
    size=11.5, head_size=13, item_gap=3)

# ============ B11: Limits ============
s = prs.slides.add_slide(BLANK)
header(s, "PART B · 限制", "已知限制")
lims = [
    ("CPU 轉碼", "libx264 veryfast；正式系統用 GPU / 硬體編碼，熱門影片再做高品質編碼（per-title）"),
    ("沒有 DRM / 字幕", "也沒有多音軌語言"),
    ("feed 單一 partition", "首頁 GSI 用常數 PK：熱 partition；正式版分桶或時間分區"),
    ("Safari 原生 HLS", "統計面板與限速模擬只在 hls.js 下有效"),
    ("MinIO 單台", "沒有 erasure coding；AWS S3 是 11 個 9 的耐久度"),
    ("不檢查內容", "上傳的不是影片要到 probe 才發現（→ FAILED，non_retryable）"),
]
cw = Inches(3.9); gp = Inches(0.225); x0 = Inches(0.6)
for i, (t, d) in enumerate(lims):
    x = x0 + (i % 3) * (cw + gp); y = Inches(1.75) + (i // 3) * Inches(2.0)
    st = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, Inches(0.1), Inches(1.75))
    st.fill.solid(); st.fill.fore_color.rgb = RED; st.line.fill.background(); st.shadow.inherit = False
    card(s, x + Inches(0.1), y, cw - Inches(0.1), Inches(1.75))
    textbox(s, x + Inches(0.3), y + Inches(0.15), cw - Inches(0.45), Inches(1.5),
            [(t, 15, INK, True, 6), (d, 12.5, MUTED, False)])
box(s, Inches(0.6), Inches(5.95), Inches(12.15), Inches(0.95),
    "刻意的取捨：觀看數最多落後 5s、metadata 快取 60s（可用性 > 一致性）\n分段轉碼換來平行與局部重試，代價是要嚴格控制 keyframe / 幀率 / 編碼參數，音訊另外處理", AMBER, WHITE, 12.5)

# ============ B12: Summary ============
s = prs.slides.add_slide(BLANK)
header(s, "總結", "設計 → 實作 → 驗證")
strip_rows(s, [
    ("上傳：presigned 直傳 + multipart 續傳", "S3 multipart 8MB part · server ListParts 驗 ETag、記在 parts 表 → 中斷後只傳剩下的 part", APP),
    ("觸發：物件儲存事件", "MinIO webhook / S3 → EventBridge → SQS；at-least-once，workflow id = video_id 冪等", ANALYTICS),
    ("處理：DAG，每段 × 每格式平行", "Temporal + ffmpeg：90s 1080p 23.1s READY；kill worker 照樣完成（25.7s）", AMBER),
    ("觀看：ABR + CDN", "HLS 5 種畫質 · 400 kbps 下 1080p → 240p 不卡 · CDN 命中 99.94%、吞吐為直打 origin 的 2.3×", CDN),
    ("擴展：stateless + NoSQL + cache", "api ×N · DynamoDB · Redis 擋 hot key（116,173 次觀看只寫 DB 22 次）· worker 依 backlog 擴縮", DB),
], y0=Inches(1.6), rh=Inches(0.92), gap=Inches(0.13), title_size=14.5, body_size=12.5)

prs.save("YouTube.pptx")
print("saved YouTube.pptx ·", len(prs.slides._sldIdLst), "slides")
