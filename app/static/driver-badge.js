// Unread-message badge on the driver app's Messages tab.
(function () {
  const badge = document.getElementById('msg-badge');
  if (!badge) return;
  async function refresh() {
    try {
      const res = await fetch('/api/driver/messages/unread');
      if (!res.ok) return;
      const data = await res.json();
      badge.textContent = data.unread;
      badge.style.display = data.unread ? 'inline-block' : 'none';
    } catch (e) { /* retry next cycle */ }
  }
  refresh();
  setInterval(refresh, 20000);
})();
