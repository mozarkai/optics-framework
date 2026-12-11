"""Run the CLI in the test server's private Windows console."""

import os
import signal
import sys
import threading
import time
from pathlib import Path


def main():
    from optics_framework.helper.cli import main as run_cli

    # The server is noninteractive. Its spawned workers cannot reopen a parent's CRT descriptor.
    sys.stdin = None

    def stop_when_requested():
        stop = Path(os.environ["OPTICS_TEST_SERVE_LOG"]).with_suffix(".stop")
        while not stop.exists():
            time.sleep(0.1)
        # Deliver the native console event to the server and its workers. Raising
        # SIGTERM in this watcher thread does not signal the Windows console.
        os.kill(0, signal.CTRL_BREAK_EVENT)

    threading.Thread(target=stop_when_requested, daemon=True).start()
    run_cli()


if __name__ in {"__main__", "__mp_main__"}:
    # Windows spawn does not inherit the supervisor's redirected log handles.
    # Attach before multiprocessing unpickles the worker and configures logging.
    sys.stdout = sys.stderr = open(os.environ["OPTICS_TEST_SERVE_LOG"], "a", encoding="utf-8", buffering=1)

if __name__ == "__main__":
    main()
