"""The open card or folder: scanning, reading, marks, and importing.

Nothing in here ever writes to the source. Files on the card are opened
read-only, and there is no code path that deletes or renames them.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import queue
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from PIL import Image, ImageOps

import formats

RAW_EXT = {".cr3", ".cr2", ".raf", ".nef"}
JPG_EXT = {".jpg", ".jpeg"}
OTHER_EXT = {".mp4", ".mov", ".avi", ".hif", ".heic", ".arw", ".dng"}
SPLIT_NAMES = {"raw", "jpg", "jpeg"}

CHUNK = 1024 * 1024
PREVIEW_CACHE_BYTES = 1536 * 1024 * 1024
STAGING_MIN_FREE = 20 * 1024**3
MARKS = ("yes", "maybe", "no")


class Cancelled(Exception):
    pass


# --- What is remembered between runs ----------------------------------------


class Store:
    """Marks, finished imports and settings, in one small database."""

    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.executescript(
            """
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            CREATE TABLE IF NOT EXISTS marks (key TEXT PRIMARY KEY, mark TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS imported (key TEXT PRIMARY KEY, dest TEXT, at REAL);
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT);
            """
        )

    def marks(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT key, mark FROM marks"))

    def set_mark(self, key: str, mark: str | None) -> None:
        with self._lock:
            if mark:
                self._db.execute("INSERT OR REPLACE INTO marks VALUES (?, ?)", (key, mark))
            else:
                self._db.execute("DELETE FROM marks WHERE key = ?", (key,))

    def imported(self) -> set[str]:
        with self._lock:
            return {row[0] for row in self._db.execute("SELECT key FROM imported")}

    def add_imported(self, key: str, dest: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO imported VALUES (?, ?, ?)", (key, dest, time.time()))

    def get(self, name: str, default: str = "") -> str:
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        return row[0] if row else default

    def set(self, name: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, value))


# --- Reading the card --------------------------------------------------------


class Bus:
    """Keeps background reading out of the way of the photo on screen."""

    def __init__(self, simulate_mb: float = 0):
        self._lock = threading.Lock()
        self._active = 0
        self._last = 0.0
        self._simulate = simulate_mb * 1e6
        self._sim_lock = threading.Lock()

    @contextlib.contextmanager
    def foreground(self):
        with self._lock:
            self._active += 1
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1
                self._last = time.monotonic()

    def yield_to_viewer(self, longest: float) -> None:
        deadline = time.monotonic() + longest
        while time.monotonic() < deadline:
            if not self._active and time.monotonic() - self._last > 0.12:
                return
            time.sleep(0.008)

    def charge(self, length: int) -> None:
        """Testing aid: behave like a card that reads at a fixed speed."""
        if self._simulate:
            with self._sim_lock:
                time.sleep(0.001 + length / self._simulate)


def _open(path: str, hint: int):
    return open(path, "rb", buffering=0, opener=lambda p, flags: os.open(p, flags | hint))


def _read_exact(fh, length: int) -> bytes:
    data = fh.read(length)
    if len(data) == length:
        return data
    parts = [data]
    got = len(data)
    while got < length:
        more = fh.read(length - got)
        if not more:
            break
        parts.append(more)
        got += len(more)
    return b"".join(parts)


@dataclass
class File:
    path: str
    name: str
    size: int
    mtime: float


@dataclass
class Photo:
    id: int
    stem: str
    folder: str
    files: list[File]  # RAW first
    info: formats.Info | None = None

    @property
    def main(self) -> File:
        return self.files[0]

    @property
    def raw(self) -> File | None:
        return self.main if os.path.splitext(self.main.name)[1].lower() in RAW_EXT else None

    @property
    def jpg(self) -> File | None:
        """The camera's own JPG, where the photo also has a RAW."""
        return self.files[1] if self.raw and len(self.files) > 1 else None

    @property
    def key(self) -> str:
        return f"{self.main.name.upper()}|{self.main.size}"

    @property
    def bytes(self) -> int:
        return sum(f.size for f in self.files)


def scan(root: str) -> tuple[list[Photo], dict[str, int]]:
    """Group RAW + JPG pairs into photos. Uses the directory listing only."""
    groups: dict[tuple[str, str], list[File]] = {}
    other: dict[str, int] = {}
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            if folder == root:
                raise
            continue
        rel = os.path.relpath(folder, root)
        # "Raw" and "Jpg" side by side hold two halves of the same photos
        if os.path.basename(rel).lower() in SPLIT_NAMES:
            rel = os.path.dirname(rel) or "."
        for entry in entries:
            if entry.name.startswith((".", "$")) or entry.name == "System Volume Information":
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
                continue
            stem, ext = os.path.splitext(entry.name)
            ext = ext.lower()
            if ext in RAW_EXT or ext in JPG_EXT:
                stat = entry.stat()
                groups.setdefault((rel.lower(), stem.upper()), []).append(
                    File(entry.path, entry.name, stat.st_size, stat.st_mtime)
                )
            elif ext in OTHER_EXT:
                other[ext] = other.get(ext, 0) + 1
    photos = []
    for (rel, _), files in sorted(groups.items()):
        files.sort(key=lambda f: os.path.splitext(f.name)[1].lower() not in RAW_EXT)
        photos.append(Photo(len(photos), os.path.splitext(files[0].name)[0], rel, files))
    return photos, other


def list_library(root: str) -> tuple[list[dict], set[str]]:
    """Folders under the photo library (newest first), and every photo already in it."""
    folders: list[dict] = []
    known: set[str] = set()
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        split = False
        try:
            entries = list(os.scandir(folder))
            modified = os.stat(folder).st_mtime
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in SPLIT_NAMES:
                        split = True
                    if depth < 6 and not entry.name.startswith((".", "$")):
                        stack.append((entry.path, depth + 1))
                elif os.path.splitext(entry.name)[1].lower() in RAW_EXT | JPG_EXT:
                    known.add(f"{entry.name.upper()}|{entry.stat().st_size}")
            except OSError:
                continue
        if depth and os.path.basename(folder).lower() not in SPLIT_NAMES:
            folders.append({"path": folder, "rel": os.path.relpath(folder, root), "split": split, "at": modified})
    folders.sort(key=lambda f: -f["at"])
    return folders, known


class Source:
    """One opened card or folder."""

    def __init__(self, gen: int, root: str, label: str, store: Store, staging: str, library: str, bus: Bus):
        self.gen = gen
        self.root = root
        self.label = label
        self.store = store
        self.bus = bus
        self.closed = False
        self.at = 0  # the photo on screen, so background reading starts near it
        self.photos, self.other = scan(root)

        marks = store.marks()
        self.marks = {p.id: marks[p.key] for p in self.photos if p.key in marks}
        done = store.imported()
        inside_library = os.path.normcase(root).startswith(os.path.normcase(library)) if library else False
        if library and os.path.isdir(library) and not inside_library:
            done |= list_library(library)[1]
        self.imported = {p.id for p in self.photos if p.key in done}

        self._previews: OrderedDict[int, tuple[bytes, int]] = OrderedDict()
        self._preview_bytes = 0
        self._cache_lock = threading.Lock()
        self.indexed: list[dict] = []  # grows as thumbnails are read
        self._todo = bytearray(len(self.photos))  # chosen photos whose preview is still to be read
        self._wake = threading.Event()
        chosen = set(json.loads(store.get("chosen") or "[]"))
        self.chosen = [p.id for p in self.photos if p.key in chosen]

        self._staging = staging
        self._stage_queue: queue.Queue[int | None] = queue.Queue()
        self._copy_lock = threading.Lock()
        self.job: ImportJob | None = None
        self._clean_staging()

        threading.Thread(target=self._index_loop, daemon=True).start()
        threading.Thread(target=self._stage_loop, daemon=True).start()
        for pid, mark in self.marks.items():
            if mark == "yes" and pid not in self.imported:
                self._stage_queue.put(pid)

    def close(self) -> None:
        self.closed = True
        self._wake.set()
        self._stage_queue.put(None)

    def choose(self, pids: list[int]) -> None:
        """The photos to go through. Only their previews are read ahead."""
        todo = bytearray(len(self.photos))
        for pid in pids:
            todo[pid] = 1
        self.chosen, self._todo = pids, todo
        self.at = pids[0] if pids else 0
        self.store.set("chosen", json.dumps([self.photos[i].key for i in pids]))
        self._wake.set()

    # Reading ----------------------------------------------------------------

    def info(self, photo: Photo, fh=None) -> formats.Info:
        if photo.info is None:
            with contextlib.ExitStack() as stack:
                if fh is None:
                    fh = stack.enter_context(_open(photo.main.path, os.O_RANDOM))
                self.bus.charge(min(formats.HEAD_BYTES, photo.main.size))
                try:
                    photo.info = formats.parse(fh, photo.main.size, os.path.splitext(photo.main.name)[1])
                except (ValueError, KeyError, IndexError, TypeError, formats.struct.error):
                    # Not laid out as expected. A JPG still opens as a whole file.
                    photo.info = formats.Info(full=None if photo.raw else (0, photo.main.size))
        return photo.info

    def _range(self, fh, span: tuple[int, int]) -> bytes:
        self.bus.charge(span[1])
        fh.seek(span[0])
        return _read_exact(fh, span[1])

    def preview(self, pid: int) -> tuple[bytes, int]:
        """A JPEG about 1600 pixels wide, and the orientation to show it in."""
        with self._cache_lock:
            hit = self._previews.get(pid)
            if hit:
                self._previews.move_to_end(pid)
                return hit
        photo = self.photos[pid]
        with _open(photo.main.path, os.O_RANDOM) as fh:
            info = self.info(photo, fh)
            if info.preview:
                result = (self._range(fh, info.preview), info.preview_orientation)
            elif info.full:
                result = (_shrink(self._range(fh, info.full)), info.full_orientation)
            else:
                raise ValueError(f"{photo.main.name} has no picture inside that can be shown")
        with self._cache_lock:
            if pid not in self._previews:
                self._previews[pid] = result
                self._preview_bytes += len(result[0])
                while self._preview_bytes > PREVIEW_CACHE_BYTES:
                    _, (old, _) = self._previews.popitem(last=False)
                    self._preview_bytes -= len(old)
        return result

    def full(self, pid: int) -> tuple[bytes, int]:
        photo = self.photos[pid]
        with _open(photo.main.path, os.O_RANDOM) as fh:
            info = self.info(photo, fh)
            if info.full and not (info.soft and photo.jpg):
                return self._range(fh, info.full), info.full_orientation
        if not photo.jpg:
            raise ValueError(f"{photo.main.name} has no full-size picture inside")
        with _open(photo.jpg.path, os.O_SEQUENTIAL) as fh:
            return self._range(fh, (0, photo.jpg.size)), 1

    def raw_file(self, pid: int, check) -> bytes:
        """The whole RAW. check() stops the reading once nobody waits for it."""
        photo = self.photos[pid]
        if not photo.raw:
            raise ValueError("This photo has no RAW file")
        check()
        staged = os.path.join(self._stage_dir(photo), photo.main.name)
        if os.path.exists(staged):
            with _open(staged, os.O_SEQUENTIAL) as fh:
                return _read_exact(fh, photo.main.size)
        chunks = []
        with _open(photo.main.path, os.O_SEQUENTIAL) as fh:
            while chunk := fh.read(CHUNK):
                self.bus.charge(len(chunk))
                chunks.append(chunk)
                check()
        return b"".join(chunks)

    # Background reading -----------------------------------------------------

    def _index_loop(self) -> None:
        """The chosen photos first, then the other thumbnails, nearest to the viewer first."""
        heads = bytearray(b"\1") * len(self.photos)
        while not self.closed:
            todo = self._todo
            pid = self._nearest(todo) if self._preview_bytes < PREVIEW_CACHE_BYTES * 0.9 else None
            chosen = pid is not None
            if pid is None:
                pid = self._nearest(heads)
            if pid is None:
                self._wake.wait()
                self._wake.clear()
                continue
            self.bus.yield_to_viewer(0.25)
            if self.closed:
                return
            if heads[pid]:
                heads[pid] = 0
                self._read_head(pid)
            if chosen:
                todo[pid] = 0
                with contextlib.suppress(OSError, ValueError):
                    self.preview(pid)

    def _make_thumb(self, photo: Photo, info: formats.Info) -> bytes | None:
        """For photos without a thumbnail inside, such as JPGs that were edited."""
        span, orientation = info.full, info.full_orientation
        if info.preview:
            span, orientation = info.preview, info.preview_orientation
        if not span:
            return None
        with _open(photo.main.path, os.O_RANDOM) as fh:
            return _small(self._range(fh, span), orientation)

    def _read_head(self, pid: int) -> None:
        photo = self.photos[pid]
        entry = {"id": pid}
        try:
            info = self.info(photo)
            entry |= {"exif": info.exif, "orient": info.orientation, "size": info.size}
            entry["soft"] = info.soft and not photo.jpg
            entry["thumb"] = _thumb(info) or self._make_thumb(photo, info)
        except OSError:
            pass  # the viewer reports a missing card when it hits one itself
        self.indexed.append(entry)

    def _nearest(self, todo: bytearray) -> int | None:
        at = min(self.at, len(todo))
        pid = todo.find(1, at)
        if pid < 0:
            pid = todo.rfind(1, 0, at)
        return pid if pid >= 0 else None

    # Marks ------------------------------------------------------------------

    def set_mark(self, pid: int, mark: str | None) -> None:
        photo = self.photos[pid]
        if mark:
            self.marks[pid] = mark
        else:
            self.marks.pop(pid, None)
        self.store.set_mark(photo.key, mark)
        self._stage_queue.put(pid)

    # Copying "yes" photos ahead of time -------------------------------------

    def _stage_dir(self, photo: Photo) -> str:
        return os.path.join(self._staging, hashlib.sha1(photo.key.encode()).hexdigest()[:20])

    def _clean_staging(self) -> None:
        wanted = {
            os.path.basename(self._stage_dir(p))
            for p in self.photos
            if self.marks.get(p.id) == "yes" and p.id not in self.imported
        }
        for name in os.listdir(self._staging):
            if name not in wanted:
                shutil.rmtree(os.path.join(self._staging, name), ignore_errors=True)

    def _stage_loop(self) -> None:
        while (pid := self._stage_queue.get()) is not None:
            if self.closed:
                return
            photo = self.photos[pid]
            folder = self._stage_dir(photo)
            with self._copy_lock:
                if self.job and self.job.state == "running":
                    continue  # the import copies whatever is not here yet
                if self.marks.get(pid) != "yes" or pid in self.imported:
                    shutil.rmtree(folder, ignore_errors=True)
                    continue
                if shutil.disk_usage(self._staging).free < STAGING_MIN_FREE:
                    continue

                def pause(_n: int) -> None:
                    if self.closed or self.marks.get(pid) != "yes":
                        raise Cancelled
                    if not (self.job and self.job.state == "running"):
                        self.bus.yield_to_viewer(1.0)

                try:
                    os.makedirs(folder, exist_ok=True)
                    for f in photo.files:
                        target = os.path.join(folder, f.name)
                        if not os.path.exists(target):
                            self._copy(f, f.path, target, pause)
                except (OSError, Cancelled):
                    # Harmless: the import copies this photo from the card instead.
                    if self.marks.get(pid) != "yes":
                        shutil.rmtree(folder, ignore_errors=True)

    def _copy(self, f: File, source: str, target: str, on_chunk) -> None:
        """Copy under a temporary name, so a half-written photo never looks finished."""
        part = target + ".part"
        try:
            with _open(source, os.O_SEQUENTIAL) as src, open(part, "wb", buffering=0) as dst:
                copied = 0
                while chunk := src.read(CHUNK):
                    if source == f.path:
                        self.bus.charge(len(chunk))
                    dst.write(chunk)
                    copied += len(chunk)
                    on_chunk(len(chunk))
                os.fsync(dst.fileno())
            if copied != f.size:
                raise OSError(f"only {copied} of {f.size} bytes could be read")
            os.utime(part, (f.mtime, f.mtime))
            os.replace(part, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(part)
            raise

    # Import -----------------------------------------------------------------

    def start_import(self, ids: list[int], dest: str, split: bool) -> ImportJob:
        if self.job and self.job.state == "running":
            raise ValueError("An import is already running")
        photos = [self.photos[i] for i in ids]
        need = sum(p.bytes for p in photos)
        os.makedirs(dest, exist_ok=True)
        free = shutil.disk_usage(dest).free
        if free < need + 200 * 1024 * 1024:
            raise ValueError(f"Not enough space: {need / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free")
        self.job = ImportJob(dest=dest, total_photos=len(photos), total_bytes=need)
        threading.Thread(target=self._run_import, args=(self.job, photos, split)).start()
        return self.job

    def _run_import(self, job: ImportJob, photos: list[Photo], split: bool) -> None:
        try:
            with self._copy_lock:
                for photo in photos:
                    if job.cancel:
                        break
                    job.current = photo.stem
                    before = job.done_bytes
                    try:
                        self._import_photo(job, photo, split)
                    except Cancelled:
                        break
                    except OSError as err:
                        if not os.path.isdir(self.root):
                            job.message = "The card was removed. Put it back and import again to get the rest."
                            break
                        job.errors.append({"name": photo.stem, "message": err.strerror or str(err)})
                    job.done_bytes = before + photo.bytes
            job.state = "cancelled" if job.cancel else "failed" if job.message else "done"
        except Exception as err:  # never leave the window waiting on a dead import
            job.message = f"The import stopped: {err}"
            job.state = "failed"

    def _import_photo(self, job: ImportJob, photo: Photo, split: bool) -> None:
        def folder_for(f: File) -> str:
            if not split:
                return job.dest
            is_raw = os.path.splitext(f.name)[1].lower() in RAW_EXT
            return os.path.join(job.dest, "Raw" if is_raw else "Jpg")

        def tick(n: int) -> None:
            if job.cancel:
                raise Cancelled
            job.done_bytes += n

        # Cameras start again at 0001, so the same name can be a different photo.
        # Both halves of a pair always get the same new name.
        suffix = ""
        for n in range(2, 1000):
            targets = [
                os.path.join(folder_for(f), "{0}{2}{1}".format(*os.path.splitext(f.name), suffix)) for f in photo.files
            ]
            if all(not os.path.exists(t) or os.path.getsize(t) == f.size for t, f in zip(targets, photo.files)):
                break
            suffix = f"_{n}"

        staged = self._stage_dir(photo)
        copied = False
        for f, target in zip(photo.files, targets):
            if os.path.exists(target):
                continue  # already there from an earlier import
            os.makedirs(os.path.dirname(target), exist_ok=True)
            ready = os.path.join(staged, f.name)
            if os.path.exists(ready) and os.path.getsize(ready) == f.size:
                try:
                    os.rename(ready, target)
                    tick(f.size)
                except FileExistsError:
                    raise
                except OSError:  # a different drive
                    self._copy(f, ready, target, tick)
            else:
                self._copy(f, f.path, target, tick)
            copied = True
        shutil.rmtree(staged, ignore_errors=True)
        self.store.add_imported(photo.key, job.dest)
        self.imported.add(photo.id)
        job.imported.append(photo.id)
        if copied:
            job.added += 1
        else:
            job.skipped += 1


@dataclass
class ImportJob:
    dest: str
    total_photos: int
    total_bytes: int
    done_bytes: int = 0
    added: int = 0
    skipped: int = 0
    current: str = ""
    message: str = ""
    state: str = "running"
    cancel: bool = False
    started: float = field(default_factory=time.monotonic)
    errors: list[dict] = field(default_factory=list)
    imported: list[int] = field(default_factory=list)

    def view(self) -> dict:
        elapsed = time.monotonic() - self.started
        left = None
        if self.done_bytes and elapsed > 1:
            left = elapsed * (self.total_bytes - self.done_bytes) / self.done_bytes
        return {
            "state": self.state,
            "dest": self.dest,
            "totalPhotos": self.total_photos,
            "totalBytes": self.total_bytes,
            "doneBytes": min(self.done_bytes, self.total_bytes),
            "added": self.added,
            "skipped": self.skipped,
            "current": self.current,
            "message": self.message,
            "secondsLeft": left,
            "errors": self.errors,
            "imported": self.imported,
        }


# --- Small pictures ------------------------------------------------------------


def _shrink(jpeg: bytes) -> bytes:
    """For JPGs with no preview inside (phone photos, exports)."""
    im = Image.open(io.BytesIO(jpeg))
    im.draft("RGB", (1500, 1000))
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((1800, 1800))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=88)
    return out.getvalue()


_TURN = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _thumb(info: formats.Info) -> bytes | None:
    """The camera's thumbnail, turned the right way up and without its black bars."""
    if not info.thumb:
        return None
    try:
        im = Image.open(io.BytesIO(info.thumb)).convert("RGB")
        if im.size == (160, 120) and info.size and info.size[0] * 2 == info.size[1] * 3:
            im = im.crop((0, 7, 160, 113))
        return _save_small(im, info.orientation)
    except (OSError, ValueError):
        return None


def _small(jpeg: bytes, orientation: int) -> bytes | None:
    try:
        im = Image.open(io.BytesIO(jpeg))
        im.draft("RGB", (480, 480))
        return _save_small(im.convert("RGB"), orientation)
    except (OSError, ValueError):
        return None


def _save_small(im: Image.Image, orientation: int) -> bytes:
    if orientation in _TURN:
        im = im.transpose(_TURN[orientation])
    im.thumbnail((240, 240))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()
