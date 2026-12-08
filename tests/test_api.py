"""Isolated API tests: independent sessions model the dispatcher's PC and the mechanic's phone."""
import csv
import io
import sqlite3
from contextlib import closing
import pytest
from app import create_app, seed_demo

# Демонстрационные заявки (см. DEMO_TICKETS в app.py), на которые опираются сценарии.
CLOSED_MIKHAIL = 1       # консервация «Фрегата», закрыта
DONE_MIKHAIL = 3         # комбайн на зимнее хранение, на приёмке, приоритет обычный
IN_PROGRESS_ELENA = 8    # вакуум в доильной системе, чужая для Михаила
IN_PROGRESS_MIKHAIL = 9  # течь гидравлики, техника в простое
ASSIGNED_MIKHAIL = 10    # трактор не запускается, критический, техника в простое
NEW_DOWNTIME = 12        # кормосмеситель, не назначена, техника в простое


@pytest.fixture(scope='session')
def seeded_database(tmp_path_factory):
    path = tmp_path_factory.mktemp('seed') / 'demo.sqlite'
    seed_demo(path)
    return path


@pytest.fixture
def app(tmp_path, seeded_database):
    path = tmp_path / 'test.sqlite'
    # Seed data may still be in WAL; copy through SQLite, not the main file alone.
    with closing(sqlite3.connect(seeded_database)) as source:
        with closing(sqlite3.connect(path)) as destination:
            source.backup(destination)
    return create_app({'TESTING': True, 'SECRET_KEY': 'test-only-key', 'DATABASE': str(path)})


def login(app, username='dispatcher', password='demo-dispatch-2026'):
    client = app.test_client()
    token = client.get('/api/session').json['csrf_token']
    response = client.post('/api/login', json={'username': username, 'password': password}, headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    client.csrf = response.json['csrf_token']
    return client


def mechanic(app):
    return login(app, 'mechanic', 'demo-mech-2026')


def mutate(client, method, url, values):
    return getattr(client, method)(url, json=values, headers={'X-CSRF-Token': client.csrf})


def new_ticket(client, **overrides):
    values = {'title': 'Проверочная заявка', 'description': 'Описание неисправности', 'asset_id': 1, 'priority': 'normal'}
    values.update(overrides)
    response = mutate(client, 'post', '/api/tickets', values)
    assert response.status_code == 201, response.json
    return response.json['ticket']


def patch(client, ticket, **changes):
    return mutate(client, 'patch', f"/api/tickets/{ticket['id']}", {'version': ticket['version'], **changes})


def test_anonymous_cannot_read(app):
    client = app.test_client()
    assert client.get('/api/session').json['user'] is None
    for url in ['/api/tickets', '/api/tickets/1', '/api/meta', '/api/export.csv']:
        assert client.get(url).status_code == 401


def test_csrf_required_for_login_and_mutations(app):
    client = app.test_client()
    assert client.post('/api/login', json={'username': 'dispatcher', 'password': 'demo-dispatch-2026'}).status_code == 403
    client = login(app)
    assert client.post('/api/tickets', json={}).status_code == 403
    assert client.post('/api/logout', json={}, headers={'X-CSRF-Token': 'incorrect'}).status_code == 403


def test_login_rotation_and_logout(app):
    client = app.test_client()
    old = client.get('/api/session').json['csrf_token']
    result = client.post('/api/login', json={'username': 'dispatcher', 'password': 'demo-dispatch-2026'}, headers={'X-CSRF-Token': old})
    assert result.json['csrf_token'] != old
    client.csrf = result.json['csrf_token']
    assert result.json['user']['role'] == 'dispatcher'
    assert result.json['user']['position'] == 'Диспетчер инженерной службы'
    assert mutate(client, 'post', '/api/logout', {}).status_code == 200
    assert client.get('/api/tickets').status_code == 401


def test_login_throttle(app):
    client = app.test_client()
    token = client.get('/api/session').json['csrf_token']
    for _ in range(10):
        assert client.post('/api/login', json={'username': 'missing', 'password': 'wrong'}, headers={'X-CSRF-Token': token}).status_code == 401
    assert client.post('/api/login', json={'username': 'missing', 'password': 'wrong'}, headers={'X-CSRF-Token': token}).status_code == 429


def test_origin_rejected(app):
    client = login(app)
    assert client.post('/api/logout', json={}, headers={'X-CSRF-Token': client.csrf, 'Origin': 'https://evil.example'}).status_code == 403
    assert client.get('/api/session').json['user'] is not None


def test_demo_farm_data_is_consistent(app):
    dispatcher = login(app)
    meta = dispatcher.get('/api/meta').json
    tickets = dispatcher.get('/api/tickets').json['tickets']
    assert len(meta['users']) == 3 and len(meta['assets']) == 10 and len(tickets) == 12
    down = sorted(t['id'] for t in tickets if t['downtime'] and t['status'] not in {'done', 'closed'})
    assert down == [IN_PROGRESS_MIKHAIL, ASSIGNED_MIKHAIL, NEW_DOWNTIME]
    by_id = {t['id']: t for t in tickets}
    assert [by_id[i]['created_at'] for i in range(1, 13)] == sorted(t['created_at'] for t in tickets)
    assert by_id[ASSIGNED_MIKHAIL]['site'] == 'МТФ · площадка у въезда'
    assert by_id[ASSIGNED_MIKHAIL]['asset_category'] == 'tractor'
    assert len(mechanic(app).get('/api/tickets').json['tickets']) == 5


def test_meta_has_positions_and_categories_without_secrets(app):
    meta = mechanic(app).get('/api/meta').json
    assert all(set(user) == {'id', 'name', 'role', 'position'} for user in meta['users'])
    assert {user['position'] for user in meta['users'] if user['role'] == 'mechanic'} == {'Механик МТП', 'Наладчик оборудования МТФ'}
    assert {asset['category'] for asset in meta['assets']} == {'tractor', 'harvester', 'field', 'livestock', 'grain', 'irrigation'}


def test_two_devices_full_workflow(app):
    dispatcher = login(app)
    phone = mechanic(app)
    ticket = new_ticket(dispatcher, title='Комбайн остановился в поле', asset_id=4, kind='repair', priority='critical',
                        downtime=True, site='Отделение № 1 · поле 14')
    assert ticket['status'] == 'new' and ticket['downtime'] is True and ticket['site'] == 'Отделение № 1 · поле 14'
    ticket = patch(dispatcher, ticket, assignee_id=2).json['ticket']
    assert ticket['status'] == 'assigned'
    device_view = phone.get(f"/api/tickets/{ticket['id']}").json['ticket']
    assert device_view == ticket
    ticket = patch(phone, device_view, status='in_progress').json['ticket']
    assert mutate(phone, 'post', f"/api/tickets/{ticket['id']}/comments", {'body': 'На месте, течь у гидроцилиндра жатки.'}).status_code == 201
    assert patch(phone, ticket, status='done').status_code == 400
    ticket = patch(phone, ticket, status='done', resolution='Заменён РВД подъёма жатки, течь устранена.').json['ticket']
    assert ticket['resolution'] == 'Заменён РВД подъёма жатки, течь устранена.'
    ticket = patch(dispatcher, ticket, status='closed').json['ticket']
    assert ticket['status'] == 'closed' and ticket['version'] == 5
    events = dispatcher.get(f"/api/tickets/{ticket['id']}").json['events']
    assert events[0]['body'] == 'Заявка зарегистрирована. Техника в простое.'
    assert any(e['kind'] == 'resolution' and e['actor_name'] == 'Михаил Волков' for e in events)
    assert any(e['body'] == 'На месте, течь у гидроцилиндра жатки.' for e in events)


def test_create_saves_agro_fields_and_defaults(app):
    client = login(app)
    plain = new_ticket(client)
    assert (plain['kind'], plain['downtime'], plain['site']) == ('repair', False, '')
    planned = new_ticket(client, kind='maintenance', site='  Отделение № 2 · машинный двор  ', assignee_id=3)
    assert planned['kind'] == 'maintenance' and planned['site'] == 'Отделение № 2 · машинный двор'
    assert planned['status'] == 'assigned' and planned['assignee_name'] == 'Елена Орлова'
    events = client.get(f"/api/tickets/{planned['id']}").json['events']
    assert [e['body'] for e in events] == ['Заявка зарегистрирована и назначена механику.']


def test_downtime_mark_and_clear_records_events(app):
    client = login(app)
    ticket = client.get(f'/api/tickets/{NEW_DOWNTIME}').json['ticket']
    assert ticket['downtime'] is True
    cleared = patch(client, ticket, downtime=False).json['ticket']
    assert cleared['downtime'] is False and cleared['version'] == ticket['version'] + 1
    assert patch(client, cleared, downtime=False).status_code == 400
    marked = patch(client, cleared, downtime=True).json['ticket']
    bodies = [e['body'] for e in client.get(f'/api/tickets/{NEW_DOWNTIME}').json['events']]
    assert bodies[-2:] == ['Отметка о простое техники снята.', 'Отмечен простой техники.'] and marked['downtime']
    closed = client.get(f'/api/tickets/{CLOSED_MIKHAIL}').json['ticket']
    assert patch(client, closed, downtime=True).status_code == 400


def test_reopen_retains_assignment_and_preserves_history(app):
    client = login(app)
    url = f'/api/tickets/{DONE_MIKHAIL}'
    original = client.get(url).json
    results = [event for event in original['events'] if event['kind'] == 'resolution']
    assert len(results) == 1
    ticket = patch(client, original['ticket'], priority='high').json['ticket']
    assert ticket['status'] == 'done'
    ticket = patch(client, ticket, status='closed').json['ticket']
    reopened = patch(client, ticket, status='assigned').json['ticket']
    assert reopened['assignee_id'] == ticket['assignee_id'] and reopened['resolution'] == ''
    assert [event for event in client.get(url).json['events'] if event['kind'] == 'resolution'] == results


def test_optimistic_conflict_preserves_newer_data(app):
    first, second = login(app), login(app)
    original = new_ticket(first)
    updated = patch(first, original, priority='high').json['ticket']
    assert patch(second, original, priority='low').status_code == 409
    assert patch(second, original, downtime=True).status_code == 409
    assert first.get(f"/api/tickets/{original['id']}").json['ticket'] == updated
    assert len(first.get(f"/api/tickets/{original['id']}").json['events']) == 2


def test_mechanic_only_own_tickets(app):
    client = mechanic(app)
    rows = client.get('/api/tickets').json['tickets']
    assert rows and all(row['assignee_id'] == 2 for row in rows)
    assert client.get(f'/api/tickets/{IN_PROGRESS_ELENA}').status_code == 404
    assert mutate(client, 'post', f'/api/tickets/{IN_PROGRESS_ELENA}/comments', {'body': 'Чужая заявка'}).status_code == 404
    assert mutate(client, 'patch', f'/api/tickets/{IN_PROGRESS_ELENA}', {'version': 1, 'status': 'done', 'resolution': 'x'}).status_code == 404


def test_mechanic_cannot_create_export_assign_prioritize_or_mark_downtime(app):
    client = mechanic(app)
    assert mutate(client, 'post', '/api/tickets', {}).status_code == 403
    assert client.get('/api/export.csv').status_code == 403
    ticket = client.get(f'/api/tickets/{ASSIGNED_MIKHAIL}').json['ticket']
    assert patch(client, ticket, assignee_id=3).status_code == 403
    assert patch(client, ticket, priority='low').status_code == 403
    assert patch(client, ticket, downtime=False).status_code == 403
    assert client.get(f'/api/tickets/{ASSIGNED_MIKHAIL}').json['ticket'] == ticket


@pytest.mark.parametrize('ticket_id,status', [(NEW_DOWNTIME, 'closed'), (ASSIGNED_MIKHAIL, 'done'),
                                              (IN_PROGRESS_MIKHAIL, 'closed'), (CLOSED_MIKHAIL, 'done')])
def test_dispatcher_cannot_skip_lifecycle(app, ticket_id, status):
    client = login(app)
    ticket = client.get(f'/api/tickets/{ticket_id}').json['ticket']
    assert patch(client, ticket, status=status).status_code == 400
    assert client.get(f'/api/tickets/{ticket_id}').json['ticket']['version'] == ticket['version']


@pytest.mark.parametrize('values', [{'title': ''}, {'title': 'x' * 161}, {'title': []}, {'description': None},
                                    {'asset_id': True}, {'asset_id': 999999}, {'asset_id': 2**100},
                                    {'priority': []}, {'priority': 'urgent'}, {'kind': 'inspection'}, {'kind': None},
                                    {'downtime': 1}, {'downtime': 'true'}, {'site': None}, {'site': 'x' * 201},
                                    {'site': 'поле\x07'}, {'assignee_id': 1}, {'assignee_id': '2'}])
def test_creation_validation(app, values):
    client = login(app)
    data = {'title': 'Тест', 'description': 'Описание', 'asset_id': 1, 'priority': 'normal', **values}
    assert mutate(client, 'post', '/api/tickets', data).status_code == 400
    assert len(client.get('/api/tickets').json['tickets']) == 12


def test_bad_patch_does_not_partially_change_data(app):
    client = login(app)
    ticket = client.get(f'/api/tickets/{ASSIGNED_MIKHAIL}').json['ticket']
    assert patch(client, ticket, priority='low', status='closed').status_code == 400
    assert patch(client, ticket, downtime=False, status='done').status_code == 400
    assert patch(client, ticket, downtime='нет').status_code == 400
    assert client.get(f'/api/tickets/{ASSIGNED_MIKHAIL}').json['ticket'] == ticket


def test_assignment_constraints(app):
    client = login(app)
    ticket = client.get(f'/api/tickets/{IN_PROGRESS_MIKHAIL}').json['ticket']
    assert patch(client, ticket, assignee_id=3).status_code == 400
    ticket = client.get(f'/api/tickets/{ASSIGNED_MIKHAIL}').json['ticket']
    result = patch(client, ticket, assignee_id=None).json['ticket']
    assert result['assignee_id'] is None and result['status'] == 'new'
    assert patch(client, result, assignee_id=3, status='assigned').status_code == 400


def test_comments_append_without_changing_edit_version(app):
    client = login(app)
    url = f'/api/tickets/{ASSIGNED_MIKHAIL}'
    ticket = client.get(url).json['ticket']
    assert mutate(client, 'post', url + '/comments', {'body': '  '}).status_code == 400
    assert mutate(client, 'post', url + '/comments', {'body': 'Механизатор ждёт у фермы'}).status_code == 201
    assert patch(client, ticket, priority='high').status_code == 200
    assert mutate(client, 'delete', url, {}).status_code == 405


def test_csv_formula_injection_and_unicode(app):
    client = login(app)
    new_ticket(client, title='=HYPERLINK("https://example.com")', downtime=True, site='-поле 3')
    response = client.get('/api/export.csv')
    assert response.status_code == 200 and response.data.startswith(b'\xef\xbb\xbf')
    rows = list(csv.reader(io.StringIO(response.data.decode('utf-8-sig')), delimiter=';'))
    header = rows[0]
    assert header[:3] == ['Номер', 'Название', 'Вид работ'] and 'Простой' in header and len(rows) == 14
    last = dict(zip(header, rows[-1]))
    assert last['Название'].startswith("'=HYPERLINK") and last['Место работ'] == "'-поле 3"
    assert (last['Номер'], last['Вид работ'], last['Простой'], last['Статус']) == ('АК-0013', 'Ремонт', 'Да', 'Новая')
    assert dict(zip(header, rows[1]))['Группа техники'] == 'Мелиорация и орошение'
    assert 'attachment' in response.headers['Content-Disposition']


def test_persistence_on_restart_and_seed_refuses_overwrite(app):
    client = login(app)
    ticket = new_ticket(client)
    with pytest.raises(ValueError):
        seed_demo(app.config['DATABASE'])
    restarted = create_app({'TESTING': True, 'SECRET_KEY': 'test-only-key', 'DATABASE': app.config['DATABASE']})
    assert login(restarted).get(f"/api/tickets/{ticket['id']}").json['ticket']['title'] == ticket['title']


def test_passwords_hashed_and_database_constraints(app):
    with closing(sqlite3.connect(app.config['DATABASE'])) as db:
        value = db.execute('SELECT password_hash FROM users WHERE id=1').fetchone()[0]
        assert value != 'demo-dispatch-2026' and value.startswith('scrypt:')
        db.execute('PRAGMA foreign_keys=ON')
        for statement in ['UPDATE tickets SET asset_id=9999 WHERE id=1',
                          'UPDATE tickets SET downtime=2 WHERE id=1',
                          "UPDATE tickets SET kind='inspection' WHERE id=1",
                          f"UPDATE tickets SET resolution='' WHERE id={DONE_MIKHAIL}",
                          f'UPDATE tickets SET assignee_id=NULL WHERE id={ASSIGNED_MIKHAIL}',
                          "UPDATE assets SET category='garage' WHERE id=1"]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)


def test_json_shape_unknown_fields_and_size(app):
    client = login(app)
    assert client.get('/api/tickets/' + str(2**100)).status_code == 400
    assert mutate(client, 'post', '/api/tickets', []).status_code == 400
    assert mutate(client, 'post', '/api/tickets', {'unexpected': 1}).status_code == 400
    assert mutate(client, 'post', '/api/tickets', {'description': 'x' * 40000}).status_code == 413


def test_security_headers(app):
    response = app.test_client().get('/api/session')
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['X-Frame-Options'] == 'DENY'
    assert 'HttpOnly' in response.headers['Set-Cookie'] and 'SameSite=Lax' in response.headers['Set-Cookie']
