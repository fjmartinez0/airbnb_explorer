"""Saturday AI analysis with Claude Code (`claude -p`) on the Claude subscription.

Per listing with new reviews, one call classifies each review into a fixed list of
themes (positive / negative), writes a 2-3 line reading of the listing and two
paraphrased guest quotes. Then one call writes the reading of each zone and the
verdict across zones from facts computed here (no review text).

Credentials: CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`, in config.env
(never committed). ANTHROPIC_API_KEY is removed from Claude's environment so the
run always uses the subscription, never pay-per-use API billing.

Stored: theme tags (data/review_tags.csv) and the texts Claude writes
(data/ai_insights.json). Review text is deleted from data/reviews_pending.jsonl as
soon as it is analysed.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean as _mean, median as _median


def mean(values):
    """Average that returns None for an empty list (a new zone has no observed nights yet)."""
    values = [v for v in values if v is not None]
    return _mean(values) if values else None


def median(values):
    values = [v for v in values if v is not None]
    return _median(values) if values else None


def rnd(v, nd=0):
    return None if v is None else (round(v) if nd == 0 else round(v, nd))

from .config import DATA_DIR, PRICES_CSV, REVIEWS_CSV, ROOT, load_listings
from .reviews import PENDING_JSONL, WINDOW_DAYS
from .storage import append_rows, log, read_rows

CONFIG_ENV = ROOT / "config.env"
TAGS_CSV = DATA_DIR / "review_tags.csv"
INSIGHTS_JSON = DATA_DIR / "ai_insights.json"
WORK_DIR = DATA_DIR / "ai_work"          # empty folder: Claude runs here, so no project settings load
TAG_FIELDS = ["review_key", "label", "review_date", "theme", "tone"]
BATCH = 60                               # reviews per call
TOKEN_LIFE_DAYS, TOKEN_WARN_DAYS = 365, 30

THEMES = {
    "ubicacion": "Ubicación", "limpieza": "Limpieza", "anfitrion": "Anfitrión", "comunicacion": "Comunicación",
    "check_in": "Check-in", "ruido": "Ruido", "espacio_trabajo": "Espacio de trabajo", "wifi": "Wifi",
    "cama": "Cama", "cocina": "Cocina", "bano_agua": "Baño y agua", "tamano": "Tamaño",
    "decoracion": "Decoración", "vista": "Vista", "seguridad": "Seguridad", "parqueadero": "Parqueadero",
    "precio_valor": "Precio-calidad", "comodidades": "Comodidades", "edificio": "Edificio",
    "transporte": "Transporte",
}


class AIError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def load_config(path: Path = CONFIG_ENV) -> dict[str, str]:
    """KEY=VALUE lines from config.env (comments and blank lines ignored)."""
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def claude_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({k: v for k, v in load_config().items() if k != "ANTHROPIC_API_KEY"})
    env.pop("ANTHROPIC_API_KEY", None)  # a key would take priority over the token and bill the API
    return env


def claude_bin(settings: dict) -> str:
    candidates = [settings.get("claude_bin") or "", shutil.which("claude") or "",
                  str(Path.home() / ".local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
                  str(Path.home() / ".claude/local/claude")]
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise AIError("No encontré el comando claude. Pon su ruta en settings.json como \"claude_bin\" "
                  "(la ves con: which claude).")


def call_claude(prompt: str, payload: dict, schema: dict, settings: dict, timeout: int = 900) -> dict:
    """Run `claude -p` with the data on stdin and return the JSON that matches `schema`."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [claude_bin(settings), "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(schema),
           "--model", settings.get("ai_model", "sonnet"), "--permission-mode", "dontAsk"]
    try:
        done = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
                              cwd=WORK_DIR, env=claude_env(), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AIError(f"Claude no respondió en {timeout // 60} minutos")
    try:
        out = json.loads(done.stdout)
    except ValueError:
        raise AIError((done.stderr or done.stdout or "respuesta vacía").strip()[:300])
    if out.get("is_error") or "structured_output" not in out:
        raise AIError(str(out.get("result") or out.get("subtype") or "sin respuesta estructurada")[:300])
    return out["structured_output"]


def token_warning(today: date | None = None) -> str:
    made = load_config().get("CLAUDE_TOKEN_MADE", "")
    try:
        left = (date.fromisoformat(made) + timedelta(days=TOKEN_LIFE_DAYS) - (today or date.today())).days
    except ValueError:
        return ""
    if left > TOKEN_WARN_DAYS:
        return ""
    return (f"El token de Claude (creado el {made}) vence en {max(left, 0)} días: corre `claude setup-token`, "
            "reemplaza CLAUDE_CODE_OAUTH_TOKEN en config.env (y en los otros proyectos que lo usan) "
            "y pon CLAUDE_TOKEN_MADE con la fecha de hoy.")


def check(settings: dict) -> str:
    """Tiny call to confirm that Claude answers with the subscription."""
    out = call_claude("Responde con ok=true.", {}, {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                                     "required": ["ok"]}, settings, timeout=180)
    return "ok" if out.get("ok") else "respuesta inesperada"


# ---------------------------------------------------------------------------
# Facts per listing and zone (numbers Claude reads; no review text)
# ---------------------------------------------------------------------------

def _share(k, n):
    return round(100 * k / n) if n else None


def _occupancy_30(g):
    """Occupied and counted nights of the last 30, without long stays or host blocks."""
    import pandas as pd
    from .analysis import listing_grid, occupancy_between
    grid, obs, _notice, lag, _events, out = listing_grid(g)
    o, n, _out = occupancy_between(grid, obs, lag, out, obs[-1] - pd.Timedelta(days=30), obs[-1])
    return o, n


def build_facts(today: date | None = None) -> dict:
    import pandas as pd
    from .analysis import OFF_MARKET_SHARE, load_calendar, run_analysis

    today = today or date.today()
    listings = load_listings()
    zone_of = {l.label: l.zone for l in listings}
    events, summary = run_analysis()
    summary = summary.set_index("label")
    cal = load_calendar()
    cal = cal[cal["label"].isin(zone_of)]
    since30, since90 = (today - timedelta(days=30)).isoformat(), pd.Timestamp(today - timedelta(days=90))
    since6m = (today - timedelta(days=WINDOW_DAYS)).isoformat()

    quotes: dict[str, list[float]] = {}
    for r in read_rows(PRICES_CSV):
        if r.get("status") == "ok" and r.get("per_night") and r["observed_date"] >= since30 and r["label"] in zone_of:
            quotes.setdefault(r["label"], []).append(float(r["per_night"]))
    zone_q: dict[str, list[float]] = {}
    for lab, qs in quotes.items():
        zone_q.setdefault(zone_of[lab], []).extend(qs)
    zmed = {z: median(v) for z, v in zone_q.items() if v}

    reviews = [r for r in read_rows(REVIEWS_CSV) if r.get("review_date", "") >= since6m and r["label"] in zone_of]
    tags = [t for t in read_rows(TAGS_CSV) if t.get("review_date", "") >= since6m and t["label"] in zone_of]
    tagged_keys: dict[str, set] = {}
    for t in tags:
        tagged_keys.setdefault(t["label"], set()).add(t["review_key"])

    per: dict[str, dict] = {}
    for label, g in cal.groupby("label"):
        s = summary.loc[label] if label in summary.index else None
        occ, obs_n = _occupancy_30(g)
        days = (pd.Timestamp(s["last_observation"]) - pd.Timestamp(s["first_observation"])).days if s is not None else 0
        off = s is not None and pd.notna(s.get("out_of_market_30d_pct")) and s["out_of_market_30d_pct"] >= 100 * OFF_MARKET_SHARE
        dead = s is not None and int(s["bookings_detected"]) == 0 and days >= 21
        inactive = dead or off
        z = zone_of[label]
        qs = [q for q in quotes.get(label, []) if not (len(zone_q.get(z, [])) >= 5 and (q > 3 * zmed[z] or q < zmed[z] / 3))]
        price = median(qs) if qs else None
        gross = price * occ * 30 / obs_n if price and obs_n >= 7 else None
        revs = [r for r in reviews if r["label"] == label]
        ratings = [float(r["rating"]) for r in revs if r.get("rating")]
        per[label] = {"zone": z, "active": not inactive, "reviews_ok": not dead, "occupancy_30d_pct": _share(occ, obs_n),
                      "price_per_night": round(price) if price else None, "gross_month": round(gross) if gross else None,
                      "reviews_6m": len(revs), "rating_mean": round(mean(ratings), 2) if ratings else None,
                      "themes": _theme_shares([t for t in tags if t["label"] == label], len(tagged_keys.get(label, ())))}

    ev = events[(events["type"] == "new_booking") & (~events["probable_host_block"].astype(bool))].copy() if len(events) else events
    zones: dict[str, dict] = {}
    for z in sorted(set(zone_of.values())):
        labs = [l for l, f in per.items() if f["zone"] == z]
        act = [l for l in labs if per[l]["active"]]
        zev = ev[ev["label"].isin(act) & (pd.to_datetime(ev["detected_on"]) > since90)] if len(ev) else ev
        nights = list(zev["nights"]) if len(zev) else []
        leads = list(zev["lead_time_days"]) if len(zev) else []

        def weekend(row):
            ci = pd.Timestamp(row["check_in"])
            return any((ci + pd.Timedelta(days=k)).weekday() in (4, 5) for k in range(int(row["nights"])))
        we = int(zev.apply(weekend, axis=1).sum()) if len(zev) else 0
        last = zev[zev["lead_time_days"] <= 1] if len(zev) else zev
        grossed = sorted([l for l in act if per[l]["gross_month"]], key=lambda l: per[l]["gross_month"], reverse=True)
        k = 3 if len(grossed) >= 6 else 2 if len(grossed) >= 4 else 0

        def group(ls):
            if not ls:
                return None
            vals = lambda key: [per[l][key] for l in ls if per[l][key] is not None]
            return {"gross_month": round(mean(vals("gross_month"))) if vals("gross_month") else None,
                    "price_per_night": round(mean(vals("price_per_night"))) if vals("price_per_night") else None,
                    "occupancy_30d_pct": round(mean(vals("occupancy_30d_pct"))) if vals("occupancy_30d_pct") else None,
                    "reviews_6m": round(mean(vals("reviews_6m")), 1)}
        rev_labs = [l for l in labs if per[l]["reviews_ok"]]  # off-market listings still describe the zone's guests
        zrev = [r for r in reviews if r["label"] in rev_labs]
        known = [r for r in zrev if r["origin"] in ("bogota", "colombia", "exterior")]
        ztags = [t for t in tags if t["label"] in rev_labs]
        ntag = len({t["review_key"] for t in ztags})
        zones[z] = {
            "listings": len(labs), "active": len(act), "inactive": len(labs) - len(act),
            "occupancy_30d_pct_active": rnd(mean([per[l]["occupancy_30d_pct"] for l in act])),
            "gross_month_median": rnd(median([per[l]["gross_month"] for l in grossed])),
            "price_median": round(median([per[l]["price_per_night"] for l in act if per[l]["price_per_night"]])) if any(per[l]["price_per_night"] for l in act) else None,
            "bookings_90d": len(nights),
            "weekday_only_pct": _share(len(nights) - we, len(nights)),
            "lead_mean_days": round(mean(leads), 1) if leads else None, "lead_median_days": median(leads) if leads else None,
            "last_minute_0_1_pct": _share(sum(1 for x in leads if x <= 1), len(leads)),
            "stay_mean_nights": round(mean(nights), 1) if nights else None,
            "one_night_pct_bookings": _share(sum(1 for x in nights if x == 1), len(nights)),
            "one_night_pct_nights": _share(sum(1 for x in nights if x == 1), sum(nights)),
            "last_minute_one_night_pct": _share(int((last["nights"] == 1).sum()) if len(last) else 0, len(last)),
            "long_7plus_pct": _share(sum(1 for x in nights if x >= 7), len(nights)),
            "reviews_6m": len(zrev),
            "origin_pct": {o: _share(sum(1 for r in known if r["origin"] == o), len(known)) for o in ("bogota", "colombia", "exterior")},
            "top_countries": _top_countries(known),
            "trip_pct": {t: _share(sum(1 for r in zrev if r["trip"] == t), len(zrev)) for t in ("ninos", "grupo", "mascota")},
            "language_pct": {l: _share(sum(1 for r in zrev if (r["language"] if r["language"] in ("es", "en") else "otro") == l), len(zrev)) for l in ("es", "en", "otro")},
            "themes": _theme_shares(ztags, ntag),
            "rating_mean": round(mean([float(r["rating"]) for r in zrev if r.get("rating")]), 2) if any(r.get("rating") for r in zrev) else None,
            "best": group(grossed[:k]), "worst": group(grossed[-k:]) if k else None,
            "listing_voices": [{"pos": v.get("voice_pos"), "neg": v.get("voice_neg")} for l in rev_labs
                               for v in [load_insights().get("listings", {}).get(l, {})] if v],
        }
    return {"date": today.isoformat(), "listings": per, "zones": zones}


def _theme_shares(tags: list[dict], n: int) -> dict:
    out = {"reviews_tagged": n, "positive_pct": {}, "negative_pct": {}}
    if not n:
        return out
    for tone, key in (("pos", "positive_pct"), ("neg", "negative_pct")):
        counts: dict[str, set] = {}
        for t in tags:
            if t["tone"] == tone:
                counts.setdefault(t["theme"], set()).add(t["review_key"])
        out[key] = dict(sorted(((THEMES.get(th, th), _share(len(ks), n)) for th, ks in counts.items()), key=lambda x: -x[1])[:6])
    return out


def _top_countries(known: list[dict]) -> dict:
    c: dict[str, int] = {}
    for r in known:
        if r["origin"] == "exterior" and r["country"]:
            c[r["country"]] = c.get(r["country"], 0) + 1
    return {k: _share(v, len(known)) for k, v in sorted(c.items(), key=lambda x: -x[1])[:3]}


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def load_insights() -> dict:
    if INSIGHTS_JSON.exists():
        try:
            return json.loads(INSIGHTS_JSON.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"listings": {}, "zones": {}, "verdict": {}}


def save_insights(data: dict) -> None:
    INSIGHTS_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def read_pending() -> list[dict]:
    if not PENDING_JSONL.exists():
        return []
    return [json.loads(l) for l in PENDING_JSONL.read_text(encoding="utf-8").splitlines() if l.strip()]


def drop_pending(keys: set[str]) -> None:
    """Delete analysed review text (it is never kept once classified)."""
    rest = [r for r in read_pending() if r["review_key"] not in keys]
    if rest:
        PENDING_JSONL.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rest), encoding="utf-8")
    else:
        PENDING_JSONL.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

THEME_KEYS = list(THEMES)
LISTING_SCHEMA = {
    "type": "object",
    "properties": {
        "reviews": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string"},
            "pos": {"type": "array", "items": {"type": "string", "enum": THEME_KEYS}},
            "neg": {"type": "array", "items": {"type": "string", "enum": THEME_KEYS}}},
            "required": ["key", "pos", "neg"]}},
        "summary": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "voice_pos": {"type": "string"}, "voice_neg": {"type": "string"},
    },
    "required": ["reviews", "summary", "voice_pos", "voice_neg"],
}
LISTING_PROMPT = (
    "Eres analista de renta corta en Bogotá. En la entrada estándar llega un JSON con un anuncio de Airbnb: "
    "sus indicadores (facts), los temas ya clasificados de sus reseñas anteriores (themes) y reseñas nuevas (new_reviews). "
    "1) Para cada reseña nueva, devuelve su key y los temas que menciona en positivo (pos) y en negativo (neg), usando solo "
    "estas claves: " + ", ".join(f"{k} ({v})" for k, v in THEMES.items()) + " (bano_agua = baño y agua caliente; cama = cama y descanso; edificio = edificio y zonas comunes; transporte = transporte y acceso)" + ". Si no menciona nada concreto, deja las listas vacías. "
    "2) summary: 2 o 3 viñetas en español, concretas y breves (máximo 25 palabras cada una), sobre qué tipo de huésped atrae, "
    "qué valoran, de qué se quejan y cómo le va frente a su zona. Usa solo los datos recibidos; si hay menos de 5 reseñas "
    "en 6 meses dilo y no generalices. 3) voice_pos y voice_neg: una frase cada una que parafrasee lo que más se repite en "
    "positivo y en negativo, como lo diría un huésped. Nunca uses nombres de personas, edificios ni datos que identifiquen "
    "a alguien, y no copies frases textuales. Si no hay quejas, voice_neg vacío."
)
ZONES_SCHEMA = {
    "type": "object",
    "properties": {
        "zones": {"type": "array", "items": {"type": "object", "properties": {
            "zone": {"type": "string"},
            "reading": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "best_vs_worst": {"type": "string"},
            "voice_pos": {"type": "string"}, "voice_neg": {"type": "string"}},
            "required": ["zone", "reading", "best_vs_worst", "voice_pos", "voice_neg"]}},
        "verdict": {"type": "object", "properties": {
            "mas_ingreso": {"type": "string"}, "mas_estable": {"type": "string"},
            "mas_riesgo_resenas": {"type": "string"}, "minimo_2_noches": {"type": "string"}},
            "required": ["mas_ingreso", "mas_estable", "mas_riesgo_resenas", "minimo_2_noches"]},
    },
    "required": ["zones", "verdict"],
}
ZONES_PROMPT = (
    "Eres analista de renta corta en Bogotá. En la entrada estándar llega un JSON con los indicadores de cada zona que "
    "se sigue (ocupación de anuncios activos en 30 días, ingreso bruto mensual, precio, perfil de reservas de 90 días, "
    "perfil de huéspedes y temas de reseñas de 6 meses, mejores y peores anuncios por ingreso, y frases parafraseadas de "
    "huéspedes por anuncio). Para cada zona devuelve: reading, 3 viñetas en español (máximo 25 palabras cada una) que crucen "
    "público, demanda, precio y lo que dicen los huéspedes, y qué cuidar al operar ahí; best_vs_worst, una frase sobre qué "
    "distingue a los mejores anuncios de los peores (vacía si no hay datos); voice_pos y voice_neg, una frase parafraseada "
    "cada una que resuma las voces de los huéspedes de la zona, sin nombres ni datos que identifiquen a nadie. Luego verdict "
    "entre zonas, una frase cada uno: mas_ingreso, mas_estable, mas_riesgo_resenas y minimo_2_noches (dónde un mínimo de "
    "2 noches cuesta poco y dónde cuesta mucho, según one_night_pct_nights). Usa solo los datos recibidos, cita pocas cifras y "
    "redondeadas, y advierte cuando una muestra es chica (menos de 15 reservas o reseñas)."
)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def analyse_listings(settings: dict, facts: dict) -> int:
    pending = read_pending()
    tagged = {t["review_key"] for t in read_rows(TAGS_CSV)}
    if any(r["review_key"] in tagged for r in pending):   # analysed before: drop, never count twice
        drop_pending({r["review_key"] for r in pending if r["review_key"] in tagged})
        pending = [r for r in pending if r["review_key"] not in tagged]
    if not pending:
        return 0
    insights = load_insights()
    by_label: dict[str, list[dict]] = {}
    for r in pending:
        by_label.setdefault(r["label"], []).append(r)
    done = 0
    for label, revs in by_label.items():
        if label not in facts["listings"]:
            drop_pending({r["review_key"] for r in revs})   # listing no longer followed
            continue
        revs.sort(key=lambda r: r["review_date"], reverse=True)
        for i in range(0, len(revs), BATCH):
            chunk = revs[i:i + BATCH]
            payload = {"listing": label, "zone": facts["listings"][label]["zone"], "facts": facts["listings"][label],
                       "zone_facts": {k: facts["zones"][facts["listings"][label]["zone"]].get(k)
                                      for k in ("occupancy_30d_pct_active", "price_median", "gross_month_median", "themes")},
                       "new_reviews": [{"key": r["review_key"], "date": r["review_date"], "language": r["language"],
                                        "rating": r.get("rating"), "text": r["text"]} for r in chunk]}
            out = call_claude(LISTING_PROMPT, payload, LISTING_SCHEMA, settings)
            valid = {r["review_key"]: r for r in chunk}
            rows = []
            for item in out.get("reviews", []):
                r = valid.get(item.get("key"))
                if not r:
                    continue
                for tone in ("pos", "neg"):
                    for th in dict.fromkeys(item.get(tone) or []):
                        if th in THEMES:
                            rows.append({"review_key": r["review_key"], "label": label, "review_date": r["review_date"],
                                         "theme": th, "tone": tone})
            if rows:
                append_rows(TAGS_CSV, TAG_FIELDS, rows)
            insights.setdefault("listings", {})[label] = {
                "summary": [s for s in out.get("summary", []) if s][:3], "voice_pos": out.get("voice_pos", ""),
                "voice_neg": out.get("voice_neg", ""), "date": facts["date"]}
            save_insights(insights)
            drop_pending(set(valid))
            done += len(chunk)
        log(f"IA · {label}: {len(revs)} reseñas analizadas")
    return done


def analyse_zones(settings: dict) -> None:
    facts = build_facts()
    out = call_claude(ZONES_PROMPT, {"date": facts["date"], "zones": facts["zones"]}, ZONES_SCHEMA, settings)
    insights = load_insights()
    insights["zones"] = {z["zone"]: {k: z.get(k) for k in ("reading", "best_vs_worst", "voice_pos", "voice_neg")}
                         for z in out.get("zones", []) if z.get("zone") in facts["zones"]}
    insights["verdict"] = out.get("verdict", {})
    insights["updated"] = facts["date"]
    save_insights(insights)
    log(f"IA · lectura de {len(insights['zones'])} zonas y veredicto")


def run_weekly(settings: dict) -> str:
    """Analyse new reviews, then write zone readings. Returns a one-line status for the notification."""
    facts = build_facts()
    n = analyse_listings(settings, facts)
    analyse_zones(settings)
    status = f"IA: {n} reseñas analizadas y lectura de zonas"
    warn = token_warning()
    return status + (f"\n⚠ {warn}" if warn else "")


# ---------------------------------------------------------------------------
# What the viewer reads
# ---------------------------------------------------------------------------

def viewer_ai(today: date | None = None) -> tuple[dict, dict]:
    """Per listing: theme counts (6 months, last 4 weeks, previous 4 weeks), ratings and the AI texts.
    Global: zone readings and verdict."""
    today = today or date.today()
    since6m = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    r4, r8 = (today - timedelta(days=28)).isoformat(), (today - timedelta(days=56)).isoformat()
    rating = {r["review_key"]: float(r["rating"]) for r in read_rows(REVIEWS_CSV) if r.get("rating")}
    per: dict[str, dict] = {}
    seen: dict[tuple, set] = {}
    for t in read_rows(TAGS_CSV):
        d = t.get("review_date", "")
        if d < since6m:
            continue
        p = per.setdefault(t["label"], {"n": 0, "pos": {}, "neg": {}, "n4": 0, "pos4": {}, "neg4": {},
                                        "n8": 0, "pos8": {}, "neg8": {}, "rt": {}})
        for suffix, ok in (("", True), ("4", d >= r4), ("8", r8 <= d < r4)):
            if not ok:
                continue
            ks = seen.setdefault((t["label"], suffix), set())
            if t["review_key"] not in ks:
                ks.add(t["review_key"]); p["n" + suffix] += 1
            bucket = p[t["tone"] + suffix]
            bucket[t["theme"]] = bucket.get(t["theme"], 0) + 1
        if t["review_key"] in rating:
            s = p["rt"].setdefault(f"{t['tone']}:{t['theme']}", [0.0, 0])
            s[0] += rating[t["review_key"]]; s[1] += 1
    rsum: dict[str, list] = {}
    for r in read_rows(REVIEWS_CSV):
        if r.get("rating") and r.get("review_date", "") >= since6m:
            s = rsum.setdefault(r["label"], [0.0, 0]); s[0] += float(r["rating"]); s[1] += 1
    ins = load_insights()
    labels = set(per) | set(rsum) | set(ins.get("listings", {}))
    out = {}
    for label in labels:
        out[label] = {"themes": per.get(label), "rating": rsum.get(label), "ai": ins.get("listings", {}).get(label)}
    return out, {"updated": ins.get("updated"), "zones": ins.get("zones", {}), "verdict": ins.get("verdict", {}),
                 "themes": THEMES}
