"""Flag listings that are not really in the short-term market (blocked, dead or with unusable prices).

The goal is a clean occupancy estimate. A listing that is simply empty is market
data and must stay: removing it would bias occupancy upwards. Only listings whose
calendar or price shows they are not taking guests are suggested for removal.
"""
from __future__ import annotations

import pandas as pd

from .analysis import run_analysis
from .config import PRICES_CSV, SNAPSHOTS_CSV, load_listings

BLOCKED_SHARE = 0.9     # share of nights 30-90 days out that never opened
FULL_30 = 28            # nights unavailable out of the next 30
PRICE_FACTOR = 3        # median price more than 3x (or under 1/3) the zone median
MIN_NO_DATES = 5        # days in a row with no free stay 12-20 days out
INACTIVE_DAYS = 21      # no booking at all in at least this many observed days


def _verdict(r: pd.Series) -> tuple[str, str]:
    reasons_out, reasons_check = [], []
    if r["bookings"] == 0:
        if r["blocked_30_90"] is not None and r["blocked_30_90"] >= BLOCKED_SHARE:
            reasons_out.append(f"{r['blocked_30_90']:.0%} de las noches a 30-90 días nunca se abrieron")
        if r["unavail_30"] is not None and r["unavail_30"] >= FULL_30:
            reasons_out.append(f"{int(r['unavail_30'])}/30 noches no disponibles sin ninguna reserva detectada")
        if r["quotes_ok"] == 0 and r["no_dates"] >= MIN_NO_DATES:
            reasons_out.append(f"nunca hubo estadía libre a 12-20 días ({int(r['no_dates'])} intentos)")
    if r["quotes_ok"] and r["odd_quotes"] * 2 >= r["quotes_ok"]:
        reasons_out.append(f"{int(r['odd_quotes'])} de {int(r['quotes_ok'])} precios con más de {PRICE_FACTOR}× (o menos de 1/{PRICE_FACTOR}) "
                           "la mediana de la zona: precio de bloqueo")
    elif r["odd_quotes"]:
        reasons_check.append(f"{int(r['odd_quotes'])} de {int(r['quotes_ok'])} precios atípicos")
    if r["bookings"] == 0 and r["days"] >= INACTIVE_DAYS:
        reasons_check.append(f"inactivo: 0 reservas en {int(r['days'])} días observados (no entra en ocupación de activos)")
    elif r["bookings"] == 0 and str(r["reviews"]) in ("", "0", "nan"):
        reasons_check.append("sin reseñas ni reservas: ¿anuncio nuevo o abandonado?")
    if r["captures"] and r["captures_ok"] / r["captures"] < 0.5:
        reasons_check.append(f"solo {int(r['captures_ok'])} de {int(r['captures'])} capturas ok")
    if reasons_out:
        return "QUITAR", "; ".join(reasons_out + reasons_check)
    if reasons_check:
        return "REVISAR", "; ".join(reasons_check)
    return "mantener", ""


def run_audit(zone: str | None = None) -> pd.DataFrame:
    listings = load_listings()
    zones = {l.label: l.zone for l in listings}
    labels = [l.label for l in listings if zone is None or l.zone.lower() == zone.lower()]
    if not labels:
        raise SystemExit(f"No hay anuncios en la zona '{zone}'. Zonas: {sorted(set(zones.values()))}")

    _, summary = run_analysis()
    summary = summary.set_index("label")

    snaps = pd.read_csv(SNAPSHOTS_CSV, dtype=str).fillna("")
    snaps = snaps.sort_values(["observed_date", "observed_time"]).drop_duplicates(["label", "observed_date"], keep="last")

    prices = pd.read_csv(PRICES_CSV, dtype={"listing_id": str}) if PRICES_CSV.exists() else pd.DataFrame(columns=["label", "status", "per_night"])
    ok_prices = prices[prices["status"] == "ok"].copy()
    ok_prices["zone"] = ok_prices["label"].map(zones)
    zone_median = ok_prices.groupby("zone")["per_night"].median()

    hosts = {}
    for _, snap in snaps.iterrows():  # chronological: latest non-empty host name wins
        if snap["host_name"]:
            hosts[snap["label"]] = snap["host_name"]
    hosts.update({l.label: l.host for l in listings if l.host})

    rows = []
    for label in labels:
        s = snaps[snaps["label"] == label]
        p = prices[prices["label"] == label]
        last = s.iloc[-1] if len(s) else None
        info = summary.loc[label] if label in summary.index else None
        med = p.loc[p["status"] == "ok", "per_night"].median()
        zmed = zone_median.get(zones[label])
        total_3090 = info["nights_30_90d_total"] if info is not None else 0
        rows.append({
            "label": label,
            "host": hosts.get(label, ""),
            "captures": len(s),
            "captures_ok": int((s["status"] == "ok").sum()),
            "reviews": last["review_count"] if last is not None else "",
            "bookings": int(info["bookings_detected"]) if info is not None else 0,
            "notice": int(info["notice_days"]) if info is not None else 0,
            "days": (pd.Timestamp(info["last_observation"]) - pd.Timestamp(info["first_observation"])).days if info is not None else 0,
            "occ_pct": info["period_occupancy_pct"] if info is not None else None,
            "unavail_30": float(last["unavailable_next_30d"]) if last is not None and last["unavailable_next_30d"] != "" else None,
            "blocked_30_90": (info["nights_30_90d_always_blocked"] / total_3090) if info is not None and total_3090 else None,
            "quotes_ok": int((p["status"] == "ok").sum()),
            "no_dates": int((p["status"] == "no_dates").sum()),
            "median_price": None if pd.isna(med) else round(med),
            "price_ratio": None if pd.isna(med) or not zmed else med / zmed,
            "odd_quotes": 0 if not zmed else int(((ok := p.loc[p["status"] == "ok", "per_night"]) > PRICE_FACTOR * zmed).sum()
                                                  + (ok < zmed / PRICE_FACTOR).sum()),
        })
    out = pd.DataFrame(rows)
    out[["verdict", "reason"]] = out.apply(lambda r: pd.Series(_verdict(r)), axis=1)
    return out


def print_audit(df: pd.DataFrame) -> None:
    show = df.assign(
        occ=df["occ_pct"].map(lambda v: "–" if pd.isna(v) else f"{v:.0f}%"),
        nd30=df["unavail_30"].map(lambda v: "–" if pd.isna(v) else f"{int(v)}/30"),
        bl3090=df["blocked_30_90"].map(lambda v: "–" if pd.isna(v) else f"{v:.0%}"),
        precio=df["median_price"].map(lambda v: "–" if pd.isna(v) else f"${v:,.0f}"),
        caps=df["captures_ok"].astype(str) + "/" + df["captures"].astype(str),
        host=df["host"].map(lambda v: (v or "–")[:18]),
    )[["label", "host", "caps", "reviews", "bookings", "occ", "nd30", "bl3090", "quotes_ok", "no_dates", "precio", "verdict"]]
    show.columns = ["anuncio", "anfitrión", "capt.ok", "reseñas", "reservas", "ocup.", "no disp 30", "bloq 30-90", "cotiz.", "sin fechas", "precio/noche", "veredicto"]
    pd.set_option("display.width", 220)
    print(show.sort_values(["veredicto", "anuncio"]).to_string(index=False))
    top = df.loc[df["host"] != "", "host"].value_counts()
    if len(top) and top.iloc[0] > 1:
        print(f"\nAnfitrión con más anuncios: {top.index[0]} ({top.iloc[0]} de {len(df)}).")
    flagged = df[df["verdict"] != "mantener"]
    if len(flagged):
        print("\nMotivos:")
        for _, r in flagged.iterrows():
            print(f"  {r['label']} [{r['verdict']}]: {r['reason']}")
    notice = df[df["notice"] > 0]
    if len(notice):
        print("\nAviso previo detectado (esas noches no cuentan como ocupación ni como reserva):")
        for _, r in notice.iterrows():
            print(f"  {r['label']}: {int(r['notice'])} día{'s' if r['notice'] > 1 else ''}")
    keep = int((df["verdict"] != "QUITAR").sum())
    print(f"\nQuedarían {keep} de {len(df)} anuncios. Un anuncio vacío pero abierto NO se quita: es parte de la ocupación real.")
