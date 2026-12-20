"""Detect and recover MP4 files missing a moov atom (H.264/H.265 + AAC).

Supports GUI (Tk) and CLI modes without modifying the input file.
See README.md for supported formats, recovery details, and usage examples."""
import argparse
import sys

from re_moov_core import RecoverError, install_desktop_entry, open_file, recover


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="the broken MP4; with no file, the window asks for one")
    ap.add_argument("-o", "--output")
    ap.add_argument("--fps", type=float, help="override the frame rate used when salvaging video-only files")
    ap.add_argument("--reference", help="a working video from the same source (MP4/MKV/TS, raw .h264/.h265, even another broken file); "
                    "supplies SPS/PPS if the broken file lacks them")
    ap.add_argument("--audio-rate", type=int, help="sample rate of raw AAC audio when it cannot be told from the "
                    "data (44100, 48000, ...); the reference file or the video frame rate usually settle it")
    ap.add_argument("--codec", choices=("h264", "hevc"), help="video codec of the broken file, if the automatic "
                    "choice is wrong (by default the reference file's codec is used, else it is detected)")
    ap.add_argument("--cli", action="store_true", help="no window: print progress in the terminal (needs INPUT)")
    ap.add_argument("--open", action="store_true", help="with --cli: open the recovered file when done (the window does this by default)")
    ap.add_argument("--no-open", action="store_true", help="in the window: start with 'Open the file when done' unticked")
    ap.add_argument("--install-desktop", action="store_true", help="Linux/Windows: add this tool to the 'Open with' menu, then exit")
    args = ap.parse_args()

    if args.install_desktop:
        install_desktop_entry()
        return 0
    if not args.cli:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            if not args.input:
                sys.exit("tkinter is not installed, so there is no window. Install it (CachyOS/Arch: sudo pacman -S tk; "
                         "Debian/Ubuntu: sudo apt install python3-tk) or run: re-moov.py --cli FILE")
            print("tkinter is not installed (CachyOS/Arch: sudo pacman -S tk); running in the terminal instead.")
            args.cli, args.open = True, True
        else:
            from re_moov_gui import run_gui   # only the window needs customtkinter, so --cli works without it
            run_gui(args.input, args.reference, auto_open=not args.no_open, output=args.output, fps=args.fps,
                    rate=args.audio_rate, codec=args.codec)
            return 0
    if not args.input:
        sys.exit("--cli needs an input file.")
    if sys.stdout is not None:
        sys.stdout.reconfigure(line_buffering=True)
    try:
        result = recover(args.input, args.output, args.fps, args.reference, args.audio_rate, args.codec)
    except RecoverError as e:
        print(f"Recovery failed: {e}")
        return 1
    if args.open:
        open_file(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
