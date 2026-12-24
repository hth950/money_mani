"""Exchange-local sessions shared by the scanner, scheduler and outcome labels."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

KST = ZoneInfo("Asia/Seoul")
EASTERN = ZoneInfo("America/New_York")


def schedule(market):
    # Lazy import keeps calendar users independent of web startup.
    from web.services.decision_label_service import exchange_schedule
    return exchange_schedule(market)


def session_times(market: str, day: str | date) -> tuple[datetime, datetime] | None:
    data = schedule(market)
    key = pd.Timestamp(day)
    if key not in data.index:
        return None
    row = data.loc[key]
    return row["open"].to_pydatetime(), row["close"].to_pydatetime()


def us_half_day_publication(day: str | date) -> datetime | None:
    """A second chance for feeds that publish on their usual 16:00 ET clock."""
    times = session_times("US", day)
    if not times:
        return None
    close = times[1].astimezone(EASTERN)
    usual = close.replace(hour=16, minute=0, second=0, microsecond=0)
    return usual.astimezone(timezone.utc) if close < usual else None


def us_half_day_turnover_retry(day: str | date, claimed_at: datetime) -> datetime | None:
    """Reserve the last check for after the 17:00 ET extended session on early closes."""
    publication = us_half_day_publication(day)
    if publication:
        for minutes in (30, 90):
            retry = publication + timedelta(minutes=minutes)
            if claimed_at < retry:
                return retry
    return None


def completed_sessions(market: str, stamp: datetime, count: int) -> list[str]:
    if stamp.tzinfo is None or count <= 0:
        raise ValueError("Use an aware timestamp and a positive session count")
    data = schedule(market)
    end = int(data["close"].searchsorted(stamp, side="right"))
    return [k.date().isoformat() for k in data.index[max(0, end-count):end]]


class ExchangeCalendar:
    market: str
    zone: ZoneInfo

    def is_trading_day(self, d: date = None) -> bool:
        return session_times(self.market, d or datetime.now(self.zone).date()) is not None

    def next_trading_day(self, d: date = None) -> date:
        days = schedule(self.market).index
        idx = days.searchsorted(pd.Timestamp(d or datetime.now(self.zone).date()), side="right")
        return days[idx].date()

    def last_n_trading_days(self, n: int, from_date: date = None) -> list[date]:
        days = schedule(self.market).index
        end = days.searchsorted(pd.Timestamp(from_date or datetime.now(self.zone).date()), side="right")
        return [d.date() for d in days[max(0, end - n):end][::-1]]

    def is_market_open(self) -> bool:
        now = datetime.now(timezone.utc)
        session = session_times(self.market, now.astimezone(self.zone).date())
        return bool(session and session[0] <= now < session[1])


class KRXCalendar(ExchangeCalendar):
    market, zone = "KRX", KST


class NYSECalendar(ExchangeCalendar):
    market, zone = "US", EASTERN
