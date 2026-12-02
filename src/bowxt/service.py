from __future__ import annotations

import os
import inspect
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

from .client import WeChatClient
from .errors import BackgroundOperationInterrupted, ServicePaused
from .models import (
    ConversationDomain,
    ConversationRef,
    ChatType,
    Direction,
    Message,
    MessageImage,
    MessageType,
    SendReceipt,
)
from .store import AgentDelivery, AgentLog, SQLiteStore, StoredChat, StoredMessage


class SyncMode(str, Enum):
    DATABASE = "database"
    POLLING = "polling"
    UNREAD = "unread"
    PAUSED = "paused"


class EventBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass


@dataclass(slots=True)
class _SendCommand:
    chat_id: int
    text: str
    mentions: tuple[str, ...]
    pending_seq: int
    queued_at: float = field(default_factory=time.monotonic)
    completed: threading.Event = field(default_factory=threading.Event)
    result: StoredMessage | None = None
    error: BaseException | None = None


@dataclass(frozen=True, slots=True)
class _SenderJob:
    chat_id: int
    visible_message_id: str
    message_seq: int
    visible_message: Message = field(repr=False, compare=False)
    content: str
    message_type: str
    direction: str
    visible_occurrence: int
    is_at_me: bool = False
    attempts: int = 0
    not_before: float = 0.0
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class _ImageJob:
    chat_id: int
    visible_message_id: str
    message_seq: int
    content: str
    message_type: str
    direction: str
    visible_occurrence: int
    attempts: int = 0
    not_before: float = 0.0


class BowxtService:
    """One safe UI worker exposed as a concurrent multi-chat service.

    HTTP threads never touch WeChat. They enqueue writes while one worker owns
    all focus changes, AT-SPI reads and XTest events. This is the only reliable
    meaning of concurrent multi-chat operation for a single desktop window.
    """

    def __init__(
        self,
        store: SQLiteStore,
        *,
        client_factory: Callable[[], WeChatClient] | None = None,
        poll_gap: float = 1.5,
        discovery_interval: float = 4.0,
        action_delay: float = 0.12,
        sync_mode: SyncMode | str = SyncMode.DATABASE,
        auto_enter_wechat: bool = True,
    ):
        if poll_gap < 1.5:
            raise ValueError("poll_gap below 1.5s is intentionally rejected")
        self.store = store
        self.poll_gap = float(poll_gap)
        if not 0.06 <= float(action_delay) <= 0.5:
            raise ValueError("action_delay must be between 0.06 and 0.5 seconds")
        self.action_delay = float(action_delay)
        self.auto_enter_wechat = bool(auto_enter_wechat)
        self.discovery_interval = max(float(discovery_interval), 4.0)
        self._mode = SyncMode(sync_mode)
        self._resume_mode = (
            self._mode if self._mode is not SyncMode.PAUSED else SyncMode.DATABASE
        )
        self.events = EventBroker()
        self._client_factory = client_factory or self._default_client
        self._commands: queue.Queue[_SendCommand] = queue.Queue(maxsize=128)
        self._sender_jobs: deque[_SenderJob] = deque()
        self._sender_job_keys: set[tuple[int, int]] = set()
        self._sender_fast_lane_chat_id: int | None = None
        self._database_reader = None
        self._ordinary_sender_jobs_paused_until = 0.0
        self._image_jobs: deque[_ImageJob] = deque()
        self._image_job_keys: set[tuple[int, int]] = set()
        self._stop = threading.Event()
        self._paused = threading.Event()
        if self._mode is SyncMode.PAUSED:
            self._paused.set()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._database_thread: threading.Thread | None = None
        self._sender_event_seqs: set[int] = set()
        self._last_unread_viewports: dict[int, tuple[str, ...]] = {}
        self._status_lock = threading.Lock()
        self._status: dict[str, Any] = {
            "running": False,
            "wechat_connected": False,
            "last_error": None,
            "active_chat": None,
            "last_send_timings": None,
            "auto_enter_wechat": self.auto_enter_wechat,
            "auto_enter_wechat_attempts": 0,
            "auto_enter_wechat_last_clicked_at": None,
        }

    def _default_client(self) -> WeChatClient:
        my_names = tuple(
            value.strip()
            for value in os.environ.get("BOWXT_MY_NAMES", "").split(",")
            if value.strip()
        )
        client = WeChatClient(
            visual_direction=True,
            uia_sender=os.environ.get("BOWXT_UIA_SENDER", "1") == "1",
            my_names=my_names,
        )
        client.set_operation_delay(self.action_delay)
        return client

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> "BowxtService":
        if self.is_running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="bowxt-ui-worker", daemon=True)
        self._thread.start()
        self._database_thread = threading.Thread(
            target=self._run_database, name="bowxt-database-reader", daemon=True
        )
        self._database_thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=10.0)
        if self._database_thread and self._database_thread is not threading.current_thread():
            self._database_thread.join(timeout=10.0)

    def status(self) -> dict[str, Any]:
        with self._status_lock:
            value = dict(self._status)
        value["running"] = bool(value.get("running") and self.is_running)
        value["chat_count"] = len(self.store.list_chats(enabled_only=True))
        value["paused"] = self._paused.is_set()
        value["mode"] = self._mode.value
        value["poll_gap"] = self.poll_gap
        value["action_delay"] = self.action_delay
        value["queue_depth"] = self._commands.qsize()
        value["sender_queue_depth"] = len(self._sender_jobs)
        value["image_queue_depth"] = len(self._image_jobs)
        return value

    def configure(
        self,
        *,
        paused: bool | None = None,
        mode: SyncMode | str | None = None,
        poll_gap: float | None = None,
        action_delay: float | None = None,
    ) -> dict[str, Any]:
        if paused is not None and mode is not None:
            raise ValueError("configure accepts either mode or paused, not both")
        if poll_gap is not None:
            value = float(poll_gap)
            if not 1.5 <= value <= 30.0:
                raise ValueError("poll_gap must be between 1.5 and 30 seconds")
            self.poll_gap = value
        if action_delay is not None:
            value = float(action_delay)
            if not 0.06 <= value <= 0.5:
                raise ValueError("action_delay must be between 0.06 and 0.5 seconds")
            self.action_delay = value
        if mode is not None:
            selected = SyncMode(mode)
            self._mode = selected
            if selected is SyncMode.PAUSED:
                self._paused.set()
            else:
                self._resume_mode = selected
                self._paused.clear()
        elif paused is not None:
            if not isinstance(paused, bool):
                raise ValueError("paused must be a boolean")
            if paused:
                if self._mode is not SyncMode.PAUSED:
                    self._resume_mode = self._mode
                self._mode = SyncMode.PAUSED
                self._paused.set()
            else:
                self._mode = self._resume_mode
                self._paused.clear()
        self._wake.set()
        self.events.publish({"type": "status", "status": self.status()})
        return self.status()

    def add_chat(
        self,
        name: str,
        chat_type: ChatType | str = ChatType.UNKNOWN,
        *,
        source: str = "manual",
        domain: ConversationDomain | str = ConversationDomain.AUTO,
        display_name: str | None = None,
        organization: str | None = None,
    ) -> StoredChat:
        before = {chat.name for chat in self.store.list_chats()}
        chat = self.store.upsert_chat(
            name,
            chat_type,
            source=source,
            domain=domain,
            display_name=display_name,
            organization=organization,
        )
        if chat.name not in before:
            self.events.publish({"type": "chat", "chat": chat.as_dict()})
        self._wake.set()
        return chat

    def add_simulated_chat(
        self, name: str, chat_type: ChatType | str
    ) -> StoredChat:
        chat = self.store.create_simulated_chat(name, chat_type)
        self.events.publish({"type": "chat", "chat": chat.as_dict()})
        return chat

    def inject_simulated_message(
        self,
        chat_id: int,
        *,
        text: str = "",
        sender: str | None = None,
        sender_organization: str | None = None,
        timestamp: datetime | None = None,
        is_at_me: bool = False,
        image: MessageImage | None = None,
    ) -> StoredMessage:
        """Persist a fabricated incoming message and wake normal Agent consumers."""

        if self._paused.is_set():
            raise ServicePaused("bowxt UI worker is paused")
        chat = self.store.get_chat(chat_id)
        if chat.source != "simulation":
            raise ValueError("messages can only be simulated inside a simulated chat")
        clean_text = str(text or "").strip()
        if image is None and not clean_text:
            raise ValueError("simulated text must not be empty")
        if len(clean_text) > 20_000:
            raise ValueError("simulated text must not exceed 20000 characters")
        clean_sender = " ".join(str(sender or "").split())
        clean_organization = " ".join(str(sender_organization or "").split())
        if chat.chat_type is ChatType.GROUP and not clean_sender:
            raise ValueError("simulated group messages require a sender")
        if len(clean_sender) > 128 or len(clean_organization) > 128:
            raise ValueError("sender and organization must not exceed 128 characters")
        if chat.chat_type is ChatType.CONTACT:
            clean_sender = clean_sender or chat.name
            clean_organization = ""
        message_time = timestamp or datetime.now(timezone.utc)
        if message_time.tzinfo is None or message_time.utcoffset() is None:
            raise ValueError("simulated message timestamp must include a timezone")
        message = Message(
            id=f"simulation:{uuid.uuid4().hex}",
            chat=chat.name,
            content=clean_text or "[图片]",
            type=MessageType.IMAGE if image is not None else MessageType.TEXT,
            direction=Direction.INCOMING,
            sender=clean_sender,
            sender_organization=clean_organization or None,
            timestamp=message_time.astimezone(timezone.utc),
            chat_type=chat.chat_type,
            is_at_me=bool(is_at_me),
            image=image,
            raw={"source": "simulation", "sender_source": "simulation"},
        )
        stored, _created = self.store.save_message(message)
        self.events.publish({"type": "message", "message": stored.as_dict()})
        return stored

    def update_chat_type(self, chat_id: int, chat_type: ChatType | str) -> StoredChat:
        chat = self.store.update_chat_type(chat_id, chat_type)
        self.events.publish({"type": "chat", "chat": chat.as_dict()})
        self._wake.set()
        return chat

    def claim_agent_messages(
        self,
        consumer: str,
        *,
        chat_ids: Iterable[int] = (),
        limit: int = 8,
        lease_seconds: float = 60.0,
        timeout: float = 0.0,
        require_sender: bool = False,
        require_at_me: bool = False,
        replay_existing: bool = False,
        deny_all_chats: bool = False,
    ) -> list[AgentDelivery]:
        """Long-poll the durable incoming-message stream for an Agent.

        The store lease is the source of truth; the in-memory broker is used
        only as a wake-up hint, so reconnects and process restarts do not lose
        messages.
        """

        if self._paused.is_set():
            raise ServicePaused("bowxt UI worker is paused")
        selected_chat_ids = tuple(dict.fromkeys(int(item) for item in chat_ids))
        wait_seconds = min(max(float(timeout), 0.0), 25.0)
        deadline = time.monotonic() + wait_seconds
        subscriber = self.events.subscribe() if wait_seconds else None
        try:
            while True:
                if self._paused.is_set():
                    raise ServicePaused("bowxt UI worker is paused")
                deliveries = self.store.claim_agent_messages(
                    consumer,
                    chat_ids=selected_chat_ids,
                    limit=limit,
                    lease_seconds=lease_seconds,
                    require_sender=require_sender,
                    require_at_me=require_at_me,
                    replay_existing=replay_existing,
                    deny_all_chats=deny_all_chats,
                )
                if deliveries or subscriber is None:
                    return deliveries
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                try:
                    subscriber.get(timeout=remaining)
                except queue.Empty:
                    return []
        finally:
            if subscriber is not None:
                self.events.unsubscribe(subscriber)

    def ack_agent_message(self, consumer: str, message_seq: int, lease_token: str) -> None:
        self.store.ack_agent_message(consumer, message_seq, lease_token)

    def nack_agent_message(
        self,
        consumer: str,
        message_seq: int,
        lease_token: str,
        *,
        error: str = "",
        retry_delay: float = 5.0,
    ) -> None:
        self.store.nack_agent_message(
            consumer,
            message_seq,
            lease_token,
            error=error,
            retry_delay=retry_delay,
        )
        self.events.publish({"type": "agent_delivery_retry", "consumer": consumer})

    def log_agent(
        self,
        agent: str,
        level: str,
        message: str,
        *,
        event: str = "log",
        context: dict[str, Any] | None = None,
    ) -> AgentLog:
        value = self.store.append_agent_log(
            agent,
            level,
            message,
            event=event,
            context=context,
        )
        self.events.publish({"type": "agent_log", "log": value.as_dict()})
        return value

    def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        mentions: Iterable[str] = (),
        timeout: float = 30.0,
    ) -> StoredMessage:
        _pending, command = self._enqueue_text(chat_id, text, mentions=mentions)
        if command is None:
            return _pending
        if not command.completed.wait(timeout):
            raise TimeoutError("timed out waiting for the WeChat UI worker")
        if command.error:
            raise command.error
        assert command.result is not None
        return command.result

    def enqueue_text(
        self,
        chat_id: int,
        text: str,
        *,
        mentions: Iterable[str] = (),
        client_id: str | None = None,
    ) -> StoredMessage:
        """Persist and queue a send without waiting for visible UI confirmation."""

        pending, _command = self._enqueue_text(
            chat_id,
            text,
            mentions=mentions,
            client_id=client_id,
        )
        return pending

    def _enqueue_text(
        self,
        chat_id: int,
        text: str,
        *,
        mentions: Iterable[str] = (),
        client_id: str | None = None,
    ) -> tuple[StoredMessage, _SendCommand | None]:
        if self._paused.is_set():
            raise ServicePaused("bowxt UI worker is paused")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must not be empty")
        mention_names = tuple(mentions)
        chat = self.store.get_chat(int(chat_id))
        if chat.source == "simulation":
            pending, created = self.store.queue_send(
                int(chat_id), text, client_id=client_id, mentions=mention_names
            )
            if created:
                pending = self.store.complete_pending_send(
                    pending.seq,
                    SendReceipt(
                        chat=chat.name,
                        content=text,
                        sent_at=datetime.now(timezone.utc),
                        verified=True,
                        matched_message_id=pending.message_id,
                        mentions=mention_names,
                    ),
                )
                self.events.publish({"type": "message", "message": pending.as_dict()})
            return pending, None
        if not self.is_running:
            raise RuntimeError("bowxt UI worker is not running")
        pending, created = self.store.queue_send(
            int(chat_id), text, client_id=client_id, mentions=mention_names
        )
        if not created:
            return pending, None
        command = _SendCommand(int(chat_id), text, mention_names, pending.seq)
        try:
            self._commands.put_nowait(command)
        except queue.Full as exc:
            failed = self.store.fail_pending_send(pending.seq, "send queue is full")
            self.events.publish({"type": "message", "message": failed.as_dict()})
            raise RuntimeError("send queue is full") from exc
        self.events.publish({"type": "message", "message": pending.as_dict()})
        self._wake.set()
        self.events.publish({"type": "status", "status": self.status()})
        return pending, command

    def _set_status(self, **changes: Any) -> None:
        with self._status_lock:
            self._status.update(changes)
        self.events.publish({"type": "status", "status": self.status()})

    def _run(self) -> None:
        client: WeChatClient | None = None
        next_poll = 0.0
        next_discovery = 0.0
        cursor = 0
        applied_action_delay: float | None = None
        applied_mode: SyncMode | None = None
        auto_enter_attempts = 0
        next_auto_enter = 0.0
        self._set_status(running=True)
        try:
            while not self._stop.is_set():
                if self._paused.is_set():
                    self._wake.wait(0.5)
                    self._wake.clear()
                    continue
                # Database receive cycles do not connect to AT-SPI, discover
                # red dots, switch chats, open cards or enqueue media UI work.
                # A queued send falls through to the existing sole UI worker.
                if (
                    self._mode is SyncMode.DATABASE
                    and not self._has_pending_send()
                    and (client is not None or not self.auto_enter_wechat)
                ):
                    self._wake.wait(0.25)
                    self._wake.clear()
                    continue
                if client is not None and getattr(client, "is_input_blocked", False):
                    # The failed operation stays failed and is never replayed.
                    # Discard only the locked in-memory session so a later
                    # iteration can reconnect after the visible surface is
                    # clean. If a transient still exists, the fresh client
                    # will fail closed again on its next UI operation.
                    client.disconnect()
                    client = None
                    applied_action_delay = None
                    applied_mode = None
                    self._set_status(
                        wechat_connected=False,
                        active_chat=None,
                        last_error="resetting the UI session after a transient-window safety lock",
                    )
                    self._stop.wait(0.5)
                    continue
                if client is None:
                    try:
                        client = self._client_factory()
                        client.connect()
                        if not client.is_main_ui_ready:
                            now = time.monotonic()
                            click_entry = getattr(
                                client, "click_enter_wechat_if_available", None
                            )
                            if (
                                self.auto_enter_wechat
                                and auto_enter_attempts < 3
                                and now >= next_auto_enter
                                and callable(click_entry)
                            ):
                                next_auto_enter = now + 10.0
                                if click_entry():
                                    auto_enter_attempts += 1
                                    self._set_status(
                                        wechat_connected=False,
                                        auto_enter_wechat_attempts=auto_enter_attempts,
                                        auto_enter_wechat_last_clicked_at=(
                                            datetime.now(timezone.utc).isoformat()
                                        ),
                                        last_error=(
                                            "已自动点击“进入微信”，正在等待主界面或手机端确认"
                                        ),
                                    )
                                    client.disconnect()
                                    client = None
                                    self._stop.wait(1.0)
                                    continue
                            raise RuntimeError("WeChat login or phone confirmation is still required")
                        self._set_status(wechat_connected=True, last_error=None)
                    except Exception as exc:
                        client = None
                        applied_action_delay = None
                        self._set_status(wechat_connected=False, last_error=str(exc))
                        self._stop.wait(2.0)
                        continue

                if self._paused.is_set():
                    continue
                if applied_action_delay != self.action_delay:
                    setter = getattr(client, "set_operation_delay", None)
                    if setter is not None:
                        setter(self.action_delay)
                    applied_action_delay = self.action_delay
                mode = self._mode
                if applied_mode is not mode:
                    next_poll = 0.0
                    next_discovery = 0.0
                    applied_mode = mode
                command = self._next_command()
                if command is not None:
                    self._execute_send(client, command)
                    next_poll = time.monotonic()
                    continue
                if mode is SyncMode.DATABASE:
                    # Startup may initialize the visible auto-login button.
                    # It must never fall through into legacy receive polling.
                    continue

                # Once an explicit mention has been discovered, completing
                # its sender identity is part of that urgent receive path.
                # Previously every failed card attempt was followed by another
                # discovery pass before the retry, multiplying a transient
                # profile-card miss into tens of seconds.
                sender_job = self._next_sender_job(mentions_only=True)
                if sender_job is not None:
                    self._execute_sender_job(client, sender_job)
                    next_poll = time.monotonic()
                    continue

                # Finish the freshly captured enterprise burst while all row
                # bounds are still valid. Otherwise the next discovery pass
                # leaves the department, and every queued sender has to enter
                # it and parse the viewport again one by one.
                if self._sender_fast_lane_chat_id is not None:
                    sender_job = self._next_sender_job(
                        chat_id=self._sender_fast_lane_chat_id,
                        ignore_ordinary_pause=True,
                    )
                    if sender_job is not None:
                        self._execute_sender_job(client, sender_job)
                        next_poll = time.monotonic()
                        continue
                    if not any(
                        job.chat_id == self._sender_fast_lane_chat_id
                        for job in self._sender_jobs
                    ):
                        self._sender_fast_lane_chat_id = None

                now = time.monotonic()
                if not self._paused.is_set() and now >= next_discovery:
                    try:
                        processed_unread = self._drain_unread_chats(client)
                        if mode is SyncMode.UNREAD and not processed_unread:
                            self._poll_visible_chat(client)
                        self._set_status(last_error=None)
                    except BackgroundOperationInterrupted:
                        self._set_status(last_error=None)
                    except Exception as exc:
                        self._set_status(last_error=f"discovery: {exc}")
                    interval = (
                        self.poll_gap
                        if mode is SyncMode.UNREAD
                        else self.discovery_interval
                    )
                    next_discovery = time.monotonic() + interval
                    if self._has_pending_send():
                        continue

                image_job = self._next_image_job()
                if image_job is not None:
                    self._execute_image_job(client, image_job)
                    next_poll = time.monotonic()
                    continue

                # Ordinary sender-card reads are lowest-priority background
                # work. Red-dot discovery and outgoing sends always run first.
                sender_job = self._next_sender_job()
                if sender_job is not None:
                    self._execute_sender_job(client, sender_job)
                    next_poll = time.monotonic()
                    continue

                # A stable ID order prevents new-message reordering in the UI
                # from starving a quieter conversation.
                chats = sorted(
                    (
                        item
                        for item in self.store.list_chats(enabled_only=True)
                        if item.source != "simulation"
                    ),
                    key=lambda item: item.id,
                )
                if (
                    mode is SyncMode.POLLING
                    and not self._paused.is_set()
                    and chats
                    and now >= next_poll
                ):
                    chat = chats[cursor % len(chats)]
                    cursor = (cursor + 1) % max(len(chats), 1)
                    self._poll_chat(client, chat)
                    next_poll = time.monotonic() + self.poll_gap

                wait_for = min(
                    0.5,
                    max(0.05, next_poll - time.monotonic()) if chats else 0.5,
                )
                self._wake.wait(wait_for)
                self._wake.clear()
        finally:
            if client is not None:
                client.disconnect()
            self._set_status(running=False, wechat_connected=False, active_chat=None)

    def _next_command(self) -> _SendCommand | None:
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None

    @staticmethod
    def _navigation_kwargs(method, chat: StoredChat) -> dict[str, Any]:
        """Pass typed navigation to new clients without breaking test/legacy adapters."""

        try:
            parameters = inspect.signature(method).parameters.values()
        except (TypeError, ValueError):
            return {}
        supports_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
        )
        names = {parameter.name for parameter in parameters}
        if not supports_kwargs and "domain" not in names:
            return {}
        return {
            "domain": chat.domain,
            "display_name": chat.display_name,
            "organization": chat.organization,
        }

    def _read_chat_messages(
        self,
        client: WeChatClient,
        chat: StoredChat,
        *,
        enrich_senders: bool,
        interruptible: bool = False,
    ) -> list[Message]:
        method = client.get_visible_messages
        kwargs = self._navigation_kwargs(method, chat)
        if interruptible and self._method_accepts_keyword(method, "should_interrupt"):
            kwargs["should_interrupt"] = self._has_pending_send
        return method(
            chat.name,
            chat_type=chat.chat_type,
            enrich_senders=enrich_senders,
            **kwargs,
        )

    @staticmethod
    def _method_accepts_keyword(method, keyword: str) -> bool:
        try:
            parameters = inspect.signature(method).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            or parameter.name == keyword
            for parameter in parameters
        )

    def _has_pending_send(self) -> bool:
        return not self._commands.empty()

    def _drain_unread_chats(self, client: WeChatClient, *, limit: int = 32) -> bool:
        """Read every currently visible unread row in one wake cycle."""

        typed_reader = getattr(client, "discover_unread_conversations", None)
        processed = False
        seen: set[str] = set()
        for _index in range(limit):
            if self._has_pending_send():
                raise BackgroundOperationInterrupted(
                    "unread discovery yielded to an outgoing send"
                )
            if typed_reader is not None:
                kwargs = {}
                if self._method_accepts_keyword(typed_reader, "should_interrupt"):
                    kwargs["should_interrupt"] = self._has_pending_send
                conversations = typed_reader(limit=1, **kwargs)
            else:
                reader = client.discover_unread_chats
                kwargs = {}
                if self._method_accepts_keyword(reader, "should_interrupt"):
                    kwargs["should_interrupt"] = self._has_pending_send
                names = reader(limit=1, **kwargs)
                type_reader = getattr(client, "discovered_chat_type", None)
                conversations = [
                    ConversationRef.wechat(
                        name,
                        type_reader(name) if type_reader is not None else ChatType.UNKNOWN,
                    )
                    for name in names
                ]
            values = [item for item in conversations if item.key not in seen]
            if not values:
                break
            value = values[0]
            seen.add(value.key)
            processed = True
            discovered = self.add_chat(
                value.key,
                value.chat_type,
                source="unread",
                domain=value.domain,
                display_name=value.display_name,
                organization=value.organization,
            )
            self._poll_chat(client, discovered, arrival_hint=True)
            # Do not continue clicking through other red dots after an @ has
            # been persisted. Resolve this sender now so the agent can start;
            # the remaining unread rows are drained on the next worker pass.
            if any(job.is_at_me for job in self._sender_jobs):
                break
        return processed

    def _poll_visible_chat(self, client: WeChatClient) -> None:
        """Read the already-open monitored chat without switching windows."""

        reader = getattr(client, "visible_chat_name", None)
        if reader is None:
            return
        name = reader()
        if not name:
            return
        chat = next(
            (item for item in self.store.list_chats(enabled_only=True) if item.name == name),
            None,
        )
        if chat is not None:
            self._poll_chat(client, chat)

    def _queue_sender_job(
        self,
        chat_id: int,
        message: Message,
        message_seq: int,
        *,
        attempts: int = 0,
        delay: float = 0.0,
    ) -> None:
        key = (int(chat_id), int(message_seq))
        if key in self._sender_job_keys or len(self._sender_jobs) >= 512:
            return
        self._sender_jobs.append(
            _SenderJob(
                int(chat_id),
                str(message.id),
                int(message_seq),
                replace(message, image=None),
                message.content,
                message.type.value,
                message.direction.value,
                int(message.raw.get("visible_occurrence", 0) or 0),
                bool(message.is_at_me),
                int(attempts),
                time.monotonic() + max(0.0, float(delay)),
            )
        )
        self._sender_job_keys.add(key)

    def _retry_sender_job(self, job: _SenderJob, *, delay: float | None = None) -> bool:
        """Retry transient avatar/menu misses without blocking send traffic."""

        if job.attempts >= 5 or self.store.sender_profile_checked(job.message_seq):
            return False
        key = (job.chat_id, job.message_seq)
        if key in self._sender_job_keys or len(self._sender_jobs) >= 512:
            return False
        self._sender_jobs.append(replace(
            job,
            attempts=job.attempts + 1,
            not_before=time.monotonic() + (
                (
                    min(0.75 * (2 ** job.attempts), 3.0)
                    if not job.is_at_me
                    else min(0.25 * (2 ** job.attempts), 1.0)
                )
                if delay is None
                else max(0.0, float(delay))
            ),
        ))
        self._sender_job_keys.add(key)
        return True

    def _queue_image_job(
        self,
        chat_id: int,
        message: Message,
        message_seq: int,
        *,
        attempts: int = 0,
        delay: float = 0.0,
    ) -> None:
        key = (int(chat_id), int(message_seq))
        if key in self._image_job_keys or len(self._image_jobs) >= 128:
            return
        self._image_jobs.append(
            _ImageJob(
                int(chat_id),
                str(message.id),
                int(message_seq),
                message.content,
                message.type.value,
                message.direction.value,
                int(message.raw.get("visible_occurrence", 0) or 0),
                int(attempts),
                time.monotonic() + max(0.0, float(delay)),
            )
        )
        self._image_job_keys.add(key)

    def _retry_image_job(self, job: _ImageJob) -> bool:
        if job.attempts >= 5:
            return False
        key = (job.chat_id, job.message_seq)
        if key in self._image_job_keys or len(self._image_jobs) >= 128:
            return False
        self._image_jobs.append(replace(
            job,
            attempts=job.attempts + 1,
            not_before=time.monotonic() + min(0.75 * (2 ** job.attempts), 3.0),
        ))
        self._image_job_keys.add(key)
        return True

    def _next_image_job(self) -> _ImageJob | None:
        if not self._image_jobs:
            return None
        now = time.monotonic()
        for _ in range(len(self._image_jobs)):
            job = self._image_jobs.popleft()
            if job.not_before > now:
                self._image_jobs.append(job)
                continue
            self._image_job_keys.discard((job.chat_id, job.message_seq))
            return job
        return None

    def _execute_image_job(self, client: WeChatClient, job: _ImageJob) -> None:
        try:
            chat = self.store.get_chat(job.chat_id)
            self._set_status(active_chat=chat.name)
            messages = self._read_chat_messages(
                client, chat, enrich_senders=False, interruptible=True
            )
            if self._has_pending_send():
                raise BackgroundOperationInterrupted(
                    "image read yielded before opening the image viewer"
                )
            target = next(
                (item for item in messages if item.id == job.visible_message_id),
                None,
            )
            if target is None:
                candidates = [
                    item for item in messages
                    if item.content == job.content
                    and item.type.value == job.message_type
                    and item.direction.value == job.direction
                    and int(item.raw.get("visible_occurrence", 0) or 0)
                    == job.visible_occurrence
                ]
                if len(candidates) == 1:
                    target = candidates[0]
            if target is None:
                self._retry_image_job(job)
                return
            method = client.extract_visible_image
            kwargs = {"chat": chat.name}
            if self._method_accepts_keyword(method, "should_interrupt"):
                kwargs["should_interrupt"] = self._has_pending_send
            upgraded = method(target, **kwargs)
            stored, _created = self.store.save_message(
                upgraded,
                target_seq=job.message_seq,
            )
            self.events.publish({"type": "message", "message": stored.as_dict()})
            self.store.set_chat_error(chat.id, None)
            self._set_status(last_error=None)
        except BackgroundOperationInterrupted:
            self._retry_image_job(job)
            self._set_status(last_error=None)
        except Exception as exc:
            self._retry_image_job(job)
            try:
                self.store.set_chat_error(job.chat_id, str(exc))
            except Exception:
                pass
            self._set_status(last_error=f"image extraction: {exc}")
        finally:
            self._return_from_enterprise_if_idle(client, job.chat_id)
            self._set_status(active_chat=None)

    def _next_sender_job(
        self,
        *,
        mentions_only: bool = False,
        chat_id: int | None = None,
        ignore_ordinary_pause: bool = False,
    ) -> _SenderJob | None:
        if not self._sender_jobs:
            return None
        now = time.monotonic()
        for _ in range(len(self._sender_jobs)):
            job = self._sender_jobs.popleft()
            if (
                job.not_before > now
                or (mentions_only and not job.is_at_me)
                or (chat_id is not None and job.chat_id != chat_id)
                or (
                    not ignore_ordinary_pause
                    and not job.is_at_me
                    and now < self._ordinary_sender_jobs_paused_until
                )
            ):
                self._sender_jobs.append(job)
                continue
            self._sender_job_keys.discard((job.chat_id, job.message_seq))
            return job
        return None

    def _execute_sender_job(
        self,
        client: WeChatClient,
        job: _SenderJob,
        *,
        return_after: bool = True,
    ) -> None:
        attempt_started = time.monotonic()
        locate_started = attempt_started
        locate_s = 0.0
        enrich_s = 0.0
        used_current_message = False
        try:
            chat = self.store.get_chat(job.chat_id)
            self._set_status(active_chat=chat.name)
            # An @ sender job is executed immediately after the unread poll,
            # before any other UI task. Reuse that already-parsed visible row
            # on its first attempt instead of reopening the chat and capturing
            # the whole viewport a second time. The client revalidates that the
            # same typed conversation is still open without emitting input.
            if job.attempts == 0 and job.visible_message.bounds:
                target = job.visible_message
                used_current_message = True
            else:
                messages = self._read_chat_messages(
                    client, chat, enrich_senders=False, interruptible=True
                )
                if self._has_pending_send():
                    raise BackgroundOperationInterrupted(
                        "sender read yielded before opening a profile card"
                    )
                target = next(
                    (item for item in messages if item.id == job.visible_message_id),
                    None,
                )
                if target is None:
                    # The parser's visible id includes the nearest rendered time.
                    # Qt can add/remove that time while the chat is reopened for a
                    # sender retry, even though the bubble itself is unchanged.
                    # Recover only an unambiguous matching row; repeated short
                    # messages remain unresolved rather than risking attribution
                    # to the wrong person.
                    candidates = [
                        item for item in messages
                        if item.content == job.content
                        and item.type.value == job.message_type
                        and item.direction.value == job.direction
                        and int(item.raw.get("visible_occurrence", 0) or 0)
                        == job.visible_occurrence
                    ]
                    if len(candidates) == 1:
                        target = candidates[0]
            locate_s = time.monotonic() - locate_started
            if target is None:
                self._retry_sender_job(job)
                return
            method = client.enrich_visible_senders
            kwargs = self._navigation_kwargs(method, chat)
            if self._method_accepts_keyword(method, "should_interrupt"):
                kwargs["should_interrupt"] = self._has_pending_send
            if (
                used_current_message
                and self._method_accepts_keyword(method, "current_only")
            ):
                kwargs["current_only"] = True
            enrich_started = time.monotonic()
            enriched = method(
                [target],
                chat=chat.name,
                **kwargs,
            )
            enrich_s = time.monotonic() - enrich_started
            if not enriched or enriched[0].sender is None:
                self._retry_sender_job(job)
                self._set_status(last_sender_timings={
                    "chat": chat.name,
                    "message_seq": job.message_seq,
                    "attempts": job.attempts + 1,
                    "resolved": False,
                    "used_current_message": used_current_message,
                    "locate_s": round(locate_s, 3),
                    "profile_s": round(enrich_s, 3),
                    "last_attempt_s": round(time.monotonic() - attempt_started, 3),
                    "elapsed_s": round(time.monotonic() - job.queued_at, 3),
                })
                return
            enriched_message = replace(
                enriched[0],
                raw={
                    **enriched[0].raw,
                    "sender_enrichment_attempts": job.attempts + 1,
                    "sender_enrichment_elapsed_s": round(
                        time.monotonic() - job.queued_at, 3
                    ),
                },
            )
            stored, _created = self.store.save_message(
                enriched_message,
                target_seq=job.message_seq,
            )
            self.events.publish({"type": "message", "message": stored.as_dict()})
            self._sender_event_seqs.add(stored.seq)
            if len(self._sender_event_seqs) > 4096:
                self._sender_event_seqs = set(sorted(self._sender_event_seqs)[-2048:])
            self.store.set_chat_error(chat.id, None)
            if job.is_at_me:
                # The agent can now consume the mention, but generating its
                # response takes a few seconds. Avoid immediately entering a
                # slow, non-preemptible profile-card lookup for an ordinary
                # backlog row; sends still wake the worker and run first.
                self._ordinary_sender_jobs_paused_until = max(
                    self._ordinary_sender_jobs_paused_until,
                    time.monotonic() + 20.0,
                )
            self._set_status(last_error=None, last_sender_timings={
                "chat": chat.name,
                "message_seq": job.message_seq,
                "attempts": job.attempts + 1,
                "resolved": True,
                "used_current_message": used_current_message,
                "locate_s": round(locate_s, 3),
                "profile_s": round(enrich_s, 3),
                "last_attempt_s": round(time.monotonic() - attempt_started, 3),
                "elapsed_s": round(time.monotonic() - job.queued_at, 3),
            })
        except BackgroundOperationInterrupted:
            self._retry_sender_job(job, delay=0.0)
            self._set_status(last_error=None)
        except Exception as exc:
            self._retry_sender_job(job)
            try:
                self.store.set_chat_error(job.chat_id, str(exc))
            except Exception:
                pass
            self._set_status(last_error=f"sender enrichment: {exc}")
        finally:
            if return_after:
                self._return_from_enterprise_if_idle(client, job.chat_id)
            self._set_status(active_chat=None)

    def _return_from_enterprise_if_idle(
        self,
        client: WeChatClient,
        chat_id: int,
    ) -> None:
        """Return to the primary list after all reads for one WeCom chat finish."""

        try:
            chat = self.store.get_chat(chat_id)
        except Exception:
            return
        if chat.domain is not ConversationDomain.WECOM or self._has_pending_send():
            return
        if any(job.chat_id == chat_id for job in self._sender_jobs):
            return
        if any(job.chat_id == chat_id for job in self._image_jobs):
            return
        method = getattr(client, "return_to_primary_sessions", None)
        if method is None:
            return
        kwargs = {}
        if self._method_accepts_keyword(method, "should_interrupt"):
            kwargs["should_interrupt"] = self._has_pending_send
        try:
            method(**kwargs)
        except BackgroundOperationInterrupted:
            return
        except Exception as exc:
            self.store.set_chat_error(chat.id, str(exc))
            self._set_status(last_error=f"enterprise return: {exc}")

    def _run_database(self) -> None:
        next_poll = 0.0
        while not self._stop.is_set():
            if self._mode is SyncMode.DATABASE and not self._paused.is_set():
                now = time.monotonic()
                if now >= next_poll:
                    self._poll_database()
                    next_poll = max(now + 15.0, time.monotonic())
            else:
                next_poll = 0.0
            self._stop.wait(0.25)

    def _poll_database(self) -> None:
        started = time.monotonic()
        try:
            from .database import DatabaseReader
            if self._database_reader is None:
                self._database_reader = DatabaseReader(
                    os.environ.get("BOWXT_DATABASE_KEYS", str(Path(self.store.path).parent / "database-keys.json")),
                    Path(self.store.path).parent / "database-cursors.json",
                )
            reader = self._database_reader
            messages = reader.poll(self.store.list_chats(enabled_only=True))
            for message in messages:
                stored, created = self.store.save_database_message(message)
                self.events.publish({"type": "message", "message": stored.as_dict()})
            reader.commit()
            self._set_status(
                database_connected=True, last_error=None,
                database_poll_interval=15,
                last_database_poll_at=datetime.now(timezone.utc).isoformat(),
                last_database_poll_s=round(time.monotonic()-started, 3),
                last_database_message_count=len(messages),
            )
        except Exception as exc:
            # Recreate from the last DURABLE cursor after any partial failure.
            # Stable native IDs make already-persisted rows safe to reread.
            self._database_reader = None
            self._set_status(database_connected=False, last_error=f"database receive: {exc}")

    def _execute_send(self, client: WeChatClient, command: _SendCommand) -> None:
        worker_started = time.monotonic()
        try:
            chat = self.store.get_chat(command.chat_id)
            self._set_status(active_chat=chat.name)
            send_method = client.send_text
            receipt = send_method(
                chat.name,
                command.text,
                chat_type=chat.chat_type,
                mentions=command.mentions,
                **self._navigation_kwargs(send_method, chat),
            )
            timings = {
                "queue_wait_s": max(0.0, worker_started - command.queued_at),
                **{key: round(float(value), 3) for key, value in receipt.timings.items()},
                "worker_total_s": round(time.monotonic() - worker_started, 3),
                "end_to_end_s": round(time.monotonic() - command.queued_at, 3),
            }
            stored = self.store.complete_pending_send(command.pending_seq, receipt)
            command.result = stored
            self.events.publish({"type": "message", "message": stored.as_dict()})
            self.store.set_chat_error(chat.id, None)
            self._set_status(last_error=None, last_send_timings=timings)
        except BaseException as exc:
            command.error = exc
            try:
                failed = self.store.fail_pending_send(command.pending_seq, str(exc))
                self.events.publish({"type": "message", "message": failed.as_dict()})
            except Exception:
                pass
            try:
                self.store.set_chat_error(command.chat_id, str(exc))
            except Exception:
                pass
            self._set_status(last_error=str(exc))
        finally:
            self._set_status(active_chat=None)
            command.completed.set()
            self._commands.task_done()
            self.events.publish({"type": "status", "status": self.status()})

    def _poll_chat(
        self,
        client: WeChatClient,
        chat: StoredChat,
        *,
        arrival_hint: bool = False,
    ) -> None:
        self._set_status(active_chat=chat.name)
        try:
            uia_sender = bool(getattr(client, "uia_sender", False))
            messages = self._read_chat_messages(
                client,
                chat,
                # Persist and publish the whole burst first. Profile cards are
                # then opened only for newly created rows, so old viewport
                # history cannot turn every poll into a long blocking scan.
                enrich_senders=not uia_sender,
                interruptible=True,
            )
            existing_sequences = self.store.message_sequences(
                chat.id,
                (message.id for message in messages),
            )
            forced_indexes: set[int] = set()
            viewport_signature = tuple(message.id for message in messages)
            repeated_unread_viewport = bool(
                arrival_hint
                and self._last_unread_viewports.get(chat.id) == viewport_signature
            )
            if arrival_hint:
                self._last_unread_viewports[chat.id] = viewport_signature
            if arrival_hint and messages and existing_sequences:
                if (
                    not repeated_unread_viewport
                    and all(message.id in existing_sequences for message in messages)
                    and self._has_weak_visible_identity(messages[-1])
                ):
                    # A red dot with an otherwise fully known viewport can be
                    # one repeated short reply. Only the final weak-identity
                    # row is eligible: accessibility-tree order is not stable
                    # enough to infer that every known row after an anchor is
                    # new, which previously duplicated whole viewport suffixes.
                    forced_indexes.add(len(messages) - 1)

            new_sender_candidates: list[tuple[Message, StoredMessage]] = []
            image_candidates: list[tuple[Message, StoredMessage]] = []
            backlog_candidates: list[tuple[Message, StoredMessage]] = []
            previous_effective_id = f"chat:{chat.id}:viewport-start"
            logical_max_seq = 0
            for index, visible_message in enumerate(messages):
                if self.store.is_historical_quote_source(visible_message):
                    # Qt may expose an older source row after a quoted reply
                    # is opened or the viewport is virtualized. The quote is
                    # explicit evidence that this text predates the reply, so
                    # it must not be appended as a new arrival.
                    continue
                anchored_id = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    (
                        f"bowxt://visible-sequence/{chat.id}/"
                        f"{previous_effective_id}/{visible_message.id}"
                    ),
                ).hex[:24]
                anchored_sequence = self.store.message_sequences(
                    chat.id,
                    (anchored_id,),
                ).get(anchored_id)
                matched = self.store.match_message_sequence(chat.id, visible_message)
                matched_seq = matched[0] if matched is not None else None
                matched_source = matched[1] if matched is not None else None
                force_new = bool(
                    index in forced_indexes
                    or anchored_sequence is not None
                    or (
                        matched_seq is not None
                        and matched_source != "visible_sequence_anchor"
                        and matched_seq < logical_max_seq
                        and self._has_weak_visible_identity(visible_message)
                    )
                )
                message = visible_message
                if force_new:
                    message = replace(
                        visible_message,
                        id=anchored_id,
                        raw={
                            **visible_message.raw,
                            "visible_message_id": visible_message.id,
                            "identity_source": "visible_sequence_anchor",
                        },
                    )
                stored, created = self.store.save_message(
                    message,
                    force_new=force_new,
                )
                previous_effective_id = message.id
                if not force_new and matched_source != "visible_sequence_anchor":
                    logical_max_seq = max(logical_max_seq, stored.seq)
                sender_update = bool(
                    (message.sender is not None or message.sender_organization is not None)
                    and stored.seq not in self._sender_event_seqs
                )
                if created or sender_update:
                    self.events.publish({"type": "message", "message": stored.as_dict()})
                if message.sender is not None or message.sender_organization is not None:
                    self._sender_event_seqs.add(stored.seq)
                    if len(self._sender_event_seqs) > 4096:
                        self._sender_event_seqs = set(sorted(self._sender_event_seqs)[-2048:])
                if (
                    message.type is MessageType.IMAGE
                    and stored.image_source != "viewer_clipboard"
                    and isinstance(message.raw.get("image_bounds"), dict)
                    and (
                        message.bounds is None
                        or int(message.raw["image_bounds"].get("width", 0))
                        < message.bounds.width * 0.85
                    )
                ):
                    image_candidates.append((visible_message, stored))
                if (
                    uia_sender
                    and message.chat_type is ChatType.GROUP
                    and message.direction is Direction.INCOMING
                    and not self.store.sender_profile_checked(stored.seq)
                ):
                    if created:
                        new_sender_candidates.append((visible_message, stored))
                    else:
                        # Repair the newest visible row first. This keeps a
                        # just-arrived message from waiting behind old rows
                        # whose avatars may already be outside the viewport.
                        backlog_candidates.append((visible_message, stored))

            # Queue every new row. The worker processes these jobs one at a
            # time only when no send is waiting. When there is no new burst,
            # use the otherwise-idle cycle to repair one historical row.
            sender_candidates = new_sender_candidates
            if not sender_candidates and backlog_candidates:
                sender_candidates = (
                    backlog_candidates
                    if chat.domain is ConversationDomain.WECOM
                    else [backlog_candidates[-1]]
                )
            # An explicit mention is already known to require a reply. Resolve
            # its sender before ordinary backlog rows so several profile-card
            # lookups cannot hold the reply behind them for minutes.
            sender_candidates.sort(key=lambda item: not item[0].is_at_me)
            for message, stored in sender_candidates:
                self._queue_sender_job(chat.id, message, stored.seq)
            if chat.domain is ConversationDomain.WECOM and sender_candidates:
                self._sender_fast_lane_chat_id = chat.id
            for message, stored in image_candidates:
                self._queue_image_job(chat.id, message, stored.seq)
            if chat.domain is ConversationDomain.WECOM and sender_candidates:
                # Enterprise rows are virtualized aggressively.  Even the
                # next worker-loop iteration can be too late: a send wake-up
                # or another unread discovery may replace the department
                # list, leaving every freshly captured avatar coordinate
                # stale.  Resolve the current burst before returning from the
                # poll that produced it.  Each menu read remains interruptible
                # at its safe checkpoints, so an outgoing send can still take
                # priority without clicking through a changed surface.
                while not self._has_pending_send():
                    sender_job = self._next_sender_job(
                        chat_id=chat.id,
                        ignore_ordinary_pause=True,
                    )
                    if sender_job is None:
                        break
                    self._execute_sender_job(client, sender_job, return_after=False)
                if not any(job.chat_id == chat.id for job in self._sender_jobs):
                    self._sender_fast_lane_chat_id = None
            self.store.set_chat_error(chat.id, None)
            self._set_status(last_error=None)
        except BackgroundOperationInterrupted:
            self._set_status(last_error=None)
        except Exception as exc:
            self.store.set_chat_error(chat.id, str(exc))
            self._set_status(last_error=f"{chat.name}: {exc}")
        finally:
            self._return_from_enterprise_if_idle(client, chat.id)
            self._set_status(active_chat=None)

    @staticmethod
    def _has_weak_visible_identity(message: Message) -> bool:
        """Whether viewport order may disambiguate an otherwise colliding row.

        WeChat exposes no durable message id. Short sender-less replies and
        generic media labels commonly share all parser identity fields, while
        longer text carries enough payload to treat an exact match as the same
        visible bubble. This deliberately avoids interpreting arbitrary tree
        ordering as proof that rich known messages arrived again.
        """

        if message.direction is not Direction.INCOMING:
            return False
        if message.type is not MessageType.TEXT:
            return True
        content = " ".join(str(message.content or "").split())
        if (
            (content.startswith("【") and "】" in content)
            or (content.startswith("[") and "]" in content)
        ):
            return False
        return message.sender is None and len(content) <= 12
