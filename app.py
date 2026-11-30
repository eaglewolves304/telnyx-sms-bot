from flask import Flask, request
import requests
import os
import time
from datetime import datetime
from threading import RLock

app = Flask(__name__)

# ======================
# CONFIG
# ======================

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
TELNYX_API_KEY = os.getenv("TELNYX_API_KEY")

TELNYX_FAX_NUMBER = os.getenv("TELNYX_FAX_NUMBER")
TELNYX_FAX_CONNECTION_ID = os.getenv("TELNYX_FAX_CONNECTION_ID")

if not BOT_TOKEN or not CHAT_ID:
    raise Exception("Missing Telegram environment variables")

# ======================
# MEMORY
# ======================

sessions = {}
active_calls = {}
processed_events = {}

memory_lock = RLock()

SESSION_WINDOW = 30 * 60
EVENT_CACHE_DURATION = 24 * 60 * 60

# ======================
# TIME HELPERS
# ======================

def now_ts():
    return int(time.time())


def now_readable():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# ======================
# DUPLICATE PROTECTION
# ======================

def is_duplicate(category, event_id):

    if not event_id:
        return False

    key = f"{category}:{event_id}"

    with memory_lock:

        current_time = now_ts()

        expired = [
            k for k, timestamp in processed_events.items()
            if current_time - timestamp > EVENT_CACHE_DURATION
        ]

        for k in expired:
            processed_events.pop(k, None)

        if key in processed_events:
            return True

        processed_events[key] = current_time

        return False


# ======================
# TELEGRAM NOTIFICATIONS
# ======================

def send_telegram(text):

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    try:

        # Telegram has a message length limit.
        for i in range(0, len(text), 3500):

            response = requests.post(
                url,
                json={
                    "chat_id": CHAT_ID,
                    "text": text[i:i + 3500]
                },
                timeout=10
            )

            if not response.ok:
                print(
                    "TELEGRAM FAILED:",
                    response.status_code,
                    flush=True
                )
                return False

        return True

    except Exception as e:

        print(
            "TELEGRAM ERROR:",
            type(e).__name__,
            flush=True
        )

        return False


# ======================
# SESSION HELPERS
# ======================

def session_key(a, b):
    return f"{a}→{b}"


def clean_sessions():

    with memory_lock:

        expired = [
            k for k, s in sessions.items()
            if now_ts() - s["last_update"] > SESSION_WINDOW
        ]

        for k in expired:
            sessions.pop(k, None)


def get_session(key):

    clean_sessions()

    with memory_lock:
        return sessions.get(key)


def update_session(
    from_number,
    to_number,
    msg,
    msg_type
):

    key = session_key(from_number, to_number)

    with memory_lock:

        s = get_session(key)

        if not s:

            s = {
                "from": from_number,
                "to": to_number,
                "last": msg,
                "type": msg_type,
                "created": now_readable(),
                "last_update": now_ts(),
                "count": 1
            }

            sessions[key] = s

        else:

            s["last"] = msg
            s["type"] = msg_type
            s["last_update"] = now_ts()
            s["count"] += 1

        return key, s


# ======================
# WHATSAPP STYLE INBOX
# ======================

def inbox():

    clean_sessions()

    with memory_lock:

        if not sessions:
            return "📱 INBOX EMPTY"

        text = "📱 WHATSAPP STYLE INBOX\n\n"

        sorted_sessions = sorted(
            sessions.items(),
            key=lambda item: item[1]["last_update"],
            reverse=True
        )

        for k, s in sorted_sessions:

            text += (
                f"{k}\n"
                f"💬 {s['last']}\n"
                f"📌 {s['type']}\n"
                f"🕒 {s['created']}\n"
                f"🔁 {s['count']} msgs\n\n"
            )

        return text


# ======================
# SMS → TELEGRAM
# ======================

@app.route("/sms", methods=["POST"])
def sms():

    try:

        data = request.get_json(silent=True) or {}

        event = data.get("data", {})
        event_type = event.get("event_type")
        payload = event.get("payload", {})

        # Only process incoming SMS.

        if event_type != "message.received":
            return {"ok": True, "ignored": True}

        msg = payload.get("text") or ""
        sender = payload["from"]["phone_number"]
        to_number = payload["to"][0]["phone_number"]

        # Prevent duplicate SMS notifications.

        sms_id = payload.get("id") or event.get("id")

        if not sms_id:
            return {"error": "Missing SMS ID"}, 400

        if is_duplicate("sms", sms_id):

            print(
                "DUPLICATE SMS IGNORED",
                flush=True
            )

            return {"ok": True, "duplicate": True}

        update_session(
            sender,
            to_number,
            msg,
            "SMS"
        )

        send_telegram(
            f"📩 SMS\n\n"
            f"From: {sender}\n"
            f"To: {to_number}\n\n"
            f"{msg}\n\n"
            f"{inbox()}"
        )

        return {"ok": True}

    except Exception as e:

        print(
            "SMS ERROR:",
            type(e).__name__,
            flush=True
        )

        return {"error": "sms failed"}, 500


# ======================
# TELEGRAM → SMS
# ======================

@app.route("/telegram", methods=["POST"])
def telegram():

    try:

        data = request.get_json(silent=True) or {}

        message = data.get("message", {})

        incoming_chat_id = str(
            message.get("chat", {}).get("id", "")
        )

        # Only accept commands from your chat.

        if incoming_chat_id != str(CHAT_ID):
            return {"ok": True, "ignored": True}

        # Prevent duplicate Telegram commands.

        if is_duplicate(
            "telegram",
            data.get("update_id")
        ):
            return {"ok": True, "duplicate": True}

        msg = message.get("text", "")

        if not msg:

            return {"ok": True}

        # Display available commands.

        if msg == "/help":

            send_telegram(
                "📱 AVAILABLE COMMANDS\n\n"
                "/inbox — View conversations\n\n"
                "/reply number message — Reply to SMS\n\n"
                "/help — Show commands"
            )

            return {"ok": True}

        if not msg.startswith("/reply "):

            send_telegram(inbox())

            return {"ok": True}

        parts = msg.split(" ", 2)

        if len(parts) < 3:

            send_telegram(
                "⚠️ Use /reply number message"
            )

            return {"ok": True}

        number = parts[1]
        text = parts[2]

        clean_sessions()

        # Find the original conversation.

        with memory_lock:

            matching_sessions = [
                s.copy() for s in sessions.values()
                if s["from"] == number
            ]

        if not matching_sessions:

            send_telegram(
                "❌ No active conversation found.\n\n"
                "The reply window is 30 minutes."
            )

            return {"ok": True}

        # Avoid sending from the wrong number.

        if len(matching_sessions) > 1:

            send_telegram(
                "⚠️ Multiple conversations found "
                "for this number.\n\n"
                "SMS not sent to avoid using "
                "the wrong sender number."
            )

            return {"ok": True}

        conversation = matching_sessions[0]

        from_number = conversation["to"]
        to_number = conversation["from"]

        if not TELNYX_API_KEY:

            send_telegram(
                "❌ TELNYX_API_KEY is missing."
            )

            return {"ok": True}

        url = "https://api.telnyx.com/v2/messages"

        headers = {
            "Authorization": f"Bearer {TELNYX_API_KEY}",
            "Content-Type": "application/json"
        }

        response = requests.post(
            url,
            json={
                "from": from_number,
                "to": to_number,
                "text": text
            },
            headers=headers,
            timeout=15
        )

        # Only confirm when Telnyx accepts the SMS.

        if response.ok:

            update_session(
                to_number,
                from_number,
                text,
                "OUTGOING"
            )

            send_telegram(
                f"✅ SENT TO TELNYX\n\n"
                f"From: {from_number}\n"
                f"To: {to_number}\n\n"
                f"{text}\n\n"
                f"{inbox()}"
            )

        else:

            print(
                "TELNYX SMS FAILED:",
                response.status_code,
                flush=True
            )

            send_telegram(
                f"❌ SMS FAILED\n\n"
                f"From: {from_number}\n"
                f"To: {to_number}\n"
                f"HTTP: {response.status_code}"
            )

        return {"ok": True}

    except Exception as e:

        print(
            "TELEGRAM COMMAND ERROR:",
            type(e).__name__,
            flush=True
        )

        return {"error": "telegram failed"}, 500


# ======================
# VOICE / CALL EVENTS
# ======================

@app.route("/voice", methods=["POST"])
def voice():

    try:

        data = request.get_json(silent=True) or {}

        event_data = data.get("data", {})
        event = event_data.get("event_type", "")
        payload = event_data.get("payload", {})

        call_id = (
            payload.get("call_control_id")
            or payload.get("call_leg_id")
        )

        from_number = payload.get("from")
        to_number = payload.get("to")

        direction = str(
            payload.get("direction") or ""
        ).lower()

        if event not in [
            "call.initiated",
            "call.answered",
            "call.hangup"
        ]:

            return {"ok": True, "ignored": True}

        if not call_id:

            return {"ok": True, "ignored": True}

        # Prevent duplicate call events.

        event_id = event_data.get("id")

        if is_duplicate(
            "voice",
            event_id or f"{call_id}:{event}"
        ):
            return {"ok": True, "duplicate": True}

        notification = None

        with memory_lock:

            existing_call = active_calls.get(call_id)

            # Suppress outgoing call notifications.

            if (
                direction in ["outgoing", "outbound"]
                or (
                    existing_call
                    and existing_call.get("outgoing")
                )
            ):

                if event == "call.hangup":

                    active_calls.pop(call_id, None)

                else:

                    active_calls[call_id] = {
                        "outgoing": True
                    }

                return {"ok": True, "outgoing": True}

            # ======================
            # CALL START / RINGING
            # ======================

            if event == "call.initiated":

                active_calls[call_id] = {
                    "from": from_number,
                    "to": to_number,
                    "answered": False,
                    "time": now_readable()
                }

                notification = (
                    f"📞 RINGING\n"
                    f"From: {from_number}\n"
                    f"To: {to_number}\n"
                    f"Time: {now_readable()}"
                )

            # ======================
            # CALL ANSWERED
            # ======================

            elif event == "call.answered":

                call = active_calls.get(call_id)

                if call:

                    call["answered"] = True

                    call["answered_at"] = now_ts()

                    notification = (
                        f"📞 ANSWERED\n"
                        f"From: {call['from']}\n"
                        f"To: {call['to']}\n"
                        f"Time: {now_readable()}"
                    )

            # ======================
            # CALL ENDED / MISSED
            # ======================

            elif event == "call.hangup":

                call = active_calls.pop(
                    call_id,
                    None
                )

                if not call:
                    return {"ok": True}

                if not call["answered"]:

                    notification = (
                        f"📞 MISSED CALL\n"
                        f"From: {call['from']}\n"
                        f"To: {call['to']}\n"
                        f"Time: {call['time']}"
                    )

                else:

                    duration = max(
                        0,
                        now_ts() - call.get(
                            "answered_at",
                            now_ts()
                        )
                    )

                    minutes, seconds = divmod(
                        duration,
                        60
                    )

                    notification = (
                        f"📞 CALL ENDED\n"
                        f"From: {call['from']}\n"
                        f"To: {call['to']}\n"
                        f"Time: {now_readable()}\n"
                        f"Duration: "
                        f"{minutes}m {seconds}s"
                    )

        if notification:

            send_telegram(notification)

        return {"ok": True}

    except Exception as e:

        print(
            "VOICE ERROR:",
            type(e).__name__,
            flush=True
        )

        return {"error": "voice failed"}, 500


# ======================
# FAX OUTGOING
# ======================

def send_fax(to_number, pdf_url):

    try:

        if not all([
            TELNYX_API_KEY,
            TELNYX_FAX_NUMBER,
            TELNYX_FAX_CONNECTION_ID
        ]):

            send_telegram(
                "❌ FAX configuration is incomplete."
            )

            return {"error": "Missing fax configuration"}

        url = "https://api.telnyx.com/v2/faxes"

        headers = {
            "Authorization": f"Bearer {TELNYX_API_KEY}",
            "Content-Type": "application/json"
        }

        response = requests.post(
            url,
            json={
                "from": TELNYX_FAX_NUMBER,
                "to": to_number,
                "connection_id": TELNYX_FAX_CONNECTION_ID,
                "media_url": pdf_url
            },
            headers=headers,
            timeout=30
        )

        if response.ok:

            send_telegram(
                f"📠 FAX SUBMITTED\n"
                f"To: {to_number}"
            )

        else:

            send_telegram(
                f"❌ FAX FAILED\n"
                f"To: {to_number}\n"
                f"HTTP: {response.status_code}"
            )

        return response.json()

    except Exception as e:

        print(
            "FAX SEND ERROR:",
            type(e).__name__,
            flush=True
        )

        send_telegram(
            "❌ FAX PROCESSING ERROR"
        )

        return {"error": "fax failed"}


# ======================
# FAX INBOUND ALERTS
# ======================

@app.route("/fax", methods=["POST"])
def fax():

    try:

        data = request.get_json(silent=True) or {}

        event_data = data.get("data", {})
        event = event_data.get("event_type", "")
        payload = event_data.get("payload", {})

        if event not in [
            "fax.received",
            "fax.delivered",
            "fax.failed"
        ]:

            return {"ok": True, "ignored": True}

        if is_duplicate(
            "fax",
            event_data.get("id")
            or (
                f"{payload.get('fax_id')}:{event}"
                if payload.get("fax_id")
                else None
            )
        ):

            return {"ok": True, "duplicate": True}

        from_number = payload.get("from")
        to_number = payload.get("to")

        status = payload.get("status", event)

        media_url = (
            payload.get("media_url")
            or payload.get("document_url")
        )

        if event == "fax.received":
            heading = "📠 FAX RECEIVED"

        elif event == "fax.delivered":
            heading = "📠 FAX DELIVERED"

        else:
            heading = "❌ FAX FAILED"

        notification = (
            f"{heading}\n"
            f"From: {from_number}\n"
            f"To: {to_number}\n"
            f"Status: {status}\n"
            f"Time: {now_readable()}"
        )

        if media_url:

            notification += f"\n\nFile:\n{media_url}"

        send_telegram(notification)

        return {"ok": True}

    except Exception as e:

        print(
            "FAX ERROR:",
            type(e).__name__,
            flush=True
        )

        return {"error": "fax failed"}, 500


# ======================
# HEALTH CHECK
# ======================

@app.route("/")
def home():

    return "OK"


# ======================
# RUN
# ======================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )
