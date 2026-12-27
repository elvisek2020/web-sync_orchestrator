"""Cíl přenosu: vzdálený NAS přes SFTP, nebo lokální složka (přenosový disk, lokální pár, testy).

Obě třídy mají stejné rozhraní; cesty jsou relativní k rootu cíle (bajty jako ze skenu).
"""
from __future__ import annotations

import errno
import os
import posixpath
import stat
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Protocol

import paramiko
from paramiko.sftp import CMD_WRITE, int64

from app.scan.common import ScanError
from app.scan.sftp import SftpSession

# Dočasná přípona rozpracovaného souboru — na cíli nikdy nezůstane napůl nahraný soubor.
PART_SUFFIX = ".syncpart"


def as_str(path: bytes) -> str:
    """Cesta ze skenu (bajty) jako text pro souborové API."""
    return path.decode("utf-8", "surrogateescape")


def part_name(rel: str) -> str:
    head, tail = posixpath.split(rel)
    return posixpath.join(head, f".{tail}{PART_SUFFIX}")


class Target(Protocol):
    def connect(self) -> None: ...
    def close(self) -> None: ...
    def size(self, rel: str) -> int | None: ...
    def makedirs(self, rel_dir: str) -> None: ...
    def open_write(self, rel: str, offset: int): ...                 # context manager s write()
    def finish_write(self, f) -> None: ...                           # vše opravdu zapsané, jinak výjimka
    def read_range(self, rel: str, offset: int, length: int) -> bytes: ...
    def connection_lost(self, e: Exception) -> bool: ...             # výpadek spojení (ne chyba souboru)?
    def replace(self, src_rel: str, dst_rel: str) -> None: ...
    def set_mtime(self, rel: str, mtime: float) -> None: ...
    def remove(self, rel: str) -> None: ...
    def remove_empty_dirs(self, rel_dir: str) -> None: ...


class SftpWriter:
    """Zápis souboru přes SFTP s klouzavým oknem nepotvrzených bloků.

    Vlastní pipelining místo paramiko `set_pipelined`: ten odpovědi serveru u posledních bloků vůbec
    nekontroluje (chyba zápisu nechá v souboru díru z nul) a po každých ~3 MB čeká na všechny, takže
    linka stojí. Tady se každý blok potvrdí a po chybě serveru se soubor zkrátí na potvrzenou část —
    další pokus tak bezpečně naváže. Používá interní API paramiko (viz verze v requirements.txt).
    """

    BLOCK = 32 * 1024
    WINDOW = 256                  # bloků na cestě (8 MB)

    def __init__(self, sftp: paramiko.SFTPClient, path: str, offset: int):
        self._sftp = sftp
        self._file = sftp.open(path, "r+" if offset else "w")
        self._pos = self._acked = offset
        self._pending: deque[tuple[int, int]] = deque()      # (číslo požadavku, konec bloku v souboru)
        self._broken = False

    def write(self, data: bytes) -> None:
        for i in range(0, len(data), self.BLOCK):
            block = data[i:i + self.BLOCK]
            number = self._sftp._async_request(type(None), CMD_WRITE, self._file.handle, int64(self._pos), block)
            self._pos += len(block)
            self._pending.append((number, self._pos))
            while self._pending and (len(self._pending) > self.WINDOW or self._sftp.sock.recv_ready()):
                self._confirm()

    def _confirm(self) -> None:
        number, end = self._pending.popleft()
        try:
            self._sftp._read_response(number)                # chybový stav = výjimka
        except Exception:
            self._broken = True
            raise
        if not self._broken:
            self._acked = end

    def finish(self) -> None:
        while self._pending:
            self._confirm()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            self._file.close()
            return False
        if isinstance(exc, (paramiko.SSHException, EOFError, TimeoutError)):
            return False                                     # spojení je pryč — není s kým mluvit
        try:
            while self._pending:                             # doběhnout, co už je na cestě
                try:
                    self._confirm()
                except (paramiko.SSHException, EOFError, TimeoutError):
                    raise
                except OSError:
                    if self._sftp.get_channel().closed:
                        raise
            if self._broken:
                self._file.truncate(self._acked)
            self._file.close()
        except Exception:  # noqa: BLE001 — platí původní chyba
            pass
        return False


class SftpTarget:
    def __init__(self, host: dict, root: str):
        self.session = SftpSession(host["host"], int(host["port"]), host["username"], host["password"])
        self.root = "/" + root.strip("/") if root.strip("/") else "/"

    def _abs(self, rel: str) -> str:
        return posixpath.join(self.root, rel) if rel else self.root

    @property
    def sftp(self) -> paramiko.SFTPClient:
        if self.session.sftp is None:
            self.session.connect()
        return self.session.sftp

    def connect(self) -> None:
        self.session.connect()

    def close(self) -> None:
        self.session.close()

    def size(self, rel: str) -> int | None:
        try:
            return self.sftp.stat(self._abs(rel)).st_size
        except FileNotFoundError:
            return None

    def makedirs(self, rel_dir: str) -> None:
        path = self.root
        for part in [p for p in rel_dir.split("/") if p]:
            path = posixpath.join(path, part)
            try:
                if not stat.S_ISDIR(self.sftp.stat(path).st_mode):
                    raise OSError(errno.ENOTDIR, f"{path} není složka")
            except FileNotFoundError:
                self.sftp.mkdir(path)

    def open_write(self, rel: str, offset: int):
        return SftpWriter(self.sftp, self._abs(rel), offset)

    def finish_write(self, f) -> None:
        f.finish()

    def read_range(self, rel: str, offset: int, length: int) -> bytes:
        with self.sftp.open(self._abs(rel), "rb") as f:
            return b"".join(f.readv([(offset, length)]))

    def connection_lost(self, e: Exception) -> bool:
        if isinstance(e, (paramiko.SSHException, EOFError, TimeoutError, ConnectionError, ScanError)):
            return True
        if not isinstance(e, OSError):
            return False
        transport = self.session.client.get_transport() if self.session.client else None
        return not (transport and transport.is_active() and self.session.sftp
                    and not self.session.sftp.get_channel().closed)

    def replace(self, src_rel: str, dst_rel: str) -> None:
        src, dst = self._abs(src_rel), self._abs(dst_rel)
        try:
            self.sftp.posix_rename(src, dst)          # OpenSSH rozšíření: přepíše cíl atomicky
        except OSError as e:
            if self.connection_lost(e):
                raise                                 # server mohl přejmenování přesto dokončit — nic nemazat
            if self.size(dst_rel) is not None:
                self.sftp.remove(dst)
            self.sftp.rename(src, dst)

    def set_mtime(self, rel: str, mtime: float) -> None:
        self.sftp.utime(self._abs(rel), (mtime, mtime))

    def remove(self, rel: str) -> None:
        self.sftp.remove(self._abs(rel))

    def remove_empty_dirs(self, rel_dir: str) -> None:
        while rel_dir:
            try:
                self.sftp.rmdir(self._abs(rel_dir))   # smaže jen prázdnou složku
            except OSError:
                return
            rel_dir = posixpath.dirname(rel_dir)


class LocalWriter:
    """Zápis na lokální disk, který data průběžně posílá z paměti na disk.

    Bez toho by se několik GB nejdřív vešlo do paměti NASu a průběh by pak u konce souboru dlouho stál.
    """

    SYNC_EVERY = 64 * 1024 * 1024

    def __init__(self, path: str, offset: int):
        self._path = path
        self._file = open(path, "r+b" if offset else "wb")
        self._file.seek(offset)
        self._pos = offset
        self._synced = 0                                     # potvrzeno diskem v tomhle běhu (navázaná část ne)
        self._requested = offset                             # po kolik se naposledy žádalo o zápis na disk
        self._broken = False
        self._pool: ThreadPoolExecutor | None = None
        self._sync: tuple[Future, int] | None = None

    def write(self, data: bytes) -> None:
        self._guard(self._file.write, data)
        self._pos += len(data)
        if self._pos - self._requested >= self.SYNC_EVERY:
            self._wait()
            self._guard(self._file.flush)
            self._pool = self._pool or ThreadPoolExecutor(1, thread_name_prefix="disk-sync")
            self._sync = (self._pool.submit(getattr(os, "fdatasync", os.fsync), self._file.fileno()), self._pos)
            self._requested = self._pos

    def _guard(self, fn, *args):
        try:
            return fn(*args)
        except OSError:
            self._broken = True
            raise

    def _wait(self) -> None:
        if self._sync:
            (sync, pos), self._sync = self._sync, None
            self._guard(sync.result)                         # chyba zápisu na disk = výjimka
            self._synced = pos

    def finish(self) -> None:
        # data opravdu na disku dřív, než se soubor přejmenuje (USB disk se může odpojit)
        self._wait()
        self._guard(self._file.flush)
        self._guard(os.fsync, self._file.fileno())
        self._synced = self._pos

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._wait()
        except OSError:
            pass                                             # poznamenáno v _broken
        if self._pool:
            self._pool.shutdown(wait=True)
        try:
            self._guard(self._file.close)
        except OSError:
            if exc is None:
                raise
        if self._broken:
            # Jádro chybu zápisu ohlásí jen jednou a data v paměti vypadají v pořádku → navázat se smí
            # jen za poslední částí, kterou disk potvrdil.
            try:
                os.truncate(self._path, self._synced)
            except OSError:
                try:
                    os.remove(self._path)
                except OSError:
                    pass
        return False


class LocalTarget:
    def __init__(self, root: str):
        self.root = root

    def _abs(self, rel: str) -> str:
        return os.path.join(self.root, rel) if rel else self.root

    def connect(self) -> None:
        if not os.path.isdir(self.root):
            raise FileNotFoundError(self.root)

    def close(self) -> None:
        pass

    def size(self, rel: str) -> int | None:
        try:
            return os.stat(self._abs(rel)).st_size
        except FileNotFoundError:
            return None

    def makedirs(self, rel_dir: str) -> None:
        os.makedirs(self._abs(rel_dir), exist_ok=True)

    def open_write(self, rel: str, offset: int):
        return LocalWriter(self._abs(rel), offset)

    def finish_write(self, f) -> None:
        f.finish()

    def read_range(self, rel: str, offset: int, length: int) -> bytes:
        with open(self._abs(rel), "rb") as f:
            f.seek(offset)
            return f.read(length)

    def connection_lost(self, e: Exception) -> bool:
        return False

    def replace(self, src_rel: str, dst_rel: str) -> None:
        os.replace(self._abs(src_rel), self._abs(dst_rel))

    def set_mtime(self, rel: str, mtime: float) -> None:
        os.utime(self._abs(rel), (mtime, mtime))

    def remove(self, rel: str) -> None:
        os.remove(self._abs(rel))

    def remove_empty_dirs(self, rel_dir: str) -> None:
        while rel_dir:
            try:
                os.rmdir(self._abs(rel_dir))
            except OSError:
                return
            rel_dir = os.path.dirname(rel_dir)

