const subtasksPanel = document.querySelector('#subtasks');
const checklistsPanel = document.querySelector('#checklists');

if (subtasksPanel) setupSubtasks(subtasksPanel);
setupChecklists(checklistsPanel);

function setupSubtasks(panel) {
  const group = panel.querySelector('[data-create-subtask]');
  const form = group.querySelector('form');
  const submit = form.querySelector('[type="submit"]');
  const status = panel.querySelector('[role="status"]');
  const list = panel.querySelector('ul');
  const more = panel.querySelector('[data-more]');
  const refresh = panel.querySelector('[data-refresh]');
  const path = `${commentPath}/subtasks`;
  let version, nextCursor, request = 0, key = crypto.randomUUID(), renew = false;
  watchForm(form);

  async function load(cursor = null) {
    const seq = ++request;
    more.disabled = true;
    refresh.disabled = true;
    try {
      const data = await taskRequest(path + (cursor ? `?cursor=${cursor}` : ''));
      if (seq !== request) return;
      if (!cursor) {
        version = data.version;
        list.replaceChildren();
        group.hidden = !data.can_create;
        if (!isDirty(form)) {
          form.elements.assignee_id.replaceChildren(new Option(taskText('Не назначен', 'Unassigned'), ''),
            ...Object.entries(data.assignees).map(([id, name]) => new Option(name, id)));
          form.elements.column_id.replaceChildren(...data.columns.map(col => new Option(col.name, col.id)));
          watchForm(form);
        }
      }
      for (const child of data.tasks) {
        const item = document.createElement('li');
        const link = Object.assign(document.createElement('a'), {href: `/tasks/${child.id}`, textContent: child.title});
        item.append(link, ` · ${child.archived_at ? taskText('В архиве', 'Archived') : child.status}${child.deadline ? ` · ${child.deadline}` : ''}`);
        list.append(item);
      }
      nextCursor = data.next_cursor;
      more.hidden = nextCursor === null;
      panel.querySelector('[data-progress]').textContent = `· ${data.progress.done}/${data.progress.total}`;
      status.textContent = list.children.length ? '' : taskText('Доступных подзадач пока нет.', 'No visible subtasks yet.');
    } catch { if (seq === request) status.textContent = taskText('Не удалось обновить подзадачи.', 'Could not refresh subtasks.'); }
    finally { if (seq === request) { more.disabled = false; refresh.disabled = false; } }
  }

  panel.addEventListener('toggle', () => { if (panel.open && version === undefined) load(); });
  more.onclick = () => load(nextCursor);
  refresh.onclick = () => { if (!submit.disabled) load(); };
  form.addEventListener('input', () => { key = crypto.randomUUID(); });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const fields = new FormData(form);
    const payload = {title: fields.get('title').trim(), version, column_id: Number(fields.get('column_id')),
      assignee_id: fields.get('assignee_id') ? Number(fields.get('assignee_id')) : null,
      deadline: fields.get('deadline')?.replace('T', ' ') || null, priority: fields.get('priority')};
    const estimate = durationValue(form.querySelector('[data-duration]'));
    if (estimate !== null) payload.estimates = payload.assignee_id ? {people: [{user_id: payload.assignee_id, planned_minutes: estimate}]} : {general_minutes: estimate};
    setFormBusy(form, submit, true);
    try {
      if (renew && !await refreshFormSession()) { showReauth(status); return; }
      const child = await taskRequest(path, 'POST', payload, key);
      notifyTaskWorkspace('changed');
      renew = false;
      form.reset(); key = crypto.randomUUID(); watchForm(form);
      group.open = false;
      await load();
      status.append(taskText('Создана: ', 'Created: '), Object.assign(document.createElement('a'), {href: `/tasks/${child.id}`, textContent: child.title}));
    } catch (error) {
      renew = error.status === 401 || error.message === 'Invalid CSRF token';
      if (renew) showReauth(status);
      else status.textContent = error.status === 409 ? taskText('Задача изменилась. Обновите список и повторите; поля сохранены.', 'The task changed. Refresh the list and retry. Your draft is still here.') : taskText(error.message, 'Could not create the subtask. Check the fields and retry.');
    } finally { setFormBusy(form, submit, false); }
  });
  if (requestedSection === panel.id) panel.open = true;
  else if (panel.open) load();
}

function setupChecklists(panel) {
  const list = panel.querySelector('[data-checklists]');
  const form = panel.querySelector('form');
  const manage = panel.querySelector('[data-manage]');
  const create = panel.querySelector('[data-new-checklist]');
  const status = panel.querySelector('[role="status"]');
  const submit = form.querySelector('[type="submit"]');
  const field = form.elements.text;
  const path = `${commentPath}/checklists`;
  let editor, busy = false, version, renew = false;

  function action(container, text, click, label) {
    const button = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: text});
    if (label) button.setAttribute('aria-label', label);
    button.onclick = () => { if (!busy) click(button); };
    container.append(button);
  }

  function closeEditor() {
    formBaselines.delete(form);
    editor = undefined;
    form.hidden = true;
  }

  function edit(label, endpoint, method, key, value = '') {
    if (!canDiscard(form)) return;
    editor = {endpoint, method, key};
    form.querySelector('[data-editor-label]').textContent = label;
    field.maxLength = key === 'title' ? 200 : 500;
    field.value = value;
    form.hidden = false;
    watchForm(form);
    field.focus();
  }

  function orderButtons(container, rows, index, url, label) {
    for (const [shift, text] of [[-1, taskText('Выше', 'Move up')], [1, taskText('Ниже', 'Move down')]]) {
      const target = index + shift;
      if (target < 0 || target >= rows.length) continue;
      action(container, text, button => {
        const ids = rows.map(row => row.id);
        [ids[index], ids[target]] = [ids[target], ids[index]];
        mutate(url, 'PUT', {ids}, button);
      }, `${text}: ${label}`);
    }
  }

  async function load() {
    try {
      const data = await taskRequest(path);
      version = data.version;
      manage.hidden = !data.can_edit;
      create.hidden = !data.can_edit || !panel.hasAttribute('data-managing');
      panel.querySelector('[data-progress]').textContent = `· ${data.progress.done}/${data.progress.total}`;
      list.replaceChildren();
      status.textContent = data.checklists.length ? '' : taskText('Чек-листов пока нет.', 'No checklists yet.');
      for (const [index, checklist] of data.checklists.entries()) {
        const section = document.createElement('section');
        const endpoint = `/api/checklists/${checklist.id}`;
        section.append(Object.assign(document.createElement('h3'), {textContent: `${checklist.title} · ${checklist.done}/${checklist.total}`}));
        const content = Object.assign(document.createElement('ol'), {className: 'checklist-items'});
        for (const [rowIndex, item] of checklist.items.entries()) {
          const row = document.createElement('li');
          const itemPath = `/api/checklist-items/${item.id}`;
          const label = document.createElement('label');
          const checked = item.completed_at !== null;
          const checkbox = Object.assign(document.createElement('input'), {type: 'checkbox', checked, disabled: !data.can_check});
          checkbox.onchange = async () => {
            const completed = checkbox.checked;
            if (!await mutate(`${itemPath}/completion`, 'PUT', {completed}, checkbox)) checkbox.checked = checked;
          };
          label.append(checkbox, ` ${item.body}`);
          row.append(label);
          if (data.can_edit) {
            const tools = Object.assign(document.createElement('div'), {className: 'checklist-tools'});
            action(tools, taskText('Изменить', 'Edit'), () => edit(taskText('Редактирование пункта', 'Edit item'), itemPath, 'PATCH', 'body', item.body));
            action(tools, taskText('Удалить', 'Delete'), button => mutate(itemPath, 'DELETE', {}, button, taskText('Удалить пункт?', 'Delete this item?')));
            orderButtons(tools, checklist.items, rowIndex, `${endpoint}/items/order`, item.body);
            row.append(tools);
          }
          content.append(row);
        }
        section.append(content);
        if (data.can_edit) {
          const tools = Object.assign(document.createElement('div'), {className: 'checklist-tools'});
          action(tools, taskText('Добавить пункт', 'Add item'), () => edit(`${taskText('Новый пункт', 'New item')}: ${checklist.title}`, `${endpoint}/items`, 'POST', 'body'));
          action(tools, taskText('Переименовать', 'Rename'), () => edit(taskText('Название чек-листа', 'Checklist title'), endpoint, 'PATCH', 'title', checklist.title));
          action(tools, taskText('Удалить список', 'Delete checklist'), button => mutate(endpoint, 'DELETE', {}, button, taskText('Удалить чек-лист со всеми его пунктами?', 'Delete this checklist and all its items?')));
          orderButtons(tools, data.checklists, index, `${path}/order`, checklist.title);
          section.append(tools);
        }
        list.append(section);
      }
    } catch {
      status.textContent = taskText('Не удалось обновить чек-листы. Нажмите «Обновить».', 'Could not load checklists. Select “Refresh” to retry.');
    }
  }

  async function mutate(endpoint, method, fields, control, confirmMessage) {
    if (busy || (confirmMessage && !window.confirm(confirmMessage))) return false;
    if (control !== submit && editor && isDirty(form)) {
      status.textContent = taskText('Сохраните или отмените текущую правку.', 'Save or cancel the current edit first.');
      return false;
    }
    busy = true;
    control.disabled = true;
    if (control === submit) setFormBusy(form, submit, true);
    try {
      if (renew && !await refreshFormSession()) { showReauth(status); return false; }
      await taskRequest(endpoint, method, {...fields, version});
      notifyTaskWorkspace('changed');
      renew = false;
      closeEditor();
      await load();
      return true;
    } catch (error) {
      renew = error.status === 401 || error.message === 'Invalid CSRF token';
      if (renew) showReauth(status);
      else status.textContent = error.status === 409 ? taskText('Чек-лист изменился. Скопируйте черновик, затем обновите список.', 'The checklist changed. Copy your draft, then refresh the list.') : taskText(error.message, 'Could not update the checklist. Try again.');
      return false;
    } finally {
      busy = false;
      if (control === submit) setFormBusy(form, submit, false);
      else control.disabled = false;
    }
  }

  panel.addEventListener('toggle', () => { if (panel.open && version === undefined && !busy) load(); });
  panel.querySelector('[data-refresh]').onclick = async () => {
    if (busy || !canDiscard(form)) return;
    closeEditor();
    busy = true;
    try { await load(); } finally { busy = false; }
  };
  manage.onclick = () => {
    if (busy || !canDiscard(form)) return;
    closeEditor();
    const open = panel.toggleAttribute('data-managing');
    manage.setAttribute('aria-pressed', open);
    manage.textContent = open ? taskText('Скрыть управление', 'Hide checklist controls') : taskText('Управлять списками', 'Manage checklists');
    create.hidden = !open;
  };
  create.onclick = () => { if (!busy) edit(taskText('Название нового чек-листа', 'New checklist title'), path, 'POST', 'title'); };
  form.querySelector('[data-cancel]').onclick = () => { if (canDiscard(form)) closeEditor(); };
  form.onsubmit = event => {
    event.preventDefault();
    if (editor && field.value.trim()) mutate(editor.endpoint, editor.method, {[editor.key]: field.value.trim()}, submit);
  };
  if (requestedSection === panel.id) panel.open = true;
  else if (panel.open) load();
}
