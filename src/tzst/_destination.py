"""Install staged archive entries without following destination links."""

import errno
import os
import shutil
import stat
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .exceptions import TzstArchiveError

if os.name == "nt":
    from ._windows import lock_directory


def _unsafe_destination(path: Path) -> TzstArchiveError:
    return TzstArchiveError(f"Refusing to write outside destination: {path}")


@contextmanager
def _open_directory(path: Path, parent_fd: int | None) -> Iterator[int | None]:
    """Open one component while every preceding component is protected."""
    if os.name == "nt":
        with lock_directory(path):
            yield None
        return

    name = path.name if parent_fd is not None else path
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _unsafe_destination(path) from error
        raise
    try:
        yield fd
    finally:
        os.close(fd)


def _mkdir(path: Path, parent_fd: int | None) -> None:
    name = path.name if parent_fd is not None else path
    try:
        os.mkdir(name, dir_fd=parent_fd)
    except FileExistsError:
        pass


class DestinationEntry:
    """A leaf in a protected directory."""

    def __init__(self, path: Path, parent_fd: int | None):
        self.path = path
        self.parent_fd = parent_fd

    def _leaf(self, name: str) -> str | Path:
        return name if self.parent_fd is not None else self.path.with_name(name)

    def stat(self) -> os.stat_result | None:
        """Inspect the leaf without resolving symlinks or Windows reparse points."""
        try:
            current = os.lstat(self._leaf(self.path.name), dir_fd=self.parent_fd)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(current.st_mode) or (
            getattr(current, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise _unsafe_destination(self.path)
        return current

    def mkdir(self) -> None:
        _mkdir(self.path, self.parent_fd)
        with _open_directory(self.path, self.parent_fd):
            pass

    def install(self, source: Path, *, replace: bool) -> None:
        """Publish an entry atomically, copying first if filesystems differ."""
        target = self._leaf(self.path.name)
        try:
            self._publish(source, target, replace=replace)
            return
        except OSError as error:
            if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
                raise

        temporary = self._leaf(f".tzst-{uuid.uuid4().hex}.tmp")
        if source.is_symlink():
            os.symlink(
                os.readlink(source),
                temporary,
                target_is_directory=source.is_dir(),
                dir_fd=self.parent_fd,
            )
        else:
            with source.open("rb") as reader:
                metadata = os.fstat(reader.fileno())
                fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                    dir_fd=self.parent_fd,
                )
                try:
                    with os.fdopen(fd, "wb") as writer:
                        shutil.copyfileobj(reader, writer)
                        writer.flush()
                        if os.name != "nt":
                            os.fchmod(writer.fileno(), stat.S_IMODE(metadata.st_mode))
                            os.utime(
                                writer.fileno(),
                                ns=(metadata.st_atime_ns, metadata.st_mtime_ns),
                            )
                except BaseException:
                    os.unlink(temporary, dir_fd=self.parent_fd)
                    raise

        try:
            self._publish(temporary, target, replace=replace, source_fd=self.parent_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.parent_fd)
            except FileNotFoundError:
                pass

    def _publish(
        self,
        source: str | Path,
        target: str | Path,
        *,
        replace: bool,
        source_fd: int | None = None,
    ) -> None:
        if replace:
            os.replace(source, target, src_dir_fd=source_fd, dst_dir_fd=self.parent_fd)
        elif os.name == "nt":
            os.rename(source, target)
        else:
            os.link(
                source,
                target,
                src_dir_fd=source_fd,
                dst_dir_fd=self.parent_fd,
                follow_symlinks=False,
            )


@contextmanager
def destination_directory(path: Path) -> Iterator[tuple[Path, int | None]]:
    """Pin the caller-supplied destination before publishing archive entries."""
    path = Path(os.path.abspath(path))
    if path.parent != path:
        path = path.parent.resolve() / path.name

    with ExitStack() as stack:
        current = Path(path.anchor)
        parent_fd = (
            None
            if os.name == "nt"
            else stack.enter_context(_open_directory(current, None))
        )
        for part in path.parts[1:]:
            current /= part
            _mkdir(current, parent_fd)
            parent_fd = stack.enter_context(_open_directory(current, parent_fd))
        yield path, parent_fd


@contextmanager
def destination_entry(
    base: Path, base_fd: int | None, relative: Path
) -> Iterator[DestinationEntry]:
    if (
        relative.anchor
        or not relative.parts
        or any(
            part == ".."
            or (os.name == "nt" and (":" in part or part != part.rstrip(" .")))
            for part in relative.parts
        )
    ):
        raise _unsafe_destination(base / relative)

    with ExitStack() as stack:
        parent, parent_fd = base, base_fd
        for part in relative.parts[:-1]:
            parent /= part
            _mkdir(parent, parent_fd)
            parent_fd = stack.enter_context(_open_directory(parent, parent_fd))
        yield DestinationEntry(parent / relative.name, parent_fd)
