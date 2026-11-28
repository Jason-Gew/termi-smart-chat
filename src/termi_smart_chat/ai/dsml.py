"""Recover DeepSeek tool calls that leaked into assistant text.

V4 writes ``<｜DSML｜tool_calls>`` and V4.1 writes ``<｜DSML｜ calls>`` (a space before
the tag). Some responses double the fullwidth bar. When that markup arrives in
``delta.content`` with ``finish_reason`` of ``stop`` — or the stream simply stalls —
the client treats it as the final answer, so ``web_search`` never runs until the
user sends another message.
"""
import json
import re

# U+FF5C FULLWIDTH VERTICAL LINE, as emitted by the DeepSeek tokenizer, plus ASCII "|".
_BAR = "[|\uFF5C]"
_HEAD = rf"{_BAR}+\s*DSML\s*{_BAR}+"
_HEAD_SEARCH = re.compile(rf"</?{_HEAD}")
_WRAPPER = re.compile(
    rf"<{_HEAD}\s*(?P<kind>tool_calls|function_calls|calls)\s*>"
    rf"(?P<body>.*?)"
    rf"</{_HEAD}\s*(?P=kind)\s*>",
    re.DOTALL,
)
_INVOKE = re.compile(
    rf"<{_HEAD}\s*invoke\s+name=\"(?P<name>[^\"]+)\"\s*>"
    rf"(?P<body>.*?)"
    rf"</{_HEAD}\s*invoke\s*>",
    re.DOTALL,
)
_PARAM = re.compile(
    rf"<{_HEAD}\s*parameter\s+name=\"(?P<name>[^\"]+)\""
    rf"(?:\s+string=\"(?P<string>true|false)\")?\s*>"
    rf"(?P<value>.*?)"
    rf"</{_HEAD}\s*parameter\s*>",
    re.DOTALL,
)


class DsmlStream:
    """Hide DSML protocol text and collect complete tool calls as they stream in."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.removed_markup = False
        self._buf = ""

    @property
    def pending(self) -> bool:
        return bool(self._buf)

    def push(self, text: str) -> str:
        self._buf += text
        return self._drain(final=False)

    def flush(self) -> str:
        return self._drain(final=True)

    def _drain(self, final: bool) -> str:
        pieces: list[str] = []
        # Only a finished wrapper is a call mid-stream. A lone invoke waits until flush so the
        # text between its tags (and the wrapper that may still be open) is not shown.
        while True:
            taken = self._take_call(orphans=final)
            if taken is None:
                break
            prose, calls = taken
            self.removed_markup = True
            self.calls.extend(calls)
            pieces.append(prose)
        if final:
            cleaned, removed = _strip_residual(self._buf)
            if removed:
                self.removed_markup = True
            pieces.append(cleaned)
            self._buf = ""
        else:
            cut = _hold_from(self._buf)
            pieces.append(self._buf[:cut])
            self._buf = self._buf[cut:]
        return "".join(pieces)

    def _take_call(self, orphans: bool) -> tuple[str, list[tuple[str, str]]] | None:
        wrapper = _WRAPPER.search(self._buf)
        invoke = _INVOKE.search(self._buf) if orphans else None
        if wrapper and (invoke is None or wrapper.start() <= invoke.start()):
            prose = self._buf[:wrapper.start()]
            calls = _calls_in(wrapper.group("body"))
            self._buf = self._buf[wrapper.end():]
            return prose, calls
        if invoke is None:
            return None
        prefix = self._buf[:invoke.start()]
        head = _markup_start(prefix)
        prose = prefix if head is None else prefix[:head]
        call = _call_from(invoke.group("name"), invoke.group("body"))
        self._buf = self._buf[invoke.end():]
        return prose, [call] if call is not None else []


def _calls_in(body: str) -> list[tuple[str, str]]:
    calls = []
    for invoke in _INVOKE.finditer(body):
        call = _call_from(invoke.group("name"), invoke.group("body"))
        if call is not None:
            calls.append(call)
    return calls


def _call_from(name: str, body: str) -> tuple[str, str] | None:
    if not name:
        return None
    arguments = _arguments(body)
    if arguments is None:
        return None
    return name, arguments


def _arguments(body: str) -> str | None:
    params = list(_PARAM.finditer(body))
    if params:
        values: dict = {}
        for param in params:
            key = param.group("name")
            if key in values:
                return None
            flag = param.group("string")
            raw = param.group("value")
            if flag == "false":
                try:
                    values[key] = json.loads(raw.strip())
                except json.JSONDecodeError:
                    return None
            else:
                values[key] = raw
        return json.dumps(values, ensure_ascii=False) if values else None
    raw = body.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return json.dumps(parsed, ensure_ascii=False)


def _hold_from(text: str) -> int:
    """Index from which ``text`` must stay buffered because a DSML tag may still grow."""
    start = _markup_start(text)
    if start is not None:
        return start
    search = 0
    while True:
        index = text.find("<", search)
        if index < 0:
            return len(text)
        if _is_partial(text[index:]):
            return index
        search = index + 1


_TAG = re.compile(rf"</?{_HEAD}[^>]*>")


def _strip_residual(text: str) -> tuple[str, bool]:
    """Remove leftover DSML tags. Keep prose on either side; drop an unfinished tail."""
    cleaned, count = _TAG.subn("", text)
    search = 0
    while True:
        index = cleaned.find("<", search)
        if index < 0:
            return cleaned, count > 0
        fragment = cleaned[index:]
        if _is_partial(fragment) and any(char in "|\uFF5C" for char in fragment):
            return cleaned[:index], True
        search = index + 1


def _markup_start(text: str) -> int | None:
    match = _HEAD_SEARCH.search(text)
    return None if match is None else match.start()


def _is_partial(fragment: str) -> bool:
    """True when ``fragment`` is a not-yet-complete ``<｜DSML｜`` / ``</｜DSML｜`` head."""
    if not fragment.startswith("<") or ">" in fragment:
        return False
    pos = 1
    if pos < len(fragment) and fragment[pos] == "/":
        pos += 1
    if pos >= len(fragment):
        return True
    if fragment[pos] not in "|\uFF5C":
        return False
    while pos < len(fragment) and fragment[pos] in "|\uFF5C":
        pos += 1
    if pos >= len(fragment):
        return True
    while pos < len(fragment) and fragment[pos] == " ":
        pos += 1
    for char in "DSML":
        if pos >= len(fragment):
            return True
        if fragment[pos] != char:
            return False
        pos += 1
    if pos >= len(fragment):
        return True
    while pos < len(fragment) and fragment[pos] == " ":
        pos += 1
    if pos >= len(fragment):
        return True
    if fragment[pos] not in "|\uFF5C":
        return False
    return ">" not in fragment
