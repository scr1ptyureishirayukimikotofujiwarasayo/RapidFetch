#!/usr/bin/python3
"""RapidFetch - a polished, dark-themed download manager for KDE.

Built with tkinter and the Python standard library only.  Networking never runs
on the Tk UI thread.  Downloads are written to private temporary files and are
hard-linked into place atomically, so an existing file is never overwritten and
downloaded content is never executed or made executable.
"""

from __future__ import annotations

import codecs
import errno
import http.client
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import (
    FIRST_COMPLETED,
    CancelledError,
    ThreadPoolExecutor,
    wait,
)
from contextlib import contextmanager
from datetime import datetime
from email.message import Message
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import tkinter as tk
from tkinter import filedialog, font as tkfont, ttk

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

APP_NAME = "RapidFetch"
APP_VERSION = "1.0"

MAX_CONCURRENT_JOBS = 3          # global job limit
MAX_RANGE_WORKERS = 8            # per-file parallel byte ranges
RANGE_THRESHOLD = 2 * 1024 * 1024  # use ranges for files >= 2 MiB
MIN_RANGE_SIZE = 256 * 1024      # smallest range worth scheduling
READ_BLOCK = 64 * 1024
MAX_RETRIES = 3                  # retries after the first attempt
RETRY_BACKOFF = 0.5              # seconds; doubles each retry
HTTP_TIMEOUT = 20.0
HTML_MAX_BYTES = 2 * 1024 * 1024
HISTORY_LIMIT = 500
USER_AGENT = "RapidFetch/1.0 (Python urllib; HTTP/HTTPS download manager)"
ALLOWED_SCHEMES = ("http", "https")
RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}

BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Encoding": "identity",
}

# Palette: deep slate surfaces with teal accents.
COLORS = {
    "bg": "#0f1419",
    "panel": "#161d24",
    "panel_alt": "#1b242d",
    "field": "#0c1116",
    "border": "#26323c",
    "fg": "#e7eef4",
    "muted": "#8d9ca8",
    "accent": "#2dd4bf",
    "accent_strong": "#14b8a6",
    "accent_dark": "#0f766e",
    "accent_ink": "#04211e",
    "selection": "#134e4a",
    "success": "#4ade80",
    "warning": "#fbbf24",
    "error": "#f87171",
    "button": "#1d2832",
    "button_active": "#273541",
    "button_pressed": "#131b22",
}

STATE_LABELS = {
    "queued": "Queued",
    "probing": "Checking…",
    "downloading": "Downloading",
    "finalizing": "Finishing…",
    "completed": "Completed",
    "failed": "Failed",
    "canceled": "Canceled",
}
TERMINAL_STATES = ("completed", "failed", "canceled")


# ---------------------------------------------------------------------------
# Exceptions and small helpers
# ---------------------------------------------------------------------------


class RapidFetchError(Exception):
    pass


class DownloadError(RapidFetchError):
    pass


class FatalDownloadError(DownloadError):
    pass


class HttpStatusError(FatalDownloadError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class RetryableError(RapidFetchError):
    pass


class JobCanceled(RapidFetchError):
    pass


class RangeUnavailable(RapidFetchError):
    pass


class RangeAborted(RapidFetchError):
    pass


def make_headers(extra=None):
    headers = dict(BASE_HEADERS)
    if extra:
        headers.update(extra)
    return headers


def describe_exception(exc):
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if reason is not None and str(reason):
            return str(reason)
        return "Network error"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "Connection timed out"
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


def http_error_from(exc):
    code = getattr(exc, "code", None)
    reason = getattr(exc, "reason", "") or ""
    try:
        exc.close()
    except Exception:
        pass
    message = f"HTTP {code}: {reason}" if reason else f"HTTP {code}"
    if code in RETRYABLE_HTTP_CODES:
        return RetryableError(message)
    return HttpStatusError(code, message)


def is_retryable_error(exc):
    if isinstance(exc, RetryableError):
        return True
    if isinstance(exc, (DownloadError, JobCanceled, RangeUnavailable, RangeAborted)):
        return False
    if isinstance(exc, URLError):
        return True
    if isinstance(
        exc,
        (
            socket.timeout,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
            OSError,
        ),
    ):
        return True
    return False


def open_http(opener, req, timeout):
    try:
        return opener.open(req, timeout=timeout)
    except HTTPError as exc:
        raise http_error_from(exc) from None


# ---------------------------------------------------------------------------
# URL, filename and range helpers
# ---------------------------------------------------------------------------


def validate_http_url(url):
    if not isinstance(url, str):
        raise FatalDownloadError("Invalid URL.")
    s = url.strip()
    if not s:
        raise DownloadError("Enter a URL first.")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in s):
        raise FatalDownloadError("URL contains whitespace or control characters.")
    try:
        parts = urlsplit(s)
    except ValueError as exc:
        raise FatalDownloadError(f"Invalid URL: {exc}") from exc
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise FatalDownloadError("Only HTTP and HTTPS URLs are allowed.")
    if not parts.hostname:
        raise FatalDownloadError("URL is missing a hostname.")
    try:
        _ = parts.port
    except ValueError as exc:
        raise FatalDownloadError("URL has an invalid port.") from exc
    return s


def normalize_user_url(raw):
    s = (raw or "").strip()
    if not s:
        raise DownloadError("Enter a URL first.")
    if "://" not in s:
        if re.match(
            r"^(?:file|ftp|ftps|sftp|mailto|javascript|data|tel|about|blob|gopher|ws|wss|chrome|view-source):",
            s,
            re.I,
        ):
            raise FatalDownloadError("Only HTTP and HTTPS URLs are allowed.")
        s = ("https:" + s) if s.startswith("//") else ("https://" + s)
    return validate_http_url(s)


def _without_fragment(url):
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    except ValueError:
        return url


def extract_url_from_text(text):
    if not text:
        return ""
    match = re.search(r"https?://[^\s<>\"']+", text, re.I)
    if match:
        return match.group(0).rstrip(").,;:")
    return text.strip()


class SafeRedirectHandler(HTTPRedirectHandler):
    """Refuses redirects whose target is not HTTP(S)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        validate_http_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def make_opener():
    return build_opener(SafeRedirectHandler())


_INVALID_NAME_RE = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*]+')


def _truncate_filename(name, max_bytes=200):
    encoded = name.encode("utf-8", "ignore")
    if len(encoded) <= max_bytes:
        return name
    root, ext = os.path.splitext(name)
    ext_enc = ext.encode("utf-8", "ignore")
    if len(ext_enc) > 40:
        ext = ""
        ext_enc = b""
    budget = max(1, max_bytes - len(ext_enc))
    root = root.encode("utf-8", "ignore")[:budget].decode("utf-8", "ignore").rstrip()
    return (root + ext) or "download"


def sanitize_filename(name, fallback="download"):
    """Return a single safe path component (never a path or dot-name)."""
    if not name:
        return fallback
    text = str(name).replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    text = _INVALID_NAME_RE.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    if not text or text in (".", ".."):
        return fallback
    text = _truncate_filename(text)
    text = text.strip().strip(".")
    return text or fallback


def unique_path(dest_dir, filename):
    """Pick a non-existing path, appending ' (n)' before the extension."""
    base = os.path.join(dest_dir, filename)
    if not os.path.lexists(base):
        return base
    root, ext = os.path.splitext(filename)
    for index in range(1, 10000):
        candidate = os.path.join(dest_dir, f"{root} ({index}){ext}")
        if not os.path.lexists(candidate):
            return candidate
    return os.path.join(dest_dir, f"{root} ({uuid.uuid4().hex[:8]}){ext}")


def filename_from_url(url):
    try:
        path = urlsplit(url).path
    except ValueError:
        path = ""
    base = unquote(path.rsplit("/", 1)[-1]) if path else ""
    return sanitize_filename(base, "download")


def filename_from_headers(headers, url):
    disposition = headers.get("Content-Disposition")
    if disposition:
        try:
            message = Message()
            message["content-disposition"] = disposition
            candidate = message.get_filename()
        except Exception:
            candidate = None
        if candidate:
            return sanitize_filename(candidate, filename_from_url(url))
    return filename_from_url(url)


def parse_content_length(headers):
    value = headers.get("Content-Length")
    if value is None:
        return None
    try:
        length = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return length if length >= 0 else None


_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.I)


def parse_content_range(value):
    """Return (start, end, total_or_None) or None if malformed."""
    if not value:
        return None
    match = _CONTENT_RANGE_RE.match(str(value))
    if not match:
        return None
    total = None if match.group(3) == "*" else int(match.group(3))
    return int(match.group(1)), int(match.group(2)), total


def check_identity_encoding(headers):
    encoding = headers.get("Content-Encoding")
    if encoding and encoding.strip().lower() != "identity":
        raise FatalDownloadError(
            f"Server used unsupported Content-Encoding: {encoding.strip()}"
        )


def split_ranges(total, max_parts=MAX_RANGE_WORKERS, min_size=MIN_RANGE_SIZE):
    """Split total bytes into at most max_parts contiguous inclusive ranges."""
    if not total or total <= 0:
        return []
    parts = max(1, min(max_parts, total // max(1, min_size)))
    base, remainder = divmod(int(total), parts)
    chunks = []
    start = 0
    for index in range(parts):
        size = base + (1 if index < remainder else 0)
        if size <= 0:
            continue
        chunks.append((start, start + size - 1))
        start += size
    return chunks


# ---------------------------------------------------------------------------
# Network probing / page scanning
# ---------------------------------------------------------------------------


class ProbeInfo:
    """Metadata discovered by probe_url()."""

    def __init__(
        self,
        original_url,
        final_url,
        filename,
        total,
        range_supported,
        etag=None,
        last_modified=None,
        content_type="",
    ):
        self.original_url = original_url
        self.final_url = final_url
        self.filename = filename
        self.total = total
        self.range_supported = range_supported
        self.etag = etag
        self.last_modified = last_modified
        self.content_type = content_type

    @property
    def if_range(self):
        """Strong validator usable for If-Range, or None."""
        if self.etag:
            tag = self.etag.strip()
            if tag and not tag.upper().startswith("W/"):
                return tag
        if self.last_modified:
            return self.last_modified.strip()
        return None


def _probe_without_range(url, opener, timeout):
    """HEAD, falling back to a header-only GET, for servers that reject ranges."""
    last_error = None
    for method in ("HEAD", "GET"):
        req = Request(url, method=method, headers=make_headers())
        try:
            resp = open_http(opener, req, timeout)
        except HttpStatusError as exc:
            last_error = exc
            continue
        try:
            final_url = validate_http_url(resp.geturl())
            check_identity_encoding(resp.headers)
            total = parse_content_length(resp.headers)
            return ProbeInfo(
                original_url=url,
                final_url=final_url,
                filename=filename_from_headers(resp.headers, final_url),
                total=total,
                range_supported=False,
                etag=(resp.headers.get("ETag") or "").strip() or None,
                last_modified=(resp.headers.get("Last-Modified") or "").strip() or None,
                content_type=resp.headers.get("Content-Type", "") or "",
            )
        finally:
            try:
                resp.close()
            except Exception:
                pass
    if last_error is not None:
        raise last_error
    raise FatalDownloadError("Could not read response metadata.")


def probe_url(url, timeout=HTTP_TIMEOUT):
    """Inspect a URL with a one-byte identity range probe.

    Returns ProbeInfo.  A valid 206 proves range support and gives us a stable
    validator for If-Range.  A 200 means the server ignored Range, so the job
    uses a single identity stream instead.
    """
    url = validate_http_url(url)
    opener = make_opener()
    req = Request(url, headers=make_headers({"Range": "bytes=0-0"}))
    try:
        resp = open_http(opener, req, timeout)
    except HttpStatusError as exc:
        if exc.code == 416:
            return _probe_without_range(url, make_opener(), timeout)
        raise
    try:
        final_url = validate_http_url(resp.geturl())
        check_identity_encoding(resp.headers)
        status = getattr(resp, "status", None)
        etag = (resp.headers.get("ETag") or "").strip() or None
        last_modified = (resp.headers.get("Last-Modified") or "").strip() or None
        content_type = resp.headers.get("Content-Type", "") or ""
        filename = filename_from_headers(resp.headers, final_url)
        content_length = parse_content_length(resp.headers)
        total = content_length

        if status == 206:
            parsed = parse_content_range(resp.headers.get("Content-Range"))
            valid = (
                parsed is not None
                and parsed[0] == 0
                and parsed[1] == 0
                and parsed[2] is not None
                and parsed[2] > 0
                and (content_length is None or content_length == 1)
            )
            if valid:
                body = b""
                try:
                    body = resp.read(1)
                except http.client.IncompleteRead as exc:
                    body = exc.partial or b""
                if len(body) == 1:
                    return ProbeInfo(
                        original_url=url,
                        final_url=final_url,
                        filename=filename,
                        total=parsed[2],
                        range_supported=True,
                        etag=etag,
                        last_modified=last_modified,
                        content_type=content_type,
                    )
            # A malformed range response is treated as "no ranges" and the
            # caller falls back to a single stream.
            if parsed is not None and parsed[2] is not None:
                total = parsed[2]
            return ProbeInfo(
                original_url=url,
                final_url=final_url,
                filename=filename,
                total=total,
                range_supported=False,
                etag=etag,
                last_modified=last_modified,
                content_type=content_type,
            )

        if status == 200:
            return ProbeInfo(
                original_url=url,
                final_url=final_url,
                filename=filename,
                total=total,
                range_supported=False,
                etag=etag,
                last_modified=last_modified,
                content_type=content_type,
            )

        raise FatalDownloadError(
            f"Unexpected HTTP status {status} while checking the URL."
        )
    finally:
        try:
            resp.close()
        except Exception:
            pass


class _HrefParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []
        self.base = None

    def handle_starttag(self, tag, attrs):
        tag = (tag or "").lower()
        if tag not in ("a", "area", "base"):
            return
        for key, value in attrs:
            if key and key.lower() == "href" and value is not None:
                href = value.strip()
                if tag == "base":
                    if self.base is None and href:
                        self.base = href
                elif href:
                    self.hrefs.append(href)
                break


def extract_links(html_text, base_url):
    """Resolve HTTP(S) links from HTML, preserving order and removing duplicates."""
    base_url = validate_http_url(base_url)
    parser = _HrefParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass

    effective_base = base_url
    if parser.base:
        candidate = urljoin(base_url, quote(parser.base.strip(), safe=":/?#[]@!$&'()*+,;=%~-._"))
        try:
            effective_base = validate_http_url(candidate)
        except DownloadError:
            effective_base = base_url

    base_key = _without_fragment(base_url)
    links = []
    seen = set()
    for href in parser.hrefs:
        raw = href.strip()
        if not raw or raw.startswith("#"):
            continue
        lower = raw.lower()
        if lower.startswith(
            ("javascript:", "mailto:", "data:", "tel:", "blob:", "about:", "file:", "ftp:")
        ):
            continue
        try:
            encoded = quote(raw, safe=":/?#[]@!$&'()*+,;=%~-._")
            resolved = validate_http_url(urljoin(effective_base, encoded))
        except (DownloadError, ValueError):
            continue
        resolved = _without_fragment(resolved)
        if resolved == base_key:
            continue
        if resolved not in seen:
            seen.add(resolved)
            links.append(resolved)
    return links


def detect_charset(headers, data):
    content_type = headers.get("Content-Type") or ""
    match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", content_type, re.I)
    if not match:
        head = data[:8192].decode("ascii", "ignore")
        match = re.search(
            r"<meta[^>]+charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", head, re.I
        )
    charset = match.group(1) if match else "utf-8"
    try:
        codecs.lookup(charset)
    except LookupError:
        charset = "utf-8"
    return charset


def fetch_page_links(url, timeout=HTTP_TIMEOUT, max_bytes=HTML_MAX_BYTES, cancel_event=None):
    """Fetch an HTML page off the UI thread and return (links, final_url, truncated)."""
    url = validate_http_url(normalize_user_url(url))
    last_error = None
    for attempt in range(MAX_RETRIES + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise JobCanceled()
        try:
            req = Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "identity",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
                },
            )
            resp = open_http(make_opener(), req, timeout)
            try:
                final_url = validate_http_url(resp.geturl())
                check_identity_encoding(resp.headers)
                status = getattr(resp, "status", None)
                if status != 200:
                    raise FatalDownloadError(f"HTTP {status} while fetching the page.")
                content_type = (resp.headers.get("Content-Type") or "").strip()
                ctl = content_type.lower()
                if ctl and not any(
                    token in ctl for token in ("html", "xhtml", "xml", "text/plain")
                ):
                    raise FatalDownloadError("That URL did not return an HTML page.")
                pieces = []
                received = 0
                truncated = False
                while received <= max_bytes:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCanceled()
                    part = resp.read(min(READ_BLOCK, max_bytes + 1 - received))
                    if not part:
                        break
                    pieces.append(part)
                    received += len(part)
                    if received > max_bytes:
                        truncated = True
                        break
                data = b"".join(pieces)
                if len(data) > max_bytes:
                    data = data[:max_bytes]
                    truncated = True
                charset = detect_charset(resp.headers, data)
                text = data.decode(charset, errors="replace")
                return extract_links(text, final_url), final_url, truncated
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        except JobCanceled:
            raise
        except DownloadError:
            raise
        except Exception as exc:
            if not is_retryable_error(exc):
                raise DownloadError(describe_exception(exc)) from exc
            last_error = exc
            if attempt >= MAX_RETRIES:
                raise DownloadError(
                    f"Could not fetch page after {MAX_RETRIES + 1} attempts: "
                    f"{describe_exception(exc)}"
                ) from exc
            wait_time = RETRY_BACKOFF * (2 ** attempt)
            if cancel_event is not None:
                if cancel_event.wait(wait_time):
                    raise JobCanceled()
            else:
                time.sleep(wait_time)
    raise DownloadError(describe_exception(last_error) if last_error else "Could not fetch page.")


# ---------------------------------------------------------------------------
# Download job
# ---------------------------------------------------------------------------


_LINK_FALLBACK_ERRNOS = {
    errno.EPERM,
    errno.EACCES,
    errno.EOPNOTSUPP,
    errno.EXDEV,
    errno.EMLINK,
    errno.ENOSYS,
}
if hasattr(errno, "ENOTSUP"):
    _LINK_FALLBACK_ERRNOS.add(errno.ENOTSUP)


def _future_exception(future):
    try:
        return future.exception()
    except CancelledError:
        return None


class DownloadJob:
    """One download.  run() executes entirely on a worker thread."""

    def __init__(self, job_id, url, dest_dir, range_threshold=RANGE_THRESHOLD, timeout=HTTP_TIMEOUT):
        self.id = job_id
        self.url = url
        self.dest_dir = os.path.abspath(os.path.expanduser(dest_dir))
        self.range_threshold = range_threshold
        self.timeout = timeout

        self.state = "queued"
        self.error = None
        self.fallback_reason = None
        self.final_url = url
        self.filename = filename_from_url(url)
        self.total = 0
        self.bytes_downloaded = 0
        self.size = 0
        self.speed = 0.0
        self.used_ranges = False
        self.final_path = None
        self.temp_path = None
        self.temp_fd = None
        self.created_at = time.time()
        self.finished_at = None

        self.pause_event = threading.Event()
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()

        self._lock = threading.RLock()
        self._resp_lock = threading.Lock()
        self._responses = set()

        self._sample_time = None
        self._sample_bytes = 0

    # -- state inspection -------------------------------------------------

    @property
    def is_terminal(self):
        with self._lock:
            return self.state in TERMINAL_STATES

    def snapshot(self):
        with self._lock:
            state = self.state
            terminal = state in TERMINAL_STATES
            paused = bool(self.pause_event.is_set()) and not terminal
            canceling = bool(self.cancel_event.is_set()) and not terminal and state != "canceled"
            if state == "completed":
                total = max(self.total, self.bytes_downloaded, self.size)
                downloaded = total
                progress = 1.0
            else:
                total = self.total
                downloaded = self.bytes_downloaded
                progress = min(1.0, downloaded / total) if total > 0 else 0.0
            if paused:
                status = "Paused"
            elif canceling:
                status = "Canceling…"
            else:
                status = STATE_LABELS.get(state, state)
            speed = (
                self.speed
                if state == "downloading" and not paused and not canceling
                else 0.0
            )
            eta = None
            if (
                state == "downloading"
                and not paused
                and not canceling
                and total > downloaded
                and speed > 0.0
            ):
                eta = (total - downloaded) / speed
            return {
                "id": self.id,
                "url": self.url,
                "final_url": self.final_url,
                "dest_dir": self.dest_dir,
                "filename": self.filename,
                "total": total,
                "downloaded": downloaded,
                "progress": progress,
                "speed": speed,
                "eta": eta,
                "state": state,
                "terminal": terminal,
                "paused": paused,
                "canceling": canceling,
                "status": status,
                "error": self.error,
                "final_path": self.final_path,
                "size": self.size,
                "used_ranges": self.used_ranges,
            }

    # -- UI-thread controls ----------------------------------------------

    def request_pause(self):
        with self._lock:
            if self.state in TERMINAL_STATES:
                return False
            self.pause_event.set()
            return True

    def request_resume(self):
        with self._lock:
            if self.state in TERMINAL_STATES:
                return False
            self.pause_event.clear()
            return True

    def request_cancel(self):
        with self._lock:
            if self.state in TERMINAL_STATES:
                return False
            self.cancel_event.set()
            self.pause_event.clear()
            if self.state == "queued":
                self.state = "canceled"
                self.error = None
                self.finished_at = time.time()
                self.done_event.set()
        # Wake any blocked socket read.
        self._abort_active_responses()
        return True

    # -- progress bookkeeping --------------------------------------------

    def _set_state(self, state):
        with self._lock:
            if self.state in TERMINAL_STATES:
                return
            self.state = state

    def _finish(self, state, error=None):
        with self._lock:
            self.state = state
            self.error = error
            self.finished_at = time.time()
            self.pause_event.clear()
            if state == "completed":
                size = int(self.size or self.bytes_downloaded)
                self.size = size
                self.total = size
                self.bytes_downloaded = size
            self.speed = 0.0
            self.done_event.set()

    def _add_bytes(self, count):
        if count <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self.bytes_downloaded += count
            if self._sample_time is None:
                self._sample_time = now
                self._sample_bytes = self.bytes_downloaded
                return
            elapsed = now - self._sample_time
            if elapsed >= 0.25:
                instant = (self.bytes_downloaded - self._sample_bytes) / elapsed
                if instant >= 0:
                    if self.speed <= 0.0:
                        self.speed = instant
                    else:
                        self.speed = 0.65 * self.speed + 0.35 * instant
                self._sample_time = now
                self._sample_bytes = self.bytes_downloaded

    def _set_exact_bytes(self, count):
        with self._lock:
            self.bytes_downloaded = count
            self._sample_time = time.monotonic()
            self._sample_bytes = count
            self.speed = 0.0

    def _register_response(self, resp):
        with self._resp_lock:
            self._responses.add(resp)

    def _unregister_response(self, resp):
        with self._resp_lock:
            self._responses.discard(resp)

    def _abort_active_responses(self):
        with self._resp_lock:
            responses = list(self._responses)
        for resp in responses:
            try:
                resp.close()
            except Exception:
                pass

    # -- waiting helpers --------------------------------------------------

    def _checkpoint(self, abort_event=None):
        while True:
            if self.cancel_event.is_set():
                raise JobCanceled()
            if abort_event is not None and abort_event.is_set():
                raise RangeAborted()
            if not self.pause_event.is_set():
                break
            if self.cancel_event.wait(0.08):
                raise JobCanceled()
        if self.cancel_event.is_set():
            raise JobCanceled()
        if abort_event is not None and abort_event.is_set():
            raise RangeAborted()

    def _wait_delay(self, delay, abort_event=None):
        deadline = time.monotonic() + max(0.0, delay)
        while True:
            if self.cancel_event.is_set():
                raise JobCanceled()
            if abort_event is not None and abort_event.is_set():
                raise RangeAborted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self.cancel_event.wait(min(remaining, 0.1)):
                raise JobCanceled()

    def _retry_call(self, func, what):
        attempt = 0
        while True:
            self._checkpoint()
            try:
                return func()
            except (JobCanceled, DownloadError):
                raise
            except Exception as exc:
                if self.cancel_event.is_set():
                    raise JobCanceled()
                if not is_retryable_error(exc):
                    raise DownloadError(f"{what} failed: {describe_exception(exc)}") from exc
                attempt += 1
                if attempt > MAX_RETRIES:
                    raise DownloadError(
                        f"{what} failed after {MAX_RETRIES + 1} attempts: "
                        f"{describe_exception(exc)}"
                    ) from exc
                self._wait_delay(RETRY_BACKOFF * (2 ** (attempt - 1)))

    # -- temporary file handling -----------------------------------------

    def _create_temp(self):
        try:
            os.makedirs(self.dest_dir, exist_ok=True)
        except OSError as exc:
            raise FatalDownloadError(
                f"Destination folder is not available: {exc.strerror or exc}"
            ) from exc
        path = os.path.join(self.dest_dir, f".rapidfetch-{uuid.uuid4().hex}.part")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
        except OSError as exc:
            raise FatalDownloadError(
                f"Could not create a temporary file: {exc.strerror or exc}"
            ) from exc
        self.temp_path = path
        self.temp_fd = fd

    def _close_temp_fd(self, sync=False):
        fd = self.temp_fd
        self.temp_fd = None
        if fd is not None:
            try:
                if sync:
                    os.fsync(fd)
            except OSError as exc:
                raise FatalDownloadError(
                    f"Could not flush the downloaded file: {exc.strerror or exc}"
                ) from exc
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _cleanup_temp(self):
        self._close_temp_fd(sync=False)
        path = self.temp_path
        self.temp_path = None
        if path:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _reset_partial(self):
        fd = self.temp_fd
        if fd is None:
            raise FatalDownloadError("Temporary file is no longer open.")
        try:
            os.ftruncate(fd, 0)
        except OSError as exc:
            raise FatalDownloadError(
                f"Could not reset the partial download: {exc.strerror or exc}"
            ) from exc
        self._set_exact_bytes(0)

    def _write_at(self, offset, data):
        fd = self.temp_fd
        if fd is None:
            raise FatalDownloadError("Temporary file is no longer open.")
        view = memoryview(data)
        written = 0
        try:
            while view:
                count = os.pwrite(fd, view, offset + written)
                if count <= 0:
                    raise OSError(errno.EIO, "short write")
                written += count
                view = view[count:]
        except OSError as exc:
            raise FatalDownloadError(
                f"Could not write to disk: {exc.strerror or exc}"
            ) from exc

    @contextmanager
    def _registered_response(self, req):
        resp = open_http(make_opener(), req, self.timeout)
        self._register_response(resp)
        try:
            yield resp
        finally:
            self._unregister_response(resp)
            try:
                resp.close()
            except Exception:
                pass

    # -- job body ---------------------------------------------------------

    def run(self):
        try:
            self._run_inner()
        except JobCanceled:
            self._cleanup_temp()
            self._finish("canceled", None)
            return
        except Exception as exc:
            self._cleanup_temp()
            message = (
                str(exc).strip()
                if isinstance(exc, RapidFetchError)
                else f"{exc.__class__.__name__}: {describe_exception(exc)}"
            )
            self._finish("failed", message or "Download failed")
            return
        self._finish("completed", None)

    def _run_inner(self):
        self._checkpoint()
        self._set_state("probing")
        info = self._retry_call(
            lambda: probe_url(self.url, timeout=self.timeout), "Checking URL"
        )
        self._checkpoint()
        with self._lock:
            self.final_url = info.final_url
            self.filename = info.filename
            self.total = info.total or 0
        self._create_temp()
        self._checkpoint()
        self._set_state("downloading")

        total = info.total
        can_range = (
            info.range_supported
            and total is not None
            and total >= self.range_threshold
            and info.if_range is not None
            and len(split_ranges(total, MAX_RANGE_WORKERS, MIN_RANGE_SIZE)) > 1
        )
        if can_range:
            try:
                self._download_ranges(info, self.temp_fd)
            except RangeUnavailable as exc:
                if self.cancel_event.is_set():
                    raise JobCanceled()
                self.fallback_reason = str(exc)
                self._set_state("downloading")
                self._reset_partial()
                self._download_single(info)
        else:
            self._download_single(info)

        self._checkpoint()
        self._set_state("finalizing")
        self._finalize_file()

    def _download_single(self, info):
        def attempt():
            self._reset_partial()
            req = Request(info.final_url, headers=make_headers())
            with self._registered_response(req) as resp:
                validate_http_url(resp.geturl())
                check_identity_encoding(resp.headers)
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise FatalDownloadError(
                        f"Server returned unexpected HTTP {status} for a full download."
                    )
                expected = parse_content_length(resp.headers)
                with self._lock:
                    self.total = expected if expected is not None else 0
                offset = 0
                while True:
                    self._checkpoint()
                    try:
                        block = resp.read(READ_BLOCK)
                    except http.client.IncompleteRead as exc:
                        if exc.partial:
                            self._write_at(offset, exc.partial)
                            offset += len(exc.partial)
                            self._add_bytes(len(exc.partial))
                        raise RetryableError(
                            "Connection closed before the download completed."
                        ) from exc
                    if not block:
                        break
                    self._write_at(offset, block)
                    offset += len(block)
                    self._add_bytes(len(block))
                if expected is not None and offset != expected:
                    raise RetryableError(
                        f"Connection closed early ({offset} of {expected} bytes)."
                    )
                with self._lock:
                    self.total = offset
                    self.bytes_downloaded = offset
                    self.size = offset

        self._retry_call(attempt, "Download")

    def _download_chunk(self, start, end, info, fd, abort_event):
        """Fetch one inclusive byte range, retrying from the last written byte."""
        pos = start
        attempt = 0
        validator = info.if_range
        expected_total = int(info.total)
        while pos <= end:
            self._checkpoint(abort_event)
            headers = make_headers({"Range": f"bytes={pos}-{end}"})
            if validator:
                headers["If-Range"] = validator
            req = Request(info.final_url, headers=headers)
            try:
                with self._registered_response(req) as resp:
                    validate_http_url(resp.geturl())
                    check_identity_encoding(resp.headers)
                    status = getattr(resp, "status", None)
                    if status != 206:
                        raise RangeUnavailable(
                            f"Server ignored a byte-range request (HTTP {status})."
                        )
                    parsed = parse_content_range(resp.headers.get("Content-Range"))
                    if (
                        parsed is None
                        or parsed[0] != pos
                        or parsed[1] != end
                        or parsed[2] != expected_total
                    ):
                        raise RangeUnavailable("Server returned an invalid Content-Range.")
                    if info.etag:
                        got_etag = (resp.headers.get("ETag") or "").strip()
                        if got_etag and got_etag != info.etag:
                            raise RangeUnavailable("Resource validator changed.")
                    if info.last_modified:
                        got_modified = (resp.headers.get("Last-Modified") or "").strip()
                        if got_modified and got_modified != info.last_modified:
                            raise RangeUnavailable("Resource modification time changed.")
                    content_length = parse_content_length(resp.headers)
                    wanted = end - pos + 1
                    if content_length is not None and content_length != wanted:
                        raise RangeUnavailable(
                            "Range response length does not match Content-Range."
                        )
                    remaining = wanted
                    while remaining > 0:
                        self._checkpoint(abort_event)
                        block = resp.read(min(READ_BLOCK, remaining))
                        if not block:
                            raise RetryableError(
                                "Connection closed before the range was complete."
                            )
                        self._write_at(pos, block)
                        pos += len(block)
                        remaining -= len(block)
                        self._add_bytes(len(block))
            except HttpStatusError as exc:
                if exc.code == 416:
                    raise RangeUnavailable("Server rejected the byte range.") from exc
                raise
            except (JobCanceled, RangeAborted, RangeUnavailable, FatalDownloadError):
                raise
            except Exception as exc:
                if self.cancel_event.is_set():
                    raise JobCanceled()
                if abort_event.is_set():
                    raise RangeAborted()
                if not is_retryable_error(exc):
                    if isinstance(exc, DownloadError):
                        raise FatalDownloadError(str(exc)) from exc
                    raise RangeUnavailable(describe_exception(exc)) from exc
                attempt += 1
                if attempt > MAX_RETRIES:
                    raise RangeUnavailable(
                        f"Byte range failed after {MAX_RETRIES + 1} attempts: "
                        f"{describe_exception(exc)}"
                    ) from exc
                self._wait_delay(RETRY_BACKOFF * (2 ** (attempt - 1)), abort_event)

    def _download_ranges(self, info, fd):
        total = int(info.total)
        chunks = split_ranges(total, MAX_RANGE_WORKERS, MIN_RANGE_SIZE)
        if len(chunks) < 2:
            raise RangeUnavailable("File is too small for parallel ranges.")
        try:
            os.ftruncate(fd, total)
        except OSError as exc:
            raise FatalDownloadError(
                f"Could not prepare the temporary file: {exc.strerror or exc}"
            ) from exc
        self._set_exact_bytes(0)

        abort_event = threading.Event()
        pool = ThreadPoolExecutor(
            max_workers=len(chunks), thread_name_prefix="rapidfetch-range"
        )
        futures = set()
        try:
            for start, end in chunks:
                futures.add(
                    pool.submit(self._download_chunk, start, end, info, fd, abort_event)
                )
            pending = set(futures)
            first_error = None
            while pending:
                done, pending = wait(
                    pending, timeout=0.1, return_when=FIRST_COMPLETED
                )
                if not done:
                    if self.cancel_event.is_set():
                        abort_event.set()
                        self._abort_active_responses()
                    continue
                for future in done:
                    error = _future_exception(future)
                    if error is not None and not isinstance(error, RangeAborted):
                        first_error = error
                        break
                if first_error is not None:
                    abort_event.set()
                    self._abort_active_responses()
                    for future in pending:
                        future.cancel()
                    break
            if first_error is not None:
                raise first_error
            for future in futures:
                error = _future_exception(future)
                if error is not None and not isinstance(error, RangeAborted):
                    raise error
            if self.cancel_event.is_set():
                raise JobCanceled()
            with self._lock:
                downloaded = self.bytes_downloaded
            if downloaded != total:
                raise RangeUnavailable(
                    f"Parallel byte count mismatch ({downloaded} of {total})."
                )
            try:
                size = os.fstat(fd).st_size
            except OSError as exc:
                raise FatalDownloadError(
                    f"Could not verify the temporary file: {exc.strerror or exc}"
                ) from exc
            if size != total:
                raise RangeUnavailable("Temporary file size does not match the expected length.")
            self.used_ranges = True
        finally:
            abort_event.set()
            pool.shutdown(wait=True, cancel_futures=True)

    def _finalize_file(self):
        fd = self.temp_fd
        temp_path = self.temp_path
        if fd is None or not temp_path:
            raise FatalDownloadError("There is no temporary file to finalize.")
        try:
            stat = os.fstat(fd)
        except OSError as exc:
            raise FatalDownloadError(
                f"Could not verify the downloaded file: {exc.strerror or exc}"
            ) from exc
        if self.total and stat.st_size != self.total:
            raise FatalDownloadError(
                f"Size verification failed: expected {self.total} bytes, "
                f"found {stat.st_size}."
            )
        if stat.st_size != self.bytes_downloaded:
            raise FatalDownloadError(
                "Downloaded byte count does not match the file size."
            )
        self._close_temp_fd(sync=True)
        size = int(stat.st_size)
        final_path = self._link_unique(temp_path, self.filename or "download")
        self.temp_path = None
        with self._lock:
            self.final_path = final_path
            self.size = size
            self.total = size
            self.bytes_downloaded = size

    def _link_unique(self, temp_path, filename):
        """Atomically publish temp_path without ever overwriting an existing file."""
        while True:
            target = unique_path(self.dest_dir, filename)
            try:
                os.link(temp_path, target)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in _LINK_FALLBACK_ERRNOS:
                    raise FatalDownloadError(
                        f"Could not save the file: {exc.strerror or exc}"
                    ) from exc
                # Filesystems without hard links: reserve a new name with
                # O_EXCL, then atomically replace only that reservation.
                try:
                    reservation = os.open(
                        target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666
                    )
                except FileExistsError:
                    continue
                except OSError as exc2:
                    raise FatalDownloadError(
                        f"Could not save the file: {exc2.strerror or exc2}"
                    ) from exc2
                try:
                    os.close(reservation)
                except OSError:
                    pass
                try:
                    os.replace(temp_path, target)
                except OSError as exc3:
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    raise FatalDownloadError(
                        f"Could not save the file: {exc3.strerror or exc3}"
                    ) from exc3
                return target
            else:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
                return target


# ---------------------------------------------------------------------------
# Download manager: 3 concurrent jobs, persistent history, event queue
# ---------------------------------------------------------------------------


def default_data_dir():
    override = os.environ.get("RAPIDFETCH_DATA_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".local", "share", "rapidfetch")


def default_download_dir():
    return os.path.join(os.path.expanduser("~"), "Downloads")


class DownloadManager:
    def __init__(self, data_dir=None, max_workers=MAX_CONCURRENT_JOBS):
        self.data_dir = os.path.abspath(os.path.expanduser(data_dir or default_data_dir()))
        self.history_path = os.path.join(self.data_dir, "history.json")
        self._lock = threading.RLock()
        self._history_lock = threading.Lock()
        self.jobs = []
        self._jobs_by_id = {}
        self._futures = {}
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)), thread_name_prefix="rapidfetch-job"
        )
        self.events = queue.Queue()
        self._history = []
        self._history_version = 0
        self._closed = False
        self._load_history()

    # -- job submission / control ----------------------------------------

    def add_job(self, url, dest_dir=None, range_threshold=RANGE_THRESHOLD, timeout=HTTP_TIMEOUT):
        url = normalize_user_url(url)
        destination = os.path.abspath(os.path.expanduser(dest_dir or default_download_dir()))
        job_id = uuid.uuid4().hex[:12]
        job = DownloadJob(
            job_id, url, destination, range_threshold=range_threshold, timeout=timeout
        )
        with self._lock:
            if self._closed:
                raise DownloadError("RapidFetch is shutting down.")
            self.jobs.append(job)
            self._jobs_by_id[job_id] = job
            try:
                self._futures[job_id] = self._executor.submit(self._run_job, job)
            except RuntimeError as exc:
                self.jobs.remove(job)
                self._jobs_by_id.pop(job_id, None)
                raise DownloadError("RapidFetch is shutting down.") from exc
        return job

    def get_job(self, job_id):
        with self._lock:
            return self._jobs_by_id.get(job_id)

    def list_jobs(self):
        with self._lock:
            return list(self.jobs)

    def pause_job(self, job_id):
        job = self.get_job(job_id)
        return job.request_pause() if job else False

    def resume_job(self, job_id):
        job = self.get_job(job_id)
        return job.request_resume() if job else False

    def cancel_job(self, job_id):
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            future = self._futures.get(job_id)
        if job is None:
            return False
        changed = job.request_cancel()
        if changed and future is not None:
            future.cancel()
        return changed

    def remove_finished(self):
        removed = []
        with self._lock:
            keep = []
            for job in self.jobs:
                if job.is_terminal:
                    removed.append(job.id)
                else:
                    keep.append(job)
            self.jobs = keep
            for job_id in removed:
                self._jobs_by_id.pop(job_id, None)
                self._futures.pop(job_id, None)
        return removed

    def _run_job(self, job):
        try:
            job.run()
        except Exception as exc:  # never let a worker die silently
            job._cleanup_temp()
            job._finish("failed", f"Unexpected error: {describe_exception(exc)}")
        snapshot = job.snapshot()
        state = snapshot["state"]
        if state == "completed":
            self._record_history(job, snapshot)
            folder = os.path.dirname(snapshot["final_path"] or snapshot["dest_dir"])
            self.events.put(
                ("completed", snapshot["id"], snapshot["filename"], folder)
            )
        elif state == "failed":
            self.events.put(
                ("failed", snapshot["id"], snapshot["filename"], snapshot["error"] or "Unknown error")
            )
        elif state == "canceled":
            self.events.put(("canceled", snapshot["id"], snapshot["filename"]))

    def shutdown(self, cancel=True, wait=False):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            jobs = list(self.jobs)
            futures = list(self._futures.values())
        if cancel:
            for job in jobs:
                try:
                    job.request_cancel()
                except Exception:
                    pass
            for future in futures:
                future.cancel()
        self._executor.shutdown(wait=wait, cancel_futures=True)

    # -- history ----------------------------------------------------------

    def _load_history(self):
        try:
            with open(self.history_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            print(f"RapidFetch: could not read history: {exc}", file=sys.stderr)
            return
        if isinstance(raw, dict):
            entries = raw.get("history", [])
        elif isinstance(raw, list):
            entries = raw
        else:
            entries = []
        clean = []
        if isinstance(entries, list):
            for item in entries:
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("url"), str)
                    and isinstance(item.get("path"), str)
                ):
                    clean.append(dict(item))
        with self._history_lock:
            self._history = clean[:HISTORY_LIMIT]
            self._history_version += 1

    def _save_history_locked(self):
        tmp_path = self.history_path + f".{uuid.uuid4().hex}.tmp"
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            payload = json.dumps(
                {"version": 1, "history": self._history},
                ensure_ascii=False,
                indent=2,
            )
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                raise
            os.replace(tmp_path, self.history_path)
        except OSError as exc:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            print(f"RapidFetch: could not save history: {exc}", file=sys.stderr)

    def _record_history(self, job, snapshot):
        final_path = snapshot.get("final_path") or ""
        entry = {
            "id": uuid.uuid4().hex,
            "url": snapshot["url"],
            "final_url": snapshot.get("final_url") or snapshot["url"],
            "filename": os.path.basename(final_path) or snapshot["filename"],
            "path": final_path,
            "size": int(snapshot.get("size") or 0),
            "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        with self._history_lock:
            self._history.insert(0, entry)
            del self._history[HISTORY_LIMIT:]
            self._history_version += 1
            self._save_history_locked()

    def get_history(self):
        with self._history_lock:
            return [dict(entry) for entry in self._history]

    def history_version(self):
        with self._history_lock:
            return self._history_version

    def clear_history(self):
        with self._history_lock:
            self._history = []
            self._history_version += 1
            self._save_history_locked()


# ---------------------------------------------------------------------------
# Formatting and desktop helpers
# ---------------------------------------------------------------------------


def human_size(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number < 0:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if unit == "B":
            if number < 1024:
                return f"{int(number)} B"
        elif number < 1024 or unit == "TiB":
            return f"{number:.1f} {unit}"
        number /= 1024.0
    return f"{number:.1f} TiB"


def human_speed(bytes_per_second):
    if not bytes_per_second or bytes_per_second <= 0:
        return "—"
    return f"{human_size(bytes_per_second)}/s"


def format_eta(seconds):
    if seconds is None or seconds < 0:
        return "—"
    total = int(seconds + 0.5)
    if total >= 3600:
        return f"{total // 3600}:{(total % 3600) // 60:02d}:{total % 60:02d}"
    return f"{total // 60:02d}:{total % 60:02d}"


def format_history_time(timestamp):
    try:
        return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(timestamp or "")[:16]


def pick_font_family(root):
    families = set(tkfont.families(root))
    for name in (
        "Noto Sans",
        "DejaVu Sans",
        "Liberation Sans",
        "Cantarell",
        "FreeSans",
        "Helvetica",
    ):
        if name in families:
            return name
    return "TkDefaultFont"


def open_in_default_browser(url):
    """Open an HTTP(S) URL in the desktop's default browser."""
    target = normalize_user_url(url)
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        subprocess.Popen(
            [xdg_open, target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return target
    if not webbrowser.open(target, new=2):
        raise DownloadError("Could not launch the default browser.")
    return target


def open_folder_in_file_manager(path):
    folder = os.path.abspath(os.path.expanduser(path))
    if os.path.isfile(folder):
        folder = os.path.dirname(folder)
    if not os.path.isdir(folder):
        raise DownloadError(f"Folder does not exist: {folder}")
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        subprocess.Popen(
            [xdg_open, folder],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return folder
    if not webbrowser.open("file://" + quote(folder)):
        raise DownloadError("Could not open the folder.")
    return folder


# ---------------------------------------------------------------------------
# Tk UI
# ---------------------------------------------------------------------------


class RapidFetchApp:
    def __init__(self, root):
        self.root = root
        self.manager = DownloadManager()
        self.family = pick_font_family(root)

        self.url_var = tk.StringVar()
        self.dest_var = tk.StringVar(value=self._initial_destination())
        self.status_var = tk.StringVar(value="Ready. Paste a link or use Find Files.")
        self.search_var = tk.StringVar()
        self.queue_summary_var = tk.StringVar(value="0 active · 0 queued · max 3 parallel jobs")
        self.find_summary_var = tk.StringVar(value="No page scanned yet.")
        self.link_detail_var = tk.StringVar(value="Select one or more links to download.")
        self.detail_var = tk.StringVar(value="No downloads yet.")
        self.history_detail_var = tk.StringVar(value="Select a history entry.")

        self._ui_queue = queue.Queue()
        self._link_iids = {}
        self._links = []
        self._fetch_seq = 0
        self._history_entries = []
        self._history_by_iid = {}
        self._last_history_version = -1
        self._queue_rows = set()
        self._pending_select_id = None

        self._configure_window()
        self._setup_style()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._refresh_queue()
        self._refresh_history(force=True)
        self._poll_events()

    # -- window and styling ----------------------------------------------

    def _initial_destination(self):
        return default_download_dir()

    def _configure_window(self):
        self.root.title(APP_NAME)
        self.root.configure(bg=COLORS["bg"])
        width, height = 1200, 780
        try:
            screen_w = self.root.winfo_screenwidth()
            screen_h = self.root.winfo_screenheight()
            x = max(0, (screen_w - width) // 2)
            y = max(0, (screen_h - height) // 3)
            self.root.geometry(f"{width}x{height}+{x}+{y}")
        except tk.TclError:
            self.root.geometry(f"{width}x{height}")
        self.root.minsize(980, 660)

    def _setup_style(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.style = style
        family = self.family
        style.configure(
            ".",
            background=COLORS["bg"],
            foreground=COLORS["fg"],
            fieldbackground=COLORS["field"],
            troughcolor=COLORS["field"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["border"],
            lightcolor=COLORS["border"],
            focuscolor=COLORS["accent"],
            selectbackground=COLORS["selection"],
            selectforeground=COLORS["fg"],
            font=(family, 10),
        )
        style.configure("Card.TFrame", background=COLORS["panel"])
        style.configure("Panel.TFrame", background=COLORS["panel"])

        # Buttons
        style.configure(
            "TButton",
            background=COLORS["button"],
            foreground=COLORS["fg"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["button"],
            lightcolor=COLORS["button"],
            focuscolor=COLORS["button"],
            relief="flat",
            borderwidth=0,
            padding=(13, 7),
            font=(family, 10),
        )
        style.map(
            "TButton",
            background=[
                ("disabled", COLORS["panel_alt"]),
                ("pressed", COLORS["button_pressed"]),
                ("active", COLORS["button_active"]),
            ],
            foreground=[("disabled", "#5a6772"), ("active", COLORS["fg"])],
            darkcolor=[("active", COLORS["button_active"])],
            lightcolor=[("active", COLORS["button_active"])],
        )
        style.configure(
            "Accent.TButton",
            background=COLORS["accent_strong"],
            foreground=COLORS["accent_ink"],
            darkcolor=COLORS["accent_strong"],
            lightcolor=COLORS["accent_strong"],
            focuscolor=COLORS["accent_strong"],
            font=(family, 10, "bold"),
            padding=(16, 7),
        )
        style.map(
            "Accent.TButton",
            background=[
                ("disabled", "#1f3b39"),
                ("pressed", COLORS["accent_dark"]),
                ("active", COLORS["accent"]),
            ],
            foreground=[("disabled", "#6c8c88"), ("active", COLORS["accent_ink"])],
            darkcolor=[
                ("disabled", "#1f3b39"),
                ("pressed", COLORS["accent_dark"]),
                ("active", COLORS["accent"]),
            ],
            lightcolor=[
                ("disabled", "#1f3b39"),
                ("pressed", COLORS["accent_dark"]),
                ("active", COLORS["accent"]),
            ],
        )
        style.configure(
            "Small.TButton", padding=(10, 5), font=(family, 9)
        )

        # Entries
        style.configure(
            "TEntry",
            fieldbackground=COLORS["field"],
            foreground=COLORS["fg"],
            insertcolor=COLORS["fg"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["field"],
            lightcolor=COLORS["border"],
            padding=8,
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", COLORS["accent"])],
            lightcolor=[("focus", COLORS["accent"])],
            darkcolor=[("focus", COLORS["accent"])],
            fieldbackground=[("readonly", COLORS["field"]), ("disabled", COLORS["panel_alt"])],
            foreground=[("readonly", COLORS["fg"]), ("disabled", COLORS["muted"])],
            selectbackground=[("readonly", COLORS["selection"])],
            selectforeground=[("readonly", COLORS["fg"])],
        )
        style.configure("URL.TEntry", font=(family, 11))
        style.configure("Dest.TEntry", font=(family, 10))
        style.configure("Search.TEntry", font=(family, 10), padding=6)

        # Notebook
        style.configure(
            "TNotebook",
            background=COLORS["bg"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["border"],
            lightcolor=COLORS["border"],
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background="#141b21",
            foreground=COLORS["muted"],
            bordercolor=COLORS["border"],
            darkcolor="#141b21",
            lightcolor="#141b21",
            padding=(18, 9),
            font=(family, 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[
                ("selected", COLORS["panel"]),
                ("active", COLORS["panel_alt"]),
            ],
            foreground=[("selected", COLORS["accent"]), ("active", COLORS["fg"])],
            darkcolor=[("selected", COLORS["panel"])],
            lightcolor=[("selected", COLORS["panel"])],
        )

        # Treeview
        style.configure(
            "Treeview",
            background=COLORS["panel"],
            fieldbackground=COLORS["panel"],
            foreground=COLORS["fg"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["panel"],
            lightcolor=COLORS["panel"],
            rowheight=31,
            font=(family, 10),
        )
        style.map(
            "Treeview",
            background=[("selected", COLORS["selection"])],
            foreground=[("selected", COLORS["fg"])],
        )
        style.configure(
            "Treeview.Heading",
            background=COLORS["panel_alt"],
            foreground=COLORS["muted"],
            bordercolor=COLORS["border"],
            darkcolor=COLORS["panel_alt"],
            lightcolor=COLORS["panel_alt"],
            relief="flat",
            padding=(9, 8),
            font=(family, 9, "bold"),
        )
        style.map(
            "Treeview.Heading",
            background=[("active", "#24303b")],
            foreground=[("active", COLORS["fg"])],
        )

        # Progressbar
        style.configure(
            "Download.Horizontal.TProgressbar",
            troughcolor=COLORS["field"],
            background=COLORS["accent"],
            bordercolor=COLORS["field"],
            darkcolor=COLORS["accent"],
            lightcolor=COLORS["accent"],
            thickness=9,
        )

        # Scrollbar
        style.configure(
            "TScrollbar",
            background=COLORS["button"],
            troughcolor=COLORS["panel"],
            bordercolor=COLORS["panel"],
            darkcolor=COLORS["button"],
            lightcolor=COLORS["button"],
            arrowcolor=COLORS["muted"],
            relief="flat",
        )
        style.map(
            "TScrollbar",
            background=[("active", COLORS["button_active"]), ("pressed", COLORS["button_pressed"])],
        )

    # -- construction -----------------------------------------------------

    def _label(self, parent, text="", *, bg=None, fg=None, font=None, **kwargs):
        return tk.Label(
            parent,
            text=text,
            bg=bg or COLORS["bg"],
            fg=fg or COLORS["fg"],
            font=font or (self.family, 10),
            **kwargs,
        )

    def _build_ui(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)
        self._build_header()
        self._build_top_card()
        self._build_notebook()
        self._build_footer()

    def _build_header(self):
        header = tk.Frame(self.root, bg=COLORS["bg"])
        header.grid(row=0, column=0, sticky="ew", padx=22, pady=(18, 11))
        header.columnconfigure(2, weight=1)
        accent = tk.Frame(header, bg=COLORS["accent"], width=5)
        accent.grid(row=0, column=0, rowspan=2, sticky="ns", padx=(0, 12))
        self._label(
            header,
            APP_NAME,
            font=(self.family, 22, "bold"),
            anchor="w",
        ).grid(row=0, column=1, sticky="w")
        self._label(
            header,
            "Fast, verified downloads for KDE  ·  HTTP / HTTPS only",
            fg=COLORS["muted"],
            font=(self.family, 10),
            anchor="w",
        ).grid(row=1, column=1, sticky="w", pady=(1, 0))
        badge = tk.Label(
            header,
            text="8 parallel byte ranges  ·  3 jobs at once",
            bg=COLORS["panel"],
            fg=COLORS["accent"],
            font=(self.family, 9, "bold"),
            padx=12,
            pady=6,
            highlightbackground=COLORS["border"],
            highlightthickness=1,
        )
        badge.grid(row=0, column=2, rowspan=2, sticky="e")

    def _build_top_card(self):
        card = tk.Frame(
            self.root,
            bg=COLORS["panel"],
            highlightbackground=COLORS["border"],
            highlightthickness=1,
        )
        card.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 12))
        card.columnconfigure(0, weight=1)
        inner = tk.Frame(card, bg=COLORS["panel"])
        inner.grid(row=0, column=0, sticky="ew", padx=16, pady=14)
        inner.columnconfigure(0, weight=1)

        self.url_entry = ttk.Entry(
            inner, textvariable=self.url_var, style="URL.TEntry"
        )
        self.url_entry.grid(row=0, column=0, sticky="ew", padx=(0, 10), ipady=2)
        self.url_entry.bind("<Return>", lambda event: self.on_download())
        self.paste_btn = ttk.Button(
            inner, text="Paste", style="TButton", command=self.on_paste
        )
        self.paste_btn.grid(row=0, column=1, padx=(0, 7))
        self.browse_btn = ttk.Button(
            inner,
            text="Browse in Firefox",
            style="TButton",
            command=self.on_browse_in_firefox,
        )
        self.browse_btn.grid(row=0, column=2, padx=(0, 7))
        self.find_btn = ttk.Button(
            inner, text="Find Files", style="TButton", command=self.on_find_files
        )
        self.find_btn.grid(row=0, column=3, padx=(0, 7))
        self.download_btn = ttk.Button(
            inner, text="Download", style="Accent.TButton", command=self.on_download
        )
        self.download_btn.grid(row=0, column=4)

        hint = (
            "Tip: In Firefox, right-click a link and choose “Copy Link”, then click Paste here. "
            "“Browse in Firefox” opens the URL in your default browser; “Find Files” scans the page for download links."
        )
        self._label(
            inner,
            hint,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 9),
            anchor="w",
            justify="left",
            wraplength=1100,
        ).grid(row=1, column=0, columnspan=5, sticky="ew", pady=(9, 10))

        dest_row = tk.Frame(inner, bg=COLORS["panel"])
        dest_row.grid(row=2, column=0, columnspan=5, sticky="ew")
        dest_row.columnconfigure(1, weight=1)
        self._label(
            dest_row,
            "SAVE TO",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 8, "bold"),
        ).grid(row=0, column=0, padx=(0, 10), sticky="w")
        self.dest_entry = ttk.Entry(
            dest_row, textvariable=self.dest_var, state="readonly", style="Dest.TEntry"
        )
        self.dest_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.choose_btn = ttk.Button(
            dest_row,
            text="Choose Folder",
            style="TButton",
            command=self.on_choose_folder,
        )
        self.choose_btn.grid(row=0, column=2, padx=(0, 7))
        self.open_dest_btn = ttk.Button(
            dest_row,
            text="Open Folder",
            style="TButton",
            command=self.on_open_dest_folder,
        )
        self.open_dest_btn.grid(row=0, column=3)

    def _build_notebook(self):
        self.notebook = ttk.Notebook(self.root)
        self.notebook.grid(row=2, column=0, sticky="nsew", padx=22, pady=(0, 10))
        self._build_downloads_tab()
        self._build_links_tab()
        self._build_history_tab()

    def _build_downloads_tab(self):
        tab = tk.Frame(self.notebook, bg=COLORS["panel"])
        self.notebook.add(tab, text="  Downloads  ")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        tree_wrap = tk.Frame(tab, bg=COLORS["panel"])
        tree_wrap.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 8))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        columns = ("file", "size", "progress", "speed", "eta", "status")
        self.queue_tree = ttk.Treeview(
            tree_wrap,
            columns=columns,
            show="headings",
            selectmode="browse",
            style="Treeview",
        )
        headings = {
            "file": ("File", 320, "w", True),
            "size": ("Size", 105, "e", False),
            "progress": ("Progress", 95, "e", False),
            "speed": ("Speed", 115, "e", False),
            "eta": ("ETA", 85, "e", False),
            "status": ("Status", 150, "w", False),
        }
        for column, (text, width, anchor, stretch) in headings.items():
            self.queue_tree.heading(
                column,
                text=text,
                anchor="w" if column in ("file", "status") else "e",
            )
            self.queue_tree.column(
                column,
                width=width,
                minwidth=70,
                anchor=anchor,
                stretch=stretch,
            )
        self.queue_tree.grid(row=0, column=0, sticky="nsew")
        queue_scroll = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.queue_tree.yview
        )
        queue_scroll.grid(row=0, column=1, sticky="ns")
        self.queue_tree.configure(yscrollcommand=queue_scroll.set)
        self.queue_tree.tag_configure("completed", foreground=COLORS["success"])
        self.queue_tree.tag_configure("failed", foreground=COLORS["error"])
        self.queue_tree.tag_configure("canceled", foreground=COLORS["muted"])
        self.queue_tree.tag_configure("paused", foreground=COLORS["warning"])
        self.queue_tree.tag_configure("queued", foreground=COLORS["muted"])
        self.queue_tree.tag_configure("active", foreground=COLORS["fg"])
        self.queue_tree.bind("<<TreeviewSelect>>", lambda event: self._update_detail())
        self.queue_tree.bind("<Double-1>", lambda event: self.on_open_folder())

        self.queue_empty_label = tk.Label(
            tree_wrap,
            text="No downloads yet\nPaste a link above, or use Find Files to browse a page.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 11),
            justify="center",
        )
        self.queue_empty_label.place(relx=0.5, rely=0.52, anchor="center")
        self.queue_empty_label.lift()

        detail_frame = tk.Frame(tab, bg=COLORS["panel"])
        detail_frame.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 9))
        detail_frame.columnconfigure(0, weight=1)
        self.detail_label = tk.Label(
            detail_frame,
            textvariable=self.detail_var,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            anchor="w",
            justify="left",
            font=(self.family, 10),
        )
        self.detail_label.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.detail_bar = ttk.Progressbar(
            detail_frame,
            mode="determinate",
            maximum=100.0,
            value=0.0,
            style="Download.Horizontal.TProgressbar",
        )
        self.detail_bar.grid(row=1, column=0, sticky="ew")
        detail_frame.bind(
            "<Configure>",
            lambda event: self.detail_label.configure(wraplength=max(300, event.width - 8)),
        )

        controls = tk.Frame(tab, bg=COLORS["panel"])
        controls.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 12))
        controls.columnconfigure(4, weight=1)
        self.pause_btn = ttk.Button(
            controls, text="Pause", style="TButton", command=self.on_pause_resume
        )
        self.pause_btn.grid(row=0, column=0, padx=(0, 7))
        self.cancel_btn = ttk.Button(
            controls, text="Cancel", style="TButton", command=self.on_cancel
        )
        self.cancel_btn.grid(row=0, column=1, padx=(0, 7))
        self.retry_btn = ttk.Button(
            controls, text="Retry", style="TButton", command=self.on_retry
        )
        self.retry_btn.grid(row=0, column=2, padx=(0, 7))
        self.open_btn = ttk.Button(
            controls, text="Open Folder", style="TButton", command=self.on_open_folder
        )
        self.open_btn.grid(row=0, column=3)
        self.clear_finished_btn = ttk.Button(
            controls,
            text="Clear Finished",
            style="TButton",
            command=self.on_clear_finished,
        )
        self.clear_finished_btn.grid(row=0, column=5, sticky="e")

    def _build_links_tab(self):
        tab = tk.Frame(self.notebook, bg=COLORS["panel"])
        self.notebook.add(tab, text="  Find Files  ")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        search_row = tk.Frame(tab, bg=COLORS["panel"])
        search_row.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 8))
        search_row.columnconfigure(1, weight=1)
        self._label(
            search_row,
            "SEARCH LINKS",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 8, "bold"),
        ).grid(row=0, column=0, padx=(0, 10), sticky="w")
        self.search_entry = ttk.Entry(
            search_row, textvariable=self.search_var, style="Search.TEntry"
        )
        self.search_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10))
        self.search_entry.bind("<KeyRelease>", lambda event: self._populate_links())
        self.link_hint = self._label(
            search_row,
            "Copy a link in Firefox: right-click → Copy Link, then Paste above.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 9),
        )
        self.link_hint.grid(row=0, column=2, sticky="e")

        tree_wrap = tk.Frame(tab, bg=COLORS["panel"])
        tree_wrap.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)
        columns = ("url", "filename", "host")
        self.link_tree = ttk.Treeview(
            tree_wrap,
            columns=columns,
            show="headings",
            selectmode="extended",
            style="Treeview",
        )
        self.link_tree.heading("url", text="Resolved Link", anchor="w")
        self.link_tree.heading("filename", text="Suggested File", anchor="w")
        self.link_tree.heading("host", text="Host", anchor="w")
        self.link_tree.column("url", width=640, minwidth=240, anchor="w", stretch=True)
        self.link_tree.column("filename", width=220, minwidth=120, anchor="w", stretch=False)
        self.link_tree.column("host", width=170, minwidth=100, anchor="w", stretch=False)
        self.link_tree.grid(row=0, column=0, sticky="nsew")
        links_scroll = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.link_tree.yview
        )
        links_scroll.grid(row=0, column=1, sticky="ns")
        self.link_tree.configure(yscrollcommand=links_scroll.set)
        self.link_tree.bind("<<TreeviewSelect>>", lambda event: self._update_link_detail())
        self.link_tree.bind("<Double-1>", lambda event: self.on_download_selected())

        self.links_empty_label = tk.Label(
            tree_wrap,
            text="Scan a page to list its links\nEnter a page URL above and click Find Files.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 11),
            justify="center",
        )
        self.links_empty_label.place(relx=0.5, rely=0.52, anchor="center")
        self.links_empty_label.lift()

        self.link_detail_label = tk.Label(
            tab,
            textvariable=self.link_detail_var,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            justify="left",
            font=(self.family, 9),
        )
        self.link_detail_label.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 8))
        tab.bind(
            "<Configure>",
            lambda event: self.link_detail_label.configure(
                wraplength=max(300, event.width - 32)
            ),
        )

        bottom = tk.Frame(tab, bg=COLORS["panel"])
        bottom.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 12))
        bottom.columnconfigure(0, weight=1)
        self.find_summary_label = tk.Label(
            bottom,
            textvariable=self.find_summary_var,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            font=(self.family, 9),
        )
        self.find_summary_label.grid(row=0, column=0, sticky="w")
        self.download_all_btn = ttk.Button(
            bottom,
            text="Download All",
            style="TButton",
            command=self.on_download_all,
        )
        self.download_all_btn.grid(row=0, column=1, padx=(8, 7))
        self.download_selected_btn = ttk.Button(
            bottom,
            text="Download Selected",
            style="Accent.TButton",
            command=self.on_download_selected,
        )
        self.download_selected_btn.grid(row=0, column=2)
        self._update_link_detail()

    def _build_history_tab(self):
        tab = tk.Frame(self.notebook, bg=COLORS["panel"])
        self.notebook.add(tab, text="  History  ")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        tree_wrap = tk.Frame(tab, bg=COLORS["panel"])
        tree_wrap.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 8))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)
        columns = ("when", "file", "size", "url")
        self.history_tree = ttk.Treeview(
            tree_wrap,
            columns=columns,
            show="headings",
            selectmode="browse",
            style="Treeview",
        )
        self.history_tree.heading("when", text="Completed", anchor="w")
        self.history_tree.heading("file", text="File", anchor="w")
        self.history_tree.heading("size", text="Size", anchor="e")
        self.history_tree.heading("url", text="Source URL", anchor="w")
        self.history_tree.column("when", width=145, minwidth=120, anchor="w", stretch=False)
        self.history_tree.column("file", width=240, minwidth=140, anchor="w", stretch=False)
        self.history_tree.column("size", width=100, minwidth=80, anchor="e", stretch=False)
        self.history_tree.column("url", width=560, minwidth=200, anchor="w", stretch=True)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        history_scroll = ttk.Scrollbar(
            tree_wrap, orient="vertical", command=self.history_tree.yview
        )
        history_scroll.grid(row=0, column=1, sticky="ns")
        self.history_tree.configure(yscrollcommand=history_scroll.set)
        self.history_tree.bind("<<TreeviewSelect>>", lambda event: self._update_history_detail())
        self.history_tree.bind("<Double-1>", lambda event: self.on_history_open_folder())

        self.history_empty_label = tk.Label(
            tree_wrap,
            text="No completed downloads yet\nFinished downloads are remembered here.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=(self.family, 11),
            justify="center",
        )
        self.history_empty_label.place(relx=0.5, rely=0.52, anchor="center")
        self.history_empty_label.lift()

        self.history_detail_label = tk.Label(
            tab,
            textvariable=self.history_detail_var,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            justify="left",
            font=(self.family, 9),
        )
        self.history_detail_label.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        tab.bind(
            "<Configure>",
            lambda event: self.history_detail_label.configure(
                wraplength=max(300, event.width - 32)
            ),
        )

        controls = tk.Frame(tab, bg=COLORS["panel"])
        controls.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 12))
        controls.columnconfigure(2, weight=1)
        self.history_open_btn = ttk.Button(
            controls,
            text="Open Folder",
            style="TButton",
            command=self.on_history_open_folder,
        )
        self.history_open_btn.grid(row=0, column=0, padx=(0, 7))
        self.history_again_btn = ttk.Button(
            controls,
            text="Download Again",
            style="TButton",
            command=self.on_history_download_again,
        )
        self.history_again_btn.grid(row=0, column=1)
        self.history_clear_btn = ttk.Button(
            controls,
            text="Clear History",
            style="TButton",
            command=self.on_clear_history,
        )
        self.history_clear_btn.grid(row=0, column=3, sticky="e")

    def _build_footer(self):
        footer = tk.Frame(self.root, bg=COLORS["bg"])
        footer.grid(row=3, column=0, sticky="ew", padx=22, pady=(0, 14))
        footer.columnconfigure(0, weight=1)
        self.status_label = tk.Label(
            footer,
            textvariable=self.status_var,
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            anchor="w",
            font=(self.family, 9),
        )
        self.status_label.grid(row=0, column=0, sticky="ew")
        self.summary_label = tk.Label(
            footer,
            textvariable=self.queue_summary_var,
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            anchor="e",
            font=(self.family, 9),
        )
        self.summary_label.grid(row=0, column=1, sticky="e", padx=(14, 0))

    # -- messaging --------------------------------------------------------

    def _set_status(self, message, color=None):
        self.status_var.set(message)
        try:
            self.status_label.configure(fg=color or COLORS["muted"])
        except tk.TclError:
            pass

    def _enqueue_ui(self, item):
        self._ui_queue.put(item)

    # -- events and periodic refresh --------------------------------------

    def _poll_events(self):
        try:
            self._drain_manager_events()
            self._drain_ui_queue()
            self._refresh_queue()
            self._refresh_history()
            self.root.after(120, self._poll_events)
        except tk.TclError:
            pass

    def _drain_manager_events(self):
        while True:
            try:
                event = self.manager.events.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind == "completed":
                _, _job_id, filename, folder = event
                self._set_status(f"Completed: {filename} — saved to {folder}", COLORS["success"])
            elif kind == "failed":
                _, _job_id, filename, error = event
                self._set_status(f"Failed: {filename} — {error}", COLORS["error"])
            elif kind == "canceled":
                _, _job_id, filename = event
                self._set_status(f"Canceled: {filename}", COLORS["muted"])

    def _drain_ui_queue(self):
        while True:
            try:
                item = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == "links_ok":
                _, seq, links, final_url, truncated, elapsed = item
                if seq != self._fetch_seq:
                    continue
                self._set_links(links, final_url, truncated, elapsed)
            elif kind == "links_err":
                _, seq, message = item
                if seq != self._fetch_seq:
                    continue
                self.find_btn.configure(state="normal")
                self.find_summary_var.set(f"Could not scan the page: {message}")
                self.links_empty_label.configure(text="No links loaded\nCheck the URL and try Find Files again.")
                self.links_empty_label.place(relx=0.5, rely=0.52, anchor="center")
                self.links_empty_label.lift()
                self._set_status(f"Find Files failed: {message}", COLORS["error"])
            elif kind == "status":
                _, text, color = item
                self._set_status(text, COLORS.get(color, COLORS["muted"]))

    # -- queue refresh ----------------------------------------------------

    def _refresh_queue(self):
        jobs = self.manager.list_jobs()
        current_ids = set()
        selected = self.queue_tree.selection()
        selected_id = selected[0] if selected else None
        active = queued = paused_count = done = 0

        for job in jobs:
            snap = job.snapshot()
            job_id = snap["id"]
            current_ids.add(job_id)
            state = snap["state"]
            if state == "queued":
                queued += 1
            elif state in ("probing", "downloading", "finalizing"):
                if snap["paused"]:
                    paused_count += 1
                else:
                    active += 1
            elif state in TERMINAL_STATES:
                done += 1
            if snap["paused"] and state == "queued":
                paused_count += 1

            total = snap["total"]
            downloaded = snap["downloaded"]
            if state == "completed":
                size_text = human_size(total)
                progress_text = "100%"
            else:
                size_text = human_size(total) if total > 0 else "—"
                progress_text = f"{int(snap['progress'] * 100)}%" if total > 0 else "—"
            speed_text = human_speed(snap["speed"]) if snap["speed"] > 0 else "—"
            eta_text = format_eta(snap["eta"]) if snap["eta"] is not None else "—"
            status_text = snap["status"]
            values = (snap["filename"], size_text, progress_text, speed_text, eta_text, status_text)

            if snap["paused"]:
                tag = "paused"
            elif state == "failed":
                tag = "failed"
            elif state == "canceled":
                tag = "canceled"
            elif state == "completed":
                tag = "completed"
            elif state == "queued":
                tag = "queued"
            else:
                tag = "active"

            if job_id in self._queue_rows:
                self.queue_tree.item(job_id, values=values, tags=(tag,))
            else:
                self.queue_tree.insert("", "end", iid=job_id, values=values, tags=(tag,))
                self._queue_rows.add(job_id)

        # Drop rows that were cleared from the manager.
        stale = self._queue_rows - current_ids
        for job_id in stale:
            try:
                self.queue_tree.delete(job_id)
            except tk.TclError:
                pass
            self._queue_rows.discard(job_id)

        if jobs:
            self.queue_empty_label.place_forget()
        else:
            self.queue_empty_label.place(relx=0.5, rely=0.52, anchor="center")
            self.queue_empty_label.lift()

        # Select a freshly queued row if requested; otherwise keep the
        # user's current selection when the row still exists.
        if self._pending_select_id and self._pending_select_id in self._queue_rows:
            iid = self._pending_select_id
            self._pending_select_id = None
            self.queue_tree.selection_set(iid)
            try:
                self.queue_tree.see(iid)
            except tk.TclError:
                pass
        elif selected_id and selected_id in self._queue_rows:
            if tuple(self.queue_tree.selection()) != (selected_id,):
                self.queue_tree.selection_set(selected_id)

        parts = [f"{active} active"]
        if paused_count:
            parts.append(f"{paused_count} paused")
        if queued:
            parts.append(f"{queued} queued")
        parts.append(f"{done} finished")
        parts.append(f"max {MAX_CONCURRENT_JOBS} parallel jobs")
        self.queue_summary_var.set("  ·  ".join(parts))
        self.clear_finished_btn.configure(state="normal" if done else "disabled")
        self._update_detail(jobs=jobs)

    def _selected_job(self):
        selected = self.queue_tree.selection()
        if not selected:
            return None
        return self.manager.get_job(selected[0])

    def _update_detail(self, jobs=None):
        job = self._selected_job()
        if job is None:
            # No selection: summarise the queue, or show a friendly placeholder.
            jobs = jobs if jobs is not None else self.manager.list_jobs()
            if not jobs:
                self.detail_var.set("No downloads yet — paste a link above or use Find Files to get started.")
                self.detail_bar["value"] = 0.0
            elif len(jobs) == 1:
                snap = jobs[0].snapshot()
                self.detail_var.set(
                    f"{snap['filename']}  ·  {snap['status']}  ·  select the row for controls."
                )
                self.detail_bar["value"] = snap["progress"] * 100.0
            else:
                self.detail_var.set(f"{len(jobs)} downloads in the queue. Select a row to view details and controls.")
                self.detail_bar["value"] = 0.0
            self.pause_btn.configure(text="Pause", state="disabled")
            self.cancel_btn.configure(state="disabled")
            self.retry_btn.configure(state="disabled")
            self.open_btn.configure(state="disabled")
            return

        snap = job.snapshot()
        state = snap["state"]
        stopped = snap["paused"] or snap["canceling"]
        self.pause_btn.configure(
            text="Resume" if snap["paused"] else "Pause",
            state=("normal" if not snap["terminal"] and not snap["canceling"] else "disabled"),
        )
        self.cancel_btn.configure(
            state=("normal" if not snap["terminal"] and not snap["canceling"] else "disabled")
        )
        self.retry_btn.configure(
            state=("normal" if state in ("failed", "canceled") else "disabled")
        )
        self.open_btn.configure(
            state=("normal" if (snap["final_path"] or os.path.isdir(snap["dest_dir"])) else "disabled")
        )

        pieces = [snap["filename"] or "Download"]
        total = snap["total"]
        downloaded = snap["downloaded"]
        if state == "completed":
            pieces.append(human_size(snap["size"]))
            if snap["final_path"]:
                pieces.append(f"Saved to {snap['final_path']}")
        elif state == "queued":
            pieces.append("Waiting for a download slot")
            if snap["paused"]:
                pieces.append("Paused")
        elif state == "probing":
            pieces.append("Inspecting server, size and range support…")
        elif state == "finalizing":
            pieces.append("Verifying length and saving atomically…")
        elif state == "failed":
            if total > 0:
                pieces.append(f"{human_size(downloaded)} of {human_size(total)}")
            pieces.append(f"Failed: {snap['error'] or 'Unknown error'}")
        elif state == "canceled":
            pieces.append("Canceled — partial data removed")
        else:
            if total > 0:
                pct = int(max(0.0, min(1.0, downloaded / total)) * 100)
                pieces.append(f"{human_size(downloaded)} of {human_size(total)} ({pct}%)")
            elif downloaded > 0:
                pieces.append(human_size(downloaded))
            if snap["paused"]:
                pieces.append("Paused")
            elif snap["canceling"]:
                pieces.append("Canceling…")
            else:
                if snap["speed"] > 0:
                    pieces.append(human_speed(snap["speed"]))
                if snap["eta"] is not None:
                    pieces.append(f"ETA {format_eta(snap['eta'])}")
        if state not in ("completed", "failed") and snap["used_ranges"]:
            pieces.append("8-range mode")
        self.detail_var.set("  ·  ".join(pieces))
        self.detail_bar["value"] = snap["progress"] * 100.0

    # -- actions: URL, paste, browser, folder ------------------------------

    def _current_url(self):
        raw = self.url_var.get().strip()
        if not raw:
            self._set_status("Enter a URL first.", COLORS["warning"])
            self.url_entry.focus_set()
            return None
        try:
            return normalize_user_url(raw)
        except DownloadError as exc:
            self._set_status(str(exc), COLORS["error"])
            self.url_entry.focus_set()
            return None

    def on_paste(self):
        try:
            clip = self.root.clipboard_get()
        except tk.TclError:
            self._set_status("Clipboard is empty or unavailable.", COLORS["warning"])
            return
        text = extract_url_from_text(str(clip).strip())
        if not text:
            self._set_status("Clipboard is empty.", COLORS["warning"])
            return
        self.url_var.set(text)
        self.url_entry.icursor("end")
        self._set_status("Pasted from clipboard. Click Download, Find Files, or Browse in Firefox.", COLORS["muted"])

    def on_browse_in_firefox(self):
        raw = self.url_var.get().strip()
        if not raw:
            self._set_status("Enter a URL to browse first.", COLORS["warning"])
            self.url_entry.focus_set()
            return
        try:
            url = normalize_user_url(raw)
        except DownloadError as exc:
            self._set_status(str(exc), COLORS["error"])
            self.url_entry.focus_set()
            return

        def worker():
            try:
                opened = open_in_default_browser(url)
                self._enqueue_ui(("status", f"Opened in the default browser: {opened}", "muted"))
            except Exception as exc:
                self._enqueue_ui(("status", f"Could not open the browser: {describe_exception(exc)}", "error"))

        self._set_status("Opening in the default browser…", COLORS["muted"])
        threading.Thread(target=worker, daemon=True, name="rapidfetch-browser").start()

    def on_choose_folder(self):
        current = self.dest_var.get() or self._initial_destination()
        initial = current if os.path.isdir(current) else os.path.expanduser("~")
        try:
            chosen = filedialog.askdirectory(
                parent=self.root,
                initialdir=initial,
                title="Choose download folder",
                mustexist=False,
            )
        except tk.TclError as exc:
            self._set_status(f"Could not open the folder chooser: {exc}", COLORS["error"])
            return
        if chosen:
            chosen = os.path.abspath(os.path.expanduser(chosen))
            self.dest_var.set(chosen)
            self._set_status(f"Downloads will be saved to {chosen}", COLORS["muted"])

    def _launch_open_folder(self, folder):
        def worker():
            try:
                opened = open_folder_in_file_manager(folder)
                self._enqueue_ui(("status", f"Opened folder: {opened}", "muted"))
            except Exception as exc:
                self._enqueue_ui(("status", f"Could not open folder: {describe_exception(exc)}", "error"))

        threading.Thread(target=worker, daemon=True, name="rapidfetch-open-folder").start()

    def on_open_dest_folder(self):
        folder = self.dest_var.get().strip()
        if not folder or not os.path.isdir(folder):
            self._set_status(f"Destination folder does not exist: {folder or '(none)'}", COLORS["error"])
            return
        self._launch_open_folder(folder)

    # -- actions: downloads ------------------------------------------------

    def _queue_download(self, url, dest=None, select=True):
        destination = dest or self.dest_var.get().strip()
        if not destination:
            self._set_status("Choose a destination folder first.", COLORS["warning"])
            return None
        try:
            job = self.manager.add_job(url, destination)
        except DownloadError as exc:
            self._set_status(str(exc), COLORS["error"])
            return None
        if select:
            self._pending_select_id = job.id
        return job

    def on_download(self):
        url = self._current_url()
        if url is None:
            return
        job = self._queue_download(url)
        if job is None:
            return
        self.notebook.select(0)
        self._set_status(f"Queued: {job.filename} — saving to {job.dest_dir}", COLORS["muted"])
        self.url_var.set("")
        self.url_entry.focus_set()
        self._refresh_queue()

    def _selected_snapshot(self):
        job = self._selected_job()
        return (job, job.snapshot()) if job is not None else (None, None)

    def on_pause_resume(self):
        job, snap = self._selected_snapshot()
        if job is None:
            self._set_status("Select a download first.", COLORS["warning"])
            return
        if snap["terminal"]:
            return
        if snap["paused"]:
            job.request_resume()
            self._set_status(f"Resumed: {snap['filename']}", COLORS["muted"])
        else:
            job.request_pause()
            self._set_status(f"Paused: {snap['filename']}", COLORS["warning"])
        self._refresh_queue()

    def on_cancel(self):
        job, snap = self._selected_snapshot()
        if job is None:
            self._set_status("Select a download first.", COLORS["warning"])
            return
        if snap["terminal"]:
            return
        was_queued = snap["state"] == "queued"
        self.manager.cancel_job(job.id)
        if was_queued:
            self._set_status(f"Canceled: {snap['filename']}", COLORS["muted"])
        else:
            self._set_status(f"Canceling and removing partial data for: {snap['filename']}", COLORS["warning"])
        self._refresh_queue()

    def on_retry(self):
        job, snap = self._selected_snapshot()
        if job is None:
            self._set_status("Select a download first.", COLORS["warning"])
            return
        if snap["state"] not in ("failed", "canceled"):
            return
        new_job = self._queue_download(snap["url"], dest=snap["dest_dir"])
        if new_job is not None:
            self.notebook.select(0)
            self._set_status(f"Retrying: {new_job.filename}", COLORS["muted"])
            self._refresh_queue()

    def on_open_folder(self):
        job, snap = self._selected_snapshot()
        if job is None:
            self.on_open_dest_folder()
            return
        if snap["final_path"] and os.path.exists(snap["final_path"]):
            folder = os.path.dirname(snap["final_path"])
        else:
            folder = snap["dest_dir"]
        if not os.path.isdir(folder):
            self._set_status(f"Folder does not exist yet: {folder}", COLORS["error"])
            return
        self._launch_open_folder(folder)

    def on_clear_finished(self):
        removed = self.manager.remove_finished()
        if removed:
            self._set_status(f"Cleared {len(removed)} finished download(s) from the queue.", COLORS["muted"])
        else:
            self._set_status("No finished downloads to clear.", COLORS["muted"])
        self._refresh_queue()

    # -- actions: Find Files ----------------------------------------------

    def on_find_files(self):
        url = self._current_url()
        if url is None:
            return
        self._fetch_seq += 1
        seq = self._fetch_seq
        self.notebook.select(1)
        self.find_btn.configure(state="disabled")
        self.find_summary_var.set("Scanning page for links…")
        self.links_empty_label.configure(text="Scanning page…\nFetching HTML and resolving HTTP(S) links.")
        self.links_empty_label.place(relx=0.5, rely=0.52, anchor="center")
        self.links_empty_label.lift()
        self._set_status(f"Scanning page: {url}", COLORS["muted"])

        def worker():
            started = time.monotonic()
            try:
                links, final_url, truncated = fetch_page_links(url)
                elapsed = time.monotonic() - started
                self._enqueue_ui(("links_ok", seq, links, final_url, truncated, elapsed))
            except Exception as exc:
                message = str(exc).strip() if isinstance(exc, RapidFetchError) else describe_exception(exc)
                self._enqueue_ui(("links_err", seq, message or "Unknown error"))

        threading.Thread(target=worker, daemon=True, name="rapidfetch-links").start()

    def _set_links(self, links, final_url, truncated, elapsed):
        self.find_btn.configure(state="normal")
        self._links = list(links)
        self._link_iids = {}
        self.search_var.set("")
        self._populate_links()
        scanned_host = urlsplit(final_url).netloc
        if links:
            suffix = " · page truncated at 2 MiB" if truncated else ""
            self.find_summary_var.set(
                f"{len(links)} resolved HTTP(S) link(s) on {scanned_host} · {elapsed:.1f}s{suffix}"
            )
            self._set_status(
                f"Found {len(links)} link(s). Select one or more and click Download Selected.",
                COLORS["success"],
            )
        else:
            self.find_summary_var.set(f"No HTTP(S) links found on {scanned_host} · {elapsed:.1f}s")
            self._set_status("No HTTP(S) links were found on that page.", COLORS["warning"])

    def _populate_links(self):
        query = self.search_var.get().strip().lower()
        selected = set(self.link_tree.selection())
        for iid in self.link_tree.get_children():
            self.link_tree.delete(iid)
        self._link_iids = {}
        shown = 0
        for index, url in enumerate(self._links):
            filename = filename_from_url(url)
            host = urlsplit(url).netloc
            haystack = f"{url}\n{filename}\n{host}".lower()
            if query and query not in haystack:
                continue
            iid = f"link-{index}"
            self.link_tree.insert("", "end", iid=iid, values=(url, filename, host))
            self._link_iids[iid] = url
            shown += 1
        # Restore selection where possible.
        keep = [iid for iid in selected if iid in self._link_iids]
        if keep:
            self.link_tree.selection_set(keep)

        if not self._links:
            self.links_empty_label.configure(
                text="No HTTP(S) links found\nTry another page URL above."
            )
            self.links_empty_label.place(relx=0.5, rely=0.52, anchor="center")
            self.links_empty_label.lift()
            self.find_summary_var.set("No HTTP(S) links found on that page.")
        elif shown == 0:
            self.links_empty_label.configure(
                text="No links match your search\nClear or change the search text."
            )
            self.links_empty_label.place(relx=0.5, rely=0.52, anchor="center")
            self.links_empty_label.lift()
            self.find_summary_var.set(
                f"{len(self._links)} link(s) found · 0 shown"
            )
        else:
            self.links_empty_label.place_forget()
            if query:
                self.find_summary_var.set(
                    f"{len(self._links)} link(s) found · {shown} shown"
                )
        self._update_link_detail()

    def _selected_link_urls(self):
        selection = self.link_tree.selection()
        chosen = set(selection)
        # Preserve the page order regardless of selection order.
        return [url for iid, url in self._link_iids.items() if iid in chosen]

    def _update_link_detail(self):
        urls = self._selected_link_urls()
        if not urls:
            self.link_detail_var.set("Select one or more links to download. Double-click downloads a single link.")
        elif len(urls) == 1:
            self.link_detail_var.set(f"Selected: {urls[0]}")
        else:
            self.link_detail_var.set(f"Selected {len(urls)} links. Click Download Selected to queue them.")
        state = "normal" if urls else "disabled"
        try:
            self.download_selected_btn.configure(state=state)
        except tk.TclError:
            pass
        try:
            self.download_all_btn.configure(state="normal" if self._links else "disabled")
        except tk.TclError:
            pass

    def _queue_link_urls(self, urls):
        if not urls:
            self._set_status("Select one or more links first.", COLORS["warning"])
            return
        destination = self.dest_var.get().strip()
        if not destination:
            self._set_status("Choose a destination folder first.", COLORS["warning"])
            return
        queued = 0
        last_job = None
        errors = []
        for url in urls:
            try:
                job = self.manager.add_job(url, destination)
                queued += 1
                last_job = job
            except DownloadError as exc:
                errors.append(f"{url}: {exc}")
        if last_job is not None:
            self._pending_select_id = last_job.id
        if queued:
            self.notebook.select(0)
            self._refresh_queue()
            if errors:
                self._set_status(
                    f"Queued {queued} download(s); {len(errors)} failed: {errors[0]}",
                    COLORS["warning"],
                )
            else:
                label = "download" if queued == 1 else "downloads"
                self._set_status(
                    f"Queued {queued} {label} from the page into {destination}.", COLORS["muted"]
                )
        else:
            self._set_status(
                f"Could not queue links: {errors[0] if errors else 'unknown error'}",
                COLORS["error"],
            )

    def on_download_selected(self):
        self._queue_link_urls(self._selected_link_urls())

    def on_download_all(self):
        self._queue_link_urls(list(self._links))

    # -- actions: history --------------------------------------------------

    def _refresh_history(self, force=False):
        version = self.manager.history_version()
        if not force and version == self._last_history_version:
            return
        self._last_history_version = version
        entries = self.manager.get_history()
        self._history_entries = entries
        selected = self.history_tree.selection()
        for iid in self.history_tree.get_children():
            self.history_tree.delete(iid)
        self._history_by_iid = {}
        for index, entry in enumerate(entries):
            iid = f"hist-{index}"
            values = (
                format_history_time(entry.get("completed_at", "")),
                entry.get("filename") or os.path.basename(entry.get("path", "")) or "download",
                human_size(entry.get("size", 0)),
                entry.get("url", ""),
            )
            self.history_tree.insert("", "end", iid=iid, values=values)
            self._history_by_iid[iid] = entry
        if entries:
            self.history_empty_label.place_forget()
        else:
            self.history_empty_label.configure(
                text="No completed downloads yet\nFinished downloads are remembered here."
            )
            self.history_empty_label.place(relx=0.5, rely=0.52, anchor="center")
            self.history_empty_label.lift()
        # Entries shift when a new download completes, so do not restore an
        # old row index; ask the user to select again.
        self._update_history_detail()

    def _selected_history_entry(self):
        selected = self.history_tree.selection()
        if not selected:
            return None
        return self._history_by_iid.get(selected[0])

    def _update_history_detail(self):
        entry = self._selected_history_entry()
        if entry is None:
            self.history_detail_var.set(
                "Select a history entry. Double-click or use Open Folder to reveal the saved file."
            )
            self.history_open_btn.configure(state="disabled")
            self.history_again_btn.configure(state="disabled")
            return
        self.history_detail_var.set(
            f"{entry.get('filename', 'download')}  ·  {human_size(entry.get('size', 0))}  ·  {entry.get('path', '')}"
        )
        self.history_open_btn.configure(state="normal")
        self.history_again_btn.configure(state="normal")

    def on_history_open_folder(self):
        entry = self._selected_history_entry()
        if entry is None:
            self._set_status("Select a history entry first.", COLORS["warning"])
            return
        path = entry.get("path", "")
        folder = os.path.dirname(path) if path else ""
        if not folder or not os.path.isdir(folder):
            self._set_status(f"Folder no longer exists: {folder or '(unknown)'}", COLORS["error"])
            return
        self._launch_open_folder(folder)

    def on_history_download_again(self):
        entry = self._selected_history_entry()
        if entry is None:
            self._set_status("Select a history entry first.", COLORS["warning"])
            return
        destination = self.dest_var.get().strip() or self._initial_destination()
        try:
            job = self.manager.add_job(entry.get("url", ""), destination)
        except DownloadError as exc:
            self._set_status(str(exc), COLORS["error"])
            return
        self._pending_select_id = job.id
        self.notebook.select(0)
        self._refresh_queue()
        self._set_status(f"Queued again: {job.filename}", COLORS["muted"])

    def on_clear_history(self):
        self.manager.clear_history()
        self._refresh_history(force=True)
        self._set_status("History cleared.", COLORS["muted"])

    # -- shutdown ----------------------------------------------------------

    def _on_close(self):
        try:
            self.manager.shutdown(cancel=True, wait=False)
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main():
    root = tk.Tk(className="RapidFetch")
    RapidFetchApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
