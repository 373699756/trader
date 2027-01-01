"""Protected local credential-file parsing shared by runtime integrations."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from trader.infra.settings.parser import ConfigurationError

CREDENTIAL_FILE_NAME = ".token_key"
_CREDENTIAL_KEYS = frozenset({"OPENAI_API_KEY", "TUSHARE_TOKEN"})


def ReadCredentialFile(path: Path, *, label: str, key: str) -> str:
    """A shared file never assigns one provider's value to another provider."""
    if key not in _CREDENTIAL_KEYS:
        raise ConfigurationError("unknown credential provider")
    lines = _read_credential_content(path, label).splitlines()
    assignments = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if path.name != CREDENTIAL_FILE_NAME and key == "TUSHARE_TOKEN" and len(assignments) == 1:
        if "=" not in assignments[0]:
            return _credential_value(assignments[0], label=label)
    value = ""
    for line in assignments:
        name, separator, raw = line.removeprefix("export ").partition("=")
        if name.strip() != key:
            continue
        if value or not separator:
            raise ConfigurationError(f"{label} file contains a duplicate or invalid assignment")
        value = _credential_value(raw, label=label)
    return value


def _read_credential_content(path: Path, label: str) -> str:
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ConfigurationError(f"{label} file must be a regular file")
        if os.name == "posix" and stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ConfigurationError(f"{label} file must not be accessible by group or other users")
        if metadata.st_size > 4096:
            raise ConfigurationError(f"{label} file is too large")
        content = path.read_text(encoding="utf-8")
    except ConfigurationError:
        raise
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"{label} file cannot be read") from exc

    return content


def _credential_value(raw: str, *, label: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    if not value or "\x00" in value:
        raise ConfigurationError(f"{label} file contains an empty or invalid credential")
    return value
