"""
Request body size limit.

Nothing bounded a request body before FastAPI parsed it: a multi-gigabyte
POST was read into memory by whichever worker received it. The largest
legitimate bodies are the base64 uploads of POST /v1/query (image, at most
5.3 million characters) and POST /v1/transcribe (audio, 2.8 million), so the
default of 8 MB leaves room above them.

- A declared Content-Length over the limit is refused with 413 before a byte
  of the body is read.
- Without a usable Content-Length (chunked upload), the body is counted as it
  streams and the request is cut off at the limit: nothing is buffered here.

Environment:
    MAX_REQUEST_BODY_BYTES   limit in bytes (default 8388608)
"""

import json
import os

DEFAULT_MAX_BODY_BYTES = 8 * 1024 * 1024


def max_body_bytes() -> int:
    try:
        value = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(DEFAULT_MAX_BODY_BYTES)))
    except ValueError:
        return DEFAULT_MAX_BODY_BYTES
    return value if value > 0 else DEFAULT_MAX_BODY_BYTES


class BodySizeLimitMiddleware:
    """Pure ASGI middleware (no request buffering, streaming responses untouched)."""

    def __init__(self, app, max_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes or max_body_bytes()

    @staticmethod
    async def _reject(send, limit: int) -> None:
        body = json.dumps({"detail": f"Request body too large (limit: {limit} bytes)."}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.max_bytes
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await self._reject(send, limit)
                    return
            except ValueError:
                pass  # unreadable length: fall back to counting the stream

        received = 0
        too_large = False
        started = False  # the application's own response has begun
        rejected = False  # the 413 has been sent

        async def counting_receive():
            nonlocal received, too_large
            if too_large:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    # Stop feeding the application: it sees a client that went
                    # away, and whatever it answers is replaced by the 413.
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal started, rejected
            if not too_large:
                if message["type"] == "http.response.start":
                    started = True
                await send(message)
                return
            # Past the limit: answer 413 once, unless a response had already
            # begun (it cannot be replaced), and drop everything else.
            if not started and not rejected:
                rejected = True
                await self._reject(send, limit)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            # Reading the cut-off body usually ends in a "client disconnected"
            # error inside the application: that is our doing, not a 500.
            if not too_large:
                raise
        if too_large and not started and not rejected:
            await self._reject(send, limit)
