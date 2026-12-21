<p align="center">
  <img src="pymoov/PyMoov-Logo.png" alt="PyMoov Logo" width="120" />
</p>

# PyMoov

**PyMoov** fixes unplayable MP4 videos that are missing their `moov` index atom. It reconstructs the index from the intact media stream and writes a new file, keeping your original video untouched with the launcher script `pymoov.py`.

<p align="center">
  <img src="GUI.png" alt="PyMoov GUI" width="600" />
</p>

---

## Downloads

Ready-made single-file builds (no Python needed) are on the [Releases page](https://github.com/Boomboom-beep/pymoov/releases):

* **Windows:** `PyMoov-windows.exe`. Double-click it, or run `PyMoov-windows.exe --install-desktop` once to add it to the **Open with** list. Windows SmartScreen or your antivirus may warn about an unsigned program the first time.
* **Linux:** `PyMoov-linux.tar.gz`. Unpack it, then run `./PyMoov`. It needs your system's Tk library (`tk` / `python3-tk`).
* **macOS:** `PyMoov-macos-apple-silicon.zip` for M1 and newer Macs, `PyMoov-macos-intel.zip` for Intel Macs (Apple menu > About This Mac says which you have). Unzip it and drag `PyMoov.app` to Applications. The app is not signed or notarized, so the first time use right-click > **Open**, or run `xattr -dr com.apple.quarantine PyMoov.app`. Pick or drag a file into the window; Finder's **Open with** is not wired up.

The first start is a little slow, because the program unpacks itself. The builds are made by the **Build** workflow (Actions tab), which runs PyInstaller; pushing a tag such as `v1.0.0` publishes a release. To build it yourself:

```bash
pip install -r requirements-gui.txt pyinstaller
pyinstaller --onefile --windowed --name PyMoov --icon pymoov/PyMoov-Logo.ico --add-data "pymoov/PyMoov-Logo.png:pymoov" --add-data "pymoov/PyMoov-Logo.ico:pymoov" --collect-all customtkinter --collect-all tkinterdnd2 --collect-all imageio_ffmpeg --hidden-import darkdetect pymoov.py
```

(On Windows write `;` instead of `:` inside `--add-data`. On macOS use `--onedir` instead of `--onefile` and `--icon` with an `.icns` file, which gives `dist/PyMoov.app`.) The windowed build has no console, so for `--cli` use `python pymoov.py --cli ...` instead.

---

## Installation

You need **Git** and **Python 3**.

```bash
git clone https://github.com/Boomboom-beep/pymoov.git
cd pymoov
```

Then install the dependency set that matches how you plan to run the tool:

* **Full GUI + CLI install (recommended):**
  ```bash
  pip install -r requirements-gui.txt
  ```
* **Headless / CLI-only install:**
  ```bash
  pip install -r requirements-cli.txt
  ```

### Install as a package (pip)

The file pyproject.toml makes PyMoov a normal Python package. From inside the `pymoov` folder:

```bash
pip install .          # command line only
```

Or with the window:

```bash
pip install '.[gui]'
```

This adds a `pymoov` command, for example `pymoov broken.mp4` or `pymoov --cli broken.mp4`. Anywhere below that says `python pymoov.py`, plain `pymoov` works too.

### Linux: virtual environment (recommended)

On Linux, install PyMoov into a virtual environment so it doesn't mix with your system Python. Run these once inside the `pymoov` folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-gui.txt
```

Activate it again (`source .venv/bin/activate`) in each new terminal before you run `python pymoov.py`. On Debian or Ubuntu, if `python3 -m venv` fails, install the module with `sudo apt install python3-venv`.

### What each file installs

* **`pyproject.toml`** lists the same dependencies as the two requirements files, so keep them in step.
* **`requirements-cli.txt`** installs the core recovery dependencies: `av`, `ffmpeg-python`, and `imageio-ffmpeg` (which bundles an FFmpeg binary if `ffmpeg` is missing from your `PATH`).
* **`requirements-gui.txt`** includes everything in `requirements-cli.txt` plus `customtkinter`, `pillow`, and `tkinterdnd2` for the modern GUI theme, icon, and drag-and-drop support. Without these add-ons, the tool falls back to standard Tk or `--cli` mode.

### System requirements

* **Python 3** and **FFmpeg** (on `PATH`, or provided by `imageio-ffmpeg`)
* **`tkinter`** is a system package, not a pip package, and is needed for the GUI. It is usually included with Python. On Debian/Ubuntu install it with `sudo apt install python3-tk`.

---

## Quick Start

```bash
python pymoov.py broken.mp4
```

Running with a file path opens the window and immediately begins repair, outputting `broken_recovered.mp4` in the same folder. Launching `python pymoov.py` alone lets you pick or drop a video interactively.

---

## Project layout

| Path | What it holds |
| --- | --- |
| `pymoov.py` | The launcher you run from a checkout. It only calls `pymoov.cli.main()`. |
| `pymoov/core.py` | The recovery itself (no window, no command line): box scanning, H.264/H.265 and AAC detection, rebuild, verification, and the "Open with" setup. |
| `pymoov/gui.py` | The window (customtkinter, with a plain-Tk fallback), dialogs, theme and drag and drop. |
| `pymoov/cli.py` | The command-line options and the entry point that starts the window or the terminal mode. |
| `pymoov/PyMoov-Logo.png`, `.ico` | The app logo, kept inside the package so pip installs it too. |
| `pyproject.toml` | Package metadata, dependencies and the `pymoov` command. |

A command-line-only install does not load `pymoov/gui.py`, so it does not need `customtkinter`.

To use the recovery from your own Python code: `from pymoov.core import recover`.

---

## Supported Media

* **Video:** H.264 and H.265/HEVC (`AVCC`/`HVCC` length-prefixed or Annex B start codes).
* **Audio:** AAC in ADTS or headerless raw AAC format across any interleaving pattern.

---

## How Recovery Works

1. **Inspection & Extraction:** Scans `mdat` to identify codecs, framing, and audio layout, pulling out Annex B video NAL units and ADTS audio frames while skipping short metadata chunks (like 4-byte `tmcd` timecodes). Raw AAC boundaries are detected using the AAC decoder or by scanning backward from Annex B start codes.
2. **Reordering & Remuxing:** Performs a single decode pass to preserve B-frame display order, then stream-copies into a `faststart` MP4 container via PyAV and `ffmpeg-python` without re-encoding or hitting 4 GiB limits.
3. **Integrity Check:** Runs a verification decode pass with PyAV before completing.

> **Note:** Your source file is never altered; output defaults to `INPUT_recovered.mp4`.

---

## Usage

### GUI Mode (Default)

```bash
python pymoov.py [INPUT.mp4] [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--no-open]
```

Opens the interface, repairs the file, and launches it in your default player unless `--no-open` is set. Any flags supplied on the command line pre-populate the **Advanced** panel.

### CLI Mode

```bash
python pymoov.py --cli INPUT.mp4 [-o OUTPUT.mp4] [--reference GOOD_VIDEO] [--codec {h264,hevc}] [--audio-rate HZ] [--fps N] [--open]
```

### Flags

* `-o`, `--output`: Destination file path (defaults to `INPUT_recovered.mp4`).
* `--reference`: Healthy sample video from the same device/app to supply missing `SPS`/`PPS`/`VPS` headers or raw AAC sample rate.
* `--codec`: Explicitly select `h264` or `hevc`.
* `--audio-rate`: Override raw AAC sample rate in Hz (e.g., `48000` or `44100`).
* `--fps`: Override auto-detected video frame rate.
* `--no-open`: Prevent automatic playback after repair (GUI mode).
* `--open`: Launch the repaired video in your default player when done (CLI mode).

---

## Linux Desktop Integration

Register an **Open with > PyMoov** file manager shortcut:

```bash
python pymoov.py --install-desktop
```

---

## Windows

Install Python 3 from [python.org](https://www.python.org/downloads/windows/) (it includes `tkinter`), then in a terminal inside the cloned folder:

```bat
py -m pip install -r requirements-gui.txt
py pymoov.py
```

FFmpeg does not need installing separately: `imageio-ffmpeg` provides a copy. To add PyMoov to the right-click **Open with** list of `.mp4`, `.m4v` and `.mov` files (this edits your own user registry only, no admin needed):

```bat
py pymoov.py --install-desktop
```

Then right-click a video > **Open with** > **Choose another app** > **PyMoov**. Move the folder and you must run the command again.

---

## Limitations

* **Empty/zeroed files:** Pre-allocated or stalled downloads containing only zero bytes in `mdat` cannot be recovered.
* **Unsupported audio:** PCM, MP3, and AC-3 audio tracks are bypassed while recovering the video stream.

---

## License

This application follows MIT licensing. More information can be found in the [LICENSE](LICENSE) file in the GitHub repository.
