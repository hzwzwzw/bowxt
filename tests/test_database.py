import hashlib
from contextlib import contextmanager
import hmac
import io
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from bowxt.database import (DatabaseReader, _checksum, _openim_organization_key,
                            decode_image, decrypt_database, decrypt_page, read_contact_metadata)
from bowxt.service import BowxtService, SyncMode
from bowxt.store import SQLiteStore
from bowxt.models import ChatType, ConversationDomain, Direction, Message, MessageType, SendReceipt
from datetime import datetime, timezone


KEY = bytes(range(32))
SALT = bytes(range(16))


def encrypted_page(number, fill):
    offset = 16 if number == 1 else 0
    iv = bytes([number]) * 16
    plaintext = bytes([fill]) * (4096-offset-80)
    encoder = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()
    body = encoder.update(plaintext) + encoder.finalize() + iv
    hk = hashlib.pbkdf2_hmac("sha512", KEY, bytes(x ^ 0x3a for x in SALT), 2, 32)
    signature = hmac.new(hk, body + struct.pack("<I", number), "sha512").digest()
    return (SALT if number == 1 else b"") + body + signature


def protobuf_text(field, value):
    data = value.encode("utf-8") if isinstance(value, str) else value
    size, encoded = len(data), bytearray()
    while size >= 128:
        encoded.append((size & 127) | 128)
        size >>= 7
    encoded.append(size)
    return bytes([field << 3 | 2]) + bytes(encoded) + data


class DatabaseTests(unittest.TestCase):
    def contact_database(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, extra_buffer BLOB);
            CREATE TABLE openim_wording(lang_id INTEGER, app_id TEXT, wording_id TEXT, wording TEXT);
        """)
        return db

    def test_openim_organization_uses_both_references_and_native_sender_identity(self):
        db = self.contact_database()
        blob = protobuf_text(1, "app") + protobuf_text(2, "team")
        db.executemany("INSERT INTO contact VALUES(?,?,?,?)", [
            ("member@openim", "", "同名", blob),
            ("other@openim", "备注", "同名", protobuf_text(1, "other") + protobuf_text(2, "team")),
            ("wxid_regular", "", "同名", blob),
        ])
        db.executemany("INSERT INTO openim_wording VALUES(?,?,?,?)", [
            (1, "app", "team", "柯基服务队"),
            (1, "other", "team", "其他组织"),
            (1, "app", "unrelated", "无关组织"),
        ])
        names, organizations = read_contact_metadata(db)
        self.assertEqual(names["other@openim"], "备注")
        self.assertEqual(organizations, {"member@openim": "柯基服务队", "other@openim": "其他组织"})

    def test_openim_organization_missing_or_conflicting_wording_fails_closed(self):
        db = self.contact_database()
        db.execute("INSERT INTO contact VALUES(?,?,?,?)",
                   ("member@openim", "", "成员", protobuf_text(1, "app") + protobuf_text(2, "team")))
        self.assertEqual(read_contact_metadata(db), ({"member@openim": "成员"}, {}))
        db.executemany("INSERT INTO openim_wording VALUES(?,?,?,?)", [
            (1, "app", "team", "柯基服务队"), (2, "app", "team", "柯基服务队"),
        ])
        self.assertEqual(read_contact_metadata(db)[1], {"member@openim": "柯基服务队"})
        db.execute("INSERT INTO openim_wording VALUES(?,?,?,?)", (3, "app", "team", "其他组织"))
        self.assertEqual(read_contact_metadata(db)[1], {})
        db.execute("DROP TABLE openim_wording")
        self.assertEqual(read_contact_metadata(db), ({"member@openim": "成员"}, {}))

    def test_openim_protobuf_ignores_unknown_fields_but_validates_all_bounds(self):
        references = protobuf_text(1, "app") + protobuf_text(2, "team")
        unknown = b"\x18\xac\x02\x21" + bytes(8) + b"\x2d" + bytes(4)
        unknown += protobuf_text(7, "长" * 100)
        self.assertEqual(_openim_organization_key(unknown + references), ("app", "team"))
        invalid = [None, "app", b"", protobuf_text(1, "app"),
                   references + protobuf_text(1, "other"), references + protobuf_text(2, "other"),
                   protobuf_text(1, b"\xff") + protobuf_text(2, "team"),
                   protobuf_text(1, "") + protobuf_text(2, "team"),
                   protobuf_text(1, "app\0") + protobuf_text(2, "team"),
                   references + b"\x3a\x80", references + b"\x3a\x05x",
                   references + b"\x21x", references + b"\x2dx",
                   references + b"\x00", references + b"\x3b",
                   b"\x08\x01" + protobuf_text(2, "team"),
                   references + b"\x18" + b"\xff" * 10,
                   references + b"\x18" + b"\x80" * 9 + b"\x02"]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(_openim_organization_key(value))

    def test_malformed_openim_contact_preserves_name_without_organization(self):
        db = self.contact_database()
        db.execute("INSERT INTO contact VALUES(?,?,?,?)", ("broken@openim", "", "成员", b"\xff"))
        self.assertEqual(read_contact_metadata(db), ({"broken@openim": "成员"}, {}))

    def test_poll_attaches_openim_organization_without_changing_conversation_domain(self):
        contacts = self.contact_database()
        contacts.executemany("INSERT INTO contact VALUES(?,?,?,?)", [
            ("room@chatroom", "", "普通群", None),
            ("member@openim", "", "同名", protobuf_text(1, "app") + protobuf_text(2, "team")),
            ("wxid_regular", "", "同名", None),
            ("gh_brand", "", "柯基服务队消息", None),
        ])
        contacts.execute("INSERT INTO openim_wording VALUES(1,'app','team','柯基服务队')")
        enterprise, messages = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
        for db in (enterprise, messages):
            self.addCleanup(db.close)
            db.row_factory = sqlite3.Row
        enterprise.executescript("""
            CREATE TABLE user_info(user_id TEXT, user_name TEXT, brand_user_name TEXT);
            INSERT INTO user_info VALUES('ww_member','企业成员','gh_brand');
            CREATE TABLE my_user_info(user_id TEXT);
            CREATE TABLE chat_group(group_id TEXT,brand_user_name TEXT,chat_name TEXT);
            INSERT INTO chat_group VALUES('ww_group','gh_brand','企业群');
        """)
        messages.executescript("""
            CREATE TABLE Name2Id(user_name TEXT);
            INSERT INTO Name2Id VALUES('room@chatroom'),('member@openim'),('wxid_regular'),
                ('ww_group'),('ww_member');
        """)
        for username, rows in [
            ("room@chatroom", [(1, 101, 2, "新消息"), (2, 102, 3, "普通成员消息"),
                               (3, 103, 3, "member@openim:\n前缀指定发送人")]),
            ("ww_group", [(1, 104, 5, "企业群消息")]),
        ]:
            table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
            messages.execute(f'CREATE TABLE "{table}" (local_id INTEGER,server_id INTEGER,'
                             'real_sender_id INTEGER,message_content TEXT,local_type INTEGER,'
                             'create_time INTEGER,source TEXT,packed_info_data BLOB)')
            messages.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,1,1796198400,\'\',NULL)', rows)
        chats = [SimpleNamespace(name="普通群", display_name="普通群", chat_type=ChatType.GROUP,
                                 domain=ConversationDomain.WECHAT, organization=None),
                 SimpleNamespace(name="柯基服务队-企业群", display_name="企业群", chat_type=ChatType.GROUP,
                                 domain=ConversationDomain.WECOM, organization="柯基服务队")]
        snapshots = {"contact/contact.db": contacts, "bizchat/bizchat.db": enterprise,
                     "message/message_0.db": messages}

        @contextmanager
        def snapshot(relative):
            yield snapshots[relative]

        with tempfile.TemporaryDirectory() as directory:
            reader = object.__new__(DatabaseReader)
            reader.root = Path(directory)
            (reader.root / "db_storage/message").mkdir(parents=True)
            (reader.root / "db_storage/message/message_0.db").touch()
            reader.my_name, reader.cursors, reader.pending_images = "wxid_self", {}, {}
            with patch.object(reader, "snapshot", snapshot):
                result = {message.raw["native_server_id"]: message for message in reader.poll(chats, history_limit=10)}
        self.assertEqual(result["101"].sender, "同名")
        self.assertEqual(result["101"].sender_organization, "柯基服务队")
        self.assertIs(result["101"].chat_domain, ConversationDomain.WECHAT)
        self.assertIsNone(result["101"].chat_organization)
        self.assertEqual(result["101"].raw["sender_organization_source"], "openim_wording")
        self.assertIsNone(result["102"].sender_organization)
        self.assertNotIn("sender_organization_source", result["102"].raw)
        self.assertEqual(result["103"].sender_organization, "柯基服务队")
        self.assertEqual(result["104"].sender, "企业成员")
        self.assertEqual(result["104"].sender_organization, "柯基服务队")
        self.assertIs(result["104"].chat_domain, ConversationDomain.WECOM)

    def test_page_authentication_rejects_wrong_key_and_corruption(self):
        page = encrypted_page(1, 42)
        plain = decrypt_page(page, 1, KEY, SALT)
        self.assertEqual(plain[:16], b"SQLite format 3\0")
        self.assertEqual(plain[16:-80], bytes([42]) * 4000)
        with self.assertRaises(ValueError):
            decrypt_page(page, 1, bytes(32), SALT)
        with self.assertRaises(ValueError):
            decrypt_page(page[:300] + b"x" + page[301:], 1, KEY, SALT)

    def test_wal_only_replays_valid_committed_transactions(self):
        database = encrypted_page(1, 42) + encrypted_page(2, 12)
        header = struct.pack(">IIIIII", 0x377f0682, 3007000, 4096, 0, 123, 456)
        state = _checksum(header, "<")
        wal = header + struct.pack(">II", *state)
        for number, size, value in [(2, 2, 55), (2, 0, 99)]:
            frame = struct.pack(">II", number, size)
            page = encrypted_page(number, value)
            state = _checksum(frame + page, "<", state)
            wal += frame + header[16:24] + struct.pack(">II", *state) + page
        result = decrypt_database(database, wal + b"torn", KEY)
        self.assertEqual(result[4096:-80], bytes([55]) * 4016)
        corrupt = bytearray(wal)
        corrupt[80] ^= 1
        self.assertEqual(decrypt_database(database, bytes(corrupt), KEY)[4096:-80], bytes([12]) * 4016)

    def test_v2_image_decodes_full_pixels_and_rejects_bad_keys(self):
        output = io.BytesIO()
        Image.new("RGB", (128, 96), "red").save(output, format="JPEG")
        original = output.getvalue()
        key = b"0123456789abcdef"
        aes_size, xor_size = 256, 50
        pad = 16 - aes_size % 16
        encoder = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        encrypted = encoder.update(original[:aes_size] + bytes([pad]) * pad) + encoder.finalize()
        container = (b"\x07\x08V2\x08\x07" + struct.pack("<II", aes_size, xor_size) + b"\1"
                     + encrypted + original[aes_size:-xor_size] + bytes(x ^ 0x88 for x in original[-xor_size:]))
        image = decode_image(container, key)
        self.assertEqual((image.width, image.height, image.source), (128, 96, "database_original"))
        with Image.open(io.BytesIO(image.data)) as actual:
            self.assertEqual(actual.getpixel((0, 0)), (254, 0, 0))
        with self.assertRaises(ValueError):
            decode_image(container, bytes(16))

    def test_database_worker_never_constructs_ui_client(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "messages.db")
            service = BowxtService(store, auto_enter_wechat=False,
                                   client_factory=lambda: self.fail("database read touched UI"))
            called = threading.Event()
            with patch.object(service, "_poll_database", side_effect=lambda: called.set()):
                service.start()
                self.assertTrue(called.wait(2))
                service.configure(paused=True)
                service.stop()
            self.assertIs(service._resume_mode, SyncMode.DATABASE)

    def test_private_key_permissions_required(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "keys.json"
            path.write_text("{}")
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "chmod 600"):
                DatabaseReader(path, Path(directory) / "state.json")

    def test_native_outgoing_echo_reuses_ui_row_even_after_confirmation_changes_id(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "messages.db")
            chat = store.upsert_chat("联系人", ChatType.CONTACT)
            pending, _ = store.queue_send(chat.id, "消息", client_id="one-send")
            now = datetime.now(timezone.utc)
            message = Message(id="db:wxid:100", chat=chat.name, content="消息",
                              type=MessageType.TEXT, direction=Direction.OUTGOING,
                              timestamp=now, sender="账号名", raw={"source":"wechat_database"})
            saved, created = store.save_database_message(message)
            self.assertFalse(created)
            self.assertEqual(saved.seq, pending.seq)
            store.complete_pending_send(pending.seq, SendReceipt(
                chat=chat.name, content="消息", sent_at=now, verified=True,
                matched_message_id="ui-echo-id"))
            again, created = store.save_database_message(message)
            self.assertEqual(again.seq, pending.seq)
            self.assertFalse(created)
            self.assertEqual(len(store.get_messages(chat.id)), 1)

    def test_identical_incoming_native_ids_are_distinct_and_replay_is_idempotent(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "messages.db")
            message = Message(id="db:wxid:101", chat="群", content="1",
                              type=MessageType.TEXT, direction=Direction.INCOMING,
                              timestamp=datetime.now(timezone.utc), sender="成员")
            first, _ = store.save_database_message(message)
            second, created = store.save_database_message(replace(message, id="db:wxid:102"))
            self.assertTrue(created)
            self.assertNotEqual(first.seq, second.seq)
            again, created = store.save_database_message(message)
            self.assertFalse(created)
            self.assertEqual(first.seq, again.seq)
