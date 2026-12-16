"""Run the installed console entry point with a graceful local stop signal."""

if __name__ == "__main__":
    import _thread
    import sys
    import threading
    import time
    from importlib.metadata import entry_points
    from pathlib import Path

    def watch():
        while not Path("stop").exists():
            time.sleep(0.5)
        _thread.interrupt_main()

    Path("running").touch(exist_ok=False)
    try:
        threading.Thread(target=watch, daemon=True).start()
        sys.argv = ["hindsight-api", "--host", "127.0.0.1", "--port", "8898"]
        next(iter(entry_points(group="console_scripts", name="hindsight-api"))).load()()
    finally:
        Path("running").unlink(missing_ok=True)
