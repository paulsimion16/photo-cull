"""Run with: python -m unittest discover tests"""
import io
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import formats  # noqa: E402
import library  # noqa: E402
import raw  # noqa: E402


def jpg(colour, pad=0) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (300, 200), colour).save(out, "JPEG")
    return out.getvalue() + os.urandom(pad)


def raf(jpeg: bytes, width: int, height: int) -> bytes:
    """A Fuji RAW as far as this app reads one: header, JPEG, size table, sensor data."""
    table = struct.pack(">I", 2) + struct.pack(">HHHH", 0x100, 4, height + 40, width + 60)
    table += struct.pack(">HHHH", 0x111, 4, height, width)
    start = 148
    header = b"FUJIFILMCCD-RAW 0201FF383501" + b"X-TEST".ljust(32, b"\0") + b"0100" + bytes(20)
    header += struct.pack(">IIII", start, len(jpeg), start + len(jpeg), len(table))
    return header.ljust(start, b"\0") + jpeg + table + b"sensor data" * 50


def fuji_jpg(width, height, turn=1) -> bytes:
    exif = Image.Exif()
    exif[0x112] = turn
    out = io.BytesIO()
    Image.new("RGB", (width, height), "green").save(out, "JPEG", exif=exif)
    return out.getvalue()


def nef(full: bytes, small: bytes, turn: int) -> bytes:
    """A Nikon RAW as far as this app reads one."""

    def ifd(*entries) -> bytes:
        return struct.pack(">H", len(entries)) + b"".join(struct.pack(">HHII", *e) for e in entries) + bytes(4)

    notes = b"Nikon\0\x02\x10\0\0" + b"MM\0*" + struct.pack(">I", 8) + ifd((0x11, 4, 1, 26))
    notes += ifd((0x201, 4, 1, 56), (0x202, 4, 1, len(small)))
    notes = notes.ljust(66, b"\0") + small
    at = {"subs": 200, "exif": 300, "jpeg": 400, "raw": 500, "notes": 600}
    at["full"] = 600 + len(notes)
    parts = {
        0: b"MM\0*" + struct.pack(">I", 8) + ifd((0x112, 3, 1, turn << 16), (0x14A, 4, 2, at["subs"]), (0x8769, 4, 1, at["exif"])),
        at["subs"]: struct.pack(">II", at["jpeg"], at["raw"]),
        at["exif"]: ifd((0x927C, 7, len(notes), at["notes"])),
        at["jpeg"]: ifd((0x201, 4, 1, at["full"]), (0x202, 4, 1, len(full))),
        at["raw"]: ifd((0x100, 4, 1, 4992), (0x101, 4, 1, 3280)),
        at["notes"]: notes,
        at["full"]: full,
    }
    data = b""
    for offset, part in parts.items():
        data = data.ljust(offset, b"\0") + part
    return data


class Raws(unittest.TestCase):
    """The pool of RAW decoders, with the decoder itself left out."""

    def setUp(self):
        self.made = []
        self.pool = raw.RawPool()
        self.pool._develop = self.develop

    def develop(self, data, check):
        time.sleep(0.05)
        self.made.append(data)
        row = bytes([10, 20, 200]) * 3001 + bytes(1)  # BGR, filled up to a multiple of four
        return raw.Developed(bytearray(raw.BMP_HEADER) + row * 2000, 3001, 2000)

    def test_quick_and_full_quality_at_once_develop_one_time(self):
        found = []
        ask = lambda: found.append(self.pool.photo(1, lambda: b"one", lambda: None))
        threads = [threading.Thread(target=ask) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.made, [b"one"])
        self.assertIs(found[0], found[1])

    def test_quick_version(self):
        photo = self.pool.photo(1, lambda: b"one", lambda: None)
        with Image.open(io.BytesIO(photo.quick())) as im:
            self.assertEqual(im.size, (raw.QUICK, 1599))
            self.assertEqual(im.getpixel((1200, 800)), (200, 20, 10))

    def test_only_the_last_few_are_kept(self):
        for key in range(raw.KEEP + 1):
            self.pool.photo(key, lambda: b"photo", lambda: None)
        self.assertEqual(list(self.pool._kept), list(range(1, raw.KEEP + 1)))
        self.pool.forget()
        self.assertFalse(self.pool._kept)

    def test_a_failed_read_does_not_block_the_next(self):
        def broken():
            raise OSError("card gone")

        with self.assertRaises(OSError):
            self.pool.photo(1, broken, lambda: None)
        self.assertEqual(self.pool.photo(1, lambda: b"one", lambda: None).width, 3001)


def listing(root):
    found = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as fh:
                found[os.path.relpath(path, root)] = (fh.read(), os.stat(path).st_mtime)
    return found


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.card = os.path.join(self.tmp, "card", "DCIM")
        self.staging = os.path.join(self.tmp, "staging")
        self.dest = os.path.join(self.tmp, "library", "New shoot")
        os.makedirs(os.path.join(self.card, "100CANON"))
        os.makedirs(self.staging)
        os.makedirs(os.path.join(self.tmp, "library"))
        self.sources = []

    def tearDown(self):
        for s in self.sources:
            s.close()
            s.store._db.close()
        time.sleep(0.05)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, name, data):
        with open(os.path.join(self.card, "100CANON", name), "wb") as fh:
            fh.write(data)

    def open(self, speed=0):
        store = library.Store(os.path.join(self.tmp, "test.db"))
        s = library.Source(1, self.card, "Card", store, self.staging, os.path.join(self.tmp, "library"), library.Bus(speed))
        self.sources.append(s)
        return s

    def finish(self, job):
        end = time.time() + 20
        while job.state == "running" and time.time() < end:
            time.sleep(0.01)
        return job

    def test_pairs_become_one_photo_and_split_into_two_folders(self):
        self.put("IMG_0001.CR3", b"raw one" * 100)
        self.put("IMG_0001.JPG", jpg("red"))
        self.put("IMG_0002.JPG", jpg("blue"))
        self.put("MVI_0003.MP4", b"video")
        before = listing(self.card)
        s = self.open()
        self.assertEqual([p.stem for p in s.photos], ["IMG_0001", "IMG_0002"])
        self.assertEqual(s.other, {".mp4": 1})
        job = self.finish(s.start_import([0, 1], self.dest, True))
        self.assertEqual((job.state, job.added, job.errors), ("done", 2, []))
        self.assertEqual(
            sorted(listing(self.dest)),
            [r"Jpg\IMG_0001.JPG", r"Jpg\IMG_0002.JPG", r"Raw\IMG_0001.CR3"],
        )
        self.assertEqual(listing(self.card), before, "the card must not change")

    def test_same_name_different_photo_keeps_both(self):
        self.put("IMG_0001.CR3", b"new raw")
        self.put("IMG_0001.JPG", jpg("red"))
        os.makedirs(self.dest)
        with open(os.path.join(self.dest, "IMG_0001.CR3"), "wb") as fh:
            fh.write(b"an older photo")
        s = self.open()
        self.finish(s.start_import([0], self.dest, False))
        found = listing(self.dest)
        self.assertEqual(sorted(found), ["IMG_0001.CR3", "IMG_0001_2.CR3", "IMG_0001_2.JPG"])
        self.assertEqual(found["IMG_0001.CR3"][0], b"an older photo")
        self.assertEqual(found["IMG_0001_2.CR3"][0], b"new raw")

    def test_importing_twice_does_not_duplicate(self):
        self.put("IMG_0001.JPG", jpg("red"))
        s = self.open()
        self.finish(s.start_import([0], self.dest, False))
        job = self.finish(s.start_import([0], self.dest, False))
        self.assertEqual((job.added, job.skipped), (0, 1))
        self.assertEqual(list(listing(self.dest)), ["IMG_0001.JPG"])

    def test_stopping_leaves_no_half_photos(self):
        for n in range(6):
            self.put(f"IMG_000{n}.JPG", jpg("red", pad=3_000_000))
        s = self.open(speed=20)
        job = s.start_import(list(range(6)), self.dest, False)
        while job.done_bytes < 4_000_000:
            time.sleep(0.005)
        job.cancel = True
        self.finish(job)
        self.assertEqual(job.state, "cancelled")
        card = {os.path.basename(k): v[0] for k, v in listing(self.card).items()}
        found = listing(self.dest)
        self.assertEqual(len(found), job.added)
        self.assertLess(job.added, 6)
        for name, (data, _) in found.items():
            self.assertEqual(data, card[name])

    def test_card_pulled_out_during_import(self):
        for n in range(6):
            self.put(f"IMG_000{n}.JPG", jpg("red", pad=3_000_000))
        s = self.open()
        s.choose(list(range(6)))
        while len(s.indexed) < 6 or len(s._previews) < 6:
            time.sleep(0.01)
        gone = os.path.join(self.tmp, "pulled")
        real_open, opened = library._open, []

        def pull_card_at_third_photo(path, hint):
            opened.append(path)
            if len(opened) == 3:
                os.rename(os.path.join(self.tmp, "card"), gone)
            return real_open(path, hint)

        with unittest.mock.patch.object(library, "_open", pull_card_at_third_photo):
            job = self.finish(s.start_import(list(range(6)), self.dest, False))
        self.assertEqual(job.added, 2)
        self.assertEqual(job.state, "failed")
        self.assertIn("card was removed", job.message)
        self.assertFalse([n for n in listing(self.dest) if n.endswith(".part")])
        # Back in: the rest arrives, and nothing is copied twice.
        os.rename(gone, os.path.join(self.tmp, "card"))
        job = self.finish(s.start_import(list(range(6)), self.dest, False))
        self.assertEqual((job.state, len(listing(self.dest))), ("done", 6))

    def test_yes_is_copied_ahead_and_dropped_again(self):
        self.put("IMG_0001.JPG", jpg("red"))
        s = self.open()
        s.set_mark(0, "yes")

        def staged():
            return [n for _, _, names in os.walk(self.staging) for n in names]

        end = time.time() + 5
        while staged() != ["IMG_0001.JPG"] and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(staged(), ["IMG_0001.JPG"])
        s.set_mark(0, "no")
        while staged() and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(staged(), [])

    def test_marks_survive_a_restart(self):
        self.put("IMG_0001.JPG", jpg("red"))
        self.open().set_mark(0, "maybe")
        self.assertEqual(self.open().marks, {0: "maybe"})

    def test_broken_file_does_not_stop_the_rest(self):
        self.put("IMG_0001.CR3", b"not a raw at all")
        self.put("IMG_0002.JPG", jpg("blue"))
        s = self.open()
        with self.assertRaises(ValueError):
            s.preview(0)
        self.assertTrue(s.preview(1)[0].startswith(b"\xff\xd8"))

    def test_fuji_with_a_small_jpeg_inside(self):
        inside = fuji_jpg(1920, 1280, turn=6)
        self.put("DSCF0001.RAF", raf(inside, 6240, 4160))
        s = self.open()
        self.assertEqual(s.preview(0), (inside, 1))
        info = s.photos[0].info
        self.assertEqual((info.size, info.orientation, info.soft), ((6240, 4160), 6, True))

    def test_fuji_with_a_full_size_jpeg_inside(self):
        inside = fuji_jpg(6240, 4160)
        self.put("DSCF0001.RAF", raf(inside, 6240, 4160))
        s = self.open()
        self.assertEqual(s.full(0), (inside, 1))
        self.assertFalse(s.photos[0].info.soft)
        with Image.open(io.BytesIO(s.preview(0)[0])) as small:
            self.assertLessEqual(max(small.size), 1800)

    def test_fuji_pair_shows_the_jpg_at_full_size(self):
        big = fuji_jpg(6240, 4160)
        self.put("DSCF0001.RAF", raf(fuji_jpg(1920, 1280), 6240, 4160))
        self.put("DSCF0001.JPG", big)
        s = self.open()
        self.assertEqual(s.full(0), (big, 1))
        job = self.finish(s.start_import([0], self.dest, True))
        self.assertEqual(job.state, "done")
        self.assertEqual(sorted(listing(self.dest)), [r"Jpg\DSCF0001.JPG", r"Raw\DSCF0001.RAF"])

    def test_thumbnail_for_a_jpg_without_one(self):
        self.put("EDIT_0001.JPG", fuji_jpg(3000, 2000))
        self.put("EDIT_0002.JPG", b"not a picture")
        s = self.open()
        end = time.time() + 10
        while len(s.indexed) < 2 and time.time() < end:
            time.sleep(0.02)
        thumbs = {h["id"]: h.get("thumb") for h in s.indexed}
        with Image.open(io.BytesIO(thumbs[0])) as im:
            self.assertEqual(im.size, (240, 160))
        self.assertIsNone(thumbs[1])

    def test_jpg_that_lists_a_copy_it_no_longer_holds(self):
        table = b"II*\0" + struct.pack("<IHHHIII", 8, 1, 0xB002, 7, 32, 26, 0) + bytes(16) + struct.pack("<IIIHH", 0, 5000, 90000, 0, 0)
        whole = jpg("red")
        self.put("IMG_0001.JPG", whole[:2] + b"\xff\xe2" + struct.pack(">H", len(table) + 6) + b"MPF\0" + table + whole[2:])
        s = self.open()
        self.assertTrue(s.preview(0)[0].startswith(b"\xff\xd8"))
        self.assertIsNone(s.photos[0].info.preview)

    def test_nikon(self):
        full, small = fuji_jpg(4928, 3264), fuji_jpg(570, 375)
        self.put("DSC_0001.NEF", nef(full, small, turn=8))
        s = self.open()
        self.assertEqual(s.full(0), (full, 8))
        info = s.photos[0].info
        self.assertEqual((info.size, info.orientation, info.soft, info.thumb), ((4928, 3264), 8, False, small))
        with Image.open(io.BytesIO(library._thumb(info))) as thumb:
            self.assertEqual(thumb.size, (158, 240))  # turned upright

    def test_a_raf_that_is_not_one(self):
        with self.assertRaises(ValueError):
            formats.parse(io.BytesIO(b"nonsense" * 100), 800, ".RAF")

    def test_only_chosen_photos_are_read_ahead_and_remembered(self):
        for n in range(5):
            self.put(f"IMG_000{n}.JPG", jpg("red"))
        s = self.open()
        s.choose([1, 3])
        end = time.time() + 5
        while (len(s.indexed) < 5 or len(s._previews) < 2) and time.time() < end:
            time.sleep(0.01)
        self.assertEqual((len(s.indexed), sorted(s._previews)), (5, [1, 3]))
        self.assertEqual(self.open().chosen, [1, 3])

    def test_reading_a_raw_stops_when_nobody_waits(self):
        self.put("IMG_0001.CR3", bytes(30_000_000))
        s = self.open(speed=20)
        calls = []

        def check():
            calls.append(1)
            if len(calls) > 3:
                raise raw.Gone

        started = time.time()
        with self.assertRaises(raw.Gone):
            s.raw_file(0, check)
        self.assertLess(time.time() - started, 0.8)


if __name__ == "__main__":
    unittest.main()
