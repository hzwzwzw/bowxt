from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections import OrderedDict, deque
from dataclasses import replace
from datetime import datetime
from typing import Callable, Iterable

from .accessibility import AtspiBackend, Node, read_accessible_text, walk
from .errors import (
    BackgroundOperationInterrupted,
    ChatNotFound,
    ControlNotFound,
    MentionSelectionError,
)
from .input import ClipboardBackend, InputBackend, WaylandClipboard, X11Clipboard, X11Input
from .models import (
    ConversationDomain,
    ConversationRef,
    ChatType,
    Direction,
    Message,
    MessageType,
    SendReceipt,
)
from .parser import MessageParser
from .safety import SafetyPolicy, SendRateLimiter
from .selectors import (
    DEFAULT_PROFILE,
    ProfileIdentity,
    WeChatProfile,
    find_enterprise_back_button,
    find_context_mention_identity,
    find_enter_wechat_button,
    find_editor,
    find_message_list,
    find_mention_candidate,
    find_profile_identity,
    find_search_box,
    find_session_list,
    find_session_row,
)


class WeChatClient:
    """Safe automation facade for the official Linux WeChat desktop client.

    AT-SPI is used for reads. Writes are limited to visible pointer clicks and
    keyboard shortcuts. No WeChat protocol, process memory, or private control
    mutation mechanism is present in this package.
    """

    def __init__(
        self,
        *,
        auto_connect: bool = False,
        my_names: Iterable[str] = (),
        safety: SafetyPolicy | None = None,
        profile: WeChatProfile = DEFAULT_PROFILE,
        accessibility: AtspiBackend | None = None,
        input_backend: InputBackend | None = None,
        clipboard: ClipboardBackend | None = None,
        visual_direction: bool = False,
        uia_sender: bool = False,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.accessibility = accessibility or AtspiBackend()
        self._input = input_backend
        self._clipboard = clipboard
        self.visual_direction = visual_direction
        self.uia_sender = uia_sender
        self.profile = profile
        self.safety = safety or SafetyPolicy()
        self.parser = MessageParser(my_names=my_names)
        self._limiter = SendRateLimiter(self.safety)
        self._sleep = sleeper
        self._root: Node | None = None
        self._chat: str | None = None
        self._chat_type = ChatType.UNKNOWN
        self._chat_domain = ConversationDomain.AUTO
        self._chat_display_name: str | None = None
        self._chat_organization: str | None = None
        # The Qt message list is stable while profile/context-menu transients
        # open and close.  Keep the exact list that produced a visible row so
        # enterprise sender reads do not rediscover the whole main-window
        # tree before every avatar click.
        self._message_list_cache: tuple[str, str, Node] | None = None
        self._lock = threading.RLock()
        self._listeners: list[object] = []
        self._known_outgoing: deque[tuple[str, str, float]] = deque(maxlen=128)
        self._discovered_chat_types: dict[str, ChatType] = {}
        self._visual_cache: OrderedDict[
            str, tuple[Direction, str | None, str | None, float | None, str | None]
        ] = OrderedDict()
        self._interaction_blocked = False
        if auto_connect:
            self.connect()

    @property
    def is_connected(self) -> bool:
        return self._root is not None

    @property
    def current_chat(self) -> str | None:
        return self._chat

    @property
    def is_main_ui_ready(self) -> bool:
        return bool(self._root and find_search_box(self._root, self.profile))

    @property
    def is_input_blocked(self) -> bool:
        """Whether a fail-closed transient-window check locked this session.

        The lock is intentionally irreversible for this client instance: the
        caller must discard it instead of assuming that a partially completed
        UI operation is safe to resume.
        """

        return self._interaction_blocked

    def set_operation_delay(self, value: float) -> float:
        """Adjust real key/mouse pacing without weakening send rate limits."""

        delay = float(value)
        if not 0.06 <= delay <= 0.5:
            raise ValueError("action_delay must be between 0.06 and 0.5 seconds")
        with self._lock:
            self.safety = replace(
                self.safety,
                action_delay=delay,
                paste_settle_delay=max(0.12, delay * 2.0),
            )
            self._limiter.policy = self.safety
            if self._input is not None and hasattr(self._input, "event_delay"):
                self._input.event_delay = max(0.03, delay / 2.0)
        return delay

    def connect(self) -> "WeChatClient":
        with self._lock:
            self.accessibility.connect()
            self._root = self.accessibility.main_window()
            return self

    def click_enter_wechat_if_available(self) -> bool:
        """Click the visible auto-login entry without claiming login succeeded."""

        with self._lock:
            root = self._ensure_root()
            if find_search_box(root, self.profile) is not None:
                return False
            button = find_enter_wechat_button(root)
            if button is None or button.bounds is None:
                return False
            self._ensure_input().click(
                *button.bounds.center,
                allow_wechat_window_change=True,
            )
            return True

    def disconnect(self) -> None:
        for listener in list(self._listeners):
            try:
                listener.stop()
            except Exception:
                pass
        self._listeners.clear()
        with self._lock:
            self._root = None
            self._chat = None
            self._message_list_cache = None
            self._visual_cache.clear()

    def open_chat(
        self,
        chat: str,
        *,
        chat_type: ChatType | str = ChatType.UNKNOWN,
        domain: ConversationDomain | str | None = None,
        display_name: str | None = None,
        organization: str | None = None,
        timeout: float = 5.0,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> None:
        """Open a chat using visible session rows/search and normal input.

        Enterprise department chats use the stable logical name
        ``department-chat`` (for example ``柯基服务队-26夏3``). They are opened
        through WeChat's two visible session lists instead of global search.
        """

        if not chat or not chat.strip():
            raise ValueError("chat must be a non-empty string")
        chat_type = ChatType(chat_type)
        requested_domain = (
            ConversationDomain.AUTO if domain is None else ConversationDomain(domain)
        )
        visible_title = " ".join(str(display_name or chat).split())
        clean_organization = " ".join(str(organization or "").split()) or None
        if requested_domain is ConversationDomain.WECOM and not clean_organization:
            raise ValueError("wecom conversations require an organization")
        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            # VNC users may switch chats manually between polls. A cached name
            # alone is never proof that the requested chat is still active.
            if self._chat == chat and self._is_target_open(
                root,
                chat,
                domain=requested_domain,
                display_name=visible_title,
                organization=clean_organization,
            ):
                self._chat_type = chat_type
                self._remember_conversation(
                    chat, visible_title, requested_domain, clean_organization, chat_type
                )
                return
            if self._is_target_open(
                root,
                chat,
                domain=requested_domain,
                display_name=visible_title,
                organization=clean_organization,
            ):
                self._remember_conversation(
                    chat, visible_title, requested_domain, clean_organization, chat_type
                )
                return
            self._assert_clean_surface(root)
            input_backend = self._ensure_input()

            current_enterprise = self._enterprise_context(root)
            enterprise_target = (
                (clean_organization, visible_title)
                if requested_domain is ConversationDomain.WECOM
                else None
            )
            if requested_domain is ConversationDomain.AUTO:
                enterprise_target = self._enterprise_target(root, chat)
            if current_enterprise and enterprise_target is None:
                root = self._leave_enterprise(root, timeout=timeout)
                if requested_domain is ConversationDomain.AUTO:
                    enterprise_target = self._enterprise_target(root, chat)
            elif (
                current_enterprise
                and enterprise_target is not None
                and current_enterprise != enterprise_target[0]
            ):
                root = self._leave_enterprise(root, timeout=timeout)
                if requested_domain is ConversationDomain.AUTO:
                    enterprise_target = self._enterprise_target(root, chat)

            if enterprise_target is not None:
                organization, inner_chat = enterprise_target
                self._open_enterprise_chat(
                    root,
                    logical_chat=chat,
                    organization=organization,
                    inner_chat=inner_chat,
                    chat_type=chat_type,
                    timeout=timeout,
                )
                return

            sessions = find_session_list(root, self.profile)
            visible_item = find_session_row(sessions, visible_title) if sessions else None
            if visible_item:
                point = self._visible_center(visible_item, sessions)
                if point:
                    input_backend.click(*point)
                    quick_deadline = min(time.monotonic() + 0.9, time.monotonic() + timeout)
                    while time.monotonic() < quick_deadline:
                        self._raise_if_interrupted(should_interrupt)
                        root = self._refresh_root()
                        if self._is_target_open(
                            root,
                            chat,
                            domain=ConversationDomain.WECHAT,
                            display_name=visible_title,
                        ):
                            self._remember_conversation(
                                chat, visible_title, ConversationDomain.WECHAT, None, chat_type
                            )
                            return
                        self._sleep(0.12)
            search = find_search_box(root, self.profile)
            if search is None or search.bounds is None:
                raise ControlNotFound("WeChat search field was not found in the AT-SPI tree")
            input_backend.click(*search.bounds.center)
            self._sleep(self.safety.action_delay)
            input_backend.shortcut("ctrl", "a")
            with self._ensure_clipboard().text(visible_title):
                input_backend.shortcut("ctrl", "v")
                self._sleep(max(0.18, self.safety.paste_settle_delay))

            deadline = time.monotonic() + timeout
            result: Node | None = None
            while time.monotonic() < deadline:
                result = self._find_chat_result(root, visible_title, search)
                if result and result.bounds:
                    break
                self._sleep(0.15)
                self._raise_if_interrupted(should_interrupt)
            if result is None or result.bounds is None:
                input_backend.press("esc")
                raise ChatNotFound(f"no visible exact search result for chat {chat!r}")
            input_backend.click(*result.bounds.center)

            while time.monotonic() < deadline:
                self._raise_if_interrupted(should_interrupt)
                root = self._refresh_root()
                if self._is_target_open(
                    root,
                    chat,
                    domain=ConversationDomain.WECHAT,
                    display_name=visible_title,
                ):
                    self._remember_conversation(
                        chat, visible_title, ConversationDomain.WECHAT, None, chat_type
                    )
                    return
                self._sleep(0.15)
            raise ControlNotFound(f"chat {chat!r} opened, but its message list/editor was not exposed")

    def _enterprise_context(self, root: Node) -> str | None:
        sessions = find_session_list(root, self.profile)
        if sessions is None or sessions.bounds is None:
            return None
        name = " ".join(sessions.name.split()).strip()
        if not name or name.casefold() in {"会话", "chats", "sessions"}:
            return None
        if find_enterprise_back_button(root, sessions) is None:
            return None
        return name

    def _enterprise_target(self, root: Node, chat: str) -> tuple[str, str] | None:
        """Resolve a logical department-chat name against visible UI state."""

        normalized = " ".join(chat.split()).strip()
        current = self._enterprise_context(root)
        if current and normalized.casefold().startswith(f"{current}-".casefold()):
            inner = normalized[len(current) + 1 :].strip()
            return (current, inner) if inner else None

        sessions = find_session_list(root, self.profile)
        if sessions is None:
            return None
        # Try the longest department prefix first so department names may
        # themselves contain a hyphen.
        separators = [index for index, value in enumerate(normalized) if value == "-"]
        for index in reversed(separators):
            organization = normalized[:index].strip()
            inner = normalized[index + 1 :].strip()
            if organization and inner and find_session_row(sessions, organization):
                return organization, inner
        return None

    def _open_enterprise_chat(
        self,
        root: Node,
        *,
        logical_chat: str,
        organization: str,
        inner_chat: str,
        chat_type: ChatType,
        timeout: float,
    ) -> None:
        input_backend = self._ensure_input()
        entered = self._enterprise_context(root) == organization
        try:
            if not entered:
                sessions = find_session_list(root, self.profile)
                row = find_session_row(sessions, organization) if sessions else None
                point = self._visible_center(row, sessions) if row and sessions else None
                if point is None:
                    raise ChatNotFound(
                        f"enterprise department {organization!r} is not visible"
                    )
                input_backend.click(*point)
                # Opening a department replaces a large Qt accessibility
                # subtree. Reacquire the top-level before touching it again;
                # dereferencing stale pyatspi objects can terminate the
                # process instead of raising a Python exception.
                self._sleep(max(0.6, self.safety.action_delay))
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    root = self._refresh_root()
                    if self._enterprise_context(root) == organization:
                        entered = True
                        break
                    self._sleep(0.15)
                if not entered:
                    raise ControlNotFound(
                        f"enterprise department {organization!r} did not open"
                    )

            root, sessions, row = self._wait_for_stable_session_row(
                root, inner_chat, timeout=timeout
            )
            point = self._visible_center(row, sessions) if row and sessions else None
            if point is None:
                raise ChatNotFound(
                    f"chat {inner_chat!r} is not visible in department {organization!r}"
                )
            input_backend.click(*point)
            self._sleep(max(0.6, self.safety.action_delay))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                root = self._refresh_root()
                if self._enterprise_context(root) == organization and self._is_chat_open(
                    root, inner_chat
                ):
                    self._chat = logical_chat
                    resolved_type = (
                        ChatType.GROUP if chat_type is ChatType.UNKNOWN else chat_type
                    )
                    self._remember_conversation(
                        logical_chat,
                        inner_chat,
                        ConversationDomain.WECOM,
                        organization,
                        resolved_type,
                    )
                    return
                self._sleep(0.15)
            raise ControlNotFound(
                f"enterprise chat {logical_chat!r} opened without a readable message pane"
            )
        except Exception:
            # A failed nested navigation must not strand later reads/sends in
            # the department's alternate session list.
            if entered and self._enterprise_context(root) == organization:
                try:
                    self._leave_enterprise(root, timeout=min(timeout, 2.5))
                except Exception:
                    pass
            raise

    def _wait_for_stable_session_row(
        self,
        root: Node,
        title: str,
        *,
        timeout: float,
    ) -> tuple[Node, Node | None, Node | None]:
        """Wait until a newly opened department stops reordering its rows."""

        deadline = time.monotonic() + timeout
        previous: tuple[str, object] | None = None
        sessions: Node | None = None
        row: Node | None = None
        while time.monotonic() < deadline:
            root = self._refresh_root()
            sessions = find_session_list(root, self.profile)
            row = find_session_row(sessions, title) if sessions else None
            signature = (row.identity, row.bounds) if row is not None else None
            if signature is not None and signature == previous:
                return root, sessions, row
            previous = signature
            self._sleep(0.2)
        return root, sessions, row

    def _leave_enterprise(self, root: Node, *, timeout: float) -> Node:
        sessions = find_session_list(root, self.profile)
        back = find_enterprise_back_button(root, sessions)
        if back is None or back.bounds is None:
            raise ControlNotFound("enterprise session-list return button was not found")
        self._ensure_input().click(*back.bounds.center)
        # This particular Qt transition destroys the enterprise accessibility
        # subtree asynchronously. Querying pyatspi during that teardown can
        # trigger a native GLib trap instead of a catchable exception. The
        # real Linux client can take more than a second; keep a conservative fixed
        # settle that is independent of the user's normal key/mouse pacing.
        self._sleep(max(3.0, self.safety.action_delay))
        root = self._refresh_root()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._enterprise_context(root) is None:
                # The department list has been destroyed.  Keeping the old
                # logical chat cached makes the next ordinary-WeChat action
                # spend time disproving a state which can no longer be true.
                self._chat = None
                self._chat_display_name = None
                self._chat_domain = ConversationDomain.AUTO
                self._chat_organization = None
                self._chat_type = ChatType.UNKNOWN
                self._message_list_cache = None
                return root
            self._sleep(0.1)
            root = self._refresh_root()
        raise ControlNotFound("enterprise session list did not return to normal conversations")

    def return_to_primary_sessions(
        self,
        *,
        timeout: float = 2.5,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> bool:
        """Leave a WeCom department list after its pending reads are complete.

        This uses only the visible return button.  The transition itself is an
        atomic safety boundary because Linux WeChat destroys its Qt/AT-SPI
        subtree asynchronously; an outgoing send may interrupt before the
        click, but never halfway through that teardown.
        """

        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            if self._enterprise_context(root) is None:
                return False
            self._assert_clean_surface(root)
            self._leave_enterprise(root, timeout=timeout)
            return True

    def _is_target_open(
        self,
        root: Node,
        chat: str,
        *,
        domain: ConversationDomain = ConversationDomain.AUTO,
        display_name: str | None = None,
        organization: str | None = None,
    ) -> bool:
        if domain is ConversationDomain.AUTO and chat == self._chat:
            domain = self._chat_domain
            display_name = display_name or self._chat_display_name
            organization = organization or self._chat_organization
        if domain is ConversationDomain.WECOM:
            return bool(
                organization
                and self._enterprise_context(root) == organization
                and self._is_chat_open(root, display_name or chat)
            )
        if domain is ConversationDomain.WECHAT:
            return self._enterprise_context(root) is None and self._is_chat_open(
                root, display_name or chat
            )
        organization = self._enterprise_context(root)
        normalized = " ".join(chat.split()).strip()
        if organization and normalized.casefold().startswith(
            f"{organization}-".casefold()
        ):
            inner = normalized[len(organization) + 1 :].strip()
            return bool(inner) and self._is_chat_open(root, inner)
        return self._is_chat_open(root, normalized)

    def get_visible_messages(
        self,
        chat: str | None = None,
        *,
        chat_type: ChatType | str = ChatType.UNKNOWN,
        domain: ConversationDomain | str | None = None,
        display_name: str | None = None,
        organization: str | None = None,
        enrich_senders: bool = True,
        sender_limit: int | None = None,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[Message]:
        """Read the currently rendered messages; this never scrolls the chat."""

        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            if chat is not None:
                self.open_chat(
                    chat,
                    chat_type=chat_type,
                    domain=domain,
                    display_name=display_name,
                    organization=organization,
                    should_interrupt=should_interrupt,
                )
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            message_list = find_message_list(root, self.profile)
            if message_list is None:
                raise ControlNotFound("chat message list was not found")
            active_chat = chat or self._chat or self._infer_chat_title(root) or "<current>"
            self._message_list_cache = (active_chat, root.identity, message_list)
            requested_type = ChatType(chat_type)
            active_type = (
                requested_type
                if chat is not None or requested_type is not ChatType.UNKNOWN
                else self._chat_type
            )
            messages = self.parser.parse_list(message_list, chat=active_chat, chat_type=active_type)
            self._raise_if_interrupted(should_interrupt)
            messages = [
                replace(
                    item,
                    chat_domain=self._chat_domain,
                    chat_display_name=self._chat_display_name or active_chat,
                    chat_organization=self._chat_organization,
                )
                for item in messages
            ]
            visual_enabled = self.visual_direction or self.uia_sender
            if visual_enabled:
                messages = self._apply_visual_cache(
                    messages,
                    include_sender=self.uia_sender and active_type is ChatType.GROUP,
                )
            needs_direction = any(item.direction is Direction.UNKNOWN for item in messages)
            needs_sender = (
                active_type is ChatType.GROUP
                and any(
                    item.sender is None or item.sender_organization is None
                    for item in messages
                )
            )
            needs_image = any(
                item.type is MessageType.IMAGE and item.bounds is not None
                for item in messages
            )
            needs_capture = needs_direction or needs_image
            if root.bounds and needs_capture:
                try:
                    from .vision import VisualDirectionDetector

                    snapshot = VisualDirectionDetector().capture(root.bounds)
                    captured = []
                    for item in messages:
                        updates = {}
                        raw = dict(item.raw)
                        if item.direction is Direction.UNKNOWN and item.bounds:
                            updates["direction"] = snapshot.classify(item.bounds)
                            raw["direction_source"] = "window_pixels"
                        if item.type is MessageType.IMAGE and item.bounds:
                            image_bounds = snapshot.locate_image(item.bounds)
                            image = snapshot.read_image(image_bounds) if image_bounds else None
                            if image is not None:
                                updates["image"] = image
                                raw["image_source"] = image.source
                                raw["image_bounds"] = {
                                    "x": image_bounds.x,
                                    "y": image_bounds.y,
                                    "width": image_bounds.width,
                                    "height": image_bounds.height,
                                }
                        if updates:
                            updates["raw"] = raw
                            item = replace(item, **updates)
                        captured.append(item)
                    messages = captured
                except Exception as exc:
                    if self.uia_sender and needs_direction:
                        raise RuntimeError(
                            "sender enrichment failed; verify the requested optional "
                            "dependencies and desktop screen-capture permission"
                        ) from exc
            enterprise_context = self._enterprise_context(root)
            if (
                self.uia_sender
                and enrich_senders
                and active_type is ChatType.GROUP
                and any(
                (item.sender is None or item.sender_organization is None)
                and item.direction is Direction.INCOMING
                for item in messages
                )
            ):
                try:
                    messages = self._enrich_uia_senders(
                        messages,
                        message_list=message_list,
                        main_window=root,
                        expected_chat=active_chat,
                        enterprise_organization=enterprise_context,
                        limit=sender_limit,
                        should_interrupt=should_interrupt,
                    )
                except BackgroundOperationInterrupted:
                    raise
                except Exception as exc:
                    raise RuntimeError(
                        "profile-card UIA sender enrichment failed and further input was stopped"
                    ) from exc
            if visual_enabled:
                self._remember_visual(messages)
            return self._apply_outgoing_hints(messages)

    def discover_unread_chats(
        self,
        *,
        limit: int = 1,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[str]:
        """Open at most ``limit`` visible unread rows and return their titles.

        Linux WeChat exposes the whole session row as one combined accessible
        string, so splitting a title from its preview is not reliable. Opening
        the visible unread row with a normal click and reading the chat header
        is slower, but preserves names containing spaces and punctuation.
        """

        return [
            item.key
            for item in self.discover_unread_conversations(
                limit=limit, should_interrupt=should_interrupt
            )
        ]

    def discover_unread_conversations(
        self,
        *,
        limit: int = 1,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[ConversationRef]:
        """Return typed unread conversations from both visible navigation domains."""

        if limit < 1:
            return []
        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            self._assert_clean_surface(root)
            organization = self._enterprise_context(root)
            discovered: list[ConversationRef] = []
            if organization:
                discovered.extend(self._discover_unread_in_enterprise(
                    root,
                    organization=organization,
                    limit=limit,
                    should_interrupt=should_interrupt,
                ))
                if len(discovered) >= limit:
                    return discovered
                # The department replaces the ordinary session list. Staying
                # inside it would starve every normal-WeChat red dot forever,
                # so finish the inner scan and return to the outer list in the
                # same wake cycle.
                root = self._leave_enterprise(root, timeout=2.5)

            processed: set[str] = set()
            while len(discovered) < limit:
                self._raise_if_interrupted(should_interrupt)
                sessions = find_session_list(root, self.profile)
                if sessions is None:
                    break
                unread_rows = [
                    row for row in sessions.children()
                    if self._is_unread_row(row) and row.identity not in processed
                ]
                if not unread_rows:
                    break
                row = unread_rows[0]
                processed.add(row.identity)
                point = self._visible_center(row, sessions)
                if point is None:
                    continue
                previous_title = self._infer_chat_title(root)
                self._ensure_input().click(*point)
                self._sleep(max(0.12, self.safety.action_delay))
                root = self._refresh_root()
                deadline = time.monotonic() + 2.0
                entered_organization: str | None = None
                opened_title: str | None = None
                while time.monotonic() < deadline:
                    self._raise_if_interrupted(should_interrupt)
                    entered_organization = self._enterprise_context(root)
                    if entered_organization:
                        break
                    if find_message_list(root, self.profile) and find_editor(root, self.profile):
                        title = self._normalized_chat_title(self._infer_chat_title(root))
                        if title and title != previous_title:
                            opened_title = title
                            break
                    self._sleep(0.1)

                if entered_organization:
                    nested = self._discover_unread_in_enterprise(
                        root,
                        organization=entered_organization,
                        limit=limit - len(discovered),
                        should_interrupt=should_interrupt,
                    )
                    if not nested:
                        # Some WeChat builds consume the inner red badge while
                        # opening the department. If it auto-selected a real
                        # inner row, preserve that conversation as the wakeup.
                        title = self._normalized_chat_title(self._infer_chat_title(root))
                        nested_sessions = find_session_list(root, self.profile)
                        if title and nested_sessions and find_session_row(nested_sessions, title):
                            value = ConversationRef.wecom(
                                entered_organization,
                                title,
                                self._infer_chat_type(root, title),
                            )
                            nested = [value]
                            self._remember_discovered_chat(root, value)
                    for value in nested:
                        if value.key not in {item.key for item in discovered}:
                            discovered.append(value)
                    if len(discovered) >= limit:
                        break
                    root = self._leave_enterprise(root, timeout=2.5)
                    continue

                if opened_title and opened_title not in {item.key for item in discovered}:
                    kind = self._infer_chat_type(root, opened_title)
                    value = ConversationRef.wechat(opened_title, kind)
                    discovered.append(value)
                    self._remember_discovered_chat(root, value)
            return discovered

    def _discover_unread_in_enterprise(
        self,
        root: Node,
        *,
        organization: str,
        limit: int,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[ConversationRef]:
        discovered: list[ConversationRef] = []
        sessions = find_session_list(root, self.profile)
        if sessions is None:
            return discovered
        unread_rows = [row for row in sessions.children() if self._is_unread_row(row)]
        for row in unread_rows:
            self._raise_if_interrupted(should_interrupt)
            if len(discovered) >= limit:
                break
            point = self._visible_center(row, sessions)
            if point is None:
                continue
            previous_title = self._infer_chat_title(root)
            self._ensure_input().click(*point)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                self._raise_if_interrupted(should_interrupt)
                if (
                    self._enterprise_context(root) == organization
                    and find_message_list(root, self.profile)
                    and find_editor(root, self.profile)
                ):
                    title = self._normalized_chat_title(self._infer_chat_title(root))
                    if title and title != previous_title:
                        value = ConversationRef.wecom(
                            organization, title, self._infer_chat_type(root, title)
                        )
                        if value.key not in {item.key for item in discovered}:
                            discovered.append(value)
                            self._remember_discovered_chat(root, value)
                        break
                self._sleep(0.1)
        return discovered

    @staticmethod
    def _is_unread_row(row: Node) -> bool:
        if row.role not in {"list item", "row", "table row"} or row.bounds is None:
            return False
        if re.search(r"(?:\d+\s*条未读|\bunread\b)", row.name, re.IGNORECASE):
            return True
        # Some Qt builds update the badge child before rebuilding the combined
        # session-row name. Reading that small structural child avoids waiting
        # for the eventually-consistent flattened label.
        badge_pattern = re.compile(
            r"(?:\d+\s*条(?:未读|新消息)|未读消息?|新消息|unread(?:\s+messages?)?)",
            re.IGNORECASE,
        )
        for node, depth in walk(row, max_depth=3, include_root=False):
            if depth > 3:
                continue
            values = (node.name, node.description, *node.attributes.values())
            if any(
                badge_pattern.fullmatch(" ".join(str(value or "").split()))
                for value in values
                if value
            ):
                return True
            attributes = " ".join(
                f"{key}={value}" for key, value in node.attributes.items()
            )
            if re.search(r"(?:^|[\s_=-])(unread|new-message|badge)(?:$|[\s_=-])", attributes, re.I):
                return True
        return False

    @staticmethod
    def _normalized_chat_title(title: str | None) -> str | None:
        if not title:
            return None
        value = re.sub(r"\s*[（(]\d+[）)]\s*$", "", title).strip()
        return value or None

    def _remember_discovered_chat(
        self,
        root: Node,
        conversation: ConversationRef,
    ) -> None:
        self._discovered_chat_types[conversation.key] = conversation.chat_type
        self._remember_conversation(
            conversation.key,
            conversation.display_name,
            conversation.domain,
            conversation.organization,
            conversation.chat_type,
        )

    def discovered_chat_type(self, chat: str) -> ChatType:
        """Return the type observed while opening an unread conversation."""

        return self._discovered_chat_types.get(str(chat), ChatType.UNKNOWN)

    def visible_chat_name(self) -> str | None:
        """Return the currently open chat title without emitting any input."""

        with self._lock:
            root = self._ensure_root()
            if not find_message_list(root, self.profile) or not find_editor(root, self.profile):
                return None
            title = self._infer_chat_title(root)
            if title:
                title = re.sub(r"\s*[（(]\d+[）)]\s*$", "", title).strip()
                if title:
                    organization = self._enterprise_context(root)
                    value = (
                        ConversationRef.wecom(
                            organization, title, self._infer_chat_type(root, title)
                        )
                        if organization
                        else ConversationRef.wechat(title, self._infer_chat_type(root, title))
                    )
                    self._remember_discovered_chat(root, value)
                    return value.key
            return None

    def enrich_visible_senders(
        self,
        messages: Iterable[Message],
        *,
        chat: str | None = None,
        domain: ConversationDomain | str | None = None,
        display_name: str | None = None,
        organization: str | None = None,
        current_only: bool = False,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[Message]:
        """Read profile cards for the supplied visible group-message rows.

        The service passes only messages that were newly observed in its
        current poll (or one historical backlog row), so a burst is completed
        without reopening every old sender card in the viewport.
        """

        values = list(messages)
        if not self.uia_sender or not values:
            return values
        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            if chat is not None:
                sample = values[0]
                target_domain = ConversationDomain(domain or sample.chat_domain)
                target_display_name = display_name or sample.chat_display_name or chat
                target_organization = organization or sample.chat_organization
                cached_message_list = self._cached_enterprise_message_list(
                    root=self._ensure_root(),
                    chat=chat,
                    domain=target_domain,
                    organization=target_organization,
                ) if current_only else None
                if current_only:
                    if cached_message_list is None:
                        root = self._ensure_root()
                        if not self._is_target_open(
                            root,
                            chat,
                            domain=target_domain,
                            display_name=target_display_name,
                            organization=target_organization,
                        ):
                            return values
                else:
                    self.open_chat(
                        chat,
                        chat_type=sample.chat_type,
                        domain=target_domain,
                        display_name=target_display_name,
                        organization=target_organization,
                        should_interrupt=should_interrupt,
                    )
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            cached_message_list = self._cached_enterprise_message_list(
                root=root,
                chat=chat,
                domain=(target_domain if chat is not None else self._chat_domain),
                organization=(
                    target_organization if chat is not None else self._chat_organization
                ),
            ) if current_only else None
            enterprise_organization = (
                target_organization
                if cached_message_list is not None
                else self._enterprise_context(root)
            )
            message_list = cached_message_list or find_message_list(root, self.profile)
            if message_list is None:
                raise ControlNotFound("chat message list was not found")
            active_chat = chat or self._chat or self._infer_chat_title(root) or "<current>"
            enriched = self._enrich_uia_senders(
                values,
                message_list=message_list,
                main_window=root,
                expected_chat=active_chat,
                enterprise_organization=enterprise_organization,
                should_interrupt=should_interrupt,
            )
            self._remember_visual(enriched)
            return enriched

    def extract_visible_image(
        self,
        message: Message,
        *,
        chat: str | None = None,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> Message:
        """Upgrade a visible image bubble using WeChat's viewer and Ctrl+C.

        The click and shortcut are ordinary visible input. The viewer must be
        exposed as WeChat's ``图片和视频`` top-level window, and it must close
        back to the expected chat before this client permits more input.
        """

        if message.type is not MessageType.IMAGE:
            raise ValueError("message must be an image")
        with self._lock:
            self._raise_if_interrupted(should_interrupt)
            expected_chat = chat or message.chat
            if expected_chat:
                self.open_chat(
                    expected_chat,
                    chat_type=message.chat_type,
                    domain=message.chat_domain,
                    display_name=message.chat_display_name,
                    organization=message.chat_organization,
                    should_interrupt=should_interrupt,
                )
            self._raise_if_interrupted(should_interrupt)
            root = self._ensure_root()
            self._assert_clean_surface(root, expected_chat=expected_chat)
            raw_bounds = message.raw.get("image_bounds")
            if not isinstance(raw_bounds, dict):
                raise ControlNotFound("the visible image bubble has no safe pixel bounds")
            try:
                bounds = {
                    key: int(raw_bounds[key]) for key in ("x", "y", "width", "height")
                }
            except (KeyError, TypeError, ValueError) as exc:
                raise ControlNotFound("the visible image bubble bounds are invalid") from exc
            if bounds["width"] <= 0 or bounds["height"] <= 0:
                raise ControlNotFound("the visible image bubble bounds are empty")
            if message.bounds and bounds["width"] >= message.bounds.width * 0.85:
                raise ControlNotFound(
                    "the image locator only found the virtual row; refusing an ambiguous click"
                )
            point = (
                bounds["x"] + bounds["width"] // 2,
                bounds["y"] + bounds["height"] // 2,
            )
            input_backend = self._ensure_input()
            clipboard = self._ensure_clipboard()
            if not isinstance(input_backend, X11Input) or not isinstance(clipboard, X11Clipboard):
                raise ControlNotFound("viewer image extraction currently requires X11/Xvfb")

            image = None
            viewer_window: int | None = None
            try:
                with clipboard.preserved():
                    clipboard.clear()
                    self._raise_if_interrupted(should_interrupt)
                    input_backend.click(*point, allow_wechat_window_change=True)
                    viewer = self._wait_for_image_viewer(
                        root, should_interrupt=should_interrupt
                    )
                    if viewer is None:
                        raise ControlNotFound("WeChat image viewer did not open")
                    viewer_window = input_backend.active_window()
                    if (
                        viewer_window is None
                        or viewer_window == input_backend.find_wechat_window()
                        or not input_backend.is_active_wechat_window()
                    ):
                        raise ControlNotFound("the image viewer is not the active WeChat window")
                    input_backend.shortcut_active_wechat("ctrl", "c")
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline:
                        self._raise_if_interrupted(should_interrupt)
                        image = clipboard.read_image()
                        if image is not None:
                            break
                        self._sleep(0.08)
                    if image is None:
                        raise ControlNotFound("WeChat image viewer did not copy an image")
            finally:
                self._close_image_viewer(
                    root, expected_chat=expected_chat, viewer_window=viewer_window
                )
            return replace(
                message,
                image=image,
                raw={**message.raw, "image_source": "viewer_clipboard"},
            )

    def _wait_for_image_viewer(
        self,
        main_window: Node,
        *,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> Node | None:
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            self._raise_if_interrupted(should_interrupt)
            extras = [
                window for window in self.accessibility.windows()
                if window.identity != main_window.identity
            ]
            if len(extras) == 1 and extras[0].name.strip() in {"图片和视频", "Images and Videos"}:
                return extras[0]
            if extras:
                return None
            self._sleep(0.06)
        return None

    def _close_image_viewer(
        self,
        main_window: Node,
        *,
        expected_chat: str,
        viewer_window: int | None = None,
    ) -> None:
        # Ctrl+C can briefly expose a copy-confirmation surface alongside the
        # viewer. Wait for that framework-triggered surface to disappear; do
        # not treat an arbitrary second window as safe to dismiss.
        extras = []
        for _poll in range(50):
            extras = [
                window for window in self.accessibility.windows()
                if window.identity != main_window.identity
            ]
            if not extras or (
                len(extras) == 1
                and extras[0].name.strip() in {"图片和视频", "Images and Videos"}
            ):
                break
            self._sleep(0.06)
        if extras:
            recognized = any(
                window.name.strip() in {"图片和视频", "Images and Videos"}
                for window in extras
            )
            input_backend = self._ensure_input()
            active_matches = (
                isinstance(input_backend, X11Input)
                and viewer_window is not None
                and input_backend.active_window() == viewer_window
            )
            if recognized and active_matches:
                for _attempt in range(2):
                    input_backend.shortcut_active_wechat("esc")
                    for _poll in range(50):
                        extras = [
                            window for window in self.accessibility.windows()
                            if window.identity != main_window.identity
                        ]
                        if not extras:
                            break
                        self._sleep(0.06)
                    if not extras:
                        break
        extras = [
            window for window in self.accessibility.windows()
            if window.identity != main_window.identity
        ]
        if extras or not self._is_target_open(main_window, expected_chat):
            self._interaction_blocked = True
            raise ControlNotFound(
                "image viewer did not close cleanly or the active chat changed; input locked"
            )

    def send_text(
        self,
        chat: str,
        text: str,
        *,
        chat_type: ChatType | str = ChatType.UNKNOWN,
        domain: ConversationDomain | str | None = None,
        display_name: str | None = None,
        organization: str | None = None,
        mentions: Iterable[str] = (),
        verify: bool = True,
        verify_timeout: float = 1.2,
    ) -> SendReceipt:
        """Send text through visible UI, optionally creating real rich @ mentions."""

        mention_names = self._normalize_mentions(mentions)
        requested_type = ChatType(chat_type)
        if mention_names and requested_type is not ChatType.GROUP:
            raise ValueError("mentions require chat_type=ChatType.GROUP")
        display_text = self._display_text(text, mention_names)
        self._limiter.validate_text(display_text)
        timings: dict[str, float] = {}
        started = time.monotonic()
        with self._lock:
            phase_started = time.monotonic()
            self._limiter.acquire(chat)
            timings["rate_limit_s"] = time.monotonic() - phase_started
            phase_started = time.monotonic()
            self.open_chat(
                chat,
                chat_type=chat_type,
                domain=domain,
                display_name=display_name,
                organization=organization,
            )
            timings["open_chat_s"] = time.monotonic() - phase_started
            root = self._ensure_root()
            editor = find_editor(root, self.profile)
            if editor is None or editor.bounds is None:
                raise ControlNotFound("chat editor was not found")
            self._assert_clean_surface(root, expected_chat=chat)
            existing_text = read_accessible_text(editor)
            if existing_text:
                raise ControlNotFound(
                    "the chat editor already contains a draft; refusing to overwrite or append to it"
                )
            input_backend = self._ensure_input()
            phase_started = time.monotonic()
            input_backend.click(*editor.bounds.center)
            self._sleep(self.safety.action_delay)
            try:
                for member in mention_names:
                    self._select_mention(root, editor, member)
                    input_backend.press("space")
                if text:
                    with self._ensure_clipboard().text(text):
                        input_backend.shortcut("ctrl", "v")
                        self._sleep(self.safety.paste_settle_delay)
                input_backend.press("enter")
                sent_at = datetime.now().astimezone()
                self._known_outgoing.append((chat, display_text, time.monotonic() + 120.0))
                self._sleep(self.safety.paste_settle_delay)
                timings["input_to_enter_s"] = time.monotonic() - phase_started
            except Exception:
                # Mention/search popups must be gone before the editor is
                # touched again. If cleanup cannot be proven, lock this
                # instance and perform no further input.
                self._abort_temporary_input(root, editor, expected_chat=chat)
                raise

            matched: Message | None = None
            phase_started = time.monotonic()
            if verify:
                deadline = time.monotonic() + verify_timeout
                while time.monotonic() < deadline:
                    # Delivery verification must stay on the fast path. Group
                    # sender profile cards are best-effort background reads and
                    # must never delay an already-entered outgoing message.
                    messages = self.get_visible_messages(enrich_senders=False)
                    matched = next(
                        (
                            item for item in reversed(messages)
                            if self._normalized_content(item.content)
                            == self._normalized_content(display_text)
                            and item.direction in {Direction.OUTGOING, Direction.UNKNOWN}
                        ),
                        None,
                    )
                    if matched:
                        break
                    self._sleep(0.18)
            timings["verify_s"] = time.monotonic() - phase_started
            timings["total_s"] = time.monotonic() - started
            return SendReceipt(
                chat=chat,
                content=display_text,
                sent_at=sent_at,
                verified=matched is not None,
                matched_message_id=matched.id if matched else None,
                mentions=mention_names,
                timings=timings,
            )

    def listen(
        self,
        chats: Iterable[str],
        on_message,
        *,
        chat_type: ChatType | str = ChatType.GROUP,
        poll_interval: float = 3.0,
        auto_reply: bool = False,
        on_error=None,
        block: bool = False,
    ):
        from .listener import MessageListener

        listener = MessageListener(
            self,
            chats,
            on_message,
            chat_type=ChatType(chat_type),
            poll_interval=poll_interval,
            auto_reply=auto_reply,
            on_error=on_error,
        )
        self._listeners.append(listener)
        return listener.start(block=block)

    def _ensure_root(self) -> Node:
        if self._root is None:
            self.connect()
        assert self._root is not None
        return self._root

    def _refresh_root(self) -> Node:
        root = self.accessibility.main_window()
        self._root = root
        return root

    def _apply_outgoing_hints(self, messages: list[Message]) -> list[Message]:
        now = time.monotonic()
        while self._known_outgoing and self._known_outgoing[0][2] < now:
            self._known_outgoing.popleft()
        known = {
            (chat, self._normalized_content(content))
            for chat, content, _expiry in self._known_outgoing
        }
        sender = self.parser.my_names[0] if self.parser.my_names else "self"
        result: list[Message] = []
        for item in messages:
            if item.direction is Direction.UNKNOWN and (
                item.chat,
                self._normalized_content(item.content),
            ) in known:
                item = replace(
                    item,
                    direction=Direction.OUTGOING,
                    sender=sender,
                    raw={**item.raw, "direction_source": "client_send_registry"},
                )
            result.append(item)
        return result

    def _apply_visual_cache(
        self,
        messages: list[Message],
        *,
        include_sender: bool,
    ) -> list[Message]:
        result: list[Message] = []
        for item in messages:
            cached = self._visual_cache.get(item.id)
            if cached is None:
                result.append(item)
                continue
            self._visual_cache.move_to_end(item.id)
            (
                cached_direction,
                cached_sender,
                cached_organization,
                cached_confidence,
                cached_source,
            ) = cached
            direction = (
                cached_direction
                if item.direction is Direction.UNKNOWN else item.direction
            )
            sender = cached_sender if include_sender and item.sender is None else item.sender
            sender_organization = (
                cached_organization
                if include_sender and item.sender_organization is None
                else item.sender_organization
            )
            raw = dict(item.raw)
            if direction is not item.direction:
                raw["direction_source"] = "window_pixels"
            if sender != item.sender or sender_organization != item.sender_organization:
                raw["sender_source"] = cached_source
                if cached_confidence is not None:
                    raw["sender_confidence"] = cached_confidence
            result.append(replace(
                item,
                direction=direction,
                sender=sender,
                sender_organization=sender_organization,
                raw=raw,
            ))
        return result

    def _remember_visual(self, messages: list[Message]) -> None:
        for item in messages:
            if not (
                item.raw.get("direction_source") == "window_pixels"
                or item.raw.get("sender_source") in {"profile_uia", "context_menu_at"}
            ):
                continue
            confidence = item.raw.get("sender_confidence")
            sender_source = item.raw.get("sender_source")
            self._visual_cache[item.id] = (
                item.direction,
                item.sender,
                item.sender_organization,
                float(confidence) if confidence is not None else None,
                str(sender_source) if sender_source else None,
            )
            self._visual_cache.move_to_end(item.id)
            while len(self._visual_cache) > 512:
                self._visual_cache.popitem(last=False)

    def _enrich_uia_senders(
        self,
        messages: list[Message],
        *,
        message_list: Node,
        main_window: Node,
        expected_chat: str,
        enterprise_organization: str | None = None,
        limit: int | None = None,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> list[Message]:
        result: list[Message] = []
        attempted = 0
        for item in messages:
            self._raise_if_interrupted(should_interrupt)
            if (
                (item.sender is not None and item.sender_organization is not None)
                or item.chat_type is not ChatType.GROUP
                or item.direction is not Direction.INCOMING
                or item.bounds is None
                or (limit is not None and attempted >= limit)
            ):
                result.append(item)
                continue
            # Direction inference can be imperfect on Qt virtual rows. Never
            # open a profile from a bubble geometrically on the outgoing half.
            if (
                message_list.bounds is not None
                and item.bounds.x + item.bounds.width / 2
                >= message_list.bounds.x + message_list.bounds.width * 0.58
            ):
                result.append(item)
                continue
            attempted += 1
            identity = self._read_profile_identity(
                item.bounds,
                message_list=message_list,
                main_window=main_window,
                expected_chat=expected_chat,
                enterprise_organization=enterprise_organization,
                should_interrupt=should_interrupt,
            )
            if identity:
                result.append(replace(
                    item,
                    sender=identity.name or item.sender,
                    sender_organization=identity.organization or item.sender_organization,
                    raw={
                        **item.raw,
                        "sender_source": (
                            "context_menu_at"
                            if enterprise_organization
                            else "profile_uia"
                        ),
                    },
                ))
            else:
                result.append(item)
        return result

    def _read_profile_identity(
        self,
        row_bounds,
        *,
        message_list: Node,
        main_window: Node,
        expected_chat: str,
        enterprise_organization: str | None = None,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> ProfileIdentity | None:
        self._raise_if_interrupted(should_interrupt)
        clip = message_list.bounds
        if clip is None:
            return None
        # Qt exposes the whole virtual row, not the avatar itself. In current
        # Linux WeChat the 36-40 px avatar begins roughly 18 px from the row's
        # left edge and 8 px from its top edge. Use a conservative interior
        # point. The former +56/+40 target was then scaled against the X11
        # outer window and landed to the right/below the avatar on Xvfb.
        # The context-menu experiment on the real 1280x900 client showed the
        # reliable avatar interior at row.x + 24.  Moving farther right can
        # land on the bubble for narrow/short enterprise rows.
        x = row_bounds.x + 24
        y = row_bounds.y + min(26, max(18, row_bounds.height // 3))
        if not (clip.x <= x < clip.right and clip.y <= y < clip.bottom):
            return None
        if enterprise_organization:
            # ``get_visible_messages`` already proved the typed enterprise
            # conversation and supplied this exact live list.  Re-running
            # ``_is_target_open`` here traversed the large Qt tree before and
            # after every right click (about six seconds per row on the real
            # client).  The cached list plus the typed conversation state is
            # a fail-closed anchor for this short, non-sending operation.
            if self._cached_enterprise_message_list(
                root=main_window,
                chat=expected_chat,
                domain=ConversationDomain.WECOM,
                organization=enterprise_organization,
            ) is not message_list:
                return None
            self._assert_clean_surface(main_window)
            known_windows = {
                window.identity for window in self.accessibility.windows()
            }
            return self._read_enterprise_context_identity(
                x,
                y,
                main_window=main_window,
                expected_chat=expected_chat,
                organization=enterprise_organization,
                known_windows=known_windows,
                should_interrupt=should_interrupt,
            )
        self._assert_clean_surface(main_window, expected_chat=expected_chat)
        known_windows = {window.identity for window in self.accessibility.windows()}
        return self._read_wechat_profile_identity(
            x,
            y,
            main_window=main_window,
            expected_chat=expected_chat,
            known_windows=known_windows,
            should_interrupt=should_interrupt,
        )

    def _read_enterprise_context_identity(
        self,
        x: int,
        y: int,
        *,
        main_window: Node,
        expected_chat: str,
        organization: str,
        known_windows: set[str],
        should_interrupt: Callable[[], bool] | None = None,
    ) -> ProfileIdentity | None:
        """Read a WeCom sender only from its visible avatar context menu."""

        self._ensure_input().right_click(x, y)
        appearance_deadline = time.monotonic() + 1.8
        content_deadline: float | None = None
        try:
            while True:
                now = time.monotonic()
                if now >= (content_deadline or appearance_deadline):
                    return None
                self._raise_if_interrupted(should_interrupt)
                windows = self.accessibility.windows()
                popups = [
                    window for window in windows
                    if window.identity not in known_windows
                    and window.identity != main_window.identity
                ]
                if popups and content_deadline is None:
                    # The enterprise avatar menu has a different, much
                    # shallower tree than a normal WeChat profile card. Give
                    # that menu enough time to publish its @name item, but
                    # never pass it through the profile-card selector.
                    content_deadline = time.monotonic() + 3.0
                name = find_context_mention_identity(popups, main_window)
                if name:
                    return ProfileIdentity(name, organization)
                self._sleep(0.08)
        finally:
            # The cached enterprise list remains the chat anchor.  Avoid a
            # second full-window chat-title traversal solely to close a menu.
            self._close_sender_surface(main_window, expected_chat=None)

    def _read_wechat_profile_identity(
        self,
        x: int,
        y: int,
        *,
        main_window: Node,
        expected_chat: str,
        known_windows: set[str],
        should_interrupt: Callable[[], bool] | None = None,
    ) -> ProfileIdentity | None:
        """Read a normal WeChat sender only from its left-click profile card."""

        self._ensure_input().click(x, y)
        # A normal profile card first exposes an empty top-level and fills its
        # accessible children asynchronously.  Closing that shell after the
        # old fixed 1.8 second deadline and reopening it repeatedly was both
        # slower and less reliable than waiting for the already-open card.
        appearance_deadline = time.monotonic() + 1.2
        content_deadline: float | None = None
        try:
            while True:
                now = time.monotonic()
                deadline = content_deadline or appearance_deadline
                if now >= deadline:
                    return None
                self._raise_if_interrupted(should_interrupt)
                popups = [
                    window for window in self.accessibility.windows()
                    if window.identity not in known_windows
                    and window.identity != main_window.identity
                ]
                if popups and content_deadline is None:
                    content_deadline = now + 4.0
                for popup in popups:
                    identity = find_profile_identity(popup)
                    if identity:
                        return identity
                self._sleep(0.08)
        finally:
            self._close_sender_surface(main_window, expected_chat=expected_chat)

    def _close_sender_surface(
        self, main_window: Node, *, expected_chat: str | None
    ) -> None:
        """Close and verify either framework-created sender surface."""

        input_backend = self._ensure_input()
        close_member_card = getattr(input_backend, "close_active_member_card", None)
        if callable(close_member_card):
            close_member_card()
        self._dismiss_transients(main_window, expected_chat=expected_chat)

    def _cached_enterprise_message_list(
        self,
        *,
        root: Node,
        chat: str | None,
        domain: ConversationDomain,
        organization: str | None,
    ) -> Node | None:
        """Return the live typed list captured by the immediately prior read."""

        cached = self._message_list_cache
        if (
            cached is None
            or not chat
            or domain is not ConversationDomain.WECOM
            or self._chat != chat
            or self._chat_domain is not ConversationDomain.WECOM
            or self._chat_organization != organization
            or cached[0] != chat
            or cached[1] != root.identity
        ):
            return None
        message_list = cached[2]
        if message_list.bounds is None or {
            "defunct", "disabled", "offscreen"
        } & message_list.states:
            return None
        return message_list

    @staticmethod
    def _raise_if_interrupted(
        should_interrupt: Callable[[], bool] | None,
    ) -> None:
        if should_interrupt is not None and should_interrupt():
            raise BackgroundOperationInterrupted(
                "background UI read yielded to an outgoing send"
            )

    def _remember_conversation(
        self,
        key: str,
        display_name: str,
        domain: ConversationDomain,
        organization: str | None,
        chat_type: ChatType,
    ) -> None:
        if self._chat != key:
            self._message_list_cache = None
        self._chat = key
        self._chat_display_name = display_name
        self._chat_domain = domain
        self._chat_organization = organization
        self._chat_type = chat_type

    def _assert_clean_surface(
        self,
        main_window: Node,
        *,
        expected_chat: str | None = None,
    ) -> None:
        if self._interaction_blocked:
            raise ControlNotFound(
                "this client is input-locked after a transient-window safety failure"
            )
        extras = [
            window for window in self.accessibility.windows()
            if window.identity != main_window.identity
        ]
        if extras:
            self._interaction_blocked = True
            raise ControlNotFound(
                "an unexpected WeChat transient already exists; input locked without dismissing it"
            )
        elif expected_chat and not self._is_target_open(main_window, expected_chat):
            self._interaction_blocked = True
            raise ControlNotFound(
                f"expected chat {expected_chat!r} is no longer open; input locked"
            )

    def _dismiss_transients(
        self,
        main_window: Node,
        *,
        expected_chat: str | None = None,
    ) -> None:
        extras = [
            window for window in self.accessibility.windows()
            if window.identity != main_window.identity
        ]
        if not extras:
            if expected_chat and not self._is_target_open(main_window, expected_chat):
                self._interaction_blocked = True
                raise ControlNotFound(
                    f"expected chat {expected_chat!r} is no longer open; input locked"
                )
            return
        input_backend = self._ensure_input()
        for _attempt in range(2):
            # Profile cards and media viewers are separate WeChat X11
            # top-levels. ``press`` deliberately focuses the cached main
            # window first, which would send Escape to the wrong surface and
            # leave the transient open. When the backend can prove that the
            # currently active top-level still belongs to WeChat, dismiss the
            # active transient in place instead.
            press_active = getattr(input_backend, "shortcut_active_wechat", None)
            is_active_wechat = getattr(input_backend, "is_active_wechat_window", None)
            if (
                callable(press_active)
                and callable(is_active_wechat)
                and is_active_wechat()
            ):
                press_active("esc")
            else:
                input_backend.press("esc")
            for _poll in range(20):
                extras = [
                    window for window in self.accessibility.windows()
                    if window.identity != main_window.identity
                ]
                if not extras:
                    break
                self._sleep(0.06)
            if not extras:
                break
        else:
            extras = [window for window in self.accessibility.windows()
                      if window.identity != main_window.identity]
        if extras or (expected_chat and not self._is_target_open(main_window, expected_chat)):
            self._interaction_blocked = True
            raise ControlNotFound(
                "WeChat transient did not close cleanly or the active chat changed; input locked"
            )

    def _select_mention(self, root: Node, editor: Node, member: str) -> None:
        """Create one real Qt rich-text mention via the visible member popup."""

        input_backend = self._ensure_input()
        before_text = read_accessible_text(editor)
        before_objects = before_text.count("\ufffc") if before_text is not None else None
        input_backend.shortcut("shift", "2")
        deadline = time.monotonic() + 2.5
        candidate: Node | None = None
        while time.monotonic() < deadline:
            candidate = find_mention_candidate(
                self.accessibility.windows(),
                main_window=root,
                editor=editor,
                member=member,
            )
            if candidate is not None:
                break
            self._sleep(0.08)
        if candidate is None or candidate.bounds is None:
            raise MentionSelectionError(
                f"no unique visible exact @ candidate for member {member!r}"
            )
        input_backend.click(*candidate.bounds.center)

        verify_deadline = time.monotonic() + 1.5
        while time.monotonic() < verify_deadline:
            current_text = read_accessible_text(editor)
            if (
                before_objects is not None
                and current_text is not None
                and current_text.count("\ufffc") == before_objects + 1
            ):
                popup_deadline = time.monotonic() + 0.6
                while time.monotonic() < popup_deadline:
                    if all(
                        window.identity == root.identity
                        for window in self.accessibility.windows()
                    ):
                        return
                    self._sleep(0.05)
                self._dismiss_transients(root, expected_chat=self._chat)
                return
            self._sleep(0.06)
        raise MentionSelectionError(
            f"WeChat did not expose a rich mention token after selecting {member!r}"
        )

    def _abort_temporary_input(
        self,
        root: Node,
        editor: Node,
        *,
        expected_chat: str,
    ) -> None:
        """Close framework-created popups, then clear only our temporary draft."""

        self._dismiss_transients(root, expected_chat=expected_chat)
        if editor.bounds is None:
            self._interaction_blocked = True
            raise ControlNotFound("editor disappeared during cleanup; input locked")
        input_backend = self._ensure_input()
        input_backend.click(*editor.bounds.center)
        input_backend.shortcut("ctrl", "a")
        input_backend.press("backspace")

    @staticmethod
    def _normalize_mentions(mentions: Iterable[str]) -> tuple[str, ...]:
        values = (mentions,) if isinstance(mentions, str) else tuple(mentions)
        normalized: list[str] = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("mention names must be non-empty strings")
            member = " ".join(value.split())
            if member not in normalized:
                normalized.append(member)
        return tuple(normalized)

    @staticmethod
    def _display_text(text: str, mentions: tuple[str, ...]) -> str:
        if not isinstance(text, str):
            raise ValueError("message text must be a string")
        prefix = " ".join(f"@{member}" for member in mentions)
        return f"{prefix} {text}" if prefix and text else prefix or text

    @staticmethod
    def _normalized_content(value: str) -> str:
        return " ".join(value.replace("\u2005", " ").replace("\xa0", " ").split())

    def _ensure_input(self) -> InputBackend:
        if self._interaction_blocked:
            raise ControlNotFound(
                "this client is input-locked after a transient-window safety failure"
            )
        if self._input is None:
            self._input = X11Input(event_delay=self.safety.action_delay / 2)
        configure = getattr(self._input, "configure_accessible_window", None)
        root = self._ensure_root()
        if configure and root.bounds:
            configure(root.bounds)
        return self._input

    def _ensure_clipboard(self) -> ClipboardBackend:
        if self._clipboard is None:
            if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
                self._clipboard = WaylandClipboard(restore=True)
            else:
                self._clipboard = X11Clipboard(restore=True)
        return self._clipboard

    def _find_chat_result(self, root: Node, chat: str, search: Node) -> Node | None:
        wanted = " ".join(chat.split()).casefold()
        search_bottom = search.bounds.bottom if search.bounds else -1
        candidates: list[tuple[int, int, Node]] = []
        roots: list[Node] = [root]
        roots.extend(window for window in self.accessibility.windows() if window.identity != root.identity)
        seen: set[str] = set()
        for candidate_root in roots:
            is_popup = candidate_root.identity != root.identity
            for node, depth in walk(candidate_root, max_depth=18):
                if node.identity in seen:
                    continue
                seen.add(node.identity)
                values = [node.name, node.description, *node.attributes.values()]
                normalized = [" ".join(str(value).split()).casefold() for value in values if value]
                if wanted not in normalized:
                    continue
                bounds = node.bounds
                if not bounds or bounds.bottom <= search_bottom:
                    continue
                # Linux WeChat inserts a short (about 34 logical px) web/
                # history-search action whose name exactly equals the query.
                # Real contact/group rows include an avatar and are taller.
                if is_popup and node.role in {"list item", "row", "table row"} and bounds.height < 45:
                    continue
                score = 100 + (80 if is_popup else 0)
                if node.role in {"list item", "row", "table row", "panel"}:
                    score += 40
                score += min(bounds.width, 400) // 20
                # The first exact row in the popup is normally the direct
                # contact/chat result, above matching message-history rows.
                score -= max(0, bounds.y - search_bottom) // 100
                candidates.append((score, -depth, node))
        return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]

    @staticmethod
    def _infer_chat_title(root: Node) -> str | None:
        root_bounds = root.bounds
        if root_bounds is None:
            return None
        message_list = find_message_list(root)
        message_bounds = message_list.bounds if message_list is not None else None
        content_left = message_bounds.x if message_bounds is not None else root_bounds.x + 180
        header_bottom = (
            message_bounds.y
            if message_bounds is not None
            else root_bounds.y + root_bounds.height * 0.25
        )
        candidates: list[tuple[int, str]] = []
        for node, _depth in walk(root, max_depth=18):
            bounds = node.bounds
            if not node.name or not bounds:
                continue
            if node.role not in {"label", "text", "heading"}:
                continue
            if node.name.casefold() in {"messages", "消息", "send", "发送"}:
                continue
            # Group headers expose the member count as a separate, very short
            # label next to the real title (for example ``(21)``). Choosing
            # the shortest top label would otherwise mistake that count for
            # the active chat name and disable unread mode's visible-chat
            # fallback when the current conversation receives a message.
            if re.fullmatch(r"\s*[（(]\d+[）)]\s*", node.name):
                continue
            # The floating scroll button inside the message pane is labelled
            # e.g. ``7条新消息``. It is not the conversation title and must not
            # be allowed to create a synthetic chat in unread mode.
            if re.fullmatch(r"\s*\d+\s*条(?:新消息|未读消息?|未读)\s*", node.name):
                continue
            if (
                bounds.x >= content_left
                and bounds.y >= root_bounds.y
                and bounds.bottom <= header_bottom
            ):
                candidates.append((len(node.name), node.name))
        return min(candidates, default=(0, None), key=lambda item: item[0])[1]

    @staticmethod
    def _infer_chat_type(root: Node, title: str | None = None) -> ChatType:
        """Infer a group only from the member-count marker in the header."""

        root_bounds = root.bounds
        if root_bounds is None:
            return ChatType.UNKNOWN
        if title and re.search(r"[（(]\d+[）)]\s*$", title):
            return ChatType.GROUP
        message_list = find_message_list(root)
        message_bounds = message_list.bounds if message_list is not None else None
        content_left = message_bounds.x if message_bounds is not None else root_bounds.x + 180
        header_bottom = (
            message_bounds.y
            if message_bounds is not None
            else root_bounds.y + root_bounds.height * 0.25
        )
        for node, _depth in walk(root, max_depth=18):
            bounds = node.bounds
            if not bounds or bounds.x < content_left or bounds.bottom > header_bottom:
                continue
            if re.fullmatch(r"\s*[（(]\d+[）)]\s*", node.name):
                return ChatType.GROUP
        return ChatType.UNKNOWN

    @staticmethod
    def _visible_center(node: Node, container: Node) -> tuple[int, int] | None:
        bounds = node.bounds
        clip = container.bounds
        if not bounds or not clip:
            return None
        left = max(bounds.x, clip.x)
        top = max(bounds.y, clip.y)
        right = min(bounds.right, clip.right)
        bottom = min(bounds.bottom, clip.bottom)
        if left >= right or top >= bottom:
            return None
        return (left + right) // 2, (top + bottom) // 2

    @staticmethod
    def _is_chat_open(root: Node, chat: str) -> bool:
        root_bounds = root.bounds
        if root_bounds is None:
            return False
        message_list = find_message_list(root)
        editor = find_editor(root)
        if message_list is None or editor is None:
            return False
        content_bounds = [
            node.bounds for node in (message_list, editor) if node.bounds is not None
        ]
        if not content_bounds:
            return False
        content_left = min(bounds.x for bounds in content_bounds)
        wanted = " ".join(chat.split()).casefold()
        for node, _depth in walk(root, max_depth=18):
            bounds = node.bounds
            if not bounds:
                continue
            # The session list keeps a nearly fixed width while the right
            # content pane grows with the window. A percentage threshold
            # therefore rejects valid titles in wide/Xvfb windows. Anchor the
            # title to the detected message/editor pane instead.
            if bounds.x < content_left:
                continue
            if bounds.y > root_bounds.y + root_bounds.height * 0.18:
                continue
            values = (node.name, node.description, *node.attributes.values())
            if any(" ".join(str(value).split()).casefold() == wanted for value in values if value):
                return True
        return False

    def __enter__(self) -> "WeChatClient":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.disconnect()
