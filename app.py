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

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
TELNYX_API_KEY = os.environ.get("TELNYX_API_KEY", "").strip()
TELNYX_FAX_NUMBER = os.environ.get("TELNYX_FAX_NUMBER", "").strip()
TELNYX_FAX_CONNECTION_ID = os.environ.get("TELNYX_FAX_CONNECTION_ID", "").strip()
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://telnyx-sms-bot.onrender.com").strip().rstrip("/")

# Dynamic runtime defaults (can be updated via Telegram commands on the fly)
CURRENT_SENDER_NUMBER = TELNYX_FAX_NUMBER
CURRENT_HEADER_TEXT = ""     # Text that appears right after "From:" on the printed fax header

PROCESSED_EVENTS = {}       # event_id -> timestamp (deduplication)
CALL_STATES = {}            # call_control_id -> dict(from, to, answered)
TELEGRAM_REPLY_MAP = {}     # telegram_message_id -> phone_number

DEDUPLICATION_TTL = 300     # 5 minutes memory


# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================
def is_duplicate_event(event_id: str) -> bool:
    """Check and record event IDs to prevent duplicate webhook processing."""
    if not event_id:
        return False
    current_time = time.time()
    expired = [k for k, v in PROCESSED_EVENTS.items() if current_time - v > DEDUPLICATION_TTL]
    for k in expired:
        del PROCESSED_EVENTS[k]

    if event_id in PROCESSED_EVENTS:
        logger.info(f"Duplicate event ignored: {event_id}")
        return True

    PROCESSED_EVENTS[event_id] = current_time
    return False


def normalize_phone_number(num: str) -> str:
    """Ensure number is in E.164 format (+1XXXXXXXXXX)."""
    cleaned = re.sub(r"[^\d+]", "", num.strip())
    if cleaned.startswith("+"):
        return cleaned
    if len(cleaned) == 10:
        return f"+1{cleaned}"
    if len(cleaned) == 11 and cleaned.startswith("1"):
        return f"+{cleaned}"
    return f"+{cleaned}"


def send_telegram_message(text: str, reply_to_message_id: int = None, target_chat_id: str = None) -> dict:
    """Send text message to Telegram."""
    chat = target_chat_id or CHAT_ID
    if not BOT_TOKEN or not chat:
        logger.error(f"Cannot send Telegram message: BOT_TOKEN or CHAT_ID missing (chat={chat})")
        return {}

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id

    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp_data = resp.json()
        if not resp_data.get("ok"):
            logger.error(f"Telegram API Error: {resp_data}")
        return resp_data.get("result", {})
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")
        return {}


def send_telegram_document(file_bytes: bytes, filename: str, caption: str = "", target_chat_id: str = None) -> bool:
    """Upload and send a PDF document directly to Telegram."""
    chat = target_chat_id or CHAT_ID
    if not BOT_TOKEN or not chat:
        logger.error("Missing BOT_TOKEN or CHAT_ID.")
        return False

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
    data = {
        "chat_id": chat,
        "caption": caption[:1024],
        "parse_mode": "HTML"
    }
    files = {
        "document": (filename, file_bytes, "application/pdf")
    }

    try:
        resp = requests.post(url, data=data, files=files, timeout=40)
        resp_data = resp.json()
        if resp_data.get("ok"):
            logger.info(f"Successfully uploaded PDF {filename} to Telegram.")
            return True
        else:
            logger.error(f"Telegram sendDocument error: {resp_data}")
            return False
    except Exception as e:
        logger.error(f"Failed to send document to Telegram: {e}")
        return False


def download_pdf(media_url: str) -> bytes:
    """Download PDF for pre-signed S3 URLs or direct media links."""
    if "amazonaws.com" in media_url or "X-Amz-Signature" in media_url:
        resp = requests.get(media_url, timeout=30)
    else:
        headers = {"Authorization": f"Bearer {TELNYX_API_KEY}"} if TELNYX_API_KEY else {}
        resp = requests.get(media_url, headers=headers, timeout=30)
        if resp.status_code in [400, 401, 403]:
            resp = requests.get(media_url, timeout=30)

    if resp.status_code == 200 and resp.content:
        return resp.content
    logger.error(f"PDF download failed with status {resp.status_code}")
    return None


def send_telnyx_sms(to_number: str, text: str, from_number: str = None) -> bool:
    """Send outbound SMS through Telnyx."""
    if not TELNYX_API_KEY:
        logger.error("Missing TELNYX_API_KEY.")
        return False

    sender = from_number or CURRENT_SENDER_NUMBER or TELNYX_FAX_NUMBER
    url = "https://api.telnyx.com/v2/messages"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "from": normalize_phone_number(sender),
        "to": normalize_phone_number(to_number),
        "text": text
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=10)
        resp_data = resp.json()
        if resp.status_code in [200, 201, 202]:
            logger.info(f"SMS successfully sent to {to_number} from {sender}")
            return True
        else:
            logger.error(f"Telnyx SMS failed: {resp_data}")
            return False
    except Exception as e:
        logger.error(f"Failed to send Telnyx SMS: {e}")
        return False


def send_telnyx_fax(to_number: str, media_url: str, from_number: str = None, header_text: str = None) -> dict:
    """Send outbound Fax through Telnyx v2 API with custom Caller ID and Header Name."""
    if not TELNYX_API_KEY or not TELNYX_FAX_CONNECTION_ID:
        error_msg = "Missing TELNYX_API_KEY or TELNYX_FAX_CONNECTION_ID."
        logger.error(error_msg)
        return {"success": False, "error": error_msg}

    sender = from_number or CURRENT_SENDER_NUMBER or TELNYX_FAX_NUMBER
    if not sender:
        return {"success": False, "error": "No sender number provided or configured."}

    # Use specified header text or fallback to global runtime setting
    effective_header = (header_text if header_text is not None else CURRENT_HEADER_TEXT).strip()

    url = "https://api.telnyx.com/v2/faxes"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "connection_id": TELNYX_FAX_CONNECTION_ID,
        "to": normalize_phone_number(to_number),
        "from": normalize_phone_number(sender),
        "media_url": media_url
    }

    # Add header_text if provided (maximum 50 ASCII characters allowed by Telnyx)
    if effective_header:
        payload["header_text"] = effective_header[:50]

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp_data = resp.json()
        if resp.status_code in [200, 201, 202]:
            fax_id = resp_data.get("data", {}).get("id", "Unknown")
            logger.info(f"Outbound fax queued: {fax_id} (From: {sender}, Header: '{effective_header}' To: {to_number})")
            return {"success": True, "fax_id": fax_id, "from": sender, "header_text": effective_header}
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
    """Health check endpoint."""
    return jsonify({
        "status": "online",
        "service": "Telnyx SMS, Voice & Fax Gateway",
        "current_active_sender": CURRENT_SENDER_NUMBER or TELNYX_FAX_NUMBER,
        "current_header_text": CURRENT_HEADER_TEXT or "(None)",
        "configured_connection_id": TELNYX_FAX_CONNECTION_ID,
        "telegram_bot_token_set": bool(BOT_TOKEN),
        "telegram_chat_id_set": bool(CHAT_ID)
    }), 200


@app.route("/set_webhook", methods=["GET"])
def set_telegram_webhook():
    """Browser-accessible endpoint to instantly register Telegram Webhook."""
    if not BOT_TOKEN:
        return jsonify({"error": "BOT_TOKEN environment variable is not set."}), 400

    target_url = f"{RENDER_EXTERNAL_URL}/telegram"
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook"

    try:
        resp = requests.post(api_url, json={"url": target_url}, timeout=10)
        return jsonify({
            "target_webhook_url": target_url,
            "telegram_response": resp.json()
        }), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/telegram", methods=["POST"])
def handle_telegram_webhook():
    """Telegram Bot Webhook."""
    global CURRENT_SENDER_NUMBER, CURRENT_HEADER_TEXT

    update = request.get_json(silent=True) or {}
    message = update.get("message") or update.get("edited_message") or {}
    text = (message.get("text") or "").strip()
    msg_id = message.get("message_id")
    incoming_chat_id = str(message.get("chat", {}).get("id") or CHAT_ID)
    reply_to = message.get("reply_to_message")

    if not text:
        return Response(status=200)

    command = text.split()[0].lower().split("@")[0]

    # 1. Command: /start, /help, /status
    if command in ["/start", "/help", "/status"]:
        status_msg = (
            f"🤖 <b>Telnyx Gateway Active</b>\n\n"
            f"<b>Active Caller ID:</b> <code>{CURRENT_SENDER_NUMBER or TELNYX_FAX_NUMBER}</code>\n"
            f"<b>Printed Header Name:</b> <code>{CURRENT_HEADER_TEXT or '(None - Blank)'}</code>\n"
            f"<b>Connection ID:</b> <code>{TELNYX_FAX_CONNECTION_ID}</code>\n\n"
            f"<b>Fax Commands:</b>\n"
            f"• <code>/fax &lt;to&gt; &lt;pdf_url&gt;</code>\n"
            f"• <code>/fax &lt;from&gt; &lt;to&gt; &lt;pdf_url&gt;</code>\n\n"
            f"<b>Customization Commands:</b>\n"
            f"• <code>/setname &lt;Company Name&gt;</code> (e.g. <code>/setname ACME Medical</code>)\n"
            f"• <code>/setname clear</code> (to remove name)\n"
            f"• <code>/setnumber &lt;phone_number&gt;</code> (change default caller ID)\n\n"
            f"<b>SMS Commands:</b>\n"
            f"• <code>/sms &lt;to&gt; &lt;message&gt;</code>\n"
            f"• <code>/smsfrom &lt;from&gt; &lt;to&gt; &lt;msg&gt;</code>"
        )
        send_telegram_message(status_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # 2. Command: /setname <Company Name>
    if command == "/setname":
        parts = text.split(maxsplit=1)
        if len(parts) >= 2:
            val = parts[1].strip()
            if val.lower() == "clear":
                CURRENT_HEADER_TEXT = ""
                send_telegram_message(
                    "✅ Fax Header Name cleared. The space next to 'From:' will be blank.",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
            else:
                CURRENT_HEADER_TEXT = val[:50]
                send_telegram_message(
                    f"✅ Fax Header Name set to: <b>{CURRENT_HEADER_TEXT}</b>\n"
                    f"<i>Preview:</i> <code>From: {CURRENT_HEADER_TEXT}  {CURRENT_SENDER_NUMBER}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b>\n"
                "• <code>/setname ACME Corp</code> (Sets name next to 'From:')\n"
                "• <code>/setname clear</code> (Clears it)",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        return Response(status=200)

    # 3. Command: /setnumber <number>
    if command == "/setnumber":
        parts = text.split()
        if len(parts) >= 2:
            new_num = normalize_phone_number(parts[1])
            CURRENT_SENDER_NUMBER = new_num
            send_telegram_message(
                f"✅ Default sender number updated to: <code>{CURRENT_SENDER_NUMBER}</code>",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b> <code>/setnumber &lt;phone_number&gt;</code>\nExample: <code>/setnumber +15618002393</code>",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        return Response(status=200)

    # 4. Command: /fax [<from>] <to> <pdf_url>
    if command == "/fax":
        parts = text.split()
        from_num = None
        to_num = None
        pdf_url = None

        if len(parts) == 3:
            # Format: /fax <to> <pdf_url>
            to_num = parts[1]
            pdf_url = parts[2]
            from_num = CURRENT_SENDER_NUMBER or TELNYX_FAX_NUMBER
        elif len(parts) >= 4:
            # Format: /fax <from> <to> <pdf_url>
            from_num = parts[1]
            to_num = parts[2]
            pdf_url = parts[3]

        if to_num and pdf_url:
            header_display = f" (Name: '{CURRENT_HEADER_TEXT}')" if CURRENT_HEADER_TEXT else ""
            send_telegram_message(
                f"⏳ Submitting fax from <code>{from_num}</code>{header_display} to <code>{to_num}</code>...",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
            result = send_telnyx_fax(to_number=to_num, media_url=pdf_url, from_number=from_num)

            if result.get("success"):
                name_info = f"\n<b>Header Name:</b> {result.get('header_text')}" if result.get("header_text") else ""
                send_telegram_message(
                    f"📤 <b>Fax Queued Successfully</b>\n"
                    f"<b>From:</b> <code>{result.get('from')}</code>{name_info}\n"
                    f"<b>To:</b> <code>{to_num}</code>\n"
                    f"<b>Fax ID:</b> <code>{result.get('fax_id')}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
            else:
                send_telegram_message(
                    f"❌ <b>Fax Submission Error:</b>\n{result.get('error')}",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage Options:</b>\n"
                "• <code>/fax &lt;to_number&gt; &lt;pdf_url&gt;</code>\n"
                "• <code>/fax &lt;from_caller_id&gt; &lt;to_number&gt; &lt;pdf_url&gt;</code>",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        return Response(status=200)

    # 5. Command: /smsfrom <from> <to> <message>
    if command == "/smsfrom":
        parts = text.split(maxsplit=3)
        if len(parts) == 4:
            sender_num = parts[1]
            target_num = parts[2]
            sms_body = parts[3]
            if send_telnyx_sms(to_number=target_num, text=sms_body, from_number=sender_num):
                send_telegram_message(
                    f"✅ SMS sent from <code>{sender_num}</code> to <code>{target_num}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
            else:
                send_telegram_message(
                    f"❌ Failed to send SMS from <code>{sender_num}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b> <code>/smsfrom &lt;from_number&gt; &lt;to_number&gt; &lt;message&gt;</code>",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        return Response(status=200)

    # 6. Command: /sms <to> <message>
    if command == "/sms":
        parts = text.split(maxsplit=2)
        if len(parts) == 3:
            target_number = parts[1]
            sms_body = parts[2]
            if send_telnyx_sms(to_number=target_number, text=sms_body):
                send_telegram_message(
                    f"✅ SMS sent to <code>{target_number}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
            else:
                send_telegram_message(
                    f"❌ Failed to send SMS to <code>{target_number}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
        else:
            send_telegram_message(
                "⚠️ <b>Usage:</b> <code>/sms &lt;to_number&gt; &lt;message&gt;</code>",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )
        return Response(status=200)

    # 7. Direct Reply to incoming SMS notification
    if reply_to:
        replied_msg_id = reply_to.get("message_id")
        target_number = TELEGRAM_REPLY_MAP.get(replied_msg_id)

        if not target_number:
            replied_text = reply_to.get("text", "")
            match = re.search(r"From:\s*(\+?[0-9]{10,15})", replied_text)
            if match:
                target_number = match.group(1)

        if target_number:
            if send_telnyx_sms(to_number=target_number, text=text):
                send_telegram_message(
                    f"✅ Reply sent to <code>{target_number}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )
            else:
                send_telegram_message(
                    f"❌ Failed to send reply to <code>{target_number}</code>",
                    reply_to_message_id=msg_id,
                    target_chat_id=incoming_chat_id
                )

    return Response(status=200)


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
    """Telnyx Voice Webhook."""
    data = request.get_json(silent=True) or {}
    event_data = data.get("data", {})
    event_id = event_data.get("id")
    event_type = event_data.get("event_type")
    payload = event_data.get("payload", {})

    if is_duplicate_event(event_id):
        return Response(status=200)

    call_control_id = payload.get("call_control_id") or payload.get("call_leg_id")
    direction = payload.get("direction", "incoming")

    if direction == "outbound":
        return Response(status=200)

    from_number = payload.get("from", "Unknown")
    to_number = payload.get("to", "Unknown")

    if event_type in ["call.initiated", "call.ringing"]:
        if call_control_id and call_control_id not in CALL_STATES:
            CALL_STATES[call_control_id] = {
                "from": from_number,
                "to": to_number,
                "answered": False
            }
            send_telegram_message(
                f"📞 <b>Incoming Call Ringing...</b>\n"
                f"<b>From:</b> <code>{from_number}</code>\n"
                f"<b>To:</b> <code>{to_number}</code>"
            )

    elif event_type == "call.answered":
        if call_control_id in CALL_STATES:
            CALL_STATES[call_control_id]["answered"] = True

    elif event_type == "call.hangup":
        call_info = CALL_STATES.pop(call_control_id, None)
        if call_info and not call_info.get("answered"):
            send_telegram_message(
                f"⚠️ <b>Missed Call Alert</b>\n"
                f"<b>From:</b> <code>{call_info.get('from')}</code>\n"
                f"<b>To:</b> <code>{call_info.get('to')}</code>"
            )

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

    # 1. Incoming Fax Received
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
            pdf_bytes = download_pdf(media_url)
            if pdf_bytes:
                filename = f"Fax_{from_number}_{int(time.time())}.pdf"
                success = send_telegram_document(pdf_bytes, filename=filename, caption=caption)
                if not success:
                    send_telegram_message(f"{caption}\n\nDirect PDF Link: {media_url}")
            else:
                send_telegram_message(f"{caption}\n\nDirect PDF Link: {media_url}")
        else:
            send_telegram_message(caption)

    # 2. Outbound Fax Delivered
    elif event_type == "fax.delivered":
        send_telegram_message(
            f"✅ <b>Fax Delivered Successfully</b>\n"
            f"<b>To:</b> <code>{to_number}</code>\n"
            f"<b>Pages:</b> {page_count}\n"
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        )

    # 3. Outbound or Inbound Fax Failed
    elif event_type == "fax.failed":
        failure_reason = payload.get("failure_reason", "Call disconnected or non-fax machine answered")
        direction = payload.get("direction", "inbound")
        send_telegram_message(
            f"❌ <b>Fax Failed ({direction.upper()})</b>\n"
            f"<b>From:</b> <code>{from_number}</code>\n"
            f"<b>To:</b> <code>{to_number}</code>\n"
            f"<b>Reason:</b> {failure_reason}\n"
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        )

    return Response(status=200)


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
