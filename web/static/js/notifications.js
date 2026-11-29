const notificationForm = document.querySelector('#notification-preferences');
let renewNotificationSession = false;
watchForm(notificationForm);
notificationForm.addEventListener('submit', async event => {
  event.preventDefault();
  const button = notificationForm.querySelector('button[type="submit"]');
  if (button.disabled) return;
  const data = new FormData(notificationForm);
  const enabled = Object.fromEntries([...notificationForm.querySelectorAll('input[type="checkbox"]')].map(field => [field.name, field.checked]));
  const status = notificationForm.querySelector('[role="status"]');
  status.textContent = '';
  setFormBusy(notificationForm, button, true);
  try {
    if (renewNotificationSession && !await refreshFormSession()) { showReauth(status); return; }
    const response = await fetch('/api/me/notification-preferences', {method: 'PATCH', headers: {
      'Content-Type': 'application/json', 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
    }, body: JSON.stringify({enabled, timezone: data.get('timezone').trim(), quiet_start: data.get('quiet_start') || null,
      quiet_end: data.get('quiet_end') || null})});
    const result = await response.json();
    renewNotificationSession = response.status === 401 || result.error === 'Invalid CSRF token';
    if (renewNotificationSession) showReauth(status);
    else if (response.ok) {
      watchForm(notificationForm);
      status.textContent = 'Настройки сохранены.';
    } else status.textContent = response.status === 400 ? 'Проверьте часовой пояс и оба значения тихих часов.' : 'Не удалось сохранить настройки.';
  } catch {
    status.textContent = 'Не удалось сохранить настройки. Повторите попытку.';
  } finally {
    setFormBusy(notificationForm, button, false);
  }
});
