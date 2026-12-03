"""OS-released process lease, including recovery after a killed node."""
import os
from pathlib import Path
import time


class FileLease:
    def __init__(self, database, *, wait=0, busy_message="database is in use; stop its node before offline maintenance"):
        path = Path(str(database) + ".owner")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = path.open("a+b")
        if self.file.seek(0, 2) == 0:
            self.file.write(b" ")
            self.file.flush()
        self.file.seek(0)
        deadline = time.monotonic() + wait
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError(busy_message) from error
                    time.sleep(min(0.1, remaining))
        except BaseException:
            self.file.close()
            raise

    def close(self):
        if not self.file.closed:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_UN)
            self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
