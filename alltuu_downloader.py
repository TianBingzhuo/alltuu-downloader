#!/usr/bin/env python3
"""
Alltuu Photo Downloader / 喔图批量原图下载器
=============================================
Organize resumable downloads from Alltuu (喔图) albums you are authorized to access.

Usage / 用法:
    python alltuu_downloader.py <album_url> [options]

Examples / 示例:
    python alltuu_downloader.py "https://m.alltuu.com/album/xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx/?menu=live"
    python alltuu_downloader.py "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" -o ~/Photos -w 4

Licensed under Apache License 2.0
"""

import sys
import os
import re
import json
import time
import math
import asyncio
import argparse
import tempfile
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
from rich import filesize
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.progress import (
    Progress,
    SpinnerColumn,
    BarColumn,
    TextColumn,
    TimeRemainingColumn,
    FileSizeColumn,
    TransferSpeedColumn,
    TaskProgressColumn,
)
from rich.table import Table
from rich.panel import Panel
from rich import box

# ============================================================
# Default configuration (overridable via CLI arguments)
# ============================================================
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 3
DEFAULT_REQUEST_DELAY = 0.15
RETRY_DELAY = 2
MAX_WORKERS = 16
MAX_COMPONENT_LENGTH = 120
BROWSER_TIMEOUT = 60
SCRIPT_TIMEOUT = 300      # JS script timeout (seconds) — segment loading needs time
PAGE_LOAD_WAIT = 6         # Initial page load wait (seconds)
PAGINATION_DELAY = 1.0     # Delay between pagination requests (seconds)
PAGINATION_STALE = 5       # Stop after N consecutive rounds with no new data
PAGINATION_INIT_WAIT = 5   # Max wait for initial load (seconds)
MAX_PAGES_PER_SEG = 100    # Max pages per segment
SCROLL_STALE = 8           # Stop scrolling after N stale rounds
SCROLL_MAX_STEPS = 200     # Max scroll steps

VERSION = "3.2.1"
FAILURE_FILENAME = "failed-downloads.json"
MIN_FILE_BYTES = 101
MAX_RETRY_WAIT = 60

console = Console(force_terminal=True, legacy_windows=False)

ALLOWED_ALLTUU_HOSTS = {"alltuu.com", "www.alltuu.com", "m.alltuu.com", "v.alltuu.com"}
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def is_https_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and not any(ch.isspace() for ch in value)
            and "\\" not in value
            and parsed.username is None
            and parsed.port != 0
        )
    except ValueError:
        return False


def parse_alltuu_url(url: str) -> str:
    """Validate an Alltuu URL (or bare album ID) and extract its album ID."""
    value = url.strip()
    if re.fullmatch(r"[a-fA-F0-9]{32}", value):
        return value.lower()

    if not is_https_url(value):
        raise ValueError("Expected a valid HTTPS Alltuu album URL or 32-character album ID")
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_ALLTUU_HOSTS and not host.endswith(".alltuu.com"):
        raise ValueError(
            "Expected an HTTPS Alltuu album URL or a 32-character album ID"
        )

    match = re.search(r"/album/([a-fA-F0-9]{32})(?:/|$)", parsed.path)
    if match:
        return match.group(1).lower()
    query = parse_qs(parsed.query)
    for key in ("shortName", "albumId"):
        for album_id in query.get(key, []):
            if re.fullmatch(r"[a-fA-F0-9]{32}", album_id):
                return album_id.lower()
    raise ValueError("Cannot extract an album ID from the supplied Alltuu URL")


def normalize_album_url(value: str, album_id: str) -> str:
    """Return a validated URL, constructing one when a bare album ID is supplied."""
    if re.fullmatch(r"[a-fA-F0-9]{32}", value.strip()):
        return f"https://m.alltuu.com/album/{album_id}/?menu=live"
    return value.strip()


def fit_component(stem: str, ext: str, suffix: str = "", limit: int = MAX_COMPONENT_LENGTH) -> str:
    # Keep suffixes unique even when a source filename uses the entire budget.
    if len(ext) > min(16, limit // 2):
        ext = ""
    tail = suffix + ext
    stem = stem[:max(1, limit - len(tail))]
    while len((stem + tail).encode("utf-8")) > 240 and len(stem) > 1:
        stem = stem[:-1]
    return (stem.rstrip(" .") or "_") + tail


def sanitize_component(value: str, fallback: str, max_length: int = MAX_COMPONENT_LENGTH) -> str:
    """Create one portable, non-traversing filesystem path component."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback

    if cleaned.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED_NAMES:
        cleaned = "_" + cleaned
    return fit_component(*os.path.splitext(cleaned), limit=max_length)


def resolve_output_directory(base: str, title: str, album_id: str) -> Path:
    """Resolve a title-based output directory while keeping it below the chosen base."""
    output_base = Path(base).expanduser().resolve()
    safe_title = sanitize_component(title, f"alltuu_{album_id[:8]}")
    output_dir = output_base / safe_title
    if (output_dir.parent != output_base or output_dir.is_symlink()
            or output_dir.resolve() != output_dir):
        raise ValueError("Choose a regular album directory")
    return output_dir


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def worker_count(value: str) -> int:
    number = positive_int(value)
    if number > MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_WORKERS}")
    return number


def nonnegative_float(value: str) -> float:
    number = float(value)
    if number < 0 or not math.isfinite(number):
        raise argparse.ArgumentTypeError("must be finite and zero or greater")
    return number


def extract_photos(album_id: str, album_url: str, headless: bool = True) -> dict:
    """
    Launch headless Edge, load the album page, discover all segments,
    and extract photo metadata via Vue internals + API interception.
    """
    from selenium import webdriver
    from selenium.webdriver.edge.options import Options as EdgeOptions
    from selenium.webdriver.support.ui import WebDriverWait

    console.print("[cyan]▶ Launching headless browser...[/cyan]" if headless
                  else "[cyan]▶ Launching browser...[/cyan]")

    options = EdgeOptions()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-extensions")
    options.add_argument("--window-size=1920,1080")
    options.add_experimental_option("excludeSwitches", ["enable-logging"])
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    driver = None
    try:
        driver = webdriver.Edge(options=options)
        driver.set_page_load_timeout(BROWSER_TIMEOUT)
        driver.set_script_timeout(SCRIPT_TIMEOUT)

        # --- Load page ---
        console.print("[cyan]▶ Loading album page...[/cyan]")
        driver.get(album_url)
        time.sleep(PAGE_LOAD_WAIT)

        try:
            WebDriverWait(driver, 20).until(
                lambda d: d.execute_script(
                    "return typeof window.alltuuApp !== 'undefined'"
                )
            )
            console.print("[green]  ✓ Vue app loaded[/green]")
        except Exception:
            console.print("[yellow]  ⚠ Vue app load timeout, continuing...[/yellow]")

        # --- Extract album title ---
        console.print("[cyan]▶ Extracting album info...[/cyan]")
        album_title = driver.execute_script("""
            try {
                const titleEls = document.querySelectorAll(
                    '.album-title, .title-text, [class*=albumTitle], [class*=album-title]'
                );
                for (const el of titleEls) {
                    if (el.textContent.trim()) return el.textContent.trim();
                }
                const ogTitle = document.querySelector('meta[property="og:title"]');
                if (ogTitle) return ogTitle.content;
                const dt = document.title;
                if (dt && !dt.includes('喔图')) return dt;
                const h1 = document.querySelector('h1, h2');
                if (h1) return h1.textContent.trim();
                return null;
            } catch(e) { return null; }
        """) or ""

        if not album_title:
            album_title = f"alltuu_album_{album_id[:8]}"
        album_title = album_title.replace('\n', ' ').replace('\r', '').strip()
        console.print(f"[green]  Title: {escape(album_title)}[/green]")

        # --- Install fetch/XHR interceptor ---
        # Captures photo data from all fplN API responses with deduplication
        driver.execute_script("""
            window.__capturedPhotos = [];
            window.__capturedSet = new Set();

            const origFetch = window.fetch;
            window.fetch = async function(...args) {
                const resp = await origFetch.apply(this, args);
                try {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url);
                    if (url && (url.includes('fplN') || url.includes('fplNtl'))) {
                        const clone = resp.clone();
                        clone.json().then(data => {
                            if (data && data.d && Array.isArray(data.d)) {
                                for (const item of data.d) {
                                    const key = item.id || item.ol || item.n;
                                    if (key && !window.__capturedSet.has(key)) {
                                        window.__capturedSet.add(key);
                                        window.__capturedPhotos.push({
                                            name: item.n || 'unknown.jpg',
                                            originalUrl: item.ol || '',
                                            bigUrl: item.bl || '',
                                            url1920: item.url1920 || '',
                                            thumbnailUrl: item.sl || '',
                                            width: item.w || 0,
                                            height: item.h || 0,
                                            size: item.os || '0',
                                            id: item.id || 0,
                                        });
                                    }
                                }
                            }
                        }).catch(() => {});
                    }
                } catch(e) {}
                return resp;
            };

            const origOpen = XMLHttpRequest.prototype.open;
            const origSend = XMLHttpRequest.prototype.send;
            XMLHttpRequest.prototype.open = function(method, url) {
                this._capturedUrl = url;
                return origOpen.apply(this, arguments);
            };
            XMLHttpRequest.prototype.send = function() {
                if (this._capturedUrl &&
                    (this._capturedUrl.includes('fplN') || this._capturedUrl.includes('fplNtl'))) {
                    this.addEventListener('load', function() {
                        try {
                            const data = JSON.parse(this.responseText);
                            if (data && data.d && Array.isArray(data.d)) {
                                for (const item of data.d) {
                                    const key = item.id || item.ol || item.n;
                                    if (key && !window.__capturedSet.has(key)) {
                                        window.__capturedSet.add(key);
                                        window.__capturedPhotos.push({
                                            name: item.n || 'unknown.jpg',
                                            originalUrl: item.ol || '',
                                            bigUrl: item.bl || '',
                                            url1920: item.url1920 || '',
                                            thumbnailUrl: item.sl || '',
                                            width: item.w || 0,
                                            height: item.h || 0,
                                            size: item.os || '0',
                                            id: item.id || 0,
                                        });
                                    }
                                }
                            }
                        } catch(e) {}
                    });
                }
                return origSend.apply(this, arguments);
            };
        """)

        # --- Replay Performance API records (first page from initial load) ---
        console.print("[cyan]▶ Replaying initial API responses...[/cyan]")
        replay_count = driver.execute_script("""
            return new Promise(async (resolve) => {
                try {
                    const entries = performance.getEntriesByType('resource');
                    const fplNEntries = entries.filter(
                        e => e.name.includes('fplN') && !e.name.includes('fplNtl')
                    );
                    let count = 0;
                    for (const entry of fplNEntries) {
                        try {
                            const resp = await fetch(entry.name);
                            const data = await resp.json();
                            if (data && data.d && Array.isArray(data.d)) {
                                for (const item of data.d) {
                                    const key = item.id || item.ol || item.n;
                                    if (key && !window.__capturedSet.has(key)) {
                                        window.__capturedSet.add(key);
                                        window.__capturedPhotos.push({
                                            name: item.n || 'unknown.jpg',
                                            originalUrl: item.ol || '',
                                            bigUrl: item.bl || '',
                                            url1920: item.url1920 || '',
                                            thumbnailUrl: item.sl || '',
                                            width: item.w || 0,
                                            height: item.h || 0,
                                            size: item.os || '0',
                                            id: item.id || 0,
                                        });
                                        count++;
                                    }
                                }
                            }
                        } catch(e) {}
                    }
                    resolve(count);
                } catch(e) { resolve(0); }
            });
        """)
        console.print(f"[green]  Replay: {replay_count} photos[/green]")

        # --- Discover all segments (sepIdN) ---
        console.print("[cyan]▶ Discovering photo segments...[/cyan]")
        seg_data = driver.execute_script("""
            return new Promise(async (resolve) => {
                const entries = performance.getEntriesByType('resource');
                const usEntry = entries.find(e => e.name.includes('v4o/us'));
                let segments = {};
                if (usEntry) {
                    try {
                        const resp = await fetch(usEntry.name);
                        const data = await resp.json();
                        segments = data.d && data.d.s ? data.d.s : {};
                    } catch(e) {}
                }
                const el = document.querySelector('.pcAlbum');
                const vm = el && el.__vue__ ? el.__vue__ : null;
                const current = vm && vm.$data && vm.$data.nowClassify;
                const defaultSeg = current ? current.id : null;
                const origClassify = current ? Object.assign({}, current) : null;
                resolve({segments, defaultSeg, origClassify});
            });
        """)

        if not isinstance(seg_data, dict):
            raise ValueError("Missing segment metadata")
        segments = seg_data.get('segments') or {}
        if not isinstance(segments, dict):
            segments = {}
        default_seg = seg_data.get('defaultSeg')
        orig_classify = seg_data.get('origClassify')

        # Filter out '0' (represents "all")
        seg_ids = [k for k in segments.keys() if k != '0']

        if not seg_ids:
            console.print("[yellow]  No segments found, falling back to scroll mode[/yellow]")
            return _fallback_scroll_extract(driver, album_title, album_id)

        segment_counts = {}
        for sid in seg_ids:
            segment = segments[sid]
            count = str(segment.get('t', 0)) if isinstance(segment, dict) else ""
            segment_counts[sid] = int(count) if count.isdecimal() and len(count) <= 12 else 0
        expected_total = sum(segment_counts.values())
        extraction_errors = False
        console.print(
            f"[green]  Found {len(seg_ids)} segment(s), "
            f"expected {expected_total} photos total[/green]"
        )
        for sid in seg_ids:
            console.print(f"    Segment {sid}: ~{segment_counts[sid]} photos", markup=False)

        # --- Load all segments ---
        console.print("[cyan]▶ Loading all segments...[/cyan]")

        if not orig_classify:
            console.print("[red]  Cannot get Vue classify object, falling back to scroll[/red]")
            return _fallback_scroll_extract(driver, album_title, album_id)

        # STEP 1: Default segment — scroll the container
        default_seg_str = str(default_seg) if default_seg is not None else None
        if default_seg_str and default_seg_str in seg_ids:
            before_count = driver.execute_script(
                "return window.__capturedPhotos.length"
            )
            console.print(
                f"\n[cyan]  Default segment {escape(default_seg_str)} "
                f"(~{segment_counts[default_seg_str]} expected, "
                f"{before_count} captured)...[/cyan]"
            )
            scroll_result = driver.execute_script("""
                return new Promise(async (resolve) => {
                    const container = document.querySelector('.pcAlbum-scrollList');
                    if (!container) return resolve({error: 'No container'});
                    let prevCount = window.__capturedPhotos.length;
                    let stale = 0, steps = 0;
                    while (stale < 8 && steps < 200) {
                        container.scrollTop += (container.clientHeight || 800);
                        await new Promise(r => setTimeout(r, 800));
                        steps++;
                        const cur = window.__capturedPhotos.length;
                        if (cur === prevCount) stale++;
                        else { stale = 0; prevCount = cur; }
                    }
                    resolve({
                        total: window.__capturedPhotos.length,
                        steps: steps,
                    });
                });
            """)
            if 'error' in scroll_result:
                extraction_errors = True
                console.print("[red]    Segment scrolling failed[/red]")
            else:
                new_photos = scroll_result.get('total', 0) - before_count
                steps = scroll_result.get('steps', 0)
                total_so_far = scroll_result.get('total', 0)
                console.print(
                    f"[green]    +{new_photos} photos, {steps} scroll steps "
                    f"(total: {total_so_far}/{expected_total})[/green]"
                )

        # STEP 2: Non-default segments — Vue state switch + paginate
        other_segs = [s for s in seg_ids if s != default_seg_str]

        for i, seg_id in enumerate(other_segs):
            seg_expected = segment_counts[seg_id]
            before_count = driver.execute_script(
                "return window.__capturedPhotos.length"
            )
            seg_label = f"{i + 1 + int(default_seg_str in seg_ids)}/{len(seg_ids)}"
            console.print(
                f"\n[cyan]  {seg_label} Switching to segment {escape(seg_id)} "
                f"(~{seg_expected} expected, {before_count} captured)...[/cyan]"
            )

            # Build classify object from template
            classify_obj = dict(orig_classify)
            classify_obj['id'] = seg_id
            classify_obj['count'] = seg_expected
            classify_obj['lastCount'] = seg_expected
            classify_obj['_count'] = seg_expected

            # Vue state switch + load + paginate (with retry/scroll fallback)
            load_result = driver.execute_script("""
                return new Promise(async (resolve) => {
                    const el = document.querySelector('.pcAlbum');
                    const vm = el && el.__vue__ ? el.__vue__ : null;
                    if (!vm) return resolve({error: 'No Vue'});

                    const beforeCount = window.__capturedPhotos.length;

                    vm.$data.scrollState = false;
                    vm.$data.photoRequest = false;
                    vm.$data.scrolltop = 0;

                    vm.$set(vm.$data, 'nowClassify', arguments[0]);

                    if (vm.mixinResetList) {
                        try { vm.mixinResetList(); } catch(e) {}
                    }
                    await vm.$nextTick();
                    await new Promise(r => setTimeout(r, 1000));

                    if (vm.mixinLoadPhotos) {
                        try { vm.mixinLoadPhotos(); } catch(e) {}
                    }

                    // Adaptive wait: up to 5s, proceed early if new data arrives
                    let waited = 0;
                    const preLoadCount = window.__capturedPhotos.length;
                    while (waited < 50) {
                        await new Promise(r => setTimeout(r, 100));
                        waited++;
                        if (window.__capturedPhotos.length > preLoadCount) {
                            await new Promise(r => setTimeout(r, 1000));
                            break;
                        }
                    }

                    let afterLoadCount = window.__capturedPhotos.length;

                    // Fallback: if mixinLoadPhotos got nothing, try scrolling
                    if (afterLoadCount <= preLoadCount) {
                        const container = document.querySelector('.pcAlbum-scrollList');
                        if (container) {
                            container.scrollTop = 0;
                            await new Promise(r => setTimeout(r, 500));
                            let scrollStale = 0, scrollSteps = 0;
                            let scrollPrev = window.__capturedPhotos.length;
                            while (scrollStale < 5 && scrollSteps < 30) {
                                container.scrollTop += (container.clientHeight || 800);
                                await new Promise(r => setTimeout(r, 800));
                                scrollSteps++;
                                const cur = window.__capturedPhotos.length;
                                if (cur === scrollPrev) scrollStale++;
                                else { scrollStale = 0; scrollPrev = cur; }
                            }
                        }
                    }

                    afterLoadCount = window.__capturedPhotos.length;

                    // Paginate remaining pages
                    let pages = 0, staleRounds = 0;
                    let prevCount = afterLoadCount;

                    while (staleRounds < 5 && pages < 100) {
                        vm.$data.scrollState = false;
                        vm.$data.photoRequest = false;
                        if (vm.mixinLoadMore) {
                            try { vm.mixinLoadMore(); } catch(e) {}
                        }
                        await new Promise(r => setTimeout(r, 1000));
                        pages++;
                        const curCount = window.__capturedPhotos.length;
                        if (curCount === prevCount) staleRounds++;
                        else { staleRounds = 0; prevCount = curCount; }
                    }

                    const finalCount = window.__capturedPhotos.length;
                    resolve({
                        newPhotos: finalCount - beforeCount,
                        totalPages: pages,
                        totalCaptured: finalCount,
                    });
                });
            """, classify_obj)

            if 'error' in load_result:
                extraction_errors = True
                console.print("[red]    Segment loading failed[/red]")
            else:
                new_photos = load_result.get('newPhotos', 0)
                pages = load_result.get('totalPages', 0)
                total_so_far = load_result.get('totalCaptured', 0)
                console.print(
                    f"[green]    +{new_photos} photos, {pages} pages "
                    f"(total: {total_so_far}/{expected_total})[/green]"
                )

        # --- Extract final results ---
        photos = driver.execute_script("return window.__capturedPhotos") or []

        console.print(
            f"\n[bold green]✓ Extracted {len(photos)} photos "
            f"(expected {expected_total})[/bold green]"
        )

        return {
            'title': album_title,
            'total_expected': expected_total,
            'extraction_errors': extraction_errors,
            'photos': photos or [],
        }

    except Exception as e:
        console.print(f"[red]Browser extraction failed: {type(e).__name__}[/red]")
        return {'title': f'alltuu_{album_id[:8]}', 'total_expected': 0, 'photos': []}
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


def _fallback_scroll_extract(driver, album_title, album_id):
    """Fallback: load photos by scrolling the container."""
    console.print("[yellow]  Using scroll-based fallback...[/yellow]")

    scroll_result = driver.execute_script("""
        return new Promise(async (resolve) => {
            const container = document.querySelector('.pcAlbum-scrollList');
            if (!container) {
                let prevCount = window.__capturedPhotos.length;
                let stale = 0, steps = 0;
                while (stale < 25 && steps < 200) {
                    window.scrollBy(0, window.innerHeight * 3);
                    await new Promise(r => setTimeout(r, 400));
                    steps++;
                    const cur = window.__capturedPhotos.length;
                    if (cur === prevCount) stale++;
                    else { stale = 0; prevCount = cur; }
                }
                return resolve({total: window.__capturedPhotos.length, steps, mode: 'window'});
            }
            let prevCount = window.__capturedPhotos.length;
            let stale = 0, steps = 0;
            while (stale < 8 && steps < 200) {
                container.scrollTop += (container.clientHeight || 800);
                await new Promise(r => setTimeout(r, 800));
                steps++;
                const cur = window.__capturedPhotos.length;
                if (cur === prevCount) stale++;
                else { stale = 0; prevCount = cur; }
            }
            resolve({total: window.__capturedPhotos.length, steps, mode: 'container'});
        });
    """)

    photos = driver.execute_script("return window.__capturedPhotos") or []
    total = scroll_result.get('total', len(photos))
    steps = scroll_result.get('steps', 0)
    mode = scroll_result.get('mode', 'unknown')
    console.print(
        f"[green]  Scroll complete: {total} photos, {steps} steps ({mode})[/green]"
    )

    return {
        'title': album_title or f'alltuu_{album_id[:8]}',
        'total_expected': 0,
        'photos': photos or [],
    }


PHOTO_URL_KEYS = ("originalUrl", "bigUrl", "url1920", "thumbnailUrl")


def photo_source(photo: dict):
    """Choose the best available HTTPS image URL."""
    for key in PHOTO_URL_KEYS:
        value = str(photo.get(key) or "").strip()
        if value and is_https_url(value):
            return key, value
    return None, ""


def select_photo_url(photo: dict) -> str:
    return photo_source(photo)[1]


def prepare_download_items(photos: list) -> list:
    """Assign deterministic, collision-free target names before concurrency starts."""
    candidates = []
    counts = {}
    for index, photo in enumerate(photos, start=1):
        fallback = f"photo_{index:06d}.jpg"
        raw_name = str(photo.get("name") or fallback)
        # Avoid storing signed URLs when a malformed record uses one as its name.
        if "://" in raw_name:
            raw_name = fallback
        name = sanitize_component(raw_name, fallback)
        if not os.path.splitext(name)[1]:
            name = fit_component(name, ".jpg")
        candidates.append(name)
        key = name.casefold()
        counts[key] = counts.get(key, 0) + 1

    items = []
    used = {FAILURE_FILENAME}
    for index, (photo, name) in enumerate(zip(photos, candidates), start=1):
        target = name
        if counts[name.casefold()] > 1:
            stem, ext = os.path.splitext(name)
            raw_id = str(photo.get("id") or f"{index:06d}")
            identity = sanitize_component(
                raw_id if "://" not in raw_id else f"{index:06d}",
                f"{index:06d}",
                max_length=40,
            )
            target = fit_component(stem, ext, "_" + identity)

        stem, ext = os.path.splitext(target)
        counter = index
        while target.casefold() in used or target.lower().endswith(".part"):
            if ext.lower() == ".part":
                stem, ext = target, ".jpg"
            target = fit_component(stem, ext, f"_{counter:06d}")
            counter += 1
        used.add(target.casefold())
        items.append((photo, target))
    return items


def retry_after_seconds(value: Optional[str]) -> Optional[float]:
    """Parse an HTTP Retry-After value expressed as seconds or an HTTP date."""
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            return max(0.0, retry_at.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return None


@contextmanager
def temporary_output(directory: Path):
    """Own just this attempt's staging file, even when a task is cancelled."""
    handle = tempfile.NamedTemporaryFile(
        mode="wb", prefix=".alltuu-", suffix=".part", dir=directory, delete=False,
    )
    path = Path(handle.name)
    try:
        with handle:
            yield handle, path
    finally:
        path.unlink(missing_ok=True)


def publish_new(source: Path, target: Path) -> None:
    """Publish without replacing a file created by another process."""
    if os.name == "nt":
        source.rename(target)  # Windows refuses to rename onto an existing path.
    else:
        os.link(source, target)  # The context manager removes the staging name.


def failure(name: str, reason: str) -> dict:
    return {"status": "failed", "name": name, "error": reason}


def save_failures(output_dir: Path, failures: list, *, clear_previous=True) -> Path:
    """Replace only a prior downloader report, never arbitrary user data."""
    target = output_dir / FAILURE_FILENAME
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("Failure report path is not a regular file")
    previous = target.exists()
    if previous:
        try:
            records = json.loads(target.read_text(encoding="utf-8"))
        except (ValueError, RecursionError):
            records = None
        if not (isinstance(records, list) and records and all(
            isinstance(row, dict) and set(row) == {"name", "status", "error"}
            and row["status"] == "failed" and isinstance(row["name"], str)
            and isinstance(row["error"], str) for row in records
        )):
            if failures:
                raise ValueError("Failure report path contains an unrelated file")
            return target
    if failures:
        with temporary_output(output_dir) as (handle, staged):
            handle.write(json.dumps(failures, ensure_ascii=False, indent=2).encode("utf-8"))
            handle.close()
            if previous:
                staged.replace(target)
            else:
                publish_new(staged, target)
    elif previous and clear_previous:
        target.unlink()
    return target


async def save_response(resp, filepath: Path, progress: Progress, task_id):
    """Validate streaming response metadata before committing its bytes."""
    mime = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if mime and not (mime.startswith("image/") or mime == "application/octet-stream"):
        return failure(filepath.name, "Unexpected response content type")

    with temporary_output(filepath.parent) as (handle, staged):
        written = 0
        async for chunk in resp.content.iter_chunked(256 * 1024):
            chunk_size = len(chunk)
            progress.advance(task_id, chunk_size)
            handle.write(chunk)
            written += chunk_size
        handle.close()
        if written < MIN_FILE_BYTES:
            raise ValueError("Response too small")
        length = resp.headers.get("Content-Length")
        if length is not None and not resp.headers.get("Content-Encoding"):
            if int(length) != written:
                raise ValueError("Incomplete response")
        publish_new(staged, filepath)
    return {"status": "downloaded", "name": filepath.name}


async def download_single(
    session: aiohttp.ClientSession,
    photo: dict,
    target_name: str,
    output_dir: Path,
    progress: Progress,
    task_id,
    semaphore: asyncio.Semaphore,
    max_retries: int,
    request_timeout: int,
    request_delay: float,
):
    """Download one photo, counting repeated payloads and never deleting old files."""
    url = select_photo_url(photo)
    if not url:
        return failure(target_name, "No HTTPS image URL")

    filepath = output_dir / target_name
    if filepath.is_symlink():
        return failure(target_name, "Target is a link")
    if filepath.exists():
        if filepath.is_file() and filepath.stat().st_size >= MIN_FILE_BYTES:
            return {"status": "skipped", "name": target_name}
        return failure(target_name, "Target exists; inspect it before retrying")

    for attempt in range(max_retries):
        delay = RETRY_DELAY * (attempt + 1)
        try:
            async with semaphore:
                if request_delay:
                    await asyncio.sleep(request_delay)
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=request_timeout),
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 200:
                        return await save_response(resp, filepath, progress, task_id)
                    reason = f"HTTP {resp.status}"
                    if resp.status not in (408, 429) and not 500 <= resp.status < 600:
                        return failure(target_name, reason)
                    retry_after = retry_after_seconds(resp.headers.get("Retry-After"))
                    if retry_after is not None:
                        if retry_after > MAX_RETRY_WAIT:
                            return failure(target_name, reason + " (retry later)")
                        delay = retry_after
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, ValueError) as exc:
            # HTTP exception text may contain a signed URL.
            reason = type(exc).__name__
        except OSError as exc:
            return failure(target_name, type(exc).__name__)
        if attempt + 1 == max_retries:
            return failure(target_name, reason)
        # Release the response and concurrency slot before backing off.
        await asyncio.sleep(min(delay, MAX_RETRY_WAIT))

    return failure(target_name, "Retry limit reached")


async def download_all(
    photos: list,
    output_dir: Path,
    workers: int,
    max_retries: int,
    request_timeout: int,
    request_delay: float,
    *,
    extraction_complete: bool = True,
):
    """Download all photos concurrently."""
    photos = [p if isinstance(p, dict) else {} for p in photos]
    total = len(photos)
    semaphore = asyncio.Semaphore(workers)
    download_items = prepare_download_items(photos)

    # Metadata may be missing or describe a different resolution.
    try:
        sizes = [int(p.get("size") or 0) for p in photos]
    except (TypeError, ValueError, OverflowError):
        sizes = []
    estimate = filesize.decimal(sum(sizes)) if sizes and min(sizes) > 0 else "unknown"

    sources = dict.fromkeys(PHOTO_URL_KEYS, 0)
    for photo in photos:
        key, _ = photo_source(photo)
        if key:
            sources[key] += 1
    unavailable = total - sum(sources.values())

    console.print()
    console.print(
        Panel(
            f"Photos: [bold]{total}[/bold]\n"
            f"  Original: {sources['originalUrl']}  |  Big: {sources['bigUrl']}  |  "
            f"1920: {sources['url1920']}  |  Thumb: {sources['thumbnailUrl']}\n"
            f"Missing HTTPS URL: {unavailable}\n"
            f"Est. album size: [bold]{estimate}[/bold]\n"
            f"Workers: [bold]{workers}[/bold]\n"
            f"Request delay: [bold]{request_delay:.2f}s[/bold]\n"
            f"Save to: [bold]{escape(str(output_dir))}[/bold]",
            title="Download Overview",
            border_style="blue",
        )
    )

    if sources["thumbnailUrl"] and sources["thumbnailUrl"] == total - unavailable:
        console.print(
            "[yellow]⚠ Only thumbnail URLs available; images may not be full resolution[/yellow]"
        )

    headers = {
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        ),
        'Referer': 'https://m.alltuu.com/',
    }

    connector = aiohttp.TCPConnector(limit=workers, limit_per_host=workers)
    start_time = time.monotonic()

    async with aiohttp.ClientSession(headers=headers, connector=connector) as session:
        files = Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]Processed {task.completed}/{task.total} files"),
            BarColumn(),
            TaskProgressColumn(),
            TimeRemainingColumn(),
            console=console,
        )
        transfer = Progress(
            TextColumn("Received this run"),
            FileSizeColumn(),
            TransferSpeedColumn(),
            console=console,
        )
        file_id = files.add_task("Files", total=total)
        # Retries consume bandwidth again, while skipped files consume none.
        byte_id = transfer.add_task("Received", total=None)

        async def process_photo(photo, target_name):
            try:
                return await download_single(
                    session, photo, target_name, output_dir,
                    transfer, byte_id, semaphore,
                    max_retries, request_timeout, request_delay,
                )
            except Exception as exc:
                return failure(target_name, type(exc).__name__)
            finally:
                files.advance(file_id)

        with Live(Group(files, transfer), console=console):
            tasks = [process_photo(photo, name) for photo, name in download_items]
            results = await asyncio.gather(*tasks)

    downloaded = sum(1 for r in results if r["status"] == "downloaded")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    failed_results = [r for r in results if r["status"] == "failed"]
    fail = len(failed_results)
    elapsed = time.monotonic() - start_time
    received = transfer.tasks[byte_id].completed

    failure_manifest = save_failures(
        output_dir, failed_results, clear_previous=bool(total and extraction_complete)
    )

    console.print()
    table = Table(title="Download Complete", box=box.ROUNDED)
    table.add_column("Item", style="cyan")
    table.add_column("Result", style="green", justify="right")
    table.add_row("Downloaded", f"{downloaded}")
    table.add_row("Already present", f"{skipped}")
    if fail > 0:
        table.add_row("Failed", f"[red]{fail}[/red]")
        table.add_row("Failure list", escape(str(failure_manifest)))
    table.add_row("Time", f"{elapsed:.1f}s")
    table.add_row("Received this run", filesize.decimal(received))
    if elapsed > 0:
        table.add_row("Average speed", f"{filesize.decimal(received / elapsed)}/s")
    table.add_row("Saved to", escape(str(output_dir)))
    console.print(table)

    return downloaded + skipped, fail


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Alltuu (喔图) Batch Photo Downloader — "
                    "organize downloads from albums you are authorized to access.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            '  python alltuu_downloader.py "https://m.alltuu.com/album/xxxx/?menu=live"\n'
            '  python alltuu_downloader.py "https://m.alltuu.com/album/xxxx/?menu=live" '
            "-o ~/Photos -w 4\n"
            '  python alltuu_downloader.py "https://m.alltuu.com/album/xxxx/?menu=live" '
            "--no-headless\n"
        ),
    )
    parser.add_argument("url", help="Alltuu album URL")
    parser.add_argument(
        "-o", "--output", default=".",
        help="Output directory (default: current directory)",
    )
    parser.add_argument(
        "-w", "--workers", type=worker_count, default=DEFAULT_WORKERS,
        help=(
            f"Concurrent downloads, 1-{MAX_WORKERS} "
            f"(default: {DEFAULT_WORKERS})"
        ),
    )
    parser.add_argument(
        "-t", "--timeout", type=positive_int, default=DEFAULT_TIMEOUT,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--retries", type=positive_int, default=DEFAULT_RETRIES,
        help=f"Max attempts per photo, including the first (default: {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--request-delay", type=nonnegative_float, default=DEFAULT_REQUEST_DELAY,
        help=(
            "Delay before each request in seconds "
            f"(default: {DEFAULT_REQUEST_DELAY})"
        ),
    )
    parser.add_argument(
        "--no-headless", action="store_true",
        help="Show browser window (useful for debugging)",
    )

    args = parser.parse_args(argv)

    console.print(
        Panel(
            f"[bold cyan]Alltuu Photo Downloader v{VERSION}[/bold cyan]\n"
            "[dim]Resumable downloads for albums you are authorized to access[/dim]",
            style="blue",
        )
    )

    album_url = args.url.strip()

    try:
        album_id = parse_alltuu_url(album_url)
        console.print("[green]✓ Album input accepted[/green]")
    except ValueError as e:
        console.print(f"[red]✗ {e}[/red]")
        return 1

    album_url = normalize_album_url(album_url, album_id)
    try:
        return run_album(args, album_id, album_url)
    except KeyboardInterrupt:
        console.print("[yellow]Interrupted. Completed files are preserved.[/yellow]")
        return 130
    except ImportError:
        console.print("[red]Install the dependencies listed in requirements.txt.[/red]")
    except (OSError, ValueError, RuntimeError) as exc:
        console.print(f"[red]Cannot finish this album ({type(exc).__name__}). "
                      "Check the output directory and failed-downloads.json.[/red]")
    return 1


def run_album(args, album_id: str, album_url: str) -> int:
    # --- Extract photos ---
    result = extract_photos(album_id, album_url, headless=not args.no_headless)
    photos = result.get('photos', [])
    title = result.get('title', f'alltuu_{album_id[:8]}')

    if not isinstance(photos, list) or not photos:
        console.print("[red]✗ No photos extracted[/red]")
        console.print(
            "[yellow]Possible causes: password-protected album, "
            "expired link, or network issue[/yellow]"
        )
        return 1

    incomplete = result.get("extraction_errors", False)
    expected = result.get("total_expected", 0)
    if expected and len(photos) < expected:
        console.print("[yellow]Fewer unique records than estimated. "
                      "Check the album for overlaps or missing photos.[/yellow]")

    # --- Create output directory ---
    output_dir = resolve_output_directory(args.output, title, album_id)
    output_dir.mkdir(parents=True, exist_ok=True)

    # --- Download ---
    success, fail = asyncio.run(
        download_all(
            photos, output_dir,
            workers=args.workers,
            max_retries=args.retries,
            request_timeout=args.timeout,
            request_delay=args.request_delay,
            extraction_complete=not incomplete and len(photos) >= expected,
        )
    )

    if success > 0:
        console.print(
            f"\n[bold green]✓ {success} downloaded or already present[/bold green]\n"
            f"  [bold]{escape(str(output_dir))}[/bold]"
        )
    if fail > 0:
        console.print(
            f"[yellow]⚠ {fail} photo(s) failed. "
            f"Re-run to retry (already downloaded files are skipped).[/yellow]"
        )
    if incomplete:
        console.print("[yellow]Some album segments could not be loaded.[/yellow]")
    return 1 if fail or incomplete else 0


if __name__ == '__main__':
    sys.exit(main())
