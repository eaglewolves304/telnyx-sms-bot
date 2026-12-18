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
RENDER_EXTERNAL_URL = os.environ.get(
    "RENDER_EXTERNAL_URL", "https://telnyx-sms-bot.onrender.com"
).strip().rstrip("/")

PROCESSED_EVENTS = {}
CALL_STATES = {}
TELEGRAM_REPLY_MAP = {}

DEDUPLICATION_TTL = 300


# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================
def is_duplicate_event(event_id):
    if not event_id:
        return False
    current_time = time.time()
    expired = [
        k for k, v in PROCESSED_EVENTS.items()
        if current_time - v > DEDUPLICATION_TTL
    ]
    for k in expired:
        del PROCESSED_EVENTS[k]

    if event_id in PROCESSED_EVENTS:
        logger.info(f"Duplicate event ignored: {event_id}")
        return True

    PROCESSED_EVENTS[event_id] = current_time
    return False


def is_phone_number(val):
    digits = re.sub(r"\D", "", str(val))
    return 10 <= len(digits) <= 15


def normalize_phone_number(num):
    cleaned = re.sub(r"[^\d+]", "", str(num).strip())
    if cleaned.startswith("+"):
        return cleaned
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}"


def get_telegram_file_url(file_id):
    """Fetch direct download URL for a Telegram uploaded file."""
    if not BOT_TOKEN or not file_id:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getFile"
    try:
        resp = requests.get(url, params={"file_id": file_id}, timeout=10)
        data = resp.json()
        if data.get("ok"):
            file_path = data["result"]["file_path"]
            return f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    except Exception as e:
        logger.error(f"Error fetching Telegram file URL: {e}")
    return None


def parse_fax_command(text):
    """
    Parses text commands:
      /fax <to> <pdf_url>
      /fax <from> <to> <pdf_url>
    """
    url_match = re.search(r"https?://\S+", text)
    if not url_match:
        return None
    pdf_url = url_match.group(0).rstrip(".,;>")

    before_url = text[:url_match.start()].strip()
    before_url = re.sub(r"^/fax(@\w+)?\s*", "", before_url).strip()

    tokens = before_url.split()
    if not tokens:
        return None

    if len(tokens) == 1 and is_phone_number(tokens[0]):
        to_num = tokens[0]
        from_num = TELNYX_FAX_NUMBER
    elif len(tokens) >= 2 and is_phone_number(tokens[-1]) and is_phone_number(tokens[-2]):
        to_num = tokens[-1]
        from_num = tokens[-2]
    else:
        return None

    return {
        "from": normalize_phone_number(from_num),
        "to": normalize_phone_number(to_num),
        "url": pdf_url
    }


def parse_attached_document_caption(caption):
    """
    Parses caption on an uploaded PDF:
      /fax <to>
      /fax <from> <to>
      or plain numbers in caption
    """
    clean = re.sub(r"^/fax(@\w+)?\s*", "", caption.strip()).strip()
    tokens = clean.split()
    phone_tokens = [t for t in tokens if is_phone_number(t)]

    if not phone_tokens:
        return None

    if len(phone_tokens) == 1:
        return {
            "from": normalize_phone_number(TELNYX_FAX_NUMBER),
            "to": normalize_phone_number(phone_tokens[0])
        }
    else:
        return {
            "from": normalize_phone_number(phone_tokens[0]),
            "to": normalize_phone_number(phone_tokens[1])
        }


def send_telegram_message(text, reply_to_message_id=None, target_chat_id=None):
    chat = target_chat_id or CHAT_ID
    if not BOT_TOKEN or not chat:
        logger.error("Missing BOT_TOKEN or CHAT_ID.")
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
        return resp.json().get("result", {})
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")
        return {}


def send_telegram_document(file_bytes, filename, caption="", target_chat_id=None):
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
        return resp.json().get("ok", False)
    except Exception as e:
        logger.error(f"Failed to send document to Telegram: {e}")
        return False


def download_pdf(media_url):
    try:
        if "amazonaws.com" in media_url or "X-Amz-Signature" in media_url:
            resp = requests.get(media_url, timeout=30)
        else:
            headers = {"Authorization": f"Bearer {TELNYX_API_KEY}"} if TELNYX_API_KEY else {}
            resp = requests.get(media_url, headers=headers, timeout=30)
            if resp.status_code in [400, 401, 403]:
                resp = requests.get(media_url, timeout=30)

        if resp.status_code == 200 and resp.content:
            return resp.content
    except Exception as e:
        logger.error(f"PDF download error: {e}")
    return None


def send_telnyx_sms(to_number, text, from_number=None):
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
        "from": normalize_phone_number(sender),
        "to": normalize_phone_number(to_number),
        "text": text
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=10)
        return resp.status_code in [200, 201, 202]
    except Exception as e:
        logger.error(f"Failed to send Telnyx SMS: {e}")
        return False


def send_telnyx_fax(to_number, media_url, from_number=None):
    if not TELNYX_API_KEY or not TELNYX_FAX_CONNECTION_ID:
        return {
            "success": False,
            "error": "Missing TELNYX_API_KEY or TELNYX_FAX_CONNECTION_ID."
        }

    sender = from_number or TELNYX_FAX_NUMBER
    if not sender:
        return {"success": False, "error": "No sender number provided."}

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

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp_data = resp.json()
        if resp.status_code in [200, 201, 202]:
            fax_id = resp_data.get("data", {}).get("id", "Unknown")
            return {
                "success": True,
                "fax_id": fax_id,
                "from": sender
            }
        else:
            errors = resp_data.get("errors", [{"detail": resp.text}])
            return {"success": False, "error": errors[0].get("detail", resp.text)}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ==============================================================================
# FLASK ROUTES
# ==============================================================================

@app.route("/", methods=["GET"])
def health_check():
    return jsonify({
        "status": "online",
        "service": "Telnyx SMS, Voice & Fax Gateway",
        "configured_fax_number": TELNYX_FAX_NUMBER,
        "configured_connection_id": TELNYX_FAX_CONNECTION_ID
    }), 200


@app.route("/telegram", methods=["POST"])
def handle_telegram_webhook():
    update = request.get_json(silent=True) or {}
    message = update.get("message") or update.get("edited_message") or {}
    text = (message.get("text") or "").strip()
    caption = (message.get("caption") or "").strip()
    msg_id = message.get("message_id")
    incoming_chat_id = str(message.get("chat", {}).get("id") or CHAT_ID)
    reply_to = message.get("reply_to_message")
    document = message.get("document")

    # --------------------------------------------------------------------------
    # CASE 1: User uploaded a PDF Document
    # --------------------------------------------------------------------------
    if document:
        file_name = document.get("file_name", "").lower()
        mime_type = document.get("mime_type", "").lower()

        if file_name.endswith(".pdf") or "pdf" in mime_type:
            parsed_caption = parse_attached_document_caption(caption)
            if parsed_caption:
                file_id = document.get("file_id")
                media_url = get_telegram_file_url(file_id)

                if media_url:
                    submit_msg = f"⏳ Submitting attached PDF fax from <code>{parsed_caption['from']}</code> to <code>{parsed_caption['to']}</code>..."
                    send_telegram_message(submit_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)

                    result = send_telnyx_fax(
                        to_number=parsed_caption["to"],
                        media_url=media_url,
                        from_number=parsed_caption["from"]
                    )

                    if result.get("success"):
                        success_msg = "\n".join([
                            "📤 <b>Fax Queued Successfully (From Attached File)</b>",
                            f"<b>From:</b> <code>{result.get('from')}</code>",
                            f"<b>To:</b> <code>{parsed_caption['to']}</code>",
                            f"<b>Fax ID:</b> <code>{result.get('fax_id')}</code>"
                        ])
                        send_telegram_message(success_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
                    else:
                        err_msg = f"❌ <b>Fax Submission Error:</b>\n{result.get('error')}"
                        send_telegram_message(err_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
                else:
                    send_telegram_message("❌ Failed to retrieve file from Telegram servers.", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            else:
                usage_msg = "\n".join([
                    "⚠️ <b>PDF Received, but missing recipient number.</b>",
                    "",
                    "Please add the destination number in the <b>Caption</b>:",
                    "• <code>/fax +18889992997</code>",
                    "• <code>/fax +15619001133 +18889992997</code>"
                ])
                send_telegram_message(usage_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            return Response(status=200)

    # --------------------------------------------------------------------------
    # CASE 2: Text Commands
    # --------------------------------------------------------------------------
    if not text:
        return Response(status=200)

    command = text.split()[0].lower().split("@")[0]

    # Command: /status, /start, /help
    if command in ["/start", "/help", "/status"]:
        msg = "\n".join([
            "🤖 <b>Telnyx Gateway Active</b>",
            "",
            f"<b>Default Number:</b> <code>{TELNYX_FAX_NUMBER}</code>",
            f"<b>Connection ID:</b> <code>{TELNYX_FAX_CONNECTION_ID}</code>",
            "",
            "<b>Send Fax by Attaching File:</b>",
            "Attach any PDF and put this in the caption:",
            "• <code>/fax &lt;to_number&gt;</code>",
            "• <code>/fax &lt;from_number&gt; &lt;to_number&gt;</code>",
            "",
            "<b>Send Fax via URL:</b>",
            "• <code>/fax &lt;to&gt; &lt;pdf_url&gt;</code>",
            "• <code>/fax &lt;from&gt; &lt;to&gt; &lt;pdf_url&gt;</code>",
            "",
            "<b>SMS Commands:</b>",
            "• <code>/sms &lt;to&gt; &lt;message&gt;</code>",
            "• <code>/smsfrom &lt;from&gt; &lt;to&gt; &lt;message&gt;</code>"
        ])
        send_telegram_message(msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # Command: /fax <to> <url> or /fax <from> <to> <url>
    if command == "/fax":
        parsed = parse_fax_command(text)
        if parsed:
            submit_msg = f"⏳ Submitting fax from <code>{parsed['from']}</code> to <code>{parsed['to']}</code>..."
            send_telegram_message(submit_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)

            result = send_telnyx_fax(
                to_number=parsed["to"],
                media_url=parsed["url"],
                from_number=parsed["from"]
            )

            if result.get("success"):
                success_msg = "\n".join([
                    "📤 <b>Fax Queued Successfully</b>",
                    f"<b>From:</b> <code>{result.get('from')}</code>",
                    f"<b>To:</b> <code>{parsed['to']}</code>",
                    f"<b>Fax ID:</b> <code>{result.get('fax_id')}</code>"
                ])
                send_telegram_message(success_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            else:
                err_msg = f"❌ <b>Fax Submission Error:</b>\n{result.get('error')}"
                send_telegram_message(err_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        else:
            usage_msg = "\n".join([
                "⚠️ <b>Usage:</b>",
                "• Attach a PDF file and set caption: <code>/fax &lt;to_number&gt;</code>",
                "• Or send URL: <code>/fax &lt;to_number&gt; &lt;pdf_url&gt;</code>"
            ])
            send_telegram_message(usage_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # Command: /smsfrom
    if command == "/smsfrom":
        parts = text.split(maxsplit=3)
        if len(parts) == 4:
            if send_telnyx_sms(to_number=parts[2], text=parts[3], from_number=parts[1]):
                send_telegram_message(f"✅ SMS sent from <code>{parts[1]}</code> to <code>{parts[2]}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            else:
                send_telegram_message(f"❌ Failed to send SMS from <code>{parts[1]}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # Command: /sms
    if command == "/sms":
        parts = text.split(maxsplit=2)
        if len(parts) == 3:
            if send_telnyx_sms(to_number=parts[1], text=parts[2]):
                send_telegram_message(f"✅ SMS sent to <code>{parts[1]}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            else:
                send_telegram_message(f"❌ Failed to send SMS to <code>{parts[1]}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # Direct SMS reply
    if reply_to:
        replied_msg_id = reply_to.get("message_id")
        target_number = TELEGRAM_REPLY_MAP.get(replied_msg_id)
        if not target_number:
            match = re.search(r"From:\s*(\+?[0-9]{10,15})", reply_to.get("text", ""))
            if match:
                target_number = match.group(1)

        if target_number:
            if send_telnyx_sms(to_number=target_number, text=text):
                send_telegram_message(f"✅ Reply sent to <code>{target_number}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
            else:
                send_telegram_message(f"❌ Failed to send reply to <code>{target_number}</code>", reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)

    return Response(status=200)


@app.route("/sms", methods=["POST"])
def handle_incoming_sms():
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
        body_text = payload.get("text", "(No text content)")

        telegram_text = "\n".join([
            "💬 <b>New SMS Received</b>",
            f"<b>From:</b> <code>{from_number}</code>",
            f"<b>To:</b> <code>{to_number}</code>",
            "",
            body_text
        ])
        msg_result = send_telegram_message(telegram_text)
        if msg_result.get("message_id"):
            TELEGRAM_REPLY_MAP[msg_result["message_id"]] = from_number

    return Response(status=200)


@app.route("/voice", methods=["POST"])
def handle_voice_webhook():
    data = request.get_json(silent=True) or {}
    event_data = data.get("data", {})
    event_id = event_data.get("id")
    event_type = event_data.get("event_type")
    payload = event_data.get("payload", {})

    if is_duplicate_event(event_id):
        return Response(status=200)

    call_control_id = payload.get("call_control_id") or payload.get("call_leg_id")
    if payload.get("direction", "incoming") == "outbound":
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
            msg = "\n".join([
                "📞 <b>Incoming Call Ringing...</b>",
                f"<b>From:</b> <code>{from_number}</code>",
                f"<b>To:</b> <code>{to_number}</code>"
            ])
            send_telegram_message(msg)

    elif event_type == "call.answered":
        if call_control_id in CALL_STATES:
            CALL_STATES[call_control_id]["answered"] = True

    elif event_type == "call.hangup":
        call_info = CALL_STATES.pop(call_control_id, None)
        if call_info and not call_info.get("answered"):
            c_from = call_info.get("from", "Unknown")
            c_to = call_info.get("to", "Unknown")
            msg = "\n".join([
                "⚠️ <b>Missed Call Alert</b>",
                f"<b>From:</b> <code>{c_from}</code>",
                f"<b>To:</b> <code>{c_to}</code>"
            ])
            send_telegram_message(msg)

    return Response(status=200)


@app.route("/fax", methods=["POST"])
def handle_fax_webhook():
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

    if event_type in ["fax.received", "fax.media.processed"]:
        media_url = payload.get("media_url") or payload.get("file_url")
        caption = "\n".join([
            "📠 <b>Incoming Fax Received</b>",
            f"<b>From:</b> <code>{from_number}</code>",
            f"<b>To:</b> <code>{to_number}</code>",
            f"<b>Pages:</b> {page_count}",
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        ])

        if media_url:
            pdf_bytes = download_pdf(media_url)
            if pdf_bytes:
                filename = f"Fax_{from_number}_{int(time.time())}.pdf"
                if not send_telegram_document(pdf_bytes, filename=filename, caption=caption):
                    send_telegram_message(f"{caption}\n\nDirect PDF Link: {media_url}")
            else:
                send_telegram_message(f"{caption}\n\nDirect PDF Link: {media_url}")
        else:
            send_telegram_message(caption)

    elif event_type == "fax.delivered":
        msg = "\n".join([
            "✅ <b>Fax Delivered Successfully</b>",
            f"<b>To:</b> <code>{to_number}</code>",
            f"<b>Pages:</b> {page_count}",
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        ])
        send_telegram_message(msg)

    elif event_type == "fax.failed":
        reason = payload.get("failure_reason", "Call disconnected or non-fax machine answered")
        direction = payload.get("direction", "inbound").upper()
        msg = "\n".join([
            f"❌ <b>Fax Failed ({direction})</b>",
            f"<b>From:</b> <code>{from_number}</code>",
            f"<b>To:</b> <code>{to_number}</code>",
            f"<b>Reason:</b> {reason}",
            f"<b>Fax ID:</b> <code>{fax_id}</code>"
        ])
        send_telegram_message(msg)

    return Response(status=200)


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
