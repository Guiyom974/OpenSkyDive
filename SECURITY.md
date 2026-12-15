# Security Policy

OpenSkyDive sees your screen and injects Windows input as your user account, so its security boundaries are enforced in deterministic Python code outside the local models.

## Core guarantees

- **Loopback-only runtime:** All model HTTP calls use `openskydive.loopback.local_client`, which rejects any destination that is not a literal loopback IP (`127.0.0.1` / `::1`, refusing hostnames such as `localhost`), disables proxies (`trust_env=False`), and disables redirects (`follow_redirects=False`). `llama-server` starts with `LLAMA_ARG_OFFLINE=1` and a per-run random API key passed via the process environment.
- **Rules outside the models:** `openskydive.policy.Policy` judges every click, text entry, shortcut, app launch, and URL against the live UI Automation target and the user's own spoken/typed words. Password fields, password managers, banking/payment titles, and elevated (admin) windows are refused. Sending, deleting, terminals, non-user text in outward-facing apps, and unknown controls require confirmation.
- **Process-isolated input guard:** A separate `Guard` process watches low-level keyboard and mouse hooks on a 100 ms heartbeat; if the guard stalls (> 1 s) or dies, all input injection stops.
- **Pinned downloads:** `scripts/fetch_models.py` is the only component that connects to the internet, enforcing byte-size limits and pinned SHA-256 checksums from `models.lock.json`, plus per-file verification of unpacked `llama.cpp` binaries.
- **No content persisted on disk:** Screenshots and audio stay in memory. Daily step logs in `data/log/` record lengths rather than text and are pruned after 14 days.

For the full STRIDE threat model and accepted risks, see [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md).

## Reporting a vulnerability

Please open a private security advisory on GitHub rather than filing a public issue with exploit details. Include the reproduction steps, affected module (for example `policy.py`, `tools.py`, `loopback.py`, or `fetch_models.py`), and expected vs. observed behavior.
