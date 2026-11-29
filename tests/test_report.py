"""Tests du résumé quotidien : sélection du jour, rendu texte et HTML."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from collector import report


def make_payload() -> dict:
    today = datetime.now(UTC).date()
    days = []
    for offset in range(3, 0, -1):
        day = today - timedelta(days=offset)
        days.append(
            {
                "date": day.isoformat(),
                "tokens": 1_000_000 * offset,
                "free_tokens": 100_000 if offset == 1 else 0,
                "messages": 10 * offset,
                "peak_hour": 14,
                "models": [{"name": "deepseek-v4.1-flash", "tokens": 900_000 * offset}],
                "projects": [{"name": "personalbrain", "tokens": 800_000 * offset}],
            }
        )
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "windows": {
            "monthly": {
                "percent": 62.0,
                "state": "ok",
                "reset_in_seconds": 3600 * 40,
                "projected_percent": 78.0,
            },
            "weekly": {"percent": 30.0},
        },
        "monthly_series": [
            {"date": day["date"], "percent": 1.5 + index} for index, day in enumerate(days)
        ],
        "stats": {
            "days": days,
            "weekday": [{"dow": index, "tokens": 5_000_000, "factor": 1.0} for index in range(7)],
            "free_share": 0.2,
            "free_tokens": 2_000_000,
            "today_budget_percent": 2.5,
            "tomorrow_budget_percent": 3.1,
            "tomorrow_dow": (today.weekday() + 1) % 7,
        },
    }


def test_pick_day_defaults_to_previous_day():
    payload = make_payload()
    day = report.pick_day(payload)
    assert day is not None
    assert day["date"] != datetime.now(UTC).date().isoformat()


def test_pick_day_explicit_and_missing():
    payload = make_payload()
    wanted = payload["stats"]["days"][0]["date"]
    assert report.pick_day(payload, wanted)["date"] == wanted
    assert report.pick_day(payload, "1999-01-01") is None


def test_pick_day_skips_the_day_that_just_started():
    payload = make_payload()
    local = datetime.now().astimezone()
    just_after_midnight = local.replace(hour=0, minute=10, second=0, microsecond=0)
    payload["generated_at"] = just_after_midnight.astimezone(UTC).isoformat()
    today = local.date().isoformat()
    yesterday = (local.date() - timedelta(days=1)).isoformat()
    payload["stats"]["days"] = [
        {"date": yesterday, "tokens": 5_000_000},
        {"date": today, "tokens": 0},
    ]
    assert report.pick_day(payload)["date"] == yesterday


def test_pick_day_keeps_last_evening_when_pc_stopped():
    payload = make_payload()
    local = datetime.now().astimezone()
    evening = local.replace(hour=22, minute=0, second=0, microsecond=0)
    payload["generated_at"] = evening.astimezone(UTC).isoformat()
    today = local.date().isoformat()
    payload["stats"]["days"] = [
        {"date": (local.date() - timedelta(days=1)).isoformat(), "tokens": 5_000_000},
        {"date": today, "tokens": 3_000_000},
    ]
    assert report.pick_day(payload)["date"] == today


def test_pick_day_without_days():
    assert report.pick_day({"stats": {}}) is None


def test_render_text_has_key_figures():
    payload = make_payload()
    ctx = report.build_context(payload, report.pick_day(payload))
    text = report.render_text(ctx)
    assert "Tokens facturés" in text
    assert "Budget de demain" in text
    assert "Quota du mois" in text
    assert "\u2014" not in text  # jamais de tiret cadratin


def test_render_html_is_well_formed_enough():
    payload = make_payload()
    ctx = report.build_context(payload, report.pick_day(payload))
    html = report.render_html(ctx)
    assert html.startswith("<!doctype html>")
    assert "Modèles du jour" in html
    assert "\u2014" not in html
    assert html.count("<table") == html.count("</table>")


def test_stale_payload_is_flagged():
    payload = make_payload()
    old = datetime.now(UTC) - timedelta(days=2)
    payload["generated_at"] = old.isoformat()
    ctx = report.build_context(payload, report.pick_day(payload))
    assert ctx["fresh"] is False
    assert ctx["stall_hours"] is None or ctx["stall_hours"] > 0


def test_build_message_is_multipart():
    payload = make_payload()
    ctx = report.build_context(payload, report.pick_day(payload))
    message = report.build_message(ctx, "mattia@mprnl.fr", "contactperso.mp@gmail.com")
    assert message["To"] == "contactperso.mp@gmail.com"
    assert message.is_multipart()
    assert message.get_content_type() == "multipart/alternative"


def test_dev_summary_and_section():
    payload = make_payload()
    day = report.pick_day(payload)
    dev = {
        "added": 1234,
        "removed": 56,
        "files": 12,
        "repos": [{"name": "autologin", "added": 1000, "removed": 40, "files": 10}],
    }
    github = {
        "commits": 7,
        "prs_opened": 3,
        "prs_merged": 2,
        "issues_opened": 4,
        "issues_closed": 5,
        "reviews": 1,
    }
    day = dict(
        day,
        threads=6,
        runs=42,
        top_threads=[{"title": "Migrer module emails", "project": "personalbrain", "runs": 12}],
    )
    ctx = report.build_context(payload, day, dev=dev, github=github)
    summary = report.dev_summary(ctx)
    assert summary["threads"] == 6
    assert summary["runs"] == 42
    assert summary["added"] == 1234
    assert summary["prs_merged"] == 2
    assert report.has_dev(summary)
    text = report.render_text(ctx)
    assert "Fils T3" in text
    assert "13 mergées" not in text
    html = report.render_html(ctx)
    assert "Ta journée de dev" in html
    assert html.count("<table") == html.count("</table>")


def test_dev_summary_empty_when_no_data():
    summary = report.dev_summary({})
    assert report.has_dev(summary) is False
    assert report.dev_section({"dev": None, "github": None}) == ""


def test_github_stats_uses_cache(tmp_path, monkeypatch):
    cached = {"date": "2026-11-27", "commits": 3, "prs_opened": 1}
    cache_file = tmp_path / "2026-11-27.json"
    cache_file.write_text(json.dumps(cached), encoding="utf-8")
    monkeypatch.setattr(report, "github_call", lambda *a, **k: None)
    assert report.github_stats("2026-11-27", "token", cache_file) == cached


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, "n/d"), (3600, "1 h 00"), (86400 * 2 + 3600, "2 j 1 h")],
)
def test_duration(seconds, expected):
    assert report._duration(seconds) == expected
