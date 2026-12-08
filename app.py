"""АгроКонтур: учебная система заявок на обслуживание техники и оборудования в АПК (Flask + SQLite)."""
from __future__ import annotations

import argparse
import csv
import io
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, g, jsonify, request, session
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

ROOT = Path(__file__).resolve().parent
# Справочники значений: ключ хранится в базе и передаётся в API, название показывается людям.
PRIORITIES = {'low': 'Низкий', 'normal': 'Обычный', 'high': 'Высокий', 'critical': 'Критический'}
STATUSES = {'new': 'Новая', 'assigned': 'Назначена', 'in_progress': 'В работе',
            'done': 'Выполнена', 'closed': 'Закрыта'}
KINDS = {'repair': 'Ремонт', 'maintenance': 'Плановое ТО', 'seasonal': 'Подготовка к сезону'}
CATEGORIES = {'tractor': 'Тракторы', 'harvester': 'Уборочная техника',
              'field': 'Посевная и почвообрабатывающая техника', 'livestock': 'Оборудование ферм',
              'grain': 'Зерноток и хранение зерна', 'irrigation': 'Мелиорация и орошение'}
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('dispatcher','mechanic')),
 position TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assets (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL,
 category TEXT NOT NULL CHECK(category IN ('tractor','harvester','field','livestock','grain','irrigation')),
 location TEXT NOT NULL, inventory_no TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
 asset_id INTEGER NOT NULL REFERENCES assets(id),
 kind TEXT NOT NULL CHECK(kind IN ('repair','maintenance','seasonal')),
 downtime INTEGER NOT NULL DEFAULT 0 CHECK(downtime IN (0,1)),
 site TEXT NOT NULL DEFAULT '',
 priority TEXT NOT NULL CHECK(priority IN ('low','normal','high','critical')),
 status TEXT NOT NULL CHECK(status IN ('new','assigned','in_progress','done','closed')),
 assignee_id INTEGER REFERENCES users(id), created_by INTEGER NOT NULL REFERENCES users(id),
 resolution TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
 CHECK((status='new' AND assignee_id IS NULL) OR (status!='new' AND assignee_id IS NOT NULL)),
 CHECK(status NOT IN ('done','closed') OR resolution != '')
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id),
 actor_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL,
 body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_assignee ON tickets(assignee_id, status);
CREATE INDEX IF NOT EXISTS tickets_asset ON tickets(asset_id);
CREATE INDEX IF NOT EXISTS events_ticket ON events(ticket_id, id);
"""
TICKET_SELECT = """SELECT t.*, a.name asset_name, a.category asset_category, a.location,
 a.inventory_no, u.name assignee_name FROM tickets t JOIN assets a ON a.id=t.asset_id
 LEFT JOIN users u ON u.id=t.assignee_id"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def ticket_number(ticket_id):
    return f'АК-{ticket_id:04d}'


def ticket_json(row):
    ticket = dict(row)
    ticket['downtime'] = bool(ticket['downtime'])
    return ticket


class APIError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=10000')
    return db


def initialize(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)


def create_app(config=None):
    app = Flask(__name__, static_folder='static')
    data = Path(os.environ.get('AGROKONTUR_DATA_DIR', ROOT / 'data'))
    data.mkdir(parents=True, exist_ok=True)
    # The secret must survive a server restart, but must never go into Git.
    secret_path = data / 'session.key'
    if config and config.get('SECRET_KEY'):
        secret = config['SECRET_KEY']
    else:
        try:
            fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            secret = secret_path.read_text().strip()
        else:
            secret = secrets.token_hex(32)
            with os.fdopen(fd, 'w') as f:
                f.write(secret)
    app.config.update(SECRET_KEY=secret, DATABASE=str(data / 'agrokontur.sqlite'),
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=os.environ.get('AGROKONTUR_HTTPS') == '1',
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
                      MAX_CONTENT_LENGTH=32768)
    if config:
        app.config.update(config)
    initialize(app.config['DATABASE'])
    failures = {}
    failure_lock = threading.Lock()

    def db():
        if 'db' not in g:
            g.db = connect(app.config['DATABASE'])
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop('db', None)
        if connection:
            connection.close()

    def csrf():
        if 'csrf' not in session:
            session['csrf'] = secrets.token_urlsafe(32)
        return session['csrf']

    def current_user():
        row = db().execute('SELECT id,name,username,role,position FROM users WHERE id=?',
                           (session.get('user_id'),)).fetchone()
        return dict(row) if row else None

    @app.before_request
    def protect_mutations():
        if request.path.startswith('/api/') and request.method in {'POST', 'PATCH', 'PUT', 'DELETE'}:
            token = request.headers.get('X-CSRF-Token', '')
            if not token or not secrets.compare_digest(token, session.get('csrf', '')):
                raise APIError('Сессия устарела. Обнови страницу и повтори действие.', 403)
            origin = request.headers.get('Origin')
            if origin and origin.rstrip('/') != request.host_url.rstrip('/'):
                raise APIError('Запрос с другого сайта отклонён.', 403)

    @app.after_request
    def headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['Content-Security-Policy'] = ("default-src 'self'; img-src 'self' data:; "
            "style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'; form-action 'self'")
        if request.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.errorhandler(APIError)
    def api_error(error):
        return jsonify(error=error.message), error.status

    @app.errorhandler(HTTPException)
    def http_error(error):
        messages = {400: 'Некорректный запрос.', 404: 'Не найдено.', 405: 'Метод не поддерживается.',
                    413: 'Запрос слишком большой.', 415: 'Ожидается JSON.'}
        return jsonify(error=messages.get(error.code, 'Ошибка HTTP.')), error.code

    @app.errorhandler(sqlite3.Error)
    def database_error(error):
        app.logger.exception('Database error')
        return jsonify(error='База данных временно недоступна. Повтори запрос.'), 503

    def require_user(role=None):
        def decorator(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                g.user = current_user()
                if not g.user:
                    raise APIError('Войди в систему.', 401)
                if role and g.user['role'] != role:
                    raise APIError('Недостаточно прав для этого действия.', 403)
                return fn(*args, **kwargs)
            return wrapped
        return decorator

    def body(allowed):
        value = request.get_json()
        if not isinstance(value, dict):
            raise APIError('Ожидается JSON-объект.')
        if set(value) - set(allowed):
            raise APIError('Запрос содержит неизвестные поля.')
        return value

    def text_field(value, name, maximum, minimum=1):
        if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
            limit = f'до {maximum}' if minimum == 0 else f'от {minimum} до {maximum}'
            raise APIError(f'{name}: требуется текст длиной {limit} символов.')
        value = value.strip()
        if any(ord(c) < 32 and c not in '\n\r\t' for c in value):
            raise APIError(f'{name}: недопустимые управляющие символы.')
        return value

    def integer(value, name):
        if type(value) is not int or not 1 <= value <= 9223372036854775807:
            raise APIError(f'{name}: требуется положительное целое число.')
        return value

    def choice(value, options, message):
        # Значение принимается только из закрытого справочника, а не как свободный текст.
        if not isinstance(value, str) or value not in options:
            raise APIError(message)
        return value

    def flag(value, name):
        # 1, "да" или "true" строкой не превращаются в признак: нужен именно JSON true/false.
        if type(value) is not bool:
            raise APIError(f'{name}: требуется значение true или false.')
        return value

    def assignee(value):
        if value is None:
            return None
        integer(value, 'Исполнитель')
        row = db().execute("SELECT id FROM users WHERE id=? AND role='mechanic'", (value,)).fetchone()
        if not row:
            raise APIError('Выбери существующего механика.')
        return value

    def get_ticket(ticket_id):
        integer(ticket_id, 'Номер заявки')
        row = db().execute(TICKET_SELECT + ' WHERE t.id=?', (ticket_id,)).fetchone()
        if not row:
            raise APIError('Заявка не найдена.', 404)
        ticket = ticket_json(row)
        if g.user['role'] == 'mechanic' and ticket['assignee_id'] != g.user['id']:
            raise APIError('Заявка не найдена.', 404)
        return ticket

    def event(ticket_id, kind, content):
        cursor = db().execute('INSERT INTO events(ticket_id,actor_id,kind,body,created_at) VALUES(?,?,?,?,?)',
                             (ticket_id, g.user['id'], kind, content, now()))
        return cursor.lastrowid

    @app.get('/')
    def index():
        return app.send_static_file('index.html')

    @app.get('/api/session')
    def get_session():
        return jsonify(user=current_user(), csrf_token=csrf())

    @app.post('/api/login')
    def login():
        values = body({'username', 'password'})
        username = text_field(values.get('username'), 'Логин', 80)
        password = text_field(values.get('password'), 'Пароль', 200)
        # Bounded in-memory throttling, suitable for a single-process LAN deployment.
        address = request.remote_addr or 'unknown'
        timestamp = time.monotonic()
        with failure_lock:
            for key in list(failures):
                failures[key] = [t for t in failures[key] if timestamp - t < 300]
                if not failures[key]:
                    del failures[key]
            if len(failures.get(address, [])) >= 10:
                raise APIError('Слишком много попыток входа. Подожди 5 минут.', 429)
            if len(failures) >= 1000 and address not in failures:
                raise APIError('Слишком много попыток входа. Попробуй позже.', 429)
            failures.setdefault(address, []).append(timestamp)
        row = db().execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if not row or not check_password_hash(row['password_hash'], password):
            raise APIError('Неверный логин или пароль.', 401)
        with failure_lock:
            failures.pop(address, None)
        session.clear()
        session['user_id'] = row['id']
        session.permanent = True
        return jsonify(user=current_user(), csrf_token=csrf())

    @app.post('/api/logout')
    def logout():
        body(set())
        session.clear()
        return jsonify(user=None, csrf_token=csrf())

    @app.get('/api/meta')
    @require_user()
    def meta():
        users = db().execute('SELECT id,name,role,position FROM users ORDER BY name')
        assets = db().execute('SELECT id,name,category,location,inventory_no FROM assets ORDER BY category,name')
        return jsonify(users=[dict(r) for r in users], assets=[dict(r) for r in assets])

    @app.get('/api/tickets')
    @require_user()
    def list_tickets():
        query, params = TICKET_SELECT, ()
        if g.user['role'] == 'mechanic':
            query += ' WHERE t.assignee_id=?'
            params = (g.user['id'],)
        rows = db().execute(query + ' ORDER BY t.updated_at DESC,t.id DESC', params)
        return jsonify(tickets=[ticket_json(r) for r in rows])

    @app.get('/api/tickets/<int:ticket_id>')
    @require_user()
    def detail(ticket_id):
        ticket = get_ticket(ticket_id)
        events = db().execute('''SELECT e.id,e.kind,e.body,e.created_at,u.name actor_name
                                 FROM events e JOIN users u ON u.id=e.actor_id
                                 WHERE e.ticket_id=? ORDER BY e.id''', (ticket_id,))
        return jsonify(ticket=ticket, events=[dict(r) for r in events])

    @app.post('/api/tickets')
    @require_user('dispatcher')
    def create_ticket():
        values = body({'title', 'description', 'asset_id', 'kind', 'priority', 'downtime', 'site', 'assignee_id'})
        title = text_field(values.get('title'), 'Название', 160)
        description = text_field(values.get('description'), 'Описание', 4000)
        asset_id = integer(values.get('asset_id'), 'Техника')
        if not db().execute('SELECT id FROM assets WHERE id=?', (asset_id,)).fetchone():
            raise APIError('Техника не найдена в справочнике.')
        kind = choice(values.get('kind', 'repair'), KINDS, 'Некорректный вид работ.')
        priority = choice(values.get('priority', 'normal'), PRIORITIES, 'Некорректный приоритет.')
        downtime = flag(values.get('downtime', False), 'Простой техники')
        site = text_field(values.get('site', ''), 'Место работ', 200, minimum=0)
        assigned = assignee(values.get('assignee_id'))
        timestamp = now()
        with db():
            cursor = db().execute('''INSERT INTO tickets(title,description,asset_id,kind,downtime,site,
                priority,status,assignee_id,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (title, description, asset_id, kind, int(downtime), site, priority,
                 'assigned' if assigned else 'new', assigned, g.user['id'], timestamp, timestamp))
            ticket_id = cursor.lastrowid
            note = 'Заявка зарегистрирована' + (' и назначена механику' if assigned else '')
            event(ticket_id, 'created', note + ('. Техника в простое.' if downtime else '.'))
        return jsonify(ticket=get_ticket(ticket_id)), 201

    @app.patch('/api/tickets/<int:ticket_id>')
    @require_user()
    def update_ticket(ticket_id):
        values = body({'version', 'assignee_id', 'priority', 'downtime', 'status', 'resolution'})
        version = integer(values.get('version'), 'Версия')
        if len(values) == 1:
            raise APIError('Не указаны изменения.')
        # BEGIN IMMEDIATE keeps permission checks and update in the same transaction.
        db().execute('BEGIN IMMEDIATE')
        try:
            ticket = get_ticket(ticket_id)
            if ticket['version'] != version:
                raise APIError('Заявка уже изменена на другом устройстве. Обнови её и повтори действие.', 409)
            updated = dict(ticket)
            role = g.user['role']
            if role == 'mechanic' and set(values) - {'version', 'status', 'resolution'}:
                raise APIError('Механик может изменять только статус своей заявки и результат работы.', 403)
            if ('priority' in values or 'downtime' in values) and ticket['status'] == 'closed':
                raise APIError('Сначала верни закрытую заявку в работу.')
            if 'priority' in values:
                updated['priority'] = choice(values['priority'], PRIORITIES, 'Некорректный приоритет.')
            if 'downtime' in values:
                updated['downtime'] = flag(values['downtime'], 'Простой техники')
            if 'assignee_id' in values:
                if ticket['status'] not in {'new', 'assigned'}:
                    raise APIError('Исполнителя можно менять только до начала работы.')
                updated['assignee_id'] = assignee(values['assignee_id'])
                updated['status'] = 'assigned' if updated['assignee_id'] else 'new'
            if 'status' in values:
                status = choice(values['status'], STATUSES, 'Некорректный статус.')
                transitions = ({'assigned': {'in_progress'}, 'in_progress': {'done'}} if role == 'mechanic'
                               else {'done': {'closed', 'assigned'}, 'closed': {'assigned'}})
                # Assignment is its own action: avoid ambiguous compound transitions.
                if 'assignee_id' in values or status not in transitions.get(ticket['status'], set()):
                    raise APIError('Такой переход статуса недопустим.')
                updated['status'] = status
                if status == 'done':
                    updated['resolution'] = text_field(values.get('resolution'), 'Результат работы', 4000)
                elif 'resolution' in values:
                    raise APIError('Результат указывается только при завершении работы.')
                if status == 'assigned':
                    updated['resolution'] = ''
            elif 'resolution' in values:
                raise APIError('Результат указывается только при завершении работы.')
            fields = ('assignee_id', 'priority', 'downtime', 'status', 'resolution')
            changes = [k for k in fields if updated[k] != ticket[k]]
            if not changes:
                raise APIError('Заявка не изменилась.')
            cursor = db().execute('''UPDATE tickets SET assignee_id=?,priority=?,downtime=?,status=?,
                resolution=?,updated_at=?,version=version+1 WHERE id=? AND version=?''',
                (updated['assignee_id'], updated['priority'], int(updated['downtime']), updated['status'],
                 updated['resolution'], now(), ticket_id, version))
            if cursor.rowcount != 1:
                raise APIError('Конфликт версий. Обнови заявку.', 409)
            if 'assignee_id' in changes:
                name = db().execute('SELECT name FROM users WHERE id=?', (updated['assignee_id'],)).fetchone()
                event(ticket_id, 'assignment', f"Исполнитель: {name['name'] if name else 'не назначен'}.")
            if 'priority' in changes:
                event(ticket_id, 'priority', f"Приоритет: {PRIORITIES[updated['priority']]}.")
            if 'downtime' in changes:
                event(ticket_id, 'downtime', 'Отмечен простой техники.' if updated['downtime']
                      else 'Отметка о простое техники снята.')
            if 'status' in changes:
                event(ticket_id, 'status', f"{STATUSES[ticket['status']]} → {STATUSES[updated['status']]}.")
                if updated['status'] == 'done':
                    event(ticket_id, 'resolution', updated['resolution'])
            db().commit()
        except Exception:
            db().rollback()
            raise
        return jsonify(ticket=get_ticket(ticket_id))

    @app.post('/api/tickets/<int:ticket_id>/comments')
    @require_user()
    def add_comment(ticket_id):
        values = body({'body'})
        content = text_field(values.get('body'), 'Комментарий', 2000)
        db().execute('BEGIN IMMEDIATE')
        try:
            get_ticket(ticket_id)
            event_id = event(ticket_id, 'comment', content)
            db().commit()
        except Exception:
            db().rollback()
            raise
        row = db().execute('''SELECT e.id,e.kind,e.body,e.created_at,u.name actor_name FROM events e
                             JOIN users u ON u.id=e.actor_id WHERE e.id=?''', (event_id,)).fetchone()
        return jsonify(event=dict(row)), 201

    @app.get('/api/export.csv')
    @require_user('dispatcher')
    def export_csv():
        output = io.StringIO(newline='')
        writer = csv.writer(output, delimiter=';')
        writer.writerow(['Номер', 'Название', 'Вид работ', 'Техника', 'Группа техники', 'Инв. номер',
                         'Место базирования', 'Место работ', 'Простой', 'Приоритет', 'Статус',
                         'Исполнитель', 'Создана (UTC)', 'Обновлена (UTC)', 'Результат'])

        def safe(value):
            value = '' if value is None else str(value)
            return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        for row in db().execute(TICKET_SELECT + ' ORDER BY t.id'):
            writer.writerow([safe(value) for value in (
                ticket_number(row['id']), row['title'], KINDS[row['kind']], row['asset_name'],
                CATEGORIES[row['asset_category']], row['inventory_no'], row['location'],
                row['site'] or row['location'], 'Да' if row['downtime'] else 'Нет',
                PRIORITIES[row['priority']], STATUSES[row['status']], row['assignee_name'],
                row['created_at'], row['updated_at'], row['resolution'])])
        return app.response_class('﻿' + output.getvalue(), mimetype='text/csv',
                                  headers={'Content-Disposition': 'attachment; filename=agrokontur-tickets.csv'})

    return app


DEMO_USERS = [
    (1, 'dispatcher', 'Анна Смирнова', 'dispatcher', 'Диспетчер инженерной службы', 'demo-dispatch-2026'),
    (2, 'mechanic', 'Михаил Волков', 'mechanic', 'Механик МТП', 'demo-mech-2026'),
    (3, 'mechanic2', 'Елена Орлова', 'mechanic', 'Наладчик оборудования МТФ', 'demo-mech2-2026'),
]
DEMO_ASSETS = [
    (1, 'Трактор «Кировец» К-742М', 'tractor', 'МТП · центральная усадьба', 'ТР-0742'),
    (2, 'Трактор «Беларус-1221.2»', 'tractor', 'Отделение № 2 · машинный двор', 'ТР-1221'),
    (3, 'Зерноуборочный комбайн ACROS 595 Plus', 'harvester', 'Ремонтная мастерская · бокс 1', 'КЗ-0595'),
    (4, 'Зерноуборочный комбайн TORUM 785', 'harvester', 'МТП · площадка хранения техники', 'КЗ-0785'),
    (5, 'Посевной комплекс ПК-8,5', 'field', 'МТП · площадка хранения техники', 'ПС-0085'),
    (6, 'Кормосмеситель-раздатчик 12 м³', 'livestock', 'МТФ · кормовой двор', 'ФМ-0012'),
    (7, 'Доильная установка «Ёлочка» 2×12', 'livestock', 'МТФ · доильный зал', 'ФМ-0212'),
    (8, 'Танк-охладитель молока 5 т', 'livestock', 'МТФ · молочный блок', 'ФМ-0050'),
    (9, 'Система активного вентилирования зерна', 'grain', 'Зерноток · склад № 2', 'ЗТ-0002'),
    (10, 'Дождевальная машина «Фрегат»', 'irrigation', 'Орошаемый участок № 3', 'ОР-0003'),
]
# Учебная хронология начала зимы: заявки идут по возрастанию номера и времени создания.
# Поля: название, описание, техника, вид работ, приоритет, статус, исполнитель, простой, место работ,
# минут назад создана, минут до последнего изменения, результат.
DEMO_TICKETS = [
    ('Консервация дождевальной машины на зиму',
     'Перед заморозками слить воду из трубопровода и гидроприводов тележек, открыть дренажные клапаны, '
     'проверить редукторы колёс.', 10, 'seasonal', 'low', 'closed', 2, False, '', 28800, 2880,
     'Вода слита из трубопровода и гидроприводов тележек, дренажные клапаны оставлены открытыми, '
     'редукторы колёс проверены и заправлены смазкой. Учебный пример.'),
    ('Очистка конденсатора холодильного агрегата',
     'Плановое обслуживание: молоко стало охлаждаться дольше обычного. Очистить конденсатор, проверить '
     'давление хладагента и работу мешалки.', 8, 'maintenance', 'low', 'closed', 3, False, '', 12960, 360,
     'Конденсатор очищен от пыли, давление хладагента в норме. Контрольное охлаждение молока до +4 °C '
     'заняло 2,5 часа. Учебный пример.'),
    ('Постановка комбайна на зимнее хранение',
     'Очистить и вымыть комбайн, снять ремни и аккумуляторы, законсервировать открытые поверхности, '
     'установить машину на подставки.', 4, 'seasonal', 'normal', 'done', 2, False, '', 8640, 1800,
     'Комбайн очищен и вымыт, ремни и аккумуляторы сданы на склад, неокрашенные поверхности '
     'законсервированы, машина установлена на подставки. Учебный пример.'),
    ('Зимний ремонт: замена цепей наклонной камеры',
     'Комбайн в боксе ремонтной мастерской. По итогам дефектовки заменить цепи и планки наклонной камеры, '
     'проверить подшипники вала.', 3, 'seasonal', 'normal', 'in_progress', 2, False, '', 5760, 1200, ''),
    ('Замена сосковой резины по графику',
     'Плановая замена по наработке. После замены проверить пульсаторы и герметичность коллекторов.',
     7, 'maintenance', 'normal', 'done', 3, False, '', 4320, 300,
     'Сосковая резина заменена на всех 24 доильных аппаратах, пульсаторы и коллекторы проверены. '
     'Учебный пример.'),
    ('Дефектовка посевного комплекса к весеннему севу',
     'До конца января осмотреть высевающие аппараты, сошники и гидросистему маркеров. Составить перечень '
     'запасных частей для заказа.', 5, 'seasonal', 'normal', 'new', None, False, '', 3000, 0, ''),
    ('Проверка вентиляторов и датчиков температуры зерна',
     'Плановая проверка перед сильными морозами: состояние вентиляторов, датчиков температуры и '
     'электропроводки в складе № 2.', 9, 'maintenance', 'normal', 'assigned', 3, False, '', 1800, 60, ''),
    ('Нестабильный вакуум в доильной системе',
     'Во время вечерней дойки колебался вакуум, часть доильных аппаратов спадала. Дойка идёт, но медленнее. '
     'Проверить вакуумный насос, регулятор и пульсаторы.', 7, 'repair', 'high', 'in_progress', 3, False, '',
     840, 60, ''),
    ('Течь гидравлики навесного устройства',
     'При подъёме навески подтекает масло у гидроцилиндра. Трактор снят с подвоза кормов, его заменяет '
     'резервный. Осмотреть РВД и уплотнения.', 2, 'repair', 'high', 'in_progress', 2, True,
     'МТФ · кормовой двор', 540, 40, ''),
    ('Двигатель не запускается после ночной стоянки',
     'Трактор оставлен на ночь у фермы после расчистки подъездной дороги, ночью было −18 °C. Стартер '
     'проворачивает вал, двигатель не схватывает. Проверить подогреватель, топливные фильтры и аккумуляторы.',
     1, 'repair', 'critical', 'assigned', 2, True, 'МТФ · площадка у въезда', 300, 10, ''),
    ('Неверные показания термоподвески № 3',
     'Датчик в складе № 2 передаёт −40 °C при фактической температуре зерна около +6 °C. До устранения '
     'контролировать температуру переносным термометром.', 9, 'repair', 'high', 'new', None, False, '',
     180, 0, ''),
    ('Остановился выгрузной транспортёр кормосмесителя',
     'Утренняя раздача корма прервана: транспортёр не вращается, в редукторе слышен стук. Корм раздают из '
     'резерва. Нужен осмотр привода и редуктора.', 6, 'repair', 'critical', 'new', None, True, '', 40, 0, ''),
]


def seed_demo(path):
    """Synthetic demonstration only; never overwrite a populated database."""
    initialize(path)
    with connect(path) as db:
        if db.execute('SELECT count(*) FROM users').fetchone()[0]:
            raise ValueError('База уже содержит пользователей. Демо-данные не добавлены.')
        db.executemany('INSERT INTO users(id,username,name,role,position,password_hash) VALUES(?,?,?,?,?,?)',
                       [(i, login, name, role, position, generate_password_hash(password))
                        for i, login, name, role, position, password in DEMO_USERS])
        db.executemany('INSERT INTO assets(id,name,category,location,inventory_no) VALUES(?,?,?,?,?)', DEMO_ASSETS)
        base = datetime.now(timezone.utc).replace(microsecond=0)
        for i, (title, desc, asset, kind, priority, status, assigned, downtime, site,
                age, update_after, resolution) in enumerate(DEMO_TICKETS, 1):
            created = base - timedelta(minutes=age)
            updated = created + timedelta(minutes=update_after)
            db.execute('''INSERT INTO tickets(id,title,description,asset_id,kind,downtime,site,priority,status,
                assignee_id,created_by,resolution,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (i, title, desc, asset, kind, int(downtime), site, priority, status, assigned, 1, resolution,
                 created.isoformat(), updated.isoformat()))
            db.execute('INSERT INTO events(ticket_id,actor_id,kind,body,created_at) VALUES(?,?,?,?,?)',
                       (i, 1, 'created', 'Учебная заявка импортирована в демонстрационном состоянии: '
                        + STATUSES[status] + '.', created.isoformat()))
            if resolution:
                db.execute('INSERT INTO events(ticket_id,actor_id,kind,body,created_at) VALUES(?,?,?,?,?)',
                           (i, assigned, 'resolution', resolution, updated.isoformat()))


def main():
    parser = argparse.ArgumentParser(description='АгроКонтур — заявки на обслуживание техники в АПК')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init-demo', help='Создать синтетические демо-данные в пустой базе')
    serve = sub.add_parser('serve', help='Запустить сервер')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    app = create_app()
    if args.command == 'init-demo':
        try:
            seed_demo(app.config['DATABASE'])
        except ValueError as error:
            parser.exit(1, str(error) + '\n')
        print('Только учебные данные. Не используй эти пароли в публичном сервисе.')
        print('\n'.join(f'{login} / {password}' for _i, login, _n, _r, _p, password in DEMO_USERS))
    else:
        from waitress import serve as run
        print(f'АгроКонтур: http://{args.host}:{args.port} (Ctrl+C — остановить)', flush=True)
        run(app, host=args.host, port=args.port, threads=4)


if __name__ == '__main__':
    main()
