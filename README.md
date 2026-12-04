# Reddit Archive

Offline, local-first archive of your saved Reddit posts and comments (plus your own posts/comments when included in a Reddit data export). Everything stays on your machine—no Reddit API keys, app credentials, proxies, or external uploads are used.

---

## Requirements & Setup

- **Python 3** (a virtual environment is present at `.venvs/`)
- **Playwright + Firefox** (required only for `--check-saved`, `--browse`, `--unsave` without `--dry-run`, and `refresh_formatting.py`):
  ```bash
  .venvs/bin/python -m pip install playwright
  .venvs/bin/python -m playwright install firefox
  ```
- Offline and HTTP-only modes (`export` import, `--rebuild`, `--dedupe-media`, `--delete`, `--undelete`, `--fetch-media`, `--unsave --dry-run`, and `--serve`) do not require Firefox.

---

## Archive Layout

By default, files are written under `~/Desktop/Reddit Archive` (override with `--out`):

| Path | Purpose |
| --- | --- |
| `inventory.json` | Master catalog of known saved/own items and capture status. |
| `errors.json` | Recorded capture/lookup failures keyed by thread ID. |
| `index.html` | Browsable offline archive index grouped by subreddit. |
| `queue.html` | Remaining uncaptured/queued threads. |
| `unresolved.csv` / `unrecognized.csv` | Export rows that could not be resolved or recognized. |
| `data/` | Extracted structured JSON snapshots per thread. |
| `pages/` | Raw HTML pages captured from Reddit. |
| `threads/` | Rendered standalone offline HTML thread pages. |
| `media/` | Downloaded post and gallery/carousel images embedded in `threads/`. |
| `firefox-profile/` | Persistent Firefox profile (cookies/login persist across runs). |
| `.archive.lock` | Exclusive lock file preventing concurrent writes to the same archive. |
| `.refresh-formatting-state.json` | Progress tracker for `refresh_formatting.py`. |

---

## Main Pipeline CLI (`reddit_archive.py`)

### Input & Paths

| Flag | Default | Description |
| --- | --- | --- |
| `export` *(positional, optional)* | `None` | Path to a Reddit export `.zip` or folder containing `saved_posts.csv` and `saved_comments.csv` (and optional `posts.csv` / `comments.csv`). Optional once `inventory.json` exists or when using `--check-saved`. |
| `--out <dir>` | `~/Desktop/Reddit Archive` | Archive root directory. |
| `--profile <dir>` | `<out>/firefox-profile` | Persistent Firefox profile directory. |

### Action Modes

| Flag | Network / Browser | Description |
| --- | --- | --- |
| *(no action flags)* | Offline | Imports `export` (if provided) and renders `index.html`, `queue.html`, and `threads/`. |
| `--rebuild` | Offline | Re-parses already saved raw HTML under `pages/` without opening a browser or touching the network. |
| `--dedupe-media` | Offline | Removes duplicate preview/original images from previously saved threads. |
| `--delete <PID ...>` | Offline | Deletes one or more thread IDs (optional `t3_` prefix) from `inventory.json`, `errors.json`, `data/`, `threads/`, `pages/`, and `media/`, then re-renders index/queue. |
| `--undelete` | HTTP APIs (no Firefox) | Recovers missing title, author, body, link, and image/gallery data for deleted/removed posts via Arctic Shift and PullPush, downloads recovered images, and marks recovered posts. |
| `--fetch-media` | HTTP (no Firefox) | Downloads and embeds missing post and gallery/carousel images for previously saved threads. |
| `--check-saved` | Firefox | Opens `/user/<username>/saved/`, waits if login or a human check is needed, scans for newly saved posts/comments, and adds them to `inventory.json`. |
| `--browse` | Firefox | Opens each remaining queued thread in a visible Firefox window, expands comments, saves HTML/data, and downloads media. |
| `--unsave` | Firefox | Unsave verified backed-up posts and comments from Reddit `/saved/`. |
| `--serve` | Local HTTP (`127.0.0.1`) | Serves the local archive so thread pages support one-click delete (`POST /api/delete`). |

### Mode-Specific Options

- **For `--check-saved` / `--unsave`:**
  - `--user <name>`: Reddit username whose `/saved/` tab to check or unsave from (default: `brenex`).
  - `--saved-url <url>`: Override the `/saved/` URL (default: `https://www.reddit.com/user/<user>/saved/`).
  - `--full-saved-scan`: Scan all pages of `/saved/` instead of stopping at already-saved items (`--check-saved`).
  - `--dry-run`: With `--unsave`, preview eligible items without opening Firefox.
- **For `--serve`:**
  - `--port <int>`: Local HTTP port, `0–65535` (default: `8765`).
  - `--no-open`: Do not automatically open the browser when starting the server.

### Pacing, Limits & Re-processing

| Flag | Default | Bounds / Notes | Applies To |
| --- | --- | --- | --- |
| `--delay <sec>` | `30` | Minimum `10` | `--browse`, `--unsave` |
| `--expand-delay <sec>` | `2` | Minimum `1` | `--browse`, `--undelete`, `--fetch-media` |
| `--max-expansions <n>` | `40` | `1–200` | `--browse` |
| `--limit <n>` | `None` | Minimum `1` | `--undelete`, `--fetch-media`, `--browse`, `--unsave` |
| `--refresh` | `False` | Re-processes already saved, unsaved, or not-found items | `--undelete`, `--fetch-media`, `--browse`, `--unsave` |

---

## Flag Compatibility & Execution Order

### Stage Order in a Single Run

When multiple flags are passed to `reddit_archive.py`, stages execute in this order:

1. `export` import + `--rebuild` + `--dedupe-media`
2. `--delete` *(if set, deletes the listed IDs, updates index/queue, and exits—skips steps 3–6)*
3. `--undelete`
4. `--fetch-media` *(skipped if `--browse` or `--serve` is also passed)*
5. `--serve` *(if set, starts the local server and skips step 6)* **or** `--unsave --dry-run` *(skips Firefox)*
6. Single shared Firefox session: `--check-saved` → `--browse` → `--unsave`

### Rules, Overrides & Caveats

- **Validation errors (script exits immediately):**
  - `--dry-run` **requires** `--unsave`.
  - `--dry-run` **cannot** be combined with `--check-saved`, `--browse`, or `--serve`.
  - `--delay < 10`, `--expand-delay < 1`, `--max-expansions` outside `1–200`, `--limit < 1`, `--port` outside `0–65535`, or malformed `--delete` IDs are rejected.
- **Silent overrides:**
  - `--delete` short-circuits all network, browser, and server flags.
  - `--serve` skips `--fetch-media`, `--check-saved`, `--browse`, and `--unsave`.
  - `--browse` skips standalone `--fetch-media` (because `--browse` already backfills missing images).
- **Shared `--limit` across `--browse` + `--unsave`:**
  - When `--browse` and `--unsave` run in the same invocation, `--limit` caps the **combined** count: if `--browse` opens `K` threads, `--unsave` processes at most `limit - K` items.

---

## Companion Script (`refresh_formatting.py`)

One-time script to re-open older threads in Firefox and upgrade plain-text comments (such as expanded/lazy-loaded branches captured before Rich HTML-to-Markdown extraction was added) without losing previously captured text. Progress is saved in `<out>/.refresh-formatting-state.json` so interrupted runs resume cleanly.

| Flag | Default | Description |
| --- | --- | --- |
| `--out <dir>` | `~/Desktop/Reddit Archive` | Archive root directory. |
| `--profile <dir>` | `<out>/firefox-profile` | Firefox profile directory. |
| `--delay <sec>` | `30` (min `10`) | Seconds between threads. |
| `--expand-delay <sec>` | `2` (min `1`) | Seconds between expansion clicks. |
| `--max-expansions <n>` | `40` (max `200`) | Expansion clicks per thread. |
| `--limit <n>` | `None` (min `1`) | Refresh at most `n` threads this run. |
| `--pid <PID ...>` | `None` | Refresh only these specific thread IDs. |
| `--since <ISO>` | `2026-12-03T16:47:00-08:00` | Skip threads captured at or after this ISO-8601 timestamp (`none` to disable). |
| `--all` | `False` | Ignore `.refresh-formatting-state.json` and `--since` cutoff. |
| `--reset` | `False` | Delete `.refresh-formatting-state.json` before starting. |
| `--dry-run` / `--status` | `False` | Show remaining threads to refresh without opening Firefox. |

All `refresh_formatting.py` flags can be combined freely.

---

## Example Workflows

**1. Initial import from a Reddit export ZIP (offline):**
```bash
.venvs/bin/python reddit_archive.py ~/Downloads/reddit-export.zip
```

**2. Full sync cycle (discover new saves → archive them → unsave backed-up items) in one Firefox session:**
```bash
.venvs/bin/python reddit_archive.py --check-saved --browse --unsave
```

**3. Small test batch with faster pacing:**
```bash
.venvs/bin/python reddit_archive.py --check-saved --browse --limit 10 --delay 12 --expand-delay 1
```

**4. Recover deleted/removed posts, then backfill missing images (no Firefox):**
```bash
.venvs/bin/python reddit_archive.py --undelete --fetch-media
```

**5. Preview eligible unsave targets, then unsave up to 25 items for a specific user:**
```bash
.venvs/bin/python reddit_archive.py --unsave --dry-run --user my_username
.venvs/bin/python reddit_archive.py --unsave --user my_username --limit 25
```

**6. Offline maintenance (re-parse raw HTML, clean duplicate media, and browse locally):**
```bash
.venvs/bin/python reddit_archive.py --rebuild --dedupe-media --serve --port 8765
```

**7. Delete specific threads from the local archive:**
```bash
.venvs/bin/python reddit_archive.py --delete 1n33ac6 t3_abc123
```

**8. Check and run the formatting refresh script in batches:**
```bash
.venvs/bin/python refresh_formatting.py --dry-run
.venvs/bin/python refresh_formatting.py --limit 50
```

---

## Operational Notes & Safety

- **Safe interruption:** Pressing `Ctrl+C` stops cleanly after saving completed threads; re-run the same command to resume.
- **Concurrency:** `.archive.lock` prevents two processes from modifying the same archive simultaneously.
- **Unsave guardrails:** `--unsave` only removes items from Reddit `/saved/` after verifying a complete local archive with downloaded media and non-removed content (or recovered via `--undelete`). Always check with `--unsave --dry-run` first.
- **Browser login & challenges:** If Reddit prompts for login or a human verification check during `--check-saved`, `--browse`, or `--unsave`, complete it directly in the visible Firefox window; the script waits and continues once resolved.
- **File permissions & timestamps:** Both scripts set `umask(0o077)` (owner-only permissions) and record dates in UTC.
