"""In-process byte pipes for adapter contract peers; no installed CLI required."""

import json
import os
from subprocess import DEVNULL, TimeoutExpired
from threading import Event, Thread
from time import monotonic, sleep


def _pipes():
    r, w = os.pipe()
    return os.fdopen(r, "rb"), os.fdopen(w, "wb")


class PipeProcess:
    def __init__(self, handler, **options):
        source, self.stdin = _pipes()
        self.stdout, out = _pipes()
        self.stderr, err = _pipes()
        if options.get("stderr") == DEVNULL:
            self.stderr.close()
        self.stop, self.done, self.error = Event(), Event(), None

        def drive():
            try:
                with source, out, err:
                    handler(source, out, self.stop)
            except (OSError, ValueError) as exc:
                if not self.stop.is_set():
                    self.error = exc
            except Exception as exc:
                self.error = exc
            finally:
                self.done.set()

        Thread(target=drive, daemon=True).start()

    def poll(self):
        return self.wait() if self.done.is_set() else None

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise TimeoutExpired("fixture", timeout)
        return int(self.stop.is_set() or self.error is not None)

    def terminate(self):
        if not self.done.is_set():
            self.stop.set()
        self.stdin.close()

    kill = terminate


def write_json(pipe, **fields):
    pipe.write(json.dumps(fields).encode() + b"\n")
    pipe.flush()


def until(predicate):
    deadline = monotonic() + 3
    while not predicate():
        if monotonic() >= deadline:
            raise AssertionError("Timed out waiting for fixture")
        sleep(0.005)
