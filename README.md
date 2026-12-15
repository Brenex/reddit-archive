# Reddit Archive

Offline, local-first archive of your saved Reddit posts and comments (plus your own posts/comments when included in a Reddit data export). Everything stays on your machine—no Reddit API keys, app credentials, proxies, or external uploads are used.

---

## Requirements & Setup

- **Python 3** (create a local virtual environment at `.venvs/` if not already present):
  ```bash
  python3 -m venv .venvs
  ```
- **Playwright + Firefox** (required only for `--scrape-saved`, `--check-saved`, `--browse`, and `--unsave` without `--dry-run`):
  ```bash
  .venvs/bin/python -m pip install playwright
  .venvs/bin/python -m playwright install firefox
  ```
- Offline and HTTP-only modes (`export` import, `--rebuild`, `--dedupe-media`, `--delete`, `--undelete`, `--fetch-media`, `--unsave --dry-run`, and `--serve`) do not require Firefox.

---

## Archive Layout

By default, files are written alongside `reddit_archive.py` in the project directory (override with `--out`):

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

---

## Main Pipeline CLI (`reddit_archive.py`)

### Input & Paths

| Flag | Default | Description |
| --- | --- | --- |
| `export` *(positional, optional)* | `None` | Alternative checklist source: path to a Reddit export `.zip` or folder containing `saved_posts.csv` and `saved_comments.csv` (and optional `posts.csv` / `comments.csv`). Useful for large saved lists (>1,000 items, where Reddit's web `/saved/` feed caps out) or offline/own-writing imports. |
| `--out <dir>` | Directory containing `reddit_archive.py` | Archive root directory. |
| `--profile <dir>` | `<out>/firefox-profile` | Persistent Firefox profile directory. |

### Action Modes

| Flag | Network / Browser | Description |
| --- | --- | --- |
| *(no action flags)* | Offline | Imports `export` (if provided) and renders `index.html`, `queue.html`, and `threads/` from an existing `inventory.json`. |
| `--scrape-saved` | Firefox | Primary discovery mode: opens `https://www.reddit.com/user/<username>/saved/`, waits if login or a human check is needed, scrolls/pages through your entire visible saved list, and populates `inventory.json` without needing a CSV export. |
| `--check-saved` | Firefox | Incremental check: opens `/user/<username>/saved/` and stops once it reaches already-known items (unless `--full-saved-scan` is passed). |
| `--browse` | Firefox | Opens each remaining queued thread in a visible Firefox window, expands comments, saves HTML/data, and downloads media. On a brand-new archive without `inventory.json` or `export`, automatically runs `--scrape-saved` first. |
| `--unsave` | Firefox | Unsave verified backed-up posts and comments from Reddit `/saved/`. |
| `--undelete` | HTTP APIs (no Firefox) | Recovers missing title, author, body, link, and image/gallery data for deleted/removed posts via Arctic Shift and PullPush, downloads recovered images, and marks recovered posts. |
| `--fetch-media` | HTTP (no Firefox) | Downloads and embeds missing post and gallery/carousel images for previously saved threads. |
| `--rebuild` | Offline | Re-parses already saved raw HTML under `pages/` without opening a browser or touching the network. |
| `--dedupe-media` | Offline | Removes duplicate preview/original images from previously saved threads. |
| `--delete <PID ...>` | Offline | Deletes one or more thread IDs (optional `t3_` prefix) from `inventory.json`, `errors.json`, `data/`, `threads/`, `pages/`, and `media/`, then re-renders index/queue. |
| `--serve` | Local HTTP (`127.0.0.1`) | Serves the local archive so thread pages support one-click delete (`POST /api/delete`). |

### Mode-Specific Options

- **For `--scrape-saved` / `--check-saved` / `--unsave`:**
  - `--user <name>`: Reddit username whose `/saved/` page to scrape, check, or unsave from (default: `brenex`).
  - `--saved-url <url>`: Override the `/saved/` URL (default: `https://www.reddit.com/user/<user>/saved/`). Passing `--saved-url` without `--unsave` or `--check-saved` scrapes that URL automatically.
  - `--full-saved-scan`: With `--check-saved`, scan all pages of `/saved/` instead of stopping at already-saved items.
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
6. Single shared Firefox session: `--scrape-saved` (or `--check-saved`) → `--browse` → `--unsave`

### Rules, Overrides & Caveats

- **Validation errors (script exits immediately):**
  - `--dry-run` **requires** `--unsave`.
  - `--dry-run` **cannot** be combined with `--scrape-saved`, `--check-saved`, `--browse`, or `--serve`.
  - `--delay < 10`, `--expand-delay < 1`, `--max-expansions` outside `1–200`, `--limit < 1`, `--port` outside `0–65535`, or malformed `--delete` IDs are rejected.
- **Silent overrides:**
  - `--delete` short-circuits all network, browser, and server flags.
  - `--serve` skips `--fetch-media`, `--scrape-saved`, `--check-saved`, `--browse`, and `--unsave`.
  - `--browse` skips standalone `--fetch-media` (because `--browse` already backfills missing images), and on a brand-new archive (no `inventory.json` and no `export`) automatically runs `--scrape-saved` first.
  - `--scrape-saved` takes precedence over `--check-saved` if both are passed (performing one full `/saved/` scan).
- **Shared `--limit` across `--browse` + `--unsave`:**
  - When `--browse` and `--unsave` run in the same invocation, `--limit` caps the **combined** count: if `--browse` opens `K` threads, `--unsave` processes at most `limit - K` items.

---

## Example Workflows

**1. Scrape `/user/brenex/saved/` and build the checklist (no CSV export needed):**
```bash
.venvs/bin/python reddit_archive.py --scrape-saved
```

**2. Full sync cycle (scrape `/saved/` → archive all threads → unsave backed-up items) in one Firefox session:**
```bash
.venvs/bin/python reddit_archive.py --scrape-saved --browse --unsave
```

**3. Small test batch with faster pacing (or incremental check for new saves):**
```bash
.venvs/bin/python reddit_archive.py --scrape-saved --browse --limit 10 --delay 12 --expand-delay 1
.venvs/bin/python reddit_archive.py --check-saved --browse
```

**4. Alternative method for large save lists (>1,000 items) or own writing via Reddit export ZIP:**
```bash
.venvs/bin/python reddit_archive.py /path/to/reddit-export.zip
```

**5. Recover deleted/removed posts, then backfill missing images (no Firefox):**
```bash
.venvs/bin/python reddit_archive.py --undelete --fetch-media
```

**6. Preview eligible unsave targets, then unsave up to 25 items for a specific user:**
```bash
.venvs/bin/python reddit_archive.py --unsave --dry-run --user my_username
.venvs/bin/python reddit_archive.py --unsave --user my_username --limit 25
```

**7. Offline maintenance (re-parse raw HTML, clean duplicate media, and browse locally):**
```bash
.venvs/bin/python reddit_archive.py --rebuild --dedupe-media --serve --port 8765
```

**8. Delete specific threads from the local archive:**
```bash
.venvs/bin/python reddit_archive.py --delete 1n33ac6 t3_abc123
```

---

## Operational Notes & Safety

- **Safe interruption:** Pressing `Ctrl+C` stops cleanly after saving completed threads (and any items already scraped from `/saved/`); re-run with `--scrape-saved` or `--browse` to resume.
- **Concurrency:** `.archive.lock` prevents two processes from modifying the same archive simultaneously.
- **Unsave guardrails:** `--unsave` only removes items from Reddit `/saved/` after verifying a complete local archive with downloaded media and non-removed content (or recovered via `--undelete`). Always check with `--unsave --dry-run` first.
- **Browser login & challenges:** If Reddit prompts for login or a human verification check during `--scrape-saved`, `--check-saved`, `--browse`, or `--unsave`, complete it directly in the visible Firefox window; the script waits and continues once resolved.
- **File permissions & timestamps:** Sets `umask(0o077)` (owner-only permissions) and records dates in UTC.
