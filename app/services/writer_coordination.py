"""One reentrant, cross-process writer gate for this application's data files.

Order: optional nonblocking sync request guard -> writer gate -> SQLite write
transaction -> JSON read/modify/replace. Never enter while holding a SQLite
transaction. The stable lock file must not be deleted while workers are running.
File locks are released by the OS if a worker exits unexpectedly.
"""
from contextlib import contextmanager
import errno
from functools import wraps
from inspect import signature
import os
from pathlib import Path
from threading import RLock, local
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

WRITER_LOCK_PATH = Path(__file__).resolve().parents[2] / ".catalog-writer.lock"
_thread_gate = RLock()
_state = local()


@contextmanager
def catalog_writer():
    with _thread_gate:
        if getattr(_state, "depth", 0):
            _state.depth += 1
            try:
                yield
            finally:
                _state.depth -= 1
            return
        WRITER_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with WRITER_LOCK_PATH.open("a+b") as lock:
            if os.name == "nt":
                lock.seek(0, os.SEEK_END)
                if lock.tell() == 0:
                    lock.write(b"\0")
                    lock.flush()
                while True:
                    try:
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        time.sleep(0.02)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            _state.depth = 1
            try:
                yield
            finally:
                _state.depth = 0
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def coordinated_writer(function):
    parameters = signature(function)
    @wraps(function)
    def wrapped(*args, **kwargs):
        session = parameters.bind_partial(*args, **kwargs).arguments.get("session")
        if session is not None:
            if session.new or session.dirty or session.deleted:
                raise ValueError("Writer requires a session without pending changes")
            if session.in_transaction() and session.connection().connection.driver_connection.in_transaction:
                raise ValueError("Writer must own the SQLite transaction; acquire writer coordination first")
        with catalog_writer():
            return function(*args, **kwargs)
    return wrapped
