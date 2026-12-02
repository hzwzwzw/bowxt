from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .accessibility import Node, attr_blob, descendants, normalize_role, walk
from .models import Rect


LIST_ROLES = {"list", "list box", "scroll pane", "panel"}
EDIT_ROLES = {"text", "entry", "text box", "password text", "edit bar"}
ITEM_ROLES = {"list item", "panel", "section", "paragraph", "unknown"}
BUTTON_ROLES = {"button", "push button"}
ENTER_WECHAT_NAMES = {"进入微信", "enter wechat"}


@dataclass(frozen=True, slots=True)
class WeChatProfile:
    message_list_ids: tuple[str, ...] = ("chat_message_list", "chatmessagelist")
    session_list_ids: tuple[str, ...] = ("session_list", "sessionlist")
    editor_ids: tuple[str, ...] = ("chat_input", "chatinput", "text_edit", "input")
    search_names: tuple[str, ...] = ("搜索", "search")
    send_names: tuple[str, ...] = ("发送", "send")


DEFAULT_PROFILE = WeChatProfile()


@dataclass(frozen=True, slots=True)
class ProfileIdentity:
    name: str
    organization: str | None = None


def find_message_list(root: Node, profile: WeChatProfile = DEFAULT_PROFILE) -> Node | None:
    candidates: list[tuple[int, int, Node]] = []
    root_bounds = root.bounds
    for node, depth in walk(root, max_depth=18):
        blob = attr_blob(node)
        score = 0
        has_stable_id = any(value in blob for value in profile.message_list_ids)
        name = node.name.casefold()
        if name in {"chats", "sessions", "会话"}:
            continue
        if has_stable_id:
            score += 1000
        if node.role in LIST_ROLES:
            score += 20
        elif not has_stable_id:
            continue
        if node.bounds:
            score += 80
        elif not has_stable_id:
            continue
        if "showing" in node.states or "visible" in node.states:
            score += 100
        is_named_messages = name in {"messages", "消息"}
        if is_named_messages:
            score += 300
        bounds = node.bounds
        is_right_content = bool(
            root_bounds and bounds
            and bounds.x >= root_bounds.x + root_bounds.width * 0.30
            and bounds.width >= root_bounds.width * 0.30
        )
        if not (has_stable_id or is_named_messages or is_right_content):
            continue
        children = node.children()
        if len(children) >= 2:
            score += min(len(children), 20)
        message_like = sum(_message_likeness(child) for child in children[-15:])
        score += message_like
        if score >= 45:
            candidates.append((score, -depth, node))
    return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_session_list(root: Node, profile: WeChatProfile = DEFAULT_PROFILE) -> Node | None:
    visible_candidates: list[tuple[int, int, Node]] = []
    fallback_candidates: list[tuple[int, int, Node]] = []
    root_bounds = root.bounds
    for node, depth in walk(root, max_depth=18):
        blob = attr_blob(node)
        score = 0
        has_stable_id = any(value in blob for value in profile.session_list_ids)
        if has_stable_id:
            score += 1000
        name = node.name.casefold()
        is_named_sessions = name in {"会话", "chats", "sessions"}
        if is_named_sessions:
            score += 200
        if name in {"消息", "messages"}:
            continue
        if node.role in LIST_ROLES:
            score += 20
        else:
            continue
        bounds = node.bounds
        is_left_sidebar = bool(
            root_bounds
            and bounds
            and bounds.x < root_bounds.x + root_bounds.width * 0.45
            and bounds.width < root_bounds.width * 0.45
        )
        if not (has_stable_id or is_named_sessions or is_left_sidebar):
            continue
        if bounds:
            score += 80
        if "showing" in node.states or "visible" in node.states:
            score += 100
        child_names = sum(bool(child.name) for child in node.children()[:20])
        score += child_names
        if score >= 45:
            candidate = (score, -depth, node)
            if _is_visible_node(node, root):
                visible_candidates.append(candidate)
            else:
                fallback_candidates.append(candidate)
    # Qt keeps the outer WeChat session list alive without bounds while an
    # enterprise department is open. Stable ids on that hidden tree must not
    # outrank the department's actually visible session list.
    candidates = visible_candidates or fallback_candidates
    return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_session_row(session_list: Node, title: str) -> Node | None:
    """Find a visible session row whose leading title exactly matches.

    Linux WeChat exposes a row as ``title + unread + preview + time``. Matching
    only the leading title avoids both fuzzy-search collisions and dependence
    on the changing preview text.
    """

    wanted = _display_clean(title)
    matches: list[tuple[int, int, Node]] = []
    viewport = session_list.bounds
    for node, depth in walk(session_list, max_depth=4):
        if node.role not in {"list item", "row", "table row"}:
            continue
        value = _display_clean(node.name)
        if not value or not _has_title_prefix(value, wanted):
            continue
        if not _is_visible_node(node, session_list):
            continue
        exact = value == wanted
        score = (200 if exact else 100) - depth
        if viewport and node.bounds:
            visible_height = min(node.bounds.bottom, viewport.bottom) - max(
                node.bounds.y, viewport.y
            )
            if visible_height <= 0:
                continue
            score += min(visible_height, 80)
        matches.append((score, -depth, node))
    return max(matches, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_enterprise_back_button(root: Node, session_list: Node | None = None) -> Node | None:
    """Return the visible left-pane button used to leave an enterprise list."""

    sessions = session_list or find_session_list(root)
    if sessions is None or sessions.bounds is None:
        return None
    candidates: list[tuple[int, Node]] = []
    # The Linux Qt accessibility bridge currently nests this button around
    # 13 levels deep under the main frame.
    for node, depth in walk(root, max_depth=18):
        if (
            node.role not in BUTTON_ROLES
            or _display_clean(node.name) not in {"返回", "Back"}
            or not _is_visible_node(node, root)
            or node.bounds is None
        ):
            continue
        bounds = node.bounds
        # The department return control is immediately above and horizontally
        # aligned with its visible session list. Do not click an unrelated
        # return button from a card or content pane.
        aligned = (
            bounds.right > sessions.bounds.x
            and bounds.x < sessions.bounds.right
            and bounds.bottom <= sessions.bounds.y + 8
            and bounds.bottom >= sessions.bounds.y - 120
        )
        if aligned:
            candidates.append((100 - depth, node))
    return max(candidates, default=(0, None), key=lambda item: item[0])[1]


def find_context_mention_identity(windows: Iterable[Node], main_window: Node) -> str | None:
    """Read one unambiguous ``@ name`` item from a visible avatar menu."""

    matches: list[str] = []
    for window in windows:
        if window.identity == main_window.identity:
            continue
        for node, _depth in walk(window, max_depth=8):
            if node.role != "menu item" or node.bounds is None:
                continue
            value = _display_clean(node.name)
            if not value.startswith("@"):
                continue
            name = value[1:].strip()
            if name and name not in matches:
                matches.append(name)
    return matches[0] if len(matches) == 1 else None


def find_search_box(root: Node, profile: WeChatProfile = DEFAULT_PROFILE) -> Node | None:
    candidates: list[tuple[int, int, Node]] = []
    root_bounds = root.bounds
    for node, depth in walk(root, max_depth=16):
        name = node.name.casefold()
        blob = attr_blob(node)
        score = 0
        if any(value in name or value in blob for value in profile.search_names):
            score += 200
        is_editable = node.role in EDIT_ROLES or "editable" in node.states
        if is_editable:
            score += 60
        if root_bounds and node.bounds and node.bounds.y < root_bounds.y + root_bounds.height * 0.35:
            score += 20
        if score >= 100 and is_editable and node.bounds:
            candidates.append((score, -depth, node))
    return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_enter_wechat_button(root: Node) -> Node | None:
    """Find one unambiguous visible auto-login entry button.

    This intentionally accepts only an exact accessible name on a real button.
    Text labels, fuzzy matches and duplicate candidates fail closed.
    """

    root_bounds = root.bounds
    if root_bounds is None:
        return None
    matches: list[Node] = []
    for node, _depth in walk(root, max_depth=16):
        if node.role not in BUTTON_ROLES or node.bounds is None:
            continue
        name = _clean(node.name)
        description = _clean(node.description)
        if name not in ENTER_WECHAT_NAMES and description not in ENTER_WECHAT_NAMES:
            continue
        bounds = node.bounds
        if (
            bounds.width < 40
            or bounds.height < 20
            or bounds.x < root_bounds.x
            or bounds.y < root_bounds.y
            or bounds.right > root_bounds.right
            or bounds.bottom > root_bounds.bottom
            or {"defunct", "disabled", "offscreen"} & node.states
        ):
            continue
        matches.append(node)
    return matches[0] if len(matches) == 1 else None


def find_editor(root: Node, profile: WeChatProfile = DEFAULT_PROFILE) -> Node | None:
    candidates: list[tuple[int, int, Node]] = []
    root_bounds = root.bounds
    for node, depth in walk(root, max_depth=18):
        blob = attr_blob(node)
        score = 0
        has_stable_id = any(value in blob for value in profile.editor_ids)
        if has_stable_id:
            score += 500
        if node.role in EDIT_ROLES:
            score += 80
        if "editable" in node.states or "focusable" in node.states:
            score += 40
        bounds = node.bounds
        in_editor_region = False
        if root_bounds and bounds:
            if bounds.y > root_bounds.y + root_bounds.height * 0.55:
                in_editor_region = True
                score += 80
            if bounds.x > root_bounds.x + root_bounds.width * 0.22:
                score += 20
            if bounds.width > root_bounds.width * 0.25:
                score += 20
        if score >= 120 and bounds and (has_stable_id or in_editor_region):
            candidates.append((score, -depth, node))
    return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_exact_text(root: Node, text: str, *, max_depth: int = 12) -> Node | None:
    wanted = _clean(text)
    candidates: list[tuple[int, int, Node]] = []
    for node, depth in walk(root, max_depth=max_depth):
        values = (node.name, node.description, *node.attributes.values())
        exact = any(_clean(value) == wanted for value in values if value)
        contains = any(wanted in _clean(value) for value in values if value)
        if exact or contains:
            score = (200 if exact else 100) + (20 if node.bounds else 0)
            if node.role in ITEM_ROLES:
                score += 30
            candidates.append((score, -depth, node))
    return max(candidates, default=(0, 0, None), key=lambda item: item[:2])[2]


def find_mention_candidate(
    windows: Iterable[Node],
    *,
    main_window: Node,
    editor: Node,
    member: str,
) -> Node | None:
    """Return one unambiguous exact member row from WeChat's @ popup."""

    wanted = _clean(member)
    editor_bounds = editor.bounds
    matches: list[Node] = []
    for window in windows:
        if window.identity == main_window.identity or not window.bounds:
            continue
        bounds = window.bounds
        if editor_bounds and (
            bounds.bottom < editor_bounds.y - 320
            or bounds.y > editor_bounds.bottom + 40
        ):
            continue
        for node, _depth in walk(window, max_depth=12):
            if (
                node.role in {"list item", "row", "table row"}
                and node.bounds
                and _clean(node.name) == wanted
            ):
                matches.append(node)
    if len(matches) != 1:
        return None
    return matches[0]


def is_profile_card(window: Node) -> bool:
    """Conservatively identify a WeChat member profile top-level."""

    return _is_profile_card_nodes(_profile_snapshot(window))


ProfileNode = tuple[int, str, str, str, Rect | None]


def _profile_snapshot(window: Node) -> list[ProfileNode]:
    """Read every property needed by profile parsing exactly once per node."""

    result: list[ProfileNode] = []
    for node, depth in walk(window, max_depth=12):
        raw_name = node.name
        result.append((
            depth,
            _display_clean(raw_name),
            _clean(raw_name),
            node.role,
            node.bounds,
        ))
    return result


def _is_profile_card_nodes(nodes: list[ProfileNode]) -> bool:
    markers = {
        "remark", "备注", "messages", "发消息", "voice call", "语音通话",
        "语音聊天", "video call", "视频通话", "视频聊天",
        "enterprise information", "企业信息", "add alias", "添加备注",
        "添加备注名",
    }
    found: set[str] = set()
    for _depth, _name, value, _role, _bounds in nodes:
        if value in markers:
            found.add(value)
    return len(found) >= 2


def find_profile_identity(profile_window: Node) -> ProfileIdentity | None:
    """Extract nickname and enterprise organization from a verified card."""

    # AT-SPI child enumeration is a D-Bus round trip on the real Qt client.
    # Snapshot the small profile subtree once: the previous implementation
    # walked it once for verification, again for the name, and at least twice
    # for the organization. On a busy client that could turn one card read
    # into a 20-second blocking operation.
    nodes = _profile_snapshot(profile_window)
    if not _is_profile_card_nodes(nodes):
        return None
    root_bounds = nodes[0][4] if nodes else None
    if root_bounds is None:
        return None
    ignored = {
        "more", "更多", "messages", "消息", "voice call", "语音通话",
        "video call", "视频通话", "add alias", "添加备注", "delete", "删除",
    }
    candidates: list[tuple[int, str]] = []
    for depth, name, _normalized_name, role, bounds in nodes:
        if (
            not name
            or len(name) > 64
            or name.casefold() in ignored
            or role not in {"button", "label", "text"}
            or bounds is None
            or bounds.y > root_bounds.y + min(130, root_bounds.height * 0.34)
        ):
            continue
        score = 100 if role == "button" else 70
        score -= depth
        score -= max(0, bounds.y - root_bounds.y) // 8
        candidates.append((score, name))
    name = max(candidates, default=(0, None), key=lambda item: item[0])[1]
    if not name:
        return None

    organization = _profile_value_for_label(nodes, "企业")
    if not organization:
        # Enterprise WeChat contacts also expose a compact @organization
        # label below the nickname. Use it only when the explicit 企业 row is
        # absent; it is never allowed to replace the primary nickname.
        top_limit = root_bounds.y + min(150, root_bounds.height * 0.38)
        top_organizations: list[tuple[int, str]] = []
        for depth, value, _normalized_name, _role, bounds in nodes:
            if (
                value.startswith("@")
                and 1 < len(value) <= 65
                and bounds is not None
                and bounds.y <= top_limit
            ):
                top_organizations.append((bounds.y * 10 + depth, value[1:].strip()))
        if top_organizations:
            organization = min(top_organizations, key=lambda item: item[0])[1]
    return ProfileIdentity(name=name, organization=organization or None)


def find_profile_name(profile_window: Node) -> str | None:
    """Extract the primary nickname only from a verified profile card."""

    identity = find_profile_identity(profile_window)
    return identity.name if identity else None


def _profile_value_for_label(
    nodes: list[ProfileNode],
    label: str,
) -> str | None:
    keys = [
        bounds
        for _depth, value, _normalized_name, _role, bounds in nodes
        if value == label and bounds is not None
    ]
    candidates: list[tuple[int, int, str]] = []
    for key_bounds in keys:
        assert key_bounds is not None
        for depth, value, _normalized_name, role, bounds in nodes:
            if (
                not value
                or value == label
                or bounds is None
                or role not in {"button", "label", "text"}
                or bounds.x <= key_bounds.right
                or abs(bounds.y - key_bounds.y) > max(4, key_bounds.height // 2)
            ):
                continue
            candidates.append((abs(bounds.y - key_bounds.y), bounds.x + depth, value))
    return min(candidates, default=(0, 0, None), key=lambda item: (item[0], item[1]))[2]


def visible_message_nodes(message_list: Node) -> list[Node]:
    result: list[Node] = []
    viewport = message_list.bounds
    for child in message_list.children():
        states = child.states
        if states.intersection({"defunct", "invisible", "offscreen"}):
            continue
        bounds = child.bounds
        if viewport is not None:
            if bounds is None:
                continue
            visible_width = min(bounds.right, viewport.right) - max(bounds.x, viewport.x)
            visible_height = min(bounds.bottom, viewport.bottom) - max(bounds.y, viewport.y)
            # Qt keeps a transient row just above the viewport and may report
            # it as showing even when only its final pixel intersects the
            # message list. Treating that sliver as a message creates a local
            # phantom copy without a time or direction.
            min_visible_height = min(bounds.height, max(4, min(12, bounds.height // 4)))
            if visible_width <= 0 or visible_height < min_visible_height:
                continue
        if _message_likeness(child) >= 15:
            result.append(child)
    return result


def text_values(node: Node, *, max_depth: int = 5) -> list[tuple[str, Node]]:
    values: list[tuple[str, Node]] = []
    seen: set[str] = set()
    for candidate, _depth in walk(node, max_depth=max_depth):
        candidates = [candidate.name, candidate.description]
        for key in ("text", "value", "accessible-name", "label", "title"):
            if candidate.attributes.get(key):
                candidates.append(candidate.attributes[key])
        for value in candidates:
            display_value = _display_clean(value)
            dedupe_key = display_value.casefold()
            if display_value and dedupe_key not in seen:
                seen.add(dedupe_key)
                values.append((display_value, candidate))
    return values


def _message_likeness(node: Node) -> int:
    blob = attr_blob(node)
    score = 0
    if any(value in blob for value in ("chattextitem", "chatbubbleitem", "message_item", "messageitem")):
        score += 100
    if any(value in blob for value in ("chatitemview", "time_item", "system_message")):
        score += 60
    if node.role in {"list item", "article", "paragraph", "section"}:
        score += 15
    if node.name or node.description:
        score += 10
    nested = descendants(node, max_depth=3)
    if any(value.name or value.description for value in nested):
        score += 10
    return score


def _clean(value: str) -> str:
    return _display_clean(value).casefold()


def _display_clean(value: str) -> str:
    return " ".join(str(value or "").replace("\u2005", " ").replace("\xa0", " ").split())


def _has_title_prefix(value: str, title: str) -> bool:
    value_folded = value.casefold()
    title_folded = title.casefold()
    if value_folded == title_folded:
        return True
    if not value_folded.startswith(title_folded):
        return False
    remainder = value[len(title):]
    return bool(remainder) and (
        remainder[0].isspace()
        or remainder.startswith(("(", "（", "[", "【"))
    )


def _is_visible_node(node: Node, root: Node) -> bool:
    bounds = node.bounds
    root_bounds = root.bounds
    if bounds is None or {"defunct", "invisible", "offscreen"} & node.states:
        return False
    if root_bounds is None:
        return True
    return (
        min(bounds.right, root_bounds.right) > max(bounds.x, root_bounds.x)
        and min(bounds.bottom, root_bounds.bottom) > max(bounds.y, root_bounds.y)
    )
