"""Launch supervised development once per live trigger or startup recovery."""
import asyncio
from contextlib import closing
from datetime import timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

BEIJING = timezone(timedelta(hours=8))
MIN_SCORE = 2.0
LOG = logging.getLogger(__name__)


def queue_enabled():
    return bool(os.environ.get("GMN_QUEUE_SSH"))


def development_due(previous, score):
    """Trigger on new qualifying evidence, then only on doubling bands."""
    if score < MIN_SCORE or score <= previous:
        return False
    threshold = MIN_SCORE
    while threshold <= previous:
        threshold *= 2
    return score >= threshold


def enabled(value):
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def state_db(runtime):
    return runtime / "auto_evolution.local.sqlite3"


def state(runtime):
    path = state_db(runtime)
    if not path.is_file():
        return False, "", None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return db.execute("SELECT paused, checked_day, triggered_at FROM control WHERE id=1").fetchone() or (False, "", None)


def update(runtime, *, paused=None, checked_day=None, triggered_at=None):
    with closing(sqlite3.connect(state_db(runtime), timeout=5)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS control(
                   id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0,
                   checked_day TEXT NOT NULL DEFAULT '', triggered_at REAL)""")
        db.execute("INSERT OR IGNORE INTO control(id) VALUES(1)")
        if paused is not None:
            db.execute("UPDATE control SET paused=? WHERE id=1", (int(paused),))
        if checked_day is not None:
            db.execute("UPDATE control SET checked_day=? WHERE id=1", (checked_day,))
        if triggered_at is not None:
            db.execute("UPDATE control SET triggered_at=? WHERE id=1", (triggered_at,))


def decision(*, configured, paused, resume, score, quota):
    if not configured:
        return "disabled"
    if paused:
        return "paused"
    if not resume and (score is None or score < MIN_SCORE):
        return "insufficient_motivation"
    if not quota:
        return "quota_unavailable"
    return "eligible"


def command_action(message_type, actor, owner, text, aliases=()):
    if message_type != "private" or not owner or actor != owner:
        return None
    names = {"pause automatic evolution": True, "resume automatic evolution": False, **dict(aliases)}
    return names.get(text.strip().rstrip(".!。！").strip().casefold())


DEFAULT_AGY_MODEL = "gemini-helium-xhigh"
DEFAULT_AGY_PLANNER_MODEL = "gemini-4-neon-xhigh"


async def recover_at_startup(runtime, account, launcher=None, notice=None, agy=None, model=None, planner_model=None):
    """Run one recovery scan after an authenticated account arrives from NapCat."""
    await _launch(runtime, account, "--resume-interrupted", launcher, notice, agy, model, planner_model)


async def trigger_from_event(runtime, account, launcher=None, notice=None, agy=None, model=None, planner_model=None):
    if (await asyncio.to_thread(state, runtime))[0]:
        return
    if not queue_enabled() and not await asyncio.to_thread(configured, runtime):
        return
    await _launch(runtime, account, "--on-idea", launcher, notice, agy, model, planner_model)


def resolve_agy(configured_path=None):
    import shutil
    if configured_path and Path(configured_path).is_file():
        return str(configured_path)
    found = shutil.which("agy.exe" if os.name == "nt" else "agy")
    if found and Path(found).is_absolute() and Path(found).is_file():
        if configured_path:
            LOG.warning("Configured Antigravity CLI path expired, using installed CLI")
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "Microsoft" / "WinGet" / "Links" / "agy.exe"
        if candidate.is_file():
            if configured_path:
                LOG.warning("Configured Antigravity CLI path expired, using WinGet CLI")
            return str(candidate)
    return None


async def _launch(runtime, account, mode, launcher, notice, agy=None, model=None, planner_model=None):
    if account and queue_enabled():
        try:
            from evolution_queue import publish
            total = await asyncio.to_thread(publish, runtime, account)
            print(f"[GitHub queue] Synchronized {total} wishes", flush=True)
        except Exception as exc:
            LOG.warning("GitHub queue unavailable (%s)", type(exc).__name__)
        return
    if not account or os.name != "nt":
        return
    if launcher is None:
        launcher = runtime / "tools" / "autonomy_dev.py"
        if not launcher.is_file():
            launcher = runtime.with_name("gmn_bot_git") / "tools" / "autonomy_dev.py"
    launcher = Path(launcher).resolve()
    if not launcher.is_file():
        return
    args = [sys.executable, str(launcher), mode, "--runtime", str(runtime),
            "--bot-account", str(account)]
    if notice:
        args += ["--notice-config", str(notice)]
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
                              "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
                              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}}
    agy = resolve_agy(agy)
    if agy:
        env["AUTO_EVOLUTION_AGY_EXE"] = str(agy)
    env["AUTO_EVOLUTION_MODEL"] = (model or DEFAULT_AGY_MODEL).strip() or DEFAULT_AGY_MODEL
    env["AUTO_EVOLUTION_PLANNER_MODEL"] = (planner_model or DEFAULT_AGY_PLANNER_MODEL).strip() or DEFAULT_AGY_PLANNER_MODEL
    try:
        child = await asyncio.create_subprocess_exec(
            *args, cwd=str(launcher.parent.parent), env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        status = await child.wait()
        if status:
            LOG.warning("Autonomy runner %s exited with code %s", mode, status)
    except OSError as error:
        LOG.warning("Autonomy runner could not start (%s)", type(error).__name__)


def configured(runtime):
    value = os.environ.get("ENABLE_AUTO_EVOLUTION")
    if value is None:
        settings = runtime / "local_settings.json"
        if settings.is_file():
            value = json.loads(settings.read_text(encoding="utf-8-sig")).get("ENABLE_AUTO_EVOLUTION", False)
    return enabled(value)
