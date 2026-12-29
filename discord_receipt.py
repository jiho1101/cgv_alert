"""Discord delivery evidence without exposing webhook secrets or message IDs."""
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


def valid_webhook(url):
    try:
        p = urlparse(url)
        return (p.scheme == "https" and p.hostname in {"discord.com", "discordapp.com"}
                and p.port in (None, 443) and not p.username and not p.password
                and re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[^/]+", p.path) is not None
                and not p.fragment)
    except ValueError:
        return False


def post_waited(client, webhook, payload, timeout=15):
    """Return the actual response and server acknowledgement separately.

    Keep accepting prior 204 semantics for callers with historical transports,
    but never call that a verified saved Discord message.
    """
    response = client.post(webhook, params={"wait": "true"}, json=payload,
                           timeout=timeout, allow_redirects=False)
    receipt = {"http_status": response.status_code, "message_id": None,
               "message_id_sha256": None, "message_confirmed": False}
    if response.status_code == 200:
        try:
            data = response.json()
            ident = str(data.get("id") or "")
            if re.fullmatch(r"[0-9]{15,25}", ident):
                receipt.update(message_id=ident, message_id_sha256=sha256(ident.encode()).hexdigest(),
                               message_confirmed=True)
        except (AttributeError, TypeError, ValueError):
            pass
    return response, receipt


def public_receipt(receipt):
    """Only safe proof metadata goes into public GitHub logs/artifacts."""
    return {key: value for key, value in receipt.items() if key != "message_id"}


def readback_message(client, webhook, ident, expected_content, timeout=12):
    if not valid_webhook(webhook) or not re.fullmatch(r"[0-9]{15,25}", str(ident)):
        raise ValueError("invalid webhook or message identifier")
    url = urlparse(webhook)
    # Preserve legitimate thread_id if the configured URL uses one, but no
    # query from the execute call is copied into the message readback.
    thread_ids = parse_qs(url.query).get("thread_id", [])
    message_query = urlencode({"thread_id": thread_ids[0]}) if len(thread_ids) == 1 and thread_ids[0].isdigit() else ""
    readback_url = urlunparse((url.scheme, url.netloc, url.path + "/messages/" + ident,
                               "", message_query, ""))
    response = client.get(readback_url, timeout=timeout, allow_redirects=False)
    if response.status_code != 200:
        return {"readback_http_status": response.status_code, "message_readback_verified": False}
    try:
        body = response.json()
        matches = str(body.get("id")) == ident and body.get("content") == expected_content
    except (AttributeError, ValueError, TypeError):
        matches = False
    return {"readback_http_status": 200, "message_readback_verified": bool(matches)}
