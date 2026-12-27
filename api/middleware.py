"""Assign HTTP correlation IDs and bound request bodies before parsing."""

import json
import re
import logging
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from application.events import log_event

from .errors import error_response

MAX_BODY_BYTES = 65536


class CorrelationMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation_id = uuid4().hex
        state = scope.setdefault("state", {})
        state["correlation_id"] = correlation_id
        status = None
        error_type = None

        async def send_with_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Correlation-ID"] = correlation_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as exc:
            error_type = type(exc).__name__
            if status is not None:
                raise
            response = error_response(500, "internal_error", "Internal server error.")
            await response(scope, receive, send_with_id)
        finally:
            failed = error_type is not None or (status is not None and status >= 500)
            log_event(
                "http_request",
                level=logging.ERROR if failed else logging.INFO,
                correlation_id=correlation_id,
                operation=state.get("operation"),
                job_id=state.get("job_id"),
                status=status,
                error_type=error_type,
            )


def reject_nonfinite_number(value):
    raise ValueError("JSON numbers must be finite")


class RequestBodyMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or (
            scope["path"] != "/jobs" and not re.fullmatch(r"/proposals/[^/]+/decision", scope["path"])
        ):
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                response = error_response(413, "payload_too_large", "Request body must not exceed 65536 bytes.", [
                    {"field": "request_body", "issue": "Maximum size is 65536 bytes."}
                ])
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        headers = {key.lower(): value for key, value in scope["headers"]}
        media_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if media_type != b"application/json":
            response = error_response(415, "unsupported_media_type", "Content-Type must be application/json.", [
                {"field": "Content-Type", "issue": "Unsupported media type."}
            ])
            await response(scope, receive, send)
            return
        try:
            # Python's default decoder accepts NaN/Infinity, which are not JSON.
            json.loads(body, parse_constant=reject_nonfinite_number)
        except (ValueError, UnicodeDecodeError, RecursionError):
            response = error_response(400, "invalid_json", "Request body is not valid JSON.")
            await response(scope, receive, send)
            return
        delivered = False

        async def replay_body():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay_body, send)
