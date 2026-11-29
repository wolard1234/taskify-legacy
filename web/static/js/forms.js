const formBaselines = new Map();
const busyLabels = new WeakMap();
const busyFields = new WeakMap();
const discardMessage = document.documentElement.lang === 'en'
  ? 'Discard unsaved changes?' : 'Отбросить несохранённые изменения?';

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

function showReauth(status) {
  const english = document.documentElement.lang === 'en';
  const link = document.createElement('a');
  link.href = '/login';
  link.target = '_blank';
  link.rel = 'noopener';
  link.textContent = english ? 'Sign in in a new tab' : 'Войти в новой вкладке';
  status.replaceChildren(english ? 'Session expired. ' : 'Сессия истекла. ', link, english ?
    ' with the same account, then return and retry.' : ' под тем же аккаунтом, затем вернитесь и повторите сохранение.');
}

document.querySelectorAll('form[data-path], #tag-add-form').forEach(form => watchForm(form));
document.querySelectorAll('form[data-native-save]').forEach(form => {
  const button = form.querySelector('button[type="submit"]');
  form.addEventListener('submit', event => {
    if (button.disabled) { event.preventDefault(); return; }
    button.disabled = true;
    button.textContent = 'Сохранение…';
  });
  window.addEventListener('pageshow', () => {
    button.disabled = false;
    button.textContent = 'Восстановить';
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
  try {
    await navigator.clipboard.writeText(path);
    const label = button.textContent;
    button.textContent = document.documentElement.lang === 'en' ? 'Link copied' : 'Ссылка скопирована';
    setTimeout(() => { button.textContent = label; }, 1500);
  } catch {
    window.prompt(document.documentElement.lang === 'en' ? 'Copy this link:' : 'Скопируйте ссылку:', path);
  }
});
