const calendarPage = document.querySelector('[data-calendar]');
const calendarStatus = calendarPage.querySelector('[data-calendar-status]');
const calendarForms = [...calendarPage.querySelectorAll('[data-calendar-form]')];
let calendarBusy = false, calendarReauth = false;

async function saveCalendar(form, change) {
  if (calendarBusy) return;
  const button = form.querySelector('[type=submit]');
  calendarBusy = true;
  setFormBusy(form, button, true);
  try {
    if (calendarReauth && !await refreshFormSession()) { showReauth(calendarStatus); return; }
    const result = await taskRequest(calendarPage.dataset.calendar, 'PUT', {...change, version: Number(calendarPage.dataset.version)});
    calendarReauth = false;
    if (!change.operation.startsWith('delete_')) watchForm(form);
    calendarPage.dataset.version = result.version;
    setFormBusy(form, button, false);
    if (!hasDirtyForms()) location.reload();
    else calendarStatus.textContent = taskText('Сохранено. Обновите календарь после сохранения другого черновика.', 'Saved. Refresh the calendar after saving your other draft.');
  } catch (error) {
    calendarReauth = error.status === 401 || error.message === 'Invalid CSRF token';
    if (calendarReauth) showReauth(calendarStatus);
    else if (error.status === 409) calendarStatus.textContent = taskText(`${error.message} Откройте актуальный календарь в другой вкладке, чтобы сверить черновик.`, 'The calendar changed. Open the latest calendar in another tab to compare it with your draft.');
    else calendarStatus.textContent = error.status ? taskText(error.message, 'Could not save. Check the date and working hours, then retry.') :
      taskText('Нет ответа от сервера. Повторите или проверьте актуальный календарь.', 'No response from the server. Retry or check the current calendar.');
  }
  finally { calendarBusy = false; setFormBusy(form, button, false); }
}

for (const form of calendarForms) {
  const operation = form.dataset.calendarForm;
  if (operation === 'pattern') [...form.querySelectorAll('[data-duration]')].forEach((field, i) => durationValue(field, i < 5 ? 480 : 0));
  else {
    form.elements.kind.onchange = () => {
      const field = form.querySelector('[data-duration]');
      field.hidden = form.elements.kind.value !== 'adjustment';
      if (field.hidden) durationValue(field, null);
    };
    form.elements.kind.onchange();
  }
  watchForm(form);
  form.onsubmit = event => {
    event.preventDefault();
    const minutes = [...form.querySelectorAll('[data-duration]')].map(field => durationValue(field));
    if (operation === 'pattern' && minutes.includes(null) || operation === 'exception' && form.elements.kind.value === 'adjustment' && minutes[0] === null) {
      calendarStatus.textContent = taskText('Укажите рабочие часы явно, в том числе ноль.', 'Enter working hours explicitly, including zero.'); return;
    }
    saveCalendar(form, operation === 'pattern' ? {operation, effective_from: form.elements.day.value, minutes} :
      {operation, work_date: form.elements.day.value, kind: form.elements.kind.value, minutes: minutes[0] ?? 0});
  };
}

calendarPage.addEventListener('click', event => {
  const button = event.target.closest('[data-calendar-edit], [data-calendar-delete]');
  if (!button || calendarBusy) return;
  const operation = button.dataset.calendarEdit || button.dataset.calendarDelete;
  const form = calendarForms.find(candidate => candidate.dataset.calendarForm === operation);
  const day = button.dataset.date;
  if (button.dataset.calendarDelete) {
    if (window.confirm(taskText('Удалить настройку? Ёмкость и загрузка будут пересчитаны.', 'Delete this setting? Capacity and workload will be recalculated.'))) saveCalendar(form, {operation: `delete_${operation}`, [operation === 'pattern' ? 'effective_from' : 'work_date']: day});
    return;
  }
  if (!canDiscard(form)) return;
  watchForm(form);
  form.closest('details').open = true;
  form.elements.day.value = day;
  const values = JSON.parse(button.dataset.values);
  if (operation === 'pattern') [...form.querySelectorAll('[data-duration]')].forEach((field, i) => durationValue(field, values[i]));
  else { form.elements.kind.value = values[0]; form.elements.kind.onchange(); durationValue(form, values[1]); }
  form.elements.day.focus();
});
