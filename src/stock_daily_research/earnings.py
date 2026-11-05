"""Calendar evidence rules shared by live, cached, and rendered schedules."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .models import EarningsDate, TickerReport


def schedule_priority(event: EarningsDate) -> int:
    source = event.source.lower()
    if source.startswith("公司ir") or source.startswith("official ir"):
        return 3
    if "已排程" in source:
        return 2
    return 1


def latest_schedule(events: list[EarningsDate]) -> EarningsDate | None:
    """Resolve revisions before filtering past dates; never resurrect a forecast.

    Nearby dates describe competing schedules for the same reporting cycle.
    A scheduled date outranks an algorithm estimate, including when the
    scheduled date has passed. Dates a quarter apart remain separate cycles.
    """
    dated = [event for event in events if event.earnings_date is not None]
    if not dated:
        return None
    newest = max(dated, key=lambda event: utc_timestamp(event.source_retrieved_at))
    same_cycle = [
        event for event in dated
        if abs((event.earnings_date - newest.earnings_date).days) <= 45
    ]
    return max(same_cycle, key=lambda event: (
        schedule_priority(event), utc_timestamp(event.source_retrieved_at), event.earnings_date,
    ))


def utc_timestamp(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def schedule_is_fresh(event: EarningsDate, anchor: date) -> bool:
    # Forecast calendars change frequently. Scheduled events may bridge a
    # longer outage, but neither source may be reused indefinitely.
    max_days = 45 if schedule_priority(event) >= 2 else 14
    age = (anchor - utc_timestamp(event.source_retrieved_at).date()).days
    return 0 <= age <= max_days


def knowledge_cutoff(anchor: date, timezone_name: str = "Asia/Taipei") -> datetime:
    return datetime.combine(anchor + timedelta(days=1), time.min, ZoneInfo(timezone_name)).astimezone(timezone.utc)


def report_earnings_date(item: TickerReport) -> date | None:
    """Calendar-day reminders for Taiwan readers, retaining the source date."""
    event = item.earnings
    if event is None or event.earnings_date is None:
        return None
    if item.ticker.market == "us" and event.time_of_day == "after_market":
        return event.earnings_date + timedelta(days=1)
    return event.earnings_date
