"""An HTTP client that sends a change at most once.

`httplib2` repeats a request by itself when the connection closes before an answer arrives,
whatever the method and however many retries were asked for. For a read that is useful. For
`messages.send` it is a second email, reported as one success (#63).
"""
from __future__ import annotations

from typing import Any

import httplib2
from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC

_READS = frozenset({"GET", "HEAD"})


class _Once:
    """A connection that refuses to send, or to reconnect in order to send, a second time."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._sent = False

    def _refuse_after_sending(self) -> None:
        if self._sent:
            raise ConnectionResetError("the connection closed before an answer arrived")

    def connect(self) -> None:
        # httplib2 always calls this before the first send, so a failure to connect is never
        # mistaken for a failure to send.
        self._refuse_after_sending()
        self._conn.connect()

    def request(self, *args: Any, **kwargs: Any) -> None:
        self._refuse_after_sending()
        self._sent = True
        self._conn.request(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class SendOnceHttp(httplib2.Http):
    def __init__(self) -> None:
        super().__init__(timeout=DEFAULT_HTTP_TIMEOUT_SEC)
        # These APIs don't redirect. Following one after a change would let a failure of the
        # second request be reported as a failure of the first.
        self.follow_redirects = False

    def _conn_request(self, conn: Any, request_uri: str, method: str, body: Any,
                      headers: Any) -> Any:
        if method not in _READS:
            # Start fresh, so an idle connection Google has dropped can't be the reason a
            # change ends with "not known whether this was done".
            conn.close()
            conn = _Once(conn)
        return super()._conn_request(conn, request_uri, method, body, headers)
