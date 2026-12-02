import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bowxt.agent import AgentAPIError, AgentClient
from bowxt.models import ChatType, Direction, Message, MessageType
from bowxt.service import BowxtService
from bowxt.store import SQLiteStore
from bowxt.web import BowxtHTTPServer


class AgentClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "messages.db")
        self.service = BowxtService(self.store, client_factory=lambda: None, poll_gap=1.5)
        self.server = BowxtHTTPServer(("127.0.0.1", 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = AgentClient(
            "test-agent", base_url=f"http://127.0.0.1:{self.server.server_port}"
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.temp.cleanup()

    def test_claim_ack_and_structured_group_fields(self):
        self.store.save_message(Message(
            id="agent-http-1",
            chat="Agent 测试群",
            content="@机器人 请处理",
            type=MessageType.TEXT,
            direction=Direction.INCOMING,
            sender="群成员",
            sender_organization="测试组织",
            chat_type=ChatType.GROUP,
            is_at_me=True,
        ))

        chat = self.client.list_chats()[0]
        deliveries = self.client.claim(
            chat_ids=[chat.id], timeout=0, replay_existing=True
        )

        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].message.sender, "群成员")
        self.assertEqual(deliveries[0].message.sender_organization, "测试组织")
        self.assertTrue(deliveries[0].message.is_at_me)
        self.client.ack(deliveries[0])
        self.assertEqual(self.client.claim(timeout=0), [])

    def test_agent_log_round_trip(self):
        value = self.client.log(
            "info", "开始处理", event="run_started", context={"conversation": "群"}
        )
        self.assertEqual(value.agent, "test-agent")
        self.assertEqual(value.context, {"conversation": "群"})
        self.assertEqual(self.store.get_agent_logs(recent=True)[0].event, "run_started")

    def test_managed_agent_can_publish_and_remove_declarative_panel(self):
        self.store.create_agent_instance("test-agent", "missing-plugin", "Test Agent")

        panel = self.client.publish_panel(
            "conversations",
            "会话信息",
            [{"label": "客户群", "meta": "1 个会话", "children": [
                {"label": "conversation-id", "value": "你好"}
            ]}],
        )

        self.assertEqual(panel["agent"], "test-agent")
        self.assertEqual(panel["document"]["version"], 1)
        stored = self.store.get_agent_panel("test-agent", "conversations")
        self.assertEqual(stored.title, "会话信息")
        self.client.delete_panel("conversations")
        self.assertEqual(self.store.list_agent_panels("test-agent"), [])

    def test_history_round_trip(self):
        before = Message(
            id="history-before",
            chat="Agent 历史群",
            content="窗口外",
            type=MessageType.TEXT,
            direction=Direction.INCOMING,
            sender="甲",
            timestamp=datetime(2026, 8, 20, 9, 59, tzinfo=timezone.utc),
            chat_type=ChatType.GROUP,
        )
        inside = Message(
            id="history-inside",
            chat="Agent 历史群",
            content="窗口内",
            type=MessageType.TEXT,
            direction=Direction.INCOMING,
            sender="乙",
            timestamp=datetime(2026, 8, 20, 10, 30, tzinfo=timezone.utc),
            chat_type=ChatType.GROUP,
        )
        stored_before, _ = self.store.save_message(before)
        stored_inside, _ = self.store.save_message(inside)
        with self.store._database() as db:
            db.execute(
                "UPDATE messages SET received_at = ? WHERE seq = ?",
                ("2026-08-20T09:59:00+00:00", stored_before.seq),
            )
            db.execute(
                "UPDATE messages SET received_at = ? WHERE seq = ?",
                ("2026-08-20T10:30:00+00:00", stored_inside.seq),
            )

        history = self.client.get_history(
            "Agent 历史群",
            duration_seconds=3600,
            until=datetime(2026, 8, 20, 11, 0, tzinfo=timezone.utc),
        )
        self.assertEqual([item.content for item in history], ["窗口内"])
        self.assertEqual(history[0].received_at, "2026-08-20T10:30:00+00:00")

    def test_exact_contact_send_does_not_create_unknown_chat(self):
        chat = self.store.create_simulated_chat("hzw", ChatType.CONTACT)
        queued = self.client.send_message(
            "hzw", "日报已更新", client_id="daily-report-test"
        )
        self.assertEqual(queued.chat_id, chat.id)
        self.assertEqual(queued.delivery_status, "sent")

        before = len(self.store.list_chats())
        with self.assertRaises(AgentAPIError) as denied:
            self.client.send_message("不存在的人", "不能发送")
        self.assertEqual(denied.exception.status, 404)
        self.assertEqual(len(self.store.list_chats()), before)

    def test_managed_tasks_are_leased_and_acknowledged(self):
        self.store.create_agent_instance("test-agent", "missing-plugin", "Test Agent")
        queued = self.store.enqueue_agent_task(
            "test-agent", "daily_report", {"date": "2026-08-23"}
        )
        claimed = self.client.claim_tasks(limit=1, lease_seconds=60)
        self.assertEqual([item.id for item in claimed], [queued.id])
        self.assertEqual(claimed[0].payload, {"date": "2026-08-23"})
        self.client.ack_task(claimed[0])
        self.assertEqual(self.store.get_agent_task(queued.id).status, "completed")

    def test_managed_tasks_stop_after_configured_attempt_limit(self):
        self.store.create_agent_instance("test-agent", "missing-plugin", "Test Agent")
        queued = self.store.enqueue_agent_task(
            "test-agent", "daily_report", {}, max_attempts=2
        )

        first = self.client.claim_tasks(limit=1, lease_seconds=60)[0]
        self.assertEqual(first.max_attempts, 2)
        self.client.nack_task(first, "temporary failure", retry_delay=0)
        self.assertEqual(self.store.get_agent_task(queued.id).status, "pending")

        second = self.client.claim_tasks(limit=1, lease_seconds=60)[0]
        self.client.nack_task(second, "still failing", retry_delay=0)
        failed = self.store.get_agent_task(queued.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.attempts, 2)
        self.assertEqual(failed.last_error, "still failing")
        self.assertIsNotNone(failed.completed_at)
        self.assertEqual(self.client.claim_tasks(limit=1, lease_seconds=60), [])

    def test_managed_task_can_fail_without_retry(self):
        self.store.create_agent_instance("test-agent", "missing-plugin", "Test Agent")
        queued = self.store.enqueue_agent_task("test-agent", "daily_report", {})
        claimed = self.client.claim_tasks(limit=1, lease_seconds=60)[0]

        self.client.fail_task(claimed, "quota exhausted")

        failed = self.store.get_agent_task(queued.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.attempts, 1)
        self.assertEqual(failed.last_error, "quota exhausted")

if __name__ == "__main__":
    unittest.main()
