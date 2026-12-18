"""The bot token goes only to files.slack.com, with no redirects and a size
cap.

A file's download URL comes from the event. The gateway sent the bot token
to whatever host it named, followed redirects with the token, and read any
size into memory.
"""

from __future__ import annotations

from typing import Any

import pytest

import bridge.gateway.platforms.slack as slack_mod
from bridge.gateway.config import SlackConfig
from bridge.gateway.platforms.slack import SlackAdapter, _is_slack_file_url


def test_only_https_files_slack_com_gets_the_token():
    assert _is_slack_file_url("https://files.slack.com/files-pri/T1-F1/download/a.png")
    for url in (
        "http://files.slack.com/files-pri/T1-F1/a.png",
        "https://files.slack.com.evil.example/a.png",
        "https://evil.example/files.slack.com/a.png",
        "https://user:pw@files.slack.com/a.png",
        "https://files.slack.com:8443/a.png",
    ):
        assert not _is_slack_file_url(url), url


class _Content:
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def iter_chunked(self, n: int):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]


class _Resp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status, self.content, self.content_length = status, _Content(body), None

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None


class _Session:
    def __init__(self, resp: _Resp, calls: list[dict[str, Any]]) -> None:
        self.resp, self.calls = resp, calls

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    def get(self, url: str, **kw: Any) -> _Resp:
        self.calls.append({"url": url, **kw})
        return self.resp


@pytest.fixture
def fake_http(monkeypatch):
    calls: list[dict[str, Any]] = []
    state = {"resp": _Resp(b"hello")}
    monkeypatch.setattr(
        slack_mod.aiohttp, "ClientSession", lambda *a, **k: _Session(state["resp"], calls),
    )
    return calls, state


async def test_a_file_elsewhere_is_not_fetched_and_a_slack_file_never_follows_redirects(fake_http):
    calls, _state = fake_http
    adapter = SlackAdapter(slack_config=SlackConfig())
    evil = {"id": "F1", "name": "a.txt", "url_private": "https://evil.example/a.txt"}
    assert await adapter._download_file(evil, "xoxb-test") is None
    assert calls == []
    good = {"id": "F2", "name": "a.txt", "url_private": "https://files.slack.com/files-pri/T1-F2/a.txt"}
    assert await adapter._download_file(good, "xoxb-test") is not None
    assert calls[0]["allow_redirects"] is False


async def test_a_file_over_the_cap_is_not_kept(fake_http, monkeypatch):
    _calls, state = fake_http
    monkeypatch.setattr(slack_mod, "_MAX_DOWNLOAD_BYTES", 10)
    state["resp"] = _Resp(b"x" * 11)
    adapter = SlackAdapter(slack_config=SlackConfig())
    big = {"id": "F3", "name": "b.txt", "url_private": "https://files.slack.com/files-pri/T1-F3/b.txt"}
    assert await adapter._download_file(big, "xoxb-test") is None
    assert await adapter._download_file({**big, "size": 11}, "xoxb-test") is None
