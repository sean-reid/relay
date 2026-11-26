import json
from collections.abc import Mapping

from relay_gateway.stream import StreamObserver
from relay_gateway.usage import final_stream_usage


def _frame(event: Mapping[str, object]) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()


START = {
    "type": "message_start",
    "message": {"id": "msg_1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 7}},
}
DELTA = {"type": "message_delta", "usage": {"input_tokens": 7, "output_tokens": 30}}
STOP = {"type": "message_stop"}
NOISE = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "message_stop"}}


def test_events_are_found_however_the_bytes_are_split() -> None:
    wire = b"".join(_frame(event) for event in (START, NOISE, DELTA, STOP))
    for size in (1, 7, 64, len(wire)):
        observer = StreamObserver()
        for offset in range(0, len(wire), size):
            observer.feed(wire[offset : offset + size])
        assert [event["type"] for event in observer.events] == [
            "message_start",
            "message_delta",
            "message_stop",
        ]
        assert observer.stopped
        assert observer.message["id"] == "msg_1"
        usage = final_stream_usage(observer.events)
        assert usage is not None
        assert usage.output_tokens == 30


def test_text_that_mentions_message_stop_does_not_end_the_stream() -> None:
    observer = StreamObserver()
    observer.feed(_frame(START) + _frame(NOISE))
    assert not observer.stopped
    assert final_stream_usage(observer.events) is None


def test_crlf_frames_and_string_chunks_are_read() -> None:
    observer = StreamObserver()
    observer.feed((_frame(START) + _frame(DELTA) + _frame(STOP)).replace(b"\n", b"\r\n").decode())
    assert observer.stopped
