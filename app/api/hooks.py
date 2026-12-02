"""NetBox's webhook, called by the event rules on fabric changes (docs/06-drift-and-approvals.md).

NetBox signs each call with the webhook's secret: X-Hook-Signature is the hex HMAC-SHA512 of the body. A call only
queues a reconcile of the whole fabric, `netbox_debounce_seconds` from now, which the changes that follow join. The
body isn't otherwise read. sharpwire only reads NetBox, so nothing it does can call this.
"""

import hashlib
import hmac

from fastapi import APIRouter, Header, Request

from app.api._deps import Session, SettingsDep
from app.errors import AppHTTPException
from app.jobs import queue

router = APIRouter(prefix="/hooks", tags=["hooks"])

MAX_BODY = 1024 * 1024


@router.post("/netbox", status_code=202)
async def netbox_changed(
    request: Request, session: Session, settings: SettingsDep, x_hook_signature: str = Header(default="")
) -> dict[str, bool]:
    # NetBox's event payloads are a few kilobytes, and an anonymous caller can send anything. A declared length over
    # the cap is refused before the body is read; a body with no length (chunked) is read only up to the cap.
    too_large = AppHTTPException(413, "The webhook body is too large.", error_code="body_too_large")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError as exc:
        raise AppHTTPException(400, "The Content-Length header isn't a number.", error_code="bad_request") from exc
    if declared > MAX_BODY:
        raise too_large
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise too_large
    secret = settings.netbox_webhook_secret.get_secret_value()
    expected = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    # Bytes, not str: compare_digest refuses non-ASCII str, and a header is the caller's to choose.
    if not hmac.compare_digest(expected.encode(), x_hook_signature.lower().encode("utf-8", "replace")):
        raise AppHTTPException(
            401, "The webhook signature doesn't match. Check its secret in NetBox.", error_code="bad_signature"
        )
    queued = await queue.enqueue(session, "reconcile", delay_seconds=settings.netbox_debounce_seconds)
    await session.commit()
    return {"queued": queued}
