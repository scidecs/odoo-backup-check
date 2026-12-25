# -*- coding: utf-8 -*-
"""Stand-in for the paramiko library: an "SFTP server" that is a local folder. Tests only.

Root folder and password come from the environment, because the backup runs in its own process.
"""
import os


class SSHException(Exception):
    pass


class AuthenticationException(SSHException):
    pass


class MissingHostKeyPolicy:
    pass


class _HostKey:
    def asbytes(self):
        return os.environ.get("FAKE_SFTP_IDENTITY", "server one").encode()


class Ed25519Key:
    @classmethod
    def from_private_key(cls, stream, password=None):
        if "FAKE KEY" not in stream.read():
            raise SSHException("not a key")
        return cls()


class _File:
    def __init__(self, path, mode):
        self._file, self._path = open(path, mode), path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()

    def __getattr__(self, name):
        return getattr(self._file, name)

    def set_pipelined(self, value):
        pass

    def prefetch(self, size):
        pass

    def stat(self):
        return os.stat(self._path)


class _Channel:
    def settimeout(self, seconds):
        pass


class _Sftp:
    def _path(self, path):
        return os.path.join(os.environ["FAKE_SFTP_ROOT"], path.lstrip("/"))

    def get_channel(self):
        return _Channel()

    def stat(self, path):
        return os.stat(self._path(path))

    def open(self, path, mode):
        return _File(self._path(path), mode)

    def rename(self, old, new):
        os.rename(self._path(old), self._path(new))

    def remove(self, path):
        os.unlink(self._path(path))


class SSHClient:
    def set_missing_host_key_policy(self, policy):
        self._policy = policy

    def connect(self, host, port=22, username=None, password=None, pkey=None, **options):
        assert options["look_for_keys"] is False and options["allow_agent"] is False
        self._policy.missing_host_key(self, host, _HostKey())
        if not pkey and password != os.environ["FAKE_SFTP_PASSWORD"]:
            raise AuthenticationException("refused")

    def open_sftp(self):
        return _Sftp()

    def close(self):
        pass
