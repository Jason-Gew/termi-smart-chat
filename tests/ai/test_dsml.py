import asyncio
import json

from termi_smart_chat.ai.dsml import DsmlStream
from termi_smart_chat.ai.transport import _STREAM_END, _STREAM_IDLE, read_stream_item

BAR = "\uFF5C"
QUERY = "下周 财经日历 非农 12月4日 2026 美联储 静默期"


def _tag(bars: str, space: str, name: str, body: str, attrs: str = "") -> str:
    return f"<{bars}DSML{bars}{space}{name}{attrs}>{body}</{bars}DSML{bars}{space}{name}>"


def dsml_call(*, bars: str = BAR, space: str = " ", query: str = QUERY, kind: str = "calls") -> str:
    parameter = _tag(bars, space, "parameter", query, ' name="query" string="true"')
    invoke = _tag(bars, space, "invoke", parameter, ' name="web_search"')
    return _tag(bars, space, kind, invoke)


def _visible(text: str, chunks: int = 1) -> tuple[str, DsmlStream]:
    stream = DsmlStream()
    if chunks == 1:
        shown = stream.push(text) + stream.flush()
    else:
        shown = "".join(stream.push(text[i:i + chunks]) for i in range(0, len(text), chunks)) + stream.flush()
    return shown, stream


def test_v41_double_bar_call_is_recovered_and_not_shown():
    # The shape observed on the first DeepSeek V4 Flash turn: doubled bars and a space before the tag.
    text = (
        f"<{BAR}{BAR}DSML{BAR}{BAR} calls> "
        f"<{BAR}{BAR}DSML{BAR}{BAR} invoke name=\"web_search\"> "
        f"<{BAR}{BAR}DSML{BAR}{BAR} parameter name=\"query\" string=\"true\">{QUERY}"
        f"</{BAR}{BAR}DSML{BAR}{BAR} parameter> "
        f"</{BAR}{BAR}DSML{BAR}{BAR} invoke> "
        f"</{BAR}{BAR}DSML{BAR}{BAR} calls>"
    )
    shown, stream = _visible(text, chunks=1)
    assert shown == ""
    assert stream.calls == [("web_search", json.dumps({"query": QUERY}, ensure_ascii=False))]
    leaked = []
    stream = DsmlStream()
    for char in text:
        piece = stream.push(char)
        assert "DSML" not in piece and BAR not in piece
        leaked.append(piece)
    tail = stream.flush()
    assert "DSML" not in tail and BAR not in tail
    assert "".join(leaked) + tail == ""
    assert len(stream.calls) == 1


def test_v4_and_v41_dialects_and_split_chunks():
    samples = [
        dsml_call(bars=BAR, space="", kind="tool_calls"),
        dsml_call(bars=BAR, space=" ", kind="calls"),
        dsml_call(bars=BAR * 2, space=" ", kind="calls"),
        dsml_call(bars="|", space=" ", kind="function_calls"),
    ]
    for sample in samples:
        shown, stream = _visible("先查一下。\n" + sample + "\n后记", chunks=3)
        assert "DSML" not in shown and BAR not in shown
        assert shown == "先查一下。\n\n后记"
        assert json.loads(stream.calls[0][1]) == {"query": QUERY}


def test_string_false_bare_json_and_plain_text_stay_intact():
    bars = BAR
    text = (
        f"<{bars}DSML{bars}invoke name=\"lookup\">"
        f"<{bars}DSML{bars}parameter name=\"query\" string=\"true\">gold</{bars}DSML{bars}parameter>"
        f"<{bars}DSML{bars}parameter name=\"limit\" string=\"false\">3</{bars}DSML{bars}parameter>"
        f"</{bars}DSML{bars}invoke>"
    )
    shown, stream = _visible(text)
    assert shown == ""
    assert json.loads(stream.calls[0][1]) == {"query": "gold", "limit": 3}

    bare = f'<{bars}DSML{bars}invoke name="web_search">{json.dumps({"query": "gold"})}</{bars}DSML{bars}invoke>'
    shown, stream = _visible("see " + bare)
    assert shown == "see "
    assert json.loads(stream.calls[0][1]) == {"query": "gold"}

    prose = "a < b and <https://example.com/a> costs < 5"
    shown, stream = _visible(prose)
    assert shown == prose and not stream.calls and not stream.removed_markup


def test_truncated_markup_is_dropped_without_a_call():
    broken = f"note <{BAR}DSML{BAR} calls><{BAR}DSML{BAR} invoke name=\"web_search\">"
    shown, stream = _visible(broken)
    assert shown == "note "
    assert stream.calls == [] and stream.removed_markup

    closer = f"Task done.\n\n</{BAR}DSML{BAR} calls>"
    shown, stream = _visible(closer)
    assert shown == "Task done.\n\n"
    assert stream.calls == [] and stream.removed_markup


async def test_read_stream_item_returns_end_and_idle():
    async def values():
        yield "a"
        yield "b"

    iterator = values()
    assert await read_stream_item(iterator, None) == "a"
    assert await read_stream_item(iterator, 0.05) == "b"
    assert await read_stream_item(iterator, 0.05) is _STREAM_END

    async def stall():
        yield "a"
        await asyncio.sleep(10)

    iterator = stall()
    assert await read_stream_item(iterator, None) == "a"
    assert await read_stream_item(iterator, 0.05) is _STREAM_IDLE
