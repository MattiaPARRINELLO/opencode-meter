#!/usr/bin/env python3
"""OpenCode Meter : collecte le quota OpenCode Go et calcule les projections.

Sources :
  * https://opencode.ai/zen/go/v1/usage  (rolling / weekly / monthly)
  * ~/.local/share/opencode/opencode.db  (tokens par jour, lecture seule)

Sorties :
  ~/.cache/opencode-meter/usage.json     (lu par le plasmoid)
  ~/.cache/opencode-meter/history.sqlite (snapshots, pour la courbe réelle)
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
WINDOWS = ("rolling", "weekly", "monthly")
WINDOW_LABELS = {"rolling": "5 h", "weekly": "Semaine", "monthly": "Mois"}

HOME = Path.home()
CACHE_DIR = HOME / ".cache/opencode-meter"
STATE_DB = CACHE_DIR / "history.sqlite"
USAGE_JSON = CACHE_DIR / "usage.json"
DEV_JSON = CACHE_DIR / "dev.json"
CONSOLE_COOKIES = CACHE_DIR / "console_cookies.json"
CONFIG_JSON = HOME / ".config/opencode-meter/config.json"
OPENCODE_ACCOUNT = HOME / ".local/share/opencode/account.json"
OPENCODE_DB = HOME / ".local/share/opencode/opencode.db"
T3_DB = HOME / ".t3/userdata/statev2.sqlite"

# Comptage des lignes : les lockfiles, bundles et fichiers générés faussent
# complètement le total (un commit de dépendances vendoriées pèse des centaines
# de milliers de lignes). On ne garde que du code écrit à la main.
NOISE_SUFFIXES = (
    ".lock",
    ".min.js",
    ".min.css",
    ".map",
    ".snap",
    ".svg",
    ".snapshots",
)
NOISE_PARTS = {
    "node_modules",
    "vendor",
    "dist",
    "build",
    ".venv",
    "venv",
    "target",
    "Pods",
    "__snapshots__",
    "coverage",
    "third_party",
}
DEV_MAX_DEPTH = 3

# Budget du jour : 100 % = pile dans les temps. Tant qu'il est respecté, le
# quota tient jusqu'au reset : seul un dépassement du budget du jour alerte.
TODAY_WARN_RATIO = 1.0
TODAY_OVER_RATIO = 1.25


# --------------------------------------------------------------------------
# Authentification
# --------------------------------------------------------------------------


def read_api_key() -> str | None:
    env = os.environ.get("OPENCODE_GO_API_KEY")
    if env:
        return env.strip()
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(OPENCODE_ACCOUNT.read_text())
        active = data.get("active", {}).get("opencode-go")
        accounts = data.get("accounts", {})
        if active and active in accounts:
            key = accounts[active].get("credential", {}).get("key")
            if key:
                return key.strip()
    return None


# --------------------------------------------------------------------------
# Console (go/status) : source vérifiée, coûts exacts en microcents
# --------------------------------------------------------------------------


GO_STATUS_URL = "https://opencode.ai/console/api/go/status"
WINDOW_TO_METER = {"rolling": "fiveHour", "weekly": "week", "monthly": "month"}


def read_console_cookies() -> tuple[str | None, str | None]:
    """Renvoie (cookie, org) depuis l'environnement ou le fichier local."""
    cookie = os.environ.get("OPENCODE_CONSOLE_COOKIE")
    org = os.environ.get("OPENCODE_CONSOLE_ORG")
    if cookie and org:
        return cookie.strip(), org.strip()
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        data = json.loads(CONSOLE_COOKIES.read_text())
        cookie = data.get("cookie")
        org = data.get("org")
        if cookie and org:
            return str(cookie).strip(), str(org).strip()
    return None, None


def fetch_go_status(cookie: str, org: str, timeout: float = 15.0) -> dict | None:
    """Renvoie les meters Go (pourcentage = used/limit) ou None en cas d'échec."""
    req = urllib.request.Request(
        GO_STATUS_URL,
        headers={
            "Cookie": cookie,
            "x-org-id": org,
            "Accept": "application/json",
            "User-Agent": "opencode-meter/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    meters = payload.get("access", {}).get("meters", {})
    out = {}
    for window, meter_name in WINDOW_TO_METER.items():
        m = meters.get(meter_name)
        if not isinstance(m, dict):
            continue
        try:
            used = int(m["usedMicroCents"])
            limit = int(m["limitMicroCents"])
        except (KeyError, ValueError, TypeError):
            continue
        if limit <= 0:
            continue
        out[window] = {
            "percent": used / limit * 100.0,
            "used_microcents": used,
            "limit_microcents": limit,
            "resets_at": m.get("resetsAt"),
            "starts_at": m.get("startsAt"),
            "use_balance": bool(payload.get("useBalance", False)),
        }
    return out if out else None


# --------------------------------------------------------------------------
# Récupération du quota
# --------------------------------------------------------------------------


def fetch_usage(api_key: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "opencode-meter/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        raise TypeError("réponse inattendue : champ 'usage' absent")
    out = {}
    for name in WINDOWS:
        raw = usage.get(name)
        if not isinstance(raw, dict):
            raise TypeError(f"fenêtre '{name}' absente de la réponse")
        percent = raw.get("percent")
        resets_at = raw.get("resetsAt")
        if not isinstance(percent, (int, float)):
            raise TypeError(f"fenêtre '{name}' : 'percent' invalide")
        out[name] = {
            "status": raw.get("status", "ok"),
            "percent": float(percent),
            # normalisé : la clé de jointure des snapshots doit être stable
            "resets_at": parse_iso_utc(resets_at).isoformat(),
        }
    return out


# --------------------------------------------------------------------------
# Fenêtres et projections
# --------------------------------------------------------------------------


def parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def minus_one_month(dt: datetime) -> datetime:
    year = dt.year - 1 if dt.month == 1 else dt.year
    month = 12 if dt.month == 1 else dt.month - 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def window_start(name: str, resets_at: datetime) -> datetime:
    if name == "rolling":
        return resets_at - timedelta(hours=5)
    if name == "weekly":
        return resets_at - timedelta(days=7)
    return minus_one_month(resets_at)


def ratio_state(ratio: float | None, percent: float) -> str:
    if percent >= 100:
        return "exhausted"
    if ratio is None:
        return "warn" if percent >= 85 else "ok"
    if ratio >= 1.10:
        return "over"
    if ratio >= 0.95:
        return "warn"
    return "ok"


def today_budget_state(ratio: float | None) -> str:
    """État du budget du jour : aucune alerte tant qu'il est respecté."""
    if ratio is None:
        return "ok"
    if ratio > TODAY_OVER_RATIO:
        return "over"
    if ratio > TODAY_WARN_RATIO:
        return "warn"
    return "ok"


def observed_pace(rows: list[tuple[int, float]]) -> float | None:
    """Rythme %/jour observé sur les snapshots de la fenêtre courante.

    Le quota est arrondi à l'entier : sur quelques heures, un seul point de
    pourcentage extrapolé à la journée donne des chiffres absurdes. On exige
    donc au moins 1,5 jour et 2 points d'écart, sinon on retombe sur la
    moyenne depuis le début de la fenêtre.
    """
    if len(rows) < 2:
        return None
    first_ts, first_pct = rows[0]
    last_ts, last_pct = rows[-1]
    span_days = (last_ts - first_ts) / 86400
    delta = last_pct - first_pct
    if span_days < 1.5 or delta < 2:
        return None
    return max(0.0, delta / span_days)


def build_window(name: str, raw: dict, now: datetime, snapshots: list) -> dict:
    percent = 100.0 if raw["status"] == "rate-limited" else raw["percent"]
    resets_at = parse_iso_utc(raw["resets_at"])
    start = window_start(name, resets_at)
    total_days = max((resets_at - start).total_seconds() / 86400, 1e-6)
    elapsed_days = min(max((now - start).total_seconds() / 86400, 0.0), total_days)
    remaining_days = max(total_days - elapsed_days, 0.0)

    pace = observed_pace(snapshots)
    source = "observé"
    if pace is None and elapsed_days > 0.25:
        pace = percent / elapsed_days
        source = "moyen"
    if pace is None:
        pace = 0.0
        source = "n/d"

    remaining_percent = max(100.0 - percent, 0.0)
    # Sous ~5 h restantes (ou 5 % de la fenêtre), un rythme soutenable n'a plus
    # de sens : il tend vers l'infini. On l'omet, la projection reste valable.
    sustainable = (
        (remaining_percent / remaining_days)
        if remaining_days > max(0.2, total_days * 0.05)
        else None
    )
    ratio = (pace / sustainable) if sustainable and sustainable > 0 else None
    projected = min(percent + pace * remaining_days, 999.0)
    eta_days = (remaining_percent / pace) if pace > 0.001 else None

    return {
        "label": WINDOW_LABELS[name],
        "status": raw["status"],
        "percent": round(percent, 1),
        "remaining_percent": round(remaining_percent, 1),
        "resets_at": resets_at.isoformat(),
        "reset_in_seconds": int(max((resets_at - now).total_seconds(), 0)),
        "window_start": start.isoformat(),
        "window_days": round(total_days, 2),
        "elapsed_days": round(elapsed_days, 2),
        "remaining_days": round(remaining_days, 2),
        "pace_per_day": round(pace, 2),
        "pace_source": source,
        "sustainable_per_day": round(sustainable, 2) if sustainable else None,
        "ratio": round(ratio, 2) if ratio is not None else None,
        "projected_percent": round(projected, 1),
        "eta_days": round(eta_days, 1) if eta_days is not None else None,
        "projection_source": "linéaire",
        "projected_linear_percent": None,
        "saturation_in_days": None,
        "state": ratio_state(ratio, percent),
    }


# --------------------------------------------------------------------------
# Profil d'activité et projection pondérée
# --------------------------------------------------------------------------


def _next_midnight(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def weighted_units(start: datetime, end: datetime, factors: list[float]) -> float:
    """Nombre de « journées moyennes » entre deux dates, pondéré par jour de semaine."""
    if end <= start:
        return 0.0
    total = 0.0
    cursor = start
    while cursor < end:
        boundary = min(_next_midnight(cursor), end)
        fraction = (boundary - cursor).total_seconds() / 86400
        total += fraction * factors[(cursor.weekday() + 1) % 7]
        cursor = boundary
    return total


def saturation_days(
    percent: float,
    now: datetime,
    reset: datetime,
    factors: list[float],
    rate_per_unit: float,
) -> float | None:
    """Jours avant d'atteindre 100 %, en suivant le profil hebdomadaire."""
    remaining = 100.0 - percent
    if remaining <= 0:
        return 0.0
    if rate_per_unit <= 0:
        return None
    elapsed = 0.0
    cursor = now
    while cursor < reset:
        boundary = min(_next_midnight(cursor), reset)
        days = (boundary - cursor).total_seconds() / 86400
        remaining -= rate_per_unit * days * factors[(cursor.weekday() + 1) % 7]
        elapsed += days
        cursor = boundary
        if remaining <= 0:
            return elapsed
    return None


def apply_activity_profile(window: dict, stats: dict, now: datetime) -> None:
    """Remplace la projection linéaire par une projection basée sur les habitudes."""
    weekday = stats.get("weekday") or []
    if len(weekday) != 7 or (stats.get("profile_days") or 0) < 14:
        return
    factors = [float(day["factor"]) for day in weekday]
    if not any(factors):
        return
    start = parse_iso_utc(window["window_start"]).astimezone()
    reset = parse_iso_utc(window["resets_at"]).astimezone()
    now_local = now.astimezone()
    elapsed_units = weighted_units(start, now_local, factors)
    remaining_units = weighted_units(now_local, reset, factors)
    if elapsed_units < 0.3:
        return
    rate = window["percent"] / elapsed_units
    projected = window["percent"] + rate * remaining_units
    window["projected_linear_percent"] = window["projected_percent"]
    window["projected_percent"] = round(min(projected, 999.0), 1)
    window["projection_source"] = "habitudes"
    saturation = saturation_days(window["percent"], now_local, reset, factors, rate)
    window["saturation_in_days"] = round(saturation, 1) if saturation is not None else None
    # La couleur suit la projection, pas le pourcentage brut.
    if window["percent"] >= 100:
        window["state"] = "exhausted"
    elif window["projected_percent"] >= 100:
        window["state"] = "over"
    elif window["projected_percent"] >= 90:
        window["state"] = "warn"
    else:
        window["state"] = "ok"


# --------------------------------------------------------------------------
# Historique
# --------------------------------------------------------------------------


def open_state_db() -> sqlite3.Connection:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(STATE_DB)
    db.execute(
        """CREATE TABLE IF NOT EXISTS snapshots (
               ts INTEGER NOT NULL,
               window TEXT NOT NULL,
               percent REAL NOT NULL,
               resets_at TEXT NOT NULL,
               PRIMARY KEY (ts, window)
           )"""
    )
    return db


def store_snapshots(db: sqlite3.Connection, windows: dict, now: datetime) -> None:
    ts = int(now.timestamp()) // 60 * 60
    for name, data in windows.items():
        db.execute(
            "INSERT OR REPLACE INTO snapshots(ts, window, percent, resets_at) VALUES (?,?,?,?)",
            (ts, name, data["percent"], data["resets_at"]),
        )
    db.execute("DELETE FROM snapshots WHERE ts < ?", (int(now.timestamp()) - 90 * 86400,))
    db.commit()


def window_snapshots(db: sqlite3.Connection, name: str, resets_at_iso: str, since: datetime):
    rows = db.execute(
        "SELECT ts, percent FROM snapshots WHERE window=? AND resets_at=? AND ts>=? ORDER BY ts",
        (name, resets_at_iso, int(since.timestamp())),
    ).fetchall()
    return [(int(ts), float(pct)) for ts, pct in rows]


def daily_series(db: sqlite3.Connection, name: str, days: int = 14) -> list[dict]:
    """Variation du pourcentage de quota par jour.

    `percent` = ce que la journée a consommé (fin de journée moins fin de la
    veille), et non le niveau absolu atteint. Un reset de quota remet le
    compteur à zéro : la journée repart de sa propre consommation.
    """
    now = datetime.now().astimezone()
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # Un jour de marge avant la fenêtre pour calculer la première variation.
    since = start - timedelta(days=1)
    rows = db.execute(
        "SELECT ts, percent FROM snapshots WHERE window=? AND ts>=? ORDER BY ts",
        (name, int(since.timestamp())),
    ).fetchall()
    by_day: dict[str, float] = {}
    for ts, pct in rows:
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        by_day[day] = max(by_day.get(day, 0.0), float(pct))

    series = []
    previous = by_day.get((start - timedelta(days=1)).strftime("%Y-%m-%d"))
    for i in range(days):
        day = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        current = by_day.get(day)
        if current is None:
            delta = 0.0
        elif previous is None:
            delta = current
        elif current >= previous:
            delta = current - previous
        else:
            delta = current  # nouveau mois : le quota est reparti de zéro
        series.append({"date": day, "percent": round(delta, 1)})
        if current is not None:
            previous = current
    return series


# --------------------------------------------------------------------------
# Tokens locaux (proxy d'activité)
# --------------------------------------------------------------------------


def quota_tokens_since(start_ms: int) -> int:
    """Tokens opencode-go consommés depuis un instant (ms epoch)."""
    if not OPENCODE_DB.exists():
        return 0
    tokens_expr = (
        "COALESCE(json_extract(data,'$.tokens.input'),0)"
        " + COALESCE(json_extract(data,'$.tokens.output'),0)"
        " + COALESCE(json_extract(data,'$.tokens.reasoning'),0)"
    )
    try:
        con = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute(
                f"""SELECT SUM({tokens_expr}) FROM session_message
                    WHERE type='assistant' AND time_created >= ?
                      AND json_extract(data,'$.model.providerID') = 'opencode-go'
                      AND json_extract(data,'$.model.id') NOT LIKE '%-free'""",
                (start_ms,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0)


def _project_label(directory: str) -> str:
    """Nom lisible : les worktrees T3 sont ramenés au projet d'origine."""
    if not directory:
        return "?"
    parts = Path(directory).parts
    if ".t3" in parts:
        i = parts.index(".t3")
        if i + 2 < len(parts) and parts[i + 1] == "worktrees":
            return parts[i + 2]
    if Path(directory) == HOME:
        return "home"
    return Path(directory).name or directory


def t3_threads_daily(since_day: str) -> dict[str, dict]:
    """Fils et runs par jour depuis la base de T3 Code (statev2.sqlite).

    Les « sessions » visibles dans T3 sont des fils (threads) ; un fil contient
    plusieurs runs. C'est cette base qui fait référence, pas les sessions
    internes du provider opencode.
    """
    stats: dict[str, dict] = {}
    if not T3_DB.exists():
        return stats
    try:
        con = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=3)
        try:
            for day, runs, threads in con.execute(
                """SELECT date(requested_at,'localtime') AS d, COUNT(*),
                          COUNT(DISTINCT thread_id)
                   FROM orchestration_v2_projection_runs
                   WHERE requested_at >= ? GROUP BY d""",
                (since_day,),
            ):
                if day:
                    stats[day] = {
                        "runs": int(runs or 0),
                        "threads": int(threads or 0),
                        "top_threads": [],
                    }
            rows = con.execute(
                """SELECT date(r.requested_at,'localtime') AS d,
                          COALESCE(t.title, '(sans titre)') AS title,
                          COALESCE(p.title, '') AS project,
                          COUNT(*) AS runs
                   FROM orchestration_v2_projection_runs r
                   JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
                   LEFT JOIN projection_projects p ON p.project_id = t.project_id
                   WHERE r.requested_at >= ?
                   GROUP BY d, r.thread_id
                   ORDER BY runs DESC""",
                (since_day,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return stats
    for day, title, project, runs in rows:
        entry = stats.setdefault(day, {"runs": 0, "threads": 0, "top_threads": []})
        if len(entry["top_threads"]) < 3:
            entry["top_threads"].append(
                {"title": title, "project": project, "runs": int(runs or 0)}
            )
    return stats


def local_stats(days: int = 28, month_days: int = 30, chart_days: int = 14) -> dict:
    """Tokens par jour, modèles, projets et heures de consommation."""
    result = {
        "tokens": [],
        "days": [],
        "weekday": [],
        "weekend_ratio": None,
        "active_days_per_week": None,
        "profile_days": 0,
        "today_tokens": 0,
        "baseline_tokens": None,
        "habit_ratio": None,
        "models": [],
        "projects": [],
        "free_models": [],
        "free_tokens": 0,
        "paid_tokens": 0,
        "free_share": 0.0,
        "hourly": [0] * 24,
    }
    if not OPENCODE_DB.exists():
        return result

    now = datetime.now(UTC)
    month_ms = int((now - timedelta(days=month_days)).timestamp() * 1000)
    tokens_expr = (
        "COALESCE(json_extract(data,'$.tokens.input'),0)"
        " + COALESCE(json_extract(data,'$.tokens.output'),0)"
        " + COALESCE(json_extract(data,'$.tokens.reasoning'),0)"
    )

    try:
        con = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=3)
        try:
            # Un seul balayage des messages, découpé par jour, modèle et heure :
            # les agrégats (jour, modèle, projet, heure de pointe, gratuits)
            # sont ensuite calculés en Python.
            rows = con.execute(
                f"""SELECT date(time_created/1000,'unixepoch','localtime') AS d,
                           json_extract(data,'$.model.id') AS m,
                           CAST(strftime('%H', time_created/1000,'unixepoch','localtime') AS INTEGER) AS h,
                           session_id,
                           SUM({tokens_expr}) AS t,
                           COUNT(*) AS n
                    FROM session_message
                    WHERE type='assistant' AND time_created >= ?
                      AND json_extract(data,'$.model.providerID') = 'opencode-go'
                      AND json_extract(data,'$.model.id') IS NOT NULL
                    GROUP BY d, m, h, session_id""",
                (month_ms,),
            ).fetchall()
            directories = {
                row[0]: row[1] for row in con.execute("SELECT id, directory FROM session_v2")
            }
            projects = con.execute(
                """SELECT directory,
                          SUM(tokens_input + tokens_output + tokens_reasoning) AS t
                   FROM session_v2
                   WHERE time_created >= ?
                     AND json_extract(model,'$.providerID') = 'opencode-go'
                     AND json_extract(model,'$.id') NOT LIKE '%-free'
                   GROUP BY directory""",
                (month_ms,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return result

    paid_daily: dict[str, int] = {}
    free_daily: dict[str, int] = {}
    paid_models: dict[str, int] = {}
    free_models: dict[str, int] = {}
    models_daily: dict[str, dict[str, int]] = {}
    projects_daily: dict[str, dict[str, int]] = {}
    messages_daily: dict[str, int] = {}
    peak_daily: dict[str, tuple[int, int]] = {}
    paid_hourly = [0] * 24
    for day, model, hour, session_id, tokens, count in rows:
        if not day or not model:
            continue
        tokens = int(tokens or 0)
        name = str(model)
        if name.endswith("-free"):
            free_daily[day] = free_daily.get(day, 0) + tokens
            free_models[name] = free_models.get(name, 0) + tokens
            continue
        paid_daily[day] = paid_daily.get(day, 0) + tokens
        paid_models[name] = paid_models.get(name, 0) + tokens
        bucket = models_daily.setdefault(day, {})
        bucket[name] = bucket.get(name, 0) + tokens
        label = _project_label(directories.get(session_id) or "")
        project_bucket = projects_daily.setdefault(day, {})
        project_bucket[label] = project_bucket.get(label, 0) + tokens
        messages_daily[day] = messages_daily.get(day, 0) + int(count or 0)
        if hour is not None and 0 <= int(hour) < 24:
            paid_hourly[int(hour)] += tokens
        if tokens > peak_daily.get(day, (0, 0))[1]:
            peak_daily[day] = (int(hour or 0), tokens)

    for day in sorted(paid_daily):
        result["tokens"].append({"date": day, "tokens": paid_daily[day]})

    # Profil hebdomadaire : moyenne de tokens par jour de semaine sur 4 semaines.
    day_map = paid_daily
    today_date = datetime.now().date()
    start_date = today_date - timedelta(days=days - 1)
    weekday_totals = [0.0] * 7
    weekday_counts = [0] * 7
    active_days = 0
    for i in range(days):
        current = start_date + timedelta(days=i)
        tokens = day_map.get(current.isoformat(), 0)
        dow = (current.weekday() + 1) % 7  # 0 = dimanche
        weekday_totals[dow] += tokens
        weekday_counts[dow] += 1
        if tokens > 50_000:
            active_days += 1
    weekday_avg = [
        weekday_totals[i] / weekday_counts[i] if weekday_counts[i] else 0.0 for i in range(7)
    ]
    overall_avg = sum(weekday_avg) / 7
    if overall_avg > 0:
        result["weekday"] = [
            {
                "dow": i,
                "tokens": int(weekday_avg[i]),
                "factor": round(weekday_avg[i] / overall_avg, 3),
            }
            for i in range(7)
        ]
        weekdays = sum(weekday_avg[1:6]) / 5
        weekend = (weekday_avg[0] + weekday_avg[6]) / 2
        if weekdays > 0:
            result["weekend_ratio"] = round(weekend / weekdays - 1, 3)
        result["active_days_per_week"] = round(active_days / days * 7, 1)
        result["profile_days"] = days

    # La courbe du popup reste sur 14 jours pour rester lisible.
    result["tokens"] = result["tokens"][-chart_days:]

    # Modèles gratuits : comptés à part, ils ne pèsent pas sur le quota.
    free_total = sum(free_daily.values())
    paid_total = sum(paid_daily.values())
    result["free_tokens"] = free_total
    result["paid_tokens"] = paid_total
    total_all = free_total + paid_total
    result["free_share"] = round(free_total / total_all, 3) if total_all else 0.0
    result["free_models"] = [
        {"name": name, "tokens": tokens}
        for name, tokens in sorted(free_models.items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]

    # Détail des derniers jours, utilisé par le résumé quotidien.
    result["days"] = [
        {
            "date": entry["date"],
            "tokens": entry["tokens"],
            "free_tokens": free_daily.get(entry["date"], 0),
            "messages": messages_daily.get(entry["date"], 0),
            "peak_hour": peak_daily.get(entry["date"], (None, 0))[0],
            "models": [
                {"name": name, "tokens": tokens}
                for name, tokens in sorted(
                    models_daily.get(entry["date"], {}).items(),
                    key=lambda kv: kv[1],
                    reverse=True,
                )[:3]
            ],
            "projects": [
                {"name": name, "tokens": tokens}
                for name, tokens in sorted(
                    projects_daily.get(entry["date"], {}).items(),
                    key=lambda kv: kv[1],
                    reverse=True,
                )[:3]
            ],
        }
        for entry in result["tokens"]
    ]

    # Fils et runs T3 : la référence pour l'activité de dev.
    t3 = t3_threads_daily(result["days"][0]["date"]) if result["days"] else {}
    for entry in result["days"]:
        extra = t3.get(entry["date"]) or {}
        entry["threads"] = extra.get("threads", 0)
        entry["runs"] = extra.get("runs", 0)
        entry["top_threads"] = extra.get("top_threads", [])

    today = datetime.now().strftime("%Y-%m-%d")
    if result["tokens"] and result["tokens"][-1]["date"] == today:
        result["today_tokens"] = result["tokens"][-1]["tokens"]
    past = [d["tokens"] for d in result["tokens"] if d["date"] != today][-7:]
    past = [t for t in past if t > 0]
    if len(past) >= 3:
        baseline = int(sum(past) / len(past))
        result["baseline_tokens"] = baseline
        if baseline > 0:
            result["habit_ratio"] = round(result["today_tokens"] / baseline, 2)

    total_models = sum(paid_models.values())
    if total_models > 0:
        result["models"] = [
            {
                "name": name,
                "tokens": tokens,
                "share": round(tokens / total_models, 3),
            }
            for name, tokens in sorted(paid_models.items(), key=lambda kv: kv[1], reverse=True)[:5]
        ]

    by_project: dict[str, int] = {}
    for directory, tokens in projects:
        label = _project_label(directory or "")
        by_project[label] = by_project.get(label, 0) + int(tokens or 0)
    total_projects = sum(by_project.values())
    if total_projects > 0:
        result["projects"] = [
            {"name": name, "tokens": tokens, "share": round(tokens / total_projects, 3)}
            for name, tokens in sorted(by_project.items(), key=lambda kv: kv[1], reverse=True)[:5]
        ]

    result["hourly"] = paid_hourly

    return result


def add_today_budget(payload: dict, stats: dict, now: datetime) -> None:
    """Part du budget du jour déjà consommée (100 % = pile dans les temps).

    Le budget du jour est la référence : le quota restant est réparti sur les
    jours qui restent, donc un dépassement se rattrape par petites touches au
    lieu d'être ponctionné d'un coup le lendemain.
    """
    window = payload["windows"].get("monthly")
    if not window:
        return
    weekday = stats.get("weekday") or []
    factors = [float(d["factor"]) for d in weekday] if len(weekday) == 7 else [1.0] * 7
    if not any(factors):
        factors = [1.0] * 7
    start = parse_iso_utc(window["window_start"]).astimezone()
    reset = parse_iso_utc(window["resets_at"]).astimezone()
    now_local = now.astimezone()
    remaining_units = weighted_units(now_local, reset, factors)
    if remaining_units <= 0.1:
        return
    today_dow = (now_local.weekday() + 1) % 7
    # Pourcentage non arrondi : le budget du jour reste juste au centième.
    remaining_percent = max(100.0 - window["percent"], 0.0)
    budget_today = remaining_percent / remaining_units * factors[today_dow]
    if budget_today <= 0:
        return

    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    tokens_window = quota_tokens_since(int(start.timestamp() * 1000))
    tokens_today = quota_tokens_since(int(midnight.timestamp() * 1000))
    if tokens_window >= 1_000_000 and window["percent"] > 0:
        per_token = window["percent"] / tokens_window
        used_today = tokens_today * per_token
        source = "tokens"
    else:
        # Repli : delta de quota entre le premier relevé du jour et maintenant.
        used_today = 0.0
        source = "relevés"
        db = open_state_db()
        row = db.execute(
            "SELECT percent FROM snapshots WHERE window='monthly' AND ts >= ? ORDER BY ts LIMIT 1",
            (int(midnight.timestamp()),),
        ).fetchone()
        db.close()
        if row is None:
            return
        used_today = max(window["percent"] - float(row[0]), 0.0)

    ratio = used_today / budget_today
    overspend = max(used_today - budget_today, 0.0)
    # Le dépassement est déjà étalé sur tout le reste du mois : on l'annonce
    # par jour pour que le coût réel se voie, et il reste minime.
    catchup_days = max(round(window.get("remaining_days") or 0), 1)
    stats["today_quota_percent"] = round(used_today, 2)
    stats["today_budget_percent"] = round(budget_today, 2)
    stats["today_budget_ratio"] = round(ratio, 3)
    stats["today_budget_state"] = today_budget_state(ratio)
    stats["today_budget_left_percent"] = round(max(budget_today - used_today, 0.0), 2)
    stats["today_overspend_percent"] = round(overspend, 2)
    stats["today_catchup_days"] = catchup_days
    stats["today_catchup_per_day"] = round(overspend / catchup_days, 3)
    stats["today_budget_source"] = source

    # Budget de demain, pour préparer la journée : même répartition, un jour
    # plus tard, avec le facteur du jour de semaine concerné.
    tomorrow = (now_local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_units = weighted_units(tomorrow, reset, factors)
    if tomorrow < reset and tomorrow_units > 0.1:
        tomorrow_dow = (tomorrow.weekday() + 1) % 7
        stats["tomorrow_date"] = tomorrow.strftime("%Y-%m-%d")
        stats["tomorrow_dow"] = tomorrow_dow
        stats["tomorrow_budget_percent"] = round(
            remaining_percent / tomorrow_units * factors[tomorrow_dow], 2
        )

    # La couleur du quota suit le budget du jour, pas une projection qui
    # extrapole les erreurs passées : respecter le budget du jour suffit.
    if window["percent"] >= 100:
        window["state"] = "exhausted"
    else:
        window["state"] = stats["today_budget_state"]


# --------------------------------------------------------------------------
# Statistiques de dev (lignes commitées, sessions)
# --------------------------------------------------------------------------


def dev_config() -> dict:
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        data = json.loads(CONFIG_JSON.read_text())
        dev = data.get("dev")
        if isinstance(dev, dict):
            return dev
    return {}


def find_repos() -> list[Path]:
    """Dépôts Git sous les racines configurées, sans les dossiers ignorés."""
    config = dev_config()
    roots = [Path(p).expanduser() for p in (config.get("roots") or ["~/Documents/dev"])]
    skip = set(config.get("exclude") or ["forks", "archives"])
    repos = []
    for root in roots:
        if not root.is_dir():
            continue
        stack = [(root, 0)]
        while stack:
            path, depth = stack.pop()
            if (path / ".git").exists():
                repos.append(path)
                continue
            if depth >= DEV_MAX_DEPTH:
                continue
            with contextlib.suppress(OSError):
                for child in path.iterdir():
                    if not child.is_dir() or child.name.startswith("."):
                        continue
                    if child.name in skip:
                        continue
                    stack.append((child, depth + 1))
    return sorted(repos)


def is_noise_path(path: str) -> bool:
    lowered = path.lower()
    if lowered.endswith(NOISE_SUFFIXES):
        return True
    return any(part in NOISE_PARTS for part in Path(lowered).parts)


def git_day_lines(repo: Path, day_start: datetime, day_end: datetime) -> dict:
    """Commits et lignes du jour dans un dépôt, toutes branches locales."""
    command = [
        "git",
        "-C",
        str(repo),
        "log",
        "--all",
        "--since",
        day_start.isoformat(),
        "--until",
        day_end.isoformat(),
        "--pretty=tformat:%x01",
        "--numstat",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"added": 0, "removed": 0, "files": 0, "commits": 0}
    if result.returncode != 0:
        return {"added": 0, "removed": 0, "files": 0, "commits": 0}
    added = removed = files = 0
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        raw_added, raw_removed, path = parts
        if not raw_added.isdigit() or not raw_removed.isdigit():
            continue
        if is_noise_path(path):
            continue
        added += int(raw_added)
        removed += int(raw_removed)
        files += 1
    return {
        "added": added,
        "removed": removed,
        "files": files,
        "commits": result.stdout.count("\x01"),
    }


def scan_dev_day(day) -> dict:
    start = datetime(day.year, day.month, day.day).astimezone()
    end = start + timedelta(days=1)
    total = {"added": 0, "removed": 0, "files": 0, "commits": 0, "repos": []}
    for repo in find_repos():
        stats = git_day_lines(repo, start, end)
        if not stats["added"] and not stats["removed"] and not stats["commits"]:
            continue
        total["added"] += stats["added"]
        total["removed"] += stats["removed"]
        total["files"] += stats["files"]
        total["commits"] += stats["commits"]
        total["repos"].append({"name": _project_label(str(repo)), **stats})
    total["repos"].sort(key=lambda item: item["added"] + item["removed"], reverse=True)
    total["repos"] = total["repos"][:5]
    return total


def update_dev_days(lookback: int = 3) -> dict:
    """Complète dev.json pour les derniers jours, une seule fois par jour.

    Tourne à chaque relevé mais ne rescanne pas un jour déjà connu : au pire
    trois jours sont calculés au premier lancement, puis un seul par nuit.
    """
    data: dict = {"generated_at": None, "days": {}}
    with contextlib.suppress(OSError, ValueError, AttributeError):
        loaded = json.loads(DEV_JSON.read_text())
        if isinstance(loaded.get("days"), dict):
            data = loaded
    today = datetime.now().astimezone().date()
    changed = False
    for offset in range(1, lookback + 1):
        day = today - timedelta(days=offset)
        key = day.isoformat()
        if key in data["days"]:
            continue
        data["days"][key] = scan_dev_day(day)
        changed = True
    if changed:
        data["generated_at"] = datetime.now(UTC).isoformat()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        DEV_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    return data


# --------------------------------------------------------------------------
# Synchronisation vers un serveur (résumé quotidien par mail)
# --------------------------------------------------------------------------


def push_target() -> tuple[str, str] | None:
    """Cible du push : (hôte ssh, chemin distant), depuis ~/.config/opencode-meter/config.json."""
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        data = json.loads(CONFIG_JSON.read_text())
        push = data.get("push") or {}
        host = str(push.get("host") or "").strip()
        path = str(push.get("path") or "").strip()
        if host and path:
            return host, path
    return None


def push_usage(target: tuple[str, str]) -> bool:
    """Copie usage.json et dev.json sur le serveur. Au mieux, sans jamais échouer."""
    host, path = target
    ok = push_file(host, path, USAGE_JSON.read_bytes())
    if DEV_JSON.exists():
        sibling = str(Path(path).with_name("dev.json"))
        ok = push_file(host, sibling, DEV_JSON.read_bytes()) and ok
    return ok


def push_file(host: str, path: str, payload: bytes) -> bool:
    remote_dir = str(Path(path).parent)
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        host,
        f"mkdir -p {shlex.quote(remote_dir)} && cat > {shlex.quote(path)}",
    ]
    try:
        result = subprocess.run(
            command,
            input=payload,
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# --------------------------------------------------------------------------
# Notification
# --------------------------------------------------------------------------


def maybe_notify(payload: dict, previous: dict) -> bool:
    monthly = payload["windows"].get("monthly")
    if not monthly:
        return False
    stats = payload.get("stats") or {}
    ratio = stats.get("today_budget_ratio")
    # Seul le budget du jour déclenche une alerte : le reste n'est que du bruit.
    triggered = (ratio is not None and ratio > TODAY_WARN_RATIO) or monthly["percent"] >= 100

    today = datetime.now().strftime("%Y-%m-%d")
    if not triggered or previous.get("last_date") == today:
        return False

    if monthly["percent"] >= 100:
        title = "OpenCode Meter : quota épuisé"
        body = f"Quota mensuel épuisé, reset dans {fmt_duration(monthly['reset_in_seconds'])}."
    else:
        title = "OpenCode Meter : budget du jour dépassé"
        body = (
            f"{stats['today_quota_percent']:.1f} % du quota utilisés aujourd'hui "
            f"pour un budget de {stats['today_budget_percent']:.1f} % "
            f"({ratio * 100:.0f} % du budget du jour).\n"
        )
        if stats.get("today_catchup_per_day"):
            body += (
                f"Rattrapage lissé sur {stats['today_catchup_days']} j : "
                f"{stats['today_catchup_per_day']:.2f} %/j, sans blocage."
            )
        else:
            body += "Le quota restant se répartit sur les jours qui restent."
    if not send_notification(title, body):
        return False
    payload.setdefault("notify", {})["last_date"] = today
    return True


def send_notification(title: str, body: str) -> bool:
    """Notification KDE via D-Bus, avec repli sur kdialog puis notify-send."""
    icon = "office-chart-bar"
    attempts = [
        [
            "gdbus",
            "call",
            "--session",
            "--dest",
            "org.freedesktop.Notifications",
            "--object-path",
            "/org/freedesktop/Notifications",
            "--method",
            "org.freedesktop.Notifications.Notify",
            "OpenCode Meter",
            "0",
            icon,
            title,
            body,
            "[]",
            "{}",
            "8000",
        ],
        ["kdialog", "--title", "OpenCode Meter", "--passivepopup", body, "10"],
        ["notify-send", "-a", "OpenCode Meter", "-i", icon, title, body],
    ]
    for command in attempts:
        if not shutil.which(command[0]):
            continue
        try:
            result = subprocess.run(command, capture_output=True, timeout=8, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return True
    return False


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def fmt_duration(seconds: int) -> str:
    if seconds <= 0:
        return "maintenant"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} j {hours} h"
    if hours:
        return f"{hours} h {minutes:02d}"
    return f"{minutes} min"


def print_human(payload: dict) -> None:
    if not payload.get("ok"):
        print(f"❌ {payload.get('error') or 'erreur inconnue'}", file=sys.stderr)
        return

    bold = "\033[1m"
    dim = "\033[2m"
    colors = {
        "ok": "\033[32m",
        "warn": "\033[33m",
        "over": "\033[31m",
        "exhausted": "\033[31m",
    }
    reset = "\033[0m"

    print(f"{bold}OpenCode Go{reset} {dim}(maj {payload['generated_at'][11:16]} UTC){reset}")
    for name in WINDOWS:
        w = payload["windows"][name]
        color = colors.get(w["state"], "")
        bar_width = 24
        filled = round(w["percent"] / 100 * bar_width)
        bar = "█" * filled + "░" * (bar_width - filled)
        print(
            f"  {w['label']:<8} {color}{bar}{reset} {w['percent']:5.1f} %"
            f"  {dim}reset dans {fmt_duration(w['reset_in_seconds'])}{reset}"
        )
        if w["sustainable_per_day"] is not None:
            print(
                f"  {dim}{'':<8} rythme {w['pace_per_day']:.1f} %/j ({w['pace_source']}) · "
                f"soutenable {w['sustainable_per_day']:.1f} %/j · "
                f"projection {w['projected_percent']:.0f} %"
                f"{' (habitudes)' if w.get('projection_source') == 'habitudes' else ''}{reset}"
            )
        else:
            print(
                f"  {dim}{'':<8} rythme {w['pace_per_day']:.1f} %/j ({w['pace_source']}) · "
                f"projection {w['projected_percent']:.0f} %"
                f"{' (habitudes)' if w.get('projection_source') == 'habitudes' else ''}{reset}"
            )
    stats = payload.get("stats") or {}
    if stats.get("weekend_ratio") is not None or stats.get("active_days_per_week"):
        habit = f"  {dim}profil : {stats.get('active_days_per_week')} j actifs/7"
        if stats.get("weekend_ratio") is not None:
            habit += f" · week-end {stats['weekend_ratio'] * 100:+.0f} %"
        print(f"{habit}{reset}")
    if stats.get("today_budget_ratio") is not None:
        state = stats.get("today_budget_state", "ok")
        line = (
            f"  {colors.get(state, '')}aujourd'hui : "
            f"{stats['today_budget_ratio'] * 100:.0f} % du budget du jour{reset} "
            f"{dim}({stats['today_quota_percent']:.1f} / "
            f"{stats['today_budget_percent']:.1f} % du quota"
        )
        if stats.get("today_catchup_per_day"):
            line += (
                f" · dépassement lissé sur {stats['today_catchup_days']} j "
                f"({stats['today_catchup_per_day']:.2f} %/j)"
            )
        print(f"{line}){reset}")
    if stats.get("today_tokens"):
        line = f"  {dim}aujourd'hui : {stats['today_tokens']:,} tokens"
        if stats.get("habit_ratio") is not None:
            line += f" ({stats['habit_ratio']:.1f}× ta moyenne 7 j)"
        print(f"{line}{reset}")
    for m in (stats.get("models") or [])[:3]:
        print(f"  {dim}  {m['name']:<26} {m['share'] * 100:4.0f} %{reset}")
    for p in (stats.get("projects") or [])[:3]:
        print(f"  {dim}  {p['name']:<26} {p['share'] * 100:4.0f} %  projet{reset}")


def setup_cookies() -> int:
    """Stocke interactivement les cookies de session Console."""
    print("Récupération des cookies Console (DevTools → Network → Headers).")
    cookie = input("Colle le header Cookie (ou __Host-console_session=...) : ").strip()
    org = input("Colle la valeur du header x-org-id : ").strip()
    if not cookie or not org:
        print("Valeurs manquantes.", file=sys.stderr)
        return 1
    if "=" not in cookie:
        cookie = f"__Host-console_session={cookie}"
    CONSOLE_COOKIES.parent.mkdir(parents=True, exist_ok=True)
    CONSOLE_COOKIES.write_text(json.dumps({"cookie": cookie, "org": org}, ensure_ascii=False))
    try:
        CONSOLE_COOKIES.chmod(0o600)
    except OSError:
        pass
    # Vérification
    status = fetch_go_status(cookie, org)
    if status:
        print("OK : go/status accessible.")
        for w, m in status.items():
            print(f"  {w}: {m['percent']:.1f} %")
    else:
        print("Attention : go/status inaccessible avec ces valeurs.", file=sys.stderr)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Suivi du quota OpenCode Go")
    parser.add_argument("--json", action="store_true", help="affiche le JSON complet")
    parser.add_argument(
        "--notify", action="store_true", help="notifie en cas de dépassement (1×/jour)"
    )
    parser.add_argument("--quiet", action="store_true", help="n'affiche rien en cas de succès")
    parser.add_argument(
        "--no-push", action="store_true", help="ne synchronise pas usage.json vers le serveur"
    )
    parser.add_argument(
        "--setup-cookies",
        action="store_true",
        help="stocke interactivement les cookies de session Console (go/status)",
    )
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args()

    if args.setup_cookies:
        return setup_cookies()

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    previous: dict = {}
    with contextlib.suppress(OSError, ValueError):
        previous = json.loads(USAGE_JSON.read_text())

    payload: dict = {
        "generated_at": now.isoformat(),
        "ok": False,
        "error": None,
        "provider": "opencode-go",
        "windows": {},
        "monthly_series": [],
        "tokens": [],
        "stats": {},
        "notify": previous.get("notify", {}),
    }

    api_key = read_api_key()
    if not api_key:
        payload["error"] = "clé API opencode-go introuvable (~/.local/share/opencode/account.json)"
    else:
        try:
            raw = fetch_usage(api_key, timeout=args.timeout)
            # Source vérifiée : go/status (coûts exacts) prime sur l'API usage.
            cookie, org = read_console_cookies()
            go_status = (
                fetch_go_status(cookie, org, timeout=args.timeout) if cookie and org else None
            )
            if go_status:
                for name in WINDOWS:
                    if name in go_status and "percent" in go_status[name]:
                        raw[name]["percent"] = round(go_status[name]["percent"], 2)
                        payload.setdefault("go_status", {})[name] = go_status[name]
            db = open_state_db()
            store_snapshots(db, raw, now)
            for name in WINDOWS:
                resets_at = parse_iso_utc(raw[name]["resets_at"])
                start = window_start(name, resets_at)
                snaps = window_snapshots(db, name, resets_at.isoformat(), start)
                payload["windows"][name] = build_window(name, raw[name], now, snaps)
            payload["monthly_series"] = daily_series(db, "monthly")
            db.close()
            stats = local_stats()
            payload["stats"] = stats
            payload["tokens"] = stats["tokens"]
            for name in ("weekly", "monthly"):
                if name in payload["windows"]:
                    apply_activity_profile(payload["windows"][name], stats, now)
            add_today_budget(payload, stats, now)
            payload["ok"] = True
        except urllib.error.HTTPError as exc:
            payload["error"] = f"HTTP {exc.code} : quota indisponible"
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            payload["error"] = f"{type(exc).__name__}: {exc}"

    if args.notify:
        try:
            maybe_notify(payload, previous)
        except Exception as exc:  # noqa: BLE001  # une notification ne doit jamais faire échouer le relevé
            print(f"notification: {type(exc).__name__}: {exc}", file=sys.stderr)

    USAGE_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=1))

    target = None if args.no_push else push_target()
    if target:
        with contextlib.suppress(Exception):
            update_dev_days()
        if not push_usage(target):
            print("push: synchronisation du serveur indisponible", file=sys.stderr)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    elif not args.quiet:
        print_human(payload)
    elif not payload["ok"]:
        # Le timer ne doit pas échouer sur une panne réseau, mais on garde une trace.
        print(f"opencode-meter: {payload['error']}", file=sys.stderr)
    return 0 if payload["ok"] or args.notify else 1


if __name__ == "__main__":
    sys.exit(main())
