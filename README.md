# Recover MP4 (`recover_mp4.py`)

Detect an MP4 file missing a `moov` atom and recover it without modifying the original file.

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
* **FFmpeg** installed on your system `PATH` (or via `imageio-ffmpeg`)
* **Python packages:**
  ```bash
  pip install av ffmpeg-python
  ```
* **GUI dependencies (optional, for window mode):**
  * `tkinter` (usually included with Python; on Linux install via your package manager, e.g. `sudo apt install python3-tk` or `sudo pacman -S tk`)
  * `customtkinter` *(optional, for a modern themed window)*: `pip install customtkinter`

## Usage

### GUI Mode (Default)
Opens a window to select and recover a file, then opens the result in your default media player (pass `--no-open` to disable auto-opening):
```bash
python recover_mp4.py [INPUT.mp4] [--reference GOOD_VIDEO] [--no-open]
```

### CLI Mode
Run directly in the terminal without a GUI:
```bash
python recover_mp4.py --cli INPUT.mp4 [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--open]
```

#### Options
* `-o, --output`: Custom output path (defaults to `INPUT_recovered.mp4`).
* `--reference`: Path to a working video from the same camera or app (MP4, MKV, TS, raw `.h264`/`.h265`, or another recovered file). Needed when codec headers (`SPS`/`PPS`/`VPS`) were lost with the `moov` atom or to confirm raw AAC sample rates.
* `--codec`: Force `h264` or `hevc` if automatic codec detection guesses wrong.
* `--audio-rate`: Manually set raw AAC sample rate in Hz (e.g., `48000`, `44100`) if it cannot be inferred from the reference file or video frame rate.
* `--fps`: Override the detected video frame rate.
* `--open`: Open the recovered file in your default media player once finished.

### Linux Desktop Integration
Adds an **"Open with > Recover MP4 (no moov)"** context menu entry to your file manager:
```bash
python recover_mp4.py --install-desktop
```

## License
MIT
