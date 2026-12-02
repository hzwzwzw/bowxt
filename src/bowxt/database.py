"""Read-only Linux WeChat 4.x storage adapter.

Never opens the live database with SQLite and never interacts with a process.
An operator supplies validated keys separately; only private authenticated
snapshots are opened by SQLite. Sending is deliberately absent from this module.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import shutil
import subprocess
import tempfile

from .models import ChatType, ConversationDomain, Direction, Message, MessageImage, MessageType


PAGE_SIZE = 4096
RESERVE = 80


def _aes(data: bytes, key: bytes, iv: bytes | None = None) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decoder = Cipher(algorithms.AES(key), modes.CBC(iv) if iv else modes.ECB()).decryptor()
    return decoder.update(data) + decoder.finalize()


def decrypt_page(page: bytes, number: int, key: bytes, salt: bytes) -> bytes:
    if len(page) != PAGE_SIZE:
        raise ValueError("incomplete encrypted database page")
    if page == bytes(PAGE_SIZE):
        return page  # SQLite/WCDB preallocation, checked by quick_check later.
    offset = 16 if number == 1 else 0
    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(b ^ 0x3a for b in salt), 2, 32)
    actual = hmac.new(mac_key, page[offset:-64] + struct.pack("<I", number), "sha512").digest()
    if not hmac.compare_digest(actual, page[-64:]):
        raise ValueError(f"database page authentication failed: {number}")
    prefix = b"SQLite format 3\0" if number == 1 else b""
    return prefix + _aes(page[offset:-RESERVE], key, page[-RESERVE:-64]) + bytes(RESERVE)


def _checksum(data: bytes, order: str, state=(0, 0)):
    a, b = state
    for x, y in struct.iter_unpack(order + "II", data):
        a = (a + x + b) & 0xffffffff
        b = (b + y + a) & 0xffffffff
    return a, b


def decrypt_database(data: bytes, wal: bytes, key: bytes) -> bytes:
    """Authenticate database pages and replay only checksum-valid WAL commits."""
    if len(data) % PAGE_SIZE or len(data) < PAGE_SIZE:
        raise ValueError("unsupported database page layout")
    salt = data[:16]
    result = bytearray()
    for offset in range(0, len(data), PAGE_SIZE):
        result.extend(decrypt_page(data[offset:offset + PAGE_SIZE], offset // PAGE_SIZE + 1, key, salt))
    if wal:
        if len(wal) < 32:
            raise ValueError("incomplete WAL header")
        magic, version, size = struct.unpack_from(">III", wal)
        if magic not in (0x377f0682, 0x377f0683) or size != PAGE_SIZE or version != 3007000:
            raise ValueError("unsupported WAL format")
        order = "<" if magic == 0x377f0682 else ">"
        check = _checksum(wal[:24], order)
        if check != struct.unpack_from(">II", wal, 24):
            raise ValueError("WAL header checksum failed")
        pending = []
        for offset in range(32, len(wal) - (24 + PAGE_SIZE) + 1, 24 + PAGE_SIZE):
            header = wal[offset:offset + 24]
            page = wal[offset + 24:offset + 24 + PAGE_SIZE]
            number, commit_size = struct.unpack_from(">II", header)
            if header[8:16] != wal[16:24]:
                break  # Reused WAL tail from an older generation.
            check = _checksum(header[:8] + page, order, check)
            if check != struct.unpack_from(">II", header, 16):
                break  # Incomplete/uncommitted tail, never publish it.
            if number < 1 or number > 2**24:
                raise ValueError("invalid WAL page number")
            pending.append((number, page))
            if commit_size:
                if commit_size > 2**24:
                    raise ValueError("invalid WAL commit size")
                for number, page in pending:
                    end = number * PAGE_SIZE
                    if end > len(result):
                        result.extend(bytes(end - len(result)))
                    result[end - PAGE_SIZE:end] = decrypt_page(page, number, key, salt)
                del result[commit_size * PAGE_SIZE:]
                pending.clear()
    return bytes(result)


def decode_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if value.startswith(b"\x28\xb5\x2f\xfd"):
        import zstandard
        value = zstandard.ZstdDecompressor().decompress(value, max_output_size=16 * 1024**2)
    return value.decode("utf-8", "strict")


def _openim_organization_key(value: bytes | None) -> tuple[str, str] | None:
    """Read exact app/organization references, never infer membership from text.

    Linux 4.1 contact.extra_buffer is protobuf: fields 1 and 2 reference
    openim_wording.app_id and wording_id. Unsupported/malformed records fail
    closed for organization resolution without dropping the contact's name.
    """
    if not isinstance(value, bytes):
        return None
    position = 0
    references = {1: set(), 2: set()}

    def varint():
        nonlocal position
        result = 0
        for shift in range(0, 70, 7):
            if position >= len(value):
                raise ValueError("truncated protobuf varint")
            byte = value[position]
            position += 1
            if shift == 63 and byte > 1:
                raise ValueError("protobuf varint overflow")
            result |= (byte & 127) << shift
            if byte < 128:
                return result
        raise ValueError("invalid protobuf varint")

    try:
        while position < len(value):
            tag = varint()
            field, wire = tag >> 3, tag & 7
            if not 0 < field < 2**29 or (field in references and wire != 2):
                raise ValueError("invalid organization reference")
            if wire == 0:
                varint()
                continue
            if wire == 2:
                size = varint()
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("unsupported protobuf wire type")
            end = position + size
            if end > len(value):
                raise ValueError("truncated protobuf field")
            if field in references:
                reference = value[position:end].decode("utf-8", "strict")
                if not reference or "\0" in reference:
                    raise ValueError("empty or invalid organization reference")
                references[field].add(reference)
            position = end
        if all(len(values) == 1 for values in references.values()):
            return next(iter(references[1])), next(iter(references[2]))
    except (ValueError, UnicodeError):
        pass
    return None


def read_contact_metadata(db: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve display names and authoritative OpenIM organization labels."""
    contacts, references = {}, {}
    for row in db.execute("SELECT username,remark,nick_name,extra_buffer FROM contact"):
        username = row["username"]
        contacts[username] = row["remark"] or row["nick_name"] or username
        if username and username.endswith("@openim"):
            reference = _openim_organization_key(row["extra_buffer"])
            if reference is not None:
                references[username] = reference
    organizations = {}
    if references and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='openim_wording'"
    ).fetchone():
        labels = {}
        for row in db.execute("SELECT app_id,wording_id,wording FROM openim_wording"):
            label = row["wording"]
            if isinstance(label, str) and label.strip():
                labels.setdefault((row["app_id"], row["wording_id"]), set()).add(label.strip())
        for username, reference in references.items():
            choices = labels.get(reference, set())
            # Conflicting language/cache entries must not confer membership.
            if len(choices) == 1:
                organizations[username] = next(iter(choices))
    return contacts, organizations


def decode_image(data: bytes, key: bytes | None, *, xor_key: int | None = None) -> MessageImage:
    """Decode stored image bytes and verify the full image before returning PNG."""
    if not data:
        raise ValueError("empty image resource")
    if data[:6] in (b"\x07\x08V1\x08\x07", b"\x07\x08V2\x08\x07"):
        if len(data) < 31:
            raise ValueError("truncated image container")
        if data[3] == ord("1"):
            key = b"cfcd208495d565ef"
        if key is None or len(key) != 16:
            raise ValueError("image decryption key unavailable")
        aes_size, xor_size = struct.unpack_from("<II", data, 6)
        encrypted_size = (aes_size // 16 + 1) * 16
        end = 15 + encrypted_size
        if end + xor_size > len(data):
            raise ValueError("invalid image container lengths")
        head = _aes(data[15:end], key)
        pad = head[-1]
        if not 1 <= pad <= 16 or head[-pad:] != bytes([pad]) * pad:
            raise ValueError("invalid image key or padding")
        head = head[:-pad]
        raw_end = len(data) - xor_size
        tail = data[raw_end:]
        if xor_size and xor_key is None:
            endings = [b"\xff\xd9"] if head.startswith(b"\xff\xd8") else [b"\xaeB`\x82"]
            matches = []
            for ending in endings:
                if len(tail) >= len(ending):
                    candidate = tail[-1] ^ ending[-1]
                    if bytes(x ^ candidate for x in tail[-len(ending):]) == ending:
                        matches.append(candidate)
            if len(matches) != 1:
                raise ValueError("cannot validate image XOR tail")
            xor_key = matches[0]
        data = head + data[end:raw_end] + bytes(x ^ (xor_key or 0) for x in tail)
    elif not data.startswith((b"\xff\xd8", b"\x89PNG", b"GIF8", b"RIFF")):
        for magic in (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF89a"):
            candidate = data[0] ^ magic[0]
            if bytes(x ^ candidate for x in data[:len(magic)]) == magic:
                data = bytes(x ^ candidate for x in data)
                break
    if data.startswith(b"wxgf"):
        starts = [i for i in (data.find(b"\0\0\0\1\x40\x01"), data.find(b"\0\0\1\x40\x01")) if i >= 0]
        if not starts:
            raise ValueError("unsupported wxgf HEVC payload")
        executable = os.environ.get("BOWXT_FFMPEG") or shutil.which("ffmpeg")
        if not executable:
            import imageio_ffmpeg
            executable = imageio_ffmpeg.get_ffmpeg_exe()
        decoded = subprocess.run(
            [executable, "-v", "error", "-xerror", "-err_detect", "explode", "-protocol_whitelist", "pipe", "-f", "hevc",
             "-i", "pipe:0", "-frames:v", "1", "-threads", "1", "-f", "image2pipe",
             "-vcodec", "png", "pipe:1"],
            input=data[min(starts):], capture_output=True, timeout=20,
        )
        if decoded.returncode or decoded.stderr or not decoded.stdout.startswith(b"\x89PNG"):
            raise ValueError("wxgf HEVC decode failed")
        data = decoded.stdout
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        width, height = image.size
        output = io.BytesIO()
        image.save(output, format="PNG")
    return MessageImage(output.getvalue(), "image/png", width, height, "database_original")


class DatabaseReader:
    def __init__(self, key_file: str | Path, state_file: str | Path):
        key_file = Path(key_file)
        if key_file.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError("database key file must be private (chmod 600)")
        config = json.loads(key_file.read_text())
        self.root = Path(config["account_root"]).resolve()
        self.keys = config["keys"]
        self.image_key = bytes.fromhex(config["image_key_hex"]) if config.get("image_key_hex") else None
        self.image_xor_key = config.get("image_xor_key")
        self.state_file = Path(state_file)
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        if self.state.get("account_root", str(self.root)) != str(self.root):
            raise ValueError("database cursor belongs to a different account")
        self.cursors = self.state.get("cursors", {})
        self.pending_images = self.state.get("pending_images", {})
        self.my_name = self.root.name.rsplit("_", 1)[0]

    @staticmethod
    def _signature(path):
        try:
            s = path.stat()
            return s.st_ino, s.st_size, s.st_mtime_ns
        except FileNotFoundError:
            return None

    @contextmanager
    def snapshot(self, relative):
        source = self.root / "db_storage" / relative
        wal = Path(str(source) + "-wal")
        for _ in range(3):
            before = self._signature(source), self._signature(wal)
            data = source.read_bytes()
            tail = wal.read_bytes() if wal.exists() else b""
            if before == (self._signature(source), self._signature(wal)):
                break
        else:
            raise RuntimeError("WeChat database changed during snapshot; retry next cycle")
        key = self.keys.get(data[:16].hex())
        if key is None:
            raise ValueError(f"validated database key unavailable for {relative}")
        plain = decrypt_database(data, tail, bytes.fromhex(key))
        with tempfile.TemporaryDirectory(prefix="bowxt-db-") as directory:
            path = Path(directory) / "snapshot.db"
            path.write_bytes(plain)
            path.chmod(0o600)
            connection = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError(f"snapshot integrity check failed for {relative}")
                yield connection
            finally:
                connection.close()

    def commit(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as output:
            json.dump({"account_root": str(self.root), "cursors": self.cursors,
                       "pending_images": self.pending_images}, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.state_file)

    def poll(self, chats, *, history_limit=0):
        """Return only newly appended native rows; initial visit establishes baseline.

        Cursor changes are committed by the caller AFTER successful persistence.
        history_limit is an explicit read-only diagnostic, never used by service.
        """
        with self.snapshot("contact/contact.db") as db:
            contacts, sender_organizations = read_contact_metadata(db)
        enterprise = {}
        own = {self.my_name}
        with self.snapshot("bizchat/bizchat.db") as db:
            for row in db.execute("SELECT user_id,user_name,brand_user_name FROM user_info"):
                contacts[row["user_id"]] = row["user_name"] or row["user_id"]
                enterprise[row["user_id"]] = (
                    re.sub(r"消息$", "", contacts.get(row["brand_user_name"], "")),
                    row["user_name"],
                )
            own.update(row[0] for row in db.execute("SELECT user_id FROM my_user_info"))
            for row in db.execute("SELECT group_id,brand_user_name,chat_name FROM chat_group"):
                org = contacts.get(row["brand_user_name"], "")
                org = re.sub(r"消息$", "", org)
                enterprise[row["group_id"]] = (org, row["chat_name"])
        results = []
        image_index = None
        for path in sorted((self.root / "db_storage/message").glob("*message_[0-9]*.db")):
            with self.snapshot(str(path.relative_to(self.root / "db_storage"))) as db:
                names = {row[0]: row[1] for row in db.execute("SELECT rowid,user_name FROM Name2Id")}
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for username in names.values():
                    table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
                    if table not in tables:
                        continue
                    domain = ConversationDomain.WECOM if username in enterprise else ConversationDomain.WECHAT
                    org, title = enterprise.get(username, (None, contacts.get(username, username)))
                    matches = [c for c in chats if c.domain == domain and c.display_name == title
                               and (domain != ConversationDomain.WECOM or c.organization == org)]
                    if len(matches) != 1:
                        continue
                    chat = matches[0]
                    identity = path.name + ":" + username
                    maximum = db.execute(f'SELECT coalesce(max(local_id),0) FROM "{table}"').fetchone()[0]
                    if history_limit:
                        query = f'SELECT * FROM "{table}" ORDER BY local_id DESC LIMIT ?'
                        rows = list(reversed(db.execute(query, (history_limit,)).fetchall()))
                    elif identity not in self.cursors:
                        self.cursors[identity] = maximum
                        continue
                    else:
                        ids = [int(x) for x in self.pending_images.get(identity, [])]
                        placeholders = ",".join("?" for _ in ids) or "NULL"
                        rows = db.execute(f'SELECT * FROM "{table}" WHERE local_id>? OR local_id IN ({placeholders}) ORDER BY local_id', (self.cursors[identity], *ids)).fetchall()
                    for row in rows:
                        content = decode_text(row["message_content"])
                        sender_id = names.get(row["real_sender_id"])
                        prefix, sep, body = content.partition(":\n")
                        if sep and prefix in names.values():
                            sender_id, content = prefix, body
                        sender = contacts.get(sender_id, sender_id) or None
                        direction = Direction.OUTGOING if sender_id in own else Direction.INCOMING
                        local_type = int(row["local_type"]) & 0xffffffff
                        kind = {1: MessageType.TEXT, 3: MessageType.IMAGE, 34: MessageType.VOICE,
                                43: MessageType.VIDEO, 47: MessageType.STICKER, 49: MessageType.LINK,
                                10000: MessageType.SYSTEM}.get(local_type, MessageType.UNKNOWN)
                        if kind is MessageType.SYSTEM:
                            direction = Direction.SYSTEM
                        image = None
                        raw = {"source": "wechat_database", "native_chat_id": username,
                               "native_local_id": row["local_id"], "native_server_id": str(row["server_id"]),
                               "sender_source": "database", "native_message_type": row["local_type"]}
                        if domain is ConversationDomain.WECHAT and sender_id in sender_organizations:
                            raw["sender_organization_source"] = "openim_wording"
                        if kind is MessageType.IMAGE:
                            if image_index is None:
                                image_index = {p.name: p for p in (self.root / "msg/attach").rglob("*.dat")}
                            hashes = re.findall(rb"[0-9a-f]{32}", row["packed_info_data"] or b"")
                            hashes += [x.encode() for x in re.findall(r'md5="([0-9a-f]{32})"', content)]
                            candidates = [image_index.get(h.decode() + suffix) for h in hashes for suffix in ("_h.dat", ".dat")]
                            candidate = next((p for p in candidates if p), None)
                            # Linux WeChat also writes a full-resolution decoded
                            # image under the SAME resource digest after loading
                            # it. This is a file read, never a screenshot or a
                            # viewer action. Do not use the Bubble/thumbnail cache.
                            cached = [p for h in hashes for p in
                                      (self.root / "temp/ImageUtils").glob(h.decode() + ".*")
                                      if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"}]
                            clear = cached[0] if len(set(cached)) == 1 else None
                            try:
                                if candidate is not None and self.image_key is not None:
                                    image = decode_image(candidate.read_bytes(), self.image_key, xor_key=self.image_xor_key)
                                    raw["image_file"] = str(candidate.relative_to(self.root))
                                elif clear is not None:
                                    image = decode_image(clear.read_bytes(), None)
                                    raw["image_file"] = str(clear.relative_to(self.root))
                                    raw["image_resolution_source"] = "native_decoded_resource"
                                elif candidate is None:
                                    raise ValueError("original image not downloaded locally")
                                else:
                                    image = decode_image(candidate.read_bytes(), self.image_key, xor_key=self.image_xor_key)
                                    raw["image_file"] = str(candidate.relative_to(self.root))
                                raw["image_source"] = image.source
                            except (ValueError, OSError, ImportError, subprocess.SubprocessError) as exc:
                                raw["image_error"] = str(exc)
                            pending = self.pending_images.setdefault(identity, [])
                            if image is None and row["local_id"] not in pending:
                                pending.append(row["local_id"])
                            elif image is not None and row["local_id"] in pending:
                                pending.remove(row["local_id"])
                            content = "[图片]"
                        timestamp = datetime.fromtimestamp(row["create_time"], timezone.utc)
                        at_list = re.search(r"<atuserlist>(.*?)</atuserlist>", decode_text(row["source"]), re.S)
                        at_names = at_list.group(1).replace("<![CDATA[", "").replace("]]>", "").split(",") if at_list else []
                        native_id = str(row["server_id"] or f'local-{row["local_id"]}')
                        message = Message(
                            id=f"db:{username}:{native_id}", chat=chat.name, content=content,
                            type=kind, direction=direction, sender=sender,
                            sender_organization=(org if domain is ConversationDomain.WECOM
                                                 else sender_organizations.get(sender_id)),
                            timestamp=timestamp, chat_type=chat.chat_type, chat_domain=domain,
                            chat_display_name=title, chat_organization=org, image=image,
                            is_at_me=bool(own.intersection(at_names)),
                            raw=raw,
                        )
                        results.append(message)
                    if not history_limit:
                        self.cursors[identity] = maximum
        return sorted(results, key=lambda m: (m.timestamp, m.raw["native_local_id"]))
