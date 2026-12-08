import asyncio
import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from sales import Catalog, address_key


DEPARTMENTS = ('sales', 'technical_support', 'critical_issues')
LEGACY_DEPARTMENTS = {'connection': 'sales', 'billing': 'critical_issues', 'complaints': 'critical_issues'}
CATEGORIES = ('connection_check', 'billing', 'tariff', 'complaint', 'other')
CRM_CHECKS = {
    'details': 'Проверены данные договора и состояние подключённых услуг.',
    'balance': 'Проверен баланс по договору.',
    'payments': 'Проверена история платежей по договору.',
    'incidents': 'По адресу зарегистрированы активные аварии.',
}
TRANSITIONS = {
    'queued': {'routing', 'in_progress'},
    'routing': {'queued', 'waiting_for_operator', 'in_progress', 'routing_unknown'},
    'routing_unknown': {'queued', 'waiting_for_operator', 'in_progress'},
    'waiting_for_operator': {'in_progress', 'queued'},
    'in_progress': {'closed', 'queued'},
}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS iris_verification (
    customer_id TEXT PRIMARY KEY REFERENCES customers(id),
    salt TEXT NOT NULL,
    pin_hash TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS iris_payments (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    amount_rub INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'credited', 'failed', 'reversed')),
    occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS iris_incident_addresses (
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    address_key TEXT NOT NULL,
    PRIMARY KEY (incident_id, address_key)
);
CREATE TABLE IF NOT EXISTS iris_requests (
    id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL UNIQUE,
    customer_id TEXT REFERENCES customers(id),
    department TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    card TEXT NOT NULL,
    confirmation TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS iris_requests_queue ON iris_requests(department, status, created_at);
'''


AFFIRMATIVE = re.compile(
    r'(?:да(?: (?:все верно|конечно|согласен|согласна|давай(?:те)?|пожалуйста|подтверждаю|передавайте|соединяйте))?'
    r'|все верно|конечно|давай(?:те)?(?: передавайте| соединяйте)?|согласен|согласна|подтверждаю|соединяйте'
    r'|(?:передайте|создайте|оформите)(?: заявку)?(?: пожалуйста)?)'
)


def consent_words(text):
    return ' '.join(re.findall(r'[а-яa-z0-9]+', text.casefold().replace('ё', 'е')))


def is_affirmative(text):
    return isinstance(text, str) and len(text) <= 160 and bool(AFFIRMATIVE.fullmatch(consent_words(text)))


def safe_transcript(text):
    if not isinstance(text, str) or not text.strip() or re.fullmatch(r'[\s0-9-]+', text):
        return ''
    return re.sub(r'(?<![0-9])[0-9]{6}(?![0-9])', '[скрыто]', text).strip()


def normalize_phone(number):
    if not isinstance(number, str):
        return None
    number = re.sub(r'[\s().-]', '', number)
    if re.fullmatch(r'[+]7[0-9]{10}', number):
        return number
    if re.fullmatch(r'[78][0-9]{10}', number):
        return '+7' + number[1:]
    if re.fullmatch(r'[0-9]{10}', number):
        return '+7' + number
    return None


def pin_hash(pin, salt):
    return hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), 200_000).hex()


def handoff_items(card, field):
    items = card.get(field)
    if not isinstance(items, list):
        return []
    return [re.sub(r'(?<![0-9])[0-9]{6}(?![0-9])', '[скрыто]', item.strip()[:300])
            for item in items[:12] if isinstance(item, str) and item.strip()]


def record_check(session, key, text, source):
    if session is not None and text:
        session.checks[key] = {
            'text': text, 'source': source, 'checked_at': datetime.now(timezone.utc).isoformat(),
        }


@dataclass
class Session:
    phone: str | None
    customer_id: str | None
    verified: bool = False
    draft: dict | None = None
    spoken_version: int | None = None
    saved_id: str | None = None
    saved_ticket: dict | None = None
    version: int = 0
    checks: dict = field(default_factory=dict)
    transcript: deque = field(default_factory=lambda: deque(maxlen=24))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Database:
    def __init__(self, path):
        self.uri = Path(path).resolve().as_uri()

    def connect(self, mode):
        db = sqlite3.connect(f'{self.uri}?mode={mode}', uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        return db

    def initialize(self):
        with closing(self.connect('rw')) as db, db:
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
            db.executemany('UPDATE iris_requests SET department=? WHERE department=?',
                           ((new, old) for old, new in LEGACY_DEPARTMENTS.items()))

    def lookup(self, number):
        if number is None:
            return None, False, None, None
        with closing(self.connect('ro')) as db:
            rows = db.execute('''SELECT c.*, v.customer_id IS NOT NULL AS has_pin FROM customers c
                                LEFT JOIN iris_verification v ON v.customer_id = c.id
                                WHERE c.phone_e164 = ? AND c.is_test = 1 LIMIT 2''', (number,)).fetchall()
        if len(rows) != 1:
            return None, False, None, None
        row = rows[0]
        name = None
        if {'first_name', 'contract_number', 'email'} <= set(row.keys()):
            contract = row['contract_number'] or ''
            domain = (row['email'] or '').rsplit('@', 1)[-1].lower()
            if re.fullmatch(r'DEMO[-_ ]?[0-9]+', contract, re.IGNORECASE) and domain.endswith('.test'):
                name = row['first_name']
        address = None
        if {'city', 'address'} <= set(row.keys()) and row['city'] and row['address']:
            address = f"{row['city']}, {row['address']}"
        return row['id'], bool(row['has_pin']), name, address

    def verify(self, customer_id, pin):
        now = datetime.now(timezone.utc).timestamp()
        with closing(self.connect('rw')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM iris_verification WHERE customer_id = ?', (customer_id,)).fetchone()
            if row is None:
                return 'verification_unavailable'
            if row['locked_until'] > now:
                return 'verification_locked'
            if hmac.compare_digest(pin_hash(pin, row['salt']), row['pin_hash']):
                db.execute('UPDATE iris_verification SET failures=0, locked_until=0 WHERE customer_id=?', (customer_id,))
                return 'verified'
            failures = row['failures'] + 1
            locked = failures >= 3
            db.execute('UPDATE iris_verification SET failures=?, locked_until=? WHERE customer_id=?',
                       (0 if locked else failures, now + 900 if locked else 0, customer_id))
            return 'verification_locked' if locked else 'incorrect_pin'

    def details(self, customer_id, kind):
        with closing(self.connect('ro')) as db:
            authorized = db.execute('SELECT 1 FROM customers WHERE id=? AND is_test=1', (customer_id,)).fetchone()
            if authorized is None:
                return None
            if kind == 'balance':
                row = db.execute('SELECT balance_rub, debt_rub, last_payment_at FROM account_balances WHERE customer_id=?',
                                 (customer_id,)).fetchone()
                return dict(row) if row else None
            if kind == 'payments':
                return [dict(row) for row in db.execute('''SELECT amount_rub, status, occurred_at FROM iris_payments
                    WHERE customer_id=? ORDER BY occurred_at DESC LIMIT 10''', (customer_id,))]
            customer = db.execute('SELECT * FROM customers WHERE id=? AND is_test=1', (customer_id,)).fetchone()
            if customer is None:
                return None
            if kind == 'incidents':
                return [dict(row) for row in db.execute('''SELECT i.title, i.status, i.eta, i.description
                    FROM incidents i JOIN iris_incident_addresses a ON a.incident_id=i.id
                    WHERE a.address_key=? AND i.is_test=1 AND i.status IN ('investigating','in_progress')
                    ORDER BY i.started_at DESC LIMIT 10''', (address_key(f"{customer['city']}, {customer['address']}"),))]
            services = db.execute('''SELECT t.name AS tariff, t.speed_mbps, t.monthly_fee_rub,
                s.service_status, s.line_status FROM customer_services s JOIN tariffs t ON t.id=s.tariff_id
                WHERE s.customer_id=? ORDER BY s.id''', (customer_id,))
            return {'customer_status': customer['customer_status'], 'services': [dict(row) for row in services]}

    def save_ticket(self, ticket_id, call_id, customer_id, phone, draft, consent):
        with closing(self.connect('rw')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT id FROM iris_requests WHERE call_id=?', (call_id,)).fetchone()
            if previous:
                return previous['id']
            card = dict(draft['card'])
            if customer_id is not None:
                customer = db.execute('SELECT full_name FROM customers WHERE id=? AND is_test=1', (customer_id,)).fetchone()
                if customer is None:
                    return None
                card['full_name'] = customer['full_name']
            card['callback_phone'] = card.get('callback_phone') or phone
            now = datetime.now(timezone.utc).isoformat()
            db.execute('''INSERT INTO iris_requests
                (id,call_id,customer_id,department,category,description,card,confirmation,status,updated_at,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (ticket_id, call_id, customer_id, draft['department'],
                draft['category'], draft['description'], json.dumps(card, ensure_ascii=False),
                json.dumps(consent, ensure_ascii=False), 'queued', now, now))
            if customer_id is not None:
                db.execute('''INSERT INTO support_tickets (id,customer_id,category,description,status,created_at)
                    VALUES (?,?,?,?,'new',?)''', (ticket_id, customer_id, draft['category'], draft['description'], now))
        return ticket_id

    def transition(self, ticket_id, old, new):
        if new not in TRANSITIONS.get(old, set()):
            return False
        with closing(self.connect('rw')) as db, db:
            now = datetime.now(timezone.utc).isoformat()
            result = db.execute('UPDATE iris_requests SET status=?, updated_at=? WHERE id=? AND status=?',
                                (new, now, ticket_id, old))
            if not result.rowcount:
                return db.execute('SELECT 1 FROM iris_requests WHERE id=? AND status=?',
                                  (ticket_id, new)).fetchone() is not None
            if new in ('queued', 'in_progress', 'closed'):
                legacy = 'new' if new == 'queued' else new
                db.execute('UPDATE support_tickets SET status=? WHERE id=?', (legacy, ticket_id))
        return True


def create_backend(path, catalog_path=None, coverage_path=None):
    database = Database(path)
    catalog = Catalog(catalog_path, coverage_path)
    sessions = {}
    app = web.Application(client_max_size=16384)

    async def handle(request):
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        call_id = body.get('call_id')
        if not isinstance(call_id, str) or not re.fullmatch(r'[a-f0-9]{32}', call_id):
            raise web.HTTPBadRequest()
        action = request.match_info['action']
        session = sessions.get(call_id)
        if session is None:
            status = await dispatch(action, call_id, body)
        else:
            async with session.lock:
                status = await dispatch(action, call_id, body)
        return web.json_response(status)

    async def dispatch(action, call_id, body):
        if action == 'start':
            phone = normalize_phone(body.get('phone'))
            if body.get('crm') is True:
                sessions.setdefault(call_id, Session(phone, None))
                return {'status': 'ready'}
            try:
                customer_id, has_pin, first_name, service_address = await asyncio.to_thread(database.lookup, phone)
            except sqlite3.Error:
                sessions[call_id] = Session(phone, None)
                return {'status': 'unavailable'}
            sessions.setdefault(call_id, Session(phone, customer_id,
                                                 verified=bool(customer_id and body.get('use_caller_phone') is True)))
            result = {'status': 'found' if customer_id else 'unknown', 'can_verify': has_pin}
            if first_name:
                result['first_name'] = first_name
            if service_address and body.get('use_caller_phone') is True:
                result['service_address'] = service_address
            return result
        session = sessions.get(call_id)
        if action == 'end':
            sessions.pop(call_id, None)
            return {'status': 'ended'}
        if action in ('get_tariffs', 'recommend_tariff', 'check_connection_availability'):
            result = await asyncio.to_thread(catalog.query, action, body)
            if action == 'check_connection_availability':
                coverage = {
                    'available': 'Подключение по указанному адресу доступно.',
                    'unavailable': 'Подключение по указанному адресу недоступно.',
                }
                if session is not None:
                    session.checks.pop(action, None)
                record_check(session, action, coverage.get(result['status']), 'Проверка адреса')
            return result
        if session is None:
            return {'status': 'session_unavailable'}
        if action == 'clear_address_checks':
            for key in ('incidents', 'check_connection_availability'):
                session.checks.pop(key, None)
            if not session.saved_id:
                session.draft = None
                session.spoken_version = None
            return {'status': 'cleared'}
        if action == 'transcript':
            text = safe_transcript(body.get('text'))
            role = body.get('role')
            if role in ('user', 'assistant') and text:
                session.transcript.append({'role': role, 'text': text[:360]})
            return {'status': 'recorded'}
        if action == 'crm_checked':
            kind = body.get('action_name')
            if kind not in CRM_CHECKS:
                return {'status': 'invalid_action'}
            message = CRM_CHECKS[kind]
            if kind == 'incidents' and not body.get('has_entries'):
                message = 'По адресу нет зарегистрированных активных аварий.'
            record_check(session, kind, message, 'CRM SkyNet')
            return {'status': 'recorded'}
        if action == 'verify':
            pin = body.get('pin')
            if not isinstance(pin, str) or not re.fullmatch(r'[0-9]{6}', pin):
                return {'status': 'incorrect_pin'}
            result = await asyncio.to_thread(database.verify, session.customer_id, pin)
            session.verified = result == 'verified'
            return {'status': result}
        if action == 'revoke':
            session.verified = False
            session.customer_id = None
            for key in ('details', 'balance', 'payments', 'incidents', 'check_connection_availability'):
                session.checks.pop(key, None)
            if not session.saved_id:
                session.draft = None
            session.spoken_version = None
            return {'status': 'revoked'}
        if action in ('details', 'balance', 'payments', 'incidents'):
            if not session.verified:
                return {'status': 'verification_required'}
            result = await asyncio.to_thread(database.details, session.customer_id, action)
            session.checks.pop(action, None)
            if result is not None:
                checked = {
                    'details': 'Проверены данные договора и состояние подключённых услуг.',
                    'balance': 'Проверен баланс по договору.',
                    'payments': 'Проверена история платежей по договору.',
                    'incidents': 'По адресу зарегистрированы активные аварии.' if result else
                                 'По адресу нет зарегистрированных активных аварий.',
                }
                record_check(session, action, checked[action], 'База абонентов SkyNet')
            return {'status': 'found' if result else 'unavailable', 'data': result}
        if action == 'prepare_ticket':
            if session.saved_id:
                return {'status': 'already_saved', 'ticket_id': session.saved_id}
            department, category, description = (body.get(key) for key in ('department', 'category', 'description'))
            if department not in DEPARTMENTS or category not in CATEGORIES or not isinstance(description, str) or not 5 <= len(description.strip()) <= 600:
                return {'status': 'invalid_draft'}
            card = body.get('card')
            if not isinstance(card, dict):
                return {'status': 'invalid_draft'}
            spoken = body.get('spoken_description')
            if not isinstance(spoken, str) or not 8 <= len(spoken.strip()) <= 280:
                spoken = description
            session.version += 1
            version = session.version
            session.draft = {'version': version, 'department': department, 'category': category,
                             'description': description.strip(), 'spoken_description': spoken.strip(), 'card': card}
            session.spoken_version = None
            return {'status': 'draft', 'version': version, 'description': spoken.strip(), 'department': department}
        if action == 'mark_spoken':
            if session.draft and session.draft['version'] == body.get('version'):
                session.spoken_version = body['version']
                return {'status': 'spoken'}
            return {'status': 'invalid_draft'}
        if action == 'confirm_ticket':
            if session.saved_ticket is not None:
                return session.saved_ticket
            consent = body.get('consent')
            if (not session.draft or session.spoken_version != session.draft['version'] or
                    body.get('version') != session.spoken_version or not isinstance(consent, dict) or
                    not isinstance(consent.get('item_id'), str) or not consent['item_id'] or
                    not is_affirmative(consent.get('text'))):
                return {'status': 'confirmation_required'}
            ticket_id = 'IRIS-' + call_id[:12].upper()
            draft = {**session.draft, 'card': {**session.draft['card'], 'recent_dialog': list(session.transcript)}}
            saved = await asyncio.to_thread(database.save_ticket, ticket_id, call_id,
                session.customer_id if session.verified else None, session.phone, draft, consent)
            if saved is None:
                return {'status': 'unavailable'}
            session.saved_id = saved
            unresolved = handoff_items(draft['card'], 'unresolved_questions')
            session.saved_ticket = {
                'status': 'saved', 'ticket_id': saved, 'department': draft['department'],
                'draft': {'description': draft['description'], 'spoken_description': draft['spoken_description'],
                          'verified_facts': list(session.checks.values()),
                          'address': draft['card'].get('address'),
                          'actions_taken': handoff_items(draft['card'], 'actions_taken'),
                          'open_question': unresolved[0] if unresolved else '',
                          'unresolved_questions': unresolved[1:]},
                'confirmation': {'item_id': consent['item_id'], 'text': consent['text']},
            }
            return session.saved_ticket
        if action == 'transfer_state':
            ticket_id, old, new = (body.get(key) for key in ('ticket_id', 'old', 'new'))
            if not session.saved_id or ticket_id != session.saved_id or not isinstance(old, str) or not isinstance(new, str):
                return {'status': 'invalid_transition'}
            changed = await asyncio.to_thread(database.transition, ticket_id, old, new)
            return {'status': new if changed else 'invalid_transition'}
        return {'status': 'unknown_tool'}

    @web.middleware
    async def database_errors(request, handler):
        try:
            return await handler(request)
        except sqlite3.Error:
            raise web.HTTPServiceUnavailable() from None

    app.middlewares.append(database_errors)
    app.router.add_post('/internal/voice/{action}', handle)
    return app
