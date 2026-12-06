// PrintHub-Demo: beantwortet alle /api/-Aufrufe im Browser aus aufgenommenen Beispieldaten (fixtures.js).
// Nichts wird gespeichert – nach dem Neuladen ist alles wieder wie vorher.
(() => {
  const D = window.PH_DEMO || {fix: {}, scans: []};
  const BASE = new URL(document.baseURI).pathname;            // z. B. /printhub/
  const t0 = Date.now();
  const mem = {settings: null, scan: 0, ace: null};   // ace: Trocknen in der Demo (gestartet/gestoppt)
  const realFetch = window.fetch.bind(window);

  // URL → "/api/…?query" (ohne Basis-Pfad und Zeitstempel)
  function norm(u) {
    const url = new URL(u, document.baseURI);
    let p = url.pathname;
    if (p.startsWith(BASE)) p = "/" + p.slice(BASE.length);
    const q = [...url.searchParams].filter(([k]) => k !== "t" && k !== "_").map(([k, v]) => `${k}=${v}`).join("&");
    return {path: p, full: p + (q ? "?" + q : "")};
  }
  function lookup(full, path) {
    const F = D.fix;
    if (F["GET " + full]) return F["GET " + full];
    if (F["GET " + path]) return F["GET " + path];
    const k = Object.keys(F).find(k => k.startsWith("GET " + path + "?"));
    return k ? F[k] : null;
  }
  const json = (o, status = 200) => new Response(JSON.stringify(o), {status, headers: {"Content-Type": "application/json"}});
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // laufender Druck schreitet in der Demo langsam voran
  function liveState(s) {
    s = JSON.parse(JSON.stringify(s));
    s.printers = (s.printers || []).filter(p => p.id === "a1" || p.id === "u1");   // Übersicht der Demo: A1 + Snapmaker U1
    const min = (Date.now() - t0) / 60000;
    for (const p of s.printers || []) {
      if (!p.printing) continue;
      const add = Math.min(30, min * 1.5);
      p.progress = Math.min(99, Math.round((p.progress || 0) + add));
      if (p.remaining_min != null) p.remaining_min = Math.max(1, Math.round(p.remaining_min - add * 1.9));
      if (p.layer && p.total_layers) p.layer = Math.min(p.total_layers - 1, Math.round(p.total_layers * p.progress / 100));
    }
    for (const p of s.printers || []) if (p.ace) aceLive(p);
    return s;
  }

  // ACE-Trocknen: Restzeit läuft mit, Temperatur steigt nach dem Start, Auto-Aus ist währenddessen gesperrt
  function aceLive(p) {
    const a = p.ace, m = mem.ace;
    if (m && !m.drying) {
      Object.assign(a, {drying: false, then: null, remaining_min: null, total_min: null, target: null, last: m.last,
        temp: Math.max(24, Math.round(m.from - (Date.now() - m.at) / 20000)), humidity: m.hum});
    } else if (m) {
      const min = (Date.now() - m.at) / 60000;
      Object.assign(a, {drying: true, material: m.material, target: m.temp, total_min: m.minutes, then: m.then,
        remaining_min: Math.max(1, Math.round(m.minutes - min)), temp: Math.min(m.temp, Math.round(26 + min * 12)),
        humidity: Math.max(9, Math.round(38 - min * 2))});
    } else if (a.drying) {
      a.remaining_min = Math.max(1, Math.round(a.remaining_min - (Date.now() - t0) / 60000));
    }
    if (p.power) { p.power.keep = a.drying ? "ACE trocknet" : null; }
  }
  function aceThen() {   // welcher Auftrag wartet aufs Trocknen
    if (!mem.ace) { const u = ((lookup("/api/state", "/api/state") || {}).printers || []).find(p => p.ace); return u && u.ace.drying ? u.ace.then : null; }
    return mem.ace.drying ? mem.ace.then : null;
  }
  function liveQueue(q) {
    q = JSON.parse(JSON.stringify(q));
    const th = aceThen();
    for (const it of q.items || []) {
      if (it.src !== "moonraker" || it.status !== "pending") continue;
      const was = it.after_dry, now = !!(th && String(th.id) === String(it.id));
      it.after_dry = now;
      if (now && !was) { it.waiting = "wartet aufs Trocknen (ACE)"; it.plan = {...(it.plan || {}), text: "startet nach dem Trocknen – Druckwächter: Licht, Plattenprüfung, Freigabe"}; }
      if (!now && was) { it.waiting = "Druckwächter prüft die Platte"; it.plan = {...(it.plan || {}), text: "startet jetzt – Druckwächter: Einschalten, Licht, Plattenprüfung, Freigabe"}; }
    }
    return q;
  }

  let toastAt = 0;
  function demoNote(msg) {
    if (Date.now() - toastAt < 4000) return;
    toastAt = Date.now();
    setTimeout(() => window.PH && PH.toast && PH.toast(msg || "Demo – Änderungen werden nicht gespeichert"), 300);
  }

  async function answer(method, u, body) {
    const {path, full} = norm(u);
    if (!path.startsWith("/api/") && !path.startsWith("/media/")) return null;
    await sleep(120 + Math.random() * 180);
    if (method === "GET") {
      if (path === "/api/settings" && mem.settings) return json(mem.settings);
      const f = lookup(full, path);
      if (f && f.img) return realFetch(BASE + "demo/img/" + f.img);
      if (f && f.text != null) return new Response(f.text, {headers: {"Content-Type": f.type || "text/plain"}});
      if (f) return json(path === "/api/state" ? liveState(f) : path === "/api/queue" ? liveQueue(f) : f);
      return json(path.endsWith("s") ? [] : {});
    }
    // schreibende Aufrufe: freundlich bestätigen, nichts speichern
    let b = {};
    try { b = typeof body === "string" ? JSON.parse(body) : {}; } catch {}
    if (path === "/api/lager/scan") {
      await sleep(1600);
      const list = D.scans || [];
      if (!list.length) return json({error: "In der Demo gibt es keine Beispiel-Etiketten"}, 400);
      const r = JSON.parse(JSON.stringify(list[mem.scan++ % list.length]));
      if (r.timing) r.timing.upload = 0.3;
      return json(r);
    }
    if (path === "/api/settings") {
      const cur = mem.settings || lookup("/api/settings", "/api/settings") || {settings: {}, info: {}};
      mem.settings = {...cur, settings: {...cur.settings, ...b}};
      demoNote("Demo – Einstellung nur bis zum Neuladen gemerkt");
      return json({ok: true, settings: mem.settings.settings});
    }
    const ace = path.match(/^\/api\/printers\/[\w-]+\/ace\/(dry|stop)$/);
    if (ace) {
      demoNote("Demo – die ACE trocknet nur zum Schein");
      if (ace[1] === "dry") {
        if (!(b.temp >= 35 && b.temp <= 65)) return json({error: "Temperatur muss zwischen 35 und 65 °C liegen"}, 400);
        if (!(b.minutes >= 30 && b.minutes <= 1440)) return json({error: "Dauer muss zwischen 30 Minuten und 24 Stunden liegen"}, 400);
        const q = lookup("/api/queue", "/api/queue") || {items: []};
        const job = b.then ? (q.items || []).find(i => String(i.id) === String(b.then)) : null;
        mem.ace = {drying: true, at: Date.now(), material: b.material, temp: b.temp, minutes: b.minutes, then: job ? {id: job.id, name: job.name} : null};
        return json({ok: true, message: `Trocknen gestartet: ${b.material || ""} ${b.temp} °C${job ? ` – danach „${job.name}“` : ""}`});
      }
      const cur = liveState(lookup("/api/state", "/api/state")).printers.find(p => p.ace);
      mem.ace = {drying: false, at: Date.now(), from: cur ? cur.ace.temp || 30 : 30, hum: cur ? cur.ace.humidity : null,
                 last: `abgebrochen ${new Date().toLocaleTimeString("de-DE", {hour: "2-digit", minute: "2-digit"})}`};
      return json({ok: true, message: "Trocknen gestoppt – die ACE kühlt ab"});
    }
    demoNote();
    if (path === "/api/lager/filament") return json({ok: true, id: 1, spools: []});
    if (path === "/api/lager/spools") return json({ok: true, ids: []});
    if (path === "/api/lager/stack" || path === "/api/lager/multi") {
      const rows = b.rows || b.colors || [];
      return json({ok: true, ids: [], spools: [], new: rows.filter(r => !r.fid).length, existing: rows.filter(r => r.fid).length,
        rolls: rows.reduce((a, r) => a + (+r.count || 1), 0)});
    }
    if (path === "/api/labels/print") return json({error: "In der Demo ist kein Etikettendrucker angeschlossen"}, 400);
    return json({ok: true});
  }

  window.fetch = async (input, init = {}) => {
    const u = typeof input === "string" ? input : input.url;
    const r = await answer((init.method || (input.method) || "GET").toUpperCase(), u, init.body);
    return r || realFetch(input, init);
  };

  // XMLHttpRequest (Foto-Upload beim Scannen) nachbilden
  const RealXHR = window.XMLHttpRequest;
  window.XMLHttpRequest = function () {
    const x = this, up = {};
    let method = "GET", url = "";
    x.upload = up; x.readyState = 0; x.status = 0; x.responseText = "";
    x.open = (m, u) => { method = m; url = u; };
    x.setRequestHeader = () => {};
    x.abort = () => {};
    x.send = async body => {
      if (!norm(url).path.startsWith("/api/")) {
        const r = new RealXHR(); r.open(method, url); r.onload = () => { x.status = r.status; x.responseText = r.responseText; x.onload && x.onload(); }; r.send(body); return;
      }
      for (const pct of [30, 70, 100]) { await sleep(120); up.onprogress && up.onprogress({lengthComputable: true, loaded: pct, total: 100}); }
      up.onload && up.onload();
      const r = await answer(method, url, body);
      x.status = r.status; x.readyState = 4; x.responseText = await r.text();
      x.onload && x.onload();
    };
  };

  // <base href> lässt Links wie href="#meldungen" auf die Startseite zeigen → im selben Dokument bleiben
  document.addEventListener("click", e => {
    const a = e.target.closest && e.target.closest("a[href]");
    const h = a && a.getAttribute("href");
    if (h && h.startsWith("#") && !e.defaultPrevented) {
      e.preventDefault();
      if (h.length > 1) location.hash = h; else history.replaceState(null, "", location.pathname + location.search);
    }
  });

  // Hinweis-Leiste oben
  document.addEventListener("DOMContentLoaded", () => {
    const bar = document.createElement("div");
    bar.style.cssText = "background:#0e7490;color:#fff;font:600 13px/1.35 system-ui,sans-serif;padding:7px 12px;text-align:center;position:relative;z-index:50";
    bar.innerHTML = `🧪 <b>Demo</b> mit erfundenen Daten – nichts wird gespeichert. Rolle scannen zeigt Beispiel-Etiketten. ` +
      `<a href="https://github.com/milan941899/printhub" target="_blank" style="color:#fff;text-decoration:underline">PrintHub auf GitHub ↗</a>`;
    document.body.prepend(bar);
  });
})();
