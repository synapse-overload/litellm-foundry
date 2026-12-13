"""Private, same-volume atomic UTF-8 file publication."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile


def _reject_links(path):
    for component in reversed((path, *path.parents)):
        if component.is_symlink() or (hasattr(os.path, "isjunction")
                                      and os.path.isjunction(component)):
            raise OSError(f"Refusing symbolic link or junction: {component}")


def atomic_write(path: Path, text: str, *, replace: bool = True) -> None:
    """Publish a private file; replace=False atomically fails if it already exists.

    The parent must not be controlled by an untrusted writer. Temporary contents
    are protected by a newly created private directory, not by the parent's ACL.
    """
    if os.name == "nt" and sys.version_info < (3, 13):
        raise OSError("Private Windows directories require Python 3.13 or newer.")
    path = Path(os.path.abspath(path))
    _reject_links(path.parent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_links(path.parent)
    if replace:
        _reject_links(path)
    with tempfile.TemporaryDirectory(prefix=".private-", dir=path.parent) as directory:
        source = Path(directory) / "content"
        fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(text)
        _reject_links(path.parent)
        if replace:
            _reject_links(path)
            os.replace(source, path)
        else:
            os.link(source, path)


@contextmanager
def exclusive_lock(path):
    """Serialize local writers; the OS releases the lock even if the process dies."""
    _reject_links(path)
    if not path.exists():
        try:
            atomic_write(path, "0", replace=False)
        except FileExistsError:
            pass
    _reject_links(path)
    with path.open("r+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise BlockingIOError(f"Another operation holds {path.name}.") from error
        yield
