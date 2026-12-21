"""Dead endpoints for the chaos scenarios (P9-07): a dependency made unreachable at the socket.

- refused: nothing listens on the port. Connecting fails at once (ECONNREFUSED), like a stopped
  container.
- blackhole: a socket that accepts connections into its backlog and never answers, like a
  hung server or a network partition. Only a client timeout ends the wait.

Both are local sockets on 127.0.0.1: no network, no real provider.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager

FAILURES = ["refused", "blackhole"]


@contextmanager
def dead_endpoint(kind: str) -> Iterator[tuple[str, int]]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    if kind == "refused":
        sock.close()
        yield "127.0.0.1", port
        return
    sock.listen(64)
    try:
        yield "127.0.0.1", port
    finally:
        sock.close()
