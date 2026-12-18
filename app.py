import os
import re
import time
import logging
import requests
from flask import Flask, request, jsonify, Response

# ==============================================================================
# CONFIGURATION & LOGGING
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("telnyx_bot")

app = Flask(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
TELNYX_API_KEY = os.environ.get("TELNYX_API_KEY")
TELNYX_FAX_NUMBER = os.environ.get("TELNYX_FAX_NUMBER")
TELNYX_FAX_CONNECTION_ID = os.environ.get("TELNYX_FAX_CONNECTION_ID")

# In-memory stores
PROCESSED_EVENTS = {}       # event_id -> timestamp (for deduplication)
CALL_STATES = {}            # call_control_id -> dict(from, to, answered, start_time)
TELEGRAM_REPLY_MAP = {}     # telegram_message_id -> phone_number

DEDUPLICATION_TTL = 300     # 5 minutes memory for duplicate events


# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================
def is_duplicate_event(event_id: str) -> bool:
    """Check and record event IDs to prevent duplicate webhook processing."""
    if not event_id:
        return False
    current_time = time.time()
    # Clean expired records
    expired_keys = [k for k, v in PROCESSED_EVENTS.items() if current_time - v > DEDUPLICATION_TTL]
    for k in expired_keys:
        del PROCESSED_EVENTS[k]

    if event_id in PROCESSED_EVENTS:
        logger.info(f"Duplicate event ignored: {event_id}")
        return True

    PROCESSED_EVENTS[event_id] = current_time
    return False


def send_telegram_message(text: str, reply_to_message_id: int = None) -> dict:
    """Send text message to Telegram."""
    if not BOT_TOKEN or not CHAT_ID:
        logger.error("Missing BOT_TOKEN or CHAT_ID.")
        return {}

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id

    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        return resp.json().get("result", {})
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")
        return {}


def send_telegram_document(file_bytes: bytes, filename: str, caption: str = "") -> bool:
    """Upload and send a PDF document directly to Telegram."""
    if not BOT_TOKEN or not CHAT_ID:
        logger.error("Missing BOT_TOKEN or CHAT_ID.")
        return False

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
    data = {
        "chat_id": CHAT_ID,
        "caption": caption,
        "parse_mode": "HTML"
    }
    files = {
        "document": (filename, file_bytes, "application/pdf")
    }

    try:
        resp = requests.post(url, data=data, files=files, timeout=30)
        resp.raise_for_status()
        logger.info(f"Successfully forwarded document {filename} to Telegram.")
        return True
    except Exception as e:
        logger.error(f"Failed to send document to Telegram: {e}")
        return False


def send_telnyx_sms(to_number: str, text: str, from_number: str = None) -> bool:
    """Send outbound SMS through Telnyx."""
    if not TELNYX_API_KEY:
        logger.error("Missing TELNYX_API_KEY.")
        return False

    sender = from_number or TELNYX_FAX_NUMBER
    url = "https://api.telnyx.com/v2/messages"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "from": sender,
        "to": to_number,
        "text": text
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=10)
        resp.raise_for_status()
        logger.info(f"SMS successfully sent to {to_number}")
        return True
    except Exception as e:
        logger.error(f"Failed to send Telnyx SMS: {e}")
        return False


def send_telnyx_fax(to_number: str, media_url: str) -> dict:
    """Send outbound Fax through Telnyx v2 API."""
    if not TELNYX_API_KEY or not TELNYX_FAX_NUMBER or not TELNYX_FAX_CONNECTION_ID:
        error_msg = "Missing Telnyx Fax credentials (TELNYX_API_KEY, TELNYX_FAX_NUMBER, or TELNYX_FAX_CONNECTION_ID)."
        logger.error(error_msg)
        return {"success": False, "error": error_msg}

    url = "https://api.telnyx.com/v2/faxes"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "connection_id": TELNYX_FAX_CONNECTION_ID,
        "to": to_number,
        "from": TELNYX_FAX_NUMBER,
        "media_url": media_url
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp_data = resp.json()
        if resp.status_code in [200, 201, 202]:
            fax_id = resp_data.get("data", {}).get("id", "Unknown")
            logger.info(f"Outbound fax queued: {fax_id} to {to_number}")
            return {"success": True, "fax_id": fax_id}
        else:
            errors = resp_data.get("errors", [{"detail": resp.text}])
            error_text = errors[0].get("detail", resp.text)
            logger.error(f"Telnyx Fax submission failed: {error_text}")
            return {"success": False, "error": error_text}
    except Exception as e:
        logger.error(f"Exception during Telnyx Fax send: {e}")
        return {"success": False, "error": str(e)}


# ==============================================================================
# FLASK ROUTES
# ==============================================================================

@app.route("/", methods=["GET"])
def health_check():
    """Health check endpoint for Render."""
    return jsonify({
        "status": "online",
        "service": "Telnyx SMS, Voice & Fax Gateway",
        "fax_number": TELNYX_FAX_NUMBER or "Not Configured"
    }), 200


@app.route("/sms", methods=["POST"])
def handle_incoming_sms():
    """Telnyx Inbound Messaging Webhook."""
    data = request.get_json(silent=True) or {}
    event_data = data.get("data", {})
    event_id = event_data.get("id")
    event_type = event_data.get("event_type")

    if is_duplicate_event(event_id):
        return Response(status=200)

    if event_type == "message.received":
        payload = event_data.get("payload", {})
        from_number = payload.get("from", {}).get("phone_number", "Unknown")
        to_number = payload.get("to", [{}])[0].get("phone_number", "")
        text = payload.get("text", "(No text content)")

        telegram_text = (
            f"💬 <b>New SMS Received</b>\n"
            f"<b>From:</b> <code>{from_number}</code>\n"
            f"<b>To:</b> <code>{to_number}</code>\n\n"
            f"{text}"
        )
        msg_result = send_telegram_message(telegram_text)
        telegram_msg_id = msg_result.get("message_id")

        if telegram_msg_id:
            TELEGRAM_REPLY_MAP[telegram_msg_id] = from_number

    return Response(status=200)


@app.route("/voice", methods=["POST"])
def handle_voice_webhook():
    """Telnyx Voice / Call Control Webhook."""
    data = request.get_json(silent=True) or {}
    event_data = data.get("data", {})
    event_id = event_data.get("id")
    event_type = event_data.get("event_type")
    payload = event_data.get("payload", {})

    if is_duplicate_event(event_id):
        return Response(status=200)

    call_control_id = payload.get("call_control_id") or payload.get("call_leg_id")
    direction = payload.get("direction", "incoming")

    # Suppress all outbound call events
    if direction == "outbound":
        return Response(status=200)

    from_number = payload.get("from", "Unknown")
    to_number = payload.get("to", "Unknown")

    if event_type in ["call.initiated", "call.ringing"]:
        if call_control_id and call_control_id not in CALL_STATES:
            CALL_STATES[call_control_id] = {
                "from": from_number,
                "to": to_number,
                "answered": False,
                "start_time": time.time()
            }
            send_telegram_message(
                f"📞 <b>Incoming Call Ringing...</b>\n"
                f"<b>From:</b> <code>{from_number}</code>\n"
                f"<b>To:</b> <code>{to_number}</code>"
            )

    elif event_type == "call.answered":
        if call_control_id in CALL_STATES:
            CALL_STATES[call_control_id]["answered"] = True
        # Suppress answered call notifications as requested

    elif event_type == "call.hangup":
        call_info = CALL_STATES.pop(call_control_id, None)
        if call_info:
            # If the call ended without being answered, notify of missed call
            if not call_info.get("answered"):
                send_telegram_message(
                    f"⚠️ <b>Missed Call Alert</b>\n"
                    f"<b>From:</b> <code>{call_info.get('from')}</code>\n"
                    f"<b>To:</b> <code>{call_info.get('to')}</code>"
                )
        # Answered calls that hang up are suppressed

    return Response(status=200)


@app.route("/fax", methods=["POST"])
def handle_fax_webhook():
    """Telnyx Fax Webhook for incoming faxes and status updates."""
    data = request.get_json(silent=True) or {}
    event_data = data.get("data", {})
    event_id = event_data.get("id")
    event_type = event_data.get("event_type")
    payload = event_data.get("payload", {})

    if is_duplicate_event(event_id):
        return Response(status=200)

    fax_id = payload.get("fax_id") or payload.get("id", "Unknown")
    from_number = payload.get("from", "Unknown")
    to_number = payload.get("to", "Unknown")
    page_count = payload.get("page_count", "N/A")

    # 1. Handle Received Fax
    if event_type in ["fax.received", "fax.media.processed"]:
        media_url = payload.get("media_url") or payload.get("file_url")

        caption = (
            f"📠 <b>Incoming Fax Received</b>\n"
            f"<b>From:</b> <code>{from_number}</code>\n"
            f"<b>To:</b> <code>{to_number}</code>\n"
            f"<b>Pages:</b> {page_count}\n"
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        )

        if media_url:
            try:
                # Download PDF with authentication headers if required by Telnyx
                headers = {"Authorization": f"Bearer {TELNYX_API_KEY}"} if TELNYX_API_KEY else {}
                pdf_resp = requests.get(media_url, headers=headers, timeout=25)

                if pdf_resp.status_code == 200 and pdf_resp.content:
                    filename = f"Fax_{from_number}_{int(time.time())}.pdf"
                    send_telegram_document(pdf_resp.content, filename=filename, caption=caption)
                else:
                    send_telegram_message(
                        f"{caption}\n\n"
                        f"⚠️ <i>Could not download PDF attachment (HTTP {pdf_resp.status_code}).</i>\n"
                        f"Direct link: {media_url}"
                    )
            except Exception as e:
                logger.error(f"Error downloading fax PDF: {e}")
                send_telegram_message(f"{caption}\n\n⚠️ Error downloading PDF: {str(e)}")
        else:
            send_telegram_message(caption)

    # 2. Handle Fax Delivered
    elif event_type == "fax.delivered":
        send_telegram_message(
            f"✅ <b>Fax Delivered Successfully</b>\n"
            f"<b>To:</b> <code>{to_number}</code>\n"
            f"<b>Pages:</b> {page_count}\n"
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        )

    # 3. Handle Fax Failed
    elif event_type == "fax.failed":
        failure_reason = payload.get("failure_reason", "Unknown failure reason")
        send_telegram_message(
            f"❌ <b>Fax Delivery Failed</b>\n"
            f"<b>To:</b> <code>{to_number}</code>\n"
            f"<b>Reason:</b> {failure_reason}\n"
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        )

    return Response(status=200)


@app.route("/telegram", methods=["POST"])
def handle_telegram_webhook():
    """Telegram Bot Webhook."""
    update = request.get_json(silent=True) or {}
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    msg_id = message.get("message_id")
    reply_to = message.get("reply_to_message")

    if not text:
        return Response(status=200)

    # 1. Command: /status or /help
    if text.lower() in ["/start", "/help", "/status"]:
        help_text = (
            f"🤖 <b>Telnyx Gateway Status</b>\n\n"
            f"<b>Assigned Fax/SMS:</b> <code>{TELNYX_FAX_NUMBER or 'Not set'}</code>\n"
            f"<b>Connection ID:</b> <code>{TELNYX_FAX_CONNECTION_ID or 'Not set'}</code>\n\n"
            f"<b>Commands:</b>\n"
            f"• <b>Send Fax:</b> <code>/fax &lt;to_number&gt; &lt;pdf_url&gt;</code>\n"
            f"• <b>Send SMS:</b> Reply directly to any SMS notification message, or use:\n"
            f"  <code>/sms &lt;to_number&gt; &lt;message&gt;</code>\n"
            f"• <b>Status:</b> <code>/status</code>"
        )
        send_telegram_message(help_text, reply_to_message_id=msg_id)
        return Response(status=200)

    # 2. Command: /fax <to_number> <pdf_url>
    if text.startswith("/fax"):
        parts = text.split()
        if len(parts) >= 3:
            to_number = parts[1]
            pdf_url = parts[2]

            send_telegram_message(
                f"⏳ Initiating outbound fax to <code>{to_number}</code>...",
                reply_to_message_id=msg_id
            )
            result = send_telnyx_fax(to_number=to_number, media_url=pdf_url)

            if result.get("success"):
                send_telegram_message(
                    f"📤 <b>Fax Queued</b>\n"
                    f"<b>To:</b> <code>{to_number}</code>\n"
                    f"<b>Fax ID:</b> <code>{result.get('fax_id')}</code>\n\n"
                    f"You will receive a delivery confirmation once processed.",
                    reply_to_message_id=msg_id
                )
            else:
                send_telegram_message(
                    f"❌ <b>Fax Error:</b> {result.get('error')}",
                    reply_to_message_id=msg_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b> <code>/fax &lt;to_number&gt; &lt;pdf_url&gt;</code>\n"
                "Example:\n<code>/fax +18005550199 https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf</code>",
                reply_to_message_id=msg_id
            )
        return Response(status=200)

    # 3. Command: /sms <to_number> <text>
    if text.startswith("/sms"):
        parts = text.split(maxsplit=2)
        if len(parts) == 3:
            target_number = parts[1]
            sms_body = parts[2]
            if send_telnyx_sms(to_number=target_number, text=sms_body):
                send_telegram_message(
                    f"✅ SMS sent to <code>{target_number}</code>",
                    reply_to_message_id=msg_id
                )
            else:
                send_telegram_message(
                    f"❌ Failed to send SMS to <code>{target_number}</code>",
                    reply_to_message_id=msg_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b> <code>/sms &lt;to_number&gt; &lt;message&gt;</code>",
                reply_to_message_id=msg_id
            )
        return Response(status=200)

    # 4. Direct Reply to an incoming SMS notification
    if reply_to:
        replied_msg_id = reply_to.get("message_id")
        target_number = TELEGRAM_REPLY_MAP.get(replied_msg_id)

        # Fallback: Extract from text if not in memory
        if not target_number:
            replied_text = reply_to.get("text", "")
            match = re.search(r"From:\s*(\+?[0-9]{10,15})", replied_text)
            if match:
                target_number = match.group(1)

        if target_number:
            if send_telnyx_sms(to_number=target_number, text=text):
                send_telegram_message(
                    f"✅ Reply sent to <code>{target_number}</code>",
                    reply_to_message_id=msg_id
                )
            else:
                send_telegram_message(
                    f"❌ Failed to send reply to <code>{target_number}</code>",
                    reply_to_message_id=msg_id
                )
        else:
            send_telegram_message(
                "⚠️ Could not identify destination phone number for this reply.",
                reply_to_message_id=msg_id
            )

    return Response(status=200)


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
