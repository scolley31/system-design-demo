"""產生 YouTube（Tube demo）系統設計簡報（.pptx）。

從 DESIGN.md / README.md 的決策地圖、API、上傳（presign + multipart + 續傳）、物件儲存事件觸發、
Temporal 後處理 DAG、HLS / ABR、擴展、資料模型、實測結果與部署整理成投影片。視覺風格沿用 Google Docs/build_ppt.py。
執行：../Messenger/.venv/bin/python build_ppt.py（或 pip install python-pptx && python build_ppt.py）

壓測數字只放在下方 LOADTEST 一個地方：loadtest/README.md 有實測數字後，把 measured 改 True、填 rows 即可。
AWS 月成本只放在 AWS_COST：infra/README.md 有估算後填字串（None = 不顯示金額）。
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




# ============ Slide 1: Title ============
s = prs.slides.add_slide(BLANK)
bg = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, SW, SH)
bg.fill.solid(); bg.fill.fore_color.rgb = INK; bg.line.fill.background(); bg.shadow.inherit = False
box(s, Inches(0.9), Inches(2.0), Inches(1.5), Inches(1.5), "HLS", RED, WHITE, 32)
textbox(s, Inches(0.9), Inches(3.7), Inches(11.8), Inches(2.5), [
    ("Tube（YouTube-style demo）", 44, WHITE, True, 6),
    ("System Design demo — 上傳數十 GB 的影片、轉成多畫質、在低頻寬下也能流暢播放", 20, RGBColor(0xCB, 0xD5, 0xE1), False, 10),
    ("presigned 直傳 + multipart 續傳 · 物件儲存事件 → Temporal DAG 分段平行轉碼 · HLS ABR + CDN", 14, MUTED, False, 4),
    ("依「Design YouTube」PDF · FastAPI + Temporal + ffmpeg + DynamoDB + MinIO / S3 + Redis + hls.js · 附 k6 壓測", 14, MUTED, False),
])

# ============ Slide 2: Requirements ============
s = prs.slides.add_slide(BLANK)
header(s, "01 · REQUIREMENTS", "需求與規模")
column_cards(s, [
    ("功能性 (FR)", APP, [
        "上傳影片",
        "串流觀看",
        "（PDF 只要求這兩個；搜尋、留言、推薦不在範圍內）",
    ]),
    ("非功能性 (NFR)", DB, [
        "高可用，可用性優先於一致性",
        "單支影片可達數十 GB",
        "低頻寬下也要低延遲地播放",
        "~1M 上傳 / 日、~100M 觀看 / 日",
    ]),
    ("粗估", ANALYTICS, [
        "上傳 ≈ 12 支 / s（平均），全部直打 S3",
        "觀看 ≈ 1,160 次 / s（平均），尖峰數倍 → 幾乎全在 CDN 命中",
        "metadata ≈ 365M 列 / 年 → 可水平分割的 NoSQL",
        "實測：90s 1080p 原片 66MB → 5 種畫質共 113MB + 音軌",
    ]),
], body_h=Inches(3.9), size=13, item_gap=10)
textbox(s, Inches(0.6), Inches(6.85), Inches(12.2), Inches(0.4), [
    ("PDF 經驗法則：> 10MB、不需要 SQL 查詢 → blob storage。影片從頭到尾不進 DB，DB 只存 metadata 與 S3 key。", 12, MUTED, False)])

# ============ Slide 3: Decision map ============
s = prs.slides.add_slide(BLANK)
header(s, "決策地圖", "三大關鍵架構決策")
cards = [
    ("① 數十 GB 怎麼上傳", APP, "presigned URL 直傳\n+ S3 multipart（8MB part）", [
        "server 只發 URL、ListParts 驗 ETag",
        "每個 part 的狀態記在 parts 表",
        "斷線 / 換裝置 → 從 server 記錄續傳",
        "替代：經過 service 轉傳（PDF 否定：頻寬與連線卡在 service）",
    ]),
    ("② 怎麼變成可串流格式", DB, "Temporal 編排的 DAG\n每段 × 每畫質平行轉碼", [
        "probe → N×R transcode（fan-out）",
        "→ 每畫質 package fMP4（fan-in）",
        "→ master manifest → READY",
        "替代：單一 ffmpeg 全畫質（不能平行）、自寫 queue + DB 排程、MediaConvert",
    ]),
    ("③ 低頻寬 + 1 億次 / 日", CACHE, "HLS 自適應位元率\n+ CDN + Redis", [
        "240p～1080p 五種畫質、4s segment",
        "播放器依量到的頻寬切換",
        "segment immutable → CDN 快取 1 年",
        "替代：漸進式下載整支 mp4（不能隨網路調整畫質）",
    ]),
]
cw = Inches(3.9); gp = Inches(0.3); x0 = Inches(0.5); y = Inches(1.75)
for i, (title, color, choice, items) in enumerate(cards):
    x = x0 + i * (cw + gp)
    box(s, x, y, cw, Inches(0.6), title, color, WHITE, 15)
    box(s, x, y + Inches(0.68), cw, Inches(0.75), choice, GREEN, WHITE, 12)
    card(s, x, y + Inches(1.52), cw, Inches(3.1))
    bullets(s, x + Inches(0.2), y + Inches(1.68), cw - Inches(0.4), Inches(2.8), items, size=12, gap=8)
    if i < 2:
        arrow(s, x + cw, y + Inches(0.3), x + cw + gp, y + Inches(0.3))
textbox(s, Inches(0.5), Inches(6.45), Inches(12.3), Inches(0.8), [
    ("配套：上傳完成由物件儲存事件觸發（不是 api 直接啟動）· workflow id = video_id 冪等 · 觀看數 Redis INCR、每 5s 批次寫回 DynamoDB。", 13, MUTED, False)])

# ============ Slide 4: API ============
s = prs.slides.add_slide(BLANK)
header(s, "02 · API", "API：service 只發 URL，影片 bytes 不經過 service")
rows = [
    ("Method · Path", "說明"),
    ("POST /v1/videos", "建 metadata（UPLOADING）+ CreateMultipartUpload（唯一打 S3 的一步）→ {video_id, upload_id, part_size, total_parts}"),
    ("POST /v1/videos/{id}/parts/presign", "{part_numbers} → 每個 part 的 presigned UploadPart URL（本地計算簽章、不打 S3；一次 ≤ 100 個）"),
    ("PUT presigned URL（直打 S3 / MinIO）", "client 上傳 part，從回應 header 讀 ETag"),
    ("POST /v1/videos/{id}/parts", "{parts:[{part_number, etag, size}]} → server ListParts 比對 ETag → 寫 parts 表；回 verified / rejected"),
    ("GET /v1/videos/{id}/upload", "續傳用：已驗證的 part 清單"),
    ("POST /v1/videos/{id}/complete · /abort", "每個 part 都有記錄、總大小相符 → CompleteMultipartUpload（用 server 記錄的 ETag）→ UPLOADED"),
    ("GET /v1/videos/{id}", "PDF 的 GET /videos/:videoId：metadata（Redis cache-aside）+ manifest_url（CDN 路徑），不是整支影片"),
    ("GET /v1/videos · POST /{id}/view", "首頁最新影片（GSI by_created）· 觀看數 +1（Redis INCR）"),
    ("GET /v1/videos/{id}/tasks", "DAG 每個節點的狀態 + workflow 的 progress query"),
    ("GET /v/{id}/master.m3u8 · …/seg_00000.m4s", "HLS manifest / init.mp4 / segment：走 CDN，不經過 service"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(4.7), [3.9, 8.25], size=11, head_size=12)
box(s, Inches(0.6), Inches(6.45), Inches(12.15), Inches(0.65),
    "PDF 原本的 POST /videos/upload 在 HLD 改成「跟 service 要 presigned URL」；complete 不啟動處理 — 處理由物件儲存事件觸發", AMBER, WHITE, 13)

# ============ Slide 5: High-level architecture ============
s = prs.slides.add_slide(BLANK)
header(s, "03 · HIGH-LEVEL ARCHITECTURE", "整體架構（docker compose）")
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

# ============ Slide 6: Streaming terms ============
s = prs.slides.add_slide(BLANK)
header(s, "04 · STREAMING 名詞", "串流名詞速查：從 codec 到 segment")
rows = [
    ("名詞", "是什麼", "本 demo 的選擇"),
    ("codec", "壓縮 / 解壓縮影像與聲音的演算法（決定畫質 vs 檔案大小）", "H.264（libx264 veryfast, main profile）+ AAC 128k"),
    ("container", "把影像、聲音、metadata 裝在一起的檔案格式", "fMP4（init.mp4 + seg_xxxxx.m4s）— 與 DASH 共用（CMAF）"),
    ("bitrate", "每秒多少 bits；解析度與 codec 決定能壓到多小", "240p 400k · 360p 800k · 480p 1.4M · 720p 2.8M · 1080p 5M"),
    ("manifest", "primary（master）列出所有畫質；media manifest 列出某畫質的每個 segment", "master.m3u8 + {rendition}/index.m3u8 + audio/index.m3u8"),
    ("segment", "幾秒長、可獨立解碼的片段（從 keyframe 開始）", "4s；GOP 2s、開頭強制 IDR"),
    ("ABR", "播放器依頻寬逐段挑畫質（adaptive bitrate streaming）", "HLS + hls.js（Safari 原生 HLS）"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(4.2), [1.7, 5.6, 4.85], size=12, head_size=13)
box(s, Inches(0.6), Inches(6.1), Inches(12.15), Inches(0.9),
    "畫質梯只產生 ≤ 原片高度的畫質（不放大）\nDEBUG_OVERLAY=1 時把畫質名稱燒進畫面 → demo 時看得出 ABR 切換", APP, WHITE, 13)

# ============ Slide 7: Upload sequence ============
s = prs.slides.add_slide(BLANK)
header(s, "05 · UPLOAD", "上傳序列：presign + S3 multipart")
lx = {"c": Inches(1.4), "a": Inches(6.45), "s": Inches(11.5), "t": Inches(12.95)}
for k, name, col in (("c", "client（瀏覽器）", CLIENT), ("a", "Video Service（api）", APP), ("s", "S3 / MinIO", CACHE)):
    box(s, lx[k] - Inches(1.0), Inches(1.55), Inches(2.0), Inches(0.5), name, col, WHITE, 12.5)
    line(s, lx[k], Inches(2.05), lx[k], Inches(6.95), color=RGBColor(0xCB, 0xD5, 0xE1), width=1.5)
msgs = [
    ("c", "a", "① POST /v1/videos {title, filename, size}", APP),
    ("a", "s", "② CreateMultipartUpload", CACHE),
    ("s", "a", "UploadId", MUTED),
    ("a", "c", "{video_id, upload_id, part_size = 8MB, total_parts}", MUTED),
    ("c", "a", "③ POST parts/presign {part_numbers} → URLs（本地簽章、不打 S3）", APP),
    ("c", "s", "④ PUT part n（4 路平行、File.slice）→ 回應 header ETag", CACHE),
    ("c", "a", "⑤ POST parts {part_number, etag, size}", APP),
    ("a", "s", "ListParts → 比對 ETag → parts 表", CACHE),
    ("c", "a", "⑥ POST complete", APP),
    ("a", "s", "CompleteMultipartUpload（server 記錄的 ETag）", CACHE),
    ("s", "t", "", ANALYTICS),
]
my = Inches(2.5); step = Inches(0.42)
for i, (f, t, txt, col) in enumerate(msgs):
    yy = my + i * step
    arrow(s, lx[f], yy, lx[t], yy, color=col, width=1.5)
    if txt:
        x1, x2 = min(lx[f], lx[t]), max(lx[f], lx[t])
        label(s, x1, yy - Inches(0.3), x2 - x1, txt, 10.5, col if col != MUTED else MUTED, PP_ALIGN.CENTER)
label(s, Inches(9.6), my + 10 * step - Inches(0.3), Inches(3.5), "ObjectCreated 事件 → trigger", 10.5, ANALYTICS, PP_ALIGN.RIGHT)
label(s, Inches(0.6), Inches(7.0), Inches(12.2),
      "part ≥ 5MB（最後一個除外）、最多 10,000 個 → 超過時自動放大 part（上限 MAX_UPLOAD_GB=50 可調）· presigned URL 1 小時，過期（403）就重新 presign 那個 part", 10.5)

# ============ Slide 8: Resumable upload ============
s = prs.slides.add_slide(BLANK)
header(s, "05 · RESUMABLE", "可續傳：續傳靠 server 記錄，不靠 client")
textbox(s, Inches(0.6), Inches(1.6), Inches(12.2), Inches(0.4),
        [("實測（smoke，90s 1080p，66MB，8 個 part）", 14, INK, True)])
px = Inches(0.6); pw = Inches(0.9); pg = Inches(0.1); py = Inches(2.1); ph = Inches(0.7)
for i in range(8):
    done = i < 4
    box(s, px + i * (pw + pg), py, pw, ph, f"part {i + 1}\n" + ("已驗證" if done else "待傳"),
        GREEN if done else CLIENT, WHITE, 11)
ax_ = px + 8 * (pw + pg) + Inches(0.05)
arrow(s, ax_, py + ph / 2, ax_ + Inches(0.5), py + ph / 2, color=AMBER)
box(s, ax_ + Inches(0.55), py, Inches(3.55), ph, "模擬中斷 → 重選同一個檔案\nGET /upload → 只傳 5–8", AMBER, WHITE, 11.5)
label(s, px, py + ph + Inches(0.05), Inches(8.0), "server 記得 4 個 part（33.6MB）· 錯的 ETag → rejected · part 沒傳完就 complete → 409", 11, MUTED)
column_cards(s, [
    ("server 記什麼（parts 表）", DB, [
        "video_id + part_number → etag, size, verified_at",
        "只記 ListParts 驗過的：client 回報的 ETag 不可信",
        "complete 只用 server 記錄的 (partNumber, ETag)，不收 client 當下給的清單",
    ]),
    ("client 記什麼", APP, [
        "檔案指紋（name + size + lastModified）→ video_id，存 localStorage",
        "頁面狀態全丟了也沒關係：重選檔案 → GET /upload 拿已完成的 part → 跳過",
        "暫停 / 繼續；4 路平行上傳",
    ]),
    ("清理與失敗", AMBER, [
        "presign 過期（403）→ 重新 presign 那個 part",
        "AWS：lifecycle 1 天後 abort 未完成的 multipart",
        "本機 MinIO 不支援該 lifecycle → 由它自己的 stale upload 清理（24h）",
    ]),
], y0=Inches(3.55), head_h=Inches(0.55), body_h=Inches(2.6), size=12.5, head_size=14, item_gap=9)

# ============ Slide 9: Trigger ============
s = prs.slides.add_slide(BLANK)
header(s, "06 · TRIGGER", "觸發：物件儲存事件，而不是 api 直接啟動")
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

# ============ Slide 10: DAG ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · DAG", "後處理 DAG：fan-out 分段轉碼 → fan-in 打包")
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
box(s, fnx, mid - Inches(0.65), fnw, Inches(1.3), "finalize\nREADY\n清 Redis 快取\n刪 work/", RED, WHITE, 11)
label(s, cell_x, ry0 - Inches(0.36), Inches(4.3), "fan-out：每段 × 每畫質一個 activity（平行）", 11, ANALYTICS, PP_ALIGN.CENTER)
label(s, pkx - Inches(0.6), ry0 - Inches(0.36), Inches(2.8), "fan-in：該畫質全部段落完成", 11, GREEN, PP_ALIGN.CENTER)
box(s, Inches(0.6), Inches(6.05), Inches(12.15), Inches(1.0),
    "90s 1080p = 23 段 × 5 畫質 = 115 個 transcode + 5 個 package + audio 2 + probe / thumbnail / manifest / finalize = 126 個節點\n"
    "workflow 只有編排（asyncio.gather 就是 fan-out / fan-in）；所有 I/O 都在 activity → deterministic、可重播", INK, WHITE, 12.5)

# ============ Slide 11: Why per-segment ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · 分段", "為什麼分段轉碼、為什麼音訊另外轉")
rows = [
    ("", "單一 ffmpeg 一次輸出全部畫質", "每段 × 每畫質一個任務（本設計）"),
    ("1 小時的影片", "一個跑幾十分鐘、無法分散的任務", "每個任務只有 4 秒的影片，幾秒就做完"),
    ("worker 掛掉", "整支重來", "只重做那一段"),
    ("加機器", "不會變快", "處理時間大致隨 worker 數下降"),
    ("代價", "—", "每段編碼參數 / 幀率必須一致、開頭要是 keyframe；音訊要另外處理"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(2.3), [2.0, 4.6, 5.55], size=12, head_size=12.5,
      cell_fill=lambda r, c, t: GREEN_BG if c == 2 and r < 4 else None)
column_cards(s, [
    ("讓分段接起來仍是連續的影片", ANALYTICS, [
        "ffmpeg -ss start -i <presigned url> -t 4：只讀這 4 秒（HTTP Range）",
        "開頭強制 IDR、GOP 2s、sc_threshold 0、open-gop=0",
        "固定幀率（> 30fps 減半）、固定 x264 參數",
        "package：concat stream copy（不重編）→ 4s fMP4",
    ]),
    ("音訊整條編一次", DB, [
        "AAC 每段各自編碼：每段開頭有 priming samples → 接縫有雜音",
        "→ 整條編一次 AAC 128k，打包成 HLS 獨立音軌",
        "master 用 EXT-X-MEDIA TYPE=AUDIO；每種畫質共用同一條",
        "沒有音軌的影片不走音訊分支",
    ]),
], y0=Inches(4.15), cw=Inches(5.95), gap=Inches(0.25), head_h=Inches(0.5), body_h=Inches(2.3),
    size=12, head_size=14, item_gap=6)

# ============ Slide 12: Temporal ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · TEMPORAL", "為什麼用 Temporal：worker 被 kill 也照樣完成")
strip_rows(s, [
    ("durable", "workflow 進度存在 Temporal（Postgres）；api / worker 全部重開也從中斷處繼續", AMBER),
    ("重試與重排", "RetryPolicy 最多 6 次、指數退避（1s → 20s）；ffmpeg 每 2s heartbeat，worker 被 kill → 20s heartbeat 逾時 → 重排到另一台", APP),
    ("冪等的啟動", "workflow id = video_id，重複的「上傳完成」事件被 REJECT_DUPLICATE 擋下", DB),
    ("錯誤分類", "沒有視訊軌、長度未知 → non_retryable → 直接標 FAILED（不白白重試 6 次）", RED),
    ("task queue = PDF 的「內部 queue」", "吸收上傳高峰；approximate_backlog_count 當 worker auto-scaling 指標", CDN),
], y0=Inches(1.55), rh=Inches(0.74), gap=Inches(0.1), title_size=13.5, body_size=11.5)
rows = [
    ("影片（本機 Docker，2 worker × 4 併發）", "DAG 節點", "事件 → READY"),
    ("30s 1080p", "51", "9.6 s"),
    ("90s 1080p", "126", "23.1 s"),
    ("90s 1080p · 處理中 kill worker-1（4 個 activity 跑到一半）", "126（4 個重試）", "25.7 s"),
]
table(s, rows, Inches(0.6), Inches(5.85), Inches(12.15), Inches(1.3), [7.15, 2.4, 2.6], size=11, head_size=11.5,
      cell_fill=lambda r, c, t: (AMBER_BG if r == 3 else None))

# ============ Slide 13: HLS manifests ============
s = prs.slides.add_slide(BLANK)
header(s, "07 · HLS", "HLS manifest 長什麼樣（實際產出，90s 1080p）")
label(s, Inches(0.6), Inches(1.5), Inches(8), "master.m3u8（primary manifest；自己產生）", 12, INK)
codebox(s, Inches(0.6), Inches(1.82), Inches(12.15), Inches(2.45), """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="default",DEFAULT=YES,AUTOSELECT=YES,CHANNELS="2",URI="audio/index.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=479278,AVERAGE-BANDWIDTH=466696,RESOLUTION=428x240,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="aud"
240p/index.m3u8
#  … 360p / 480p / 720p …
#EXT-X-STREAM-INF:BANDWIDTH=5144868,AVERAGE-BANDWIDTH=5088273,RESOLUTION=1920x1080,CODECS="avc1.4d4028,mp4a.40.2",AUDIO="aud"
1080p/index.m3u8""", size=10)
label(s, Inches(0.6), Inches(4.42), Inches(6), "720p/index.m3u8（media manifest；ffmpeg -f hls）", 12, INK)
codebox(s, Inches(0.6), Inches(4.74), Inches(5.6), Inches(2.45), """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.000000,
seg_00000.m4s
#EXTINF:4.000000,
seg_00001.m4s
#  … 共 23 段""", size=10.5)
card(s, Inches(6.45), Inches(4.42), Inches(6.3), Inches(2.77))
bullets(s, Inches(6.65), Inches(4.55), Inches(6.0), Inches(2.6), [
    "BANDWIDTH = 最大 segment 位元率 + 音訊（HLS 規範要 peak）；AVERAGE-BANDWIDTH = 平均 — 都用實際 segment 大小算，不是目標 bitrate",
    "CODECS 依 H.264 level 產生（avc1.4d401e = main@3.0）",
    "segment immutable → Cache-Control 1 年；master.m3u8 60s",
    "fMP4（CMAF）：要加 DASH 只要多寫一份 manifest",
], size=11.5, gap=6)

# ============ Slide 14: ABR ============
s = prs.slides.add_slide(BLANK)
header(s, "07 · ABR", "自適應位元率：播放器逐段挑畫質")
flow(s, [
    ("GET /v1/videos/{id}", "metadata\n+ manifest_url", APP),
    ("master.m3u8", "依頻寬估計\n選畫質", AMBER),
    ("index.m3u8", "那個畫質的\nsegment 清單", AMBER),
    ("init.mp4 → seg", "邊播邊抓\nbuffer ≈ 12s", CDN),
    ("更新估計", "每段抓完更新頻寬\n來不及 → 放棄改抓低畫質", GREEN),
], Inches(0.6), Inches(1.7), Inches(2.25), Inches(1.15), Inches(0.225), size=11)
textbox(s, Inches(0.6), Inches(3.15), Inches(12.2), Inches(0.4),
        [("實測（Playwright + Chrome）：1080p 播放中把頻寬改成 400 kbps", 15, INK, True)])
tl = [("1080p", "不限速", GREEN, 2.3), ("360p", "限速 400 kbps", AMBER, 2.3), ("240p", "buffer 保持正值", RED, 2.6),
      ("720p / 1080p", "解除限速", GREEN, 2.6)]
tx = Inches(0.6); ty = Inches(3.65)
for i, (q, d, col, w) in enumerate(tl):
    box(s, tx, ty, Inches(w), Inches(0.85), q + "\n" + d, col, WHITE, 13)
    tx += Inches(w)
    if i < len(tl) - 1:
        arrow(s, tx, ty + Inches(0.425), tx + Inches(0.15), ty + Inches(0.425))
        tx += Inches(0.15)
label(s, Inches(11.0), ty + Inches(0.25), Inches(1.8), "沒有卡住", 13, GREEN, PP_ALIGN.CENTER)
column_cards(s, [
    ("限速是真的（網路層）", CDN, [
        "demo「模擬頻寬」→ 播放器送 X-Throttle-Bps",
        "nginx：limit_rate $throttle_bps（0 = 不限）",
        "不是假裝：hls.js 量到的是真實下載速度",
    ]),
    ("統計資料面板", APP, [
        "目前 / 下一段畫質、頻寬估計、buffer、丟幀",
        "每個 segment 的畫質 / 大小 / 耗時 / CDN HIT/MISS",
        "畫面右上角燒了畫質名稱",
    ]),
], y0=Inches(4.8), cw=Inches(5.95), gap=Inches(0.25), head_h=Inches(0.5), body_h=Inches(1.55),
    size=12, head_size=14, item_gap=5)
label(s, Inches(0.6), Inches(7.0), Inches(12.2), "Safari 走原生 HLS：統計面板與限速模擬只在 hls.js 下有效 · Playwright 內建 Chromium 沒有 H.264 解碼器 → 用 channel=\"chrome\"", 10.5)

# ============ Slide 15: Scaling ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 3 · SCALE", "擴展：每一層怎麼撐 1 億次 / 日")
rows = [
    ("元件", "做法"),
    ("Video Service", "stateless（狀態都在 DynamoDB / S3 / Redis / Temporal）→ ALB / nginx 後面任意加機器；compose 是 2 台"),
    ("Video Metadata", "DynamoDB，video_id partition key；熱門影片 Redis cache-aside（READY TTL 60s、處理中 3s，狀態改變主動刪）"),
    ("觀看數（hot key）", "Redis INCR；api 每 5s GETDEL 原子取走累積量 → 一次 ADD 寫回 DynamoDB；寫失敗就把數字還回 Redis"),
    ("Video Processing", "Temporal task queue 吸收上傳高峰；approximate_backlog_count 當 auto-scaling 指標（AWS 可縮到 0、可 Spot）"),
    ("S3 / CDN", "segment immutable → 快取 1 年；master 60s；proxy_cache_lock：同一個 segment 很多人同時要只回源一次"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(3.4), [2.4, 9.75], size=12, head_size=12.5)
textbox(s, Inches(0.6), Inches(5.15), Inches(12.2), Inches(0.4), [("觀看數：每秒上萬次播放 → 每 5 秒一次 DB 寫入", 14, INK, True)])
flow(s, [
    ("POST /view", "每次播放", CLIENT),
    ("Redis INCR", "views:pending:{id}", CACHE),
    ("GETDEL（每 5s）", "多台 api 同時 flush\n只有一台拿得到值", AMBER),
    ("DynamoDB ADD", "views += n\n失敗 → INCRBY 還回去", DB),
], Inches(0.6), Inches(5.6), Inches(2.85), Inches(1.0), Inches(0.25), size=11.5)
label(s, Inches(0.6), Inches(6.75), Inches(12.2), "代價：DB 裡的數字最多落後幾秒（可用性 > 一致性）；Redis 掛掉 → metadata 直接讀 DB、觀看數改成每次直接寫 DB（降級）", 11.5)

# ============ Slide 16: Data model ============
s = prs.slides.add_slide(BLANK)
header(s, "08 · DATA MODEL", "資料模型：DynamoDB metadata + 物件儲存")
codebox(s, Inches(0.6), Inches(1.55), Inches(12.15), Inches(2.0), """videos  video_id (PK)   title, uploader, status, created_at · size, upload_id, part_size, total_parts
                        duration, width, height, fps, has_audio · renditions[{name,width,height,kbps,segments,bytes}]
                        manifest, thumb, processing_ms, views, error
        GSI by_created: feed (PK，常數) + created_at (SK)        -- 首頁最新影片
parts   video_id (PK) + part_number (SK)   etag, size, verified_at          -- 可續傳上傳的 chunk 狀態
tasks   video_id (PK) + task (SK)          status, worker, attempt, ms, error  -- DAG 節點（給 UI；編排狀態在 Temporal）""", size=10.5)
steps = [("UPLOADING", "", CLIENT), ("UPLOADED", "", GATEWAY), ("QUEUED", "", AMBER), ("PROCESSING", "", ANALYTICS), ("READY", "", GREEN)]
flow(s, steps, Inches(0.6), Inches(3.75), Inches(1.75), Inches(0.5), Inches(0.3), size=11.5)
box(s, Inches(10.95), Inches(3.75), Inches(1.8), Inches(0.5), "FAILED / ABORTED", RED, WHITE, 11)
label(s, Inches(0.6), Inches(4.3), Inches(12.2), "狀態轉換都用 DynamoDB 條件更新（status IN (...)）→ 重複事件 / 重試不會讓狀態倒退", 11)
codebox(s, Inches(0.6), Inches(4.75), Inches(7.6), Inches(2.4), """tube-raw/raw/{video_id}/source          # 原片（multipart）
tube-media/v/{video_id}/master.m3u8     # Cache-Control 60s
tube-media/v/{video_id}/{240p…1080p}/
    index.m3u8 · init.mp4 · seg_00000.m4s …   # immutable 1 年
tube-media/v/{video_id}/audio/… · thumb.jpg
tube-media/work/{video_id}/…            # 中間產物，finalize 刪""", size=10.5)
card(s, Inches(8.45), Inches(4.75), Inches(4.3), Inches(2.4))
bullets(s, Inches(8.6), Inches(4.88), Inches(4.05), Inches(2.2), [
    "~365M 列 / 年 → video_id 當 partition key 水平分割",
    "feed GSI 是單一 partition：demo 夠用，正式版分桶 feed#0..N",
    "work/ 另有 lifecycle 2 天過期兜底",
], size=11.5, gap=6)

# ============ Slide 17: Prototype vs Production ============
s = prs.slides.add_slide(BLANK)
header(s, "PROTOTYPE → PRODUCTION", "原型 vs Production（同一套 code path，env 切換）")
rows = [
    ("面向", "compose", "AWS"),
    ("物件儲存", "MinIO（Chainguard image，digest 固定）", "S3（raw 私有；media 只允許 CloudFront OAC 讀）"),
    ("CDN", "nginx proxy_cache", "CloudFront"),
    ("觸發", "MinIO webhook（queue_dir）", "S3 → EventBridge → SQS"),
    ("Metadata / cache", "DynamoDB Local / Redis", "DynamoDB on-demand / ElastiCache"),
    ("Temporal", "auto-setup + Postgres（容器）", "EC2 + RDS Postgres"),
    ("Worker", "2 個容器", "EC2 ASG，依 backlog 擴縮（min 0、Spot）"),
    ("debug（kill worker、畫質燒字）", "開", "ALLOW_DEBUG=0、DEBUG_OVERLAY=0"),
    ("Auth", "dev user", "AUTH_ENABLED → Cognito JWT"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(4.3), [3.0, 4.2, 4.95], size=12, head_size=12.5)
textbox(s, Inches(0.6), Inches(6.15), Inches(12.2), Inches(0.9), [
    ("其他 env：PART_SIZE_MB（8）· MAX_UPLOAD_GB（50）· SEGMENT_SECONDS（4）· GOP_SECONDS（2）· X264_PRESET（veryfast）· CACHE_TTL_S（60）· VIEW_FLUSH_S（5）· MAX_CONCURRENT_ACTIVITIES · PRESIGN_TTL_S（3600）", 12, MUTED, False)])

# ============ Slide 18: AWS ============
s = prs.slides.add_slide(BLANK)
header(s, "部署 · AWS", "AWS 架構（Terraform：infra/）")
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

# ============ Slide 19: Verified results ============
s = prs.slides.add_slide(BLANK)
header(s, "實測 · VERIFIED", "實測結果（本機 Docker）")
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

# ============ Slide 20: Load test ============
s = prs.slides.add_slide(BLANK)
header(s, "壓測 · K6", "k6 壓測（loadtest/）")
if LOADTEST["measured"]:
    rows = [("場景", "設定", "p50 / p95", "吞吐", "結果")] + list(LOADTEST["rows"])
    widths = [1.9, 3.75, 1.95, 1.6, 2.95]
else:
    rows = [("場景", "設定", "結果")] + [(r[0], r[1], r[4]) for r in LOADTEST["rows"]]
    widths = [2.2, 6.4, 3.55]
table(s, rows, Inches(0.6), Inches(1.5), Inches(12.15), Inches(2.6), widths, size=11.5, head_size=12,
      cell_fill=(None if LOADTEST["measured"] else (lambda r, c, t: AMBER_BG if c == 2 else None)))
label(s, Inches(0.6), Inches(4.22), Inches(12.2), "環境：" + LOADTEST["env"], 10.5)
if LOADTEST["notes"]:
    label(s, Inches(0.6), Inches(4.5), Inches(12.2), LOADTEST["notes"], 10.5)
column_cards(s, [
    ("怎麼量（watch.js）", APP, [
        "每個 VU = 一個 HLS 播放器：metadata → master → index → init → 依序抓 segment（影像 + 音軌）",
        "startup_ms ≈ 首幀時間；seg_ttfb 依 X-Cache-Status 分 HIT / MISS",
        "TARGET=origin 直打 MinIO（繞過 CDN）當對照組",
    ]),
    ("正確性檢查", DB, [
        "cdn_hit：只算 segment / init 的 HIT 比例",
        "hot：同一 VU 看到 views 變小 → views_regressions",
        "跑完等 flush 後，DynamoDB views 與成功的 POST /view 數比對",
    ]),
], y0=Inches(4.95), cw=Inches(5.95), gap=Inches(0.25), head_h=Inches(0.45), body_h=Inches(1.85),
    size=11, head_size=13, item_gap=4)

# ============ Slide 21: Limits ============
s = prs.slides.add_slide(BLANK)
header(s, "取捨 · LIMITS", "已知限制")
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

# ============ Slide 22: Summary ============
s = prs.slides.add_slide(BLANK)
header(s, "總結", "一頁講完")
strip_rows(s, [
    ("上傳：presigned 直傳 + S3 multipart", "影片 bytes 不經過 service；server 用 ListParts 驗 ETag、記錄每個 part → 斷線 / 換裝置從 server 記錄續傳", APP),
    ("觸發：物件儲存事件 → trigger", "MinIO webhook（queue_dir）/ S3 → EventBridge → SQS；at-least-once，靠 workflow id = video_id 冪等", ANALYTICS),
    ("處理：Temporal DAG，每段 × 每畫質平行", "probe → N×R transcode → package → manifest → finalize；kill worker 照樣 READY（25.7s vs 23.1s）", AMBER),
    ("播放：HLS ABR + CDN", "5 種畫質 × 4s fMP4 segment + 獨立音軌；400 kbps 下 1080p → 240p 不卡；segment 快取 1 年", CDN),
    ("擴展：stateless + DynamoDB + Redis", "metadata cache-aside、觀看數 INCR + GETDEL 每 5s 寫回；worker 依 backlog 擴縮", DB),
], y0=Inches(1.6), rh=Inches(0.92), gap=Inches(0.13), title_size=14.5, body_size=12)

prs.save("YouTube.pptx")
print("saved YouTube.pptx ·", len(prs.slides._sldIdLst), "slides")
