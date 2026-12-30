"""Issuer matching, triage and duplicate detection for candidate news. No network, database or model."""

from datetime import datetime, timedelta, timezone
from itertools import combinations, count

import pytest

from pipeline import swing_news
from pipeline.swing_news_match import classify, query_name, same_event

DAY = "2026-12-30"
IDS = count()
CISCO = {"ticker": "CSCO", "name": "Cisco Systems, Inc.", "aliases": ["CISCO SYSTEMS, INC.", "CSCO"],
         "issuer_id": "0000858877", "instrument_id": "US:5f1d", "board": "NASDAQ"}
LGCNS = {"ticker": "064400", "name": "LG씨엔에스", "aliases": ["LG씨엔에스"], "issuer_id": "KR7064400005",
         "instrument_id": "KRX:KR7064400005", "board": "KOSPI"}
LG = {"ticker": "003550", "name": "LG", "aliases": ["LG"], "issuer_id": "KR7003550001", "board": "KOSPI"}
SYSCO = {"ticker": "SYY", "name": "Sysco Corporation", "aliases": [], "issuer_id": "96021", "board": "NYSE"}
ROBO = {"ticker": "999990", "name": "가온보안", "aliases": [], "issuer_id": "KR7999990001", "board": "KOSDAQ"}
TARGET = {"ticker": "TGT", "name": "Target Corporation", "aliases": [], "issuer_id": "27419", "board": "NYSE"}


def news(title, snippet="", url=None):
    seen = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    win = swing_news.Window(DAY, seen - timedelta(days=1), seen + timedelta(hours=1))
    url = url or f"https://example.com/{next(IDS)}"
    item = {"title": title, "snippet": snippet, "url": url, "source": "Wire",
            "date": (seen - timedelta(hours=2)).isoformat()}
    return swing_news._examine("US", item, seen, win)


def triage(member, title, snippet="", day=DAY):
    market = "KRX" if member["ticker"].isdigit() else "US"
    return classify(market, member, day, news(title, snippet))


def topic(member, title, snippet=""):
    result = triage(member, title, snippet)
    return result and result["topic"]


def same(member, first, second):
    """Classify two (title, snippet) pairs and compare them in both orders."""
    pair = []
    for text in (first, second):
        title, snippet = (text, "") if isinstance(text, str) else text
        article = news(title, snippet)
        pair.append({**article, **classify("KRX" if member["ticker"].isdigit() else "US", member, DAY, article)})
    answer = same_event(*pair)
    assert same_event(*reversed(pair)) is answer
    return answer


def test_query_name_uses_the_verified_press_name():
    assert query_name("KRX", LGCNS, DAY) == "LG CNS"
    assert query_name("KRX", LGCNS, "2026-12-29") == "LG씨엔에스"
    assert query_name("KRX", {**LGCNS, "issuer_id": "KR7000000000"}, DAY) == "LG씨엔에스"
    assert query_name("KRX", LG, DAY) == "LG"
    assert query_name("US", CISCO, DAY) == "CSCO"


@pytest.mark.parametrize("change", [{}, {"issuer_id": "858877"}, {"instrument_id": "US:another"}])
def test_dated_alias_follows_the_issuer(change):
    assert triage({**CISCO, **change}, "Cisco names a new finance chief")["match"] == "title"


@pytest.mark.parametrize("change", [
    {"issuer_id": "96021"}, {"issuer_id": None}, {"board": "NYSE"}, {"ticker": "CSCOX"},
    {"name": "Cisco Holdings of Ohio", "aliases": []},
])
def test_dated_alias_needs_the_whole_identity(change):
    assert triage({**CISCO, **change}, "Cisco names a new finance chief") is None


def test_dated_alias_is_not_backdated():
    assert triage(CISCO, "Cisco names a new finance chief", day="2026-12-29") is None
    assert triage(CISCO, "Cisco Systems names a new finance chief", day="2026-12-29")
    assert triage(LGCNS, "LG CNS, 새 대표 선임", day="2026-12-29") is None
    assert triage(LGCNS, "LG씨엔에스, 새 대표 선임", day="2026-12-29")


@pytest.mark.parametrize("title", [
    "LG CNS가 새 대표를 선임했다", "LG CNS는 조직을 개편했다", "금융권, LG CNS와의 협력 확대", "LGCNS 조직 개편",
    "LG씨엔에스의 새 조직", "LG 씨엔에스, 조직 개편", "엘지씨엔에스 조직 개편",
])
def test_korean_spellings_and_particles(title):
    assert triage(LGCNS, title)["match"] == "title"


@pytest.mark.parametrize("member,title", [
    (CISCO, "Sysco raises its food distribution outlook"),
    (CISCO, "The Cisco Kid returns to television"),
    (CISCO, "Cisco Kids charity opens a playground"),
    (CISCO, "Fire crews called to Cisco, Texas"),
    (CISCO, "San Francisco approves a new budget"),
    (CISCO, "San Cisco announces a tour"),
    (CISCO, "Nevada official Cisco Aguilar speaks on elections"),
    (CISCO, "CSCO climbs in early trading"),
    (SYSCO, "Cisco raises its outlook"),
    (LGCNS, "LG전자, 새 가전 공개"),
    (LGCNS, "LG, 인사 단행"),
    (LGCNS, "LG CNSX 공개 행사"),
    (LGCNS, "SLG CNS, 새 대표 선임"),
    (LGCNS, "S&LG CNS, 새 대표 선임"),
    (LGCNS, "K-LG CNS, 새 대표 선임"),
    (LG, "LG CNS, 1200억원 규모 공급계약 체결"),
    (LG, "LG 전자, 새 가전 공개"),
    (LG, "LG에너지솔루션 새 공장 가동"),
    (TARGET, "Morgan Stanley Raises Price Target on Nike"),
])
def test_other_names_do_not_match(member, title):
    assert triage(member, title) is None


def test_neighbouring_names_do_not_hide_a_real_one():
    assert triage(CISCO, "Cisco, Texas Instruments climb in early trading")
    assert triage(LG, "LG, 자사주 소각 결정")
    assert triage(LG, "LG CNS 상장 이후 LG가 지분을 유지했다")
    assert topic(TARGET, "Target raises full-year outlook") == "guidance"
    assert topic(TARGET, "Holiday sales at Target (NYSE: TGT) in focus") is not None


def test_output_keys_and_title_before_snippet():
    result = triage(CISCO, "Cisco names a new finance chief", "Cisco sues Arista.")
    assert set(result) == {"match", "topic", "group"}
    assert (result["match"], result["topic"]) == ("title", "other")
    result = triage(CISCO, "Networking supplier expands", "Shares were flat. Cisco Systems, Inc. sues Arista over patents.")
    assert (result["match"], result["topic"]) == ("snippet", "lawsuit")
    # The other sentence's lawsuit is not about the issuer.
    assert topic(CISCO, "Networking news", "Acme sues Globex. Cisco opened an office.") == "other"
    assert triage(CISCO, "Networking news", "Nobody is named here.") is None
    assert classify("US", CISCO, DAY, {"title": None, "snippet": None}) is None


@pytest.mark.parametrize("member,title,expected", [
    (CISCO, "Cisco reports first-quarter revenue of $14.9 billion", "earnings"),
    (CISCO, "Cisco beats analysts' estimates for quarterly profit", "earnings"),
    (CISCO, "Cisco Q1 earnings beat, raises guidance", "earnings"),
    (CISCO, "Cisco raises full-year outlook", "guidance"),
    (CISCO, "Cisco forecasts second-quarter revenue above estimates", "guidance"),
    (CISCO, "Cisco Outlook Tops Estimates on AI Orders", "guidance"),
    (CISCO, "Cisco wins $500 million Army contract", "contract"),
    (CISCO, "Cisco to acquire Splunk for $28 billion", "deal"),
    (CISCO, "Arista sues Cisco over patents", "lawsuit"),
    (CISCO, "Cisco recalls 12,000 power adapters", "recall"),
    (CISCO, "Cisco announces quarterly earnings", "earnings"),
    (CISCO, "Cisco announces Q1 financial results", "earnings"),
    (CISCO, "Cisco releases first-quarter results", "earnings"),
    (CISCO, "Cisco launches Hypershield security platform", "launch"),
    (CISCO, "Cisco Systems, Inc. (NASDAQ: CSCO) unveils new campus switches", "launch"),
    (ROBO, "가온보안, 창고 드론 보안 솔루션 출시", "launch"),
    (ROBO, "드론도 해킹 막는다…가온보안, 전용 제품 출시", "launch"),
    (ROBO, "가온보안, 계약서 관리 서비스 출시…성장 기대", "launch"),
    (CISCO, "Cisco expands its Bangalore office", "other"),
    (LGCNS, "LG CNS, 1200억원 규모 공급계약 체결", "contract"),
    (LGCNS, "LG CNS, 1200억 클라우드 사업 수주…성장 기대", "contract"),
    (LGCNS, "LG CNS 3분기 영업이익 1300억원…전년比 12% 증가", "earnings"),
    (LGCNS, "LG CNS, 3분기 영업이익 시장 전망치 상회", "earnings"),
    (LGCNS, "LG CNS, 연간 매출 가이던스 상향", "guidance"),
    (LGCNS, "LG CNS, 물류로봇 기업 인수", "deal"),
    (LGCNS, "LG CNS, 특허 침해 소송 피소", "lawsuit"),
    (LGCNS, "LG CNS, 결함 장비 리콜 실시", "recall"),
    (LGCNS, "LG CNS, 미래에셋증권 차세대 시스템 구축 계약", "contract"),
])
def test_topics(member, title, expected):
    assert topic(member, title) == expected


@pytest.mark.parametrize("member,title", [
    (CISCO, "Cisco earnings preview: what to expect"),
    (CISCO, "Morgan Stanley raises Cisco price target to $80 after earnings beat"),
    (CISCO, "Is Cisco stock a buy after its acquisition?"),
    (CISCO, "Cisco could beat profit forecasts"),
    (LGCNS, "LG CNS, 4분기 영업이익 2000억원 전망"),
    (LGCNS, "LG CNS 목표가 상향…대형 수주 기대"),
    (LGCNS, "LG CNS, 내년 매출 성장-한투증권"),
])
def test_views_and_previews_are_opinion(member, title):
    assert topic(member, title) == "opinion"


@pytest.mark.parametrize("member,title", [
    (CISCO, "Stocks to watch: Cisco reports quarterly earnings"),
    (CISCO, "Cisco, Nvidia, Oracle beat profit estimates"),
    (CISCO, "Nvidia earnings beat lifts Cisco"),
    (CISCO, "Cisco falls after Nvidia earnings miss"),
    (CISCO, "Cisco to report first-quarter earnings on February 10; shares rise"),
    (CISCO, "Cisco announces date for quarterly earnings"),
    (CISCO, "Cisco announces timing of Q1 financial results"),
    (CISCO, "Cisco announces sales chief departure"),
    (CISCO, "Cisco launches investigation into software flaw"),
    (CISCO, "Cisco releases software update for router flaw"),
    (CISCO, "Cisco to launch a security platform"),
    (CISCO, "Cisco unveils security platform coming next year"),
    (CISCO, "Cisco joins in as Acme launches security platform"),
    (CISCO, "Cisco customer Acme launches security platform"),
    (CISCO, "Cisco shares jump as it launches security platform"),
    (CISCO, "Cisco wins award for new security product"),
    (ROBO, "가온보안, 드론 보안 솔루션 내년 출시"),
    (ROBO, "가온보안, 내년 드론 보안 솔루션 출시"),
    (ROBO, "가온보안, 드론 보안 솔루션 출시 예정"),
    (ROBO, "가온보안 주가 급등…신제품 출시"),
    (ROBO, "다온테크, 가온보안 기술 탑재 제품 출시"),
    (ROBO, "가온보안 자회사, 새 제품 출시"),
    (ROBO, "가온보안, 코스닥 상장 기념 상품 출시"),
    (CISCO, "Cisco CEO recalls early days at the company"),
    (CISCO, "Rosen Law Firm reminds Cisco investors of class action deadline"),
    (CISCO, "Acme Advisors LLC acquires 1,200 shares of Cisco Systems, Inc."),
    (CISCO, "Former Cisco executive sued by Acme"),
    (CISCO, "Cisco rival Extreme wins $90 million contract"),
    (CISCO, "Cisco may acquire a security startup"),
    (LGCNS, "삼성SDS·LG CNS·SK AX, 공공 클라우드 수주"),
    (LGCNS, "삼성SDS, LG CNS 제치고 1200억 사업 수주"),
    (LGCNS, "주요 공시: LG CNS 공급계약 체결"),
])
def test_lists_and_other_subjects_are_not_events(member, title):
    assert topic(member, title) == "other"


@pytest.mark.parametrize("member,first,second", [
    (LGCNS, "LG CNS, 1200억원 규모 국방부 클라우드 계약 체결", "LG씨엔에스, 국방 클라우드 사업 1,200억 수주"),
    (LGCNS, "LG CNS, 1200억원 공급계약 체결", "[공시] 엘지씨엔에스 1,198억원 규모 계약"),
    (LGCNS, "LG CNS 3분기 영업이익 1300억원 기록", "LG씨엔에스, 3분기 매출 1조5000억원…역대 최대"),
    (CISCO, "Cisco to acquire Splunk for $28 billion", "Cisco Systems agrees to buy Splunk in $28bn cash deal"),
    (CISCO, "Cisco to acquire Splunk", "Cisco buys cybersecurity firm Splunk for $28 billion"),
    (CISCO, "Cisco reports Q1 revenue growth", "Cisco beats first-quarter profit estimates"),
    (CISCO, "Cisco raises full-year outlook", "Cisco lifts annual forecast"),
    (CISCO, "Cisco sues Arista over patents", "Cisco files patent lawsuit against Arista"),
    (CISCO, "Cisco names Jane Doe finance chief", "Cisco names Jane Doe as finance chief"),
])
def test_one_event_in_different_words(member, first, second):
    assert same(member, first, second)


@pytest.mark.parametrize("member,first,second", [
    (LGCNS, "LG CNS, 1200억원 공급계약 체결", "LG CNS, 800억원 공급계약 체결"),
    (LGCNS, "LG CNS, 신한은행 AI 계약 체결", "LG CNS, 신한은행 클라우드 계약 체결"),
    (LGCNS, "LG CNS, 1000억 국방부 사업 수주", "LG CNS, 1000억 우체국 사업 수주"),
    (LGCNS, "LG CNS, 1200억원 공급계약 체결", "LG CNS, 1200억원 공급계약 해지"),
    (LGCNS, ("LG CNS, 공급계약 체결", "계약금액은 1200억원이다."), ("LG CNS, 공급계약 체결", "계약금액은 800억원이다.")),
    (CISCO, "Cisco to acquire Splunk", "Cisco to acquire Isovalent"),
    (CISCO, "Cisco to acquire Splunk", "Cisco completes acquisition of Splunk"),
    (CISCO, "Cisco sues Arista over patents", "Arista sues Cisco over patents"),
    (CISCO, "Cisco sues Arista over patents", "Cisco settles patent lawsuit with Arista"),
    (CISCO, "Cisco reports first-quarter profit rise", "Cisco reports fourth-quarter profit rise"),
    (CISCO, "Cisco raises full-year outlook", "Cisco cuts full-year outlook"),
    (CISCO, "Cisco recalls 12,000 adapters", "Cisco recalls 90,000 batteries"),
    (CISCO, "Cisco reports Q1 profit rise", "Cisco wins $500 million Army contract"),
    (CISCO, "Morgan Stanley raises Cisco price target to $80", "Goldman raises Cisco price target to $80"),
    (CISCO, "Cisco opens a Dublin office", "Cisco names a new finance chief"),
])
def test_separate_events_stay_apart(member, first, second):
    assert not same(member, first, second)


REPRINTS = [
    ("가온보안, 무인 배송 시대 로봇 보안 시장 공략…전용 솔루션 'GX for ARM' 출시", ""),
    ("가온보안, 로봇용 보안 제품 출시…이동 경로·AI 모델 변조 차단", "가온보안은 '가온보안 GX 포 ARM'을 출시했다고 밝혔다."),
    ("가온보안, 무인 배송 보안 사업 확대…로봇 전용 보안 솔루션 출시", ""),
    ("가온보안, 로봇 보안 지킨다…전용 솔루션 출시", "보안 솔루션 ‘가온보안 GX for ARM’를 출시했다고 30일 밝혔다."),
    ("가온보안, 로봇 전용 보안 솔루션 출시…무인 배송 시장 공략", ""),
]


@pytest.mark.parametrize("first,second", list(combinations(REPRINTS, 2)))
def test_reprints_of_one_launch_collapse(first, second):
    assert topic(ROBO, *first) == topic(ROBO, *second) == "launch"
    assert same(ROBO, first, second)
    assert same(ROBO, first[0], second[0])


@pytest.mark.parametrize("member,first,second", [
    (ROBO, REPRINTS[4], "가온보안, 클라우드 전용 보안 솔루션 출시…무인 배송 시장 공략"),
    (ROBO, REPRINTS[0], "가온보안, 로봇 보안 솔루션 'GX Lite' 출시"),
    (ROBO, ("가온보안, 로봇 보안 솔루션 출시", "'GX for ARM'을 출시했다."), ("가온보안, 로봇 보안 솔루션 출시", "'TZ 원'을 출시했다.")),
    (ROBO, "가온보안, 신제품 출시…시장 공략", "가온보안, 드론 솔루션 출시…시장 공략"),
    (CISCO, "Cisco launches Webex camera device", "Cisco launches Webex assistant service"),
    (CISCO, "Cisco unveils Nexus 9000 data switch", "Cisco unveils Nexus 7000 data switch"),
])
def test_two_products_stay_apart(member, first, second):
    assert all(topic(member, *([t] if isinstance(t, str) else t)) == "launch" for t in (first, second))
    assert not same(member, first, second)


ARMY = "Cisco wins $500 million US Army contract for network security"


@pytest.mark.parametrize("title,snippet,expected", [
    ("Stocks end mixed", "Cisco wins $500 million contract with US Army", True),
    ("Stocks end mixed", "Acme cancelled a $90 million cloud order. Cisco wins $500 million contract with US Army. "
                         "Globex rose 2% to $180.", True),
    ("Market wrap: stocks end mixed", "Cisco wins $500 million contract with US Army.", True),
    ("Stocks end mixed", "Cisco wins $90 million contract with US Army. Acme wins $500 million order.", False),
    ("Stocks end mixed", "Cisco wins $500 million contract with Vodafone.", False),
    ("Market wrap: stocks end mixed", "Cisco wins $500 million contract with Vodafone.", False),
    ("Market wrap: stocks end mixed", "Cisco wins contract with US Army.", False),
    ("Market wrap: stocks end mixed", "Cisco rose 2%. Acme wins $500 million US Army contract.", False),
])
def test_excerpt_of_a_market_update_repeats_a_contract(title, snippet, expected):
    assert topic(CISCO, ARMY) == "contract"
    assert triage(CISCO, title, snippet)["match"] == "snippet"
    assert same(CISCO, (title, snippet), ARMY) is expected


def test_target_forecast_cut_is_one_event():
    searched = "Target Corp. cuts full-year profit forecast on weak demand"
    for title in ("Target cuts full-year profit forecast", "Target Cuts Annual Profit Outlook", "Target lowers its forecast"):
        assert topic(TARGET, title) == "guidance"
        assert same(TARGET, title, searched)
    assert not same(TARGET, "Target cuts first-quarter profit forecast", searched)
    assert not same(TARGET, "Target raises full-year profit forecast", searched)
    assert not same(TARGET, "Target Corp. cuts 500 jobs", searched)


@pytest.mark.parametrize("title", [
    "Target cuts 500 jobs", "Target cuts on chip stocks weigh on forecast", "Price Target Cuts Follow Weak Outlook",
    "Brokers' Target Cuts Full-Year Profit Forecast", "Price target cuts full-year profit forecast",
])
def test_target_stays_an_ordinary_word(title):
    assert triage(TARGET, title) is None


def test_a_verified_original_without_a_match_keeps_other_events_apart():
    original = {**news("Target cuts 500 jobs"), "match": "title", "topic": "other", "group": "0123456789abcdef0123"}
    searched = news("Target Corp. cuts full-year profit forecast")
    assert not same_event(original, {**searched, **classify("US", TARGET, DAY, searched)})


def test_launch_groups_follow_the_product_name():
    title = "가온보안, 로봇 보안 솔루션 출시"
    assert triage(ROBO, title, "'GX 원'을 출시했다.")["group"] != triage(ROBO, title, "'TZ 원'을 출시했다.")["group"]


def test_group_is_stable_and_collapses_syndication():
    def group(member, *text):
        return triage(member, *text)["group"]

    first = group(LGCNS, "LG CNS, 1200억원 규모 공급계약 체결", "연합뉴스")
    assert first == group(LGCNS, "LG씨엔에스, 1,200억 공급계약 체결", "뉴시스")
    assert first != group(LGCNS, "LG CNS, 1200억원 규모 공급계약 해지")
    assert group(CISCO, "Cisco reports Q1 profit rise") == group(CISCO, "Cisco beats first-quarter revenue estimates")
    assert group({**CISCO, "instrument_id": "US:other"}, "Cisco reports Q1 profit rise") \
        == group(CISCO, "Cisco reports Q1 profit rise")
    generic = "LG CNS, 공급계약 체결"
    assert group(LGCNS, generic, "계약금액은 1200억원이다.") != group(LGCNS, generic, "계약금액은 800억원이다.")


def test_an_updated_article_is_one_event():
    pair = [news(title, url="https://example.com/live") for title in ("Cisco reports Q1 profit rise", "Cisco sues Arista")]
    assert same_event(*({**item, **classify("US", CISCO, DAY, item)} for item in pair))


def test_long_input_is_bounded():
    assert triage(CISCO, "A long story", "x " * 5_000 + "Cisco sues Arista") is None
