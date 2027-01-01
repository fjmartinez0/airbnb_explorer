"""Compare consecutive captures and detect bookings, releases and lead times.

For each listing, every observation is compared with the previous one:
- new booking: a future night that went from available to unavailable
- release:     a night that went from unavailable to available
               (cancellation or the host unblocking it)
Consecutive nights that change on the same day are grouped into one event
(roughly one stay).

Long stays and host blocks look the same in the calendar. Nights taken in one go by a
block of LONG_BLOCK_NIGHTS or more (or already blocked that long in the first capture)
are "out of the short-stay market": they leave both sides of the occupancy ratio.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from .config import ANALYSIS_DIR, CALENDAR_CSV, PRICES_CSV

LONG_BLOCK_NIGHTS = 14
# A listing with this share of the last 30 nights out of the market is treated like an inactive one.
OFF_MARKET_SHARE = 0.7
# Advance notice: if on most days tonight (or tomorrow) flips from free to unavailable in that
# same day's capture, the host requires booking ahead. Those nights are not bookings.
NOTICE_SHARE = 0.6
NOTICE_MIN_PAIRS = 5


def notice_days(grid: pd.DataFrame, observations: list) -> int:
    """Days of advance notice inferred from the calendar (0 = none detected)."""
    days = 0
    for k in range(3):
        n = flips = 0
        for prev_obs, obs in zip(observations, observations[1:]):
            if (obs - prev_obs).days != 1:
                continue
            night = obs + pd.Timedelta(days=k)
            if night not in grid.index:
                continue
            before, after = grid.at[night, prev_obs], grid.at[night, obs]
            if pd.isna(before) or pd.isna(after):
                continue
            n += 1
            flips += bool(before == True and after == False)
        if n >= NOTICE_MIN_PAIRS and flips / n >= NOTICE_SHARE:
            days = k + 1
        else:
            break
    return days


def load_calendar(path: Path = CALENDAR_CSV) -> pd.DataFrame:
    df = pd.read_csv(path, dtype={"listing_id": str, "observed_time": str})
    df["date"] = pd.to_datetime(df["date"])
    df["observed_date"] = pd.to_datetime(df["observed_date"])
    df["available"] = df["available"].astype(str).str.lower().map({"true": True, "false": False})
    df = df.dropna(subset=["available"])
    # Several runs on the same day: keep the last one.
    last_run = df.groupby(["label", "observed_date"])["observed_time"].transform("max")
    df = df[df["observed_time"] == last_run]
    # A retry inside the same run writes the same night twice with the same stamp: keep the last.
    return df.drop_duplicates(["label", "listing_id", "observed_date", "date"], keep="last")


def _group_runs(dates: list, kind: str, label: str, listing_id: str, prev_obs, obs) -> list[dict]:
    events, dates = [], sorted(dates)
    start = 0
    for i in range(1, len(dates) + 1):
        if i < len(dates) and (dates[i] - dates[i - 1]).days == 1:
            continue
        first, last = dates[start], dates[i - 1]
        nights = (last - first).days + 1
        events.append({
            "label": label, "listing_id": listing_id, "type": kind,
            "previous_observation": prev_obs.date(), "detected_on": obs.date(),
            "days_between_observations": (obs - prev_obs).days,
            "check_in": first.date(), "check_out": (last + pd.Timedelta(days=1)).date(),
            "nights": nights, "lead_time_days": (first - obs).days,
            "probable_host_block": kind == "new_booking" and nights >= LONG_BLOCK_NIGHTS,
        })
        start = i
    return events


def _nights(check_in, check_out) -> pd.DatetimeIndex:
    return pd.date_range(pd.Timestamp(check_in), pd.Timestamp(check_out) - pd.Timedelta(days=1))


def out_of_market(grid: pd.DataFrame, observations: list, events: list[dict], lag: pd.Timedelta) -> set:
    """Nights of long stays or host blocks; marks short events that fall inside them as blocks too."""
    out: set = set()
    for e in events:
        if e["type"] == "new_booking" and e["nights"] >= LONG_BLOCK_NIGHTS:
            out |= set(_nights(e["check_in"], e["check_out"]))
    first = observations[0]
    col = grid[first]
    run: list = []
    for night in list(grid.index) + [None]:  # runs already unavailable in the first capture (past nights excluded)
        if night is not None and night >= first + lag and col.get(night) == False and (not run or (night - run[-1]).days == 1):
            run.append(night)
            continue
        if len(run) >= LONG_BLOCK_NIGHTS:
            out |= set(run)
        run = [night] if night is not None and night >= first + lag and col.get(night) == False else []
    for e in events:  # a short re-block inside a long block is part of it
        if e["type"] == "new_booking" and not e["probable_host_block"] and set(_nights(e["check_in"], e["check_out"])) <= out:
            e["probable_host_block"] = True
    return out


def listing_grid(g: pd.DataFrame, label: str = "", listing_id: str = ""):
    """Grid, observations, notice lag, events and out-of-market nights of one listing."""
    grid = g.pivot(index="date", columns="observed_date", values="available").sort_index(axis=1)
    observations = list(grid.columns)
    notice = notice_days(grid, observations)
    lag = pd.Timedelta(days=notice)
    events: list[dict] = []
    for prev_obs, obs in zip(observations, observations[1:]):
        before, after = grid[prev_obs], grid[obs]
        comparable = before.notna() & after.notna() & (grid.index >= obs + lag)  # past nights and the notice window always show unavailable
        booked = grid.index[comparable & (before == True) & (after == False)]
        released = grid.index[comparable & (before == False) & (after == True)]
        events += _group_runs(list(booked), "new_booking", label, listing_id, prev_obs, obs)
        events += _group_runs(list(released), "release", label, listing_id, prev_obs, obs)
    out = out_of_market(grid, observations, events, lag)
    return grid, observations, notice, lag, events, out


def occupancy_between(grid, observations, lag, out, start, end) -> tuple[int, int, int]:
    """(occupied, counted, out-of-market) nights in [start, end), each judged by the last capture before it."""
    occupied = counted = n_out = 0
    for night in pd.date_range(start, end - pd.Timedelta(days=1)):
        if night not in grid.index:
            continue
        seen = [o for o in observations if o <= night - lag and pd.notna(grid.at[night, o])]
        if not seen:
            continue
        if night in out:
            n_out += 1
            continue
        counted += 1
        occupied += bool(grid.at[night, seen[-1]] == False)
    return occupied, counted, n_out


def analyze_listing(label: str, listing_id: str, g: pd.DataFrame) -> tuple[list[dict], dict]:
    grid, observations, notice, lag, events, out = listing_grid(g, label, listing_id)

    ev = pd.DataFrame(events)
    bookings = ev[(ev["type"] == "new_booking") & (~ev["probable_host_block"])] if len(ev) else ev

    # Occupancy of the observed period: nights between the first and last capture,
    # judged by the last state seen before each night passed.
    first, last = observations[0], observations[-1]
    occupied, counted, n_out = occupancy_between(grid, observations, lag, out, first, last)
    _o30, c30, out30 = occupancy_between(grid, observations, lag, out, last - pd.Timedelta(days=30), last)

    # Nights 30-90 days out that never changed while blocked: likely host blocks.
    window = grid.loc[(grid.index >= first + pd.Timedelta(days=30)) & (grid.index < first + pd.Timedelta(days=90))]
    always_blocked = int((window == False).all(axis=1).sum()) if len(window) else 0

    def stat(series, fn):
        return round(float(fn(series)), 1) if len(series) else None

    summary = {
        "label": label, "listing_id": listing_id,
        "observations": len(observations),
        "first_observation": first.date(), "last_observation": last.date(),
        "bookings_detected": len(bookings),
        "nights_booked": int(bookings["nights"].sum()) if len(bookings) else 0,
        "median_lead_time_days": stat(bookings.get("lead_time_days", []), pd.Series.median),
        "pct_booked_within_14d": stat((bookings["lead_time_days"] <= 14) if len(bookings) else [], lambda s: 100 * s.mean()),
        "median_stay_nights": stat(bookings.get("nights", []), pd.Series.median),
        "nights_released": int(ev.loc[ev["type"] == "release", "nights"].sum()) if len(ev) else 0,
        "probable_host_blocks": int(ev["probable_host_block"].sum()) if len(ev) else 0,
        "period_nights": counted,
        "period_occupancy_pct": round(100 * occupied / counted, 1) if counted else None,
        "notice_days": notice,
        "nights_out_of_market": n_out,
        "out_of_market_30d_pct": round(100 * out30 / (c30 + out30), 1) if c30 + out30 else None,
        "nights_30_90d_always_blocked": always_blocked,
        "nights_30_90d_total": int(len(window)),
    }
    return events, summary


def run_analysis(path: Path = CALENDAR_CSV) -> tuple[pd.DataFrame, pd.DataFrame]:
    if not path.exists():
        raise SystemExit(f"No hay datos todavía: falta {path}. Corre primero la captura.")
    df = load_calendar(path)
    all_events, summaries = [], []
    for (label, listing_id), g in df.groupby(["label", "listing_id"]):
        events, summary = analyze_listing(label, listing_id, g)
        all_events += events
        summaries.append(summary)
    events_df, summary_df = pd.DataFrame(all_events), pd.DataFrame(summaries)
    if PRICES_CSV.exists() and len(summary_df):
        prices = pd.read_csv(PRICES_CSV, dtype={"listing_id": str})
        prices = prices[prices["status"] == "ok"]
        if len(prices):
            prices["weekend"] = prices["weekend"].astype(str) == "True"
            g = prices.groupby("label")
            price_summary = pd.DataFrame({
                "price_quotes": g.size(),
                "median_price_per_night": g["per_night"].median().round(0),
                "median_price_weekday": prices[~prices["weekend"]].groupby("label")["per_night"].median().round(0),
                "median_price_weekend": prices[prices["weekend"]].groupby("label")["per_night"].median().round(0),
            }).reset_index()
            summary_df = summary_df.merge(price_summary, on="label", how="left")
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    events_df.to_csv(ANALYSIS_DIR / "events.csv", index=False)
    summary_df.to_csv(ANALYSIS_DIR / "summary.csv", index=False)
    return events_df, summary_df
