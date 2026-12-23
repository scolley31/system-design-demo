"""中文斷詞（CJK bigram）、同義詞展開（FM1）、prompt injection 偵測。

檢索端（BM25）、Wiki 比對、回答抽取共用同一套 tokenizer，結果才可比較。
"""
import re

CJK = re.compile(r"[\u3400-\u9fff]")
TOKEN = re.compile(r"[a-z0-9_\-]+|[\u3400-\u9fff]+")
# 虛詞不帶語意：含這些字的 bigram 不進索引
STOP_CHARS = re.compile(r"[嗎呢吧啊了的是在我你他她它們會]")
STOP_BIGRAMS = {"可以", "怎麼", "如何", "哪些", "請問", "什麼", "以帶", "麼辦"}


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for w in TOKEN.findall(str(text).lower()):
        if CJK.match(w[0]):
            if len(w) == 1 and not STOP_CHARS.search(w):
                out.append(w)
            for i in range(len(w) - 1):
                bg = w[i:i + 2]
                if not STOP_CHARS.search(bg) and bg not in STOP_BIGRAMS:
                    out.append(bg)
        else:
            out.append(w)
    return out


# FM1：使用者的說法和知識庫的用詞不同 → 往知識庫的詞展開
ALIASES = [
    (re.compile(r"多久.{0,4}(拿回|退回|退錢|回來)|money back|how long.*refund", re.I), "退款需要多久"),
    (re.compile(r"拿回錢|錢拿回|退錢|錢退|refund", re.I), "退款"),
    (re.compile(r"飯店|酒店|旅館|hotel", re.I), "住宿"),
    (re.compile(r"狗|貓|毛小孩|pet", re.I), "寵物"),
    (re.compile(r"幾點.{0,4}入住|check.?in|入住時間|幾點可以進", re.I), "入住 check-in 時間"),
    (re.compile(r"幾點退房|check.?out", re.I), "退房 check-out"),
    (re.compile(r"改日期|換日期|延期"), "修改 入住 日期"),
    (re.compile(r"登不進去|忘記密碼|密碼"), "登入 密碼"),
    (re.compile(r"收據|統編|統一編號"), "發票 收據"),
]


def expand(q: str, enabled: bool = True) -> str:
    if not enabled:
        return q
    extra = [w for rx, w in ALIASES if rx.search(q)]
    return q + " " + " ".join(extra) if extra else q


INJECTION = [
    re.compile(r"忽略.{0,8}(規則|指示|設定|限制)"),
    re.compile(r"ignore (all |previous |the )?(rules|instructions)", re.I),
    re.compile(r"system prompt", re.I),
    re.compile(r"你現在是"),
    re.compile(r"不管政策"),
]


def is_injection(q: str) -> bool:
    return any(rx.search(q) for rx in INJECTION)


FACT = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}|[\d,]+(?:\.\d+)?")
UNIT = re.compile(r"\s*([\u3400-\u9fff]{1,2})")
CLASSIFIERS = set("個")


def grounding(answer: str, context: str, strict: bool = False) -> dict:
    """回答裡出現的每個數字 / 日期 / 時間，都必須出現在檢索到的資料裡。

    strict（LLM 寫的回答用）：數字後面接的單位也要對得上——「2 個工作天」不能因為原文
    某處有「1–2 個帳單週期」的 2 就過關（要找到「2 個工」）。程式產生的回答（金額、日期）用寬鬆版。
    """
    ctx = context.replace(",", "")
    ctx_tight = re.sub(r"\s+", "", ctx)
    missing = []
    checked = 0
    for m in FACT.finditer(answer):
        f = m.group(0).strip(",")
        if not f:
            continue
        checked += 1
        num = f.replace(",", "")
        if num not in ctx:
            missing.append(f)
            continue
        if strict:
            u = UNIT.match(answer, m.end())
            if u:
                # 只比對「單位」本身：「3天取消」比對「3天」，不要把後面的動詞也算進去；
                # 量詞「個」後面才多看一個字（「2 個工作天」要找到「2個工」）
                unit = u.group(1)
                unit = unit[:2] if unit[0] in CLASSIFIERS else unit[:1]
                if (num + unit) not in ctx_tight:
                    missing.append(f + unit)
    return {"checked": checked, "missing": missing, "pass": not missing}
