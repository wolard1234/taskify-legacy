document.addEventListener('submit', async event => {
  const form = event.target;
  if (!form.dataset.path) return;
  event.preventDefault();
  const button = form.querySelector('button[type="submit"], button');
  const status = form.querySelector('.form-status');
  const fields = new FormData(form);
  const data = Object.fromEntries([...fields].filter(([key]) => key !== 'additional_department_ids')
    .map(([key, value]) => [key, key.endsWith('_id') ? (value ? Number(value) : null) : (value || null)]));
  if (form.dataset.path.startsWith('/api/admin/users/')) {
    data.additional_department_ids = fields.getAll('additional_department_ids').map(Number);
  }
  button.disabled = true;
  status.textContent = 'Сохранение…';
  try {
    const response = await fetch(form.dataset.path, {
      method: form.dataset.method,
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content},
      body: JSON.stringify(data),
    });
    if (!response.ok) {
      status.textContent = response.status === 401 ? 'Сессия истекла. Войдите снова.' : (await response.json()).error;
      return;
    }
    location.reload();
  } catch {
    status.textContent = 'Не удалось сохранить. Проверьте соединение.';
  } finally {
    button.disabled = false;
  }
});
