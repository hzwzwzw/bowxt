"""Operator-supplied storage keys; no extraction, UI actions, or secret logging."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import TextIO


def validate_database_config(value: object) -> dict:
    """Validate structure without including supplied values in error messages."""
    if not isinstance(value, dict):
        raise ValueError("database configuration must be a JSON object")
    allowed = {"account_root", "keys", "image_key_hex", "image_xor_key"}
    if set(value) - allowed:
        raise ValueError("unknown database configuration field")
    root = value.get("account_root")
    if not isinstance(root, str) or not root or "\0" in root or not Path(root).is_absolute():
        raise ValueError("account_root must be an absolute path inside the runtime environment")
    keys = value.get("keys")
    if not isinstance(keys, dict) or not keys:
        raise ValueError("keys must contain at least one validated salt/key pair")
    for salt, key in keys.items():
        if not isinstance(salt, str) or re.fullmatch(r"[0-9a-fA-F]{32}", salt) is None:
            raise ValueError("each database salt must be 32 hexadecimal characters")
        if not isinstance(key, str) or re.fullmatch(r"[0-9a-fA-F]{64}", key) is None:
            raise ValueError("each database key must be 64 hexadecimal characters")
    normalized_keys = {salt.lower(): key.lower() for salt, key in keys.items()}
    if len(normalized_keys) != len(keys):
        raise ValueError("duplicate database salts after hexadecimal normalization")
    image_key = value.get("image_key_hex")
    if image_key is not None and (
        not isinstance(image_key, str) or re.fullmatch(r"[0-9a-fA-F]{32}", image_key) is None
    ):
        raise ValueError("image_key_hex must be null or 32 hexadecimal characters")
    xor_key = value.get("image_xor_key")
    if xor_key is not None and (type(xor_key) is not int or not 0 <= xor_key <= 255):
        raise ValueError("image_xor_key must be null or an integer from 0 to 255")
    return {"account_root": str(Path(root)), "keys": normalized_keys,
            "image_key_hex": image_key.lower() if image_key else None, "image_xor_key": xor_key}


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON configuration field")
        result[key] = value
    return result


def _verify_snapshots(key_file: Path, state_file: Path) -> int:
    from .database import DatabaseReader

    reader = DatabaseReader(key_file, state_file)
    relatives = ["contact/contact.db", "bizchat/bizchat.db"]
    relatives += [str(path.relative_to(reader.root / "db_storage")) for path in
                  sorted((reader.root / "db_storage/message").glob("*message_[0-9]*.db"))]
    if len(relatives) == 2:
        raise ValueError("no local message shards found; log in and check account_root")
    for relative in relatives:
        with reader.snapshot(relative):
            pass  # Authentication, committed WAL replay and quick_check only.
    return len(relatives)


def configure_database(source: TextIO, output: str | Path, *, replace: bool = False) -> dict:
    """Verify private snapshots, then atomically install a 0600 key configuration.

    No cursor/message is saved. Existing configuration is retained on failure;
    replacements require explicit opt-in. Image keys are format-checked here,
    not claimed valid until an actual local image is successfully decoded.
    """
    # Bound input and sanitize JSON errors: JSONDecodeError can embed input text.
    content = source.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError("database configuration exceeds 1 MiB")
    try:
        value = json.loads(content, object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid or duplicate-field database configuration JSON") from None
    config = validate_database_config(value)
    output = Path(output).absolute()
    if output.resolve().is_relative_to(Path(config["account_root"]).resolve()):
        raise ValueError("key configuration must be outside the read-only WeChat account directory")
    if output.is_symlink() or (output.exists() and not replace):
        raise ValueError("configuration already exists or is a symlink; use --replace for rotation")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Same filesystem permits atomic publication; temporary directory is private.
    with tempfile.TemporaryDirectory(prefix=".bowxt-key-config-", dir=output.parent) as directory:
        temporary = Path(directory) / "keys.json"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(config, stream)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            count = _verify_snapshots(temporary, Path(directory) / "unused-cursor.json")
        except Exception:
            # Never echo filesystem paths, native metadata, or dependency errors
            # containing values controlled by the secret configuration.
            raise ValueError("snapshot verification failed; check account path, keys and database dependencies") from None
        if replace:
            if output.is_symlink():
                raise ValueError("refusing to replace a symlink")
            os.replace(temporary, output)
        else:
            # Unlike replace(), link() cannot silently overwrite a concurrent
            # installation after the initial existence check.
            os.link(temporary, output)
    return {"configured": True, "verified_databases": count,
            "image_key_configured": bool(config["image_key_hex"])}
