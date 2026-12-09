"""Idempotent evidence publication and bounded DNS retries for an already frozen study."""

from contextlib import contextmanager
from hashlib import sha256
import socket
from threading import Lock
from time import monotonic, sleep
from urllib.error import URLError

from m3_agent import Replay
from study_transport import StudyBailian


_writers = [Lock() for _ in range(32)]


def publish(original, path, data):
    if path.parent.name != "objects":
        return original(path, data)
    if sha256(data).hexdigest() != path.name:
        raise ValueError("The incoming evidence bytes differ from their identity.")
    with _writers[int(path.name[:2], 16) % len(_writers)]:
        if path.exists():
            if path.read_bytes() != data:
                raise ValueError("Immutable evidence cache conflict.")
            return
        return original(path, data)


def resolve_then_request(request, provider, payload, timeout):
    end = monotonic() + timeout
    for attempt in range(4):
        try:
            return request(provider, payload, max(0.1, end - monotonic()))
        except URLError as error:
            if not isinstance(error.reason, socket.gaierror):
                raise
            pause = 2**attempt
            if attempt == 3 or monotonic() + pause + 0.1 >= end:
                # No connection or model response exists after an address-lookup failure.
                raise ConnectionError("Provider name resolution was unavailable.") from error
            sleep(pause)


@contextmanager
def stable_io():
    # The experiment's frozen modules hold direct references to these two classes.
    # Adapt only their IO boundaries. The prompt, tools, returned data, ranks and ledger stay versioned.
    original_write = Replay.write
    original_request = StudyBailian.request
    try:
        Replay.write = staticmethod(lambda path, data: publish(original_write, path, data))
        StudyBailian.request = lambda provider, payload, timeout: resolve_then_request(
            original_request, provider, payload, timeout
        )
        yield
    finally:
        Replay.write = staticmethod(original_write)
        StudyBailian.request = original_request
