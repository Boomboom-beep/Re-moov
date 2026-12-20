"""Re-moov window: customtkinter (or plain Tk as a fallback) around the recovery in re_moov_core.py."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from re_moov_core import NeedsReference, RATES, RecoverError, logo_path, open_file, recover


def set_window_icon(root):
    """Give the window the logo as its title-bar / taskbar icon. Skipped quietly if the logo is missing or unreadable."""
    p = logo_path()
    if not p:
        return
    import tkinter as tk
    if p.suffix == ".ico":                                     # Windows: Tk takes the .ico directly
        try:
            root.iconbitmap(str(p))
            root.after(300, lambda: root.iconbitmap(str(p)))   # customtkinter swaps in its own icon just after start
            return
        except tk.TclError:
            pass                                               # fall through: Pillow can read the .ico as well
    icon = None
    try:
        from PIL import Image, ImageTk
        im = Image.open(p).convert("RGBA")
        im.thumbnail((256, 256))
        icon = ImageTk.PhotoImage(im)
    except Exception:
        try:
            icon = tk.PhotoImage(file=str(p)).subsample(4)     # 1024 px -> 256 px; Tk reads PNG itself
        except Exception:
            return
    root._app_icon = icon                                      # Tk drops an image nobody refers to
    root.iconphoto(True, icon)
    root.after(300, lambda: root.iconphoto(True, icon))        # customtkinter swaps in its own icon just after start


def logo_image(size):
    """The logo as a customtkinter image of size x size, or None (no logo file, or Pillow is not installed)."""
    p = logo_path()
    if not p:
        return None
    try:
        from PIL import Image
        import customtkinter as ctk
        im = Image.open(p).convert("RGBA")
        return ctk.CTkImage(light_image=im, dark_image=im, size=(size, size))
    except Exception:
        return None


class _QueueWriter:
    """File-like object that hands everything printed to the window's queue."""
    def __init__(self, q):
        self.q = q

    def write(self, text):
        if text:
            self.q.put(("log", text))
        return len(text)

    def flush(self):
        pass


VIDEO_GLOBS = "*.mp4 *.m4v *.mov *.mkv *.ts *.h264 *.h265 *.hevc"


def native_dialog_command(title, save=False):
    """argv for the desktop's own file chooser (KDE's kdialog or GTK's zenity), or None.

    Windows and macOS already get their native chooser from Tk; on Linux Tk draws its own old-style one,
    so there the system's chooser (the one the desktop's file manager uses) is run instead.
    """
    if not sys.platform.startswith("linux"):
        return None
    kde = "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    for tool in (("kdialog", "zenity") if kde else ("zenity", "kdialog")):
        exe = shutil.which(tool)
        if not exe:
            continue
        if tool == "kdialog":
            return [exe, "--getsavefilename" if save else "--getopenfilename", str(Path.home()),
                    f"Video files ({VIDEO_GLOBS})\nAll files (*)", "--title", title]
        cmd = [exe, "--file-selection", "--title", title, "--filename", str(Path.home()) + "/"]
        if save:
            cmd += ["--save", "--confirm-overwrite"]
        else:
            cmd += [f"--file-filter=Video | {VIDEO_GLOBS}", "--file-filter=All files | *"]
        return cmd
    return None


def choose_file(root, title, save, on_chosen):
    """Ask for a file with the system's own chooser and call on_chosen(path) if one is picked. The chooser runs as
    a separate process that is polled, so the window stays responsive while it is open."""
    cmd = native_dialog_command(title, save)
    proc = None
    if cmd:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
        except OSError:
            proc = None
    if proc:
        def check():
            if proc.poll() is None:
                root.after(100, check)
                return
            lines = proc.stdout.read().strip().splitlines()
            if proc.returncode == 0 and lines:
                on_chosen(lines[0])
        root.after(100, check)
        return
    from tkinter import filedialog         # no native chooser found: Tk's own
    if save:
        p = filedialog.asksaveasfilename(title=title, defaultextension=".mp4", filetypes=[("MP4", "*.mp4")])
    else:
        p = filedialog.askopenfilename(title=title, filetypes=[("Video", VIDEO_GLOBS), ("All files", "*")])
    if p:
        on_chosen(p)


# Window colours as (light, dark) pairs. Light mode is the original look (customtkinter's gray theme, blue Recover
# button); dark mode is the slate palette from the design table. darkdetect decides which one is shown.
PALETTE = {
    "window": ("gray92", "#16181D"),
    "card": ("gray86", "#1F232B"),            # input card: sits just above the window
    "field": ("#F9F9FA", "#121418"),          # entry fields and log box
    "field_border": ("#979DA2", "#2E3440"),
    "button": ("gray75", "#2B313D"),          # secondary buttons: Browse
    "button_hover": ("gray65", "#373F4E"),
    "ready": ("#1D63B8", "#0EA5E9"),          # Recover once every field is usable
    "ready_hover": ("#174F93", "#38BDF8"),
    "ready_text": ("white", "#0B1220"),       # (dark: not in the table; dark text keeps the bright blue readable)
    "accent": ("#3B8ED0", "#0EA5E9"),         # switch and progress bar
    "track": ("#939BA2", "#2B313D"),          # progress bar track
    "disabled": ("#D8D8D8", "#22262F"),       # Open result while unavailable
    "disabled_text": ("#7A7A7A", "#5C6475"),
    "muted": ("gray35", "#94A3B8"),           # status prompt
}


def system_is_dark():
    """True or False from darkdetect (the library customtkinter's own 'system' mode uses), None if it cannot tell."""
    try:
        import darkdetect
        return darkdetect.isDark()
    except Exception:
        return None


def appearance_mode(dark):
    """customtkinter appearance mode for what system_is_dark() returned."""
    return "system" if dark is None else ("dark" if dark else "light")


def check_fields(src, ref, out):
    """None if the three fields are usable, else a short sentence saying what to fix."""
    if not src:
        return "Choose the broken file."
    if not Path(src).is_file():
        return "The broken file does not exist."
    if ref and not Path(ref).is_file():
        return "The reference file does not exist."
    if not out:
        return "Choose where to save the recovered file."
    if not Path(out).resolve().parent.is_dir():
        return "The folder for the recovered file does not exist."
    if Path(out).resolve() == Path(src).resolve():
        return "The recovered file must be a different file from the broken one."
    return None


def check_advanced(fps, rate):
    """None if the advanced fields are usable (blank means automatic), else a short sentence saying what to fix."""
    if fps:
        try:
            ok = 0 < float(fps) <= 1000
        except ValueError:
            ok = False
        if not ok:
            return "Frame rate must be a number such as 30 or 29.97."
    if rate and (not rate.isdigit() or int(rate) not in RATES):
        return "Audio sample rate must be one of: " + ", ".join(str(r) for r in RATES) + "."
    return None


def split_dropped(data):
    """The paths in a drop event's data: a Tcl list, with {braces} around any path that contains spaces."""
    out, i = [], 0
    while i < len(data):
        if data[i].isspace():
            i += 1
        elif data[i] == "{":
            j = data.find("}", i)
            j = len(data) if j < 0 else j
            out.append(data[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < len(data) and not data[j].isspace():
                j += 1
            out.append(data[i:j])
            i = j
    return out


def drop_value(path, field, src=""):
    """What a dropped path becomes in a field ('in', 'ref' or 'out'), or None if it does not fit there.
    A file dropped on 'Save as' only chooses the folder, so a file already there is never overwritten by accident."""
    p = Path(path)
    if field == "out":
        folder = p if p.is_dir() else p.parent
        return str(folder / (((Path(src).stem + "_recovered") if src else "recovered") + ".mp4"))
    return str(p) if p.is_file() else None


def make_ctk_root(ctk):
    """The customtkinter window, with drag and drop when tkinterdnd2 is installed and its tkdnd library loads.
    Returns (root, DND_FILES); DND_FILES is None when there is no drag and drop."""
    try:
        from tkinterdnd2 import TkinterDnD, DND_FILES
    except Exception:
        return ctk.CTk(), None

    class Root(ctk.CTk, TkinterDnD.DnDWrapper):
        pass
    root = Root()
    try:
        root.TkdndVersion = TkinterDnD._require(root)
    except Exception:
        return root, None
    return root, DND_FILES


def run_gui_basic(initial=None, reference=None, auto_open=True):
    """Plain Tk window (used when customtkinter is not installed): pick the file (or have it passed in by 'Open with'), recover it, open the result."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("Re-moov")
    set_window_icon(root)
    root.geometry("760x480")
    root.columnconfigure(1, weight=1)
    root.rowconfigure(4, weight=1)
    v_in, v_ref, v_out = tk.StringVar(), tk.StringVar(value=reference or ""), tk.StringVar()
    v_open, v_status = tk.BooleanVar(value=auto_open), tk.StringVar(value="Pick a file, or drop one in via Open with.")
    q = queue.Queue()
    state = {"busy": False, "done": None}

    def default_out(*_):
        p = v_in.get().strip()
        if p:
            v_out.set(str(Path(p).with_name(Path(p).stem + "_recovered.mp4")))
    v_in.trace_add("write", default_out)

    def browse(var, title, save=False):
        choose_file(root, title, save, var.set)

    rows = [("Broken file", v_in, "Choose the broken MP4", False), ("Reference (optional)", v_ref,
            "A working video from the same camera or app", False), ("Save as", v_out, "Save the recovered file as", True)]
    for r, (label, var, title, save) in enumerate(rows):
        ttk.Label(root, text=label).grid(row=r, column=0, sticky="w", padx=8, pady=4)
        ttk.Entry(root, textvariable=var).grid(row=r, column=1, sticky="ew", pady=4)
        ttk.Button(root, text="Browse...", command=lambda v=var, t=title, s=save: browse(v, t, s)).grid(row=r, column=2, padx=8)
    bar = ttk.Frame(root)
    bar.grid(row=3, column=0, columnspan=3, sticky="ew", padx=8, pady=4)
    go = ttk.Button(bar, text="Recover")
    go.pack(side="left")
    ttk.Checkbutton(bar, text="Open the file when done", variable=v_open).pack(side="left", padx=12)
    again = ttk.Button(bar, text="Open result", state="disabled", command=lambda: do_open(state["done"]))
    again.pack(side="left")
    progress = ttk.Progressbar(bar, mode="indeterminate", length=140)
    progress.pack(side="right")
    log = tk.Text(root, height=10, wrap="word", state="disabled")
    log.grid(row=4, column=0, columnspan=3, sticky="nsew", padx=8, pady=4)
    ttk.Label(root, textvariable=v_status).grid(row=5, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))

    def add_log(text):
        log.configure(state="normal")
        log.insert("end", text)
        log.see("end")
        log.configure(state="disabled")

    def do_open(path):
        try:
            open_file(path)
        except Exception as e:
            messagebox.showerror("Could not open the file", str(e))

    def work(src, out, ref):
        old = sys.stdout
        sys.stdout = _QueueWriter(q)
        try:
            q.put(("done", recover(src, out, reference=ref)))
        except NeedsReference as e:
            q.put(("need_ref", str(e)))
        except (RecoverError, SystemExit) as e:
            q.put(("fail", str(e)))
        except Exception as e:
            q.put(("fail", f"{type(e).__name__}: {e}"))
        finally:
            sys.stdout = old

    def start(ref=None):
        src = v_in.get().strip()
        if not src or state["busy"]:
            return
        ref = ref or v_ref.get().strip() or None
        state["busy"] = True
        go.configure(state="disabled")
        again.configure(state="disabled")
        progress.start(12)
        v_status.set("Working... long files take a while.")
        add_log(f"--- {src}\n")
        threading.Thread(target=work, args=(src, v_out.get().strip() or None, ref), daemon=True).start()

    def finish():
        state["busy"] = False
        progress.stop()
        go.configure(state="normal")

    def poll():
        try:
            while True:
                kind, val = q.get_nowait()
                if kind == "log":
                    add_log(val)
                elif kind == "done":
                    finish()
                    state["done"] = val
                    again.configure(state="normal")
                    v_status.set(f"Done: {val}")
                    if v_open.get():
                        do_open(val)
                elif kind == "need_ref":
                    finish()
                    v_status.set("This video has no codec settings of its own; a reference file is needed.")
                    add_log(val + "\n")
                    if messagebox.askyesno("Reference file needed", "The settings for this video were stored in the lost moov. "
                                           "Pick a working video from the same camera or app to take them from?"):
                        choose_file(root, "Reference video (same camera or app)", False,
                                    lambda p: (v_ref.set(p), start(p)))
                elif kind == "fail":
                    finish()
                    v_status.set("Recovery failed.")
                    add_log(f"Recovery failed: {val}\n")
                    messagebox.showerror("Recovery failed", val)
        except queue.Empty:
            pass
        root.after(100, poll)

    go.configure(command=start)
    if initial:
        v_in.set(str(Path(initial).resolve()))
        root.after(200, start)          # 'Open with' passes the file: begin straight away
    poll()
    root.mainloop()


def run_gui(initial=None, reference=None, auto_open=True, output=None, fps=None, rate=None, codec=None):
    """The window: customtkinter if it is installed, else plain Tk."""
    try:
        import customtkinter  # noqa: F401
    except ImportError:
        print("customtkinter is not installed, so the window is plain Tk. For the nicer one, with the logo and drag and drop: pip install customtkinter pillow tkinterdnd2")
        if output or fps or rate or codec:
            print("Note: the plain window has no Advanced section, so -o/--fps/--audio-rate/--codec are ignored; use --cli.")
        return run_gui_basic(initial, reference, auto_open)
    return run_gui_ctk(initial, reference, auto_open, output, fps, rate, codec)


def run_gui_ctk(initial=None, reference=None, auto_open=True, output=None, fps=None, rate=None, codec=None):
    """customtkinter window: pick the file (or have it passed in by 'Open with'), recover it, open the result."""
    import queue
    import threading
    from tkinter import filedialog, messagebox
    import tkinter as tk
    import customtkinter as ctk

    # customtkinter draws rounded corners from font glyphs on Linux/Windows ("font_shapes"). At fractional display
    # scales (125%, 150%) the glyphs land a pixel or two off and the corners turn bone-shaped. Polygons scale exactly.
    try:
        from customtkinter.windows.widgets.core_rendering import DrawEngine
        DrawEngine.preferred_drawing_method = "polygon_shapes"
    except Exception:
        pass
    current = {"dark": system_is_dark()}
    ctk.set_appearance_mode(appearance_mode(current["dark"]))     # darkdetect decides; re-checked while the window is open
    ctk.set_default_color_theme("blue")
    root, DND_FILES = make_ctk_root(ctk)
    root.configure(fg_color=PALETTE["window"])
    root.title("Re-moov")
    set_window_icon(root)
    root.geometry("820x560")
    root.minsize(640, 420)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(3, weight=1)
    v_in, v_ref, v_out = tk.StringVar(), tk.StringVar(value=reference or ""), tk.StringVar()
    v_open = tk.BooleanVar(value=auto_open)
    v_fps = tk.StringVar(value=f"{fps:g}" if fps else "")                 # advanced: the flags that used to be --cli only
    v_rate = tk.StringVar(value=str(rate) if rate else "")
    v_codec = tk.StringVar(value={"h264": "H.264", "hevc": "H.265"}.get(codec, "Auto"))
    q = queue.Queue()
    state = {"busy": False, "done": None}

    head = ctk.CTkFrame(root, fg_color="transparent")
    head.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 6))
    head.columnconfigure(1, weight=1)
    logo = logo_image(56)
    if logo:
        ctk.CTkLabel(head, text="", image=logo).grid(row=0, column=0, sticky="w", padx=(0, 14))
    texts = ctk.CTkFrame(head, fg_color="transparent")
    texts.grid(row=0, column=1, sticky="ew")
    ctk.CTkLabel(texts, text="Re-moov", font=ctk.CTkFont(size=24, weight="bold")).pack(anchor="w")
    subtitle = ctk.CTkLabel(texts, text="Rebuilds a video whose moov atom is missing (H.264 or H.265, with AAC audio).",
                            text_color=("gray35", "gray65"), justify="left", anchor="w")
    subtitle.pack(anchor="w", fill="x")

    def wrap_subtitle(event):
        # wraplength is in unscaled units (customtkinter multiplies it by the display scale), so a label wider than
        # the window can no longer push the frame past the edge: it wraps to the frame's width instead
        scale = texts._get_widget_scaling() if hasattr(texts, "_get_widget_scaling") else 1
        subtitle.configure(wraplength=max(120, int(event.width / scale) - 4))
    texts.bind("<Configure>", wrap_subtitle)

    # one look for every button: Browse, Recover and Open result
    button_style = dict(width=108, height=36, corner_radius=18, font=ctk.CTkFont(size=13),
                        fg_color=PALETTE["button"], hover_color=PALETTE["button_hover"], text_color=("gray10", "gray90"))

    card = ctk.CTkFrame(root, corner_radius=12, fg_color=PALETTE["card"])
    card.grid(row=1, column=0, sticky="ew", padx=20, pady=8)
    card.columnconfigure(1, weight=1)

    def default_out(*_):
        p = v_in.get().strip()
        if p:
            v_out.set(str(Path(p).with_name(Path(p).stem + "_recovered.mp4")))
    v_in.trace_add("write", default_out)

    def browse(var, title, save=False):
        choose_file(root, title, save, var.set)

    rows = [("Broken file", v_in, "Choose the broken MP4", False, ""),
            ("Reference (optional)", v_ref, "A working video from the same camera or app", False, ""),
            ("Save as", v_out, "Save the recovered file as", True, "")]
    entries = []
    for r, (label, var, title, save, hint) in enumerate(rows):
        ctk.CTkLabel(card, text=label, width=130, anchor="w").grid(row=r, column=0, padx=(16, 8), pady=10, sticky="w")
        entry = ctk.CTkEntry(card, textvariable=var, fg_color=PALETTE["field"], border_color=PALETTE["field_border"],
                             border_width=1)
        entry.grid(row=r, column=1, sticky="ew", pady=10)
        entries.append(entry)
        ctk.CTkButton(card, text="Browse", **button_style,
                      command=lambda v=var, t=title, sv=save: browse(v, t, sv)).grid(row=r, column=2, padx=16, pady=10)

    # Advanced: what --fps, --audio-rate and --codec do on the command line. Closed unless one of them was given.
    ADV_HEIGHT = 190                  # unscaled pixels the window grows by while the section is open
    adv_open = {"on": bool(fps or rate or codec)}
    adv_toggle = ctk.CTkButton(card, text="", width=200, height=28, anchor="w", fg_color="transparent",
                               hover_color=PALETTE["button_hover"], text_color=PALETTE["muted"],
                               font=ctk.CTkFont(size=13))
    adv_toggle.grid(row=3, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 8))
    adv = ctk.CTkFrame(card, fg_color="transparent")
    adv.columnconfigure(1, weight=1)
    ctk.CTkLabel(adv, text="Only change these if the result has the wrong speed, pitch or codec. Blank means automatic.",
                 anchor="w", justify="left", wraplength=480, text_color=PALETTE["muted"],
                 font=ctk.CTkFont(size=12)).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    adv_entries = []
    for i, (label, var, hint) in enumerate([("Frame rate", v_fps, "Detect automatically (video without audio, e.g. 30)"),
                                            ("Audio sample rate", v_rate, "Detect automatically (e.g. 44100 or 48000)")], start=1):
        ctk.CTkLabel(adv, text=label, width=130, anchor="w").grid(row=i, column=0, padx=(0, 8), pady=6, sticky="w")
        adv_entry = ctk.CTkEntry(adv, textvariable=var, placeholder_text=hint, fg_color=PALETTE["field"],
                                 border_color=PALETTE["field_border"], border_width=1)
        adv_entry.grid(row=i, column=1, sticky="ew", pady=6)
        adv_entries.append(adv_entry)
    ctk.CTkLabel(adv, text="Video codec", width=130, anchor="w").grid(row=3, column=0, padx=(0, 8), pady=6, sticky="w")
    ctk.CTkOptionMenu(adv, variable=v_codec, values=["Auto", "H.264", "H.265"], width=140, height=36, corner_radius=18,
                      font=ctk.CTkFont(size=13), dropdown_font=ctk.CTkFont(size=13),
                      fg_color=PALETTE["button"], button_color=PALETTE["button"], button_hover_color=PALETTE["button_hover"],
                      text_color=("gray10", "gray90"), dropdown_fg_color=PALETTE["card"],
                      dropdown_hover_color=PALETTE["button_hover"], dropdown_text_color=("gray10", "gray90")
                      ).grid(row=3, column=1, sticky="w", pady=6)

    def set_advanced(on, resize=True):
        adv_open["on"] = on
        adv_toggle.configure(text="Hide advanced options" if on else "Show advanced options")
        if on:
            adv.grid(row=4, column=0, columnspan=3, sticky="ew", padx=(16, 140), pady=(0, 12))   # 140 = the Browse column
        else:
            adv.grid_remove()
        if resize:                    # give the log box its room back / take the room the section needs
            try:
                scale = root._get_window_scaling()
            except Exception:
                scale = 1
            w, h = int(root.winfo_width() / scale), int(root.winfo_height() / scale)
            root.geometry(f"{w}x{max(420, h + (ADV_HEIGHT if on else -ADV_HEIGHT))}")
    adv_toggle.configure(command=lambda: set_advanced(not adv_open["on"]))
    set_advanced(adv_open["on"], resize=False)
    if adv_open["on"]:
        root.geometry(f"820x{560 + ADV_HEIGHT}")

    bar = ctk.CTkFrame(root, fg_color="transparent")
    bar.grid(row=2, column=0, sticky="ew", padx=20, pady=6)
    go = ctk.CTkButton(bar, text="Recover", **button_style)
    go.pack(side="left")
    again = ctk.CTkButton(bar, text="Open result", state="disabled", **button_style,
                          command=lambda: do_open(state["done"]))
    again.pack(side="left", padx=10)

    def set_open_enabled(on):
        """Open result is only usable after a recovery; until then it recedes: a flat slate fill with dim text."""
        again.configure(state="normal" if on else "disabled",
                        fg_color=button_style["fg_color"] if on else PALETTE["disabled"],
                        text_color_disabled=PALETTE["disabled_text"])
    set_open_enabled(False)
    ctk.CTkSwitch(bar, text="Open when done", variable=v_open, switch_width=44, switch_height=24, corner_radius=12,
                  border_width=0, fg_color=("gray70", "gray35"), progress_color=PALETTE["accent"],
                  button_color="white", button_hover_color="white",
                  font=ctk.CTkFont(size=13)).pack(side="left", padx=14)
    progress = ctk.CTkProgressBar(bar, mode="indeterminate", width=150, progress_color=PALETTE["accent"],
                                  fg_color=PALETTE["track"])   # shown only while working (see start/finish):
    # an idle bar at 0 still draws a rounded blue cap at its left end

    log = ctk.CTkTextbox(root, wrap="word", font=ctk.CTkFont(family=("Consolas" if sys.platform.startswith("win") else "Menlo" if sys.platform == "darwin" else "monospace"), size=12), corner_radius=10,
                         fg_color=PALETTE["field"], border_color=PALETTE["field_border"], border_width=1)
    log.grid(row=3, column=0, sticky="nsew", padx=20, pady=8)
    log.configure(state="disabled")
    status = ctk.CTkLabel(root, text="Pick a file, or send one here with Open with.", anchor="w",
                          text_color=PALETTE["muted"])
    status.grid(row=4, column=0, sticky="ew", padx=22, pady=(0, 14))

    def set_status(text, ok=None):
        color = {True: ("#1a7f37", "#56d364"), False: ("#cf222e", "#ff7b72"), None: PALETTE["muted"]}[ok]
        status.configure(text=text, text_color=color)

    def add_log(text):
        log.configure(state="normal")
        log.insert("end", text)
        log.see("end")
        log.configure(state="disabled")

    def do_open(path):
        try:
            open_file(path)
        except Exception as e:
            messagebox.showerror("Could not open the file", str(e))

    def work(src, out, ref, fps_val, rate_val, codec_name):
        old = sys.stdout
        sys.stdout = _QueueWriter(q)
        try:
            q.put(("done", recover(src, out, fps=fps_val, reference=ref, rate=rate_val, codec=codec_name)))
        except NeedsReference as e:
            q.put(("need_ref", str(e)))
        except (RecoverError, SystemExit) as e:
            q.put(("fail", str(e)))
        except Exception as e:
            q.put(("fail", f"{type(e).__name__}: {e}"))
        finally:
            sys.stdout = old

    def refresh_ready(*_):
        """Recover is blue when every field is usable, gray while something still needs fixing or while working."""
        ready = (not state["busy"] and check_advanced(v_fps.get().strip(), v_rate.get().strip()) is None
                 and check_fields(v_in.get().strip(), v_ref.get().strip(), v_out.get().strip()) is None)
        go.configure(fg_color=PALETTE["ready"] if ready else button_style["fg_color"],
                     hover_color=PALETTE["ready_hover"] if ready else button_style["hover_color"],
                     text_color=PALETTE["ready_text"] if ready else button_style["text_color"])
    for var in (v_in, v_ref, v_out, v_fps, v_rate):
        var.trace_add("write", refresh_ready)

    def start(ref=None):
        src = v_in.get().strip()
        if state["busy"]:
            return
        problem = (check_fields(src, v_ref.get().strip(), v_out.get().strip())
                   or check_advanced(v_fps.get().strip(), v_rate.get().strip()))
        if problem:
            set_status(problem, False)
            return
        ref = ref if isinstance(ref, str) else (v_ref.get().strip() or None)
        state["busy"] = True
        refresh_ready()
        go.configure(state="disabled")
        set_open_enabled(False)
        progress.pack(side="right")
        progress.start()
        set_status("Working... long files take a while.")
        add_log(f"--- {src}\n")
        fps_val = float(v_fps.get()) if v_fps.get().strip() else None
        rate_val = int(v_rate.get()) if v_rate.get().strip() else None
        codec_name = {"H.264": "h264", "H.265": "hevc"}.get(v_codec.get())
        threading.Thread(target=work, args=(src, v_out.get().strip() or None, ref, fps_val, rate_val, codec_name),
                         daemon=True).start()

    def finish():
        state["busy"] = False
        progress.stop()
        progress.pack_forget()
        go.configure(state="normal")
        refresh_ready()

    def ask_reference():
        """Modal window in the app's own style instead of the system question box. True means 'pick a reference'."""
        answer = {"yes": False}
        win = ctk.CTkToplevel(root, fg_color=PALETTE["window"])
        win.title("Reference needed")
        win.resizable(False, False)
        win.transient(root)
        ctk.CTkLabel(win, text="Reference file needed", font=ctk.CTkFont(size=16, weight="bold"),
                     anchor="w").pack(fill="x", padx=24, pady=(20, 6))
        ctk.CTkLabel(win, text="The settings for this video were stored in the lost moov. Pick a working video "
                               "from the same camera or app to take them from?",
                     justify="left", anchor="w", wraplength=380, text_color=PALETTE["muted"]).pack(fill="x", padx=24)
        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(18, 20))

        def close(yes):
            answer["yes"] = yes
            win.destroy()
        ctk.CTkButton(row, **dict(button_style, width=150, text="Pick a reference", command=lambda: close(True),
                                  fg_color=PALETTE["ready"], hover_color=PALETTE["ready_hover"],
                                  text_color=PALETTE["ready_text"])).pack(side="right")
        ctk.CTkButton(row, **dict(button_style, text="Not now", command=lambda: close(False))).pack(side="right", padx=(0, 10))
        win.protocol("WM_DELETE_WINDOW", lambda: close(False))
        win.bind("<Escape>", lambda e: close(False))
        win.bind("<Return>", lambda e: close(True))
        win.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - win.winfo_reqwidth()) // 2     # centred over the main window
        y = root.winfo_rooty() + (root.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        try:
            win.wait_visibility()      # grab_set fails on X11 until the window is on screen
            win.grab_set()
            win.focus_force()
        except tk.TclError:
            pass
        root.wait_window(win)
        return answer["yes"]

    def poll():
        try:
            while True:
                kind, val = q.get_nowait()
                if kind == "log":
                    add_log(val)
                elif kind == "done":
                    finish()
                    state["done"] = val
                    set_open_enabled(True)
                    set_status(f"Done: {val}", True)
                    if v_open.get():
                        do_open(val)
                elif kind == "need_ref":
                    finish()
                    set_status("This video has no codec settings of its own; a reference file is needed.", False)
                    add_log(val + "\n")
                    if ask_reference():
                        choose_file(root, "Reference video (same camera or app)", False,
                                    lambda p: (v_ref.set(p), start(p)))
                elif kind == "fail":
                    finish()
                    set_status("Recovery failed.", False)
                    add_log(f"Recovery failed: {val}\n")
                    messagebox.showerror("Recovery failed", val)
        except queue.Empty:
            pass
        root.after(100, poll)

    go.configure(command=start)

    def on_drop(field, var):
        def handler(event):
            if state["busy"]:
                return event.action
            paths = split_dropped(event.data)
            value = drop_value(paths[0], field, v_in.get().strip()) if paths else None
            if value is None:
                set_status("That is not a file. Drop a video file here.", False)
            else:
                var.set(value)
                if len(paths) > 1:
                    set_status(f"Several files were dropped; using the first: {Path(paths[0]).name}")
            return event.action
        return handler

    if DND_FILES:
        try:
            for field, var, entry in zip(("in", "ref", "out"), (v_in, v_ref, v_out), entries):
                for widget in (entry, getattr(entry, "_entry", None)):      # the frame and the text box inside it
                    if widget is not None:
                        widget.drop_target_register(DND_FILES)
                        widget.dnd_bind("<<Drop>>", on_drop(field, var))
            root.drop_target_register(DND_FILES)                            # anywhere else in the window = broken file
            root.dnd_bind("<<Drop>>", on_drop("in", v_in))
            set_status("Drop a video here, pick one, or send one with Open with.")
        except Exception:
            set_status("Pick a file, or send one here with Open with.")
    else:
        set_status("Pick a file, or use Open with. (pip install tkinterdnd2 for drag and drop.)")

    def fit_theme():
        """What a colour pair cannot carry: the original light look has 2 px entry borders and no log border."""
        light = ctk.get_appearance_mode() == "Light"
        for entry in entries + adv_entries:
            entry.configure(border_width=2 if light else 1)
        log.configure(border_width=0 if light else 1)

    def follow_system():
        dark = system_is_dark()
        if dark != current["dark"]:
            current["dark"] = dark
            ctk.set_appearance_mode(appearance_mode(dark))
            fit_theme()
        root.after(4000, follow_system)
    fit_theme()
    root.after(4000, follow_system)

    if initial:
        v_in.set(str(Path(initial).resolve()))
    if output:                          # -o on the command line fills Save as (after the input set its default name)
        v_out.set(str(Path(output).resolve()))
    if initial:
        root.after(300, start)          # 'Open with' passes the file: begin straight away
    refresh_ready()
    poll()
    root.mainloop()
