"""Private disposable files for the two-core and loopback relay tests."""
import shutil
import tempfile


def temporary_store():
    # Keep real SQLite transactions, fsync and reopen tests. Avoid making
    # local HTTP timeouts depend on unrelated disk traffic on busy Linux hosts.
    try:
        if shutil.disk_usage("/dev/shm").free >= 16 << 20:
            return tempfile.TemporaryDirectory(dir="/dev/shm")
    except OSError:
        pass  # macOS or an unavailable shared memory mount
    return tempfile.TemporaryDirectory()
