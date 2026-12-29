"""Photo Cull: look through a card fast, mark yes / no / maybe, import the yes ones.

Run it with no arguments, or pass a folder to open. Options for testing:
  --no-window          print the address instead of opening a window
  --simulate-card 40   read the source no faster than 40 MB/s
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import mimetypes
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import library  # noqa: E402
import raw  # noqa: E402

WEB = os.path.join(HERE, "web")
DATA = os.environ.get("PHOTOCULL_DATA") or os.path.join(HERE, "data")
STAGING = os.path.join(DATA, "staging")
RUNNING = os.path.join(DATA, "running.json")

PICK_FOLDER = """
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk(); root.withdraw(); root.attributes('-topmost', True)
path = filedialog.askdirectory(parent=root, initialdir=sys.argv[1] or None, title=sys.argv[2], mustexist=True)
sys.stdout.buffer.write(path.encode('utf-8'))
"""


class Problem(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def find_cards() -> list[dict]:
    """Drives that look like a camera card: not the system drive, and with a DCIM folder."""
    kernel = ctypes.windll.kernel32
    kernel.SetErrorMode(1)  # no "insert a disk" pop-ups for empty readers
    cards = []
    mask = kernel.GetLogicalDrives()
    system = os.environ.get("SystemDrive", "C:")[0].upper()
    for i in range(26):
        letter = chr(65 + i)
        if not mask >> i & 1 or letter == system:
            continue
        root = f"{letter}:\\"
        if not os.path.isdir(root + "DCIM"):
            continue
        name = ctypes.create_unicode_buffer(261)
        kernel.GetVolumeInformationW(root, name, 261, None, None, None, None, 0)
        cards.append({"path": root + "DCIM", "label": f"{name.value or 'Card'} ({letter}:)"})
    return cards


def clean_folder_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise Problem("Give the new folder a name")
    if bad := sorted(set(re.findall(r'[<>:"/\\|?*\x00-\x1f]', name))):
        raise Problem(f"A folder name can't contain {' '.join(bad)}")
    if name.endswith(".") or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name):
        raise Problem("Windows doesn't allow that folder name")
    return name


class App:
    def __init__(self, simulate_mb: float = 0):
        os.makedirs(STAGING, exist_ok=True)
        self.store = library.Store(os.path.join(DATA, "photocull.db"))
        self.raws = raw.RawPool()
        self.source: library.Source | None = None
        self.simulate_mb = simulate_mb
        self.token = secrets.token_urlsafe(18)
        self.last_seen = time.monotonic()
        self.windows: set[str] = set()
        self.leaving = False
        self._gen = 0
        self._open_lock = threading.Lock()

    @property
    def library_root(self) -> str:
        saved = self.store.get("library")
        return saved if saved and os.path.isdir(saved) else os.path.join(os.path.expanduser("~"), "Pictures")

    def need_source(self, gen: int | None = None) -> library.Source:
        if not self.source or (gen is not None and gen != self.source.gen):
            raise Problem("That card is no longer open", 409)
        return self.source

    # Each public method below answers one request from the window. ------------

    def get_state(self, q) -> dict:
        if "window" in q:
            self.windows.add(q["window"][0])
            self.leaving = False
        return {
            "cards": find_cards(),
            "open": self.source.root if self.source else None,
            "library": self.library_root,
            "hideImported": self.store.get("hide_imported") == "1",
        }

    def post_hide(self, body) -> dict:
        self.store.set("hide_imported", "1" if body["hide"] else "0")
        return {}

    def post_open(self, body) -> dict:
        path = os.path.normpath(body["path"])
        if not os.path.isdir(path):
            raise Problem("That folder or card isn't there any more")
        with self._open_lock:
            if self.source:
                if self.source.job and self.source.job.state == "running":
                    raise Problem("Wait for the import to finish first")
                self.source.close()
            label = next((c["label"] for c in find_cards() if c["path"] == path), os.path.basename(path) or path)
            self._gen += 1
            self.raws.forget()
            bus = library.Bus(self.simulate_mb)
            self.source = library.Source(
                self._gen, path, label, self.store, STAGING, self.library_root, bus
            )
        warm = threading.Timer(1.5, self.raws.warm_up)  # after the first photos are up
        warm.daemon = True
        warm.start()
        return self.get_photos(None)

    def get_photos(self, _q) -> dict:
        s = self.need_source()
        photos = []
        for p in s.photos:
            when = time.localtime(p.main.mtime)
            photos.append(
                {
                    "id": p.id,
                    "name": p.stem,
                    "raw": bool(p.raw),
                    "files": [os.path.splitext(f.name)[1][1:].upper() for f in p.files],
                    "bytes": p.bytes,
                    "day": time.strftime("%Y-%m-%d", when),
                    "mark": s.marks.get(p.id),
                    "imported": p.id in s.imported,
                }
            )
        return {
            "gen": s.gen,
            "root": s.root,
            "label": s.label,
            "photos": photos,
            "chosen": s.chosen,
            "other": s.other,
        }

    def post_choose(self, body) -> dict:
        s = self.need_source(body["gen"])
        s.choose([int(i) for i in body["ids"] if 0 <= int(i) < len(s.photos)])
        return {}

    def get_heads(self, q) -> dict:
        """Thumbnails and camera settings read so far, a batch at a time."""
        s = self.need_source(int(q["gen"][0]))
        start = int(q["from"][0])
        if "at" in q:
            s.at = int(q["at"][0])
        batch = []
        for entry in s.indexed[start : start + 80]:
            thumb = entry.get("thumb")
            batch.append({**entry, "thumb": base64.b64encode(thumb).decode() if thumb else None})
        return {"heads": batch, "done": start + len(batch) >= len(s.photos)}

    def post_mark(self, body) -> dict:
        s = self.need_source(body["gen"])
        mark = body["mark"]
        if mark is not None and mark not in library.MARKS:
            raise Problem("Unknown mark")
        s.set_mark(int(body["id"]), mark)
        return {}

    def get_folders(self, _q) -> dict:
        root = self.library_root
        return {
            "library": root,
            "folders": library.list_library(root)[0],
            "last": self.store.get("last_dest"),
            "lastParent": self.store.get("last_parent"),
        }

    def post_library(self, body) -> dict:
        if not os.path.isdir(body["path"]):
            raise Problem("That folder isn't there any more")
        self.store.set("library", os.path.normpath(body["path"]))
        return self.get_folders(None)

    def post_pick(self, body) -> dict:
        """The normal Windows folder picker."""
        done = subprocess.run(
            [sys.executable, "-c", PICK_FOLDER, body.get("start") or "", body.get("title") or "Choose a folder"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        path = done.stdout.decode("utf-8").strip()
        return {"path": os.path.normpath(path) if path else None}

    def post_import(self, body) -> dict:
        s = self.need_source(body["gen"])
        ids = [int(i) for i in body["ids"]]
        if not ids:
            raise Problem("There is nothing to import")
        parent = os.path.normpath(body["parent"])
        if not os.path.isdir(parent):
            raise Problem(f"This folder isn't there any more: {parent}")
        dest = parent
        if body.get("name") is not None:
            dest = os.path.join(parent, clean_folder_name(body["name"]))
            self.store.set("last_parent", parent)
        if os.path.normcase(dest + "\\").startswith(os.path.normcase(s.root + "\\")):
            raise Problem("Choose a folder that isn't on the card you're importing from")
        self.store.set("last_dest", dest)
        try:
            return s.start_import(ids, dest, bool(body["split"])).view()
        except ValueError as err:
            raise Problem(str(err)) from err

    def get_import(self, _q) -> dict:
        s = self.need_source()
        return s.job.view() if s.job else {"state": "none"}

    def post_cancel(self, _body) -> dict:
        s = self.need_source()
        if s.job:
            s.job.cancel = True
        return {}

    def post_reveal(self, _body) -> dict:
        s = self.need_source()
        if s.job and os.path.isdir(s.job.dest):
            os.startfile(s.job.dest)
        return {}

    def post_bye(self, body) -> dict:
        self.windows.discard(body["window"])
        self.leaving = not self.windows
        return {}

    def image(self, kind: str, gen: int, pid: int, q, check) -> tuple[bytes, int, str]:
        s = self.need_source(gen)
        if not 0 <= pid < len(s.photos):
            raise Problem("No such photo", 404)
        if "at" in q:
            s.at = int(q["at"][0])
        try:
            if kind in ("quick", "raw"):

                def read() -> bytes:
                    with s.bus.foreground():
                        return s.raw_file(pid, check)

                photo = self.raws.photo((gen, pid), read, check)
                info = s.info(s.photos[pid])
                # Some decoders turn the picture themselves. Then it must not be turned again.
                turned = info.orientation >= 5 and info.size and (photo.width > photo.height) != (info.size[0] > info.size[1])
                return photo.quick() if kind == "quick" else photo.bmp, 1 if turned else info.orientation, "image/bmp"
            with s.bus.foreground():
                data, orientation = s.preview(pid) if kind == "preview" else s.full(pid)
            return data, orientation, "image/jpeg"
        except (ValueError, raw.RawError) as err:
            raise Problem(str(err), 422) from err
        except OSError as err:
            if not os.path.isdir(s.root):
                raise Problem("The card was removed", 410) from err
            raise Problem(f"{s.photos[pid].main.name} could not be read: {err.strerror or err}", 422) from err

    @property
    def importing(self) -> bool:
        return bool(self.source and self.source.job and self.source.job.state == "running")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True  # otherwise small replies wait up to 200 ms
    wbufsize = 64 * 1024
    app: App

    def log_message(self, *_args):
        pass

    def _route(self, method: str) -> None:
        app = self.app
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "post" else b""
        if not secrets.compare_digest(parts[0], app.token):
            return self._send(404, b"", "text/plain")
        app.last_seen = time.monotonic()
        try:
            if parts[1:2] == ["api"] and len(parts) == 3:
                handler = getattr(app, f"{method}_{parts[2]}", None)
                if not handler:
                    raise Problem("Not found", 404)
                reply = handler(parse_qs(url.query) if method == "get" else json.loads(body or b"{}"))
                self._send(200, json.dumps(reply).encode(), "application/json")
            elif parts[1:2] == ["img"] and len(parts) == 5 and parts[2] in ("preview", "full", "quick", "raw"):
                data, orientation, kind = app.image(parts[2], int(parts[3]), int(parts[4]), parse_qs(url.query), self._check)
                self._send(200, data, kind, {"X-Orientation": str(orientation)})
            elif method == "get" and len(parts) <= 2:
                self._file(parts[1] if len(parts) == 2 else "index.html")
            else:
                raise Problem("Not found", 404)
        except Problem as err:
            self._send(err.status, json.dumps({"error": str(err)}).encode(), "application/json")
        except (ConnectionError, TimeoutError, raw.Gone):
            self.close_connection = True  # the viewer moved on to another photo
        except Exception as err:
            message = f"Something went wrong: {err}"
            self._send(500, json.dumps({"error": message}).encode(), "application/json")

    def _check(self) -> None:
        """Raise when the window has dropped this request, so nothing slow runs for nobody."""
        try:
            ready = select.select([self.connection], [], [], 0)[0]
            if ready and not self.connection.recv(1, socket.MSG_PEEK):
                raise raw.Gone
        except OSError as err:
            raise raw.Gone from err

    def _file(self, name: str) -> None:
        path = os.path.join(WEB, os.path.basename(name))
        if not os.path.isfile(path):
            raise Problem("Not found", 404)
        kind = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if name.endswith(".js"):
            kind = "text/javascript"
        with open(path, "rb") as fh:
            self._send(200, fh.read(), kind)

    def _send(self, status: int, data: bytes, kind: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._route("get")

    def do_POST(self):
        self._route("post")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def handle_error(self, request, client_address):
        pass  # dropped connections are normal when skipping through photos


def open_window(url: str) -> None:
    """A plain window with no address bar, using the Chrome or Edge already here."""
    candidates = [
        os.path.join(os.environ.get(base, ""), tail)
        for tail in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe")
        for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
    ]
    browser = next((c for c in candidates if os.path.isfile(c)), None)
    if not browser:
        webbrowser.open(url)
        return
    command = [browser, f"--app={url}", "--start-maximized"]
    if browser.endswith("chrome.exe"):
        # A profile of its own keeps extensions out. Not for Edge: it signs any new
        # profile in to the Windows account and syncs passwords and history to it.
        command += [f"--user-data-dir={os.path.join(DATA, 'window')}", "--no-first-run", "--no-default-browser-check"]
    subprocess.Popen(command)


def version() -> str:
    """Changes whenever the app's files do, so an updated app never opens in an old one."""
    files = [os.path.join(d, f) for d in (HERE, WEB) for f in sorted(os.listdir(d)) if "." in f]
    return str([int(os.path.getmtime(f)) for f in files if os.path.isfile(f)])


def already_running() -> str | None:
    try:
        with open(RUNNING, encoding="utf-8") as fh:
            running = json.load(fh)
        if running.get("version") != version():
            return None
        url = running["url"]
        with urllib.request.urlopen(url + "api/state", timeout=1.5):
            return url
    except (OSError, ValueError, KeyError):
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--simulate-card", type=float, default=0, metavar="MB_PER_S")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    raw.run_at_full_speed(-1)  # this process
    os.makedirs(DATA, exist_ok=True)
    if url := already_running():
        print(url) if args.no_window else open_window(url)
        return

    app = App(args.simulate_card)
    Handler.app = app
    server = Server(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{server.server_port}/{app.token}/"
    with open(RUNNING, "w", encoding="utf-8") as fh:
        json.dump({"url": url, "version": version()}, fh)
    if args.folder:
        app.post_open({"path": args.folder})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if args.no_window:
        print(url, flush=True)
    else:
        open_window(url)

    # Stop shortly after the last window closes (a reload opens it again), but never in the middle of an import.
    try:
        while True:
            time.sleep(1)
            quiet = time.monotonic() - app.last_seen
            if app.leaving and quiet > 4 and not app.importing:
                break
    except KeyboardInterrupt:
        pass
    if app.source:
        app.source.close()
    app.raws.close()
    try:
        with open(RUNNING, encoding="utf-8") as fh:
            mine = json.load(fh)["url"] == url
        if mine:
            os.remove(RUNNING)
    except (OSError, ValueError, KeyError):
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # there is no console to show it in
        ctypes.windll.user32.MessageBoxW(None, f"Photo Cull could not start.\n\n{error}", "Photo Cull", 0x10)
        raise
