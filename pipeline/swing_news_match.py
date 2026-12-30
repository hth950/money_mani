"""Name matching and event triage for candidate news. Pure functions, never scored.

``classify`` says which articles name an issuer and what they appear to be about. It does not
verify facts or judge direction. Uncertain wording falls back to ``other`` or ``opinion``, and
``same_event`` keeps two articles apart unless something specific links them.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date

from pipeline.swing_news import _PRESS_NAMES, _name_tokens

TITLE_CHARS, SNIPPET_CHARS, MAX_NAMES, MAX_SENTENCES = 500, 4_000, 32, 32

# (market, ticker, board, issuer_id) -> first session, listed names, press names, Korean query.
# Every identity field must agree, and earlier sessions never see the press names.
_DATED_NAMES = {
    ("US", "CSCO", "NASDAQ", "858877"): (
        date(2026, 12, 30), {("cisco", "systems"), ("cisco",)}, {("cisco",)}, None),
    ("KRX", "064400", "KOSPI", "KR7064400005"): (
        date(2026, 12, 30), {("lg씨엔에스",), ("lg", "cns")},
        {("lg", "cns"), ("lg", "씨엔에스"), ("엘지씨엔에스",), ("엘지", "cns")}, "LG CNS"),
}

# --- Issuer names --------------------------------------------------------

_PARTICLE = (r"(?:은|는|이|가|을|를|의|에|에는|에도|에서|에서는|에게|와|과|와의|과의|도|로|으로|만|측|측은|측이|"
             r"까지|부터|보다|처럼|이나|나|이라고|라고|이다|및)")
_END = rf"(?=$|[^0-9A-Za-z가-힣]|{_PARTICLE}(?:$|[^0-9A-Za-z가-힣]))"
_JOIN = r"[^\w\n,;:!?|/]{0,3}"
# Words after (or before) a name that make it somebody or something else.
_OTHER_AFTER = {
    ("cisco",): r"[\"'”]?,?\s*(?:kids?|aguilar|brew\w*|college|high school|isd|tx|texas(?!\s+instruments))\b",
    ("amazon",): r"\s+(?:rain\s?forest|river|basin|jungle|forest|tribe)\b",
    ("apple",): r"\s+(?:hospitality|pie|valley|orchard|cider)\b",
    ("ford",): r"\s+foundation\b",
    ("meta",): r"[\s-]*analys[ie]s\b",
}
_OTHER_BEFORE = {
    ("cisco",): r"\bsan\s+$",
    # "S&LG CNS" and "K-LG CNS" would be other companies.
    **dict.fromkeys(_DATED_NAMES["KRX", "064400", "KOSPI", "KR7064400005"][2],
                    r"[0-9a-z]\s?&\s?$|[0-9a-z]\.$|(?<![0-9a-z가-힣])[a-z]-$"),
}
# A group's holding company is not the affiliate whose name starts with the group's name.
_GROUPS = {"lg", "sk", "cj", "gs", "ls", "hd", "kt", "posco", "포스코", "한화", "두산", "롯데", "효성", "카카오", "naver", "네이버"}
_AFFILIATE = re.compile(
    r"[\s\-]*(?:cns|씨엔에스|전자|화학|에너지|디스플레이|이노텍|유플러스|생활건강|헬로|하이닉스|이노베이션|텔레콤|스퀘어|"
    r"바이오|케미칼|에어로|오션|시스템|솔루션|생명|손해|로보틱스|에너빌리티|밥캣|퓨얼셀|테스나|뱅크|페이|게임즈|모빌리티|"
    r"엔터|제일제당|대한통운|enm|올리브|건설|리테일|글로벌|홀딩스|지주|증권|카드|쇼핑|웰푸드|칠성|렌탈|퓨처엠|인터내셔널|"
    r"현대|일렉트릭|마린|스카이라이프|웹툰|클라우드|파이낸셜|티앤씨|중공업|첨단소재|스포츠|트윈스|이글스|베어스|자이언츠|"
    r"electronics|chem|display|energy|innotek|uplus|hynix|innovation|telecom|square|bio|aerospace|ocean|"
    r"enerbility|bobcat|robotics|bank|pay|games|mobility|twins|h&h|ai\s?연구원)", re.I)
# Ordinary words need the ticker, a legal suffix or a leading corporate verb beside them.
_COMMON_WORDS = {
    "target", "gap", "block", "snap", "visa", "square", "match", "unity", "progressive", "southern", "chase",
    "discover", "carnival", "gold", "on", "best", "ally", "dow", "global", "key", "trade", "root", "vital",
}
_CORPORATE_VERB = re.compile(
    r"(?:'s|\s+(?:reports|reported|posts|posted|raises|lifts|beats|misses|signs|wins|acquires|agrees|recalls|sues|"
    r"says|names|appoints|launches|to acquire|to buy|to report))\b|"
    # "Cuts" alone is too common ("Target cuts" by brokers), so it needs the company's own forecast.
    r"\s+(?:cuts|lowers|slashes|trims)\s+(?:its\s+)?(?:(?:full-year|annual|quarterly|q[1-4]|(?:first|second|third|fourth)-quarter|"
    r"(?:fiscal\s+)?20[0-9]{2})\s+)?(?:(?:profit|earnings|sales|revenue)\s+)?(?:forecast|outlook|guidance)\b", re.I)
_LEGAL_AFTER = re.compile(r",?\s+(?:inc|corp|corporation|co|company|ltd|plc|holdings?|group)\b", re.I)


def _text(value, limit: int) -> str:
    text = value[:limit] if isinstance(value, str) else ""
    text = unicodedata.normalize("NFKC", text.replace("ㆍ", "·"))
    text = re.sub(r"[^\S\n]+", " ", text.replace("’", "'").replace("‘", "'"))
    return text[:limit].strip()


def _dated(market: str, member: dict, session_date: str):
    """Return the dated press names only when the whole identity agrees."""
    issuer = str(member.get("issuer_id") or "").strip()
    if market == "US":
        issuer = issuer.lstrip("0")
    entry = _DATED_NAMES.get((market, member.get("ticker"), member.get("board"), issuer))
    if entry and date.fromisoformat(session_date) >= entry[0] and _name_tokens(member.get("name")) in entry[1]:
        return entry
    return None


def _names(market: str, member: dict, session_date: str) -> list[tuple[str, ...]]:
    ticker = str(member.get("ticker") or "")
    listed = [member.get("name"), *list(member.get("aliases") or ())[:MAX_NAMES]]
    # An unresolved member can carry its bare ticker as a name.
    names = {_name_tokens(n) for n in listed if isinstance(n, str) and n.strip() != ticker}
    names |= {short for short, full in _PRESS_NAMES.items() if _name_tokens(full) in names}
    if entry := _dated(market, member, session_date):
        names |= entry[2]
    # Longest first, so that a full name wins over the short form inside it.
    return sorted((n for n in names if len("".join(n)) >= 2), key=lambda n: (-len("".join(n)), n))


def _find(text: str, names, ticker: str):
    """Return the first acceptable mention of the issuer in the text."""
    for tokens in names:
        pattern = r"(?<![0-9A-Za-z가-힣])" + _JOIN.join(map(re.escape, tokens)) + _END
        for match in re.finditer(pattern, text, re.I):
            found, after, before = match[0], text[match.end():], text[:match.start()]
            letters = "".join(tokens)
            if re.search(r"[a-z]", found) and found == found.lower():
                continue
            if len(letters) == 2 and letters.isascii() and found != found.upper():
                continue
            if tokens in _OTHER_AFTER and re.match(_OTHER_AFTER[tokens], after, re.I):
                continue
            if tokens in _OTHER_BEFORE and re.search(_OTHER_BEFORE[tokens], before, re.I):
                continue
            if letters in _GROUPS and _AFFILIATE.match(after):
                continue
            if letters in _COMMON_WORDS and not (
                    _LEGAL_AFTER.match(after) or (not before.strip() and _CORPORATE_VERB.match(after))
                    or re.search(rf"(?:\$|\(|(?:NYSE|NASDAQ)\s*:\s*){re.escape(ticker)}\b", text)):
                continue
            return match
    return None


def query_name(market: str, member: dict, session_date: str) -> str:
    """Return the search term: the US ticker, or the Korean press or listed name."""
    if market == "US":
        return str(member.get("ticker") or "")
    entry = _dated(market, member, session_date)
    return entry[3] if entry and entry[3] else str(member.get("name") or "").strip()


# --- Topics --------------------------------------------------------------

def _re(pattern: str):
    return re.compile(pattern, re.I)


_NOTICE = _re(r"\blaw (?:firm|offices?)\b|\b(?:investor|shareholder) (?:alert|notice|reminder)|\blead plaintiff\b|"
              r"(?:reminds|encourages|urges) .{0,40}(?:investors|shareholders)")
_ROUNDUP = _re(r"\bstocks (?:to watch|making|moving)|\b(?:biggest|top|premarket|midday|after-hours) (?:stock )?movers\b|"
               r"\b(?:market|week|day|morning|weekly|daily) (?:wrap|recap|brief(?:ing)?|roundup|in review)\b|\broundup\b|"
               r"주요 ?공시|공시 ?(?:요약|모음)|시황|증시 ?(?:요약|브리핑)|뉴스 ?브리핑|모닝 ?브리핑|관련주|수혜주|주간 ?(?:추천|이슈)")
_LIST = re.compile(r"(?:\b[A-Z][\w.&-]*, ){2,}(?:and )?[A-Z]|(?:[0-9A-Za-z가-힣][0-9A-Za-z가-힣 ]{0,14}·){2,}")
_PEERS = _re(
    r"\b(?:nvidia|microsoft|apple|amazon|google|alphabet|meta|tesla|intel|amd|broadcom|oracle|ibm|arista|juniper|hpe|"
    r"hewlett packard|dell|sysco|micron|netflix|palantir|salesforce|qualcomm|walmart|ford|gm|boeing)\b|"
    r"삼성전자|삼성 ?sds|sk ?하이닉스|sk ?텔레콤|sk ?ax|lg ?전자|lg ?화학|lg ?에너지솔루션|lg ?유플러스|lg ?이노텍|"
    r"현대차|기아|네이버|naver|카카오|포스코 ?dx|현대 ?오토에버|(?<![a-z])kt(?![a-z])")
# The estimate that a result is compared with is not somebody's opinion of the result.
_COMPARED = _re(r"analysts?'?s? (?:estimates?|expectations|forecasts?)|(?:시장 ?)?(?:예상|전망|기대|추정)치?(?:를|을)? ?"
                r"(?=상회|하회|웃|밑돌|뛰어넘|부합)|컨센서스(?:를|을)? ?(?=상회|하회|웃|밑돌|뛰어넘|부합)")
_OPINION = _re(
    r"\banalysts?\b|\bprice targets?\b|\b(?:up|down)grade[sd]?\b(?!.{0,25}(?:software|network|router|system))|"
    r"\b(?:over|under)weight\b|\boutperform\b|\b(?:buy|hold|sell) rating\b|^opinion\b|\bshould (?:you|investors)\b|"
    r"\bstocks? to (?:buy|own|sell)\b|\bbuy (?:now|the dip)\b|\ba buy\b|\bbetter buy\b|\btop picks?\b|\bwhat to expect\b|"
    r"\bpreview\b|\b(?:under|over)valued\b|\b(?:bull|bear) case\b|\bcramer\b|\bprediction|"
    r"목표 ?주?가|투자 ?의견|매수 ?의견|증권가|애널리스트|\[?(?:칼럼|기고|사설|기자수첩)|프리뷰|저평가|고평가|"
    r"[-–—]\s*\S{1,8}(?:증권|투자)\s*$|^\S{1,8}증권[,:]?\s*[\"“']")
_SPECULATIVE = _re(
    r"\b(?:could|might|likely|expected to|poised|predicts?)\b|\bmay (?:beat|post|report|raise|cut|acquire|buy|win|be|see|face)\b|"
    r"\boutlook (?:for|ahead)\b|\?\s*$|전망|예상|기대|추정|관측|예고|목표|할 ?듯|가능성")
_SCHEDULE = _re(r"\b(?:to|will) (?:report|announce|release|host|hold|discuss)\b|\bsets? (?:the )?date\b|\bconference call\b|"
                r"\bearnings date\b|\bahead of (?:its )?(?:earnings|results)\b|(?<!to )\bdate\b|\btiming\b|\bschedul\w+|\bwebcast\b|"
                r"발표 ?(?:예정|일정)|앞두고|기업설명회|컨퍼런스콜")
_HOLDER = _re(r"(?:shares|stock|stake|position|holdings?)(?: \w+)? (?:of|in)\s+(?:the\s+)?$|"
              r"\b(?:insider|director|fund|advisors?|capital|wealth|llc|lp)\b.{0,60}\b(?:buys|sells|acquires|purchases|trims)\b")
_HOLDER_AFTER = _re(r".{0,40}\bshares (?:are |were )?(?:sold|bought|acquired|purchased) by\b|.{0,40}\bstock (?:position|holdings)\b")
_NOT_SUBJECT_AFTER = _re(r"(?:'s)?[\s-]*(?:rivals?|competitors?|suppliers?|customers?|partners?|alum\w*|veteran|backed|출신)\b|"
                         r"(?:을|를)?\s*(?:제치고|꺾고|누르고|따돌리고)|\s*출신")
_NOT_SUBJECT_BEFORE = _re(r"(?:\b(?:former|ex|beats out|edges out|ousts)|[전前])[\s-]+$")

_MONEY_KR = r"[0-9][0-9,.]{0,20}\s?[조억]"
_TOPICS = (
    ("lawsuit", _re(
        r"\b(?:lawsuits?|sues?|sued|suing|litigation|class action|jury|verdict|judge)\b|(?<!follow )(?<!follows )\bsuit\b|"
        r"\b(?:appeals|federal|supreme|district|high) court\b|\bpatent (?:infring\w*|trial|case)|"
        r"\bsettles?\b.{0,40}\b(?:claims|charges|case|dispute)\b|소송|피소|제소|고소|고발|가처분|승소|패소|특허 ?침해|기소")),
    ("recall", _re(
        r"\b(?:product|voluntary|safety|vehicle) recall\b|\brecall of\b|"
        r"\brecall(?:s|ed|ing)\s+(?:(?:about|over|nearly|some|more than|almost)\s+)?(?:[0-9]|all\b|certain\b|[a-z -]{1,30}\b(?:over|due to)\b)|"
        r"리콜|자발적 ?회수|회수 ?조치")),
    ("deal", _re(
        r"\b(?:acquires?|acquired|acquiring|acquisitions?|mergers?|merges?|takeover|divests?|divestiture|spin-?off)\b|"
        r"\b(?:buys|bought)\b(?! back)|\b(?:agree[sd]?|set|plans?|deal|offers?|talks) to (?:buy|sell)\b(?! back)|"
        r"\bsells?\b.{0,40}\b(?:unit|business|division)\b|인수(?!인계|위)|합병|매각|지분 ?(?:취득|매입|투자)")),
    ("contract", _re(
        r"\b(?:wins?|won|awarded|secures?|secured|signs?|signed|lands?|landed|inks?|inked|bags|terminat\w+|cancel\w*|"
        r"extends?|renews?|loses?|lost)\b.{0,70}\b(?:contracts?|orders?|deals?|agreements?)\b|\bcontract (?:award|win|with)\b|"
        r"수주(?!전|\s*(?:잔고|경쟁|목표|기대|전망|가능|추진))|계약(?!직|서| ?관리)|낙찰|사업자?로? ?선정")),
)
_METRIC = _re(r"\b(?:earnings|profits?|revenues?|sales|eps|net income|net loss|financial results)\b|"
              r"영업이익|영업손실|순이익|순손실|매출|실적|어닝|흑자|적자")
_RESULT = _re(
    r"\b(?:reports|reported|posts|posted|delivers|beats?|miss(?:es|ed)?|tops|topped|surpass\w*|exceed\w*|rises?|rose|"
    r"falls?|fell|jump\w*|climb\w*|drop\w*|gr[eo]ws?|declin\w+|slump\w*|surg\w+|soars?|doubl\w+|swings?|restat\w+)\b|"
    r"기록|달성|증가|감소|급증|급감|상회|하회|웃돌|밑돌|전환|역대|사상|최대|서프라이즈|쇼크|발표|늘|줄|돌파|개선|부진|부합|정정|"
    + _MONEY_KR + r"|[0-9]\s*%|[↑↓]")
_PERIOD_RESULTS = _re(r"\b(?:q[1-4]|(?:first|second|third|fourth)[- ]quarter|quarterly|full[- ]year|annual)\b.{0,30}\bresults\b")
_ANNOUNCED = _re(r"\b(?:announces|announced|releases|released)\b.{0,50}\b(?:earnings(?! guidance)|"
                 r"(?:financial|operating|quarterly|quarter|q[1-4]|full[- ]year|annual) results)\b")
# Completed releases only: the issuer leads its clause, and nothing says later, trial or share price.
_CLAUSE_START = re.compile(r"(?:^|[\]).!?\"”'>|:])\s*$")
_LAUNCH_KR = re.compile(r"출시(?=\s*(?:$|[^\w\s])|했|됐|하며|하고)")
_LAUNCH_EN = _re(
    r"^(?:,?\s+(?:inc|corp|ltd|plc)\.?)?\s*(?:\([^)]{1,30}\)\s*)?(?:(?:has|today|officially|formally|just|also)\s+)*"
    r"(?:launch|releas|unveil|introduc|debut)(?:es|ed|s)\b.{0,80}\b(?:products?|services?|platforms?|software|solutions?|"
    r"tools?|suite|apps?|switch(?:es)?|routers?|chips?|processors?|devices?|models?|systems?|servers?|appliances?|"
    r"firewalls?|assistants?|agents?|cameras?|phones?|laptops?|headsets?)\b")
_NOT_LAUNCH = _re(
    r"\b(?:investigations?|probe|inquiry|review|campaign|contest|program(?:me)?|initiative|fund|foundation|offering|ipo|"
    r"buyback|tender|bid|search|reports?|survey|study|strategy|plans?|roadmap|concept|prototype|beta|preview|awards?|"
    r"updates?|patch(?:es)?|fix(?:es)?|advisory|upcoming|coming|soon|next (?:year|month|quarter)|shares|stock)\b|"
    r"주가|급등|급락|강세|약세|상한가|공모|상장|수상|시상|보고서|이벤트|캠페인|사전 ?예약|베타|체험판|시제품|"
    r"협력사|경쟁사|자회사|고객사|파트너사|"
    r"(?:내년|내달|다음 ?달|연내|상반기|하반기|오는|곧|[0-9]월|[1-4]분기)[^,.]{0,20}출시")
_GUIDANCE = _re(
    r"\b(?:rais\w+|lifts?|lifted|boosts?|boosted|hikes?|cuts?|lowers?|lowered|slash\w*|trims?|reaffirms?|maintains?|"
    r"withdraws?|issues|narrows?|reiterates?)\b.{0,50}\b(?:guidance|outlook|forecasts?)\b|"
    r"\b(?:forecasts|sees|guides|projects)\b.{0,50}\b(?:revenue|sales|profit|earnings)\b|"
    r"\b(?:guidance|outlook|forecast) (?:tops|beats|misses|disappoints|falls short)\b|"
    r"가이던스|(?:매출|영업이익|실적) ?목표.{0,12}(?:상향|하향|제시)")


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<!\bInc\.)(?<!\bCorp\.)(?<!\bCo\.)(?<!\bLtd\.)(?<!\bU\.S\.)(?<=[.!?])\s+|\n+", text)


def _topic(text: str, mention) -> str:
    before, after = text[:mention.start()], text[mention.end():]
    around = before + " " * len(mention[0]) + after
    peers = list(_PEERS.finditer(around))
    if _NOTICE.search(text) or _ROUNDUP.search(text) or _LIST.search(text) \
            or len({p[0].casefold() for p in peers}) >= 2:
        return "other"
    claim = _COMPARED.sub("", around)
    if _OPINION.search(claim):
        return "opinion"
    if (_HOLDER.search(before) or _HOLDER_AFTER.match(after)
            or _NOT_SUBJECT_AFTER.match(after) or _NOT_SUBJECT_BEFORE.search(before)):
        return "other"
    speculative = _SPECULATIVE.search(claim)
    for topic, pattern in _TOPICS:
        if found := pattern.search(around):
            # A stated contract may still end in a hopeful clause; an English "could" may not.
            if speculative and (speculative[0].isascii() or speculative.start() < found.start()):
                return "other"
            return topic if topic != "recall" or _owns(around, mention, found, peers) else "other"
    metric = _METRIC.search(around) or _PERIOD_RESULTS.search(around)
    guidance = _GUIDANCE.search(around)
    if guidance and not _owns(around, mention, guidance, peers):
        guidance = None
    result = _RESULT.search(around) or _ANNOUNCED.search(around)
    if metric and result and not (guidance and guidance.start() <= result.start() and guidance.end() >= metric.start()):
        if _SCHEDULE.search(around) and not re.search(r"\b(?:report|post)(?:s|ed)\b", around, re.I):
            return "other"
        if speculative:
            return "opinion"
        return "earnings" if _owns(around, mention, metric, peers) else "other"
    if guidance:
        return "opinion" if speculative and "목표" not in speculative[0] else "guidance"
    if speculative and metric:
        return "opinion"
    launch = _LAUNCH_KR.search(around, mention.end()) or _LAUNCH_EN.match(after)
    if (launch and _CLAUSE_START.search(before) and not _NOT_LAUNCH.search(around)
            and not (speculative and (speculative[0].isascii() or speculative.start() < launch.start()))
            and not any(before.strip() or p.start() < mention.end() + launch.end() for p in peers)):
        return "launch"
    return "other"


def _owns(text: str, mention, found, peers) -> bool:
    """Tell whether a result, forecast or recall can belong to the issuer and not to a peer."""
    if any(p.start() < found.end() for p in peers):
        return False
    if re.search(r"[가-힣]", text):
        return True
    between = text[mention.end():found.start()]
    return mention.start() <= found.start() and not re.search(
        r"\b(?:after|as|on|following|amid)\s+[A-Z][\w.&-]*(?: [A-Z][\w.&-]*)?'s?\s", between)


# --- Events --------------------------------------------------------------

_QUARTER = _re(r"\bq([1-4])\b|\b([1-4])q\b|([1-4]) ?분기|\b(first|second|third|fourth|1st|2nd|3rd|4th)[- ](?:fiscal[- ])?quarter")
_ORDINAL = {"first": "1", "second": "2", "third": "3", "fourth": "4", "1st": "1", "2nd": "2", "3rd": "3", "4th": "4"}
_ANNUAL = _re(r"\b(?:full[- ]year|annual|fiscal[- ]year)\b|연간|올해")
_YEAR = re.compile(r"(?<![0-9])(20[0-9]{2})(?=년|\b)(?!\s*(?:억|조|만|원))")
_NUM = r"(?<![0-9,.])([0-9][0-9,]{0,20}(?:\.[0-9]{1,6})?)"
_KR_AMOUNT = re.compile(rf"(?:{_NUM}\s*조)?\s*(?:{_NUM}\s*(천)?\s*억)?\s*(원|달러)?")
_EN_AMOUNT = _re(rf"(us\$|\$|₩)?\s?{_NUM}\s?(trillion|billion|million|tn|bn|mn|[tbm])?\b(?:[- ]?(won|krw|dollars?|usd)\b)?")
_UNITS = {"t": 1e12, "b": 1e9, "m": 1e6}
_COUNT = re.compile(rf"{_NUM}\s*(만)?(?![0-9,]{{0,20}}\s*(?:%|조|억))")
_STAGES = {
    "end": _re(r"\b(?:terminat\w+|cancel\w*|scraps?|scrapped|abandon\w*|calls? off|withdraw\w*)\b|해지|취소|철회|무산|파기|중단"),
    "deny": _re(r"\b(?:deny|denies|denied)\b|부인"),
    "amend": _re(r"\b(?:amend\w*|expands?|extend\w*|renew\w*|restat\w*)\b|정정|변경|연장|증액|감액"),
}
_TOPIC_STAGES = {
    "deal": {"close": _re(r"\b(?:complet\w+|clos(?:es|ed)|finaliz\w+)\b|완료|마무리"),
             "talks": _re(r"\bin talks\b|\b(?:considers?|considering|explor\w+)\b|검토|추진|협상")},
    "lawsuit": {"settle": _re(r"\bsettl\w+\b|합의"), "dismiss": _re(r"\b(?:dismiss\w*|toss\w*)\b|기각|각하"),
                "ruling": _re(r"\b(?:verdict|rul(?:es|ed|ing)|jury|wins?|won|loses?)\b|판결|승소|패소")},
}
_UP = _re(r"\b(?:rais\w+|lift\w*|boost\w*|hik\w+|upgrad\w+)\b|상향")
_DOWN = _re(r"\b(?:cuts?|lower\w*|slash\w*|trim\w*|downgrad\w+)\b|하향")
_SUBJECT = _re(r"([0-9a-z가-힣]+) (?:sues|sued|files)\b")

_CANON = {"인공지능": "ai", "클라우드": "cloud", "데이터센터": "datacenter", "보안": "security", "cybersecurity": "security",
          "공공": "public", "government": "public", "금융": "finance", "financial": "finance", "국방": "defense",
          "물류": "logistics", "스마트팩토리": "smartfactory", "network": "networking", "로봇": "robot", "robots": "robot"}
# Subject areas: they can tell two contracts apart but never prove that two articles agree.
_AREAS = {"ai", "cloud", "datacenter", "security", "public", "finance", "defense", "logistics", "smartfactory",
          "networking", "software", "robot", "erp"}
_FILLER = set("""
a an the and or of to in on at by for from with as is its it be has have after over into amid up new says said will
inc corp corporation co company companies ltd plc firm maker giant startup tech technology group systems shares stock
million billion trillion bn mn tn won dollar dollars usd krw worth valued about nearly more than cash all
contract contracts order orders deal deals agreement award awarded win wins won sign signs signed secure secures
secured land lands landed ink inks inked multiyear major large big
acquire acquires acquired acquiring acquisition buy buys bought buying purchase merger merge takeover agree agrees agreed
complete completes completed close closes closed talks considers considering plan plans set announce announces announced
sue sues sued lawsuit lawsuits suit court judge jury verdict file files filed claim claims case settle settles settled
alleging alleges faces face against dismiss dismisses dismissed rules ruling
recall recalls recalled recalling units due issue safety product products
earnings profit profits revenue sales results result eps quarter quarterly fiscal year annual full first second third
fourth report reports reported post posts posted beat beats miss misses top tops estimates expectations forecast forecasts
guidance outlook sees above below raise raises raised lift lifts boost boosts hike hikes cut cuts lower lowers trim trims slash slashes
rise rises rose fall falls fell jump jumps strong record analyst analysts price target targets rating upgrade upgrades
downgrade downgrades terminate terminates terminated cancel cancels
규모 수주 계약 공급계약 공급 체결 사업 구축 따내 따냈다 확보 선정 대형 신규 단독 속보 종합 공시 원 억원 조원 달러 약 총 및 위해
인수 합병 매각 지분 취득 완료 추진 검토 결정 소송 제기 피소 제소 특허 침해 판결 합의 리콜 실시 회수 영업이익 매출 순이익 실적
분기 전년 대비 증가 감소 기록 발표 역대 최대 사상 달성 연간 올해 가이던스 상향 하향 제시 해지 취소 특징주 강세 급등 목표가 목표주가
""".split())
# Words in any launch headline. They say nothing about which product it was.
_LAUNCH_FILLER = set("""
launch launches launched release releases released unveil unveils unveiled introduce introduces introduced debuts
service services platform platforms solution solutions tool tools ai software next generation customers business market
출시 출시했 공개 선보여 솔루션 제품 신제품 서비스 플랫폼 시장 공략 시대 전용 확대 본격 정식 차세대 새 맞춤형 기반 강화 나서 나선다
""".split())
_PRODUCT = re.compile(r"['\"“<]([^'\"“”<>\n]{2,40})['\"”>](?:\([^)]{0,60}\))?\s*(?:을|를)?\s*(?:정식 ?)?(?:출시|공개|선보)")
_MODEL = re.compile(r"(?<![0-9a-z.,])[a-z]*[0-9][0-9a-z.]*(?!\s*(?:%|종|개|배|만|일|월|년|new\b|products\b))")
_TAIL = re.compile(r"(?:에서|으로|에게|은|는|이|가|을|를|의|에|와|과|도|로)$")


def _digest(value, size: int) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()[:size]


def _number(text: str) -> float:
    return float(text.replace(",", "") or 0)


def _amounts(text: str) -> tuple[set, str]:
    """Return money amounts as (currency, value) and the text without them."""
    found = set()

    def korean(match):
        if not (match[1] or match[2]):
            return match[0]
        value = _number(match[1] or "0") * 1e12 + _number(match[2] or "0") * (1e11 if match[3] else 1e8)
        found.add(("usd" if match[4] == "달러" else "krw", value))
        return " "

    def english(match):
        sign, number, unit, word = match.groups()
        if not (sign or word):
            return match[0]
        krw = sign == "₩" or (word or "").casefold() in {"won", "krw"}
        found.add(("krw" if krw else "usd", _number(number) * _UNITS.get((unit or "")[:1].casefold(), 1)))
        return " "

    return found, _EN_AMOUNT.sub(english, _KR_AMOUNT.sub(korean, text))


def _facts(text: str, topic: str, own: set[str], excerpt: str = "") -> dict:
    """Extract what can tell two events of one topic apart. ``own`` holds digests of name tokens."""
    amounts, rest = _amounts(text)
    if topic == "recall":
        amounts |= {("units", _number(n) * (1e4 if ten else 1)) for n, ten in _COUNT.findall(rest)
                    if _number(n) * (1e4 if ten else 1) >= 100 and not _YEAR.fullmatch(n)}
    periods = {next(_ORDINAL.get(g.casefold(), g) for g in m.groups() if g) for m in _QUARTER.finditer(rest)}
    if _ANNUAL.search(rest):
        periods.add("FY")
    years = set(_YEAR.findall(rest))
    stages = {name for name, pattern in (_STAGES | _TOPIC_STAGES.get(topic, {})).items() if pattern.search(rest)}
    rest = _YEAR.sub(" ", _QUARTER.sub(" ", rest)).casefold()
    words = set()
    models = set(_MODEL.findall(rest)) if topic == "launch" else set()
    for word in re.findall(r"[a-z]+|[0-9]+(?:\.[0-9]+)?[가-힣]*|[가-힣]+", re.sub(r"'s\b", "", rest)):
        if len(word) > 2 and re.search(r"[가-힣]$", word) and word not in _CANON and word not in _FILLER:
            word = _TAIL.sub("", word)
        word = _CANON.get(word.removesuffix("용"), word)
        if len(word) > 1 and word not in _FILLER and _digest(word, 4) not in own:
            words.add(word)
    products = set()
    if topic == "launch":
        words, stages = words - _LAUNCH_FILLER, set()
        # The headline often leaves out the product's name and the excerpt quotes it.
        for name in _PRODUCT.findall(f"{text}\n{excerpt}"):
            products |= {w for w in re.findall(r"[0-9a-z가-힣.]+", name.casefold())
                         if w not in {"for", "포"} and _digest(w, 4) not in own}
    subject = _SUBJECT.search(rest) if topic == "lawsuit" else None
    return {
        "amounts": amounts, "periods": periods, "years": years, "stages": stages,
        "way": {n for n, p in (("up", _UP), ("down", _DOWN)) if p.search(text)} if topic in {"guidance", "opinion"} else set(),
        "areas": words & _AREAS, "words": words - _AREAS, "products": products, "models": models,
        # Whether the issuer or the other party went to court.
        "plaintiff": {_digest(subject[1], 4) in own} if subject else set(),
    }


def _distinct(facts: dict) -> bool:
    return any(facts[key] for key in ("amounts", "periods", "areas", "words"))


def _group(text: str, snippet: str, topic: str, names) -> str:
    """Key an event. The suffix lets ``same_event`` ignore the issuer's own name."""
    tokens = {part for name in names for part in (*name, *re.findall(r"[a-z]+|[0-9]+|[가-힣]+", "".join(name)))}
    own = sorted({_digest(token, 4) for token in tokens})[:MAX_NAMES]
    return _event_key(text, snippet, topic, set(own)) + "-" + "".join(own)


def _event_key(text: str, snippet: str, topic: str, own: set[str]) -> str:
    facts = _facts(text, topic, own, snippet)
    if topic == "earnings" and facts["periods"]:
        key = [facts["periods"], facts["years"], facts["stages"]]
    else:
        key = list(facts.values())
        if not _distinct(facts):
            key.append(_facts(snippet, topic, own)["amounts"])
    return _digest([topic, *(sorted(part) for part in key)], 12)


def classify(market: str, member: dict, session_date: str, article: dict) -> dict | None:
    """Triage one normalized article for one issuer, or return None when it is not named."""
    names = _names(market, member, session_date)
    ticker = str(member.get("ticker") or "")
    title, snippet = _text(article.get("title"), TITLE_CHARS), _text(article.get("snippet"), SNIPPET_CHARS)
    text, match = title, "title"
    mention = _find(title, names, ticker)
    if mention:
        topic = _topic(title, mention)
    else:
        match = "snippet"
        for text in _sentences(snippet):
            if mention := _find(text, names, ticker):
                break
        else:
            return None
        topic = _topic(text, mention)
        # A roundup or a column stays one, whatever its excerpt says about the issuer.
        if _ROUNDUP.search(title) or _LIST.search(title) or _NOTICE.search(title):
            topic = "other"
        elif _OPINION.search(_COMPARED.sub("", title)):
            topic = "opinion"
    return {"match": match, "topic": topic, "group": _group(text, snippet, topic, names)}


def _overlap(left: set[str], right: set[str]) -> int:
    """Count shared words. Korean compounds may extend each other: 국방 and 국방부."""
    def same(a, b):
        return a == b or (min(len(a), len(b)) >= 2 and "가" <= a[0] <= "힣" and (a.startswith(b) or b.startswith(a)))
    small, large = sorted((left, right), key=lambda words: (len(words), sorted(words)))
    return sum(any(same(a, b) for b in large) for a in small)


def _same_amount(left: set, right: set) -> bool:
    return any(a[0] == b[0] and abs(a[1] - b[1]) <= 0.02 * max(a[1], b[1]) for a in left for b in right)


def same_event(a: dict, b: dict) -> bool:
    """Tell whether two classified articles about one issuer report the same event."""
    if a.get("url_key") and a.get("url_key") == b.get("url_key"):
        return True
    topic, borrowed = a["topic"], None
    if topic != b["topic"]:
        # A market roundup is "other" even when its excerpt reports the other article's event.
        borrowed = next((i for i, j in ((a, b), (b, a)) if i["topic"] == "other" and i["match"] == "snippet"
                         and j["topic"] in dict(_TOPICS)), None)
        if borrowed is None:
            return False
        topic = b["topic"] if borrowed is a else topic
    facts = []
    for item in (a, b):
        key, _, suffix = item["group"].partition("-")
        own = {suffix[i:i + 4] for i in range(0, len(suffix), 4)}
        snippet = _text(item.get("snippet"), SNIPPET_CHARS)
        text = _text(item.get("title"), TITLE_CHARS)
        if item["match"] != "title":
            # The sentence that classify used. The rest of the excerpt can be other companies' news.
            text = next((t for t in _sentences(snippet)[:MAX_SENTENCES] if _event_key(t, snippet, item["topic"], own) == key), snippet)
        if item is borrowed and not dict(_TOPICS)[topic].search(text):
            return False
        fact = _facts(text, topic, own, snippet)
        # "Signs a supply contract" alone can describe two contracts. The excerpt may tell.
        if not _distinct(fact):
            fact["amounts"] = _facts(snippet, topic, own)["amounts"]
        facts.append(fact)
    x, y = facts

    def conflict(key):
        return bool(x[key] and y[key] and not x[key] & y[key])

    amount = _same_amount(x["amounts"], y["amounts"])
    if x["stages"] != y["stages"] or any(map(conflict, ("periods", "years", "way", "plaintiff", "models"))):
        return False
    # One results story may quote revenue and the next one profit.
    if topic != "earnings" and x["amounts"] and y["amounts"] and not amount:
        return False
    if borrowed and not (amount and _overlap(x["words"], y["words"])):
        return False
    if topic == "contract" and conflict("areas"):
        return False
    if topic == "launch":
        for key in ("products", "areas"):
            # Two names of one brand, or two fields of use, are two products.
            if x[key] and y[key] and not (x[key] <= y[key] or y[key] <= x[key]):
                return False
            if key == "products" and x[key] and y[key]:
                return True
    if a["group"] == b["group"] or (a.get("title_key") and a.get("title_key") == b.get("title_key")):
        return True
    shared = _overlap(x["words"], y["words"])
    smaller = min(len(x["words"]), len(y["words"]))
    if topic == "earnings":
        return bool(x["periods"] & y["periods"]) or amount or (shared >= 2 and shared * 2 >= smaller)
    if topic == "guidance":
        return bool(x["way"] & y["way"]) or amount
    if topic == "launch":
        # Unnamed products agree on two fields of use ("robot security") or on nearly every word.
        return len(x["areas"] & y["areas"]) >= 2 or (shared * 3 >= smaller * 2 and shared >= 2) or (
            bool(shared) and x["words"] == y["words"])
    if topic in {"other", "opinion"}:
        union = len(x["words"] | x["areas"]) + len(y["words"] | y["areas"])
        common = shared + len(x["areas"] & y["areas"])
        return common >= 2 and common / (union - common) >= 0.6
    if shared:
        return shared * 2 >= smaller
    return amount and not smaller
