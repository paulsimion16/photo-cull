# Photo Cull

Go through an SD card full of RAW photos as fast as you can press a key, and import only the good ones.

Importing a whole card into an editor just to throw most of it away is slow. Photo Cull reads the card
directly: one key marks a photo **yes**, **maybe** or **no**, and at the end all yes photos go into a new or
existing folder. There is an app for Windows, and one for the iPhone that works without internet.

![Marking a photo in the Windows app](docs/desktop.png)

## What it does

- Opens a card by itself and lets you choose whole days, a range or single photos
- Shows Canon (CR3, CR2), Fuji (RAF) and Nikon (NEF) RAWs, and JPGs
- Zooms to full size with a double-click, the wheel or a pinch
- Develops the RAW itself on request: a quick version first, all pixels with one more key
- Counts a RAW and its JPG as one photo, and imports them together
- Only ever reads the card, and remembers your marks so you can carry on later

| Choosing photos | Importing |
|---|---|
| ![Choosing photos by day](docs/choose.png) | ![Importing into a folder](docs/import.png) |

The landscapes in the screenshots are generated.

## How fast

Measured on a laptop with an Intel i5-1335U, reading at the speed of a slow card:

| | Card speed | Time |
|---|---|---|
| Opening a folder with 3,661 photos | 25 MB/s | about 0.3 s |
| Going to the next photo, 0.5 s on each | 60 MB/s | 3 to 19 ms |
| First RAW (Canon, 24 megapixels) | 60 MB/s | 1.5 to 2.7 s |
| Next RAW, 1.5 s on each | 60 MB/s | already there |

## How it works

**Reading as little as possible.** A CR3 file is about 30 MB, but its first few megabytes already hold a
1620x1080 preview and a full-size JPEG. `formats.py` walks the structure of each format (ISO boxes for CR3,
TIFF for CR2 and NEF, a header of its own for RAF) and reads only those byte ranges.

**The photo on screen comes first.** The window asks for the current photo, then for the ones you are about
to reach. Work for photos you have already passed is dropped, so skipping ahead does not build up a queue.

**Developing RAWs.** The Windows RAW codec runs in hidden helper processes. To save power, Windows ran them
about four times slower than a normal program (3.6 s instead of 0.9 s per photo), so the app opts them out of
that. The next two RAWs are developed ahead, and the last three stay in memory for full quality.

**Importing while you sort.** Photos marked yes are copied ahead in the background, so most of the import is
done by the time you press Import. A photo gets its final name only once it is completely copied, and an
existing photo is never overwritten.

**The iPhone app** is one HTML file without dependencies. It reads the same RAW formats in JavaScript, keeps
itself on the phone with a service worker, and saves photos through the Share menu.

## Run it on Windows

You need Python 3 (tested with 3.13), Chrome or Edge, and for the RAW view the free
[Raw Image Extension](https://apps.microsoft.com/detail/9nctdw2w1bh8) from the Microsoft Store.

```
pip install -r requirements.txt
python photocull.pyw
```

Put a card in and it opens by itself, or open any folder.

| Key | Does |
|---|---|
| Y or ↑ | Yes, next photo |
| N or ↓ | No, next photo |
| M | Maybe, next photo |
| ← → | Previous / next (hold to scrub) |
| Double-click, wheel, pinch | Zoom |
| R | The RAW itself / the camera's JPEG |
| F | Full quality, while looking at a RAW |
| U | Remove the mark |
| Ctrl+Z | Undo the last mark |

## Put it on an iPhone

<img src="docs/phone.png" width="240" align="right" alt="The iPhone app">

1. Open **https://paulsimion16.github.io/photo-cull/** in Safari.
2. Tap Share, then Add to Home Screen.
3. Open it from the Home Screen once. From then on it works without internet.

The photos stay on the phone. Nothing is uploaded.

- iOS copies the photos you select to the phone before the app can see them, so choose a day, not the whole
  card.
- It shows the camera's JPEG from inside the RAW. It does not develop the RAW.
- Photos are saved through the Share menu into any folder, about 300 MB at a time.

<br clear="right">

## Code

| File | Holds |
|---|---|
| `photocull.pyw` | Start-up and the local server behind the window |
| `library.py` | Scanning, reading, marks, copying ahead, import |
| `formats.py` | Finding the pictures inside CR3, CR2, RAF, NEF and JPG files |
| `raw.py` | Developing a RAW with the Windows codec |
| `web/` | The window: plain JavaScript and canvas |
| `phone/` | The iPhone app |
| `tests/` | `python -m unittest discover tests` |

## Tested with

Photos from a Canon EOS R50, a Fuji X-H1 and a Nikon D7000. The iPhone app has only been tested in Chrome with a
phone-sized touch screen, not on an iPhone yet.
