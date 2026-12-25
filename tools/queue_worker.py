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


def receive(folder):
    state = queue.exchange(lambda state: state)
    path = folder / "inbox.json"
    tmp = folder / (uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)
    print(len(state["wishes"]), "wishes, eligible:", queue.eligible(state), flush=True)
    return state


def recover_receipt(folder, state):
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
    if json.loads((archive / "claim.json").read_text(encoding="utf-8")) != claim:
        return False
    result = json.loads((archive / "outcome.json").read_text(encoding="utf-8"))["result"]
    queue.exchange(lambda current: queue.finish(current, claim, result))
    return True


def work(folder, state):
    if not queue.eligible(state):
        return
    import autonomy_dev as dev
    repo = HOST.with_name("gmn_bot_autonomy")
    if not repo.is_dir() or not shutil.which("git") or not (dev.agy_exe().is_file() or shutil.which("agy")):
        raise RuntimeError("Missing local developer tools")
    def acquire(current):
        if current["wishes"] == state["wishes"]:
            return queue.reserve(current)
    claim = queue.exchange(acquire)
    if not claim:
        return
    archive = folder / claim["nonce"]
    archive.mkdir()
    dev.durable_record(archive / "claim.json", claim)
    result = "stopped"
    try:
        args = argparse.Namespace(runtime=folder, repo=repo, bot_account=None, version=None,
            auto=True, dry_run=False, resume_interrupted=False, resume_from_patch=None,
            bootstrap_patch=None, hold_release=True, require_final_review=True,
            queue_claim=claim, queue_rows=state["wishes"])
        os.environ["ENABLE_AUTO_EVOLUTION"] = "true"
        dev.DATA.mkdir(parents=True, exist_ok=True)
        dev.automatic_check(args, archive, dev.DEFAULT_NOTICE.copy())
        if (archive / "reviewed.json").is_file():
            result = "reviewed"
    finally:
        dev.durable_record(archive / "outcome.json", {"result": result})
        queue.exchange(lambda current: queue.finish(current, claim, result))
        print(result, archive, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", action="store_true", help="Compete for a job and run the local review pipeline")
    parser.add_argument("--watch", action="store_true", help="Keep syncing while signed in")
    args = parser.parse_args()
    folder = Path(os.getenv("LOCALAPPDATA", Path.home())) / "GMN" / "queue"
    folder.mkdir(parents=True, exist_ok=True)
    previous = None
    while True:
        try:
            tip = subprocess.check_output(["git", "ls-remote", "--exit-code", queue.URL, queue.REF],
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never"), timeout=30)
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
