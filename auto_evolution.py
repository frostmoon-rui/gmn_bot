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


async def recover_at_startup(runtime, account, launcher=None, notice=None, codex=None):
    """Run one recovery scan after an authenticated account arrives from NapCat."""
    await _launch(runtime, account, "--resume-interrupted", launcher, notice, codex)


async def trigger_from_event(runtime, account, launcher=None, notice=None, codex=None):
    if not await asyncio.to_thread(configured, runtime) or (await asyncio.to_thread(state, runtime))[0]:
        return
    await _launch(runtime, account, "--on-idea", launcher, notice, codex)


def resolve_codex(configured_path):
    import shutil
    if configured_path and Path(configured_path).is_file():
        return str(configured_path)
    found = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if found and Path(found).is_absolute() and Path(found).is_file():
        if configured_path:
            LOG.warning("Configured Codex path expired, using installed CLI")
        return found
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue | "
                 "Sort-Object Version -Descending | Select-Object -First 1 -ExpandProperty InstallLocation)"],
                capture_output=True, text=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            install_dir = (proc.stdout or "").strip()
            if install_dir:
                candidate = Path(install_dir) / "app" / "resources" / "codex.exe"
                if candidate.is_file():
                    if configured_path:
                        LOG.warning("Configured Codex path expired, using installed Appx CLI")
                    return str(candidate)
        except (OSError, subprocess.SubprocessError):
            pass
    return None


async def _launch(runtime, account, mode, launcher, notice, codex):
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
    codex = resolve_codex(codex)
    if codex:
        env["AUTO_EVOLUTION_CODEX_EXE"] = str(codex)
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
