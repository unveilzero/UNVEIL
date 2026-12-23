# launcher.py
"""Dedicated entrypoint for the standalone Windows portable launcher.

Handles:
- Creating the first admin account in a local window before anything else starts.
- Immediate GUI splash screen creation using tkinter.
- Suppressing console stream crashes in windowed GUI mode via NullWriter.
- Spawning system tray icon via pystray and Pillow (lazy-loaded).
- Auto-opening default browser pointing to the running backend.
- Launching the FastAPI server (importing and running app.py).
"""
import gc
import os
import sys
import threading
import time
import webbrowser

# PyInstaller multiprocessing children re-enter this executable with a private
# bootstrap argument. Consume it before splash/UI or application imports so a
# spawn-based worker does not relaunch the full desktop application.
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()

# Define a dummy NullWriter to suppress standard stream crashes (isatty etc.) in GUI mode
class NullWriter:
    def write(self, text):
        pass
    def flush(self):
        pass
    def isatty(self):
        return False

if sys.stdout is None:
    sys.stdout = NullWriter()
if sys.stderr is None:
    sys.stderr = NullWriter()


def show_start_error(text):
    """Show why the app does not start: a message box on Windows, else stderr."""
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "UNVEIL", 0x10)
    else:
        print(text, file=sys.stderr)


def ask_first_admin(create):
    """Open the account window. Return True when `create(name, password)` succeeded.

    A failure is shown in the window, and the window stays open. Return False
    when the person closes the window.
    """
    import tkinter as tk

    window = tk.Tk()
    window.title("UNVEIL")
    window.resizable(False, False)
    window.configure(bg="#1a1c23", padx=28, pady=22)
    colors = {"bg": "#1a1c23", "fg": "#d1d4e0"}

    tk.Label(window, text="Create your admin account", font=("Segoe UI", 14, "bold"), bg="#1a1c23", fg="#e06c75").pack(pady=(0, 12))

    def add_field(label, **options):
        tk.Label(window, text=label, font=("Segoe UI", 10), anchor="w", **colors).pack(fill="x")
        field = tk.Entry(window, width=38, **options)
        field.pack(pady=(2, 10))
        return field

    name = add_field("User name")
    name.insert(0, "admin")
    password = add_field("Password", show="*")
    repeat = add_field("Repeat the password", show="*")
    message = tk.Label(window, text="", font=("Segoe UI", 9), wraplength=300, bg="#1a1c23", fg="#e06c75")
    message.pack(pady=(0, 10))
    created = False

    def submit(_event=None):
        nonlocal created
        if password.get() != repeat.get():
            message.config(text="The two passwords are not the same.")
            return
        try:
            create(name.get(), password.get())
        except Exception as error:
            message.config(text=str(error) or type(error).__name__)
            return
        created = True
        window.destroy()

    tk.Button(window, text="Create account", font=("Segoe UI", 10), command=submit).pack()
    window.bind("<Return>", submit)
    password.focus_set()
    window.mainloop()
    return created


def ensure_first_admin():
    """Return when a usable admin account exists. Else exit with code 1."""
    from core.first_admin import FirstAdminError, create_first_admin, first_admin_needed

    try:
        if not first_admin_needed():
            return
    except FirstAdminError as error:
        show_start_error(str(error))
        sys.exit(1)
    try:
        created = ask_first_admin(create_first_admin)
    except Exception as error:
        show_start_error(
            "UNVEIL needs an admin account, and the window to create it cannot "
            f"open ({type(error).__name__}: {error})."
        )
        sys.exit(1)
    if not created:
        sys.exit(1)
    # The splash screen uses tkinter in another thread. Free the objects of the
    # account window in this thread first.
    gc.collect()


if __name__ == "__main__":
    # The same call as in app.py, so both use the same data folder.
    from dotenv import load_dotenv
    load_dotenv(encoding="utf-8-sig")
    ensure_first_admin()


splash_root = None

# If running from a frozen PyInstaller bundle, launch the splash screen before the app import
if getattr(sys, 'frozen', False):
    import tkinter as tk

    def show_splash_instantly():
        global splash_root
        try:
            splash_root = tk.Tk()
            splash_root.title("UNVEIL")
            splash_root.overrideredirect(True)
            splash_root.configure(bg="#1a1c23")

            # Accented borders
            splash_root.config(highlightbackground="#e06c75", highlightcolor="#e06c75", highlightthickness=1)

            w, h = 360, 160
            ws = splash_root.winfo_screenwidth()
            hs = splash_root.winfo_screenheight()
            x = (ws - w) // 2
            y = (hs - h) // 2
            splash_root.geometry(f"{w}x{h}+{x}+{y}")

            tk.Label(splash_root, text="⛵ UNVEIL", font=("Segoe UI", 22, "bold"), bg="#1a1c23", fg="#e06c75").pack(pady=(22, 2))
            tk.Label(splash_root, text="Launching background services...", font=("Segoe UI", 10), bg="#1a1c23", fg="#d1d4e0").pack(pady=2)
            tk.Label(splash_root, text="Please wait, this will take a few seconds.", font=("Segoe UI", 8, "italic"), bg="#1a1c23", fg="#5c6370").pack(pady=(12, 0))

            splash_root.attributes("-topmost", True)
            splash_root.mainloop()
        except Exception:
            pass

    # Launch the GUI splash screen immediately on a background thread
    threading.Thread(target=show_splash_instantly, daemon=True).start()


def create_tray_image():
    # Generate a beautiful 64x64 icon matching Odysseus brand red accent (#e06c75)
    from PIL import Image, ImageDraw
    image = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    dc = ImageDraw.Draw(image)
    accent_red = (224, 108, 117, 255)
    light_red = (224, 108, 117, 150)

    # Draw premium sailing boat
    dc.polygon([(32, 10), (32, 45), (12, 45)], fill=accent_red)
    dc.polygon([(32, 18), (32, 45), (48, 45)], fill=light_red)
    dc.polygon([(8, 48), (56, 48), (44, 56), (20, 56)], fill=accent_red)
    return image


def on_open_browser(icon, item, url):
    webbrowser.open(url)


def on_exit(icon, item):
    icon.stop()
    os._exit(0)


def setup_system_tray(url):
    try:
        import pystray
        icon_img = create_tray_image()
        menu = (
            pystray.MenuItem('Open UNVEIL', lambda icon, item: on_open_browser(icon, item, url), default=True),
            pystray.MenuItem('Exit', on_exit)
        )
        tray_icon = pystray.Icon(
            "UNVEIL",
            icon_img,
            "UNVEIL",
            menu
        )
        tray_icon.run()
    except Exception:
        pass


def open_browser(url):
    # Allow uvicorn and app lifecycles to complete warmups
    time.sleep(3.5)

    # Safely close the splash screen
    try:
        global splash_root
        if splash_root:
            splash_root.after(0, splash_root.destroy)
    except Exception:
        pass

    webbrowser.open(url)


if __name__ == "__main__":
    import uvicorn
    # Import the FastAPI app from app.py
    from app import app

    bind_host = os.getenv("APP_BIND", "127.0.0.1")
    bind_port = int(os.getenv("APP_PORT", "7011"))
    url = f"http://{bind_host}:{bind_port}"

    if getattr(sys, 'frozen', False):
        # Start browser manager thread
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
        # Start system tray manager thread
        threading.Thread(target=setup_system_tray, args=(url,), daemon=True).start()

    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
