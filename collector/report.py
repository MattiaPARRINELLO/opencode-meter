#!/usr/bin/env python3
"""Résumé quotidien OpenCode Meter : rendu texte + HTML, envoi par mail.

Lit le usage.json produit par collect.py (localement ou sur un serveur après
push) et raconte la journée écoulée : tokens, quota, habitudes, modèles gratuits,
puis l'activité de dev (fils T3, commits, lignes, PR et issues GitHub).
Aucune dépendance hors bibliothèque standard, compatible Python 3.9.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date as Date
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

DOW_NAMES = ["dimanche", "lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi"]
MONTH_NAMES = [
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]
STATE_LABELS = {
    "ok": "dans les temps",
    "warn": "à surveiller",
    "over": "au-dessus du rythme",
    "exhausted": "quota épuisé",
}
STATE_COLORS = {
    "ok": "#16a34a",
    "warn": "#d97706",
    "over": "#dc2626",
    "exhausted": "#dc2626",
}
ACCENT = "#2563eb"
INK = "#0f172a"
MUTED = "#64748b"
BORDER = "#e2e8f0"
PAPER = "#f4f6fa"


# --------------------------------------------------------------------------
# Formatage
# --------------------------------------------------------------------------


def fmt_int(value: float) -> str:
    return f"{round(value):,}".replace(",", " ")


def fmt_m(value: float) -> str:
    return f"{value / 1e6:.2f} M".replace(".", ",")


def fmt_pct(value: float, digits: int = 1) -> str:
    return f"{value:.{digits}f} %".replace(".", ",")


def fmt_ratio(value: float) -> str:
    return f"{value:.1f}×".replace(".", ",")


def fmt_hour(hour: int | None) -> str:
    if hour is None:
        return "n/d"
    return f"{int(hour)} h"


def long_date(day: str) -> str:
    current = Date.fromisoformat(day)
    return (
        f"{DOW_NAMES[(current.weekday() + 1) % 7]} {current.day} {MONTH_NAMES[current.month - 1]}"
    )


# --------------------------------------------------------------------------
# Lecture et sélection du jour
# --------------------------------------------------------------------------


def load_payload(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def available_days(payload: dict) -> list[dict]:
    return (payload.get("stats") or {}).get("days") or []


def pick_day(payload: dict, wanted: str | None = None) -> dict | None:
    """Jour à raconter : celui demandé, sinon le dernier jour complet, sinon le dernier.

    Au petit matin (relevé de 0 h), la journée qui vient de commencer est encore
    vide : on raconte la veille. Si le PC s'est arrêté en soirée, la dernière
    journée commencée reste la bonne.
    """
    days = [day for day in available_days(payload) if day.get("date")]
    if not days:
        return None
    if wanted:
        for day in days:
            if day.get("date") == wanted:
                return day
        return None
    last = days[-1]
    generated = parse_time(payload.get("generated_at"))
    if generated is not None:
        local = generated.astimezone()
        if last["date"] == local.date().isoformat() and local.hour < 6 and len(days) > 1:
            last = days[-2]
    return last


# --------------------------------------------------------------------------
# Journée de dev : lignes locales et activité GitHub
# --------------------------------------------------------------------------

GITHUB_API = "https://api.github.com"
GITHUB_GRAPHQL = GITHUB_API + "/graphql"


def load_dev(dev_path: Path, day_date: str) -> dict | None:
    """Lignes commitées du jour, depuis dev.json produit par le collecteur."""
    try:
        data = json.loads(dev_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = (data.get("days") or {}).get(day_date)
    return entry if isinstance(entry, dict) else None


def read_token(path: Path) -> str | None:
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def github_call(url: str, token: str, payload: dict | None = None) -> dict | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "opencode-meter/1.0",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def github_search_count(query: str, token: str) -> int | None:
    url = f"{GITHUB_API}/search/issues?per_page=1&q={urllib.parse.quote(query)}"
    payload = github_call(url, token)
    total = (payload or {}).get("total_count")
    return int(total) if isinstance(total, int) else None


def github_stats(day_date: str, token: str, cache_path: Path) -> dict | None:
    """Commits, PR et issues du jour, mis en cache pour éviter de repayer l'appel."""
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(cached, dict) and cached.get("date") == day_date:
            return cached
    except (OSError, ValueError):
        cached = None

    start = datetime.fromisoformat(day_date + "T00:00:00").astimezone()
    end = start + timedelta(days=1)
    query = (
        "query($from: DateTime!, $to: DateTime!){ viewer { contributionsCollection("
        "from:$from, to:$to){ totalCommitContributions totalPullRequestContributions "
        "totalIssueContributions totalPullRequestReviewContributions } } }"
    )
    payload = github_call(
        GITHUB_GRAPHQL,
        token,
        {
            "query": query,
            "variables": {
                "from": start.astimezone(timezone.utc).isoformat(),
                "to": end.astimezone(timezone.utc).isoformat(),
            },
        },
    )
    if not payload or payload.get("errors"):
        return None
    try:
        collection = payload["data"]["viewer"]["contributionsCollection"]
    except (KeyError, TypeError):
        return None
    stats = {
        "date": day_date,
        "commits": int(collection.get("totalCommitContributions") or 0),
        "prs_opened": int(collection.get("totalPullRequestContributions") or 0),
        "issues_opened": int(collection.get("totalIssueContributions") or 0),
        "reviews": int(collection.get("totalPullRequestReviewContributions") or 0),
        "prs_merged": github_search_count(f"is:pr is:merged author:@me merged:{day_date}", token),
        "issues_closed": github_search_count(
            f"is:issue is:closed involves:@me closed:{day_date}", token
        ),
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return stats


# --------------------------------------------------------------------------
# Contexte
# --------------------------------------------------------------------------


def build_context(
    payload: dict,
    day: dict,
    dev: dict | None = None,
    github: dict | None = None,
) -> dict:
    stats = payload.get("stats") or {}
    days = available_days(payload)
    windows = payload.get("windows") or {}
    monthly = windows.get("monthly") or {}
    series = {
        entry.get("date"): float(entry.get("percent") or 0.0)
        for entry in payload.get("monthly_series") or []
    }
    day_date = str(day.get("date"))
    # La journée du relevé (0 h) est encore vide : on ne compare qu'à l'historique.
    history = [item for item in days if str(item.get("date")) <= day_date]
    index = next(
        (i for i, item in enumerate(history) if item.get("date") == day_date),
        len(history) - 1,
    )
    previous = [item for item in history[:index] if (item.get("tokens") or 0) > 0][-7:]
    baseline = sum(item["tokens"] for item in previous) / len(previous) if previous else None

    dow = (Date.fromisoformat(day_date).weekday() + 1) % 7
    weekday = stats.get("weekday") or []
    weekday_avg = float(weekday[dow]["tokens"]) if len(weekday) == 7 else None
    weekday_factor = float(weekday[dow]["factor"]) if len(weekday) == 7 else None

    ranked = sorted(history, key=lambda item: item.get("tokens") or 0, reverse=True)
    rank = 1 + next((i for i, item in enumerate(ranked) if item.get("date") == day_date), 0)

    free_day = int(day.get("free_tokens") or 0)
    paid_day = int(day.get("tokens") or 0)
    total_day = free_day + paid_day

    generated = parse_time(payload.get("generated_at"))
    generated_local = generated.astimezone() if generated else None
    day_end = datetime.fromisoformat(day_date + "T00:00:00").astimezone() + timedelta(days=1)
    today_local = datetime.now().astimezone().date()
    fresh = generated_local is not None and generated_local.date() == today_local
    stall_hours = None
    if generated_local is not None and day_date != today_local.isoformat():
        missing = (day_end - generated_local).total_seconds() / 3600
        if missing > 0.5:
            stall_hours = missing

    return {
        "day": day,
        "date": day_date,
        "date_long": long_date(day_date),
        "dow": dow,
        "dow_name": DOW_NAMES[dow],
        "tokens": paid_day,
        "free_tokens": free_day,
        "total_tokens": total_day,
        "messages": int(day.get("messages") or 0),
        "peak_hour": day.get("peak_hour"),
        "models": day.get("models") or [],
        "projects": day.get("projects") or [],
        "quota_percent": series.get(day_date),
        "baseline": baseline,
        "vs_baseline": (paid_day / baseline) if baseline else None,
        "weekday_avg": weekday_avg,
        "weekday_factor": weekday_factor,
        "vs_weekday": (paid_day / weekday_avg) if weekday_avg else None,
        "free_share": (free_day / total_day) if total_day else 0.0,
        "rank": rank,
        "rank_total": len(history),
        "days": history,
        "threads": int(day.get("threads") or 0),
        "runs": int(day.get("runs") or 0),
        "top_threads": _clean_threads(day.get("top_threads")),
        "dev": dev,
        "github": github,
        "weekday_profile": weekday,
        "monthly": monthly,
        "month_state": monthly.get("state", "ok"),
        "stats": stats,
        "fresh": fresh,
        "stall_hours": stall_hours,
        "generated_at": generated_local,
    }


def _clean_threads(threads) -> list[dict]:
    """T3 range parfois les fils sans projet dans un projet nommé « No project »."""
    cleaned = []
    for thread in threads or []:
        project = thread.get("project") or ""
        if project == "No project":
            project = ""
        cleaned.append({**thread, "project": project})
    return cleaned


def dev_summary(ctx: dict) -> dict:
    """Regroupe sessions, lignes locales et activité GitHub pour le rendu."""
    dev = ctx.get("dev") or {}
    gh = ctx.get("github") or {}
    repos = [item.get("name") for item in dev.get("repos") or [] if item.get("name")]
    return {
        "threads": ctx.get("threads") or 0,
        "runs": ctx.get("runs") or 0,
        "top_threads": ctx.get("top_threads") or [],
        "added": int(dev.get("added") or 0),
        "removed": int(dev.get("removed") or 0),
        "files": int(dev.get("files") or 0),
        "commits": int(dev["commits"])
        if isinstance(dev.get("commits"), int)
        else gh.get("commits"),
        "commits_local": isinstance(dev.get("commits"), int),
        "repos": repos,
        "prs_opened": gh.get("prs_opened"),
        "prs_merged": gh.get("prs_merged"),
        "issues_opened": gh.get("issues_opened"),
        "issues_closed": gh.get("issues_closed"),
        "reviews": gh.get("reviews"),
    }


def has_dev(summary: dict) -> bool:
    return bool(
        summary["threads"]
        or summary["added"]
        or summary["removed"]
        or summary["commits"]
        or summary["prs_opened"]
        or summary["issues_opened"]
    )


def insight_lines(ctx: dict) -> list[str]:
    """Trois phrases lisibles qui expliquent la journée et préparent la suivante."""
    lines = []
    if ctx["vs_weekday"] is not None:
        if ctx["vs_weekday"] >= 1.15:
            lines.append(
                f"Journée plus lourde que ton {ctx['dow_name']} habituel "
                f"({fmt_ratio(ctx['vs_weekday'])})."
            )
        elif ctx["vs_weekday"] <= 0.85:
            lines.append(
                f"Journée plus légère que ton {ctx['dow_name']} habituel "
                f"({fmt_ratio(ctx['vs_weekday'])})."
            )
        else:
            lines.append(f"Journée dans ta moyenne du {ctx['dow_name']}.")
    if ctx["quota_percent"] is not None:
        lines.append(
            f"Tu as consommé {fmt_pct(ctx['quota_percent'], 2)} du quota mensuel sur cette journée."
        )
    if ctx["free_tokens"]:
        lines.append(
            f"Les modèles gratuits ont absorbé {fmt_pct(ctx['free_share'] * 100, 0)} "
            f"de tes tokens, sans toucher au quota."
        )
    return lines


# --------------------------------------------------------------------------
# Rendu texte
# --------------------------------------------------------------------------


def render_text(ctx: dict) -> str:
    lines = [
        f"OpenCode Go · résumé du {ctx['date_long']}",
        "=" * 52,
        f"Tokens facturés    : {fmt_int(ctx['tokens'])} ({fmt_m(ctx['tokens'])})",
    ]
    if ctx["free_tokens"]:
        lines.append(f"Tokens gratuits    : {fmt_int(ctx['free_tokens'])}")
    if ctx["baseline"]:
        lines.append(
            f"Moyenne 7 jours    : {fmt_int(ctx['baseline'])}  ({fmt_ratio(ctx['vs_baseline'])})"
        )
    if ctx["weekday_avg"]:
        lines.append(
            f"Ton {ctx['dow_name']:<9} type : {fmt_int(ctx['weekday_avg'])}"
            f"  ({fmt_ratio(ctx['vs_weekday'])})"
        )
    if ctx["quota_percent"] is not None:
        lines.append(f"Quota du mois      : {fmt_pct(ctx['quota_percent'], 2)} consommés")
    lines.append(f"Messages           : {ctx['messages']}  ·  pic {fmt_hour(ctx['peak_hour'])}")
    lines.append(
        f"Rang               : {ctx['rank']}e journée sur {ctx['rank_total']} (tokens facturés)"
    )

    summary = dev_summary(ctx)
    if has_dev(summary):
        lines.append("")
        if summary["threads"]:
            lines.append(f"Fils T3            : {summary['threads']} ({summary['runs']} runs)")
        if summary["added"] or summary["removed"]:
            lines.append(
                f"Lignes commitées   : +{fmt_int(summary['added'])} / "
                f"-{fmt_int(summary['removed'])} sur {fmt_int(summary['files'])} fichiers"
            )
        if summary["commits"] is not None:
            source = "branches locales" if summary["commits_local"] else "branche par défaut"
            lines.append(f"Commits            : {summary['commits']} ({source})")
        if summary["prs_opened"] is not None:
            merged = summary["prs_merged"]
            closed = summary["issues_closed"]
            lines.append(
                f"GitHub             : {summary['prs_opened']} PR ouvertes"
                f" ({merged if merged is not None else '?'} mergées) · "
                f"{summary['issues_opened'] or 0} issues ouvertes"
                f" ({closed if closed is not None else '?'} fermées)"
            )
        if summary["repos"]:
            lines.append(f"Dépôts             : {', '.join(summary['repos'][:3])}")
        for thread in summary["top_threads"][:3]:
            project = f" · {thread['project']}" if thread.get("project") else ""
            lines.append(f"  · {thread['title']}{project} ({thread['runs']} runs)")

    month = ctx["monthly"]
    if month:
        lines.append("")
        lines.append(
            f"Mois               : {fmt_pct(month.get('percent', 0))} consommés, "
            f"reset dans {_duration(month.get('reset_in_seconds'))}"
        )
        lines.append(
            f"Projection         : {fmt_pct(month.get('projected_percent', 0), 0)} "
            f"({STATE_LABELS.get(ctx['month_state'], ctx['month_state'])})"
        )
    free_month = float(ctx["stats"].get("free_share") or 0.0)
    if free_month > 0:
        lines.append(
            f"Gratuits (30 j)    : {fmt_pct(free_month * 100, 0)} des tokens, "
            f"{fmt_int(float(ctx['stats'].get('free_tokens') or 0))} hors quota"
        )
    stats = ctx["stats"]
    if ctx["fresh"] and stats.get("today_budget_percent") is not None:
        lines.append(f"Budget aujourd'hui : {fmt_pct(stats['today_budget_percent'])} du mois")
    if ctx["fresh"] and stats.get("tomorrow_budget_percent") is not None:
        tomorrow_name = DOW_NAMES[int(stats.get("tomorrow_dow") or 0)]
        lines.append(
            f"Budget de demain   : {fmt_pct(stats['tomorrow_budget_percent'])} "
            f"du mois ({tomorrow_name})"
        )
    if ctx["models"]:
        lines.append("")
        lines.append("Modèles du jour :")
        for model in ctx["models"]:
            lines.append(f"  {model['name']:<26} {fmt_int(model['tokens'])}")
    if ctx["projects"]:
        lines.append("")
        lines.append("Projets du jour :")
        for project in ctx["projects"]:
            lines.append(f"  {project['name']:<26} {fmt_int(project['tokens'])}")
    lines.append("")
    lines.extend(f"- {line}" for line in insight_lines(ctx))
    if ctx["stall_hours"] is not None and ctx["generated_at"] is not None:
        lines.append(
            f"Relevé interrompu à {ctx['generated_at'].astimezone().strftime('%H:%M')} "
            f"(PC éteint), données partielles."
        )
    return "\n".join(lines)


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/d"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"{days} j {hours} h"
    minutes = rem // 60
    return f"{hours} h {minutes:02d}"


# --------------------------------------------------------------------------
# Rendu HTML
# --------------------------------------------------------------------------


def bar(percent: float, color: str = ACCENT, height: int = 10) -> str:
    width = max(min(percent, 100.0), 0.0)
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse"><tr>'
        f'<td style="background:#e6ebf3;border-radius:{height}px;height:{height}px">'
        f'<div style="width:{width:.1f}%;background:{color};height:{height}px;'
        f'border-radius:{height}px"></div></td></tr></table>'
    )


def card(title: str, value: str, note: str, color: str = INK) -> str:
    return (
        f'<td width="33%" valign="top" style="padding:0 6px">'
        f'<div style="background:#ffffff;border:1px solid {BORDER};border-radius:12px;'
        f'padding:14px 14px 12px">'
        f'<div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;'
        f'color:{MUTED};font-weight:600">{title}</div>'
        f'<div style="font-size:22px;font-weight:700;color:{color};margin-top:6px;'
        f'line-height:1.1">{value}</div>'
        f'<div style="font-size:12px;color:{MUTED};margin-top:4px">{note}</div>'
        f"</div></td>"
    )


def row_chart(days: list[dict], highlight: str) -> str:
    if not days:
        return ""
    peak = max((day.get("tokens") or 0) for day in days) or 1
    rows = []
    for item in days:
        tokens = int(item.get("tokens") or 0)
        current = item.get("date") == highlight
        color = ACCENT if current else "#93b4f7"
        label = Date.fromisoformat(str(item["date"])).strftime("%d/%m")
        name = DOW_NAMES[(Date.fromisoformat(str(item["date"])).weekday() + 1) % 7][:3]
        rows.append(
            f"<tr>"
            f'<td style="font-size:12px;color:{INK if current else MUTED};'
            f'padding:3px 8px 3px 0;white-space:nowrap;{"font-weight:700" if current else ""}">'
            f"{label} {name}</td>"
            f'<td style="padding:3px 0;width:100%">{bar(tokens / peak * 100, color, 8)}</td>'
            f'<td style="font-size:12px;color:{MUTED};padding:3px 0 3px 10px;'
            f'text-align:right;white-space:nowrap">{fmt_m(tokens)}</td>'
            f"</tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse">' + "".join(rows) + "</table>"
    )


def section(title: str, body: str, note: str = "") -> str:
    note_html = (
        f'<div style="font-size:11px;color:{MUTED};font-weight:400">{note}</div>' if note else ""
    )
    return (
        f'<div style="background:#ffffff;border:1px solid {BORDER};border-radius:14px;'
        f'padding:18px 18px 16px;margin-top:14px">'
        f'<div style="font-size:13px;font-weight:700;color:{INK};'
        f'letter-spacing:.04em;text-transform:uppercase;margin-bottom:12px">'
        f"{title}{note_html}</div>{body}</div>"
    )


def metric(label: str, value: str, note: str = "") -> str:
    note_html = (
        f'<div style="font-size:11px;color:{MUTED};margin-top:2px">{note}</div>' if note else ""
    )
    return (
        f'<td width="33%" valign="top" style="padding:0 10px 12px 0">'
        f'<div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;'
        f'color:{MUTED};font-weight:600">{label}</div>'
        f'<div style="font-size:19px;font-weight:700;color:{INK};margin-top:2px">'
        f"{value}</div>{note_html}</td>"
    )


def dev_section(ctx: dict) -> str:
    summary = dev_summary(ctx)
    if not has_dev(summary):
        return ""
    unknown = "?"
    cells = []
    if summary["threads"]:
        cells.append(metric("Fils T3", fmt_int(summary["threads"]), f"{summary['runs']} runs"))
    if summary["added"] or summary["removed"]:
        cells.append(
            metric(
                "Lignes",
                f"+{fmt_int(summary['added'])}",
                f"-{fmt_int(summary['removed'])} supprimées",
            )
        )
    if summary["commits"] is not None:
        note = "branches locales" if summary["commits_local"] else "branche par défaut"
        cells.append(metric("Commits", fmt_int(summary["commits"]), note))
    if summary["prs_opened"] is not None:
        merged = unknown if summary["prs_merged"] is None else summary["prs_merged"]
        cells.append(metric("PR ouvertes", fmt_int(summary["prs_opened"]), f"{merged} mergées"))
    if summary["issues_opened"] is not None:
        closed = unknown if summary["issues_closed"] is None else summary["issues_closed"]
        cells.append(
            metric("Issues ouvertes", fmt_int(summary["issues_opened"]), f"{closed} fermées")
        )
    if summary["files"]:
        cells.append(
            metric("Fichiers", fmt_int(summary["files"]), f"{len(summary['repos'])} dépôts")
        )
    if len(cells) % 3:
        cells.extend(['<td width="33%"></td>'] * (3 - len(cells) % 3))
    rows = "".join(
        "<tr>" + "".join(cells[index : index + 3]) + "</tr>" for index in range(0, len(cells), 3)
    )
    body = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse">{rows}</table>'
    )
    if summary["repos"]:
        body += (
            f'<div style="font-size:12px;color:{MUTED};margin-top:2px">'
            f"Dépôts : {', '.join(summary['repos'][:4])}</div>"
        )
    if summary["top_threads"]:
        items = "".join(
            f'<li style="margin:2px 0;font-size:12px;color:{INK}">{thread["title"]}'
            f' <span style="color:{MUTED}">· {thread["project"] + " · " if thread.get("project") else ""}'
            f"{thread['runs']} runs</span></li>"
            for thread in summary["top_threads"][:3]
        )
        body += (
            f'<div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;'
            f'color:{MUTED};font-weight:600;margin-top:10px">Fils les plus actifs</div>'
            f'<ul style="margin:4px 0 0;padding-left:18px">{items}</ul>'
        )
    return section("Ta journée de dev", body, "GitHub + commits locaux, hors lockfiles")


def render_html(ctx: dict) -> str:
    stats = ctx["stats"]
    month = ctx["monthly"]
    state_color = STATE_COLORS.get(ctx["month_state"], ACCENT)

    cards = [
        card(
            "Tokens du jour",
            fmt_m(ctx["tokens"]),
            f"{fmt_int(ctx['tokens'])} facturés",
        ),
        card(
            "Vs habitude",
            fmt_ratio(ctx["vs_weekday"]) if ctx["vs_weekday"] is not None else "n/d",
            f"ton {ctx['dow_name']} type : {fmt_m(ctx['weekday_avg'])}"
            if ctx["weekday_avg"]
            else "profil insuffisant",
        ),
        card(
            "Quota du mois",
            fmt_pct(ctx["quota_percent"] or 0, 2) if ctx["quota_percent"] is not None else "n/d",
            f"dont {fmt_pct(ctx['free_share'] * 100, 0)} de tokens gratuits"
            if ctx["free_tokens"]
            else "aucun modèle gratuit",
        ),
    ]

    month_rows = []
    if month:
        percent = float(month.get("percent") or 0)
        month_rows.append(
            f'<div style="font-size:12px;color:{MUTED};margin-bottom:6px">'
            f"{fmt_pct(percent)} consommés · reste {fmt_pct(max(100 - percent, 0))} · "
            f"reset dans {_duration(month.get('reset_in_seconds'))}</div>"
            + bar(percent, state_color, 12)
        )
        month_rows.append(
            f'<div style="font-size:12px;color:{MUTED};margin-top:8px">'
            f"Projection de fin de mois : "
            f'<strong style="color:{state_color}">'
            f"{fmt_pct(month.get('projected_percent', 0), 0)}</strong> "
            f"({STATE_LABELS.get(ctx['month_state'], ctx['month_state'])})</div>"
        )
    budget_bits = []
    if ctx["fresh"] and stats.get("today_budget_percent") is not None:
        budget_bits.append(f"aujourd'hui <strong>{fmt_pct(stats['today_budget_percent'])}</strong>")
    if ctx["fresh"] and stats.get("tomorrow_budget_percent") is not None:
        tomorrow_name = DOW_NAMES[int(stats.get("tomorrow_dow") or 0)]
        budget_bits.append(
            f"demain ({tomorrow_name}) <strong>{fmt_pct(stats['tomorrow_budget_percent'])}</strong>"
        )
    if budget_bits:
        month_rows.append(
            f'<div style="font-size:13px;color:{INK};margin-top:10px">'
            f"Budget restant : " + " · ".join(budget_bits) + "</div>"
        )
    free_month = float(stats.get("free_share") or 0.0)
    if free_month > 0:
        month_rows.append(
            f'<div style="font-size:12px;color:{MUTED};margin-top:8px">'
            f"Sur 30 jours, {fmt_pct(free_month * 100, 0)} de tes tokens viennent des "
            f"modèles gratuits ({fmt_m(float(stats.get('free_tokens') or 0))} hors quota).</div>"
        )

    weekdays = ctx["weekday_profile"]
    profile_rows = ""
    if len(weekdays) == 7:
        peak = max(float(item["factor"]) for item in weekdays) or 1.0
        cells = []
        for dow in (1, 2, 3, 4, 5, 6, 0):  # lundi → dimanche
            item = weekdays[dow]
            factor = float(item["factor"])
            current = dow == ctx["dow"]
            cells.append(
                f'<td align="center" valign="bottom" style="padding:0 3px">'
                f'<div style="height:{max(4, round(factor / peak * 56))}px;'
                f"background:{ACCENT if current else '#c7d7f7'};border-radius:4px;"
                f'margin-bottom:4px"></div>'
                f'<div style="font-size:10px;color:{MUTED}">'
                f"{DOW_NAMES[dow][:3]}</div>"
                f'<div style="font-size:10px;color:{ACCENT if current else MUTED};'
                f'font-weight:{"700" if current else "400"}">{fmt_ratio(factor)}</div></td>'
            )
        profile_rows = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse"><tr valign="bottom">'
            + "".join(cells)
            + "</tr></table>"
        )

    def listing(items: list[dict], empty: str) -> str:
        if not items:
            return f'<div style="font-size:13px;color:{MUTED}">{empty}</div>'
        lines = []
        total = sum(int(item.get("tokens") or 0) for item in items) or 1
        for item in items:
            tokens = int(item.get("tokens") or 0)
            lines.append(
                f'<div style="margin-bottom:8px">'
                f'<div style="font-size:13px;color:{INK};margin-bottom:3px">'
                f'{item["name"]} <span style="color:{MUTED}">· {fmt_m(tokens)}</span></div>'
                + bar(tokens / total * 100, "#7aa2f7", 6)
                + "</div>"
            )
        return "".join(lines)

    insights = "".join(
        f'<li style="margin:0 0 6px 0;font-size:13px;color:{INK}">{line}</li>'
        for line in insight_lines(ctx)
    )

    stall = ""
    if ctx["stall_hours"] is not None and ctx["generated_at"] is not None:
        stall = (
            f'<div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:12px;'
            f'padding:12px 14px;margin-top:14px;font-size:12px;color:#9a3412">'
            f"Relevé arrêté à "
            f"{ctx['generated_at'].astimezone().strftime('%H:%M')} : PC éteint avant minuit, "
            f"la fin de journée manque et le quota peut être incomplet.</div>"
        )

    generated = (
        ctx["generated_at"].astimezone().strftime("%d/%m %H:%M") if ctx["generated_at"] else "n/d"
    )
    return f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenCode Go · {ctx["date_long"]}</title></head>
<body style="margin:0;padding:24px 12px;background:{PAPER};
font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
color:{INK};-webkit-font-smoothing:antialiased">
<div style="max-width:620px;margin:0 auto">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="border-collapse:collapse">
    <tr>
      <td valign="top">
        <div style="font-size:20px;font-weight:800;letter-spacing:-.01em">
          OpenCode Go · {ctx["date_long"]}</div>
        <div style="font-size:13px;color:{MUTED};margin-top:2px">
          {ctx["messages"]} messages · pic {fmt_hour(ctx["peak_hour"])} ·
          {ctx["rank"]}e journée sur {ctx["rank_total"]}</div>
      </td>
      <td valign="top" align="right" style="white-space:nowrap;font-size:12px;
          font-weight:700;color:{state_color}">
        {STATE_LABELS.get(ctx["month_state"], ctx["month_state"])}</td>
    </tr>
  </table>

  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="border-collapse:separate;border-spacing:0;margin-top:16px">
    <tr>{"".join(cards)}</tr></table>

  {section("Ton mois", "".join(month_rows), "quota OpenCode Go")}
  {dev_section(ctx)}
  {section("14 derniers jours", row_chart(ctx["days"], ctx["date"]), "tokens facturés")}
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="border-collapse:collapse;margin-top:14px">
    <tr>
      <td width="50%" valign="top" style="padding-right:7px">
        <div style="background:#fff;border:1px solid {BORDER};
             border-radius:14px;padding:16px">
          <div style="font-size:12px;font-weight:700;letter-spacing:.04em;
               text-transform:uppercase;margin-bottom:10px">Modèles du jour</div>
          {listing(ctx["models"], "aucun modèle payant ce jour")}
        </div>
      </td>
      <td width="50%" valign="top" style="padding-left:7px">
        <div style="background:#fff;border:1px solid {BORDER};
             border-radius:14px;padding:16px">
          <div style="font-size:12px;font-weight:700;letter-spacing:.04em;
               text-transform:uppercase;margin-bottom:10px">Projets du jour</div>
          {listing(ctx["projects"], "aucun projet enregistré ce jour")}
        </div>
      </td>
    </tr>
  </table>
  {section("Ton rythme", profile_rows, "facteur par jour de semaine, semaine en cours")}
  {section("À retenir", f'<ul style="margin:0;padding-left:18px">{insights}</ul>')}
  {stall}
  <div style="font-size:11px;color:{MUTED};text-align:center;margin-top:18px">
    opencode-meter · relevé du {generated} · données locales uniquement
  </div>
</div></body></html>"""


# --------------------------------------------------------------------------
# Envoi
# --------------------------------------------------------------------------


def build_message(ctx: dict, sender: str, recipient: str) -> EmailMessage:
    text = render_text(ctx)
    html = render_html(ctx)
    message = EmailMessage()
    message["Subject"] = (
        f"OpenCode Go · {ctx['date_long']} : {fmt_m(ctx['tokens'])} tokens, "
        f"{fmt_pct(ctx['quota_percent'] or 0, 1)} du mois"
    )
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = format_datetime(datetime.now().astimezone())
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    return message


def send_message(message: EmailMessage, sendmail: str = "/usr/sbin/sendmail") -> bool:
    raw = message.as_bytes()
    try:
        result = subprocess.run(
            [sendmail, "-t", "-i", "-f", str(message["From"])],
            input=raw,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"sendmail: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"sendmail: code {result.returncode} {result.stderr.decode()[:300]}", file=sys.stderr)
        return False
    return True


def default_usage_path() -> Path:
    """usage.json local, sinon celui déposé à côté du script (déploiement serveur)."""
    cached = Path("~/.cache/opencode-meter/usage.json").expanduser()
    if cached.exists():
        return cached
    return Path(__file__).resolve().parent / "usage.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Résumé quotidien OpenCode Meter")
    parser.add_argument("--usage", help="chemin de usage.json (détection automatique par défaut)")
    parser.add_argument("--date", help="jour à résumer (AAAA-MM-JJ), défaut : la veille")
    parser.add_argument("--send", action="store_true", help="envoie le mail")
    parser.add_argument("--to", default="contactperso.mp@gmail.com")
    parser.add_argument("--from", dest="sender", default="mattia@mprnl.fr")
    parser.add_argument("--sendmail", default="/usr/sbin/sendmail")
    parser.add_argument("--out", help="écrit le HTML dans ce fichier")
    parser.add_argument("--text", action="store_true", help="affiche la version texte")
    parser.add_argument("--html", action="store_true", help="affiche le HTML sur stdout")
    parser.add_argument(
        "--github-token-file",
        default="~/opencode-meter/github_token",
        help="fichier contenant un token GitHub en lecture (ou GITHUB_TOKEN)",
    )
    parser.add_argument("--no-github", action="store_true", help="ignore les stats GitHub")
    args = parser.parse_args()

    path = Path(args.usage).expanduser() if args.usage else default_usage_path()
    if not path.exists():
        print(f"usage.json introuvable : {path}", file=sys.stderr)
        return 2
    payload = load_payload(path)
    day = pick_day(payload, args.date)
    if day is None:
        print("aucune journée à résumer dans usage.json", file=sys.stderr)
        return 2

    dev = load_dev(path.with_name("dev.json"), str(day.get("date")))
    github = None
    if not args.no_github:
        token = read_token(Path(args.github_token_file).expanduser())
        if token:
            cache = path.parent / "github-cache" / f"{day['date']}.json"
            github = github_stats(str(day["date"]), token, cache)

    ctx = build_context(payload, day, dev=dev, github=github)
    if args.out:
        Path(args.out).expanduser().write_text(render_html(ctx), encoding="utf-8")
    if args.html:
        print(render_html(ctx))
    if args.text or not (args.send or args.out or args.html):
        print(render_text(ctx))
    if args.send:
        return 0 if send_message(build_message(ctx, args.sender, args.to), args.sendmail) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
