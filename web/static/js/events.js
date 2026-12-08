const eventLabels = {
  'task.imported': taskText('Срез при миграции', 'Migration snapshot'), 'task.created': taskText('Создание задачи', 'Task created'),
  'task.updated': taskText('Изменение задачи', 'Task updated'), 'task.moved': taskText('Перемещение', 'Task moved'),
  'task.archived': taskText('Архивирование', 'Task archived'), 'task.restored': taskText('Восстановление', 'Task restored'),
  'comment.created': taskText('Новый комментарий', 'Comment added'), 'comment.updated': taskText('Правка комментария', 'Comment edited'),
  'comment.deleted': taskText('Удаление комментария', 'Comment deleted'), 'attachment.added': taskText('Добавление вложений', 'Attachments added'),
  'attachment.removed': taskText('Удаление вложения', 'Attachment removed'), 'subtask.created': taskText('Новая подзадача', 'Subtask created'),
  'checklist.changed': taskText('Изменение чек-листа', 'Checklist changed'), 'task.estimates': taskText('Изменение оценок', 'Estimates changed'),
  'task.allocations': taskText('Распределение плана', 'Plan allocation changed'), 'time.changed': taskText('Изменение факта времени', 'Time entry changed'),
  'employee.access': taskText('Изменение допуска', 'Employee access changed'), 'department.saved': taskText('Изменение отдела', 'Department saved'),
  'project.saved': taskText('Изменение проекта', 'Project saved'), 'project.membership': taskText('Участие в проекте', 'Project membership'),
  'board.scope': taskText('Область доступа доски', 'Board access'), 'board.membership': taskText('Участие в доске', 'Board membership'),
  'board.legacy_routing': taskText('Настройка прежнего маршрута', 'Legacy routing'), 'board.deleted': taskText('Удаление пустой доски', 'Empty board deleted'),
  'tag.deleted': taskText('Удаление метки', 'Tag deleted'), 'calendar.pattern': taskText('Рабочий график', 'Work schedule'),
  'calendar.delete_pattern': taskText('Удаление графика', 'Schedule removed'), 'calendar.exception': taskText('Исключение календаря', 'Calendar exception'),
  'calendar.delete_exception': taskText('Удаление исключения', 'Exception removed'),
};
const fieldLabels = {
  title: taskText('Название', 'Title'), description: taskText('Описание', 'Description'), board_id: taskText('Доска', 'Board'),
  department_id: taskText('Отдел', 'Department'), column: taskText('Столбец', 'Column'), assignee_id: taskText('Исполнитель', 'Assignee'),
  assignees: taskText('Состав исполнителей', 'Assignees'), assigned_by_id: taskText('Назначил', 'Assigned by'), priority: taskText('Приоритет', 'Priority'),
  deadline: taskText('Срок', 'Deadline'), tags: taskText('Метки', 'Tags'), completed_at: taskText('Завершено', 'Completed'),
  archived_at: taskText('Архивировано', 'Archived'), archived_by_id: taskText('Архивировал', 'Archived by'), position: taskText('Порядок', 'Order'),
  origin_board_id: taskText('Исходная доска', 'Original board'), origin_project_id: taskText('Исходный проект', 'Original project'),
  comment: taskText('Комментарий', 'Comment'), mentions: taskText('Упоминания', 'Mentions'), attachments: taskText('Вложения', 'Attachments'),
  subtasks: taskText('Подзадачи', 'Subtasks'), checklist: taskText('Чек-лист', 'Checklist'), checklist_item: taskText('Пункт чек-листа', 'Checklist item'),
  estimates: taskText('Оценки', 'Estimates'), allocations: taskText('Распределение по датам', 'Date allocations'),
  time: taskText('Запись времени', 'Time entry'), work_kind: taskText('Вид работы', 'Work type'),
};

document.addEventListener('toggle', event => {
  const panel = event.target;
  if (!panel.matches?.('details[data-events]') || !panel.open || !panel.dataset.events) return;
  const list = panel.querySelector('ol');
  const status = panel.querySelector('[role="status"]');
  const more = panel.querySelector('button');
  list.replaceChildren();
  more.hidden = true;
  const path = panel.dataset.events;
  let cursor = null;
  const load = async () => {
    more.disabled = true;
    status.textContent = taskText('Загрузка…', 'Loading…');
    try {
      const response = await fetch(path + (cursor ? `?cursor=${cursor}` : ''), {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (panel.dataset.events !== path || more.onclick !== load || !panel.open) return;
      for (const entry of data.events) {
        const item = document.createElement('li');
        const heading = document.createElement('strong');
        const time = new Date(entry.created_at).toLocaleString(taskText('ru-RU', 'en-GB'));
        const system = taskText('Система', 'System');
        const actor = entry.actor_name || (entry.actor_id ? `#${entry.actor_id}` : system);
        heading.textContent = `${eventLabels[entry.event_type] || entry.event_type} · ${actor} · ${{web: taskText('Веб', 'Web'), telegram: 'Telegram', system}[entry.source]} · ${time}`;
        item.append(heading);
        if (entry.resource_type) item.append(document.createTextNode(` · ${entry.resource_type} #${entry.resource_id}`));
        const differences = entry.changes ?? {change: {old: entry.old, new: entry.new}};
        const display = value => {
          if (value === null) return '—';
          if (Array.isArray(value)) return value.map(display).join(', ') || '—';
          if (typeof value !== 'object') return String(value);
          if (value.work_date) return `#${value.user_id} · ${value.work_date} · ${minutesText(value.duration_minutes ?? value.planned_minutes)}${value.note ? ` · ${value.note}` : ''}`;
          if (Object.hasOwn(value, 'general_minutes')) return [
            `${taskText('общая', 'general')}: ${minutesText(value.general_minutes)}`, ...value.people.map(display),
            `${taskText('пул', 'pool')}: ${minutesText(value.pending_minutes)}`, `${taskText('учтено', 'retained')}: ${minutesText(value.retained_minutes)}`,
          ].join('; ');
          if (Object.hasOwn(value, 'planned_minutes')) return `#${value.user_id}: ${minutesText(value.planned_minutes)}`;
          return value.name || (value.id ? `#${value.id}` : JSON.stringify(value));
        };
        for (const [key, change] of Object.entries(differences)) {
          const line = document.createElement('p');
          line.textContent = `${fieldLabels[key] || (key === 'change' ? taskText('До → после', 'Before → after') : key)}: ${display(change.old)} → ${display(change.new)}`;
          item.append(line);
        }
        list.append(item);
      }
      cursor = data.next_cursor;
      status.textContent = list.children.length ? '' : taskText('Записей пока нет.', 'No activity yet.');
      more.hidden = !cursor;
      more.textContent = taskText('Показать ещё', 'Show more');
    } catch {
      if (more.onclick !== load) return;
      status.textContent = taskText('Не удалось загрузить журнал.', 'Could not load the activity log.');
      more.textContent = taskText('Повторить', 'Retry');
      more.hidden = false;
    } finally {
      if (more.onclick === load) more.disabled = false;
    }
  };
  more.onclick = load;
  load();
}, true);
