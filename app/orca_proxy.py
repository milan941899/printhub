"""PrintHub als „Stellvertreter“ für einen Klipper-Drucker (Snapmaker U1) gegenüber OrcaSlicer.

In Orca trägt man als Drucker-Adresse  http://<printhub>:8095/mr/<kürzel>  ein.
- Drucker an:  alles wird 1:1 an Moonraker durchgereicht (Orca merkt keinen Unterschied).
- Drucker aus: PrintHub antwortet selbst –
    * Filament-Sync: letzte bekannte Belegung der Köpfe (print_task_config) plus alles, was seitdem
      in PrintHub zugewiesen wurde (NFC/Lager),
    * Hochladen: Datei annehmen, Drucker über die Steckdose einschalten, warten bis Klipper bereit ist,
      Datei hochladen und (bei „Hochladen und drucken“) in die Warteschlange – der Druckwächter startet.
"""
import logging
import os
import re
import threading
import time

import requests

log = logging.getLogger("printhub.orca")

HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
       "proxy-authorization", "proxy-authenticate", "accept-encoding", "cookie"}
CACHE_OBJS = ("print_task_config", "filament_detect")


class OrcaProxy:
    def __init__(self, printers, store, power, notifier, data_dir):
        self.printers, self.store, self.power, self.notifier = printers, store, power, notifier
        self.inbox = os.path.join(data_dir, "orca-eingang")
        os.makedirs(self.inbox, exist_ok=True)
        self.lock = threading.Lock()
        self.jobs = {}                 # pid -> laufender Einschalt-/Hochlade-Vorgang
        self.want_start = set()        # (pid, datei): Orca hat nach dem Hochladen „drucken“ geschickt
        self.inbox_state = {}          # (pid, datei) -> (Zeit, Text) – für die Anzeige in der Warteschlange
        threading.Thread(target=self._cache_loop, daemon=True).start()

    # ---------- Zwischenspeicher der Kopf-Belegung (übersteht Neustarts) ----------
    def _cache(self, pid):
        return self.store.data.setdefault("orca_cache", {}).setdefault(pid, {})

    def _cache_loop(self):
        while True:
            time.sleep(20)
            for p in list(self.printers.values()):
                if p.type != "moonraker" or not p.online:
                    continue
                try:
                    with p.lock:
                        st = dict(p.status_data or {})
                    c, changed = self._cache(p.id), False
                    for o in CACHE_OBJS:
                        if st.get(o) is not None and c.get(o) != st[o]:
                            c[o], changed = st[o], True
                    if changed:
                        self._save()
                except Exception as e:
                    log.debug("[%s] Orca-Zwischenspeicher: %s", p.id, e)

    def _save(self):
        with self.store.lock:
            self.store._save()

    def note_assignment(self, p, n, spool, vendor, ftype, rgba):
        """Zuweisung bei ausgeschaltetem Drucker → im Zwischenspeicher vermerken, damit der Filament-Sync sie sieht."""
        c = self._cache(p.id).setdefault("print_task_config", {})
        for k, v, d in (("filament_vendor", vendor, ""), ("filament_type", ftype, ""), ("filament_sub_type", "NONE", "NONE"),
                        ("filament_color_rgba", rgba, ""), ("filament_official", False, False), ("filament_exist", True, True)):
            arr = list(c.get(k) or [])
            while len(arr) < p.channels:
                arr.append(d)
            arr[n] = v
            c[k] = arr
        self._save()

    # ---------- Anfragen ----------
    def printer(self, pid):
        p = self.printers.get(pid)
        return p if p and p.type == "moonraker" else None

    def forward(self, p, method, path, query, headers, body):
        h = {k: v for k, v in headers.items() if k.lower() not in HOP and k.lower() != "x-api-key"}   # PrintHub-Schlüssel nicht weiterreichen
        h.update(p.headers)
        url = p.base + "/" + path.lstrip("/") + (("?" + query) if query else "")
        r = requests.request(method, url, headers=h, data=body, timeout=(5, 300), allow_redirects=False)
        out = {k: v for k, v in r.headers.items() if k.lower() not in HOP | {"content-encoding"}}
        return r.status_code, out, r.content

    def offline_answer(self, p, method, path, query):
        """Antwort bei ausgeschaltetem Drucker (nur das, was Orca zum Verbinden und Synchronisieren braucht)."""
        path = "/" + path.lstrip("/")
        msg = f"{p.name} ist aus – PrintHub nimmt Dateien an und schaltet ihn zum Drucken ein"
        if path == "/api/version":
            return 200, {"api": "0.1", "server": "1.5.0", "text": "OctoPrint (PrintHub)"}
        if path == "/server/info":
            return 200, {"result": {"klippy_connected": True, "klippy_state": "ready", "moonraker_version": "printhub",
                                    "components": ["file_manager", "job_queue"], "warnings": [msg]}}
        if path == "/printer/info":
            return 200, {"result": {"state": "ready", "state_message": msg, "hostname": p.id,
                                    "software_version": "printhub"}}
        if path == "/printer/objects/list":
            return 200, {"result": {"objects": list(CACHE_OBJS)}}
        if path == "/printer/objects/query":
            names = [q.split("=")[0] for q in (query or "").split("&") if q]
            c = self._cache(p.id)
            # Grundwerte „bereit, nichts los“ – Orca/Plugins prüfen gern, ob der Drucker frei ist
            idle = {"webhooks": {"state": "ready", "state_message": "Drucker aus – PrintHub nimmt Dateien an"},
                    "print_stats": {"state": "standby", "filename": "", "message": ""},
                    "virtual_sdcard": {"is_active": False, "progress": 0.0},
                    "idle_timeout": {"state": "Idle"}, "display_status": {"progress": 0.0, "message": ""},
                    "heater_bed": {"temperature": 0.0, "target": 0.0}, "fan": {"speed": 0.0},
                    "toolhead": {"homed_axes": "", "extruder": "extruder"}}
            for i in range(getattr(p, "channels", 1)):
                idle["extruder" if i == 0 else f"extruder{i}"] = {"temperature": 0.0, "target": 0.0}
            st = {n: c[n] if n in c else idle[n] for n in names if n in c or n in idle}
            return 200, {"result": {"eventtime": time.time(), "status": st}}
        if path == "/server/files/roots":
            return 200, {"result": [{"name": "gcodes", "path": "/gcodes", "permissions": "rw"}]}
        log.info("[%s] Orca fragt bei ausgeschaltetem Drucker %s %s%s – keine Antwort hinterlegt", p.id, method, path,
                 ("?" + query) if query else "")
        return 503, {"error": {"code": 503, "message": msg}}

    # ---------- Hochladen bei ausgeschaltetem Drucker ----------
    def accept_upload(self, p, filename, data, start, octo):
        fn = re.sub(r"[\\\\/]+", "_", os.path.basename(filename or "orca.gcode")).strip() or "orca.gcode"
        path = os.path.join(self.inbox, f"{p.id}__{fn}")
        with open(path, "wb") as f:
            f.write(data)
        log.info("[%s] Orca-Datei angenommen (%s, %.1f MB, drucken=%s) – Drucker ist aus", p.id, fn, len(data) / 1e6, start)
        self._state(p, fn, f"📥 angenommen – {p.name} wird eingeschaltet")
        threading.Thread(target=self._deliver, args=(p, fn, path, start), daemon=True).start()
        if octo:
            return {"done": True, "files": {"local": {"name": fn, "origin": "local"}}}
        return {"result": {"item": {"path": fn, "root": "gcodes"}, "print_started": False,
                           "print_queued": bool(start), "action": "create_file"}}

    def _state(self, p, fn, text):
        if text:
            old = self.inbox_state.get((p.id, fn))
            self.inbox_state[(p.id, fn)] = (old[0] if old else time.time(), text)
        else:
            self.inbox_state.pop((p.id, fn), None)

    def items(self):
        """Angenommene, aber noch nicht hochgeladene Dateien – für die Warteschlange in PrintHub."""
        out = []
        for (pid, fn), (since, text) in sorted(self.inbox_state.items(), key=lambda x: x[1][0]):
            p = self.printers.get(pid)
            out.append({"id": f"inbox:{pid}:{fn}", "src": "moonraker", "status": "inbox", "name": re.sub(r"\.gcode$", "", fn),
                        "filename": fn, "printer": p.name if p else pid, "pid": pid, "waiting": text, "since": since,
                        "start": (pid, fn) in self.want_start})
        return out

    def request_start(self, p, fn):
        """Orca schickt nach dem Hochladen /printer/print/start – bei ausgeschaltetem Drucker vormerken."""
        fn = os.path.basename(fn or "")
        if not fn:
            return False
        self.want_start.add((p.id, fn))
        log.info("[%s] Orca: „%s“ soll gedruckt werden – nach dem Einschalten in die Warteschlange", p.id, fn)
        return True

    def _deliver(self, p, fn, path, start):
        with self.lock:
            if self.jobs.get(p.id):
                self.jobs[p.id].append((fn, path, start))
                return
            self.jobs[p.id] = [(fn, path, start)]
        try:
            self._notify(p, f"{p.name}: Datei von Orca angenommen 📥",
                         f"„{fn}“ – {p.name} wird eingeschaltet, dann {'startet der Druckwächter' if start else 'liegt sie am Drucker'}.")
            if not p.online:
                try:
                    self.power.switch(p, True, reason="Datei von Orca")
                except Exception as e:
                    raise RuntimeError(f"Einschalten nicht möglich: {e}")
            end = time.time() + 360
            while time.time() < end and not self._ready(p):
                for k in [k for k in self.inbox_state if k[0] == p.id]:
                    self.inbox_state[k] = (self.inbox_state[k][0], f"⏳ {p.name} fährt hoch …" if p.online else
                                           f"📥 angenommen – {p.name} wird eingeschaltet")
                time.sleep(5)
            if not self._ready(p):
                raise RuntimeError("nach 6 Minuten noch nicht bereit")
            time.sleep(5)
            while True:
                with self.lock:
                    batch = self.jobs.get(p.id) or []
                    self.jobs[p.id] = []
                if not batch:
                    break
                for fn_, path_, start_ in batch:
                    self._upload(p, fn_, path_, start_)
        except Exception as e:
            log.warning("[%s] Orca-Datei nicht zugestellt: %s", p.id, e)
            for k in [k for k in self.inbox_state if k[0] == p.id]:
                self.inbox_state[k] = (self.inbox_state[k][0], f"⚠ nicht zugestellt: {e}"[:120])
            self._notify(p, f"{p.name}: Datei von Orca nicht zugestellt ⚠", f"„{fn}“: {e}. Die Datei liegt in PrintHub "
                         f"(orca-eingang) – nach dem Einschalten in Orca nochmal senden.", prio="high")
        finally:
            with self.lock:
                self.jobs.pop(p.id, None)

    def _ready(self, p):
        if not p.online:
            return False
        try:
            r = requests.get(p.base + "/server/info", headers=p.headers, timeout=5)
            return (r.json().get("result") or {}).get("klippy_state") == "ready"
        except Exception:
            return False

    def _upload(self, p, fn, path, start):
        self._state(p, fn, "⬆ wird auf den Drucker geladen …")
        with open(path, "rb") as f:
            r = requests.post(p.base + "/server/files/upload", headers=p.headers,
                              files={"file": (fn, f, "application/octet-stream")}, data={"root": "gcodes"}, timeout=300)
        r.raise_for_status()
        self._state(p, fn, None)
        log.info("[%s] Orca-Datei hochgeladen: %s", p.id, fn)
        if (p.id, fn) in self.want_start:
            self.want_start.discard((p.id, fn))
            start = True
        if start:
            p.queue_add([fn])
        try:
            os.remove(path)
        except OSError:
            pass
        self._notify(p, f"{p.name}: Datei ist am Drucker ✓",
                     f"„{fn}“ " + ("liegt in der Warteschlange – der Druckwächter startet den Druck." if start
                                   else "wurde hochgeladen (nur hochladen, kein Start)."))

    def _notify(self, p, title, text, prio="default"):
        try:
            if self.notifier:
                self.notifier.send("queue_add", title, text, "inbox_tray", prio)
        except Exception as e:
            log.debug("Orca-Meldung: %s", e)
