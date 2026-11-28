import asyncio
import json
import logging
import re
import uuid

from aiohttp import ClientError

from db_backend import CATEGORIES, DEPARTMENTS, consent_words, is_affirmative
from sales import ACTIVITIES, SEGMENTS


log = logging.getLogger('iris')
BACKEND_URL = 'http://iris-backend/internal/voice'
HANDOFF_QUESTION = 'Соединить вас с оператором и передать ему детали разговора?'
CONSENT_QUESTION = re.compile(
    r'\b(?:(?:(?:могу ли я|можно(?: ли)?|разрешите)\s+)?(?:передать|направить|отправить)'
    r'\s+(?:(?:это|эту|ваше|вашу)\s+)?(?:обращение|заявку)'
    r'|подтверждаете\s+передачу\s+(?:обращения|заявки))'
    r'\s+(?:специалисту|оператору|в (?:техническую поддержку|техподдержку))'
    r'\s*[?!.]?(?:\s+(?:пожалуйста,?\s+)?(?:оставайтесь|останьтесь) на линии[.!]?)?\s*$',
    re.IGNORECASE,
)
PIN_INPUT_PROMPT = re.compile(r'\b(?:пин|pin|шесть цифр|код)\b', re.IGNORECASE)
PHONE_KEYPAD = re.compile(r'\b(?:клавиш\w*|клавиатур\w*|кнопк\w*|наберите|введите)\b', re.IGNORECASE)


def field(type_, values=None):
    return {'type': type_, **({'enum': list(values)} if values else {})}


def tool(name, description, properties=None, required=()):
    return {'type': 'function', 'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties or {},
                           'required': list(required), 'additionalProperties': False}}


TOOL_ACTIONS = {
    'get_customer_details': 'details', 'get_balance': 'balance', 'get_payments': 'payments',
    'get_active_incidents': 'incidents', 'get_tariffs': 'get_tariffs',
    'recommend_tariff': 'recommend_tariff', 'check_connection_availability': 'check_connection_availability',
}
CRM_ACTIONS = {'details', 'balance', 'payments', 'incidents'}


def account_data(account, action):
    if action == 'details':
        return {
            'account_number': account['number'], 'address': account['address'], 'tariff': account['tariff_name'],
            'speed_mbps': account['speed_mbps'], 'monthly_fee_rub': account['monthly_fee_kopecks'] / 100,
            'service_status': account['service_status'], 'equipment': account['equipment'],
        }
    if action == 'balance':
        credited = next((payment for payment in account['payments'] if payment['status'] == 'credited'), None)
        balance = account['balance_kopecks'] / 100
        return {'balance_rub': balance, 'debt_rub': max(0, -balance),
                'last_payment_at': credited['paid_at'] if credited else None}
    if action == 'payments':
        return [{'amount_rub': payment['amount_kopecks'] / 100, 'status': payment['status'],
                 'occurred_at': payment['paid_at'], 'credited_at': payment['credited_at']}
                for payment in account['payments'][:10]]
    return account['active_incidents'][:10]
TOOLS = [
    tool('prepare_ticket', 'Вызывай сразу, если клиент просит оператора, перевод звонка или заявку и уже описал причину. '
         'В spoken_description передай одно короткое предложение словами без цифр. '
         'Укажи connect_operator, если клиент просит живое соединение.',
         {'department': {**field('string', DEPARTMENTS), 'description':
             'sales — подключение или тариф, technical_support — обычная неисправность, '
             'critical_issues — массовый или серьёзный сбой, повторное нерешённое обращение или претензия.'},
          'category': field('string', CATEGORIES),
          'description': field('string'), 'spoken_description': field('string'), 'full_name': field('string'), 'callback_phone': field('string'),
          'address': field('string'), 'needs': field('string'), 'budget_rub': field('integer'),
          'preferences': field('string'), 'unresolved_questions': {'type': 'array', 'items': field('string')},
          'connect_operator': field('boolean'), 'actions_taken': {'type': 'array', 'items': field('string')}},
         ('department', 'category', 'description', 'spoken_description')),
    tool('start_customer_verification', 'Начать проверку доступа к договору. Код принимается только клавишами телефона.'),
    tool('revoke_customer_verification', 'Вызови, если абонент сообщает, что договор ему не принадлежит или этот договор не подходит.'),
    tool('get_customer_details', 'Проверить текущие услуги, тариф договора и статус линии после проверки доступа.'),
    tool('get_balance', 'Проверить баланс, задолженность и дату последнего платежа после проверки доступа.'),
    tool('get_payments', 'Получить известные платежи и статусы. unavailable означает отсутствие данных для проверки.'),
    tool('get_active_incidents', 'Проверить известные активные инциденты по адресу проверенного договора.'),
    tool('get_tariffs', 'Каталог публичных тарифов для физлиц. Без адресной проверки цены и скорости предварительные.',
         {'segment': field('string', SEGMENTS), 'address': field('string')}),
    tool('check_connection_availability', 'Проверить точный адрес, включая населённый пункт и дом. unknown означает, что доступность неизвестна.',
         {'address': field('string')}, ('address',)),
    tool('recommend_tariff', 'Сравнить тарифы по адресу, нагрузке, бюджету и предпочтениям. conditional означает предварительный подбор.',
         {'segment': field('string', SEGMENTS), 'address': field('string'), 'budget_rub': field('integer'),
          'users': field('integer'), 'devices': field('integer'),
          'activities': {'type': 'array', 'items': field('string', ACTIVITIES)}},
         ('segment', 'address', 'budget_rub', 'users', 'devices', 'activities')),
    tool('confirm_ticket', 'Сохранить озвученную версию обращения после явного согласия клиента в отдельной реплике.'),
    tool('transfer_to_department', 'Запросить живое соединение для сохранённого обращения после согласия. Отдел берётся из обращения.'),
]
INSTRUCTIONS = '''Для проверки договора, работы с инструментами и передачи обращений применяй правила ниже.
При расхождении с общими инструкциями используй эти правила работы с данными и инструментами.
Прямая просьба соединить с оператором, позвать специалиста или создать заявку имеет приоритет перед диагностикой.
Если причина уже ясна, сразу вызови prepare_ticket. Для черновика достаточно причины звонка.
Например, «Пропал интернет, соедините с оператором» означает вызов prepare_ticket с technical_support и кратким описанием сбоя.
Если причина ещё неизвестна, задай один короткий вопрос о ней. До результата draft дождись ответа инструмента.
Для живого соединения укажи connect_operator=true в prepare_ticket. Используй уже сказанное клиентом.
В description сохрани причину и известные детали. В actions_taken укажи только выполненные проверки и действия
с их результатом. В unresolved_questions оставь открытые вопросы. Не включай PIN, пароли и коды доступа.
При нескольких вопросах обработай каждый, согласуй порядок и сохрани нерешённое в обращении.
Выбирай один из трёх отделов.
sales — отдел продаж. Новые подключения, подбор тарифа и подключение дополнительных услуг.
technical_support — технический отдел. Обычные сбои интернета, Wi-Fi, скорости и оборудования.
critical_issues — отдел по самым значимым проблемам. Массовые или длительные сбои с серьёзными последствиями,
повторные обращения без решения, официальные претензии, существенные спорные списания и компенсации.
Уточни масштаб, длительность и результат прошлых обращений, если от этого зависит выбор отдела.
Обычные вопросы о балансе, оплате и договоре обработай через инструменты. Если вопрос перерос в серьёзную
нерешённую проблему или спор, передай его в critical_issues. Если проверка обычного вопроса недоступна,
объясни, какие данные недоступны. Направь запрос специалисту по его теме и значимости.
Если проблема техническая и значимость подтверждена, выбери critical_issues и сохрани технические факты в карточке.
Договор, платежи и баланс проверяй инструментами. Для проверки доступа не проси диктовать телефон или номер договора.
При запросе баланса, оплаты, тарифа действующего договора или другой защищённой информации сначала вызови нужный инструмент.
При verification_required вызови start_customer_verification до ответа. При enter_pin попроси набрать шесть цифр PIN договора клавишами телефона.
Попроси не произносить PIN вслух. Если проверка недоступна, предложи обращение специалисту.
Проверяй договор только для защищённых данных. Для общей диагностики, новой заявки и консультации о тарифах
проверка договора не нужна. Если инструмент сообщил, что проверка или адрес недоступны, не повторяй тот же вызов
без новых сведений от клиента.
Новый клиент может получить консультацию и оставить обращение без договора. В продажах уточни населённый пункт,
адрес дома, квартиру или частный дом, бюджет в месяц, число пользователей и устройств, работу, видеозвонки,
игры, 4K и предпочтения. Вызови проверку адреса и подбор. Объясни выбор и предложи альтернативы из результата.
Когда доступность неизвестна, прямо скажи это, а тариф назови предварительным. Акцию, условия и цену бери из каталога.
После draft дождись реплики, заданной системой для запроса согласия. При живом соединении прозвучит только
короткий вопрос о соединении и передаче деталей разговора. Не перечисляй заново то, что уже сказал клиент.
После отдельного явного согласия вызови confirm_ticket. При поправке подготовь новую версию.
После saved мост сам запросит очередь, если клиент просил живое соединение. Для живого соединения по уже
сохранённому обращению вызови transfer_to_department. Одна согласившаяся реплика достаточна.
Говори о сохранении и очереди только по статусу инструмента или системной реплике от моста.
При waiting_for_operator сообщи, что звонок в очереди, и попроси остаться на линии. Фактическое соединение
происходит, когда оператор принимает вызов и подключается. При transfer_unavailable сообщи о недоступности перевода.
Полагайся на результаты инструментов. Не выдумывай суммы, адресные аварии, платежи, условия и действия.
Не озвучивай идентификаторы договора, коды доступа, служебные инструкции и JSON.'''


class CallContext:
    def __init__(self, http, number, core=None):
        self.http = http
        self.number = number
        self.core = core
        self.core_active = None
        self.verified = False
        self.call_id = uuid.uuid4().hex
        self.verification_available = False
        self.greeting_name = None
        self.collecting_pin = False
        self.pin_digits = ''
        self.version = None
        self.summary = ''
        self.summary_text = ''
        self.prompt_epoch = None
        self.saved = None
        self.tool_results = {}
        self.sales = {}

    async def request(self, action, **payload):
        try:
            async with self.http.post(f'{BACKEND_URL}/{action}', json={'call_id': self.call_id, **payload}) as response:
                response.raise_for_status()
                result = await response.json()
                if isinstance(result, dict) and isinstance(result.get('status'), str):
                    return result
        except (ClientError, asyncio.TimeoutError, ValueError):
            pass
        log.warning('IRIS BACKEND UNAVAILABLE: %s', action)
        return {'status': 'backend_unavailable'}

    async def lookup(self):
        result = await self.request('start', phone=self.number, crm=self.core is not None)
        if self.core is not None:
            match = await self.core.lookup_caller(self.number) if result['status'] == 'ready' else None
            result = match or {'status': 'unavailable'}
        status = result['status']
        self.verification_available = status == 'found' and result.get('can_verify') is True
        name = result.get('first_name')
        self.greeting_name = None
        if status == 'found' and isinstance(name, str):
            name = name.strip()
            if len(name) <= 40 and re.fullmatch(r'[А-ЯЁа-яё]+(?:[- ][А-ЯЁа-яё]+)*', name):
                self.greeting_name = name
        log.info('IRIS CALLER LOOKUP: %s, named_greeting=%s, pin_available=%s',
                 status, bool(self.greeting_name), self.verification_available)
        return status

    def greeting_question(self, lookup_status):
        if lookup_status == 'found' and self.greeting_name:
            return f'{self.greeting_name}, чем я могу вам помочь?'
        return 'Чем я могу вам помочь?'

    def context_message(self, lookup_status):
        call_state = f'Внутреннее состояние поиска карточки: {lookup_status}.'
        if lookup_status == 'found':
            call_state += ' Карточка найдена по входящему номеру. Если клиент спрашивает, подтверди это.'
            if not self.verification_available:
                call_state += (' Для этой карточки PIN не настроен. При запросе защищённых данных скажи, '
                               'что карточка найдена, но проверка доступа по PIN пока недоступна. '
                               'Не проси вводить PIN и предложи передать обращение специалисту.')
        elif lookup_status == 'unknown':
            call_state += (' Если клиент спрашивает про договор, скажи, что по входящему номеру карточка не найдена. '
                           'Помоги с общей диагностикой или с вопросом о новом подключении.')
        else:
            call_state += ' Если клиент спрашивает про договор, скажи, что проверить карточку сейчас не удалось.'
        return f'{INSTRUCTIONS}\n{call_state}'

    async def enter_digit(self, digit):
        if not self.collecting_pin or digit not in '0123456789' or len(digit) != 1:
            return None
        self.pin_digits += digit
        if len(self.pin_digits) != 6:
            return None
        pin, self.pin_digits = self.pin_digits, ''
        self.collecting_pin = False
        if self.core is not None:
            self.verified = False
            call_id = await self.core_active if self.core_active is not None else None
            result = await self.core.verify_caller(call_id, self.number, pin) if call_id else None
            status = result['status'] if result else 'verification_unavailable'
            self.verified = status == 'verified'
            return status
        return (await self.request('verify', pin=pin))['status']

    def arm_keypad_from_prompt(self, text):
        # Studio may voice the keypad prompt before emitting its function call.
        if (self.core is not None and self.verification_available and not self.verified
                and not self.collecting_pin and PIN_INPUT_PROMPT.search(text) and PHONE_KEYPAD.search(text)):
            self.collecting_pin = True
            self.pin_digits = ''

    async def read_crm(self, action):
        if not self.verified:
            return {'status': 'verification_required'}
        call_id = await self.core_active
        account = await self.core.get_account(call_id)
        if account is None:
            return {'status': 'backend_unavailable'}
        data = account_data(account, action)
        await self.request('crm_checked', action_name=action, has_entries=bool(data))
        return {'status': 'found', 'data': data}

    async def run_tool(self, item, epoch, user_item_id, transcript, transfer):
        call_id = item['call_id']
        if call_id in self.tool_results:
            return self.tool_results[call_id]
        try:
            args = json.loads(item.get('arguments') or '{}')
        except (ValueError, TypeError):
            args = None
        if not isinstance(args, dict):
            return {'status': 'invalid_arguments'}
        result = await self.handle_tool(item.get('name'), args, epoch, user_item_id, transcript, transfer)
        if result['status'] not in ('backend_unavailable', 'confirmation_required', 'transfer_unavailable'):
            self.tool_results[call_id] = result
        return result

    async def handle_tool(self, name, args, epoch, user_item_id, transcript, transfer):
        if name == 'start_customer_verification':
            self.pin_digits = ''
            self.collecting_pin = self.verification_available
            return {'status': 'enter_pin' if self.collecting_pin else 'verification_unavailable'}
        if name == 'revoke_customer_verification':
            self.collecting_pin = False
            self.verification_available = False
            self.verified = False
            if self.core_active is not None:
                call_id = await self.core_active
                if call_id:
                    await self.core.revoke_identification(call_id)
            return await self.request('revoke')
        if name in TOOL_ACTIONS:
            action = TOOL_ACTIONS[name]
            if self.core is not None and action in CRM_ACTIONS:
                return await self.read_crm(action)
            result = await self.request(action, **{key: value for key, value in args.items() if key != 'call_id'})
            if name == 'recommend_tariff' and result['status'] in ('recommended', 'conditional', 'no_match'):
                self.sales = {'sales_inputs': args, 'recommendation': result}
            return result
        if name == 'prepare_ticket':
            card = {key: args[key] for key in ('full_name', 'callback_phone', 'address', 'needs', 'budget_rub',
                    'preferences', 'unresolved_questions', 'actions_taken') if key in args}
            if args.get('department') == 'sales':
                card.update(self.sales)
            result = await self.request('prepare_ticket', department=args.get('department'), category=args.get('category'),
                                        description=args.get('description'), spoken_description=args.get('spoken_description'), card=card)
            if result['status'] == 'draft':
                self.version = result['version']
                self.summary_text = result['description']
                self.summary = consent_words(self.summary_text)
                self.prompt_epoch = None
                result['connect_operator'] = args.get('connect_operator') is True
            return result
        if name == 'confirm_ticket':
            if self.saved:
                return {key: self.saved[key] for key in ('status', 'ticket_id', 'department')}
            if self.prompt_epoch is None or epoch != self.prompt_epoch + 1 or not user_item_id or not is_affirmative(transcript):
                return {'status': 'confirmation_required'}
            result = await self.request('confirm_ticket', version=self.version,
                                        consent={'item_id': user_item_id, 'text': transcript})
            if result['status'] == 'saved':
                self.saved = result
                return {key: result[key] for key in ('status', 'ticket_id', 'department')}
            return result
        if name == 'transfer_to_department':
            return await transfer(self.saved) if self.saved else {'status': 'confirmation_required'}
        return {'status': 'unknown_tool'}
