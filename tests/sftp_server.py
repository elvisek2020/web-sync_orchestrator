"""Malý SFTP server pro testy (paramiko) s řízenými poruchami: odmítnutý zápis, výpadek spojení."""
from __future__ import annotations

import os
import socket
import threading
from pathlib import Path

import paramiko

KEY = paramiko.RSAKey.generate(2048)


class _Auth(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if password == "heslo" else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def get_allowed_auths(self, username):
        return "password"


class _Handle(paramiko.SFTPHandle):
    def __init__(self, server, path, flags):
        super().__init__(flags)
        self.server, self.path = server, path
        self.fd = os.open(path, flags, 0o644)

    def write(self, offset, data):
        srv = self.server
        srv.written += len(data)
        if srv.reject_write_at is not None and offset <= srv.reject_write_at < offset + len(data):
            srv.reject_write_at = None                       # jednou odmítnout (přechodná chyba)
            return paramiko.SFTP_FAILURE
        if srv.drop_after is not None and srv.written >= srv.drop_after:
            srv.drop_after, srv.refuse = None, srv.refuse_after_drop
            srv.drop()
            return paramiko.SFTP_FAILURE
        os.pwrite(self.fd, data, offset)
        return paramiko.SFTP_OK

    def read(self, offset, length):
        return os.pread(self.fd, length, offset)

    def chattr(self, attr):
        if attr._flags & attr.FLAG_SIZE:
            os.ftruncate(self.fd, attr.st_size)
        return paramiko.SFTP_OK

    def stat(self):
        return paramiko.SFTPAttributes.from_stat(os.fstat(self.fd))

    def close(self):
        os.close(self.fd)


class _Files(paramiko.SFTPServerInterface):
    def __init__(self, server, srv: SftpServer):
        super().__init__(server)
        self.srv = srv

    def _p(self, path):
        return str(self.srv.root / path.lstrip("/"))

    def _do(self, fn, *args):
        try:
            return fn(*args) or paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._p(path)))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    lstat = stat

    def list_folder(self, path):
        folder = self._p(path)
        try:
            return [paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(folder, n)), n) for n in os.listdir(folder)]
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def open(self, path, flags, attr):
        try:
            return _Handle(self.srv, self._p(path), flags)
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def remove(self, path):
        return self._do(os.remove, self._p(path))

    def rename(self, old, new):
        return self._do(os.rename, self._p(old), self._p(new))

    posix_rename = rename

    def mkdir(self, path, attr):
        return self._do(os.mkdir, self._p(path))

    def rmdir(self, path):
        return self._do(os.rmdir, self._p(path))

    def chattr(self, path, attr):
        if attr._flags & attr.FLAG_AMTIME:
            return self._do(os.utime, self._p(path), (attr.st_atime, attr.st_mtime))
        return paramiko.SFTP_OK


class SftpServer:
    def __init__(self, root: Path):
        self.root = root
        self.reject_write_at: int | None = None              # odmítnout zápis bloku s tímto bajtem
        self.drop_after: int | None = None                   # po tolika bajtech shodit spojení
        self.refuse = 0                                      # kolik dalších spojení odmítnout…
        self.refuse_after_drop = 0                           # …a kolik po výpadku z drop_after
        self.written = self.connections = 0
        self._transports: list[paramiko.Transport] = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def host(self) -> dict:
        return {"name": "NAS2", "host": "127.0.0.1", "port": self.port, "username": "nas", "password": "heslo"}

    def _accept(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            if self.refuse > 0:
                self.refuse -= 1
                conn.close()
                continue
            self.connections += 1
            t = paramiko.Transport(conn)
            t.add_server_key(KEY)
            t.set_subsystem_handler("sftp", paramiko.SFTPServer, _Files, self)
            self._transports.append(t)
            try:
                t.start_server(server=_Auth())
            except Exception:  # noqa: BLE001
                pass

    def drop(self):
        for t in self._transports:
            t.sock.close()
        self._transports = []

    def close(self):
        self._sock.close()
        self.drop()
