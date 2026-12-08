const effortPanel = document.querySelector('#effort');
const effortStatus = effortPanel.querySelector('[data-effort-status]');
const estimateForm = effortPanel.querySelector('[data-estimates]');
const allocationForm = effortPanel.querySelector('[data-allocation]');
const timeForm = effortPanel.querySelector('[data-log]');
const quickTimeButton = document.querySelector('[data-quick-time]');
const effortPath = `${commentPath}/effort`;
let effortData, timeEdit, timeKey = crypto.randomUUID(), effortBusy = false, effortRefresh = false, effortReauth = false, focusTime = false;

function resetTimeEdit(entry) {
  if (!canDiscard(timeForm)) return;
  timeEdit = entry;
  timeKey = crypto.randomUUID();
  timeForm.elements.work_date.value = entry?.work_date || effortPanel.dataset.today;
  timeForm.elements.note.value = entry?.note ?? '';
  durationValue(timeForm, entry?.duration_minutes ?? null);
  timeForm.querySelector('[data-log-label]').textContent = entry ? taskText('Правка записи времени', 'Edit time entry') : taskText('Новая запись времени', 'New time entry');
  timeForm.querySelector('[data-cancel-edit]').hidden = !entry;
  timeForm.hidden = !entry && !effortData.can_log;
  watchForm(timeForm);
  if (entry) timeForm.elements.work_date.focus();
}

async function loadEffort(cursor) {
  if (effortBusy) return;
  effortBusy = true;
  effortStatus.textContent = taskText('Загрузка…', 'Loading…');
  try {
    const data = await taskRequest(effortPath + (cursor ? `?cursor=${cursor}` : ''));
    const rows = effortPanel.querySelector('[data-entries]');
    if (!cursor) {
      effortData = data;
      effortRefresh = false;
      const pairs = [[taskText('Оценка задачи', 'Task estimate'), minutesText(data.planned_minutes)], [taskText('Факт задачи', 'Actual time'), minutesText(data.fact_minutes)],
        [taskText('Осталось по оценке', 'Estimated time remaining'), minutesText(data.remaining_minutes)], [taskText('Факт − оценка', 'Actual − estimate'), `${minutesText(data.deviation_minutes)}${data.deviation_pct === null ? '' : ` (${data.deviation_pct}%)`}`],
        [taskText('С доступными подзадачами', 'Including visible subtasks'), `${minutesText(data.rollup_planned_minutes)} / ${minutesText(data.rollup_fact_minutes)}`],
        [taskText('Пул переноса', 'Transfer pool'), minutesText(data.pending_minutes)], [taskText('Учтённый план прежних исполнителей', 'Retained plan from former assignees'), minutesText(data.retained_minutes)],
        [taskText('Качество оценки', 'Estimate coverage'), {complete: taskText('Полная', 'Complete'), partial: taskText('Частичная', 'Partial'), missing: taskText('Не задана', 'Not set')}[data.estimate_state]]];
      effortPanel.querySelector('[data-effort-values]').replaceChildren(...pairs.map(([label, value]) => {
        const item = document.createElement('div');
        item.append(Object.assign(document.createElement('dt'), {textContent: label}), Object.assign(document.createElement('dd'), {textContent: value}));
        return item;
      }));
      const summary = `${taskText('План', 'Plan')} ${minutesText(data.rollup_planned_minutes)} · ${taskText('факт', 'actual')} ${minutesText(data.rollup_fact_minutes)}`;
      document.querySelector('[data-effort-summary]').textContent = summary;
      quickTimeButton.hidden = !data.can_log;
      estimateForm.hidden = !data.can_plan;
      const people = data.people.length ? data.people : [{user_id: '', name: taskText('Общий план', 'General plan'), planned_minutes: data.general_minutes, fact_minutes: data.fact_minutes, active: true}];
      const label = p => `${taskText('План', 'Plan')}: ${minutesText(p.planned_minutes)} · ${taskText('факт', 'actual')}: ${minutesText(p.fact_minutes)}${p.active ? '' : ` · ${taskText('допуск отозван', 'access revoked')}`}`;
      const readOnly = effortPanel.querySelector('[data-effort-people]');
      readOnly.hidden = data.can_plan || !data.people.length;
      if (!readOnly.hidden) readOnly.replaceChildren(...data.people.map(p => Object.assign(document.createElement('li'), {textContent: `${p.name} · ${label(p)}`})));
      const editor = estimateForm.querySelector('[data-people]');
      const preserve = isDirty(estimateForm);
      const previous = new Map([...editor.children].map(field => [field.dataset.user, field]));
      editor.replaceChildren(...people.map(person => {
        const kept = preserve && previous.get(String(person.user_id));
        const field = kept || estimateForm.querySelector('template').content.firstElementChild.cloneNode(true);
        field.dataset.user = person.user_id;
        field.disabled = !person.active;
        field.querySelector('legend').textContent = person.name;
        field.querySelector('[data-current]').textContent = label(person);
        if (!kept || !person.active) durationValue(field, person.planned_minutes);
        return field;
      }));
      const transfer = estimateForm.querySelector('[data-transfer]');
      transfer.hidden = !data.pending_minutes;
      transfer.disabled = transfer.hidden;
      if (!preserve || transfer.hidden) durationValue(transfer, null);
      if (!preserve) watchForm(estimateForm);
      const person = allocationForm.elements.user_id;
      const selected = person.value;
      person.replaceChildren(new Option(taskText('Выберите исполнителя', 'Select an assignee'), ''), ...data.people.filter(p => p.active && p.planned_minutes !== null).map(p => new Option(p.name, p.user_id)));
      person.value = selected;
      if (person.selectedIndex === -1) person.selectedIndex = 0;
      allocationForm.hidden = !data.can_plan || person.options.length === 1 && !data.allocations.length;
      if (!isDirty(allocationForm)) watchForm(allocationForm);
      const allocations = effortPanel.querySelector('[data-allocations]');
      allocations.replaceChildren(...data.allocations.map(item => {
        const row = document.createElement('li');
        row.textContent = `${item.work_date} · ${data.people.find(p => p.user_id === item.user_id)?.name || `#${item.user_id}`} · ${minutesText(item.planned_minutes)}`;
        if (data.can_plan) {
          const button = Object.assign(document.createElement('button'), {className: 'btn-ghost', type: 'button', textContent: taskText('Снять', 'Remove')});
          button.onclick = () => { if (window.confirm(taskText('Снять распределение на эту дату?', 'Remove the allocation for this date?'))) saveEffort(allocationForm, `${commentPath}/allocations`, 'PUT', {...item, planned_minutes: 0, version: effortData.version}, undefined, true); };
          row.append(button);
        }
        return row;
      }));
      if (!data.allocations.length) allocations.textContent = taskText('План по датам не распределён.', 'No time is allocated to dates.');
      if (timeEdit) {
        const current = data.entries.find(e => e.id === timeEdit.id);
        if (current?.can_edit) {
          timeEdit = current;
          timeForm.querySelector('[data-log-label]').textContent = `${taskText('Правка записи. Сейчас', 'Editing entry. Current value')}: ${current.work_date} · ${minutesText(current.duration_minutes)}${current.note ? ` · ${current.note}` : ''}`;
        }
      }
      timeForm.hidden = !data.can_log && !timeEdit;
      if (!isDirty(timeForm)) watchForm(timeForm);
      if (focusTime && !timeForm.hidden) timeForm.querySelector('[data-hours]').focus();
      focusTime = false;
      rows.replaceChildren();
    }
    for (const entry of data.entries) {
      const li = document.createElement('li');
      li.append(`${entry.work_date} · ${entry.name} · ${minutesText(entry.duration_minutes)}${entry.note ? ` · ${entry.note}` : ''}`);
      if (entry.can_edit) {
        const edit = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: taskText('Исправить', 'Edit')});
        edit.onclick = () => resetTimeEdit(entry);
        const remove = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: taskText('Удалить', 'Delete')});
        remove.onclick = () => { if (window.confirm(taskText('Удалить запись времени? Изменение останется в истории.', 'Delete this time entry? The change will remain in the activity log.'))) saveEffort(timeForm, `/api/time-entries/${entry.id}`, 'DELETE', {version: entry.version}, undefined, true); };
        li.append(edit, remove);
      }
      rows.append(li);
    }
    if (!rows.children.length) rows.textContent = taskText('Фактических записей пока нет.', 'No time entries yet.');
    const more = effortPanel.querySelector('[data-more]');
    more.hidden = data.next_cursor === null;
    more.onclick = () => loadEffort(data.next_cursor);
    effortStatus.textContent = '';
  } catch (error) {
    if (error.status === 401) showReauth(effortStatus);
    else effortStatus.textContent = taskText(error.message, 'Could not load time entries and estimates. Refresh from the server to retry.');
  } finally { effortBusy = false; focusTime = false; }
}

async function saveEffort(form, path, method, payload, key, keepDraft = false) {
  if (effortBusy || effortRefresh) return;
  const button = form.querySelector('[type=submit]');
  effortBusy = true;
  setFormBusy(form, button, true);
  try {
    if (effortReauth && !await refreshFormSession()) { showReauth(effortStatus); return; }
    await taskRequest(path, method, payload, key);
    notifyTaskWorkspace('changed');
    effortReauth = false;
    if (!keepDraft) formBaselines.delete(form);
    setFormBusy(form, button, false);
    if (!keepDraft && form === timeForm) resetTimeEdit(undefined);
    if (!keepDraft && form === allocationForm) form.reset();
    effortBusy = false;
    await loadEffort();
    if (!effortStatus.textContent) effortStatus.textContent = taskText('Сохранено.', 'Saved.');
  } catch (error) {
    effortReauth = error.status === 401 || error.message === 'Invalid CSRF token';
    if (effortReauth) showReauth(effortStatus);
    else effortStatus.textContent = error.status === 409 ? taskText(`${error.message} Нажмите «Сверить с сервером». Черновик сохранён.`, 'The task changed. Select “Refresh from server” to compare it with your draft.') : taskText(error.message, 'Could not save. Check the values and try again.');
    if (error.status === 409) effortRefresh = true;
  } finally { setFormBusy(form, button, false); effortBusy = false; }
}

estimateForm.onsubmit = event => {
  event.preventDefault();
  const fields = [...estimateForm.querySelectorAll('[data-person]:not(:disabled)')];
  const general = fields.find(f => !f.dataset.user);
  const transfer = estimateForm.querySelector('[data-transfer]');
  saveEffort(estimateForm, `${commentPath}/estimates`, 'PUT', {version: effortData.version,
    general_minutes: general ? durationValue(general) : null, people: fields.filter(f => f.dataset.user).map(f => ({user_id: Number(f.dataset.user), planned_minutes: durationValue(f)})),
    transfer_minutes: transfer.disabled ? 0 : durationValue(transfer) ?? 0});
};
allocationForm.onsubmit = event => {
  event.preventDefault();
  const value = durationValue(allocationForm);
  if (value === null) { effortStatus.textContent = taskText('Укажите часы или минуты распределения.', 'Enter hours or minutes to allocate.'); return; }
  saveEffort(allocationForm, `${commentPath}/allocations`, 'PUT', {version: effortData.version, user_id: Number(allocationForm.elements.user_id.value),
    work_date: allocationForm.elements.work_date.value, planned_minutes: value});
};
timeForm.onsubmit = event => {
  event.preventDefault();
  const value = durationValue(timeForm);
  if (!value) { effortStatus.textContent = taskText('Укажите длительность больше нуля.', 'Enter a duration greater than zero.'); return; }
  saveEffort(timeForm, timeEdit ? `/api/time-entries/${timeEdit.id}` : `${commentPath}/time-entries`, timeEdit ? 'PATCH' : 'POST',
    {version: timeEdit?.version ?? effortData.version, work_date: timeForm.elements.work_date.value, duration_minutes: value, note: timeForm.elements.note.value}, timeKey);
};
timeForm.oninput = () => { timeKey = crypto.randomUUID(); };
timeForm.querySelector('[data-cancel-edit]').onclick = () => resetTimeEdit(undefined);
effortPanel.addEventListener('toggle', () => { if (effortPanel.open && !effortData) loadEffort(); });
effortPanel.querySelector('[data-refresh]').onclick = () => loadEffort();
quickTimeButton.addEventListener('click', () => {
  history.replaceState(history.state, '', '#effort');
  showTaskSection('effort');
  if (effortData && !timeForm.hidden) timeForm.querySelector('[data-hours]').focus();
  else if (!effortData) {
    focusTime = true;
    void loadEffort();
  }
});
window.addEventListener('hashchange', () => { if (location.hash === '#effort') effortPanel.open = true; });
if (location.hash === '#effort' || requestedSection === 'effort') effortPanel.open = true;
else if (effortPanel.open) loadEffort();
