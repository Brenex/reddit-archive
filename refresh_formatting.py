#!/usr/bin/env python3
"""One-time script to refresh previously saved Reddit threads with Rich HTML-to-Markdown formatting.

Usage:
  python3 refresh_formatting.py --dry-run
  python3 refresh_formatting.py --limit 50
  python3 refresh_formatting.py
  python3 refresh_formatting.py --pid 1n33ac6

Threads captured before Reddit Archive gained Rich HTML-to-Markdown extraction
only saved plain text for comments not present in the initial raw HTML (such as
expanded/lazy-loaded comments and "continue this thread" branches). This script
re-opens those previously archived threads one at a time in the persistent
Firefox window, extracts Rich Markdown, merges safely so no previously captured
text or comments are lost if something was later deleted on Reddit, and tracks
progress in <out>/.refresh-formatting-state.json so interrupted runs resume
without re-opening already refreshed threads.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reddit_archive as ra  # noqa: E402

# Timestamp when reddit_archive.py gained Rich HTML-to-Markdown extraction.
DEFAULT_CUTOFF_ISO = "2026-12-03T16:47:00-08:00"
STATE_FILENAME = ".refresh-formatting-state.json"


def parse_cutoff(value):
    """Parse an ISO-8601 timestamp string (or 'none' to disable) into a UNIX epoch."""
    raw = (value or "").strip()
    if not raw or raw.lower() == "none":
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def load_state(path):
    """Load persistent one-time refresh progress state."""
    data = ra.read_json(path, {})
    if not isinstance(data, dict):
        return {"done": {}}
    done = data.get("done")
    if not isinstance(done, dict):
        done = {}
    return {"done": done}


def save_state(path, state):
    """Persist one-time refresh progress state atomically."""
    ra.write_json(path, state)


def needs_refresh(row, state, *, cutoff, include_all=False, target_pids=None):
    """Return True if a thread should be refreshed in this one-time pass."""
    pid = row["pid"]
    snap = row.get("snap")
    if target_pids is not None:
        return pid in target_pids and ra.is_complete(snap)
    if not ra.is_complete(snap):
        return False
    if include_all:
        return True
    if pid in (state.get("done") or {}):
        return False
    captured = snap.get("captured")
    if cutoff is not None and isinstance(captured, (int, float)) and captured >= cutoff:
        return False
    return True


def build_refresh_queue(catalog, root, state, *, cutoff, include_all=False, target_pids=None):
    """Return ordered rows of previously saved threads that need formatting refresh."""
    rows = ra.iter_threads(catalog, root)
    queue = [
        row
        for row in rows
        if needs_refresh(
            row,
            state,
            cutoff=cutoff,
            include_all=include_all,
            target_pids=target_pids,
        )
    ]
    return queue, rows


def _valid_text(value):
    text = (value or "").strip()
    return bool(text) and text.lower() not in ra.REMOVED


def merge_with_previous_capture(capture, old_snap):
    """Merge freshly extracted Rich Markdown capture with an existing snapshot without data loss."""
    if not old_snap:
        return capture
    merged = dict(capture)

    if not (merged.get("title") or "").strip() and old_snap.get("title"):
        merged["title"] = old_snap["title"]
    if (
        (not merged.get("author") or merged["author"] in {"[deleted]", "[unavailable]"})
        and old_snap.get("author")
        and old_snap["author"] not in {"[deleted]", "[unavailable]"}
    ):
        merged["author"] = old_snap["author"]
    if (not merged.get("sub") or merged["sub"] == "Unknown") and old_snap.get("sub"):
        merged["sub"] = old_snap["sub"]
    if merged.get("created") is None and old_snap.get("created") is not None:
        merged["created"] = old_snap["created"]
    if not (merged.get("url") or "").strip() and old_snap.get("url"):
        merged["url"] = old_snap["url"]

    if (merged.get("removed") or not _valid_text(merged.get("body"))) and _valid_text(old_snap.get("body")) and not old_snap.get("removed"):
        merged["body"] = old_snap["body"]
        merged["removed"] = False

    if not merged.get("images") and old_snap.get("images"):
        merged["images"] = old_snap["images"]

    old_by_id = {c["id"]: c for c in (old_snap.get("comments") or []) if c.get("id")}
    merged_comments = []
    seen = set()
    for new_c in merged.get("comments") or []:
        cid = new_c.get("id")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        item = dict(new_c)
        old_c = old_by_id.get(cid)
        if old_c:
            if not ra.comment_available(item) and ra.comment_available(old_c):
                item["body"] = old_c["body"]
                if (
                    (not item.get("author") or item["author"] in {"[deleted]", "[unavailable]"})
                    and old_c.get("author")
                    and old_c["author"] not in {"[deleted]", "[unavailable]"}
                ):
                    item["author"] = old_c["author"]
            if item.get("created") is None and old_c.get("created") is not None:
                item["created"] = old_c["created"]
            if item.get("score") is None and old_c.get("score") is not None:
                item["score"] = old_c["score"]
        merged_comments.append(item)

    for old_c in old_snap.get("comments") or []:
        cid = old_c.get("id")
        if cid and cid not in seen:
            merged_comments.append(dict(old_c))
            seen.add(cid)

    merged["comments"] = merged_comments
    return merged


def refresh_threads(
    root,
    catalog,
    errors,
    settings,
    *,
    session_factory,
    clock,
    cutoff,
    include_all=False,
    target_pids=None,
    dry_run=False,
    session=None,
):
    """Re-open queued threads in Firefox and update snapshots with Rich Markdown."""
    state_path = root / STATE_FILENAME
    state = load_state(state_path)
    queue, all_rows = build_refresh_queue(
        catalog,
        root,
        state,
        cutoff=cutoff,
        include_all=include_all,
        target_pids=target_pids,
    )
    complete_total = sum(1 for r in all_rows if ra.is_complete(r.get("snap")))

    if dry_run:
        already = complete_total - len(queue) if target_pids is None else 0
        print(
            f"Saved browser threads: {complete_total}. "
            f"Already formatted/done: {already}. "
            f"Remaining to refresh: {len(queue)}.",
            flush=True,
        )
        for idx, row in enumerate(queue[:20], start=1):
            print(f"  {idx}. [{row['pid']}] r/{row['sub']} - {row['title']}", flush=True)
        if len(queue) > 20:
            print(f"  ... and {len(queue) - 20} more.", flush=True)
        return 0

    if not queue:
        print("Nothing left to refresh. All previously saved threads already have formatting.", flush=True)
        return 0

    owns_session = session is None
    if owns_session:
        session = session_factory()
    image_fetcher = getattr(session, "fetch_image", None)
    processed = 0
    try:
        shown = len(queue) if settings.limit is None else min(len(queue), settings.limit)
        print(
            f"{len(queue)} previously saved {'thread' if len(queue) == 1 else 'threads'} queued for formatting refresh "
            f"(opening up to {shown} this run). Waiting {settings.delay:g}s between threads and "
            f"{settings.expand_delay:g}s between expansion clicks (max {settings.max_expansions} clicks/thread).",
            flush=True,
        )
        for index, row in enumerate(queue):
            if settings.limit is not None and index >= settings.limit:
                print(
                    f"Stopped after {settings.limit} threads. Run the same command to continue.",
                    flush=True,
                )
                break
            if index:
                print(f"Waiting {settings.delay:g} seconds before the next thread.", flush=True)
                clock(settings.delay)
            pid = row["pid"]
            print(f"[{index + 1}/{shown}] {row['permalink']}", flush=True)
            outcome = ra.capture_with_pauses(session, row["permalink"], settings, clock)
            if outcome[0] == "ok":
                _status, capture, loaded = outcome
                comment_status, capture = ra.fetch_missing_saved_comments(session, row, capture, settings, clock)
                merged = merge_with_previous_capture(capture, row.get("snap"))
                snap = ra.save_capture(
                    root,
                    catalog,
                    row,
                    merged,
                    loaded,
                    errors,
                    fetcher=image_fetcher,
                    clock=clock,
                    delay=settings.expand_delay,
                )
                ra.render_thread(root, snap, set(row["item"].get("comments") or []))
                if comment_status != "ok":
                    return 2
                state["done"][pid] = {"status": "ok", "at": time.time()}
                save_state(state_path, state)
                processed += 1
                if processed % ra.INDEX_RENDER_INTERVAL == 0:
                    ra.render(root, catalog, errors, rewrite_threads=False)
            elif outcome[0] == "missing":
                print(
                    f"  Thread {pid} is no longer available on Reddit; keeping existing archived copy.",
                    flush=True,
                )
                state["done"][pid] = {"status": "missing", "at": time.time()}
                save_state(state_path, state)
                processed += 1
            else:
                return 2
    finally:
        if owns_session:
            close = getattr(session, "close", None)
            if close:
                close()
        if processed:
            ra.render(root, catalog, errors, rewrite_threads=False)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--out", type=Path, default=Path.home() / "Desktop" / "Reddit Archive")
    parser.add_argument("--profile", type=Path, help="Firefox profile directory (default: <out>/firefox-profile)")
    parser.add_argument(
        "--delay",
        type=float,
        default=ra.DEFAULT_THREAD_DELAY,
        help=f"seconds between threads (minimum {ra.MIN_THREAD_DELAY}, default {ra.DEFAULT_THREAD_DELAY})",
    )
    parser.add_argument(
        "--expand-delay",
        type=float,
        default=ra.DEFAULT_EXPAND_DELAY,
        help=f"seconds between expansion clicks (minimum {ra.MIN_EXPAND_DELAY}, default {ra.DEFAULT_EXPAND_DELAY})",
    )
    parser.add_argument(
        "--max-expansions",
        type=int,
        default=ra.DEFAULT_MAX_EXPANSIONS,
        help=f"expansion clicks allowed in one thread (default {ra.DEFAULT_MAX_EXPANSIONS}, maximum {ra.MAX_EXPANSIONS_CAP})",
    )
    parser.add_argument("--limit", type=int, help="refresh at most this many threads this run, then stop")
    parser.add_argument("--pid", nargs="+", metavar="PID", help="refresh only these thread IDs")
    parser.add_argument(
        "--since",
        default=DEFAULT_CUTOFF_ISO,
        help=f"skip threads captured at or after this ISO timestamp (default: {DEFAULT_CUTOFF_ISO}; use 'none' to disable)",
    )
    parser.add_argument("--all", action="store_true", help="refresh all saved threads regardless of state file or --since cutoff")
    parser.add_argument("--reset", action="store_true", help=f"clear {STATE_FILENAME} before starting")
    parser.add_argument("--dry-run", "--status", action="store_true", dest="dry_run", help="show what remains to be refreshed without opening Firefox")
    return parser


def validate_args(args):
    if args.delay < ra.MIN_THREAD_DELAY:
        raise ValueError(
            f"--delay must be at least {ra.MIN_THREAD_DELAY:g} seconds so threads are not opened in a burst."
        )
    if args.expand_delay < ra.MIN_EXPAND_DELAY:
        raise ValueError(
            f"--expand-delay must be at least {ra.MIN_EXPAND_DELAY:g} second so expansion clicks are not a burst."
        )
    if args.max_expansions < 1 or args.max_expansions > ra.MAX_EXPANSIONS_CAP:
        raise ValueError(f"--max-expansions must be from 1 to {ra.MAX_EXPANSIONS_CAP}.")
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be at least 1.")
    target_pids = None
    if args.pid:
        target_pids = set()
        for raw_pid in args.pid:
            pid = raw_pid.strip().lower().removeprefix("t3_")
            if not ra.ID.fullmatch(pid):
                raise ValueError(f"Invalid thread ID: {raw_pid}")
            target_pids.add(pid)
    cutoff = parse_cutoff(args.since)
    return target_pids, cutoff


def main(argv=None):
    args = build_parser().parse_args(argv)
    target_pids, cutoff = validate_args(args)
    os.umask(0o077)
    root = args.out.expanduser().resolve()
    profile = (args.profile or (root / "firefox-profile")).expanduser().resolve()
    settings = ra.Settings(
        delay=args.delay,
        expand_delay=args.expand_delay,
        max_expansions=args.max_expansions,
        limit=args.limit,
        refresh=True,
        profile=profile,
    )
    with ra.archive_lock(root):
        if args.reset:
            (root / STATE_FILENAME).unlink(missing_ok=True)
        catalog = ra.inventory(root, None, allow_missing=False)
        errors = ra.read_json(root / "errors.json", {})
        code = refresh_threads(
            root,
            catalog,
            errors,
            settings,
            session_factory=lambda: ra.open_firefox(profile),
            clock=ra.sleep_seconds,
            cutoff=cutoff,
            include_all=args.all,
            target_pids=target_pids,
            dry_run=args.dry_run,
        )
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted. Progress is saved. Run the same command to resume.")
    except ra.BrowserClosed as exc:
        sys.exit(str(exc))
    except ra.BrowserUnavailable as exc:
        sys.exit(str(exc))
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
