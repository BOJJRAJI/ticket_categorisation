"""
One-step local launcher: installs what's missing, starts the app, and opens it in your browser.

    python serve.py            (or double-click start.bat)
"""

import importlib.util
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.getenv("PORT", "8000"))


def ensure_dependencies():
    needed = {"fastapi": "fastapi", "uvicorn": "uvicorn", "openai": "openai", "requests": "requests", "dotenv": "python-dotenv"}
    if any(importlib.util.find_spec(mod) is None for mod in needed):
        print("First run: installing dependencies (one time)...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", str(HERE / "requirements.txt")])


def main():
    os.chdir(HERE)
    ensure_dependencies()

    from dotenv import load_dotenv

    load_dotenv(HERE / ".env")
    if not os.getenv("OPENROUTER_API_KEY"):
        print("\n! OPENROUTER_API_KEY is not set. Add it to the .env file next to this script, then restart.\n")
    if not os.getenv("ELEVENLABS_API_KEY"):
        print("  (No ELEVENLABS_API_KEY: tickets that need the real recording checked will go to human review.)")

    url = f"http://127.0.0.1:{PORT}"
    print(f"\nTicket Resolver is starting at {url}   (press Ctrl+C to stop)\n")
    threading.Timer(1.5, webbrowser.open, [url]).start()

    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
