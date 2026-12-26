from __future__ import annotations

import asyncio
import grp
import io
import logging
import os.path
import pwd
import stat as _stat
import time
import warnings
import weakref
from collections import defaultdict
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Callable, TypeVar, cast
from urllib.parse import urlsplit

from fsspec.asyn import AsyncFileSystem, _run_coros_in_chunks, sync, sync_wrapper
from fsspec.exceptions import FSTimeoutError
from fsspec.spec import AbstractBufferedFile
from XRootD import client
from XRootD.client.flags import (
    DirListFlags,
    MkDirFlags,
    OpenFlags,
    QueryCode,
    StatInfoFlags,
)
from XRootD.client.responses import HostList, XRootDStatus


class ErrorCodes(IntEnum):
    INVALID_PATH = 400


def _url_for_error(url: str) -> str:
    """Keep the endpoint and path, omitting user info and opaque parameters."""
    prefixes = ("root://", "roots://", "xroot://", "xroots://")
    while True:
        scheme, _, location = url.partition("://")
        authority, slash, path = location.partition("/")
        if "?" in authority:
            authority, _, query = authority.partition("?")
            # XRootD also accepts '?' in user info. A later '@' makes it
            # impossible to tell whether the apparent host is query data.
            if "@" in query:
                return "<invalid URL>"
            # Any slash after the query delimiter belongs to the query.
            slash = path = ""
        # A literal '#' in user info would end the authority in urlsplit.
        host = authority.rpartition("@")[2]
        try:
            endpoint = urlsplit(f"{scheme}://{host}")
            if not endpoint.hostname or endpoint.netloc != host:
                return "<invalid URL>"
            _ = endpoint.port  # Validate the port without adding a default.
        except ValueError:
            return "<invalid URL>"

        # A fully qualified path may have been prefixed with the endpoint again.
        nested = path.lstrip("/")
        if not nested.lower().startswith(prefixes):
            # A literal '#' is part of an XRootD filename.
            return endpoint.geturl() + slash + path.partition("?")[0]
        url = nested


T = TypeVar("T")
# TODO: Protocol typing when kwargs is supported


def _async_wrap(
    func: Callable[..., XRootDStatus | tuple[XRootDStatus, T]],
) -> Callable[..., Coroutine[Any, Any, tuple[XRootDStatus, T]]]:
    """Wraps pyxrootd functions to run asynchronously. Returns an async callable

    Parameters
    ----------
    func: XRootD function that implements, needs to have a callback option

    Returns
    -------
    A function with the same signature as func, but with an implicit `callback` argument
    """
    future: asyncio.Future[tuple[XRootDStatus, T]] = (
        asyncio.get_running_loop().create_future()
    )

    def callback(status: XRootDStatus, content: T, servers: HostList) -> None:
        if future.cancelled():
            return
        loop = future.get_loop()
        try:
            loop.call_soon_threadsafe(future.set_result, (status, content))
        except Exception as exc:
            loop.call_soon_threadsafe(future.set_exception, exc)

    async def wrapped(*args: Any, **kwargs: Any) -> tuple[XRootDStatus, T]:
        submit_status: XRootDStatus = func(*args, **kwargs, callback=callback)
        if not submit_status.ok:
            raise OSError(
                f"Failed to submit {func!r} request: {submit_status.message.strip()}"
            )
        return await future

    return wrapped


def _chunks_to_vectors(
    file_ranges: list[tuple[int, int]],
    max_num_chunks: int,
    max_chunk_size: int,
) -> list[list[tuple[int, int]]]:
    """Reformats chunks to work with pyxrootd vector_read()

    Parameters
    ----------
    file_ranges: list of 2-tuples, each with a start and end position
    max_num_chunks: int, max # of chunks per vector_read allowed
    max_chunk_size: int, max size of chunk allowed

    Returns
    -------
    A list of vectors. Each vector is a list of tuples.
    Each tuple contains the start position and length of chunk.
    Note the format of the returned tuples is different from the given tuples.
    """

    def split_convert_range(start: int, stop: int) -> Iterable[tuple[int, int]]:
        last = start
        for pos in range(start + max_chunk_size, stop, max_chunk_size):
            yield (last, pos - last)
            last = pos
        yield (last, stop - last)

    groups = []
    grp = []
    for start, stop in file_ranges:
        for r in split_convert_range(start, stop):
            grp.append(r)
            if len(grp) == max_num_chunks:
                groups.append(grp)
                grp = []
    groups.append(grp)
    return groups


def _vectors_to_chunks(
    chunks: list[tuple[int, int]], result_bufs: list[list[Any]]
) -> list[bytes]:
    """Reformats the results of vector_read

    Parameters
    ----------
    chunks: list of 2-tuples, each in format (start, end)
    result_bufs: list of VectorReadInfo objects from pyxrootd

    Returns
    -------
    List of bytes
    """
    subchunks = (buf for buffers in result_bufs for buf in buffers)

    deets: list[bytes] = []
    for chunk in chunks:
        chunk_length = chunk[1] - chunk[0]
        chunk_data = b""
        while len(chunk_data) < chunk_length:
            chunk_data += next(subchunks).buffer
        deets.append(chunk_data)
    return deets


@dataclass
class _CacheItem:
    accessed: float
    handle: client.File


class ReadonlyFileHandleCache:
    def __init__(self, loop: Any, max_items: int | None, ttl: int):
        self.loop = loop
        self._max_items = max_items
        self._ttl = int(ttl)
        self._cache: dict[str, _CacheItem] = {}
        sync(loop, self._start_pruner)
        weakref.finalize(self, self._close_all, loop, self._cache)

    @staticmethod
    def _close_all(loop: Any, cache: dict[str, _CacheItem]) -> None:
        if loop is not None and loop.is_running():

            async def closure() -> None:
                await asyncio.gather(
                    *(_async_wrap(item.handle.close)() for item in cache.values())
                )

            try:
                sync(loop, closure, timeout=0.5)
            except (TimeoutError, FSTimeoutError, NotImplementedError):
                pass
        else:
            # fire and forget
            for item in cache.values():
                item.handle.close(callback=lambda *args: None)
        cache.clear()

    def close_all(self) -> None:
        self._close_all(self.loop, self._cache)

    async def _close(self, url: str, timeout: int) -> None:
        item = self._cache.pop(url, None)
        if item:
            status, _ = await _async_wrap(item.handle.close)(timeout=timeout)
            if not status.ok:
                raise OSError(
                    f"Failed to close file {_url_for_error(url)}: {status.message}"
                )

    close = sync_wrapper(_close)

    async def _start_pruner(self) -> None:
        self._prune_task = asyncio.create_task(self._pruner())

    async def _pruner(self) -> None:
        while True:
            await self._prune_cache(self._ttl // 2)
            await asyncio.sleep(self._ttl)

    async def _prune_cache(self, timeout: int) -> None:
        now = time.monotonic()
        oldest_keys = sorted((item.accessed, key) for key, item in self._cache.items())
        to_close = []
        if self._max_items:
            to_close += oldest_keys[: -self._max_items]
            oldest_keys = oldest_keys[-self._max_items :]
        for last_access, key in oldest_keys:
            if now - last_access > self._ttl:
                to_close.append((last_access, key))
        await asyncio.gather(*(self._close(key, timeout) for _, key in to_close))

    async def _open(self, url: str, timeout: int) -> Any:  # client.File
        if url in self._cache:
            item = self._cache[url]
            item.accessed = time.monotonic()
            return item.handle
        handle = client.File()
        status, _ = await _async_wrap(handle.open)(
            url,
            OpenFlags.READ,
            timeout=timeout,
        )
        if not status.ok:
            raise OSError(
                f"Failed to open file {_url_for_error(url)}: {status.message}"
            )
        self._cache[url] = _CacheItem(accessed=time.monotonic(), handle=handle)
        await self._prune_cache(timeout)
        return handle


def _flags_to_mode(flags: StatInfoFlags) -> int:
    """Convert XRootD ``StatInfoFlags`` to a POSIX ``st_mode`` integer.

    XRootD exposes three relevant bits: ``IS_DIR``, ``IS_READABLE``, and
    ``IS_WRITABLE``.  The mapping used here follows the convention applied by
    gfal2-util and the EOS storage system:

    * Readable directory → ``dr-xr-xr-x`` (0o40555)
    * Readable regular file → ``-r--r--r--`` (0o100444)
    * Writable adds user-write (0o200) on top of the above.
    * Files/directories that are neither readable nor writable → mode 0.
    """
    if flags & StatInfoFlags.IS_DIR:
        ftype = _stat.S_IFDIR
        # Directories need the execute bit to be traversable.
        perms = (0o555 if flags & StatInfoFlags.IS_READABLE else 0) | (
            0o200 if flags & StatInfoFlags.IS_WRITABLE else 0
        )
    elif flags & StatInfoFlags.OTHER:
        # Symlinks and other special files — preserve type, no permissions.
        ftype = _stat.S_IFLNK
        perms = 0
    else:
        ftype = _stat.S_IFREG
        perms = (0o444 if flags & StatInfoFlags.IS_READABLE else 0) | (
            0o200 if flags & StatInfoFlags.IS_WRITABLE else 0
        )
    return ftype | perms


def _flags_to_type(flags: StatInfoFlags) -> tuple[str, int]:
    if flags & StatInfoFlags.IS_DIR:
        return "directory", _stat.S_IFDIR
    if flags & StatInfoFlags.OTHER:
        return "other", _stat.S_IFLNK
    return "file", _stat.S_IFREG


def _statinfo_mode(statinfo: Any, file_type: int) -> int:
    mode = getattr(statinfo, "mode", None)
    if mode not in (None, ""):
        try:
            return file_type | (int(str(mode), 8) & 0o7777)
        except ValueError:
            pass
    return _flags_to_mode(statinfo.flags)


def _get_uid(owner: Any) -> int:
    if owner in (None, ""):
        return 0
    try:
        return pwd.getpwnam(str(owner)).pw_uid
    except (KeyError, TypeError):
        return 0


def _get_gid(group: Any) -> int:
    if group in (None, ""):
        return 0
    try:
        return grp.getgrnam(str(group)).gr_gid
    except (KeyError, TypeError):
        return 0


def _statinfo_to_info(path: str, statinfo: Any) -> dict[str, Any]:
    ftype, file_type = _flags_to_type(statinfo.flags)
    mtime = getattr(statinfo, "mtime", getattr(statinfo, "modtime", 0))
    owner = getattr(statinfo, "owner", "")
    group = getattr(statinfo, "group", "")

    info = {
        "name": path,
        "size": statinfo.size,
        "type": ftype,
        "mtime": mtime,
        "mode": _statinfo_mode(statinfo, file_type),
        "uid": _get_uid(owner),
        "gid": _get_gid(group),
        "nlink": getattr(statinfo, "nlink", 1),
        "atime": getattr(statinfo, "atime", mtime),
        "ctime": getattr(statinfo, "ctime", mtime),
        "owner": owner,
        "group": group,
    }
    inode = getattr(statinfo, "id", None)
    if inode is not None:
        try:
            info["ino"] = int(inode)
        except ValueError:
            info["ino"] = inode
    return info


class XRootDFileSystem(AsyncFileSystem):  # type: ignore[misc]
    protocol = "root"
    root_marker = "/"
    default_timeout = 0
    async_impl = True
    default_max_num_chunks = 1024
    default_max_chunk_size = 2097136

    _dataserver_info_cache: dict[str, Any] = defaultdict(dict)

    def __init__(
        self,
        hostid: str,
        asynchronous: bool = False,
        loop: asyncio.AbstractEventLoop | None = None,
        locate_all_sources: bool = True,
        valid_sources: list[str] | None = None,
        **storage_options: Any,
    ) -> None:
        """
        Direct construction of XRootDFileSystem

        Parameters
        ----------
        hostid: str
            The hostname, optionally including port, username, or password in the
            standard format (user:pass@host.name:port)
        asynchronous: bool
            If true, synchronous methods will not be available in this instance
        loop:
            Bring your own loop (for sync methods)
        locate_all_sources = True: bool
            Only active for reading (does nothing for writing). Defaults to True.
            Finds all locations at which the file is hosted, and chooses from those. Does
            not let the redirector pick the first to respond.
        valid_sources = None: list
            If given and locate_all_sources is True, fsspec will only reject any file host
            not in this list. Entries should be of the form ie: `cmsxrootd-site1.fnal.gov`
            (no port number)
        timeout = 0: int
            Sets the xrootd client timeout in seconds. 0 means no timeout.
            This is option is part of fsspec storage_options.
        """
        super().__init__(self, asynchronous=asynchronous, loop=loop, **storage_options)
        self.timeout = storage_options.get("timeout", XRootDFileSystem.default_timeout)
        self.hostid = hostid
        self.locate_all_sources = locate_all_sources
        if valid_sources:
            self.valid_sources = valid_sources
        else:
            self.valid_sources = []
        self._myclient = client.FileSystem("root://" + hostid)
        if not self._myclient.url.is_valid():
            raise ValueError(f"Invalid hostid: {hostid!r}")
        storage_options.setdefault("listing_expiry_time", 0)
        self.storage_options = storage_options
        self._readonly_filehandle_cache = ReadonlyFileHandleCache(
            self.loop,
            max_items=storage_options.get("filehandle_cache_size", 256),
            ttl=storage_options.get("filehandle_cache_ttl", 30),
        )

    def invalidate_cache(self, path: str | None = None) -> None:
        if path is None:
            self.dircache.clear()
            self._readonly_filehandle_cache.close_all()
        else:
            try:
                del self.dircache[path]
            except KeyError:
                pass
            self._readonly_filehandle_cache.close(
                self.unstrip_protocol(path), self.timeout
            )

    @staticmethod
    def _get_kwargs_from_urls(u: str) -> dict[Any, Any]:
        url = client.URL(u)
        # The hostid encapsulates user,pass,host,port in one string
        return {"hostid": url.hostid}

    @classmethod
    def _strip_protocol(cls, path: str | list[str]) -> Any:
        if isinstance(path, str):
            if path.startswith(cls.protocol):
                return client.URL(path).path_with_params.rstrip("/") or cls.root_marker
            # assume already stripped
            return path.rstrip("/") or cls.root_marker
        elif isinstance(path, list):
            return [cls._strip_protocol(item) for item in path]
        else:
            raise ValueError("Strip protocol not given string or list")

    def unstrip_protocol(self, name: str) -> str:
        prefix = f"{self.protocol}://{self.hostid}/"
        if name.startswith(prefix):
            return name
        return prefix + name

    def _path_for_error(self, path: str) -> str:
        if not path.startswith(f"{self.protocol}://"):
            path = self.unstrip_protocol(path)
        return _url_for_error(path)

    def _path_error(self, path: str, operation: str, status: XRootDStatus) -> OSError:
        url = self._path_for_error(path)
        return OSError(f"Failed to {operation} {url}: {status.message}")

    async def _mkdir(
        self, path: str, create_parents: bool = True, **kwargs: Any
    ) -> None:
        if create_parents:
            status, _ = await _async_wrap(self._myclient.mkdir)(
                path, flags=MkDirFlags.MAKEPATH, timeout=self.timeout
            )
        else:
            status, _ = await _async_wrap(self._myclient.mkdir)(
                path, timeout=self.timeout
            )
        if not status.ok:
            raise self._path_error(path, "create directory", status)

    async def _makedirs(self, path: str, exist_ok: bool = False) -> None:
        if not exist_ok:
            if await self._exists(path):
                raise OSError(
                    f"Location {self._path_for_error(path)} already exists (exist_ok=False)"
                )
        status, _ = await _async_wrap(self._myclient.mkdir)(
            path, MkDirFlags.MAKEPATH, timeout=self.timeout
        )
        if not status.ok and not (status.code == ErrorCodes.INVALID_PATH and exist_ok):
            raise self._path_error(path, "create directory", status)

    def mv(
        self,
        path1: str,
        path2: str,
        recursive: bool = False,
        maxdepth: int | None = None,
        **kwargs: Any,
    ) -> None:
        """Move a file or directory using the native XRootD client."""
        status, _ = self._myclient.mv(path1, path2, timeout=self.timeout)
        if not status.ok:
            raise OSError(
                f"Failed to move {self._path_for_error(path1)} to "
                f"{self._path_for_error(path2)}: {status.message}"
            )
        self.invalidate_cache(os.path.dirname(path1))
        self.invalidate_cache(os.path.dirname(path2))

    async def _rm(
        self,
        path: str,
        recursive: bool = False,
        batch_size: int | None = None,
        **kwargs: Any,
    ) -> Any:
        # TODO: ensure the coros run in order, pyxrootd won't work otherwise
        # TODO: implement on_error
        batch_size = batch_size or self.batch_size
        path = await self._expand_path(path, recursive=recursive)
        return await _run_coros_in_chunks(
            [self._rm_file(p, **kwargs) for p in reversed(path)],
            batch_size=batch_size,
            nofiles=True,
        )

    async def _rmdir(self, path: str) -> None:
        status, _ = await _async_wrap(self._myclient.rmdir)(path, self.timeout)
        if not status.ok:
            raise self._path_error(path, "remove directory", status)

    rmdir = sync_wrapper(_rmdir)

    async def _rm_file(self, path: str, **kwargs: Any) -> None:
        status, _ = await _async_wrap(self._myclient.rm)(path, self.timeout)
        if not status.ok:
            raise self._path_error(path, "remove file", status)

    async def _touch(self, path: str, truncate: bool = False, **kwargs: Any) -> None:
        if truncate or not await self._exists(path):
            f = client.File()
            remote_path = self.unstrip_protocol(path)
            status, _ = await _async_wrap(f.open)(remote_path, OpenFlags.DELETE)
            await _async_wrap(f.close)()
            if not status.ok:
                raise self._path_error(path, "touch file", status)
        else:
            len = await self._info(path)
            status, _ = await _async_wrap(self._myclient.truncate)(
                path,
                size=len.get("size"),
                timeout=self.timeout,
            )
            if not status.ok:
                raise self._path_error(path, "touch file", status)

    touch = sync_wrapper(_touch)

    async def _chmod(self, path: str, mode: int) -> None:
        """Change file permissions (POSIX mode integer)."""
        status, _ = await _async_wrap(self._myclient.chmod)(path, mode, self.timeout)
        if not status.ok:
            raise self._path_error(path, "chmod", status)

    chmod = sync_wrapper(_chmod)

    async def _modified(self, path: str) -> Any:
        status, statInfo = await _async_wrap(self._myclient.stat)(path, self.timeout)
        return statInfo.modtime

    modified = sync_wrapper(_modified)

    async def _checksum(self, path: str, algorithm: str = "adler32") -> tuple[str, str]:
        """Query the server for the checksum of a file.

        Returns a (algorithm, value) tuple. Raises OSError if the server
        does not support checksums or if the file does not exist.
        """
        status, response = await _async_wrap(self._myclient.query)(
            QueryCode.CHECKSUM, path, self.timeout
        )
        if not status.ok:
            raise self._path_error(path, "query checksum for", status)
        text = response.decode() if isinstance(response, bytes) else response
        parts = text.strip("\x00").strip().split()
        if len(parts) < 2:
            raise OSError(
                f"Unexpected checksum response for {self._path_for_error(path)}: {text!r}"
            )
        return parts[0], parts[1]

    checksum = sync_wrapper(_checksum)

    async def _exists(self, path: str, **kwargs: Any) -> bool:
        if path in self.dircache:
            return True
        else:
            status, _ = await _async_wrap(self._myclient.stat)(path, self.timeout)
            if status.code == ErrorCodes.INVALID_PATH:
                return False
            elif not status.ok:
                raise self._path_error(path, "check status of", status)
            return True

    async def _info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        spath = os.path.split(path)
        deet = self._ls_from_cache(spath[0])
        if deet is not None and len(deet) != 0:
            for item in deet:
                if item["name"] == path:
                    # Return the full cached entry (including mtime/mode if present).
                    return cast(dict[str, Any], item)
            raise OSError(f"_ls_from_cache() failed for {self._path_for_error(path)}")
        else:
            status, deet = await _async_wrap(self._myclient.stat)(path, self.timeout)
            if not status.ok:
                raise self._path_error(path, "stat", status)
            return _statinfo_to_info(path, deet)

    async def _ls(self, path: str, detail: bool = True, **kwargs: Any) -> list[Any]:
        listing = []
        if path in self.dircache and not kwargs.get("force_update", False):
            if detail:
                listing = self._ls_from_cache(path)
                return cast(list[Any], listing)
            else:
                return [
                    os.path.basename(item["name"]) for item in self._ls_from_cache(path)
                ]
        else:
            status, deets = await _async_wrap(self._myclient.dirlist)(
                path, DirListFlags.STAT, self.timeout
            )
            if not status.ok:
                msg = status.message.lower()
                not_dir = "not a directory" in msg
                no_open = "unable to open directory" in msg
                no_entry = "no such file or directory" in msg
                if not_dir or no_open or no_entry:
                    info = await self._info(path)
                    return (
                        [info]
                        if detail
                        else [os.path.basename(info["name"].rstrip("/"))]
                    )
                raise self._path_error(path, "list directory", status)
            for item in deets:
                listing.append(_statinfo_to_info(path + "/" + item.name, item.statinfo))
            self.dircache[path] = listing
            if detail:
                return listing
            else:
                return [os.path.basename(item["name"].rstrip("/")) for item in listing]

    async def _cat_file(
        self, path: str, start: int | None, end: int | None, **kwargs: Any
    ) -> Any:
        _myFile = await self._readonly_filehandle_cache._open(
            self.unstrip_protocol(path),
            self.timeout,
        )
        n_bytes = end
        if start is not None and end is not None:
            n_bytes = end - start

        status, data = await _async_wrap(_myFile.read)(
            start or 0,
            n_bytes or 0,
            self.timeout,
        )
        if not status.ok:
            raise self._path_error(path, "read file", status)
        return data

    async def _get_file(
        self, rpath: str, lpath: str, chunk_size: int = 262_144, **kwargs: Any
    ) -> None:
        # Open the remote file for reading
        remote_file = await self._readonly_filehandle_cache._open(
            self.unstrip_protocol(rpath),
            self.timeout,
        )

        with open(lpath, "wb") as local_file:
            start: int = 0
            while True:
                # Read a chunk of content from the remote file
                status, chunk = await _async_wrap(remote_file.read)(
                    start, chunk_size, self.timeout
                )
                start += chunk_size

                if not status.ok:
                    raise self._path_error(rpath, "read file", status)

                # Break if there is no more content
                if not chunk:
                    break

                # Write the chunk to the local file
                local_file.write(chunk)

    @classmethod
    async def _get_max_chunk_info(cls, file: Any) -> tuple[int, int]:
        """Queries the XRootD server for info required for pyxrootd vector_read() function.
        Queries for maximum number of chunks and the maximum chunk size allowed by the server.

        Parameters
        ----------
        file: xrootd client.File() object

        Returns
        -------
        Tuple of max chunk size and max number of chunks. Both ints.
        """
        data_server = file.get_property("DataServer")
        if data_server == "":
            return cls.default_max_num_chunks, cls.default_max_chunk_size
        # Normalize to URL
        data_server = client.URL(data_server)
        data_server = f"{data_server.protocol}://{data_server.hostid}/"
        if data_server not in cls._dataserver_info_cache:
            fs = client.FileSystem(data_server)
            status, result = await _async_wrap(fs.query)(
                QueryCode.CONFIG, "readv_iov_max readv_ior_max"
            )
            if not status.ok:
                raise OSError(
                    f"Failed to query vector read limits at {_url_for_error(data_server)}: "
                    f"{status.message}"
                )
            try:
                max_num_chunks, max_chunk_size = map(int, result.split(b"\n", 1))
            except ValueError:
                raise OSError(
                    f"Invalid vector read limits from {_url_for_error(data_server)}: {result!r}"
                ) from None
            cls._dataserver_info_cache[data_server] = {
                "max_num_chunks": max_num_chunks,
                "max_chunk_size": max_chunk_size,
            }
        info = cls._dataserver_info_cache[data_server]
        return (info["max_num_chunks"], info["max_chunk_size"])

    async def _cat_vector_read(
        self,
        path: str,
        chunks: list[tuple[int, int]],
        batch_size: int,
    ) -> tuple[str, list[bytes]]:
        """Called by _cat_ranges() to vector read a file.

        Parameters
        ----------
        path: str, file path
        chunks: list of tuples, each in the form (start, end)
        batch_size: int, upper limit on simultainious vector reads

        Returns
        -------
        Tuple containing path name and a list of returned
        bytes in the same order as requested.
        """
        _myFile = await self._readonly_filehandle_cache._open(
            self.unstrip_protocol(path),
            self.timeout,
        )

        max_num_chunks, max_chunk_size = await self._get_max_chunk_info(_myFile)
        vectors = _chunks_to_vectors(chunks, max_num_chunks, max_chunk_size)

        coros = [_async_wrap(_myFile.vector_read)(v, self.timeout) for v in vectors]

        results = await _run_coros_in_chunks(coros, batch_size=batch_size, nofiles=True)
        result_bufs = []
        for status, buffers in results:
            if not status.ok:
                raise self._path_error(path, "vector read file", status)
            result_bufs.append(buffers)
        deets = _vectors_to_chunks(chunks, result_bufs)

        return (path, deets)

    async def _cat_ranges(
        self,
        paths: list[str],
        starts: list[int],
        ends: list[int],
        max_gap: int | None = None,
        batch_size: int | None = None,
        **kwargs: Any,
    ) -> list[bytes]:
        # TODO: on_error
        if max_gap is not None:
            # use utils.merge_offset_ranges
            raise NotImplementedError
        if not isinstance(paths, list):
            raise TypeError
        if not isinstance(starts, list):
            raise TypeError
        if not isinstance(ends, list):
            raise TypeError
        if len(starts) != len(paths) or len(ends) != len(paths):
            raise ValueError

        uniquePaths = defaultdict(list)

        for path, start, end in zip(paths, starts, ends):
            uniquePaths[path].append((start, end))

        batch_size = batch_size or self.batch_size

        coros = [
            self._cat_vector_read(key, uniquePaths[key], batch_size)
            for key in uniquePaths.keys()
        ]

        results = await _run_coros_in_chunks(coros, batch_size=batch_size, nofiles=True)

        resDict = dict(results)

        deets = [resDict[path].pop(0) for path in paths]

        return deets

    async def open_async(self, path: str, mode: str = "rb", **kwargs: Any) -> Any:
        if "b" not in mode or kwargs.get("compression"):
            raise NotImplementedError
        return self.open(path, mode, kwargs=kwargs)

    def _open(
        self,
        path: str,
        mode: str = "rb",
        block_size: int | str | None = None,
        autocommit: bool = True,
        cache_options: dict[Any, Any] | None = None,
        **kwargs: Any,
    ) -> XRootDFile:
        return XRootDFile(
            self,
            path,
            mode,
            block_size,
            autocommit,
            cache_options=cache_options,
            **kwargs,
        )

    def open(
        self,
        path: str,
        mode: str = "rb",
        block_size: int | int | None = None,
        cache_options: dict[Any, Any] | None = None,
        compression: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Returns text wrapper or XRootDFile."""

        path = self._strip_protocol(path)
        if "b" not in mode:
            mode = mode.replace("t", "") + "b"

            text_kwargs = {
                k: kwargs.pop(k)
                for k in ["encoding", "errors", "newline"]
                if k in kwargs
            }
            return io.TextIOWrapper(
                self.open(
                    path,
                    mode,
                    block_size=block_size,
                    cache_options=cache_options,
                    compression=compression,
                    **kwargs,
                ),
                **text_kwargs,
            )
        else:
            ac = kwargs.pop("autocommit", not self._intrans)
            f = self._open(
                path,
                mode=mode,
                block_size=block_size,
                autocommit=ac,
                cache_options=cache_options,
                **kwargs,
            )
            if compression is not None:
                from fsspec.compression import compr
                from fsspec.core import get_compression

                compression = get_compression(path, compression)
                compress = compr[compression]
                f = compress(f, mode=mode[0])

            if not ac and "r" not in mode:
                self.transaction.files.append(f)
            return f


class XRootDFile(AbstractBufferedFile):  # type: ignore[misc]
    def __init__(
        self,
        fs: XRootDFileSystem,
        path: str,
        mode: str = "rb",
        block_size: int | str | None = "default",
        autocommit: bool = True,
        cache_type: str = "readahead",
        cache_options: dict[Any, Any] | None = None,
        size: int | None = None,
        **kwargs: dict[Any, Any],
    ) -> None:
        from fsspec.core import caches

        self.timeout = fs.timeout
        if mode == "r+b":
            self.mode = OpenFlags.UPDATE
        elif "x" in mode:
            self.mode = OpenFlags.NEW
        elif "a" in mode:
            self.mode = OpenFlags.UPDATE
        elif "w" in mode:
            self.mode = OpenFlags.DELETE
        elif "r" in mode:
            self.mode = OpenFlags.READ
        else:
            raise NotImplementedError

        if not isinstance(path, str):
            raise ValueError(f"Path expected to be string, path: {path}")

        self.fs = fs
        # Ensure any read-only handle is closed
        fs.invalidate_cache(path)

        # Try opening with given pathname before trying to locate all sources (if requested)
        self._myFile = client.File()
        status, _n = self._myFile.open(
            fs.unstrip_protocol(path),
            self.mode,
            timeout=self.timeout,
        )
        if not status.ok and "r" in mode and self.fs.locate_all_sources:
            self._hosts = self._locate_sources(path)
            # Try hosts until you find an openable file
            for i_host in range(len(self._hosts)):
                self._myFile = client.File()
                status, _n = self._myFile.open(
                    fs.protocol + "://" + self._hosts[i_host] + "/" + path,
                    self.mode,
                    timeout=self.timeout,
                )
                if status.ok:
                    # Move hosts that tried and failed to self._dismissed_hosts
                    self._dismissed_hosts = self._hosts[:i_host]
                    self._hosts = self._hosts[i_host:]
                    break
        # If above loop cannot find source OR locate_all_sources is off and we
        # could not read file initially, end up here
        if not status.ok:
            raise fs._path_error(path, "open file", status)

        self.metaOffset = 0
        if "a" in mode:
            _stats, _deets = self._myFile.stat(timeout=self.timeout)
            self.metaOffset = _deets.size

        self.path = path
        self.mode = mode
        self.blocksize = (
            self.DEFAULT_BLOCK_SIZE if block_size in ["default", None] else block_size
        )
        self.loc = 0
        self.autocommit = autocommit
        self.end = None
        self.start = None
        self.closed = False

        if cache_options is None:
            cache_options = {}

        if "trim" in kwargs:
            warnings.warn(
                "Passing 'trim' to control the cache behavior has been"
                " deprecated. "
                "Specify it within the 'cache_options' argument instead.",
                FutureWarning,
                stacklevel=1,
            )
            cache_options["trim"] = kwargs.pop("trim")

        self.kwargs = kwargs

        if mode not in {"ab", "rb", "wb", "r+b"}:
            raise NotImplementedError("File mode not supported")
        if mode == "rb":
            if size is not None:
                self.size = size
            else:
                self.size = self.details["size"]
            self.cache = caches[cache_type](
                self.blocksize, self._fetch_range, self.size, **cache_options
            )
        else:
            self.buffer = io.BytesIO()
            self.forced = False
            self.location = None
            self.offset = 0
            self.size = self._myFile.stat()[1].size
        if mode == "r+b":
            self.cache = caches[cache_type](
                self.blocksize, self._fetch_range, self.size, **cache_options
            )
        if "a" in mode:
            self.loc = self.size

    def _locate_sources(self, logical_filename: str) -> list[str]:
        """Find hosts that have the desired file.

        Gets a list of hosts from the XRootD server that was provided when the
        XRootDFile object was instantiated. Note that this implies it will only find
        more hosts of the given file if self.fs is a redirector. Implementation of a
        solution from the Pepper project in this issue:

        (https://github.com/scikit-hep/fsspec-xrootd/issues/36).

        If valid_sources is a non-empty list in fs.storage_options, will only return domain names
        that are also in valid_sources

        Parameters
        ----------
        logical_filename: The logical filename of the file. (ex: "//store/mc/other/stuff/file.root")

        Returns
        -------
        List of domain names that host the file
        """
        myclient = self.fs._myclient
        # From Pepper:
        # The flag PrefName (to get domain names instead of IP addresses) does
        # not exist in the Python bindings. However, MAKEPATH has the same value
        status, loc = myclient.locate(logical_filename, client.flags.OpenFlags.MAKEPATH)
        if loc is None:
            raise self.fs._path_error(logical_filename, "locate file", status)
        hosts = []
        for r in loc:
            if len(r.address.split(":")) > 1:
                # Strip off the port number if necessary
                clean_address = "".join(r.address.split(":")[:-1])
            else:
                clean_address = r.address
            if (clean_address in self.fs.valid_sources) or (
                len(self.fs.valid_sources) == 0
            ):
                hosts.append(clean_address)
                logging.debug(f"Added host {clean_address} to _hosts")
            else:
                logging.debug(
                    f"Host {clean_address} not in valid_sources {self.fs.valid_sources}"
                )
        if len(hosts) == 0:
            err_msg = f"XRootD error: No hosts for file {self.fs._path_for_error(logical_filename)}"
            if self.fs.valid_sources:
                err_msg += f" matching valid sources {self.fs.valid_sources}"
            raise OSError(err_msg)
        return hosts

    def _fetch_range(self, start: int, end: int) -> Any:
        status, data = self._myFile.read(
            self.metaOffset + start, self.metaOffset + end - start, timeout=self.timeout
        )
        if not status.ok:
            raise self.fs._path_error(self.path, "read file", status)
        return data

    def _upload_chunk(self, final: bool = False) -> Any:
        status, _n = self._myFile.write(
            self.buffer.getvalue(),
            self.offset + self.metaOffset,
            self.buffer.tell(),
            timeout=self.timeout,
        )
        if not status.ok:
            raise self.fs._path_error(self.path, "write file", status)
        return status.ok

    def close(self) -> None:
        if getattr(self, "_unclosable", False):
            return
        if self.closed or not self._myFile.is_open():
            return
        if self.mode == "rb":
            self.cache = None
        else:
            if not self.forced:
                self.flush(force=True)

            if self.fs is not None:
                self.fs.invalidate_cache(self.path)
                self.fs.invalidate_cache(self.fs._parent(self.path))
        status, _n = self._myFile.close(timeout=self.timeout)
        if not status.ok:
            raise self.fs._path_error(self.path, "close file", status)
        self.closed = True

    def seek(self, loc: int, whence: int = 0) -> int:
        """Set current file location

        Parameters
        ----------
        loc: int
            byte location
        whence: {0, 1, 2}
            from start of file, current location or end of file, resp.
        """
        loc = int(loc)
        if whence == 0:
            nloc = loc
        elif whence == 1:
            nloc = self.loc + loc
        elif whence == 2:
            nloc = self.size + loc
        else:
            raise ValueError(f"invalid whence ({whence}, should be 0, 1 or 2)")
        if nloc < 0:
            raise ValueError("Seek before start of file")
        self.loc = nloc
        return self.loc

    def writable(self) -> bool:
        """Whether opened for writing"""
        return self.mode in {"wb", "ab", "xb", "r+b"} and not self.closed

    def write(self, data: bytes) -> int:
        """
        Write data to buffer.

        Buffer only sent on flush() or if buffer is greater than
        or equal to blocksize.

        Parameters
        ----------
        data: bytes
            Set of bytes to be written.
        """
        if not self.writable():
            raise ValueError("File not in write mode")
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if self.forced:
            raise ValueError("This file has been force-flushed, can only close")
        status, _n = self._myFile.write(data, self.loc, len(data), timeout=self.timeout)
        self.loc += len(data)
        self.size = max(self.size, self.loc)
        if not status.ok:
            raise self.fs._path_error(self.path, "write file", status)
        return len(data)

    def read(self, length: int = -1) -> bytes:
        """
        Return data from cache, or fetch pieces as necessary

        Parameters
        ----------
        length: int (-1)
            Number of bytes to read; if <0, all remaining bytes.
        """
        length = int(length)
        if self.mode not in {"rb", "r+b"}:
            raise ValueError("File not in read mode")
        if length < 0:
            length = self.size - self.loc
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if length == 0:
            # don't even bother calling fetch
            return b""
        # for mypy
        out = cast(bytes, self.cache._fetch(self.loc, self.loc + length))

        self.loc += len(out)
        return out
