import os
import signal
import subprocess
import sys
import threading
import time


def signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


def supervise(config, stop):
    delay = 1
    command = [sys.executable, "-m", "yuandianome", "--config", config, "run"]
    while not stop.is_set():
        started = time.monotonic()
        try:
            child = subprocess.Popen(command, start_new_session=True)
        except OSError as error:
            print("recorder launch failed:", error, file=sys.stderr)
        else:
            while child.poll() is None:
                if stop.wait(0.2):
                    signal_group(child.pid, signal.SIGTERM)
                    try:
                        child.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        signal_group(child.pid, signal.SIGKILL)
                        child.wait()
                    break
            signal_group(child.pid, signal.SIGKILL)
            if stop.is_set():
                return
            print("recorder exited:", child.returncode, file=sys.stderr)
        if time.monotonic() - started >= 60:
            delay = 1
        if stop.wait(delay):
            return
        delay = min(30, delay * 2)


def main(pidfile, config):
    import fcntl

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    with open(pidfile, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        handle.truncate(0)
        handle.write(str(os.getpid()) + "\n")
        handle.flush()
        try:
            supervise(config, stop)
        finally:
            handle.truncate(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
