const formBaselines = new Map();
const busyLabels = new WeakMap();
const busyFields = new WeakMap();
const taskText = (ru, en) => document.documentElement.lang === 'en' ? en : ru;
const discardMessage = document.documentElement.lang === 'en'
  ? 'Discard unsaved changes?' : 'Отбросить несохранённые изменения?';

function durationValue(container, ...values) {
  const hours = container.querySelector('[data-hours]');
  const minutes = container.querySelector('[data-minutes]');
  if (values.length) {
    const [value] = values;
    hours.value = value === null ? '' : Math.floor(value / 60);
    minutes.value = value === null ? '' : value % 60;
  }
  return hours.value === '' && minutes.value === '' ? null : Number(hours.value) * 60 + Number(minutes.value);
}

function minutesText(value) {
  const en = document.documentElement.lang === 'en';
  if (value === null) return en ? 'Not set' : 'Не задано';
  const hours = Math.floor(Math.abs(value) / 60), minutes = Math.abs(value) % 60;
  return `${value < 0 ? '−' : ''}${[hours && `${hours} ${en ? 'h' : 'ч'}`, (minutes || !hours) && `${minutes} ${en ? 'min' : 'мин'}`].filter(Boolean).join(' ')}`;
}

async function taskRequest(url, method = 'GET', body, key) {
  const response = await fetch(url, {method, headers: {
    'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content,
    ...(body && {'Content-Type': 'application/json'}), ...(key && {'Idempotency-Key': key}),
  }, body: body ? JSON.stringify(body) : undefined});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(data.error || taskText('Запрос не выполнен.', 'Request failed.')), {status: response.status, data});
  return data;
}

function watchForm(container, snapshot = () => JSON.stringify([...container.querySelectorAll('input, select, textarea')].map(field =>
  field.type === 'checkbox' || field.type === 'radio' ? field.checked : field.value))) {
  formBaselines.set(container, {snapshot, initial: snapshot()});
}

function isDirty(container) {
  const baseline = formBaselines.get(container);
  return baseline && baseline.initial !== baseline.snapshot();
}

function hasDirtyForms() {
  return [...formBaselines.keys()].some(isDirty);
}

function canDiscard(container) {
  if (container.getAttribute('aria-busy') === 'true') return false;
  if (isDirty(container) && !window.confirm(discardMessage)) return false;
  formBaselines.delete(container);
  return true;
}

function setFormBusy(container, button, busy) {
  container.setAttribute('aria-busy', String(busy));
  if (busy) {
    container.setAttribute('data-mutation', '');
    const fields = [...container.querySelectorAll('input:not(:disabled), select:not(:disabled), textarea:not(:disabled)')];
    busyFields.set(button, fields);
    fields.forEach(field => { field.disabled = true; });
    busyLabels.set(button, [...button.childNodes]);
    button.textContent = document.documentElement.lang === 'en' ? 'Saving…' : 'Сохранение…';
  } else if (busyLabels.has(button)) {
    button.replaceChildren(...busyLabels.get(button));
    busyLabels.delete(button);
    busyFields.get(button).forEach(field => { field.disabled = false; });
    busyFields.delete(button);
  }
  button.disabled = busy;
}

async function refreshFormSession() {
  const response = await fetch('/api/session');
  if (!response.ok) return false;
  const {id, csrf} = await response.json();
  if (String(id) !== document.querySelector('meta[name="actor-id"]')?.content) return false;
  document.querySelector('meta[name="csrf-token"]').content = csrf;
  return true;
}

function showReauth(status, after) {
  const english = document.documentElement.lang === 'en';
  const link = document.createElement('a');
  link.href = '/login';
  link.target = '_blank';
  link.rel = 'noopener';
  link.textContent = english ? 'Sign in in a new tab' : 'Войти в новой вкладке';
  status.replaceChildren(english ? 'Session expired. ' : 'Сессия истекла. ', link, after ?? (english ?
    ' with the same account, then return and retry.' : ' под тем же аккаунтом, затем вернитесь и повторите сохранение.'));
}

document.querySelectorAll('form[data-path], #tag-add-form').forEach(form => watchForm(form));
document.querySelectorAll('form[data-native-save]').forEach(form => {
  const button = form.querySelector('button[type="submit"]');
  form.addEventListener('submit', event => {
    if (button.disabled) { event.preventDefault(); return; }
    button.disabled = true;
    button.textContent = taskText('Сохранение…', 'Saving…');
  });
  window.addEventListener('pageshow', () => {
    button.disabled = false;
    button.textContent = taskText('Восстановить', 'Restore');
  });
});
window.addEventListener('beforeunload', event => {
  if (hasDirtyForms() || document.querySelector('[aria-busy="true"][data-mutation]')) {
    event.preventDefault();
    event.returnValue = '';
  }
});

document.addEventListener('click', async event => {
  const button = event.target.closest('[data-copy-task]');
  if (!button || !/^[1-9]\d*$/.test(button.dataset.copyTask)) return;
  const path = new URL(`/tasks/${button.dataset.copyTask}`, location.origin).href;
  const link = new URL(path);
  const active = document.querySelector('.task-section-nav [aria-current]')?.hash.slice(1);
  if (active && active !== 'overview') link.hash = active;
  try {
    await navigator.clipboard.writeText(link.href);
    const label = button.textContent;
    button.textContent = document.documentElement.lang === 'en' ? 'Link copied' : 'Ссылка скопирована';
    setTimeout(() => { button.textContent = label; }, 1500);
  } catch {
    window.prompt(document.documentElement.lang === 'en' ? 'Copy this link:' : 'Скопируйте ссылку:', link.href);
  }
});
