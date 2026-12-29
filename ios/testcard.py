"""Makes a small pretend SD card for trying the iPhone app in a simulator: python testcard.py <folder>"""
import io, os, struct, sys, time
from PIL import Image, ImageDraw

root = sys.argv[1]
META = bytes.fromhex("85c0b687820f11e08111f4ce462b6a48")
PREVIEW = bytes.fromhex("eaf42b5e1c984b88b9fbb7dc406e4d16")
COLOURS = ["#c96f4a", "#4a7fc9", "#5aa469", "#8d62b5", "#c9a24a"]


def picture(n, text, size=(1620, 1080)):
    im = Image.new("RGB", size, COLOURS[n % len(COLOURS)])
    draw = ImageDraw.Draw(im)
    draw.polygon([(0, size[1]), (size[0] // 2, size[1] // 3), (size[0], size[1])], fill="#20242c")
    draw.text((60, 40), text, fill="white", font_size=140)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


def box(kind, body):
    return struct.pack(">I", len(body) + 8) + kind + body


def cr3(jpeg, turn):
    """The parts of a Canon RAW that the app reads."""
    tiff = b"II*\0" + struct.pack("<IH", 8, 1) + struct.pack("<HHIHH", 0x112, 3, 1, turn, 0) + bytes(4)
    moov = box(b"moov", box(b"uuid", META + box(b"CMT1", tiff)))
    preview = box(b"PRVW", bytes(4) + struct.pack(">HHHHI", 1, 1620, 1080, 1, len(jpeg)) + jpeg)
    return box(b"ftyp", b"crx \0\0\0\1") + moov + box(b"uuid", PREVIEW + bytes(8) + preview) + box(b"mdat", os.urandom(200_000))


def raf(jpeg):
    head = b"FUJIFILMCCD-RAW ".ljust(84, b"\0") + struct.pack(">II", 160, len(jpeg))
    return head.ljust(160, b"\0") + jpeg + os.urandom(200_000)


def put(folder, name, data, age):
    path = os.path.join(root, "DCIM", folder, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    os.utime(path, (time.time() - age,) * 2)


for n in range(40):
    jpeg, name = picture(n, f"Canon {n}"), f"IMG_{5000 + n}"
    put("100CANON", name + ".CR3", cr3(jpeg, 1), 1000 + n * 60)
    put("100CANON", name + ".JPG", jpeg, 1000 + n * 60)
    put("100CANON", "._" + name + ".CR3", bytes(4096), 1000 + n * 60)
for n in range(12):
    put("221_FUJI", f"DSCF{1900 + n}.RAF", raf(picture(n, f"Fuji {n}")), 9000 + n * 60)
put("100CANON", "IMG_5100.CR3", cr3(picture(1, "turned"), 8), 500)
