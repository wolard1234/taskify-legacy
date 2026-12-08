const employeeSearch = document.querySelector('[data-employee-search]');
employeeSearch?.addEventListener('input', () => {
  const query = employeeSearch.value.trim().toLocaleLowerCase();
  const section = employeeSearch.closest('section');
  const rows = [...section.querySelectorAll('[data-employee-row]')];
  const status = section.querySelector('[data-employee-matches]');
  for (const row of rows) row.hidden = !row.dataset.search.toLocaleLowerCase().includes(query);
  for (const group of section.querySelectorAll(':scope > details:not([data-employee-row])')) {
    group.open = Boolean(query && group.querySelector('[data-employee-row]:not([hidden])'));
  }
  status.hidden = !query;
  status.textContent = `${taskText('Найдено', 'Matches')}: ${rows.filter(row => !row.hidden).length}`;
});

document.addEventListener('submit', async event => {
  const form = event.target;
  if (!form.dataset.path) return;
  event.preventDefault();
  const button = form.querySelector('button[type="submit"], button');
  const status = form.querySelector('.form-status');
  if (button.disabled || (form.dataset.confirm && !window.confirm(form.dataset.confirm))) return;
  const fields = new FormData(form);
  const data = Object.fromEntries([...fields].filter(([key]) => key !== 'additional_department_ids')
    .map(([key, value]) => [key, key.endsWith('_id') ? (value ? Number(value) : null) : (value || null)]));
  if (form.dataset.path.startsWith('/api/admin/users/')) {
    data.additional_department_ids = fields.getAll('additional_department_ids').map(Number);
  }
  setFormBusy(form, button, true);
  status.textContent = taskText('Сохранение…', 'Saving…');
  try {
    if (form.dataset.reauth && !await refreshFormSession()) { showReauth(status); return; }
    delete form.dataset.reauth;
    const response = await fetch(form.dataset.path, {
      method: form.dataset.method,
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content},
      body: JSON.stringify(data),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      if (response.status === 401 || error.error === 'Invalid CSRF token') {
        form.dataset.reauth = '1';
        showReauth(status);
      } else {
        status.textContent = taskText(error.error || 'Не удалось сохранить. Повторите отправку.', response.status === 403 ? 'You no longer have permission to change this.' : 'Could not save. Check the selected values and try again.');
      }
      return;
    }
    watchForm(form);
    status.textContent = taskText('Сохранено.', 'Saved.');
    if (!hasDirtyForms()) {
      setFormBusy(form, button, false);
      location.reload();
    }
  } catch {
    status.textContent = taskText('Не удалось сохранить. Проверьте соединение.', 'Could not save. Check your connection.');
  } finally {
    setFormBusy(form, button, false);
  }
});
