# Re-moov

**Re-moov** repairs MP4 files that are missing their `moov` atom—the index that tells media players how to read the video. Without it, the file won't play, even though the underlying video data is still intact.

Re-moov rebuilds the index and saves the result as a new file without ever modifying the original. The entire tool is contained in a single Python script: `re-moov.py`.

---

## Installation

You need **Git** and **Python 3** installed. Clone the repository and install the required Python packages:

```bash
git clone https://github.com/Boomboom-beep/Re-moov.git
cd Re-moov
pip install av ffmpeg-python imageio-ffmpeg customtkinter pillow tkinterdnd2
```

* `imageio-ffmpeg` is optional if `ffmpeg` is already available on your system `PATH`. If it is not, this package provides a bundled copy.
* `customtkinter`, `pillow`, and `tkinterdnd2` are optional—they enable the modern themed GUI, app logo, and drag-and-drop support. Without them, Re-moov falls back to plain Tk or `--cli` mode.

---

## Quick Start

```bash
python re-moov.py broken.mp4
```

This opens a window and starts recovering `broken.mp4` automatically. You can also run `python re-moov.py` with no arguments to browse for or drag-and-drop a file.

By default, the recovered video is saved next to the original as `broken_recovered.mp4`.

---

## Supported Media

* **Video:** H.264 or H.265 (HEVC), using length-prefixed (`AVCC`/`HVCC`) or Annex B start codes.
* **Audio:** AAC as ADTS frames or headerless raw AAC (common on phones and cameras), in any interleave.

---

## How Recovery Works

1. **Classification & Extraction:** Re-moov inspects `mdat` to detect the video codec, framing format, and audio layout, then extracts video NAL units (as Annex B) and audio frames (as ADTS).
   * **Raw AAC:** Frame boundaries are determined using the AAC decoder as a syntax oracle.
   * **Annex B video + raw AAC:** Audio is located by walking backwards from each following start code.
   * **Stray chunks:** Short non-media chunks (such as 4-byte `tmcd` timecode samples) are automatically skipped.
2. **Ordering & Remuxing:** Each frame's display order is learned by decoding once (preserving B-frame order), then remuxed via stream copy with `faststart` (no re-encoding, avoiding 4 GiB limits) using PyAV and `ffmpeg-python`.
3. **Verification:** PyAV decodes the recovered output to verify integrity before finishing.

> **Note:** The input file is never modified. By default, the recovered video is saved next to the original as `INPUT_recovered.mp4`.

---

## Requirements

* **Python 3**
* **FFmpeg** installed on your system `PATH` (or via `imageio-ffmpeg`)
* **Core Python packages:**
  ```bash
  pip install av ffmpeg-python imageio-ffmpeg
  ```
* **GUI dependencies (optional, for window mode):**
  * `tkinter` (usually included with Python; on Linux, install via your package manager, e.g., `sudo apt install python3-tk` or `sudo pacman -S tk`)
  * `customtkinter`, `pillow`, and `tkinterdnd2` (for the themed window, logo, drag-and-drop, and automatic dark/light mode via `darkdetect`):
    ```bash
    pip install customtkinter pillow tkinterdnd2
    ```

---

## Usage

### GUI Mode (Default)
Opens a window to select, drag-and-drop, and recover a file, then opens the result in your default media player (pass `--no-open` to disable auto-opening):

```bash
python re-moov.py [INPUT.mp4] [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--no-open]
```

> Passing `-o`, `--codec`, `--audio-rate`, or `--fps` in GUI mode pre-fills the **Advanced** options panel.

### CLI Mode
Run directly in the terminal without a GUI:

```bash
python re-moov.py --cli INPUT.mp4 [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--open]
```

### Options

| Flag | Description |
| :--- | :--- |
| `-o`, `--output` | Custom output path (defaults to `INPUT_recovered.mp4`). |
| `--reference` | Path to a working video from the same camera or app (MP4, MKV, TS, raw `.h264`/`.h265`, or another broken/recovered file). Needed when codec headers (`SPS`/`PPS`/`VPS`) were lost with the `moov` atom or to confirm raw AAC sample rates. |
| `--codec` | Force `h264` or `hevc` if automatic codec detection guesses wrong. |
| `--audio-rate` | Manually set raw AAC sample rate in Hz (e.g., `48000`, `44100`) if it cannot be inferred from the reference file or video frame rate. |
| `--fps` | Override the detected video frame rate. |
| `--no-open` | Don't open the recovered file automatically (GUI mode only). |
| `--open` | Open the recovered file in your default media player once finished (CLI mode only). |

---

## Linux Desktop Integration

Adds an **Open with > Re-moov** context menu entry to your file manager:

```bash
python re-moov.py --install-desktop
```

---

## Limitations

* **Zero-filled files:** Incomplete downloads or pre-allocated files whose `mdat` box contains only zeros have no recoverable video frames.
* **Non-AAC audio:** Audio tracks encoded as PCM, MP3, or AC-3 are currently skipped (the video stream will still be recovered).
