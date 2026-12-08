// Agent Pepa's WhatsApp bridge.
// The real WhatsApp Web, in its own window of Pepa's Google browser (display :5), driven by whatsapp-web.js.
// Pepa's own number is a linked device. She talks ONLY to the owner (~/pepa/secrets/wa-owner) and calls ONLY them.
//
// API on 127.0.0.1:8792, header X-Pepa-WA = ~/pepa/secrets/wa-token:
//   GET  /status
//   POST /send   {text, files: [abs paths]}       -> message Kumar
//   POST /typing {on}                            -> "typing…" in Kumar's chat
//   POST /call   {text, listen: true, max_listen} -> ring Kumar, say text (Piper), record his answer, hang up
// Kumar's messages go to pepa.py: POST http://127.0.0.1:8790/api/wa/incoming (same token).
// Run by the user service pepa-wa.service (see ~/pepa/whatsapp/README.md).
'use strict';
const { Client, MessageMedia } = require('whatsapp-web.js');
const http = require('http'), fs = require('fs'), path = require('path'), crypto = require('crypto');
const { spawn, execFile } = require('child_process');

const HOME = process.env.HOME;
const OWNER_NUM = (process.env.PEPA_WA_OWNER || (() => { try { return fs.readFileSync(path.join(HOME, 'pepa/secrets/wa-owner'), 'utf8'); } catch (e) { return ''; } })())
  .replace(/\D/g, '');  // the owner's number, country code, digits only. Nobody else is answered or called.
if (!OWNER_NUM) console.error('No owner number: set PEPA_WA_OWNER or ~/pepa/secrets/wa-owner. Pepa will answer nobody.');
const PORT = 8792, PEPA = 'http://127.0.0.1:8790';
const SECRETS = path.join(HOME, 'pepa/secrets');
const INBOUND = path.join(HOME, 'pepa/workspace/media/inbound');
const CALLS = path.join(HOME, 'pepa/state/calls');
const PIPER = path.join(HOME, '.local/bin/piper'), VOICE = path.join(HOME, 'models/piper/en_US-amy-medium.onnx');
const STT = path.join(HOME, '.local/bin/sinhala-local-stt'), WHISPER = path.join(HOME, '.local/bin/whisper-gpu');
const TOKEN_FILE = path.join(SECRETS, 'wa-token');
if (!fs.existsSync(TOKEN_FILE)) fs.writeFileSync(TOKEN_FILE, crypto.randomBytes(24).toString('hex'), { mode: 0o600 });
const TOKEN = fs.readFileSync(TOKEN_FILE, 'utf8').trim();

const log = (...a) => console.log(new Date().toISOString().replace('T', ' ').slice(0, 19), ...a);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const st = { state: 'starting', ready: false, me: null, owner_ids: [], last_error: null, call: null, started: new Date().toISOString() };
const owners = new Set([OWNER_NUM + '@c.us']);
let ownerChat = OWNER_NUM + '@c.us';

// WhatsApp Web runs inside Pepa's Google browser (Chrome with the copy of Kumar's Google profile,
// ~/pepa/secrets/google-chrome, service pepa-browser.service, DevTools on 127.0.0.1:9223). The WhatsApp login
// lives in that profile, so there is no LocalAuth folder. (Until 2026-12-03 it had its own Chrome + secrets/wa-session.)
const CDP = 'http://127.0.0.1:9223', WA_URL = 'https://web.whatsapp.com';
const puppeteer = require('puppeteer');
{
  const connect = puppeteer.connect.bind(puppeteer);
  puppeteer.connect = async (opts) => {
    const browser = await connect(opts);
    // Never let whatsapp-web.js close the shared Google browser (its destroy/logout calls browser.close()).
    browser.close = async () => { log('(not closing the shared Google browser)'); browser.disconnect(); };
    // If the Google browser goes away, WhatsApp is gone too: exit so systemd restarts us (and the browser).
    browser.on('disconnected', () => { log('lost the Google browser, exiting'); setTimeout(() => process.exit(1), 500); });
    // Calls need the microphone (pepa_src): allow it for WhatsApp only, so no other site gets it silently.
    await browser.defaultBrowserContext().overridePermissions(WA_URL, ['microphone', 'camera', 'notifications']);
    // WhatsApp gets its own window, so Pepa's web browsing (google-browser MCP) in the other window can't hide it.
    browser.newPage = async () => {
      const s = await browser.target().createCDPSession();
      const { targetId } = await s.send('Target.createTarget', { url: 'about:blank', newWindow: true });
      await s.detach().catch(() => {});
      const t = await browser.waitForTarget((x) => x._targetId === targetId);
      const page = await t.page();
      // An old WhatsApp tab (restored session, or the last bridge run) would fight the new one: close it.
      // (Only after the new window exists: closing Chrome's last window would quit the whole browser.)
      for (const p of await browser.pages())
        if (p !== page && p.url().startsWith(WA_URL)) { log('closing old WhatsApp tab'); await p.close().catch(() => {}); }
      // The browser is shared: if this WhatsApp tab gets closed or sent elsewhere, don't sit there "ready". Restart.
      page.on('close', () => { log('WhatsApp tab was closed, exiting'); setTimeout(() => process.exit(1), 500); });
      page.on('framenavigated', (f) => {
        if (st.ready && f === page.mainFrame() && !f.url().startsWith(WA_URL)) {
          log('WhatsApp tab navigated away to', f.url().slice(0, 80), '- exiting'); setTimeout(() => process.exit(1), 500);
        }
      });
      return page;
    };
    return browser;
  };
}

const client = new Client({
  puppeteer: { browserURL: CDP, defaultViewport: null },
  userAgent: false,  // keep the browser's real user agent (the one the device was linked with)
  // Pepa's "microphone" is clean synthetic audio (pepa_src): switch off WebRTC's noise suppression, echo cancelling and
  // auto gain for WhatsApp's calls, or they eat the beep and soften her voice.
  evalOnNewDoc: () => {
    const md = navigator.mediaDevices; if (!md || !md.getUserMedia) return;
    const orig = md.getUserMedia.bind(md);
    md.getUserMedia = (c) => {
      if (c && c.audio) c = { ...c, audio: { ...(typeof c.audio === 'object' ? c.audio : {}), echoCancellation: false, noiseSuppression: false, autoGainControl: false } };
      return orig(c);
    };
  },
});

// whatsapp-web.js 1.34: on a restored login, attaching its event hooks can fail once with "Target closed" and it
// never retries, so 'ready' and 'message' never fire. Retry it (the hooks are added only if absent).
{
  const attach = client.attachEventListeners.bind(client);
  client.attachEventListeners = async (...a) => {
    for (let i = 1; ; i++) {
      try { return await attach(...a); }
      catch (e) { if (i >= 6) throw e; log(`attaching WhatsApp events failed (${String(e && e.message || e).slice(0, 80)}), retry ${i}`); await sleep(3000); }
    }
  };
}

client.on('qr', () => { st.state = 'needs_link'; st.ready = false; log('needs linking (QR shown on the desktop)'); });
client.on('authenticated', () => { st.state = 'authenticated'; log('authenticated'); });
client.on('auth_failure', (m) => { st.state = 'auth_failure'; st.last_error = String(m); log('auth failure', m); });
client.on('disconnected', (r) => { st.state = 'disconnected'; st.ready = false; st.last_error = String(r); log('disconnected', r); setTimeout(() => process.exit(1), 2000); });
client.on('ready', async () => {
  st.ready = true; st.state = 'ready'; st.me = client.info && client.info.wid && client.info.wid._serialized;
  try { const id = await client.getNumberId(OWNER_NUM); if (id) { owners.add(id._serialized); ownerChat = id._serialized; } } catch (e) { log('owner lookup failed', e.message); }
  st.owner_ids = [...owners];
  log('READY as', st.me, 'owner ids', st.owner_ids.join(' '));
});

// ---------- incoming ----------
function isOwner(m) {
  if (m.fromMe || m.isStatus || m.broadcast) return false;
  if (!m.from || m.from.endsWith('@g.us') || m.from.endsWith('@broadcast') || m.from.endsWith('@newsletter')) return false;
  return owners.has(m.from);
}
const safeName = (s) => String(s || '').replace(/[^\w.\-]+/g, '_').slice(-80) || 'file';
const EXT = { 'audio/ogg; codecs=opus': '.ogg', 'audio/ogg': '.ogg', 'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp',
  'video/mp4': '.mp4', 'application/pdf': '.pdf', 'audio/mpeg': '.mp3', 'audio/mp4': '.m4a' };

async function saveMedia(m) {
  const media = await m.downloadMedia();
  if (!media) return null;
  const now = new Date(), day = path.join(INBOUND, now.toISOString().slice(0, 10));
  fs.mkdirSync(day, { recursive: true });
  const stamp = now.toTimeString().slice(0, 8).replace(/:/g, '');
  const ext = EXT[media.mimetype] || EXT[(media.mimetype || '').split(';')[0]] || '';
  const name = media.filename ? safeName(media.filename) : `${m.type}${ext}`;
  const p = path.join(day, `${stamp}-wa-${name}`);
  fs.writeFileSync(p, Buffer.from(media.data, 'base64'));
  return p;
}

async function toPepa(payload) {  // retries for ~1 minute, so a message survives a pepa.py restart
  for (let i = 1; i <= 20; i++) {
    try {
      const r = await fetch(PEPA + '/api/wa/incoming', { method: 'POST', headers: { 'X-Pepa-WA': TOKEN, 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      if (r.ok) return;
      log('pepa.py refused', r.status, await r.text()); return;
    } catch (e) { if (i === 1) log('pepa.py not reachable, retrying:', e.message); await sleep(3000); }
  }
  log('gave up handing a message to pepa.py');
}

client.on('message', async (m) => {
  if (!isOwner(m)) {
    if (!m.fromMe && !m.isStatus && m.from && !m.from.endsWith('@g.us')) log('ignored message from', m.from);
    return;
  }
  try {
    const files = [];
    if (m.hasMedia) { const p = await saveMedia(m); if (p) files.push(p); }
    let quoted = null;
    if (m.hasQuotedMsg) { try { const q = await m.getQuotedMessage(); quoted = (q.body || '').slice(0, 800); } catch (e) {} }
    let text = m.body || '';  // for photos/files this is the caption
    if (m.hasMedia && text.length > 2000 && /^[A-Za-z0-9+/=\s]+$/.test(text)) text = '';  // raw media data, not words
    log('from Kumar:', m.type, JSON.stringify((text || '').slice(0, 60)), files.length ? files[0] : '');
    await toPepa({ text: text || '', files, voice: m.type === 'ptt' || m.type === 'audio', quoted, type: m.type });
  } catch (e) { log('incoming failed', e.stack || e); }
});

// Someone calling Pepa: she answers Kumar's voice calls and declines everything else.
// whatsapp-web.js's 'call' event never fires with the current WhatsApp Web, so watch the page itself:
// the ringing popup ("<name> Voice call  Decline  Accept") and WAWebCallCollection.activeCall (who is calling).
async function ringing(page) {
  return page.evaluate(() => {
    const btn = (l) => [...document.querySelectorAll('button,[role="button"]')].find((b) => (b.getAttribute('aria-label') || b.innerText || '').trim() === l);
    const acc = btn('Accept'), dec = btn('Decline');
    if (!acc || !dec) return null;
    let c = null; try { c = window.require('WAWebCallCollection').activeCall; } catch (e) {}
    const jid = c && c.peerJid ? (c.peerJid._serialized || String(c.peerJid)) : '';
    let box = acc; for (let i = 0; i < 6 && box.parentElement && !/call/i.test(box.innerText || ''); i++) box = box.parentElement;
    const text = (box.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120);
    return { jid, outgoing: !!(c && c.outgoing), video: !!(c && c.isVideo) || /video call/i.test(text), text };
  });
}
async function clickButton(page, label) {
  const h = await page.evaluateHandle((l) => [...document.querySelectorAll('button,[role="button"]')]
    .find((b) => (b.getAttribute('aria-label') || b.innerText || '').trim() === l), label);
  const el = h.asElement(); if (!el) return false;
  // The browser is shared: Pepa's browsing can put another tab in front of WhatsApp, and a real click on a hidden
  // tab hangs forever. Bring WhatsApp to the front first, and if the click still doesn't finish, click from inside the page.
  await Promise.race([page.bringToFront(), sleep(3000)]).catch(() => {});
  try { await Promise.race([el.click(), sleep(4000).then(() => { throw new Error('timed out'); })]); }
  catch (e) { log(`click on "${label}" ${e.message}, clicking from inside the page`); await el.evaluate((b) => b.click()); }
  return true;
}
let watchingCalls = false;
async function watchCalls() {
  if (watchingCalls) return; watchingCalls = true;
  for (;;) {
    await sleep(1000);
    if (!st.ready || st.call || !client.pupPage) continue;
    try {
      const r = await ringing(client.pupPage);
      if (!r || r.outgoing) continue;
      log('incoming call:', r.text, r.jid || '(caller id unknown)');
      const fromKumar = owners.has(r.jid) || (!r.jid && /kumar/i.test(r.text));
      if (!fromKumar) { await clickButton(client.pupPage, 'Decline'); log('declined call from', r.jid || r.text); await sleep(3000); continue; }
      if (r.video) { await clickButton(client.pupPage, 'Decline'); await client.sendMessage(ownerChat, 'I can only take voice calls. Call me again with a voice call 📞'); await sleep(3000); continue; }
      await answerCall();
    } catch (e) { log('call watch error', e.message); }
  }
}
client.on('ready', () => watchCalls());

// ---------- outgoing ----------
async function send({ text, files }) {
  if (!st.ready) throw new Error('WhatsApp is not connected');
  if (text && st.call && st.call.inbox) st.call.inbox.push(text);  // on a call with Kumar: also say it out loud
  if (text) await client.sendMessage(ownerChat, text);
  for (const f of files || []) {
    if (!fs.existsSync(f)) { await client.sendMessage(ownerChat, `(couldn't send ${path.basename(f)}: file not found)`); continue; }
    const size = fs.statSync(f).size;
    if (size > 64 * 1024 * 1024) { await client.sendMessage(ownerChat, `(${path.basename(f)} is too big for WhatsApp: ${(size / 1048576).toFixed(0)} MB)`); continue; }
    const media = MessageMedia.fromFilePath(f);
    if (/^audio\//.test(media.mimetype || '') || /\.(wav|flac|mp3|m4a|ogg|oga|opus|aac|aiff?|wma)$/i.test(f)) {
      // audio sent as a document often won't play on the phone: send it as a voice note (Ogg/Opus) instead
      try { await client.sendMessage(ownerChat, await waVoiceNote(f), { sendAudioAsVoice: true }); continue; }
      catch (e) { log('voice-note send failed, sending as a file', path.basename(f), e.message); }
    }
    const asDoc = !/^(image|video)\//.test(media.mimetype || '') || /gif|webp/.test(media.mimetype || '');
    await client.sendMessage(ownerChat, media, { sendMediaAsDocument: asDoc });
  }
}

async function waVoiceNote(f) {
  const tmp = fs.mkdtempSync(path.join(require('os').tmpdir(), 'pepa-wa-voice-'));
  const out = path.join(tmp, path.basename(f).replace(/\.[^.]+$/, '') + '.ogg');
  try {
    await run('ffmpeg', ['-y', '-v', 'error', '-i', f, '-vn', '-ac', '1', '-ar', '48000', '-c:a', 'libopus', '-b:a', '96k', '-application', 'audio', out]);
    const m = MessageMedia.fromFilePath(out);
    m.mimetype = 'audio/ogg; codecs=opus';
    return m;
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
}

async function typing(on) {
  if (!st.ready) return;
  const chat = await client.getChatById(ownerChat);
  if (on) await chat.sendStateTyping(); else await chat.clearState();
}

// ---------- calls ----------
const run = (cmd, args, opts = {}) => new Promise((res, rej) => execFile(cmd, args, { timeout: 300000, ...opts }, (e, out, err) => e ? rej(new Error((err || e.message).slice(-300))) : res(out)));

function tts(text, out) {
  return new Promise((res, rej) => {
    const p = spawn(PIPER, ['-m', VOICE, '-f', out, '--length_scale', '0.95'], { stdio: ['pipe', 'ignore', 'pipe'] });
    let err = ''; p.stderr.on('data', d => err += d);
    p.on('close', c => c === 0 ? res(out) : rej(new Error('piper failed: ' + err.slice(-200))));
    p.stdin.end(text.replace(/\s+/g, ' '));
  });
}

async function callPanel(page) {  // text of the small call panel (the box holding the End call button), or null if no call
  return page.evaluate(() => {
    const end = document.querySelector('[aria-label="End call"], [aria-label="Leave call"]');
    if (!end) return null;
    let box = end;
    for (let i = 0; i < 6 && box.parentElement; i++) { box = box.parentElement; if ((box.innerText || '').trim().length > 6) break; }
    return (box.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200);
  });
}

async function clickDialogs(page) {  // "About this call" (Continue) and similar notices before a call rings
  return page.evaluate(() => {
    const words = /^(continue|ok|call|allow)$/i;
    for (const d of document.querySelectorAll('[role="dialog"]')) {
      const t = (d.innerText || '');
      if (/microphone not found/i.test(t)) return 'nomic';
      for (const b of d.querySelectorAll('button,[role="button"]')) if (words.test((b.innerText || '').trim())) { b.click(); return (b.innerText || '').trim(); }
    }
    return '';
  });
}

function recordReply(out, maxSec, page) {  // record what Kumar says until he stops talking (or maxSec)
  return new Promise((resolve) => {
    const rate = 16000, chunk = rate / 10 * 2; // 100 ms of s16le mono
    const rec = spawn('parec', ['-d', 'pepa_call.monitor', '--raw', '--format=s16le', `--rate=${rate}`, '--channels=1'], { stdio: ['ignore', 'pipe', 'ignore'] });
    const parts = []; let buf = Buffer.alloc(0), spoke = 0, quiet = 0, total = 0, done = false;
    const finish = (why) => {
      if (done) return; done = true; clearInterval(watch); rec.kill();
      const pcm = Buffer.concat(parts), h = Buffer.alloc(44);
      h.write('RIFF', 0); h.writeUInt32LE(36 + pcm.length, 4); h.write('WAVEfmt ', 8); h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22);
      h.writeUInt32LE(rate, 24); h.writeUInt32LE(rate * 2, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34); h.write('data', 36); h.writeUInt32LE(pcm.length, 40);
      fs.writeFileSync(out, Buffer.concat([h, pcm]));
      resolve({ why, seconds: +(pcm.length / rate / 2).toFixed(1), spoke: spoke >= 5 });
    };
    rec.stdout.on('data', (d) => {
      parts.push(d); buf = Buffer.concat([buf, d]);
      while (buf.length >= chunk) {
        const c = buf.subarray(0, chunk); buf = buf.subarray(chunk); total++;
        let s = 0; for (let i = 0; i < c.length; i += 2) { const v = c.readInt16LE(i); s += v * v; }
        const rms = Math.sqrt(s / (c.length / 2));
        if (rms > 700) { spoke++; quiet = 0; } else quiet++;
        if (spoke >= 5 && quiet >= 25) return finish('he stopped talking');      // 2.5 s quiet after speech
        if (!spoke && total >= 150) return finish('no answer heard');            // 15 s of nothing
        if (total >= maxSec * 10) return finish('time limit');
      }
    });
    const watch = setInterval(async () => { try { if ((await callPanel(page)) === null) finish('call ended'); } catch (e) {} }, 1000);
  });
}

async function hangUp(page) {
  try { const e = await page.$('[aria-label="End call"], [aria-label="Leave call"]'); if (e) { await e.click(); return true; } } catch (e) {}
  return false;
}

async function callKumar({ text, listen = true, max_listen = 45 }) {
  if (!st.ready) throw new Error('WhatsApp is not connected');
  if (st.call) throw new Error('already on a call');
  text = String(text || '').trim();
  if (!text) throw new Error('nothing to say');
  const dir = path.join(CALLS, new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19));
  fs.mkdirSync(dir, { recursive: true });
  const trace = []; const note = (s) => { trace.push(`${new Date().toTimeString().slice(0, 8)} ${s}`); log('call:', s); };
  st.call = { started: new Date().toISOString(), phase: 'preparing' };
  const page = client.pupPage;
  try {
    const say = await tts(text, path.join(dir, 'pepa-says.wav'));
    await client.interface.openChatWindow(ownerChat); await sleep(1500);
    const btn = await page.$('header [aria-label="Voice call"]');
    if (!btn) throw new Error('no Voice call button in WhatsApp Web');
    await btn.click(); note('dialling'); st.call.phase = 'ringing';
    let connected = false, last = '';
    for (let i = 0; i < 70 && !connected; i++) {  // up to ~70 s for the notice + ringing + answer
      const d = await clickDialogs(page);
      if (d === 'nomic') throw new Error('WhatsApp Web found no microphone (is pepa_src loaded? run ~/pepa/whatsapp/wa-audio.sh)');
      if (d) note(`clicked "${d}"`);
      const panel = await callPanel(page);
      if (panel !== last) { note(`panel: ${panel}`); last = panel; }
      if (panel === null && i > 5) throw new Error('call ended before it was answered (declined, busy or no answer)');
      if (panel && /\b\d{1,2}:\d{2}\b/.test(panel) && !/calling|ringing|connecting/i.test(panel)) connected = true;
      else await sleep(1000);
    }
    if (!connected) { await hangUp(page); throw new Error('no answer'); }
    st.call.phase = 'talking'; note('answered');
    await sleep(1200);
    await run('paplay', ['-d', 'pepa_mic', say]); note('spoke');
    let reply = null;
    if (listen) {
      st.call.phase = 'listening';
      await run('paplay', ['-d', 'pepa_mic', path.join(__dirname, 'beep.wav')]).catch((e) => note('beep failed: ' + e.message));
      const r = await recordReply(path.join(dir, 'kumar-said.wav'), Math.min(120, Math.max(5, +max_listen || 45)), page);
      note(`listening done: ${r.why}, ${r.seconds}s`);
      reply = { file: path.join(dir, 'kumar-said.wav'), seconds: r.seconds, heard_speech: r.spoke, why: r.why, text: '' };
    }
    await hangUp(page); note('hung up'); st.call.phase = 'transcribing';
    if (reply && reply.heard_speech) {
      try {  // English model (auto language) first, then the Sinhala one: Kumar mixes both
        const tmp = fs.mkdtempSync(path.join(dir, 'stt-'));
        await run(WHISPER, [reply.file, '--model', 'large-v3-turbo', '--vad_filter', 'True', '--output_format', 'txt', '--output_dir', tmp, '--verbose', 'False']);
        reply.text_en = fs.readFileSync(path.join(tmp, 'kumar-said.txt'), 'utf8').trim();
        fs.rmSync(tmp, { recursive: true, force: true });
      } catch (e) { reply.text_en = ''; note('english stt failed: ' + e.message); }
      try { reply.text = (await run(STT, [reply.file])).trim(); } catch (e) { reply.text = ''; note('sinhala stt failed: ' + e.message); }
    }
    return { ok: true, answered: true, reply, dir };
  } catch (e) {
    await hangUp(page).catch(() => {});
    note('failed: ' + e.message);
    return { ok: false, answered: false, error: e.message, dir };
  } finally {
    fs.writeFileSync(path.join(dir, 'trace.txt'), trace.join('\n') + '\n');
    st.call = null;
  }
}

// ---------- Kumar calls Pepa: answer and talk ----------
// Turn by turn: beep, record Kumar until he stops, speech-to-text (English + Sinhala), hand it to Pepa like a
// WhatsApp message, and say her reply (which comes back through /send) into the call. Until he hangs up.
const speakable = (t) => String(t || '')
  .replace(/https?:\/\/\S+/g, 'a link').replace(/`[^`]*`/g, (m) => m.length > 40 ? 'some code' : m.replace(/`/g, ''))
  .replace(/[*_#>~|\\]/g, ' ').replace(/\p{Extended_Pictographic}|️|‍/gu, '')
  .replace(/\s+/g, ' ').trim();

// Speech-to-text worker (stt-worker.py): both models stay loaded on the GPU (8-bit, ~1.5 GB) while the bridge runs, so a call
// turn takes 1-2 s instead of a minute of loading. Falls back to the one-shot programs below if it isn't up.
const sttw = { proc: null, ready: false, queue: [], buf: '' };
function startStt() {
  if (sttw.proc) return;
  const nv = path.join(HOME, '.local/share/uv/tools/whisper-ctranslate2/lib/python3.14/site-packages/nvidia');
  const env = { ...process.env, HF_HUB_OFFLINE: '1', LD_LIBRARY_PATH: `/usr/lib/wsl/lib:${nv}/cublas/lib:${nv}/cudnn/lib:${process.env.LD_LIBRARY_PATH || ''}` };
  const p = spawn(path.join(__dirname, 'stt-worker.py'), [], { env, stdio: ['pipe', 'pipe', 'pipe'] });
  Object.assign(sttw, { proc: p, ready: false, buf: '' });
  p.stdout.on('data', (d) => {
    sttw.buf += d;
    for (let i; (i = sttw.buf.indexOf('\n')) >= 0;) {
      const line = sttw.buf.slice(0, i); sttw.buf = sttw.buf.slice(i + 1);
      let o; try { o = JSON.parse(line); } catch (e) { continue; }
      if (o.ready) { sttw.ready = true; log(`speech-to-text ready (loaded in ${o.load_seconds}s)`); continue; }
      const w = sttw.queue.shift(); if (w) w(o);
    }
  });
  p.stderr.on('data', () => {});
  p.stdin.on('error', () => {});
  p.on('exit', (c) => {
    log('speech-to-text worker stopped', c);
    for (const w of sttw.queue.splice(0)) w({ en: '', si: '', error: 'worker stopped' });
    Object.assign(sttw, { proc: null, ready: false });
    setTimeout(startStt, 30000);
  });
}
function sttAsk(file, ms) {
  return new Promise((res) => {
    let done = false;
    const t = setTimeout(() => { if (!done) { done = true; res(null); } }, ms);
    sttw.queue.push((o) => { if (!done) { done = true; clearTimeout(t); res(o); } });
    sttw.proc.stdin.write(JSON.stringify({ file }) + '\n');
  });
}
client.on('ready', () => startStt());

async function transcribe(file, dir) {
  if (sttw.ready) {
    const o = await sttAsk(file, 60000);
    if (o && !o.error) return { en: o.en || '', si: o.si || '' };
    log('call: speech-to-text worker failed, using the slow way', o && o.error || 'timeout');
  }
  // One-shot: English model (auto language) and the Sinhala one, side by side: Kumar mixes both
  const en = (async () => {
    const tmp = fs.mkdtempSync(path.join(dir, 'stt-'));
    try {
      await run(WHISPER, [file, '--model', 'large-v3-turbo', '--vad_filter', 'True', '--output_format', 'txt', '--output_dir', tmp, '--verbose', 'False']);
      return fs.readFileSync(path.join(tmp, path.basename(file, '.wav') + '.txt'), 'utf8').trim();
    } catch (e) { log('call: english stt failed', e.message); return ''; } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
  })();
  const si = run(STT, [file]).then((o) => o.trim()).catch((e) => { log('call: sinhala stt failed', e.message); return ''; });
  return { en: await en, si: await si };
}

async function answerCall() {
  const dir = path.join(CALLS, 'in-' + new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19));
  fs.mkdirSync(dir, { recursive: true });
  const trace = []; const note = (s) => { trace.push(`${new Date().toTimeString().slice(0, 8)} ${s}`); log('call in:', s); };
  st.call = { started: new Date().toISOString(), phase: 'answering', incoming: true, inbox: null };
  const page = client.pupPage;
  const live = async () => (await callPanel(page).catch(() => null)) !== null;
  const speak = async (text, name) => {
    const t = speakable(text);
    if (!t) return;
    const f = path.join(dir, name);
    await tts(t.length > 700 ? t.slice(0, t.lastIndexOf(' ', 650)) + '. The rest is in your messages.' : t, f);
    if (await live()) await run('paplay', ['-d', 'pepa_mic', f]);
  };
  try {
    if (!await clickButton(page, 'Accept')) { note('the Accept button went away (he hung up?)'); return; }
    note('clicked Accept');
    let connected = false, last = '';
    for (let i = 0; i < 30 && !connected; i++) {
      const d = await clickDialogs(page);
      if (d === 'nomic') throw new Error('WhatsApp Web found no microphone (is pepa_src loaded? run ~/pepa/whatsapp/wa-audio.sh)');
      if (d) note(`clicked "${d}"`);
      const panel = await callPanel(page);
      if (panel !== last) { note(`panel: ${panel}`); last = panel; }
      if (panel === null && i > 8) throw new Error('call ended before it connected');
      if (panel && /\b\d{1,2}:\d{2}\b/.test(panel) && !/calling|ringing|connecting/i.test(panel)) connected = true;
      else await sleep(1000);
    }
    if (!connected) throw new Error('call never connected');
    note('connected');
    st.call.phase = 'talking'; st.call.inbox = [];
    await sleep(800);
    await speak("Hi Kumar, it's Pepa. Go ahead after the beep.", 'hello.wav');
    let silent = 0;
    for (let turn = 1; turn <= 40 && await live(); turn++) {
      while (st.call.inbox.length) await speak(st.call.inbox.shift(), `pepa-extra-${turn}-${Date.now()}.wav`);  // arrived while he talked
      st.call.phase = 'listening';
      await run('paplay', ['-d', 'pepa_mic', path.join(__dirname, 'beep.wav')]).catch(() => {});
      const file = path.join(dir, `kumar-${turn}.wav`);
      const r = await recordReply(file, 90, page);
      note(`turn ${turn}: ${r.why}, ${r.seconds}s`);
      if (r.why === 'call ended') break;
      if (!r.spoke) {
        if (++silent >= 2) { await speak("I'll hang up now. Message me anytime.", 'bye.wav'); break; }
        await speak("I'm still here. Say something, or hang up when you're done.", `nudge-${turn}.wav`);
        continue;
      }
      silent = 0;
      st.call.phase = 'transcribing';
      const heard = await transcribe(file, dir);
      note(`heard en="${heard.en.slice(0, 120)}" si="${heard.si.slice(0, 120)}"`);
      if (!heard.en && !heard.si) { await speak("Sorry, I didn't catch that. Say it again?", `again-${turn}.wav`); continue; }
      if (!await live()) break;
      st.call.phase = 'thinking'; st.call.inbox.length = 0;
      await toPepa({ text:
        `📞 [Live WhatsApp voice call: Kumar is talking to you right now. Your reply is read out loud in English in your voice, ` +
        `so answer in 1-3 short spoken sentences: plain words, no lists, links, emoji or formatting. ` +
        `If it needs real work, say you're on it, and send the result as a message when it's done.] ` +
        `Kumar said (speech-to-text, may have mistakes): "${heard.en}"` + (heard.si ? ` / Sinhala speech-to-text: "${heard.si}"` : ''),
        files: [], voice: false, type: 'call' });
      let waited = 0;
      while (!st.call.inbox.length && waited < 150 && await live()) { await sleep(500); waited += 0.5; }
      if (!await live()) break;
      if (!st.call.inbox.length) { await speak("This is taking a while. I'll message you when I have it.", `slow-${turn}.wav`); continue; }
      await sleep(1500);  // her answer can come in a few pieces
      st.call.phase = 'speaking';
      while (st.call.inbox.length) await speak(st.call.inbox.shift(), `pepa-${turn}-${Date.now()}.wav`);
    }
  } catch (e) {
    note('failed: ' + e.message);
  } finally {
    await hangUp(page).catch(() => {});
    note('call over');
    fs.writeFileSync(path.join(dir, 'trace.txt'), trace.join('\n') + '\n');
    st.call = null;
  }
}

// ---------- API ----------
http.createServer((req, res) => {
  const out = (code, obj) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(obj)); };
  if (req.headers['x-pepa-wa'] !== TOKEN || req.headers.origin) return out(403, { error: 'forbidden' });
  let body = '';
  req.on('data', d => { body += d; if (body.length > 1e6) req.destroy(); });
  req.on('end', async () => {
    let data = {}; try { data = body ? JSON.parse(body) : {}; } catch (e) { return out(400, { error: 'bad json' }); }
    try {
      if (req.method === 'GET' && req.url === '/status') return out(200, { ...st, number: st.me && st.me.split('@')[0], owner: OWNER_NUM });
      if (req.method === 'POST' && req.url === '/send') { await send(data); return out(200, { ok: true }); }
      if (req.method === 'POST' && req.url === '/typing') { await typing(!!data.on); return out(200, { ok: true }); }
      if (req.method === 'POST' && req.url === '/call') return out(200, await callKumar(data));
      if (req.method === 'POST' && req.url === '/stt') {  // the Control Room mic: same loaded models as the calls use
        if (!sttw.ready) return out(503, { error: 'speech-to-text is not loaded' });
        if (data.probe) return out(200, { ok: true, ready: true });
        if (typeof data.file !== 'string' || !data.file.startsWith('/') || !data.file.endsWith('.wav')) return out(400, { error: 'file?' });
        const o = await sttAsk(data.file, 90000);
        return out(o && !o.error ? 200 : 500, o || { error: 'speech-to-text took too long' });
      }
      return out(404, { error: 'not found' });
    } catch (e) { log('api error', req.url, e.message); return out(500, { error: e.message }); }
  });
}).listen(PORT, '127.0.0.1', () => log('bridge API on 127.0.0.1:' + PORT));

process.on('unhandledRejection', (e) => log('unhandled', e && e.stack || e));
client.initialize().catch((e) => { log('init failed', e.message); process.exit(1); });
// Startup watchdog: the library waits forever for the page; if WhatsApp isn't up (or asking to be linked) in 3 minutes, restart.
setTimeout(() => { if (!st.ready && st.state !== 'needs_link') { log(`not ready after 3 minutes (${st.state}), exiting`); process.exit(1); } }, 180000);
