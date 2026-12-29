# Photo Cull

An app for going through the photos on an SD card. You press yes, maybe or no on each one, and at the end it
imports all the yes photos into a folder. It runs on Windows, and there is an iPhone version that works without
internet.

![Marking a photo](docs/desktop.png)

## Why I made it

I shoot RAW, and picking the good photos after a day out took way too long. Lightroom was slow at it, and the
other apps I found were either complicated or cost money. I only wanted to see the photo, press a key and go
to the next one, so I made my own.

Being fast was the most important thing. After that came working with all my cameras, which are a Canon, a Fuji
and a Nikon.

## What it can do

- pick a whole day from the card, a range of photos, or single ones
- open RAW files from Canon (CR3, CR2), Fuji (RAF) and Nikon (NEF), and JPGs
- zoom in to full size with a double-click, the mouse wheel or a pinch
- develop the actual RAW when you want to see it, not only the camera's JPEG
- treat a RAW and its JPG as one photo
- import into a new folder or one you already have

It never changes anything on the card, and it remembers what you marked if you close it halfway.

![Choosing photos by day](docs/choose.png)

![Importing](docs/import.png)

(The landscapes are generated, I didn't want to put my own photos here.)

## Running it

You need Python 3 (I use 3.13) and Chrome or Edge. To see the RAWs you also need the free
[Raw Image Extension](https://apps.microsoft.com/detail/9nctdw2w1bh8) from the Microsoft Store.

```
pip install -r requirements.txt
python photocull.pyw
```

If there is a card in the PC it opens by itself.

| Key | |
|---|---|
| Y / N / M | yes, no, maybe |
| ← → | previous, next |
| R | show the RAW |
| F | full quality RAW |
| U | remove the mark |
| Ctrl+Z | undo |

## On the iPhone

<img src="docs/phone.png" width="240" align="right" alt="The iPhone version">

Open https://paulsimion16.github.io/photo-cull/ in Safari, tap Share, then Add to Home Screen. Open it once from
the Home Screen and after that it doesn't need internet anymore. The photos stay on your phone, nothing gets
uploaded.

Pick one day and not the whole card, because iOS first copies everything you select. If the card doesn't show up
properly, copy the photos to the phone with the Files app and open that folder instead. It shows the JPEG that is
inside the RAW, it can't develop the RAW. Saving goes through the Share menu, about 300 MB at a time.

So far I only tested this version in Chrome with a phone-sized screen, not on a real iPhone.

<br clear="right">

## How it's so fast

A Canon RAW is around 30 MB, but there is already a small preview and a full-size JPEG near the start of the
file. The app finds where they are and reads only that part. It also loads the next few photos while you look at
the current one, and drops the ones you skipped.

The RAWs were the hard part. Windows can decode them, but it took 3.6 seconds per photo when it should take 0.9.
It turned out that Windows slows down programs that have no window to save power, and my decoder runs hidden in
the background. Turning that off for the app fixed it.

Photos you mark yes are already being copied while you keep going, so there isn't much left to do when you press
Import.

On my laptop (i5-1335U), with the card speed limited to 60 MB/s:

| | |
|---|---|
| next photo | 3 to 19 ms |
| first RAW | 1.5 to 2.7 s |
| next RAW, if you look at each for 1.5 s | already loaded |

## The files

- `photocull.pyw` starts the app and the small local server behind it
- `library.py` reads the card, keeps the marks and does the import
- `formats.py` finds the pictures inside the RAW files
- `raw.py` develops the RAWs
- `web/` is the window, `phone/` is the iPhone version
- `python -m unittest discover tests` runs the tests

I tested it with photos from a Canon EOS R50, a Fuji X-H1 and a Nikon D7000.
