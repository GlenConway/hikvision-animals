import multiprocessing
import os
import threading

import uvicorn

from . import config, store, worker


def serve():
    """One app on two ports. web.py decides what to show by the port a request came in on."""
    ports = [uvicorn.Config("hikanimals.web:app", host="0.0.0.0", port=p, access_log=False) for p in (config.PORT, config.FAMILY_PORT)]
    uvicorn.Server(ports[0]).run(sockets=[p.bind_socket() for p in ports])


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
    serve()


if __name__ == "__main__":
    main()
