number = str(number or 'Unknown')
    with lock:
        clean()
        cached = lookup_cache.get(number)
        if cached:
            return cached[1]
    details = []
    name = caller_names.get(number)
    if name:
        details.append(f'Possible match: {name} (local directory)')
    try:
        parsed = phonenumbers.parse(number, None)
        if phonenumbers.is_valid_number(parsed):
            area = geocoder.description_for_number(parsed, 'en')
            if area:
                details.append(f'Number region: {area}')
    except phonenumbers.NumberParseException:
        pass
    result = number + ('\n' + '\n'.join(details) if details else '')
    with lock:
        lookup_cache[number] = (time.time(), result)
    return result


# ======================
# SMS INBOX
# ======================
def update_session(sender, recipient, text, kind):
    with lock:
        clean()
        key = (sender, recipient)
        s = sessions.setdefault(key, {'created': now_readable(), 'count': 0})
        s.update(last=text, type=kind, last_update=time.time())
        s['count'] += 1


def inbox():
    with lock:
        clean()
        if not sessions:
            return '📱 INBOX EMPTY'
        lines = ['📱 WHATSAPP STYLE INBOX']
        for (sender, recipient), s in sorted(sessions.items(), key=lambda item: item[1]['last_update'], reverse=True):
            lines.append(f"{sender}→{recipient}\n💬 {s['last']}\n📌 {s['type']}\n🕒 {s['created']}\n🔁 {s['count']} msgs")
        return '\n\n'.join(lines)


# ======================
# SMS → TELEGRAM
# ======================
@app.route('/sms', methods=['POST'])
def sms():
    try:
        event = (request.get_json(silent=True) or {}).get('data', {})
        if event.get('event_type') != 'message.received':
            return {'ok': True, 'ignored': True}
        p = event['payload']
        sender = p['from']['phone_number']
        recipient = p['to'][0]['phone_number']
        text = p.get('text') or ''
        sms_id = p.get('id') or event.get('id')
        if not sms_id:
            return {'error': 'Missing SMS ID'}, 400
        if not claim('sms', sms_id):
            print('DUPLICATE SMS IGNORED', flush=True)
            return {'ok': True, 'duplicate': True}
        update_session(sender, recipient, text, 'SMS')
        delivered = send_telegram(f'📩 SMS\n\nFrom: {describe(sender)}\nTo: {recipient}\n\n{text}\n\n{inbox()}', (sender, recipient))
        if not delivered:
            print('SMS notification delivery uncertain; not automatically resent', flush=True)
        return {'ok': True}
    except (KeyError, TypeError, IndexError):
        return {'error': 'Invalid SMS payload'}, 400


# ======================
# TELEGRAM → SMS
# ======================
@app.route('/telegram', methods=['POST'])
def telegram():
    # When configured, Telegram must send the matching secret header.
    if TELEGRAM_WEBHOOK_SECRET:
        import hmac
        if not hmac.compare_digest(request.headers.get('X-Telegram-Bot-Api-Secret-Token', ''), TELEGRAM_WEBHOOK_SECRET):
            return {'error': 'Unauthorized'}, 403
    data = request.get_json(silent=True) or {}
    message = data.get('message', {})
    if str(message.get('chat', {}).get('id', '')) != str(CHAT_ID):
        return {'ok': True}
    if not claim('telegram', data.get('update_id')):
        return {'ok': True}
    text = message.get('text') or ''
    if not text:
        return {'ok': True}
    if text == '/help':
        send_telegram('/inbox — Show SMS conversations\n/reply number message — Send SMS\nOr reply directly to an SMS notification.')
        return {'ok': True}
    if text == '/inbox':
        send_telegram(inbox())
        return {'ok': True}
    pair = None
    clean()
    if text.startswith('/reply '):
        parts = text.split(' ', 2)
        if len(parts) != 3 or not parts[2].strip():
            send_telegram('Use /reply number message')
            return {'ok': True}
        with lock:
            matches = [key for key in sessions if key[0] == parts[1]]
        if len(matches) != 1:
            send_telegram('No unique active conversation. Reply directly to the original SMS notification instead.')
            return {'ok': True}
        pair, text = matches[0], parts[2]
    elif not text.startswith('/'):
        original = message.get('reply_to_message', {}).get('message_id')
        with lock:
            link = reply_links.get(original)
        if link:
            pair = link[1]
    if not pair:
        send_telegram(inbox())
        return {'ok': True}
    if not TELNYX_API_KEY:
        send_telegram('❌ TELNYX_API_KEY missing')
        return {'ok': True}
    recipient, sender = pair
    try:
        r = requests.post('https://api.telnyx.com/v2/messages', headers={'Authorization': f'Bearer {TELNYX_API_KEY}'}, json={'from': sender, 'to': recipient, 'text': text}, timeout=12)
        if r.ok:
            update_session(recipient, sender, text, 'OUTGOING')
            send_telegram(f'✅ SMS SUBMITTED\nFrom: {sender}\nTo: {recipient}\n\n{text}', pair)
        else:
            send_telegram(f'❌ SMS FAILED (HTTP {r.status_code})')
    except requests.RequestException:
        send_telegram('⚠️ SMS submission uncertain. Check Telnyx before retrying.')
    return {'ok': True}


# ======================
# VOICE / CALL EVENTS
# ======================
@app.route('/voice', methods=['POST'])
def voice():
    event = (request.get_json(silent=True) or {}).get('data', {})
    kind = event.get('event_type')
    p = event.get('payload', {})
    call_id = p.get('call_control_id') or p.get('call_leg_id')
    if not call_id or kind not in ('call.initiated', 'call.answered', 'call.hangup'):
        return {'ok': True}
    if not claim('voice', event.get('id') or f'{call_id}:{kind}'):
        return {'ok': True}
    direction = str(p.get('direction') or '').lower()
    notice = None
    with lock:
        existing = active_calls.get(call_id)
        if kind == 'call.initiated':
            if direction not in ('incoming', 'inbound'):
                return {'ok': True}
            call = {'from': p.get('from'), 'to': p.get('to'), 'answered': bool(existing and existing[1].get('answered')), 'started': now_readable()}
            active_calls[call_id] = (time.time(), call)
            notice = ('📞 RINGING', call.copy())
        elif kind == 'call.answered':
            if existing:
                existing[1]['answered'] = True
        elif kind == 'call.hangup':
            active_calls.pop(call_id, None)
            if existing and not existing[1]['answered']:
                call = existing[1]
                # A provider-supplied nonzero duration or answer timestamp also indicates an answered call.
                if not p.get('answered_at') and str(p.get('call_duration') or '0') in ('0', '0.0'):
                    notice = ('🔴 MISSED CALL', call.copy())
    if notice:
        heading, call = notice
        send_telegram(f"{heading}\nFrom: {describe(call['from'])}\nTo: {call['to']}\nTime: {now_readable()}")
    return {'ok': True}


# ======================
# FAX OUTGOING
# ======================
def send_fax(to_number, pdf_url):
    if not all((TELNYX_API_KEY, TELNYX_FAX_NUMBER, TELNYX_FAX_CONNECTION_ID)):
        return {'error': 'Missing fax configuration'}
    try:
        r = requests.post('https://api.telnyx.com/v2/faxes', headers={'Authorization': f'Bearer {TELNYX_API_KEY}'}, json={'from': TELNYX_FAX_NUMBER, 'to': to_number, 'connection_id': TELNYX_FAX_CONNECTION_ID, 'media_url': pdf_url}, timeout=30)
        send_telegram(f'📠 FAX SUBMITTED\nTo: {to_number}' if r.ok else f'❌ FAX FAILED (HTTP {r.status_code})')
        return r.json()
    except (requests.RequestException, ValueError):
        return {'error': 'Fax submission failed or uncertain'}


# ======================
