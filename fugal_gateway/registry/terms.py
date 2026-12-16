"""The miner terms a hotkey must accept before any of its workers can serve.

A miner accepts by signing a worker registration whose ``accepted_terms_version`` equals
the current version. The gateway publishes the version and the SHA-256 of the exact text
bytes (``GET /registry/v1/terms``), so a miner can check that the text it read is the text
it is agreeing to. When the version changes, every worker of a miner who has not signed
the new one stops being eligible until the miner registers again.
"""

from __future__ import annotations

import hashlib
import pathlib
import re
from dataclasses import dataclass
from typing import Any

_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class TermsError(ValueError):
    """Terms that must not be served: a bad version label or an empty text."""


@dataclass(frozen=True)
class Terms:
    version: str
    text_sha256: str
    url: str = ""  # where a miner can read the text; optional

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not _VERSION.match(self.version):
            raise TermsError(f"bad terms version {self.version!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", self.text_sha256):
            raise TermsError("text_sha256 must be 64 lower-case hex characters")

    @classmethod
    def from_text(cls, version: str, text: str | bytes, *, url: str = "") -> Terms:
        raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        if not raw.strip():
            raise TermsError("the terms text is empty")
        return cls(version=version, text_sha256=hashlib.sha256(raw).hexdigest(), url=url)

    @classmethod
    def from_file(cls, version: str, path: str | pathlib.Path, *, url: str = "") -> Terms:
        """The hash is over the file's exact bytes, so a miner can reproduce it with
        ``sha256sum``."""
        return cls.from_text(version, pathlib.Path(path).read_bytes(), url=url)

    def accepted_by(self, accepted_version: str | None) -> bool:
        return accepted_version is not None and accepted_version == self.version

    def public(self) -> dict[str, Any]:
        """The body of ``GET /registry/v1/terms``."""
        out: dict[str, Any] = {"version": self.version, "text_sha256": self.text_sha256}
        if self.url:
            out["url"] = self.url
        return out
