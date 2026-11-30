
import os
import time
import threading
from datetime import datetime

import requests
import phonenumbers
from phonenumbers import geocoder
from flask import Flask, request

app = Flask(__name__)

# =====================================================
# ENVIRONMENT VARIABLES
# =====================================================

TELNYX_API_KEY = os.getenv("TELNYX_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("CHAT_ID", "")

TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")

TELNYX_FAX_NUMBER = os.getenv("TELNYX_FAX_NUMBER", "")
TELNYX_FAX_CONNECTION_ID = os.getenv("TELNYX_FAX_CONNECTION_ID", "")

# =====================================================
# STORAGE
# =====================================================

lock = threading.RLock()

sessions = {}
lookup_cache = {}
processed_events = {}
active_calls = {}
reply_links = {}

# Optional manually maintained caller-name directory.
caller_names = {}

SESSION_TTL = 24 * 60 * 60
LOOKUP_TTL = 30 * 24 * 60 * 60
EVENT_TTL = 24 * 60 * 60


def now_readable():
    return datetime.now().astimezone().strftime("%Y-%m-%d %I:%M:%S %p %Z")


def clean():
    now = time.time()

    with lock:
        for key, value in list(sessions.items()):
            if now - value.get("last_update", now) > SESSION_TTL:
                sessions.pop(key, None)

        for key, value in list(lookup_cache.items()):
            if now - value[0] > LOOKUP_TTL:
                lookup_cache.pop(key, None)

        for key, value in list(processed_events.items()):
            if now - value > EVENT_TTL:
                processed_events.pop(key, None)

        for key, value in list(active_calls.items()):
            if now - value[0] > 24 * 60 * 60:
                active_calls.pop(key, None)

        for key, value in list(reply_links.items()):
            if now - value[0] > SESSION_TTL:
                reply_links.pop(key, None)


def claim(category, event_id):
    if not event_id:
        return True

    key = f"{category}:{event_id}"

    with lock:
        clean()

        if key in processed_events:
            return False

        processed_events[key] = time.time()
        return True


# =====================================================
# TELEGRAM
# =====================================================

def send_telegram(message, pair=None):
    if not TELEGRAM_BOT_TOKEN or not CHAT_ID:
        print("Telegram configuration missing", flush=True)
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    try:
        response = requests.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "text": str(message)[:4000]
            },
            timeout=15
        )

        if not response.ok:
            print(
                "Telegram error:",
                response.status_code,
                response.text[:500],
                flush=True
            )
            return False

        result = response.json()

        if result.get("ok") and pair:
            message_id = result.get("result", {}).get("message_id")

            if message_id:
                with lock:
                    reply_links[message_id] = (
                        time.time(),
                        pair
                    )

        return bool(result.get("ok"))

    except (requests.RequestException, ValueError) as error:
        print("Telegram request failed:", str(error), flush=True)
        return False


# =====================================================
# CALLER DESCRIPTION
# =====================================================

def describe(number):
    number = str(number or "Unknown")

    with lock:
        clean()
        cached = lookup_cache.get(number)

        if cached:
            return cached[1]

    details = []

    name = caller_names.get(number)

    if name:
        details.append(
            f"Possible match: {name} (local directory)"
        )

    try:
        parsed = phonenumbers.parse(number, None)

        if phonenumbers.is_valid_number(parsed):
            area = geocoder.description_for_number(parsed, "en")

            if area:
                details.append(f"Number region: {area}")

    except phonenumbers.NumberParseException:
        pass

    result = number

    if details:
        result += "\n" + "\n".join(details)

    with lock:
        lookup_cache[number] = (time.time(), result)

    return result


# =====================================================
# SMS INBOX
# =====================================================

def update_session(sender, recipient, text, kind):
    with lock:
        clean()

        key = (sender, recipient)

        session = sessions.setdefault(
            key,
            {
                "created": now_readable(),
                "count": 0
            }
        )

        session.update(
            last=text,
            type=kind,
            last_update=time.time()
        )

        session["count"] += 1


def inbox():
    with lock:
        clean()

        if not sessions:
            return "📱 INBOX EMPTY"

        lines = ["📱 SMS INBOX"]

        ordered = sorted(
            sessions.items(),
            key=lambda item: item[1]["last_update"],
            reverse=True
        )

        for (sender, recipient), session in ordered:
            lines.append(
                f"{sender} → {recipient}\n"
                f"💬 {session['last']}\n"
                f"📌 {session['type']}\n"
                f"🕒 {session['created']}\n"
                f"🔁 {session['count']} messages"
            )

        return "\n\n".join(lines)


# =====================================================
# HEALTH CHECK
# =====================================================

@app.route("/", methods=["GET"])
def home():
    return {
        "status": "online",
        "service": "Telnyx SMS and Telegram",
        "time": now_readable()
    }


# =====================================================
# TELNYX INCOMING SMS
# =====================================================

@app.route("/sms", methods=["POST"])
def sms():
    try:
        body = request.get_json(silent=True) or {}
        event = body.get("data", {})

        if event.get("event_type") != "message.received":
            return {"ok": True, "ignored": True}

        payload = event.get("payload", {})

        sender = payload["from"]["phone_number"]

        destinations = payload.get("to", [])

        if not destinations:
            return {"error": "Missing destination"}, 400

        recipient = destinations[0]["phone_number"]

        message_text = payload.get("text") or ""

        sms_id = payload.get("id") or event.get("id")

        if not sms_id:
            return {"error": "Missing SMS ID"}, 400

        if not claim("sms", sms_id):
            print("Duplicate SMS ignored", flush=True)
            return {"ok": True, "duplicate": True}

        update_session(
            sender,
            recipient,
            message_text,
            "SMS"
        )

        notification = (
            f"📩 INCOMING SMS\n\n"
            f"From: {describe(sender)}\n"
            f"To: {recipient}\n\n"
            f"{message_text}\n\n"
            f"{inbox()}"
        )

        delivered = send_telegram(
            notification,
            (sender, recipient)
        )

        if not delivered:
            print(
                "SMS notification delivery failed or uncertain",
                flush=True
            )

        return {"ok": True}

    except (KeyError, TypeError, IndexError) as error:
        print("Invalid SMS payload:", str(error), flush=True)
        return {"error": "Invalid SMS payload"}, 400


# =====================================================
# TELEGRAM COMMANDS AND SMS REPLIES
# =====================================================

@app.route("/telegram", methods=["POST"])
def telegram():

    if TELEGRAM_WEBHOOK_SECRET:
        import hmac

        supplied_secret = request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token",
            ""
        )

        if not hmac.compare_digest(
            supplied_secret,
            TELEGRAM_WEBHOOK_SECRET
        ):
            return {"error": "Unauthorized"}, 403

    data = request.get_json(silent=True) or {}

    if not claim("telegram", data.get("update_id")):
        return {"ok": True, "duplicate": True}

    message = data.get("message", {})

    chat_id = message.get("chat", {}).get("id")

    if str(chat_id) != str(CHAT_ID):
        return {"ok": True}

    text = message.get("text") or ""

    if not text:
        return {"ok": True}

    if text == "/help":
        send_telegram(
            "COMMANDS\n\n"
            "/inbox — Show SMS conversations\n"
            "/reply number message — Send an SMS\n\n"
            "You can also reply directly to an SMS notification."
        )
        return {"ok": True}

    if text == "/inbox":
        send_telegram(inbox())
        return {"ok": True}

    pair = None

    clean()

    if text.startswith("/reply "):

        parts = text.split(" ", 2)

        if len(parts) != 3 or not parts[2].strip():
            send_telegram(
                "Use: /reply number message"
            )
            return {"ok": True}

        with lock:
            matches = [
                key for key in sessions
                if key[0] == parts[1]
            ]

        if len(matches) != 1:
            send_telegram(
                "No unique active conversation found. "
                "Reply directly to the original SMS notification."
            )
            return {"ok": True}

        pair = matches[0]
        text = parts[2]

    elif not text.startswith("/"):

        original = (
            message.get("reply_to_message", {})
            .get("message_id")
        )

        with lock:
            link = reply_links.get(original)

        if link:
            pair = link[1]

    if not pair:
        send_telegram(inbox())
        return {"ok": True}

    if not TELNYX_API_KEY:
        send_telegram("❌ TELNYX_API_KEY missing")
        return {"ok": True}

    # pair is (original sender, your Telnyx number)
    recipient = pair[0]
    sender = pair[1]

    try:
        response = requests.post(
            "https://api.telnyx.com/v2/messages",
            headers={
                "Authorization": f"Bearer {TELNYX_API_KEY}"
            },
            json={
                "from": sender,
                "to": recipient,
                "text": text
            },
            timeout=15
        )

        if response.ok:

            update_session(
                recipient,
                sender,
                text,
                "OUTGOING"
            )

            send_telegram(
                f"✅ SMS SUBMITTED\n"
                f"From: {sender}\n"
                f"To: {recipient}\n\n"
                f"{text}",
                pair
            )

        else:
            print(
                "Telnyx SMS error:",
                response.status_code,
                response.text[:500],
                flush=True
            )

            send_telegram(
                f"❌ SMS FAILED (HTTP {response.status_code})"
            )

    except requests.RequestException as error:
        print("Telnyx request uncertain:", str(error), flush=True)

        send_telegram(
            "⚠️ SMS submission uncertain. "
            "Check Telnyx before retrying."
        )

    return {"ok": True}


# =====================================================
# TELNYX INCOMING CALL EVENTS
# =====================================================

@app.route("/voice", methods=["POST"])
def voice():

    event = (
        request.get_json(silent=True) or {}
    ).get("data", {})

    kind = event.get("event_type")

    payload = event.get("payload", {})

    call_id = (
        payload.get("call_control_id")
        or payload.get("call_leg_id")
    )

    if not call_id:
        return {"ok": True}

    if kind not in (
        "call.initiated",
        "call.answered",
        "call.hangup"
    ):
        return {"ok": True}

    event_id = (
        event.get("id")
        or f"{call_id}:{kind}"
    )

    if not claim("voice", event_id):
        return {"ok": True, "duplicate": True}

    direction = str(
        payload.get("direction") or ""
    ).lower()

    notice = None

    with lock:

        existing = active_calls.get(call_id)

        if kind == "call.initiated":

            if direction not in ("incoming", "inbound"):
                return {"ok": True}

            call = {
                "from": payload.get("from"),
                "to": payload.get("to"),
                "answered": False,
                "started": now_readable()
            }

            active_calls[call_id] = (
                time.time(),
                call
            )

            notice = ("📞 INCOMING CALL — RINGING", call.copy())

        elif kind == "call.answered":

            if existing:
                existing[1]["answered"] = True

        elif kind == "call.hangup":

            active_calls.pop(call_id, None)

            if existing and not existing[1]["answered"]:

                call = existing[1]

                answered_at = payload.get("answered_at")

                duration = str(
                    payload.get("call_duration") or "0"
                )

                if not answered_at and duration in ("0", "0.0"):
                    notice = ("🔴 MISSED CALL", call.copy())

    if notice:

        heading, call = notice

        send_telegram(
            f"{heading}\n\n"
            f"From: {describe(call['from'])}\n"
            f"To: {call['to']}\n"
            f"Time: {now_readable()}"
        )

    return {"ok": True}


# =====================================================
# TELNYX INCOMING FAX EVENTS
# =====================================================

@app.route("/fax", methods=["POST"])
def fax():

    body = request.get_json(silent=True) or {}

    event = body.get("data", {})

    event_type = event.get("event_type")

    if event_type != "fax.received":
        return {"ok": True, "ignored": True}

    payload = event.get("payload", {})

    fax_id = payload.get("fax_id") or event.get("id")

    if not claim("fax", fax_id):
        return {"ok": True, "duplicate": True}

    sender = payload.get("from") or "Unknown"

    recipient = payload.get("to") or "Unknown"

    media_url = payload.get("media_url") or ""

    notification = (
        f"📠 INCOMING FAX\n\n"
        f"From: {sender}\n"
        f"To: {recipient}\n"
        f"Time: {now_readable()}"
    )

    if media_url:
        notification += f"\n\nFax document: {media_url}"

    send_telegram(notification)

    return {"ok": True}


# =====================================================
# OUTGOING FAX HELPER
# =====================================================

def send_fax(to_number, pdf_url):

    if not all((
        TELNYX_API_KEY,
        TELNYX_FAX_NUMBER,
        TELNYX_FAX_CONNECTION_ID
    )):
        return {"error": "Missing fax configuration"}

    try:

        response = requests.post(
            "https://api.telnyx.com/v2/faxes",
            headers={
                "Authorization": f"Bearer {TELNYX_API_KEY}"
            },
            json={
                "from": TELNYX_FAX_NUMBER,
                "to": to_number,
                "connection_id": TELNYX_FAX_CONNECTION_ID,
                "media_url": pdf_url
            },
            timeout=30
        )

        if response.ok:
            send_telegram(
                f"📠 FAX SUBMITTED\nTo: {to_number}"
            )
        else:
            send_telegram(
                f"❌ FAX FAILED (HTTP {response.status_code})"
            )

        return response.json()

    except (requests.RequestException, ValueError) as error:

        print("Fax request failed:", str(error), flush=True)

        return {
            "error": "Fax submission failed or uncertain"
        }


# =====================================================
# STARTUP
# =====================================================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
