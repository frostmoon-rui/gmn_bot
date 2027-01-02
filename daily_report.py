"""Daily 22:30 Beijing-time runtime summary report sent privately to the owner."""
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from model_catalogs import FLASH_RESERVE

BEIJING = timezone(timedelta(hours=8))
REPORT_HOUR = 22
REPORT_MINUTE = 30
STATE_FILENAME = "logs/daily_report_state.json"

_ROUTE_NAMES = frozenset(FLASH_RESERVE) | {
    "gemini-helium", "gemini-4-hydrogen", "gemini-4-neon", "mimo", "paid-helium", "paid-hydrogen",
}
_OPEN_RE = re.compile(r"\[Model circuit\] scope=[\w./:-]+ state=open(?: seconds=\d+)?", re.ASCII)
_DISCONNECTS = frozenset({
    "ServerDisconnectedError", "URLError", "ConnectionResetError", "ConnectionError",
    "ConnectionAbortedError", "ConnectionRefusedError", "BrokenPipeError",
    "ClientConnectorError", "ClientOSError", "RemoteProtocolError", "ReadError",
    "ConnectError", "ProtocolError",
})
_ROUTE_RE = re.compile(r"^\[Model route\]\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\d+)\s+ms$")


def now_beijing() -> datetime:
    return datetime.now(BEIJING)


def seconds_until_next_report(now: datetime | None = None, *, hour: int = REPORT_HOUR, minute: int = REPORT_MINUTE) -> float:
    current = (now or now_beijing()).astimezone(BEIJING)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return max(1.0, (target - current).total_seconds())


def should_send_today(state_path: Path, day: str) -> bool:
    if not state_path.is_file():
        return True
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data.get("last_sent_day") != day
    except (OSError, ValueError, AttributeError):
        return True


def mark_sent(state_path: Path, day: str, sent_at: str, wishes=None) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"last_sent_day": day, "sent_at": sent_at, "queue_wishes": wishes}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def _pkg_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "missing"


def _read_setting(base_dir: Path, key: str, default=None):
    path = base_dir / "local_settings.json"
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data.get(key, default)
    except (OSError, ValueError, AttributeError):
        return default


def report_due(marker, current, hour=REPORT_HOUR, minute=REPORT_MINUTE):
    """Catch up only yesterday during waking hours after a known prior delivery."""
    now = current.astimezone(BEIJING)
    if (now.hour, now.minute) >= (hour, minute):
        target = now.date()
    elif now.hour >= 8 and marker.is_file():
        target = now.date() - timedelta(days=1)
    else:
        return None
    if marker.is_file():
        try:
            sent = datetime.strptime(json.loads(marker.read_text(encoding="utf-8"))["last_sent_day"], "%Y-%m-%d")
        except (OSError, KeyError, TypeError, ValueError):
            return None
        if sent.date() >= target:
            return None
    day = target.isoformat()
    if _pending(marker, day).exists():
        return None
    return day


def _pending(marker, day):
    return marker.with_name(f"{marker.name}.{day}.pending")


def reserve_report(marker, day):
    """Ambiguous delivery must not be replayed on reconnect or restart."""
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        _pending(marker, day).touch(exist_ok=False)
    except FileExistsError:
        return False
    if not should_send_today(marker, day):
        _pending(marker, day).unlink(missing_ok=True)
        return False
    return True


def _journal(day):
    if not os.environ.get("INVOCATION_ID"):
        return ""
    try:
        start = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=BEIJING).timestamp())
        result = subprocess.run(
            ["journalctl", "-u", "gmn-bot.service", "--since", f"@{start}", "--until",
             f"@{start+86399}.999999", "--no-pager", "-n", "12000", "-o", "cat",
             "--grep", r"^\[|^Starting|^Stopped|^Main process exited"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=True)
        return result.stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _activity(root, day):
    """Report aggregate counts only, never memory content or identities."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=BEIJING).timestamp()
    result = dict.fromkeys(("reviews", "votes", "topics", "core", "episodes"), "?")
    db = root / "autonomy.local.sqlite3"
    if not db.is_file():
        return result
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as conn:
            for name, sql in (
                ("reviews", "SELECT COUNT(*) FROM social_reviews WHERE at>=? AND at<?"),
                ("votes", "SELECT COUNT(*) FROM autonomy_desires WHERE source!='outcome' AND at>=? AND at<?"),
                ("topics", "SELECT COUNT(DISTINCT topic) FROM autonomy_desires WHERE source!='outcome'"),
                ("core", "SELECT COUNT(*) FROM social_memories_v3 WHERE expires IS NULL"),
                ("episodes", "SELECT COUNT(*) FROM social_memories_v3 WHERE expires IS NOT NULL AND tier!='public'"),
            ):
                try:
                    result[name] = conn.execute(sql, (start, start+86400) if "?" in sql else ()).fetchone()[0]
                except sqlite3.Error:
                    continue
    except sqlite3.Error:
        pass
    return result


def _collect_log_stats(base_dir: Path, day: str) -> dict:
    compact = day.replace("-", "")
    startup_dir = base_dir / "logs" / "startup"
    stats = {
        "log_files": 0,
        "circuit_open": 0,
        "transport_errors": 0,
        "routes": defaultdict(Counter),
        "route_ok_ms": defaultdict(list),
        "fallbacks": Counter(),
        "vision_ok": 0,
        "vision_cache": 0,
        "vision_fail": 0,
        "ocr_timeout": 0,
        "time_greeting_fallback": 0,
        "sticker_greeting_unavailable": 0,
        "eq_official_ok": 0,
        "eq_official_fail": 0,
        "qq_music": "unknown",
        "exits": 0,
        "onebot_waits": 0,
    }
    paths = sorted(startup_dir.glob(f"bot-{compact}-*.out.log"))
    journal = _journal(day) if not paths else ""
    for path in paths or ([None] if journal else []):
        try:
            text = journal if path is None else path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        stats["log_files"] += 1
        for line in text.splitlines():
            if _OPEN_RE.fullmatch(line.strip()):
                stats["circuit_open"] += 1
                continue
            m = _ROUTE_RE.match(line.strip())
            if m:
                model, _kind, status, code, ms_str = m.groups()
                if status not in _DISCONNECTS and status not in {
                    "ok", "TimeoutError", "ReadTimeout", "ConnectTimeout", "PoolTimeout",
                    "ServerTimeoutError", "ClientError", "ServerError", "HTTPError", "ValueError",
                    "RuntimeError", "PaidBudgetExhausted", "HourlyBudgetExhausted", "JSONDecodeError",
                }:
                    status = "other"
                if not re.fullmatch(r"[1-5][0-9]{2}", code):
                    code = "None"
                if status in _DISCONNECTS:
                    stats["transport_errors"] += 1
                label = status if status == "ok" else (f"{status}({code})" if code != "None" else status)
                stats["routes"][model][label] += 1
                if status == "ok":
                    stats["route_ok_ms"][model].append(int(ms_str))
                continue
            if line.startswith("[Chat fallback]"):
                target = line.removeprefix("[Chat fallback]").strip()
                stats["fallbacks"][target if target in _ROUTE_NAMES else "unknown"] += 1
            elif line.startswith(("[Vision succeeded]", "[识图成功]")):
                stats["vision_ok"] += 1
            elif line.startswith(("[Vision file hit]", "[Vision pixel reuse]", "[识图缓存命中]")):
                stats["vision_cache"] += 1
            elif line.startswith(("[Vision incomplete]", "[识图未完成]")):
                stats["vision_fail"] += 1
            elif line.startswith("[Local OCR unavailable]"):
                stats["ocr_timeout"] += 1
            elif line.startswith("[Time greeting fallback]"):
                stats["time_greeting_fallback"] += 1
            elif line.startswith("[Sticker greeting unavailable]"):
                stats["sticker_greeting_unavailable"] += 1
            elif line.startswith("[Earthquake reports]: official"):
                stats["eq_official_ok"] += 1
            elif line.startswith("[Earthquake report source unavailable]"):
                stats["eq_official_fail"] += 1
            elif line.startswith("[QQ Music session]:"):
                stats["qq_music"] = line.split(":", 1)[1].strip()

    if startup_dir.is_dir():
        sup_log = startup_dir / "desktop-bot-supervisor.log"
        if sup_log.is_file():
            try:
                for line in sup_log.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.startswith(day):
                        continue
                    if "Python exited" in line:
                        stats["exits"] += 1
                    elif "Waiting for the OneBot port" in line:
                        stats["onebot_waits"] += 1
            except OSError:
                pass
    return stats


def _collect_paid_stats(base_dir: Path, day: str) -> dict:
    daily_limit = _read_setting(base_dir, "GEMINI_PAID_DAILY_POINTS", 0)
    raw_billing_day = _read_setting(base_dir, "GEMINI_PAID_BILLING_DAY", 13)
    billing_day = 13
    if not isinstance(raw_billing_day, bool):
        try:
            candidate = int(raw_billing_day)
            if 1 <= candidate <= 28:
                billing_day = candidate
        except (TypeError, ValueError):
            pass
    try:
        from paid_gemini import MONTH_POINTS, billing_cycle_bounds
        month_limit = MONTH_POINTS
        cycle_start, cycle_end = billing_cycle_bounds(day, billing_day)
    except Exception:
        month_limit = 2250
        parsed = datetime.strptime(day, "%Y-%m-%d").date()
        if parsed.day >= billing_day:
            sy, sm = parsed.year, parsed.month
        elif parsed.month == 1:
            sy, sm = parsed.year - 1, 12
        else:
            sy, sm = parsed.year, parsed.month - 1
        ey, em = (sy + 1, 1) if sm == 12 else (sy, sm + 1)
        cycle_start, cycle_end = f"{sy:04d}-{sm:02d}-{billing_day:02d}", f"{ey:04d}-{em:02d}-{billing_day:02d}"
    out = {
        "today": 0.0,
        "limit": daily_limit,
        "month": 0.0,
        "month_limit": month_limit,
        "billing_day": billing_day,
        "cycle_start": cycle_start,
        "cycle_end": cycle_end,
        "by_purpose": {},
    }
    db_path = base_dir / "paid_gemini_usage.sqlite3"
    if not db_path.is_file():
        return out
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT calls FROM daily_calls WHERE day=?", (day,)).fetchone()
            out["today"] = float(row[0]) if row else 0.0
            mrow = conn.execute(
                "SELECT COALESCE(SUM(calls), 0) FROM daily_calls WHERE length(day)=10 AND day >= ? AND day < ?",
                (cycle_start, cycle_end),
            ).fetchone()
            out["month"] = float(mrow[0]) if mrow else 0.0
            try:
                rows = conn.execute(
                    "SELECT purpose, model, SUM(attempts), ROUND(SUM(points), 2) FROM hourly_usage "
                    "WHERE hour LIKE ? GROUP BY purpose, model ORDER BY purpose, model",
                    (day + " %",),
                ).fetchall()
                out["by_purpose"] = {f"{p}/{m}": (int(a or 0), float(pts or 0.0)) for p, m, a, pts in rows}
            except sqlite3.OperationalError:
                pass
    except sqlite3.Error:
        pass
    return out


def _collect_db_counts(base_dir: Path) -> dict:
    info = {"stickers": None, "vision_rows": None, "profiles": None, "reviews": None, "desires": None, "evo_paused": None}
    queries = (
        ("stickers/index.sqlite3", [("stickers", "SELECT COUNT(*) FROM stickers")]),
        ("vision_cache.sqlite3", [("vision_rows", "SELECT COUNT(*) FROM vision_results")]),
        (
            "autonomy.local.sqlite3",
            [
                ("profiles", "SELECT COUNT(*) FROM social_profiles"),
                ("reviews", "SELECT COUNT(*) FROM social_reviews"),
                ("desires", "SELECT COUNT(*) FROM autonomy_desires"),
            ],
        ),
        ("auto_evolution.local.sqlite3", [("evo_paused", "SELECT paused FROM control WHERE id=1")]),
    )
    for rel, items in queries:
        path = base_dir / rel
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
                for key, sql in items:
                    try:
                        row = conn.execute(sql).fetchone()
                        info[key] = row[0] if row else None
                    except sqlite3.Error:
                        pass
        except sqlite3.Error:
            pass
    return info


def _collect_automation_feedback(base_dir: Path, day: str) -> dict:
    out = {"sent": 0, "replied": 0, "positive": 0, "stopped": 0, "rolled_back": 0, "latest_release": None, "decision_model": "unknown"}
    try:
        from gemini_special import DECISION
        out["decision_model"] = DECISION
    except Exception:
        pass
    autonomy_db = base_dir / "autonomy.local.sqlite3"
    if autonomy_db.is_file():
        try:
            with closing(sqlite3.connect(f"file:{autonomy_db}?mode=ro", uri=True)) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='social_outreach_outcomes'"
                ).fetchone()
                if exists:
                    for event, count in conn.execute(
                        "SELECT event, COUNT(*) FROM social_outreach_outcomes WHERE day=? GROUP BY event",
                        (day,),
                    ).fetchall():
                        if event in out:
                            out[event] = int(count)
        except sqlite3.Error:
            pass
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        rel_path = Path(local_app) / "GMN" / "autonomy_dev_logs" / "latest_release.json"
        if rel_path.is_file():
            try:
                out["latest_release"] = json.loads(rel_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
    return out


TOPIC_NAMES = {
    "memory_precision": "Memory",
    "conversational_tone": "Tone",
    "group_timing": "Timing",
    "tool_dispatch": "Tools",
    "conversation_continuity": "Continuity",
    "music_matching": "Music",
    "media_handling": "Media",
    "link_resolution": "Links",
    "source_checking": "Sources",
    "tool_recovery": "Recovery",
    "reminder_handling": "Reminders",
    "clarification": "Clarification",
    "workflow_reuse": "Workflows",
    "task_completion": "Completion"
}
MSG = {
    "offline": "GitHub queue unavailable",
    "changes": ", added {}, removed {}, rescored {}",
    "same": ", unchanged",
    "paused": "paused · ",
    "line": "GitHub wishes {}{} · {}{}",
    "top": "Top priorities — ",
    "sep": ", ",
    "claimed": "claimed, awaiting receipt",
    "reviewed": "reviewed, unpublished",
    "stopped": "stopped, inspect logs",
    "waiting": "awaiting worker",
    "idle": "below threshold"
}


def _wish_label(key: str) -> str:
    if key in TOPIC_NAMES:
        return TOPIC_NAMES[key]
    if isinstance(key, str) and key.startswith("open_"):
        return key[5:].replace("_", " ")[:40]
    if isinstance(key, str) and key.startswith("skill_"):
        return key[6:].replace("_", " ")[:40]
    return str(key)[:32]


def _collect_autonomy_growth(base_dir: Path, day: str) -> dict:
    """Collect anonymous daily autonomy growth, telemetry, top capabilities and dev/review state."""
    growth = {
        "reviews_attempted": 0,
        "reviews_succeeded": 0,
        "reviews_failed": 0,
        "failure_reasons": {},
        "desires_candidates": 0,
        "desires_accepted": 0,
        "desires_merged": 0,
        "desires_resolved": 0,
        "privacy_passed": 0,
        "privacy_rejected": 0,
        "top_capabilities": [],
        "dev_stage": "idle",
        "latest_audit": "none",
        "released": False,
        "released_version": "",
    }
    autonomy_db = base_dir / "autonomy.local.sqlite3"
    if autonomy_db.is_file():
        try:
            with closing(sqlite3.connect(f"file:{autonomy_db}?mode=ro", uri=True)) as conn:
                has_tel = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='autonomy_telemetry_daily'"
                ).fetchone()
                if has_tel:
                    for metric, detail, count in conn.execute(
                        "SELECT metric, detail, count FROM autonomy_telemetry_daily WHERE day=?", (day,)
                    ).fetchall():
                        count = int(count)
                        if metric == "review_attempted":
                            growth["reviews_attempted"] += count
                        elif metric == "review_succeeded":
                            growth["reviews_succeeded"] += count
                        elif metric == "review_failed":
                            growth["reviews_failed"] += count
                            growth["failure_reasons"][detail or "unknown"] = (
                                growth["failure_reasons"].get(detail or "unknown", 0) + count
                            )
                        elif metric == "desire_candidate":
                            growth["desires_candidates"] += count
                        elif metric == "desire_accepted":
                            growth["desires_accepted"] += count
                        elif metric == "desire_merged":
                            growth["desires_merged"] += count
                        elif metric == "desire_resolved":
                            growth["desires_resolved"] += count
                        elif metric == "privacy_audit_passed":
                            growth["privacy_passed"] += count
                        elif metric == "privacy_audit_rejected":
                            growth["privacy_rejected"] += count
                has_desires = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='autonomy_desires'"
                ).fetchone()
                if has_desires:
                    try:
                        from gmn_autonomy.infra.desires import ranked
                        accounts = [r[0] for r in conn.execute("SELECT DISTINCT bot FROM autonomy_desires").fetchall()]
                        if accounts:
                            now_ts = datetime.now(BEIJING).timestamp()
                            top = ranked(conn, accounts[0], now_ts, limit=3)
                            growth["top_capabilities"] = [
                                f"{_wish_label(item['key'])} ({item['score']:g})" for item in top if item.get("score", 0) > 0
                            ]
                    except Exception:
                        pass
        except sqlite3.Error:
            pass
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        logs_root = Path(local_app) / "GMN" / "autonomy_dev_logs"
        if logs_root.is_dir():
            run_dirs = sorted((p for p in logs_root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
            if run_dirs:
                latest = run_dirs[0]
                rs = latest / "run_state.json"
                if rs.is_file():
                    try:
                        st = json.loads(rs.read_text(encoding="utf-8"))
                        growth["dev_stage"] = str(st.get("state") or "idle")
                    except (OSError, ValueError):
                        pass
                audits = sorted(latest.glob("*/audit.json"), key=lambda p: p.name)
                finals = sorted(latest.glob("final_review_*/final_decision.json"), key=lambda p: p.name)
                if finals:
                    try:
                        verdict = json.loads(finals[-1].read_text(encoding="utf-8")).get("decision", "unknown")
                        growth["latest_audit"] = f"final:{verdict}"
                    except (OSError, ValueError):
                        pass
                elif audits:
                    try:
                        verdict = json.loads(audits[-1].read_text(encoding="utf-8")).get("decision", "unknown")
                        growth["latest_audit"] = f"audit:{verdict}"
                    except (OSError, ValueError):
                        pass
                rel_file = latest / "release.json"
                if rel_file.is_file():
                    try:
                        rel_data = json.loads(rel_file.read_text(encoding="utf-8"))
                        if rel_data.get("commit"):
                            growth["released"] = True
                            growth["released_version"] = str(rel_data.get("version") or rel_data.get("tag") or "")
                    except (OSError, ValueError):
                        pass
    return growth


def queue_summary(state, previous=None):
    if state is None:
        return MSG["offline"]
    from evolution_queue import batch
    rows = state["wishes"]
    job = batch(rows)
    result = state["receipts"].get(job)
    status = ("claimed" if state.get("claim") else result if result in ("reviewed", "stopped")
              else "waiting" if job else "idle")
    labels = [f"{_wish_label(row['key'])} {row['score']:g}" for row in rows[:3]]
    changes = ""
    if previous is not None:
        old = {r["key"]: r["score"] for r in previous}
        new = {r["key"]: r["score"] for r in rows}
        if old != new:
            changes = MSG["changes"].format(len(new.keys()-old.keys()), len(old.keys()-new.keys()),
                                           sum(old[k] != new[k] for k in old.keys() & new.keys()))
        else:
            changes = MSG["same"]
    pause = MSG["paused"] if state["paused"] else ""
    return MSG["line"].format(len(rows), changes, pause, MSG[status]) + (
        "\n- " + MSG["top"] + MSG["sep"].join(labels) if labels else "")


async def queue_for_report(marker):
    previous = None
    if not os.environ.get("GMN_QUEUE_SSH"):
        return None, None
    try:
        previous = json.loads(marker.read_text(encoding="utf-8")).get("queue_wishes")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        from evolution_queue import REPO, exchange
        state = await asyncio.wait_for(asyncio.to_thread(
            exchange, lambda q: q, "ssh://git@ssh.github.com:443/" + REPO + ".git",
            os.environ["GMN_QUEUE_SSH"]), timeout=15)
        return queue_summary(state, previous), state["wishes"]
    except Exception:
        return queue_summary(None), previous


def build_daily_report(base_dir: Path | str, *, day: str | None = None, now: datetime | None = None, queue_line=None) -> str:
    root = Path(base_dir)
    current = (now or now_beijing()).astimezone(BEIJING)
    report_day = day or current.strftime("%Y-%m-%d")
    logs = _collect_log_stats(root, report_day)
    paid = _collect_paid_stats(root, report_day)
    dbs = _collect_db_counts(root)
    activity = _activity(root, report_day)
    feedback = _collect_automation_feedback(root, report_day)

    sup_pid = "?"
    desktop_path = root / "windows_bot_desktop.local.json"
    if desktop_path.is_file():
        try:
            sup_pid = str(json.loads(desktop_path.read_text(encoding="utf-8-sig")).get("Pid", "?"))
        except (OSError, ValueError, AttributeError):
            pass

    agy_status = "unset"
    agy_cfg = _read_setting(root, "AUTO_EVOLUTION_AGY_EXE", "")
    evo_model = _read_setting(root, "AUTO_EVOLUTION_MODEL", "gemini-helium-xhigh") or "gemini-helium-xhigh"
    evo_planner = _read_setting(root, "AUTO_EVOLUTION_PLANNER_MODEL", "gemini-4-neon-xhigh") or "gemini-4-neon-xhigh"
    try:
        from auto_evolution import resolve_agy
        agy_status = "ready" if resolve_agy(agy_cfg) else "unavailable"
    except Exception:
        agy_status = "ready" if agy_cfg and Path(agy_cfg).is_file() else "unavailable"

    lines = [
        f"GMN Bot Daily Runtime Report ({report_day})",
        f"Generated: {current.strftime('%H:%M:%S')} (UTC+8)",
        "",
        "[Runtime]",
        f"- Worker PID {os.getpid()} | Supervisor PID {sup_pid}",
        f"- Logs: {logs['log_files']} | Exits: {logs['exits']} | OneBot waits: {logs['onebot_waits']}",
        f"- Packages: google-genai {_pkg_version('google-genai')} | gmn-autonomy {_pkg_version('gmn-autonomy')}",
        "",
        "[Model Routes]",
    ]
    if logs["circuit_open"] or logs["transport_errors"]:
        lines.append(f"- Circuit opens: {logs['circuit_open']} | Transport errors: {logs['transport_errors']}")
    if logs["routes"]:
        for model in sorted(logs["routes"]):
            counts = logs["routes"][model]
            detail = ", ".join(f"{k}:{v}" for k, v in counts.most_common())
            ok_times = logs["route_ok_ms"].get(model)
            avg = f" | avg ok {round(sum(ok_times) / len(ok_times))}ms" if ok_times else ""
            name = model if model in _ROUTE_NAMES else "other"
            lines.append(f"- {name}: {detail}{avg}")
    else:
        lines.append("- No model route records today")
    if logs["fallbacks"]:
        fb = ", ".join(f"{k}:{v}" for k, v in logs["fallbacks"].most_common())
        lines.append(f"- Chat fallbacks: {fb}")

    lines += [
        "",
        "[Paid Budget]",
        f"- Today: {paid['today']:.2f} / {paid['limit']} pts",
        f"- Billing month (since {paid['cycle_start']}): {paid['month']:.2f} / {paid['month_limit']} pts",
    ]
    if paid["by_purpose"]:
        for key, (attempts, pts) in sorted(paid["by_purpose"].items()):
            lines.append(f"  * {key}: {attempts} calls / {pts:.2f} pts")

    lines += [
        "",
        "[Vision, Stickers & Greetings]",
        f"- Vision: ok {logs['vision_ok']} | cache {logs['vision_cache']} | failed {logs['vision_fail']}",
        f"- Local OCR timeouts: {logs['ocr_timeout']} | Greeting fallbacks: {logs['time_greeting_fallback']} | Sticker greeting errors: {logs['sticker_greeting_unavailable']}",
        f"- Sticker store: {dbs['stickers'] if dbs['stickers'] is not None else 'unknown'} | Vision cache: {dbs['vision_rows'] if dbs['vision_rows'] is not None else 'unknown'}",
        "",
        "[Autonomy & External Sources]",
        f"- Retained for report day: reviews {activity['reviews']} | desire votes {activity['votes']}",
        f"- Current: profiles {dbs['profiles']} | reviews {dbs['reviews']} | distinct desires {activity['topics']}",
        f"- Core memories {activity['core']} | episodes {activity['episodes']}",
        queue_line or f"- Auto-evolution: {'paused' if dbs['evo_paused'] else 'enabled'} | Executor: Antigravity ({evo_planner} -> {evo_model}, {agy_status})",
        f"- Decision model: {feedback['decision_model']} | Outreach outcomes: sent {feedback['sent']} / replied {feedback['replied']} / positive {feedback['positive']} / stopped {feedback['stopped']} / rolled_back {feedback['rolled_back']}",
        f"- Earthquake official: ok {logs['eq_official_ok']} / fail {logs['eq_official_fail']} | QQ Music: {logs['qq_music']}",
    ]
    rel = feedback.get("latest_release")
    if isinstance(rel, dict) and rel.get("version"):
        sync_label = "synced & smoke-tested (restart pending)" if rel.get("verified") else ("rolled back" if rel.get("rolled_back") else "not synced")
        lines.append(f"- Latest release: v{rel['version']} ({str(rel.get('commit',''))[:7]}) | {sync_label}")

    growth = _collect_autonomy_growth(root, report_day)
    has_growth_activity = any((
        growth["reviews_attempted"],
        growth["desires_accepted"],
        growth["desires_merged"],
        growth["desires_resolved"],
        growth["top_capabilities"],
        growth["latest_audit"] != "none",
        growth["released"],
    ))
    lines.append("")
    lines.append("[Autonomous Growth]")
    if not has_growth_activity:
        lines.append("- No new reviews or capability changes today.")
    else:
        fail_note = ""
        if growth["reviews_failed"]:
            reasons = ", ".join(f"{k}:{v}" for k, v in sorted(growth["failure_reasons"].items()))
            fail_note = f" (failed {growth['reviews_failed']}: {reasons})"
        lines.append(
            f"- Reviews today: {growth['reviews_attempted']} attempted / {growth['reviews_succeeded']} ok{fail_note}"
        )
        lines.append(
            f"- Wishes: +{growth['desires_accepted']} accepted, {growth['desires_merged']} merged, "
            f"{growth['desires_resolved']} resolved | Privacy audit: {growth['privacy_passed']} pass / {growth['privacy_rejected']} reject"
        )
        if growth["top_capabilities"]:
            lines.append("- Top 3 capabilities: " + ", ".join(growth["top_capabilities"]))
        release_text = (
            f"released {growth['released_version']}" if growth["released"]
            else "reviewed only (not released)" if growth["latest_audit"].endswith("approve")
            else "not released"
        )
        lines.append(
            f"- Dev pipeline: stage={growth['dev_stage']} | latest review={growth['latest_audit']} | publish={release_text}"
        )
    return "\n".join(lines)


async def daily_report_loop(base_dir: Path | str, socket_getter, master_qq, send_fn, *,
                            hour: int = REPORT_HOUR, minute: int = REPORT_MINUTE,
                            clock=now_beijing, state_path: Path | None = None):
    root = Path(base_dir)
    marker = Path(state_path) if state_path is not None else root / STATE_FILENAME
    while True:
        current = clock().astimezone(BEIJING)
        today = await asyncio.to_thread(report_due, marker, current, hour, minute)
        if today:
            ws = socket_getter()
            if ws is not None and getattr(ws, "self_id", None) and master_qq:
                try:
                    queue_line, wishes = await queue_for_report(marker)
                    report = await asyncio.to_thread(build_daily_report, root, day=today, now=current, queue_line=queue_line)
                    if today != current.date().isoformat():
                        report = "[Delayed daily report]\n" + report
                    if not await asyncio.to_thread(reserve_report, marker, today):
                        await asyncio.sleep(60)
                        continue
                    receipt = await send_fn(ws, master_qq, report)
                    if receipt:
                        await asyncio.to_thread(mark_sent, marker, today, current.isoformat(), wishes)
                        await asyncio.to_thread(_pending(marker, today).unlink, missing_ok=True)
                    else:
                        print("[Daily report] No delivery confirmation, automatic replay withheld")
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print("[Daily report unavailable]:", type(error).__name__)
            await asyncio.sleep(60)
            continue
        wait_seconds = min(60.0, seconds_until_next_report(current, hour=hour, minute=minute))
        await asyncio.sleep(wait_seconds)
