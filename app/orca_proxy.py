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
BIG = 1_000_000          # ab dieser Größe wird stückweise an den Drucker gesendet
CHUNK = 256 * 1024


class _Stream:
    """Datenstrom mit bekannter Länge: requests schickt dann Content-Length statt „Transfer-Encoding: chunked“
    (beides zusammen lehnt Moonraker/Tornado mit HTTP 400 ab)."""
    def __init__(self, gen, length):
        self.gen, self.length = gen, length

    def __iter__(self):
        return self.gen

    def __len__(self):
        return self.length


def _chunks(data, sent):
    def gen():
        mv = memoryview(data)
        for i in range(0, len(mv), CHUNK):
            part = mv[i:i + CHUNK]
            sent[0] = i + len(part)
            yield bytes(part)
    return _Stream(gen(), len(data))


def _multipart(fn, f, size):
    """(Content-Type, Länge, Datenstrom) für ein Moonraker-Upload (root=gcodes + Datei) ohne alles in den Speicher zu laden."""
    b = "----printhub" + os.urandom(8).hex()
    safe = fn.replace('"', "_").replace("\r", "").replace("\n", "")
    head = (f"--{b}\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{b}--\r\n".encode()

    def gen():
        yield head
        while True:
            c = f.read(CHUNK)
            if not c:
                break
            yield c
        yield tail
    n = len(head) + size + len(tail)
    return f"multipart/form-data; boundary={b}", n, _Stream(gen(), n)


class _Counting:
    """Datei-Hülle, die mitzählt, wie viel schon gelesen (= gesendet) wurde."""
    def __init__(self, f):
        self.f, self.n = f, 0

    def read(self, n=-1):
        b = self.f.read(CHUNK if n is None or n < 0 or n > CHUNK else n)
        self.n += len(b)
        return b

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
        self.deliver_at = None         # Haken aus main: (pid-Drucker, Datei) -> (Zeitpunkt, Text) bei geplantem Start
        self.on_queued = None          # Haken aus main: Datei ist in der Warteschlange (Startzeit eintragen)
        self.dropped = set()           # (pid, datei): in PrintHub aus der Warteschlange genommen
        self.on_start_now = None       # Haken aus main: Planung einer Datei aufheben („Jetzt“)
        threading.Thread(target=self._cache_loop, daemon=True).start()
        threading.Thread(target=self._resume_pending, daemon=True).start()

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
        big = body and len(body) > BIG
        if not big:
            r = requests.request(method, url, headers=h, data=body, timeout=(5, 300), allow_redirects=False)
        else:
            # Große Datei (Orca-Upload) stückweise senden: der Timeout gilt dann je Stück statt für die ganze Datei –
            # ein langsames WLAN am Drucker bricht so nicht mehr nach 300 s ab. Danach rechnet Moonraker noch (Metadaten).
            h.pop("Content-Length", None)
            t0, sent = time.time(), [0]
            mb = len(body) / 1e6
            log.info("[%s] Orca-Upload %.1f MB → %s …", p.id, mb, p.name)
            try:
                r = requests.request(method, url, headers=h, data=_chunks(body, sent), timeout=(5, 600), allow_redirects=False)
            except Exception as e:
                log.warning("[%s] Orca-Upload abgebrochen nach %.0f s (%.1f von %.1f MB gesendet): %s",
                            p.id, time.time() - t0, sent[0] / 1e6, mb, e)
                raise
            log.info("[%s] Orca-Upload %.1f MB in %.0f s (%.1f MB/s) – Antwort %s", p.id, mb, time.time() - t0,
                     mb / max(time.time() - t0, 0.1), r.status_code)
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
        self.dropped.discard((p.id, fn))
        path = os.path.join(self.inbox, f"{p.id}__{fn}")
        with open(path, "wb") as f:
            f.write(data)
        log.info("[%s] Orca-Datei angenommen (%s, %.1f MB, drucken=%s) – Drucker ist aus", p.id, fn, len(data) / 1e6, start)
        plan = None
        try:
            plan = self.deliver_at(p, fn) if self.deliver_at else None
        except Exception as e:
            log.warning("[%s] Planung für %s: %s", p.id, fn, e)
        if plan and plan[0] > time.time() + 60:
            self._schedule(p, fn, path, plan[0], plan[1])
        else:
            self._state(p, fn, f"📥 angenommen – {p.name} wird eingeschaltet")
            threading.Thread(target=self._deliver, args=(p, fn, path, start or bool(plan)), daemon=True).start()
        if octo:
            return {"done": True, "files": {"local": {"name": fn, "origin": "local"}}}
        return {"result": {"item": {"path": fn, "root": "gcodes"}, "print_started": False,
                           "print_queued": bool(start), "action": "create_file"}}

    # ---------- geplanter Start: erst kurz vorher einschalten ----------
    def _schedule(self, p, fn, path, at, text):
        pend = self.store.data.setdefault("orca_pending", {})
        pend[f"{p.id}:{fn}"] = {"pid": p.id, "fn": fn, "path": path, "at": at, "text": text}
        self._save()
        self._state(p, fn, f"🕒 geplant – {text}")
        self._notify(p, f"{p.name}: Druck geplant 🕒", f"„{fn}“ – {text}. {p.name} wird kurz vorher eingeschaltet.")
        threading.Thread(target=self._wait_and_deliver, args=(p, fn, path, at), daemon=True).start()

    def _wait_and_deliver(self, p, fn, path, at):
        key = f"{p.id}:{fn}"
        while True:
            e = (self.store.data.get("orca_pending") or {}).get(key)
            if not e or (p.id, fn) in self.dropped:
                return                        # zwischendurch entfernt
            at = e.get("at", at)
            if time.time() >= at:
                break
            time.sleep(min(5, max(1, at - time.time())))
        (self.store.data.get("orca_pending") or {}).pop(key, None)
        self._save()
        if not os.path.isfile(path):
            self._state(p, fn, None)
            return
        self._state(p, fn, f"📥 Startzeit naht – {p.name} wird eingeschaltet")
        self._deliver(p, fn, path, True)

    def inbox_action(self, pid, fn, action):
        """Aktion aus der Warteschlange von PrintHub für eine angenommene Datei (noch nicht am Drucker)."""
        p = self.printers.get(pid)
        key = (pid, fn)
        pend = self.store.data.get("orca_pending") or {}
        if action == "cancel":
            self.dropped.add(key)
            self.want_start.discard(key)
            pend.pop(f"{pid}:{fn}", None)
            with self.lock:
                if self.jobs.get(pid):
                    self.jobs[pid] = [j for j in self.jobs[pid] if j[0] != fn]
            path = os.path.join(self.inbox, f"{pid}__{fn}")
            try:
                os.remove(path)
            except OSError:
                pass
            self.inbox_state.pop(key, None)
            self._save()
            log.info("[%s] Orca-Datei %s aus der Warteschlange genommen", pid, fn)
            return "Entfernt ✓ – die Datei wird nicht an den Drucker geschickt"
        if action == "jetzt":
            e = pend.get(f"{pid}:{fn}")
            if not e:
                return "Wird bereits zugestellt …"
            e["at"] = 0
            self._save()
            if self.on_start_now:
                self.on_start_now(fn)
            return f"{p.name if p else pid} wird jetzt eingeschaltet …"
        raise ValueError("Bei Dateien, die noch nicht am Drucker sind, geht nur „Jetzt“ oder „Entfernen“")

    def _resume_pending(self):
        """Nach einem Neustart von PrintHub: geplante Dateien weiter abwarten."""
        time.sleep(10)
        for key, e in list((self.store.data.get("orca_pending") or {}).items()):
            p = self.printers.get(e.get("pid"))
            if not p or not os.path.isfile(e.get("path") or ""):
                (self.store.data.get("orca_pending") or {}).pop(key, None)
                continue
            self._state(p, e["fn"], f"🕒 geplant – {e.get('text', '')}")
            threading.Thread(target=self._wait_and_deliver, args=(p, e["fn"], e["path"], e["at"]), daemon=True).start()
        self._save()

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
                    if (p.id, fn_) in self.dropped:
                        self.dropped.discard((p.id, fn_))
                        continue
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
        size, t0 = os.path.getsize(path), time.time()
        with open(path, "rb") as f:
            cf = _Counting(f)
            # Multipart als Datenstrom (Timeout je Stück, nicht für die ganze Datei)
            enc = _multipart(fn, cf, size)
            try:
                r = requests.post(p.base + "/server/files/upload", headers={**p.headers, "Content-Type": enc[0]},
                                  data=enc[2], timeout=(5, 600))
            except Exception as e:
                log.warning("[%s] Zustellen von %s abgebrochen nach %.0f s (%.1f von %.1f MB): %s",
                            p.id, fn, time.time() - t0, cf.n / 1e6, size / 1e6, e)
                raise
        r.raise_for_status()
        log.info("[%s] %s zugestellt: %.1f MB in %.0f s", p.id, fn, size / 1e6, time.time() - t0)
        self._state(p, fn, None)
        log.info("[%s] Orca-Datei hochgeladen: %s", p.id, fn)
        if (p.id, fn) in self.want_start:
            self.want_start.discard((p.id, fn))
            start = True
        if start:
            res = p.queue_add([fn])
            if self.on_queued:
                try:
                    jobs = (res or {}).get("queued_jobs") or []
                    jid = next((j.get("job_id") for j in reversed(jobs) if os.path.basename(j.get("filename") or "") == fn), None)
                    planned = self.on_queued(p, fn, jid)
                    if planned:
                        start = "plan"
                except Exception as e:
                    log.warning("[%s] Startzeit für %s nicht eingetragen: %s", p.id, fn, e)
        try:
            os.remove(path)
        except OSError:
            pass
        self._notify(p, f"{p.name}: Datei ist am Drucker ✓",
                     f"„{fn}“ " + ("liegt in der Warteschlange – der Druckwächter startet zur geplanten Zeit." if start == "plan"
                                   else "liegt in der Warteschlange – der Druckwächter startet den Druck." if start
                                   else "wurde hochgeladen (nur hochladen, kein Start)."))

    def _notify(self, p, title, text, prio="default"):
        try:
            if self.notifier:
                self.notifier.send("queue_add", title, text, "inbox_tray", prio)
        except Exception as e:
            log.debug("Orca-Meldung: %s", e)
