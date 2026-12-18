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


def is_phone_number(val: str) -> bool:
    """Detect if a token is a phone number (10 to 15 digits)."""
    digits = re.sub(r"\D", "", val)
    return 10 <= len(digits) <= 15


def normalize_phone_number(num: str) -> str:
    """Ensure number is in E.164 format (+1XXXXXXXXXX)."""
    cleaned = re.sub(r"[^\d+]", "", str(num).strip())
    if cleaned.startswith("+"):
        return cleaned
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}"


def parse_fax_command(text: str) -> dict:
    """
    Extracts: [Sender Name] [From Number] <To Number> <PDF URL>
    """
    url_match = re.search(r"https?://\S+", text)
    if not url_match:
        return None
    pdf_url = url_match.group(0).rstrip(".,;>")

    before_url = text[:url_match.start()].strip()
    before_url = re.sub(r"^/fax(@\w+)?\s*", "", before_url).strip()

    if not before_url:
        return None

    tokens = before_url.split()
    if not tokens:
        return None

    to_num = None
    from_num = None

    # Recipient number (last token before URL)
    if is_phone_number(tokens[-1]):
        to_num = tokens[-1]
        tokens = tokens[:-1]
    else:
        return None

    # Custom sender number (second to last token if it's a number)
    if tokens and is_phone_number(tokens[-1]):
        from_num = tokens[-1]
        tokens = tokens[:-1]
    else:
        from_num = TELNYX_FAX_NUMBER

    # Everything remaining is the Sender Name
    sender_name = " ".join(tokens).strip().strip('"\'')

    return {
        "name": sender_name[:50] if sender_name else "",
        "from": normalize_phone_number(from_num),
        "to": normalize_phone_number(to_num),
        "url": pdf_url
    }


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


def send_telnyx_fax(to_number: str, media_url: str, from_number: str = None, display_name: str = None) -> dict:
    """Send outbound Fax through Telnyx v2 API using from_display_name for the header name."""
    if not TELNYX_API_KEY or not TELNYX_FAX_CONNECTION_ID:
        error_msg = "Missing TELNYX_API_KEY or TELNYX_FAX_CONNECTION_ID."
        logger.error(error_msg)
        return {"success": False, "error": error_msg}

    sender = from_number or TELNYX_FAX_NUMBER
    if not sender:
        return {"success": False, "error": "No sender number provided or configured."}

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

    # Telnyx official field for the sender name in the header banner
    if display_name:
        clean_name = display_name.strip()[:50]
        payload["from_display_name"] = clean_name
        payload["header_text"] = clean_name  # Compatibility fallback

    try:
        logger.info(f"Submitting Telnyx Fax with payload: {payload}")
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp_data = resp.json()
        if resp.status_code in [200, 201, 202]:
            fax_id = resp_data.get("data", {}).get("id", "Unknown")
            logger.info(f"Outbound fax queued: {fax_id} (From: {sender}, Name: '{display_name or ''}' To: {to_number})")
            return {
                "success": True,
                "fax_id": fax_id,
                "from": sender,
                "display_name": display_name or ""
            }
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
        "configured_fax_number": TELNYX_FAX_NUMBER,
        "configured_connection_id": TELNYX_FAX_CONNECTION_ID,
        "telegram_bot_token_set": bool(BOT_TOKEN),
        "telegram_chat_id_set": bool(CHAT_ID)
    }), 200


@app.route("/set_webhook", methods=["GET"])
def set_telegram_webhook():
    """Browser-accessible endpoint to register Telegram Webhook."""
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
            f"<b>Default Fax Number:</b> <code>{TELNYX_FAX_NUMBER}</code>\n"
            f"<b>Connection ID:</b> <code>{TELNYX_FAX_CONNECTION_ID}</code>\n\n"
            f"<b>Send Fax Syntax:</b>\n"
            f"<code>/fax [Sender Name] [From Number] &lt;To Number&gt; &lt;PDF URL&gt;</code>\n\n"
            f"<b>Example:</b>\n"
            f"<code>/fax Bambo Erika kKnowles +15619001133 +18889992997 https://.../doc.pdf</code>"
        )
        send_telegram_message(status_msg, reply_to_message_id=msg_id, target_chat_id=incoming_chat_id)
        return Response(status=200)

    # 2. Command: /fax [Sender Name] [From Number] <To Number> <PDF URL>
    if command == "/fax":
        parsed = parse_fax_command(text)

        if parsed:
            name_label = f"'{parsed['name']}' " if parsed["name"] else ""
            send_telegram_message(
                f"⏳ Submitting fax from <b>{name_label}</b><code>{parsed['from']}</code> to <code>{parsed['to']}</code>...",
                reply_to_message_id=msg_id,
                target_chat_id=incoming_chat_id
            )

            result = send_telnyx_fax(
                to_number=parsed["to"],
                media_url=parsed["url"],
                from_number=parsed["from"],
                display_name=parsed["name"]
            )

            if result.get("success"):
                name_line = f"\n<b>Header Name:</b> {result.get('display_name')}" if result.get("display_name") else ""
                send_telegram_message(
                    f"📤 <b>Fax Queued Successfully</b>\n"
                    f"<b>From:</b> <code>{result.get('from')}</code>{name_line}\n"
                    f"<b>To:</b> <code>{parsed['to']}</code>\n"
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
                "⚠️ <b>Usage:</b>\n"
                "<code>/fax [Sender Name] [From Number] &lt;To Number&gt; &lt;PDF URL&gt;</code>\n\n"
                "<b>Example:</b>\n"
                "<code>/fax Bambo Erika kKnowles +15619001133 +18889992997 
