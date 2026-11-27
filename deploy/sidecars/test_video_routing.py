"""The transcode endpoint is reachable with a query string.

``BaseHTTPRequestHandler.path`` keeps the query string, so routing on
``self.path`` directly makes ``/transcode-voice?format=mp3`` miss the
``/transcode-voice`` branch and fall through to 404. The api then logs
"voice transcode returned 404" and sends the recording unconverted — the
symptom is a voice note that plays on one platform and not another, which is
hard to trace back to a URL comparison.

These tests speak HTTP to a real server rather than calling the handler's
methods, because the mistake was in the routing and calling a method directly
would skip it.
"""

from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from video_server import Handler


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(port: int, path: str, body: bytes):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", path, body=body,
                     headers={"Content-Type": "application/octet-stream"})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _get(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_health_answers(server):
    status, _ = _get(server, "/health")
    assert status == 200


def test_the_voice_endpoint_is_found_without_a_query_string(server):
    status, _ = _post(server, "/transcode-voice", b"not-audio")
    # 200 with a refusal body: the endpoint ran, it just could not convert.
    assert status == 200


def test_the_voice_endpoint_is_found_with_a_format_parameter(server):
    """The regression: ?format=mp3 used to be a 404."""
    status, _ = _post(server, "/transcode-voice?format=mp3", b"not-audio")
    assert status == 200, status


def test_an_unknown_path_is_still_a_404(server):
    status, _ = _post(server, "/nope", b"x")
    assert status == 404


def test_an_empty_body_is_refused(server):
    status, _ = _post(server, "/transcode-voice?format=mp3", b"")
    assert status == 400
