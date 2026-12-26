"""The control plane: a page for the things the dashboard cannot do.

The dashboard is observability. This is the other half: create a team and see its
key once, list teams and change a budget, list and register prompt versions, and
start an eval and watch it finish.

It is a page, not a second security model. Every call it makes goes to the same
endpoints a curl would, so the admin gate and the team key apply exactly as they
do everywhere else: the page itself is inert HTML with no data in it, and
everything it shows arrives from a gated request carrying the key the operator
types in. A wrong or missing key is the server's 401, shown as it comes back.
"""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse

from .dashboard import hooks_on

PAGE = """<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tomato AI Gateway - control</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0d0f13; --panel: #151920; --panel-2: #1b2029; --line: #262c37;
    --text: #e8ecf2; --muted: #98a2b3; --accent: #e2563c; --accent-soft: rgba(226,86,60,.14);
    --good: #3fb950; --warn: #d29922; --bad: #f85149; --radius: 14px;
  }
  html[data-theme="light"] {
    color-scheme: light;
    --bg: #f6f7f9; --panel: #ffffff; --panel-2: #f0f2f5; --line: #e3e6eb;
    --text: #14181f; --muted: #5b6472; --accent: #c2402a; --accent-soft: rgba(194,64,42,.1);
    --good: #1a7f37; --warn: #8a6100; --bad: #b3261e;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  a { color: var(--accent); text-decoration: none; } a:hover { text-decoration: underline; }
  .wrap { max-width: 980px; margin: 0 auto; padding: 22px 20px 60px; }
  header.top { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
               padding-bottom: 18px; border-bottom: 1px solid var(--line); margin-bottom: 22px; }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 650; }
  .dot { width: 12px; height: 12px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 0 4px var(--accent-soft); }
  .spacer { flex: 1; }
  .ghost { background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: 9px;
           padding: 6px 11px; font: inherit; font-size: 13px; cursor: pointer; }
  .ghost:hover { background: var(--panel-2); }
  section.panel { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius);
                  padding: 18px 20px; margin-bottom: 18px; }
  section.panel h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted);
                     margin: 0 0 14px; font-weight: 650; }
  label { display: block; font-size: 12px; color: var(--muted); text-transform: uppercase;
          letter-spacing: .06em; margin: 0 0 4px; }
  input, select, textarea {
    width: 100%; background: var(--panel-2); color: var(--text); border: 1px solid var(--line);
    border-radius: 9px; padding: 9px 11px; font: inherit; font-size: 14px;
  }
  textarea { min-height: 74px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; }
  .row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .row3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .field { margin-bottom: 12px; }
  button.primary { background: var(--accent); color: #fff; border: 0; border-radius: 9px;
                   padding: 10px 16px; font: inherit; font-weight: 600; cursor: pointer; }
  button.primary:hover { filter: brightness(1.06); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: 8px 10px; border-bottom: 1px solid var(--line); }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
  .scroll { overflow-x: auto; }
  .muted { color: var(--muted); }
  .err { color: var(--bad); }
  .ok { color: var(--good); }
  .chip { font-size: 10px; text-transform: uppercase; letter-spacing: .06em; padding: 1px 7px;
          border-radius: 999px; border: 1px solid var(--line); color: var(--muted); }
  .chip.on { color: var(--good); border-color: var(--good); }
  .chip.off { color: var(--bad); border-color: var(--bad); }
  .key { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px;
         background: var(--panel-2); border: 1px dashed var(--accent); border-radius: 9px;
         padding: 10px 12px; margin-top: 10px; word-break: break-all; }
  .note { font-size: 12px; color: var(--muted); margin-top: 8px; }
  .warnbox { border: 1px solid var(--warn); background: rgba(210,153,34,.12); border-radius: 9px;
             padding: 9px 12px; font-size: 13px; margin-top: 10px; }
  @media (max-width: 700px) { .row, .row3 { grid-template-columns: 1fr; } }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; animation: none !important; } }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <span class="brand"><span class="dot"></span>Tomato AI Gateway &middot; control</span>
    <span class="spacer"></span>
    <button class="ghost" id="theme" type="button">light</button>
    <a class="ghost" href="/api/eval/dashboard">dashboard</a>
    <a class="ghost" href="/">landing</a>
  </header>

  <section class="panel">
    <h2>Keys</h2>
    <div class="row">
      <div class="field">
        <label for="admin">admin key</label>
        <input id="admin" type="password" autocomplete="off" placeholder="X-Admin-Key">
        <div class="note">Kept in this tab only. Every call below carries it; the server decides.</div>
      </div>
      <div class="field">
        <label for="team">team key</label>
        <input id="team" type="password" autocomplete="off" placeholder="tm-...">
        <div class="note">Needed for prompts and evals: those belong to a team.</div>
      </div>
    </div>
  </section>

  <section class="panel">
    <h2>Teams</h2>
    <div class="row3">
      <div class="field"><label for="rpm">rpm</label><input id="rpm" value="60"></div>
      <div class="field"><label for="budget">budget, INR</label><input id="budget" value="100"></div>
      <div class="field"><label for="policy">policy</label>
        <select id="policy"><option>cheapest</option><option>fastest</option><option>best_quality</option></select>
      </div>
    </div>
    <button class="primary" id="createTeam">Create team</button>
    <div id="newKey"></div>
    <div class="scroll" style="margin-top:14px">
      <table>
        <thead><tr><th>team</th><th>policy</th><th>rpm</th><th>budget</th><th>spent</th><th></th></tr></thead>
        <tbody id="teams"><tr><td colspan="6" class="muted">enter the admin key and refresh</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel">
    <h2>Prompts</h2>
    <div class="row3">
      <div class="field"><label for="pname">name</label><input id="pname" placeholder="support-reply"></div>
      <div class="field"><label for="pver">version</label><input id="pver" placeholder="v1"></div>
      <div class="field"><label for="pcheck">check (JSON)</label>
        <input id="pcheck" value='{"type":"contains","value":""}'></div>
    </div>
    <div class="field"><label for="ptpl">template, with {input}</label>
      <textarea id="ptpl" placeholder="Answer in one sentence: {input}"></textarea></div>
    <button class="primary" id="register">Register version</button>
    <div class="scroll" style="margin-top:14px">
      <table>
        <thead><tr><th>prompt</th><th>versions</th><th>active</th></tr></thead>
        <tbody id="prompts"><tr><td colspan="3" class="muted">enter a team key and refresh</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel">
    <h2>Eval run</h2>
    <div class="row3">
      <div class="field"><label for="ename">prompt</label><input id="ename" placeholder="support-reply"></div>
      <div class="field"><label for="eversions">versions, comma separated</label><input id="eversions" value="v1,v2"></div>
      <div class="field"><label for="emodels">models, comma separated</label><input id="emodels" value="groq,gemini"></div>
    </div>
    <div class="field"><label for="ecases">cases (JSON array)</label>
      <textarea id="ecases">[{"input":"capital of France?","check":{"type":"contains","value":"paris"}}]</textarea></div>
    <button class="primary" id="runEval">Start run</button>
    <div id="runOut" class="note"></div>
  </section>

  <footer class="muted" style="font-size:12px">
    Every action here is the same request a curl would make: the admin key gates
    it, the team key scopes it, and the answer is the server's, not this page's.
  </footer>
</div>
<script>
(function () {
  var admin = document.getElementById('admin');
  var team = document.getElementById('team');
  var root = document.documentElement;
  var theme = document.getElementById('theme');
  try { admin.value = sessionStorage.getItem('tomato-admin') || ''; } catch (e) {}
  try { team.value = sessionStorage.getItem('tomato-team') || ''; } catch (e) {}
  function remember() {
    try {
      sessionStorage.setItem('tomato-admin', admin.value);
      sessionStorage.setItem('tomato-team', team.value);
    } catch (e) {}
  }
  admin.addEventListener('change', remember);
  team.addEventListener('change', remember);

  var saved = new URLSearchParams(location.search).get('theme');
  if (saved === 'light' || saved === 'dark') { root.setAttribute('data-theme', saved); }
  function paint() { theme.textContent = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light'; }
  paint();
  theme.addEventListener('click', function () {
    root.setAttribute('data-theme', root.getAttribute('data-theme') === 'light' ? 'dark' : 'light');
    paint();
  });

  function esc(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function call(method, path, body, withTeam) {
    var headers = {'content-type': 'application/json'};
    if (admin.value) { headers['X-Admin-Key'] = admin.value; }
    if (withTeam && team.value) { headers['Authorization'] = 'Bearer ' + team.value; }
    return fetch(path, {method: method, headers: headers,
                        body: body === undefined ? undefined : JSON.stringify(body)})
      .then(function (r) { return r.text().then(function (t) {
        var parsed; try { parsed = JSON.parse(t); } catch (e) { parsed = t; }
        return {ok: r.ok, status: r.status, body: parsed};
      }); });
  }
  function say(node, text, good) {
    node.innerHTML = '<div class="' + (good ? 'ok' : 'err') + '">' + esc(text) + '</div>';
  }

  function loadTeams() {
    var tbody = document.getElementById('teams');
    if (!admin.value) { return; }
    call('GET', '/api/eval/teams').then(function (res) {
      if (!res.ok) { tbody.innerHTML = '<tr><td colspan="6" class="err">' + esc(res.status) + ' ' +
        esc((res.body && res.body.error && res.body.error.message) || 'refused') + '</td></tr>'; return; }
      tbody.innerHTML = (res.body.teams || []).map(function (t) {
        return '<tr><td>' + esc(t.id) + '</td><td>' + esc(t.policy) + '</td><td>' + t.rpm + '</td>' +
          '<td><input style="width:90px" id="b-' + esc(t.id) + '" value="' + t.budget_inr + '">' +
          '<button class="ghost" onclick="window.tomatoBudget(\\'' + esc(t.id) + '\\')">set</button></td>' +
          '<td>' + t.spent_inr + '</td><td></td></tr>';
      }).join('') || '<tr><td colspan="6" class="muted">no teams yet</td></tr>';
    });
  }

  function loadPrompts() {
    var tbody = document.getElementById('prompts');
    if (!team.value) { return; }
    call('GET', '/api/eval/prompts', undefined, true).then(function (res) {
      if (!res.ok) { tbody.innerHTML = '<tr><td colspan="3" class="err">' + esc(res.status) + '</td></tr>'; return; }
      var list = res.body.prompts || res.body || [];
      tbody.innerHTML = (list || []).map(function (p) {
        return '<tr><td>' + esc(p.name) + '</td><td>' + esc((p.versions || []).join(', ')) +
          '</td><td>' + esc(p.active || '-') + '</td></tr>';
      }).join('') || '<tr><td colspan="3" class="muted">no prompts yet</td></tr>';
    });
  }

  document.getElementById('createTeam').addEventListener('click', function () {
    var out = document.getElementById('newKey');
    out.innerHTML = '';
    call('POST', '/api/eval/team', {rpm: Number(document.getElementById('rpm').value),
                                    budget_inr: Number(document.getElementById('budget').value),
                                    policy: document.getElementById('policy').value})
      .then(function (res) {
        if (!res.ok) { say(out, res.status + ' ' + ((res.body.error || {}).message || 'refused'), false); return; }
        out.innerHTML = '<div class="key">' + esc(res.body.api_key) + '</div>' +
          '<div class="warnbox">This is the only time the key is shown. It is stored hashed, so nobody, ' +
          'including this page, can show it again.</div>';
        loadTeams();
      });
  });

  window.tomatoBudget = function (id) {
    var value = Number(document.getElementById('b-' + id).value);
    var out = document.getElementById('newKey');
    call('POST', '/api/eval/teams/' + id + '/budget', {budget_inr: value}).then(function (res) {
      if (!res.ok) { say(out, res.status + ' ' + ((res.body.error || {}).message || 'refused'), false); return; }
      say(out, 'budget for ' + res.body.id + ' is now ' + res.body.budget_inr + ' INR', true);
      loadTeams();
    });
  };

  document.getElementById('register').addEventListener('click', function () {
    var out = document.getElementById('newKey');
    var check; try { check = JSON.parse(document.getElementById('pcheck').value); } catch (e) { check = null; }
    call('POST', '/api/eval/prompts', {name: document.getElementById('pname').value,
                                       version: document.getElementById('pver').value,
                                       template: document.getElementById('ptpl').value}, true)
      .then(function (res) {
        if (!res.ok) { say(out, res.status + ' ' + ((res.body.error || {}).message || 'refused'), false); return; }
        say(out, 'registered ' + (res.body.name || '') + ' ' + (res.body.version || ''), true);
        loadPrompts();
      });
  });

  document.getElementById('runEval').addEventListener('click', function () {
    var out = document.getElementById('runOut');
    var cases; try { cases = JSON.parse(document.getElementById('ecases').value); } catch (e) { cases = []; }
    var versions = document.getElementById('eversions').value.split(',').map(function (s) { return s.trim(); })
      .filter(Boolean);
    var models = document.getElementById('emodels').value.split(',').map(function (s) { return s.trim(); })
      .filter(Boolean);
    call('POST', '/api/eval/run', {prompt: document.getElementById('ename').value,
                                   versions: versions, models: models, cases: cases}, true)
      .then(function (res) {
        if (!res.ok) { say(out, res.status + ' ' + ((res.body.error || {}).message || 'refused'), false); return; }
        out.innerHTML = '<div class="ok">queued ' + esc(res.body.run_id) + '</div>';
        var runId = res.body.run_id;
        var timer = setInterval(function () {
          call('GET', '/api/eval/run/' + runId, undefined, true).then(function (r) {
            var b = r.body || {};
            out.innerHTML = '<div class="' + (b.status === 'failed' ? 'err' : (b.status === 'done' ? 'ok' : 'muted')) +
              '">' + esc(b.status) + (b.winner ? ' &middot; winner ' + esc(b.winner) : '') +
              (b.error ? ' &middot; ' + esc(b.error) : '') + '</div>' +
              (b.status === 'done' ? '<div class="muted">' + esc(JSON.stringify(b.totals || {})) + '</div>' : '');
            if (b.status === 'done' || b.status === 'failed') { clearInterval(timer); }
          });
        }, 1000);
      });
  });

  admin.addEventListener('change', loadTeams);
  team.addEventListener('change', loadPrompts);
  loadTeams();
  loadPrompts();
})();
</script>
</body>
</html>
"""


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/eval/control", response_class=HTMLResponse)
    async def control():
        """The page itself is inert HTML: it holds no data and needs no key.

        Everything it shows comes from a gated request carrying the key the
        operator types in, so opening this page grants nothing.
        """
        if not hooks_on():
            return JSONResponse({"error": {"message": "Not found", "type": "not_found",
                                           "code": "not_found"}}, 404)
        return HTMLResponse(PAGE)

    return router
