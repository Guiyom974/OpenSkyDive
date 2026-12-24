# Security Policy

OpenSkyDive sees your screen and injects Windows input as your user account, so its security boundaries are enforced in deterministic Python code outside the local models.

## Core guarantees

- **Local models stay local:** All calls to the local models use `openskydive.loopback.local_client`, which rejects any destination that is not a literal loopback IP (`127.0.0.1` / `::1`, refusing hostnames such as `localhost`), disables proxies (`trust_env=False`), and disables redirects (`follow_redirects=False`). `llama-server` starts with `LLAMA_ARG_OFFLINE=1` and a per-run random API key passed via the process environment.
- **Rules outside the models:** `openskydive.policy.Policy` judges every click, text entry, shortcut, app launch, and URL against the live UI Automation target and the user's own spoken/typed words. Password fields, password managers, banking/payment titles, and elevated (admin) windows are refused. The one exception is the optional secret box (`secret_box`, off by default): only you, at the computer, can type into it, and no model sees the value. Sending, deleting, terminals, non-user text in outward-facing apps, and unknown controls require confirmation.
- **Process-isolated input guard:** A separate `Guard` process watches low-level keyboard and mouse hooks on a 100 ms heartbeat; if the guard stalls (> 1 s) or dies, all input injection stops.
- **Pinned downloads:** `scripts/fetch_models.py` downloads the models and the engine during setup, enforcing byte-size limits and pinned SHA-256 checksums from `models.lock.json`, plus per-file verification of unpacked `llama.cpp` binaries.
- **Little kept on disk:** Audio stays in memory, and so do screenshots unless you switch on step pictures (`history_pictures`, off by default; small masked pictures, deleted after 7 days). Daily step logs in `data/log/` hold your requests, with anything that looks like a secret left out, and record lengths instead of typed text; they are deleted after 30 days (`history_days`). Ways it learned from finished tasks go after 90 days (`experience_days`). Undo lists of the everyday jobs hold file names and are deleted after 30 days. What you ask it to remember, such as notes, reminders, routines and macros, stays in `data/` until you delete it.

## What can use the network

There is no telemetry. After setup, only these connect to anything outside the computer:

| What | When | What is sent |
| --- | --- | --- |
| Your browser and other apps | When a task you asked for uses them | What the task needs; sending, posting and text that is not yours are asked about first |
| Helper models (Claude, MiMo, Poe) | Off by default (`helpers`) | Your words; page text and anything else only after a question. Text that looks like a key is refused |
| Web lookups through Poe | **On by default if a Poe key is set up on the computer**, at most three per task. Empty `poe_search_model` and `poe_search_deep_model` switch them off | The search question |
| Coding agents you talk to | Only in folders listed under `agent_projects` (none by default) | Your request, through the agent's own program and account |
| Update check | Only when you ask for it | The app's name and version |
| Phone remote | Off by default (`remote`) | Opens an encrypted port on one private address of your home network, for paired phones only |

For the full STRIDE threat model and accepted risks, see [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md).

## Reporting a vulnerability

Please open a private security advisory on GitHub rather than filing a public issue with exploit details. Include the reproduction steps, affected module (for example `policy.py`, `tools.py`, `loopback.py`, or `fetch_models.py`), and expected vs. observed behavior.
