# Private development inbox

The Pi publishes only approved topic keys and aggregate scores to a separate private GitHub repository. No QQ IDs, chat text, device names, Git credentials or generated patches are included. The queue is a snapshot. Its Git history shows changes. The Pi uses a write-enabled deploy key restricted to this repository. Never give it a personal GitHub token.

## Windows worker

Use Git for Windows with access to the private queue, Python 3.12 and a local authenticated Antigravity CLI. Start in an empty folder. The read-only inbox does not need Antigravity.

```powershell
git clone https://github.com/frostmoon-rui/gmn_bot.git gmn_bot_git
git clone https://github.com/frostmoon-rui/gmn_bot_autonomy.git
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\gmn_bot_git\requirements.txt ".\gmn_bot_autonomy[dev]"
git ls-remote https://github.com/frostmoon-rui/gmn-evolution-queue.git refs/heads/main
.\.venv\Scripts\python.exe .\gmn_bot_git\tools\queue_worker.py
```

Run with no flags to sync once, `--watch` to keep the local inbox current, `--work` to claim and process one eligible batch, or `--watch --work` to process new batches while the terminal is open. A watcher checks the Git reference every 120 seconds. No scheduled task, Bot login, NapCat or direct connection to the Pi is required. Close the watcher to stop checking. Files are under `%LOCALAPPDATA%\GMN\queue`.

Use trusted, clean local main checkouts. The source of the task is a local topic catalog. Workers never check out queue files or execute commands from them. Only a successful fast-forward push of an exclusive claim allows development. A changed set of qualifying topics or a new score band identifies a new batch. A paused queue prevents claims and stops development at the next successful stage check. Changes cannot propagate while offline.

Queue mode runs the existing quota checks, development, tests and Antigravity final review. It archives a candidate locally, without release, installation or bot restart. A reviewed receipt means a local patch exists, not that it shipped. A stopped batch is held for inspection. If the receipt push fails, run the same worker again with `--work` to reconcile its saved outcome. An interrupted job without a durable outcome stays claimed until an operator verifies the original worker has stopped and resolves the claim. Do not force push or discard a running claim.
