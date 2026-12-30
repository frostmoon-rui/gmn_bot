"""Portable Windows consumer. Default is a read-only synchronization."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

HOST = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOST))
sys.path.insert(1, str(HOST.with_name("gmn_bot_autonomy") / "src"))
import evolution_queue as queue


def _exchange(change, *, url=None, ssh=None):
    if url is None and ssh is None:
        return queue.exchange(change)
    return queue.exchange(change, url=url or queue.URL, ssh=ssh)


def receive(folder, *, url=None, ssh=None):
    state = _exchange(lambda state: state, url=url, ssh=ssh)
    path = folder / "inbox.json"
    tmp = folder / (uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)
    print(len(state["wishes"]), "wishes, eligible:", queue.eligible(state), flush=True)
    return state


def recover_receipt(folder, state, *, url=None, ssh=None):
    """Only the original worker, with a durable outcome, can replay a lost receipt."""
    claim = state.get("claim")
    if not claim or not isinstance(claim.get("nonce"), str):
        return False
    nonce = claim["nonce"]
    if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
        raise ValueError("Invalid claim")
    archive = folder / nonce
    if not (archive / "outcome.json").is_file():
        return False
    saved = json.loads((archive / "claim.json").read_text(encoding="utf-8"))
    if saved.get("nonce") != claim.get("nonce") or saved.get("batch") != claim.get("batch"):
        return False
    result = json.loads((archive / "outcome.json").read_text(encoding="utf-8"))["result"]
    _exchange(lambda current: queue.finish(current, claim, result), url=url, ssh=ssh)
    return True


def work(folder, state, *, url=None, ssh=None):
    if not queue.eligible(state):
        return
    import autonomy_dev as dev
    repo = HOST.with_name("gmn_bot_autonomy")
    git_bin = queue.resolve_git()
    has_git = bool(shutil.which(git_bin) or Path(git_bin).is_file())
    if not repo.is_dir() or not has_git or not (dev.agy_exe().is_file() or shutil.which("agy")):
        raise RuntimeError("Missing local developer tools")

    claimed_proposals = None

    def acquire(current):
        nonlocal claimed_proposals
        if current["wishes"] == state["wishes"]:
            c = queue.reserve(current)
            if c is not None:
                claimed_proposals = list(current.get("proposals", []))
            return c

    claim = _exchange(acquire, url=url, ssh=ssh)
    if not claim:
        return
    archive = folder / claim["nonce"]
    archive.mkdir()
    dev.durable_record(archive / "claim.json", claim)
    result = "stopped"
    try:
        args = argparse.Namespace(
            runtime=folder, repo=repo, bot_account=None, version=None,
            auto=True, dry_run=False, resume_interrupted=False, resume_from_patch=None,
            bootstrap_patch=None, hold_release=True, require_final_review=True,
            queue_claim=claim, queue_rows=state["wishes"],
            queue_proposals=claimed_proposals if claimed_proposals is not None else state.get("proposals", []),
            queue_url=url, queue_ssh=ssh,
        )
        os.environ["ENABLE_AUTO_EVOLUTION"] = "true"
        dev.DATA.mkdir(parents=True, exist_ok=True)
        dev.automatic_check(args, archive, dev.DEFAULT_NOTICE.copy())
        if (archive / "reviewed.json").is_file():
            result = "reviewed"
    finally:
        dev.durable_record(archive / "outcome.json", {"result": result})
        _exchange(lambda current: queue.finish(current, claim, result), url=url, ssh=ssh)
        print(result, archive, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", action="store_true", help="Compete for a job and run the local review pipeline")
    parser.add_argument("--watch", action="store_true", help="Keep syncing while signed in")
    args = parser.parse_args()
    folder = Path(os.getenv("LOCALAPPDATA", Path.home())) / "GMN" / "queue"
    folder.mkdir(parents=True, exist_ok=True)
    previous = None
    git_bin = queue.resolve_git()
    while True:
        try:
            tip = subprocess.check_output(
                [git_bin, "ls-remote", "--exit-code", queue.URL, queue.REF],
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never"),
                timeout=30,
            )
            if previous != tip:
                state = receive(folder)
                if args.work and not recover_receipt(folder, state):
                    work(folder, state)
                previous = tip
        except Exception as exc:
            if not args.watch:
                raise
            print(datetime.now(timezone.utc).isoformat(), type(exc).__name__, flush=True)
        if not args.watch:
            return
        time.sleep(120)


if __name__ == "__main__":
    main()
