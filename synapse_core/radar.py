"""Synapse Mission Control — interactive SSE web frontend for live Swarm roles & thoughts."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import time
from urllib.parse import urlparse

from .cortex import Cortex
from .engines import EngineResult, MockEngine
from .roster import PLAYBOOKS, load_roster, roster_catalog, save_roster
from .swarm import SwarmOrchestrator


RADAR_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Synapse Mission Control · 职能 Swarm 实时控制台</title>
<style>
  :root {
    --bg: #090b10; --bg2: #0f131b; --panel: rgba(20,25,36,0.9); --line: #232b3c;
    --ink: #eef2f8; --muted: #8a96ad; --ok: #38d399; --warn: #f59e0b; --bad: #f87171;
    --agy: #34d399; --codex: #f59e0b; --shell: #60a5fa; --accent: #818cf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; color: var(--ink); font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background:
      radial-gradient(900px 420px at 12% -6%, rgba(129,140,248,0.16), transparent 60%),
      radial-gradient(760px 380px at 88% -8%, rgba(52,211,153,0.12), transparent 58%),
      var(--bg);
    min-height: 100vh; line-height: 1.45;
  }
  header {
    position: sticky; top: 0; z-index: 20; backdrop-filter: blur(12px);
    background: rgba(9,11,16,0.86); border-bottom: 1px solid var(--line);
    padding: 12px 22px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15px; letter-spacing: .01em; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 10px var(--ok); }
  .dot.off { background: var(--bad); box-shadow: none; }
  .toolbar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .seg { display: flex; background: #121722; border: 1px solid var(--line); border-radius: 999px; padding: 3px; gap: 2px; }
  .seg button {
    border: 0; background: transparent; color: var(--muted); font-size: 12px;
    padding: 5px 11px; border-radius: 999px; cursor: pointer; transition: .15s;
  }
  .seg button.active { background: #263149; color: var(--ink); font-weight: 600; }
  .seg button.active.agy { background: rgba(52,211,153,.2); color: var(--agy); }
  .seg button.active.codex { background: rgba(245,158,11,.2); color: var(--codex); }
  .pill { font-size: 11.5px; background: #121722; border: 1px solid var(--line); padding: 4px 10px; border-radius: 999px; color: var(--muted); }
  .pill b { color: var(--ink); }

  main { max-width: 1380px; margin: 16px auto 52px; padding: 0 18px; display: flex; flex-direction: column; gap: 16px; }
  .launch {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px;
  }
  .launch input {
    flex: 1; min-width: 240px; background: #0c0f16; border: 1px solid var(--line); color: var(--ink);
    border-radius: 9px; padding: 9px 12px; font-size: 13px; outline: none;
  }
  .launch input:focus { border-color: var(--accent); }
  .btn {
    border: 1px solid var(--line); border-radius: 9px; padding: 8px 14px; font-size: 12.5px;
    font-weight: 600; cursor: pointer; transition: .15s; color: var(--ink); background: #1a2130;
  }
  .btn:hover { filter: brightness(1.12); }
  .btn.primary { background: linear-gradient(135deg, #6366f1, #34d399); color: #081016; border: 0; }
  .btn.demo { background: rgba(96,165,250,0.16); border-color: rgba(96,165,250,0.45); color: #93c5fd; }
  .toast { font-size: 12px; color: var(--ok); }

  .stage {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px;
  }
  .role-card {
    background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
    padding: 13px; display: flex; flex-direction: column; gap: 9px; position: relative;
    transition: border-color .2s, box-shadow .2s, transform .2s;
  }
  .role-card.thinking {
    border-color: var(--rc, #818cf8);
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--rc, #818cf8) 55%, transparent), 0 0 22px color-mix(in srgb, var(--rc, #818cf8) 22%, transparent);
    animation: pulseCard 1.8s ease-in-out infinite;
  }
  .role-card.acting {
    border-color: var(--warn);
    box-shadow: 0 0 18px rgba(245,158,11,.18);
  }
  .role-card.error { border-color: var(--bad); }
  .role-card.done { border-color: rgba(56,211,153,.38); }
  @keyframes pulseCard { 0%,100%{transform:translateY(0)} 50%{transform:translateY(-2px)} }

  .rc-head { display: flex; align-items: center; gap: 10px; }
  .rc-icon {
    width: 38px; height: 38px; border-radius: 11px; flex-shrink: 0;
    display: grid; place-items: center;
    background: color-mix(in srgb, var(--rc, #818cf8) 18%, #0d111a);
    border: 1px solid color-mix(in srgb, var(--rc, #818cf8) 45%, transparent);
    color: var(--rc, #818cf8);
  }
  .rc-icon svg { width: 20px; height: 20px; stroke: currentColor; fill: none; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; }
  .rc-title { flex: 1; min-width: 0; }
  .rc-title .name { font-weight: 700; font-size: 14px; display: flex; align-items: center; gap: 6px; }
  .rc-title .sub { font-size: 11px; color: var(--muted); font-family: ui-monospace, Consolas, monospace; }
  .status-badge {
    font-size: 10.5px; padding: 2px 8px; border-radius: 999px; font-weight: 600;
    background: #1b2232; color: var(--muted); border: 1px solid var(--line); white-space: nowrap;
  }
  .status-badge.thinking { color: #c4b5fd; background: rgba(129,140,248,.18); border-color: rgba(129,140,248,.45); }
  .status-badge.acting { color: #fcd34d; background: rgba(245,158,11,.16); border-color: rgba(245,158,11,.42); }
  .status-badge.done { color: var(--ok); background: rgba(56,211,153,.14); border-color: rgba(56,211,153,.38); }
  .status-badge.error { color: var(--bad); background: rgba(248,113,113,.16); border-color: rgba(248,113,113,.42); }

  .slot-row { display: flex; align-items: center; gap: 6px; font-size: 11px; color: var(--muted); }
  .slot-row select {
    flex: 1; background: #0c0f16; color: var(--ink); border: 1px solid var(--line);
    border-radius: 7px; padding: 4px 7px; font-size: 11.5px;
  }
  .stream-box {
    background: #0a0d13; border: 1px solid #1b2230; border-radius: 9px;
    padding: 8px 9px; font-family: ui-monospace, Consolas, monospace; font-size: 11px;
    min-height: 112px; max-height: 155px; overflow-y: auto; display: flex; flex-direction: column; gap: 5px;
  }
  .s-line { color: #cbd5e1; word-break: break-word; line-height: 1.38; }
  .s-line.thinking { color: #c4b5fd; }
  .s-line.tool { color: #93c5fd; }
  .s-line.file_change { color: #6ee7b7; }
  .s-line.failover { color: #fdba74; font-weight: 600; }
  .s-line.verdict { color: #7dd3fc; font-weight: 600; }
  .s-line.done { color: var(--ok); }
  .s-line.error { color: var(--bad); }
  .s-empty { color: #526079; font-style: italic; }

  .bar-wrap { display: flex; flex-direction: column; gap: 3px; font-size: 10.5px; color: var(--muted); }
  .bar-bg { height: 5px; background: #1a2130; border-radius: 999px; overflow: hidden; }
  .bar-fg { height: 100%; background: linear-gradient(90deg, var(--rc, #818cf8), #34d399); transition: width .25s; }

  .bottom { display: grid; grid-template-columns: 1.2fr 0.8fr; gap: 14px; }
  @media (max-width: 960px) { .bottom { grid-template-columns: 1fr; } }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 14px; }
  .card h2 { margin: 0 0 10px; font-size: 12px; text-transform: uppercase; letter-spacing: .07em; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
  .node { border: 1px solid #1e2636; background: #0c1018; border-radius: 8px; padding: 8px 10px; margin-bottom: 7px; font-size: 12.5px; }
  .node:last-child { margin-bottom: 0; }
  .node.blocker { border-color: rgba(248,113,113,.5); background: rgba(248,113,113,.07); }
  .node.superseded { opacity: .52; }
  .n-meta { display: flex; gap: 6px; flex-wrap: wrap; font-size: 11px; color: var(--muted); margin-bottom: 3px; }
  .tag { font-family: ui-monospace, Consolas, monospace; font-size: 10.5px; padding: 1px 6px; border-radius: 4px; background: #1a2232; color: #cbd5e1; }
  .tag.ok { color: var(--ok); } .tag.bad { color: var(--bad); } .tag.agy { color: var(--agy); } .tag.codex { color: var(--codex); } .tag.shell { color: var(--shell); }
  .toggle { background: #1b2232; color: var(--ink); border: 1px solid var(--line); border-radius: 6px; padding: 3px 8px; font-size: 11px; cursor: pointer; }
  .empty { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span id="conn-dot" class="dot"></span>
    <span>Synapse Mission Control</span>
    <span class="pill" id="stat-head">HEAD <b>0</b></span>
    <span class="pill" id="stat-nodes">真相 <b>0</b></span>
    <span class="pill" id="stat-blockers">阻断 <b>0</b></span>
  </div>
  <div class="toolbar">
    <div class="seg" id="pb-tabs"></div>
    <div class="seg" id="eng-presets">
      <button data-eng="auto">自由混编</button>
      <button data-eng="agy">全 AGY</button>
      <button data-eng="codex">全 Codex</button>
    </div>
  </div>
</header>
<main>
  <section class="launch">
    <input id="goal-input" placeholder="输入任务目标（例如：设计并实现滑动窗口限流器，附单测与反驳审查）" value="设计一份轻量的 AI 协作方案并完成反驳核验">
    <button class="btn demo" id="demo-btn">▶ 模拟演练 (0 Token)</button>
    <button class="btn primary" id="run-btn">⚡ 启动真实 Swarm</button>
    <span class="toast" id="toast"></span>
  </section>

  <section class="stage" id="role-stage"></section>

  <section class="bottom">
    <div class="card">
      <h2><span>共享大脑 · Active Truth</span><button class="toggle" id="hist-btn">显示已覆写历史</button></h2>
      <div id="nodes"></div>
    </div>
    <div style="display:flex;flex-direction:column;gap:14px;">
      <div class="card"><h2><span>红队阻断门禁 · Blocker Gate</span></h2><div id="blockers"></div></div>
      <div class="card"><h2><span>Swarm 任务记录 · Missions</span></h2><div id="missions"></div></div>
    </div>
  </section>
</main>
<script>
const ICONS = {
  compass: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><polygon points="16.2 7.8 14 14 7.8 16.2 10 10 16.2 7.8"/></svg>',
  radar: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><path d="M12 12l5-5"/></svg>',
  layers: '<svg viewBox="0 0 24 24"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 12 12 17 22 12"/><polyline points="2 17 12 22 22 17"/></svg>',
  layout: '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg>',
  cpu: '<svg viewBox="0 0 24 24"><rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v4M15 1v4M9 19v4M15 19v4M1 9h4M1 15h4M19 9h4M19 15h4"/></svg>',
  wrench: '<svg viewBox="0 0 24 24"><path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.3 2.3-2-2z"/></svg>',
  feather: '<svg viewBox="0 0 24 24"><path d="M20.24 12.24a6 6 0 0 0-8.49-8.49L5 10.5V19h8.5z"/><line x1="16" y1="8" x2="2" y2="22"/><line x1="17.5" y1="15" x2="9" y2="15"/></svg>',
  shield: '<svg viewBox="0 0 24 24"><path d="M12 2l8 4v6c0 5-3.5 9-8 10-4.5-1-8-5-8-10V6l8-4z"/><polyline points="9 12 11 14 15 10"/></svg>',
  spark: '<svg viewBox="0 0 24 24"><path d="M12 2l2.2 6.8L21 11l-6.8 2.2L12 20l-2.2-6.8L3 11l6.8-2.2z"/></svg>',
  crosshair: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><line x1="22" y1="12" x2="18" y2="12"/><line x1="6" y1="12" x2="2" y2="12"/><line x1="12" y1="6" x2="12" y2="2"/><line x1="12" y1="22" x2="12" y2="18"/></svg>',
};
const KIND_ICON = { thinking: '💭', tool: '⚙', file_change: '📄', output: '✍', verdict: '🛡', failover: '⚡', done: '✓', error: '✕', start: '▶', session: '🔗' };
const STATUS_LABEL = { idle: '待命', thinking: '思考中…', acting: '执行中…', done: '已完成', error: '异常' };
const esc = s => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');

let state = null;
let showHist = false;

function flash(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 3000);
}

async function postJson(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return r.json();
}

document.getElementById('hist-btn').onclick = () => {
  showHist = !showHist;
  document.getElementById('hist-btn').textContent = showHist ? '仅看当前真相' : '显示已覆写历史';
  if (state) render(state);
};

document.getElementById('demo-btn').onclick = async () => {
  const goal = document.getElementById('goal-input').value.trim() || '模拟演练：多角色 Swarm 实时协作';
  const res = await postJson('/api/demo', { goal });
  flash(res.status === 'started' ? '模拟演练已启动…' : (res.error || '启动失败'));
};

document.getElementById('run-btn').onclick = async () => {
  const goal = document.getElementById('goal-input').value.trim();
  if (!goal) return flash('请先输入任务目标');
  const res = await postJson('/api/run', { goal });
  flash(res.status === 'started' ? '真实 Swarm 任务已派发！' : (res.error || '启动失败'));
};

document.getElementById('eng-presets').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-eng]');
  if (!btn) return;
  const eng = btn.dataset.eng;
  await postJson('/api/bindings', { all_engine: eng === 'auto' ? null : eng, bindings: {} });
  flash(eng === 'auto' ? '已切回自由混编' : `已切换全员 → ${eng.toUpperCase()}`);
});

document.getElementById('pb-tabs').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-pb]');
  if (!btn) return;
  await postJson('/api/bindings', { active_playbook: btn.dataset.pb });
  flash('已切换剧本：' + btn.textContent);
});

document.getElementById('role-stage').addEventListener('change', async e => {
  const sel = e.target.closest('select[data-role]');
  if (!sel || !state) return;
  const role = sel.dataset.role;
  const val = sel.value;
  const next = Object.assign({}, (state.roster.saved.bindings || {}));
  if (val === 'auto') delete next[role];
  else next[role] = val;
  await postJson('/api/bindings', { bindings: next });
  flash(`${role} 已绑定 → ${val}`);
});

function effectiveSpec(roleName, roster) {
  const saved = roster.saved || {};
  const meta = roster.roles[roleName];
  if (meta.default_slot.engine === 'shell') return 'shell';
  if ((saved.bindings || {})[roleName]) return saved.bindings[roleName];
  if (saved.all_engine) return `${saved.all_engine}:default:${meta.default_slot.effort}`;
  return meta.default_slot.spec;
}

function render(s) {
  state = s;
  const roster = s.roster || { saved: { active_playbook: 'code-delivery', bindings: {} }, roles: {}, playbooks: {}, presets: [] };
  const saved = roster.saved || {};
  const pbKey = saved.active_playbook || 'code-delivery';
  const pb = roster.playbooks[pbKey] || { roles: [] };

  const activeCnt = (s.status_counts || {}).active || 0;
  document.getElementById('stat-head').innerHTML = `HEAD <b>${s.head_seq}</b>`;
  document.getElementById('stat-nodes').innerHTML = `真相 <b>${activeCnt}</b>`;
  document.getElementById('stat-blockers').innerHTML = `阻断 <b style="color:${s.blockers.length ? 'var(--bad)' : 'var(--ok)'}">${s.blockers.length}</b>`;

  document.getElementById('pb-tabs').innerHTML = Object.entries(roster.playbooks).map(([k, v]) =>
    `<button data-pb="${esc(k)}" class="${k === pbKey ? 'active' : ''}">${esc(v.label)}</button>`
  ).join('');

  document.querySelectorAll('#eng-presets button').forEach(b => {
    const e = b.dataset.eng;
    const isAct = (e === 'auto' && !saved.all_engine) || saved.all_engine === e;
    b.className = isAct ? `active ${e}` : '';
  });

  const streamByRole = {};
  for (const ev of (s.stream || [])) {
    const key = ev.role === 'critic' ? 'red_team' : ev.role;
    (streamByRole[key] = streamByRole[key] || []).push(ev);
  }
  const cursorByRole = {};
  for (const c of (s.cursors || [])) {
    const rk = c.role === 'critic' ? 'red_team' : c.role;
    if (!cursorByRole[rk] || c.last_seq > cursorByRole[rk].last_seq) cursorByRole[rk] = c;
  }

  document.getElementById('role-stage').innerHTML = (pb.roles || []).map(rn => {
    const meta = roster.roles[rn];
    if (!meta) return '';
    const events = (streamByRole[rn] || []).slice(-10);
    const latest = events[events.length - 1];
    const st = latest ? latest.status : 'idle';
    const cur = cursorByRole[rn];
    const seqVal = cur ? cur.last_seq : 0;
    const pct = s.head_seq ? Math.min(100, Math.round((seqVal / s.head_seq) * 100)) : 0;
    const eff = effectiveSpec(rn, roster);
    const slotUi = meta.default_slot.engine === 'shell'
      ? `<span class="tag shell">确定性 Shell · 0 Token</span>`
      : `<select data-role="${esc(rn)}">
           <option value="auto">默认 / 跟随全局</option>
           ${(roster.presets || []).map(p => `<option value="${esc(p.spec)}" ${eff === p.spec ? 'selected' : ''}>${esc(p.label)}</option>`).join('')}
         </select>`;
    const evHtml = events.length
      ? events.map(ev => `<div class="s-line ${esc(ev.kind)}">${KIND_ICON[ev.kind] || '•'} ${esc(ev.text)}</div>`).join('')
      : `<div class="s-empty">等待任务唤醒…（点上方“模拟演练”看实时思考流）</div>`;
    return `<article class="role-card ${esc(st)}" style="--rc:${esc(meta.color)}">
      <div class="rc-head">
        <div class="rc-icon">${ICONS[meta.icon] || ICONS.cpu}</div>
        <div class="rc-title">
          <div class="name">${esc(meta.label)}</div>
          <div class="sub">${esc(meta.name)} · ${esc(meta.phase)}${meta.writable ? ' · rw' : ' · ro'}</div>
        </div>
        <span class="status-badge ${esc(st)}">${esc(STATUS_LABEL[st] || st)}</span>
      </div>
      <div class="slot-row"><span>Model:</span>${slotUi}</div>
      <div class="stream-box">${evHtml}</div>
      <div class="bar-wrap">
        <div style="display:flex;justify-content:space-between;"><span>游标水位</span><span>${seqVal}/${s.head_seq}</span></div>
        <div class="bar-bg"><div class="bar-fg" style="width:${pct}%"></div></div>
      </div>
    </article>`;
  }).join('');

  const list = showHist ? s.recent_nodes.concat(s.superseded_nodes) : s.recent_nodes;
  document.getElementById('nodes').innerHTML = list.length ? list.slice(0, 18).map(n =>
    `<div class="node ${n.status === 'superseded' ? 'superseded' : ''}">
      <div class="n-meta">
        <span class="tag">${esc(n.id)}</span>
        <span class="tag">${esc(n.kind)}</span>
        <span class="tag ${esc(n.author_engine)}">${esc(n.author_engine)}/${esc(n.author_role)}</span>
        <span>${esc(n.topic)}</span>
        ${n.superseded_by ? `<span class="tag bad">→ ${esc(n.superseded_by)}</span>` : ''}
      </div>
      <div>${esc(n.summary)}</div>
    </div>`
  ).join('') : '<div class="empty">暂无状态节点</div>';

  document.getElementById('blockers').innerHTML = s.blockers.length ? s.blockers.map(b =>
    `<div class="node blocker">
      <div class="n-meta"><span class="tag bad">${esc(b.id)} BLOCKER</span><span>target: ${esc(b.payload.target_id)}</span></div>
      <div>${esc(b.summary)}</div>
    </div>`
  ).join('') : '<div class="empty" style="color:var(--ok);">✓ 当前无未解决阻断项</div>';

  document.getElementById('missions').innerHTML = s.missions.length ? s.missions.slice(0, 6).map(m =>
    `<div class="node">
      <div class="n-meta">
        <span class="tag">${esc(m.id)}</span>
        <span class="tag ${m.state === 'converged' ? 'ok' : (m.state === 'running' ? 'codex' : 'bad')}">${esc(m.state)}</span>
        <span>r${m.round}/${m.max_rounds}</span>
      </div>
      <div>${esc(m.goal)}</div>
      <div class="n-meta" style="margin-top:4px;">${esc(m.summary || '')}</div>
    </div>`
  ).join('') : '<div class="empty">暂无任务记录</div>';
}

const es = new EventSource('/api/events');
es.onopen = () => document.getElementById('conn-dot').classList.remove('off');
es.onerror = () => document.getElementById('conn-dot').classList.add('off');
es.onmessage = ev => { try { render(JSON.parse(ev.data)); } catch {} };
</script>
</body>
</html>
"""


def _build_demo_runner(cortex: Cortex) -> MockEngine:
    """Fast 0-token animated simulation showing live thinking, tool calls, and convergence."""
    state = {"challenge_id": None}

    def handler(call: dict) -> EngineResult:
        role = call["role"]
        eng = call["engine"]
        cb = call.get("on_event")
        rnd = call["round_num"]

        def step(kind: str, status: str, text: str, delay: float = 0.22):
            if cb:
                cb({"kind": kind, "status": status, "text": text})
            time.sleep(delay)

        if role in ("pm", "scout", "architect"):
            step("thinking", "thinking", f"Analyzing mission scope & constraints for {role}...")
            step("tool", "acting", "Inspecting active cortex contracts & workspace pointers...")
            kind = "finding" if role == "scout" else ("decision" if role == "pm" else "contract")
            return EngineResult(
                engine=eng, session_id=f"demo-{role}", exit_code=0, duration_sec=0.45,
                prompt_chars=len(call["prompt"]), reply_chars=120,
                reply=json.dumps({
                    "summary": f"{role} locked concise baseline",
                    "verify_cmd": "echo demo-ok" if role == "architect" else None,
                    "commits": [{"kind": kind, "topic": f"demo-{role}", "summary": f"Demo {role} output committed"}],
                }, ensure_ascii=False),
            )

        if role in ("frontend", "backend", "builder", "creator"):
            step("thinking", "thinking", "Reading unread Cortex delta and drafting minimal solution...")
            step("file_change", "acting", f"Updated demo_{role}.md / module", 0.28)
            return EngineResult(
                engine=eng, session_id=f"demo-{role}", exit_code=0, duration_sec=0.5,
                prompt_chars=len(call["prompt"]), reply_chars=110,
                reply=json.dumps({
                    "summary": f"{role} delivered draft (round {rnd})",
                    "commits": [{"kind": "artifact", "topic": f"demo-{role}-r{rnd}", "summary": f"{role} completed round {rnd} draft"}],
                }, ensure_ascii=False),
            )

        if role == "tester":
            time.sleep(0.2)
            return EngineResult(
                engine="shell", session_id=None, exit_code=0, duration_sec=0.1,
                prompt_chars=12, reply_chars=8, reply="DEMO PASS",
            )

        # Review roles: creative_reviewer / red_team / critic
        step("thinking", "thinking", "Challenging assumptions, checking edge cases & clarity...")
        step("tool", "acting", "Auditing workspace diff against active contracts...", 0.25)
        if rnd == 1 and role in ("red_team", "critic"):
            return EngineResult(
                engine=eng, session_id=f"demo-{role}", exit_code=0, duration_sec=0.4,
                prompt_chars=len(call["prompt"]), reply_chars=120,
                reply=json.dumps({
                    "summary": "Review complete — crisp & verified with 1 minor polish note",
                    "challenges": [{
                        "target_id": "demo", "severity": "warning",
                        "claim": "Non-blocking polish: trim extra phrasing in section 2.",
                        "minimal_fix": "Tighten wording by 1 sentence.",
                    }],
                    "resolutions": [],
                }, ensure_ascii=False),
            )
        return EngineResult(
            engine=eng, session_id=f"demo-{role}", exit_code=0, duration_sec=0.35,
            prompt_chars=len(call["prompt"]), reply_chars=90,
            reply=json.dumps({
                "summary": f"{role} approved — sharp, clean, zero blockers",
                "challenges": [],
                "resolutions": [],
            }, ensure_ascii=False),
        )

    return MockEngine(handler)


def make_radar_server(workdir: Path | str, host: str = "127.0.0.1", port: int = 18890) -> ThreadingHTTPServer:
    wd = Path(workdir).resolve()
    cortex = Cortex(wd)

    def _full_state() -> dict:
        snap = cortex.snapshot(recent_limit=30, include_superseded=False)
        snap["roster"] = roster_catalog(wd)
        return snap

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 262144)).decode("utf-8", errors="replace")
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {}
            except ValueError:
                return {}

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                body = RADAR_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/state":
                self._send_json(200, _full_state())
                return

            if path == "/api/roster":
                self._send_json(200, roster_catalog(wd))
                return

            if path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                last_sig = ""
                try:
                    while True:
                        snap = _full_state()
                        saved = snap["roster"]["saved"]
                        sig = (
                            f"{snap['head_seq']}:{snap['latest_stream_id']}:{len(snap['blockers'])}:"
                            f"{len(snap['cursors'])}:{len(snap['missions'])}:"
                            f"{snap['missions'][0]['state'] if snap['missions'] else ''}:"
                            f"{saved.get('active_playbook')}:{saved.get('all_engine')}:"
                            f"{json.dumps(saved.get('bindings', {}), sort_keys=True)}"
                        )
                        if sig != last_sig:
                            last_sig = sig
                            payload = f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
                            self.wfile.write(payload.encode("utf-8"))
                            self.wfile.flush()
                        time.sleep(0.25)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            path = urlparse(self.path).path
            body = self._read_json_body()

            if path == "/api/bindings":
                try:
                    save_roster(wd, body)
                    self._send_json(200, roster_catalog(wd))
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/demo":
                goal = str(body.get("goal") or "模拟演练：多角色 Swarm 实时协作").strip()
                saved = load_roster(wd)
                pb = body.get("playbook") or saved.get("active_playbook") or "code-delivery"

                def _run_demo():
                    orch = SwarmOrchestrator(cortex, engine_runner=_build_demo_runner(cortex))
                    orch.run_mission(goal, playbook=pb, max_rounds=1, use_worktrees=False)

                Thread(target=_run_demo, daemon=True).start()
                self._send_json(202, {"status": "started", "mode": "demo", "playbook": pb})
                return

            if path == "/api/run":
                goal = str(body.get("goal") or "").strip()
                if not goal:
                    self._send_json(400, {"error": "goal is required"})
                    return
                saved = load_roster(wd)
                pb = body.get("playbook") or saved.get("active_playbook") or "code-delivery"
                if pb not in PLAYBOOKS:
                    self._send_json(400, {"error": f"unknown playbook: {pb}"})
                    return

                def _run_real():
                    orch = SwarmOrchestrator(cortex)
                    orch.run_mission(
                        goal,
                        playbook=pb,
                        all_engine=body.get("all_engine"),
                        bindings=body.get("bindings"),
                        verify_cmd=body.get("verify_cmd"),
                        max_rounds=int(body.get("max_rounds", 2)),
                    )

                Thread(target=_run_real, daemon=True).start()
                self._send_json(202, {"status": "started", "mode": "live", "playbook": pb})
                return

            self._send_json(404, {"error": "not found"})

    return ThreadingHTTPServer((host, port), Handler)


def serve_radar(workdir: Path | str, port: int = 18890) -> None:
    server = make_radar_server(workdir, port=port)
    print(
        f"Synapse Mission Control serving on http://127.0.0.1:{server.server_address[1]} "
        f"(workdir={Path(workdir).resolve()})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
