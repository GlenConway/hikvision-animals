import multiprocessing
import os
import threading

import uvicorn

from . import config, store, worker


def main():
    if not config.CAMERAS or not config.CAMERA_PASSWORD:
        raise SystemExit("Set CAMERAS and CAMERA_PASSWORD. See .env.example.")
    store.setup()
    # A separate process, so the page stays quick while clips are being checked.
    p = multiprocessing.get_context("spawn").Process(target=worker.run, daemon=True)
    p.start()

    def watch():
        p.join()
        print(f"The worker stopped (exit code {p.exitcode}); exiting so Docker restarts the container.", flush=True)
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()
    uvicorn.run("hikanimals.web:app", host="0.0.0.0", port=config.PORT, access_log=False)


if __name__ == "__main__":
    main()
