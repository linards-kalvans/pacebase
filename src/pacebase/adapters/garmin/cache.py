"""Private, per-key Garmin state shared by successive CLI invocations."""

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pacebase.domain.errors import SourceTransportError

Entry = Literal["token", "cooldown"]


class GarminCache:
    def __init__(self, directory: Path, key: str) -> None:
        self.directory = directory
        self._prefix = hashlib.sha256(key.encode()).hexdigest()

    def _path(self, entry: Entry) -> Path:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SourceTransportError("Garmin cache must be a private user-owned directory")
        return self.directory / f"{self._prefix}.{entry}"

    def read(self, entry: Entry) -> tuple[float, str]:
        try:
            path = self._path(entry)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SourceTransportError("Unsafe Garmin cache file")
            data = json.loads(path.read_bytes())
            if isinstance(data, dict) and isinstance(data.get("token"), str):
                return float(data["until"]), data["token"]
        except FileNotFoundError, ValueError, TypeError, KeyError, OverflowError, RecursionError:
            pass
        except OSError:
            raise SourceTransportError("Cannot read Garmin cache") from None
        return 0.0, ""

    def write(self, entry: Entry, until: float, token: str = "") -> None:
        try:
            path = self._path(entry)
            # Same-directory rename keeps readers from observing a partial credential.
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
                try:
                    tmp.write(json.dumps({"until": until, "token": token}).encode())
                    tmp.flush()
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            raise SourceTransportError("Cannot write Garmin cache") from None

    def extend_cooldown(self, until: float) -> float:
        """Serialize read/replace across processes without holding a lock during HTTP."""
        try:
            self._path("cooldown")
            fd = os.open(self.directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                previous, _ = self.read("cooldown")
                if previous >= until:
                    return previous
                self.write("cooldown", until)
                return until
            finally:
                os.close(fd)
        except OSError:
            raise SourceTransportError("Cannot lock Garmin cache") from None
