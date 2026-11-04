"""產生 Google Docs 系統設計簡報（.pptx）。

從 DESIGN.md / README.md 的決策地圖、API、OT（transform / 序列器 / client 狀態機）、三個深入探討、
handoff / fencing、資料模型、實測結果與部署整理成投影片。視覺風格沿用 Messenger/build_ppt.py。
執行：../Messenger/.venv/bin/python build_ppt.py（或 pip install python-pptx && python build_ppt.py）

壓測數字只放在下方 LOADTEST 一個地方：loadtest/README.md 有實測數字後，把 measured 改 True、填 rows 即可。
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
# 有實測後：measured=True，rows 每列 = (場景, 設定, ack p50 / p95, 吞吐, 收斂結果)
# ====================================================================================
LOADTEST = {
    "measured": True,
    "env": "本機 docker compose（2 doc server + gateway + Cassandra + Redpanda）· k6 v0.54",
    "rows": [
        # (場景, 設定, ack p50 / p95, 吞吐 ops/s, 收斂)
        ("hot 10", "10 人同一份文件 · 每人 5 次/s", "21 / 49 ms", "48", "10/10"),
        ("hot 30", "30 人同一份文件 · 60s", "334 / 378 ms", "89（上限）", "30/30"),
        ("hot 50", "50 人同一份文件 · 60s", "627 / 692 ms", "79", "50/50"),
        ("many", "200 人 / 50 份文件 · 每人 2 次/s", "7 / 14 ms", "380", "200/200"),
        ("failover hard", "30 人 · t+20s kill owner", "— / 387 ms", "重連 p95 5.2s", "30/30"),
        ("failover graceful", "30 人 · t+20s stop owner", "— / 394 ms", "重連 p95 216ms", "30/30"),
    ],
    "notes": "單一文件 ~80–90 ops/s 封頂：每個 op 在 doc lock 內等一次 LWT（p50 11.9ms）＝排隊，不是 CPU。"
             "抓到並已修正：gateway 幽靈連線、graceful 關機沒送 moved。",
}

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
box(s, Inches(0.9), Inches(2.0), Inches(1.5), Inches(1.5), "OT", ACCENT, WHITE, 36)
textbox(s, Inches(0.9), Inches(3.7), Inches(11.8), Inches(2.5), [
    ("Google Docs", 44, WHITE, True, 6),
    ("System Design demo — 多人同時編輯、最終逐字一致、即時游標、唯讀 viewer mode", 20, RGBColor(0xCB, 0xD5, 0xE1), False, 10),
    ("自己實作 OT · 2 doc server + gateway + viewer + GC · etcd + Cassandra + Redpanda · kill -9 不掉字 · 附 Terraform", 14, MUTED, False),
])

# ============ Slide 2: Requirements ============
s = prs.slides.add_slide(BLANK)
header(s, "01 · REQUIREMENTS", "需求與規模")
column_cards(s, [
    ("功能性 (FR)", APP, [
        "建立文件",
        "多人同時編輯同一份文件",
        "修改即時同步給其他編輯者",
        "即時看到協作者游標",
        "加碼：唯讀 viewer mode",
    ]),
    ("非功能性 (NFR)", DB, [
        "eventual consistency：所有人最終內容一致",
        "單一文件 ≤ 100 位同時編輯者",
        "低延遲：本地 echo，打字不等 server",
        "數十億份文件、數百萬同時在線",
    ]),
    ("在原型裡怎麼落地", ANALYTICS, [
        "smoke / k6 / Playwright 都以「最終逐字相同」驗收",
        "MAX_EDITORS=100，超過 close 4429",
        "op 只是一個 inflight 的 RTT；其餘按鍵 compose 進 buffer",
        "doc server 靠 ring 水平擴展；不在記憶體的文件只占儲存",
    ]),
], body_h=Inches(3.9), size=13, item_gap=10)
textbox(s, Inches(0.6), Inches(6.85), Inches(12.2), Inches(0.4), [
    ("Out of scope：權限模型（誰能編輯 / 只能看）、富文本樣式、版本歷史 UI。", 12, MUTED, False)])

# ============ Slide 3: Decision map ============
s = prs.slides.add_slide(BLANK)
header(s, "決策地圖", "三大關鍵架構決策（環環相扣）")
cards = [
    ("① 併發編輯如何收斂", APP, "OT（自己實作）\n+ 每份文件一個中央序列器", [
        "owner 指派連續 server_seq",
        "對 base_seq 之後的 op 做 transform",
        "client 也跑 OT 狀態機（inflight + buffer）",
        "替代：CRDT（可離線多主，但 tombstone / GC 重）",
    ]),
    ("② 同一份文件到同一台", DB, "consistent hashing ring\n+ etcd registry + handoff", [
        "owner = ring(doc_id, healthy_nodes)",
        "gateway 與 doc server 各自在本地算",
        "ring 變動 → snapshot + 4302 moved",
        "連鎖：owner 是「算出來的」→ 需要儲存層 fencing",
    ]),
    ("③ 儲存成本與載入速度", CACHE, "Cassandra op log\n+ snapshot + 離線 GC", [
        "(doc_id) / seq，INSERT IF NOT EXISTS",
        "每 50 個 op 與 handoff 時寫 snapshot",
        "新 client 只拿 snapshot@S + ops(S+1…head)",
        "GC worker 刪舊 op、snapshot 只留 2 份",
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
    ("配套：Cassandra LWT IF NOT EXISTS 當 fencing（兩台短暫都以為自己是 owner 也不分岔）· viewer mode 走 Kafka（Redpanda）→ viewer → SSE。", 13, MUTED, False)])

# ============ Slide 4: API ============
s = prs.slides.add_slide(BLANK)
header(s, "02 · API", "API：HTTP（CRUD）+ WebSocket（編輯）")
rows = [
    ("HTTP（gateway）", "說明"),
    ("POST /v1/docs {title, user_id}", "建立文件 → {doc_id, owner, doc_nodes}"),
    ("GET /v1/docs?user_id= | ?recent=1", "某人建立的 / 最近的文件"),
    ("GET /v1/docs/{id}[/content|/storage]", "metadata + owner；最新 {seq, text}；ops 列數 / snapshots"),
    ("GET /view/{id}/events?resume_seq=", "viewer mode SSE（viewer node）"),
    ("/api/cluster · /api/debug/kill · /gc", "demo：ring、節點狀態、kill、立刻跑 GC"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(6.5), Inches(2.9), [3.4, 3.1], size=10.5, head_size=12)
rows = [
    ("WS client → server", "欄位 / 說明"),
    ("join", "last_seq（-1 = 新連線，否則重連）"),
    ("op", "client_seq, base_seq, op；同時只 1 個在途"),
    ("cursor", "pos, seq；每 100ms 最多一次"),
    ("ping", "t（量 RTT）"),
]
table(s, rows, Inches(7.35), Inches(1.6), Inches(5.4), Inches(2.9), [1.9, 3.5], size=11, head_size=12)
textbox(s, Inches(0.6), Inches(4.7), Inches(12.2), Inches(0.4),
        [("WebSocket /ws?doc_id=&user_id=&name=&client_id=　·　server → client", 14, INK, True)])
rows = [
    ("init", "resume", "ack", "op", "cursor / presence", "moved", "error"),
    ("{seq, text, snapshot_seq,\nreplayed_on_load, owner,\nusers, cursors, reset}",
     "重連且 last_seq 仍在\n記憶體歷史 → 只補 ops",
     "{client_seq, seq,\ntransformed}\n已定序 + 已持久化",
     "別人的 op\n{seq, op, client_id,\nclient_seq, user_id, ts}",
     "已換算到 head 座標\n上線 / 離線",
     "換 owner\n→ close 4302",
     "BASE_TOO_OLD · BAD_OP\nDOC_TOO_LARGE\nTOO_MANY_EDITORS"),
]
table(s, rows, Inches(0.6), Inches(5.1), Inches(12.15), Inches(1.5), [2.05, 1.85, 1.6, 1.95, 1.65, 1.3, 1.75],
      size=9.5, head_size=11.5, first_col_accent=False)
label(s, Inches(0.6), Inches(6.85), Inches(12.2),
      "close code：4302 moved（立刻重連）· 1013 暫無 doc server（退避）· 4410 base 太舊（重 join）· 4409 同 client_id 在別處 · 4404 文件不存在", 11)

# ============ Slide 5: op format ============
s = prs.slides.add_slide(BLANK)
header(s, "02 · OP 格式", "insert / delete 合併成一個 op（ot.js 風格）")
codebox(s, Inches(0.6), Inches(1.65), Inches(6.3), Inches(3.3), """# 從頭到尾描述整份文件的變化
#   正整數 = retain、字串 = insert、負整數 = delete
#   長度以 Unicode code point 計

"This is a doc"            # 13 個 code point

[13, "ument"]              # 結尾插入 ument
  → "This is a document"

[2, -1, 10]                # 刪掉第 3 個字
  → "Ths is a doc"
""", size=13)
card(s, Inches(7.2), Inches(1.65), Inches(5.55), Inches(3.3))
bullets(s, Inches(7.4), Inches(1.8), Inches(5.2), Inches(3.1), [
    "PDF 的 insert(pos, text) / delete(pos, len) → 一個 op 可同時含多段插入與刪除",
    "client 的 buffer 把連續按鍵 compose 成一個 op（insert H + insert i → insert Hi）",
    "retain + delete 總長 = 文件長度：apply 時驗得出 base 對不對（BAD_OP）",
    "base_seq = 這個 op 是基於哪個版本寫的 → server 知道要跟哪些 op transform",
], size=13, gap=9)
textbox(s, Inches(0.6), Inches(5.2), Inches(12.2), Inches(0.4), [("UTF-16 vs code point", 15, INK, True)])
steps = [
    ("textarea", "selectionStart\n= UTF-16 index", CLIENT),
    ("u16ToCp", "換算成 code point", APP),
    ("OT", "transform / compose\n全部用 code point", DB),
    ("cpToU16", "套回 textarea", APP),
]
flow(s, steps, Inches(0.6), Inches(5.65), Inches(2.3), Inches(1.0), Inches(0.3), size=11.5)
textbox(s, Inches(11.0), Inches(5.6), Inches(1.8), Inches(1.2), [
    ("🙂 UTF-16 = 2\ncode point = 1", 11.5, MUTED, False, 3),
    ("隨機測試刻意混 emoji 與中文", 10, MUTED, False)])

# ============ Slide 6: High-level architecture ============
s = prs.slides.add_slide(BLANK)
header(s, "03 · HIGH-LEVEL ARCHITECTURE", "整體架構")
y1 = Inches(1.95); y2 = Inches(3.35); bh = Inches(0.9)
box(s, Inches(0.4), y1, Inches(1.35), bh, "editor\n(alice)", CLIENT, WHITE, 12)
box(s, Inches(0.4), y2, Inches(1.35), bh, "editor\n(bob)", CLIENT, WHITE, 12)
nx = Inches(2.2); nw = Inches(1.4)
box(s, nx, y1, nw, y2 + bh - y1, "nginx / ALB\nWS Upgrade\n/viewer/ →\nviewer", GATEWAY, WHITE, 12)
arrow(s, Inches(1.75), y1 + bh / 2, nx, y1 + bh / 2)
arrow(s, Inches(1.75), y2 + bh / 2, nx, y2 + bh / 2)
label(s, Inches(1.72), y1 + bh / 2 - Inches(0.32), Inches(0.5), "WS", 10)
gx = Inches(4.05); gw = Inches(1.9)
box(s, gx, y1, gw, y2 + bh - y1, "gateway\nstateless\nowner = ring(doc_id)\n代理 WebSocket\n轉發 close code", APP, WHITE, 12)
arrow(s, nx + nw, y1 + bh / 2, gx, y1 + bh / 2)
arrow(s, nx + nw, y2 + bh / 2, gx, y2 + bh / 2)
dx = Inches(6.75); dw = Inches(2.0)
box(s, dx, y1, dw, bh, "doc-1\n文件 A、C…（序列器）", ANALYTICS, WHITE, 12)
box(s, dx, y2, dw, bh, "doc-2\n文件 B、D…（序列器）", ANALYTICS, WHITE, 12)
arrow(s, gx + gw, y1 + bh / 2, dx, y1 + bh / 2)
arrow(s, gx + gw, y2 + bh / 2, dx, y2 + bh / 2)
label(s, gx + gw, y1 + bh / 2 - Inches(0.32), dx - gx - gw, "內部 WS", 10, MUTED, PP_ALIGN.CENTER)
cx = Inches(9.65); cw_ = Inches(1.6)
box(s, cx, y1, cw_, bh, "Cassandra\nops · snapshots\ndocs", DB, WHITE, 11.5)
kx = Inches(9.65)
box(s, kx, y2, cw_, bh, "Redpanda\ntopic doc-ops\nkey = doc_id", CACHE, WHITE, 11.5)
for yy in (y1, y2):
    arrow(s, dx + dw, yy + bh / 2, cx, y1 + bh / 2, color=DB, width=1.3)
    arrow(s, dx + dw, yy + bh / 2, kx, y2 + bh / 2, color=CACHE, width=1.3)
vx = Inches(11.65); vw = Inches(1.35)
box(s, vx, y2, vw, bh, "viewer-1\n依序套用", CDN, WHITE, 11.5)
arrow(s, kx + cw_, y2 + bh / 2, vx, y2 + bh / 2, color=CACHE)
box(s, vx, y1, vw, bh, "viewer\nclient（唯讀）", CLIENT, WHITE, 11.5)
arrow(s, vx + vw / 2, y2, vx + vw / 2, y1 + bh, color=CDN)
label(s, vx + vw / 2 + Inches(0.05), y1 + bh + Inches(0.08), Inches(0.6), "SSE", 10, CDN)
# etcd + gc 下方
ey = Inches(4.75); eh = Inches(0.75)
ex = Inches(4.05); ew = Inches(4.7)
box(s, ex, ey, ew, eh, "etcd  /gdocs/nodes/{role}/{node_id}\nlease TTL 5s + keepalive · range + watch", CDN, WHITE, 11.5)
arrow(s, gx + gw / 2, ey, gx + gw / 2, y2 + bh, color=CDN)
arrow(s, dx + dw / 2, ey, dx + dw / 2, y2 + bh, color=CDN)
label(s, gx + gw / 2 + Inches(0.05), y2 + bh + Inches(0.05), Inches(1.0), "watch", 10, CDN)
label(s, dx + dw / 2 + Inches(0.05), y2 + bh + Inches(0.05), Inches(1.4), "lease + watch", 10, CDN)
box(s, Inches(9.65), ey, Inches(3.35), eh, "gc-worker（每 30s）\n刪舊 op / 舊 snapshot", DB, WHITE, 11.5)
bullets(s, Inches(0.5), Inches(5.8), Inches(12.4), Inches(1.5), [
    "編輯流：client → gateway（本地算 owner）→ owner 定序 + transform → 先寫 Cassandra（LWT）→ ack / 廣播 → publish Kafka",
    "gateway 與 doc server 都 watch etcd、用同一個 ring 各自算 owner（PDF：registry 推 ring_config，雙方本地算）",
    "dev 模式 ROLE=all：gateway + doc + viewer + GC 同一個 process、SQLite、單節點 ring、行程內 bus",
], size=12, gap=4)

# ============ Slide 7: OT transform + PDF example ============
s = prs.slides.add_slide(BLANK)
header(s, "04 · OT · TRANSFORM", "transform 與 PDF 範例：\"This is a doc\"")
codebox(s, Inches(0.6), Inches(1.6), Inches(12.15), Inches(0.95), """transform(a, b) → (a', b')   滿足 TP1：apply(apply(S, a), b') == apply(apply(S, b), a')
# 同一位置同時插入時 a 先；server 永遠把「已定序」的 op 當 a → 先到 server 的人優先""", size=13)
# 菱形圖：S → A / B → 收斂
sx = Inches(0.6); sy = Inches(3.85); bw_ = Inches(1.9); bh_ = Inches(0.75)
box(s, sx, sy, bw_, bh_, "S\n\"This is a doc\"", CLIENT, WHITE, 11.5)
ax = Inches(3.3); ay = Inches(2.85); by_ = Inches(4.85)
box(s, ax, ay, Inches(2.1), bh_, "A：[13, \"ument\"]\n\"This is a document\"", APP, WHITE, 11)
box(s, ax, by_, Inches(2.1), bh_, "B：[13, \"!\"]\n\"This is a doc!\"", ANALYTICS, WHITE, 11)
arrow(s, sx + bw_, sy + bh_ / 2, ax, ay + bh_ / 2)
arrow(s, sx + bw_, sy + bh_ / 2, ax, by_ + bh_ / 2)
rx = Inches(6.35)
box(s, rx, sy, Inches(2.2), bh_, "\"This is a document!\"\n三方一致", GREEN, WHITE, 11.5)
arrow(s, ax + Inches(2.1), ay + bh_ / 2, rx, sy + bh_ / 2, color=ANALYTICS)
arrow(s, ax + Inches(2.1), by_ + bh_ / 2, rx, sy + bh_ / 2, color=APP)
label(s, Inches(5.5), ay - Inches(0.05), Inches(2.9), "再套 B' = [18, \"!\"]", 11, ANALYTICS)
label(s, Inches(5.5), by_ + bh_ - Inches(0.25), Inches(2.9), "再套 A' = [13, \"ument\", 1]", 11, APP)
card(s, Inches(8.85), Inches(2.8), Inches(3.9), Inches(2.85))
textbox(s, Inches(9.05), Inches(2.9), Inches(3.55), Inches(2.7), [
    ("A 先到 server", 14, APP, True, 3),
    ("A 得 seq 1；B 的 op 對 A transform → [18,\"!\"]（= PDF 的 INSERT(18,\"!\")）→ \"This is a document!\"", 11.5, INK, False, 10),
    ("B 先到 server", 14, ANALYTICS, True, 3),
    ("B 優先 → \"This is a doc!ument\"，三方仍一致", 11.5, INK, False, 6),
    ("OT 保證的是收斂，不是猜中意圖", 11.5, RED, True),
])
textbox(s, Inches(0.6), Inches(5.95), Inches(12.2), Inches(1.3), [
    ("驗證（tests/test_ot.py）", 13, INK, True, 3),
    ("PDF 範例 · TP1 × 5000 組隨機 op · compose · from_diff · Python 伺服器 + 多 client 收斂模擬 300 seed · Python 與 JS 交叉比對 1,500 組（transform / compose / transformIndex / apply 逐位元相同）· JS OTClient 收斂模擬 200 次", 11.5, MUTED, False)])

# ============ Slide 8: Server sequencer ============
s = prs.slides.add_slide(BLANK)
header(s, "04 · OT · SEQUENCER", "Server 序列器（docserver.py _handle_op）")
steps = [
    ("① 去重", "(client_id, client_seq)\n已套用 → 回同一個 ack", CLIENT),
    ("② 檢查 base", "不在 HISTORY_KEEP=500\n→ BASE_TOO_OLD", AMBER),
    ("③ transform", "對 seq > base_seq 的\n每個 h 做\ntransform(h, op)", APP),
    ("④ 先持久化", "seq = head + 1\nCassandra INSERT\nIF NOT EXISTS", DB),
    ("⑤ ack / 廣播", "ack 作者 · op 給其他人\nKafka · 每 50 op snapshot", GREEN),
]
flow(s, steps, Inches(0.6), Inches(1.8), Inches(2.25), Inches(1.45), Inches(0.225), size=11.5)
card(s, Inches(0.6), Inches(3.55), Inches(5.95), Inches(2.4))
textbox(s, Inches(0.8), Inches(3.65), Inches(5.6), Inches(2.25), [
    ("為什麼「先寫 Cassandra 才 ack」", 14, INK, True, 5),
    ("ack 過的 op 不會因為 owner 掛掉而消失：新 owner 從 snapshot + ops 重建時一定看得到它。", 12, MUTED, False, 6),
    ("寫入失敗 / SeqConflict → 不 ack、不廣播；op 還在 client 的 inflight，重連後以同一個 client_seq 重送。", 12, MUTED, False),
])
card(s, Inches(6.8), Inches(3.55), Inches(5.95), Inches(2.4))
textbox(s, Inches(7.0), Inches(3.65), Inches(5.6), Inches(2.25), [
    ("transform 次數 = 併發度 × RTT", 14, INK, True, 5),
    ("每個 op 要 transform 過 base_seq 之後的所有 op。ack.transformed 回報 server 做了幾次 → demo 頁上看得到。", 12, MUTED, False, 6),
    ("這是單一序列器的本質上限（PDF：「對併發使用者數有上限」）→ MAX_EDITORS=100 與 k6 hot 場景量的就是它。", 12, MUTED, False),
])
box(s, Inches(0.6), Inches(6.2), Inches(12.15), Inches(0.85),
    "同一份文件只有一個 owner、一把 lock → server_seq 是單一連續總序\n每個 session 的送出佇列依定序順序寫 → 每條連線收到的 seq 一定是 client.seq + 1（k6 檢查 seq_anomalies）", DB, WHITE, 12.5)

# ============ Slide 9: Client state machine ============
s = prs.slides.add_slide(BLANK)
header(s, "04 · OT · CLIENT", "Client 狀態機（ot.js OTClient）")
sy = Inches(1.75); sh_ = Inches(1.05); sw_ = Inches(3.2)
xs = [Inches(0.6), Inches(4.95), Inches(9.3)]
names = [("synced", "沒有未確認的本地編輯", GREEN), ("awaiting-ack", "一個 inflight 在途", AMBER),
         ("awaiting+buffer", "後續按鍵 compose 成 buffer", RED)]
for (n, d, c), x in zip(names, xs):
    box(s, x, sy, sw_, sh_, n + "\n" + d, c, WHITE, 14)
arrow(s, xs[0] + sw_, sy + Inches(0.35), xs[1], sy + Inches(0.35))
label(s, xs[0] + sw_, sy + Inches(0.02), xs[1] - xs[0] - sw_, "編輯 → 送出", 10, MUTED, PP_ALIGN.CENTER)
arrow(s, xs[1] + sw_, sy + Inches(0.35), xs[2], sy + Inches(0.35))
label(s, xs[1] + sw_, sy + Inches(0.02), xs[2] - xs[1] - sw_, "再編輯 → 併入", 10, MUTED, PP_ALIGN.CENTER)
arrow(s, xs[1], sy + Inches(0.75), xs[0] + sw_, sy + Inches(0.75), color=GREEN)
label(s, xs[0] + sw_, sy + Inches(0.78), xs[1] - xs[0] - sw_, "ack", 10.5, GREEN, PP_ALIGN.CENTER)
arrow(s, xs[2], sy + Inches(0.75), xs[1] + sw_, sy + Inches(0.75), color=GREEN)
label(s, xs[1] + sw_, sy + Inches(0.78), xs[2] - xs[1] - sw_, "ack", 10, GREEN, PP_ALIGN.CENTER)
rows = [
    ("事件", "client 做什麼"),
    ("本地打字", "立刻套用到 textarea（零延遲），然後送出（synced）或 compose 進 buffer"),
    ("收到別人的 op s", "(s', inflight') = transform(s, inflight)；(s'', buffer') = transform(s', buffer)；套用 s''"),
    ("收到 ack", "buffer 變成新的 inflight 送出；沒有 buffer → synced"),
    ("重連", "join{last_seq} → resume 補 op（看到自己的 op = 其實已送達 → 當 ack）→ 同一個 client_seq 重送 inflight"),
]
table(s, rows, Inches(0.6), Inches(3.1), Inches(12.15), Inches(2.4), [2.4, 9.75], size=12, head_size=12.5)
box(s, Inches(0.6), Inches(5.75), Inches(12.15), Inches(1.3),
    "為什麼 client 也要做 OT（PDF HLD 3 情境二）\nserver 看到 Ea → Eb，但 B 本地是 Eb → Ea：B 收到 Ea 時，Ea 是基於「沒有 Eb」的版本寫的，\n必須對自己未確認的 inflight / buffer 再 transform 一次才能套用。只允許一個 inflight → server 只需記 base_seq。", APP, WHITE, 12.5)

# ============ Slide 10: Cursors / presence ============
s = prs.slides.add_slide(BLANK)
header(s, "04 · CURSORS", "游標與 presence（PDF HLD 4）")
column_cards(s, [
    ("只放記憶體", APP, [
        "不持久化；離線時直接移除",
        "client 每 100ms 最多回報一次，server 也節流（CURSOR_THROTTLE_MS）",
        "presence：上線 / 離線事件",
        "demo 頁：textarea 上疊 mirror div 畫彩色 caret + 名字",
    ]),
    ("跟著文件移動", DB, [
        "server 每定序一個 op 就 transformIndex 所有游標",
        "client 收到別人的 op 也一樣換算",
        "cursor {pos, seq}：pos 是 seq 版本的座標，server 換算到 head 再廣播",
    ]),
    ("開發時抓到的 2 個 bug", RED, [
        "作者自己的游標要跟著自己插入的字往後：transformIndex(pos, op, own=true)",
        "別人的游標遇到「剛好插在游標上」不動",
        "client 只在 synced 時回報游標：有未確認編輯時本地座標 ≠ seq 版本座標",
    ]),
], body_h=Inches(3.7), size=12.5, item_gap=10)
box(s, Inches(0.6), Inches(6.2), Inches(12.15), Inches(0.8),
    "Playwright：兩人打字中按 kill -9 → 104 個字一個都沒少、新 owner doc-1、游標位置正確", GREEN, WHITE, 14)

# ============ Slide 11: Deep dive 1 — ring + etcd + gateway ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · SCALE", "數百萬連線：consistent hashing + etcd + gateway 代理")
strip_rows(s, [
    ("① Registry（etcd）", "每台節點在 /gdocs/nodes/{role}/{node_id} 註冊（帶 lease TTL 5s）；gateway 與 doc server 都 range + watch 這個 prefix，拿到 healthy nodes 後各自本地算 owner(doc_id)", CDN),
    ("② Ring（md5，每台 100 虛擬節點）", "量測：2 台約 50/50、加一台只搬約 1/3 文件、拿掉一台只搬它自己的；沒有 claim — owner 是「算出來的」", DB),
    ("③ 導向：gateway 代理 WebSocket", "client → gateway → owner（雙向轉發）：對外單一入口、doc server 不必暴露、換 owner 時原封轉發 close code。PDF 原文是回傳 owner 位址讓 client 直連（省 gateway 連線成本，但每台 doc server 要可公開連線）", APP),
    ("④ 載入", "owner 第一次收到這份文件的連線 → 從 Cassandra 讀 snapshot@S + ops(S+1…head)；init 的 replayed_on_load 顯示重放了幾個 op", ANALYTICS),
], y0=Inches(1.65), rh=Inches(0.95), gap=Inches(0.12), title_size=14, body_size=11.5)
box(s, Inches(0.6), Inches(6.2), Inches(12.15), Inches(0.85),
    "vs Messenger demo：固定 shard + etcd CAS 搶 shard（明確 claim）。這裡照 PDF 用 consistent hashing，\n各節點看到新 ring 的時間點不同 → 必須靠儲存層 fencing 收尾（下兩頁）", AMBER, WHITE, 12.5)

# ============ Slide 12: Handoff & failover ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · HANDOFF", "Handoff 與 failover：graceful vs hard")
rows = [
    ("情境", "發生什麼"),
    ("graceful\n(SIGTERM / compose stop)", "revoke lease → 0.3s 後對每份文件寫 snapshot → moved + close 4302 → client 立刻重連 → gateway 已看到新 ring → 新 owner 從 snapshot 載入（幾乎不用重放）"),
    ("hard\n(kill -9)", "連線斷 → client 退避重連；lease 過期前 gateway 仍導到死掉那台 → 1013 → 5s 後 ring 變 → 新 owner 從 snapshot + ops 重建；inflight 用同一個 client_seq 重送，server 去重"),
    ("節點加入\n(compose start)", "ring 變動，屬於新節點的文件由舊 owner 主動 handoff（snapshot + 4302）。log：doc_handoff … reason=ring_changed seq=109 → doc-1"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(8.3), Inches(4.0), [2.3, 6.0], size=11.5, head_size=12.5)
box(s, Inches(9.2), Inches(1.6), Inches(3.55), Inches(0.6), "graceful", GREEN, WHITE, 15)
box(s, Inches(9.2), Inches(2.25), Inches(3.55), Inches(0.75), "2.7 s", GREEN_BG, GREEN, 26)
label(s, Inches(9.2), Inches(3.05), Inches(3.55), "= 沒 kill 時一樣；snapshot@95", 11.5, MUTED, PP_ALIGN.CENTER)
box(s, Inches(9.2), Inches(3.65), Inches(3.55), Inches(0.6), "hard（kill -9）", RED, WHITE, 15)
box(s, Inches(9.2), Inches(4.3), Inches(3.55), Inches(0.75), "12.0 s", RED_BG, RED, 26)
label(s, Inches(9.2), Inches(5.1), Inches(3.55), "含 lease TTL 5s + 退避", 11.5, MUTED, PP_ALIGN.CENTER)
bullets(s, Inches(0.6), Inches(5.9), Inches(12.2), Inches(1.3), [
    "數字 = smoke_ws.py --kill-owner：3 個 client、240 個隨機併發編輯，中途 kill；跑完時三方 + owner 逐字相同",
    "AWS 部署 doc ASG 逐台 docker stop -t 20，讓 graceful handoff 跑完；hard 窗口可降 TTL 縮短，但 GC 停頓被誤判的機率上升",
], size=12.5, gap=5)

# ============ Slide 13: Fencing ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 1 · FENCING", "兩台同時以為自己是 owner：Cassandra LWT")
codebox(s, Inches(0.6), Inches(1.6), Inches(12.15), Inches(0.9), """INSERT INTO ops (doc_id, seq, client_id, client_seq, user_id, op, ts) VALUES (...) IF NOT EXISTS
-- serial_consistency = LOCAL_SERIAL：同一個 (doc_id, seq) 只會成功一次""", size=12.5)
textbox(s, Inches(0.6), Inches(2.7), Inches(12.2), Inches(0.4),
        [("情境：ring 變動時各節點看到新 ring 的時間點不同；網路分割時舊 owner 甚至沒發現自己已經不是 owner", 14, INK, True)])
steps = [
    ("doc-1、doc-2", "都以為自己是 owner\nhead 都是 N", AMBER),
    ("doc-2 寫 N+1", "IF NOT EXISTS\n→ applied", DB),
    ("doc-1 寫 N+1", "IF NOT EXISTS\n→ SeqConflict", RED),
    ("doc-1 放手", "丟掉這份文件\nclient → 4302", CDN),
    ("client 重連", "到 doc-2\n重送 inflight", APP),
    ("單一一條 log", "無遺失、無分岔", GREEN),
]
flow(s, steps, Inches(0.6), Inches(3.2), Inches(1.88), Inches(1.15), Inches(0.175), size=11.5)
column_cards(s, [
    ("為什麼這樣就夠", DB, [
        "每個 writer 只寫 seq = 自己的 head + 1",
        "自己的狀態一定是 log 的某個前綴（載入的或自己寫的）",
        "→ 每個 op 都是在完整前綴上 transform 出來的",
    ]),
    ("被拒絕的 op 去哪了", APP, [
        "還在 client 的 inflight（沒 ack 過）",
        "重連後用同一個 client_seq 重送",
        "snapshot.client_seqs 讓新 owner 也能去重",
    ]),
    ("與 Messenger 對照", AMBER, [
        "Messenger：etcd CAS claim + 自我 fencing + DB conditional put",
        "這裡：沒有 claim，只靠儲存層 LWT 收尾",
        "代價：每個 op 一次 Paxos 往返",
    ]),
], y0=Inches(4.6), head_h=Inches(0.5), body_h=Inches(1.75), size=11.5, head_size=13.5, item_gap=4)

# ============ Slide 14: Deep dive 2 — storage ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 2 · STORAGE", "儲存成本：snapshot / compaction / GC 三層")
rows = [
    ("層級", "做法", "對應 PDF"),
    ("client", "等 ack 期間的按鍵 compose 成一個 op（insert H + insert i → insert Hi）", "每 50–100ms 對同一 client 的小批次 ops 做輕量 compaction"),
    ("owner（線上）", "每 SNAPSHOT_EVERY=50 個 op 與 handoff 時寫 snapshot@seq；新 client 只拿 snapshot@S + ops(S+1…head)", "觸發條件：每 N 個 op、ownership handoff"),
    ("GC worker（離線）", "每 30s：刪 seq ≤ 最新 snapshot − RETAIN_OPS 的 op（一個 range tombstone）；snapshot 只留最新 2 份", "offline worker 週期性 durable compaction + GC"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(2.6), [2.2, 6.0, 3.95], size=11.5, head_size=12.5)
# op log 示意條
textbox(s, Inches(0.6), Inches(4.4), Inches(12.2), Inches(0.4), [("實測（dev，RETAIN_OPS=50）：ops 254 列 → GC 後 54 列", 15, INK, True)])
lx = Inches(0.6); ly = Inches(4.9); lw = Inches(12.15); lh = Inches(0.55)
unit = lw / 254
box(s, lx, ly, int(unit * 200), lh, "seq 1…200：GC 刪除（≤ 250 − 50）", RED_BG, RED, 12, shape=MSO_SHAPE.RECTANGLE)
box(s, lx + int(unit * 200), ly, int(unit * 54), lh, "201…254 保留", GREEN_BG, GREEN, 11, shape=MSO_SHAPE.RECTANGLE)
for sq, keep in ((150, False), (200, True), (250, True)):
    mx = lx + int(unit * sq); col = CDN if keep else RED
    line(s, mx, ly - Inches(0.08), mx, ly + lh + Inches(0.08), color=col, width=2)
    label(s, min(mx - Inches(0.9), lx + lw - Inches(1.8)), ly + lh + Inches(0.08), Inches(1.8),
          f"snapshot@{sq}" + ("" if keep else "（刪）"), 10, col, PP_ALIGN.CENTER)
bullets(s, Inches(0.6), Inches(5.95), Inches(12.2), Inches(1.3), [
    "保留 RETAIN_OPS 個舊 op（預設 200）：base 較舊的 client 仍要 transform、短暫斷線的 client 可以 resume",
    "正式版 N 要更大（PDF：2k–10k），加「每 T 分鐘」「delta > 1–4MB」觸發；舊 op 先移到 S3 cold storage 再刪，保留版本歷史",
], size=12.5, gap=5)

# ============ Slide 15: Deep dive 3 — viewer mode ============
s = prs.slides.add_slide(BLANK)
header(s, "深入 3 · VIEWER MODE", "Viewer Mode：Kafka → viewer cluster → SSE")
steps = [
    ("doc owner", "持久化之後\npublish", ANALYTICS),
    ("Kafka doc-ops", "key = doc_id\n同 partition = seq 順序", CACHE),
    ("viewer node", "只維護有人在看的文件\n依序套用（不需 OT）", CDN),
    ("SSE", "單向、比 WS 輕\nresume_seq 重連", GATEWAY),
    ("viewer client", "唯讀畫面\n顯示端到端延遲", CLIENT),
]
flow(s, steps, Inches(0.6), Inches(1.75), Inches(2.25), Inches(1.2), Inches(0.225), size=11.5)
column_cards(s, [
    ("重連與自我修復", DB, [
        "resume_seq 在最近 500 個 op 內 → 只補 op；太舊 → 直接給 snapshot@head（PDF）",
        "Kafka publish 是 best-effort（不擋編輯）",
        "viewer 看到 seq 跳號 → 從 Cassandra 重載、推新 snapshot；真相永遠在 operation store",
    ]),
    ("擴展", APP, [
        "每台 viewer 自己的 consumer group（viewer-{NODE_ID}），讀全部 partition",
        "→ 任何一台都能服務任何文件",
        "gateway 仍用 hash 把同一份文件的 viewer 集中在同一台，省記憶體",
    ]),
    ("已知取捨", AMBER, [
        "owner 寫 Cassandra 成功、還沒 publish 就掛 → 這個 op 不進 Kafka",
        "viewer 要等下一個 op 跳號才補",
        "更強保證：outbox / CDC（Cassandra CDC → Kafka）",
    ]),
], y0=Inches(3.25), body_h=Inches(3.15), size=12, item_gap=8)
label(s, Inches(0.6), Inches(7.0), Inches(12.2), "概念上就是「只有一位作者在對你廣播」— 不需要 OT，只要嚴格照 seq 套用。", 11.5)

# ============ Slide 16: Data model ============
s = prs.slides.add_slide(BLANK)
header(s, "05 · DATA MODEL", "資料模型（Cassandra keyspace gdocs）")
codebox(s, Inches(0.6), Inches(1.6), Inches(12.15), Inches(1.65), """docs         (doc_id text PRIMARY KEY, title, created_by, created_at)
docs_by_user ((user_id), created_at DESC, doc_id)    -- 「我的文件」：以使用者為 partition 的反正規化
ops          ((doc_id), seq bigint, client_id, client_seq, user_id, op text, ts)
snapshots    ((doc_id), seq bigint DESC, text, client_seqs text, created_at)""", size=12.5)
strip_rows(s, [
    ("ops 排序鍵改用 server 指派的連續 seq（PDF 寫 ts）", "時間戳在多台之間不可靠；連續 seq 才能做 LWT fencing、跳號偵測、ops_after(seq)", AMBER),
    ("snapshots.client_seqs", "snapshot 當下每個 client 最後套用的 client_seq → 新 owner 從 snapshot 載入後仍能對重送的 op 去重", APP),
    ("partition 大小受 GC 控制", "ops 只留「最新 snapshot 之前 RETAIN_OPS 個」+ 之後的；snapshot 只留 2 份", DB),
    ("dev 模式", "ROLE=all 時同一組 table 用 SQLite 實作（app/store.py SqlStore）；metadata 與 ops 同一個 Cassandra cluster、不同 table", CDN),
], y0=Inches(3.45), rh=Inches(0.8), gap=Inches(0.1), title_size=13, body_size=11)

# ============ Slide 17: Prototype vs Production ============
s = prs.slides.add_slide(BLANK)
header(s, "PROTOTYPE → PRODUCTION", "原型 vs Production（env-gated）")
rows = [
    ("面向", "dev（單 process）", "本地部署 / 正式版", "切換 env"),
    ("角色", "ROLE=all：gateway + doc + viewer + GC", "gateway / doc / viewer / gc 分開部署", "ROLE"),
    ("Registry", "單節點靜態 ring", "etcd（lease + watch）", "ETCD_URL"),
    ("儲存", "SQLite", "Cassandra（compose 4.1 / AWS EC2）", "CASSANDRA_HOSTS / _RF"),
    ("Queue", "行程內 bus", "Redpanda（Kafka API）", "KAFKA_BOOTSTRAP"),
    ("Auth", "?user_id=", "Cognito JWT ?token=", "AUTH_ENABLED"),
    ("debug kill / gc", "開", "compose 開 / AWS 關", "ALLOW_DEBUG"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(3.6), [1.7, 3.7, 3.55, 3.2], size=11.5, head_size=12.5)
box(s, Inches(0.6), Inches(5.45), Inches(12.15), Inches(0.75),
    "cluster 角色缺必要的後端 env 直接啟動失敗（app/main.py REQUIRED），不會默默退回 SQLite / 記憶體", AMBER, WHITE, 13)
textbox(s, Inches(0.6), Inches(6.4), Inches(12.2), Inches(0.8), [
    ("其他：SNAPSHOT_EVERY（50）· RETAIN_OPS（200）· HISTORY_KEEP（500）· GC_INTERVAL_S（30）· LEASE_TTL_S（5）· RING_VNODES（100）· MAX_EDITORS（100）· CURSOR_THROTTLE_MS（100）", 12, MUTED, False)])

# ============ Slide 18: AWS ============
s = prs.slides.add_slide(BLANK)
header(s, "部署 · AWS", "AWS 部署（Terraform，ap-northeast-1）+ CI/CD")
yA = Inches(1.75); bh = Inches(0.85)
box(s, Inches(0.4), yA + Inches(0.6), Inches(1.25), bh, "Client\nwss / https", CLIENT, WHITE, 11)
box(s, Inches(1.95), yA + Inches(0.6), Inches(1.5), bh, "CloudFront\n+ WAF", CDN, WHITE, 11)
box(s, Inches(3.75), yA + Inches(0.6), Inches(1.9), bh, "ALB\n只收 CloudFront\n+ X-Origin-Verify", GATEWAY, WHITE, 10.5)
arrow(s, Inches(1.65), yA + Inches(0.6) + bh / 2, Inches(1.95), yA + Inches(0.6) + bh / 2)
arrow(s, Inches(3.45), yA + Inches(0.6) + bh / 2, Inches(3.75), yA + Inches(0.6) + bh / 2)
gx = Inches(6.25)
box(s, gx, yA, Inches(1.8), bh, "gateway ASG\nt4g.small 1–4", APP, WHITE, 11)
box(s, gx, yA + Inches(1.2), Inches(1.8), bh, "viewer ASG\nt4g.small 1–4", CDN, WHITE, 11)
arrow(s, Inches(5.65), yA + Inches(0.6) + bh / 2, gx, yA + bh / 2)
arrow(s, Inches(5.65), yA + Inches(0.6) + bh / 2, gx, yA + Inches(1.2) + bh / 2)
label(s, Inches(5.5), yA + Inches(1.6), Inches(0.8), "/view/*", 9.5, CDN, PP_ALIGN.CENTER)
dx = Inches(8.6)
box(s, dx, yA, Inches(1.8), bh, "doc ASG\nt4g.small 2–4", ANALYTICS, WHITE, 11)
arrow(s, gx + Inches(1.8), yA + bh / 2, dx, yA + bh / 2)
label(s, gx + Inches(1.6), yA - Inches(0.28), dx - gx - Inches(1.4), "內部 WS", 9.5, MUTED, PP_ALIGN.CENTER)
sx = Inches(10.95)
box(s, sx, yA, Inches(2.0), bh, "Cassandra EC2\nt4g.large · RF=min(3,n)", DB, WHITE, 10.5)
box(s, sx, yA + Inches(1.2), Inches(2.0), bh, "Redpanda EC2\nt4g.medium · 6 partitions", CACHE, WHITE, 10.5)
arrow(s, dx + Inches(1.8), yA + bh / 2, sx, yA + bh / 2, color=DB)
arrow(s, dx + Inches(1.8), yA + bh / 2, sx, yA + Inches(1.2) + bh / 2, color=CACHE)
ry = yA + Inches(2.18)   # Redpanda → viewer：從下方繞過 etcd
line(s, sx + Inches(1.0), yA + Inches(1.2) + bh, sx + Inches(1.0), ry, color=CACHE, width=1.5)
line(s, sx + Inches(1.0), ry, gx + Inches(0.9), ry, color=CACHE, width=1.5)
arrow(s, gx + Inches(0.9), ry, gx + Inches(0.9), yA + Inches(1.2) + bh, color=CACHE, width=1.5)
box(s, dx, yA + Inches(1.2), Inches(1.8), bh, "etcd EC2\nt4g.micro", CDN, WHITE, 11)
box(s, Inches(3.75), yA + Inches(1.8), Inches(1.9), Inches(0.6), "gc ASG ×1\nschema init", DB, WHITE, 10.5)
bullets(s, Inches(0.4), Inches(4.12), Inches(12.5), Inches(1.4), [
    "一個 arm64 image（ECR）、四個 ASG；state（etcd / Cassandra / Redpanda）固定 private IP、不在 ASG 內，部署不會動到；約 $300 / 月",
    "不用 API Gateway：HTTP API 不能代理 WebSocket upgrade / 長時間 SSE；ALB idle timeout 300s",
    "自架 Cassandra / Kafka：Keyspaces 需 TLS 9142 + SigV4，聚合與 LWT 行為有差異；MSK Serverless 只支援 IAM SASL",
], size=11.5, gap=4)
textbox(s, Inches(0.4), Inches(5.2), Inches(12.2), Inches(0.4), [("CI/CD（deploy-gdocs.yml，workflow_dispatch）", 14, INK, True)])
steps = [
    ("pytest", "含 node\n交叉驗證", GATEWAY),
    ("build / push", "arm64 → ECR\nSSM 寫 image URI", APP),
    ("schema init", "gc 節點\nIF NOT EXISTS", DB),
    ("① doc 逐台", "stop -t 20\ngraceful handoff", ANALYTICS),
    ("② viewer / gateway", "各一次 50%", CDN),
    ("③ gc", "最後換", GREEN),
]
flow(s, steps, Inches(0.4), Inches(5.65), Inches(1.95), Inches(1.05), Inches(0.16), size=11)
label(s, Inches(0.4), Inches(6.9), Inches(12.4), "Monitoring：log metric filter（doc_handoff · seq_conflict · op gap · kafka publish failed · viewer gap · lease expired）+ alarm + dashboard", 11)

# ============ Slide 19: Verified results ============
s = prs.slides.add_slide(BLANK)
header(s, "實測 · VERIFIED", "實測結果（本機）")
rows = [
    ("情境", "結果"),
    ("pytest（6 項）", "全部通過（含 Python 與 JS 交叉比對）"),
    ("PDF 範例（dev / compose）", "三方一致 \"This is a document!\""),
    ("240 個隨機併發編輯（compose）", "2.6s；3 個 client 與 owner 逐字相同"),
    ("中途 kill -9 owner", "12.0s（含 lease TTL 5s + 退避）；全部一致、文件轉到另一台"),
    ("中途 graceful 關 owner", "2.7s（與沒 kill 一樣）；handoff 時寫 snapshot@95"),
    ("owner 重新加入", "doc_handoff reason=ring_changed → doc-1"),
    ("斷線期間的編輯 → 重連", "resume 後送出、三方一致、沒有重複套用"),
    ("viewer（SSE）", "內容 == 最終內容"),
    ("GC（dev，RETAIN_OPS=50）", "ops 254 → 54 列"),
    ("Playwright：兩人打字中按 kill -9", "104 個字一個都沒少，新 owner doc-1，游標位置正確"),
]
table(s, rows, Inches(0.6), Inches(1.55), Inches(12.15), Inches(4.4), [4.4, 7.75], size=12, head_size=13,
      cell_fill=lambda r, c, t: GREEN_BG if c == 1 else None)
codebox(s, Inches(0.6), Inches(6.15), Inches(12.15), Inches(1.05), """pytest -q tests
python scripts/smoke_ws.py http://localhost:8050 --kill-owner hard     # 或 graceful；不帶 = 只跑正確性""", size=11.5)

# ============ Slide 20: Load test ============
s = prs.slides.add_slide(BLANK)
header(s, "壓測 · K6", "k6 WebSocket 壓測（loadtest/）")
if LOADTEST["measured"]:
    rows = [("場景", "設定", "ack p50 / p95", "吞吐 ops/s · 重連", "收斂")] + list(LOADTEST["rows"])
    widths = [2.1, 3.9, 2.0, 2.45, 1.7]
else:
    rows = [("場景", "設定", "結果")] + [(r[0], r[1], r[2]) for r in LOADTEST["rows"]]
    widths = [2.4, 5.6, 4.15]
table(s, rows, Inches(0.6), Inches(1.5), Inches(12.15), Inches(3.0), widths, size=11.5, head_size=12,
      cell_fill=(None if LOADTEST["measured"] else (lambda r, c, t: AMBER_BG if c == 2 else None)))
label(s, Inches(0.6), Inches(4.62), Inches(12.2), "環境：" + LOADTEST["env"], 10.5)
if LOADTEST["notes"]:
    label(s, Inches(0.6), Inches(4.9), Inches(12.2), LOADTEST["notes"], 10.5)
column_cards(s, [
    ("怎麼量", APP, [
        "直接 import app/static/ot.js（瀏覽器同一份 OTClient）",
        "ack_ms：送出 → 自己的 ack（lock 排隊 + transform + LWT）",
        "transformed：base 落後、server 要 transform 的比例",
    ]),
    ("正確性檢查", DB, [
        "seq 連續：每條連線收到的 seq = client.seq + 1",
        "停手後等 synced，GET /content 比對全文 → converged / diverged",
        "已 ack 的 op 在 failover 遺失 → 會被 diverged 抓到",
    ]),
], y0=Inches(5.3), cw=Inches(5.95), gap=Inches(0.25), head_h=Inches(0.45), body_h=Inches(1.55),
    size=11, head_size=13, item_gap=3)

# ============ Slide 21: OT vs CRDT + limits ============
s = prs.slides.add_slide(BLANK)
header(s, "取捨 · LIMITS", "為什麼不用 CRDT + 已知限制")
rows = [
    ("", "OT + 中央序列器（本設計）", "CRDT（Yjs / Automerge）"),
    ("適合", "穩定中心服務、≤100 人、要決定性總序", "強離線、多主、P2P"),
    ("需要", "同一份文件到同一台（深入 1 的全部複雜度）", "不需中央序列器"),
    ("代價", "單一序列器 = 每份文件併發上限", "每個字元帶 ID、刪除留 tombstone，GC 要等所有 replica"),
]
table(s, rows, Inches(0.6), Inches(1.6), Inches(12.15), Inches(1.9), [1.4, 5.4, 5.35], size=12, head_size=12.5)
label(s, Inches(0.6), Inches(3.55), Inches(12.2), "PDF 經驗法則：建議模式、註解錨點、樣式都仰賴穩定順序 → OT。", 11.5)
textbox(s, Inches(0.6), Inches(3.95), Inches(12.2), Inches(0.4), [("已知限制", 15, RED, True)])
lims = [
    ("Python GIL", "單 process 單 worker；正式序列器用 Go / Java / Rust"),
    ("沒有 bounded load", "熱門文件集中在同一台不會自動分散"),
    ("建立文件信任 body", "POST /v1/docs 在 AUTH_ENABLED 下 user_id 仍取自 body；正式版從 JWT 取"),
    ("Cassandra 擴容手動", "1 → 3 台要 ALTER KEYSPACE + repair；RF=2 時 QUORUM=2 不容錯"),
    ("沒有權限模型", "viewer mode 只是「走另一條路」，不是授權"),
]
cw = Inches(2.35); gp = Inches(0.11); x0 = Inches(0.6); y = Inches(4.45)
for i, (t, d) in enumerate(lims):
    x = x0 + i * (cw + gp)
    st = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, Inches(0.1), Inches(1.75))
    st.fill.solid(); st.fill.fore_color.rgb = RED; st.line.fill.background(); st.shadow.inherit = False
    card(s, x + Inches(0.1), y, cw - Inches(0.1), Inches(1.75))
    textbox(s, x + Inches(0.2), y + Inches(0.08), cw - Inches(0.3), Inches(1.65),
            [(t, 12.5, INK, True, 3), (d, 11, MUTED, False)])
label(s, Inches(0.6), Inches(6.45), Inches(12.2),
      "Kafka publish best-effort：owner 寫完 Cassandra、publish 前掛掉 → viewer 要等下一個 op 跳號才補（outbox / CDC 可解）", 11.5)

# ============ Slide 22: Summary ============
s = prs.slides.add_slide(BLANK)
header(s, "總結", "一頁講完")
strip_rows(s, [
    ("收斂：OT + 每份文件一個序列器", "server 指派連續 seq、對 base 之後的 op transform；client 也跑 OT（inflight + buffer）。Python 與 JS 逐位元交叉驗證", APP),
    ("路由：consistent hashing + etcd + gateway 代理", "gateway / doc server 各自本地算 owner；graceful handoff 2.7s、hard kill 12.0s，字一個都不掉", DB),
    ("正確性兜底：Cassandra LWT IF NOT EXISTS", "兩台都以為自己是 owner 也只有一台寫得進去；輸的 4302 送走 client，inflight 重送去重", AMBER),
    ("成本：client compose + owner snapshot + 離線 GC", "新 client 只拿 snapshot@S + ops(S+1…head)；GC 254 → 54 列", CDN),
    ("唯讀：Kafka → viewer → SSE", "同 partition 保序、不需 OT；跳號就從 operation store 自我修復", CACHE),
], y0=Inches(1.6), rh=Inches(0.92), gap=Inches(0.13), title_size=14.5, body_size=12)

prs.save("GoogleDocs.pptx")
print("saved GoogleDocs.pptx ·", len(prs.slides._sldIdLst), "slides")
