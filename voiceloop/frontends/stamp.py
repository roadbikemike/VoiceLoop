"""Put a time stamp at the start of every console line: `stamp.install()` once, at start-up.

Works on whatever is printed (logs, streamed answers, other threads): a line is stamped when its first character
arrives, so an answer streamed in pieces gets one stamp, and blank lines stay blank."""
import sys
import threading
import time


class Stamped:
    def __init__(self, stream, fmt="%H:%M:%S"):
        self.stream, self.fmt = stream, fmt
        self.at_start = True
        self.lock = threading.Lock()

    def write(self, text):
        with self.lock:
            out = []
            for piece in text.splitlines(keepends=True):
                if self.at_start and piece not in ("\n", "\r\n"):
                    out.append(time.strftime(self.fmt) + " ")
                out.append(piece)
                self.at_start = piece.endswith("\n")
            return self.stream.write("".join(out))

    def __getattr__(self, name):  # flush, fileno, isatty, encoding ...
        return getattr(self.stream, name)


def install():
    if not isinstance(sys.stdout, Stamped):
        sys.stdout = Stamped(sys.stdout)
