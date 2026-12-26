"""Sendefenster auch für Bambu-Drucker (A1) über Bambuddy.

Orca ruft Plugins beim Senden an Bambu-Drucker nicht auf. Deshalb schickt Orca beim A1 an PrintHub
(„Drittanbieter-Druck-Host“, OctoPrint-Art, Adresse …/bambu/<drucker>): PrintHub hält die Datei zurück,
das Plugin öffnet im Hintergrund dasselbe Sendefenster, und erst nach „Senden“ gibt PrintHub die Datei mit
AMS-Zuordnung und Optionen an Bambuddy weiter.
"""
import base64
import logging
import os
import re
import threading
import time
import uuid
import zipfile

from .orca_send import parse_job, clean_prefs

log = logging.getLogger("printhub.orcabambu")

HEAD_BYTES = 600_000
TAIL_BYTES = 600_000
CLAIM_S = 90             # so lange gilt eine Datei als „Fenster ist offen“, bevor sie erneut angeboten wird
KEEP_S = 6 * 3600        # nicht abgeholte Dateien werden danach verworfen


def _excerpt_bytes(data):
    head = data[:HEAD_BYTES].decode("utf-8", "ignore")
    tail = data[-TAIL_BYTES:].decode("utf-8", "ignore") if len(data) > HEAD_BYTES else ""
    return head, tail


def read_job(path, plate=1):
    """G-Code (bzw. .gcode.3mf) auswerten: Filamente, Gramm, Zeit, Vorschaubild."""
    thumb = ""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            g = f"Metadata/plate_{plate}.gcode"
            if g not in names:
                g = next((n for n in names if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)), None)
            if not g:
                raise ValueError("Im 3MF steckt kein G-Code – in Orca „3MF statt G-Code“ und geslicte Platte senden")
            with z.open(g) as f:
                data = f.read()
            png = g[:-6] + ".png"
            if png in names:
                thumb = "data:image/png;base64," + base64.b64encode(z.read(png)).decode()
    else:
        with open(path, "rb") as f:
            data = f.read()
    head, tail = _excerpt_bytes(data)
    job = parse_job(head, tail)
    if thumb and not job.get("thumbnail"):
        job["thumbnail"] = thumb
    if WASTE_HOOK:
        WASTE_HOOK(os.path.basename(path).split("__", 1)[-1], data)
    return job


WASTE_HOOK = None        # aus main: (Dateiname, G-Code) → Abfall im Hintergrund auswerten


def _norm(n):
    n = re.sub(r"\.(gcode\.)?3mf$|\.gcode$", "", str(n or ""), flags=re.I)
    return re.sub(r"[^a-z0-9äöüß]+", "", n.lower())


class BambuInbox:
    def __init__(self, orca_send, printers, store, bambuddy, data_dir):
        self.os, self.printers, self.store, self.bb = orca_send, printers, store, bambuddy
        self.dir = os.path.join(data_dir, "orca-eingang", "bambu")
        os.makedirs(self.dir, exist_ok=True)
        self.cond = threading.Condition()
        self.claims = {}                 # Kennung → Zeit, seit das Fenster dafür offen ist
        self.bb_printer_id = None        # aus main: Druckername → Bambuddy-Drucker-ID
        self.plan_utc = None             # aus main: Planung → UTC-Zeit (ISO) bzw. None
        self.notify = None

    def _pending(self):
        return self.store.data.setdefault("orca_bambu", {})

    def _save(self):
        with self.store.lock:
            self.store._save()

    # ---------- von Orca ----------
    def accept(self, p, filename, data, plate=1):
        fn = re.sub(r"[\\/]+", "_", os.path.basename(filename or "druck.gcode.3mf")).strip() or "druck.gcode.3mf"
        tok = uuid.uuid4().hex[:12]
        path = os.path.join(self.dir, f"{tok}__{fn}")
        with open(path, "wb") as f:
            f.write(data)
        try:
            job = read_job(path, plate)
        except Exception as e:
            os.remove(path)
            raise ValueError(f"Datei nicht lesbar: {e}")
        with self.os._lock:
            self.os._jobs[tok] = (time.time(), job)
        self._pending()[tok] = {"pid": p.id, "path": path, "fn": fn, "plate": int(plate or 1), "t": time.time()}
        self._save()
        log.info("[%s] Orca-Datei für Bambu angenommen: %s (%.1f MB) – wartet auf das Sendefenster", p.id, fn, len(data) / 1e6)
        with self.cond:
            self.cond.notify_all()
        threading.Timer(60, self._unclaimed, args=(tok, p)).start()
        return tok, fn

    def _unclaimed(self, tok, p):
        """Nach 60 s noch von keinem Sendefenster abgeholt → Orca/Plugin läuft wohl nicht (oder Plugin aus)."""
        e = self._pending().get(tok)
        if not e or tok in self.claims or not self.notify:
            return
        log.warning("[%s] Orca-Datei „%s“ wartet seit 60 s auf das Sendefenster", p.id, e["fn"])
        try:
            self.notify("error", f"{p.name}: Datei wartet auf das PrintHub-Fenster ⚠",
                        f"„{e['fn']}“ kam aus Orca, aber kein Sendefenster hat sie geöffnet.\n"
                        "Läuft Orca mit dem Plugin „PrintHub Senden“ (Datei → Plugins → aktiviert)? Sobald es läuft, "
                        "öffnet sich das Fenster von selbst – die Datei wartet bis zu 6 Stunden.", "warning")
        except Exception as ex:
            log.debug("Warnung Bambu-Eingang: %s", ex)

    # ---------- Plugin holt ab ----------
    def next_pending(self, wait=25):
        """Älteste Datei, für die noch kein Fenster offen ist (wartet bis zu wait s)."""
        end = time.time() + min(max(wait, 0), 30)
        while True:
            self._cleanup()
            now = time.time()
            for tok, e in sorted(self._pending().items(), key=lambda kv: kv[1]["t"]):
                if now - self.claims.get(tok, 0) > CLAIM_S:
                    self.claims[tok] = now
                    p = self.printers.get(e["pid"])
                    return {"pending": tok, "printer": e["pid"], "printer_name": p.name if p else e["pid"], "name": e["fn"]}
            left = end - time.time()
            if left <= 0:
                return {}
            with self.cond:
                self.cond.wait(min(left, 5))

    def _cleanup(self):
        now = time.time()
        for tok, e in list(self._pending().items()):
            if now - e["t"] > KEEP_S:
                self.drop(tok, "nicht abgeholt")

    def touch(self, tok):
        if tok in self._pending():
            self.claims[tok] = time.time()

    def entry(self, tok):
        e = self._pending().get(tok)
        if not e:
            raise ValueError("Diese Datei liegt nicht mehr in PrintHub")
        return e

    def job_for(self, tok):
        e = self.entry(tok)
        with self.os._lock:
            c = self.os._jobs.get(tok)
        if c:
            return c[1]
        job = read_job(e["path"], e["plate"])
        with self.os._lock:
            self.os._jobs[tok] = (time.time(), job)
        return job

    def drop(self, tok, why="abgebrochen"):
        e = self._pending().pop(tok, None)
        self.claims.pop(tok, None)
        if e:
            try:
                os.remove(e["path"])
            except OSError:
                pass
            log.info("[%s] Orca-Datei %s verworfen (%s)", e["pid"], e["fn"], why)
        self._save()
        return {"ok": True}

    # ---------- Senden an Bambuddy ----------
    def send(self, tok, body):
        e = self.entry(tok)
        p = self.printers.get(e["pid"])
        if not p:
            raise ValueError("Drucker unbekannt")
        if not self.bb.enabled:
            raise ValueError("Bambuddy ist in PrintHub nicht eingerichtet")
        bbid = self.bb_printer_id(p.name) if self.bb_printer_id else None
        if not bbid:
            raise ValueError(f"{p.name} ist in Bambuddy nicht zu finden")
        job = self.job_for(tok)
        prefs = clean_prefs(body.get("prefs"))
        slots = p.slots()
        mapping = {}
        for k, v in (body.get("mapping") or {}).items():
            try:
                mapping[int(k)] = int(v)
            except (TypeError, ValueError):
                pass
        ams = []
        for f in job["filaments"]:
            if not f["used"]:
                ams.append(-1)
                continue
            h = mapping.get(f["id"])
            if h is None or h >= len(slots):
                raise ValueError(f"Filament {f['id'] + 1} hat keinen AMS-Slot")
            key = slots[h]["key"]
            m = re.fullmatch(r"ams(\d+)-(\d+)", key)
            ams.append(int(m.group(1)) * 4 + int(m.group(2)) if m else 255)      # 255 = externe Spule
        used = [a for a in ams if a >= 0]
        lib = self.bb.upload_library(e["path"], e["fn"])
        lid = lib.get("id") or (lib.get("file") or {}).get("id")
        if not lid:
            raise RuntimeError("Bambuddy hat keine Datei-ID zurückgegeben")
        q = {"library_file_id": int(lid), "printer_id": int(bbid), "plate_id": e["plate"], "ams_mapping": ams,
             "use_ams": any(a < 254 for a in used), "bed_levelling": "on" if prefs["leveling"] else "off",
             "flow_cali": "on" if prefs["flow"] else "off", "timelapse": bool(prefs["timelapse"]),
             "manual_start": False, "skip_filament_check": True}
        when = self.plan_utc(body.get("plan") or {}, job.get("seconds")) if self.plan_utc else None
        if when:
            q["scheduled_time"] = when
        guard = getattr(self, "guard_on", None)
        if when or (guard and guard()):
            q["manual_start"] = True        # Druckwächter startet (Druckfenster, Einschalten, Licht, Plattenprüfung)
        res = self.bb.queue_add(q)
        log.info("[%s] %s an Bambuddy übergeben (Warteschlange #%s, %s, AMS %s, Leveling %s, Flow %s, Zeitraffer %s%s)",
                 p.id, e["fn"], res.get("id"), "über Druckwächter" if q["manual_start"] else "Sofortstart", ams, q["bed_levelling"], q["flow_cali"], q["timelapse"],
                 f", Start {when}" if when else "")
        if body.get("printer"):
            self.store.data.setdefault("orca_prefs", {})[p.id] = prefs
        # für „Nochmal drucken“: dieselbe Bambuddy-Datei mit denselben Optionen (AMS, Leveling …)
        last = self.store.data.setdefault("bambu_last", {})
        last[_norm(e["fn"])] = {**{k: v for k, v in q.items() if k != "scheduled_time"}, "t": time.time(), "fn": e["fn"]}
        for k in sorted(last, key=lambda k: last[k].get("t", 0))[:-200]:
            last.pop(k, None)
        self._pending().pop(tok, None)
        self.claims.pop(tok, None)
        try:
            os.remove(e["path"])
        except OSError:
            pass
        self._save()
        return {"ok": True, "queue_id": res.get("id")}
