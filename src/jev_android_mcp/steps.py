"""Step parsing, exact target matching, and UI-change settling for android_steps."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .adb import AdbError
from .models import Action, Observation, UiNode
from .screenshot import check_path

MAX_STEPS = 50
MAX_SCROLL_SWIPES = 10
MAX_SWIPES_LIMIT = 100
MAX_CANDIDATES = 40
DEFAULT_WAIT_FOR_SECONDS = 5.0
MAX_WAIT_FOR_SECONDS = 60.0
SETTLE_TIMEOUT_SECONDS = 3.0
SETTLE_POLL_SECONDS = 0.1
SETTLE_QUIET_SECONDS = 0.5
SCROLL_DIRECTIONS = ("up", "down", "left", "right")
MATCH_MODES = ("exact", "prefix", "regex")
FLAG_KEYS = ("checked", "enabled", "selected", "focused", "clickable")
SELECTOR_KEYS = frozenset({"id", "class", *FLAG_KEYS})
# Kinds that name a target on screen, and so take a match mode and selectors.
MATCH_KINDS = frozenset({"tap", "type", "scroll_until", "expect", "expect_absent", "wait_for"})
DEFAULT_WAIT_SECONDS = 2.0
MAX_WAIT_SECONDS = 30.0

# Primary key of a step, mapped to the extra keys that kind accepts.
STEP_KINDS: dict[str, frozenset[str]] = {
    "tap": frozenset({"index", "long", "settle", "wait"}),
    "type": frozenset({"into", "settle", "wait", "submit"}),
    "scroll_until": frozenset({"direction", "max_swipes", "wait"}),
    "back": frozenset({"settle"}),
    "key": frozenset({"settle"}),
    "expect": frozenset({"wait"}),
    "expect_absent": frozenset({"wait"}),
    "wait_for": frozenset({"timeout"}),
    "open_uri": frozenset({"settle"}),
    "screenshot": frozenset(),
}


class StepError(Exception):
    """A step that cannot run or whose check failed; carries the labels to choose from."""

    def __init__(
        self, reason: str, candidates: list[str] | None = None, missing: bool = False
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.candidates = candidates or []
        # True when nothing matched, so waiting for the screen could still help.
        self.missing = missing


@dataclass(frozen=True)
class Sel:
    """What a step looks for: a label, an id, a class, and node state."""

    label: str | None = None
    match: str = "exact"
    id: str | None = None
    cls: str | None = None
    flags: tuple[tuple[str, bool], ...] = ()

    @property
    def plain(self) -> bool:
        """A bare label: matched against actions and visible text."""

        return self.id is None and self.cls is None and not self.flags

    def describe(self) -> str:
        parts = [f'"{self.label}"' if self.label is not None else "a node"]
        if self.id is not None:
            parts.append(f"id={self.id}")
        if self.cls is not None:
            parts.append(f"class={self.cls}")
        parts += [f"{key}={str(value).lower()}" for key, value in self.flags]
        return " ".join(parts[:1]) + (f" with {', '.join(parts[1:])}" if parts[1:] else "")


@dataclass(frozen=True)
class Step:
    kind: str
    value: Any
    index: int | None = None
    long: bool = False
    into: str | None = None
    direction: str = "up"
    max_swipes: int = MAX_SCROLL_SWIPES
    timeout: float = DEFAULT_WAIT_FOR_SECONDS
    settle: float | None = None
    match: str = "exact"
    id: str | None = None
    cls: str | None = None
    flags: tuple[tuple[str, bool], ...] = ()
    wait: float | None = None
    submit: bool = False

    @property
    def sel(self) -> Sel:
        label = self.into if self.kind == "type" else self.value
        label = label.strip() if isinstance(label, str) and label.strip() else None
        return Sel(label, self.match, self.id, self.cls, self.flags)


def parse_steps(raw: list[dict[str, Any]], keys: set[str]) -> list[Step]:
    """Validate every step before any input is sent."""

    if not isinstance(raw, list) or not raw:
        raise ValueError("steps must be a non-empty list")
    if len(raw) > MAX_STEPS:
        raise ValueError(f"steps has at most {MAX_STEPS} entries")
    return [_parse_step(i, step, keys) for i, step in enumerate(raw)]


def _parse_step(i: int, raw: Any, keys: set[str]) -> Step:
    step = _parse_kind(i, raw, keys)
    where = f"step {i}"
    match = raw.get("match", "exact")
    if match != "exact":
        if match not in MATCH_MODES or step.kind not in MATCH_KINDS:
            raise ValueError(f"{where}: match must be one of {', '.join(MATCH_MODES)}")
        if match == "regex":
            try:
                re.compile(step.sel.label or "")
            except re.error as exc:
                raise ValueError(f"{where}: invalid regex: {exc}") from exc
        step = replace(step, match=match)
    updates: dict[str, Any] = {}
    for key, field_name in (("id", "id"), ("class", "cls")):
        if key in raw:
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"{where}: {key} needs a non-empty string")
            updates[field_name] = raw[key].strip()
    flags = []
    for key in FLAG_KEYS:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{where}: {key} must be true or false")
            flags.append((key, raw[key]))
    if flags:
        updates["flags"] = tuple(flags)
    if updates:
        step = replace(step, **updates)
    if step.kind in MATCH_KINDS and step.sel.label is None and step.sel.plain:
        raise ValueError(f"{where}: {step.kind} needs a label, an id, or a class")
    wait = raw.get("wait")
    if wait is not None:
        if (
            isinstance(wait, bool)
            or not isinstance(wait, int | float)
            or not 0 <= wait <= MAX_WAIT_SECONDS
        ):
            raise ValueError(f"{where}: wait must be from 0 to {MAX_WAIT_SECONDS:g} seconds")
        step = replace(step, wait=float(wait))
    settle = raw.get("settle")
    if settle is None:
        return step
    if isinstance(settle, bool) or not isinstance(settle, int | float) or not 0 < settle <= 10:
        raise ValueError(f"{where}: settle must be above 0 and at most 10 seconds")
    return replace(step, settle=float(settle))


def _parse_kind(i: int, raw: Any, keys: set[str]) -> Step:
    where = f"step {i}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    kinds = [kind for kind in STEP_KINDS if kind in raw]
    if len(kinds) != 1:
        raise ValueError(f"{where} needs exactly one of: {', '.join(STEP_KINDS)}")
    kind = kinds[0]
    selectors = SELECTOR_KEYS if kind in MATCH_KINDS else frozenset()
    extra = set(raw) - {kind, "match"} - STEP_KINDS[kind] - selectors
    if extra:
        raise ValueError(f"{where}: {kind} does not take {', '.join(sorted(extra))}")
    value = raw[kind]
    if kind == "back":
        if value is not True:
            raise ValueError(f'{where}: write {{"back": true}}')
        return Step(kind, True)
    if kind in MATCH_KINDS and kind != "type" and value is None:
        value = ""
    if kind in MATCH_KINDS and kind != "type" and value == "" and (
        "id" in raw or "class" in raw
    ):
        pass
    elif not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: {kind} needs a non-empty string")
    if kind == "screenshot":
        try:
            check_path(value)
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
        return Step(kind, value)
    if kind == "key":
        if value != "ENTER" and value not in keys:
            raise ValueError(f"{where}: key must be ENTER or one of {', '.join(sorted(keys))}")
        return Step(kind, value)
    if kind == "type":
        into = raw.get("into")
        if into is None and ("id" in raw or "class" in raw):
            into = ""
        if not isinstance(into, str) or (not into.strip() and not ("id" in raw or "class" in raw)):
            raise ValueError(f'{where}: type needs "into": a field label')
        submit = raw.get("submit", False)
        if not isinstance(submit, bool):
            raise ValueError(f"{where}: submit must be true or false")
        return Step(kind, value, into=into, submit=submit)
    if kind == "tap":
        index = raw.get("index")
        if index is not None and (
            not isinstance(index, int) or isinstance(index, bool) or index < 0
        ):
            raise ValueError(f"{where}: index must be an integer from 0")
        long = raw.get("long", False)
        if not isinstance(long, bool):
            raise ValueError(f"{where}: long must be true or false")
        return Step(kind, value, index=index, long=long)
    if kind == "scroll_until":
        direction = raw.get("direction", "up")
        if direction not in SCROLL_DIRECTIONS:
            raise ValueError(f"{where}: direction must be one of {', '.join(SCROLL_DIRECTIONS)}")
        swipes = raw.get("max_swipes", MAX_SCROLL_SWIPES)
        if (
            isinstance(swipes, bool)
            or not isinstance(swipes, int)
            or not 1 <= swipes <= MAX_SWIPES_LIMIT
        ):
            raise ValueError(f"{where}: max_swipes must be from 1 to {MAX_SWIPES_LIMIT}")
        return Step(kind, value, direction=direction, max_swipes=swipes)
    if kind == "wait_for":
        timeout = raw.get("timeout", DEFAULT_WAIT_FOR_SECONDS)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not 0 < timeout <= MAX_WAIT_FOR_SECONDS
        ):
            raise ValueError(f"{where}: timeout must be above 0 and at most {MAX_WAIT_FOR_SECONDS}")
        return Step(kind, value, timeout=float(timeout))
    return Step(kind, value)


def _same(mode: str, pattern: str, text: str) -> bool:
    if mode == "exact":
        return text == pattern.strip()
    if mode == "prefix":
        return text.startswith(pattern.strip())
    return re.fullmatch(pattern, text) is not None


def _names(node: UiNode | None, action: Action | None = None) -> list[str]:
    names: list[str] = []
    if action is not None:
        names.append(action.label.strip())
    if node is not None and not node.password:
        names += [node.text.strip(), node.content_description.strip()]
    return [name for name in names if name]


def _has_descendant_text(
    observation: Observation, node: UiNode, target: str, match: str
) -> bool:
    prefix = node.path + "/"
    return any(
        other.path.startswith(prefix) and any(_same(match, target, n) for n in _names(other))
        for other in observation.nodes
    )


def visible_labels(observation: Observation) -> list[str]:
    """Return each distinct non-empty text or content description on screen, in order."""

    seen: dict[str, None] = {}
    for node in observation.nodes:
        if node.password:
            continue
        for value in (node.text.strip(), node.content_description.strip()):
            if value:
                seen.setdefault(value, None)
    return list(seen)


def is_visible(observation: Observation, label: str, match: str = "exact") -> bool:
    return any(_same(match, label, text) for text in visible_labels(observation))


def _candidate_labels(
    observation: Observation, operation: str, target: str
) -> list[str]:
    """List the labels a caller can choose from; near matches come first."""

    labels: dict[str, None] = {}
    for action in observation.actions:
        if action.operation == operation and action.label.strip():
            labels.setdefault(action.label.strip(), None)
    needle = target.strip().casefold()
    ordered = sorted(labels, key=lambda label: needle not in label.casefold())
    return ordered[:MAX_CANDIDATES]


def resolve(
    observation: Observation,
    label: str,
    operation: str,
    index: int | None = None,
    match: str = "exact",
) -> tuple[Action, UiNode]:
    """Return the one action of this kind whose label, text, or description fits `label`.

    `match` is "exact", "prefix" (starts with), or "regex" (re.fullmatch).

    No match, or several without an index, raises a StepError listing the choices.
    """

    target = label.strip()
    nodes = {node.id: node for node in observation.nodes}
    matches: list[tuple[Action, UiNode]] = []
    for action in observation.actions:
        if action.operation != operation or action.node_id is None:
            continue
        node = nodes.get(action.node_id)
        if node is not None and (
            any(_same(match, target, name) for name in _names(node, action))
            or _has_descendant_text(observation, node, target, match)
        ):
            matches.append((action, node))
    # A row and the control inside it both match; the innermost is the one meant.
    paths = [node.path for _, node in matches]
    matches = [
        (action, node)
        for action, node in matches
        if not any(other.startswith(node.path + "/") for other in paths)
    ]
    if not matches:
        raise StepError(
            f'no {operation} target with the {match} label "{target}"',
            _candidate_labels(observation, operation, target),
            missing=True,
        )
    if index is not None:
        if index >= len(matches):
            raise StepError(
                f'index {index} is out of range: {len(matches)} targets match '
                f'({match}) "{target}"',
                _describe(matches),
            )
        return matches[index]
    if len(matches) > 1:
        raise StepError(
            f'{len(matches)} targets match ({match}) "{target}"; add "index"',
            _describe(matches),
        )
    return matches[0]


def _describe(matches: list[tuple[Action, UiNode]]) -> list[str]:
    return [
        f"index {i}: {action.label} @ [{node.bounds.left},{node.bounds.top}]"
        f"[{node.bounds.right},{node.bounds.bottom}]"
        for i, (action, node) in enumerate(matches)
    ]


def _node_matches(node: UiNode, sel: Sel) -> bool:
    if sel.id is not None:
        rid = node.resource_id
        if rid != sel.id and rid.partition(":id/")[2] != sel.id:
            return False
    if sel.cls is not None and sel.cls not in (node.class_name, node.class_name.rsplit(".", 1)[-1]):
        return False
    for key, wanted in sel.flags:
        if key == "checked" and not node.checkable:
            return False
        if getattr(node, key) != wanted:
            return False
    return True


def _scope(observation: Observation, sel: Sel) -> list[UiNode]:
    """Return the nodes a labelled selector may point at, in screen order.

    A label names a node, or an action whose label it is. The target may be that
    node or any node in its row: the nearest clickable or checkable ancestor and
    everything under it. So "Incognito mode" reaches the switch beside it.
    """

    nodes = observation.nodes
    by_path = {node.path: node for node in nodes}
    label = sel.label or ""
    roots: list[UiNode] = []
    actions = {a.node_id: a for a in observation.actions if a.node_id and a.operation == "TAP"}
    for node in nodes:
        action = actions.get(node.id)
        if any(_same(sel.match, label, name) for name in _names(node, action)):
            roots.append(node)
    scope: dict[str, UiNode] = {}
    for root in roots:
        row = root
        path = root.path
        while path:
            candidate = by_path.get(path)
            if candidate is not None and (candidate.clickable or candidate.checkable):
                row = candidate
                break
            path = path.rpartition("/")[0]
        scope[root.id] = root
        prefix = row.path + "/"
        for node in nodes:
            if node.id == row.id or node.path.startswith(prefix):
                scope[node.id] = node
    return [node for node in nodes if node.id in scope]


def find_nodes(observation: Observation, sel: Sel) -> list[UiNode]:
    """Return the innermost nodes that satisfy every part of the selector."""

    pool = _scope(observation, sel) if sel.label is not None else list(observation.nodes)
    found = [node for node in pool if _node_matches(node, sel)]
    paths = [node.path for node in found]
    return [n for n in found if not any(p.startswith(n.path + "/") for p in paths)]


def _node_text(node: UiNode) -> str:
    bits = [node.class_name.rsplit(".", 1)[-1]]
    if node.resource_id:
        bits.append(f"id={node.resource_id.partition(':id/')[2] or node.resource_id}")
    if label := (node.text.strip() or node.content_description.strip()):
        bits.append(f"'{label[:40]}'")
    state = [f"{k}={str(getattr(node, k)).lower()}" for k in FLAG_KEYS if k != "clickable"]
    state.append(f"clickable={str(node.clickable).lower()}")
    return " ".join(bits) + f" [{', '.join(state)}]"


def present(observation: Observation, sel: Sel) -> bool:
    if sel.plain:
        return is_visible(observation, sel.label or "", sel.match)
    return bool(find_nodes(observation, sel))


def hint(observation: Observation, sel: Sel) -> list[str]:
    """Return what is on screen near a selector that did not match."""

    if sel.plain:
        return visible_labels(observation)[:MAX_CANDIDATES]
    if sel.label is not None:
        near = _scope(observation, sel)
    else:
        near = [
            n
            for n in observation.nodes
            if (sel.id is not None and sel.id.casefold() in n.resource_id.casefold())
            or (sel.cls is not None and sel.cls.casefold() in n.class_name.casefold())
        ]
    return [_node_text(n) for n in near[:MAX_CANDIDATES]] or visible_labels(observation)[:20]


def _action_for(observation: Observation, node: UiNode, operation: str) -> Action | None:
    by_node = {a.node_id: a for a in observation.actions if a.operation == operation}
    by_path = {n.path: n for n in observation.nodes}
    path = node.path
    while path:
        found = by_path.get(path)
        if found is not None and found.id in by_node:
            return by_node[found.id]
        path = path.rpartition("/")[0]
    prefix = node.path + "/"
    for other in observation.nodes:
        if other.path.startswith(prefix) and other.id in by_node:
            return by_node[other.id]
    return None


def resolve_target(
    observation: Observation, sel: Sel, operation: str, index: int | None = None
) -> tuple[Action, UiNode]:
    """Find the one node a selector names and the action of this kind that reaches it."""

    if sel.plain:
        return resolve(observation, sel.label or "", operation, index, sel.match)
    nodes = find_nodes(observation, sel)
    what = f"{operation} target {sel.describe()} ({sel.match} match)"
    if not nodes:
        raise StepError(f"no {what}", hint(observation, sel), missing=True)
    if index is not None:
        if index >= len(nodes):
            raise StepError(
                f"index {index} is out of range: {len(nodes)} nodes match {sel.describe()}",
                [f"index {i}: {_node_text(n)}" for i, n in enumerate(nodes)],
            )
        nodes = [nodes[index]]
    if len(nodes) > 1:
        raise StepError(
            f'{len(nodes)} nodes match {sel.describe()} ({sel.match} match); add "index"',
            [f"index {i}: {_node_text(n)}" for i, n in enumerate(nodes)],
        )
    action = _action_for(observation, nodes[0], operation)
    if action is None:
        raise StepError(f"the node for {sel.describe()} offers no {operation} action")
    node = next(n for n in observation.nodes if n.id == action.node_id)
    return action, node


def first_action(observation: Observation, operation: str) -> Action | None:
    return next((a for a in observation.actions if a.operation == operation), None)


def settle(
    capture: Callable[[], Observation],
    check: Callable[[Observation], None],
    before: str,
    timeout: float = SETTLE_TIMEOUT_SECONDS,
    poll: float = SETTLE_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Observation, str]:
    """Poll until the hierarchy fingerprint differs from `before` and then holds.

    Returns the last observation and "changed" when two consecutive captures both
    differ from `before` and match each other, "unstable" when it changed but kept
    changing until the timeout, or "unchanged" when it never left `before`. A failed
    capture counts as a poll; `check` runs on every observation and may raise.
    """

    deadline = clock() + timeout
    observation: Observation | None = None
    error: AdbError | None = None
    previous: str | None = None
    while True:
        try:
            current: Observation | None = capture()
        except AdbError as exc:
            error, current = exc, None
        if current is not None:
            check(current)
            observation = current
            fingerprint = current.fingerprint
            if fingerprint != before:
                if previous == fingerprint:
                    return current, "changed"
                previous = fingerprint
            else:
                previous = None
        if clock() >= deadline:
            break
        sleep(poll)
    if observation is None:
        assert error is not None
        raise error
    return observation, "unstable" if observation.fingerprint != before else "unchanged"


def settle_fast(
    probe: Callable[[], str],
    before: str,
    timeout: float = SETTLE_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    quiet: float = SETTLE_QUIET_SECONDS,
) -> tuple[str, str]:
    """Like settle, on cheap probes with no sleep; each probe itself waits for idle.

    Returns the last probe and "changed", "unstable" or "unchanged". A screen that
    still equals `before` after at least three probes spanning `quiet` seconds ends
    as "unchanged" without waiting out the timeout.
    """

    started = clock()
    deadline = started + timeout
    previous: str | None = None
    same_since: float | None = None
    same_count = 0
    while True:
        current = probe()
        now = clock()
        if current != before:
            same_since, same_count = None, 0
            if previous == current:
                return current, "changed"
            previous = current
        else:
            previous = None
            if same_since is None:
                same_since = now
            same_count += 1
            if same_count >= 3 and now - same_since >= quiet:
                return current, "unchanged"
        if now >= deadline:
            return current, "unstable" if current != before else "unchanged"
