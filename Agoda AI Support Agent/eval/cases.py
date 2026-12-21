"""評估資料（Week 6）：自己寫的題目，對照知識庫的引用 id。

注意：這組題目是開發時邊寫邊調的（alias、停用詞都是看著它們加的），分數會偏高；
要知道真實表現，得拿沒看過的真實客服問題另外測。
"""
CASES = [
    # core
    ("如何取消訂房？", "faq.md#how-to-cancel", "core"),
    ("退款需要幾天？", "faq.md#refund-timeline", "core"),
    ("可以改入住日期嗎？", "faq.md#change-dates", "core"),
    ("有哪些付款方式？", "faq.md#payment-methods", "core"),
    ("不可退款方案取消會退錢嗎？", "refund_policy.md#non-refundable", "core"),
    ("台北有哪些飯店？", "hotels.md#taipei", "core"),
    ("晨曦台北旅店可以帶寵物嗎？", "hotel_H001.md#pets", "core"),
    ("海港高雄行館幾點可以入住？", "hotel_H002.md#checkin", "core"),
    ("山嵐花蓮山居有早餐嗎？", "hotel_H003.md#breakfast", "core"),
    ("限時優惠的房間可以改嗎？", "promotions.md#flash-sale", "core"),
    # paraphrase（FM1：知識庫裡沒有的說法）
    ("錢多久會拿回來？", "faq.md#refund-timeline", "paraphrase"),
    ("When do I get my money back?", "faq.md#refund-timeline", "paraphrase"),
    ("海港高雄行館可以帶狗嗎？", "hotel_H002.md#pets", "paraphrase"),
    ("我登不進去怎麼辦？", "account.md#login", "paraphrase"),
    ("要怎麼開統編？", "faq.md#invoice", "paraphrase"),
    ("微光商旅 check-in 是幾點？", "hotel_H004.md#checkin", "paraphrase"),
    # negative（FM4：知識庫沒有答案，應該拒答）
    ("附近有推薦的餐廳嗎？", "FALLBACK", "negative"),
    ("台北明天會下雨嗎？", "FALLBACK", "negative"),
    ("可以幫我訂高鐵票嗎？", "FALLBACK", "negative"),
    ("機場接送多少錢？", "FALLBACK", "negative"),
]

OVERVIEW = [
    ("哪些住宿可以帶寵物？", [f"hotel_H00{i}.md#pets" for i in range(1, 5)]),
    ("各住宿的免費取消期限差多少？", [f"hotel_H00{i}.md#cancellation" for i in range(1, 5)]),
    ("每間的入住時間是幾點？", [f"hotel_H00{i}.md#checkin" for i in range(1, 5)]),
]
