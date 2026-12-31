"""The fake Docker daemon of the Docker proof announces the close of every answer it gives.

The proxy relays one request on each connection and then closes it. A client that is not told ``Connection: close``
sends its next request on a connection that is about to end and reads a reset, and the Docker CLI does not retry a
pull. dockerd announces the close when it is asked for it, so the fake daemon of ``test_agent_docker.py`` has to do the
same. These tests start no process and need no Docker daemon.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from test_integration.conftest import isolated_state_home
from test_integration.test_agent_docker import a_fake_daemon

CLIENT_TIMEOUT_SECONDS = 5
REQUESTS = {
    "get": b"GET /_ping HTTP/1.1\r\nHost: docker\r\n\r\n",
    "head": b"HEAD /_ping HTTP/1.1\r\nHost: docker\r\n\r\n",
    "post": b"POST /images/create?fromImage=x&tag=1 HTTP/1.1\r\nHost: docker\r\nContent-Length: 0\r\n\r\n",
}


def _everything_the_daemon_says(socket_file: Path, request: bytes) -> bytes:
    """Send *request* on a new connection and read until the daemon ends it; a daemon that does not end it fails."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(CLIENT_TIMEOUT_SECONDS)
        client.connect(str(socket_file))
        client.sendall(request)
        received = b""
        try:
            while chunk := client.recv(65536):
                received += chunk
        except TimeoutError:
            pytest.fail("the daemon did not end the connection after its answer; it must send Connection: close")
    return received


@pytest.mark.unit
class TestTheFakeDaemonAnnouncesTheCloseOfEveryAnswer:
    @pytest.mark.parametrize("request_bytes", REQUESTS.values(), ids=list(REQUESTS))
    def test_the_answer_says_connection_close_and_the_daemon_ends_the_connection(self, request_bytes: bytes) -> None:
        socket_file = isolated_state_home() / "d.sock"
        with a_fake_daemon(socket_file):
            said = _everything_the_daemon_says(socket_file, request_bytes)

        head = said.partition(b"\r\n\r\n")[0].decode("latin-1").lower().split("\r\n")
        assert head[0].startswith("http/1.1 200")
        assert "connection: close" in head
