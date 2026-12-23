"""後台的 demo 題庫：挑出 Markdown KB（BM25）與 Vector DB 結果會不一樣的題目，以及會經過 query rewrite 的多輪對話。

expected 是「應該引用的段落」，可以是完整 citation id，或以 # 開頭的段落種類（例如 #pets：任何一間的寵物段落都算對）。
vector 那一欄的結果取決於 embedding 模型（本地版是 bge-small-zh），以後台實際跑出來的為準。
"""
GROUPS = [
    {"name": "說法不同：BM25 對不到字，vector 靠語意", "hint": "知識庫裡沒有這些字；關掉 alias 看 BM25 拒答，vector 仍可能找到",
     "cases": [
         ("可以帶毛小孩嗎？", "#pets"),
         ("我不想住了，錢拿得回來嗎？", ["faq.md#how-to-cancel", "faq.md#refund-timeline", "refund_policy.md#free-cancellation"]),
         ("付錢可以用什麼？", "faq.md#payment-methods"),
         ("住的日子可以往後挪嗎？", "faq.md#change-dates"),
         ("早上有東西吃嗎？", "#breakfast"),
         ("帳號被鎖住了怎麼辦？", "account.md#login"),
         ("Can I bring my dog?", "#pets"),
     ]},
    {"name": "精確詞：飯店名、方案名，BM25 比較穩", "hint": "四間飯店的段落長得很像；名稱對上的是 BM25，vector 容易拿到別間",
     "cases": [
         ("海港高雄行館幾點可以入住？", "hotel_H002.md#checkin"),
         ("微光商旅可以帶狗嗎？", "hotel_H004.md#pets"),
         ("山嵐花蓮山居有早餐嗎？", "hotel_H003.md#breakfast"),
         ("不可退款方案取消會退錢嗎？", "refund_policy.md#non-refundable"),
         ("限時優惠的房間可以改嗎？", "promotions.md#flash-sale"),
         ("要怎麼開統編？", "faq.md#invoice"),
     ]},
    {"name": "同義詞 alias（FM1）", "hint": "勾掉 alias 再比一次：BM25 變 0 分",
     "cases": [
         ("When do I get my money back?", "faq.md#refund-timeline"),
         ("How long do refunds take?", "faq.md#refund-timeline"),
         ("錢多久會拿回來？", "faq.md#refund-timeline"),
     ]},
]

# 多輪：同一個 session 依序問，看每一句改寫成什麼、引用哪一段
REWRITE = [
    {"name": "第一間 / 那 → 補上飯店名", "turns": [
        ("台北有哪些飯店？", "hotels.md#taipei"),
        ("第一間的取消政策是什麼？", "hotel_H001.md#cancellation"),
        ("那可以帶寵物嗎？", "hotel_H001.md#pets"),
    ]},
    {"name": "那間 → 補上上一題的住宿", "turns": [
        ("花蓮有住宿嗎？", "hotels.md#hualien"),
        ("那間有早餐嗎？", "hotel_H003.md#breakfast"),
    ]},
    {"name": "沒有代名詞就不改寫：會答到別間（現場示範 rewrite 的限制）", "turns": [
        ("海港高雄行館可以帶狗嗎？", "hotel_H002.md#pets"),
        ("那幾點可以入住？", "hotel_H002.md#checkin"),
        ("有早餐嗎？", "hotel_H002.md#breakfast"),
    ]},
]


def hit(citation: str | None, expected) -> bool | None:
    if expected is None:
        return None
    if expected == "FALLBACK":
        return citation is None
    exp = expected if isinstance(expected, list) else [expected]
    return any(citation == e or (e.startswith("#") and bool(citation) and citation.endswith(e)) for e in exp)
