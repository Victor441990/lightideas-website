// Activation link landing page.
//
// The link looks like  /laptopseal/vendor/link#t=<token>.  Everything after the "#" stays in the
// browser: it is never sent to the server, never appears in server logs and is never passed on in
// a Referer header. Nothing is sent anywhere until the person presses Continue, so an email
// scanner that merely fetches this page cannot use the link up.
(() => {
  'use strict';
  const button = document.getElementById('continue');
  const notice = document.getElementById('notice');
  const say = (message, error = false) => {
    notice.textContent = message;
    notice.classList.toggle('error', error);
  };
  const match = /^#t=([A-Za-z0-9_-]{43})$/.exec(window.location.hash || '');
  if (!match) {
    say('This link is incomplete. Open the link from your email again, or ask for it to be sent again.', true);
    return;
  }
  const token = match[1];
  button.disabled = false;
  button.addEventListener('click', async () => {
    button.disabled = true;
    say('Opening your package…');
    try {
      const response = await fetch('/api/laptopseal/vendor/link/exchange', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token})
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'This link could not be used.');
      history.replaceState(null, '', window.location.pathname);   // take the token out of the address bar
      window.location.assign('/laptopseal/vendor#scan');
    } catch (error) {
      button.disabled = false;
      say((error && error.message) || 'This link could not be used.', true);
    }
  });
})();
