#!/usr/bin/env python3
"""Follow a file on a fleet system live (tail -F), read-only.

    livetail.py NAME PATH        e.g. livetail.py SW_HOST1 /root/partnerdiag-0.4.00/run.log

Logs in through fleet.py's own session code (password never printed). Ctrl-C stops.
Reconnects if the link drops.
"""
import os
import shlex
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet  # noqa: E402


def follow(name, path):
    s = fleet.find(fleet.load(), name)
    c = fleet.connect(s)
    try:
        ch = c.get_transport().open_session()
        ch.get_pty(width=200)              # so the remote tail dies with the session
        ch.exec_command(f"tail -n 40 -F {shlex.quote(path)}")
        while not ch.exit_status_ready():
            if ch.recv_ready():
                sys.stdout.write(ch.recv(65536).decode("utf-8", "replace"))
                sys.stdout.flush()
            else:
                time.sleep(0.2)
    finally:
        c.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    name, path = sys.argv[1], sys.argv[2]
    print(f"== live: {name}:{path}  (Ctrl-C to stop)", flush=True)
    while True:
        try:
            follow(name, path)
        except KeyboardInterrupt:
            break
        except SystemExit as e:
            print(f"\n== {e}; retrying in 5 s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"\n== link lost ({type(e).__name__}: {e}); retrying in 5 s", flush=True)
        time.sleep(5)
