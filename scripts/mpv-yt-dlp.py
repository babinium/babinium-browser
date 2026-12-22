#!/usr/bin/env python3
"""Keep only one YouTube subtitle track in mpv's yt-dlp JSON response."""
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html import unescape
import secrets
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


MAX_SUBTITLE_BYTES = 4 * 1024 * 1024
TIMING = re.compile(
    r"^(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
    r"(\d+):(\d{2}):(\d{2})[,.](\d{3})(?:\s+.*)?$"
)
TAGS = re.compile(r"<[^>]*>")


def milliseconds(parts):
    hours, minutes, seconds, millis = map(int, parts)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def timestamp(value):
    seconds, millis = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


def normalized_line(line):
    return " ".join(unescape(TAGS.sub("", line)).split())


def clean_automatic_srt(text):
    """Remove rolling repeats and end older cues when a new cue starts."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    previous_lines = []
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        lines = block.split("\n")
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        timing = TIMING.fullmatch(lines[0].strip()) if lines else None
        if not timing:
            return None
        start = milliseconds(timing.groups()[:4])
        end = milliseconds(timing.groups()[4:])
        content = [line for line in lines[1:] if line.strip()]
        if end <= start or not content or (cues and start < cues[-1][0]):
            return None
        plain = [normalized_line(line) for line in content]
        if len(content) > 1 and previous_lines:
            # YouTube's rolling captions repeat an old line next to the new one.
            # Preserve a fully repeated cue and only remove a repeated edge if
            # at least one new line remains.
            while len(content) > 1 and plain[0] and plain[0] in previous_lines:
                content.pop(0); plain.pop(0)
            while len(content) > 1 and plain[-1] and plain[-1] in previous_lines:
                content.pop(); plain.pop()
        previous_lines = [normalized_line(line) for line in lines[1:] if line.strip()]
        if cues and cues[-1][0] < start < cues[-1][1]:
            cues[-1][1] = start
        cues.append([start, end, content])
    if not cues:
        return None
    return "WEBVTT\n\n" + "\n\n".join(
        f"{timestamp(start)} --> {timestamp(end)}\n" + "\n".join(content)
        for start, end, content in cues
    ) + "\n"


def clean_automatic_track(track, headers):
    """Fetch only the selected SRT; fall back to the original on any error."""
    if track.get("ext") != "srt":
        return track
    try:
        data = track.get("data")
        if not isinstance(data, str):
            url = track.get("url", "")
            if not isinstance(url, str) or not url.startswith("https://"):
                return track
            allowed = ("User-Agent", "Accept", "Accept-Language", "Referer")
            safe_headers = {key: headers[key] for key in allowed
                            if isinstance(headers.get(key), str)}
            with urlopen(Request(url, headers=safe_headers), timeout=3) as response:
                raw = response.read(MAX_SUBTITLE_BYTES + 1)
            if len(raw) > MAX_SUBTITLE_BYTES:
                return track
            data = raw.decode("utf-8-sig")
        cleaned = clean_automatic_srt(data)
        if not cleaned:
            return track
        result = dict(track)
        result.pop("url", None)
        result["ext"] = "vtt"
        result["data"] = cleaned
        return result
    except (OSError, HTTPException, UnicodeError, ValueError, TypeError):
        return track


def usable_track(formats):
    if not isinstance(formats, list):
        return None
    choices = [item for item in formats if isinstance(item, dict)
               and (item.get("url") or item.get("data"))]
    for extension in ("ass", "srt"):
        for item in reversed(choices):
            if item.get("ext") == extension:
                return item
    return choices[-1] if choices else None


def select_subtitle(info):
    manual = info.get("subtitles") or {}
    automatic = info.get("automatic_captions") or {}
    candidates = []
    for is_automatic, tracks in ((False, manual), (True, automatic)):
        if not isinstance(tracks, dict):
            continue
        for language, formats in tracks.items():
            if not isinstance(language, str) or language.lower() == "live_chat":
                continue
            track = usable_track(formats)
            if track:
                name = language.lower().replace("_", "-")
                spanish = name == "es" or name == "spa" or name.startswith("es-")
                # Spanish always wins, including automatic over non-Spanish manual.
                # Within the same priority, prefer manually authored captions.
                score = (not spanish, is_automatic, name != "es",
                         not name.endswith("-orig"), name != "en", name)
                candidates.append((score, language, track, is_automatic))
    if not candidates:
        return None
    _, language, track, is_automatic = min(candidates, key=lambda candidate: candidate[0])
    if is_automatic and not info.get("is_live") and info.get("live_status") != "is_live":
        headers = info.get("http_headers")
        track = clean_automatic_track(track, headers if isinstance(headers, dict) else {})
    return {language: track}


def is_spanish(language):
    if not isinstance(language, str):
        return False
    name = language.lower().replace("_", "-")
    return name == "es" or name == "spa" or name.startswith("es-")


def original_language(info, formats):
    """YouTube tags the real original track in format_note; the root
    "language" reflects the selected audio and may be a dub."""
    for item in formats:
        if not isinstance(item, dict):
            continue
        note = str(item.get("format_note") or "").lower()
        lang = item.get("language")
        if isinstance(lang, str) and lang and "original" in note:
            return lang
    lang = info.get("language")
    return lang if isinstance(lang, str) else None


def fix_original_spanish_combined_formats(info, prefer_combined_360=False):
    """Fix YouTube's mislabeled combined progressive format on multi-audio Spanish videos."""
    formats = info.get("formats")
    if not isinstance(formats, list):
        return False
    orig_lang = original_language(info, formats)
    if not is_spanish(orig_lang):
        return False
    changed = False
    best_360 = None
    for item in formats:
        if not isinstance(item, dict):
            continue
        vcodec = item.get("vcodec")
        acodec = item.get("acodec")
        if not vcodec or vcodec == "none" or not acodec or acodec == "none":
            continue
        url = str(item.get("url") or "")
        if "acont%3ddubbed" in url.lower() or "acont=dubbed" in url.lower():
            continue
        if not is_spanish(item.get("language")):
            item["language"] = orig_lang
            changed = True
        if prefer_combined_360 and item.get("height") == 360 and item.get("url"):
            best_360 = item
    if prefer_combined_360 and best_360 and info.get("format_id") != best_360.get("format_id"):
        info.pop("requested_formats", None)
        info.pop("requested_downloads", None)
        for key in ("url", "format_id", "format", "ext", "vcodec", "acodec",
                    "language", "width", "height", "fps", "tbr", "format_note",
                    "protocol", "http_headers"):
            if key in best_360:
                info[key] = best_360[key]
        changed = True
    return changed


PROXY_CHUNK_BYTES = 1 * 1024 * 1024
PROXY_MIN_SPLIT_BYTES = 256 * 1024
PROXY_PREFETCH_CHUNKS = 3
PROXY_MAX_REFRESHES = 4
PROXY_IDLE_SECONDS = 45
SAFE_PROXY_HEADERS = ("User-Agent", "Accept", "Accept-Language", "Referer")


def _diag_path():
    rt = os.environ.get("XDG_RUNTIME_DIR") or ""
    if not rt:
        return None
    directory = os.path.join(rt, "babinium-browser")
    try:
        st = os.lstat(directory)
    except OSError:
        return None
    if st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
        return None
    return os.path.join(directory, "proxy-last.log")


def _diag(message, reset=False):
    path = _diag_path()
    if not path:
        return
    try:
        mode = "w" if reset else "a"
        if not reset and os.path.getsize(path) > 32 * 1024:
            mode = "w"
        stamp = time.strftime("%H:%M:%S")
        with open(path, mode, encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def _proxyable_stream(entry, is_live):
    if is_live or not isinstance(entry, dict):
        return False
    url = entry.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    proto = str(entry.get("protocol") or "https").lower()
    if proto not in ("https", "http"):
        return False
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(".googlevideo.com") and not host.startswith("manifest.")


def collect_proxy_targets(info):
    """Find YouTube googlevideo media URLs in info and replace them with proxy keys."""
    if info.get("is_live") or info.get("live_status") == "is_live":
        return {}
    targets = {}
    candidates = []
    req = info.get("requested_formats")
    if isinstance(req, list) and req:
        candidates.extend(req)
    else:
        candidates.append(info)
    for item in candidates:
        if not _proxyable_stream(item, False):
            continue
        key = f"s{len(targets)}"
        headers = item.get("http_headers") if isinstance(item.get("http_headers"), dict) else {}
        safe = {k: headers[k] for k in SAFE_PROXY_HEADERS if isinstance(headers.get(k), str)}
        size = item.get("filesize")
        targets[key] = {
            "url": item["url"],
            "headers": safe,
            "size": size if isinstance(size, int) and size > 0 else None,
        }
        item["_proxy_key"] = key
    return targets


def apply_proxy_urls(info, base_url):
    req = info.get("requested_formats")
    items = req if isinstance(req, list) and req else [info]
    for item in items:
        if isinstance(item, dict) and "_proxy_key" in item:
            key = item.pop("_proxy_key")
            item["url"] = f"{base_url}/{key}"


def _fetch_exact(target, start, end):
    headers = dict(target["headers"])
    headers["Range"] = f"bytes={start}-{end}"
    with urlopen(Request(target["url"], headers=headers), timeout=15) as resp:
        data = resp.read()
        total = target["size"]
        cr = resp.headers.get("Content-Range", "")
        if "/" in cr:
            tail = cr.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                total = int(tail)
        elif total is None and resp.status == 200:
            total = start + len(data)
        return data, total


def _fetch_chunk(target, start, end, refresh_fn=None, _depth=0):
    last_err = None
    refreshed = 0
    for attempt in range(2 + PROXY_MAX_REFRESHES):
        seen_url = target["url"]
        try:
            return _fetch_exact(target, start, end)
        except HTTPError as exc:
            last_err = exc
            _diag(f"HTTP_ERR {start}-{end} d={_depth} a={attempt}: {exc.code} {exc.reason}")
            if exc.code == 403 and refresh_fn is not None and refreshed < PROXY_MAX_REFRESHES:
                if refresh_fn(seen_url):
                    refreshed += 1
                    continue
            # Fallback: YouTube sometimes accepts smaller ranges even if a
            # larger range is rejected on the same URL.
            if exc.code == 403 and (end - start + 1) > PROXY_MIN_SPLIT_BYTES and _depth < 3:
                mid = (start + end) // 2
                time.sleep(0.05)
                left, total_l = _fetch_chunk(target, start, mid, refresh_fn=None, _depth=_depth + 1)
                right, total_r = _fetch_chunk(target, mid + 1, end, refresh_fn=None, _depth=_depth + 1)
                return left + right, total_r or total_l
            if exc.code not in (403, 429, 500, 502, 503, 504) or attempt >= 1 + refreshed:
                raise
            time.sleep(0.15 * (attempt + 1))
        except (OSError, HTTPException) as exc:
            last_err = exc
            _diag(f"NET_ERR {start}-{end} d={_depth} a={attempt}: {type(exc).__name__}: {exc}")
            if attempt >= 1 + refreshed:
                raise
            time.sleep(0.15 * (attempt + 1))
    raise last_err


def _serve_proxy_main():
    payload = json.loads(sys.stdin.read())
    token = payload["token"]
    targets = payload["targets"]
    ytdl_args = payload.get("ytdl_args")
    prefer_360 = bool(payload.get("prefer_360"))
    parent_pid = int(payload.get("parent_pid") or 0)
    state_lock = threading.Lock()
    state = {"active": 0, "last_used": time.monotonic()}
    refresh_lock = threading.Lock()
    refresh_state = {"count": 0}
    pool = ThreadPoolExecutor(max_workers=6)

    def make_refresh_fn(key):
        if not isinstance(ytdl_args, list) or not ytdl_args:
            return None

        def refresh(failed_url):
            with refresh_lock:
                cur = targets.get(key)
                if cur and cur["url"] != failed_url:
                    return True
                if refresh_state["count"] >= PROXY_MAX_REFRESHES:
                    _diag(f"REFRESH_SKIP key={key}: limit={PROXY_MAX_REFRESHES}")
                    return False
                refresh_state["count"] += 1
                num = refresh_state["count"]
                try:
                    res = subprocess.run(
                        ytdl_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        check=False, timeout=25,
                    )
                    if res.returncode != 0:
                        err = res.stderr.decode("utf-8", errors="replace").strip().replace("\n", " | ")[:200]
                        _diag(f"REFRESH_FAIL n={num} key={key} rc={res.returncode}: {err}")
                        return False
                    info = json.loads(res.stdout)
                    if not isinstance(info, dict):
                        _diag(f"REFRESH_FAIL n={num} key={key}: invalid json")
                        return False
                    fix_original_spanish_combined_formats(info, prefer_combined_360=prefer_360)
                    fresh = collect_proxy_targets(info)
                    updated = False
                    for tkey, new_t in fresh.items():
                        if tkey in targets:
                            targets[tkey]["url"] = new_t["url"]
                            targets[tkey]["headers"] = new_t["headers"]
                            if new_t["size"] is not None:
                                targets[tkey]["size"] = new_t["size"]
                            updated = True
                    _diag(f"REFRESH_OK n={num} key={key} fmt={info.get('format_id')} updated={updated}")
                    return updated
                except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
                    _diag(f"REFRESH_ERR n={num} key={key}: {type(exc).__name__}: {exc}")
                    return False

        return refresh

    def pid_alive(pid):
        if pid <= 1:
            return True
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _touch(self, delta):
            with state_lock:
                state["active"] += delta
                state["last_used"] = time.monotonic()

        def _parse_request(self):
            parts = self.path.split("?")[0].strip("/").split("/")
            if len(parts) != 2 or not secrets.compare_digest(parts[0], token):
                return None, None
            key = parts[1]
            return key, targets.get(key)

        def do_HEAD(self):
            key, target = self._parse_request()
            if not target:
                self.send_error(404)
                return
            self._touch(1)
            refresh_fn = make_refresh_fn(key)
            try:
                if target["size"] is None:
                    _, total = _fetch_chunk(target, 0, 1023, refresh_fn=refresh_fn)
                    if total:
                        target["size"] = total
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                if target["size"] is not None:
                    self.send_header("Content-Length", str(target["size"]))
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Connection", "close")
                self.end_headers()
            except (OSError, HTTPException):
                self.send_error(502)
            finally:
                self._touch(-1)

        def do_GET(self):
            key, target = self._parse_request()
            if not target:
                self.send_error(404)
                return
            self._touch(1)
            refresh_fn = make_refresh_fn(key)
            try:
                rng = self.headers.get("Range")
                start = 0
                req_end = None
                if rng and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0].strip()
                    a, _, b = spec.partition("-")
                    if a.isdigit():
                        start = int(a)
                    if b.isdigit():
                        req_end = int(b)
                first_end = start + PROXY_CHUNK_BYTES - 1
                if target["size"] is not None:
                    first_end = min(first_end, target["size"] - 1)
                if req_end is not None:
                    first_end = min(first_end, req_end)
                if target["size"] is not None and start >= target["size"]:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{target['size']}")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                first_data, total = _fetch_chunk(target, start, first_end, refresh_fn=refresh_fn)
                if total and target["size"] is None:
                    target["size"] = total
                end_limit = (total - 1) if total else None
                if req_end is not None and (end_limit is None or req_end < end_limit):
                    end_limit = req_end

                if rng and total:
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end_limit}/{total}")
                    self.send_header("Content-Length", str(end_limit - start + 1))
                elif total:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total - start))
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Connection", "close")
                self.end_headers()

                self.wfile.write(first_data)
                pos = start + len(first_data)
                futures = []

                def schedule(offset):
                    if end_limit is not None and offset > end_limit:
                        return None
                    c_end = offset + PROXY_CHUNK_BYTES - 1
                    if end_limit is not None:
                        c_end = min(c_end, end_limit)
                    return offset, pool.submit(_fetch_chunk, target, offset, c_end, refresh_fn)

                next_off = pos
                while len(futures) < PROXY_PREFETCH_CHUNKS and (end_limit is None or next_off <= end_limit):
                    job = schedule(next_off)
                    if not job:
                        break
                    futures.append(job)
                    next_off += PROXY_CHUNK_BYTES

                while futures:
                    _, fut = futures.pop(0)
                    chunk, _ = fut.result()
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    with state_lock:
                        state["last_used"] = time.monotonic()
                    if end_limit is None or next_off <= end_limit:
                        job = schedule(next_off)
                        if job:
                            futures.append(job)
                            next_off += PROXY_CHUNK_BYTES
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (OSError, HTTPException):
                pass
            finally:
                self._touch(-1)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    sys.stdout.write(f"{port}\n")
    sys.stdout.flush()
    try:
        os.close(1)
    except OSError:
        pass

    def watchdog():
        while True:
            time.sleep(5)
            with state_lock:
                idle = time.monotonic() - state["last_used"]
                active = state["active"]
            if not pid_alive(parent_pid) or (active == 0 and idle > PROXY_IDLE_SECONDS):
                server.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        pool.shutdown(wait=False)
        server.server_close()
    return 0


def start_range_proxy(targets, ytdl_args=None, prefer_360=False):
    token = secrets.token_hex(16)
    payload = json.dumps({
        "token": token,
        "targets": targets,
        "ytdl_args": ytdl_args,
        "prefer_360": prefer_360,
        "parent_pid": os.getppid(),
    })
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--serve-proxy"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    proc.stdin.write(payload)
    proc.stdin.close()
    port_line = proc.stdout.readline().strip()
    proc.stdout.close()
    if not port_line.isdigit():
        proc.kill()
        return None
    return f"http://127.0.0.1:{port_line}/{token}"


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--serve-proxy":
        return _serve_proxy_main()
    args = ["yt-dlp", *sys.argv[1:]]
    if "-J" not in args:
        os.execvp(args[0], args)
    want_subs = "--write-auto-subs" in args
    prefer_360 = any(arg.startswith("best[height=360][language^=es]/") for arg in args)
    target_url = next((a for a in reversed(args) if a.startswith("http")), "")
    _diag(f"START url={target_url} subs={want_subs} p360={prefer_360}", reset=True)
    result = None
    info = None
    targets = {}
    changed = False
    for attempt in range(2):
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.stderr:
            err_txt = result.stderr.decode("utf-8", errors="replace").strip().replace("\n", " | ")[:300]
            _diag(f"YTDLP_STDERR attempt={attempt} rc={result.returncode}: {err_txt}")
        if result.returncode:
            _diag(f"YTDLP_FAIL attempt={attempt} rc={result.returncode}")
            if attempt == 0:
                time.sleep(0.3)
                continue
            sys.stderr.buffer.write(result.stderr)
            sys.stdout.buffer.write(result.stdout)
            return result.returncode
        try:
            info = json.loads(result.stdout)
            if not isinstance(info, dict):
                raise ValueError("expected a video object")
            changed = fix_original_spanish_combined_formats(info, prefer_combined_360=prefer_360)
            targets = collect_proxy_targets(info)
            _diag(f"YTDLP_OK attempt={attempt} fmt={info.get('format_id')} targets={list(targets.keys())}")
            break
        except (UnicodeDecodeError, ValueError, TypeError):
            # Preserve yt-dlp's output if its response changes unexpectedly.
            sys.stdout.buffer.write(result.stdout)
            return 0
    try:
        if want_subs:
            info["requested_subtitles"] = select_subtitle(info)
            # The MPV hook needs only the selected track, not the full track catalog.
            info.pop("subtitles", None)
            info.pop("automatic_captions", None)
            changed = True
        if targets:
            base_url = start_range_proxy(targets, ytdl_args=args, prefer_360=prefer_360)
            if base_url:
                apply_proxy_urls(info, base_url)
                changed = True
        if changed:
            sys.stdout.write(json.dumps(info, ensure_ascii=True) + "\n")
        else:
            sys.stdout.buffer.write(result.stdout)
    except (UnicodeDecodeError, ValueError, TypeError):
        # Preserve yt-dlp's output if its response changes unexpectedly.
        sys.stdout.buffer.write(result.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
