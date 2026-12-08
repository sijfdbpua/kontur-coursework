// Сквозная проверка АгроКонтура в двух независимых браузерных сеансах (необязательная, нужен Node.js и Playwright).
// Диспетчер — окно ПК 1440×960, наладчик МТФ — телефонное окно 390×844 (масштаб 2, сенсорный ввод).
// Запуск на свежей демобазе: python app.py init-demo && python app.py serve --port 8091, затем
// node scripts/ui_check.js. Снимки экранов сохраняются в report/screens/.
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');
const assert = require('assert/strict');

const BASE = process.env.BASE || 'http://127.0.0.1:8091';
const SCREENS = process.env.SCREENS || path.join(__dirname, '..', 'report', 'screens') + path.sep;
const log = [];
const problems = [];
const expected = [];
const note = (text) => { log.push(text); console.log('•', text); };

(async () => {
  const browser = await chromium.launch();
  note(`Chromium ${browser.version()}`);
  async function context(options) {
    const ctx = await browser.newContext({ locale: 'ru-RU', timezoneId: 'Europe/Moscow', acceptDownloads: true, ...options });
    const page = await ctx.newPage();
    const tag = options.viewport.width;
    page.on('console', (m) => {
      if (!['error', 'warning'].includes(m.type())) return;
      // Браузер пишет в консоль любой ответ 4xx. 404 и 409 вызываются в сценарии намеренно (шаг 9).
      if (/Failed to load resource: .*status of (404|409)/.test(m.text())) expected.push(`${tag}: ${m.text()}`);
      else problems.push(`${tag}: console ${m.type()}: ${m.text()}`);
    });
    page.on('pageerror', (e) => problems.push(`${tag}: pageerror ${e.message}`));
    return page;
  }
  async function login(page, username, password) {
    await page.goto(BASE);
    await page.waitForSelector('#login-screen:not([hidden])');
    await page.fill('#username', username);
    await page.fill('#password', password);
    await page.click('.login-submit');
    await page.waitForSelector('#workspace:not([hidden])');
    await page.waitForSelector('.ticket-row');
  }
  const rows = (page) => page.$$eval('.ticket-row', (list) => list.map((row) => Number(row.dataset.ticket)));
  const text = (page, selector) => page.$eval(selector, (el) => el.textContent.trim());
  async function noOverflow(page, label) {
    const size = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    if (size[0] > size[1]) problems.push(`${label}: горизонтальная прокрутка ${size[0]} > ${size[1]}`);
    return size;
  }
  async function apiFrom(page, path, options = {}) {
    return page.evaluate(async ([path, options]) => {
      const session = await (await fetch('/api/session')).json();
      const response = await fetch(path, { method: options.method || 'GET', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token }, body: options.body ? JSON.stringify(options.body) : undefined });
      return { status: response.status, data: await response.json().catch(() => null) };
    }, [path, options]);
  }

  const dispatcher = await context({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 2 });
  const phone = await context({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true });

  // 1. Пульт диспетчера на демобазе.
  await login(dispatcher, 'dispatcher', 'demo-dispatch-2026');
  const metrics = {
    downtime: await text(dispatcher, '#metric-downtime'), queue: await text(dispatcher, '#metric-new'),
    progress: await text(dispatcher, '#metric-progress'), done: await text(dispatcher, '#metric-done'),
  };
  assert.deepEqual(metrics, { downtime: '3', queue: '3', progress: '3', done: '2' });
  assert.equal((await rows(dispatcher)).length, 12);
  note(`Пульт: 12 заявок; метрики простой/без назначения/в работе/на приёмке = ${Object.values(metrics).join('/')}`);
  await dispatcher.screenshot({ path: SCREENS + 'desktop.png' });

  await dispatcher.click('[data-metric="downtime"]');
  assert.deepEqual((await rows(dispatcher)).sort((a, b) => a - b), [9, 10, 12]);
  note('Метрика «Техника в простое» оставила заявки АК-0009, АК-0010, АК-0012');
  await dispatcher.click('#clear-filters');
  await dispatcher.selectOption('#kind-filter', 'seasonal');
  assert.deepEqual((await rows(dispatcher)).sort((a, b) => a - b), [1, 3, 4, 6]);
  note('Фильтр «Подготовка к сезону»: 4 заявки (АК-0001, 0003, 0004, 0006)');
  await dispatcher.click('#clear-filters');
  await dispatcher.fill('#search', 'фм-0212');
  assert.deepEqual((await rows(dispatcher)).sort((a, b) => a - b), [5, 8]);
  note('Поиск по инвентарному номеру «ФМ-0212» нашёл 2 заявки по доильной установке');
  await dispatcher.click('#clear-filters');

  // 2. Наладчик МТФ входит с телефона.
  await login(phone, 'mechanic2', 'demo-mech2-2026');
  assert.equal((await rows(phone)).length, 4);
  assert.equal(await text(phone, '#user-role'), 'Наладчик оборудования МТФ');
  note('Телефон: Елена Орлова (наладчик МТФ) видит 4 свои заявки');
  await noOverflow(phone, 'телефон, список');

  // 3. Диспетчер регистрирует неисправность танка-охладителя.
  await dispatcher.click('#create');
  await dispatcher.fill('#ticket-title', 'Танк-охладитель не охлаждает молоко');
  await dispatcher.fill('#ticket-description', 'После утренней дойки молоко в танке держится около +12 °C: компрессор запускается и почти сразу отключается. Молоко временно перекачано в резервный танк.');
  await dispatcher.selectOption('#ticket-asset', '8');
  assert.equal(await text(dispatcher, '#asset-hint'), 'Оборудование ферм · место базирования: МТФ · молочный блок');
  await dispatcher.selectOption('#ticket-kind', 'repair');
  await dispatcher.selectOption('#ticket-priority', 'high');
  await dispatcher.selectOption('#ticket-assignee', '3');
  await dispatcher.check('#ticket-downtime');
  await dispatcher.screenshot({ path: SCREENS + 'create.png' });
  await dispatcher.click('#create-form [type=submit]');
  await dispatcher.waitForSelector('#detail-title');
  // Замер доставки на телефон начинается с момента, когда сервер уже вернул созданную заявку.
  const createdAt = Date.now();
  const arrived = phone.waitForSelector('[data-ticket="13"]', { timeout: 12000 }).then(() => Date.now());
  assert.equal(await text(dispatcher, '#detail-title'), 'Танк-охладитель не охлаждает молоко');
  assert.ok((await text(dispatcher, '.downtime-banner')).startsWith('Техника в простое'));
  assert.equal(await text(dispatcher, '#metric-downtime'), '4');
  // Уведомление о создании должно быть видно поверх затемнения: оно внутри открытого диалога.
  assert.equal(await dispatcher.$eval('#toast', (el) => el.parentElement.id + '|' + el.hidden + '|' + el.textContent), 'detail-dialog|false|Заявка АК-0013 создана');
  await dispatcher.waitForSelector('#toast', { state: 'hidden', timeout: 8000 });
  await dispatcher.screenshot({ path: SCREENS + 'detail.png' });
  note('Уведомление «Заявка АК-0013 создана» показано поверх открытой карточки, а не под затемнением');
  note('Диспетчер создал АК-0013 (ремонт, высокий приоритет, простой, исполнитель — Елена Орлова); метрика простоя стала 4');

  // 4. Заявка появляется на телефоне автоматическим опросом.
  note(`Телефон получил АК-0013 опросом через ${(((await arrived) - createdAt) / 1000).toFixed(1)} с без перезагрузки (интервал опроса 5 с)`);
  assert.ok(await phone.$('[data-ticket="13"] .downtime-chip'));
  await phone.tap('[data-ticket="13"]');
  await phone.waitForSelector('[data-status="in_progress"]');
  assert.equal(await text(phone, '.detail-facts div:nth-child(5) dd'), 'МТФ · молочный блок');
  await phone.tap('[data-status="in_progress"]');
  await phone.waitForSelector('#resolution');
  note('Наладчик открыл карточку (место работ — МТФ · молочный блок) и нажал «Начать работу»');

  // 5. У диспетчера открыта та же карточка: появляется предупреждение о свежей версии.
  await dispatcher.waitForSelector('#stale-notice:not([hidden])', { timeout: 12000 });
  note('В открытой карточке диспетчера появилось предупреждение об изменении на другом устройстве');
  await dispatcher.click('#reload-detail');
  await dispatcher.waitForFunction(() => document.querySelector('.detail-badges .badge')?.textContent === 'В работе');

  // 6. Комментарий и черновик результата, переживающий перезагрузку страницы.
  await phone.fill('#comment', 'Сработала защита компрессора по давлению: конденсатор забит пылью. Запчасти не нужны.');
  await phone.tap('#comment-form [type=submit]');
  await phone.waitForFunction(() => [...document.querySelectorAll('.event-body')].some((el) => el.textContent.includes('конденсатор забит пылью')));
  const draft = 'Конденсатор очищен, давление хладагента в норме. Контрольное охлаждение молока до +4 °C прошло успешно.';
  await phone.fill('#resolution', draft);
  await phone.reload();
  await phone.waitForSelector('[data-ticket="13"]');
  await phone.tap('[data-ticket="13"]');
  await phone.waitForSelector('#resolution');
  assert.equal(await phone.inputValue('#resolution'), draft);
  note('Черновик результата пережил перезагрузку страницы и восстановился из памяти телефона');
  await phone.screenshot({ path: SCREENS + 'mobile-card.png' });
  await phone.$eval('#resolution', (el) => el.scrollIntoView({ block: 'center' }));
  await noOverflow(phone, 'телефон, карточка');
  await phone.screenshot({ path: SCREENS + 'mobile.png' });
  await phone.tap('#resolution-form [type=submit]');
  await phone.waitForFunction(() => document.querySelector('.detail-badges .badge')?.textContent === 'Выполнена');
  const leftovers = await phone.evaluate(() => Object.keys(localStorage).filter((key) => key.startsWith('agrokontur:draft:')));
  assert.deepEqual(leftovers, []);
  note('Работа передана на приёмку; черновики после отправки удалены');

  // 7. Диспетчер принимает работу.
  await dispatcher.waitForSelector('#stale-notice:not([hidden])', { timeout: 12000 });
  await dispatcher.click('#reload-detail');
  await dispatcher.waitForSelector('[data-status="closed"]');
  await dispatcher.click('[data-status="closed"]');
  await dispatcher.waitForFunction(() => document.querySelector('.detail-badges .badge')?.textContent === 'Закрыта');
  const final = await apiFrom(dispatcher, '/api/tickets/13');
  assert.equal(final.data.ticket.status, 'closed');
  assert.equal(final.data.ticket.version, 4);
  const kinds = final.data.events.map((event) => event.kind);
  assert.deepEqual(kinds, ['created', 'status', 'comment', 'status', 'resolution', 'status']);
  assert.equal(final.data.events[4].actor_name, 'Елена Орлова');
  note(`Диспетчер принял работу: status=closed, version=4, событий ${kinds.length} (${kinds.join(', ')}), автор результата — Елена Орлова`);
  await dispatcher.click('#close-detail');
  await dispatcher.waitForFunction(() => document.querySelector('#metric-downtime').textContent === '3');
  note('После выполнения заявка ушла из метрики простоя: снова 3');

  // 8. Выгрузка CSV.
  const [download] = await Promise.all([dispatcher.waitForEvent('download'), dispatcher.click('#export')]);
  const csv = fs.readFileSync(await download.path(), 'utf8');
  const header = csv.replace(/^﻿/, '').split(/\r?\n/)[0];
  const line = csv.split(/\r?\n/).find((row) => row.startsWith('АК-0013'));
  assert.ok(header.startsWith('Номер;Название;Вид работ;Техника;Группа техники'));
  assert.ok(line.includes(';Ремонт;Танк-охладитель молока 5 т;Оборудование ферм;ФМ-0050;') && line.includes(';Да;Высокий;Закрыта;Елена Орлова;'));
  note(`CSV ${download.suggestedFilename()}: ${csv.trim().split(/\r?\n/).length - 1} строк данных, строка АК-0013 с простоем «Да» и статусом «Закрыта»`);

  // 9. Права: наладчик не видит чужую заявку, конфликт версий не перезаписывает чужое.
  const foreign = await apiFrom(phone, '/api/tickets/9');
  assert.equal(foreign.status, 404);
  note('Запрос наладчика к чужой заявке АК-0009 вернул 404');
  await dispatcher.click('[data-ticket="11"]');
  await dispatcher.waitForSelector('#detail-priority');
  const other = await context({ viewport: { width: 1280, height: 800 } });
  await login(other, 'dispatcher', 'demo-dispatch-2026');
  const parallel = await apiFrom(other, '/api/tickets/11', { method: 'PATCH', body: { version: 1, priority: 'critical' } });
  assert.equal(parallel.status, 200);
  await dispatcher.selectOption('#detail-priority', 'low');
  await dispatcher.click('#assignment-form [type=submit]');
  await dispatcher.waitForSelector('#detail-error:not([hidden])');
  assert.match(await text(dispatcher, '#detail-error'), /изменена на другом устройстве/);
  assert.ok(await dispatcher.$('#stale-notice:not([hidden])'));
  const kept = await apiFrom(dispatcher, '/api/tickets/11');
  assert.equal(kept.data.ticket.priority, 'critical');
  note('Конфликт: второй сеанс поднял приоритет АК-0011, старая версия в первом получила отказ 409 с предложением обновить; сохранён «Критический»');
  await dispatcher.click('#close-detail');

  // 10. Выход очищает черновики этого пользователя.
  await phone.tap('#close-detail');
  await phone.tap('[data-ticket="7"]');
  await phone.waitForSelector('#comment');
  await phone.fill('#comment', 'Черновик, который не должен остаться после выхода');
  assert.equal((await phone.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith('agrokontur:draft:3:')))).length, 1);
  await phone.tap('#close-detail');
  await phone.tap('[data-ticket="7"]');
  await phone.waitForSelector('#comment');
  assert.equal(await phone.inputValue('#comment'), 'Черновик, который не должен остаться после выхода');
  await phone.tap('#close-detail');
  await phone.tap('#logout');
  await phone.waitForSelector('#login-screen:not([hidden])');
  assert.equal((await phone.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith('agrokontur:draft:')))).length, 0);
  note('Черновик комментария восстановился при повторном открытии карточки и удалён при выходе из аккаунта');

  // 11. Снимок очереди механика МТП для записки и адаптивность на узком экране.
  await login(phone, 'mechanic', 'demo-mech-2026');
  await phone.screenshot({ path: SCREENS + 'mobile-list.png' });
  for (const width of [360, 320]) {
    await phone.setViewportSize({ width, height: 740 });
    await phone.waitForTimeout(200);
    const size = await noOverflow(phone, `ширина ${width}`);
    note(`Ширина ${width} CSS px: документ ${size[0]} px, горизонтальной прокрутки нет`);
  }
  note(`Ожидаемые сообщения браузера о намеренных ответах 404/409: ${expected.length}`);
  note(problems.length ? `ПРОБЛЕМЫ:\n${problems.join('\n')}` : 'Ошибок JavaScript и нарушений CSP в консоли не зафиксировано');
  if (process.env.UI_LOG) fs.writeFileSync(process.env.UI_LOG, JSON.stringify({ when: new Date().toISOString(), log, expected, problems }, null, 2));
  await browser.close();
  if (problems.length) process.exit(1);
})().catch((error) => { console.error('FAILED:', error); process.exit(1); });
