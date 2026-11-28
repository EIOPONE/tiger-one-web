// Shared chat behaviour for the office Messages page and the driver Messages tab:
// rendering, sent/read ticks, emoji reactions, emoji picker, send and polling.
window.TigerChat = function (cfg) {
  const thread = document.getElementById('thread'), empty = document.getElementById('empty');
  const body = document.getElementById('body'), err = document.getElementById('err');
  const REACTIONS = cfg.reactions;
  const EMOJIS = ['😀','😂','😊','😍','😎','🤔','😮','😢','😡','👍','👎','👌','🙏','👏','💪','👋','✅','❌','⚠️','❓','❤️','🔥','🎉','⏰','🚛','🏗️','🧱','☕','🌧️','📍','📞','🆗'];
  let lastId = 0;

  const isMine = (m) => m.from_office === cfg.viewerIsOffice;

  function ticksText(m) { return m.read ? '✓✓ Read' + (m.read_time ? ' ' + m.read_time : '') : '✓ Sent'; }

  function renderReactions(el, list) {
    const box = el.querySelector('.reacts'); box.textContent = '';
    (list || []).forEach(r => {
      const b = document.createElement('button'); b.type = 'button';
      b.className = 'chip' + (r.mine ? ' mine' : '');
      b.textContent = r.emoji + (r.count > 1 ? ' ' + r.count : '');
      b.onclick = (e) => { e.stopPropagation(); react(el.dataset.id, r.emoji); };
      box.appendChild(b);
    });
  }

  function add(m) {
    if (thread.querySelector(`.msg[data-id="${m.id}"]`)) return;
    if (empty) empty.style.display = 'none';
    const el = document.createElement('div');
    el.className = 'msg ' + (isMine(m) ? 'mine' : 'theirs'); el.dataset.id = m.id;
    const bubble = document.createElement('div'); bubble.className = 'bubble';
    if (m.is_broadcast) { const t = document.createElement('span'); t.className = 'tag'; t.textContent = '📢 To everyone'; bubble.appendChild(t); }
    if (m.order_number) { const t = document.createElement('span'); t.className = 'tag'; t.textContent = 'Re: ' + m.order_number; bubble.appendChild(t); }
    if (m.is_broadcast || m.order_number) bubble.appendChild(document.createElement('br'));
    bubble.appendChild(document.createTextNode(m.body));
    const meta = document.createElement('span'); meta.className = 'meta';
    meta.appendChild(document.createTextNode((isMine(m) && !cfg.viewerIsOffice ? 'You' : m.sender) + ' · ' + m.time));
    if (isMine(m)) { const t = document.createElement('span'); t.className = 'ticks' + (m.read ? ' read' : ''); t.textContent = ticksText(m); meta.appendChild(t); }
    bubble.appendChild(meta);
    const reacts = document.createElement('div'); reacts.className = 'reacts';
    const bar = document.createElement('div'); bar.className = 'reactbar';
    REACTIONS.forEach(emo => {
      const b = document.createElement('button'); b.type = 'button'; b.textContent = emo;
      b.onclick = (e) => { e.stopPropagation(); bar.classList.remove('open'); react(m.id, emo); };
      bar.appendChild(b);
    });
    bubble.onclick = () => { document.querySelectorAll('.reactbar.open').forEach(x => { if (x !== bar) x.classList.remove('open'); }); bar.classList.toggle('open'); };
    el.appendChild(bubble); el.appendChild(reacts); el.appendChild(bar);
    thread.appendChild(el);
    renderReactions(el, m.reactions);
    lastId = Math.max(lastId, m.id);
    thread.scrollTop = thread.scrollHeight;
  }

  function applyStates(states) {
    Object.keys(states || {}).forEach(id => {
      const el = thread.querySelector(`.msg[data-id="${id}"]`); if (!el) return;
      const s = states[id], t = el.querySelector('.ticks');
      if (t) { t.className = 'ticks' + (s.read ? ' read' : ''); t.textContent = ticksText(s); }
      renderReactions(el, s.reactions);
    });
  }

  async function react(id, emoji) {
    try {
      const res = await fetch(cfg.reactUrl(id), { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ emoji }) });
      const data = await res.json(); if (data.ok) applyStates(data.states);
    } catch (e) {}
  }

  // emoji picker for the message box
  const panel = document.getElementById('emoji-panel'), toggle = document.getElementById('emoji-toggle');
  if (panel && toggle) {
    EMOJIS.forEach(emo => {
      const b = document.createElement('button'); b.type = 'button'; b.textContent = emo;
      b.onclick = () => {
        const s = body.selectionStart ?? body.value.length, e = body.selectionEnd ?? s;
        body.value = body.value.slice(0, s) + emo + body.value.slice(e);
        body.focus(); body.selectionStart = body.selectionEnd = s + emo.length;
      };
      panel.appendChild(b);
    });
    toggle.onclick = () => panel.classList.toggle('open');
  }

  document.getElementById('send').addEventListener('submit', async (e) => {
    e.preventDefault(); err.style.display = 'none';
    if (!body.value.trim()) return;
    const btn = document.getElementById('send-btn'); btn.disabled = true;
    try {
      const res = await fetch(cfg.sendUrl, { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(cfg.payload(body.value)) });
      const data = await res.json();
      if (data.ok) { add(data.message); body.value = ''; if (panel) panel.classList.remove('open'); }
      else { err.textContent = data.error || 'Could not send'; err.style.display = 'block'; }
    } catch (x) { err.textContent = 'No connection — try again'; err.style.display = 'block'; }
    btn.disabled = false;
  });
  body.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) document.getElementById('send').requestSubmit(); });

  async function poll() {
    if (document.hidden) return;
    try {
      const res = await fetch(cfg.pollUrl(lastId));
      if (!res.ok) return;
      const data = await res.json();
      data.messages.forEach(add); applyStates(data.states);
    } catch (x) {}
  }
  setInterval(poll, 8000);

  (cfg.initial || []).forEach(add);
  thread.scrollTop = thread.scrollHeight;
  return { add };
};
