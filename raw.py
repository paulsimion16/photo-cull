"""Develop a RAW at full size with the codec Windows already has.

The codec (Microsoft Raw Image Extension) is reached through .NET, so a hidden
PowerShell process stays open and answers one photo at a time: the file's bytes
go in, plain pixels come back.
"""
from __future__ import annotations

import base64
import collections
import contextlib
import ctypes
import io
import queue
import struct
import subprocess
import threading
from typing import NamedTuple

from PIL import Image

SLOWEST = 40  # seconds one photo may take before the decoder is given up on
QUICK = 2400  # pixels along the long side of the quick version
KEEP = 3  # developed photos to hold on to: the one on screen and the next two
BMP_HEADER = 54

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationCore, WindowsBase
$in = New-Object IO.BinaryReader([Console]::OpenStandardInput())
$out = New-Object IO.BinaryWriter([Console]::OpenStandardOutput())
$fmt = [Windows.Media.PixelFormats]::Bgr24
$pixels = New-Object byte[] 0
while ($true) {
  try { $size = $in.ReadInt32() } catch { break }
  $data = $in.ReadBytes($size)
  try {
    $ms = New-Object IO.MemoryStream(,$data)
    $dec = [Windows.Media.Imaging.BitmapDecoder]::Create($ms, 'PreservePixelFormat, IgnoreColorProfile', 'None')
    $src = New-Object Windows.Media.Imaging.FormatConvertedBitmap($dec.Frames[0], $fmt, $null, 0)
    $w = $src.PixelWidth; $h = $src.PixelHeight
    $stride = ($w * 3 + 3) -band -bnot 3
    if ($pixels.Length -ne $stride * $h) { $pixels = New-Object byte[] ($stride * $h) }
    $src.CopyPixels($pixels, $stride, 0)
    $out.Write([int32]$w); $out.Write([int32]$h)
    $out.Write($pixels, 0, $pixels.Length)
  } catch {
    $err = $_.Exception
    while ($err.InnerException) { $err = $err.InnerException }
    $msg = [Text.Encoding]::UTF8.GetBytes($err.Message)
    $out.Write([int32]0); $out.Write([int32]$msg.Length)
    $out.Write($msg, 0, $msg.Length)
  }
  $out.Flush()
  # A decoded RAW is a few hundred MB that .NET would otherwise let pile up.
  $data = $ms = $dec = $src = $null
  [GC]::Collect(); [GC]::WaitForPendingFinalizers()
}
"""


class RawError(Exception):
    pass


class Gone(Exception):
    """The window moved on to another photo, so this one is no longer needed."""


class Developed(NamedTuple):
    bmp: bytearray  # full size
    width: int
    height: int

    def quick(self) -> bytes:
        """A smaller copy, which reaches the screen much sooner than 24 million pixels."""
        stride = self.width * 3 + 3 & ~3
        size = (self.width, self.height)
        im = Image.frombuffer("RGB", size, memoryview(self.bmp)[BMP_HEADER:], "raw", "BGR", stride, 1)
        im.thumbnail((QUICK, QUICK), Image.BILINEAR, reducing_gap=1.0)
        out = io.BytesIO()
        im.save(out, "BMP")
        return out.getvalue()


def run_at_full_speed(process: int) -> None:
    """Windows saves power on programs without a window by running them about four
    times slower. This takes one process, given by its handle, out of that."""

    class PowerThrottling(ctypes.Structure):
        _fields_ = [("version", ctypes.c_ulong), ("control", ctypes.c_ulong), ("state", ctypes.c_ulong)]

    execution_speed, process_power_throttling = 1, 4
    off = PowerThrottling(1, execution_speed, 0)
    with contextlib.suppress(OSError, AttributeError):  # Windows before 10 (1709) has no such setting
        ctypes.windll.kernel32.SetProcessInformation(
            ctypes.c_void_p(process), process_power_throttling, ctypes.byref(off), ctypes.sizeof(off)
        )


class _Worker:
    def __init__(self):
        encoded = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode()
        self.proc = subprocess.Popen(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        run_at_full_speed(int(self.proc._handle))

    def develop(self, data: bytes) -> Developed:
        late = threading.Timer(SLOWEST, self.proc.kill)  # the read below then ends at once
        late.start()
        try:
            self.proc.stdin.write(struct.pack("<i", len(data)))
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
            width, height = struct.unpack("<ii", self._read(8))
            if not width:
                raise RawError(self._read(height).decode("utf-8", "replace") or "This RAW could not be opened")
            body = (width * 3 + 3 & ~3) * height
            bmp = bytearray(BMP_HEADER + body)
            # A negative height means the rows run from top to bottom.
            struct.pack_into(
                "<2sIHHIIiiHHIIiiII", bmp, 0,
                b"BM", len(bmp), 0, 0, BMP_HEADER, 40, width, -height, 1, 24, 0, body, 0, 0, 0, 0,
            )  # fmt: skip
            self._read_into(memoryview(bmp)[BMP_HEADER:])
            return Developed(bmp, width, height)
        finally:
            late.cancel()

    def _read(self, n: int) -> bytes:
        data = bytearray(n)
        self._read_into(memoryview(data))
        return bytes(data)

    def _read_into(self, view: memoryview) -> None:
        while view:
            n = self.proc.stdout.readinto(view)
            if not n:
                raise RawError("Developing this RAW took too long, or the decoder stopped")
            view = view[n:]

    def close(self):
        self.proc.kill()


def _wait(lock: threading.Lock, check) -> None:
    while not lock.acquire(timeout=0.05):
        check()


class RawPool:
    """Two decoders: the photo on screen, and the next one.

    What they made last is kept, so the full quality of a photo whose quick version
    is on screen does not have to be read and developed again.
    """

    def __init__(self, size: int = 2):
        self._kept: collections.OrderedDict[object, Developed] = collections.OrderedDict()
        self._busy: dict[object, threading.Lock] = {}
        self._reading = threading.Lock()  # one file at a time: two at once would both be late
        self._idle: queue.LifoQueue[_Worker | None] = queue.LifoQueue()
        self._all: list[_Worker] = []
        self._lock = threading.Lock()
        for _ in range(size):
            self._idle.put(None)  # started on first use

    def _start(self) -> _Worker:
        worker = _Worker()
        with self._lock:
            self._all.append(worker)
        return worker

    def warm_up(self) -> None:
        """Start one decoder ahead of time, so the first RAW doesn't wait for it."""
        worker = self._idle.get()
        try:
            if worker is None:
                worker = self._start()
        except OSError:
            pass  # develop() tries again and reports it
        finally:
            self._idle.put(worker)

    def photo(self, key, read, check) -> Developed:
        """The developed photo `key`. read() gives the bytes of its RAW file.

        check() raises Gone when nobody is waiting for this photo any more.
        """
        with self._lock:
            busy = self._busy.setdefault(key, threading.Lock())
        _wait(busy, check)  # when the quick version of this photo is on its way
        try:
            with self._lock:
                if done := self._kept.get(key):
                    return done
            _wait(self._reading, check)
            try:
                data = read()
            finally:
                self._reading.release()
            done = self._develop(data, check)
            with self._lock:
                self._kept[key] = done
                while len(self._kept) > KEEP:
                    self._kept.popitem(last=False)
            return done
        finally:
            busy.release()

    def forget(self) -> None:
        """Another card was opened."""
        with self._lock:
            self._kept.clear()
            self._busy.clear()

    def _develop(self, data: bytes, check) -> Developed:
        while True:
            check()
            try:
                worker = self._idle.get(timeout=0.05)
                break
            except queue.Empty:
                continue
        try:
            check()
            if worker is None or worker.proc.poll() is not None:
                worker = self._start()
            return worker.develop(data)
        except OSError as err:
            raise RawError("The RAW decoder stopped") from err
        finally:
            self._idle.put(worker)

    def close(self):
        with self._lock:
            for worker in self._all:
                worker.close()
