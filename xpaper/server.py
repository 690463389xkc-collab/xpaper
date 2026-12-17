"""Local web app: static frontend, a small JSON API, and the background scanner.

Listens on 127.0.0.1 only and refuses requests that come from other websites.
Standard library only.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__, scanner, store, updates

WEB_ROOT = Path(__file__).with_name("web").resolve()
DEFAULT_PORT = 3778
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
MAX_BODY = 512 * 1024
STARTED = time.time()   # tells the page when the server has restarted
RESCAN_EVERY = 60      # seconds between quiet checks for new PDFs
PAPER_PATH = re.compile(r"^/api/papers/([0-9a-f]{8})(/fetch)?$")
HIGHLIGHT_PATH = re.compile(r"^/api/highlights/(\d+)$")
PDF_PATH = re.compile(r"^/api/pdf/([0-9a-f]{8})/(\d+)$")   # read a PDF in the browser (the app has its own reader)


class Monitor(threading.Thread):
    """Scans in the background: at start, every minute, and whenever asked."""

    def __init__(self):
        super().__init__(daemon=True)
        self.wake = threading.Event()
        self.full = threading.Event()   # a full scan was asked for
        self.stop = threading.Event()   # …and asked to stop
        self.status = {"phase": "walk", "done": 0, "total": 0, "blocked": [], "tick": 0,
                       "full": False, "last_full": None}

    def report(self, phase, done, total):
        self.status = {**self.status, "phase": phase, "done": done, "total": total,
                       "tick": self.status["tick"] + 1}

    def request(self):
        self.wake.set()

    def request_full(self):
        self.stop.clear()
        self.full.set()
        self.wake.set()

    def run(self):
        while True:
            self.wake.clear()
            try:
                if self.full.is_set():
                    self.full.clear()
                    self.status = {**self.status, "full": True, "error": ""}
                    try:
                        stats = scanner.full_scan(self.report, stop=self.stop)
                    finally:
                        self.status = {**self.status, "full": False}
                    self.status = {**self.status, "phase": "idle", "tick": self.status["tick"] + 1,
                                   "last_full": {**stats, "at": store.now()}}
                stats = scanner.scan(self.report)
                self.status = {**self.status, "blocked": stats.get("blocked", []), "error": ""}
            except Exception as exc:   # keep the app usable whatever a scan runs into
                self.status = {**self.status, "phase": "idle", "error": str(exc),
                               "tick": self.status["tick"] + 1}
            self.wake.wait(RESCAN_EVERY)


class Updater:
    """The latest answer from GitHub, and the automatic check (at most about once a day)."""

    def __init__(self):
        self.status = {}
        self.tick = 0
        self.lock = threading.Lock()

    def check(self, manual: bool = False) -> dict:
        with self.lock:
            result = updates.check()
            if result.get("ok"):
                updates.remember_check(result["checked"])
            self.status = {**result, "manual": manual}
            self.tick += 1
            return self.status

    def start(self) -> None:
        def auto():
            time.sleep(8)          # let the first scan get going
            if os.environ.get("XPAPER_NO_UPDATE_CHECK") or not store.settings().get("update_auto", True):
                return
            if updates.due():
                self.check()
        threading.Thread(target=auto, name="update-check", daemon=True).start()


def _restart_soon() -> None:
    """Run this server again from the updated folder: same process id, so the app keeps track of it."""
    def later():
        time.sleep(0.6)                                     # let the reply go out
        held = scanner._lock.acquire(timeout=20)            # not in the middle of writing the library
        sys.stdout.flush()
        sys.stderr.flush()
        command = updates.restart_command()
        try:
            os.execv(command[0], command)
        except OSError as exc:                              # keep running the old code rather than hang
            print(f"restart failed: {exc}", flush=True)
            if held:
                scanner._lock.release()
    threading.Thread(target=later, name="restart", daemon=True).start()


def _hostname(value: str) -> str:
    value = value.strip()
    if "://" in value:
        value = urlsplit(value).netloc
    if value.startswith("["):
        return value.split("]")[0] + "]"
    return value.rsplit(":", 1)[0] if ":" in value else value


def _open(path: str, reveal: bool = False) -> None:
    known = store.connect().execute("SELECT 1 FROM files WHERE path = ?", (path,)).fetchone()
    if not known:
        raise store.XPaperError("这个文件不在文献库里")
    if not os.path.exists(path) and not path.startswith(store.unreadable_roots() or ("\0",)):
        raise store.XPaperError("文件已不在原来的位置")
    subprocess.run(["/usr/bin/open", "-R", path] if reveal else ["/usr/bin/open", path], check=False)


class Handler(BaseHTTPRequestHandler):
    server_version = f"XPaper/{__version__}"

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    # ── helpers ─────────────────────────────────────────────────────────────

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _guard(self, mutating: bool) -> bool:
        """Foreign Host headers (DNS rebinding) and foreign Origins (other websites) are refused."""
        if _hostname(self.headers.get("Host", "")) not in LOCAL_HOSTS:
            self._error(403, "forbidden host")
            return False
        if mutating:
            origin = self.headers.get("Origin")
            if origin and _hostname(origin) not in LOCAL_HOSTS:
                self._error(403, "forbidden origin")
                return False
        return True

    def _body(self) -> dict:
        if "application/json" not in self.headers.get("Content-Type", ""):
            raise store.XPaperError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise store.XPaperError("内容太长")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            raise store.XPaperError("request body is not valid JSON") from exc
        if not isinstance(data, dict):
            raise store.XPaperError("request body must be a JSON object")
        return data

    def _mutate(self, action) -> None:
        if not self._guard(True):
            return
        try:
            result = action(urlsplit(self.path).path, self._body())
        except store.XPaperError as exc:
            return self._error(400, str(exc))
        except LookupError:
            return self._error(404, "not found")
        self._json(200, result if result is not None else {"ok": True})

    # ── routes ──────────────────────────────────────────────────────────────

    def do_GET(self):
        if not self._guard(False):
            return
        path = urlsplit(self.path).path
        if path == "/api/library":
            self._json(200, {**store.library(), "scan": self.server.monitor.status,
                             "update": self.server.updater.status, "version": updates.current_version()})
        elif path == "/api/ping":
            self._json(200, {"app": "xpaper", "version": __version__, "started": STARTED})
        elif path == "/api/highlights":
            target = (parse_qs(urlsplit(self.path).query).get("path") or [""])[0]
            try:
                self._json(200, {"highlights": store.highlights(target)})
            except store.XPaperError as exc:
                self._error(404, str(exc))
        elif path == "/api/events" and self.command == "GET":
            self._events()
        elif PDF_PATH.match(path):
            self._pdf(*PDF_PATH.match(path).groups())
        elif path.startswith("/api/"):
            self._error(404, "not found")
        else:
            self._static(path)

    do_HEAD = do_GET

    def do_POST(self):
        self._mutate(self._post)

    def do_PATCH(self):
        self._mutate(self._patch)

    def do_PUT(self):
        self._mutate(self._put)

    def do_DELETE(self):
        self._mutate(self._delete)

    def _post(self, path: str, body: dict):
        match = PAPER_PATH.match(path)
        if match and match.group(2):
            return {"paper": scanner.fetch(match.group(1), doi=body.get("doi") or None,
                                           by_title=bool(body.get("by_title")))}
        if path == "/api/scan":
            self.server.monitor.request()
            return None
        if path == "/api/fullscan":
            self.server.monitor.request_full()
            return None
        if path == "/api/fullscan/stop":
            self.server.monitor.stop.set()
            return None
        if path == "/api/open":
            _open(str(body.get("path") or ""), reveal=bool(body.get("reveal")))
            return None
        if path == "/api/open-doi":
            doi = store.get_paper(str(body.get("id") or ""))["doi"]
            if not doi:
                raise store.XPaperError("这篇文献没有 DOI")
            subprocess.run(["/usr/bin/open", "https://doi.org/" + doi], check=False)
            return None
        if path == "/api/categorize":
            store.categorize(body.get("ids") or [], add=body.get("add") or [], remove=body.get("remove") or [],
                             create=bool(body.get("create")))
            return None
        if path == "/api/star":
            store.set_starred(body.get("ids") or [], bool(body.get("starred", True)))
            return None
        if path == "/api/kind":
            for ref in body.get("ids") or []:
                store.update_paper(ref, kind=body.get("kind"))
            self.server.monitor.request()      # entries moved into the list get looked up
            return None
        if path == "/api/highlights":
            return {"highlight": store.add_highlight(body.get("path") or "", body.get("page"), body.get("rects") or [],
                                                     str(body.get("color") or "yellow"), body.get("text") or "",
                                                     body.get("note") or "", str(body.get("kind") or "highlight"))}
        if path == "/api/update/check":
            return {"update": self.server.updater.check(manual=True)}
        if path == "/api/update/install":
            return updates.install(str(body.get("tag") or ""))
        if path == "/api/update/page":
            page = str(self.server.updater.status.get("page") or updates.RELEASES_URL)
            subprocess.run(["/usr/bin/open", page if page.startswith("https://github.com/") else updates.RELEASES_URL],
                           check=False)
            return None
        if path == "/api/restart":
            _restart_soon()
            return None
        if path == "/api/categories":
            return {"categories": store.add_category(body.get("name"))}
        if path == "/api/categories/rename":
            return {"categories": store.rename_category(body.get("name"), body.get("new_name"))}
        if path == "/api/categories/delete":
            return {"categories": store.delete_category(body.get("name"))}
        raise LookupError(path)

    def _patch(self, path: str, body: dict):
        if HIGHLIGHT_PATH.match(path):
            color = body.get("color")
            return {"highlight": store.update_highlight(HIGHLIGHT_PATH.match(path).group(1),
                                                        None if color is None else str(color), body.get("note"))}
        match = PAPER_PATH.match(path)
        if not match or match.group(2):
            raise LookupError(path)
        categories = body.pop("categories", None)
        if categories is not None:
            store.categorize([match.group(1)], replace=categories)
        if body:
            store.update_paper(match.group(1), **body)
        return {"paper": store.get_paper(match.group(1))}

    def _put(self, path: str, body: dict):
        if path != "/api/settings":
            raise LookupError(path)
        saved = store.save_settings(**{key: body[key] for key in ("roots", "online", "theme", "update_auto")
                                       if key in body})
        if "roots" in body or "online" in body:     # a theme change needs no rescan
            self.server.monitor.request()
        return {"settings": saved}

    def _delete(self, path: str, _body: dict):
        if HIGHLIGHT_PATH.match(path):
            store.delete_highlight(HIGHLIGHT_PATH.match(path).group(1))
            return None
        match = PAPER_PATH.match(path)
        if not match or match.group(2):
            raise LookupError(path)
        store.delete_paper(match.group(1))
        return None

    def _events(self) -> None:
        """Server-sent events: the page reloads when the library changes (also from the CLI or Claude)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last, idle = None, 0
        try:
            while True:
                current = (store.revision(), self.server.monitor.status["tick"], self.server.updater.tick)
                if current != last:
                    last, idle = current, 0
                    payload = json.dumps({"rev": current[0], "scan": self.server.monitor.status,
                                          "update": self.server.updater.status}, ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
                else:
                    idle += 1
                    if idle >= 30:
                        idle = 0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                time.sleep(0.5)
        except OSError:
            pass

    def _pdf(self, paper_id: str, index: str) -> None:
        """Only files that are in the library can be fetched."""
        try:
            files = store.get_paper(paper_id)["files"]
            target = files[int(index)]["path"]
            body = Path(target).read_bytes()
        except (store.XPaperError, IndexError):
            return self._error(404, "not found")
        except OSError:
            return self._error(404, "文件已不在原来的位置")
        self._send(200, body, "application/pdf")

    def _static(self, path: str) -> None:
        name = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (WEB_ROOT / name).resolve()
        if WEB_ROOT not in target.parents or not target.is_file():
            return self._error(404, "not found")
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind in ("application/javascript", "application/json"):
            kind += "; charset=utf-8"
        self._send(200, target.read_bytes(), kind)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(port: int = DEFAULT_PORT, open_browser: bool = False, verbose: bool = False) -> None:
    try:
        httpd = Server(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise store.XPaperError(f"cannot listen on port {port}: {exc.strerror or exc}") from exc
    httpd.verbose = verbose
    httpd.monitor = Monitor()
    httpd.monitor.start()
    httpd.updater = Updater()
    httpd.updater.start()
    url = f"http://localhost:{port}"
    print(f"XPaper is running at {url}", flush=True)
    print(f"Library: {store.db_path()}", flush=True)
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()
