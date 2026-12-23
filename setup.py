#!/usr/bin/env python3
"""Odysseus — first-time setup script.

Creates data directories, initializes the database, and creates the first
admin account. Safe to re-run (skips what already exists). Exits 1 with a
reason when there is no usable admin account at the end.
"""

import os
import platform
import shutil
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
# Load the .env of this folder before src.constants reads ODYSSEUS_DATA_DIR.
# utf-8-sig accepts a BOM, and a variable that is already in the environment
# keeps its value.
try:
    from dotenv import load_dotenv
except ImportError as error:
    sys.exit(f"[error] {error}. Run: pip install -r requirements.txt, then run setup.py again.")
load_dotenv(os.path.join(BASE_DIR, ".env"), encoding="utf-8-sig")
from src.constants import (
    DATA_DIR, UPLOAD_DIR, PERSONAL_DIR, PERSONAL_UPLOADS_DIR,
    TTS_CACHE_DIR, GENERATED_IMAGES_DIR, DEEP_RESEARCH_DIR, CHROMA_DIR,
    RAG_DIR, MEMORY_VECTORS_DIR, AGENT_WORKSPACE_DIR,
)

DIRS = [
    DATA_DIR,
    UPLOAD_DIR,
    PERSONAL_DIR,
    PERSONAL_UPLOADS_DIR,
    TTS_CACHE_DIR,
    GENERATED_IMAGES_DIR,
    DEEP_RESEARCH_DIR,
    CHROMA_DIR,
    RAG_DIR,
    MEMORY_VECTORS_DIR,
    AGENT_WORKSPACE_DIR,
    os.path.join(BASE_DIR, "logs"),
]


def create_dirs():
    for d in DIRS:
        os.makedirs(d, exist_ok=True)
        print(f"  [ok] {os.path.relpath(d, BASE_DIR)}/")


def init_database():
    """Create all SQLAlchemy tables."""
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(DATA_DIR, 'app.db')}")

    from core.database import Base, engine
    Base.metadata.create_all(bind=engine)
    print("  [ok] Database initialized")


def create_admin():
    """Create the first admin account. Raise FirstAdminError when that fails."""
    import getpass

    from core.first_admin import FirstAdminError, create_first_admin, first_admin_needed

    if not first_admin_needed():
        print("  [skip] an admin account already exists")
        return

    username = os.getenv("ODYSSEUS_ADMIN_USER") or "admin"
    password = os.getenv("ODYSSEUS_ADMIN_PASSWORD")
    if password:
        print("  Using ODYSSEUS_ADMIN_USER and ODYSSEUS_ADMIN_PASSWORD")
        print(f"  [ok] Admin account created ({create_first_admin(username, password)})")
        return
    if not sys.stdin.isatty():
        raise FirstAdminError(
            "There is no admin account and no terminal to ask for one. "
            "Set ODYSSEUS_ADMIN_PASSWORD (and ODYSSEUS_ADMIN_USER for a name other than admin)."
        )

    print("\n  Create your admin account. Press Ctrl+C to stop.\n")
    while True:
        name = input(f"  Username [{username}]: ") or username
        password = getpass.getpass("  Password: ")
        if getpass.getpass("  Confirm password: ") != password:
            print("  The two passwords are not the same.")
            continue
        try:
            stored = create_first_admin(name, password)
        except FirstAdminError as error:
            print(f"  {error}")
            continue
        print(f"  [ok] Admin account created ({stored})")
        return


def create_env():
    """Copy .env.example to .env if it doesn't exist."""
    env_path = os.path.join(BASE_DIR, ".env")
    example_path = os.path.join(BASE_DIR, ".env.example")
    if os.path.exists(env_path):
        print("  [skip] .env already exists")
        return
    if os.path.exists(example_path):
        import shutil
        shutil.copy2(example_path, env_path)
        print("  [ok] .env created from .env.example")
        print("        ** Edit .env with your LLM host and API keys **")
    else:
        print("  [warn] .env.example not found — create .env manually")


def check_deps():
    """Stop when a required package is missing. Report an optional tool."""
    missing = []
    for mod in ["fastapi", "uvicorn", "sqlalchemy", "bcrypt", "httpx"]:
        try:
            __import__(mod)
        except ImportError as error:
            missing.append(f"{mod} ({error})")
    if missing:
        print("\n  [error] These packages cannot be loaded:")
        for entry in missing:
            print(f"            {entry}")
        print("          Run: pip install -r requirements.txt")
        print("          Then run setup.py again.\n")
        sys.exit(1)
    print("  [ok] All core dependencies installed")

    if os.name != "nt" and shutil.which("tmux") is None:
        print("\n  [warn] tmux not found")
        print("         Cookbook uses tmux for background downloads and model serves.")
        print("         Install it with your OS package manager, for example:")
        if sys.platform == "darwin":
            print("           brew install tmux")
        else:
            print("           sudo apt install tmux")
            print("           sudo pacman -S tmux")
            print("           sudo dnf install tmux")
    elif os.name != "nt":
        print("  [ok] tmux installed")


def check_arch():
    """Stop early, with guidance, if we're on Apple Silicon but running an
    Intel (x86_64) Python through Rosetta.

    A venv built with such an interpreter installs and loads compiled packages
    (bcrypt, pydantic-core, onnxruntime, …) for the wrong CPU architecture, then
    dies deep inside an import with a cryptic
    "(mach-o file, but is an incompatible architecture)" error. Catching it here
    turns that into one clear, actionable message.
    """
    if sys.platform != "darwin" or platform.machine() == "arm64":
        return  # Not macOS, or already an arm64-native interpreter — nothing to do.

    # platform.machine() == "x86_64": either a genuine Intel Mac (fine) or an x86
    # interpreter running under Rosetta on Apple Silicon (the case we must catch).
    try:
        translated = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        translated = ""
    if translated != "1":
        return  # Genuine Intel Mac — carry on.

    print("\n  [error] This is an Apple Silicon Mac, but setup is running under an")
    print("          Intel (x86_64) Python through Rosetta. Compiled packages would")
    print('          load as the wrong architecture and crash with "incompatible')
    print('          architecture" later on.')
    print("\n          Rebuild the environment with Homebrew's arm64 Python:")
    print("            brew install python@3.11          # if you don't have it yet")
    print("            rm -rf venv")
    print("            /opt/homebrew/bin/python3.11 -m venv venv")
    print("            ./venv/bin/pip install -r requirements.txt")
    print("            ./venv/bin/python setup.py")
    print("\n          Tip: ./start-macos.sh does all of this with the right Python.\n")
    sys.exit(1)


def main():
    print("\n=== Odysseus Setup ===\n")

    # Fail fast with a clear message if the CPU architecture is wrong (Apple
    # Silicon under an x86/Rosetta Python) before importing anything native.
    check_arch()

    print("1. Creating directories...")
    create_dirs()

    print("\n2. Environment file...")
    create_env()

    print("\n3. Checking dependencies...")
    check_deps()

    print("\n4. Initializing database...")
    init_database()

    print("\n5. Admin account...")
    from core.first_admin import FirstAdminError
    try:
        create_admin()
    except FirstAdminError as error:
        print(f"  [error] {error}")
        print("\n=== Setup stopped: there is no admin account ===\n")
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\n\n=== Setup stopped: no admin account was created ===\n")
        sys.exit(1)

    print("\n=== Setup complete ===")
    # start-macos.sh launches the server itself (on its own port) right after
    # this, so suppress the manual hint there to avoid a contradictory URL.
    if not os.getenv("ODYSSEUS_SKIP_RUN_HINT"):
        print("\nStart the server with:")
        print("  python -m uvicorn app:app --host 127.0.0.1 --port 7000")
        print("\nThen open http://localhost:7000")
    print("Log in with the admin account.\n")


if __name__ == "__main__":
    main()
