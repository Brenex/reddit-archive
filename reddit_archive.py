#!/usr/bin/env python3
"""Offline archive of one person's saved Reddit posts and comments.

By default, the archive discovers saved posts and comments by scraping your
Reddit /user/<username>/saved/ page (default: brenex) in a visible Firefox
window, then archives each thread locally with media and comments. A Reddit
data export (CSV files from Request Your Data) stays supported as an alternative
method—especially for large saved lists exceeding Reddit's ~1,000-item web feed
limit, or to include your own posts.csv and comments.csv offline.

  python3 reddit_archive.py --scrape-saved
  python3 reddit_archive.py --scrape-saved --browse
  python3 reddit_archive.py --scrape-saved --browse --unsave
  python3 reddit_archive.py --browse
  python3 reddit_archive.py --check-saved --browse
  python3 reddit_archive.py --unsave
  python3 reddit_archive.py --unsave --dry-run
  python3 reddit_archive.py --serve
  python3 reddit_archive.py --delete <post_id>
  python3 reddit_archive.py --fetch-media
  python3 reddit_archive.py --undelete
  python3 reddit_archive.py --rebuild
  python3 reddit_archive.py /path/to/reddit-export.zip

--scrape-saved opens your Reddit /user/<username>/saved/ page (default: brenex)
in a persistent Firefox window, waits if you need to log in or pass a check,
scrolls/pages through your saved list, and records saved posts and comments in
inventory.json. Combine with --browse to archive everything in one Firefox
session. Running --browse on a brand-new archive without an export ZIP also
runs this /saved/ scrape automatically first.

--check-saved runs an incremental check on /user/<username>/saved/, stopping once
it reaches already-known items unless --full-saved-scan is also passed.

An optional export path (a Reddit export ZIP, or a folder holding
saved_posts.csv and saved_comments.csv) can be passed instead as an alternative
checklist source or for large saved lists (>1,000 items). posts.csv and
comments.csv in the same place supply your own writing when included. IP
columns are ignored.

--browse opens each saved thread in a visible Firefox window, one at a time,
with a persistent profile so you log in once. You watch that window and click
when Reddit asks. Default pause is 30 seconds between threads and 2 seconds
between expansion clicks. The tool refuses a faster pace than 10 and 1 seconds.
It does not use the Reddit API, app credentials, proxies, or browser stealth.
When a post links directly to an image or contains a Reddit gallery/carousel,
the images are saved locally under media/ and embedded in the thread page.
--browse also backfills missing images for previously saved posts (including
carousels extracted from saved pages/); --fetch-media runs only that image
backfill without opening Firefox.

--rebuild re-parses already saved raw HTML pages under pages/ without opening
a browser or touching the network.

--undelete fills in missing post title, author, body, link, and image/gallery
data for deleted or removed posts using the public Arctic Shift and PullPush
archives, automatically downloads recovered images, and marks recovered posts.

--unsave removes backed-up posts and saved comments from your Reddit saved list
after verifying a complete browser archive with downloaded media and non-removed
content (or recovered via --undelete). Combine with --browse to unsave each
thread right after archiving it, or run standalone to unsave previously backed-up
items from /user/<username>/saved/. Use --unsave --dry-run to preview targets.

Default output is the directory containing reddit_archive.py (override with --out). Dates written into the archive are UTC.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape as esc, unescape as html_unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

SAVED_KINDS = {"saved_posts.csv": "post", "saved_comments.csv": "comment"}
OWN_KINDS = {"posts.csv": "own_post", "comments.csv": "own_comment"}
KNOWN = {**SAVED_KINDS, **OWN_KINDS}
REDDIT_HOSTS = {
    "www.reddit.com",
    "old.reddit.com",
    "new.reddit.com",
    "reddit.com",
    "np.reddit.com",
    "m.reddit.com",
    "redd.it",
}
IMAGE_HOSTS = {
    "i.redd.it",
    "preview.redd.it",
    "external-preview.redd.it",
    "i.imgur.com",
}
IGNORED_IMAGE_HOSTS = {
    "styles.redditmedia.com",
    "www.redditstatic.com",
    "redditstatic.com",
    "emoji.redditmedia.com",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp"}
IMAGE_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
}
MAX_IMAGE_BYTES = 50 * 1024 * 1024
IMAGE_TIMEOUT_SECONDS = 30
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v"}
VIDEO_MIME_TO_EXT = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-m4v": ".m4v",
}
MAX_VIDEO_BYTES = 500 * 1024 * 1024
VIDEO_TIMEOUT_SECONDS = 60
ARCTIC_SHIFT_POSTS_URL = "https://arctic-shift.photon-reddit.com/api/posts/ids"
PULLPUSH_POSTS_URL = "https://api.pullpush.io/reddit/search/submission/"
ARCTIC_SHIFT_BATCH_SIZE = 30
PULLPUSH_BATCH_SIZE = 10
UNDELETE_TIMEOUT_SECONDS = 30
DELETED_POST_TITLES = {
    "[deleted]",
    "[removed]",
    "[deleted by user]",
    "[ removed by moderator ]",
    "[removed by moderator]",
    "[removed by reddit]",
}
DELETED_AUTHORS = {"[deleted]", "[removed]", "[unavailable]"}
PLACEHOLDER_PERMALINK_SLUGS = {
    "deleted_by_user",
    "deleted by user",
    "removed_by_moderator",
    "removed by moderator",
    "removed_by_reddit",
    "removed by reddit",
}

ID = re.compile(r"[0-9a-z]+\Z", re.I)
THREAD = re.compile(
    r"(?:/(?:r|user|u)/([a-z0-9_-]+))?/comments/([a-z0-9]+)(?:/([^/]*))?(?:/([a-z0-9]+))?/?$",
    re.I,
)
SHORT = re.compile(r"/([0-9a-z]+)/?$", re.I)
MORE_CONTROL = re.compile(
    r"^(?:(?:load|view|see|show)\s+)?more\s+(?:comments|replies)\b"
    r"|^\d[\d,]*\s+more\s+replies\b",
    re.I,
)
CONTINUE_CONTROL = re.compile(r"^continue this thread\b", re.I)
REMOVED = {"[removed]", "[deleted]", "[removed by reddit]"}
RATE_PHRASES = (
    "too many requests",
    "you are doing that too much",
    "doing that too much",
    "rate limit",
    "whoa there, pardner",
)
HUMAN_PHRASES = (
    "prove you're human",
    "prove you are human",
    "prove your humanity",
    "verify you are human",
    "are you a human",
    "confirm you are human",
)
NOT_FOUND_PHRASES = (
    "page not found",
    "this page isn't available",
    "this page is not available",
    "post not found",
    "this content is no longer available",
    "this post is no longer available",
    "the page you requested does not exist",
)
MIN_THREAD_DELAY = 10
DEFAULT_THREAD_DELAY = 30
MIN_EXPAND_DELAY = 1
DEFAULT_EXPAND_DELAY = 2
DEFAULT_MAX_EXPANSIONS = 40
MAX_EXPANSIONS_CAP = 200
POLL_SECONDS = 5
INDEX_RENDER_INTERVAL = 10
DEFAULT_OUT_DIR = Path(__file__).resolve().parent
DEFAULT_SAVED_USER = "brenex"
SAVED_KNOWN_STREAK = 10
MAX_SAVED_PAGES = 250
MAX_SAVED_STALLS = 4
MAX_SAVED_PENDING_STALLS = 6
MAX_UNSAVE_PAGES = 250
SAVED_WAIT_SELECTOR = "shreddit-post, shreddit-feed, shreddit-profile-comment, div.thing, #noresults, form"
EMPTY_SAVED_PHRASES = (
    "haven't saved anything",
    "hasn't saved anything",
    "haven't saved any",
    "hasn't saved any",
    "nothing saved",
    "no saved posts",
    "there doesn't seem to be anything here",
)

CSS = """body{font:16px/1.5 system-ui,sans-serif;max-width:58rem;margin:2rem auto;padding:0 1rem;color:#223}
a{color:#165c86} h1{line-height:1.2} h2{margin-top:1.7rem} small,.meta,.note{color:#526170}
nav.subs{display:flex;flex-wrap:wrap;gap:.35rem .7rem;margin:1rem 0;padding:.6rem .8rem;background:#f4f7f9;border-radius:4px;font-size:.92rem}
.thread-topbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.6rem;margin-bottom:1rem;padding-bottom:.65rem;border-bottom:1px solid #d4dce5}
.thread-actions{display:flex;flex-wrap:wrap;gap:.5rem}
.action-btn{padding:.35rem .75rem;border:1px solid #8a99a8;border-radius:6px;background:#f8fafc;color:#1f2933;font:inherit;font-size:.88rem;cursor:pointer}
.action-btn:hover{background:#eef3f7;border-color:#165c86}
.action-btn:disabled{opacity:.6;cursor:wait}
.action-danger{border-color:#c2514e;color:#9b1c1c;background:#fff5f5}
.action-danger:hover{background:#fee2e2;border-color:#9b1c1c}
.action-status{margin:.6rem 0 1rem;padding:.65rem .85rem;border-radius:6px;background:#f4f7f9;border:1px solid #b8cad3;font-size:.9rem}
.action-status[hidden]{display:none}
.action-status code{display:inline-block;margin:.35rem .4rem .2rem 0;padding:.2rem .45rem;background:#fff;border:1px solid #cbd5e1;border-radius:4px;font-size:.85rem;user-select:all}
.gallery{display:flex;flex-direction:column;gap:1.1rem;margin:1rem 0}
figure.media{margin:1rem 0} .gallery figure.media{margin:0}
figure.media img,figure.media video{max-width:100%;height:auto;display:block;border-radius:4px}
figure.media video{max-height:80vh;background:#000}
figure.media figcaption{font-size:.88rem;color:#526170;margin-top:.35rem}
article{border-left:2px solid #b8cad3;padding:.3rem .7rem;margin-top:.6rem}
article:target,.saved{background:#fff5ce} .body{overflow-wrap:anywhere}
.body>p:first-child,.body>ul:first-child,.body>ol:first-child,.body>blockquote:first-child,.body>pre:first-child,.body>table:first-child,.body>h3:first-child,.body>h4:first-child{margin-top:0}
.body>p:last-child,.body>ul:last-child,.body>ol:last-child,.body>blockquote:last-child,.body>pre:last-child,.body>table:last-child{margin-bottom:0}
.body p{margin:.55rem 0} .body ul,.body ol{margin:.5rem 0;padding-left:1.5rem}
.body blockquote{border-left:3px solid #cbd5e1;margin:.55rem 0;padding:.15rem .8rem;color:#475569}
.body pre{background:#f4f7f9;padding:.75rem;border-radius:6px;overflow-x:auto;white-space:pre}
.body code{background:#f1f5f9;padding:.1rem .3rem;border-radius:4px;font-size:.9em}
.body pre code{background:none;padding:0;font-size:.88em}
.body table{border-collapse:collapse;margin:.6rem 0;font-size:.92rem}
.body th,.body td{border:1px solid #cbd5e1;padding:.35rem .6rem;text-align:left}
.body th{background:#f4f7f9} .body hr{border:0;border-top:1px solid #d4dce5;margin:.9rem 0}
.body h3,.body h4,.body h5,.body h6{margin:.85rem 0 .35rem;line-height:1.3}
.body .spoiler{background:#cbd5e1;color:transparent;border-radius:3px;padding:0 .25rem;transition:color .15s,background .15s}
.body .spoiler:hover,.body .spoiler:focus{background:#eef2f6;color:inherit}
li{margin:.4rem 0} .warn{color:#873b18}
.badge-recovered{display:inline-flex;align-items:center;padding:.1rem .5rem;border-radius:999px;background:#eef6ee;color:#1f5c2e;border:1px solid #b7dfb9;font-size:.78rem;font-weight:600;vertical-align:middle}
@media print{body{max-width:none}article{break-inside:avoid}nav.subs,.thread-topbar,.action-status{display:none!important}}"""

THREAD_JS = r"""(() => {
  const dataEl = document.getElementById("thread-data");
  const statusEl = document.getElementById("action-status");
  const mdBtn = document.getElementById("download-md-btn");
  const delBtn = document.getElementById("delete-post-btn");
  if (!dataEl) return;
  let data;
  try {
    data = JSON.parse(dataEl.textContent || "{}");
  } catch (e) {
    return;
  }

  function showStatus(msg, cmd) {
    if (!statusEl) return;
    statusEl.textContent = "";
    const p = document.createElement("div");
    p.textContent = msg;
    statusEl.appendChild(p);
    if (cmd) {
      const code = document.createElement("code");
      code.textContent = cmd;
      statusEl.appendChild(code);
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "action-btn";
      copyBtn.textContent = "Copy command";
      copyBtn.addEventListener("click", () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(cmd).then(() => {
            copyBtn.textContent = "Copied!";
          }).catch(() => {});
        }
      });
      statusEl.appendChild(copyBtn);
    }
    statusEl.hidden = false;
  }

  function safeSlug(text, fallback) {
    const s = (text || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 60);
    return s || fallback || "post";
  }

  function normalizeBody(raw) {
    if (!raw) return "";
    return String(raw).replace(/\r\n?/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  }

  function toMarkdown(d) {
    const lines = [];
    lines.push("# " + (d.title || ("Thread " + d.pid)));
    lines.push("");
    lines.push("- **Subreddit:** r/" + (d.sub || "Unknown"));
    if (d.author) lines.push("- **Author:** u/" + d.author);
    if (d.created_utc) lines.push("- **Posted:** " + d.created_utc + " UTC");
    if (d.captured_utc) lines.push("- **Captured:** " + d.captured_utc + " UTC");
    if (d.permalink) lines.push("- **Reddit:** " + d.permalink);
    if (d.outbound) lines.push("- **External link:** " + d.outbound);
    if (d.recovered && Array.isArray(d.recovered.sources) && d.recovered.sources.length) {
      const fields = Array.isArray(d.recovered.fields) && d.recovered.fields.length ? " (" + d.recovered.fields.join(", ") + ")" : "";
      lines.push("- **Recovered:** via " + d.recovered.sources.join(" + ") + fields);
    }

    const media = d.media || [];
    if (media.length) {
      lines.push("");
      lines.push("## Media");
      lines.push("");
      media.forEach((m, idx) => {
        const alt = (m.caption || d.title || ("Image " + (idx + 1))).replace(/[\r\n\[\]]+/g, " ").trim();
        let line = "- ![" + alt + "](" + m.path + ")";
        if (m.url) line += " ([Original](" + m.url + "))";
        lines.push(line);
      });
    }

    const postBody = normalizeBody(d.body);
    if (postBody) {
      lines.push("");
      lines.push("## Post");
      lines.push("");
      lines.push(postBody);
    }

    const comments = d.comments || [];
    lines.push("");
    lines.push("## Discussion (" + comments.length + (comments.length === 1 ? " comment)" : " comments)"));
    if (comments.length) {
      lines.push("");
      for (let i = 0; i < comments.length; i++) {
        const c = comments[i];
        const depth = Math.min(Math.max(Number(c.depth || 0), 0), 12);
        const qPrefix = "> ".repeat(depth + 1);
        const qBare = depth > 0 ? "> ".repeat(depth) + ">" : ">";
        if (i > 0) {
          lines.push(depth === 0 ? "" : "> ".repeat(depth - 1) + ">");
        }
        const meta = ["**" + (c.author || "[deleted]") + "**"];
        if (c.created_utc) meta.push(c.created_utc + " UTC");
        if (c.score !== null && c.score !== undefined) meta.push(c.score + " points");
        if (c.saved) meta.push("*Saved comment*");
        if (c.from_export) meta.push("*from export*");
        const calloutType = c.saved ? "[!note]" : "[!quote]";
        lines.push(qPrefix + calloutType + " " + meta.join(" · "));
        const body = normalizeBody(c.body);
        if (body) {
          for (const bLine of body.split("\n")) {
            lines.push(bLine ? qPrefix + bLine : qBare);
          }
        }
      }
    }
    lines.push("");
    return lines.join("\n");
  }

  if (mdBtn) {
    mdBtn.addEventListener("click", () => {
      const md = toMarkdown(data);
      const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      const filename = safeSlug(data.sub, "reddit") + "_" + (data.pid || "thread") + "_" + safeSlug(data.title, "post") + ".md";
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showStatus("Downloaded " + filename);
    });
  }

  if (delBtn) {
    delBtn.addEventListener("click", async () => {
      const label = data.title || ("Thread " + data.pid);
      if (!window.confirm('Delete saved post "' + label + '" (' + data.pid + ') from your local archive?\n\nThis removes the archived HTML, raw page, JSON snapshot, and downloaded media.')) {
        return;
      }
      if (location.protocol === "http:" || location.protocol === "https:") {
        delBtn.disabled = true;
        delBtn.textContent = "Deleting…";
        try {
          const resp = await fetch("/api/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ pid: data.pid })
          });
          const result = await resp.json().catch(() => ({}));
          if (!resp.ok || !result.ok) {
            throw new Error(result.error || ("HTTP " + resp.status));
          }
          location.href = result.redirect || "../../index.html";
          return;
        } catch (err) {
          delBtn.disabled = false;
          delBtn.textContent = "Delete saved post";
          showStatus("Could not delete via local server (" + (err && err.message ? err.message : "error") + "). Run this in Terminal:", "python3 reddit_archive.py --delete " + data.pid);
          return;
        }
      }
      showStatus(
        "Opened from file:// — browsers cannot delete local files directly. Run this in Terminal (or start the local viewer with `python3 reddit_archive.py --serve` for one-click delete):",
        "python3 reddit_archive.py --delete " + data.pid
      );
    });
  }
})();"""

DASHBOARD_CSS = """:root{color-scheme:light dark;--font-serif:'Iowan Old Style','Palatino Linotype','Book Antiqua',Georgia,serif;--font-sans:system-ui,-apple-system,'SF Pro Text','Segoe UI',sans-serif;--text-heading:1.125rem;--text-body:0.9375rem;--text-sm:0.8125rem;--bg:light-dark(#f4f5f2,#111312);--surface:light-dark(#ffffff,#181b19);--surface-2:light-dark(#eaede9,#212623);--border:light-dark(#d5dad4,#2b312d);--border-strong:light-dark(#8b948c,#5a655e);--text:light-dark(#141715,#eff1ee);--text-muted:light-dark(#525b55,#9aa49e);--accent:light-dark(#c2361c,#f26c50);--accent-soft:light-dark(#faeae6,#2d1915);--accent-text:light-dark(#9e2812,#ffb4a3);--ink-on-accent:light-dark(#ffffff,#111312);--warn:light-dark(#9a4a08,#fdba74);--recovered:light-dark(#1a663c,#6ee7a8);--radius:6px;--ease:cubic-bezier(0.22,1,0.36,1)}
:root:has(> head > meta[name="color-scheme"][content="dark"]){color-scheme:dark}
:root:has(> head > meta[name="color-scheme"][content="light"]){color-scheme:light}
*,*::before,*::after{box-sizing:border-box}
body{margin:0;font-family:var(--font-sans);font-size:var(--text-body);line-height:1.5;background:var(--bg);color:var(--text);text-align:start;-webkit-font-smoothing:antialiased}
a{color:var(--accent)}
.visually-hidden:where(:not(:focus-within,:active)){position:absolute!important;clip-path:inset(50%)!important;overflow:hidden!important;width:1px!important;height:1px!important;margin:-1px!important;padding:0!important;border:0!important;white-space:nowrap!important}
.skip-link:focus{position:fixed;inset-block-start:.75rem;inset-inline-start:.75rem;z-index:100;padding:.55rem .9rem;background:var(--surface);color:var(--text);border:2px solid var(--accent);border-radius:var(--radius);font-size:var(--text-sm);font-weight:600;text-decoration:none}
.shell{max-inline-size:84rem;margin-inline:auto;padding:1.75rem clamp(1rem,3vw,2.5rem) 4rem}
.masthead{margin-block-end:1.25rem}
.masthead-top{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:.75rem 1.5rem;padding-block-end:1rem}
.masthead h1{margin:0;font-family:var(--font-serif);font-size:clamp(2rem,1.4rem + 2.2vw,3rem);font-weight:700;line-height:1.05;letter-spacing:-0.03em;color:var(--text);text-wrap:balance}
.top-nav{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem 1.15rem;font-size:var(--text-sm)}
.nav-link{color:var(--text-muted);text-decoration:none;padding-block:.25rem;transition:color 160ms var(--ease)}
.nav-link:hover{color:var(--accent);text-decoration:underline;text-underline-offset:3px}
.theme-toggle{display:inline-flex;align-items:center;gap:.35rem;padding:.3rem .65rem;border:1px solid var(--border);border-radius:var(--radius);background:var(--surface);color:var(--text);font:inherit;font-size:var(--text-sm);cursor:pointer;transition:border-color 160ms var(--ease),background-color 160ms var(--ease)}
.theme-toggle:hover{border-color:var(--border-strong);background:var(--surface-2)}
.theme-icon{display:inline-flex;align-items:center;inline-size:1em;block-size:1em}
.theme-state-light{display:none}
.theme-state-dark{display:inline-flex;align-items:center;gap:.35rem}
@media (prefers-color-scheme:dark){:root:not(:has(> head > meta[name="color-scheme"][content="light"])) .theme-state-dark{display:none}:root:not(:has(> head > meta[name="color-scheme"][content="light"])) .theme-state-light{display:inline-flex;align-items:center;gap:.35rem}}
:root:has(> head > meta[name="color-scheme"][content="dark"]) .theme-state-dark{display:none}
:root:has(> head > meta[name="color-scheme"][content="dark"]) .theme-state-light{display:inline-flex;align-items:center;gap:.35rem}
.ledger{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:.5rem 1.75rem;padding-block:.7rem;border-block:1px solid var(--border);font-size:var(--text-sm);color:var(--text-muted);font-variant-numeric:tabular-nums}
.ledger-metrics{display:flex;flex-wrap:wrap;align-items:baseline;gap:.4rem 1.5rem;margin:0}
.ledger-item{display:inline-flex;align-items:baseline;gap:.35rem}
.ledger-item dt{order:2;color:var(--text-muted)}
.ledger-item dd{order:1;margin:0;font-weight:700;color:var(--text)}
.ledger-note{margin:0;color:var(--text-muted);max-inline-size:65ch}
.controls{position:sticky;top:0;z-index:20;margin-inline:calc(-1 * clamp(1rem,3vw,2.5rem));padding:.85rem clamp(1rem,3vw,2.5rem) 0;background:color-mix(in srgb,var(--bg) 92%,transparent);backdrop-filter:blur(12px);border-bottom:1px solid var(--border);margin-block-end:1.15rem}
.controls-primary{display:flex;flex-wrap:wrap;align-items:center;gap:.6rem;margin-block-end:.75rem}
.search-wrap{flex:1 1 18rem;min-inline-size:0;position:relative;display:flex;align-items:center}
.search-icon{position:absolute;inset-inline-start:.75rem;inline-size:1rem;block-size:1rem;color:var(--text-muted);pointer-events:none}
.search-input{inline-size:100%;min-block-size:2.45rem;padding:.45rem .8rem .45rem 2.3rem;border:1px solid var(--border-strong);border-radius:var(--radius);background:var(--surface);color:var(--text);font:inherit;font-size:var(--text-body);transition:border-color 160ms var(--ease)}
.search-input::placeholder{color:var(--text-muted)}
.search-input:focus{border-color:var(--accent)}
.control-select{min-inline-size:0;min-block-size:2.45rem;padding:.4rem .75rem;border:1px solid var(--border-strong);border-radius:var(--radius);background:var(--surface);color:var(--text);font:inherit;font-size:var(--text-sm);max-inline-size:100%;cursor:pointer;transition:border-color 160ms var(--ease)}
.control-select:hover,.control-select:focus{border-color:var(--accent)}
.view-group{display:inline-flex;border:1px solid var(--border-strong);border-radius:var(--radius);overflow:clip;background:var(--surface)}
.view-btn{min-block-size:2.35rem;padding:.35rem .8rem;border:0;background:transparent;color:var(--text-muted);font:inherit;font-size:var(--text-sm);font-weight:500;cursor:pointer;transition:background-color 160ms var(--ease),color 160ms var(--ease)}
.view-btn+.view-btn{border-inline-start:1px solid var(--border)}
.view-btn:hover{color:var(--text);background:var(--surface-2)}
.view-btn[aria-pressed="true"]{background:var(--text);color:var(--bg);font-weight:600}
.controls-secondary{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.5rem 1.5rem}
.filter-tabs{display:flex;flex-wrap:wrap;align-items:center;gap:.2rem 1.15rem}
.filter-tab{display:inline-flex;align-items:baseline;gap:.3rem;padding:.45rem 0 .6rem;border:0;border-bottom:2px solid transparent;background:transparent;color:var(--text-muted);font:inherit;font-size:var(--text-sm);font-weight:500;cursor:pointer;white-space:nowrap;transition:color 160ms var(--ease),border-color 160ms var(--ease)}
.filter-tab:hover{color:var(--text)}
.filter-tab[aria-pressed="true"]{color:var(--text);font-weight:600;border-bottom-color:var(--accent)}
.tab-count{color:var(--text-muted);font-weight:400;font-variant-numeric:tabular-nums}
.sub-bar{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem 1rem;padding-block:.6rem;border-top:1px solid var(--border);font-size:var(--text-sm)}
.sub-link{display:inline-flex;align-items:baseline;gap:.28rem;padding:.2rem 0;border:0;background:transparent;color:var(--text-muted);font:inherit;font-size:var(--text-sm);cursor:pointer;white-space:nowrap;transition:color 160ms var(--ease)}
.sub-link:hover{color:var(--accent)}
.sub-link[aria-pressed="true"]{color:var(--accent);font-weight:600;text-decoration:underline;text-underline-offset:4px;text-decoration-thickness:1.5px}
.sub-count{opacity:.72;font-variant-numeric:tabular-nums}
.all-subs-toggle{margin-inline-start:auto;padding:.2rem 0;border:0;background:transparent;color:var(--text);font:inherit;font-size:var(--text-sm);font-weight:600;cursor:pointer;display:inline-flex;align-items:center;gap:.3rem;transition:color 160ms var(--ease)}
.all-subs-toggle:hover{color:var(--accent)}
.all-subs-panel{margin-block-end:1.25rem;padding:1.1rem 1.25rem;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius)}
.all-subs-panel[hidden]{display:none}
.all-subs-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(12.5rem,1fr));gap:.35rem 1rem}
.all-subs-grid .sub-link{justify-content:space-between;padding:.3rem .4rem;border-radius:4px}
.all-subs-grid .sub-link:hover{background:var(--surface-2)}
.results-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.5rem;margin-block-end:1rem;font-size:var(--text-sm);color:var(--text-muted)}
.results-bar p{margin:0;font-variant-numeric:tabular-nums}
.reset-btn{padding:.25rem .65rem;border-radius:var(--radius);border:1px solid var(--border-strong);background:var(--surface);color:var(--text);font:inherit;font-size:var(--text-sm);cursor:pointer;transition:border-color 160ms var(--ease),color 160ms var(--ease)}
.reset-btn:hover{border-color:var(--accent);color:var(--accent)}
.thread-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,20.5rem),1fr));gap:1.5rem 1.25rem;align-items:stretch}
.card{position:relative;display:flex;flex-direction:column;min-inline-size:0;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);overflow:clip;transition:border-color 180ms var(--ease),background-color 180ms var(--ease)}
.thread-grid .card:nth-child(n+10){content-visibility:auto;contain-intrinsic-size:auto none auto 22rem}
.card[hidden]{display:none}
.card:has(a.card-link:hover){border-color:var(--border-strong)}
.card:has(a.card-link:focus-visible){outline:2px solid var(--accent);outline-offset:2px}
.card a.card-link{color:inherit;text-decoration:none}
.card a.card-link:focus-visible{outline:none}
.card a.card-link::after{content:"";position:absolute;inset:0}
.card:has(a.card-link) :is(button,a:not(.card-link)){position:relative;z-index:1}
.card-media-wrap{flex-shrink:0;overflow:clip;background:var(--surface-2);border-bottom:1px solid var(--border)}
.card-media{display:block;inline-size:100%;aspect-ratio:16/10;block-size:auto;object-fit:cover;transition:transform 220ms var(--ease)}
.card:has(a.card-link:hover) .card-media{transform:scale(1.025)}
.card-body{display:flex;flex-direction:column;gap:.55rem;padding:1rem 1.1rem 1.05rem;flex:1 1 auto;min-inline-size:0}
.card-meta{display:flex;flex-wrap:wrap;align-items:baseline;gap:.2rem .45rem;font-size:var(--text-sm);color:var(--text-muted);font-variant-numeric:tabular-nums}
.sub-tag{padding:0;border:0;background:transparent;color:var(--accent-text);font:inherit;font-size:var(--text-sm);font-weight:600;cursor:pointer;transition:color 160ms var(--ease)}
.sub-tag:hover{color:var(--accent);text-decoration:underline;text-underline-offset:3px}
.meta-sep{opacity:.45;user-select:none}
.meta-recovered{color:var(--recovered);font-weight:500}
.meta-warn{color:var(--warn);font-weight:500}
.card-title{margin:0;font-family:var(--font-serif);font-size:var(--text-heading);line-height:1.3;font-weight:600;color:var(--text);overflow-wrap:anywhere;text-wrap:pretty;transition:color 160ms var(--ease)}
.card:has(a.card-link:hover) .card-title{color:var(--accent)}
.card-excerpt{margin:0;font-size:var(--text-body);line-height:1.55;color:var(--text-muted);display:-webkit-box;-webkit-line-clamp:5;-webkit-box-orient:vertical;line-clamp:5;overflow:clip;overflow-wrap:anywhere;max-inline-size:65ch}
.card-footer{margin-block-start:auto;padding-block-start:.65rem;border-top:1px solid var(--border);display:flex;flex-wrap:wrap;align-items:baseline;gap:.35rem .75rem;font-size:var(--text-sm);color:var(--text-muted);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.saved-link{color:var(--accent-text);font-size:var(--text-sm);font-weight:600;text-decoration:underline;text-underline-offset:3px}
.saved-link:hover{color:var(--accent)}
.thread-grid.view-list{grid-template-columns:1fr;gap:0;border-top:1px solid var(--border)}
.thread-grid.view-list .card{background:transparent;border:0;border-bottom:1px solid var(--border);border-radius:0;padding-inline:.35rem}
.thread-grid.view-list .card:nth-child(n+10){content-visibility:visible}
.thread-grid.view-list .card:nth-child(n+16){content-visibility:auto;contain-intrinsic-size:auto none auto 5.5rem}
.thread-grid.view-list .card:has(a.card-link:hover){background:var(--surface)}
.thread-grid.view-list .card:has(> .card-media-wrap){display:grid;grid-template-columns:5.25rem 1fr;align-items:center;gap:0 1rem}
.thread-grid.view-list .card-media-wrap{inline-size:5.25rem;border-bottom:0;border-radius:4px;margin-block:.75rem}
.thread-grid.view-list .card-media{aspect-ratio:4/3}
.thread-grid.view-list .card-body{padding:.85rem .25rem;gap:.3rem}
.thread-grid.view-list .card-excerpt{display:none}
.thread-grid.view-list .card-footer{border-top:0;padding-block-start:0}
.empty-state{text-align:center;padding:3.5rem 1.5rem;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);color:var(--text-muted)}
.empty-state p{margin:0 0 1rem;font-size:var(--text-heading);font-family:var(--font-serif);color:var(--text)}
.empty-state[hidden]{display:none}
.site-footer{margin-block-start:3rem;padding-block-start:1.25rem;border-top:1px solid var(--border);color:var(--text-muted);font-size:var(--text-sm);display:flex;flex-wrap:wrap;justify-content:space-between;gap:.75rem;font-variant-numeric:tabular-nums}
:where(a,button,input,select,summary):focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media (max-width:44rem){.controls{position:static;margin-inline:0;padding-inline:0;background:transparent;backdrop-filter:none}.search-wrap{flex:1 1 100%}.control-select{flex:1 1 8rem}.all-subs-toggle{margin-inline-start:0}}
@media (pointer:coarse){.filter-tab,.sub-link,.nav-link,.theme-toggle,.reset-btn,.view-btn,.all-subs-toggle{min-block-size:2.75rem}}
@media (prefers-reduced-motion:reduce){.card,.card-media,.card-title,.filter-tab,.sub-link,.nav-link,.theme-toggle,.view-btn,.search-input,.control-select,.reset-btn{transition:none}.card:has(a.card-link:hover) .card-media{transform:none}}
@media (forced-colors:active){.card,.controls,.all-subs-panel,.theme-toggle,.view-group{border:1px solid CanvasText}.filter-tab[aria-pressed="true"],.view-btn[aria-pressed="true"]{outline:2px solid Highlight}}
@media print{.controls,.top-nav,.all-subs-panel,.results-bar{display:none!important}.card{break-inside:avoid}}"""

DASHBOARD_JS = """(() => {
  const grid = document.getElementById("thread-grid");
  if (!grid) return;
  const cards = Array.from(grid.querySelectorAll(".card"));
  const searchInput = document.getElementById("search-input");
  const subSelect = document.getElementById("sub-select");
  const sortSelect = document.getElementById("sort-select");
  const statusEl = document.getElementById("results-status");
  const sortAnnounceEl = document.getElementById("sort-status");
  const resetBtn = document.getElementById("reset-filters");
  const emptyEl = document.getElementById("empty-state");
  const emptyResetBtn = document.getElementById("empty-reset");
  const typeBtns = Array.from(document.querySelectorAll("[data-type-filter]"));
  const viewBtns = Array.from(document.querySelectorAll("[data-view-mode]"));
  const subChips = Array.from(document.querySelectorAll("[data-sub-filter]"));
  const allSubsToggle = document.getElementById("all-subs-toggle");
  const allSubsPanel = document.getElementById("all-subs-panel");
  const themeBtn = document.getElementById("theme-toggle");
  const colorMeta = document.querySelector('meta[name="color-scheme"]');

  let activeType = "all";
  let activeSub = "all";

  function safeGet(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }
  function safeSet(key, val) {
    try { localStorage.setItem(key, val); } catch (e) {}
  }
  function safeRemove(key) {
    try { localStorage.removeItem(key); } catch (e) {}
  }

  function applyColorScheme(val) {
    if (!colorMeta) return;
    colorMeta.content = (val === "light" || val === "dark") ? val : "light dark";
  }

  if (themeBtn && colorMeta) {
    themeBtn.addEventListener("click", () => {
      const stored = safeGet("color-scheme");
      const sysDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
      const sysScheme = sysDark ? "dark" : "light";
      const rendered = (stored === "light" || stored === "dark") ? stored : sysScheme;
      const target = rendered === "dark" ? "light" : "dark";
      if (target !== sysScheme) {
        safeSet("color-scheme", target);
        applyColorScheme(target);
      } else {
        safeRemove("color-scheme");
        applyColorScheme("light dark");
      }
    });
    window.addEventListener("storage", (e) => {
      if (e.key === "color-scheme") applyColorScheme(e.newValue);
    });
  }

  if (allSubsToggle && allSubsPanel) {
    allSubsToggle.addEventListener("click", () => {
      const nextOpen = allSubsPanel.hidden;
      allSubsPanel.hidden = !nextOpen;
      allSubsToggle.setAttribute("aria-expanded", String(nextOpen));
    });
  }

  function setView(mode) {
    const isList = mode === "list";
    grid.classList.toggle("view-list", isList);
    viewBtns.forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.viewMode === (isList ? "list" : "grid")));
    });
    safeSet("reddit-archive-view", isList ? "list" : "grid");
  }

  const savedView = safeGet("reddit-archive-view");
  if (savedView === "list" || savedView === "grid") setView(savedView);
  viewBtns.forEach((btn) => {
    btn.addEventListener("click", () => setView(btn.dataset.viewMode || "grid"));
  });

  function syncSubUI() {
    if (subSelect) subSelect.value = activeSub;
    subChips.forEach((chip) => {
      if (chip.dataset.subFilter) {
        chip.setAttribute("aria-pressed", String(chip.dataset.subFilter === activeSub));
      }
    });
  }

  function reorderNodes(container, orderedNodes) {
    const move = Object.hasOwn(Element.prototype, "moveBefore")
      ? (node) => container.moveBefore(node, null)
      : (node) => container.append(node);
    for (const node of orderedNodes) move(node);
  }

  function sortCards(mode) {
    const sorted = cards.slice().sort((a, b) => {
      const da = parseFloat(a.dataset.date || "-1");
      const db = parseFloat(b.dataset.date || "-1");
      const aa = parseFloat(a.dataset.added || "-1");
      const ab = parseFloat(b.dataset.added || "-1");
      const ca = parseInt(a.dataset.comments || "0", 10);
      const cb = parseInt(b.dataset.comments || "0", 10);
      const sa = a.dataset.sub || "";
      const sb = b.dataset.sub || "";
      const ta = a.dataset.title || "";
      const tb = b.dataset.title || "";
      if (mode === "oldest") {
        if ((da < 0) !== (db < 0)) return da < 0 ? 1 : -1;
        return da - db || ta.localeCompare(tb);
      }
      if (mode === "added-newest") {
        if ((aa < 0) !== (ab < 0)) return aa < 0 ? 1 : -1;
        return ab - aa || db - da || ta.localeCompare(tb);
      }
      if (mode === "added-oldest") {
        if ((aa < 0) !== (ab < 0)) return aa < 0 ? 1 : -1;
        return aa - ab || da - db || ta.localeCompare(tb);
      }
      if (mode === "comments") {
        return cb - ca || db - da || ta.localeCompare(tb);
      }
      if (mode === "sub") {
        return sa.localeCompare(sb) || db - da || ta.localeCompare(tb);
      }
      if (mode === "title") {
        return ta.localeCompare(tb) || db - da;
      }
      if ((da < 0) !== (db < 0)) return da < 0 ? 1 : -1;
      return db - da || ta.localeCompare(tb);
    });
    const showAdded = mode === "added-newest" || mode === "added-oldest";
    sorted.forEach((card) => {
      const dateEl = card.querySelector(".card-date");
      if (dateEl) {
        const nextText = showAdded ? dateEl.dataset.addedText : dateEl.dataset.postedText;
        if (nextText) dateEl.textContent = nextText;
      }
    });
    reorderNodes(grid, sorted);
    if (sortAnnounceEl && sortSelect) {
      const opt = sortSelect.options[sortSelect.selectedIndex];
      const label = opt ? opt.textContent : mode;
      sortAnnounceEl.textContent = "Sorted by " + label + ", " + sorted.length + " threads";
    }
  }

  let statusTimer = null;
  function updateResults() {
    const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
    const terms = q ? q.split(/\\s+/).filter(Boolean) : [];
    let visible = 0;
    for (const card of cards) {
      let ok = true;
      if (activeSub !== "all" && card.dataset.sub !== activeSub) ok = false;
      if (ok && activeType === "media" && parseInt(card.dataset.media || "0", 10) === 0) ok = false;
      if (ok && activeType === "text" && card.dataset.hasBody !== "1") ok = false;
      if (ok && activeType === "saved" && parseInt(card.dataset.savedComments || "0", 10) === 0) ok = false;
      if (ok && activeType === "recovered" && card.dataset.recovered !== "1") ok = false;
      if (ok && terms.length) {
        const hay = card.dataset.search || "";
        for (const t of terms) {
          if (!hay.includes(t)) { ok = false; break; }
        }
      }
      card.hidden = !ok;
      if (ok) visible++;
    }
    const filtered = activeSub !== "all" || activeType !== "all" || terms.length > 0;
    if (resetBtn) resetBtn.hidden = !filtered;
    if (emptyEl) emptyEl.hidden = visible > 0;
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => {
      if (statusEl) {
        statusEl.textContent = "Showing " + visible + " of " + cards.length + (cards.length === 1 ? " thread" : " threads");
      }
    }, 80);
  }

  function resetAll() {
    if (searchInput) searchInput.value = "";
    activeSub = "all";
    activeType = "all";
    typeBtns.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.typeFilter === "all")));
    syncSubUI();
    updateResults();
  }

  if (searchInput) {
    searchInput.addEventListener("input", updateResults);
    document.addEventListener("keydown", (e) => {
      if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey) {
        const tag = document.activeElement && document.activeElement.tagName;
        if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
          e.preventDefault();
          searchInput.focus();
        }
      } else if (e.key === "Escape" && document.activeElement === searchInput) {
        if (searchInput.value) {
          searchInput.value = "";
          updateResults();
        } else {
          searchInput.blur();
        }
      }
    });
  }
  if (subSelect) {
    subSelect.addEventListener("change", () => {
      activeSub = subSelect.value || "all";
      syncSubUI();
      updateResults();
    });
  }
  if (sortSelect) {
    sortSelect.addEventListener("change", () => {
      sortCards(sortSelect.value || "newest");
      updateResults();
    });
  }
  typeBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      activeType = btn.dataset.typeFilter || "all";
      typeBtns.forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      updateResults();
    });
  });
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sub-filter]");
    if (!btn) return;
    const chosen = btn.dataset.subFilter || "all";
    activeSub = (activeSub === chosen && chosen !== "all" && btn.classList.contains("sub-tag")) ? "all" : chosen;
    syncSubUI();
    updateResults();
    if (allSubsPanel && allSubsPanel.contains(btn)) {
      allSubsPanel.hidden = true;
      if (allSubsToggle) allSubsToggle.setAttribute("aria-expanded", "false");
    }
  });
  if (resetBtn) resetBtn.addEventListener("click", resetAll);
  if (emptyResetBtn) emptyResetBtn.addEventListener("click", resetAll);
})();"""

WALL_COPY = {
    "login": (
        "Paused: Reddit is showing a login wall.\n"
        "Log in in the Firefox window. This script will wait and will not click past it.\n"
        "You can also press Ctrl+C and run the same command again. "
        "The Firefox profile keeps the login, and finished threads are skipped."
    ),
    "wrong_user": (
        "Paused: Firefox is logged in to a different Reddit account.\n"
        "Switch to the target account in the Firefox window, or stop and re-run with --user <username>."
    ),
    "captcha": (
        "Paused: Reddit is showing a captcha.\n"
        "Solve it in the Firefox window. This script will not try to solve it or click past it."
    ),
    "human_check": (
        "Paused: Reddit is asking you to prove you are human.\n"
        "Complete that check in the Firefox window. This script is waiting."
    ),
    "blocked": (
        "Paused: Firefox is open, but the thread is not on the page.\n"
        "If Reddit is asking you to log in, solve a captcha, or prove you are human, "
        "do that in the window. This script continues when the post is visible."
    ),
    "rate_limit": (
        "Stopped: Reddit is rate-limiting this browser.\n"
        "Nothing else will be opened in this run. Wait, then run the same command again.\n"
        "Finished threads are skipped. The delay between threads stays in effect."
    ),
}

# A normal Reddit page loads captcha scripts and a hidden widget even when no
# challenge is shown. Only a visible post, or a real interstitial, counts.
WALL_JS = r"""
() => {
  function textOf(el) {
    if (!el) return "";
    return (el.innerText || "").replace(/\s+/g, " ").trim();
  }
  function slotText(post, name) {
    const light = post.querySelector('[slot="' + name + '"]');
    if (light && textOf(light)) return textOf(light);
    if (post.shadowRoot) {
      const inner = post.shadowRoot.querySelector('[slot="' + name + '"], .md');
      if (inner && textOf(inner)) return textOf(inner);
    }
    return "";
  }
  let postTitle = "";
  let postBody = "";
  const shreddit = document.querySelector("shreddit-post");
  const oldPost = document.querySelector("div.thing.link");
  if (shreddit) {
    postTitle = (shreddit.getAttribute("post-title") || "").trim();
    if (!postTitle) postTitle = textOf(shreddit.querySelector("h1"));
    postBody = slotText(shreddit, "text-body");
  } else if (oldPost) {
    postTitle = textOf(oldPost.querySelector("a.title"));
    postBody = textOf(oldPost.querySelector(".usertext-body"));
  }
  if (!postTitle && !postBody) {
    const heading = document.querySelector("h1");
    const headingText = textOf(heading);
    const onThread = /\/comments\//.test(location.pathname || "");
    const wallHeading = /log in|sign up|sign in|prove you|prove your|whoa there|too many requests/i.test(headingText);
    if (onThread && headingText && !wallHeading) postTitle = headingText;
  }
  const hasThread = !!(postTitle || postBody);
  // Challenge forms only. Script tags that mention captcha are not a form.
  let challengeForm = false;
  if (!hasThread) {
    challengeForm = !!document.querySelector(
      "form iframe[src*='recaptcha'], form iframe[src*='hcaptcha'], form .g-recaptcha, form[id*='captcha' i], form[class*='captcha' i]"
    );
  }
  let excerpt = "";
  if (!hasThread && document.body) excerpt = (document.body.innerText || "").slice(0, 1500);
  let alerts = "";
  document.querySelectorAll('[role="alert"]').forEach((el) => {
    alerts += " " + (el.innerText || "").slice(0, 300);
  });
  return {
    url: location.href,
    title: document.title || "",
    hasThread,
    postTitle,
    challengeForm,
    excerpt,
    alerts
  };
}
"""

LIST_JS = r"""
() => {
  function visibleText(el) {
    return (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
  }
  function stableId(el, text) {
    if (el.id) return "id:" + el.id;
    const href = el.href || "";
    const path = [];
    let node = el;
    for (let i = 0; i < 8 && node && node !== document.documentElement; i++) {
      const parent = node.parentElement || (node.getRootNode && node.getRootNode().host) || null;
      if (!parent || !parent.children) break;
      path.push(node.tagName + Array.prototype.indexOf.call(parent.children, node));
      node = parent;
    }
    return path.reverse().join(">") + "|" + text.slice(0, 60) + "|" + href;
  }
  const found = [];
  const seen = new Set();
  function walk(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll("a, button").forEach((el) => {
      if (seen.has(el)) return;
      seen.add(el);
      const text = visibleText(el);
      if (!text || text.length > 80) return;
      found.push(el);
    });
    root.querySelectorAll("*").forEach((el) => {
      if (el.shadowRoot) walk(el.shadowRoot);
    });
  }
  walk(document);
  const controls = {};
  const listed = [];
  found.forEach((el) => {
    const text = visibleText(el);
    const id = stableId(el, text);
    controls[id] = el;
    listed.push({id, text, href: el.href || ""});
  });
  window.__archiveControls = controls;
  return listed;
}
"""

EXTRACT_JS = r"""
() => {
  function textOf(el) {
    if (!el) return "";
    return (el.innerText || el.textContent || "").trim();
  }
  function richTextOf(el) {
    if (!el) return "";
    const BLOCK_TAGS = new Set(["P", "DIV", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "PRE", "UL", "OL", "TABLE", "HR", "FIGURE"]);
    function wrapInline(marker, inner) {
      if (!inner || !inner.trim()) return inner || "";
      const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(inner);
      return m[1] + marker + m[2] + marker + m[3];
    }
    function inlineCode(text) {
      const clean = (text || "").replace(/\u00a0/g, " ").replace(/\r\n?/g, "\n").replace(/\n/g, " ");
      if (!clean) return "";
      let fence = "`";
      while (clean.includes(fence)) fence += "`";
      const pad = (clean.startsWith("`") || clean.endsWith("`")) ? " " : "";
      return fence + pad + clean + pad + fence;
    }
    function absHref(raw) {
      if (!raw) return "";
      if (/^https?:\/\//i.test(raw)) return raw;
      if (/^\/(?:r|u|user|comments)\//i.test(raw)) {
        try { return new URL(raw, location.origin).href; } catch (e) { return ""; }
      }
      return "";
    }
    function renderInline(node) {
      if (!node) return "";
      if (node.nodeType === 3) {
        return (node.nodeValue || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ");
      }
      if (node.nodeType !== 1) return "";
      const tag = node.tagName;
      if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT" || tag === "SVG") return "";
      if (tag === "BR") return "\n";
      if (tag === "CODE") return inlineCode(node.textContent || "");
      if (tag === "A") {
        const href = absHref(node.getAttribute("href") || node.href || "");
        let inner = "";
        for (const ch of node.childNodes) inner += renderInline(ch);
        const label = inner.trim();
        if (!href) return inner;
        if (!label || label === href || label.replace(/\/$/, "") === href.replace(/\/$/, "")) return href;
        const safeLabel = label.replace(/\[/g, "\\[").replace(/\]/g, "\\]");
        return "[" + safeLabel + "](" + href + ")";
      }
      let inner = "";
      for (const ch of node.childNodes) inner += renderInline(ch);
      if (tag === "STRONG" || tag === "B") return wrapInline("**", inner);
      if (tag === "EM" || tag === "I") return wrapInline("*", inner);
      if (tag === "DEL" || tag === "S" || tag === "STRIKE") return wrapInline("~~", inner);
      if (tag === "SHREDDIT-SPOILER") return inner.trim() ? ">!" + inner.trim() + "!<" : "";
      if (tag === "SUP") {
        const t = inner.trim();
        if (!t) return "";
        return /\s/.test(t) ? "^(" + t + ")" : "^" + t;
      }
      return inner;
    }
    function renderTable(table) {
      const rows = [];
      table.querySelectorAll("tr").forEach((tr) => {
        const cells = [];
        tr.querySelectorAll(":scope > th, :scope > td").forEach((cell) => {
          let txt = "";
          for (const ch of cell.childNodes) txt += renderInline(ch);
          cells.push(txt.replace(/\s+/g, " ").trim().replace(/\|/g, "\\|"));
        });
        if (cells.length) rows.push(cells);
      });
      if (!rows.length) return "";
      const cols = Math.max(...rows.map((r) => r.length));
      const padRow = (r) => "| " + Array.from({length: cols}, (_, i) => r[i] || "").join(" | ") + " |";
      const out = [padRow(rows[0]), "| " + Array.from({length: cols}, () => "---").join(" | ") + " |"];
      for (let i = 1; i < rows.length; i++) out.push(padRow(rows[i]));
      return "\n\n" + out.join("\n") + "\n\n";
    }
    function renderList(listEl, depth) {
      const ordered = listEl.tagName === "OL";
      let num = parseInt(listEl.getAttribute("start") || "1", 10);
      if (Number.isNaN(num)) num = 1;
      const out = [];
      for (const ch of listEl.children) {
        if (ch.tagName !== "LI") continue;
        const prefix = "  ".repeat(depth) + (ordered ? (num++ + ". ") : "- ");
        const contIndent = "  ".repeat(depth + 1);
        const body = renderBlocks(ch, depth + 1).trim();
        if (!body) {
          out.push(prefix.trimEnd());
          continue;
        }
        const bLines = body.split("\n");
        out.push(prefix + bLines[0]);
        for (let i = 1; i < bLines.length; i++) {
          if (!bLines[i]) {
            if (i + 1 < bLines.length && /^\s*([-*]|\d+\.)\s/.test(bLines[i + 1]) && bLines[i + 1].startsWith(contIndent)) {
              continue;
            }
            out.push("");
          } else if (/^\s*([-*]|\d+\.)\s/.test(bLines[i]) && bLines[i].startsWith(contIndent)) {
            out.push(bLines[i]);
          } else {
            out.push(contIndent + bLines[i]);
          }
        }
      }
      const joined = out.join("\n");
      return depth === 0 ? ("\n\n" + joined + "\n\n") : ("\n" + joined + "\n");
    }
    function renderBlocks(container, listDepth = 0) {
      let out = "";
      let inlineBuf = "";
      function flushInline() {
        const cleaned = inlineBuf.split("\n").map((l) => l.trim()).join("\n").trim();
        if (cleaned) out += cleaned;
        inlineBuf = "";
      }
      for (const ch of container.childNodes) {
        if (ch.nodeType === 1) {
          const tag = ch.tagName;
          if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT" || tag === "SVG") continue;
          if (tag === "UL" || tag === "OL") {
            flushInline();
            out += renderList(ch, listDepth);
            continue;
          }
          if (tag === "TABLE") {
            flushInline();
            out += renderTable(ch);
            continue;
          }
          if (tag === "PRE") {
            flushInline();
            const raw = (ch.textContent || "").replace(/\r\n?/g, "\n").replace(/\n+$/, "").replace(/^\n+/, "");
            const codeEl = ch.querySelector("code");
            const langMatch = codeEl && /language-([a-z0-9_-]+)/i.exec(codeEl.className || "");
            const lang = langMatch ? langMatch[1] : "";
            let fence = "```";
            while (raw.includes(fence)) fence += "`";
            out += "\n\n" + fence + lang + "\n" + raw + "\n" + fence + "\n\n";
            continue;
          }
          if (tag === "BLOCKQUOTE") {
            flushInline();
            const q = renderBlocks(ch, listDepth).trim();
            if (q) {
              const qLines = q.split("\n").map((l) => (l ? "> " + l : ">"));
              out += "\n\n" + qLines.join("\n") + "\n\n";
            }
            continue;
          }
          if (tag === "HR") {
            flushInline();
            out += "\n\n---\n\n";
            continue;
          }
          if (/^H[1-6]$/.test(tag)) {
            flushInline();
            const level = Number(tag[1]);
            const hText = renderInline(ch).trim();
            if (hText) out += "\n\n" + "#".repeat(level) + " " + hText + "\n\n";
            continue;
          }
          if (tag === "P") {
            flushInline();
            const pText = renderBlocks(ch, listDepth).trim();
            if (pText) out += "\n\n" + pText + "\n\n";
            continue;
          }
          if (tag === "DIV" || tag === "SECTION" || tag === "ARTICLE" || tag === "FIGURE") {
            const hasBlocks = Array.from(ch.children || []).some((k) => BLOCK_TAGS.has(k.tagName));
            if (hasBlocks) {
              flushInline();
              out += "\n\n" + renderBlocks(ch, listDepth).trim() + "\n\n";
              continue;
            }
          }
        }
        inlineBuf += renderInline(ch);
      }
      flushInline();
      return out.replace(/\n{3,}/g, "\n\n");
    }
    return renderBlocks(el, 0).trim();
  }
  function ownedBy(node, owner) {
    if (!node || !owner) return false;
    if (owner.tagName !== "SHREDDIT-COMMENT") return true;
    const closest = node.closest ? node.closest("shreddit-comment") : null;
    return !closest || closest === owner;
  }
  function slotText(el, name) {
    if (!el) return "";
    const lights = el.querySelectorAll('[slot="' + name + '"]');
    for (const light of lights) {
      if (!ownedBy(light, el)) continue;
      const text = richTextOf(light);
      if (text) return text;
    }
    if (el.shadowRoot) {
      const inner = el.shadowRoot.querySelector('[slot="' + name + '"], .md');
      if (inner) {
        const text = richTextOf(inner);
        if (text) return text;
      }
    }
    const candidates = el.querySelectorAll(".md, .usertext-body");
    for (const md of candidates) {
      if (!ownedBy(md, el)) continue;
      const text = richTextOf(md);
      if (text) return text;
    }
    return "";
  }
  function bestFromSrcset(srcset) {
    if (!srcset) return "";
    let bestUrl = "";
    let bestWidth = -1;
    srcset.split(",").forEach((part) => {
      const tokens = part.trim().split(/\s+/);
      if (!tokens[0]) return;
      const url = tokens[0];
      let width = 0;
      if (tokens[1] && /^\d+w$/i.test(tokens[1])) {
        width = parseInt(tokens[1], 10);
      }
      if (width >= bestWidth) {
        bestWidth = width;
        bestUrl = url;
      }
    });
    return bestUrl;
  }
  function isPostImageUrl(url) {
    if (!url || !/^https?:\/\//i.test(url)) return false;
    try {
      const u = new URL(url);
      const host = u.hostname.toLowerCase();
      if (/styles\.redditmedia\.com|redditstatic\.com|emoji\.redditmedia\.com/.test(host)) return false;
      if (host === "i.redd.it" || host === "preview.redd.it" || host === "external-preview.redd.it" || host === "i.imgur.com") return true;
      return /\.(?:jpe?g|png|gif|webp|avif|bmp)$/i.test(u.pathname);
    } catch (e) {
      return false;
    }
  }
  function imageStem(url) {
    try {
      const u = new URL(url);
      const host = u.hostname.toLowerCase();
      if (host === "i.redd.it" || host === "preview.redd.it" || host === "i.imgur.com") {
        const base = u.pathname.split("/").pop() || u.pathname;
        let stem = base.replace(/\.[^.]+$/, "").toLowerCase();
        if (host === "preview.redd.it") {
          stem = stem.replace(/^.*-v\d+-/, "");
        }
        return stem;
      }
      return u.origin + u.pathname;
    } catch (e) {
      return url;
    }
  }
  function imagePriority(url) {
    try {
      const host = new URL(url).hostname.toLowerCase();
      if (host === "external-preview.redd.it") return 0;
      if (host === "preview.redd.it") return 1;
      return 2;
    } catch (e) {
      return 2;
    }
  }
  function extractPostImages(post) {
    if (!post) return [];
    const order = [];
    const byKey = new Map();
    function add(url, caption) {
      if (!isPostImageUrl(url)) return;
      const key = imageStem(url);
      const cleanCap = (caption || "").trim();
      const prev = byKey.get(key);
      if (!prev) {
        order.push(key);
        byKey.set(key, {url, caption: cleanCap});
        return;
      }
      if (imagePriority(url) > imagePriority(prev.url)) {
        prev.url = url;
      }
      if (!prev.caption && cleanCap) {
        prev.caption = cleanCap;
      }
    }
    function imgUrl(img) {
      return (
        bestFromSrcset(img.getAttribute("data-lazy-srcset")) ||
        img.getAttribute("data-lazy-src") ||
        bestFromSrcset(img.getAttribute("srcset")) ||
        img.getAttribute("src") ||
        ""
      );
    }
    function lightboxHasFullImage(listener) {
      if (!listener || !listener.querySelectorAll) return false;
      const imgs = listener.querySelectorAll(".lightboxed-content img");
      for (const img of imgs) {
        if (isPostImageUrl(imgUrl(img))) return true;
      }
      return false;
    }
    function walkMedia(root) {
      if (!root || !root.querySelectorAll) return;
      if (root.tagName === "SHREDDIT-COMMENT") return;
      root.querySelectorAll("img").forEach((img) => {
        if (img.closest && img.closest("shreddit-comment")) return;
        const role = (img.getAttribute("role") || "").toLowerCase();
        const ariaHidden = (img.getAttribute("aria-hidden") || "").toLowerCase();
        const cls = (img.getAttribute("class") || "").toLowerCase();
        if (role === "presentation" || ariaHidden === "true") return;
        if (/blur|avatar|snoovatar|icon|badge|award|background/.test(cls)) return;
        const listener = img.closest ? img.closest("shreddit-media-lightbox-listener") : null;
        if (listener && img.classList && img.classList.contains("non-lightboxed-content") && lightboxHasFullImage(listener)) {
          return;
        }
        const url = imgUrl(img);
        let caption = "";
        const fig = img.closest ? img.closest("figure, li") : null;
        if (fig) {
          const cap = fig.querySelector("figcaption");
          if (cap) caption = textOf(cap);
        }
        add(url, caption);
      });
      root.querySelectorAll("*").forEach((el) => {
        if (el.tagName === "SHREDDIT-COMMENT") return;
        if (el.shadowRoot) walkMedia(el.shadowRoot);
      });
    }
    if (post.tagName === "SHREDDIT-POST") {
      const carousels = [];
      function findCarousels(root) {
        if (!root || !root.querySelectorAll) return;
        root.querySelectorAll("gallery-carousel").forEach((c) => carousels.push(c));
        root.querySelectorAll("*").forEach((el) => {
          if (el.tagName !== "SHREDDIT-COMMENT" && el.shadowRoot) findCarousels(el.shadowRoot);
        });
      }
      findCarousels(post);
      if (carousels.length) {
        carousels.forEach((c) => walkMedia(c));
      } else {
        const mediaSlot = post.querySelector('[slot="post-media-container"]');
        if (mediaSlot) walkMedia(mediaSlot);
      }
    } else {
      // old.reddit.com gallery or image post
      post.querySelectorAll(".media-gallery .gallery-tile a.gallery-preview, .media-gallery a[href]").forEach((a) => {
        const captionEl = a.closest(".gallery-tile") && a.closest(".gallery-tile").querySelector(".gallery-item-caption");
        add(a.href || "", captionEl ? textOf(captionEl) : "");
      });
      if (!order.length) {
        post.querySelectorAll(".media-gallery img, .expando img.preview").forEach((img) => {
          add(img.getAttribute("src") || "", "");
        });
      }
    }
    return order.map((key) => byKey.get(key));
  }
  function collect(selector) {
    const out = [];
    const seen = new Set();
    function walk(root) {
      if (!root || !root.querySelectorAll) return;
      root.querySelectorAll(selector).forEach((el) => {
        if (!seen.has(el)) {
          seen.add(el);
          out.push(el);
        }
      });
      root.querySelectorAll("*").forEach((el) => {
        if (el.shadowRoot) walk(el.shadowRoot);
      });
    }
    walk(document);
    return out;
  }
  const posts = collect("shreddit-post, div.thing.link");
  const post = posts[0] || null;
  let title = "";
  let body = "";
  let author = "";
  let sub = "";
  let created = null;
  let url = "";
  let images = [];
  if (post && post.tagName === "SHREDDIT-POST") {
    title = post.getAttribute("post-title") || "";
    author = post.getAttribute("author") || "";
    sub = (post.getAttribute("subreddit-name") || post.getAttribute("subreddit-prefixed-name") || "").replace(/^r\//, "");
    created = post.getAttribute("created-timestamp");
    url = post.getAttribute("content-href") || "";
    body = slotText(post, "text-body");
    images = extractPostImages(post);
  } else if (post) {
    const link = post.querySelector("a.title");
    title = textOf(link);
    url = link ? link.href : "";
    author = post.getAttribute("data-author") || "";
    sub = post.getAttribute("data-subreddit") || "";
    const stamp = post.getAttribute("data-timestamp");
    created = stamp ? Number(stamp) : null;
    const md = post.querySelector(".usertext-body .md");
    body = richTextOf(md);
    images = extractPostImages(post);
  }
  if (!title) {
    const heading = document.querySelector("h1");
    if (heading) title = textOf(heading);
  }
  const comments = [];
  collect("shreddit-comment, div.thing.comment").forEach((el) => {
    let id = "";
    let parent = "";
    let depth = 0;
    let commentAuthor = "";
    let score = null;
    let commentBody = "";
    let commentCreated = null;
    if (el.tagName === "SHREDDIT-COMMENT") {
      id = (el.getAttribute("thingid") || el.getAttribute("comment-id") || "").replace(/^t1_/i, "");
      parent = el.getAttribute("parentid") || "";
      depth = Number(el.getAttribute("depth") || 0);
      commentAuthor = el.getAttribute("author") || "";
      score = el.getAttribute("score");
      commentCreated = el.getAttribute("created-timestamp") || el.getAttribute("created");
      commentBody = slotText(el, "comment");
    } else {
      id = (el.getAttribute("data-fullname") || "").replace(/^t1_/i, "");
      commentAuthor = el.getAttribute("data-author") || "";
      const stamp = el.getAttribute("data-timestamp");
      commentCreated = stamp ? Number(stamp) : null;
      const scoreEl = el.querySelector(":scope > .entry .tagline .score.unvoted, :scope > .entry .tagline .score");
      if (scoreEl) {
        const rawScore = scoreEl.getAttribute("title") || textOf(scoreEl);
        const match = /-?\d+/.exec(rawScore || "");
        if (match) score = Number(match[0]);
      }
      const md = el.querySelector(":scope > .entry .usertext-body .md");
      commentBody = richTextOf(md);
      let ancestor = el.parentElement;
      while (ancestor) {
        if (ancestor.classList && ancestor.classList.contains("thing") && ancestor.classList.contains("comment")) {
          depth += 1;
        }
        ancestor = ancestor.parentElement;
      }
      ancestor = el.parentElement;
      while (ancestor) {
        if (ancestor.classList && ancestor.classList.contains("thing")) {
          parent = ancestor.getAttribute("data-fullname") || "";
          break;
        }
        ancestor = ancestor.parentElement;
      }
    }
    if (id) {
      comments.push({
        id,
        parent,
        depth,
        body: commentBody,
        author: commentAuthor,
        created: commentCreated,
        score
      });
    }
  });
  return {title, body, author, sub, created, url, images, comments};
}
"""

CLICK_JS = r"""
(id) => {
  const el = window.__archiveControls && window.__archiveControls[id];
  if (el && typeof el.click === "function") el.click();
}
"""

SAVED_STATE_JS = r"""
() => {
  function textOf(el) {
    if (!el) return "";
    return (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
  }
  const app = document.querySelector("shreddit-app");
  const appLoggedIn = app ? app.getAttribute("user-logged-in") : null;
  const oldUserLink = document.querySelector("#header-bottom-right .user a, .header .user a");
  const oldUsername = oldUserLink ? textOf(oldUserLink) : "";
  const rsUserEl = document.querySelector("rs-current-user[display-name]");
  const rsUsername = rsUserEl ? (rsUserEl.getAttribute("display-name") || "").trim() : "";
  const hasUserDrawer = !!document.querySelector(
    "#expand-user-drawer-button, #user-drawer-avatar-logged-in, faceplate-partial[src*='user-drawer']"
  );
  const hasLoginButton = !!document.querySelector(
    "#login-button, a[href*='/login'], shreddit-async-loader[bundlename='login']"
  );
  let loggedIn = false;
  if (appLoggedIn === "true") {
    loggedIn = true;
  } else if (oldUsername && !/log in|sign in/i.test(oldUsername)) {
    loggedIn = true;
  } else if ((rsUsername || hasUserDrawer) && !hasLoginButton) {
    loggedIn = true;
  }
  let currentUser = oldUsername || rsUsername || "";
  if (!currentUser) {
    const profileLink = document.querySelector(
      '#user-drawer-content a[href*="/user/"], a[data-testid="user-drawer-profile-link"], shreddit-header a[href^="/user/"]'
    );
    if (profileLink) {
      const m = /\/user\/([^/?#]+)/i.exec(profileLink.getAttribute("href") || "");
      if (m) currentUser = m[1];
    }
  }
  const challengeForm = !!document.querySelector(
    "form iframe[src*='recaptcha'], form iframe[src*='hcaptcha'], form .g-recaptcha, form[id*='captcha' i], form[class*='captcha' i]"
  );
  const hasFeed = !!document.querySelector("shreddit-feed, #siteTable");
  const hasItems = !!document.querySelector(
    "shreddit-post, shreddit-profile-comment, shreddit-comment, [data-testid='profile-comment'], div.thing.link, div.thing.comment"
  );
  const hasNoResults = !!document.querySelector("#noresults");
  const excerpt = document.body ? (document.body.innerText || "").slice(0, 1500) : "";
  let alerts = "";
  document.querySelectorAll('[role="alert"]').forEach((el) => {
    alerts += " " + (el.innerText || "").slice(0, 300);
  });
  return {
    url: location.href,
    title: document.title || "",
    loggedIn,
    currentUser,
    hasFeed,
    hasItems,
    hasNoResults,
    challengeForm,
    excerpt,
    alerts
  };
}
"""

EXTRACT_SAVED_JS = r"""
() => {
  function textOf(el) {
    if (!el) return "";
    return (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
  }
  function absUrl(raw) {
    if (!raw) return "";
    try {
      const u = new URL(raw, location.origin);
      return u.origin + u.pathname;
    } catch (e) {
      return "";
    }
  }
  function normSub(prefix, name) {
    if (!name) return "";
    if (prefix && (prefix.toLowerCase() === "user" || prefix.toLowerCase() === "u")) {
      return name.toLowerCase().startsWith("u_") ? name : "u_" + name;
    }
    return name;
  }
  function parseCommentPath(href) {
    if (!href) return null;
    try {
      const u = new URL(href, location.origin);
      const m = /^(?:\/(r|user|u)\/([a-z0-9_-]+))?\/comments\/([a-z0-9]+)\/([^/]*)\/([a-z0-9]+)\/?$/i.exec(u.pathname);
      if (!m) return null;
      return {sub: normSub(m[1], m[2]), pid: m[3].toLowerCase(), slug: m[4] || "", cid: m[5].toLowerCase(), url: u.origin + u.pathname};
    } catch (e) {
      return null;
    }
  }
  function parsePostPath(href) {
    if (!href) return null;
    try {
      const u = new URL(href, location.origin);
      const m = /^(?:\/(r|user|u)\/([a-z0-9_-]+))?\/comments\/([a-z0-9]+)(?:\/([^/]*))?\/?$/i.exec(u.pathname);
      if (!m) return null;
      return {sub: normSub(m[1], m[2]), pid: m[3].toLowerCase(), slug: m[4] || "", url: u.origin + u.pathname};
    } catch (e) {
      return null;
    }
  }
  function findDeep(root, predicate) {
    const queue = [root];
    const seen = new Set();
    while (queue.length) {
      const node = queue.shift();
      if (!node || seen.has(node)) continue;
      seen.add(node);
      if (node.nodeType === 1 && predicate(node)) {
        return node;
      }
      if (node.shadowRoot) queue.push(node.shadowRoot);
      if (node.children) {
        for (const child of node.children) queue.push(child);
      }
    }
    return null;
  }
  function isAdNode(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.tagName === "SHREDDIT-AD-POST") return true;
    if (el.getAttribute && el.getAttribute("data-testid") === "ad-post") return true;
    return el.classList && el.classList.contains("promotedlink");
  }
  function isChromeNode(el) {
    if (!el || el.nodeType !== 1) return false;
    return (
      el.tagName === "HEADER" ||
      el.tagName === "NAV" ||
      el.tagName === "ASIDE" ||
      el.tagName === "FOOTER" ||
      el.tagName === "SHREDDIT-HEADER" ||
      el.tagName === "LEFT-NAV-CONTAINER" ||
      el.tagName === "REDDIT-SIDEBAR-LARGE"
    );
  }
  function inCommentBody(el, stopAt) {
    let cur = el;
    while (cur && cur !== stopAt) {
      if (cur.nodeType === 1) {
        const slot = cur.getAttribute ? cur.getAttribute("slot") : "";
        const id = cur.id || "";
        if (slot === "comment" || /-post-rtjson-content$/i.test(id) || (cur.classList && cur.classList.contains("md"))) {
          return true;
        }
      }
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    return false;
  }
  function firstThingId(el, prefix) {
    for (const attr of ["thingid", "comment-id", "data-fullname", "id"]) {
      const val = (el.getAttribute(attr) || "").trim();
      if (new RegExp("^" + prefix + "_[a-z0-9]+$", "i").test(val)) return val;
    }
    return "";
  }
  const items = [];
  const primaryRoot = document.querySelector("shreddit-feed, #siteTable") || document.querySelector("main") || document;
  const visited = new Set();

  function walk(node) {
    if (!node || visited.has(node)) return;
    visited.add(node);
    if (node.nodeType === 1) {
      if (isAdNode(node) || isChromeNode(node)) return;
      const tag = node.tagName;
      const cls = node.classList;
      const postIdAttr = firstThingId(node, "t3");
      const hasNestedComment =
        tag !== "SHREDDIT-POST" &&
        !(tag === "DIV" && cls && cls.contains("thing") && cls.contains("link")) &&
        !!findDeep(node, (el) => el.tagName === "SHREDDIT-PROFILE-COMMENT" || el.tagName === "SHREDDIT-COMMENT");
      const isPost =
        tag === "SHREDDIT-POST" ||
        (tag === "DIV" && cls && cls.contains("thing") && cls.contains("link")) ||
        (!!postIdAttr && tag !== "SHREDDIT-COMMENT" && tag !== "SHREDDIT-PROFILE-COMMENT" && !hasNestedComment);
      if (isPost) {
        let permalink = node.getAttribute("permalink") || node.getAttribute("data-permalink") || "";
        if (!permalink) {
          const linkEl = findDeep(node, (el) => {
            if (el.tagName !== "A") return false;
            return !!parsePostPath(el.getAttribute("href") || "");
          });
          if (linkEl) permalink = linkEl.getAttribute("href") || "";
        }
        const sub = node.getAttribute("subreddit-name") || node.getAttribute("data-subreddit") || (node.getAttribute("subreddit-prefixed-name") || "").replace(/^r\//i, "");
        if (!permalink && /^t3_[a-z0-9]+$/i.test(postIdAttr)) {
          const rawPid = postIdAttr.slice(3).toLowerCase();
          permalink = (sub ? "/r/" + sub : "") + "/comments/" + rawPid + "/";
        }
        const titleEl = findDeep(
          node,
          (el) =>
            (el.tagName === "A" && (el.getAttribute("slot") === "title" || (el.classList && el.classList.contains("title")))) ||
            /^post-title-/i.test(el.id || "")
        );
        const title = node.getAttribute("post-title") || textOf(titleEl) || "";
        const url = absUrl(permalink);
        if (url) items.push({kind: "post", id: postIdAttr, permalink: url, sub, title});
        return;
      }
      let commentIdAttr = firstThingId(node, "t1");
      const isComment =
        tag === "SHREDDIT-PROFILE-COMMENT" ||
        tag === "SHREDDIT-COMMENT" ||
        (tag === "DIV" && cls && cls.contains("thing") && cls.contains("comment")) ||
        (node.getAttribute && node.getAttribute("data-testid") === "profile-comment") ||
        !!commentIdAttr;
      if (isComment) {
        if (!commentIdAttr) {
          const idHost = findDeep(node, (el) => !!firstThingId(el, "t1"));
          if (idHost) commentIdAttr = firstThingId(idHost, "t1");
        }
        const expectedCid = commentIdAttr ? commentIdAttr.slice(3).toLowerCase() : "";
        let permalink = node.getAttribute("permalink") || node.getAttribute("data-permalink") || "";
        if (!permalink || !parseCommentPath(permalink)) {
          let fallbackLink = null;
          let metaLink = null;
          const exactLink = findDeep(node, (el) => {
            if (el.tagName !== "A") return false;
            const parsed = parseCommentPath(el.getAttribute("href") || "");
            if (!parsed) return false;
            if (!fallbackLink) fallbackLink = parsed.url;
            if (!metaLink && !inCommentBody(el, node)) metaLink = parsed.url;
            return expectedCid && parsed.cid === expectedCid;
          });
          permalink = (exactLink && absUrl(exactLink.getAttribute("href"))) || metaLink || fallbackLink || permalink;
        }
        const sub = node.getAttribute("subreddit-name") || node.getAttribute("data-subreddit") || (node.getAttribute("subreddit-prefixed-name") || "").replace(/^r\//i, "");
        let title = node.getAttribute("post-title") || "";
        if (!title) {
          const postTitleEl = findDeep(node, (el) => {
            if (el.tagName !== "A" || inCommentBody(el, node)) return false;
            return !!parsePostPath(el.getAttribute("href") || "");
          });
          if (postTitleEl) title = textOf(postTitleEl);
        }
        const url = absUrl(permalink);
        if (url) items.push({kind: "comment", id: commentIdAttr, permalink: url, sub, title});
        return;
      }
      if (tag === "A") {
        const parsed = parseCommentPath(node.getAttribute("href") || "");
        if (parsed) {
          items.push({kind: "comment", id: "t1_" + parsed.cid, permalink: parsed.url, sub: parsed.sub, title: ""});
          return;
        }
      }
    }
    if (node.shadowRoot) walk(node.shadowRoot);
    if (node.children) {
      for (const child of node.children) walk(child);
    }
  }
  walk(primaryRoot);
  if (!items.length) {
    const mainRoot = document.querySelector("main") || document;
    if (mainRoot !== primaryRoot) {
      walk(mainRoot);
    }
  }
  const nextEl = document.querySelector(".next-button a[href]");
  const nextUrl = nextEl ? nextEl.href : "";
  const pending = !!(
    primaryRoot &&
    primaryRoot.querySelector &&
    primaryRoot.querySelector('faceplate-partial[loading], faceplate-loader, shreddit-async-loader[loading], [aria-busy="true"]')
  );
  return {items, nextUrl, pending};
}
"""

SAVED_SCROLL_JS = r"""
() => {
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !!r && r.width > 0 && r.height > 0;
  }
  function findVisibleMoreButton(root) {
    const queue = [root];
    const seen = new Set();
    while (queue.length) {
      const node = queue.shift();
      if (!node || seen.has(node)) continue;
      seen.add(node);
      if (node.nodeType === 1 && node.tagName === "BUTTON" && isVisible(node)) {
        const t = (node.innerText || node.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
        if (/^(view|load|show)\s+more(\s+(posts|comments|items|results))?$/.test(t)) {
          return node;
        }
      }
      if (node.shadowRoot) queue.push(node.shadowRoot);
      if (node.children) {
        for (const ch of node.children) queue.push(ch);
      }
    }
    return null;
  }
  const feed = document.querySelector("shreddit-feed");
  const root = feed || document.querySelector("main") || document;
  const moreBtn = findVisibleMoreButton(root);
  if (moreBtn) {
    moreBtn.scrollIntoView({behavior: "instant", block: "center"});
    moreBtn.click();
    return "clicked";
  }
  const partial = root.querySelector('faceplate-partial[loading="lazy"], faceplate-partial[loading="action"]');
  if (partial && partial.scrollIntoView) {
    partial.scrollIntoView({behavior: "instant", block: "center"});
    window.dispatchEvent(new Event("scroll"));
    return "partial";
  }
  const docHeight = Math.max(
    document.body ? document.body.scrollHeight : 0,
    document.documentElement ? document.documentElement.scrollHeight : 0
  );
  const prevY = window.scrollY || 0;
  window.scrollTo(0, docHeight);
  if (Math.abs((window.scrollY || 0) - prevY) < 4 && docHeight > 300) {
    window.scrollTo(0, Math.max(0, docHeight - 250));
    window.scrollTo(0, docHeight);
  }
  return "scrolled";
}
"""

UNSAVE_PREPARE_JS = r"""
({kind, id}) => {
  const rawId = String(id || "").trim().toLowerCase().replace(/^t[13]_/, "");
  if (!rawId) return {mode: "none", status: "not_found"};
  const fullname = (kind === "post" ? "t3_" : "t1_") + rawId;
  const norm = (el) => (el ? (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim() : "");
  const attrEq = (el, name, want) => ((el.getAttribute(name) || "").trim().toLowerCase() === want);
  const DIRECT_UNSAVE_RE = /^(?:remove from saved(?:\s+(?:posts?|comments?|items?))?|unsave)$/i;
  const postPathRe = new RegExp("/comments/" + rawId + "(?:/|$)", "i");
  const commentPathRe = new RegExp("(?:/comments/[a-z0-9]+/[^/]*/|/comment/)" + rawId + "(?:/|$)", "i");

  function pathMatches(href, re) {
    if (!href) return false;
    try {
      const u = new URL(href, location.origin);
      return re.test(u.pathname || "");
    } catch (e) {
      return re.test(String(href));
    }
  }

  function walk(root, visitor, skipNestedComments = false, rootNode = null) {
    const seen = new Set();
    function step(node) {
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (skipNestedComments && node !== rootNode && node.tagName === "SHREDDIT-COMMENT") return;
      if (visitor(node) === false) return;
      if (node.shadowRoot) step(node.shadowRoot);
      if (node.children) {
        for (const ch of node.children) step(ch);
      }
    }
    step(root);
  }

  function findFirst(root, predicate, skipNestedComments = false) {
    let found = null;
    walk(root, (node) => {
      if (node.nodeType === 1 && predicate(node)) {
        found = node;
        return false;
      }
    }, skipNestedComments, root);
    return found;
  }

  function findTrigger(host, skipNestedComments = false, requireExplicit = false) {
    if (!host) return null;
    const explicit = (
      findFirst(host, (el) => el.tagName === "BUTTON" && /user actions|overflow|more actions|more options/i.test(el.getAttribute("aria-label") || ""), skipNestedComments) ||
      findFirst(host, (el) => el.tagName === "BUTTON" && /^overflow-menu/i.test(el.id || ""), skipNestedComments) ||
      findFirst(host, (el) => el.tagName === "BUTTON" && el.closest && !!el.closest('[slot="overflow"]'), skipNestedComments)
    );
    if (explicit || requireExplicit) return explicit;
    return (
      findFirst(host, (el) => el.tagName === "BUTTON" && el.getAttribute("aria-haspopup") === "menu", skipNestedComments) ||
      findFirst(host, (el) => el.tagName === "BUTTON" && /more/i.test(el.getAttribute("aria-label") || ""), skipNestedComments) ||
      findFirst(host, (el) => el.tagName === "BUTTON", skipNestedComments)
    );
  }

  function findDirectUnsaveButton(container, skipNestedComments = false) {
    if (!container) return null;
    return findFirst(container, (el) => {
      if (el.tagName !== "BUTTON" && el.tagName !== "A") return false;
      if (el.closest && el.closest("shreddit-post-overflow-menu, shreddit-overflow-menu")) return false;
      const label = (el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
      const text = norm(el);
      return DIRECT_UNSAVE_RE.test(label) || DIRECT_UNSAVE_RE.test(text);
    }, skipNestedComments);
  }

  // 1. Old Reddit DOM (div.thing.link / div.thing.comment)
  const oldCls = kind === "post" ? "link" : "comment";
  let oldThing = null;
  for (const el of document.querySelectorAll("div.thing." + oldCls)) {
    if (attrEq(el, "data-fullname", fullname) || attrEq(el, "id", "thing_" + fullname)) {
      oldThing = el;
      break;
    }
  }
  if (oldThing) {
    const entry = oldThing.querySelector(":scope > .entry") || oldThing;
    let saveLink = null;
    const candidates = entry.querySelectorAll(
      ".flat-list li.save-button a, .flat-list li.unsave-button a, .flat-list li.link-save-button a, .flat-list li.comment-save-button a, .flat-list a[data-event-action='save'], .flat-list a"
    );
    for (const a of candidates) {
      const t = norm(a).toLowerCase();
      if (t === "unsave" || t === "save") {
        saveLink = a;
        break;
      }
    }
    if (!saveLink) return {mode: "old", status: "no_control"};
    const t = norm(saveLink).toLowerCase();
    if (t === "save") return {mode: "old", status: "already_unsaved"};
    if (t === "unsave") {
      oldThing.scrollIntoView({block: "center", behavior: "instant"});
      window.__archiveUnsaveTarget = {mode: "old", kind, fullname, thing: oldThing, link: saveLink};
      saveLink.click();
      return {mode: "old", status: "clicked"};
    }
    return {mode: "old", status: "no_control"};
  }

  // Close any open overflow menus before opening a new one.
  try {
    document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true}));
  } catch (e) {}

  // 2. Shreddit post (thread page or /saved/ feed)
  if (kind === "post") {
    let postEl = null;
    let overflowMenu = null;
    walk(document, (el) => {
      if (el.nodeType !== 1) return;
      if (!postEl && el.tagName === "SHREDDIT-POST") {
        if (
          attrEq(el, "id", fullname) ||
          attrEq(el, "thingid", fullname) ||
          pathMatches(el.getAttribute("permalink"), postPathRe)
        ) {
          postEl = el;
        }
      }
      if (!overflowMenu && el.tagName === "SHREDDIT-POST-OVERFLOW-MENU") {
        if (attrEq(el, "post-id", fullname) || pathMatches(el.getAttribute("permalink"), postPathRe)) {
          overflowMenu = el;
        }
      }
    });
    if (!overflowMenu && postEl) {
      overflowMenu = findFirst(postEl, (el) => el.tagName === "SHREDDIT-POST-OVERFLOW-MENU");
    }
    if (overflowMenu) {
      overflowMenu.scrollIntoView({block: "center", behavior: "instant"});
      const triggerBtn = findTrigger(overflowMenu);
      if (!triggerBtn) {
        return {mode: "shreddit", status: "waiting_hydration"};
      }
      const wasSavedAttr = overflowMenu.hasAttribute("is-post-saved")
        ? overflowMenu.getAttribute("is-post-saved") !== "false"
        : null;
      window.__archiveUnsaveTarget = {
        mode: "shreddit",
        kind: "post",
        fullname,
        host: overflowMenu,
        container: postEl || overflowMenu,
        trigger: triggerBtn,
        wasSavedAttr,
        direct: false,
      };
      if (triggerBtn.getAttribute("aria-expanded") !== "true") {
        triggerBtn.click();
      }
      return {mode: "shreddit", status: "menu_opened", wasSavedAttr};
    }
    if (postEl) {
      const directBtn = findDirectUnsaveButton(postEl, true);
      if (directBtn) {
        directBtn.scrollIntoView({block: "center", behavior: "instant"});
        window.__archiveUnsaveTarget = {
          mode: "shreddit",
          kind: "post",
          fullname,
          host: directBtn,
          container: postEl,
          trigger: null,
          wasSavedAttr: true,
          direct: true,
        };
        directBtn.click();
        return {mode: "shreddit", status: "clicked_direct"};
      }
      postEl.scrollIntoView({block: "center", behavior: "instant"});
      return {mode: "shreddit", status: "waiting_hydration"};
    }
    return {mode: "shreddit", status: "not_found"};
  }

  // 3. Shreddit comment (thread page, comment permalink, or /saved/ profile comment)
  let commentEl = null;
  let overflowMenu = null;
  walk(document, (el) => {
    if (el.nodeType !== 1) return;
    if (!overflowMenu && el.tagName === "SHREDDIT-OVERFLOW-MENU" && attrEq(el, "comment-id", fullname)) {
      overflowMenu = el;
    }
    if (!commentEl && (el.tagName === "SHREDDIT-COMMENT" || el.tagName === "SHREDDIT-PROFILE-COMMENT")) {
      if (
        attrEq(el, "thingid", fullname) ||
        attrEq(el, "comment-id", fullname) ||
        attrEq(el, "data-fullname", fullname) ||
        attrEq(el, "id", fullname) ||
        pathMatches(el.getAttribute("permalink"), commentPathRe)
      ) {
        commentEl = el;
      } else if (el.tagName === "SHREDDIT-PROFILE-COMMENT") {
        const linkMatch = findFirst(el, (node) => {
          return node.tagName === "A" && pathMatches(node.getAttribute("href"), commentPathRe);
        });
        if (linkMatch) commentEl = el;
      }
    }
  });
  if (!overflowMenu && commentEl) {
    overflowMenu = findFirst(
      commentEl,
      (el) => el.tagName === "SHREDDIT-OVERFLOW-MENU" || el.tagName === "SHREDDIT-POST-OVERFLOW-MENU",
      true
    );
  }
  const directBtn = !overflowMenu && commentEl ? findDirectUnsaveButton(commentEl, true) : null;
  if (directBtn) {
    directBtn.scrollIntoView({block: "center", behavior: "instant"});
    window.__archiveUnsaveTarget = {
      mode: "shreddit",
      kind: "comment",
      fullname,
      host: directBtn,
      container: commentEl || directBtn,
      trigger: null,
      wasSavedAttr: true,
      direct: true,
    };
    directBtn.click();
    return {mode: "shreddit", status: "clicked_direct"};
  }
  const host = overflowMenu || commentEl;
  const triggerBtn = overflowMenu ? findTrigger(overflowMenu, false, false) : (commentEl ? findTrigger(commentEl, true, true) : null);
  if (triggerBtn && host) {
    host.scrollIntoView({block: "center", behavior: "instant"});
    let wasSavedAttr = null;
    if (overflowMenu) {
      if (overflowMenu.hasAttribute("is-saved")) {
        wasSavedAttr = overflowMenu.getAttribute("is-saved") !== "false";
      } else if (overflowMenu.hasAttribute("is-comment-saved")) {
        wasSavedAttr = overflowMenu.getAttribute("is-comment-saved") !== "false";
      }
    }
    window.__archiveUnsaveTarget = {
      mode: "shreddit",
      kind: "comment",
      fullname,
      host,
      container: commentEl || host,
      trigger: triggerBtn,
      wasSavedAttr,
      direct: false,
    };
    if (triggerBtn.getAttribute("aria-expanded") !== "true") {
      triggerBtn.click();
    }
    return {mode: "shreddit", status: "menu_opened", wasSavedAttr};
  }
  if (commentEl || overflowMenu) {
    (commentEl || overflowMenu).scrollIntoView({block: "center", behavior: "instant"});
    return {mode: "shreddit", status: "waiting_hydration"};
  }
  return {mode: "shreddit", status: "not_found"};
}
"""

UNSAVE_CLICK_MENU_JS = r"""
({checkOnly} = {}) => {
  const t = window.__archiveUnsaveTarget;
  if (!t || t.mode !== "shreddit") return {status: "missing_target"};
  const UNSAVE_RE = /^(?:remove from saved(?:\s+(?:posts?|comments?|items?))?|unsave(?:\s+(?:post|comment))?)$/i;
  const SAVE_RE = /^(?:save(?:\s+(?:post|comment))?|add to saved)$/i;
  const norm = (el) => (el ? (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim() : "");

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    if (el.closest && el.closest("[hidden]")) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function collectItems(root, skipNestedComments = false) {
    const out = [];
    const seen = new Set();
    function walk(node) {
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (skipNestedComments && node !== root && node.tagName === "SHREDDIT-COMMENT") return;
      if (node.nodeType === 1 && node !== t.trigger) {
        const role = (node.getAttribute("role") || "").toLowerCase();
        if (role === "menuitem" || role === "menuitemcheckbox" || node.tagName === "BUTTON" || node.tagName === "A" || node.tagName === "LI") {
          out.push(node);
        }
      }
      if (node.shadowRoot) walk(node.shadowRoot);
      if (node.children) {
        for (const ch of node.children) walk(ch);
      }
    }
    walk(root);
    return out;
  }

  function closeMenu() {
    try {
      if (t.trigger && t.trigger.getAttribute("aria-expanded") === "true") {
        t.trigger.click();
      }
    } catch (e) {}
    try {
      document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true}));
    } catch (e) {}
  }

  const scopes = [];
  if (t.host) scopes.push([t.host, false]);
  const ctrlId = t.trigger && t.trigger.getAttribute("aria-controls");
  if (ctrlId) {
    const ctrlEl = document.getElementById(ctrlId);
    if (ctrlEl) scopes.push([ctrlEl, false]);
  }
  if (t.container && t.container !== t.host) {
    scopes.push([t.container, t.kind === "comment"]);
  }

  // Fallback for portaled menus rendered outside the host component.
  const portaled = [];
  const seenMenus = new Set();
  (function walkMenus(node) {
    if (!node || seenMenus.has(node)) return;
    seenMenus.add(node);
    if (node.nodeType === 1) {
      const role = (node.getAttribute("role") || "").toLowerCase();
      if ((role === "menu" || node.tagName === "RPL-MENU") && isVisible(node)) {
        portaled.push([node, false]);
      }
    }
    if (node.shadowRoot) walkMenus(node.shadowRoot);
    if (node.children) {
      for (const ch of node.children) walkMenus(ch);
    }
  })(document);
  for (const p of portaled) scopes.push(p);

  let sawMenuContent = false;
  for (const [scope, skipNested] of scopes) {
    const items = collectItems(scope, skipNested);
    let unsaveEl = null;
    let saveEl = null;
    for (const el of items) {
      if (!isVisible(el)) continue;
      const txt = norm(el);
      if (!txt || txt.length > 80) continue;
      sawMenuContent = true;
      if (UNSAVE_RE.test(txt)) {
        unsaveEl = el;
      } else if (SAVE_RE.test(txt)) {
        saveEl = el;
      }
    }
    if (unsaveEl) {
      if (checkOnly) {
        closeMenu();
        return {status: "still_saved", text: norm(unsaveEl)};
      }
      const clickable = (unsaveEl.querySelector && unsaveEl.querySelector("button, a")) || unsaveEl;
      clickable.click();
      return {status: "clicked_unsave", text: norm(unsaveEl)};
    }
    if (saveEl) {
      closeMenu();
      return {status: "already_unsaved", text: norm(saveEl)};
    }
  }
  return {status: sawMenuContent ? "menu_no_save_option" : "menu_pending"};
}
"""

UNSAVE_VERIFY_JS = r"""
() => {
  const t = window.__archiveUnsaveTarget;
  if (!t) return {status: "missing_target"};
  let alerts = "";
  document.querySelectorAll('[role="alert"]').forEach((el) => {
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
    if (r.width > 0 || r.height > 0) {
      alerts += " " + (el.innerText || "").slice(0, 200);
    }
  });
  const lowAlert = alerts.toLowerCase();
  if (/too many requests|rate limit|something went wrong|try again|unable to|failed/.test(lowAlert)) {
    return {status: "error", alert: alerts.trim()};
  }
  if (t.mode === "old") {
    if (!t.thing || !t.thing.isConnected) return {status: "confirmed"};
    const link = t.link;
    if (!link || !link.isConnected) return {status: "confirmed"};
    const txt = (link.innerText || link.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
    if (txt === "save") return {status: "confirmed"};
    if (!t.thing.classList.contains("saved") && txt !== "unsave") return {status: "confirmed"};
    return {status: "pending"};
  }
  if (!t.host || !t.host.isConnected || (t.container && !t.container.isConnected)) {
    return {status: "confirmed"};
  }
  if (t.direct) {
    const label = (t.host.getAttribute("aria-label") || t.host.innerText || t.host.textContent || "").trim().toLowerCase();
    if (/^save\b/.test(label)) return {status: "confirmed"};
    return {status: "unknown"};
  }
  if (t.kind === "post") {
    const hasAttr = t.host.hasAttribute("is-post-saved");
    const attrVal = t.host.getAttribute("is-post-saved");
    if (t.wasSavedAttr === true && (!hasAttr || attrVal === "false")) {
      return {status: "confirmed"};
    }
    return {status: t.wasSavedAttr === true ? "pending" : "unknown"};
  }
  const hasSaved = t.host.hasAttribute("is-saved") || t.host.hasAttribute("is-comment-saved");
  const savedVal = t.host.getAttribute("is-saved") ?? t.host.getAttribute("is-comment-saved");
  if (t.wasSavedAttr === true && (!hasSaved || savedVal === "false")) {
    return {status: "confirmed"};
  }
  return {status: t.wasSavedAttr === true ? "pending" : "unknown"};
}
"""

UNSAVE_CLOSE_MENU_JS = r"""
() => {
  const t = window.__archiveUnsaveTarget;
  if (t && t.trigger && t.trigger.isConnected && t.trigger.getAttribute("aria-expanded") === "true") {
    try { t.trigger.click(); } catch (e) {}
  }
  try {
    document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true}));
  } catch (e) {}
  delete window.__archiveUnsaveTarget;
}
"""


class BrowserUnavailable(Exception):
    """Playwright or its Firefox build is not installed."""


class BrowserClosed(Exception):
    """The person closed the Firefox window while a run was in progress."""


def browser_was_closed(error):
    text = str(error)
    return "has been closed" in text or "Target closed" in text


def write_bytes(path, data):
    """Atomically replace a binary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def write(path, data):
    """Replace a file only after the new copy is complete."""
    write_bytes(path, data.encode("utf-8"))


def write_json(path, data):
    write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def page(title, content, *, script=""):
    script_csp = " script-src 'unsafe-inline'; connect-src 'self';" if script else ""
    script_tag = f"<script>{script}</script>" if script else ""
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
        f"style-src 'unsafe-inline';{script_csp} img-src 'self' file:; media-src 'self' file:\">"
        f"<title>{esc(title)}</title><style>{CSS}</style><main>{content}</main>{script_tag}</html>"
    )


def dashboard_page(title, content):
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<script>try{const s=localStorage.getItem("color-scheme");if(s==="light"||s==="dark")document.querySelector(\'meta[name="color-scheme"]\').content=s;}catch(e){}</script>'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' file:; media-src 'self' file:\">"
        f"<title>{esc(title)}</title><style>{DASHBOARD_CSS}</style></head>"
        f'<body><a href="#main-content" class="skip-link visually-hidden">Skip to threads</a>'
        f"{content}<script>{DASHBOARD_JS}</script></body></html>"
    )


def date_text(stamp):
    if stamp is None:
        return ""
    return datetime.fromtimestamp(float(stamp), timezone.utc).strftime("%Y-%m-%d")


def datetime_text(stamp):
    if stamp is None:
        return ""
    return datetime.fromtimestamp(float(stamp), timezone.utc).strftime("%Y-%m-%d %H:%M")


def parse_time(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is not None:
        if number > 10**12:
            number /= 1000.0
        if number > 0:
            return number
        return None
    if text.endswith(" UTC"):
        bare = text[:-4].strip()
        try:
            parsed = datetime.strptime(bare, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def column(row, *names):
    lookup = {}
    for key, value in row.items():
        if key:
            lookup[key.lower().strip()] = "" if value is None else str(value).strip()
    for name in names:
        if name in lookup and lookup[name]:
            return lookup[name]
    return ""


def is_reddit_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme in {"http", "https"} and host in REDDIT_HOSTS


def post_id_from_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host == "redd.it":
        match = SHORT.fullmatch(parts.path)
        return match.group(1).lower() if match else None
    match = THREAD.fullmatch(parts.path)
    if not match:
        return None
    return (match.group(2) or "").lower() or None


def same_thread(url, permalink):
    left, right = post_id_from_url(url), post_id_from_url(permalink)
    return bool(left and right and left == right)


def thread_permalink(sub, pid, slug):
    clean_slug = re.sub(r"\s+", "_", (slug or "").strip())
    slug_part = f"{quote(clean_slug, safe='_-')}/" if clean_slug else ""
    if sub and sub != "Unknown":
        return f"https://www.reddit.com/r/{quote(sub, safe='_-')}/comments/{pid}/{slug_part}"
    return f"https://www.reddit.com/comments/{pid}/{slug_part}"


def comment_context_url(url, context=3):
    parts = urlsplit(url)
    query = parts.query
    if "context=" not in query:
        query = f"{query}&context={context}" if query else f"context={context}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def sub_folder(sub):
    return re.sub(r"[^a-z0-9_-]", "_", (sub or "unknown").lower()) or "unknown"


def html_path(root, pid, sub):
    return root / "threads" / sub_folder(sub) / f"{pid}.html"


def page_path(root, pid, sub):
    return root / "pages" / sub_folder(sub) / f"{pid}.html"


def media_path(root, pid, sub, ext, index=None):
    suffix = f"_{index:02d}{ext}" if index is not None else f"{pid}{ext}"
    name = f"{pid}{suffix}" if index is not None else suffix
    return root / "media" / sub_folder(sub) / name


def data_path(root, pid):
    return root / "data" / f"{pid}.json"


def is_image_url(url):
    """Return True when url points directly to an image file or known Reddit/Imgur image host."""
    if not _public_http(url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in IGNORED_IMAGE_HOSTS:
        return False
    ext = PurePosixPath(parts.path).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return True
    if host in IMAGE_HOSTS and ext in {"", *IMAGE_EXTENSIONS}:
        return True
    return False


def _image_stem(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host in {"i.redd.it", "preview.redd.it", "i.imgur.com"}:
        stem = (PurePosixPath(parts.path).stem or parts.path).lower()
        if host == "preview.redd.it":
            stem = re.sub(r"^.*-v\d+-", "", stem)
        return stem
    return f"{parts.scheme}://{host}{parts.path}"


def _image_priority(url):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return 2
    if host == "external-preview.redd.it":
        return 0
    if host == "preview.redd.it":
        return 1
    return 2


def _best_from_srcset(srcset):
    if not srcset:
        return ""
    best_url = ""
    best_width = -1
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0]
        width = 0
        if len(tokens) > 1 and re.fullmatch(r"\d+w", tokens[1], re.I):
            width = int(tokens[1][:-1])
        if width >= best_width:
            best_width = width
            best_url = url
    return best_url


def normalize_image_entries(raw_images, outbound_url=""):
    """Normalize and deduplicate post image entries into [{'url': ..., 'caption': ...}]."""
    order = []
    by_key = {}

    def add(url, caption=""):
        url = (url or "").strip()
        if not is_image_url(url):
            return
        key = _image_stem(url)
        clean_cap = (caption or "").strip()
        if key not in by_key:
            order.append(key)
            by_key[key] = {"url": url, "caption": clean_cap}
            return
        prev = by_key[key]
        if _image_priority(url) > _image_priority(prev["url"]):
            prev["url"] = url
        if not prev["caption"] and clean_cap:
            prev["caption"] = clean_cap

    for item in raw_images or []:
        if isinstance(item, str):
            add(item, "")
        elif isinstance(item, dict):
            add(item.get("url") or "", item.get("caption") or "")
    entries = [by_key[k] for k in order]
    if is_image_url(outbound_url):
        out_stem = _image_stem(outbound_url)
        if any(_image_stem(e["url"]) == out_stem for e in entries):
            entries = [
                e for e in entries
                if (urlsplit(e["url"]).hostname or "").lower() != "external-preview.redd.it"
            ]
    if not entries and is_image_url(outbound_url):
        add(outbound_url, "")
        entries = [by_key[k] for k in order]
    return entries


def _image_ext(url, content_type):
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in IMAGE_MIME_TO_EXT:
        return IMAGE_MIME_TO_EXT[mime]
    if mime and not mime.startswith("image/"):
        return None
    ext = PurePosixPath(urlsplit(url).path).suffix.lower()
    if ext == ".jpeg":
        return ".jpg"
    if ext in IMAGE_EXTENSIONS:
        return ext
    return None


def download_image_http(url):
    """Fetch an image URL via stdlib urllib. Returns (data, content_type) or raises ValueError."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; RedditArchive/1.0)",
            "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,image/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=IMAGE_TIMEOUT_SECONDS) as resp:
            content_type = resp.headers.get("Content-Type", "")
            length_header = resp.headers.get("Content-Length")
            if length_header:
                try:
                    if int(length_header) > MAX_IMAGE_BYTES:
                        raise ValueError("image exceeds size limit")
                except ValueError as err:
                    if "size limit" in str(err):
                        raise
            data = resp.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("image exceeds size limit")
            return data, content_type
    except urllib.error.HTTPError as err:
        raise ValueError(f"HTTP {err.code}") from err
    except urllib.error.URLError as err:
        raise ValueError(f"network error: {err.reason}") from err


def local_media_items(root, snap):
    """Return list of existing local media dicts: [{'path': Path, 'rel': str, 'url': str, 'caption': str}]."""
    if not snap:
        return []
    out = []
    seen = set()
    for item in snap.get("media_items") or []:
        if not isinstance(item, dict):
            continue
        rel = item.get("path") or ""
        if not rel or rel in seen:
            continue
        candidate = root / rel
        if candidate.exists():
            seen.add(rel)
            out.append(
                {
                    "path": candidate,
                    "rel": rel,
                    "url": item.get("url") or "",
                    "caption": item.get("caption") or "",
                }
            )
    if not out and snap.get("media"):
        rel = snap["media"]
        candidate = root / rel
        if candidate.exists():
            out.append(
                {
                    "path": candidate,
                    "rel": rel,
                    "url": snap.get("url") or "",
                    "caption": "",
                }
            )
    return out


def local_media_path(root, snap):
    items = local_media_items(root, snap)
    return items[0]["path"] if items else None


def find_saved_page(root, pid, sub_candidates):
    for sub in sub_candidates:
        if not sub:
            continue
        candidate = page_path(root, pid, sub)
        if candidate.exists():
            return candidate
    pages_dir = root / "pages"
    if pages_dir.exists():
        matches = list(pages_dir.glob(f"*/{pid}.html"))
        if matches:
            return matches[0]
    return None


def _desired_images_for_snap(root, snap, item=None):
    """Return normalized image entries for snap, inspecting saved raw HTML if needed."""
    permalink = (snap or {}).get("permalink") or ""
    outbound = external_link((snap or {}).get("url") or "", permalink)
    existing = snap.get("images") or []
    entries = normalize_image_entries(existing, outbound)
    if entries:
        return entries
    # Check saved raw HTML for gallery/carousel images on previously captured posts.
    pid = snap.get("id")
    if pid:
        raw_path = find_saved_page(root, pid, [snap.get("sub"), (item or {}).get("sub")])
        if raw_path is not None:
            html = raw_path.read_text(encoding="utf-8", errors="replace")
            extracted = extract_from_html(html)
            entries = normalize_image_entries(extracted.get("images") or [], outbound)
            if entries:
                snap["images"] = entries
    return entries


def download_post_image(root, snap, *, fetcher=None, item=None, clock=None, delay=DEFAULT_EXPAND_DELAY):
    """Download single or carousel images for snap and update snap['media'] / snap['media_items'].

    Returns True if snap was modified.
    """
    if not snap:
        return False
    desired = _desired_images_for_snap(root, snap, item=item)
    if not desired:
        return False

    existing_items = local_media_items(root, snap)
    by_stem = {_image_stem(m["url"]): m for m in existing_items if m.get("url")}
    # If single-image legacy snap already has a file on disk and only 1 desired image, keep it.
    if len(desired) == 1 and existing_items:
        return False

    fetch = fetcher or download_image_http
    multi = len(desired) > 1
    new_media_items = []
    errors = []
    downloaded_any = False
    modified = False

    for idx, entry in enumerate(desired, start=1):
        url = entry["url"]
        caption = entry.get("caption") or ""
        stem = _image_stem(url)
        if stem in by_stem:
            prev = by_stem[stem]
            new_media_items.append({"path": prev["rel"], "url": url, "caption": caption or prev.get("caption", "")})
            continue
        if downloaded_any and clock:
            clock(delay)
        try:
            data, content_type = fetch(url)
        except BrowserClosed:
            raise
        except Exception as error:
            errors.append(f"{url}: {error}")
            print(f"  Could not save image {idx}/{len(desired)} for {snap['id']} ({error}): {url}", flush=True)
            modified = True
            continue
        ext = _image_ext(url, content_type)
        if not ext or not data:
            errors.append(f"{url}: not an image ({content_type or 'empty'})")
            print(f"  Skipping non-image response {idx}/{len(desired)} for {snap['id']}: {url}", flush=True)
            modified = True
            continue
        dest = media_path(root, snap["id"], snap.get("sub"), ext, index=idx if multi else None)
        write_bytes(dest, data)
        rel = dest.relative_to(root).as_posix()
        new_media_items.append({"path": rel, "url": url, "caption": caption})
        downloaded_any = True
        modified = True
        print(f"  Saved image {idx}/{len(desired)} -> {rel}", flush=True)

    if new_media_items:
        snap["media_items"] = new_media_items
        snap["media"] = new_media_items[0]["path"]
        if not errors:
            snap.pop("media_error", None)
        else:
            snap["media_error"] = "; ".join(errors)
        modified = True
    elif errors:
        snap["media_error"] = "; ".join(errors)
        modified = True
    return modified


def is_video_url(url):
    """Return True when url points to a supported Reddit or direct video resource."""
    if not _public_http(url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "v.redd.it" and parts.path.strip("/"):
        return True
    if host == "packaged-media.redd.it":
        return True
    ext = PurePosixPath(parts.path).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return True
    if host in {"i.imgur.com", "imgur.com"} and ext == ".gifv":
        return True
    return False


def _vreddit_id(url):
    """Extract the v.redd.it video ID from a v.redd.it URL, or return None."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.hostname or "").lower() != "v.redd.it":
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    return segments[0] if segments else None


def _normalize_video_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    vid = _vreddit_id(url)
    if vid:
        return f"https://v.redd.it/{vid}"
    return url


def local_video_path(root, snap):
    """Return the Path to the locally saved video file for snap if it exists."""
    if not snap:
        return None
    rel = snap.get("video") or ""
    if not rel:
        return None
    candidate = root / rel
    return candidate if candidate.is_file() else None


def _extract_video_url_from_container(post):
    """Extract a video URL from a <shreddit-post> node (shreddit-player, video, or packaged-media-json)."""
    for node in post.descendants():
        if _in_tag(node, "shreddit-comment"):
            continue
        if node.tag == "shreddit-player":
            src = (node.attrs.get("src") or "").strip()
            if src and is_video_url(src):
                return _normalize_video_url(src)
            pkg = node.attrs.get("packaged-media-json") or ""
            if pkg:
                try:
                    data = json.loads(html_unescape(pkg))
                except (ValueError, TypeError):
                    data = None
                if isinstance(data, dict):
                    perms = ((data.get("playbackMp4s") or {}).get("permutations") or [])
                    best_url = ""
                    best_rank = (-1, -1)
                    for perm in perms:
                        source = perm.get("source") if isinstance(perm, dict) else None
                        if not isinstance(source, dict):
                            continue
                        u = (source.get("url") or "").strip()
                        if not is_video_url(u):
                            continue
                        dims = source.get("dimensions") or {}
                        rank = (int(dims.get("height") or 0), int(source.get("bitrateBps") or 0))
                        if rank > best_rank:
                            best_rank = rank
                            best_url = u
                    if best_url:
                        return best_url
        elif node.tag in {"video", "source"}:
            src = (node.attrs.get("src") or "").strip()
            if src and is_video_url(src):
                return _normalize_video_url(src)
    return ""


def _desired_video_for_snap(root, snap, item=None):
    """Return normalized video URL for snap, inspecting saved raw HTML if needed."""
    if not snap:
        return ""
    explicit = (snap.get("video_url") or "").strip()
    if is_video_url(explicit):
        return _normalize_video_url(explicit)
    permalink = snap.get("permalink") or ""
    outbound = external_link(snap.get("url") or "", permalink)
    if is_video_url(outbound):
        return _normalize_video_url(outbound)
    pid = snap.get("id")
    if pid:
        raw_path = find_saved_page(root, pid, [snap.get("sub"), (item or {}).get("sub")])
        if raw_path is not None:
            html = raw_path.read_text(encoding="utf-8", errors="replace")
            extracted = extract_from_html(html)
            vurl = (extracted.get("video_url") or "").strip()
            if is_video_url(vurl):
                snap["video_url"] = _normalize_video_url(vurl)
                return snap["video_url"]
    return ""


def _find_tool(name):
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
        candidate = Path(prefix) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _download_bytes_http(url, *, max_bytes=MAX_VIDEO_BYTES, timeout=VIDEO_TIMEOUT_SECONDS, accept="*/*"):
    """Fetch URL bytes via stdlib urllib with a size cap. Returns (data, content_type)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; RedditArchive/1.0)",
            "Accept": accept,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            length_header = resp.headers.get("Content-Length")
            if length_header:
                try:
                    if int(length_header) > max_bytes:
                        raise ValueError("media exceeds size limit")
                except ValueError as err:
                    if "size limit" in str(err):
                        raise
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("media exceeds size limit")
            return data, content_type
    except urllib.error.HTTPError as err:
        raise ValueError(f"HTTP {err.code}") from err
    except urllib.error.URLError as err:
        raise ValueError(f"network error: {err.reason}") from err


def _xml_local_name(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_dash_mpd(mpd_bytes, base_url):
    """Parse a DASH MPD manifest and return (best_video_url, best_audio_url)."""
    root = ET.fromstring(mpd_bytes)
    best_video = None
    best_video_rank = (-1, -1, -1)
    best_audio = None
    best_audio_bw = -1

    for elem in root.iter():
        if _xml_local_name(elem.tag) != "AdaptationSet":
            continue
        content_type = (elem.attrib.get("contentType") or "").lower()
        aset_mime = (elem.attrib.get("mimeType") or "").lower()
        for rep in elem:
            if _xml_local_name(rep.tag) != "Representation":
                continue
            mime = (rep.attrib.get("mimeType") or aset_mime).lower()
            is_video = content_type == "video" or mime.startswith("video/")
            is_audio = content_type == "audio" or mime.startswith("audio/")
            base_el = next((c for c in rep if _xml_local_name(c.tag) == "BaseURL"), None)
            if base_el is None or not (base_el.text or "").strip():
                continue
            rel_url = base_el.text.strip()
            full_url = rel_url if _public_http(rel_url) else base_url.rstrip("/") + "/" + rel_url.lstrip("/")
            bw = int(rep.attrib.get("bandwidth") or 0)
            if is_video:
                h = int(rep.attrib.get("height") or 0)
                w = int(rep.attrib.get("width") or 0)
                rank = (h, w, bw)
                if rank > best_video_rank:
                    best_video_rank = rank
                    best_video = full_url
            elif is_audio:
                if bw >= best_audio_bw:
                    best_audio_bw = bw
                    best_audio = full_url
    return best_video, best_audio


def _mux_video_audio(video_bytes, audio_bytes, dest_path):
    """Mux separate video and audio MP4 streams into dest_path using ffmpeg."""
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        raise ValueError("ffmpeg not found to mux video and audio")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_path.parent) as tmp_dir:
        tmp = Path(tmp_dir)
        v_file = tmp / "video.mp4"
        a_file = tmp / "audio.mp4"
        out_file = tmp / "out.mp4"
        v_file.write_bytes(video_bytes)
        a_file.write_bytes(audio_bytes)
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(v_file),
                "-i",
                str(a_file),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_file),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0 or not out_file.is_file() or out_file.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout or "ffmpeg failed").strip()
            raise ValueError(f"ffmpeg mux failed: {detail}")
        os.replace(out_file, dest_path)
    return dest_path


def _download_vreddit_dash(video_id, dest_path):
    """Download a v.redd.it video (and audio if present) via DASHPlaylist.mpd."""
    base_url = f"https://v.redd.it/{video_id}/"
    mpd_bytes, _ = _download_bytes_http(
        f"{base_url}DASHPlaylist.mpd",
        max_bytes=2 * 1024 * 1024,
        accept="application/dash+xml,application/xml,text/xml,*/*",
    )
    v_url, a_url = _parse_dash_mpd(mpd_bytes, base_url)
    if not v_url:
        raise ValueError("no video stream in DASHPlaylist.mpd")
    v_bytes, _ = _download_bytes_http(v_url, accept="video/mp4,video/*,*/*")
    if not v_bytes:
        raise ValueError("empty video stream")
    if a_url:
        try:
            a_bytes, _ = _download_bytes_http(a_url, accept="audio/mp4,audio/*,*/*")
        except ValueError:
            a_bytes = b""
        if a_bytes:
            return _mux_video_audio(v_bytes, a_bytes, dest_path)
    write_bytes(dest_path, v_bytes)
    return dest_path


def _download_with_ytdlp(url, dest_base):
    """Fallback video download via yt-dlp CLI."""
    ytdlp = _find_tool("yt-dlp")
    if not ytdlp:
        raise ValueError("yt-dlp not found")
    ffmpeg = _find_tool("ffmpeg")
    dest_base.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_base.parent) as tmp_dir:
        tmp = Path(tmp_dir)
        out_tmpl = str(tmp / "video.%(ext)s")
        cmd = [
            ytdlp,
            "--no-playlist",
            "--no-warnings",
            "--merge-output-format",
            "mp4",
            "-f",
            "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "-o",
            out_tmpl,
        ]
        if ffmpeg:
            cmd.extend(["--ffmpeg-location", ffmpeg])
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "yt-dlp failed").strip().splitlines()
            raise ValueError(detail[-1] if detail else "yt-dlp failed")
        files = [p for p in tmp.iterdir() if p.is_file() and p.stat().st_size > 0]
        if not files:
            raise ValueError("yt-dlp produced no output")
        chosen = files[0]
        ext = chosen.suffix.lower() if chosen.suffix.lower() in VIDEO_EXTENSIONS else ".mp4"
        final_dest = dest_base.with_suffix(ext)
        os.replace(chosen, final_dest)
        return final_dest


def _video_ext(url, content_type):
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in VIDEO_MIME_TO_EXT:
        return VIDEO_MIME_TO_EXT[mime]
    if mime and not mime.startswith("video/") and mime != "application/octet-stream":
        return None
    ext = PurePosixPath(urlsplit(url).path).suffix.lower()
    if ext == ".gifv":
        return ".mp4"
    if ext in VIDEO_EXTENSIONS:
        return ext
    return ".mp4" if mime.startswith("video/") else None


def download_video_http(video_url, dest_base, *, permalink=""):
    """Download a video for video_url into dest_base.<ext> and return the saved Path."""
    vid = _vreddit_id(video_url)
    if vid:
        try:
            return _download_vreddit_dash(vid, dest_base.with_suffix(".mp4"))
        except Exception as dash_err:
            target = permalink or video_url
            try:
                return _download_with_ytdlp(target, dest_base)
            except Exception as ytdlp_err:
                raise ValueError(f"DASH ({dash_err}); yt-dlp ({ytdlp_err})") from dash_err

    fetch_url = video_url
    parts = urlsplit(video_url)
    if PurePosixPath(parts.path).suffix.lower() == ".gifv":
        fetch_url = urlunsplit((parts.scheme, parts.netloc, parts.path[:-5] + ".mp4", parts.query, ""))

    ext_hint = PurePosixPath(urlsplit(fetch_url).path).suffix.lower()
    if ext_hint in VIDEO_EXTENSIONS or (parts.hostname or "").lower() == "packaged-media.redd.it":
        data, content_type = _download_bytes_http(fetch_url, accept="video/*,*/*;q=0.8")
        ext = _video_ext(fetch_url, content_type)
        if not ext or not data:
            raise ValueError(f"not a video ({content_type or 'empty'})")
        dest = dest_base.with_suffix(ext)
        write_bytes(dest, data)
        return dest

    return _download_with_ytdlp(permalink or video_url, dest_base)


def download_post_video(root, snap, *, fetcher=None, item=None):
    """Download the video for snap and update snap['video'].

    Returns True if snap was modified.
    """
    if not snap:
        return False
    if local_video_path(root, snap) is not None:
        return False
    video_url = _desired_video_for_snap(root, snap, item=item)
    if not video_url:
        return False

    dest_base = media_path(root, snap["id"], snap.get("sub"), ".mp4").with_suffix("")
    fetch = fetcher or download_video_http
    try:
        saved_path = fetch(video_url, dest_base, permalink=snap.get("permalink") or "")
    except BrowserClosed:
        raise
    except Exception as error:
        snap["video_error"] = str(error)
        print(f"  Could not save video for {snap['id']} ({error}): {video_url}", flush=True)
        return True

    if not saved_path or not Path(saved_path).is_file():
        snap["video_error"] = "video file missing after download"
        return True
    rel = Path(saved_path).relative_to(root).as_posix()
    snap["video"] = rel
    snap.pop("video_error", None)
    print(f"  Saved video -> {rel}", flush=True)
    return True


def dedupe_media(root, catalog):
    """Remove duplicate preview/original local media entries and renumber remaining files."""
    posts_updated = 0
    files_removed = 0
    for row in iter_threads(catalog, root):
        snap = row["snap"]
        if not snap:
            continue
        pid = row["pid"]
        permalink = snap.get("permalink") or thread_permalink(snap.get("sub"), pid, "")
        outbound = external_link(snap.get("url") or "", permalink)
        orig_images = snap.get("images") or []
        norm_images = normalize_image_entries(orig_images, outbound)
        snap_changed = norm_images != orig_images
        if norm_images:
            snap["images"] = norm_images

        existing = local_media_items(root, snap)
        if not existing:
            if snap_changed:
                write_json(data_path(root, pid), snap)
                render_thread(root, snap, set(row["item"].get("comments") or []))
                posts_updated += 1
            continue

        order = []
        by_key = {}
        for item in existing:
            url = item.get("url") or ""
            key = _image_stem(url) if url else item["rel"]
            cap = (item.get("caption") or "").strip()
            if key not in by_key:
                order.append(key)
                by_key[key] = dict(item, caption=cap)
            else:
                prev = by_key[key]
                if _image_priority(url) > _image_priority(prev.get("url") or ""):
                    merged_cap = cap or prev.get("caption") or ""
                    by_key[key] = dict(item, caption=merged_cap)
                elif not prev.get("caption") and cap:
                    prev["caption"] = cap

        kept = [by_key[k] for k in order]
        if is_image_url(outbound):
            out_stem = _image_stem(outbound)
            if any(m.get("url") and _image_stem(m["url"]) == out_stem for m in kept):
                kept = [
                    m for m in kept
                    if (urlsplit(m.get("url") or "").hostname or "").lower() != "external-preview.redd.it"
                ]

        kept_paths = {m["path"] for m in kept}
        for item in existing:
            if item["path"] not in kept_paths and item["path"].exists():
                item["path"].unlink()
                files_removed += 1

        multi = len(kept) > 1
        staged = []
        new_media_items = []
        needs_rename = len(kept) != len(existing)
        targets = []
        for idx, item in enumerate(kept, start=1):
            ext = item["path"].suffix.lower() or _image_ext(item.get("url") or "", "") or ".jpg"
            target = media_path(root, pid, snap.get("sub"), ext, index=idx if multi else None)
            targets.append((idx, item, target, ext))
            if item["path"] != target:
                needs_rename = True

        if needs_rename:
            for idx, item, target, ext in targets:
                src = item["path"]
                if src != target:
                    tmp = target.with_name(f".dedupe_{pid}_{idx}{ext}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, tmp)
                    staged.append((tmp, target))
            for tmp, target in staged:
                os.replace(tmp, target)
            for idx, item, target, _ext in targets:
                rel = target.relative_to(root).as_posix()
                new_media_items.append({"path": rel, "url": item.get("url") or "", "caption": item.get("caption") or ""})
            snap["media_items"] = new_media_items
            snap["media"] = new_media_items[0]["path"]
            snap_changed = True

        if snap_changed:
            write_json(data_path(root, pid), snap)
            render_thread(root, snap, set(row["item"].get("comments") or []))
            posts_updated += 1
    if posts_updated or files_removed:
        print(
            f"Deduplicated media across {posts_updated} {'thread' if posts_updated == 1 else 'threads'} "
            f"({files_removed} duplicate {'file' if files_removed == 1 else 'files'} removed).",
            flush=True,
        )
    return posts_updated, files_removed


def backfill_media(root, catalog, *, fetcher=None, video_fetcher=None, clock=None, delay=DEFAULT_EXPAND_DELAY, refresh=False, limit=None):
    """Download missing post images, carousels, and videos for previously saved threads."""
    dedupe_media(root, catalog)
    candidates = []
    for row in iter_threads(catalog, root):
        snap = row["snap"]
        if not snap:
            continue
        desired_images = _desired_images_for_snap(root, snap, item=row["item"])
        existing_images = local_media_items(root, snap)
        need_images = bool(desired_images and len(existing_images) < len(desired_images))
        if need_images and not refresh and snap.get("media_error"):
            need_images = False
        desired_video = _desired_video_for_snap(root, snap, item=row["item"])
        need_video = bool(desired_video and local_video_path(root, snap) is None)
        if need_video and not refresh and snap.get("video_error"):
            need_video = False
        if not need_images and not need_video:
            continue
        candidates.append((row, snap, desired_images if need_images else [], need_video))
    if not candidates:
        return 0
    total = len(candidates) if limit is None else min(len(candidates), limit)
    print(
        f"Checking {total} previously saved {'post' if total == 1 else 'posts'} for local media backup.",
        flush=True,
    )
    saved = 0
    for idx, (row, snap, desired, need_video) in enumerate(candidates[:total]):
        if idx and clock:
            clock(delay)
        parts = []
        if desired:
            parts.append(f"{len(desired)} images" if len(desired) > 1 else "1 image")
        if need_video:
            parts.append("1 video")
        print(f"  [media {idx + 1}/{total}] {row['pid']} ({', '.join(parts)})", flush=True)
        before_imgs = len(local_media_items(root, snap))
        had_video = local_video_path(root, snap) is not None
        changed = False
        if desired:
            changed = download_post_image(
                root,
                snap,
                fetcher=fetcher,
                item=row["item"],
                clock=clock,
                delay=delay,
            ) or changed
        if need_video:
            changed = download_post_video(
                root,
                snap,
                fetcher=video_fetcher,
                item=row["item"],
            ) or changed
        if changed:
            write_json(data_path(root, row["pid"]), snap)
            render_thread(root, snap, set(row["item"].get("comments") or []))
            after_imgs = len(local_media_items(root, snap))
            if after_imgs > before_imgs:
                saved += after_imgs - before_imgs
            if not had_video and local_video_path(root, snap) is not None:
                saved += 1
    print(f"Saved {saved} media {'item' if saved == 1 else 'items'} for previously saved posts.", flush=True)
    return saved


def _is_deleted_title(title):
    low = (title or "").strip().lower()
    return (
        not low
        or low in DELETED_POST_TITLES
        or "removed by moderator" in low
        or "deleted by user" in low
        or "removed by reddit" in low
        or bool(re.fullmatch(r"thread [0-9a-z]+", low))
    )


def _is_deleted_author(author):
    low = (author or "").strip().lower()
    return not low or low in DELETED_AUTHORS


def _is_deleted_body(body):
    low = (body or "").strip().lower()
    return low in REMOVED or low in {"[deleted by user]", "[removed by moderator]"}


def _is_placeholder_slug(slug):
    clean = unquote(slug or "").strip().lower().replace("_", " ")
    return clean in {s.replace("_", " ") for s in PLACEHOLDER_PERMALINK_SLUGS}


def _is_placeholder_permalink(url):
    raw = (url or "").strip()
    if not raw:
        return True
    try:
        match = THREAD.fullmatch(urlsplit(raw).path)
    except ValueError:
        return False
    if not match or not match.group(3):
        return True
    return _is_placeholder_slug(match.group(3))


def _page_has_removed_banner(root, pid, sub_candidates):
    raw_path = find_saved_page(root, pid, sub_candidates)
    if raw_path is None:
        return False
    html = raw_path.read_text(encoding="utf-8", errors="replace")
    post_section = html.split("<shreddit-comment", 1)[0].split('<div class="commentarea', 1)[0]
    return bool(
        re.search(
            r'slot=["\'](?:post-)?removed-banner["\']|slot=["\'](?:post-)?deleted-banner["\']',
            post_section,
            re.I,
        )
    )


def _post_missing_fields(root, snap, item=None):
    """Return list of missing or deleted/removed post field categories for snap."""
    if not snap:
        return ["title", "author", "body", "url", "images"]
    missing = []
    if _is_deleted_title(snap.get("title")):
        missing.append("title")
    if _is_deleted_author(snap.get("author")):
        missing.append("author")
    body = (snap.get("body") or "").strip()
    removed_banner = False
    if not body:
        removed_banner = _page_has_removed_banner(root, snap.get("id") or "", [snap.get("sub"), (item or {}).get("sub")])
    if snap.get("removed") or _is_deleted_body(body) or (not body and removed_banner):
        missing.append("body")
    if not (snap.get("url") or "").strip() and not (snap.get("images") or []) and not local_media_items(root, snap):
        if not body or removed_banner or "title" in missing or "author" in missing:
            missing.append("media")
    return missing


def _post_needs_undelete(root, snap, item=None, *, pid="", errors=None, refresh=False):
    pid = pid or (snap or {}).get("id") or ""
    if snap is None:
        return bool(errors and pid and errors.get(pid) == "not found")
    if not refresh and (snap.get("undelete_checked") or snap.get("recovered")):
        return False
    return bool(_post_missing_fields(root, snap, item))


def _format_recovered_label(recovered):
    if not isinstance(recovered, dict):
        return ""
    sources = [str(s).strip() for s in (recovered.get("sources") or []) if str(s).strip()]
    if not sources:
        return ""
    return f"Recovered via {' + '.join(sources)}"


def _preserve_recovered_fields(snap, existing):
    """Keep previously undeleted post fields when rebuilding or refreshing a deleted page."""
    if not existing:
        return snap
    if existing.get("undelete_checked") and not snap.get("undelete_checked"):
        snap["undelete_checked"] = existing["undelete_checked"]
    rec = existing.get("recovered")
    if not isinstance(rec, dict) or not rec.get("sources"):
        return snap
    kept_fields = []
    if _is_deleted_title(snap.get("title")) and not _is_deleted_title(existing.get("title")):
        snap["title"] = existing["title"]
        kept_fields.append("title")
    if _is_deleted_author(snap.get("author")) and not _is_deleted_author(existing.get("author")):
        snap["author"] = existing["author"]
        kept_fields.append("author")
    cur_body = (snap.get("body") or "").strip()
    ex_body = (existing.get("body") or "").strip()
    if (not cur_body or _is_deleted_body(cur_body) or snap.get("removed")) and ex_body and not _is_deleted_body(ex_body):
        snap["body"] = ex_body
        snap["removed"] = False
        kept_fields.append("body")
    if not (snap.get("url") or "").strip() and (existing.get("url") or "").strip():
        snap["url"] = existing["url"]
        kept_fields.append("url")
    if not (snap.get("images") or []) and (existing.get("images") or []):
        snap["images"] = existing["images"]
        kept_fields.append("images")
    if _is_placeholder_permalink(snap.get("permalink")) and not _is_placeholder_permalink(existing.get("permalink")):
        snap["permalink"] = existing["permalink"]
    if kept_fields or existing.get("source") == "undelete":
        snap["recovered"] = rec
        if kept_fields and snap.get("removed"):
            snap["removed"] = False
    return snap


def _fetch_json_http(url, *, timeout=UNDELETE_TIMEOUT_SECONDS):
    """Fetch JSON from a public HTTP archive endpoint."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; RedditArchive/1.0)",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        raise ValueError(f"HTTP {err.code}") from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise ValueError(f"network error: {reason}") from err
    try:
        return json.loads(raw)
    except json.JSONDecodeError as err:
        raise ValueError(f"invalid JSON: {err}") from err


def _extract_recovered_submission(raw_post, pid):
    """Normalize a raw Arctic Shift or PullPush submission dict into candidate post fields."""
    if not isinstance(raw_post, dict):
        return None, {}
    title = html_unescape(str(raw_post.get("title") or "")).strip()
    if _is_deleted_title(title):
        title = ""
    author = html_unescape(str(raw_post.get("author") or "")).strip()
    if _is_deleted_author(author):
        author = ""
    body = _clean_body(html_unescape(str(raw_post.get("selftext") or "")))
    if _is_deleted_body(body):
        body = ""
    sub = str(raw_post.get("subreddit") or "").removeprefix("r/").strip()
    created = parse_time(raw_post.get("created_utc") or raw_post.get("created"))
    raw_permalink = str(raw_post.get("permalink") or "").strip()
    if raw_permalink.startswith("/"):
        raw_permalink = f"https://www.reddit.com{raw_permalink}"
    if _is_placeholder_permalink(raw_permalink):
        raw_permalink = ""
    raw_url = html_unescape(str(raw_post.get("url_overridden_by_dest") or raw_post.get("url") or "")).strip()
    outbound = external_link(raw_url, raw_permalink or thread_permalink(sub, pid, ""))
    if raw_post.get("is_self") and is_reddit_url(outbound):
        outbound = ""

    raw_images = []
    fallback_urls = {}
    gallery_items = ((raw_post.get("gallery_data") or {}).get("items") or []) if isinstance(raw_post.get("gallery_data"), dict) else []
    media_meta = raw_post.get("media_metadata") if isinstance(raw_post.get("media_metadata"), dict) else {}
    for gitem in gallery_items:
        if not isinstance(gitem, dict):
            continue
        mid = str(gitem.get("media_id") or "").strip()
        if not mid:
            continue
        meta = media_meta.get(mid) or {}
        if not isinstance(meta, dict):
            continue
        source_info = meta.get("s") or {}
        if not isinstance(source_info, dict):
            continue
        mime = str(meta.get("m") or "").split(";", 1)[0].strip().lower()
        ext = IMAGE_MIME_TO_EXT.get(mime, "")
        src_url = html_unescape(str(source_info.get("gif") or source_info.get("u") or "")).strip()
        caption = html_unescape(str(gitem.get("caption") or "")).strip()
        chosen_url = ""
        if source_info.get("gif") and is_image_url(src_url):
            chosen_url = src_url
        elif ext and src_url:
            direct = f"https://i.redd.it/{mid}{ext}"
            if is_image_url(direct):
                chosen_url = direct
                if is_image_url(src_url) and src_url != direct:
                    fallback_urls[direct] = src_url
        if not chosen_url and is_image_url(src_url):
            chosen_url = src_url
        if chosen_url:
            raw_images.append({"url": chosen_url, "caption": caption})

    if not raw_images and not is_image_url(outbound) and raw_post.get("post_hint") == "image":
        preview_imgs = ((raw_post.get("preview") or {}).get("images") or []) if isinstance(raw_post.get("preview"), dict) else []
        if preview_imgs and isinstance(preview_imgs[0], dict):
            src_url = html_unescape(str(((preview_imgs[0].get("source") or {}).get("url") or ""))).strip()
            if is_image_url(src_url):
                raw_images.append({"url": src_url, "caption": ""})

    images = normalize_image_entries(raw_images, outbound)
    candidate = {
        "title": title,
        "author": author,
        "body": body,
        "sub": sub,
        "created": created,
        "permalink": raw_permalink,
        "url": outbound,
        "images": images,
    }
    return candidate, fallback_urls


def _merge_submission_candidates(records, pid):
    """Combine multiple historical archive records (e.g., from PullPush) into the richest candidate."""
    extracted = []
    merged_fallbacks = {}
    for raw in records or []:
        cand, fbs = _extract_recovered_submission(raw, pid)
        if cand:
            extracted.append(cand)
            merged_fallbacks.update(fbs)
    if not extracted:
        return None, {}
    extracted.sort(
        key=lambda c: (
            bool(c["title"]),
            bool(c["author"]),
            bool(c["body"]),
            len(c["images"]),
            bool(c["url"]),
            bool(c["permalink"]),
        ),
        reverse=True,
    )
    best = dict(extracted[0])
    for other in extracted[1:]:
        for key in ("title", "author", "body", "sub", "permalink", "url"):
            if not best.get(key) and other.get(key):
                best[key] = other[key]
        if best.get("created") is None and other.get("created") is not None:
            best["created"] = other["created"]
        if not best.get("images") and other.get("images"):
            best["images"] = other["images"]
    if best.get("images") or best.get("url"):
        best["images"] = normalize_image_entries(best.get("images") or [], best.get("url") or "")
    return best, merged_fallbacks


def _fetch_archive_submissions(
    pids,
    *,
    base_url,
    batch_size,
    json_fetcher=None,
    clock=None,
    delay=DEFAULT_EXPAND_DELAY,
    source_label="Arctic Shift",
):
    """Fetch submissions in batches from an archive API. Returns (by_id_dict, all_batches_ok)."""
    fetch = json_fetcher or _fetch_json_http
    grouped = defaultdict(list)
    all_ok = True
    for idx in range(0, len(pids), batch_size):
        if idx and clock:
            clock(delay)
        batch = pids[idx : idx + batch_size]
        query = urlencode({"ids": ",".join(batch)})
        url = f"{base_url}?{query}"
        payload = None
        last_err = None
        for attempt in range(2):
            try:
                payload = fetch(url)
                last_err = None
                break
            except Exception as err:
                last_err = err
                msg = str(err)
                if msg.startswith(("HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404")):
                    break
                if attempt == 0 and clock:
                    clock(max(delay, 2))
        if last_err is not None or not isinstance(payload, dict):
            all_ok = False
            print(f"  Warning: {source_label} request failed ({last_err or 'unexpected payload'}).", flush=True)
            continue
        items = payload.get("data")
        if not isinstance(items, list):
            all_ok = False
            print(f"  Warning: {source_label} returned no data list.", flush=True)
            continue
        for record in items:
            if not isinstance(record, dict):
                continue
            rid = str(record.get("id") or "").lower().removeprefix("t3_")
            if ID.fullmatch(rid):
                grouped[rid].append(record)
    candidates = {}
    fallbacks = {}
    for pid, recs in grouped.items():
        cand, fbs = _merge_submission_candidates(recs, pid)
        if cand:
            candidates[pid] = cand
            fallbacks.update(fbs)
    return candidates, fallbacks, all_ok


def _apply_recovered_post(root, snap, item, candidate, source_name):
    """Merge non-empty recovered fields into snap. Returns (fields_added, new_media_needed)."""
    added = []
    if _is_deleted_title(snap.get("title")) and candidate.get("title"):
        snap["title"] = candidate["title"]
        added.append("title")
    if _is_deleted_author(snap.get("author")) and candidate.get("author"):
        snap["author"] = candidate["author"]
        added.append("author")
    cur_body = (snap.get("body") or "").strip()
    if (not cur_body or _is_deleted_body(cur_body) or snap.get("removed")) and candidate.get("body"):
        snap["body"] = candidate["body"]
        snap["removed"] = False
        added.append("body")
    if not (snap.get("url") or "").strip() and candidate.get("url"):
        snap["url"] = candidate["url"]
        added.append("url")
    new_media_needed = False
    if not (snap.get("images") or []) and not local_media_items(root, snap) and candidate.get("images"):
        snap["images"] = candidate["images"]
        added.append("images")
        new_media_needed = True
    if snap.get("created") is None and candidate.get("created") is not None:
        snap["created"] = candidate["created"]
    if (not snap.get("sub") or snap.get("sub") == "Unknown") and candidate.get("sub"):
        snap["sub"] = candidate["sub"]
    if _is_placeholder_permalink(snap.get("permalink")) and candidate.get("permalink"):
        snap["permalink"] = candidate["permalink"]
    if added:
        if snap.get("removed") and (snap.get("body") or snap.get("images") or snap.get("url")):
            snap["removed"] = False
        prev = snap.get("recovered") if isinstance(snap.get("recovered"), dict) else {}
        sources = list(prev.get("sources") or [])
        if source_name not in sources:
            sources.append(source_name)
        fields = list(prev.get("fields") or [])
        for field in added:
            if field not in fields:
                fields.append(field)
        snap["recovered"] = {
            "sources": sources,
            "fields": fields,
            "at": time.time(),
        }
        if item is not None:
            if candidate.get("title") and (_is_deleted_title(item.get("label")) or not item.get("label")):
                item["label"] = candidate["title"]
            if candidate.get("permalink") and _is_placeholder_permalink(item.get("permalink")):
                item["permalink"] = candidate["permalink"]
            if item.get("sub") in {None, "", "Unknown"} and candidate.get("sub"):
                item["sub"] = candidate["sub"]
    return added, new_media_needed


def undelete_posts(
    root,
    catalog,
    errors,
    *,
    json_fetcher=None,
    image_fetcher=None,
    clock=None,
    delay=DEFAULT_EXPAND_DELAY,
    refresh=False,
    limit=None,
):
    """Recover missing post fields and images for deleted/removed posts via Arctic Shift and PullPush."""
    candidates = []
    for row in iter_threads(catalog, root):
        snap = row["snap"]
        if _post_needs_undelete(root, snap, row["item"], pid=row["pid"], errors=errors, refresh=refresh):
            candidates.append(row)
    if not candidates:
        print("No deleted or removed posts need recovery.", flush=True)
        return 0
    total = len(candidates) if limit is None else min(len(candidates), limit)
    target_rows = candidates[:total]
    target_pids = [row["pid"] for row in target_rows]
    print(
        f"Checking {total} deleted/removed {'post' if total == 1 else 'posts'} via Arctic Shift (with PullPush fallback).",
        flush=True,
    )

    as_data, as_fallbacks, as_ok = _fetch_archive_submissions(
        target_pids,
        base_url=ARCTIC_SHIFT_POSTS_URL,
        batch_size=ARCTIC_SHIFT_BATCH_SIZE,
        json_fetcher=json_fetcher,
        clock=clock,
        delay=delay,
        source_label="Arctic Shift",
    )

    all_fallbacks = dict(as_fallbacks)
    base_img_fetch = image_fetcher or download_image_http

    def wrapped_image_fetcher(url):
        try:
            return base_img_fetch(url)
        except Exception:
            alt = all_fallbacks.get(url)
            if alt and alt != url:
                return base_img_fetch(alt)
            raise

    # Determine which rows still have missing post fields after inspecting Arctic Shift.
    working = {}
    pullpush_pids = []
    for row in target_rows:
        pid = row["pid"]
        item = row["item"]
        existing = row["snap"]
        created_new = existing is None
        if existing is not None:
            snap = json.loads(json.dumps(existing))
        else:
            sub = row["sub"] or "Unknown"
            now_ts = time.time()
            added_ts = item.get("added") if isinstance(item.get("added"), (int, float)) else now_ts
            snap = {
                "id": pid,
                "title": "",
                "body": "",
                "author": "",
                "sub": sub,
                "created": None,
                "captured": now_ts,
                "added": added_ts,
                "source": "undelete",
                "complete": False,
                "own_post": bool((catalog.get("own") or {}).get(pid, {}).get("post")),
                "url": "",
                "images": [],
                "removed": False,
                "comments": [],
                "permalink": row["permalink"],
                "expansions": 0,
                "capped": False,
            }
        added_as = []
        media_needed = False
        if pid in as_data:
            added_as, media_needed = _apply_recovered_post(root, snap, item, as_data[pid], "Arctic Shift")
        still_missing = _post_missing_fields(root, snap, item)
        # Query PullPush when Arctic Shift missed the post or left fields unresolved.
        if pid not in as_data or still_missing:
            pullpush_pids.append(pid)
        working[pid] = {
            "row": row,
            "snap": snap,
            "created_new": created_new,
            "added": list(added_as),
            "media_needed": media_needed,
            "old_sub": (existing or {}).get("sub") or row["sub"],
        }

    pp_data = {}
    pp_ok = True
    if pullpush_pids:
        pp_data, pp_fallbacks, pp_ok = _fetch_archive_submissions(
            pullpush_pids,
            base_url=PULLPUSH_POSTS_URL,
            batch_size=PULLPUSH_BATCH_SIZE,
            json_fetcher=json_fetcher,
            clock=clock,
            delay=delay,
            source_label="PullPush",
        )
        all_fallbacks.update(pp_fallbacks)

    recovered_posts = 0
    downloaded_images = 0
    catalog_changed = False
    errors_changed = False
    need_pp_set = set(pullpush_pids)

    try:
        for idx, row in enumerate(target_rows, start=1):
            pid = row["pid"]
            state = working[pid]
            snap = state["snap"]
            item = row["item"]
            added = state["added"]
            media_needed = state["media_needed"]
            if pid in pp_data:
                added_pp, media_pp = _apply_recovered_post(root, snap, item, pp_data[pid], "PullPush")
                for field in added_pp:
                    if field not in added:
                        added.append(field)
                media_needed = media_needed or media_pp

            if added:
                if not snap.get("title"):
                    snap["title"] = item.get("label") or f"Thread {pid}"
                if state["created_new"]:
                    snap = merge_own_comments(snap, (catalog.get("own") or {}).get(pid), pid)
                    if errors.pop(pid, None) is not None:
                        errors_changed = True
                if state["old_sub"] and sub_folder(state["old_sub"]) != sub_folder(snap.get("sub")):
                    html_path(root, pid, state["old_sub"]).unlink(missing_ok=True)
                before_imgs = len(local_media_items(root, snap))
                if media_needed:
                    download_post_image(
                        root,
                        snap,
                        fetcher=wrapped_image_fetcher,
                        item=item,
                        clock=clock,
                        delay=delay,
                    )
                    download_post_video(root, snap, item=item)
                after_imgs = len(local_media_items(root, snap))
                if after_imgs > before_imgs:
                    downloaded_images += after_imgs - before_imgs
                snap["undelete_checked"] = time.time()
                write_json(data_path(root, pid), snap)
                render_thread(root, snap, set(item.get("comments") or []))
                recovered_posts += 1
                catalog_changed = True
                label = _format_recovered_label(snap.get("recovered"))
                print(f"  [{idx}/{total}] {pid}: {label} ({', '.join(added)})", flush=True)
            elif not state["created_new"]:
                checked_cleanly = as_ok and (pid not in need_pp_set or pp_ok)
                if checked_cleanly:
                    snap["undelete_checked"] = time.time()
                    write_json(data_path(root, pid), snap)
    finally:
        if catalog_changed:
            write_json(root / "inventory.json", catalog)
        if errors_changed:
            write_json(root / "errors.json", errors)
    print(
        f"Recovered {recovered_posts} {'post' if recovered_posts == 1 else 'posts'}"
        f"{f' and saved {downloaded_images} image' if downloaded_images == 1 else (f' and saved {downloaded_images} images' if downloaded_images else '')}.",
        flush=True,
    )
    return recovered_posts


def parse_saved_row(kind, row):
    url = column(row, "permalink", "url")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.netloc and host not in REDDIT_HOSTS:
        raise ValueError("Unrecognized permalink host")
    if parts.scheme and parts.scheme not in {"http", "https"}:
        raise ValueError("Unrecognized permalink scheme")
    given = column(row, "id").lower()
    given = given.removeprefix("t3_" if kind == "post" else "t1_")
    match = THREAD.fullmatch(parts.path)
    if match is None and host == "redd.it":
        short = SHORT.fullmatch(parts.path)
        if short and kind == "post":
            pid = (short.group(1) or given).lower()
            if given and pid != given:
                raise ValueError("Post ID and permalink disagree")
            if not ID.fullmatch(pid):
                raise ValueError("Missing or unrecognized post/comment ID")
            return pid, "", "Unknown", "", url.split("#", 1)[0]
    sub, pid, slug, cid = match.groups() if match else (None, None, None, None)
    if sub and parts.path.lower().startswith(("/user/", "/u/")) and not sub.lower().startswith("u_"):
        sub = f"u_{sub}"
    if kind == "post":
        if pid and given and pid.lower() != given:
            raise ValueError("Post ID and permalink disagree")
        pid = (pid or given).lower()
        cid = ""
    else:
        if cid and given and cid.lower() != given:
            raise ValueError("Comment ID and permalink disagree")
        cid = (cid or given).lower()
        pid = (pid or "").lower()
    if not ID.fullmatch(pid or "") or (kind == "comment" and not ID.fullmatch(cid or "")):
        raise ValueError("Missing or unrecognized post/comment ID")
    label = (slug or "").replace("_", " ").strip()
    return pid, cid, (sub or "Unknown"), label, url.split("#", 1)[0]


def normalize_parent(parent, pid):
    text = (parent or "").strip().lower()
    if not text or text in {pid, f"t3_{pid}"}:
        return f"t3_{pid}"
    if text.startswith("t1_") and ID.fullmatch(text[3:]):
        return text
    if text.startswith("t3_") and ID.fullmatch(text[3:]):
        return text
    if ID.fullmatch(text):
        return f"t1_{text}"
    return f"t3_{pid}"


def order_export_comments(comments, pid):
    children = defaultdict(list)
    ids = {item["id"] for item in comments}
    roots = []
    for item in comments:
        parent = item.get("parent") or ""
        parent_id = parent[3:] if parent.startswith("t1_") else ""
        if parent_id and parent_id in ids:
            children[parent_id].append(item)
        else:
            roots.append(item)
    ordered = []

    def walk(nodes, depth):
        for node in nodes:
            copy = dict(node)
            copy["depth"] = depth
            ordered.append(copy)
            walk(children.get(node["id"], []), depth + 1)

    walk(roots, 0)
    return ordered


def resolve_source(source):
    source = source.expanduser()
    if not source.exists():
        raise ValueError(f"Path does not exist: {source}")
    if source.is_dir():
        return source
    if source.is_file() and source.name.lower() in KNOWN:
        return source.parent
    if source.is_file() and zipfile.is_zipfile(source):
        return source
    raise ValueError(
        "Pass the Reddit export ZIP, or a folder that contains "
        "saved_posts.csv and saved_comments.csv. The file stays where it is."
    )


def _find_csv_entries(folder):
    """Find known export CSVs in folder: check direct children first, then up to 2 levels deep."""
    direct = []
    for path in folder.iterdir():
        if path.is_file() and path.name.lower() in KNOWN:
            direct.append((path.name.lower(), path))
    if direct:
        return direct
    nested = []
    for child in folder.iterdir():
        if not child.is_dir() or child.name == "__MACOSX" or child.name.startswith("."):
            continue
        for sub in child.iterdir():
            if sub.is_file() and sub.name.lower() in KNOWN:
                nested.append((sub.name.lower(), sub))
            elif sub.is_dir() and sub.name != "__MACOSX" and not sub.name.startswith("."):
                for leaf in sub.iterdir():
                    if leaf.is_file() and leaf.name.lower() in KNOWN:
                        nested.append((leaf.name.lower(), leaf))
    return nested


@contextmanager
def open_tables(source):
    source = resolve_source(source)
    if source.is_file():
        with zipfile.ZipFile(source) as archive:
            entries = []
            for name in archive.namelist():
                parts = PurePosixPath(name).parts
                if name.endswith("/") or "__MACOSX" in parts:
                    continue
                base = PurePosixPath(name).name.lower()
                if base in KNOWN:
                    entries.append((base, name))
            bases = [base for base, _ in entries]
            if len(bases) != len(set(bases)):
                raise ValueError("The export contains more than one copy of the same CSV.")
            yield [(base, lambda name=name: archive.open(name)) for base, name in entries]
        return
    entries = _find_csv_entries(source)
    bases = [base for base, _ in entries]
    if len(bases) != len(set(bases)):
        raise ValueError("That folder contains more than one copy of the same CSV.")
    yield [(base, lambda path=path: path.open("rb")) for base, path in entries]


def remember_thread(catalog, pid, sub, label, permalink, *, added=None):
    item = catalog["threads"].setdefault(
        pid,
        {
            "post": False,
            "comments": [],
            "comment_permalinks": {},
            "sub": sub or "Unknown",
            "label": label or "",
            "permalink": permalink,
            "added": float(added) if added is not None else time.time(),
        },
    )
    if item.get("sub") in {None, "", "Unknown"} and sub and sub != "Unknown":
        item["sub"] = sub
    if not item.get("label") and label:
        item["label"] = label
    if not item.get("permalink"):
        item["permalink"] = permalink
    item.setdefault("comments", [])
    item.setdefault("comment_permalinks", {})
    item.setdefault("post", False)
    return item


def inventory(root, source, *, allow_missing=False):
    dest = root / "inventory.json"
    catalog = read_json(dest, {"threads": {}, "rejected": [], "own": {}})
    catalog.setdefault("threads", {})
    catalog.setdefault("rejected", [])
    catalog.setdefault("own", {})
    if source is None:
        if not dest.exists():
            if allow_missing:
                return catalog
            raise ValueError(
                "No inventory.json found. Run with --scrape-saved (or --scrape-saved --browse) "
                "to scrape https://www.reddit.com/user/<user>/saved/ in Firefox, or pass a "
                "Reddit export ZIP/folder as an alternative for large saved lists."
            )
        return catalog
    rejected = []
    own_posts = []
    own_comments = []
    import_base = time.time()
    import_idx = 0
    with open_tables(source) as tables:
        names = [name for name, _ in tables]
        if not any(name in SAVED_KINDS for name in names):
            raise ValueError(
                "No saved_posts.csv or saved_comments.csv in that ZIP or folder. "
                "Point the command at the export where it already is. Do not upload it."
            )
        for name, opener in tables:
            with opener() as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                rows = csv.DictReader(handle)
                fields = {field.lower().strip() for field in (rows.fieldnames or []) if field}
                if name in SAVED_KINDS and "permalink" not in fields and "url" not in fields:
                    raise ValueError(f"{name} is missing the permalink column.")
                for row in rows:
                    kind = KNOWN[name]
                    if kind in {"post", "comment"}:
                        try:
                            pid, cid, sub, label, permalink = parse_saved_row(kind, row)
                        except ValueError as error:
                            rejected.append([name, rows.line_num, column(row, "id"), column(row, "permalink"), str(error)])
                            continue
                        link = thread_permalink(sub, pid, label)
                        item = remember_thread(catalog, pid, sub, label, link, added=import_base - import_idx * 0.001)
                        import_idx += 1
                        if cid:
                            if cid not in item["comments"]:
                                item["comments"].append(cid)
                            item["comment_permalinks"][cid] = permalink
                        else:
                            item["post"] = True
                            item["permalink"] = link
                    else:
                        try:
                            placed = place_own_row(kind, row)
                        except ValueError as error:
                            rejected.append([name, rows.line_num, column(row, "id"), column(row, "permalink"), str(error)])
                            continue
                        if placed is None:
                            continue
                        if kind == "own_post":
                            own_posts.append(placed)
                        else:
                            own_comments.append(placed)
        for name in sorted(set(SAVED_KINDS) - set(names)):
            print(f"{name} was absent from this import.", flush=True)
    saved_ids = set(catalog["threads"])
    own = catalog["own"]
    for post in own_posts:
        if post["id"] not in saved_ids:
            continue
        own.setdefault(post["id"], {"post": None, "comments": []})
        own[post["id"]]["post"] = {key: value for key, value in post.items() if key != "ip"}
        item = catalog["threads"][post["id"]]
        if item.get("sub") in {None, "", "Unknown"} and post.get("sub"):
            item["sub"] = post["sub"]
    seen_own_comments = {
        pid: {existing["id"] for existing in (bucket.get("comments") or [])}
        for pid, bucket in own.items()
    }
    for comment in own_comments:
        pid = comment["thread"]
        if pid not in saved_ids:
            continue
        bucket = own.setdefault(pid, {"post": None, "comments": []})
        bucket.setdefault("comments", [])
        seen = seen_own_comments.setdefault(pid, set())
        if comment["id"] not in seen:
            seen.add(comment["id"])
            bucket["comments"].append({key: value for key, value in comment.items() if key not in {"ip", "thread"}})
    for pid, bucket in list(own.items()):
        if pid not in saved_ids:
            own.pop(pid, None)
            continue
        comments = bucket.get("comments") or []
        bucket["comments"] = order_export_comments(comments, pid)
        if not bucket.get("post") and not bucket["comments"]:
            own.pop(pid, None)
    seen_rejected = {tuple(row) for row in catalog["rejected"]}
    for row in rejected:
        key = tuple(row)
        if key not in seen_rejected:
            seen_rejected.add(key)
            catalog["rejected"].append(row)
    write_json(dest, catalog)
    return catalog


def place_own_row(kind, row):
    """Return own post or comment fields for a row, or None when it cannot be placed.

    The ip column is never read. Callers also drop it before writing the catalog.
    """
    permalink = column(row, "permalink", "url")
    if permalink:
        saved_kind = "post" if kind == "own_post" else "comment"
        pid, cid, sub, label, clean = parse_saved_row(saved_kind, row)
    elif kind == "own_post":
        pid = column(row, "id").lower().removeprefix("t3_")
        if not ID.fullmatch(pid):
            raise ValueError("Missing or unrecognized post ID")
        cid, label, clean = "", "", ""
        sub = "Unknown"
    else:
        pid = column(row, "link", "link_id").lower().removeprefix("t3_")
        cid = column(row, "id").lower().removeprefix("t1_")
        if not ID.fullmatch(pid) or not ID.fullmatch(cid):
            raise ValueError("Missing or unrecognized post/comment ID")
        sub, label, clean = "Unknown", "", ""
    subreddit = column(row, "subreddit", "subreddit_name").removeprefix("r/").strip()
    if subreddit:
        sub = subreddit
    created = parse_time(column(row, "created_utc", "created", "date", "datetime"))
    if kind == "own_post":
        return {
            "id": pid,
            "sub": sub,
            "label": label,
            "title": column(row, "title"),
            "body": column(row, "body", "selftext"),
            "url": column(row, "url") if column(row, "url") != permalink else "",
            "created": created,
            "permalink": clean or thread_permalink(sub, pid, label),
        }
    return {
        "thread": pid,
        "id": cid,
        "sub": sub,
        "parent": normalize_parent(column(row, "parent", "parent_id"), pid),
        "body": column(row, "body", "selftext"),
        "created": created,
        "permalink": clean,
        "from_export": True,
        "author": "you",
        "depth": None,
        "score": None,
    }


def export_comment_record(comment, pid):
    return {
        "id": comment["id"],
        "parent": comment.get("parent") or f"t3_{pid}",
        "depth": comment.get("depth") if comment.get("depth") is not None else 0,
        "body": comment.get("body") or "",
        "author": comment.get("author") or "you",
        "created": comment.get("created"),
        "score": comment.get("score"),
        "from_export": True,
    }


def snapshot_from_export(pid, item, own):
    post = own.get("post") or None
    title = ""
    body = ""
    created = None
    url = ""
    author = ""
    if post:
        title = post.get("title") or ""
        body = post.get("body") or ""
        created = post.get("created")
        url = external_link(post.get("url") or "", item.get("permalink") or "")
        author = "you"
    if not title:
        title = item.get("label") or f"Thread {pid}"
    comments = [export_comment_record(comment, pid) for comment in own.get("comments") or []]
    sub = item.get("sub") or "Unknown"
    if sub == "Unknown" and post and post.get("sub"):
        sub = post["sub"]
    return {
        "id": pid,
        "title": title,
        "body": body,
        "author": author,
        "sub": sub,
        "created": created,
        "captured": time.time(),
        "source": "export",
        "complete": False,
        "own_post": bool(post),
        "url": url,
        "removed": body.strip().lower() in REMOVED,
        "comments": comments,
        "permalink": item.get("permalink") or thread_permalink(sub, pid, ""),
        "expansions": 0,
        "capped": False,
    }


def merge_own_comments(snap, own, pid):
    if not own:
        return snap
    comments = list(snap.get("comments") or [])
    seen = {comment["id"] for comment in comments}
    extra = []
    for comment in own.get("comments") or []:
        if comment["id"] not in seen:
            extra.append(export_comment_record(comment, pid))
            seen.add(comment["id"])
    if not extra:
        return snap
    merged = dict(snap)
    merged["comments"] = comments + order_export_comments(extra, pid)
    return merged


def apply_export(root, catalog):
    own_map = catalog.get("own") or {}
    for pid, item in catalog["threads"].items():
        own = own_map.get(pid)
        path = data_path(root, pid)
        current = read_json(path, None)
        if current and current.get("complete") and current.get("source") == "browser":
            merged = merge_own_comments(current, own, pid)
            if merged is not current:
                write_json(path, merged)
            continue
        if not own or (not own.get("post") and not own.get("comments")):
            continue
        snap = snapshot_from_export(pid, item, own)
        for key in ("media", "media_items", "images", "media_error", "video", "video_url", "video_error"):
            if current and current.get(key):
                snap[key] = current[key]
        write_json(path, snap)


def rebuild_from_pages(root, catalog):
    """Re-extract thread snapshots from saved raw HTML files under pages/."""
    pages_dir = root / "pages"
    if not pages_dir.exists():
        print("No saved pages/ directory found to rebuild from.", flush=True)
        return 0
    rebuilt = 0
    for pid, item in catalog["threads"].items():
        existing = load_snapshot(root, pid)
        raw_path = find_saved_page(root, pid, [(existing or {}).get("sub"), item.get("sub")])
        if raw_path is None:
            continue
        html = raw_path.read_text(encoding="utf-8", errors="replace")
        capture = extract_from_html(html)
        if not has_content(capture):
            continue
        sub = capture.get("sub") or (existing or {}).get("sub") or item.get("sub") or "Unknown"
        existing_permalink = (existing or {}).get("permalink") or ""
        if existing_permalink and not _is_placeholder_permalink(existing_permalink):
            permalink = existing_permalink
        else:
            permalink = item.get("permalink") or existing_permalink or thread_permalink(sub, pid, "")
        outbound = external_link(capture.get("url") or "", permalink)
        images = normalize_image_entries(capture.get("images") or (existing or {}).get("images") or [], outbound)
        captured_at = (existing or {}).get("captured") or raw_path.stat().st_mtime
        added_at = item.get("added") if isinstance(item.get("added"), (int, float)) else ((existing or {}).get("added") or captured_at)
        snap = {
            "id": pid,
            "title": capture.get("title") or (existing or {}).get("title") or item.get("label") or f"Thread {pid}",
            "body": capture.get("body") or "",
            "author": capture.get("author") or "",
            "sub": sub,
            "created": capture.get("created"),
            "captured": captured_at,
            "added": added_at,
            "source": "browser",
            "complete": True,
            "own_post": bool((catalog.get("own") or {}).get(pid, {}).get("post")),
            "url": outbound,
            "images": images,
            "removed": bool(capture.get("removed")),
            "comments": capture.get("comments") or [],
            "permalink": permalink,
            "expansions": int((existing or {}).get("expansions") or 0),
            "capped": bool((existing or {}).get("capped")),
        }
        snap = _preserve_recovered_fields(snap, existing)
        if not snap.get("video_url") and capture.get("video_url"):
            snap["video_url"] = capture["video_url"]
        for key in ("media", "media_items", "media_error", "video", "video_url", "video_error"):
            if existing and existing.get(key):
                snap[key] = existing[key]
        if existing and existing.get("comments"):
            snap = merge_captures(snap, {"comments": existing["comments"]})
        snap = merge_own_comments(snap, (catalog.get("own") or {}).get(pid), pid)
        write_json(data_path(root, pid), snap)
        rebuilt += 1
    print(f"Rebuilt {rebuilt} {'thread' if rebuilt == 1 else 'threads'} from saved pages.", flush=True)
    return rebuilt


def external_link(url, permalink):
    """Keep a real off-thread link. Drop javascript URLs and the thread permalink itself."""
    if not _public_http(url):
        return ""
    if is_reddit_url(url) and "/comments/" in urlsplit(url).path:
        return ""
    if post_id_from_url(url) and post_id_from_url(url) == post_id_from_url(permalink or ""):
        return ""
    return url


def _public_http(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname)


def classify_control_text(text):
    compact = re.sub(r"\s+", " ", text or "").strip()
    if not compact or len(compact) > 80:
        return None
    if CONTINUE_CONTROL.search(compact):
        return "continue"
    if MORE_CONTROL.search(compact):
        return "more"
    return None


def controls_from_raw(raw):
    controls = []
    seen = set()
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        kind = classify_control_text(item.get("text") or "")
        if not kind:
            continue
        href = item.get("href") or ""
        if kind == "continue" and not is_reddit_url(href):
            continue
        control_id = str(item.get("id") or "")
        if not control_id or control_id in seen:
            continue
        seen.add(control_id)
        controls.append({"id": control_id, "kind": kind, "href": href, "text": re.sub(r"\s+", " ", item.get("text") or "").strip()})
    return controls


def next_expansion(controls, clicked, cap):
    if len(clicked) >= cap:
        return None
    seen = set(clicked)
    fresh = [control for control in controls if control.get("id") not in seen]
    for kind in ("more", "continue"):
        for control in fresh:
            if control.get("kind") == kind:
                return control
    return None


def _in_skipped(node):
    current = node
    while current is not None:
        if getattr(current, "tag", None) in {"script", "style", "noscript", "template"}:
            return True
        current = getattr(current, "parent", None)
    return False


def _visible_text(node):
    """Text a person can read. Script and style contents are not visible."""
    if _in_skipped(node):
        return ""
    chunks = []
    if node.text_parts:
        chunks.append("".join(node.text_parts))
    for child in node.children:
        if child.tag in {"script", "style", "noscript", "template"}:
            continue
        chunks.append(_visible_text(child))
        if child.tag in {"p", "div", "li", "h1", "h2", "br"}:
            chunks.append("\n")
    return "".join(chunks)


def inspect_html(html):
    """Describe a saved page without treating captcha scripts as a challenge.

    A page is a thread when its post title or body is present. A challenge form
    counts only when that post is absent. Words inside script tags are ignored.
    """
    root = _parse_html(html)
    _link_parents(root, None)
    post_title = ""
    post_body = ""
    for node in root.descendants():
        if _in_skipped(node):
            continue
        if node.tag == "shreddit-post":
            post_title = (node.attrs.get("post-title") or "").strip()
            if not post_title:
                for child in node.descendants():
                    if child.tag == "h1" and not _in_skipped(child):
                        post_title = _one_line(_visible_text(child))
                        break
            post_body = _find_slot(node, "text-body", {"script", "style", "noscript", "shreddit-comment"})
            break
        if node.tag == "div" and "thing" in node.classes() and "link" in node.classes():
            for child in node.descendants():
                if child.tag == "a" and "title" in child.classes():
                    post_title = _one_line(_visible_text(child))
                    break
            for child in node.children:
                if "child" in child.classes():
                    continue
                for desc in child.descendants():
                    if desc.tag == "div" and "md" in desc.classes():
                        post_body = _clean_body(_visible_text(desc))
                        break
                if post_body:
                    break
            break
    if not post_title and not post_body:
        for node in root.descendants():
            if node.tag == "h1" and not _in_skipped(node):
                heading = _one_line(_visible_text(node))
                if heading and not re.search(
                    r"log in|sign up|sign in|prove you|prove your|whoa there|too many requests",
                    heading,
                    re.I,
                ):
                    post_title = heading
                break
    document_title = ""
    for node in root.descendants():
        if node.tag == "title" and not _in_skipped(node):
            document_title = _one_line(_visible_text(node))
            break
    has_thread = bool(post_title or post_body)
    challenge_form = False
    if not has_thread:
        for node in root.descendants():
            if node.tag != "form" or _in_skipped(node):
                continue
            marker = " ".join(
                (
                    node.attrs.get("id", ""),
                    node.attrs.get("class", ""),
                    node.attrs.get("action", ""),
                )
            ).lower()
            if "captcha" in marker or "challenge" in marker:
                challenge_form = True
                break
            for desc in node.descendants():
                if desc.tag == "iframe":
                    src = (desc.attrs.get("src") or "").lower()
                    if "recaptcha" in src or "hcaptcha" in src:
                        challenge_form = True
                        break
                if "g-recaptcha" in (desc.attrs.get("class") or ""):
                    challenge_form = True
                    break
            if challenge_form:
                break
    excerpt = "" if has_thread else _one_line(_visible_text(root))[:1500]
    return {
        "title": document_title or post_title,
        "post_title": post_title,
        "post_body": post_body,
        "has_thread": has_thread,
        "challenge_form": challenge_form,
        "excerpt": excerpt,
    }


def classify_html(html, url="", status=None):
    """Classify a saved page. This does not fetch anything."""
    info = inspect_html(html)
    return classify_page(
        url=url,
        title=info["title"],
        status=status,
        has_thread=info["has_thread"],
        excerpt=info["excerpt"],
        challenge_form=info["challenge_form"],
    )


def classify_page(*, url, title, status, has_thread, excerpt, alerts="", challenge_form=False):
    """Name a login wall, challenge form, or rate limit.

    A visible post title or body means the thread loaded. Captcha scripts,
    hidden widgets, and the word captcha do not pause that page. Excerpt is
    ignored when the post is visible, and it must not include script text.
    """
    if status == 429:
        return "rate_limit"
    alert_text = (alerts or "").lower()
    if any(phrase in alert_text for phrase in RATE_PHRASES):
        return "rate_limit"
    if has_thread:
        return None
    title_text = (title or "").lower()
    blocked_excerpt = (excerpt or "").lower()
    visible = f"{title_text} {blocked_excerpt}"
    if any(phrase in visible for phrase in RATE_PHRASES):
        return "rate_limit"
    if any(phrase in visible for phrase in HUMAN_PHRASES):
        return "human_check"
    if challenge_form:
        return "captcha"
    try:
        path = urlsplit(url).path.lower() if url else ""
    except ValueError:
        path = ""
    if path == "/login" or path.startswith("/login/") or path.startswith("/register"):
        return "login"
    if any(phrase in title_text for phrase in ("log in", "sign up", "sign in")):
        return "login"
    if "log in" in blocked_excerpt and "password" in blocked_excerpt:
        return "login"
    return None


def is_missing(*, url, title, status, has_thread, excerpt, alerts="", challenge_form=False):
    if has_thread:
        return False
    if classify_page(
        url=url,
        title=title,
        status=status,
        has_thread=has_thread,
        excerpt=excerpt,
        alerts=alerts,
        challenge_form=challenge_form,
    ):
        return False
    if status in {404, 410}:
        return True
    blob = f"{title or ''} {excerpt or ''}".lower()
    return any(phrase in blob for phrase in NOT_FOUND_PHRASES)


def empty_capture():
    return {
        "title": "",
        "body": "",
        "author": "",
        "sub": "",
        "created": None,
        "url": "",
        "images": [],
        "removed": False,
        "comments": [],
    }


def normalize_capture(payload):
    if not isinstance(payload, dict):
        return empty_capture()
    created = payload.get("created")
    if isinstance(created, str) or created is None:
        created = parse_time(created)
    elif isinstance(created, (int, float)):
        created = parse_time(str(created))
    else:
        created = None
    comments = []
    for item in payload.get("comments") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").lower().removeprefix("t1_")
        if not ID.fullmatch(cid):
            continue
        parent = str(item.get("parent") or "")
        depth = item.get("depth")
        try:
            depth = int(depth)
        except (TypeError, ValueError):
            depth = 0
        score = item.get("score")
        try:
            score = int(score) if score is not None and score != "" else None
        except (TypeError, ValueError):
            score = None
        comment_created = item.get("created")
        if not isinstance(comment_created, (int, float)):
            comment_created = parse_time(comment_created)
        body = _clean_body(str(item.get("body") or ""))
        comments.append(
            {
                "id": cid,
                "parent": parent,
                "depth": max(depth, 0),
                "body": body,
                "author": str(item.get("author") or ("[unavailable]" if body.strip().lower() in REMOVED else "[deleted]")),
                "created": comment_created,
                "score": score,
                "from_export": bool(item.get("from_export")),
            }
        )
    body = _clean_body(str(payload.get("body") or ""))
    sub = str(payload.get("sub") or "").removeprefix("r/").strip()
    url = str(payload.get("url") or "")
    images = normalize_image_entries(payload.get("images") or [], url)
    return {
        "title": str(payload.get("title") or "").strip(),
        "body": body,
        "author": str(payload.get("author") or ""),
        "sub": sub,
        "created": created,
        "url": url,
        "images": images,
        "video_url": _normalize_video_url(str(payload.get("video_url") or "")),
        "removed": body.strip().lower() in REMOVED,
        "comments": comments,
    }


def merge_captures(base, extra):
    merged = dict(base)
    for key in ("title", "body", "author", "sub", "url", "video_url"):
        if not merged.get(key) and extra.get(key):
            merged[key] = extra[key]
    if merged.get("created") is None and extra.get("created") is not None:
        merged["created"] = extra["created"]
    if extra.get("removed"):
        merged["removed"] = True
    if extra.get("images"):
        merged["images"] = normalize_image_entries(
            list(merged.get("images") or []) + list(extra.get("images") or []),
            merged.get("url") or "",
        )
    comments = list(merged.get("comments") or [])
    seen = {comment["id"] for comment in comments}
    for comment in extra.get("comments") or []:
        if comment["id"] not in seen:
            comments.append(comment)
            seen.add(comment["id"])
    merged["comments"] = comments
    return merged


def has_content(capture):
    return bool(capture.get("title") or capture.get("body") or capture.get("comments"))


class _Node:
    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.text_parts = []
        self.contents = []

    def classes(self):
        return set((self.attrs.get("class") or "").split())

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()


class _TreeParser(HTMLParser):
    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag.lower(), attrs)
        self.stack[-1].children.append(node)
        self.stack[-1].contents.append(node)
        if tag.lower() not in self.void:
            self.stack.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].text_parts.append(data)
        self.stack[-1].contents.append(data)


_BLOCK_HTML_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "ul", "ol", "table", "hr", "figure"}


def _wrap_inline_md(marker, inner):
    if not inner or not inner.strip():
        return inner or ""
    match = re.match(r"^(\s*)([\s\S]*?)(\s*)$", inner)
    return f"{match.group(1)}{marker}{match.group(2)}{marker}{match.group(3)}"


def _raw_node_text(node):
    parts = []
    for item in node.contents:
        if isinstance(item, str):
            parts.append(item)
        elif item.tag == "br":
            parts.append("\n")
        else:
            parts.append(_raw_node_text(item))
    return "".join(parts)


def _inline_code_md(text):
    clean = (text or "").replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    if not clean:
        return ""
    fence = "`"
    while fence in clean:
        fence += "`"
    pad = " " if clean.startswith("`") or clean.endswith("`") else ""
    return f"{fence}{pad}{clean}{pad}{fence}"


def _abs_reddit_href(raw):
    raw = (raw or "").strip()
    if _public_http(raw):
        return raw
    if re.match(r"^/(?:r|u|user|comments)/", raw, re.I):
        return f"https://www.reddit.com{raw}"
    return ""


def _inline_md(node, stop_tags):
    if isinstance(node, str):
        return re.sub(r"\s+", " ", node.replace("\u00a0", " "))
    tag = node.tag
    if tag in stop_tags or tag in {"script", "style", "noscript", "svg"}:
        return ""
    if tag == "br":
        return "\n"
    if tag == "code":
        return _inline_code_md(_raw_node_text(node))
    if tag == "a":
        href = _abs_reddit_href(node.attrs.get("href"))
        inner = "".join(_inline_md(item, stop_tags) for item in node.contents)
        label = inner.strip()
        if not href:
            return inner
        if not label or label == href or label.rstrip("/") == href.rstrip("/"):
            return href
        safe_label = label.replace("[", "\\[").replace("]", "\\]")
        return f"[{safe_label}]({href})"
    inner = "".join(_inline_md(item, stop_tags) for item in node.contents)
    if tag in {"strong", "b"}:
        return _wrap_inline_md("**", inner)
    if tag in {"em", "i"}:
        return _wrap_inline_md("*", inner)
    if tag in {"del", "s", "strike"}:
        return _wrap_inline_md("~~", inner)
    if tag == "shreddit-spoiler":
        t = inner.strip()
        return f">!{t}!<" if t else ""
    if tag == "sup":
        t = inner.strip()
        if not t:
            return ""
        return f"^({t})" if re.search(r"\s", t) else f"^{t}"
    return inner


def _table_md(table_node, stop_tags):
    rows = []
    for tr in table_node.descendants():
        if tr.tag != "tr":
            continue
        cells = []
        for cell in tr.children:
            if cell.tag in {"th", "td"}:
                txt = "".join(_inline_md(item, stop_tags) for item in cell.contents)
                cells.append(re.sub(r"\s+", " ", txt).strip().replace("|", "\\|"))
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    cols = max(len(r) for r in rows)
    pad = lambda r: "| " + " | ".join(r[i] if i < len(r) else "" for i in range(cols)) + " |"
    lines = [pad(rows[0]), "| " + " | ".join("---" for _ in range(cols)) + " |"]
    lines.extend(pad(r) for r in rows[1:])
    return "\n\n" + "\n".join(lines) + "\n\n"


def _list_md(list_node, stop_tags, depth=0):
    ordered = list_node.tag == "ol"
    try:
        num = int(list_node.attrs.get("start") or 1)
    except ValueError:
        num = 1
    out = []
    cont_indent = "  " * (depth + 1)
    for child in list_node.children:
        if child.tag != "li":
            continue
        prefix = ("  " * depth) + (f"{num}. " if ordered else "- ")
        if ordered:
            num += 1
        body = _blocks_md(child, stop_tags, depth + 1).strip()
        if not body:
            out.append(prefix.rstrip())
            continue
        b_lines = body.split("\n")
        out.append(prefix + b_lines[0])
        for idx, line in enumerate(b_lines[1:], start=1):
            if not line:
                if idx + 1 < len(b_lines) and re.match(r"^\s*(?:[-*]|\d+\.)\s", b_lines[idx + 1]) and b_lines[idx + 1].startswith(cont_indent):
                    continue
                out.append("")
            elif re.match(r"^\s*(?:[-*]|\d+\.)\s", line) and line.startswith(cont_indent):
                out.append(line)
            else:
                out.append(cont_indent + line)
    joined = "\n".join(out)
    return f"\n\n{joined}\n\n" if depth == 0 else f"\n{joined}\n"


def _blocks_md(container, stop_tags, list_depth=0):
    chunks = []
    inline_buf = []

    def flush():
        if not inline_buf:
            return
        joined = "".join(inline_buf)
        cleaned = "\n".join(line.strip() for line in joined.split("\n")).strip()
        if cleaned:
            chunks.append(cleaned)
        inline_buf.clear()

    for item in container.contents:
        if isinstance(item, str):
            inline_buf.append(_inline_md(item, stop_tags))
            continue
        tag = item.tag
        if tag in stop_tags or tag in {"script", "style", "noscript", "svg"}:
            continue
        if tag in {"ul", "ol"}:
            flush()
            chunks.append(_list_md(item, stop_tags, list_depth))
            continue
        if tag == "table":
            flush()
            chunks.append(_table_md(item, stop_tags))
            continue
        if tag == "pre":
            flush()
            raw = _raw_node_text(item).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            lang = ""
            for child in item.children:
                if child.tag == "code":
                    m = re.search(r"language-([a-z0-9_-]+)", child.attrs.get("class") or "", re.I)
                    if m:
                        lang = m.group(1)
                    break
            fence = "```"
            while fence in raw:
                fence += "`"
            chunks.append(f"\n\n{fence}{lang}\n{raw}\n{fence}\n\n")
            continue
        if tag == "blockquote":
            flush()
            q = _blocks_md(item, stop_tags, list_depth).strip()
            if q:
                q_lines = "\n".join(f"> {line}" if line else ">" for line in q.split("\n"))
                chunks.append(f"\n\n{q_lines}\n\n")
            continue
        if tag == "hr":
            flush()
            chunks.append("\n\n---\n\n")
            continue
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            flush()
            h_text = "".join(_inline_md(sub, stop_tags) for sub in item.contents).strip()
            if h_text:
                chunks.append(f"\n\n{'#' * int(tag[1])} {h_text}\n\n")
            continue
        if tag == "p":
            flush()
            p_text = _blocks_md(item, stop_tags, list_depth).strip()
            if p_text:
                chunks.append(f"\n\n{p_text}\n\n")
            continue
        if tag in {"div", "section", "article", "figure"} and any(ch.tag in _BLOCK_HTML_TAGS for ch in item.children):
            flush()
            inner = _blocks_md(item, stop_tags, list_depth).strip()
            if inner:
                chunks.append(f"\n\n{inner}\n\n")
            continue
        inline_buf.append(_inline_md(item, stop_tags))
    flush()
    return re.sub(r"\n{3,}", "\n\n", "".join(chunks))


def _block_text(node, stop_tags):
    return _blocks_md(node, stop_tags, 0)


def _clean_body(text):
    raw_lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    in_fence = False
    fence_marker = ""
    for line in raw_lines:
        stripped = line.strip()
        fence_match = re.match(r"^(`{3,})", stripped)
        if not in_fence and fence_match:
            in_fence = True
            fence_marker = fence_match.group(1)
            out.append(line.rstrip())
        elif in_fence:
            out.append(line.rstrip("\r\n"))
            if stripped.startswith(fence_marker) and stripped == fence_marker:
                in_fence = False
                fence_marker = ""
        else:
            out.append(line.rstrip())
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return cleaned.strip()


def _one_line(text):
    return re.sub(r"\s+", " ", text or "").strip()


def _find_slot(node, slot, stop_tags):
    for child in node.children:
        if child.tag in stop_tags:
            continue
        if child.attrs.get("slot") == slot:
            return _clean_body(_block_text(child, stop_tags))
        found = _find_slot(child, slot, stop_tags)
        if found:
            return found
    return ""


def _parse_html(html):
    parser = _TreeParser()
    parser.feed(html or "")
    parser.close()
    return parser.root


def _in_tag(node, tag_name):
    current = getattr(node, "parent", None)
    while current is not None:
        if current.tag == tag_name:
            return True
        current = getattr(current, "parent", None)
    return False


def _find_caption_for_img(img_node):
    current = getattr(img_node, "parent", None)
    while current is not None and current.tag not in {"gallery-carousel", "shreddit-post", "document"}:
        if current.tag in {"figure", "li"}:
            for desc in current.descendants():
                if desc.tag == "figcaption" and not _in_skipped(desc):
                    return _one_line(_visible_text(desc))
            break
        current = getattr(current, "parent", None)
    return ""


def _node_img_url(node):
    return (
        _best_from_srcset(node.attrs.get("data-lazy-srcset"))
        or (node.attrs.get("data-lazy-src") or "").strip()
        or _best_from_srcset(node.attrs.get("srcset"))
        or (node.attrs.get("src") or "").strip()
    )


def _lightbox_has_full_image(listener):
    for desc in listener.descendants():
        if "lightboxed-content" in desc.classes():
            for child in desc.descendants():
                if child.tag == "img" and is_image_url(_node_img_url(child)):
                    return True
    return False


def _extract_images_from_container(container):
    raw = []
    for node in container.descendants():
        if node.tag != "img" or _in_skipped(node) or _in_tag(node, "shreddit-comment"):
            continue
        role = (node.attrs.get("role") or "").lower()
        aria_hidden = (node.attrs.get("aria-hidden") or "").lower()
        cls = (node.attrs.get("class") or "").lower()
        if role == "presentation" or aria_hidden == "true":
            continue
        if re.search(r"blur|avatar|snoovatar|icon|badge|award|background", cls):
            continue
        if "non-lightboxed-content" in node.classes():
            current = getattr(node, "parent", None)
            while current is not None:
                if current.tag == "shreddit-media-lightbox-listener":
                    break
                current = getattr(current, "parent", None)
            if current is not None and _lightbox_has_full_image(current):
                continue
        url = _node_img_url(node)
        if is_image_url(url):
            raw.append({"url": url, "caption": _find_caption_for_img(node)})
    return raw


def _extract_old(root):
    links = [
        node
        for node in root.descendants()
        if node.tag == "div" and "thing" in node.classes() and "link" in node.classes()
    ]
    if not links:
        return None
    link = links[0]
    title = ""
    url = ""
    for node in link.descendants():
        if node.tag == "a" and "title" in node.classes():
            title = _one_line(_visible_text(node))
            url = node.attrs.get("href") or ""
            break
    body = ""
    for child in link.children:
        if "child" in child.classes():
            continue
        for node in child.descendants():
            if "comment" in node.classes() and "thing" in node.classes():
                break
            if node.tag == "div" and "md" in node.classes():
                body = _clean_body(_block_text(node, {"script", "style", "noscript"}))
                break
        if body:
            break
    images = []
    for node in link.descendants():
        if node.tag == "div" and "media-gallery" in node.classes():
            for tile in node.descendants():
                if tile.tag == "div" and "gallery-tile" in tile.classes():
                    tile_url = ""
                    tile_caption = ""
                    for desc in tile.descendants():
                        if not tile_url and desc.tag == "a" and is_image_url(desc.attrs.get("href") or ""):
                            tile_url = desc.attrs.get("href") or ""
                        if not tile_caption and "gallery-item-caption" in desc.classes():
                            tile_caption = _one_line(_visible_text(desc))
                    if tile_url:
                        images.append({"url": tile_url, "caption": tile_caption})
            if not images:
                images.extend(_extract_images_from_container(node))
            break
    comments = []
    for node in root.descendants():
        if node.tag != "div" or "comment" not in node.classes() or "thing" not in node.classes():
            continue
        cid = (node.attrs.get("data-fullname") or "").lower().removeprefix("t1_")
        if not ID.fullmatch(cid):
            continue
        comment_body = ""
        score = None
        for child in node.children:
            if "child" in child.classes():
                continue
            for desc in child.descendants():
                if score is None and "score" in desc.classes() and "unvoted" in desc.classes():
                    raw_score = desc.attrs.get("title") or _visible_text(desc)
                    match = re.search(r"-?\d+", raw_score or "")
                    if match:
                        score = int(match.group(0))
                if not comment_body and desc.tag == "div" and "md" in desc.classes():
                    comment_body = _clean_body(_block_text(desc, {"script", "style", "noscript"}))
            if comment_body and score is not None:
                break
        comments.append(
            {
                "id": cid,
                "parent": link.attrs.get("data-fullname") or "",
                "depth": 0,
                "body": comment_body,
                "author": node.attrs.get("data-author") or "",
                "created": parse_time(node.attrs.get("data-timestamp")),
                "score": score,
                "_node": node,
            }
        )
    by_node = {id(item["_node"]): item for item in comments}
    for item in comments:
        node = item["_node"]
        depth = 0
        parent_name = link.attrs.get("data-fullname") or ""
        parent_node = node.parent
        while parent_node is not None:
            if id(parent_node) in by_node:
                if depth == 0:
                    parent_name = parent_node.attrs.get("data-fullname") or parent_name
                depth += 1
            parent_node = parent_node.parent
        item["depth"] = depth
        item["parent"] = parent_name
        item.pop("_node", None)
    return {
        "title": title,
        "body": body,
        "author": link.attrs.get("data-author") or "",
        "sub": link.attrs.get("data-subreddit") or "",
        "created": parse_time(link.attrs.get("data-timestamp")),
        "url": url,
        "images": normalize_image_entries(images, url),
        "video_url": video_url,
        "comments": comments,
    }


def _link_parents(node, parent):
    node.parent = parent
    for child in node.children:
        _link_parents(child, node)


def _extract_shreddit(root):
    posts = [node for node in root.descendants() if node.tag == "shreddit-post"]
    comment_nodes = [node for node in root.descendants() if node.tag == "shreddit-comment"]
    if not posts and not comment_nodes:
        return None
    title = body = author = sub = url = video_url = ""
    created = None
    images = []
    if posts:
        post = posts[0]
        title = post.attrs.get("post-title") or ""
        author = post.attrs.get("author") or ""
        sub = (post.attrs.get("subreddit-name") or post.attrs.get("subreddit-prefixed-name") or "").removeprefix("r/")
        created = parse_time(post.attrs.get("created-timestamp"))
        url = post.attrs.get("content-href") or ""
        body = _find_slot(post, "text-body", {"script", "style", "noscript", "shreddit-comment"})
        carousels = [n for n in post.descendants() if n.tag == "gallery-carousel" and not _in_tag(n, "shreddit-comment")]
        if carousels:
            for carousel in carousels:
                images.extend(_extract_images_from_container(carousel))
        else:
            media_containers = [
                n for n in post.descendants()
                if n.attrs.get("slot") == "post-media-container" and not _in_tag(n, "shreddit-comment")
            ]
            for container in media_containers:
                images.extend(_extract_images_from_container(container))
        video_url = _extract_video_url_from_container(post)
    comments = []
    for node in comment_nodes:
        cid = (node.attrs.get("thingid") or node.attrs.get("comment-id") or "").lower().removeprefix("t1_")
        if not ID.fullmatch(cid):
            continue
        try:
            depth = int(node.attrs.get("depth") or 0)
        except ValueError:
            depth = 0
        comments.append(
            {
                "id": cid,
                "parent": node.attrs.get("parentid") or "",
                "depth": depth,
                "body": _find_slot(node, "comment", {"script", "style", "noscript", "shreddit-comment"}),
                "author": node.attrs.get("author") or "",
                "created": parse_time(node.attrs.get("created-timestamp") or node.attrs.get("created")),
                "score": node.attrs.get("score"),
            }
        )
    return {
        "title": title,
        "body": body,
        "author": author,
        "sub": sub,
        "created": created,
        "url": url,
        "images": normalize_image_entries(images, url),
        "video_url": video_url,
        "comments": comments,
    }


def extract_from_html(html):
    root = _parse_html(html)
    _link_parents(root, None)
    old = _extract_old(root)
    new = _extract_shreddit(root)
    candidates = [item for item in (old, new) if item and (item.get("title") or item.get("comments") or item.get("body"))]
    if not candidates:
        return empty_capture()
    best = max(candidates, key=lambda item: (len(item.get("comments") or []), bool(item.get("title")), bool(item.get("body"))))
    return normalize_capture(best)


def load_snapshot(root, pid):
    return read_json(data_path(root, pid), None)


def is_complete(snap):
    return bool(snap and snap.get("source") == "browser" and snap.get("complete"))


def iter_threads(catalog, root):
    rows = []
    for pid, item in catalog["threads"].items():
        snap = load_snapshot(root, pid)
        sub = (snap or {}).get("sub") or item.get("sub") or "Unknown"
        title = (snap or {}).get("title") or item.get("label") or f"Thread {pid}"
        created = (snap or {}).get("created") if snap else None
        if not isinstance(created, (int, float)):
            created = None
        rows.append(
            {
                "pid": pid,
                "item": item,
                "snap": snap,
                "sub": sub,
                "title": title,
                "created": created,
                "permalink": (snap or {}).get("permalink") or item.get("permalink") or thread_permalink(sub, pid, ""),
            }
        )
    rows.sort(key=lambda row: (row["sub"].lower(), 0 if row["created"] is not None else 1, -(row["created"] or 0), row["title"].casefold(), row["pid"]))
    return rows


def build_queue(catalog, root, errors, *, refresh):
    queue = []
    for row in iter_threads(catalog, root):
        snap = row["snap"]
        if not refresh and (is_complete(snap) or (snap or {}).get("source") == "undelete"):
            continue
        if not refresh and errors.get(row["pid"]) == "not found":
            continue
        queue.append(row)
    return queue


def comment_available(comment):
    body = (comment.get("body") or "").strip()
    return bool(body) and body.lower() not in REMOVED


def post_captured(snap):
    if not snap or snap.get("removed"):
        return False
    if snap.get("source") in {"browser", "undelete"}:
        return True
    return bool(snap.get("own_post"))


def post_unsave_reason(root, snap, item=None, *, pid="", errors=None, refresh=False):
    """Return None when a saved post is strictly backed up and ready to unsave, else a skip reason."""
    if not item or not item.get("post"):
        return "not a saved post"
    if not refresh and item.get("post_unsaved_at") is not None:
        return "already marked unsaved"
    pid = pid or (snap or {}).get("id") or ""
    if errors and pid and errors.get(pid):
        return f"archive error ({errors[pid]})"
    if not is_complete(snap):
        return "not browser-captured"
    if snap.get("media_error"):
        return "pending media error"
    desired = _desired_images_for_snap(root, snap, item=item)
    if desired and len(local_media_items(root, snap)) < len(desired):
        return "missing local media"
    if snap.get("video_error"):
        return "pending video error"
    if _desired_video_for_snap(root, snap, item=item) and local_video_path(root, snap) is None:
        return "missing local video"
    recovered = isinstance(snap.get("recovered"), dict) and bool(snap["recovered"].get("sources"))
    body = (snap.get("body") or "").strip()
    if recovered:
        if not post_captured(snap) or _is_deleted_title(snap.get("title")) or _is_deleted_body(body):
            return "post was removed"
    else:
        removed_banner = False if body else _page_has_removed_banner(root, pid, [snap.get("sub"), (item or {}).get("sub")])
        if snap.get("removed") or _is_deleted_title(snap.get("title")) or _is_deleted_body(body) or removed_banner:
            return "post was removed"
    return None


def comment_unsave_reason(root, snap, item=None, *, pid="", cid="", errors=None, refresh=False):
    """Return None when a saved comment is strictly backed up and ready to unsave, else a skip reason."""
    if not item or not cid or cid not in (item.get("comments") or []):
        return "not a saved comment"
    unsaved_map = item.get("unsaved_comments") or {}
    if not refresh and cid in unsaved_map:
        return "already marked unsaved"
    pid = pid or (snap or {}).get("id") or ""
    if errors and pid and errors.get(pid):
        return f"archive error ({errors[pid]})"
    if not is_complete(snap):
        return "not browser-captured"
    comment = next((c for c in (snap.get("comments") or []) if c.get("id") == cid), None)
    if comment is None:
        return "saved comment missing from snapshot"
    if not comment_available(comment) or _is_deleted_body(comment.get("body")):
        return "saved comment was removed"
    return None


def summarize_unsave_status(root, catalog, errors, *, refresh=False):
    """Return (candidates, skipped_counts, already_unsaved_count) across catalog threads."""
    candidates = []
    skipped = defaultdict(int)
    already_unsaved = 0
    for row in iter_threads(catalog, root):
        pid = row["pid"]
        item = row["item"]
        snap = row["snap"]
        if item.get("post"):
            reason = post_unsave_reason(root, snap, item, pid=pid, errors=errors, refresh=refresh)
            if reason is None:
                candidates.append(
                    {
                        "kind": "post",
                        "pid": pid,
                        "cid": "",
                        "target_id": pid,
                        "sub": row["sub"],
                        "title": row["title"],
                        "permalink": row["permalink"],
                        "item": item,
                    }
                )
            elif reason == "already marked unsaved":
                already_unsaved += 1
            else:
                skipped[reason] += 1
        for cid in item.get("comments") or []:
            reason = comment_unsave_reason(root, snap, item, pid=pid, cid=cid, errors=errors, refresh=refresh)
            if reason is None:
                c_url = (item.get("comment_permalinks") or {}).get(cid) or row["permalink"]
                candidates.append(
                    {
                        "kind": "comment",
                        "pid": pid,
                        "cid": cid,
                        "target_id": cid,
                        "sub": row["sub"],
                        "title": row["title"],
                        "permalink": c_url,
                        "item": item,
                    }
                )
            elif reason == "already marked unsaved":
                already_unsaved += 1
            else:
                skipped[reason] += 1
    return candidates, dict(skipped), already_unsaved


def mark_item_unsaved(root, catalog, kind, pid, cid="", *, at=None, write=True):
    """Record in inventory.json that a backed-up post or comment is unsaved from Reddit."""
    item = (catalog.get("threads") or {}).get(pid)
    if not item:
        return False
    stamp = time.time() if at is None else at
    if kind == "post":
        item["post_unsaved_at"] = stamp
    else:
        if not cid:
            return False
        bucket = item.setdefault("unsaved_comments", {})
        bucket[cid] = stamp
    if write:
        write_json(root / "inventory.json", catalog)
    return True


def unsave_dry_run(root, catalog, errors, *, refresh=False, limit=None):
    """Print backed-up posts and comments eligible to unsave without opening Firefox."""
    candidates, skipped, already_unsaved = summarize_unsave_status(root, catalog, errors, refresh=refresh)
    post_n = sum(1 for c in candidates if c["kind"] == "post")
    comment_n = sum(1 for c in candidates if c["kind"] == "comment")
    shown = len(candidates) if limit is None else min(len(candidates), limit)
    print(
        f"Eligible to unsave: {len(candidates)} ({post_n} {'post' if post_n == 1 else 'posts'}, "
        f"{comment_n} {'comment' if comment_n == 1 else 'comments'}). "
        f"Already marked unsaved: {already_unsaved}.",
        flush=True,
    )
    if limit is not None and len(candidates) > limit:
        print(f"With --limit {limit}, up to {shown} {'item' if shown == 1 else 'items'} would be processed this run.", flush=True)
    if skipped:
        summary = ", ".join(f"{reason}: {count}" for reason, count in sorted(skipped.items()))
        print(f"Skipped (not eligible): {summary}.", flush=True)
    for idx, entry in enumerate(candidates[: min(shown, 20)], start=1):
        tag = entry["cid"] or entry["pid"]
        print(f"  {idx}. [{entry['kind']} {tag}] r/{entry['sub']} - {entry['title']}", flush=True)
    if shown > 20:
        print(f"  ... and {shown - 20} more.", flush=True)
    return 0


_MD_CODE_RE = re.compile(r"(`+)(.+?)\1")
_MD_LINK_RE = re.compile(r"\[((?:\\.|[^\]])+)\]\((https?://[^\s)]+)\)")
_MD_BARE_URL_RE = re.compile(r"(https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)")
_MD_LIST_ITEM_RE = re.compile(r"^( *)([-*]|\d+\.)\s+(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?$")


def _render_inline_md(text):
    tokens = []

    def stash(html):
        idx = len(tokens)
        tokens.append(html)
        return f"\x00MD{idx}\x00"

    def sub_code(match):
        content = match.group(2)
        if len(content) >= 2 and content.startswith(" ") and content.endswith(" ") and "`" in content:
            content = content[1:-1]
        return stash(f"<code>{esc(content)}</code>")

    work = _MD_CODE_RE.sub(sub_code, text or "")

    def sub_link(match):
        raw_label = match.group(1).replace("\\[", "[").replace("\\]", "]")
        href = match.group(2)
        if not _public_http(href):
            return esc(match.group(0))
        return stash(f'<a href="{esc(href)}">{_format_inline_marks(esc(raw_label))}</a>')

    work = _MD_LINK_RE.sub(sub_link, work)

    def sub_bare(match):
        url = match.group(1)
        trailing = ""
        while url and url[-1] in ".,;:!?'\"":
            trailing = url[-1] + trailing
            url = url[:-1]
        while url.endswith(")") and url.count(")") > url.count("("):
            trailing = ")" + trailing
            url = url[:-1]
        if not _public_http(url):
            return match.group(0)
        return stash(f'<a href="{esc(url)}">{esc(url)}</a>') + trailing

    work = _MD_BARE_URL_RE.sub(sub_bare, work)
    rendered = _format_inline_marks(esc(work))
    for idx, html in enumerate(tokens):
        rendered = rendered.replace(f"\x00MD{idx}\x00", html)
    return rendered


def _format_inline_marks(escaped):
    escaped = re.sub(r"&gt;!(.+?)!&lt;", r'<span class="spoiler" tabindex="0">\1</span>', escaped)
    escaped = re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"~~(\S(?:.*?\S)?)~~", r"<del>\1</del>", escaped)
    escaped = re.sub(r"(?<!\*)\*(\S(?:[^*\n]*?\S)?)\*(?!\*)", r"<em>\1</em>", escaped)
    return escaped


def _split_table_row(line):
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    cells = re.split(r"(?<!\\)\|", row)
    return [c.replace("\\|", "|").strip() for c in cells]


def _render_md_list(lines, start_idx):
    first = _MD_LIST_ITEM_RE.match(lines[start_idx])
    base_indent = len(first.group(1))
    ordered = first.group(2).endswith(".")
    tag = "ol" if ordered else "ul"
    items = []
    i = start_idx
    while i < len(lines):
        m = _MD_LIST_ITEM_RE.match(lines[i])
        if not m:
            break
        indent = len(m.group(1))
        if indent < base_indent:
            break
        if indent > base_indent:
            sub_html, i = _render_md_list(lines, i)
            if items:
                items[-1] += sub_html
            else:
                items.append(sub_html)
            continue
        is_ord = m.group(2).endswith(".")
        if is_ord != ordered:
            break
        item_lines = [m.group(3)]
        i += 1
        extra_html = []
        while i < len(lines):
            nxt = lines[i]
            if not nxt.strip():
                if i + 1 < len(lines) and (lines[i + 1].startswith(" " * (base_indent + 2)) or _MD_LIST_ITEM_RE.match(lines[i + 1])):
                    # Peek ahead: if next non-blank is sibling at same/lower indent, stop item unless it's indented continuation
                    k = i + 1
                    while k < len(lines) and not lines[k].strip():
                        k += 1
                    if k < len(lines) and lines[k].startswith(" " * (base_indent + 2)):
                        i += 1
                        continue
                break
            nxt_m = _MD_LIST_ITEM_RE.match(nxt)
            if nxt_m:
                if len(nxt_m.group(1)) > base_indent:
                    sub_html, i = _render_md_list(lines, i)
                    extra_html.append(sub_html)
                    continue
                break
            if nxt.startswith(" " * (base_indent + 2)):
                item_lines.append(nxt[base_indent + 2:].strip())
                i += 1
            else:
                break
        text_html = "<br>".join(_render_inline_md(part) for part in item_lines if part)
        items.append(text_html + "".join(extra_html))
    return f"<{tag}>" + "".join(f"<li>{item}</li>" for item in items) + f"</{tag}>", i


def render_markdown_html(text):
    """Render stored Markdown text to safe, escaped HTML for offline thread pages."""
    clean = _clean_body(text)
    if not clean:
        return ""
    lines = clean.split("\n")
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        fence_m = re.match(r"^(`{3,})(.*)$", stripped)
        if fence_m:
            fence = fence_m.group(1)
            i += 1
            code_lines = []
            while i < n and lines[i].strip() != fence:
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(f"<pre><code>{esc(chr(10).join(code_lines))}</code></pre>")
            continue
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", stripped):
            blocks.append("<hr>")
            i += 1
            continue
        head_m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if head_m:
            level = min(len(head_m.group(1)) + 2, 6)
            blocks.append(f"<h{level}>{_render_inline_md(head_m.group(2))}</h{level}>")
            i += 1
            continue
        if "|" in stripped and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1].strip()):
            headers = _split_table_row(stripped)
            i += 2
            rows = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th = "".join(f"<th>{_render_inline_md(h)}</th>" for h in headers)
            tb = "".join(
                "<tr>" + "".join(f"<td>{_render_inline_md(r[c] if c < len(r) else '')}</td>" for c in range(len(headers))) + "</tr>"
                for r in rows
            )
            blocks.append(f"<table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table>")
            continue
        if stripped.startswith(">"):
            q_lines = []
            while i < n and lines[i].strip().startswith(">"):
                q_line = lines[i].strip()[1:]
                if q_line.startswith(" "):
                    q_line = q_line[1:]
                q_lines.append(q_line)
                i += 1
            blocks.append(f"<blockquote>{render_markdown_html(chr(10).join(q_lines))}</blockquote>")
            continue
        if _MD_LIST_ITEM_RE.match(line):
            list_html, i = _render_md_list(lines, i)
            blocks.append(list_html)
            continue
        para_lines = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if not cur_s:
                break
            if (
                re.match(r"^`{3,}", cur_s)
                or re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", cur_s)
                or re.match(r"^#{1,6}\s+", cur_s)
                or cur_s.startswith(">")
                or _MD_LIST_ITEM_RE.match(cur)
                or ("|" in cur_s and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1].strip()))
            ):
                break
            para_lines.append(cur_s)
            i += 1
        blocks.append("<p>" + "<br>".join(_render_inline_md(pl) for pl in para_lines) + "</p>")
    return "".join(blocks)


def render_thread(root, snap, saved_ids):
    pid = snap["id"]
    title = snap.get("title") or f"Thread {pid}"
    sub = snap.get("sub") or "Unknown"
    permalink = snap.get("permalink") or thread_permalink(sub, pid, "")
    created_utc = date_text(snap.get("created"))
    captured_utc = date_text(snap.get("captured"))
    recovered = snap.get("recovered") if isinstance(snap.get("recovered"), dict) else None
    recovered_label = _format_recovered_label(recovered)
    recovered_fields = ", ".join((recovered or {}).get("fields") or [])
    recovered_title = f"Recovered fields: {recovered_fields}" if recovered_fields else recovered_label
    recovered_badge = (
        f' · <span class="badge-recovered" title="{esc(recovered_title)}">{esc(recovered_label)}</span>'
        if recovered_label
        else ""
    )
    parts = [
        '<div class="thread-topbar">'
        '<a href="../../index.html">← All saved threads</a>'
        '<div class="thread-actions">'
        '<button type="button" id="download-md-btn" class="action-btn">Download Markdown</button>'
        '<button type="button" id="delete-post-btn" class="action-btn action-danger">Delete saved post</button>'
        "</div></div>"
        '<div id="action-status" class="action-status" role="status" hidden></div>',
        f"<h1>{esc(title)}</h1>",
        (
            f'<p class="meta">r/{esc(sub)}'
            f'{(" · " + esc(snap["author"])) if snap.get("author") else ""}'
            f'{(" · Posted " + created_utc + " UTC") if created_utc else ""}'
            f' · Captured {captured_utc} UTC'
            f' · <a href="{esc(permalink)}">Reddit thread</a>'
            f'{recovered_badge}</p>'
        ),
    ]
    if snap.get("source") == "export":
        parts.append(
            '<p class="note">This file is only text from your Reddit export. '
            "The rest of the thread is still on the browser checklist.</p>"
        )
    if snap.get("capped"):
        parts.append(
            f'<p class="warn">Stopped after {int(snap.get("expansions") or 0)} expansion clicks, '
            "the per-thread cap. Some replies may be missing. "
            "A later run with a higher --max-expansions and --refresh can open it again.</p>"
        )
    outbound = external_link(snap.get("url") or "", permalink)
    saved_media = local_media_items(root, snap)
    saved_video = local_video_path(root, snap)
    if saved_video is not None:
        rel_vid = "../../" + saved_video.relative_to(root).as_posix()
        poster_attr = f' poster="{esc("../../" + saved_media[0]["rel"])}"' if len(saved_media) == 1 else ""
        orig_url = snap.get("video_url") or outbound
        cap_bits = ["Saved locally"]
        if orig_url:
            cap_bits.append(f'<a href="{esc(orig_url)}">Original video URL</a>')
        parts.append(
            f'<figure class="media">'
            f'<video controls preload="metadata" playsinline{poster_attr}>'
            f'<source src="{esc(rel_vid)}">'
            f'</video>'
            f'<figcaption>{" · ".join(cap_bits)}</figcaption></figure>'
        )
    if saved_media and (saved_video is None or len(saved_media) > 1):
        if len(saved_media) == 1:
            item = saved_media[0]
            rel_img = "../../" + item["rel"]
            orig_url = item.get("url") or outbound
            cap_bits = []
            if item.get("caption"):
                cap_bits.append(esc(item["caption"]))
            cap_bits.append("Saved locally")
            if orig_url:
                cap_bits.append(f'<a href="{esc(orig_url)}">Original image URL</a>')
            parts.append(
                f'<figure class="media">'
                f'<a href="{esc(rel_img)}"><img src="{esc(rel_img)}" alt="{esc(title)}" loading="lazy"></a>'
                f'<figcaption>{" · ".join(cap_bits)}</figcaption></figure>'
            )
        else:
            parts.append('<div class="gallery">')
            total_imgs = len(saved_media)
            for idx, item in enumerate(saved_media, start=1):
                rel_img = "../../" + item["rel"]
                cap_bits = [f"Image {idx} of {total_imgs}"]
                if item.get("caption"):
                    cap_bits.append(esc(item["caption"]))
                if item.get("url"):
                    cap_bits.append(f'<a href="{esc(item["url"])}">Original</a>')
                parts.append(
                    f'<figure class="media">'
                    f'<a href="{esc(rel_img)}"><img src="{esc(rel_img)}" alt="{esc(title)} (image {idx})" loading="lazy"></a>'
                    f'<figcaption>{" · ".join(cap_bits)}</figcaption></figure>'
                )
            parts.append("</div>")
    elif saved_video is None and outbound:
        parts.append(f'<p><a href="{esc(outbound)}">Original post link</a></p>')
    post_body = _clean_body(snap.get("body") or "")
    if post_body:
        parts.append(f'<div class="body">{render_markdown_html(post_body)}</div>')
    comments = snap.get("comments") or []
    parts.append(f"<h2>Discussion</h2><p>{len(comments)} comments in this copy</p>")
    present = set()
    available = set()
    known = {comment["id"] for comment in comments}
    md_comments = []
    for comment in comments:
        cid = comment["id"]
        present.add(cid)
        if comment_available(comment):
            available.add(cid)
        parent = comment.get("parent") or ""
        parent_id = parent[3:] if parent.startswith("t1_") else ""
        parent_link = f' · <a href="#c-{esc(parent_id)}">Parent</a>' if parent_id and parent_id in known else ""
        marked = cid in saved_ids
        c_created = date_text(comment.get("created"))
        c_score = comment.get("score")
        c_author = comment.get("author") or ""
        c_body = _clean_body(comment.get("body") or "")
        bits = [esc(c_author)]
        if c_created:
            bits.append(c_created + " UTC")
        if c_score is not None:
            bits.append(f"{c_score} points")
        label = " · Saved comment" if marked else ""
        export_label = " · from your export" if comment.get("from_export") else ""
        margin = min(int(comment.get("depth") or 0), 12) * 1.25
        parts.append(
            f'<article id="c-{esc(cid)}" class="{"saved" if marked else ""}" style="margin-left:{margin}rem">'
            f'<small>{" · ".join(bits)}{parent_link}{label}{export_label}</small>'
            f'<div class="body">{render_markdown_html(c_body)}</div></article>'
        )
        md_comments.append(
            {
                "id": cid,
                "depth": int(comment.get("depth") or 0),
                "author": c_author,
                "created_utc": c_created,
                "score": c_score,
                "saved": marked,
                "from_export": bool(comment.get("from_export")),
                "body": c_body,
            }
        )
    thread_payload = {
        "pid": pid,
        "title": title,
        "sub": sub,
        "author": snap.get("author") or "",
        "created_utc": created_utc,
        "captured_utc": captured_utc,
        "permalink": permalink,
        "outbound": outbound,
        "recovered": recovered,
        "body": post_body,
        "media": [
            {"path": m["rel"], "url": m.get("url") or "", "caption": m.get("caption") or ""}
            for m in saved_media
        ],
        "comments": md_comments,
    }
    safe_json = json.dumps(thread_payload, ensure_ascii=False).replace("<", "\\u003c")
    parts.append(f'<script id="thread-data" type="application/json">{safe_json}</script>')
    write(html_path(root, pid, snap.get("sub")), page(title, "".join(parts), script=THREAD_JS))
    return present, available


def _comment_coverage(snap):
    present = set()
    available = set()
    for comment in snap.get("comments") or []:
        cid = comment["id"]
        present.add(cid)
        if comment_available(comment):
            available.add(cid)
    return present, available


def _render_dashboard_card(card):
    sub = card["sub"]
    sub_key = card["sub_key"]
    pid = card["pid"]
    title = card["title"]
    target = card["target"]
    date_str = card["date_str"]
    date_num = f'{card["created"]:.0f}' if card["created"] is not None else "-1"
    added_num = f'{card["added"]:.3f}' if card.get("added") is not None else "-1"
    added_str = card.get("added_str") or ""
    added_full = card.get("added_full") or ""
    added_label = f"Added {added_str}" if added_str else date_str
    tip_bits = [f"Posted {date_str} UTC" if card["created"] is not None else f"Post date: {date_str}"]
    if added_full:
        tip_bits.append(f"Added {added_full} UTC")
    comments_n = card["comment_count"]
    media_n = card["media_count"]
    saved_n = len(card["saved_links"])
    has_body = "1" if card["body_snippet"] else "0"
    is_recovered = "1" if card["recovered_label"] else "0"
    parts = [
        f'<article class="card" data-sub="{esc(sub_key)}" data-date="{date_num}" data-added="{added_num}" '
        f'data-comments="{comments_n}" data-media="{media_n}" data-saved-comments="{saved_n}" '
        f'data-has-body="{has_body}" data-recovered="{is_recovered}" '
        f'data-title="{esc(title.lower())}" data-search="{esc(card["search_blob"])}">'
    ]
    if card["thumb_rel"]:
        parts.append(
            f'<div class="card-media-wrap">'
            f'<img class="card-media" src="{esc(card["thumb_rel"])}" alt="" loading="lazy" decoding="async">'
            f'</div>'
        )
    parts.append('<div class="card-body"><div class="card-meta">')
    parts.append(f'<button type="button" class="sub-tag" data-sub-filter="{esc(sub_key)}">r/{esc(sub)}</button>')
    parts.append('<span class="meta-sep" aria-hidden="true">·</span>')
    parts.append(
        f'<span class="card-date" data-posted-text="{esc(date_str)}" '
        f'data-added-text="{esc(added_label)}" title="{esc(" · ".join(tip_bits))}">{esc(date_str)}</span>'
    )
    meta_notes = []
    if card.get("has_video"):
        meta_notes.append('<span>Video</span>')
    if media_n == 1 and not card.get("has_video"):
        meta_notes.append('<span>1 image</span>')
    elif media_n > 1 or (media_n == 1 and card.get("has_video") and card.get("image_count", media_n) > 1):
        img_n = card.get("image_count", media_n)
        if img_n > 1:
            meta_notes.append(f'<span>{img_n} images</span>')
    if card["capped"]:
        meta_notes.append('<span class="meta-warn">Capped</span>')
    elif card["export_only"]:
        meta_notes.append('<span class="meta-warn">Export only</span>')
    if card["recovered_label"]:
        meta_notes.append(
            f'<span class="meta-recovered" title="{esc(card["recovered_title"])}">'
            f'{esc(card["recovered_label"])}</span>'
        )
    if card["issue"]:
        meta_notes.append(f'<span class="meta-warn">{esc(card["issue"])}</span>')
    for note in meta_notes:
        parts.append('<span class="meta-sep" aria-hidden="true">·</span>')
        parts.append(note)
    parts.append("</div>")
    parts.append(f'<h2 class="card-title"><a class="card-link" href="{esc(target)}">{esc(title)}</a></h2>')
    if card["body_snippet"] and not card["thumb_rel"]:
        parts.append(f'<p class="card-excerpt">{esc(card["body_snippet"])}</p>')
    footer_bits = []
    if card["author"]:
        footer_bits.append(f'u/{esc(card["author"])}')
    footer_bits.append(f'{comments_n} {"comment" if comments_n == 1 else "comments"}')
    footer_bits.append(esc(pid))
    parts.append(f'<footer class="card-footer"><span>{" · ".join(footer_bits)}</span>')
    for cid, href in card["saved_links"]:
        parts.append(f'<a class="saved-link" href="{esc(href)}">Saved comment {esc(cid)}</a>')
    parts.append("</footer></div></article>")
    return "".join(parts)


def _build_dashboard(cards_data, *, posts, saved_comments, browser_n, export_n, queue_n, covered, total, summary):
    sub_map = {}
    media_threads = 0
    recovered_n = 0
    for c in cards_data:
        if c["media_count"] > 0:
            media_threads += 1
        if c["recovered_label"]:
            recovered_n += 1
        bucket = sub_map.setdefault(c["sub_key"], [c["sub"], 0])
        bucket[1] += 1

    alpha_subs = sorted(sub_map.items(), key=lambda kv: kv[0])
    top_subs = sorted(sub_map.items(), key=lambda kv: (-kv[1][1], kv[0]))[:8]
    ordered_cards = sorted(
        cards_data,
        key=lambda c: (c["created"] is None, -(c["created"] if c["created"] is not None else 0), c["title"].lower(), c["pid"]),
    )

    moon_svg = '<svg class="theme-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M13.5 9.8A5.7 5.7 0 0 1 6.2 2.5a5.8 5.8 0 1 0 7.3 7.3Z"/></svg>'
    sun_svg = '<svg class="theme-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/></svg>'
    search_svg = '<svg class="search-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="7" cy="7" r="4.8"/><path d="m10.7 10.7 3.3 3.3" stroke-linecap="round"/></svg>'

    parts = [
        '<div class="shell">',
        '<header class="masthead">',
        '<div class="masthead-top">',
        "<h1>Saved Reddit Archive</h1>",
        '<nav class="top-nav" aria-label="Archive utilities">',
        f'<a class="nav-link" href="queue.html">Queue ({queue_n})</a>',
        '<a class="nav-link" href="unresolved.csv">Unresolved CSV</a>',
        '<a class="nav-link" href="unrecognized.csv">Unrecognized CSV</a>',
        '<button type="button" id="theme-toggle" class="theme-toggle">'
        f'<span class="theme-state-dark">{moon_svg}<span>Dark mode</span></span>'
        f'<span class="theme-state-light">{sun_svg}<span>Light mode</span></span>'
        "</button>",
        "</nav>",
        "</div>",
        '<div class="ledger">',
        '<dl class="ledger-metrics" aria-label="Archive totals">',
        f'<div class="ledger-item"><dt>threads</dt><dd>{len(cards_data)}</dd></div>',
        f'<div class="ledger-item"><dt>subreddits</dt><dd>{len(sub_map)}</dd></div>',
        f'<div class="ledger-item"><dt>with media</dt><dd>{media_threads}</dd></div>',
        f'<div class="ledger-item"><dt>local text</dt><dd>{covered}/{total}</dd></div>',
        "</dl>",
        f'<p class="ledger-note">{posts} saved {"post" if posts == 1 else "posts"}, {saved_comments} saved {"comment" if saved_comments == 1 else "comments"}</p>',
        "</div>",
        "</header>",
        '<main id="main-content" tabindex="-1">',
        '<search class="controls" aria-label="Filter saved threads">',
        '<div class="controls-primary">',
        '<div class="search-wrap">',
        '<label for="search-input" class="visually-hidden">Search saved threads</label>',
        search_svg,
        '<input type="search" id="search-input" class="search-input" placeholder="Search titles, r/subreddits, authors, text, or IDs (press /)">',
        "</div>",
        '<label for="sub-select" class="visually-hidden">Filter by subreddit</label>',
        '<select id="sub-select" class="control-select">',
        f'<option value="all">All subreddits ({len(cards_data)})</option>',
    ]
    for sub_key, (sub_name, count) in alpha_subs:
        parts.append(f'<option value="{esc(sub_key)}">r/{esc(sub_name)} ({count})</option>')
    parts.extend([
        "</select>",
        '<label for="sort-select" class="visually-hidden">Sort threads</label>',
        '<select id="sort-select" class="control-select">',
        '<option value="newest">Newest first</option>',
        '<option value="oldest">Oldest first</option>',
        '<option value="added-newest">Date added (newest)</option>',
        '<option value="added-oldest">Date added (oldest)</option>',
        '<option value="comments">Most comments</option>',
        '<option value="sub">Subreddit (A-Z)</option>',
        '<option value="title">Title (A-Z)</option>',
        "</select>",
        '<div class="view-group" role="group" aria-label="View layout">',
        '<button type="button" class="view-btn" data-view-mode="grid" aria-pressed="true">Grid</button>',
        '<button type="button" class="view-btn" data-view-mode="list" aria-pressed="false">List</button>',
        "</div>",
        "</div>",
        '<div class="controls-secondary">',
        '<div class="filter-tabs" role="group" aria-label="Filter by content type">',
        '<button type="button" class="filter-tab" data-type-filter="all" aria-pressed="true">All</button>',
        f'<button type="button" class="filter-tab" data-type-filter="media" aria-pressed="false">With images <span class="tab-count">{media_threads}</span></button>',
        '<button type="button" class="filter-tab" data-type-filter="text" aria-pressed="false">Text posts</button>',
        f'<button type="button" class="filter-tab" data-type-filter="saved" aria-pressed="false">Saved comments <span class="tab-count">{saved_comments}</span></button>',
        *(
            [
                f'<button type="button" class="filter-tab" data-type-filter="recovered" aria-pressed="false">'
                f'Recovered <span class="tab-count">{recovered_n}</span></button>'
            ]
            if recovered_n > 0
            else []
        ),
        "</div>",
        "</div>",
    ])
    if len(top_subs) > 1:
        parts.append('<div class="sub-bar" aria-label="Top subreddits">')
        parts.append('<button type="button" class="sub-link" data-sub-filter="all" aria-pressed="true">All</button>')
        for sub_key, (sub_name, count) in top_subs:
            parts.append(
                f'<button type="button" class="sub-link" data-sub-filter="{esc(sub_key)}" aria-pressed="false">'
                f'r/{esc(sub_name)} <span class="sub-count">{count}</span></button>'
            )
        if len(alpha_subs) > len(top_subs):
            parts.append(
                f'<button type="button" id="all-subs-toggle" class="all-subs-toggle" '
                f'aria-expanded="false" aria-controls="all-subs-panel">All {len(alpha_subs)} subreddits</button>'
            )
        parts.append("</div>")
    parts.append("</search>")
    if len(alpha_subs) > len(top_subs):
        parts.append('<section id="all-subs-panel" class="all-subs-panel" aria-label="All subreddits" hidden>')
        parts.append('<nav class="all-subs-grid" aria-label="Subreddit directory">')
        for sub_key, (sub_name, count) in alpha_subs:
            parts.append(
                f'<button type="button" class="sub-link" data-sub-filter="{esc(sub_key)}" aria-pressed="false">'
                f'<span>r/{esc(sub_name)}</span><span class="sub-count">{count}</span></button>'
            )
        parts.append("</nav></section>")
    parts.extend([
        '<div class="results-bar">',
        f'<p id="results-status" aria-live="polite">Showing {len(cards_data)} of {len(cards_data)} {"thread" if len(cards_data) == 1 else "threads"}</p>',
        '<p id="sort-status" role="status" class="visually-hidden"></p>',
        '<button type="button" id="reset-filters" class="reset-btn" hidden>Reset filters</button>',
        "</div>",
    ])
    if not ordered_cards:
        parts.append('<div class="empty-state"><p>No saved threads yet.</p></div>')
    else:
        parts.append('<section id="thread-grid" class="thread-grid" aria-label="Saved threads">')
        parts.extend(_render_dashboard_card(card) for card in ordered_cards)
        parts.append("</section>")
        parts.append(
            '<div id="empty-state" class="empty-state" hidden>'
            "<p>No threads match the current search or filters.</p>"
            '<button type="button" id="empty-reset" class="reset-btn">Clear filters</button>'
            "</div>"
        )
    export_footer = f" · {export_n} export-only" if export_n else ""
    parts.extend([
        "</main>",
        '<footer class="site-footer">',
        f"<span>{posts} saved posts · {saved_comments} saved comments · {browser_n} browser captures{export_footer}</span>",
        "<span>Dates in UTC · Offline archive</span>",
        "</footer>",
        "</div>",
    ])
    return dashboard_page("Saved Reddit Archive", "".join(parts))


def render(root, catalog, errors, *, rewrite_threads=True):
    rows = iter_threads(catalog, root)
    queue = build_queue(catalog, root, errors, refresh=False)
    cards_data = []
    unresolved = []
    posts = saved_comments = browser_n = export_n = covered = 0
    for row in rows:
        item = row["item"]
        snap = row["snap"]
        pid = row["pid"]
        sub = (snap.get("sub") if snap else None) or row["sub"] or "Unknown"
        sub_key = sub.lower()
        posts += int(bool(item.get("post")))
        saved_comments += len(item.get("comments") or [])
        issue = errors.get(pid, "")
        present, available = set(), set()
        created = None
        author = ""
        body_snippet = ""
        thumb_rel = ""
        media_count = 0
        image_count = 0
        has_video = False
        comment_count = 0
        capped = False
        export_only = False
        recovered_label = ""
        recovered_title = ""
        if snap:
            if is_complete(snap):
                browser_n += 1
            elif snap.get("source") == "export":
                export_n += 1
                export_only = True
            rec = snap.get("recovered") if isinstance(snap.get("recovered"), dict) else None
            recovered_label = _format_recovered_label(rec)
            if recovered_label:
                rec_fields = ", ".join((rec or {}).get("fields") or [])
                recovered_title = f"Recovered fields: {rec_fields}" if rec_fields else recovered_label
            out_file = html_path(root, pid, snap.get("sub") or row["sub"])
            if rewrite_threads or not out_file.exists():
                present, available = render_thread(root, snap, set(item.get("comments") or []))
            else:
                present, available = _comment_coverage(snap)
            target = out_file.relative_to(root).as_posix()
            created = snap.get("created")
            date_str = date_text(created) or "undated"
            author = snap.get("author") or ""
            comment_count = len(snap.get("comments") or [])
            media_items = local_media_items(root, snap)
            has_video = local_video_path(root, snap) is not None
            image_count = len(media_items)
            media_count = image_count + (1 if has_video and image_count == 0 else 0)
            if media_items:
                thumb_rel = media_items[0]["rel"]
            raw_body = _one_line(snap.get("body") or "")
            if raw_body:
                body_snippet = raw_body[:240] + ("…" if len(raw_body) > 240 else "")
            capped = bool(snap.get("capped"))
        else:
            target = row["permalink"]
            date_str = "pending"
            raw_body = ""
        title = row["title"]
        if item.get("post"):
            if post_captured(snap):
                covered += 1
            else:
                unresolved.append(["post", pid, pid, row["permalink"], issue or "awaiting browser"])
        saved_links = []
        for cid in item.get("comments") or []:
            online = (item.get("comment_permalinks") or {}).get(cid) or row["permalink"]
            if cid in present:
                saved_links.append((cid, f"{target}#c-{cid}"))
                if cid in available:
                    covered += 1
                else:
                    unresolved.append(["comment", cid, pid, online, "saved comment removed"])
            else:
                saved_links.append((cid, online))
                reason = issue or "awaiting browser"
                if snap and cid not in present:
                    reason = "saved comment absent from thread"
                unresolved.append(["comment", cid, pid, online, reason])
        search_blob = _one_line(f"{title} r/{sub} {author} {pid} {recovered_label} {raw_body[:400]}").lower()
        added = item.get("added")
        if not isinstance(added, (int, float)):
            added = (snap or {}).get("added")
        if not isinstance(added, (int, float)):
            added = (snap or {}).get("captured")
        if not isinstance(added, (int, float)):
            rec_meta = (snap or {}).get("recovered")
            if isinstance(rec_meta, dict) and isinstance(rec_meta.get("at"), (int, float)):
                added = rec_meta["at"]
        added_val = float(added) if isinstance(added, (int, float)) else None
        cards_data.append(
            {
                "pid": pid,
                "sub": sub,
                "sub_key": sub_key,
                "title": title,
                "target": target,
                "created": float(created) if created is not None else None,
                "date_str": date_str,
                "added": added_val,
                "added_str": date_text(added_val),
                "added_full": datetime_text(added_val),
                "author": author,
                "comment_count": comment_count,
                "media_count": media_count,
                "image_count": image_count if snap else 0,
                "has_video": has_video if snap else False,
                "thumb_rel": thumb_rel,
                "body_snippet": body_snippet,
                "search_blob": search_blob,
                "saved_links": saved_links,
                "capped": capped,
                "export_only": export_only,
                "recovered_label": recovered_label,
                "recovered_title": recovered_title,
                "issue": issue,
            }
        )
    total = posts + saved_comments
    export_summary = f" {export_n} with your text from the export." if export_n else ""
    summary = (
        f"{posts} saved {'post' if posts == 1 else 'posts'} and "
        f"{saved_comments} saved {'comment' if saved_comments == 1 else 'comments'} across "
        f"{len(rows)} {'thread' if len(rows) == 1 else 'threads'}. "
        f"{browser_n} saved in the browser.{export_summary} "
        f"{len(queue)} still to open. {covered}/{total} saves have local text."
    )
    write(
        root / "index.html",
        _build_dashboard(
            cards_data,
            posts=posts,
            saved_comments=saved_comments,
            browser_n=browser_n,
            export_n=export_n,
            queue_n=len(queue),
            covered=covered,
            total=total,
            summary=summary,
        ),
    )
    queue_parts = [
        "<h1>Threads still to open</h1>",
        f"<p>{len(queue)} threads. Firefox opens them in this order, one at a time.</p>",
        '<p><a href="index.html">Back to the index</a></p><ol>',
    ]
    for row in queue:
        queue_parts.append(
            f'<li>r/{esc(row["sub"])} · <a href="{esc(row["permalink"])}">{esc(row["title"])}</a> '
            f"<small>{esc(row['pid'])}</small></li>"
        )
    queue_parts.append("</ol>")
    write(root / "queue.html", page("Threads still to open", "".join(queue_parts)))
    report_csv(root / "unresolved.csv", ["kind", "id", "thread_id", "permalink", "reason"], unresolved)
    report_csv(
        root / "unrecognized.csv",
        ["source", "row", "id", "permalink", "reason"],
        catalog.get("rejected") or [],
    )
    print(summary, flush=True)
    print(f"Open {root / 'index.html'}", flush=True)
    return summary


def report_csv(path, header, rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    write(path, buffer.getvalue())


def archive_thread(session, permalink, settings, clock, reopen=True):
    """Open one permalink, expand a bounded number of controls, and return a result tuple."""
    if reopen:
        session.open(permalink)
        clock(settings.expand_delay)
    wall = session.wall()
    if wall:
        return ("wall", wall)
    if session.missing():
        return ("missing",)
    merged = normalize_capture(session.extract())
    loaded = session.loaded_html()
    if not has_content(merged):
        return ("wall", "blocked")
    clicked = []
    continue_queue = []
    seen_continues = set()

    def record_continues(controls):
        for control in controls:
            if control.get("kind") == "continue":
                href = control.get("href") or ""
                if is_reddit_url(href) and href not in seen_continues:
                    seen_continues.add(href)
                    continue_queue.append(control)

    # Phase 1: expand in-page "more comments/replies" controls without navigating away.
    while len(clicked) < settings.max_expansions:
        controls = session.expansions()
        record_continues(controls)
        more_controls = [c for c in controls if c.get("kind") == "more"]
        nxt = next_expansion(more_controls, clicked, settings.max_expansions)
        if nxt is None:
            break
        clicked.append(nxt["id"])
        session.activate(nxt)
        clock(settings.expand_delay)
        wall = session.wall()
        if wall:
            return ("wall", wall)
        if session.missing():
            return ("missing",)
        extra = normalize_capture(session.extract())
        if has_content(extra):
            merged = merge_captures(merged, extra)
        loaded = session.loaded_html()

    # Capture any remaining controls on the main page before visiting "continue" links.
    final_controls = session.expansions()
    record_continues(final_controls)
    more_leftover = next_expansion(
        [c for c in final_controls if c.get("kind") == "more"],
        clicked,
        len(clicked) + 1,
    )

    # Phase 2: visit collected "continue this thread" links sequentially without reloading main page.
    continue_idx = 0
    while continue_idx < len(continue_queue) and len(clicked) < settings.max_expansions:
        nxt = continue_queue[continue_idx]
        continue_idx += 1
        clicked.append(nxt["id"])
        session.open(nxt["href"])
        clock(settings.expand_delay)
        wall = session.wall()
        if wall:
            return ("wall", wall)
        if not session.missing():
            extra = normalize_capture(session.extract())
            if has_content(extra):
                merged = merge_captures(merged, extra)
            record_continues(session.expansions())

    continue_leftover = continue_idx < len(continue_queue)
    merged["expansions"] = len(clicked)
    merged["capped"] = bool(more_leftover is not None or continue_leftover)
    return ("ok", merged, loaded)


def wait_until_clear(session, permalink, settings, clock):
    """Wait for the person at the keyboard. Returns ready, rate_limit, or gave_up."""
    opened_again = False
    ticks = 0
    calm = 0
    while True:
        clock(POLL_SECONDS)
        ticks += 1
        kind = session.wall()
        if kind == "rate_limit":
            return "rate_limit"
        if kind is None and session.has_thread():
            print("The page is clear. Continuing this thread.", flush=True)
            return "ready"
        if kind is None:
            calm += 1
            if calm >= 2 and not opened_again:
                print("The check looks finished, but the thread is not open. Opening it once.", flush=True)
                session.open(permalink)
                clock(settings.expand_delay)
                opened_again = True
                calm = 0
                continue
            if calm >= 2 and opened_again:
                return "gave_up"
        else:
            calm = 0
        if ticks % 12 == 0:
            print(
                "Still waiting. Complete the check in the Firefox window. "
                "Ctrl+C stops the run; the same command resumes later.",
                flush=True,
            )


def capture_with_pauses(session, permalink, settings, clock):
    reopen = True
    empty_passes = 0
    while True:
        result = archive_thread(session, permalink, settings, clock, reopen=reopen)
        if result[0] in {"ok", "missing"}:
            return result
        kind = result[1]
        if kind == "rate_limit":
            print(WALL_COPY["rate_limit"], flush=True)
            return ("rate_limit",)
        if kind == "blocked":
            empty_passes += 1
            if empty_passes > 1:
                print(
                    "Stopped: the thread page did not yield a post or comments, and this is not a login or human check.\n"
                    "Nothing else will be opened. Run the same command later. This thread stays on the checklist.",
                    flush=True,
                )
                return ("stopped",)
        print(WALL_COPY.get(kind, WALL_COPY["blocked"]), flush=True)
        state = wait_until_clear(session, permalink, settings, clock)
        if state == "rate_limit":
            print(WALL_COPY["rate_limit"], flush=True)
            return ("rate_limit",)
        if state == "gave_up":
            print(
                "Stopped: this page did not become the thread. Nothing else will be opened.\n"
                "Run the same command when you want to continue. This thread stays on the checklist.",
                flush=True,
            )
            return ("stopped",)
        reopen = not same_thread(session.current_url(), permalink)


def save_capture(root, catalog, row, capture, loaded, errors, *, fetcher=None, clock=None, delay=DEFAULT_EXPAND_DELAY):
    pid = row["pid"]
    item = row["item"]
    raw_sub = capture.get("sub")
    sub = raw_sub if raw_sub and raw_sub != "Unknown" else (item.get("sub") or "Unknown")
    permalink = item.get("permalink") or row.get("permalink")
    outbound = external_link(capture.get("url") or "", permalink)
    images = normalize_image_entries(capture.get("images") or [], outbound)
    old = load_snapshot(root, pid)
    now_ts = time.time()
    added_at = item.get("added") if isinstance(item.get("added"), (int, float)) else ((old or {}).get("added") or (old or {}).get("captured") or now_ts)
    snap = {
        "id": pid,
        "title": capture.get("title") or item.get("label") or f"Thread {pid}",
        "body": capture.get("body") or "",
        "author": capture.get("author") or "",
        "sub": sub,
        "created": capture.get("created"),
        "captured": now_ts,
        "added": added_at,
        "source": "browser",
        "complete": True,
        "own_post": bool((catalog.get("own") or {}).get(pid, {}).get("post")),
        "url": outbound,
        "images": images,
        "video_url": _normalize_video_url(capture.get("video_url") or ""),
        "removed": bool(capture.get("removed")),
        "comments": capture.get("comments") or [],
        "permalink": permalink,
        "expansions": int(capture.get("expansions") or 0),
        "capped": bool(capture.get("capped")),
    }
    snap = merge_own_comments(snap, (catalog.get("own") or {}).get(pid), pid)
    if old:
        snap = _preserve_recovered_fields(snap, old)
        old_sub = old.get("sub") or ""
        old_items = local_media_items(root, old)
        old_video = local_video_path(root, old)
        if sub_folder(old_sub) != sub_folder(sub):
            html_path(root, pid, old_sub).unlink(missing_ok=True)
            page_path(root, pid, old_sub).unlink(missing_ok=True)
            moved = []
            for idx, m in enumerate(old_items, start=1):
                new_m = media_path(root, pid, sub, m["path"].suffix, index=idx if len(old_items) > 1 else None)
                new_m.parent.mkdir(parents=True, exist_ok=True)
                os.replace(m["path"], new_m)
                moved.append({"path": new_m.relative_to(root).as_posix(), "url": m["url"], "caption": m["caption"]})
            if moved:
                snap["media_items"] = moved
                snap["media"] = moved[0]["path"]
            if old_video is not None:
                new_v = media_path(root, pid, sub, old_video.suffix)
                new_v.parent.mkdir(parents=True, exist_ok=True)
                os.replace(old_video, new_v)
                snap["video"] = new_v.relative_to(root).as_posix()
        else:
            if old_items:
                snap["media_items"] = [{"path": m["rel"], "url": m["url"], "caption": m["caption"]} for m in old_items]
                snap["media"] = old_items[0]["rel"]
            if old_video is not None:
                snap["video"] = old_video.relative_to(root).as_posix()
        if not snap.get("video_url") and old.get("video_url"):
            snap["video_url"] = old["video_url"]
    write(page_path(root, pid, sub), loaded or "")
    download_post_image(root, snap, fetcher=fetcher, item=item, clock=clock, delay=delay)
    download_post_video(root, snap, item=item)
    write_json(data_path(root, pid), snap)
    errors.pop(pid, None)
    write_json(root / "errors.json", errors)
    return snap


def fetch_missing_saved_comments(session, row, capture, settings, clock):
    """Open direct permalinks for any saved comments absent from the main thread capture."""
    item = row["item"]
    saved_cids = item.get("comments") or []
    if not saved_cids:
        return ("ok", capture)
    present = {comment["id"] for comment in capture.get("comments") or []}
    missing_cids = [cid for cid in saved_cids if cid not in present]
    if not missing_cids:
        return ("ok", capture)
    permalinks = item.get("comment_permalinks") or {}
    shallow_settings = Settings(
        delay=settings.delay,
        expand_delay=settings.expand_delay,
        max_expansions=0,
        limit=settings.limit,
        refresh=settings.refresh,
        profile=settings.profile,
    )
    merged = capture
    for cid in missing_cids:
        url = permalinks.get(cid)
        if not url or not is_reddit_url(url):
            continue
        target = comment_context_url(url)
        print(f"  Fetching saved comment {cid} directly: {target}", flush=True)
        clock(settings.expand_delay)
        outcome = capture_with_pauses(session, target, shallow_settings, clock)
        if outcome[0] == "ok":
            merged = merge_captures(merged, outcome[1])
        elif outcome[0] == "missing":
            continue
        else:
            return (outcome[0], merged)
    return ("ok", merged)


def resolve_saved_target(user, saved_url=None):
    username = (user or "").strip().lstrip("/")
    if username.lower().startswith("user/"):
        username = username[5:]
    elif username.lower().startswith("u/"):
        username = username[2:]
    username = username.strip("/")
    if saved_url:
        if not is_reddit_url(saved_url):
            raise ValueError("--saved-url must be a Reddit http(s) URL.")
        path = urlsplit(saved_url).path
        match = re.match(r"^/(?:user|u)/([^/]+)/saved(?:/|$)", path, re.I)
        target_user = match.group(1) if match else username
        return saved_url, target_user
    if not username:
        raise ValueError("--user cannot be empty when --scrape-saved, --check-saved, or --unsave is used.")
    return f"https://www.reddit.com/user/{quote(username, safe='_-')}/saved/", username


def same_saved_page(current_url, saved_url):
    if not is_reddit_url(current_url):
        return False
    cur_path = re.sub(r"^/u/", "/user/", urlsplit(current_url).path.rstrip("/").lower())
    want_path = re.sub(r"^/u/", "/user/", urlsplit(saved_url).path.rstrip("/").lower())
    if cur_path == want_path:
        return True
    return want_path.endswith("/saved") and cur_path.startswith(want_path + "/")


def is_empty_saved_page(info):
    if info.get("hasNoResults"):
        return True
    excerpt = (info.get("excerpt") or "").lower()
    return any(phrase in excerpt for phrase in EMPTY_SAVED_PHRASES)


def classify_saved_page(info, *, target_user="", status=None):
    url = info.get("url") or ""
    title = info.get("title") or ""
    excerpt = info.get("excerpt") or ""
    alerts = info.get("alerts") or ""
    challenge_form = bool(info.get("challengeForm"))
    logged_in = bool(info.get("loggedIn"))
    current_user = (info.get("currentUser") or "").strip()
    has_feed = bool(info.get("hasFeed"))
    has_items = bool(info.get("hasItems"))

    if status == 429:
        return "rate_limit"
    if any(phrase in alerts.lower() for phrase in RATE_PHRASES):
        return "rate_limit"
    visible = f"{title.lower()} {excerpt.lower()}"
    if any(phrase in visible for phrase in RATE_PHRASES):
        return "rate_limit"
    if any(phrase in visible for phrase in HUMAN_PHRASES):
        return "human_check"
    if challenge_form:
        return "captcha"
    try:
        path = urlsplit(url).path.lower() if url else ""
    except ValueError:
        path = ""
    if path == "/login" or path.startswith("/login/") or path.startswith("/register"):
        return "login"
    if not logged_in:
        return "login"
    if target_user and current_user and current_user.lower() != target_user.lower():
        return "wrong_user"
    if not has_feed and not has_items and not is_empty_saved_page(info):
        if status and status >= 400:
            return "blocked"
        if any(phrase in title.lower() for phrase in ("log in", "sign up", "sign in")):
            return "login"
    return None


def normalize_saved_item(raw):
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if kind not in {"post", "comment"}:
        return None
    raw_url = str(raw.get("permalink") or "").strip()
    if not raw_url:
        return None
    parts = urlsplit(raw_url)
    clean_url = urlunsplit((parts.scheme or "https", parts.netloc or "www.reddit.com", parts.path, "", ""))
    try:
        pid, cid, sub, slug_label, permalink = parse_saved_row(
            kind,
            {"id": str(raw.get("id") or ""), "permalink": clean_url},
        )
    except ValueError:
        return None
    if sub == "Unknown" and raw.get("sub"):
        sub = str(raw.get("sub")).removeprefix("r/").strip() or "Unknown"
    raw_title = str(raw.get("title") or "").strip()
    if kind == "comment":
        label = raw_title if slug_label.lower() == "comment" else (slug_label or raw_title)
        slug = ""
    else:
        slug = slug_label
        label = raw_title or slug_label
    return {
        "kind": kind,
        "pid": pid,
        "cid": cid,
        "sub": sub,
        "label": label,
        "slug": slug,
        "permalink": permalink,
    }


def is_saved_item_known(catalog, parsed):
    item = (catalog.get("threads") or {}).get(parsed["pid"])
    if not item:
        return False
    if parsed["kind"] == "post":
        return bool(item.get("post"))
    return parsed["cid"] in (item.get("comments") or [])


def apply_saved_items(root, catalog, errors, parsed_items, *, ensure_file=False):
    added_posts = 0
    added_comments = 0
    errors_changed = False
    base_added = time.time()
    for idx, parsed in enumerate(parsed_items):
        pid = parsed["pid"]
        cid = parsed["cid"]
        sub = parsed["sub"]
        label = parsed["label"]
        slug = parsed.get("slug") if "slug" in parsed else ("" if parsed["kind"] == "comment" else label)
        link = thread_permalink(sub, pid, "" if parsed["kind"] == "comment" else slug)
        item = remember_thread(catalog, pid, sub, label, link, added=base_added - idx * 0.001)
        if errors.get(pid) == "not found":
            errors.pop(pid, None)
            errors_changed = True
        if parsed["kind"] == "post":
            if not item.get("post"):
                item["post"] = True
                added_posts += 1
            if link and (not item.get("permalink") or slug):
                item["permalink"] = link
        else:
            if cid not in item["comments"]:
                item["comments"].append(cid)
                added_comments += 1
            item["comment_permalinks"][cid] = parsed["permalink"]
            snap = load_snapshot(root, pid)
            if snap and is_complete(snap):
                present = {comment["id"] for comment in snap.get("comments") or []}
                if cid in present:
                    render_thread(root, snap, set(item["comments"]))
                else:
                    snap["complete"] = False
                    write_json(data_path(root, pid), snap)
    dest = root / "inventory.json"
    if added_posts or added_comments or (ensure_file and not dest.exists()):
        write_json(dest, catalog)
    if errors_changed:
        write_json(root / "errors.json", errors)
    return added_posts, added_comments


def _is_transient_nav_error(error):
    text = str(error).lower()
    return "execution context was destroyed" in text or "cannot find context" in text


def wait_until_saved_clear(session, saved_url, target_user, settings, clock):
    """Wait for the person to log in or clear a challenge on the saved tab."""
    opened_again = False
    ticks = 0
    calm = 0
    while True:
        clock(POLL_SECONDS)
        ticks += 1
        try:
            info = session.saved_state()
        except BrowserClosed:
            raise
        except Exception as error:
            if _is_transient_nav_error(error):
                calm = 0
                continue
            raise
        kind = classify_saved_page(info, target_user=target_user, status=getattr(session, "status", None))
        if kind == "rate_limit":
            return "rate_limit"
        if kind is None:
            if same_saved_page(info.get("url") or "", saved_url):
                if info.get("hasFeed") or info.get("hasItems") or is_empty_saved_page(info):
                    print("The saved tab is ready. Checking for new saves.", flush=True)
                    return "ready"
            calm += 1
            if calm >= 2 and not opened_again:
                print(f"Logged in. Opening {saved_url}.", flush=True)
                session.open_saved(saved_url)
                clock(settings.expand_delay)
                opened_again = True
                calm = 0
                continue
            if calm >= 2 and opened_again:
                if same_saved_page(info.get("url") or "", saved_url):
                    return "ready"
                return "gave_up"
        else:
            calm = 0
        if ticks % 12 == 0:
            print(
                "Still waiting. Log in or complete the check in the Firefox window. "
                "Ctrl+C stops the run; finished work is saved.",
                flush=True,
            )


def _print_saved_wall(kind, saved_url, info):
    if kind == "login":
        print(
            f"Paused: Reddit requires you to be logged in to view {saved_url}.\n"
            "Log in to your account in the Firefox window. This script will wait and will not click past it.\n"
            "You can also press Ctrl+C and run the same command again; the Firefox profile keeps the login.",
            flush=True,
        )
    elif kind == "wrong_user":
        current_user = (info.get("currentUser") or "").strip()
        print(
            f"Paused: Firefox is logged in as u/{current_user}.\n"
            "Switch to the target account in the Firefox window, or press Ctrl+C and re-run with --user.",
            flush=True,
        )
    else:
        print(WALL_COPY.get(kind, WALL_COPY["blocked"]), flush=True)


def _call_saved_step(fn, settings, clock):
    for attempt in range(3):
        try:
            return fn()
        except BrowserClosed:
            raise
        except Exception as error:
            if attempt < 2 and _is_transient_nav_error(error):
                clock(settings.expand_delay)
                continue
            raise


def scan_saved_page(session, catalog, saved_url, target_user, settings, clock, *, full_scan=False, collected=None):
    """Open saved_url in session, pause for login/checks if needed, and collect saved items."""
    if collected is None:
        collected = []
    session.open_saved(saved_url)
    clock(settings.expand_delay)
    info = _call_saved_step(session.saved_state, settings, clock)
    wall = classify_saved_page(info, target_user=target_user, status=getattr(session, "status", None))
    if wall == "rate_limit":
        print(WALL_COPY["rate_limit"], flush=True)
        return ("rate_limit", collected, 0)
    if wall is not None or not same_saved_page(info.get("url") or "", saved_url):
        if wall is not None:
            _print_saved_wall(wall, saved_url, info)
        else:
            print(f"Paused: Firefox is not on {saved_url}. Waiting for the saved tab to load.", flush=True)
        state = wait_until_saved_clear(session, saved_url, target_user, settings, clock)
        if state == "rate_limit":
            print(WALL_COPY["rate_limit"], flush=True)
            return ("rate_limit", collected, 0)
        if state == "gave_up":
            print("Stopped: could not reach the saved tab. Run the same command to try again.", flush=True)
            return ("stopped", collected, 0)
        info = _call_saved_step(session.saved_state, settings, clock)

    seen_keys = set()
    consecutive_known = 0
    pages = 0
    iterations = 0
    stalled_scrolls = 0
    reported_bucket = 0
    max_iterations = MAX_SAVED_PAGES * 2

    while pages < MAX_SAVED_PAGES and iterations < max_iterations:
        iterations += 1
        payload = _call_saved_step(session.extract_saved, settings, clock) or {}
        raw_items = payload.get("items") or []
        next_url = payload.get("nextUrl") or ""
        pending = bool(payload.get("pending"))
        added_this_pass = 0
        caught_up = False
        for raw in raw_items:
            parsed = normalize_saved_item(raw)
            if parsed is None:
                continue
            key = (parsed["kind"], parsed["pid"], parsed["cid"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            added_this_pass += 1
            if is_saved_item_known(catalog, parsed):
                consecutive_known += 1
                if not full_scan and consecutive_known >= SAVED_KNOWN_STREAK:
                    caught_up = True
                    break
            else:
                consecutive_known = 0
                collected.append(parsed)
        if added_this_pass or next_url:
            pages += 1
        bucket = len(seen_keys) // 50
        if bucket > reported_bucket and not caught_up:
            reported_bucket = bucket
            print(
                f"  Scanned {len(seen_keys)} items so far ({len(collected)} new)...",
                flush=True,
            )
        if caught_up:
            break
        if next_url:
            if not is_reddit_url(next_url):
                break
            stalled_scrolls = 0
            clock(settings.expand_delay)
            session.open_saved(next_url)
            clock(settings.expand_delay)
        else:
            if not raw_items and not pending and is_empty_saved_page(info):
                break
            if added_this_pass == 0:
                stalled_scrolls += 1
                max_stalls = MAX_SAVED_PENDING_STALLS if pending else MAX_SAVED_STALLS
                if stalled_scrolls >= max_stalls:
                    break
            else:
                stalled_scrolls = 0
            session.scroll_saved()
            clock(settings.expand_delay)
        info = _call_saved_step(session.saved_state, settings, clock)
        wall = classify_saved_page(info, target_user=target_user, status=getattr(session, "status", None))
        if wall == "rate_limit":
            print(WALL_COPY["rate_limit"], flush=True)
            return ("rate_limit", collected, len(seen_keys))
        if wall is not None:
            _print_saved_wall(wall, saved_url, info)
            state = wait_until_saved_clear(session, saved_url, target_user, settings, clock)
            if state == "rate_limit":
                print(WALL_COPY["rate_limit"], flush=True)
                return ("rate_limit", collected, len(seen_keys))
            if state == "gave_up":
                print("Stopped: lost the saved tab while scanning. Saves already found are kept.", flush=True)
                return ("stopped", collected, len(seen_keys))
            info = _call_saved_step(session.saved_state, settings, clock)
    return ("ok", collected, len(seen_keys))


def check_saved(
    root,
    catalog,
    errors,
    settings,
    *,
    saved_url,
    target_user,
    full_scan=False,
    scrape_mode=False,
    session_factory=None,
    clock,
    session=None,
    will_browse=False,
):
    owns_session = session is None
    if owns_session:
        session = session_factory()
    collected = []
    status = "ok"
    scanned = 0
    try:
        if scrape_mode:
            print(f"Scraping {saved_url} for saved posts and comments...", flush=True)
        else:
            print(f"Checking {saved_url} for new saves...", flush=True)
        status, collected, scanned = scan_saved_page(
            session,
            catalog,
            saved_url,
            target_user,
            settings,
            clock,
            full_scan=full_scan,
            collected=collected,
        )
    finally:
        added_posts, added_comments = apply_saved_items(
            root,
            catalog,
            errors,
            collected,
            ensure_file=(status == "ok"),
        )
        if owns_session:
            close = getattr(session, "close", None)
            if close:
                close()
    total_added = added_posts + added_comments
    action_past = "Scraped" if scrape_mode else "Checked"
    hint_flag = "--scrape-saved --browse" if scrape_mode else "--check-saved --browse"
    if total_added:
        print(
            f"{action_past} {saved_url} (scanned {scanned} {'item' if scanned == 1 else 'items'}): "
            f"added {added_posts} saved {'post' if added_posts == 1 else 'posts'} and "
            f"{added_comments} saved {'comment' if added_comments == 1 else 'comments'} to inventory.json.",
            flush=True,
        )
        if not will_browse and status == "ok":
            print(f"Run with --browse (or {hint_flag}) to archive queued threads.", flush=True)
    elif status == "ok":
        if scrape_mode and scanned == 0:
            print(f"Scraped {saved_url}: no saved items found on the page.", flush=True)
        elif scrape_mode:
            print(
                f"Scraped {saved_url} (scanned {scanned} {'item' if scanned == 1 else 'items'}): "
                f"all {scanned} {'item is' if scanned == 1 else 'items are'} already in inventory.json.",
                flush=True,
            )
        else:
            print(
                f"Checked {saved_url} (scanned {scanned} {'item' if scanned == 1 else 'items'}): no new saves found.",
                flush=True,
            )
    return 0 if status == "ok" else 2


def scrape_saved(
    root,
    catalog,
    errors,
    settings,
    *,
    saved_url,
    target_user,
    session_factory=None,
    clock,
    session=None,
    will_browse=False,
):
    """Scrape the full /saved/ page in Firefox and update inventory.json."""
    return check_saved(
        root,
        catalog,
        errors,
        settings,
        saved_url=saved_url,
        target_user=target_user,
        full_scan=True,
        scrape_mode=True,
        session_factory=session_factory,
        clock=clock,
        session=session,
        will_browse=will_browse,
    )


def _to_old_reddit_url(url):
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if host in {"www.reddit.com", "reddit.com", "new.reddit.com", "m.reddit.com", "np.reddit.com"}:
        return urlunsplit((parts.scheme or "https", "old.reddit.com", parts.path, parts.query, parts.fragment))
    return ""


def _check_unsave_auth_wall(info, *, target_user="", status=None):
    url = info.get("url") or ""
    title = info.get("title") or ""
    excerpt = info.get("excerpt") or ""
    alerts = info.get("alerts") or ""
    challenge_form = bool(info.get("challengeForm"))
    logged_in = bool(info.get("loggedIn"))
    current_user = (info.get("currentUser") or "").strip()

    if status == 429 or any(phrase in alerts.lower() for phrase in RATE_PHRASES):
        return "rate_limit"
    visible = f"{title.lower()} {excerpt.lower()}"
    if any(phrase in visible for phrase in RATE_PHRASES):
        return "rate_limit"
    if any(phrase in visible for phrase in HUMAN_PHRASES):
        return "human_check"
    if challenge_form:
        return "captcha"
    try:
        path = urlsplit(url).path.lower() if url else ""
    except ValueError:
        path = ""
    if path == "/login" or path.startswith("/login/") or path.startswith("/register"):
        return "login"
    if not logged_in:
        return "login"
    if target_user and current_user and current_user.lower() != target_user.lower():
        return "wrong_user"
    if status and status >= 400 and not info.get("hasItems") and not info.get("hasFeed"):
        return "blocked"
    return None


def _wait_until_unsave_auth_clear(session, return_url, target_user, settings, clock):
    opened_again = False
    ticks = 0
    calm = 0
    while True:
        clock(POLL_SECONDS)
        ticks += 1
        try:
            info = session.saved_state()
        except BrowserClosed:
            raise
        except Exception as error:
            if _is_transient_nav_error(error):
                calm = 0
                continue
            raise
        kind = _check_unsave_auth_wall(info, target_user=target_user, status=getattr(session, "status", None))
        if kind == "rate_limit":
            return "rate_limit"
        if kind is None:
            current_url = info.get("url") or ""
            if same_thread(current_url, return_url) or same_saved_page(current_url, return_url):
                return "ready"
            calm += 1
            if calm >= 2 and not opened_again:
                print(f"Authenticated. Reopening {return_url}.", flush=True)
                session.open(return_url)
                clock(settings.expand_delay)
                opened_again = True
                calm = 0
                continue
            if calm >= 2 and opened_again:
                return "ready" if is_reddit_url(current_url) else "gave_up"
        else:
            calm = 0
        if ticks % 12 == 0:
            print(
                "Still waiting. Log in or complete the check in the Firefox window. "
                "Ctrl+C stops the run; finished work is saved.",
                flush=True,
            )


def _ensure_unsave_auth(session, return_url, target_user, settings, clock):
    if not hasattr(session, "saved_state"):
        return "ok"
    info = session.saved_state()
    wall = _check_unsave_auth_wall(info, target_user=target_user, status=getattr(session, "status", None))
    if wall is None:
        return "ok"
    if wall == "rate_limit":
        print(WALL_COPY["rate_limit"], flush=True)
        return "rate_limit"
    _print_saved_wall(wall, return_url, info)
    state = _wait_until_unsave_auth_clear(session, return_url, target_user, settings, clock)
    if state == "rate_limit":
        print(WALL_COPY["rate_limit"], flush=True)
        return "rate_limit"
    if state != "ready":
        print("Stopped: could not verify logged-in Reddit session for unsaving.", flush=True)
        return "stopped"
    return "ok"


def _unsave_via_permalink(session, kind, target_id, url, settings, clock, *, target_user="", try_old_fallback=True):
    """Open url (and optional old.reddit.com fallback) to unsave one post or comment."""
    if not url or not is_reddit_url(url):
        return "not_found"
    candidates = [url]
    if try_old_fallback:
        old_url = _to_old_reddit_url(url)
        if old_url and old_url != url:
            candidates.append(old_url)
    last_result = "not_found"
    for idx, target_url in enumerate(candidates):
        if idx > 0:
            clock(settings.expand_delay)
        outcome = capture_with_pauses(session, target_url, settings, clock)
        if outcome[0] == "missing":
            last_result = "not_found"
            continue
        if outcome[0] != "ok":
            return outcome[0]
        auth = _ensure_unsave_auth(session, target_url, target_user, settings, clock)
        if auth != "ok":
            return auth
        clock(settings.expand_delay)
        res = session.unsave_item(kind, target_id)
        if res in {"unsaved", "already_unsaved", "rate_limit"}:
            return res
        last_result = res
        if res not in {"not_found", "no_control", "failed"}:
            break
    return last_result


def unsave_after_browse(root, catalog, errors, row, snap, session, settings, clock):
    """Unsave eligible saved post and saved comments for row right after archiving."""
    pid = row["pid"]
    item = row["item"]
    target_user = getattr(settings, "target_user", "")
    post_reason = post_unsave_reason(root, snap, item, pid=pid, errors=errors, refresh=settings.refresh) if item.get("post") else "not a saved post"
    if item.get("post"):
        if post_reason is None:
            auth = _ensure_unsave_auth(session, row["permalink"], target_user, settings, clock)
            if auth != "ok":
                return auth
            clock(settings.expand_delay)
            res = session.unsave_item("post", pid)
            if res in {"not_found", "no_control", "failed"}:
                reopen_needed = not hasattr(session, "current_url") or not same_thread(session.current_url(), row["permalink"])
                if reopen_needed:
                    res = _unsave_via_permalink(
                        session,
                        "post",
                        pid,
                        row["permalink"],
                        settings,
                        clock,
                        target_user=target_user,
                    )
                else:
                    old_url = _to_old_reddit_url(row["permalink"])
                    if old_url:
                        res = _unsave_via_permalink(
                            session,
                            "post",
                            pid,
                            old_url,
                            settings,
                            clock,
                            target_user=target_user,
                            try_old_fallback=False,
                        )
            if res in {"rate_limit", "stopped"}:
                return res
            if res == "unsaved":
                mark_item_unsaved(root, catalog, "post", pid)
                print(f"  Unsaved post {pid} from Reddit.", flush=True)
            elif res == "already_unsaved":
                mark_item_unsaved(root, catalog, "post", pid)
                print(f"  Post {pid} was already unsaved on Reddit.", flush=True)
            else:
                detail = getattr(session, "last_unsave_detail", "")
                why = f"{res}: {detail}" if detail else res
                print(f"  Could not unsave post {pid} ({why}); leaving saved on Reddit.", flush=True)
        elif post_reason != "already marked unsaved":
            print(f"  Skipping unsave for post {pid}: {post_reason}.", flush=True)

    for cid in item.get("comments") or []:
        c_reason = comment_unsave_reason(root, snap, item, pid=pid, cid=cid, errors=errors, refresh=settings.refresh)
        if c_reason is not None:
            if c_reason != "already marked unsaved":
                print(f"  Skipping unsave for comment {cid}: {c_reason}.", flush=True)
            continue
        c_url = (item.get("comment_permalinks") or {}).get(cid) or row["permalink"]
        auth = _ensure_unsave_auth(session, c_url, target_user, settings, clock)
        if auth != "ok":
            return auth
        clock(settings.expand_delay)
        res = session.unsave_item("comment", cid)
        if res in {"not_found", "no_control", "failed"}:
            direct_url = comment_context_url(c_url) if c_url and is_reddit_url(c_url) else row["permalink"]
            clock(settings.expand_delay)
            res = _unsave_via_permalink(
                session,
                "comment",
                cid,
                direct_url,
                settings,
                clock,
                target_user=target_user,
            )
        if res in {"rate_limit", "stopped"}:
            return res
        if res == "unsaved":
            mark_item_unsaved(root, catalog, "comment", pid, cid)
            print(f"  Unsaved comment {cid} from Reddit.", flush=True)
        elif res == "already_unsaved":
            mark_item_unsaved(root, catalog, "comment", pid, cid)
            print(f"  Comment {cid} was already unsaved on Reddit.", flush=True)
        else:
            detail = getattr(session, "last_unsave_detail", "")
            why = f"{res}: {detail}" if detail else res
            print(f"  Could not unsave comment {cid} ({why}); leaving saved on Reddit.", flush=True)
    return "ok"


def unsave_from_saved(
    root,
    catalog,
    errors,
    settings,
    *,
    saved_url,
    target_user,
    clock,
    session=None,
    session_factory=None,
):
    """Scan /saved/ in Firefox and unsave already-backed-up posts and comments."""
    candidates, skipped, already_unsaved = summarize_unsave_status(
        root, catalog, errors, refresh=settings.refresh
    )
    if not candidates:
        print(
            f"No backed-up posts or comments are eligible to unsave. "
            f"Already marked unsaved: {already_unsaved}.",
            flush=True,
        )
        if skipped:
            summary = ", ".join(f"{reason}: {count}" for reason, count in sorted(skipped.items()))
            print(f"Skipped (not eligible): {summary}.", flush=True)
        return 0

    eligible_by_key = {(c["kind"], c["pid"], c["cid"]): c for c in candidates}
    owns_session = session is None
    if owns_session:
        session = session_factory()

    unsaved_posts = 0
    unsaved_comments = 0
    already_remote = 0
    failed = 0
    deferred = []
    seen_keys = set()
    status = "ok"

    try:
        print(
            f"Opening {saved_url} to unsave up to {len(candidates)} backed-up "
            f"{'item' if len(candidates) == 1 else 'items'}.",
            flush=True,
        )
        session.open_saved(saved_url)
        clock(settings.expand_delay)
        info = session.saved_state()
        wall = classify_saved_page(info, target_user=target_user, status=getattr(session, "status", None))
        if wall == "rate_limit":
            print(WALL_COPY["rate_limit"], flush=True)
            return 2
        if wall is not None or not same_saved_page(info.get("url") or "", saved_url):
            if wall is not None:
                _print_saved_wall(wall, saved_url, info)
            else:
                print(f"Paused: Firefox is not on {saved_url}. Waiting for the saved tab to load.", flush=True)
            state = wait_until_saved_clear(session, saved_url, target_user, settings, clock)
            if state == "rate_limit":
                print(WALL_COPY["rate_limit"], flush=True)
                return 2
            if state == "gave_up":
                print("Stopped: could not reach the saved tab. Run the same command to try again.", flush=True)
                return 2

        pages = 0
        stalled_scrolls = 0
        reloaded_after_unsave = False
        max_pages = max(MAX_SAVED_PAGES, MAX_UNSAVE_PAGES)

        while pages < max_pages:
            pages += 1
            payload = session.extract_saved() or {}
            raw_items = payload.get("items") or []
            next_url = payload.get("nextUrl") or ""
            added_this_pass = 0
            unsaved_on_page = 0

            for raw in raw_items:
                parsed = normalize_saved_item(raw)
                if parsed is None:
                    continue
                key = (parsed["kind"], parsed["pid"], parsed["cid"])
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                added_this_pass += 1

                entry = eligible_by_key.get(key)
                if entry is None:
                    continue
                total_unsaved = unsaved_posts + unsaved_comments
                if settings.limit is not None and total_unsaved >= settings.limit:
                    break

                clock(settings.expand_delay)
                res = session.unsave_item(parsed["kind"], entry["target_id"])
                if res == "rate_limit":
                    print(WALL_COPY["rate_limit"], flush=True)
                    status = "rate_limit"
                    break
                if res == "unsaved":
                    mark_item_unsaved(root, catalog, parsed["kind"], parsed["pid"], parsed["cid"])
                    if parsed["kind"] == "post":
                        unsaved_posts += 1
                    else:
                        unsaved_comments += 1
                    unsaved_on_page += 1
                    reloaded_after_unsave = False
                    print(
                        f"  Unsaved {parsed['kind']} {entry['target_id']} (r/{parsed['sub']}).",
                        flush=True,
                    )
                elif res == "already_unsaved":
                    mark_item_unsaved(root, catalog, parsed["kind"], parsed["pid"], parsed["cid"])
                    already_remote += 1
                    print(
                        f"  Already unsaved on Reddit: {parsed['kind']} {entry['target_id']}.",
                        flush=True,
                    )
                elif res in {"not_found", "no_control", "failed"}:
                    deferred.append(entry)
                else:
                    failed += 1
                    detail = getattr(session, "last_unsave_detail", "")
                    why = f"{res}: {detail}" if detail else res
                    print(
                        f"  Could not unsave {parsed['kind']} {entry['target_id']} ({why}); leaving saved on Reddit.",
                        flush=True,
                    )

            if status != "ok":
                break
            total_unsaved = unsaved_posts + unsaved_comments
            if settings.limit is not None and total_unsaved >= settings.limit:
                print(
                    f"Stopped after unsaving {settings.limit} {'item' if settings.limit == 1 else 'items'}. "
                    "Run the same command to continue.",
                    flush=True,
                )
                break

            if next_url:
                if not is_reddit_url(next_url):
                    break
                if added_this_pass == 0 and unsaved_on_page == 0:
                    break
                stalled_scrolls = 0
                clock(settings.expand_delay)
                session.open_saved(next_url)
                clock(settings.expand_delay)
            else:
                if added_this_pass == 0:
                    stalled_scrolls += 1
                    if stalled_scrolls >= 3:
                        break
                else:
                    stalled_scrolls = 0
                session.scroll_saved()
                clock(settings.expand_delay)

            info = session.saved_state()
            wall = classify_saved_page(info, target_user=target_user, status=getattr(session, "status", None))
            if wall == "rate_limit":
                print(WALL_COPY["rate_limit"], flush=True)
                status = "rate_limit"
                break
            if wall is not None:
                _print_saved_wall(wall, saved_url, info)
                state = wait_until_saved_clear(session, saved_url, target_user, settings, clock)
                if state == "rate_limit":
                    print(WALL_COPY["rate_limit"], flush=True)
                    status = "rate_limit"
                    break
                if state == "gave_up":
                    print("Stopped: lost the saved tab while unsaving. Finished unsaves are recorded.", flush=True)
                    status = "stopped"
                    break
            if is_empty_saved_page(info):
                if next_url and (unsaved_posts + unsaved_comments) > 0 and not reloaded_after_unsave:
                    # On Old Reddit, unsaving the final item on a page can invalidate its ?after= cursor;
                    # reload the base /saved/ page once so remaining items shift back into view.
                    reloaded_after_unsave = True
                    session.open_saved(saved_url)
                    clock(settings.expand_delay)
                    continue
                break

        # Handle eligible items seen on /saved/ that lacked an inline unsave control (e.g. profile comments).
        if status == "ok" and deferred and (settings.limit is None or (unsaved_posts + unsaved_comments) < settings.limit):
            print(
                f"Opening {len(deferred)} deferred {'item' if len(deferred) == 1 else 'items'} "
                "via permalink to unsave.",
                flush=True,
            )
            shallow_settings = Settings(
                delay=settings.delay,
                expand_delay=settings.expand_delay,
                max_expansions=0,
                limit=settings.limit,
                refresh=settings.refresh,
                profile=settings.profile,
                unsave=settings.unsave,
                target_user=target_user,
            )
            for idx, entry in enumerate(deferred):
                if settings.limit is not None and (unsaved_posts + unsaved_comments) >= settings.limit:
                    break
                clock(settings.delay)
                target_url = (
                    comment_context_url(entry["permalink"])
                    if entry["kind"] == "comment" and entry["permalink"]
                    else entry["permalink"]
                )
                print(f"  [deferred {idx + 1}/{len(deferred)}] {target_url}", flush=True)
                res = _unsave_via_permalink(
                    session,
                    entry["kind"],
                    entry["target_id"],
                    target_url,
                    shallow_settings,
                    clock,
                    target_user=target_user,
                )
                if res in {"rate_limit", "stopped"}:
                    status = res
                    break
                if res == "unsaved":
                    mark_item_unsaved(root, catalog, entry["kind"], entry["pid"], entry["cid"])
                    if entry["kind"] == "post":
                        unsaved_posts += 1
                    else:
                        unsaved_comments += 1
                    print(f"  Unsaved {entry['kind']} {entry['target_id']} from Reddit.", flush=True)
                elif res == "already_unsaved":
                    mark_item_unsaved(root, catalog, entry["kind"], entry["pid"], entry["cid"])
                    already_remote += 1
                    print(f"  Already unsaved on Reddit: {entry['kind']} {entry['target_id']}.", flush=True)
                else:
                    failed += 1
                    detail = getattr(session, "last_unsave_detail", "")
                    why = f"{res}: {detail}" if detail else res
                    print(
                        f"  Could not unsave {entry['kind']} {entry['target_id']} ({why}); leaving saved on Reddit.",
                        flush=True,
                    )
    finally:
        if owns_session:
            close = getattr(session, "close", None)
            if close:
                close()

    total_unsaved = unsaved_posts + unsaved_comments
    print(
        f"Unsaved {total_unsaved} {'item' if total_unsaved == 1 else 'items'} "
        f"({unsaved_posts} {'post' if unsaved_posts == 1 else 'posts'}, "
        f"{unsaved_comments} {'comment' if unsaved_comments == 1 else 'comments'}). "
        f"Already unsaved on Reddit: {already_remote}. Failed: {failed}.",
        flush=True,
    )
    if skipped:
        summary = ", ".join(f"{reason}: {count}" for reason, count in sorted(skipped.items()))
        print(f"Skipped (not eligible): {summary}.", flush=True)
    return 0 if status == "ok" else 2


def browse(root, catalog, errors, settings, *, session_factory, clock, session=None):
    queue = build_queue(catalog, root, errors, refresh=settings.refresh)
    owns_session = session is None
    if owns_session:
        session = session_factory()
    image_fetcher = getattr(session, "fetch_image", None)
    processed = 0
    try:
        # First backfill local images (including carousels) for any previously saved posts.
        backfill_media(
            root,
            catalog,
            fetcher=image_fetcher,
            clock=clock,
            delay=settings.expand_delay,
            refresh=settings.refresh,
        )
        if not queue:
            print("Nothing left to open. The checklist is already saved.", flush=True)
            return 0
        print(
            f"{len(queue)} {'thread' if len(queue) == 1 else 'threads'} to open, one at a time. "
            f"Waiting {settings.delay:g} {'second' if settings.delay == 1 else 'seconds'} between threads and "
            f"{settings.expand_delay:g} {'second' if settings.expand_delay == 1 else 'seconds'} between expansion clicks. "
            f"At most {settings.max_expansions} expansion clicks per thread.",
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
            shown = len(queue) if settings.limit is None else min(len(queue), settings.limit)
            print(f"[{index + 1}/{shown}] {row['permalink']}", flush=True)
            outcome = capture_with_pauses(session, row["permalink"], settings, clock)
            if outcome[0] == "ok":
                _status, capture, loaded = outcome
                comment_status, capture = fetch_missing_saved_comments(session, row, capture, settings, clock)
                if comment_status != "ok":
                    # Save what we already captured from the main thread before stopping.
                    snap = save_capture(
                        root, catalog, row, capture, loaded, errors,
                        fetcher=image_fetcher, clock=clock, delay=settings.expand_delay,
                    )
                    render_thread(root, snap, set(row["item"].get("comments") or []))
                    return 2
                snap = save_capture(
                    root, catalog, row, capture, loaded, errors,
                    fetcher=image_fetcher, clock=clock, delay=settings.expand_delay,
                )
                render_thread(root, snap, set(row["item"].get("comments") or []))
                if getattr(settings, "unsave", False):
                    unsave_status = unsave_after_browse(
                        root, catalog, errors, row, snap, session, settings, clock
                    )
                    if unsave_status != "ok":
                        return 2
                processed += 1
                if processed % INDEX_RENDER_INTERVAL == 0:
                    render(root, catalog, errors, rewrite_threads=False)
            elif outcome[0] == "missing":
                errors[row["pid"]] = "not found"
                write_json(root / "errors.json", errors)
                print(f"  Not found. Skipping {row['pid']} on later runs unless you pass --refresh.", flush=True)
                processed += 1
                if processed % INDEX_RENDER_INTERVAL == 0:
                    render(root, catalog, errors, rewrite_threads=False)
            else:
                return 2
    finally:
        if owns_session:
            close = getattr(session, "close", None)
            if close:
                close()
    return 0


class FirefoxSession:
    """One visible Firefox window with a persistent profile.

    No proxy, no custom user agent, and no stealth settings. The person watches
    this window and uses it when Reddit asks for a login or a check.
    """

    def __init__(self, profile, playwright_factory):
        profile.mkdir(parents=True, exist_ok=True)
        self._playwright = playwright_factory().start()
        self.context = self._playwright.firefox.launch_persistent_context(
            user_data_dir=str(profile),
            headless=False,
            viewport=None,
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(90000)
        self.status = None
        self.page.on("response", self._on_response)

    def _on_response(self, response):
        try:
            if response.request.is_navigation_request() and response.frame == self.page.main_frame:
                self.status = response.status
        except Exception:
            pass

    def _call(self, fn):
        try:
            return fn()
        except BrowserClosed:
            raise
        except Exception as error:
            if browser_was_closed(error):
                raise BrowserClosed(
                    "Firefox was closed. Finished threads are saved. Run the same command to resume."
                ) from error
            raise

    def open(self, url, wait_selector="shreddit-post, div.thing.link"):
        if not is_reddit_url(url):
            raise ValueError("Only Reddit URLs can be opened in Firefox.")

        def go():
            self.status = None
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=90000)
            if response is not None:
                self.status = response.status
            try:
                self.page.wait_for_selector(wait_selector, timeout=5000)
            except Exception as error:
                if browser_was_closed(error):
                    raise

        self._call(go)

    def open_saved(self, url):
        self.open(url, wait_selector=SAVED_WAIT_SELECTOR)

    def saved_state(self):
        return self._call(lambda: self.page.evaluate(SAVED_STATE_JS))

    def extract_saved(self):
        return self._call(lambda: self.page.evaluate(EXTRACT_SAVED_JS))

    def scroll_saved(self):
        return self._call(lambda: self.page.evaluate(SAVED_SCROLL_JS))

    def _pause_ms(self, ms):
        self._call(lambda: self.page.wait_for_timeout(ms))

    def unsave_prepare(self, kind, item_id):
        return self._call(lambda: self.page.evaluate(UNSAVE_PREPARE_JS, {"kind": kind, "id": item_id}))

    def unsave_click_menu(self, *, check_only=False):
        return self._call(lambda: self.page.evaluate(UNSAVE_CLICK_MENU_JS, {"checkOnly": check_only}))

    def unsave_verify(self):
        return self._call(lambda: self.page.evaluate(UNSAVE_VERIFY_JS))

    def unsave_close_menu(self):
        return self._call(lambda: self.page.evaluate(UNSAVE_CLOSE_MENU_JS))

    def unsave_item(self, kind, item_id):
        """Unsave a saved post or comment currently visible on the active Reddit page."""
        self.last_unsave_detail = ""
        try:
            prep = None
            for _ in range(8):
                prep = self.unsave_prepare(kind, item_id) or {}
                if prep.get("status") != "waiting_hydration":
                    break
                self._pause_ms(300)
            status = (prep or {}).get("status")
            if status in {"already_unsaved", "not_found", "no_control"}:
                return status
            if status == "waiting_hydration":
                self.last_unsave_detail = "waiting_hydration"
                return "no_control"

            if status == "menu_opened":
                menu_res = None
                for _ in range(15):
                    menu_res = self.unsave_click_menu(check_only=False) or {}
                    m_status = menu_res.get("status")
                    if m_status in {"clicked_unsave", "already_unsaved", "missing_target"}:
                        break
                    self._pause_ms(200)
                m_status = (menu_res or {}).get("status")
                if m_status == "already_unsaved":
                    return "already_unsaved"
                if m_status in {"menu_no_save_option", "menu_pending"}:
                    self.last_unsave_detail = m_status
                    return "no_control"
                if m_status != "clicked_unsave":
                    self.last_unsave_detail = f"menu={m_status}"
                    return "failed"
            elif status not in {"clicked", "clicked_direct"}:
                self.last_unsave_detail = f"prep={status}"
                return "failed"

            verify_res = None
            for _ in range(16):
                self._pause_ms(250)
                verify_res = self.unsave_verify() or {}
                v_status = verify_res.get("status")
                if v_status == "confirmed":
                    return "unsaved"
                if v_status == "error":
                    alert = (verify_res.get("alert") or "").lower()
                    self.last_unsave_detail = f"alert={alert[:80]}"
                    if any(phrase in alert for phrase in RATE_PHRASES):
                        return "rate_limit"
                    return "failed"
                if v_status == "unknown":
                    break

            # If attribute confirmation didn't observe a flip (e.g. attribute omitted or sticky on /saved/),
            # close and re-open the menu once in check-only mode to see if "Save" replaced "Remove from saved".
            v_status = (verify_res or {}).get("status")
            try:
                self.unsave_close_menu()
            except Exception:
                pass
            self._pause_ms(1200 if v_status == "unknown" else 400)
            reprep = None
            for _ in range(4):
                reprep = self.unsave_prepare(kind, item_id) or {}
                if reprep.get("status") != "waiting_hydration":
                    break
                self._pause_ms(250)
            re_status = (reprep or {}).get("status")
            if re_status in {"already_unsaved", "not_found"}:
                return "unsaved"
            if re_status == "menu_opened":
                chk = None
                for _ in range(10):
                    chk = self.unsave_click_menu(check_only=True) or {}
                    c_status = chk.get("status")
                    if c_status == "already_unsaved":
                        return "unsaved"
                    if c_status == "still_saved":
                        self.last_unsave_detail = "still saved after click"
                        return "failed"
                    self._pause_ms(200)
                self.last_unsave_detail = f"recheck_menu={chk.get('status') if chk else None}"
                return "failed"
            self.last_unsave_detail = f"verify={v_status},reprep={re_status}"
            return "failed"
        finally:
            try:
                self.unsave_close_menu()
            except Exception:
                pass

    def fetch_image(self, url):
        """Download an image using the browser context (sharing cookies/headers)."""
        def go():
            resp = self.context.request.get(url, timeout=IMAGE_TIMEOUT_SECONDS * 1000)
            if not resp.ok:
                raise ValueError(f"HTTP {resp.status}")
            content_type = resp.headers.get("content-type", "")
            data = resp.body()
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("image exceeds size limit")
            return data, content_type

        return self._call(go)

    def _info(self):
        return self._call(lambda: self.page.evaluate(WALL_JS))

    def wall(self):
        info = self._info()
        return classify_page(
            url=info.get("url"),
            title=info.get("title"),
            status=self.status,
            has_thread=bool(info.get("hasThread")),
            excerpt=info.get("excerpt") or "",
            alerts=info.get("alerts") or "",
            challenge_form=bool(info.get("challengeForm")),
        )

    def missing(self):
        info = self._info()
        return is_missing(
            url=info.get("url"),
            title=info.get("title"),
            status=self.status,
            has_thread=bool(info.get("hasThread")),
            excerpt=info.get("excerpt") or "",
            alerts=info.get("alerts") or "",
            challenge_form=bool(info.get("challengeForm")),
        )

    def has_thread(self):
        return bool(self._info().get("hasThread"))

    def extract(self):
        return self._call(lambda: self.page.evaluate(EXTRACT_JS))

    def loaded_html(self):
        return self._call(lambda: self.page.content())

    def expansions(self):
        return controls_from_raw(self._call(lambda: self.page.evaluate(LIST_JS)))

    def activate(self, control):
        self._call(lambda: self.page.evaluate(CLICK_JS, control["id"]))

    def current_url(self):
        return self._call(lambda: self.page.url)

    def close(self):
        try:
            self.context.close()
        except Exception as error:
            if not browser_was_closed(error):
                raise
        finally:
            try:
                self._playwright.stop()
            except Exception:
                pass


def open_firefox(profile):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise BrowserUnavailable(
            "Playwright is not installed. In Terminal:\n"
            "  python3 -m venv .venvs\n"
            "  source .venvs/bin/activate\n"
            "  python -m pip install playwright\n"
            "  python -m playwright install firefox"
        ) from error
    try:
        return FirefoxSession(profile, sync_playwright)
    except Exception as error:
        text = str(error)
        if "Executable doesn't exist" in text or "playwright install" in text:
            raise BrowserUnavailable(
                "Firefox for Playwright is not installed. In the same virtual environment, run:\n"
                "  python -m playwright install firefox"
            ) from error
        raise


class Settings:
    def __init__(self, delay, expand_delay, max_expansions, limit, refresh, profile, *, unsave=False, target_user=""):
        self.delay = delay
        self.expand_delay = expand_delay
        self.max_expansions = max_expansions
        self.limit = limit
        self.refresh = refresh
        self.profile = profile
        self.unsave = unsave
        self.target_user = target_user


def sleep_seconds(seconds):
    if seconds < 1:
        raise ValueError("Refusing to wait less than 1 second.")
    time.sleep(seconds)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "export",
        nargs="?",
        type=Path,
        help="optional alternative: path to a Reddit export ZIP or folder containing saved CSVs (useful for large save lists >1,000 items)",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="archive root directory (default: directory containing reddit_archive.py)")
    parser.add_argument("--browse", action="store_true", help="open each remaining thread in a visible Firefox window (scrapes /saved/ first on a brand-new archive)")
    parser.add_argument("--scrape-saved", action="store_true", help="scrape your full Reddit /saved/ page in Firefox and record saved posts/comments in inventory.json")
    parser.add_argument("--check-saved", action="store_true", help="incrementally check your Reddit /saved/ tab in Firefox for new saves and add them to inventory.json")
    parser.add_argument("--user", default=DEFAULT_SAVED_USER, help=f"Reddit username whose /saved/ page to scrape or check (default: {DEFAULT_SAVED_USER})")
    parser.add_argument("--saved-url", help="override the /saved/ URL (default: https://www.reddit.com/user/<user>/saved/)")
    parser.add_argument("--full-saved-scan", action="store_true", help="with --check-saved, scan all pages of /saved/ instead of stopping at already-saved items")
    parser.add_argument("--unsave", action="store_true", help="unsave backed-up posts and comments from Reddit after verifying local archive and media")
    parser.add_argument("--dry-run", action="store_true", help="with --unsave, preview backed-up items eligible to unsave without opening Firefox")
    parser.add_argument("--fetch-media", action="store_true", help="download and embed post and carousel images for previously saved threads without opening Firefox")
    parser.add_argument("--dedupe-media", action="store_true", help="remove duplicate preview/original images from previously saved threads")
    parser.add_argument("--undelete", action="store_true", help="fill in missing title, author, body, link, and image data for deleted/removed posts via Arctic Shift and PullPush")
    parser.add_argument("--rebuild", action="store_true", help="re-extract thread data from already saved raw HTML pages without browsing")
    parser.add_argument("--delete", nargs="+", metavar="PID", help="delete one or more saved thread IDs from the local archive")
    parser.add_argument("--serve", action="store_true", help="serve the local archive over http://127.0.0.1 so post pages can delete saved posts in one click")
    parser.add_argument("--port", type=int, default=8765, help="port for --serve (default: 8765)")
    parser.add_argument("--no-open", action="store_true", help="with --serve, do not automatically open the browser")
    parser.add_argument("--delay", type=float, default=DEFAULT_THREAD_DELAY, help=f"seconds between threads (minimum {MIN_THREAD_DELAY}, default {DEFAULT_THREAD_DELAY})")
    parser.add_argument("--expand-delay", type=float, default=DEFAULT_EXPAND_DELAY, help=f"seconds between expansion clicks (minimum {MIN_EXPAND_DELAY}, default {DEFAULT_EXPAND_DELAY})")
    parser.add_argument("--max-expansions", type=int, default=DEFAULT_MAX_EXPANSIONS, help=f"expansion clicks allowed in one thread (default {DEFAULT_MAX_EXPANSIONS}, maximum {MAX_EXPANSIONS_CAP})")
    parser.add_argument("--limit", type=int, help="open or unsave at most this many threads/items this run, then stop")
    parser.add_argument("--refresh", action="store_true", help="open threads again, including ones already saved, unsaved, or marked not found")
    parser.add_argument("--profile", type=Path, help="Firefox profile directory (default: <out>/firefox-profile)")
    return parser


def validate_args(args):
    if args.delay < MIN_THREAD_DELAY:
        raise ValueError(
            f"--delay must be at least {MIN_THREAD_DELAY:g} seconds so threads are not opened in a burst."
        )
    if args.expand_delay < MIN_EXPAND_DELAY:
        raise ValueError(
            f"--expand-delay must be at least {MIN_EXPAND_DELAY:g} second so expansion clicks are not a burst."
        )
    if args.max_expansions < 1 or args.max_expansions > MAX_EXPANSIONS_CAP:
        raise ValueError(f"--max-expansions must be from 1 to {MAX_EXPANSIONS_CAP}.")
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be at least 1.")
    if args.port < 0 or args.port > 65535:
        raise ValueError("--port must be from 0 to 65535.")
    if args.dry_run and not args.unsave:
        raise ValueError("--dry-run can only be used with --unsave.")
    if args.dry_run and (args.scrape_saved or args.check_saved or args.browse or args.serve):
        raise ValueError("--dry-run cannot be combined with --scrape-saved, --check-saved, --browse, or --serve.")
    if args.delete:
        for raw_pid in args.delete:
            pid = raw_pid.strip().lower().removeprefix("t3_")
            if not ID.fullmatch(pid):
                raise ValueError(f"Invalid thread ID for --delete: {raw_pid}")
    if args.scrape_saved or args.check_saved or args.unsave or args.saved_url:
        resolve_saved_target(args.user, args.saved_url)


@contextmanager
def archive_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    handle = (root / ".archive.lock").open("a+")
    try:
        if fcntl is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another run is writing to this archive.") from None
        elif msvcrt is not None:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("Another run is writing to this archive.") from None
        yield
    finally:
        if msvcrt is not None and fcntl is None:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        handle.close()


def _remove_empty_dir(path):
    try:
        path.rmdir()
    except OSError:
        pass


def delete_thread(root, catalog, errors, pid):
    """Remove a saved thread from catalog, errors, data/, threads/, pages/, and media/."""
    pid = (pid or "").strip().lower().removeprefix("t3_")
    if not ID.fullmatch(pid):
        raise ValueError(f"Invalid thread ID: {pid}")
    threads = catalog.get("threads") or {}
    item = threads.get(pid)
    snap = load_snapshot(root, pid)
    if item is None and snap is None and pid not in errors:
        return False

    subs = {
        sub
        for sub in (
            (item or {}).get("sub"),
            (snap or {}).get("sub"),
            "Unknown",
        )
        if sub
    }
    data_path(root, pid).unlink(missing_ok=True)
    for sub in subs:
        p_html = html_path(root, pid, sub)
        p_html.unlink(missing_ok=True)
        _remove_empty_dir(p_html.parent)
        p_page = page_path(root, pid, sub)
        p_page.unlink(missing_ok=True)
        _remove_empty_dir(p_page.parent)
        media_dir = root / "media" / sub_folder(sub)
        if media_dir.is_dir():
            for path in media_dir.iterdir():
                if path.is_file() and (path.stem == pid or path.stem.startswith(f"{pid}_")):
                    path.unlink(missing_ok=True)
            _remove_empty_dir(media_dir)
    extra_page = find_saved_page(root, pid, list(subs))
    if extra_page is not None:
        extra_page.unlink(missing_ok=True)
        _remove_empty_dir(extra_page.parent)
    if snap:
        for media_item in local_media_items(root, snap):
            media_item["path"].unlink(missing_ok=True)
            _remove_empty_dir(media_item["path"].parent)
        video_file = local_video_path(root, snap)
        if video_file is not None:
            video_file.unlink(missing_ok=True)
            _remove_empty_dir(video_file.parent)

    threads.pop(pid, None)
    (catalog.get("own") or {}).pop(pid, None)
    write_json(root / "inventory.json", catalog)
    if pid in errors:
        errors.pop(pid, None)
        write_json(root / "errors.json", errors)
    return True


ALLOWED_SERVE_FILES = {"index.html", "queue.html", "unresolved.csv", "unrecognized.csv"}
ALLOWED_SERVE_DIRS = {"threads", "media", "pages"}


def _safe_archive_file(root, url_path):
    clean = unquote(urlsplit(url_path).path).lstrip("/")
    if not clean:
        clean = "index.html"
    parts = PurePosixPath(clean).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None
    if len(parts) == 1:
        if parts[0] not in ALLOWED_SERVE_FILES:
            return None
    elif parts[0] not in ALLOWED_SERVE_DIRS:
        return None
    candidate = (root / Path(*parts)).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def serve_archive(root, catalog, errors, *, port=8765, open_browser=True):
    """Serve the local archive over 127.0.0.1 with a POST /api/delete endpoint."""
    state_lock = threading.Lock()
    root_resolved = root.resolve()

    class ArchiveHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            target = _safe_archive_file(root_resolved, self.path)
            if target is None:
                self.send_error(404, "Not found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            size = target.stat().st_size
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes=") and size > 0:
                spec = range_hdr[6:].split(",", 1)[0].strip()
                start_s, _, end_s = spec.partition("-")
                try:
                    if start_s == "":
                        suffix_len = int(end_s)
                        start = max(0, size - suffix_len)
                        end = size - 1
                    else:
                        start = int(start_s)
                        end = int(end_s) if end_s else size - 1
                except ValueError:
                    self.send_error(416, "Requested Range Not Satisfiable")
                    return
                if start < 0 or end < start or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            if target.suffix == ".html":
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with target.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile)

        def do_POST(self):
            if urlsplit(self.path).path != "/api/delete":
                self.send_error(404, "Not found")
                return
            origin = self.headers.get("Origin")
            if origin:
                parts = urlsplit(origin)
                if (parts.hostname or "").lower() not in {"127.0.0.1", "localhost"} or parts.port != self.server.server_port:
                    self._send_json(403, {"ok": False, "error": "Forbidden origin"})
                    return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length <= 0 or length > 4096:
                self._send_json(400, {"ok": False, "error": "Invalid request body"})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "Invalid JSON"})
                return
            raw_pid = str((body or {}).get("pid") or "").strip().lower().removeprefix("t3_")
            if not ID.fullmatch(raw_pid):
                self._send_json(400, {"ok": False, "error": "Invalid thread ID"})
                return
            with state_lock:
                deleted = delete_thread(root_resolved, catalog, errors, raw_pid)
                if not deleted:
                    self._send_json(404, {"ok": False, "error": f"Thread {raw_pid} not found"})
                    return
                render(root_resolved, catalog, errors, rewrite_threads=False)
            print(f"Deleted saved post {raw_pid}.", flush=True)
            self._send_json(200, {"ok": True, "pid": raw_pid, "redirect": "../../index.html"})

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), ArchiveHandler)
    actual_port = server.server_port
    url = f"http://127.0.0.1:{actual_port}/index.html"
    print(f"Serving Reddit Archive at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped archive server.", flush=True)
    finally:
        server.server_close()


def build_offline(root, source):
    """Import a local export and write the index. No network."""
    root.mkdir(parents=True, exist_ok=True)
    catalog = inventory(root, source)
    apply_export(root, catalog)
    errors = read_json(root / "errors.json", {})
    render(root, catalog, errors)
    return catalog


def main(argv=None):
    args = build_parser().parse_args(argv)
    validate_args(args)
    os.umask(0o077)
    root = args.out.expanduser().resolve()
    source = args.export.expanduser() if args.export else None
    will_run_browser_pipeline = not args.delete and not args.serve and not (args.unsave and args.dry_run)
    auto_scrape_on_first_run = (
        will_run_browser_pipeline
        and args.browse
        and source is None
        and not args.scrape_saved
        and not args.check_saved
        and not (root / "inventory.json").exists()
    )
    implicit_saved_url_scrape = (
        will_run_browser_pipeline
        and bool(args.saved_url)
        and not args.unsave
        and not args.check_saved
        and not args.scrape_saved
    )
    do_scrape_saved = will_run_browser_pipeline and (
        args.scrape_saved or auto_scrape_on_first_run or implicit_saved_url_scrape
    )
    do_check_saved = will_run_browser_pipeline and args.check_saved and not do_scrape_saved
    code = 0
    with archive_lock(root):
        catalog = inventory(root, source, allow_missing=(do_scrape_saved or do_check_saved))
        if args.rebuild:
            rebuild_from_pages(root, catalog)
        if args.dedupe_media:
            dedupe_media(root, catalog)
        apply_export(root, catalog)
        errors = read_json(root / "errors.json", {})
        if args.delete:
            for raw_pid in args.delete:
                pid = raw_pid.strip().lower().removeprefix("t3_")
                if delete_thread(root, catalog, errors, pid):
                    print(f"Deleted {pid} from the local archive.", flush=True)
                else:
                    print(f"Thread {pid} was not found in the archive.", flush=True)
            render(root, catalog, errors, rewrite_threads=False)
        else:
            if args.undelete:
                try:
                    undelete_posts(
                        root,
                        catalog,
                        errors,
                        clock=sleep_seconds,
                        delay=args.expand_delay,
                        refresh=args.refresh,
                        limit=args.limit,
                    )
                finally:
                    if not (args.serve or do_scrape_saved or do_check_saved or args.browse or args.fetch_media or args.unsave):
                        render(root, catalog, errors, rewrite_threads=False)
            if args.fetch_media and not args.browse and not args.serve:
                try:
                    backfill_media(
                        root,
                        catalog,
                        clock=sleep_seconds,
                        delay=args.expand_delay,
                        refresh=args.refresh,
                        limit=args.limit,
                    )
                finally:
                    if not (do_scrape_saved or do_check_saved or args.unsave):
                        render(root, catalog, errors, rewrite_threads=False)
            if args.serve:
                render(root, catalog, errors)
                serve_archive(root, catalog, errors, port=args.port, open_browser=not args.no_open)
            elif args.unsave and args.dry_run:
                code = unsave_dry_run(root, catalog, errors, refresh=args.refresh, limit=args.limit)
                if args.undelete or args.fetch_media or args.rebuild or args.dedupe_media or source is not None:
                    render(root, catalog, errors, rewrite_threads=False)
            elif do_scrape_saved or do_check_saved or args.browse or args.unsave:
                profile = (args.profile or (root / "firefox-profile")).expanduser().resolve()
                saved_url, target_user = (
                    resolve_saved_target(args.user, args.saved_url)
                    if (do_scrape_saved or do_check_saved or args.unsave or args.saved_url)
                    else ("", "")
                )
                settings = Settings(
                    delay=args.delay,
                    expand_delay=args.expand_delay,
                    max_expansions=args.max_expansions,
                    limit=args.limit,
                    refresh=args.refresh,
                    profile=profile,
                    unsave=args.unsave,
                    target_user=target_user,
                )
                if args.unsave and not do_scrape_saved and not do_check_saved and not args.browse:
                    candidates, _, _ = summarize_unsave_status(root, catalog, errors, refresh=args.refresh)
                    if not candidates:
                        unsave_from_saved(
                            root,
                            catalog,
                            errors,
                            settings,
                            saved_url=saved_url,
                            target_user=target_user,
                            clock=sleep_seconds,
                            session_factory=lambda: None,
                        )
                        if args.undelete or args.fetch_media or args.rebuild or args.dedupe_media or source is not None:
                            render(root, catalog, errors, rewrite_threads=False)
                        return
                session = open_firefox(profile)
                try:
                    if do_scrape_saved:
                        if auto_scrape_on_first_run:
                            print(f"No inventory.json or export provided; scraping {saved_url} first...", flush=True)
                        code = scrape_saved(
                            root,
                            catalog,
                            errors,
                            settings,
                            saved_url=saved_url,
                            target_user=target_user,
                            clock=sleep_seconds,
                            session=session,
                            will_browse=args.browse,
                        )
                    elif do_check_saved:
                        code = check_saved(
                            root,
                            catalog,
                            errors,
                            settings,
                            saved_url=saved_url,
                            target_user=target_user,
                            full_scan=args.full_saved_scan,
                            clock=sleep_seconds,
                            session=session,
                            will_browse=args.browse,
                        )
                    browse_opened = 0
                    if args.browse and code == 0:
                        browse_queue_len = len(build_queue(catalog, root, errors, refresh=args.refresh))
                        browse_opened = browse_queue_len if args.limit is None else min(browse_queue_len, args.limit)
                        code = browse(
                            root,
                            catalog,
                            errors,
                            settings,
                            session_factory=lambda: session,
                            clock=sleep_seconds,
                            session=session,
                        )
                    if args.unsave and code == 0:
                        run_unsave_pass = True
                        unsave_settings = settings
                        if args.browse:
                            remaining, _, _ = summarize_unsave_status(root, catalog, errors, refresh=args.refresh)
                            if not remaining:
                                run_unsave_pass = False
                            elif args.limit is not None:
                                remaining_limit = args.limit - browse_opened
                                if remaining_limit <= 0:
                                    run_unsave_pass = False
                                else:
                                    unsave_settings = Settings(
                                        delay=args.delay,
                                        expand_delay=args.expand_delay,
                                        max_expansions=args.max_expansions,
                                        limit=remaining_limit,
                                        refresh=args.refresh,
                                        profile=profile,
                                        unsave=args.unsave,
                                        target_user=target_user,
                                    )
                        if run_unsave_pass:
                            code = unsave_from_saved(
                                root,
                                catalog,
                                errors,
                                unsave_settings,
                                saved_url=saved_url,
                                target_user=target_user,
                                clock=sleep_seconds,
                                session=session,
                            )
                finally:
                    close = getattr(session, "close", None)
                    if close:
                        close()
                    if do_scrape_saved or do_check_saved or args.browse or args.undelete or args.fetch_media or args.rebuild or args.dedupe_media or source is not None:
                        render(root, catalog, errors, rewrite_threads=False)
            elif not args.undelete and not args.fetch_media:
                render(root, catalog, errors)
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted. Finished threads are saved. Run the same command to resume.")
    except BrowserClosed as exc:
        sys.exit(str(exc))
    except BrowserUnavailable as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, zipfile.BadZipFile, csv.Error) as exc:
        sys.exit(str(exc))