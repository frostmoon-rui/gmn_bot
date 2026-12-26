"""Exchange aggregate requests only. No queue checkout, scripts, model prompts or credentials."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import closing

REPO = "frostmoon-rui/gmn-evolution-queue"
URL = "https://github.com/" + REPO + ".git"
REF = "refs/heads/main"


def sanitize(rows):
    from importlib import import_module
    desires = import_module("gmn_autonomy.infra.desires")
    title = getattr(desires, "topic_title", desires.TOPICS.get)
    if type(rows) is not list or len(rows) > 512:
        raise ValueError("Invalid request count")
    scores = {}
    for row in rows:
        key, score = row["key"], row["score"]
        if (not isinstance(key, str) or not title(key) or key in scores or type(score) not in (int, float)
                or not 0 < score <= 1000000):
            raise ValueError("Invalid aggregate")
        scores[key] = round(score, 2)
    return [dict(key=k, score=v) for k, v in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]


def batch(rows):
    bands = sorted((r["key"], int(math.log2(r["score"]))) for r in rows if r["score"] >= 2)
    return hashlib.sha256(json.dumps(bands).encode()).hexdigest() if bands else ""


def eligible(state):
    job = batch(state["wishes"])
    return bool(job and state["paused"] is False and not state.get("claim")
                and job not in state["receipts"])


def reserve(state):
    if not eligible(state):
        return None
    claim = {"batch": batch(state["wishes"]), "nonce": uuid.uuid4().hex}
    state["claim"] = claim
    return claim


def finish(state, claim, result):
    if not claim or claim != state.get("claim") or result not in ("reviewed", "stopped", "baseline"):
        raise ValueError("Unexpected receipt")
    state["receipts"][claim["batch"]] = result
    state["claim"] = None


def exchange(change, url=URL, ssh=None):
    """Optimistic concurrency. Two children of one commit cannot both fast-forward main."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if ssh:
        env["GIT_SSH_COMMAND"] = ssh
    with tempfile.TemporaryDirectory(prefix="gmn-queue-") as tmp:
        def git(*args, data=None):
            p = subprocess.run(["git", "-c", "user.name=frostmoon-rui", "-c",
                                "user.email=frostmoon-rui@users.noreply.github.com",
                                "-c", "core.hooksPath=" + tmp + "/disabled", *args],
                               cwd=tmp, env=env, capture_output=True, input=data,
                               timeout=45, check=True)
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
            if type(state["paused"]) is not bool or type(state["receipts"]) is not dict:
                raise ValueError("Invalid queue")
        before = json.dumps(state, sort_keys=True)
        result = change(state)
        if before != json.dumps(state, sort_keys=True):
            git("read-tree", head)
            blob = git("hash-object", "-w", "--stdin", data=(json.dumps(state, indent=2)+"\n").encode())
            git("update-index", "--add", "--cacheinfo", "100644," + blob + ",queue.json")
            commit = git("commit-tree", git("write-tree"), "-p", head, "-m", "Update anonymous development queue")
            git("push", "-q", url, commit + ":" + REF)
        return result


def publish(runtime, account):
    import auto_evolution
    from gmn_autonomy.infra.desires import ranked
    path = Path(runtime) / "autonomy.local.sqlite3"
    def update(state):
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
            rows = ranked(db, int(account), time.time(), limit=None)
        state["wishes"] = sanitize([r for r in rows if r["score"] > 0])
        state["paused"] = bool(auto_evolution.state(runtime)[0]) or not auto_evolution.configured(runtime)
        return len(state["wishes"])
    for i in range(3):
        try:
            return exchange(update, "ssh://git@ssh.github.com:443/"+REPO+".git",
                            os.environ["GMN_QUEUE_SSH"])
        except (subprocess.SubprocessError, OSError):
            if i == 2:
                raise
            time.sleep(2 ** i)
