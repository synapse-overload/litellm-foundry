"""Private, same-volume atomic UTF-8 file publication."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import sys
import tempfile


def _reject_links(path: Path) -> None:
    """Refuse a path that passes through a symbolic link or Windows junction."""
    for component in reversed((path, *path.parents)):
        is_junction = hasattr(os.path, "isjunction") and os.path.isjunction(component)

        if component.is_symlink() or is_junction:
            raise OSError(f"Refusing symbolic link or junction: {component}")


def atomic_write(path: Path, text: str, *, replace: bool = True) -> None:
    """Publish a private file; replace=False atomically fails if it already exists.

    The parent must not be controlled by an untrusted writer. Temporary contents
    are protected by a newly created private directory, not by the parent's ACL.
    """
    if os.name == "nt" and sys.version_info < (3, 13):
        raise OSError("Private Windows directories require Python 3.13 or newer.")

    path = Path(os.path.abspath(path))

    # Check before and after creating the parent, in case it appeared as a link.
    _reject_links(path.parent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_links(path.parent)

    if replace:
        _reject_links(path)

    with tempfile.TemporaryDirectory(prefix=".private-", dir=path.parent) as directory:
        source = Path(directory) / "content"
        _write_new_file(source, text)

        # Check once more immediately before publishing.
        _reject_links(path.parent)
        if replace:
            _reject_links(path)
            os.replace(source, path)
        else:
            os.link(source, path)


def _write_new_file(path: Path, text: str) -> None:
    """Create a file only the owner can read, with LF line endings."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        stream = os.fdopen(descriptor, "w", encoding="utf-8", newline="\n")
    except BaseException:
        os.close(descriptor)
        raise

    with stream:
        stream.write(text)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Serialize local writers; the OS releases the lock even if the process dies."""
    _reject_links(path)

    if not path.exists():
        # FileExistsError: another writer created the lock file first.
        with suppress(FileExistsError):
            atomic_write(path, "0", replace=False)

    _reject_links(path)

    with path.open("r+b") as stream:
        try:
            # sys.platform, not os.name, so that mypy can follow the branch.
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise BlockingIOError(f"Another operation holds {path.name}.") from error

        yield
