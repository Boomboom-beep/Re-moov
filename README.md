# Re-moov

Re-moov repairs MP4 files that are missing their `moov` atom, the index that
tells players how to read the video. Without it, the file won't play, even
though the video data is still there. Re-moov rebuilds the index and saves the
result as a new file. The original is never modified.

The tool is a single Python script: `re-moov.py`.

## Installation

You need Git and Python 3. Clone the repository, then install one of the two requirement sets:

```bash
git clone https://github.com/Boomboom-beep/Re-moov.git
cd Re-moov
```

Choose one:

```bash
pip install -r requirements-cli.txt   # command-line only
pip install -r requirements-gui.txt   # command-line and window mode
```

* **`requirements-cli.txt`** installs `av`, `ffmpeg-python` and `imageio-ffmpeg`. Use it if you only run `--cli`.
* **`requirements-gui.txt`** includes everything in the CLI file and adds `customtkinter` for the window. Use it for the default GUI mode.

`imageio-ffmpeg` is optional if FFmpeg is already installed on your system.
If it is not, it provides a bundled copy.

## Quick start

```bash
python re-moov.py broken.mp4
```

This opens a window (install `requirements-gui.txt` first). Pick the file, and
the recovered video is saved next to the original as `broken_recovered.mp4`.

## Supported Media
* **Video:** H.264 or H.265 (HEVC), using length-prefixed (AVCC/HVCC) or Annex B start codes.
* **Audio:** AAC as ADTS frames or headerless raw AAC (common on phones and cameras), in any interleave.

## How Recovery Works
1. **Extraction:** Video NAL units (as Annex B) and audio frames (as ADTS) are extracted from `mdat`.
   * *Raw AAC:* Frame boundaries are determined using the AAC decoder.
   * *Annex B video + raw AAC:* Audio is located by walking backwards from each following start code.
2. **Ordering & Remuxing:** Each frame's display order is learned by decoding once (preserving B-frame order), then remuxed via stream copy with `faststart` (no re-encoding, avoiding 4 GiB limits) using **PyAV** and **ffmpeg-python**.
3. **Verification:** PyAV decodes the recovered output to verify integrity before finishing.

> **Note:** The input file is never modified. By default, the recovered video is saved next to the original as `INPUT_recovered.mp4`.

## Requirements
* **Python 3**
* **FFmpeg** installed on your system `PATH` (or via `imageio-ffmpeg`, included in both requirement files)
* **Python packages:** install with `requirements-cli.txt` or `requirements-gui.txt` (see Installation)
* **GUI dependencies (window mode only):**
  * `tkinter` is a system package, not a pip package. It is usually included with Python; on Linux install it via your package manager, e.g. `sudo apt install python3-tk` or `sudo pacman -S tk`.
  * `customtkinter` is installed by `requirements-gui.txt`.

## Usage

### GUI Mode (Default)
Opens a window to select and recover a file, then opens the result in your default media player (pass `--no-open` to disable auto-opening):
```bash
python re-moov.py [INPUT.mp4] [--reference GOOD_VIDEO] [--no-open]
```

### CLI Mode
Run directly in the terminal without a GUI:
```bash
python re-moov.py --cli INPUT.mp4 [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--open]
```

#### Options
* `-o, --output`: Custom output path (defaults to `INPUT_recovered.mp4`).
* `--reference`: Path to a working video from the same camera or app (MP4, MKV, TS, raw `.h264`/`.h265`, or another recovered file). Needed when codec headers (`SPS`/`PPS`/`VPS`) were lost with the `moov` atom or to confirm raw AAC sample rates.
* `--codec`: Force `h264` or `hevc` if automatic codec detection guesses wrong.
* `--audio-rate`: Manually set raw AAC sample rate in Hz (e.g., `48000`, `44100`) if it cannot be inferred from the reference file or video frame rate.
* `--fps`: Override the detected video frame rate.
* `--no-open`: Don't open the recovered file automatically (GUI mode only).
* `--open`: Open the recovered file in your default media player once finished (CLI mode).

### Linux Desktop Integration
Adds an **"Open with > Recover MP4 (no moov)"** context menu entry to your file manager:
```bash
python re-moov.py --install-desktop
```

## License
MIT
