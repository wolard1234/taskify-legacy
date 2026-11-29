const eventLabels = {
  'task.imported': 'Срез при миграции', 'task.created': 'Создание задачи', 'task.updated': 'Изменение задачи',
  'task.moved': 'Перемещение', 'task.archived': 'Архивирование', 'task.restored': 'Восстановление',
  'comment.created': 'Новый комментарий', 'comment.updated': 'Правка комментария', 'comment.deleted': 'Удаление комментария',
  'attachment.added': 'Добавление вложений', 'attachment.removed': 'Удаление вложения',
  'subtask.created': 'Новая подзадача', 'checklist.changed': 'Изменение чек-листа',
  'employee.access': 'Изменение допуска', 'department.saved': 'Изменение отдела', 'project.saved': 'Изменение проекта',
  'project.membership': 'Участие в проекте', 'board.scope': 'Область доступа доски', 'board.membership': 'Участие в доске',
  'board.legacy_routing': 'Настройка прежнего маршрута', 'board.deleted': 'Удаление пустой доски', 'tag.deleted': 'Удаление метки',
};
const fieldLabels = {
  title: 'Название', description: 'Описание', board_id: 'Доска', department_id: 'Отдел', column: 'Столбец',
  assignee_id: 'Исполнитель', assignees: 'Состав исполнителей', assigned_by_id: 'Назначил', priority: 'Приоритет', deadline: 'Срок', tags: 'Метки',
  completed_at: 'Завершено', archived_at: 'Архивировано', archived_by_id: 'Архивировал', position: 'Порядок',
  origin_board_id: 'Исходная доска', origin_project_id: 'Исходный проект', comment: 'Комментарий', mentions: 'Упоминания', attachments: 'Вложения',
  subtasks: 'Подзадачи', checklist: 'Чек-лист', checklist_item: 'Пункт чек-листа',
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
    status.textContent = 'Загрузка…';
    try {
      const response = await fetch(path + (cursor ? `?cursor=${cursor}` : ''), {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (panel.dataset.events !== path || more.onclick !== load || !panel.open) return;
      for (const entry of data.events) {
        const item = document.createElement('li');
        const heading = document.createElement('strong');
        const time = new Date(entry.created_at).toLocaleString('ru-RU');
        const actor = entry.actor_name || (entry.actor_id ? `#${entry.actor_id}` : 'Система');
        heading.textContent = `${eventLabels[entry.event_type] || entry.event_type} · ${actor} · ${({web: 'Веб', telegram: 'Telegram', system: 'Система'})[entry.source]} · ${time}`;
        item.append(heading);
        if (entry.resource_type) item.append(document.createTextNode(` · ${entry.resource_type} #${entry.resource_id}`));
        const differences = entry.changes ?? {change: {old: entry.old, new: entry.new}};
        const display = value => value === null ? '—' : (Array.isArray(value) ? value.map(entry => entry.name ?? (entry.id ? `#${entry.id}` : entry)).join(', ') || '—' :
          (typeof value === 'object' ? value.name || JSON.stringify(value) : String(value)));
        for (const [key, change] of Object.entries(differences)) {
          const line = document.createElement('p');
          line.textContent = `${fieldLabels[key] || (key === 'change' ? 'До → после' : key)}: ${display(change.old)} → ${display(change.new)}`;
          item.append(line);
        }
        list.append(item);
      }
      cursor = data.next_cursor;
      status.textContent = list.children.length ? '' : 'Записей пока нет.';
      more.hidden = !cursor;
      more.textContent = 'Показать ещё';
    } catch {
      if (more.onclick !== load) return;
      status.textContent = 'Не удалось загрузить журнал.';
      more.textContent = 'Повторить';
      more.hidden = false;
    } finally {
      if (more.onclick === load) more.disabled = false;
    }
  };
  more.onclick = load;
  load();
}, true);
