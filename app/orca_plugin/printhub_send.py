# /// script
# requires-python = ">=3.10"
# dependencies = []
# [tool.orcaslicer.plugin]
# name = "PrintHub Senden"
# description = "Vor dem Senden an PrintHub: Köpfe, Spoolman-Rollen, Restmengen und Warnungen prüfen (Snapmaker U1)."
# version = "__PLUGIN_VERSION__"
# author = "PrintHub"
# ///
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# PrintHub-Sendefenster für OrcaSlicer.
# Läuft im letzten Schritt (G-Code fertig), nur wenn der Drucker in Orca auf PrintHub zeigt. Holt das Fenster
# von PrintHub, zeigt Köpfe/Rollen/Warnungen und gibt Orca danach frei – Orca lädt dann wie gewohnt zu PrintHub
# hoch (Briefkasten: einschalten, hochfahren, Warteschlange). „Abbrechen“ stoppt das Hochladen.
# Einrichten: Prozess-Einstellungen → Sonstiges → „Slicing Pipeline Plugin“ → „PrintHub Senden“ wählen.

import base64
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import orca

PRINTHUB = "__PRINTHUB_URL__"          # beim Herunterladen aus PrintHub eingesetzt
PRINTHUB_KEY = "__PRINTHUB_KEY__"      # API-Schlüssel für PrintHub (für unterwegs; im Heimnetz nicht nötig)
HEAD_BYTES = 600_000                   # Anfang (Vorschaubilder) und Ende (Filament-Zusammenfassung) des G-Codes
TAIL_BYTES = 600_000
WAIT_MAX = 45 * 60                     # Fenster bleibt höchstens 45 Minuten offen


def _host_port(url):
    u = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
    return (u.hostname or "").lower(), u.port or (443 if u.scheme == "https" else 80)


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))      # Systemproxy nicht benutzen


class PrintHub:
    def __init__(self, key=""):
        self.key = key or PRINTHUB_KEY or ""

    def page(self, kind="page"):
        """Seite von PrintHub – zwischengespeichert, neu geladen nur wenn sie sich geändert hat (ETag)."""
        c = _PAGE.setdefault(kind, {})
        req = urllib.request.Request(PRINTHUB + "/api/orca/" + kind, headers={"X-Api-Key": self.key,
                                     **({"If-None-Match": c["etag"]} if c.get("etag") else {})})
        try:
            with _opener().open(req, timeout=10) as r:
                c["html"], c["etag"] = r.read().decode("utf-8"), r.headers.get("ETag") or ""
        except urllib.error.HTTPError as e:
            if e.code != 304 or not c.get("html"):
                raise RuntimeError(f"PrintHub antwortet mit {e.code}")
        except Exception as e:
            if not c.get("html"):
                raise RuntimeError(f"PrintHub nicht erreichbar ({e})")
        return c["html"]

    def call(self, path, body=None, timeout=20):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(PRINTHUB + "/api/orca/" + path, data=data, method="POST" if data else "GET",
                                     headers={"Content-Type": "application/json", "X-Api-Key": self.key})
        try:
            with _opener().open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode()).get("error")
            except Exception:
                msg = None
            raise RuntimeError(msg or f"PrintHub antwortet mit {e.code}")
        except Exception as e:
            raise RuntimeError(f"PrintHub nicht erreichbar ({e})")
        return json.loads(raw.decode("utf-8"))


_PAGE = {}
RE_THUMB = re.compile(r";\s*thumbnail(?:_PNG)? begin (\d+)x(\d+) \d+[^\n]*\n.*?;\s*thumbnail(?:_PNG)? end[^\n]*\n?", re.S)
RE_ANYTHUMB = re.compile(r";\s*thumbnail\w* begin.*?;\s*thumbnail\w* end[^\n]*\n?", re.S)


def _excerpt(path):
    """Nur das, was PrintHub braucht: Kommentarzeilen (Einstellungen, Zusammenfassung), die Bett-Mesh-Zeile und
    das größte Vorschaubild – statt rund 1 MB G-Code."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(min(size, HEAD_BYTES)).decode("utf-8", "ignore")
        tail = ""
        if size > HEAD_BYTES:
            f.seek(max(HEAD_BYTES, size - TAIL_BYTES))
            tail = f.read().decode("utf-8", "ignore")
    best, area = "", 0
    for m in RE_THUMB.finditer(head):
        a = int(m.group(1)) * int(m.group(2))
        if a > area:
            best, area = m.group(0), a
    head = RE_ANYTHUMB.sub("", head)
    keep = lambda txt: "\n".join(l for l in txt.splitlines()
                                  if l.startswith(";") or l[:18].upper() == "BED_MESH_CALIBRATE")
    return keep(head) + "\n" + best, keep(tail)


RE_MESH = re.compile(rb"(?mi)^(BED_MESH_CALIBRATE\b)([^\r\n]*)")
RE_MESH_ARGS = re.compile(rb"(?i)\s+(mesh_min|mesh_max|PROBE_COUNT|ADAPTIVE|ADAPTIVE_MARGIN)=\S+")


def full_bed(path):
    """Bett ganz statt nur im Modellbereich abtasten: Bereichsangaben aus BED_MESH_CALIBRATE entfernen
    (der U1 nimmt dann seinen vollen Bereich aus der Konfiguration)."""
    with open(path, "rb") as f:
        data = f.read()

    def repl(m):
        return m.group(1) + RE_MESH_ARGS.sub(b"", m.group(2)) + b" ; PrintHub: ganzes Bett"
    new, n = RE_MESH.subn(repl, data)
    if n:
        with open(path, "wb") as f:
            f.write(new)
    return n


class SendWindow:
    """Ein Sendevorgang: Fenster öffnen, Nachrichten der Seite beantworten, auf Senden/Abbrechen warten."""

    def __init__(self, hub, gcode_path, filename, pending=None):
        self.hub, self.gcode_path, self.filename = hub, gcode_path, filename
        self.pending = pending             # Bambu: Datei liegt schon in PrintHub (Kennung)
        self.done = threading.Event()
        self.result = None                 # "send" | "cancel"
        self.error = ""
        self.window = None
        self.token = None                  # PrintHub merkt sich den ausgewerteten G-Code → Neuladen ohne neue Daten
        self.ready = threading.Event()     # Seite im Fenster ist geladen

    def check(self, mapping=None):
        body = {"filename": self.filename, "mapping": mapping or {}}
        if self.pending:
            return self.hub.call("check", dict(body, pending=self.pending), timeout=30)
        if self.token:
            try:
                data = self.hub.call("check", dict(body, token=self.token), timeout=15)
                return data
            except RuntimeError as e:
                if str(e) != "neu":
                    raise
        head, tail = _excerpt(self.gcode_path)
        data = self.hub.call("check", dict(body, head=head, tail=tail), timeout=30)
        self.token = data.get("token")
        return data

    def open(self, data):
        page = self.hub.page()
        blob = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        page = page.replace("__PH_DATA__", blob)
        self.window = orca.host.ui.create_window(html=page, title="PrintHub – Senden", width=920, height=800,
                                                 on_message=self.on_message, on_close=self.on_close)

    def post(self, data):
        w = self.window
        try:
            if w is not None and w.is_open():
                w.post(data)
        except Exception:
            pass

    def on_close(self):
        if not self.done.is_set():
            self.result = self.result or "cancel"
            self.done.set()

    def on_message(self, m):
        if not isinstance(m, dict):
            return
        act = m.get("action")
        if act == "ready":
            self.ready.set()
        elif act == "cancel":
            self.result = "cancel"
            self.done.set()
        elif act in ("api", "refresh", "send"):
            threading.Thread(target=self._work, args=(m,), daemon=True).start()   # nie im UI-Thread warten

    def _work(self, m):
        act = m.get("action")
        try:
            if act == "api":
                path = str(m.get("path") or "")
                if path not in ("assign", "check", "job", "plan", "photo"):
                    raise RuntimeError("unbekannte Aktion")
                self.post({"kind": "api", "id": m.get("id"), "ok": True, "data": self.hub.call(path, m.get("body") or {})})
            elif act == "refresh":
                self.post({"kind": "data", "data": self.check(m.get("mapping"))})
            elif act == "send":
                prefs = m.get("prefs") or {}
                self.hub.call("job", {"filename": self.filename, "printer": m.get("printer") or "", "pending": self.pending,
                                      "prefs": prefs, "mapping": m.get("mapping") or {},
                                      "plan": m.get("plan") or {}, "seconds": m.get("seconds") or 0,
                                      "warnings": m.get("warnings") or []})
                if prefs.get("leveling") and prefs.get("mesh") == "full" and not self.pending:
                    full_bed(self.gcode_path)
                self.result = "send"
                self.done.set()
        except Exception as e:
            if act == "api":
                self.post({"kind": "api", "id": m.get("id"), "ok": False, "error": str(e)})
            else:
                self.post({"kind": "error", "error": str(e)})

    def close(self):
        try:
            if self.window is not None and self.window.is_open():
                self.window.close()
        except Exception:
            pass

    def run(self, title_data):
        """Fenster öffnen, Daten nachreichen, auf Senden/Abbrechen warten. Rückgabe: "send" | "cancel"."""
        result = {}

        def load():
            try:
                result["data"] = self.check()
            except Exception as e:
                result["data"] = {"error": str(e)}
            self.ready.wait(20)
            self.post({"kind": "data", "data": result["data"]})
        threading.Thread(target=load, daemon=True).start()
        self.open(title_data)
        try:
            end = time.time() + WAIT_MAX
            while not self.done.wait(0.2):
                if time.time() > end:
                    self.result = "cancel"
                    break
        finally:
            self.close()
        return self.result


def _bambu_watch():
    """Bambu-Drucker (A1): Orca schickt an PrintHub, das Plugin wird dabei nicht aufgerufen. Darum fragt das Plugin
    im Hintergrund bei PrintHub nach, ob eine Datei auf das Sendefenster wartet, und öffnet es dann."""
    hub = PrintHub()
    time.sleep(5)
    while True:
        try:
            item = hub.call("pending?wait=25", timeout=40)
        except Exception:
            time.sleep(20)                # PrintHub nicht erreichbar (z. B. unterwegs ohne Tailscale)
            continue
        if not item or not item.get("pending"):
            continue
        win = SendWindow(hub, "", item.get("name") or "", pending=item["pending"])
        try:
            res = win.run({"loading": True, "name": item.get("name") or ""})
        except Exception:
            res = "cancel"
        if res != "send":
            try:
                hub.call("drop", {"pending": item["pending"]})
            except Exception:
                pass


def _first(v):
    """Erster Wert einer Orca-Einstellung (Listen wie filament_vendor = ["JAYO"] oder als Text)."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    v = str(v or "").strip()
    if ";" in v:
        v = v.split(";")[0]
    return v.strip().strip('"').strip()


class Presets:
    """Filamentprofile (nur lesend) an PrintHub melden – damit PrintHub beim Filament-Sync des U1 die Antwort so
    formt, dass Orca das gewünschte Profil wählt. Läuft im Orca-Hauptthread (Aufruf aus on_message), höchstens alle
    2 Minuten, gesendet wird nur bei Änderungen."""
    last_t = 0.0
    last_sig = None

    @classmethod
    def collect(cls):
        b = orca.host.preset_bundle()
        fils = b.filaments
        out = []
        for name in fils.preset_names():
            p = fils.find_preset(name)
            if p is None or p.is_default or not p.is_compatible:
                continue
            try:
                inh = _first(p.config_value("inherits"))
            except Exception:
                inh = ""
            out.append({"name": p.name, "sys": bool(p.is_system), "vis": bool(p.is_visible), "comp": True,
                        "base": bool(p.is_system) or not inh,
                        "vendor": _first(p.config_value("filament_vendor")), "type": _first(p.config_value("filament_type")),
                        "color": _first(p.config_value("default_filament_colour"))})
        pr = b.printers.selected_preset()
        cv = lambda k: _first(pr.config_value(k)) if pr is not None else ""
        return {"printer": pr.name if pr is not None else "", "host": cv("print_host"), "host_type": cv("host_type"),
                "presets": out}

    @classmethod
    def maybe_send(cls, hub, force=False):
        if not force and time.time() - cls.last_t < 120:
            return
        cls.last_t = time.time()
        try:
            data = cls.collect()
        except Exception:
            return
        sig = json.dumps(data, sort_keys=True)
        if sig == cls.last_sig and not force:
            return
        cls.last_sig = sig
        threading.Thread(target=lambda: _try(lambda: hub.call("presets", data, timeout=15)), daemon=True).start()


def _try(f):
    try:
        f()
    except Exception:
        pass


MINI_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;background:#11161a;color:#cbd5e1;font:11px system-ui,sans-serif;overflow:hidden}
@media (prefers-color-scheme: light){html,body{background:#f4f6f8;color:#334155}}
#x{display:block;width:100%;height:42px;border:0;background:transparent;color:inherit;font-size:22px;cursor:pointer}
#x:hover{background:rgba(127,127,127,.15)}
.p{text-align:center;margin:10px 0;cursor:pointer}
.p i{display:block;width:12px;height:12px;border-radius:50%;margin:0 auto 3px;background:#64748b}
.p b{display:block;font-weight:600}
</style></head><body><button id="x" title="PrintHub-Seitenleiste aufklappen">‹</button><div id="l"></div><script>
const b = window.orca, pend = {}; let seq = 0;
if (b) b.onMessage(m => { const p = m && pend[m.id]; if (p) { delete pend[m.id]; m.ok ? p.res(m.data) : p.rej(new Error(m.error)); } });
const api = (path, body) => new Promise((res, rej) => { const id = ++seq; pend[id] = {res, rej}; b.postMessage({action: "api", id, path, body: body || {}}); });
const open_ = () => b && b.postMessage({action: "expand"});
document.getElementById("x").onclick = open_;
async function poll() {
  try {
    const s = await api("status");
    document.getElementById("l").innerHTML = (s.printers || []).map(p => {
      const c = !p.online ? "#64748b" : p.paused ? "#f59e0b" : p.printing ? "#3b82f6" : "#22c55e";
      const t = p.printing || p.paused ? (p.progress || 0) + "%" : "";
      return `<div class="p" title="${p.name}: ${p.state || ""}"><i style="background:${c}"></i><b>${t}</b></div>`;
    }).join("");
    document.querySelectorAll(".p").forEach(e => e.onclick = open_);
  } catch (e) {}
  setTimeout(poll, 10000);
}
poll();
</script></body></html>"""


class Dock:
    """Seitenleiste „PrintHub“ in Orca: Live-Stand der Drucker, Warteschlange, Pause/Abbrechen."""
    panel = None
    hub = None
    FLAG = os.path.join(tempfile.gettempdir(), "printhub_orca_dock.on")

    @classmethod
    def is_open(cls):
        try:
            return cls.panel is not None and cls.panel.is_open()
        except Exception:
            return False

    mini = False

    @classmethod
    def open(cls, mini=None):
        cls.hub = cls.hub or PrintHub()
        if mini is None:
            try:
                with open(cls.FLAG) as f:
                    mini = f.read().strip() == "mini"
            except OSError:
                mini = False
        cls.mini = bool(mini)
        if cls.mini:    # eingeklappt: schmaler Streifen mit Pfeil und Status-Punkten (Orca kann Leisten nicht umbreiten)
            cls.panel = orca.host.ui.create_dock_panel(html=MINI_HTML, title="PH", width=46, height=720,
                                                       on_message=cls.on_message, on_close=cls.on_close, dock="right")
        else:
            html = cls.hub.page("dock")
            cls.panel = orca.host.ui.create_dock_panel(html=html, title="PrintHub", width=340, height=720,
                                                       on_message=cls.on_message, on_close=cls.on_close, dock="right")
        try:
            with open(cls.FLAG, "w") as f:    # beim nächsten Start von Orca wieder so öffnen
                f.write("mini" if cls.mini else "full")
        except OSError:
            pass

    @classmethod
    def toggle_mini(cls, mini):
        p, cls.panel = cls.panel, None
        try:
            if p is not None:
                p.close()
        except Exception:
            pass
        cls.open(mini=mini)

    @classmethod
    def close(cls):
        try:
            os.remove(cls.FLAG)
        except OSError:
            pass
        try:
            if cls.panel is not None:
                cls.panel.close()
        except Exception:
            pass
        cls.panel = None

    @classmethod
    def on_close(cls):
        cls.panel = None

    @classmethod
    def on_message(cls, m):
        if isinstance(m, dict) and m.get("action") in ("collapse", "expand"):
            cls.toggle_mini(m["action"] == "collapse")
            return
        if isinstance(m, dict) and m.get("action") == "api":
            if cls.hub is not None:
                Presets.maybe_send(cls.hub, force=m.get("path") == "presets")
            threading.Thread(target=cls._api, args=(m,), daemon=True).start()

    @classmethod
    def _api(cls, m):
        path = str(m.get("path") or "")
        if path == "presets":                  # „Profile prüfen“: Liste ist gerade frisch gesendet
            time.sleep(1.5)
            path, m = "status", {**m, "path": "status"}
        try:
            if path == "zoom":
                Zoom.show(cls.hub, m.get("body") or {})
                data = {"ok": True}
            elif path not in ("status", "control", "queue", "photo", "askphoto"):
                raise RuntimeError("unbekannte Aktion")
            else:
                data = cls.hub.call(path, m.get("body") or {}, timeout=15)
            msg = {"kind": "api", "id": m.get("id"), "ok": True, "data": data}
        except Exception as e:
            msg = {"kind": "api", "id": m.get("id"), "ok": False, "error": str(e)}
        try:
            if cls.panel is not None:
                cls.panel.post(msg)
        except Exception:
            pass


ZOOM_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:#0b0f12;color:#cbd5e1;font:13px system-ui,sans-serif;overflow:hidden}
#w{position:absolute;inset:0 0 26px 0;display:flex;align-items:center;justify-content:center}
img{max-width:100%;max-height:100%;object-fit:contain}
#s{position:absolute;left:0;right:0;bottom:0;height:26px;line-height:26px;padding:0 10px;font-size:12px;color:#94a3b8}
</style></head><body><div id="w"><img id="i" alt=""></div><div id="s">lädt …</div><script>
const Q = __ZOOM__, b = window.orca, pend = {}; let seq = 0;
if (b) b.onMessage(m => { const p = m && pend[m.id]; if (p) { delete pend[m.id]; m.ok ? p.res(m.data) : p.rej(new Error(m.error)); } });
const api = (path, body) => new Promise((res, rej) => { const id = ++seq; pend[id] = {res, rej}; b.postMessage({action: "api", id, path, body}); });
const st = t => document.getElementById("s").textContent = t;
const img = document.getElementById("i");
function show(d) { if (d && d.data) img.src = d.data; }
// Live: Das Plugin liest den Videostream von PrintHub und reicht die Bilder durch (das Fenster selbst darf
// nichts von außen laden). Kommt nichts (Kamera ohne Stream, z. B. A1): Einzelbilder alle 3 s.
let streaming = Q.kind === "live" && !!Q.stream, frames = 0, t0 = Date.now(), last = 0;
if (b) b.onMessage(m => {
  if (!m || m.kind !== "frame" || !streaming) return;
  img.src = m.data; frames++; last = Date.now();
  const s = (Date.now() - t0) / 1000;
  if (s > 2) { st((Q.title || "") + " · Live-Stream · " + (frames / s).toFixed(1) + " Bilder/s"); if (s > 10) { frames = 0; t0 = Date.now(); } }
  else st((Q.title || "") + " · Live-Stream");
});
if (b && streaming) b.onMessage(m => { if (m && m.kind === "streamend" && streaming) { streaming = false; load(); } });
async function load() {
  if (streaming) return;
  try {
    const d = Q.kind === "ask" ? await api("askphoto", {id: Q.id}) : await api("photo", {printer: Q.printer, kind: Q.kind});
    show(d);
    st((Q.title || "") + " · " + (Q.kind === "live" ? "Einzelbild alle 3 s · " + new Date().toLocaleTimeString("de-DE") : "Foto"));
  } catch (e) { st("Fehler: " + e.message); }
  if (Q.kind === "live" && !streaming) setTimeout(load, 3000);
}
if (Q.data) show({data: Q.data});
if (streaming) {
  st("Stream wird verbunden …");
  b.postMessage({action: "stream"});
  setTimeout(() => { if (streaming && !last) { streaming = false; load(); } }, 8000);
} else load();
</script></body></html>"""


class Zoom:
    """Kamerabild groß in einem eigenen Fenster (Seitenleiste ist zu schmal); live als Videostream."""
    window = None
    hub = None
    q = {}
    gen = 0
    FPS = 8

    @classmethod
    def show(cls, hub, q):
        cls.hub = hub
        q = {"kind": str(q.get("kind") or "live"), "printer": str(q.get("printer") or ""), "id": str(q.get("id") or ""),
             "title": str(q.get("title") or "")[:80], "data": str(q.get("data") or "")[:3_000_000]}
        if q["kind"] not in ("live", "end", "ask"):
            raise RuntimeError("unbekanntes Bild")
        if q["kind"] == "live" and q["printer"]:
            q["stream"] = True
        cls.q = q
        cls.gen += 1
        blob = json.dumps(q, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        try:
            if cls.window is not None and cls.window.is_open():
                cls.window.close()
        except Exception:
            pass
        cls.window = orca.host.ui.create_window(html=ZOOM_HTML.replace("__ZOOM__", blob),
                                                title="PrintHub – " + (q["title"] or "Kamera"), width=1024, height=800,
                                                on_message=cls.on_message, on_close=cls.on_close)

    @classmethod
    def on_close(cls):
        cls.window = None
        cls.gen += 1                       # laufenden Stream beenden

    @classmethod
    def on_message(cls, m):
        if isinstance(m, dict) and m.get("action") == "api":
            threading.Thread(target=cls._api, args=(m,), daemon=True).start()
        elif isinstance(m, dict) and m.get("action") == "stream" and cls.q.get("stream"):
            threading.Thread(target=cls._stream, args=(cls.gen, cls.q["printer"]), daemon=True).start()

    @classmethod
    def _stream(cls, gen, printer):
        """MJPEG von PrintHub lesen, einzelne JPEGs heraustrennen und (gedrosselt) ans Fenster schicken."""
        url = PRINTHUB + "/api/orca/stream?" + urllib.parse.urlencode({"printer": printer})
        req = urllib.request.Request(url, headers={"X-Api-Key": cls.hub.key})
        got = False
        try:
            with _opener().open(req, timeout=10) as r:
                buf, nxt = b"", 0.0
                while gen == cls.gen and cls.window is not None:
                    chunk = r.read1(65536) if hasattr(r, "read1") else r.read(16384)
                    if not chunk:
                        break
                    buf += chunk
                    while True:
                        a = buf.find(b"\xff\xd8")
                        if a < 0:
                            buf = buf[-1:]
                            break
                        e = buf.find(b"\xff\xd9", a + 2)
                        if e < 0:
                            buf = buf[a:]
                            if len(buf) > 8_000_000:
                                buf = b""
                            break
                        jpg, buf = buf[a:e + 2], buf[e + 2:]
                        now = time.time()
                        if now >= nxt:            # nicht schneller als FPS (überzählige Bilder auslassen)
                            nxt = now + 1.0 / cls.FPS
                            got = True
                            cls._post({"kind": "frame", "data": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()})
        except Exception:
            pass
        if gen == cls.gen:
            cls._post({"kind": "streamend", "had": got})

    @classmethod
    def _post(cls, msg):
        try:
            if cls.window is not None:
                cls.window.post(msg)
        except Exception:
            pass

    @classmethod
    def _api(cls, m):
        path = str(m.get("path") or "")
        try:
            if path not in ("photo", "askphoto"):
                raise RuntimeError("unbekannte Aktion")
            msg = {"kind": "api", "id": m.get("id"), "ok": True, "data": cls.hub.call(path, m.get("body") or {}, timeout=15)}
        except Exception as e:
            msg = {"kind": "api", "id": m.get("id"), "ok": False, "error": str(e)}
        try:
            if cls.window is not None:
                cls.window.post(msg)
        except Exception:
            pass


class PrintHubDockScript(orca.script.ScriptPluginCapabilityBase):
    """Menüpunkt „PrintHub-Seitenleiste“: öffnet bzw. schließt die Seitenleiste."""

    def get_name(self):
        return "PrintHub-Seitenleiste"

    def on_load(self):
        if os.path.exists(Dock.FLAG):          # war beim Beenden offen → wieder öffnen
            def later():
                time.sleep(6)
                try:
                    if not Dock.is_open():
                        Dock.open()
                except Exception:
                    pass
            threading.Thread(target=later, daemon=True).start()

    def execute(self):
        if Dock.is_open():
            Dock.close()
            return orca.ExecutionResult.success("PrintHub-Seitenleiste geschlossen")
        try:
            Dock.open()
        except Exception as e:
            return _cancelled(f"Seitenleiste nicht möglich: {e}")
        return orca.ExecutionResult.success("PrintHub-Seitenleiste geöffnet")


def _events_watch():
    """Meldungen von PrintHub (fertig, Fehler, Druckwächter fragt, Rolle fast leer …) als Hinweis in Orca."""
    hub = PrintHub()
    last = -1
    time.sleep(8)
    while True:
        try:
            r = hub.call("events", {"since": last, "wait": 25}, timeout=40)   # feste Adresse (Orca-Freigabe gilt je URL)
        except Exception:
            time.sleep(30)
            continue
        if last >= 0:
            for e in r.get("events") or []:
                _notify(e)
        last = r.get("last", last)


def _notify(e):
    ui = orca.host.ui
    lv = getattr(ui, "NotificationLevel", None)
    level = None
    if lv is not None:
        level = {"serious": getattr(lv, "SeriousWarningNotificationLevel", None),
                 "warning": getattr(lv, "WarningNotificationLevel", None)}.get(e.get("level")) \
            or getattr(lv, "RegularNotificationLevel", None)
    text = "PrintHub – " + (e.get("title") or "") + ((": " + e["text"]) if e.get("text") else "")

    def click():
        threading.Thread(target=lambda: Dock.is_open() or Dock.open(), daemon=True).start()
        return True
    try:
        if e.get("sidebar"):
            ui.push_notification(level, text, hyper_text="Seitenleiste öffnen", on_click=click)
        else:
            ui.push_notification(level, text)
    except Exception:
        pass


def _cancelled(msg):
    if callable(getattr(orca.ExecutionResult, "failure", None)) and hasattr(orca, "PluginResult"):
        return orca.ExecutionResult.failure(orca.PluginResult.FatalError, msg)
    raise RuntimeError(msg)


class PrintHubSendStep(orca.slicing.SlicingPipelineCapabilityBase):
    _watch = None

    def get_name(self):
        return "PrintHub Senden"

    def on_load(self):
        if PrintHubSendStep._watch is None:
            PrintHubSendStep._watch = threading.Thread(target=_bambu_watch, daemon=True)
            PrintHubSendStep._watch.start()
            threading.Thread(target=_events_watch, daemon=True).start()

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.skipped()
        if str(ctx.host or "File").strip().lower() == "file":
            return orca.ExecutionResult.skipped("Export in eine Datei – kein Sendefenster")
        get = ctx.config_value
        target = str(get("print_host") or "").strip().strip('"')
        port = str(get("printhost_port") or "").strip().strip('"')
        if target and port and ":" not in target.split("://")[-1]:
            target += ":" + port
        if not target or _host_port(target) != _host_port(PRINTHUB):
            return orca.ExecutionResult.skipped("Drucker zeigt nicht auf PrintHub")
        path = os.fspath(ctx.gcode_path) if ctx.gcode_path else ""
        if not path or not os.path.isfile(path):
            return orca.ExecutionResult.success("Kein G-Code zum Prüfen – normal senden")
        hub = PrintHub(str(get("printhost_apikey") or "").strip().strip('"'))
        win = SendWindow(hub, path, os.path.basename(str(ctx.output_name or "")) or os.path.basename(path))
        try:
            res = win.run({"loading": True, "name": win.filename})
        except Exception as e:
            # Fenster nicht möglich (z. B. PrintHub-Seite nicht abrufbar) → nicht blockieren, normal senden
            return orca.ExecutionResult.success(f"PrintHub-Fenster nicht verfügbar ({e}) – normal gesendet")
        if res == "send":
            return orca.ExecutionResult.success("An PrintHub übergeben")
        return _cancelled("Senden abgebrochen – nichts hochgeladen")


@orca.plugin
class PrintHubSendPlugin(orca.base):
    def register_capabilities(self):
        # Orca legt die fertige G-Code-Datei im Temp-Ordner ab (jedes Mal neuer Name) → einmal den Ordner freigeben,
        # sonst fragt Orca bei jedem Senden nach (und verweigert das Lesen beim ersten Mal)
        tmp = os.path.join(tempfile.gettempdir(), "*")
        # Netzwerk für den ganzen Tower freigeben: Schema + Host ohne Port/Pfad (mit Port/Pfad gilt die Freigabe in
        # Orca nur für genau diese URL). Abfragen laufen zusätzlich über feste Adressen (Parameter im Inhalt).
        u = urllib.parse.urlsplit(PRINTHUB)
        host = f"{u.scheme or 'http'}://{u.hostname}" if u.hostname else PRINTHUB
        orca.request_permissions(threading=True, network=[host], fs_read=[tmp], fs_readwrite=[tmp])
        orca.register_capability(PrintHubSendStep)
        orca.register_capability(PrintHubDockScript)
