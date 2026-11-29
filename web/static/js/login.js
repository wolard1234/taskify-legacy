const challenge = new URLSearchParams(location.hash.slice(1)).get('challenge');
if (challenge) {
  history.replaceState(null, '', location.pathname + location.search);
  document.querySelector('#login-challenge').value = challenge;
  const form = document.querySelector('#redeem-form');
  document.querySelector('#login-help').hidden = true;
  form.hidden = false;
  form.addEventListener('submit', () => { form.querySelector('button').disabled = true; });
}
