/**
 * Hireagent Embeddable Widget
 * 
 * Usage:
 *   <script src="https://YOUR_SERVER/static/widget.js"
 *           data-agent-id="AGENT_ID"
 *           data-server-url="https://YOUR_SERVER"
 *           data-button-color="#e11d48"
 *           data-position="bottom-right"
 *           data-button-size="60"
 *           data-button-label="Talk to AI">
 *   </script>
 */
(function () {
  'use strict';

  // ─── Read config from script tag ───────────────────────────────
  const scriptTag = document.currentScript || (function () {
    const scripts = document.getElementsByTagName('script');
    for (let i = scripts.length - 1; i >= 0; i--) {
      if (scripts[i].src && scripts[i].src.indexOf('widget.js') !== -1) return scripts[i];
    }
    return null;
  })();

  if (!scriptTag) { console.error('[VoiceAI Widget] Could not find script tag'); return; }

  const AGENT_ID = scriptTag.getAttribute('data-agent-id');
  const SERVER_URL = (scriptTag.getAttribute('data-server-url') || '').replace(/\/+$/, '');
  const BTN_COLOR = scriptTag.getAttribute('data-button-color') || '#e11d48';
  const POSITION = scriptTag.getAttribute('data-position') || 'bottom-right';
  const BTN_SIZE = parseInt(scriptTag.getAttribute('data-button-size') || '60', 10);
  const BTN_LABEL = scriptTag.getAttribute('data-button-label') || '';

  if (!AGENT_ID) { console.error('[VoiceAI Widget] data-agent-id is required'); return; }
  if (!SERVER_URL) { console.error('[VoiceAI Widget] data-server-url is required'); return; }

  // ─── State ─────────────────────────────────────────────────────
  let room = null;
  let micTrack = null;
  let status = 'idle'; // idle | connecting | connected
  let isMuted = false;
  let agentName = '';
  let livekitLoaded = false;
  let panelOpen = false;

  // ─── Inject LiveKit Client SDK ─────────────────────────────────
  function loadLiveKit(cb) {
    if (window.LivekitClient) { livekitLoaded = true; cb(); return; }
    const s = document.createElement('script');
    s.src = 'https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.js';
    s.onload = function () { livekitLoaded = true; cb(); };
    s.onerror = function () { console.error('[VoiceAI Widget] Failed to load LiveKit SDK'); };
    document.head.appendChild(s);
  }

  // ─── Styles ────────────────────────────────────────────────────
  const posMap = {
    'bottom-right': { bottom: '24px', right: '24px' },
    'bottom-left': { bottom: '24px', left: '24px' },
    'top-right': { top: '24px', right: '24px' },
    'top-left': { top: '24px', left: '24px' },
  };
  const pos = posMap[POSITION] || posMap['bottom-right'];

  const css = document.createElement('style');
  css.textContent = `
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

    #vai-widget-root { position: fixed; z-index: 2147483640; font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif; ${Object.entries(pos).map(([k,v])=>k+':'+v).join(';')}; }

    #vai-fab {
      width: ${BTN_SIZE}px; height: ${BTN_SIZE}px;
      border-radius: 50%; border: none; cursor: pointer;
      background: ${BTN_COLOR}; color: #fff;
      box-shadow: 0 4px 16px rgba(0,0,0,0.25);
      display: flex; align-items: center; justify-content: center;
      transition: transform 0.2s, box-shadow 0.2s;
      position: relative;
    }
    #vai-fab:hover { transform: scale(1.08); box-shadow: 0 6px 24px rgba(0,0,0,0.3); }
    #vai-fab:active { transform: scale(0.96); }
    #vai-fab.active { background: #16a34a; }
    #vai-fab.connecting { animation: vai-pulse-btn 1.2s ease-in-out infinite; }
    @keyframes vai-pulse-btn { 0%,100%{ box-shadow: 0 4px 16px rgba(0,0,0,0.25); } 50%{ box-shadow: 0 4px 24px rgba(225,29,72,0.5); } }

    #vai-fab svg { width: 28px; height: 28px; fill: #fff; }

    #vai-fab-label {
      position: absolute;
      ${POSITION.includes('right') ? 'right' : 'left'}: ${BTN_SIZE + 12}px;
      top: 50%; transform: translateY(-50%);
      background: #1c1917; color: #fff;
      padding: 6px 14px; border-radius: 8px; font-size: 13px; font-weight: 500;
      white-space: nowrap; pointer-events: none;
      box-shadow: 0 2px 8px rgba(0,0,0,0.2);
      opacity: 0; transition: opacity 0.2s;
    }
    #vai-fab:hover #vai-fab-label { opacity: 1; }

    #vai-panel {
      position: absolute;
      ${POSITION.includes('bottom') ? 'bottom' : 'top'}: ${BTN_SIZE + 14}px;
      ${POSITION.includes('right') ? 'right' : 'left'}: 0;
      width: 320px; background: #fff;
      border-radius: 16px;
      box-shadow: 0 12px 40px rgba(0,0,0,0.18);
      overflow: hidden;
      transform-origin: ${POSITION.includes('bottom') ? 'bottom' : 'top'} ${POSITION.includes('right') ? 'right' : 'left'};
      transform: scale(0.9); opacity: 0; pointer-events: none;
      transition: transform 0.25s cubic-bezier(.4,0,.2,1), opacity 0.25s;
    }
    #vai-panel.open { transform: scale(1); opacity: 1; pointer-events: auto; }

    .vai-panel-header {
      padding: 16px 18px; background: ${BTN_COLOR}; color: #fff;
      display: flex; justify-content: space-between; align-items: center;
    }
    .vai-panel-header h4 { margin: 0; font-size: 15px; font-weight: 600; }
    .vai-panel-close { background: none; border: none; color: rgba(255,255,255,0.8); cursor: pointer; font-size: 20px; padding: 0 4px; }
    .vai-panel-close:hover { color: #fff; }

    .vai-panel-body { padding: 24px 18px; text-align: center; }

    .vai-status { font-size: 12px; color: #78716c; margin-bottom: 16px; text-transform: capitalize; }
    .vai-status .vai-dot {
      width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 6px; vertical-align: middle;
    }
    .vai-dot-idle { background: #d1d5db; }
    .vai-dot-connecting { background: #d97706; animation: vai-blink 1s infinite; }
    .vai-dot-connected { background: #16a34a; box-shadow: 0 0 0 3px rgba(22,163,74,0.2); }
    @keyframes vai-blink { 0%,100%{opacity:1}50%{opacity:0.3} }

    .vai-orb {
      width: 80px; height: 80px; border-radius: 50%;
      background: #fff1f2; border: 2px solid #fecdd3;
      display: flex; align-items: center; justify-content: center;
      margin: 0 auto 20px; position: relative; transition: all 0.3s;
    }
    .vai-orb.active { background: rgba(225,29,72,0.08); border-color: ${BTN_COLOR}; }
    .vai-orb.active::after {
      content: ''; position: absolute; inset: -12px; border-radius: 50%;
      border: 2px solid ${BTN_COLOR}; animation: vai-ring 1.5s ease-out infinite;
    }
    .vai-orb.muted { background: #f5f5f4; border-color: #d6d3d1; }
    @keyframes vai-ring { 0%{transform:scale(1);opacity:0.7} 100%{transform:scale(1.4);opacity:0} }

    .vai-orb-icon { font-size: 30px; }

    .vai-actions { display: flex; gap: 10px; justify-content: center; margin-top: 4px; }

    .vai-btn {
      padding: 10px 20px; border-radius: 10px; border: none; cursor: pointer;
      font-size: 13px; font-weight: 600; transition: all 0.15s;
      display: inline-flex; align-items: center; gap: 6px;
    }
    .vai-btn:hover { transform: translateY(-1px); }
    .vai-btn:active { transform: translateY(0); }
    .vai-btn-call { background: #16a34a; color: #fff; box-shadow: 0 2px 8px rgba(22,163,74,0.3); }
    .vai-btn-call:hover { background: #15803d; }
    .vai-btn-end { background: #e11d48; color: #fff; box-shadow: 0 2px 8px rgba(225,29,72,0.3); }
    .vai-btn-end:hover { background: #be123c; }
    .vai-btn-mute { background: #f5f5f4; color: #1c1917; border: 1.5px solid #d6d3d1; }
    .vai-btn-mute:hover { background: #e7e5e4; }
    .vai-btn-mute.muted { background: #16a34a; color: #fff; border-color: #16a34a; }

    .vai-powered {
      padding: 10px 18px; text-align: center; font-size: 10px; color: #a8a29e;
      border-top: 1px solid #f5f5f4;
    }

    .vai-hint { font-size: 12px; color: #78716c; margin-top: 12px; }
  `;
  document.head.appendChild(css);

  // ─── Build DOM ─────────────────────────────────────────────────
  const root = document.createElement('div');
  root.id = 'vai-widget-root';
  root.innerHTML = `
    <div id="vai-panel">
      <div class="vai-panel-header">
        <h4 id="vai-title">Voice Assistant</h4>
        <button class="vai-panel-close" id="vai-close">&times;</button>
      </div>
      <div class="vai-panel-body">
        <div class="vai-status" id="vai-status"><span class="vai-dot vai-dot-idle"></span> Ready</div>
        <div class="vai-orb" id="vai-orb"><span class="vai-orb-icon">🎙️</span></div>
        <div class="vai-actions" id="vai-actions">
          <button class="vai-btn vai-btn-call" id="vai-call-btn">📞 Start Call</button>
        </div>
        <div class="vai-hint" id="vai-hint">Click to start a voice call</div>
      </div>
      <div class="vai-powered">Powered by Hireagent</div>
    </div>
    <button id="vai-fab" title="Voice Assistant">
      <svg viewBox="0 0 24 24"><path d="M12 14c1.66 0 3-1.34 3-3V5c0-1.66-1.34-3-3-3S9 3.34 9 5v6c0 1.66 1.34 3 3 3zm-1-9c0-.55.45-1 1-1s1 .45 1 1v6c0 .55-.45 1-1 1s-1-.45-1-1V5z"/><path d="M17 11c0 2.76-2.24 5-5 5s-5-2.24-5-5H5c0 3.53 2.61 6.43 6 6.92V21h2v-3.08c3.39-.49 6-3.39 6-6.92h-2z"/></svg>
      ${BTN_LABEL ? `<span id="vai-fab-label">${BTN_LABEL}</span>` : ''}
    </button>
  `;
  document.body.appendChild(root);

  // ─── DOM Refs ──────────────────────────────────────────────────
  const fab = document.getElementById('vai-fab');
  const panel = document.getElementById('vai-panel');
  const closeBtn = document.getElementById('vai-close');
  const callBtn = document.getElementById('vai-call-btn');
  const orbEl = document.getElementById('vai-orb');
  const statusEl = document.getElementById('vai-status');
  const actionsEl = document.getElementById('vai-actions');
  const hintEl = document.getElementById('vai-hint');
  const titleEl = document.getElementById('vai-title');

  // Fetch agent name
  fetch(`${SERVER_URL}/agents/${AGENT_ID}`)
    .then(r => r.json())
    .then(data => { agentName = data.name || 'Voice Assistant'; titleEl.textContent = agentName; })
    .catch(() => {});

  // ─── Toggle panel ──────────────────────────────────────────────
  fab.addEventListener('click', function () {
    if (status === 'connected') {
      // Quick disconnect on fab click when connected
      disconnectCall();
      return;
    }
    panelOpen = !panelOpen;
    panel.classList.toggle('open', panelOpen);
  });

  closeBtn.addEventListener('click', function () {
    if (status === 'connected') disconnectCall();
    panelOpen = false;
    panel.classList.remove('open');
  });

  // Close panel on outside click
  document.addEventListener('click', function (e) {
    if (panelOpen && !root.contains(e.target)) {
      panelOpen = false;
      panel.classList.remove('open');
    }
  });

  // ─── Call Button handler ───────────────────────────────────────
  callBtn.addEventListener('click', function () {
    if (status === 'idle') startCall();
    else if (status === 'connected') disconnectCall();
  });

  // ─── Connect ───────────────────────────────────────────────────
  function startCall() {
    loadLiveKit(function () {
      doConnect();
    });
  }

  async function doConnect() {
    status = 'connecting';
    updateUI();

    try {
      const res = await fetch(`${SERVER_URL}/token`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ agent_id: AGENT_ID }),
      });
      if (!res.ok) throw new Error('Token request failed');
      const data = await res.json();

      room = new LivekitClient.Room({
        rtcConfig: { iceServers: [], iceTransportPolicy: 'all' },
      });

      room.on(LivekitClient.RoomEvent.Connected, function () {
        status = 'connected';
        updateUI();
      });

      room.on(LivekitClient.RoomEvent.Disconnected, function () {
        status = 'idle';
        room = null;
        micTrack = null;
        isMuted = false;
        updateUI();
      });

      room.on(LivekitClient.RoomEvent.TrackPublished, function (pub, participant) {
        if (pub.kind === LivekitClient.Track.Kind.Audio &&
            participant.identity !== room.localParticipant.identity) {
          pub.setSubscribed(true);
        }
      });

      room.on(LivekitClient.RoomEvent.TrackSubscribed, function (track) {
        if (track.kind === LivekitClient.Track.Kind.Audio) {
          const audio = document.createElement('audio');
          audio.autoplay = true;
          audio.id = 'vai-agent-audio';
          document.body.appendChild(audio);
          track.attach(audio);
        }
      });

      await room.connect(data.url, data.token);

      // Auto-publish microphone
      try {
        micTrack = await LivekitClient.createLocalAudioTrack();
        await room.localParticipant.publishTrack(micTrack);
        isMuted = false;
      } catch (err) {
        console.error('[VoiceAI Widget] Mic error:', err);
      }

      updateUI();
    } catch (err) {
      console.error('[VoiceAI Widget] Connection error:', err);
      status = 'idle';
      updateUI();
    }
  }

  // ─── Disconnect ────────────────────────────────────────────────
  async function disconnectCall() {
    if (micTrack) { micTrack.stop(); micTrack = null; }
    if (room) { await room.disconnect(); room = null; }
    const oldAudio = document.getElementById('vai-agent-audio');
    if (oldAudio) oldAudio.remove();
    status = 'idle';
    isMuted = false;
    updateUI();
  }

  // ─── Mute / Unmute ─────────────────────────────────────────────
  function toggleMute() {
    if (!micTrack) return;
    if (isMuted) { micTrack.unmute(); isMuted = false; }
    else { micTrack.mute(); isMuted = true; }
    updateUI();
  }

  // ─── UI Update ─────────────────────────────────────────────────
  function updateUI() {
    // FAB
    fab.classList.toggle('active', status === 'connected');
    fab.classList.toggle('connecting', status === 'connecting');
    fab.innerHTML = status === 'connected'
      ? `<svg viewBox="0 0 24 24"><path d="M6.62 10.79a15.05 15.05 0 006.59 6.59l2.2-2.2a1 1 0 011.01-.24c1.12.37 2.33.57 3.58.57a1 1 0 011 1V20a1 1 0 01-1 1C10.07 21 3 13.93 3 4a1 1 0 011-1h3.5a1 1 0 011 1c0 1.25.2 2.46.57 3.58a1 1 0 01-.24 1.01l-2.2 2.2z" fill="#fff"/></svg>`
      : `<svg viewBox="0 0 24 24"><path d="M12 14c1.66 0 3-1.34 3-3V5c0-1.66-1.34-3-3-3S9 3.34 9 5v6c0 1.66 1.34 3 3 3zm-1-9c0-.55.45-1 1-1s1 .45 1 1v6c0 .55-.45 1-1 1s-1-.45-1-1V5z"/><path d="M17 11c0 2.76-2.24 5-5 5s-5-2.24-5-5H5c0 3.53 2.61 6.43 6 6.92V21h2v-3.08c3.39-.49 6-3.39 6-6.92h-2z"/></svg>`;
    if (BTN_LABEL) fab.innerHTML += `<span id="vai-fab-label">${BTN_LABEL}</span>`;

    // Status
    const dotClass = status === 'connected' ? 'vai-dot-connected'
                   : status === 'connecting' ? 'vai-dot-connecting'
                   : 'vai-dot-idle';
    const statusText = status === 'connected' ? (isMuted ? 'Muted' : 'Connected — Listening...')
                     : status === 'connecting' ? 'Connecting...'
                     : 'Ready';
    statusEl.innerHTML = `<span class="vai-dot ${dotClass}"></span> ${statusText}`;

    // Orb
    orbEl.className = 'vai-orb' + (status === 'connected' ? (isMuted ? ' muted' : ' active') : '');

    // Actions & Hint
    if (status === 'connected') {
      actionsEl.innerHTML = `
        <button class="vai-btn vai-btn-mute ${isMuted ? 'muted' : ''}" id="vai-mute-btn">
          ${isMuted ? '🎤 Unmute' : '🔇 Mute'}
        </button>
        <button class="vai-btn vai-btn-end" id="vai-end-btn">End Call</button>
      `;
      document.getElementById('vai-mute-btn').addEventListener('click', toggleMute);
      document.getElementById('vai-end-btn').addEventListener('click', disconnectCall);
      hintEl.textContent = isMuted ? 'Microphone is muted' : 'Speak naturally — the agent is listening';
    } else if (status === 'connecting') {
      actionsEl.innerHTML = `<button class="vai-btn vai-btn-call" disabled>Connecting...</button>`;
      hintEl.textContent = 'Setting up voice connection...';
    } else {
      actionsEl.innerHTML = `<button class="vai-btn vai-btn-call" id="vai-call-btn">📞 Start Call</button>`;
      document.getElementById('vai-call-btn').addEventListener('click', function () { startCall(); });
      hintEl.textContent = 'Click to start a voice call';
    }
  }

})();
