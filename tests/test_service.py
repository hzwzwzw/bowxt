import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from bowxt.models import (
    ConversationDomain,
    ConversationRef,
    ChatType,
    Direction,
    Message,
    MessageImage,
    MessageType,
    Rect,
    SendReceipt,
)
from bowxt.errors import ServicePaused
from bowxt.service import BowxtService, SyncMode
from bowxt.store import SQLiteStore


def ui_service(*args, **kwargs):
    """Legacy UI receive tests opt into the legacy backend explicitly."""
    kwargs.setdefault("sync_mode", SyncMode.POLLING)
    return BowxtService(*args, **kwargs)


class FakeServiceClient:
    def __init__(self):
        self.connected = False
        self.uia_sender = False
        self.calls = []
        self.sent = []
        self.unread = []
        self.discovered_types = {}
        self._counter = 0
        self.send_started = threading.Event()
        self.send_gate = None
        self.operation_delays = []
        self.visible_chat = None
        self.is_input_blocked = False
        self.main_ui_ready = True
        self.enter_wechat_available = False
        self.enter_wechat_clicks = 0

    def connect(self):
        self.connected = True

    @property
    def is_main_ui_ready(self):
        return self.connected and self.main_ui_ready

    def click_enter_wechat_if_available(self):
        if not self.enter_wechat_available:
            return False
        self.enter_wechat_clicks += 1
        self.main_ui_ready = True
        return True

    def disconnect(self):
        self.connected = False

    def set_operation_delay(self, value):
        self.operation_delays.append(value)

    def discover_unread_chats(self, *, limit=1):
        values = self.unread[:limit]
        self.unread = self.unread[limit:]
        if values:
            self.visible_chat = values[-1]
        return values

    def visible_chat_name(self):
        return self.visible_chat

    def discovered_chat_type(self, chat):
        return self.discovered_types.get(chat, ChatType.UNKNOWN)

    def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
        self.visible_chat = chat
        self.calls.append((chat, ChatType(chat_type)))
        return [Message(
            id=f"{chat}-1", chat=chat, content=f"来自{chat}", type=MessageType.TEXT,
            direction=Direction.INCOMING, chat_type=ChatType(chat_type),
        )]

    def enrich_visible_senders(self, messages, *, chat=None):
        return list(messages)

    def send_text(self, chat, text, *, chat_type, mentions=()):
        self.send_started.set()
        if self.send_gate is not None:
            self.send_gate.wait(3)
        self._counter += 1
        self.sent.append((chat, text, ChatType(chat_type)))
        return SendReceipt(
            chat=chat,
            content=text,
            sent_at=datetime.now(timezone.utc),
            verified=True,
            matched_message_id=f"sent-{self._counter}",
            mentions=tuple(mentions),
        )


class BowxtServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "messages.db")
        self.client = FakeServiceClient()

    def tearDown(self):
        self.temp.cleanup()

    def test_poll_keeps_each_chat_type_and_persists_both(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        group = service.add_chat("群", ChatType.GROUP)
        contact = service.add_chat("联系人", ChatType.CONTACT)
        service._poll_chat(self.client, group)
        service._poll_chat(self.client, contact)
        self.assertEqual(self.client.calls, [("群", ChatType.GROUP), ("联系人", ChatType.CONTACT)])
        self.assertEqual(len(self.store.get_messages(group.id)), 1)
        self.assertEqual(len(self.store.get_messages(contact.id)), 1)

    def test_poll_routes_same_display_name_to_distinct_wechat_domains(self):
        class DomainClient(FakeServiceClient):
            def get_visible_messages(
                self,
                chat,
                *,
                chat_type,
                enrich_senders=True,
                domain=None,
                display_name=None,
                organization=None,
            ):
                self.calls.append((chat, domain, display_name, organization))
                return [Message(
                    id=f"{domain.value}-1",
                    chat=chat,
                    content=f"来自{domain.value}",
                    type=MessageType.TEXT,
                    direction=Direction.INCOMING,
                    chat_type=ChatType(chat_type),
                    chat_domain=domain,
                    chat_display_name=display_name,
                    chat_organization=organization,
                )]

        client = DomainClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        ordinary = service.add_chat(
            "王睿哲", ChatType.CONTACT, domain=ConversationDomain.WECHAT
        )
        enterprise = service.add_chat(
            "柯基服务队-王睿哲",
            ChatType.CONTACT,
            domain=ConversationDomain.WECOM,
            display_name="王睿哲",
            organization="柯基服务队",
        )

        service._poll_chat(client, ordinary)
        service._poll_chat(client, enterprise)

        self.assertEqual(client.calls, [
            ("王睿哲", ConversationDomain.WECHAT, "王睿哲", None),
            (
                "柯基服务队-王睿哲",
                ConversationDomain.WECOM,
                "王睿哲",
                "柯基服务队",
            ),
        ])
        self.assertEqual(
            {message.chat_domain for message in self.store.latest_messages()},
            {ConversationDomain.WECHAT, ConversationDomain.WECOM},
        )

    def test_typed_enterprise_unread_discovery_preserves_navigation_route(self):
        class TypedUnreadClient(FakeServiceClient):
            def discover_unread_conversations(self, *, limit=1):
                return [ConversationRef.wecom(
                    "柯基服务队", "26夏3", ChatType.GROUP
                )]

            def get_visible_messages(
                self,
                chat,
                *,
                chat_type,
                enrich_senders=True,
                domain=None,
                display_name=None,
                organization=None,
            ):
                self.calls.append((chat, domain, display_name, organization))
                return []

        client = TypedUnreadClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)

        self.assertTrue(service._drain_unread_chats(client))

        chat = self.store.list_chats()[0]
        self.assertEqual(chat.conversation_key, "wecom://柯基服务队/26夏3")
        self.assertEqual(client.calls, [(
            "柯基服务队-26夏3",
            ConversationDomain.WECOM,
            "26夏3",
            "柯基服务队",
        )])

    def test_enterprise_read_returns_after_its_sender_jobs_finish(self):
        class EnterpriseExitClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.return_count = 0

            def get_visible_messages(
                self, chat, *, chat_type, enrich_senders=True, **_kwargs
            ):
                return [Message(
                    id="enterprise-incoming",
                    chat=chat,
                    content="新消息",
                    type=MessageType.TEXT,
                    direction=Direction.INCOMING,
                    chat_type=ChatType.GROUP,
                    chat_domain=ConversationDomain.WECOM,
                    chat_display_name="26夏3",
                    chat_organization="柯基服务队",
                )]

            def enrich_visible_senders(self, messages, *, chat=None, **_kwargs):
                item = list(messages)[0]
                return [replace(
                    item,
                    sender="成员",
                    sender_organization="柯基服务队",
                    raw={**item.raw, "sender_source": "context_menu_at"},
                )]

            def return_to_primary_sessions(self, **_kwargs):
                self.return_count += 1
                return True

        client = EnterpriseExitClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat(
            "柯基服务队-26夏3",
            ChatType.GROUP,
            domain=ConversationDomain.WECOM,
            display_name="26夏3",
            organization="柯基服务队",
        )
        service._ordinary_sender_jobs_paused_until = time.monotonic() + 20.0

        service._poll_chat(client, chat)

        self.assertEqual(client.return_count, 1)
        stored = self.store.get_messages(chat.id)[0]
        self.assertEqual(stored.sender, "成员")
        self.assertEqual(service.status()["sender_queue_depth"], 0)
        self.assertEqual(service.status()["last_sender_timings"]["attempts"], 1)

    def test_unread_sequence_anchor_preserves_repeated_short_reply(self):
        timestamp = datetime(2026, 8, 29, 15, 3, tzinfo=timezone.utc)

        class CollisionClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    Message(
                        id="known-anchor", chat=chat, content="上一条已知消息",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        timestamp=timestamp, chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="check-message", chat=chat, content="【查岗】",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        timestamp=timestamp, chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="reply-111", chat=chat, content="111",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        timestamp=timestamp, chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="weak-reply-1", chat=chat, content="1",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        timestamp=timestamp, chat_type=ChatType.GROUP,
                    ),
                ]

            def enrich_visible_senders(self, messages, *, chat=None, **_kwargs):
                item = list(messages)[0]
                sender = {
                    "【查岗】": "柯基小助手",
                    "111": "孙鑫礼",
                    "1": "夏天雨",
                }[item.content]
                return [replace(
                    item,
                    sender=sender,
                    sender_organization="柯基服务队",
                    raw={**item.raw, "sender_source": "context_menu_at"},
                )]

        client = CollisionClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat(
            "柯基服务队-26夏3", ChatType.GROUP,
            domain=ConversationDomain.WECOM,
            display_name="26夏3",
            organization="柯基服务队",
        )
        old, _ = self.store.save_message(Message(
            id="weak-reply-1", chat=chat.name, content="1",
            type=MessageType.TEXT, direction=Direction.INCOMING,
            timestamp=timestamp, chat_type=ChatType.GROUP,
            chat_domain=ConversationDomain.WECOM,
            chat_display_name="26夏3", chat_organization="柯基服务队",
        ))
        self.store.save_message(Message(
            id="known-anchor", chat=chat.name, content="上一条已知消息",
            type=MessageType.TEXT, direction=Direction.INCOMING,
            timestamp=timestamp, chat_type=ChatType.GROUP,
            chat_domain=ConversationDomain.WECOM,
            chat_display_name="26夏3", chat_organization="柯基服务队",
        ))

        service._poll_chat(client, chat, arrival_hint=True)
        while (job := service._next_sender_job()) is not None:
            service._execute_sender_job(client, job)

        replies = [
            item for item in self.store.get_messages(chat.id) if item.content == "1"
        ]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0].seq, old.seq)
        self.assertIsNone(replies[0].sender)
        self.assertEqual(replies[1].sender, "夏天雨")
        self.assertEqual(replies[1].sender_organization, "柯基服务队")
        with self.store._database() as db:
            raw = json.loads(db.execute(
                "SELECT raw_json FROM messages WHERE seq = ?", (replies[1].seq,)
            ).fetchone()["raw_json"])
        self.assertEqual(raw["identity_source"], "visible_sequence_anchor")
        self.assertEqual(raw["visible_message_id"], "weak-reply-1")
        self.assertEqual(
            self.store.get_message(replies[1].seq).as_dict()["received_at"],
            replies[1].received_at,
        )

        # Re-reading the same unread viewport derives the same anchored ID.
        service._poll_chat(client, chat, arrival_hint=True)
        self.assertEqual(
            len([item for item in self.store.get_messages(chat.id) if item.content == "1"]),
            2,
        )

    def test_repeated_unread_badge_does_not_duplicate_a_unique_message(self):
        class OneMessageClient(FakeServiceClient):
            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [Message(
                    id="unique-new", chat=chat, content="唯一新消息",
                    type=MessageType.TEXT, direction=Direction.INCOMING,
                    chat_type=ChatType.CONTACT,
                )]

        client = OneMessageClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat("重复红点会话", ChatType.CONTACT)

        service._poll_chat(client, chat, arrival_hint=True)
        service._poll_chat(client, chat, arrival_hint=True)

        self.assertEqual(len(self.store.get_messages(chat.id)), 1)

    def test_unread_order_drift_does_not_duplicate_a_strong_known_message(self):
        timestamp = datetime(2026, 9, 4, 10, 15, tzinfo=timezone.utc)
        rich_content = "【查岗】\n@韩玥 @谢佳学 @杨靖轩"

        def message(message_id, content):
            return Message(
                id=message_id,
                chat="顺序漂移群",
                content=content,
                type=MessageType.TEXT,
                direction=Direction.INCOMING,
                timestamp=timestamp,
                chat_type=ChatType.GROUP,
            )

        class DriftedViewportClient(FakeServiceClient):
            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    message("newer-anchor", "已经保存的后续消息"),
                    message("known-check", rich_content),
                    message("actual-new", "本轮真正的新消息"),
                ]

        client = DriftedViewportClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat("顺序漂移群", ChatType.GROUP)
        self.store.save_message(message("known-check", rich_content))
        self.store.save_message(message("newer-anchor", "已经保存的后续消息"))

        service._poll_chat(client, chat, arrival_hint=True)

        values = self.store.get_messages(chat.id)
        self.assertEqual(sum(item.content == rich_content for item in values), 1)
        self.assertEqual(sum(item.content == "本轮真正的新消息" for item in values), 1)

    def test_viewport_order_recovers_collision_between_newer_known_rows(self):
        timed = datetime(2026, 8, 29, 15, 3, tzinfo=timezone.utc)

        def message(message_id, content, *, timestamp=timed):
            return Message(
                id=message_id, chat="顺序恢复群", content=content,
                type=MessageType.TEXT, direction=Direction.INCOMING,
                timestamp=timestamp, chat_type=ChatType.GROUP,
                raw={"visible_occurrence": 0},
            )

        class OrderedViewportClient(FakeServiceClient):
            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    message("check-untimed", "【查岗】", timestamp=None),
                    message("one-untimed", "1", timestamp=None),
                    message("111-untimed", "111", timestamp=None),
                    message("end", "【查岗结束】"),
                    message("work", "[上班啦]"),
                ]

        client = OrderedViewportClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat("顺序恢复群", ChatType.GROUP)
        old_one, _ = self.store.save_message(message("old-one", "1"))
        self.store.save_message(message("check-timed", "【查岗】"))
        self.store.save_message(message("111-timed", "111"))
        self.store.save_message(message("end", "【查岗结束】"))
        self.store.save_message(message("work", "[上班啦]"))

        service._poll_chat(client, chat)
        first = self.store.get_messages(chat.id)
        service._poll_chat(client, chat)
        second = self.store.get_messages(chat.id)

        replies = [item for item in second if item.content == "1"]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0].seq, old_one.seq)
        self.assertEqual(replies[1].as_dict()["received_at"], replies[1].received_at)
        self.assertEqual([item.seq for item in first], [item.seq for item in second])

    def test_simulated_chat_receives_and_sends_without_ui_worker_or_login(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        group = service.add_simulated_chat("无微信调试群", ChatType.GROUP)

        incoming = service.inject_simulated_message(
            group.id,
            text="@机器人 请排查蓝屏",
            sender="调试用户",
            sender_organization="测试组织",
            is_at_me=True,
        )
        deliveries = service.claim_agent_messages(
            "simulation-agent",
            chat_ids=[group.id],
            timeout=0,
            require_sender=True,
            require_at_me=True,
            replay_existing=True,
        )
        outgoing = service.enqueue_text(
            group.id, "请先记录蓝屏代码", client_id="simulation-reply"
        )

        self.assertFalse(service.is_running)
        self.assertFalse(service.status()["wechat_connected"])
        self.assertEqual(deliveries[0].message.seq, incoming.seq)
        self.assertEqual(deliveries[0].message.sender, "调试用户")
        self.assertEqual(outgoing.direction, "outgoing")
        self.assertEqual(outgoing.delivery_status, "sent")
        self.assertTrue(outgoing.verified)
        self.assertEqual(self.client.sent, [])

    def test_simulated_group_requires_sender_and_normal_chat_rejects_injection(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        simulated = service.add_simulated_chat("调试群", ChatType.GROUP)
        normal = service.add_chat("真实群", ChatType.GROUP)
        with self.assertRaises(ValueError):
            service.inject_simulated_message(simulated.id, text="无发送人")
        with self.assertRaises(ValueError):
            service.inject_simulated_message(normal.id, text="伪造", sender="甲")

    def test_ui_worker_never_polls_simulated_chats(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        service.add_simulated_chat("只能留在本地", ChatType.GROUP)
        service.add_chat("允许读取微信", ChatType.CONTACT)
        service.start()
        deadline = time.monotonic() + 2
        while not self.client.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()

        self.assertTrue(self.client.calls)
        self.assertEqual({name for name, _kind in self.client.calls}, {"允许读取微信"})

    def test_pause_also_blocks_simulated_incoming_messages(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        simulated = service.add_simulated_chat("暂停中的调试会话", ChatType.CONTACT)
        service.configure(mode=SyncMode.PAUSED)

        with self.assertRaises(ServicePaused):
            service.inject_simulated_message(simulated.id, text="不应进入 Agent 链路")
        self.assertEqual(self.store.get_messages(simulated.id), [])

    def test_poll_does_not_append_an_older_source_exposed_after_its_quote(self):
        chat = self.store.upsert_chat("引用回跳群", ChatType.GROUP)
        self.store.save_message(Message(
            id="reply-with-quote",
            chat=chat.name,
            content="回复正文\n引用 黄泽文 的消息 : 已经发过的原文",
            type=MessageType.TEXT,
            direction=Direction.INCOMING,
            sender="成员",
            chat_type=ChatType.GROUP,
        ))

        class QuoteJumpClient(FakeServiceClient):
            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [Message(
                    id="late-source",
                    chat=chat,
                    content="已经发过的原文",
                    type=MessageType.TEXT,
                    direction=Direction.INCOMING,
                    chat_type=ChatType(chat_type),
                )]

        service = ui_service(self.store, client_factory=QuoteJumpClient, poll_gap=1.5)
        service._poll_chat(QuoteJumpClient(), chat)

        self.assertEqual(
            [item.content for item in self.store.get_messages(chat.id)],
            ["回复正文\n引用 黄泽文 的消息 : 已经发过的原文"],
        )

    def test_default_client_reads_configured_account_aliases(self):
        service = ui_service(self.store, poll_gap=1.5)
        with patch.dict("os.environ", {"BOWXT_MY_NAMES": "kirotta, bowxt "}):
            client = service._default_client()

        self.assertEqual(client.parser.my_names, ("kirotta", "bowxt"))

    def test_worker_clicks_enter_wechat_then_waits_for_real_main_ui(self):
        self.client.main_ui_ready = False
        self.client.enter_wechat_available = True
        service = ui_service(
            self.store,
            client_factory=lambda: self.client,
            poll_gap=1.5,
            auto_enter_wechat=True,
        )
        service.start()
        try:
            deadline = time.monotonic() + 3
            while (
                not service.status()["wechat_connected"]
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            status = service.status()
            self.assertTrue(status["wechat_connected"])
            self.assertEqual(self.client.enter_wechat_clicks, 1)
            self.assertEqual(status["auto_enter_wechat_attempts"], 1)
            self.assertIsNotNone(status["auto_enter_wechat_last_clicked_at"])
        finally:
            service.stop()

    def test_worker_discards_a_safety_locked_client_and_reconnects(self):
        clients = [FakeServiceClient(), FakeServiceClient()]
        clients[0].is_input_blocked = True

        def factory():
            return clients.pop(0)

        service = ui_service(
            self.store,
            client_factory=factory,
            poll_gap=1.5,
            sync_mode=SyncMode.UNREAD,
        )
        first = clients[0]
        second = clients[1]
        service.start()
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not second.connected:
                time.sleep(0.02)
            self.assertFalse(first.connected)
            self.assertTrue(second.connected)
            self.assertTrue(service.status()["wechat_connected"])
        finally:
            service.stop()

    def test_image_preview_is_queued_then_upgraded_from_viewer(self):
        class ImageClient(FakeServiceClient):
            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [Message(
                    id="image-1", chat=chat, content="[图片]", type=MessageType.IMAGE,
                    direction=Direction.INCOMING, chat_type=ChatType(chat_type),
                    bounds=Rect(250, 200, 650, 150),
                    image=MessageImage(b"preview", width=110, height=234),
                    raw={"image_bounds": {"x": 300, "y": 220, "width": 110, "height": 234}},
                )]

            def extract_visible_image(self, message, *, chat=None):
                return replace(
                    message,
                    image=MessageImage(
                        b"original", width=1200, height=2670, source="viewer_clipboard"
                    ),
                    raw={**message.raw, "image_source": "viewer_clipboard"},
                )

        client = ImageClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat("图片会话", ChatType.CONTACT)

        service._poll_chat(client, chat)
        self.assertEqual(service.status()["image_queue_depth"], 1)
        job = service._next_image_job()
        self.assertIsNotNone(job)
        service._execute_image_job(client, job)

        stored = self.store.get_messages(chat.id)[0]
        self.assertEqual(stored.image_source, "viewer_clipboard")
        self.assertEqual((stored.image_width, stored.image_height), (1200, 2670))

    def test_image_upgrade_retries_after_visible_id_drift_and_transient_failure(self):
        class RetryImageClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.reads = 0
                self.extract_attempts = 0

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                self.reads += 1
                return [Message(
                    id="image-before-time" if self.reads == 1 else "image-after-time",
                    chat=chat,
                    content="[图片]",
                    type=MessageType.IMAGE,
                    direction=Direction.INCOMING,
                    chat_type=ChatType(chat_type),
                    bounds=Rect(250, 200, 650, 150),
                    image=MessageImage(b"preview", width=110, height=234),
                    raw={
                        "visible_occurrence": 0,
                        "image_bounds": {"x": 300, "y": 220, "width": 110, "height": 234},
                    },
                )]

            def extract_visible_image(self, message, *, chat=None):
                self.extract_attempts += 1
                if self.extract_attempts == 1:
                    raise RuntimeError("viewer was not ready")
                return replace(
                    message,
                    image=MessageImage(
                        b"original", width=1200, height=2670,
                        source="viewer_clipboard",
                    ),
                    raw={**message.raw, "image_source": "viewer_clipboard"},
                )

        client = RetryImageClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        chat = service.add_chat("图片重试会话", ChatType.CONTACT)
        service._poll_chat(client, chat)

        first = service._next_image_job()
        self.assertIsNotNone(first)
        service._execute_image_job(client, first)
        self.assertEqual(service.status()["image_queue_depth"], 1)

        delayed = service._image_jobs.popleft()
        service._image_jobs.append(replace(delayed, not_before=0.0))
        second = service._next_image_job()
        self.assertIsNotNone(second)
        service._execute_image_job(client, second)

        stored = self.store.get_messages(chat.id)[0]
        self.assertEqual(stored.image_source, "viewer_clipboard")
        self.assertEqual(client.extract_attempts, 2)
        self.assertEqual(service.status()["image_queue_depth"], 0)

    def test_poll_enriches_every_new_group_message_in_the_same_burst(self):
        class BurstSenderClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.enriched_ids = []

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                self.calls.append((chat, ChatType(chat_type)))
                self.assert_no_inline_enrichment = enrich_senders
                return [
                    Message(
                        id=f"burst-{index}",
                        chat=chat,
                        content=f"群消息{index}",
                        type=MessageType.TEXT,
                        direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    )
                    for index in (1, 2, 3)
                ]

            def enrich_visible_senders(self, messages, *, chat=None):
                values = list(messages)
                self.enriched_ids.append([item.id for item in values])
                return [
                    replace(
                        item,
                        sender=f"成员{item.id.rsplit('-', 1)[-1]}",
                        raw={**item.raw, "sender_source": "profile_uia"},
                    )
                    for item in values
                ]

        client = BurstSenderClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("突发消息群", ChatType.GROUP)

        service._poll_chat(client, group)

        self.assertFalse(client.assert_no_inline_enrichment)
        self.assertEqual(service.status()["sender_queue_depth"], 3)
        while (job := service._next_sender_job()) is not None:
            service._execute_sender_job(client, job)
        self.assertEqual(client.enriched_ids, [["burst-1"], ["burst-2"], ["burst-3"]])
        self.assertEqual(
            [message.sender for message in self.store.get_messages(group.id)],
            ["成员1", "成员2", "成员3"],
        )
        service._poll_chat(client, group)
        self.assertEqual(service.status()["sender_queue_depth"], 0)

    def test_poll_prioritizes_mentioned_message_sender_enrichment(self):
        class MentionBurstClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    Message(
                        id="ordinary-before", chat=chat, content="普通旧消息",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="explicit-mention", chat=chat,
                        content="@kirotta 请帮我确认型号", is_at_me=True,
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="ordinary-after", chat=chat, content="另一条普通消息",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    ),
                ]

        client = MentionBurstClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("发送人优先级群", ChatType.GROUP)

        service._poll_chat(client, group)

        self.assertEqual(
            [job.content for job in service._sender_jobs],
            ["@kirotta 请帮我确认型号", "普通旧消息", "另一条普通消息"],
        )

    def test_mentioned_sender_globally_jumps_existing_sender_backlog(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        group = service.add_chat("全局发送人优先级群", ChatType.GROUP)
        for index, is_at_me in enumerate((False, False, True), start=1):
            message = Message(
                id=f"global-priority-{index}",
                chat=group.name,
                content="@kirotta 新问题" if is_at_me else f"普通消息{index}",
                is_at_me=is_at_me,
                type=MessageType.TEXT,
                direction=Direction.INCOMING,
                chat_type=ChatType.GROUP,
            )
            stored, _created = self.store.save_message(message)
            service._queue_sender_job(group.id, message, stored.seq)

        mentioned = service._next_sender_job(mentions_only=True)

        self.assertIsNotNone(mentioned)
        self.assertTrue(mentioned.is_at_me)
        self.assertEqual(mentioned.content, "@kirotta 新问题")
        self.assertEqual(
            [job.content for job in service._sender_jobs],
            ["普通消息1", "普通消息2"],
        )

    def test_mentioned_sender_enrichment_leaves_a_window_for_the_reply(self):
        class MentionBurstClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    Message(
                        id="mention-first", chat=chat, content="@kirotta 请回答",
                        is_at_me=True, type=MessageType.TEXT,
                        direction=Direction.INCOMING, chat_type=ChatType.GROUP,
                    ),
                    Message(
                        id="ordinary-next", chat=chat, content="普通消息",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    ),
                ]

            def enrich_visible_senders(self, messages, *, chat=None):
                item = list(messages)[0]
                return [replace(item, sender="成员")]

        client = MentionBurstClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("回复窗口群", ChatType.GROUP)
        service._poll_chat(client, group)

        mentioned = service._next_sender_job()
        self.assertIsNotNone(mentioned)
        self.assertTrue(mentioned.is_at_me)
        service._execute_sender_job(client, mentioned)

        self.assertIsNone(service._next_sender_job())
        service._ordinary_sender_jobs_paused_until = 0.0
        ordinary = service._next_sender_job()
        self.assertIsNotNone(ordinary)
        self.assertFalse(ordinary.is_at_me)

    def test_enterprise_fast_lane_ignores_reply_window_sender_pause(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        enterprise = service.add_chat(
            "柯基服务队-26夏3",
            ChatType.GROUP,
            domain=ConversationDomain.WECOM,
            display_name="26夏3",
            organization="柯基服务队",
        )
        message = Message(
            id="enterprise-current-viewport",
            chat=enterprise.name,
            content="【查岗】\n@成员",
            type=MessageType.TEXT,
            direction=Direction.INCOMING,
            chat_type=ChatType.GROUP,
            chat_domain=ConversationDomain.WECOM,
            chat_display_name="26夏3",
            chat_organization="柯基服务队",
        )
        stored, _created = self.store.save_message(message)
        service._queue_sender_job(enterprise.id, message, stored.seq)
        service._ordinary_sender_jobs_paused_until = time.monotonic() + 20.0

        self.assertIsNone(service._next_sender_job(chat_id=enterprise.id))
        current = service._next_sender_job(
            chat_id=enterprise.id,
            ignore_ordinary_pause=True,
        )

        self.assertIsNotNone(current)
        self.assertEqual(current.message_seq, stored.seq)

    def test_mentioned_sender_reuses_the_just_parsed_visible_message(self):
        class FastMentionClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.read_count = 0
                self.current_only_values = []

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                self.read_count += 1
                return [Message(
                    id="fresh-mention",
                    chat=chat,
                    content="@kirotta 新问题",
                    is_at_me=True,
                    type=MessageType.TEXT,
                    direction=Direction.INCOMING,
                    chat_type=ChatType.GROUP,
                    bounds=Rect(260, 220, 520, 80),
                )]

            def enrich_visible_senders(
                self, messages, *, chat=None, current_only=False
            ):
                self.current_only_values.append(current_only)
                item = list(messages)[0]
                return [replace(item, sender="成员")]

        client = FastMentionClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("快速资料卡群", ChatType.GROUP)
        service._poll_chat(client, group)

        job = service._next_sender_job()
        self.assertIsNotNone(job)
        service._execute_sender_job(client, job)

        self.assertEqual(client.read_count, 1)
        self.assertEqual(client.current_only_values, [True])
        timings = service.status()["last_sender_timings"]
        self.assertTrue(timings["used_current_message"])
        self.assertLess(timings["locate_s"], 0.1)

    def test_sender_enrichment_retries_a_transient_context_menu_miss(self):
        class RetrySenderClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.enrichment_attempts = 0

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [Message(
                    id="retry-sender", chat=chat, content="yunn",
                    type=MessageType.TEXT, direction=Direction.INCOMING,
                    chat_type=ChatType.GROUP,
                )]

            def enrich_visible_senders(self, messages, *, chat=None):
                item = list(messages)[0]
                self.enrichment_attempts += 1
                if self.enrichment_attempts == 1:
                    return [item]
                return [replace(
                    item,
                    sender="孙文辉",
                    sender_organization="柯基服务队",
                    raw={**item.raw, "sender_source": "context_menu_at"},
                )]

        client = RetrySenderClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("发送人重试群", ChatType.GROUP)
        service._poll_chat(client, group)

        first = service._next_sender_job()
        self.assertIsNotNone(first)
        service._execute_sender_job(client, first)
        self.assertEqual(service.status()["sender_queue_depth"], 1)

        delayed = service._sender_jobs.popleft()
        service._sender_jobs.append(replace(delayed, not_before=0.0))
        second = service._next_sender_job()
        self.assertIsNotNone(second)
        service._execute_sender_job(client, second)

        stored = self.store.get_messages(group.id)[0]
        self.assertEqual(stored.sender, "孙文辉")
        self.assertEqual(stored.sender_organization, "柯基服务队")
        self.assertEqual(client.enrichment_attempts, 2)
        self.assertEqual(service.status()["sender_queue_depth"], 0)

    def test_sender_enrichment_recovers_when_rendered_time_changes_visible_id(self):
        class TimeDriftClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.reads = 0
                self.enriched_ids = []

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                self.reads += 1
                return [Message(
                    id="before-time" if self.reads == 1 else "after-time",
                    chat=chat,
                    content="【查岗】\n@甲 @乙",
                    type=MessageType.TEXT,
                    direction=Direction.INCOMING,
                    chat_type=ChatType.GROUP,
                    raw={"visible_occurrence": 0},
                )]

            def enrich_visible_senders(self, messages, *, chat=None):
                item = list(messages)[0]
                self.enriched_ids.append(item.id)
                return [replace(
                    item,
                    sender="柯基小助手",
                    sender_organization="柯基服务队",
                    raw={**item.raw, "sender_source": "context_menu_at"},
                )]

        client = TimeDriftClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("时间漂移群", ChatType.GROUP)
        service._poll_chat(client, group)

        job = service._next_sender_job()
        self.assertIsNotNone(job)
        service._execute_sender_job(client, job)

        stored = self.store.get_messages(group.id)[0]
        self.assertEqual(stored.sender, "柯基小助手")
        self.assertEqual(client.enriched_ids, ["after-time"])
        self.assertEqual(service.status()["sender_queue_depth"], 0)

    def test_send_jumps_ahead_of_remaining_sender_jobs(self):
        class PriorityClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.actions = []
                self.first_sender_started = threading.Event()
                self.first_sender_gate = threading.Event()

            def get_visible_messages(self, chat, *, chat_type, enrich_senders=True):
                return [
                    Message(
                        id=f"priority-{index}", chat=chat, content=f"新消息{index}",
                        type=MessageType.TEXT, direction=Direction.INCOMING,
                        chat_type=ChatType.GROUP,
                    )
                    for index in (1, 2)
                ]

            def enrich_visible_senders(self, messages, *, chat=None):
                item = list(messages)[0]
                self.actions.append(f"sender-{item.id}")
                if not self.first_sender_started.is_set():
                    self.first_sender_started.set()
                    self.first_sender_gate.wait(2)
                return [replace(item, sender="成员")]

            def send_text(self, chat, text, *, chat_type, mentions=()):
                self.actions.append("send")
                return super().send_text(chat, text, chat_type=chat_type, mentions=mentions)

        client = PriorityClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("优先发送群", ChatType.GROUP)
        service.start()
        self.assertTrue(client.first_sender_started.wait(2))

        service.enqueue_text(group.id, "紧急发送")
        client.first_sender_gate.set()
        deadline = time.monotonic() + 3
        while len(client.actions) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()

        self.assertEqual(client.actions[:3], ["sender-priority-1", "send", "sender-priority-2"])

    def test_pending_send_interrupts_current_sender_read_at_safe_checkpoint(self):
        class InterruptibleClient(FakeServiceClient):
            def __init__(self):
                super().__init__()
                self.uia_sender = True
                self.actions = []
                self.read_started = threading.Event()
                self.continue_read = threading.Event()

            def get_visible_messages(
                self, chat, *, chat_type, enrich_senders=True,
                should_interrupt=None,
            ):
                self.visible_chat = chat
                if enrich_senders:
                    return []
                self.read_started.set()
                self.continue_read.wait(2)
                if should_interrupt is not None and should_interrupt():
                    raise BackgroundOperationInterrupted("yield")
                return []

            def send_text(self, chat, text, *, chat_type, mentions=()):
                self.actions.append("send")
                return super().send_text(chat, text, chat_type=chat_type, mentions=mentions)

        client = InterruptibleClient()
        service = ui_service(self.store, client_factory=lambda: client, poll_gap=1.5)
        group = service.add_chat("抢占群", ChatType.GROUP)
        stored, _created = self.store.save_message(Message(
            id="read-in-progress", chat=group.name, content="旧消息",
            type=MessageType.TEXT, direction=Direction.INCOMING,
            chat_type=ChatType.GROUP,
        ))
        service._queue_sender_job(
            group.id,
            Message(
                id="read-in-progress", chat=group.name, content="旧消息",
                type=MessageType.TEXT, direction=Direction.INCOMING,
                chat_type=ChatType.GROUP,
            ),
            stored.seq,
        )
        service.start()
        self.assertTrue(client.read_started.wait(2))

        service.enqueue_text(group.id, "优先回复")
        client.continue_read.set()
        deadline = time.monotonic() + 3
        while not client.actions and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()

        self.assertEqual(client.actions[0], "send")

    def test_concurrent_callers_are_serialized_through_one_worker(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        one = service.add_chat("一", ChatType.CONTACT)
        two = service.add_chat("二", ChatType.CONTACT)
        service.start()
        deadline = time.monotonic() + 2
        while not service.status()["wechat_connected"] and time.monotonic() < deadline:
            time.sleep(0.01)
        results = []
        threads = [
            threading.Thread(target=lambda chat=chat: results.append(service.send_text(chat.id, chat.name)))
            for chat in (one, two)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(4)
        service.stop()
        self.assertEqual({item.content for item in results}, {"一", "二"})
        self.assertEqual(len(self.client.sent), 2)
        self.assertFalse(any(thread.is_alive() for thread in threads))

    def test_unread_discovery_persists_and_emits_a_new_chat(self):
        self.client.unread = ["自动会话"]
        self.client.discovered_types["自动会话"] = ChatType.GROUP
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        subscriber = service.events.subscribe()
        service.start()
        deadline = time.monotonic() + 2
        while not self.store.list_chats() and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()
        self.assertEqual([chat.name for chat in self.store.list_chats()], ["自动会话"])
        self.assertEqual(self.store.list_chats()[0].chat_type, ChatType.GROUP)
        self.assertIn(("自动会话", ChatType.GROUP), self.client.calls)
        events = []
        while not subscriber.empty():
            events.append(subscriber.get_nowait())
        self.assertTrue(any(event.get("type") == "chat" for event in events))

    def test_unread_mode_drains_all_badges_without_polling_quiet_chats(self):
        service = ui_service(
            self.store,
            client_factory=lambda: self.client,
            poll_gap=1.5,
            sync_mode=SyncMode.UNREAD,
        )
        service.add_chat("安静会话", ChatType.CONTACT)
        self.client.unread = ["未读甲", "未读乙"]

        service.start()
        deadline = time.monotonic() + 2
        while len(self.client.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()

        called = [name for name, _kind in self.client.calls]
        self.assertIn("未读甲", called)
        self.assertIn("未读乙", called)
        self.assertNotIn("安静会话", called)
        self.assertEqual(service.status()["mode"], "unread")

    def test_pause_stops_connect_poll_and_send_until_resume(self):
        service = ui_service(
            self.store,
            client_factory=lambda: self.client,
            poll_gap=1.5,
            sync_mode=SyncMode.UNREAD,
        )
        chat = service.add_chat("暂停会话", ChatType.CONTACT)
        service.configure(paused=True)
        service.start()
        time.sleep(0.08)
        self.assertFalse(self.client.connected)
        self.assertEqual(self.client.calls, [])
        with self.assertRaises(ServicePaused):
            service.enqueue_text(chat.id, "不会排队")
        with self.assertRaises(ServicePaused):
            service.claim_agent_messages("paused-agent")

        self.client.unread = [chat.name]
        service.configure(paused=False)
        self.assertEqual(service.status()["mode"], "unread")
        deadline = time.monotonic() + 2
        while not self.client.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()
        self.assertTrue(self.client.calls)

    def test_async_send_returns_pending_and_accepts_another_while_busy(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        chat = service.add_chat("异步会话", ChatType.CONTACT)
        self.client.send_gate = threading.Event()
        service.start()
        deadline = time.monotonic() + 2
        while not service.status()["wechat_connected"] and time.monotonic() < deadline:
            time.sleep(0.01)

        started = time.monotonic()
        first = service.enqueue_text(chat.id, "第一条", client_id="first")
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(first.delivery_status, "pending")
        self.assertTrue(self.client.send_started.wait(1))
        second = service.enqueue_text(chat.id, "第二条", client_id="second")
        self.assertEqual(second.delivery_status, "pending")
        self.assertGreaterEqual(service.status()["queue_depth"], 1)

        self.client.send_gate.set()
        deadline = time.monotonic() + 3
        while len(self.client.sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()
        self.assertEqual([item[1] for item in self.client.sent], ["第一条", "第二条"])
        self.assertIn("queue_wait_s", service.status()["last_send_timings"])
        self.assertIn("worker_total_s", service.status()["last_send_timings"])
        self.assertIn("end_to_end_s", service.status()["last_send_timings"])
        self.assertEqual(
            [
                item.delivery_status for item in self.store.get_messages(chat.id)
                if item.content in {"第一条", "第二条"}
            ],
            ["sent", "sent"],
        )

    def test_runtime_delays_can_be_changed_with_safe_bounds(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        status = service.configure(poll_gap=3.5, action_delay=0.08)
        self.assertEqual(status["poll_gap"], 3.5)
        self.assertEqual(status["action_delay"], 0.08)
        self.assertEqual(service.configure(mode="unread")["mode"], "unread")
        self.assertEqual(service.configure(mode="paused")["mode"], "paused")
        self.assertEqual(service.configure(mode="polling")["mode"], "polling")
        with self.assertRaises(ValueError):
            service.configure(mode="invalid")
        with self.assertRaises(ValueError):
            service.configure(poll_gap=1.0)
        with self.assertRaises(ValueError):
            service.configure(action_delay=0.03)

        service.start()
        deadline = time.monotonic() + 2
        while not self.client.operation_delays and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()
        self.assertEqual(self.client.operation_delays[0], 0.08)

    def test_repeated_client_id_is_idempotent(self):
        service = ui_service(self.store, client_factory=lambda: self.client, poll_gap=1.5)
        chat = service.add_chat("幂等会话", ChatType.CONTACT)
        service.configure(paused=True)
        service.start()
        service.configure(paused=False)
        first = service.enqueue_text(chat.id, "只发送一次", client_id="same-request")
        second = service.enqueue_text(chat.id, "只发送一次", client_id="same-request")
        deadline = time.monotonic() + 2
        while len(self.client.sent) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        service.stop()
        self.assertEqual(first.seq, second.seq)
        self.assertEqual(len([item for item in self.client.sent if item[1] == "只发送一次"]), 1)
