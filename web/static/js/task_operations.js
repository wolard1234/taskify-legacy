const operationDialog = document.querySelector('#task-operation');
const operationZone = operationDialog?.dataset.zone;
const taskText = (ru, en) => document.documentElement.lang === 'en' ? en : ru;

function deadlineValue(fields, value) {
  const date = fields.querySelector('[name=deadline_date]');
  const time = fields.querySelector('[name=deadline_time]');
  if (value !== undefined) {
    date.value = value?.slice(0, 10) || '';
    time.value = value?.slice(11, 16) || '';
  }
  if (time.value && !date.value) date.setCustomValidity(taskText('Выберите дату или очистите время.', 'Select a date or clear the time.'));
  else date.setCustomValidity('');
  fields.querySelector('[data-due-preview]').textContent = date.value
    ? `${date.value.split('-').reverse().join('.')} ${time.value || '23:59'} · ${operationZone}` : taskText('Без срока', 'No deadline');
  return date.value ? `${date.value}${time.value ? ' ' + time.value : ''}` : null;
}

document.addEventListener('input', event => {
  const fields = event.target.closest('[data-deadline-fields]');
  if (fields) deadlineValue(fields);
});
document.addEventListener('click', event => {
  const button = event.target.closest('[data-due-preset]');
  if (!button || button.closest('[aria-busy=true]')) return;
  const fields = button.closest('[data-deadline-fields]');
  if (button.dataset.duePreset === '') { deadlineValue(fields, null); return; }
  const dateNow = Object.fromEntries(new Intl.DateTimeFormat('en', {
    timeZone: operationZone, year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts().map(({type, value}) => [type, value]));
  const utc = new Date(Date.UTC(+dateNow.year, +dateNow.month - 1, +dateNow.day + Number(button.dataset.duePreset)));
  deadlineValue(fields, utc.toISOString().slice(0, 10));
});

if (operationDialog) {
  const form = operationDialog.querySelector('form');
  const fields = form.querySelector('[data-deadline-fields]');
  const groups = [...form.querySelectorAll('[data-command]')];
  const button = form.querySelector('[type=submit]');
  const preview = form.querySelector('[data-operation-preview]');
  const status = form.querySelector('[data-operation-status]');
  const rebase = form.querySelector('[data-rebase]');
  const copyOptions = form.querySelector('[data-copy-options]');
  const warning = form.querySelector('[data-assignment-warning]');
  const {title, priority, assignee, board, column, assignees, dates, subtasks, plan} = form.elements;
  const labels = {create: taskText('Новая задача', 'New task'), archive: taskText('Архивировать задачу', 'Archive task'),
    priority: taskText('Изменить приоритет', 'Change priority'), assignee: taskText('Изменить исполнителя', 'Change assignee'),
    deadline: taskText('Изменить срок', 'Change deadline'), duplicate: taskText('Дублировать задачу', 'Duplicate task'),
    'move-board': taskText('Перенести задачу', 'Move task')};
  const previewLabel = taskText('Предпросмотр', 'Preview');
  let command, current, pending, confirmation, key, columnLoad, targetColumn, activeBoard, resumeSession;
  const transfer = () => command === 'duplicate' || command === 'move-board';
  const api = async (path, body, method) => {
    const response = await fetch(path, body === undefined ? {} : {method, headers: {
      'Content-Type': 'application/json', 'Idempotency-Key': key,
      'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content,
    }, body: JSON.stringify(body)}).catch(() => { throw new Error(taskText('Нет ответа от сервера. Проверьте связь и повторите.', 'No response. Check your connection and try again.')); });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(data.error || taskText('Запрос не выполнен. Повторите.', 'Request failed. Try again.')), {code: response.status, data});
    return data;
  };
  const resetPreview = () => {
    confirmation = undefined;
    preview.hidden = true;
    button.textContent = previewLabel;
    button.disabled = false;
  };
  const close = () => { if (canDiscard(form)) operationDialog.close(); };
  form.querySelector('[data-operation-close]').addEventListener('click', close);
  operationDialog.addEventListener('cancel', event => { event.preventDefault(); close(); });

  document.addEventListener('click', async event => {
    const control = event.target.closest('[data-task-command]');
    if (!control || operationDialog.open || !labels[control.dataset.taskCommand]) return;
    command = control.dataset.taskCommand;
    targetColumn = Number(control.dataset.column);
    activeBoard = Number(control.dataset.board || document.querySelector('[data-current-board]')?.dataset.currentBoard);
    const id = control.dataset.id;
    key = crypto.randomUUID();
    current = pending = confirmation = undefined;
    resumeSession = false;
    form.reset();
    formBaselines.delete(form);
    preview.hidden = rebase.hidden = warning.hidden = true;
    copyOptions.hidden = command !== 'duplicate';
    const chosen = transfer() ? ['destination'] : command === 'create' ? ['title', 'assignee', 'deadline', 'estimate'] : [command];
    for (const group of groups) {
      group.hidden = !chosen.includes(group.dataset.command);
      group.querySelectorAll('input, select').forEach(field => field.disabled = group.hidden);
    }
    if (command === 'move-board') {
      for (const option of board.options) option.disabled = option.value === String(activeBoard);
    } else {
      for (const option of board.options) option.disabled = false;
    }
    column.replaceChildren();
    deadlineValue(fields, null);
    operationDialog.querySelector('h2').textContent = labels[command];
    button.textContent = transfer() ? previewLabel : ({create: taskText('Создать', 'Create'), archive: taskText('В архив', 'Archive')}[command] || taskText('Сохранить', 'Save'));
    status.textContent = taskText('Загрузка…', 'Loading…');
    operationDialog.showModal();
    setFormBusy(form, button, true);
    let ready = false;
    try {
      if (id) {
        current = await api(`/api/tasks/${id}`);
        if (!(command === 'archive' ? current.can_archive : current.can_edit) || current.archived_at && command !== 'duplicate') {
          throw new Error(taskText('Нет прав на это действие.', 'You do not have permission for this action.'));
        }
      }
      if (chosen.includes('assignee')) {
        const people = id ? (await api(`/api/tasks/${id}/assignment-options`)).people : ASSIGNEES;
        assignee.replaceChildren(new Option(taskText('Не назначен', 'Unassigned'), ''));
        Object.entries(people).sort((a, b) => a[1].localeCompare(b[1], document.documentElement.lang)).forEach(([id, name]) => assignee.add(new Option(name, id)));
        const primary = current?.assignees[0];
        if (primary && !(primary.user_id in people)) assignee.add(new Option(primary.name + taskText(' (текущее назначение)', ' (current assignee)'), primary.user_id));
        assignee.value = primary?.user_id || '';
        warning.hidden = !current?.assignees.some(a => a.role === 'co');
      }
      priority.value = current?.priority || 'medium';
      if (chosen.includes('deadline')) deadlineValue(fields, current?.deadline || null);
      watchForm(form);
      status.textContent = command === 'archive' ? taskText('Задача исчезнет из активных списков. История и подзадачи сохранятся; задачу можно восстановить.', 'This task will disappear from active lists. Its history and subtasks will remain, and it can be restored.') : '';
      ready = true;
    } catch (error) {
      if (error.code === 401) showReauth(status);
      else status.textContent = error.message;
    } finally {
      setFormBusy(form, button, false);
      button.disabled = !ready;
      if (command === 'create') title.focus();
      else if (transfer()) board.focus();
      else if (command === 'deadline') fields.querySelector('[name=deadline_date]').focus();
      else if (command !== 'archive') form.elements[command].focus();
    }
  });

  form.addEventListener('change', async event => {
    if (!transfer()) return;
    resetPreview();
    if (event.target !== board) return;
    const load = new AbortController();
    columnLoad?.abort();
    columnLoad = load;
    column.replaceChildren();
    if (!board.value) { status.textContent = ''; return; }
    status.textContent = taskText('Загрузка столбцов…', 'Loading columns…');
    button.disabled = true;
    try {
      const response = await fetch(`/api/boards/${board.value}/columns`, {signal: load.signal});
      if (!response.ok) throw new Error(taskText('Столбцы недоступны. Выберите доску снова.', 'Columns unavailable. Select the board again.'));
      const columns = await response.json();
      if (load !== columnLoad || !operationDialog.open) return;
      for (const item of columns.filter(item => command !== 'duplicate' || !item.is_done)) column.add(new Option(item.name, item.id));
      status.textContent = column.options.length ? '' : taskText('На доске нет подходящих столбцов.', 'This board has no eligible columns.');
    } catch (error) {
      if (load === columnLoad && error.name !== 'AbortError') status.textContent = error.message;
    } finally {
      if (load === columnLoad) button.disabled = !column.options.length;
    }
  });

  rebase.addEventListener('click', () => {
    current = pending;
    pending = undefined;
    rebase.hidden = preview.hidden = true;
    button.disabled = false;
    if (transfer()) resetPreview();
    status.textContent = transfer() ? taskText('Цель сохранена в форме. Повторите предпросмотр.', 'Your destination is kept. Preview again.') :
      taskText('Правка сохранена в форме. Проверьте и нажмите «Сохранить».', 'Your edit is kept. Review it and press Save.');
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled || pending) return;
    const deadline = deadlineValue(fields);
    let path = current ? `/api/tasks/${current.id}` : '/api/tasks';
    let body, method;
    if (transfer()) {
      path += `/${command}`;
      method = 'POST';
      body = {board_id: Number(board.value), column_id: Number(column.value), expected_version: current.version,
        ...(command === 'duplicate' && {options: {assignees: assignees.checked, dates: dates.checked, subtasks: subtasks.checked, plan: plan.checked}}),
        ...(confirmation && {confirmation})};
    } else if (command === 'archive') {
      path += '/archive';
      method = 'POST';
      body = {version: current.version};
    } else if (command === 'create') {
      method = 'POST';
      body = {board_id: activeBoard, column_id: targetColumn, title: title.value.trim(), deadline, assignee_id: Number(assignee.value) || null};
      const estimate = durationValue(form.querySelector('[data-command=estimate]'));
      if (estimate !== null) body.estimates = body.assignee_id ? {people: [{user_id: body.assignee_id, planned_minutes: estimate}]} : {general_minutes: estimate};
    } else {
      method = 'PATCH';
      body = {version: current.version};
      if (command === 'assignee') {
        body.assignee_id = Number(assignee.value) || null;
        const coworkers = current.assignees.filter(person => person.role === 'co').map(person => person.user_id);
        if (coworkers.includes(body.assignee_id) || !body.assignee_id && coworkers.length) {
          body.co_assignee_ids = body.assignee_id ? coworkers.filter(id => id !== body.assignee_id) : [];
        }
      } else body[command] = command === 'priority' ? priority.value : deadline;
    }
    status.textContent = '';
    setFormBusy(form, button, true);
    let nextLabel, blocked = false;
    try {
      if (resumeSession && !await refreshFormSession()) { showReauth(status); return; }
      resumeSession = false;
      const result = await api(path, body, method);
      if (transfer() && !confirmation) {
        confirmation = result.confirmation;
        blocked = !!result.problems.length;
        preview.hidden = false;
        preview.textContent = [
          `${result.board} → ${result.column}`, result.will_complete ? taskText('Задача будет отмечена завершённой.', 'This task will be marked complete.') : '',
          command === 'move-board' ? taskText('Назначения, комментарии, история и файлы сохранятся и станут доступны читателям целевой доски. Читатели только исходной доски могут потерять доступ.', 'Assignees, comments, history and files will be preserved and visible to readers of the destination board. Readers of only the original board may lose access.') :
            taskText('Копия получит новый номер. Будут скопированы разрешённые метки и структура чек-листов без отметок, но не история, комментарии или файлы.', 'The copy gets a new number. Eligible tags and unchecked checklist items are copied, but history, comments and files are not.'),
          ...result.entries.map(item => [item.title, item.deadline ? `${taskText('срок', 'due')} ${item.deadline}` : taskText('без срока', 'no deadline'),
            item.planned_start ? `${taskText('начало', 'start')} ${item.planned_start}` : '',
             item.assignees.map(a => a.name).join(', ') || taskText('без исполнителя', 'unassigned'),
             item.estimates ? `${taskText('План', 'Plan')}: ${item.estimates.people?.map(p => `${item.assignees.find(a => a.user_id === p.user_id)?.name}: ${minutesText(p.planned_minutes)}`).join(', ') || minutesText(item.estimates.general_minutes ?? null)}` : '',
             item.pending_plan_minutes != null ? `${taskText('Пул переноса', 'Plan pool')}: ${minutesText(item.pending_plan_minutes)}` : '',
            item.tags.join(', '), item.skipped_tags.length ? taskText('Не копируются: ', 'Not copied: ') + item.skipped_tags.join(', ') : ''].filter(Boolean).join(' · ')),
          result.description, ...result.problems,
        ].filter(Boolean).join('\n\n');
        nextLabel = command === 'duplicate' ? taskText('Создать копию', 'Create copy') : taskText('Подтвердить перенос', 'Confirm move');
        return;
      }
      formBaselines.delete(form);
      setFormBusy(form, button, false);
      operationDialog.close();
      if (window.parent !== window) notifyTaskWorkspace('changed');
      if (command === 'duplicate') {
        if (!hasDirtyForms() && window.parent !== window) notifyTaskWorkspace('navigate', `/tasks/${result.id}`);
        else if (!hasDirtyForms()) location.assign(`/tasks/${result.id}`);
        else {
          const link = document.createElement('a');
          link.href = `/tasks/${result.id}`;
          link.textContent = taskText(`Копия ${result.number} создана`, `Copy ${result.number} created`);
          document.querySelector('.task-page h1').after(link);
        }
      } else if (typeof showToast === 'function') {
        if (!filteredBoard && !boundedBoard) {
          if (command === 'create') {
            if (!document.querySelector(`.card[data-id="${result.id}"]`)) prependCard(result);
            updateCounts();
          } else replaceCard(result)?.querySelector('.card-title').focus({preventScroll: true});
        }
        showToast(taskText('Задача сохранена', 'Task saved'), 'success');
        if (filteredBoard || boundedBoard) syncBoard();
      } else if (!hasDirtyForms()) location.reload();
      else document.querySelector('.task-page h1').insertAdjacentText('afterend', taskText('Задача сохранена. Обновите страницу после сохранения других правок.', 'Task saved. Refresh the page after saving your other edits.'));
    } catch (error) {
      if (error.code === 401 || error.data?.error === 'Invalid CSRF token') {
        resumeSession = true;
        showReauth(status);
      } else if (error.code === 409 && error.data?.current) {
        pending = error.data.current;
        const name = snapshot => command === 'assignee' ? snapshot.assignees[0]?.name : snapshot[command];
        preview.textContent = transfer() || command === 'archive'
          ? `${taskText('Текущая задача:', 'Current task:')} ${pending.title} · ${taskText('версия', 'version')} ${pending.version}`
          : `${taskText('Было:', 'Previous:')} ${name(current) || '—'}\n${taskText('Текущее:', 'Current:')} ${name(pending) || '—'}\n${taskText('Ваш выбор:', 'Your edit:')} ${command === 'assignee' ? assignee.selectedOptions[0]?.text : body[command] || '—'}`;
        preview.hidden = false;
        rebase.hidden = !(command === 'archive' ? pending.can_archive : pending.can_edit) || (pending.archived_at && command !== 'duplicate');
        status.textContent = taskText('Версия изменилась. Сравните значения.', 'The task changed. Compare the values.');
      } else {
        if (transfer() && error.code === 409 && error.data?.code !== 'idempotency_conflict') {
          confirmation = undefined;
          nextLabel = taskText('Повторить предпросмотр', 'Preview again');
        }
        status.textContent = error.message;
      }
    } finally {
      setFormBusy(form, button, false);
      if (nextLabel) button.textContent = nextLabel;
      button.disabled = blocked || !!pending;
    }
  });
}
