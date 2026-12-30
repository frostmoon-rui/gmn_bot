"""Exchange aggregate requests only. No queue checkout, scripts, model prompts or credentials."""
from contextlib import closing
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import uuid

REPO = "frostmoon-rui/gmn-evolution-queue"
URL = "https://github.com/" + REPO + ".git"
REF = "refs/heads/main"
CLAIM_TTL_SECONDS = 3600
LOG = logging.getLogger(__name__)


def resolve_git():
    """Find git executable reliably on Windows even when not in default PATH."""
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\cmd\git.exe"),
        Path(r"C:\Program Files (x86)\Git\cmd\git.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "git"


def sanitize(rows):
    """Validate and sanitize aggregate wish rows before crossing the private Git queue boundary."""
    from importlib import import_module

    desires = import_module("gmn_autonomy.infra.desires")
    title = getattr(desires, "topic_title", desires.TOPICS.get)
    validate_open = getattr(desires, "open_key", None)
    if type(rows) is not list or len(rows) > 512:
        raise ValueError("Invalid request count")
    scores = {}
    for row in rows:
        if not isinstance(row, dict) or "key" not in row or "score" not in row:
            raise ValueError("Invalid aggregate")
        key, score = row["key"], row["score"]
        if (
            not isinstance(key, str)
            or not title(key)
            or key in scores
            or type(score) not in (int, float)
            or not math.isfinite(score)
            or not 0 < score <= 1_000_000
        ):
            raise ValueError("Invalid aggregate")
        if key.startswith("open_") and callable(validate_open):
            if validate_open(key[5:].replace("_", " ")) != key:
                raise ValueError("Invalid open capability aggregate")
        scores[key] = round(score, 2)
    return [dict(key=k, score=v) for k, v in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]


def sanitize_proposals(proposals, *, rejected_reasons=None, require_local_audit=False):
    """Idempotent Layer-2 privacy/schema sanitizer for structured queue proposals.

    - Never trusts remote privacy_audited=True; ALWAYS re-executes full deterministic PII/injection checks.
    - When require_local_audit=True (local DB -> publish export), also enforces Layer-1 independent audit flag.
    - Fault-isolated per item: a single corrupted/rejected proposal is skipped with an anonymous reason code
      (never logging sensitive raw text) so valid proposals are never blocked.
    """
    if proposals is None:
        return []
    if type(proposals) is not list:
        if rejected_reasons is not None:
            rejected_reasons.append({"index": -1, "reasons": ("proposals_not_list",)})
        LOG.warning("Skipped malformed queue proposals container (proposals_not_list)")
        return []
    from importlib import import_module

    try:
        desires = import_module("gmn_autonomy.infra.desires")
    except ImportError:
        return []
    validator = getattr(desires, "validate_external_proposal_with_reason", None)
    if not callable(validator):
        return []

    clean = []
    seen = set()
    for idx, item in enumerate(proposals[:128]):
        audited, reasons = validator(item, require_local_audit=require_local_audit)
        if audited is None:
            anon_reasons = tuple(str(r)[:64] for r in (reasons or ("validation_failed",)))
            if rejected_reasons is not None:
                rejected_reasons.append({"index": idx, "reasons": anon_reasons})
            LOG.warning("Rejected queue proposal #%d (%s)", idx, ",".join(anon_reasons))
            continue
        key = audited["capability_key"]
        if key in seen:
            if rejected_reasons is not None:
                rejected_reasons.append({"index": idx, "reasons": ("duplicate_capability_key",)})
            LOG.warning("Skipped duplicate queue proposal #%d (duplicate_capability_key)", idx)
            continue
        seen.add(key)
        clean.append(audited)
    clean.sort(key=lambda row: (-float(row.get("score", 0.0)), row["capability_key"]))
    return clean


def batch(rows):
    bands = sorted((r["key"], int(math.log2(r["score"]))) for r in rows if r["score"] >= 2)
    return hashlib.sha256(json.dumps(bands).encode()).hexdigest() if bands else ""


def claim_expired(claim, now=None):
    """Check whether a remote worker claim lease has gone stale (zombie claim)."""
    if not isinstance(claim, dict):
        return False
    now = time.time() if now is None else float(now)
    expires = claim.get("expires_at")
    if isinstance(expires, (int, float)) and expires > 0:
        return now >= expires
    claimed = claim.get("claimed_at")
    if isinstance(claimed, (int, float)) and claimed > 0:
        return now >= claimed + CLAIM_TTL_SECONDS
    return False


def eligible(state, *, now=None):
    job = batch(state["wishes"])
    active_claim = state.get("claim")
    if active_claim and claim_expired(active_claim, now=now):
        active_claim = None
    return bool(job and state["paused"] is False and not active_claim and job not in state["receipts"])


def reserve(state, *, now=None, ttl=CLAIM_TTL_SECONDS, worker_id=None):
    now = time.time() if now is None else float(now)
    if not eligible(state, now=now):
        return None
    claim = {
        "batch": batch(state["wishes"]),
        "nonce": uuid.uuid4().hex,
        "claimed_at": round(now, 3),
        "expires_at": round(now + max(60, int(ttl)), 3),
        "worker_id": str(worker_id or socket.gethostname())[:48],
    }
    state["claim"] = claim
    return claim


def renew_claim(state, claim, *, now=None, ttl=CLAIM_TTL_SECONDS):
    """Extend an active claim lease for a live worker without disturbing other workers."""
    current = state.get("claim")
    if not claim or not current or current.get("nonce") != claim.get("nonce") or current.get("batch") != claim.get("batch"):
        return None
    now = time.time() if now is None else float(now)
    updated = dict(current, expires_at=round(now + max(60, int(ttl)), 3))
    state["claim"] = updated
    return updated


def finish(state, claim, result):
    current = state.get("claim")
    if (
        not claim
        or not current
        or current.get("nonce") != claim.get("nonce")
        or current.get("batch") != claim.get("batch")
        or result not in ("reviewed", "stopped", "baseline")
    ):
        raise ValueError("Unexpected receipt")
    state["receipts"][claim["batch"]] = result
    state["claim"] = None


def exchange(change, url=URL, ssh=None):
    """Optimistic concurrency. Two children of one commit cannot both fast-forward main."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if ssh:
        env["GIT_SSH_COMMAND"] = ssh
    git_bin = resolve_git()
    with tempfile.TemporaryDirectory(prefix="gmn-queue-") as tmp:
        def git(*args, data=None):
            p = subprocess.run(
                [git_bin, "-c", "user.name=frostmoon-rui", "-c",
                 "user.email=frostmoon-rui@users.noreply.github.com",
                 "-c", "core.hooksPath=" + tmp + "/disabled", *args],
                cwd=tmp, env=env, capture_output=True, input=data,
                timeout=45, check=True,
            )
            return p.stdout.decode().strip()

        git("init", "--quiet", "--bare")
        git("fetch", "-q", "--no-tags", "--depth=1", url, REF)
        head = git("rev-parse", "FETCH_HEAD")
        state = {"paused": True, "wishes": [], "receipts": {}, "claim": None}
        if git("ls-tree", head, "--", "queue.json"):
            if int(git("cat-file", "-s", head + ":queue.json")) > 131072:
                raise ValueError("Oversized queue")
            state = json.loads(git("show", head + ":queue.json"))
            state["wishes"] = sanitize(state["wishes"])
            # Legacy queues without "proposals" load smoothly; external proposals are always re-audited.
            if "proposals" in state:
                cleaned_props = sanitize_proposals(state["proposals"], require_local_audit=False)
                state["proposals"] = cleaned_props
            if type(state["paused"]) is not bool or type(state["receipts"]) is not dict:
                raise ValueError("Invalid queue")
        before = json.dumps(state, sort_keys=True)
        result = change(state)
        if before != json.dumps(state, sort_keys=True):
            # Re-verify before writing so mutations from change() can never emit malformed/unsafe queue data.
            state["wishes"] = sanitize(state["wishes"])
            if "proposals" in state:
                state["proposals"] = sanitize_proposals(state["proposals"], require_local_audit=False)
            git("read-tree", head)
            blob = git("hash-object", "-w", "--stdin", data=(json.dumps(state, indent=2) + "\n").encode())
            git("update-index", "--add", "--cacheinfo", "100644," + blob + ",queue.json")
            commit = git("commit-tree", git("write-tree"), "-p", head, "-m", "Update anonymous development queue")
            git("push", "-q", url, commit + ":" + REF)
        return result


def _record_sync_telemetry(path, account, ok, *, rejected_count=0):
    try:
        from gmn_autonomy.infra.telemetry import record_metric
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            record_metric(db, int(account), time.time(), "github_sync_ok" if ok else "github_sync_failed")
            if rejected_count > 0:
                record_metric(db, int(account), time.time(), "privacy_audit_rejected", "queue_export", rejected_count)
    except Exception:
        pass


def build_export_payload(db_path, account, *, now=None):
    """Build sanitized wishes and independently audited proposals from local SQLite (no remote push).

    Prevents any unaudited or Layer-2-rejected open_* capability_key from leaking through wishes.
    """
    from gmn_autonomy.infra import desires
    ranked = desires.ranked
    list_proposals = getattr(desires, "list_proposals", None)
    validate_external_proposal = getattr(desires, "validate_external_proposal", None)

    ts = time.time() if now is None else float(now)
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        has_prop_table = bool(
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='autonomy_desire_proposals'").fetchone()
        )
        rows = ranked(db, int(account), ts, limit=None)
        raw_proposals = list_proposals(db, int(account), include_resolved=False) if has_prop_table and callable(list_proposals) else []

    rejected = []
    positive_rows = [row for row in rows if row.get("score", 0) > 0]
    scores_by_key = {row["key"]: row["score"] for row in positive_rows if row.get("key")}

    # Audit candidate proposals first so any open_* wish whose proposal fails Layer-1 or Layer-2
    # is blocked from BOTH proposals AND wishes.
    enriched_proposals = [
        dict(prop, score=scores_by_key[prop["capability_key"]])
        for prop in raw_proposals
        if prop.get("capability_key") in scores_by_key
    ]
    audited_props = sanitize_proposals(
        enriched_proposals, rejected_reasons=rejected, require_local_audit=True
    )
    approved_open_keys = {
        prop["capability_key"]
        for prop in audited_props
        if str(prop.get("capability_key", "")).startswith("open_")
    }

    filtered_wishes = []
    for row in positive_rows:
        key = row.get("key", "")
        if key.startswith("open_"):
            if has_prop_table and key not in approved_open_keys:
                rejected.append({"index": -1, "reasons": ("unaudited_open_wish_blocked",)})
                LOG.warning("Blocked unaudited open wish from queue export (unaudited_open_wish_blocked)")
                continue
            if not has_prop_table and (not callable(validate_external_proposal) or
                                       validate_external_proposal({"capability_key": key}) is None):
                rejected.append({"index": -1, "reasons": ("invalid_legacy_open_wish_blocked",)})
                LOG.warning("Blocked invalid legacy open wish from queue export (invalid_legacy_open_wish_blocked)")
                continue
        filtered_wishes.append(row)

    wishes = sanitize(filtered_wishes)
    valid_wish_keys = {w["key"] for w in wishes}
    audited_props = [p for p in audited_props if p["capability_key"] in valid_wish_keys]
    return wishes, audited_props, rejected


def publish(runtime, account, *, url=None, ssh=None):
    import auto_evolution

    path = Path(runtime) / "autonomy.local.sqlite3"
    rejected_total = 0

    def update(state):
        nonlocal rejected_total
        wishes, audited_props, rejected = build_export_payload(path, account)
        rejected_total = len(rejected)
        state["wishes"] = wishes
        if audited_props:
            state["proposals"] = audited_props
        else:
            state.pop("proposals", None)
        # On Raspberry Pi (ENABLE_AUTO_EVOLUTION=false + GMN_QUEUE_SSH set), only the owner's
        # explicit pause switch halts remote queue publishing; Windows workers run development.
        state["paused"] = bool(auto_evolution.state(runtime)[0])
        return len(state["wishes"])

    target_url = url or ("ssh://git@ssh.github.com:443/" + REPO + ".git")
    target_ssh = os.environ["GMN_QUEUE_SSH"] if (url is None and ssh is None) else ssh
    for i in range(3):
        try:
            total = exchange(update, target_url, target_ssh)
            _record_sync_telemetry(path, account, True, rejected_count=rejected_total)
            return total
        except (subprocess.SubprocessError, OSError):
            if i == 2:
                _record_sync_telemetry(path, account, False, rejected_count=rejected_total)
                raise
            time.sleep(2 ** i)
