"use strict";

const $ = (id) => document.getElementById(id);
// Подписи совпадают со справочниками сервера (app.py): в базе и API хранится ключ, человек видит подпись.
const statuses = {new: "Новая", assigned: "Назначена", in_progress: "В работе", done: "Выполнена", closed: "Закрыта"};
const priorities = {low: "Низкий", normal: "Обычный", high: "Высокий", critical: "Критический"};
const kinds = {repair: "Ремонт", maintenance: "Плановое ТО", seasonal: "Подготовка к сезону"};
const categories = {tractor: "Тракторы", harvester: "Уборочная техника", field: "Посевная и почвообрабатывающая техника", livestock: "Оборудование ферм", grain: "Зерноток и хранение зерна", irrigation: "Мелиорация и орошение"};
const statusToasts = {in_progress: "Работа начата — диспетчер видит это на пульте", done: "Работа передана диспетчеру на приёмку", closed: "Работа принята, заявка закрыта", assigned: "Заявка возвращена механику"};
const demoPasswords = {dispatcher: "demo-dispatch-2026", mechanic: "demo-mech-2026", mechanic2: "demo-mech2-2026"};
const DRAFT_PREFIX = "agrokontur:draft:";
const state = {user: null, csrf: "", meta: {users: [], assets: []}, tickets: [], detail: null, busy: false, loading: false, listKey: "", lastSync: null, sessionVersion: 0, detailRequest: 0, metaLoaded: false};
let toastTimer;

// Любой текст из базы экранируется перед вставкой в шаблон. HTML от сервера не принимается вообще.
function esc(value) { return String(value ?? "").replace(/[&<>"']/g, (char) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char])).replace(/№ (?=\S)/g, "№\u00a0"); }
function initials(name) { return String(name || "А").trim().split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase(); }
function date(value, short = false) {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return new Intl.DateTimeFormat("ru-RU", short ? {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"} : {day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit"}).format(parsed);
}
function ticketNumber(id) { return `АК-${String(id).padStart(4, "0")}`; }
function isActive(ticket) { return !["done", "closed"].includes(ticket.status); }
// «В простое» — только пока работа не выполнена: после выполнения признак остаётся в истории и в CSV.
function inDowntime(ticket) { return Boolean(ticket.downtime) && isActive(ticket); }
function workSite(ticket) { return ticket.site || ticket.location; }
function badge(status) { return `<span class="badge status-${esc(status)}">${esc(statuses[status] || status)}</span>`; }
function priority(value) { return `<span class="priority priority-${esc(value)}"><span class="priority-dot" aria-hidden="true"></span>${esc(priorities[value] || value)}</span>`; }
function kindTag(kind) { return `<span class="kind kind-${esc(kind)}">${esc(kinds[kind] || kind)}</span>`; }
function downtimeChip() { return `<span class="downtime-chip">Простой</span>`; }
function message(id, text) { const element = $(id); if (element) { element.textContent = text || ""; element.hidden = !text; } }
// Модальный диалог лежит в верхнем слое страницы и перекрывает всё, даже z-index: 1000.
// Поэтому уведомление переносится внутрь открытого диалога, иначе оно окажется под затемнением.
function toast(text, alert = false) {
  clearTimeout(toastTimer);
  const element = $("toast");
  const host = document.querySelector("dialog[open]") || document.body;
  if (element.parentElement !== host) host.append(element);
  element.textContent = text; element.classList.toggle("alert", alert); element.hidden = false;
  toastTimer = setTimeout(() => { element.hidden = true; }, 4500);
}
function syncStatus(ok) {
  $("sync").classList.toggle("offline", !ok);
  $("sync-text").textContent = ok ? "Данные синхронизированы" : "Нет связи · повторяем";
  $("sync").title = ok && state.lastSync ? `Обновлено: ${date(state.lastSync)}` : "Проверь подключение к серверу. Введённый текст остаётся на устройстве.";
}

// Черновики комментария и результата работы хранятся в localStorage этого устройства:
// пропавшая в поле связь или истёкший сеанс не стирают то, что механик успел написать.
function draftKey(ticketId, field) { return `${DRAFT_PREFIX}${state.user.id}:${ticketId}:${field}`; }
function readDraft(ticketId, field) { if (!state.user) return ""; try { return localStorage.getItem(draftKey(ticketId, field)) || ""; } catch { return ""; } }
function saveDraft(ticketId, field, value) {
  if (!state.user) return;
  try { if (value.trim()) localStorage.setItem(draftKey(ticketId, field), value); else localStorage.removeItem(draftKey(ticketId, field)); }
  catch { /* Хранилище недоступно (приватный режим): текст живёт только в поле формы. */ }
}
function dropDraft(ticketId, field) { if (!state.user) return; try { localStorage.removeItem(draftKey(ticketId, field)); } catch { /* нечего удалять */ } }
function clearUserDrafts(userId) {
  try { Object.keys(localStorage).filter((key) => key.startsWith(`${DRAFT_PREFIX}${userId}:`)).forEach((key) => localStorage.removeItem(key)); }
  catch { /* хранилище недоступно */ }
}
// Текст из открытой карточки важнее сохранённого: так при перерисовке не теряются последние символы.
function currentDraft(ticketId, field) {
  const element = $(field);
  if (element && state.detail && state.detail.ticket.id === ticketId) return element.value;
  return readDraft(ticketId, field);
}

function seasonNote(month) {
  if (month <= 1 || month === 11) return ["Межсезонье — время ремонта", "Зимний ремонт и подготовка к весне оформляются видом работ «Подготовка к сезону» — так они не теряются среди поломок."];
  if (month <= 4) return ["Весенние полевые работы", "Простой посевной техники сдвигает агросроки. Отмечай его в заявке — такие заявки собраны в отдельной метрике."];
  if (month <= 7) return ["Заготовка кормов и уборка", "Пиковая нагрузка на технику: критические заявки и простой — первое, на что смотрит диспетчер."];
  return ["Осенние работы и консервация", "После уборки технику ставят на хранение: оформляй консервацию как «Подготовку к сезону»."];
}

async function api(path, options = {}) {
  const sessionVersion = state.sessionVersion;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12000);
  const headers = {"Accept": "application/json", ...options.headers};
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.method && options.method !== "GET") headers["X-CSRF-Token"] = state.csrf;
  try {
    const response = await fetch(path, {...options, body: options.body === undefined ? undefined : JSON.stringify(options.body), headers, credentials: "same-origin", signal: controller.signal, cache: "no-store"});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.error || `Ошибка запроса (${response.status}). Попробуй ещё раз.`);
      error.status = response.status;
      if (response.status === 401 && state.user && sessionVersion === state.sessionVersion && path !== "/api/login") {
        state.user = null;
        showLogin();
        message("login-error", "Сеанс завершён. Войди снова — черновики сохранены на этом устройстве.");
        const expiredVersion = state.sessionVersion;
        const session = await fetch("/api/session", {credentials: "same-origin", cache: "no-store", signal: controller.signal}).then((r) => r.json()).catch(() => null);
        if (session && expiredVersion === state.sessionVersion && !state.user) state.csrf = session.csrf_token;
      }
      throw error;
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError" || error instanceof TypeError) {
      syncStatus(false);
      throw new Error("Сервер не отвечает. Проверь сеть и попробуй снова. Введённый текст сохранён на устройстве.");
    }
    throw error;
  } finally { clearTimeout(timeout); }
}

function showLogin() {
  state.sessionVersion++; state.detailRequest++; state.metaLoaded = false; state.loading = false;
  $("boot").hidden = true; $("workspace").hidden = true; $("login-screen").hidden = false;
  document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  state.detail = null; state.tickets = []; state.listKey = "";
  state.meta = {users: [], assets: []}; state.lastSync = null;
  $("detail-content").replaceChildren(); $("ticket-list").replaceChildren();
  $("create-form").reset(); $("toast").hidden = true;
  message("global-error", ""); $("sync-text").textContent = "Подключаемся…";
  document.title = "АгроКонтур · обслуживание техники в АПК";
}
async function showWorkspace() {
  state.sessionVersion++; state.metaLoaded = false; state.loading = false;
  $("boot").hidden = true; $("login-screen").hidden = true; $("workspace").hidden = false;
  const dispatcher = state.user.role === "dispatcher";
  $("user-name").textContent = state.user.name; $("user-avatar").textContent = initials(state.user.name);
  $("user-role").textContent = state.user.position || (dispatcher ? "Диспетчер" : "Механик");
  $("page-eyebrow").textContent = dispatcher ? "ПУЛЬТ ДИСПЕТЧЕРА" : "РАБОЧЕЕ МЕСТО МЕХАНИКА";
  $("page-title").textContent = dispatcher ? "Обслуживание техники" : "Мои заявки";
  document.title = `${dispatcher ? "Пульт диспетчера" : "Мои заявки"} · АгроКонтур`;
  $("page-subtitle").textContent = dispatcher ? "Назначай механиков, следи за простоями и принимай выполненные работы." : "Техника, место работ и история по заявкам, назначенным тебе.";
  $("nav-title").textContent = dispatcher ? "Обзор заявок" : "Мои заявки";
  $("breadcrumb-role").textContent = dispatcher ? "Обслуживание техники" : "Мои заявки";
  $("list-title").textContent = dispatcher ? "Все заявки" : "Мои заявки";
  $("list-hint").textContent = dispatcher ? "От сигнала о неисправности до приёмки работ" : "Здесь только заявки, назначенные тебе";
  $("queue-metric").dataset.metric = dispatcher ? "new" : "assigned";
  $("queue-label").textContent = dispatcher ? "Без назначения" : "Назначены";
  $("queue-caption").textContent = dispatcher ? "ждут ответственного механика" : "ждут начала работы";
  $("downtime-caption").textContent = dispatcher ? "машины и оборудование стоят" : "стоит техника по твоим заявкам";
  $("progress-caption").textContent = dispatcher ? "механики выполняют сейчас" : "ты выполняешь сейчас";
  $("done-caption").textContent = dispatcher ? "выполнены, ждут твоей приёмки" : "переданы диспетчеру на приёмку";
  const [seasonTitle, seasonText] = seasonNote(new Date().getMonth());
  $("season-title").textContent = seasonTitle; $("season-text").textContent = seasonText;
  $("create").hidden = !dispatcher; $("export").hidden = !dispatcher;
  $("footer-date").textContent = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "long", year: "numeric"}).format(new Date());
  state.listKey = "";
  try { await refresh(true); }
  catch (error) { message("global-error", error.message); }
}
async function boot() {
  $("boot-retry").hidden = true; message("boot-error", "");
  try {
    const session = await api("/api/session"); state.user = session.user; state.csrf = session.csrf_token;
    if (state.user) await showWorkspace(); else showLogin();
  } catch (error) { message("boot-error", error.message); $("boot-retry").hidden = false; }
}

function matchesStatus(ticket, status) {
  if (!status) return true;
  if (status === "active") return isActive(ticket);
  if (status === "downtime") return inDowntime(ticket);
  return ticket.status === status;
}
// Поиск понимает то, чем пользуются в хозяйстве: номер заявки, инвентарный номер, группу техники и место.
function searchText(ticket) {
  return [ticketNumber(ticket.id), ticket.id, ticket.title, ticket.description, ticket.asset_name, categories[ticket.asset_category], ticket.inventory_no, ticket.location, ticket.site, ticket.assignee_name, kinds[ticket.kind]].join(" ").toLocaleLowerCase("ru");
}
function filteredTickets() {
  const query = $("search").value.trim().toLocaleLowerCase("ru").replace(/^#/, "");
  const status = $("status-filter").value, kind = $("kind-filter").value, selectedPriority = $("priority-filter").value;
  return state.tickets.filter((ticket) => matchesStatus(ticket, status) && (!kind || ticket.kind === kind) && (!selectedPriority || ticket.priority === selectedPriority) && (!query || searchText(ticket).includes(query)));
}
function ticketRow(ticket) {
  const down = inDowntime(ticket);
  return `<button class="ticket-row${down ? " is-down" : ""}" data-ticket="${esc(ticket.id)}" aria-label="Открыть заявку ${ticketNumber(ticket.id)}: ${esc(ticket.title)}${down ? ", техника в простое" : ""}"><span class="ticket-main"><span class="ticket-meta"><span class="ticket-number">${ticketNumber(ticket.id)}</span>${kindTag(ticket.kind)}${down ? downtimeChip() : ""}</span><span class="ticket-title">${esc(ticket.title)}</span><span class="ticket-asset">${esc(ticket.asset_name)} <span aria-hidden="true">·</span> ${esc(workSite(ticket))}</span></span>${badge(ticket.status)}${priority(ticket.priority)}<span class="assignee">${ticket.assignee_name ? `<span class="avatar" aria-hidden="true">${esc(initials(ticket.assignee_name))}</span><span class="assignee-name">${esc(ticket.assignee_name)}</span>` : "Не назначен"}</span><span class="row-arrow" aria-hidden="true">›</span></button>`;
}
function renderTickets() {
  if (!state.user) return;
  const tickets = filteredTickets();
  const selectedStatus = $("status-filter").value;
  const downtimeCount = state.tickets.filter(inDowntime).length;
  $("metric-downtime").textContent = downtimeCount;
  document.querySelector("[data-metric=downtime]").classList.toggle("has-alert", downtimeCount > 0);
  $("metric-new").textContent = state.tickets.filter((ticket) => ticket.status === $("queue-metric").dataset.metric).length;
  $("metric-progress").textContent = state.tickets.filter((ticket) => ticket.status === "in_progress").length;
  $("metric-done").textContent = state.tickets.filter((ticket) => ticket.status === "done").length;
  $("nav-count").textContent = state.tickets.length;
  $("list-count").textContent = tickets.length;
  $("shown-count").textContent = `Показано ${tickets.length} из ${state.tickets.length}`;
  $("clear-filters").hidden = !($("search").value || selectedStatus || $("kind-filter").value || $("priority-filter").value);
  document.querySelectorAll("[data-metric]").forEach((button) => { const selected = button.dataset.metric === selectedStatus; button.classList.toggle("selected", selected); button.setAttribute("aria-pressed", String(selected)); });
  const key = JSON.stringify(tickets);
  if (key === state.listKey) return;
  state.listKey = key;
  const focused = document.activeElement?.dataset?.ticket;
  if (!tickets.length) {
    $("ticket-list").innerHTML = `<div class="empty"><strong>${state.tickets.length ? "Ничего не найдено" : "Пока нет заявок"}</strong>${state.tickets.length ? "Попробуй изменить поиск или сбросить фильтры." : state.user.role === "dispatcher" ? "Создай первую заявку на обслуживание техники." : "Заявки, назначенные диспетчером, появятся здесь автоматически."}</div>`;
    return;
  }
  $("ticket-list").innerHTML = tickets.map(ticketRow).join("");
  if (focused) Array.from($("ticket-list").querySelectorAll("[data-ticket]")).find((button) => button.dataset.ticket === focused)?.focus({preventScroll: true});
}
async function refresh(manual = false) {
  if (!state.user || state.loading) return;
  const sessionVersion = state.sessionVersion;
  state.loading = true;
  $("refresh").disabled = true;
  try {
    if (!state.metaLoaded) {
      const meta = await api("/api/meta");
      if (sessionVersion !== state.sessionVersion || !state.user) return;
      state.meta = meta; state.metaLoaded = true;
    }
    const result = await api("/api/tickets");
    if (!state.user || sessionVersion !== state.sessionVersion) return;
    state.tickets = result.tickets; renderTickets();
    if ($("detail-dialog").open && state.detail && !state.busy) {
      const detailRequest = state.detailRequest;
      const fresh = await api(`/api/tickets/${state.detail.ticket.id}`);
      if (sessionVersion !== state.sessionVersion) return;
      if (!state.busy && detailRequest === state.detailRequest && state.detail && fresh.ticket.id === state.detail.ticket.id) {
        // Форму и фокус не трогаем: о чужом изменении сообщаем, а обновить карточку предлагаем явно.
        if (fresh.ticket.version > state.detail.ticket.version) showStale();
        renderEvents(fresh.events);
      }
    }
    state.lastSync = new Date().toISOString(); syncStatus(true); message("global-error", "");
  } catch (error) {
    if (sessionVersion === state.sessionVersion) {
      syncStatus(false);
      if (manual || error.status === 403 || error.status === 404) message("global-error", error.message);
    }
  } finally { if (sessionVersion === state.sessionVersion) { state.loading = false; $("refresh").disabled = false; } }
}
function resetFilters() { $("search").value = ""; $("status-filter").value = ""; $("kind-filter").value = ""; $("priority-filter").value = ""; renderTickets(); }
// Механики сгруппированы по должности: в закрытом списке видно имя, в раскрытом — специализация.
function mechanicOptions(selected, allowEmpty = true) {
  const groups = new Map();
  state.meta.users.filter((user) => user.role === "mechanic").forEach((user) => {
    const position = user.position || "Механики";
    if (!groups.has(position)) groups.set(position, []);
    groups.get(position).push(user);
  });
  const option = (user) => `<option value="${esc(user.id)}"${Number(selected) === user.id ? " selected" : ""}>${esc(user.name)}</option>`;
  return `${allowEmpty ? `<option value="">Не назначен</option>` : ""}${Array.from(groups, ([position, users]) => `<optgroup label="${esc(position)}">${users.map(option).join("")}</optgroup>`).join("")}`;
}
// Техника сгруппирована так, как её делят в хозяйстве: машинный парк отдельно, фермы и зерноток отдельно.
function assetOptions() {
  const order = Object.keys(categories);
  const groups = order.map((category) => [categories[category], state.meta.assets.filter((asset) => asset.category === category)]);
  const other = state.meta.assets.filter((asset) => !order.includes(asset.category));
  if (other.length) groups.push(["Прочее", other]);
  return `<option value="" disabled selected>Выбери технику или оборудование</option>${groups.filter(([, assets]) => assets.length).map(([label, assets]) => `<optgroup label="${esc(label)}">${assets.map((asset) => `<option value="${esc(asset.id)}">${esc(asset.name)} · ${esc(asset.inventory_no)}</option>`).join("")}</optgroup>`).join("")}`;
}
function priorityOptions(selected) { return Object.entries(priorities).map(([value, label]) => `<option value="${value}"${value === selected ? " selected" : ""}>${label}</option>`).join(""); }
function showStale() { if ($("stale-notice")) $("stale-notice").hidden = false; }
function renderEvents(events) {
  if (!$("timeline")) return;
  const key = JSON.stringify(events);
  if ($("timeline").dataset.key === key) return;
  $("timeline").dataset.key = key;
  $("timeline").innerHTML = events.map((event) => `<li class="event-${esc(event.kind)}"><div class="event-heading"><strong>${esc(event.actor_name || "Система")}</strong><time datetime="${esc(event.created_at)}">${esc(date(event.created_at, true))}</time></div><p class="event-body">${esc(event.body)}</p></li>`).join("");
}
function nextStep(ticket, dispatcher) {
  const assignedToMe = ticket.assignee_id === state.user.id;
  if (!dispatcher && assignedToMe && ticket.status === "assigned") return ["Следующий шаг", `<button class="button primary wide" data-status="in_progress">Начать работу →</button><p class="helper">Отметь начало, когда приступишь к работе на месте: диспетчер сразу увидит это на пульте.</p>`];
  if (!dispatcher && assignedToMe && ticket.status === "in_progress") return ["Следующий шаг", `<form id="resolution-form"><label for="resolution">Результат работы</label><textarea id="resolution" required maxlength="4000" rows="4" placeholder="Что сделано, какие детали заменены, как проверена работа техники?"></textarea><div class="action-buttons"><button type="submit" class="button primary">✓ Работа выполнена</button></div><p class="helper">Текст сохраняется на этом устройстве, даже если пропадёт связь. После отправки диспетчер примет работу и закроет заявку.</p></form>`];
  if (!dispatcher) return ["Состояние", `<p class="helper">${{done: "Результат передан диспетчеру. Заявка ждёт приёмки.", closed: "Диспетчер принял работу. Заявка закрыта."}[ticket.status] || "Заявка ждёт следующего шага."}</p>`];
  if (ticket.status === "done") return ["Приёмка работы", `<div class="action-buttons"><button class="button primary" data-status="closed">✓ Принять работу</button><button class="button secondary" data-status="assigned">Вернуть на доработку</button></div><p class="helper">Проверь результат: после приёмки заявка закроется. При возврате результат сбрасывается, а заявка уходит тому же механику.</p>`];
  if (ticket.status === "closed") return ["Повторное открытие", `<button class="button secondary" data-status="assigned">Открыть повторно</button><p class="helper">Если неисправность вернулась, заявка снова уйдёт тому же механику — при необходимости его можно сменить.</p>`];
  return null;
}
function renderDetail(result) {
  const ticket = result.ticket;
  const commentDraft = currentDraft(ticket.id, "comment");
  const resolutionDraft = currentDraft(ticket.id, "resolution");
  state.detail = result;
  const dispatcher = state.user.role === "dispatcher";
  const canAssign = dispatcher && ["new", "assigned"].includes(ticket.status);
  const down = inDowntime(ticket);
  const action = nextStep(ticket, dispatcher);
  const facts = [["Техника", ticket.asset_name], ["Инв. номер", ticket.inventory_no], ["Группа техники", categories[ticket.asset_category] || ticket.asset_category], ["Вид работ", kinds[ticket.kind] || ticket.kind], ["Место работ", workSite(ticket)]];
  if (ticket.site) facts.push(["Место базирования", ticket.location]);
  facts.push(["Ответственный", ticket.assignee_name || "Не назначен"], ["Простой техники", down ? "Да, техника стоит" : ticket.downtime ? "Был отмечен" : "Нет"], ["Создана", date(ticket.created_at)]);
  $("detail-content").innerHTML = `<div class="detail-top"><div class="dialog-heading"><div><span class="eyebrow muted">ЗАЯВКА ${ticketNumber(ticket.id)}</span><h2 id="detail-title">${esc(ticket.title)}</h2></div><button class="icon-button" id="close-detail" aria-label="Закрыть заявку">×</button></div><div class="detail-badges">${badge(ticket.status)}${priority(ticket.priority)}${kindTag(ticket.kind)}</div></div><div class="detail-body"><div id="stale-notice" class="stale-notice" role="status" hidden>Заявку изменили на другом устройстве. Обнови карточку, чтобы не перезаписать чужие изменения — введённый текст сохранится.<br><button id="reload-detail" class="button small secondary">Обновить карточку</button></div>${down ? `<div class="downtime-banner"><strong>Техника в простое</strong><span>Машина остановлена и не выполняет работы. Задача — вернуть её в строй.</span></div>` : ""}<dl class="detail-facts">${facts.map(([term, value]) => `<div><dt>${esc(term)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl><h3 class="section-title">Описание</h3><p class="description">${esc(ticket.description)}</p>${ticket.resolution ? `<section class="detail-section"><h3 class="section-title">Результат работы</h3><p class="description">${esc(ticket.resolution)}</p></section>` : ""}${dispatcher && ticket.status !== "closed" ? `<section class="detail-section"><h3 class="section-title">Управление заявкой</h3><form id="assignment-form"><div class="form-grid"><div><label for="detail-assignee">Ответственный</label><select id="detail-assignee"${canAssign ? "" : " disabled"}>${mechanicOptions(ticket.assignee_id)}</select></div><div><label for="detail-priority">Приоритет</label><select id="detail-priority">${priorityOptions(ticket.priority)}</select></div></div><label class="check-row" for="detail-downtime"><input id="detail-downtime" type="checkbox"${ticket.downtime ? " checked" : ""}><span><strong>Техника в простое</strong><span>Сними отметку, когда машина вернётся в строй</span></span></label><div class="action-buttons"><button class="button secondary" type="submit">Сохранить изменения</button></div>${canAssign ? "" : `<p class="helper">Ответственного можно менять только до начала работы.</p>`}</form></section>` : ""}${action ? `<section class="detail-section"><h3 class="section-title">${action[0]}</h3>${action[1]}</section>` : ""}<p id="detail-error" class="error" role="alert" hidden></p><section class="detail-section"><h3 class="section-title">История заявки</h3><ol id="timeline" class="timeline"></ol></section><section class="detail-section"><form id="comment-form" class="comment-form"><label for="comment">Комментарий по заявке</label><textarea id="comment" rows="3" required maxlength="2000" placeholder="Уточнение, вопрос или заметка: например, какие запчасти нужны"></textarea><button class="button secondary" type="submit">Отправить комментарий</button></form></section></div>`;
  $("comment").value = commentDraft;
  if ($("resolution")) $("resolution").value = resolutionDraft;
  else dropDraft(ticket.id, "resolution");
  renderEvents(result.events);
  $("close-detail").addEventListener("click", () => $("detail-dialog").close());
  $("reload-detail").addEventListener("click", () => openDetail(ticket.id, true));
  $("comment").addEventListener("input", () => saveDraft(ticket.id, "comment", $("comment").value));
  $("resolution")?.addEventListener("input", () => saveDraft(ticket.id, "resolution", $("resolution").value));
  $("assignment-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    // Отправляем только то, что поменялось: сервер отклоняет «пустые» изменения, а история остаётся чистой.
    const body = {};
    if ($("detail-priority").value !== ticket.priority) body.priority = $("detail-priority").value;
    if ($("detail-downtime").checked !== ticket.downtime) body.downtime = $("detail-downtime").checked;
    if (canAssign) { const assignee = $("detail-assignee").value ? Number($("detail-assignee").value) : null; if (assignee !== ticket.assignee_id) body.assignee_id = assignee; }
    if (!Object.keys(body).length) { toast("Изменений нет — сохранять нечего."); return; }
    await patchTicket(body, "Изменения сохранены");
  });
  $("detail-content").querySelectorAll("[data-status]").forEach((button) => button.addEventListener("click", () => patchTicket({status: button.dataset.status}, statusToasts[button.dataset.status] || "Статус обновлён")));
  $("resolution-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const resolution = $("resolution").value.trim();
    if (!resolution) { message("detail-error", "Опиши результат выполненной работы."); return; }
    if (await patchTicket({status: "done", resolution}, statusToasts.done)) dropDraft(ticket.id, "resolution");
  });
  $("comment-form").addEventListener("submit", async (event) => {
    event.preventDefault(); if (state.busy) return;
    const body = $("comment").value.trim(); if (!body) { message("detail-error", "Введи текст комментария."); return; }
    await runDetailAction(async () => {
      await api(`/api/tickets/${ticket.id}/comments`, {method: "POST", body: {body}});
      $("comment").value = ""; dropDraft(ticket.id, "comment");
      const fresh = await api(`/api/tickets/${ticket.id}`);
      if (fresh.ticket.version > state.detail.ticket.version) showStale();
      renderEvents(fresh.events); toast("Комментарий добавлен");
    });
  });
}
async function openDetail(id, reload = false) {
  if (state.busy) return;
  const requestId = ++state.detailRequest;
  const sessionVersion = state.sessionVersion;
  if (!$("detail-dialog").open) {
    state.detail = null; $("detail-content").innerHTML = `<div class="loading-label">Загружаем заявку…</div>`; $("detail-dialog").showModal();
  }
  try {
    const result = await api(`/api/tickets/${id}`);
    if (!$("detail-dialog").open || requestId !== state.detailRequest || sessionVersion !== state.sessionVersion || !state.user) return;
    renderDetail(result);
    if (!reload) $("close-detail").focus({preventScroll: true});
  } catch (error) {
    if (requestId !== state.detailRequest || sessionVersion !== state.sessionVersion) return;
    if (state.detail) message("detail-error", error.message);
    else { $("detail-dialog").close(); toast(error.message, true); }
  }
}
async function runDetailAction(action) {
  if (state.busy) return false;
  state.detailRequest++; // Чтения, начатые до изменения, больше не перерисуют карточку.
  state.busy = true; message("detail-error", "");
  $("detail-content").querySelectorAll("button").forEach((button) => { button.disabled = true; });
  try { await action(); return true; }
  catch (error) { message("detail-error", error.message); if (error.status === 409) showStale(); return false; }
  finally { state.busy = false; $("detail-content").querySelectorAll("button").forEach((button) => { button.disabled = false; }); }
}
async function patchTicket(body, successText) {
  if (!state.detail) return false;
  const ticket = state.detail.ticket;
  return runDetailAction(async () => {
    await api(`/api/tickets/${ticket.id}`, {method: "PATCH", body: {version: ticket.version, ...body}});
    const fresh = await api(`/api/tickets/${ticket.id}`);
    renderDetail(fresh); toast(successText);
    const listing = await api("/api/tickets"); state.tickets = listing.tickets; renderTickets();
  });
}
function updateAssetHint() {
  const asset = state.meta.assets.find((item) => String(item.id) === $("ticket-asset").value);
  message("asset-hint", asset ? `${categories[asset.category] || asset.category} · место базирования: ${asset.location}` : "");
}

$("boot-retry").addEventListener("click", boot);
$("password-toggle").addEventListener("click", () => {
  const visible = $("password").type === "password"; $("password").type = visible ? "text" : "password";
  $("password-toggle").textContent = visible ? "Скрыть" : "Показать";
  $("password-toggle").setAttribute("aria-label", visible ? "Скрыть пароль" : "Показать пароль");
  $("password-toggle").setAttribute("aria-pressed", String(visible));
});
document.querySelectorAll("[data-demo]").forEach((button) => button.addEventListener("click", () => {
  const login = button.dataset.demo; $("username").value = login; $("password").value = demoPasswords[login];
  message("login-error", ""); $("login-form").querySelector("[type=submit]").focus();
}));
$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault(); const button = event.submitter; button.disabled = true; message("login-error", "");
  try {
    state.csrf = (await api("/api/session")).csrf_token;
    const result = await api("/api/login", {method: "POST", body: {username: $("username").value.trim(), password: $("password").value}});
    state.user = result.user; state.csrf = result.csrf_token; $("password").value = ""; resetFilters(); await showWorkspace();
  } catch (error) { message("login-error", error.message); }
  finally { button.disabled = false; }
});
$("logout").addEventListener("click", async () => {
  $("logout").disabled = true;
  const userId = state.user?.id;
  try {
    const result = await api("/api/logout", {method: "POST", body: {}});
    // Явный выход — знак, что устройством может воспользоваться другой человек: черновики удаляем.
    if (userId) clearUserDrafts(userId);
    state.user = null; state.csrf = result.csrf_token || ""; showLogin();
    if (!state.csrf) state.csrf = (await api("/api/session")).csrf_token;
  } catch (error) { toast(error.message, true); }
  finally { $("logout").disabled = false; }
});
$("search").addEventListener("input", renderTickets);
["status-filter", "kind-filter", "priority-filter"].forEach((id) => $(id).addEventListener("change", renderTickets));
$("clear-filters").addEventListener("click", resetFilters);
$("nav-all").addEventListener("click", resetFilters);
$("refresh").addEventListener("click", () => refresh(true));
document.querySelectorAll("[data-metric]").forEach((button) => button.addEventListener("click", () => { $("status-filter").value = $("status-filter").value === button.dataset.metric ? "" : button.dataset.metric; renderTickets(); }));
$("ticket-list").addEventListener("click", (event) => { const button = event.target.closest("[data-ticket]"); if (button) openDetail(Number(button.dataset.ticket)); });
$("create").addEventListener("click", () => {
  if (!state.metaLoaded) { toast("Справочники ещё не загружены. Нажми «Обновить» и попробуй снова.", true); return; }
  $("create-form").reset();
  $("ticket-asset").innerHTML = assetOptions();
  $("ticket-assignee").innerHTML = mechanicOptions(null);
  updateAssetHint(); message("create-error", ""); $("create-dialog").showModal();
});
$("ticket-asset").addEventListener("change", updateAssetHint);
$("create-form").addEventListener("submit", async (event) => {
  event.preventDefault(); const button = event.submitter; button.disabled = true; message("create-error", "");
  try {
    const body = {title: $("ticket-title").value.trim(), description: $("ticket-description").value.trim(), asset_id: Number($("ticket-asset").value), kind: $("ticket-kind").value, priority: $("ticket-priority").value, downtime: $("ticket-downtime").checked, site: $("ticket-site").value.trim(), assignee_id: $("ticket-assignee").value ? Number($("ticket-assignee").value) : null};
    const result = await api("/api/tickets", {method: "POST", body});
    $("create-dialog").close(); resetFilters(); await refresh(true); await openDetail(result.ticket.id); toast(`Заявка ${ticketNumber(result.ticket.id)} создана`);
  } catch (error) { message("create-error", error.message); }
  finally { button.disabled = false; }
});
document.querySelectorAll(".close-dialog").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
$("detail-dialog").addEventListener("cancel", (event) => { if (state.busy) event.preventDefault(); });
document.querySelectorAll("dialog").forEach((dialog) => dialog.addEventListener("close", () => { if ($("toast").parentElement === dialog) document.body.append($("toast")); }));
$("detail-dialog").addEventListener("close", () => { state.detail = null; state.detailRequest++; });
$("create-dialog").addEventListener("cancel", (event) => { if ($("create-form").querySelector("[type=submit]").disabled) event.preventDefault(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("online", () => refresh(true));
window.addEventListener("offline", () => syncStatus(false));
setInterval(() => { if (!document.hidden) refresh(); }, 5000);
boot();
