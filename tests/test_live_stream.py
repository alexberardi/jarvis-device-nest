"""get_live_stream / extend_live_stream against a fake SDM API (no network)."""

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from jarvis_command_sdk import DiscoveredDevice

import device_families.nest.protocol as nest

CLOUD_ID = "enterprises/p1/devices/d1"


class FakeStorage:
    def __init__(self, **secrets):
        self.secrets = secrets

    def get_secret(self, key):
        return self.secrets.get(key)


def _camera():
    return DiscoveredDevice(
        name="Front Door", domain="camera", manufacturer="Google", model="Nest Doorbell",
        protocol="nest", entity_id="camera.front_door", cloud_id=CLOUD_ID,
    )


@pytest.fixture
def sdm(monkeypatch):
    """Routes httpx to a handler; returns the list of (url, body) the package sent."""
    sent = []
    answers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((str(request.url), body, request.headers.get("authorization")))
        status, payload = answers[body["command"].rsplit(".", 1)[-1]]
        return httpx.Response(status, json=payload)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(nest, "_storage", FakeStorage(NEST_CAMERA_SUPPORT="on", NEST_ACCESS_TOKEN="at"))
    return sent, answers


def test_generates_an_rtsps_stream_with_only_the_stream_token(sdm):
    sent, answers = sdm
    answers["GenerateRtspStream"] = (200, {"results": {
        "streamUrls": {"rtspUrl": "rtsps://stream.example/sdm?auth=streamtok"},
        "streamExtensionToken": "ext1", "streamToken": "streamtok", "expiresAt": "2026-12-01T01:05:00.000Z",
    }})
    s = asyncio.run(nest.NestProtocol().get_live_stream(_camera()))
    assert s.url == "rtsps://stream.example/sdm?auth=streamtok"
    assert s.expires_at == datetime(2026, 12, 1, 1, 5, tzinfo=timezone.utc)
    assert s.extension == {"token": "ext1", "url": s.url}
    url, body, auth = sent[0]
    assert url.endswith(f"/{CLOUD_ID}:executeCommand") and auth == "Bearer at" and body["params"] == {}


def test_extend_keeps_the_url_and_moves_the_expiry(sdm):
    sent, answers = sdm
    answers["ExtendRtspStream"] = (200, {"results": {
        "streamExtensionToken": "ext2", "streamToken": "tok2", "expiresAt": "2026-12-01T01:10:00Z",
    }})
    s = asyncio.run(nest.NestProtocol().extend_live_stream(_camera(), {"token": "ext1", "url": "rtsps://u"}))
    assert s.url == "rtsps://u" and s.extension == {"token": "ext2", "url": "rtsps://u"}
    assert s.expires_at == datetime(2026, 12, 1, 1, 10, tzinfo=timezone.utc)
    assert sent[0][1]["params"] == {"streamExtensionToken": "ext1"}


def test_webrtc_only_device_and_api_errors_give_none(sdm):
    _, answers = sdm
    answers["GenerateRtspStream"] = (400, {"error": {"message": "RTSP not supported"}})
    assert asyncio.run(nest.NestProtocol().get_live_stream(_camera())) is None
    answers["ExtendRtspStream"] = (401, {})
    assert asyncio.run(nest.NestProtocol().extend_live_stream(_camera(), {"token": "e", "url": "rtsps://u"})) is None


def test_off_without_camera_support_or_token(sdm, monkeypatch):
    sent, _ = sdm
    monkeypatch.setattr(nest, "_storage", FakeStorage(NEST_CAMERA_SUPPORT="off", NEST_ACCESS_TOKEN="at"))
    assert asyncio.run(nest.NestProtocol().get_live_stream(_camera())) is None
    monkeypatch.setattr(nest, "_storage", FakeStorage(NEST_CAMERA_SUPPORT="on"))
    assert asyncio.run(nest.NestProtocol().get_live_stream(_camera())) is None
    assert asyncio.run(nest.NestProtocol().extend_live_stream(_camera(), {})) is None
    assert sent == []


def test_generates_a_webrtc_stream_from_the_offer(sdm):
    sent, answers = sdm
    answers["GenerateWebRtcStream"] = (200, {"results": {
        "answerSdp": "v=0 answer", "expiresAt": "2026-12-01T01:05:00Z", "mediaSessionId": "ms1"}})
    s = asyncio.run(nest.NestProtocol().get_webrtc_stream(_camera(), "v=0 offer"))
    assert s.answer_sdp == "v=0 answer" and s.extension == {"media_session_id": "ms1"}
    assert s.expires_at == datetime(2026, 12, 1, 1, 5, tzinfo=timezone.utc)
    assert sent[0][1]["params"] == {"offerSdp": "v=0 offer"}


def test_extends_a_webrtc_stream(sdm):
    sent, answers = sdm
    answers["ExtendWebRtcStream"] = (200, {"results": {"expiresAt": "2026-12-01T01:10:00Z", "mediaSessionId": "ms2"}})
    s = asyncio.run(nest.NestProtocol().extend_webrtc_stream(_camera(), {"media_session_id": "ms1"}))
    assert s.answer_sdp == "" and s.extension == {"media_session_id": "ms2"}
    assert sent[0][1]["params"] == {"mediaSessionId": "ms1"}
    answers["ExtendWebRtcStream"] = (404, {})
    assert asyncio.run(nest.NestProtocol().extend_webrtc_stream(_camera(), {"media_session_id": "ms1"})) is None


def test_webrtc_off_without_camera_support_or_offer(sdm, monkeypatch):
    sent, _ = sdm
    assert asyncio.run(nest.NestProtocol().get_webrtc_stream(_camera(), "")) is None
    monkeypatch.setattr(nest, "_storage", FakeStorage(NEST_CAMERA_SUPPORT="off", NEST_ACCESS_TOKEN="at"))
    assert asyncio.run(nest.NestProtocol().get_webrtc_stream(_camera(), "v=0")) is None
    assert asyncio.run(nest.NestProtocol().extend_webrtc_stream(_camera(), {})) is None
    assert sent == []
