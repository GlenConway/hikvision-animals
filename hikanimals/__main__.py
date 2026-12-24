import multiprocessing
import os
import threading

import uvicorn

from . import auth, config, store, worker


def serve():
    """One app on two ports. auth.py asks for a password on every port but the home one."""
    ports = [uvicorn.Config("hikanimals.web:app", host="0.0.0.0", port=p, access_log=False) for p in (config.PORT, config.LOGIN_PORT)]
    uvicorn.Server(ports[0]).run(sockets=[p.bind_socket() for p in ports])


def main():
    if not config.CAMERAS or not config.CAMERA_PASSWORD:
        raise SystemExit("Set CAMERAS and CAMERA_PASSWORD. See .env.example.")
    auth.check_settings()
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
