"""Klipper/Moonraker-Drucker (Snapmaker U1 mit 4 Werkzeugköpfen)."""
import logging
import re
import threading
import time
from collections import deque
from urllib.parse import quote

import requests

from .spoolman import norm_uid

from .camera import SnapshotCamera, UrlCamera
from .printer_base import BasePrinter

log = logging.getLogger("moonraker")

STATE_DE = {
    "standby": "Bereit", "printing": "Druckt", "paused": "Pausiert",
    "complete": "Fertig", "cancelled": "Abgebrochen", "error": "Fehler",
}
ACTIVE = {"printing", "paused"}
RE_GRAMS = re.compile(r";\s*filament used \[g\]\s*=\s*([0-9.,\s]+)")
RE_MM = re.compile(r";\s*filament used \[mm\]\s*=\s*([0-9.,\s]+)")
G_PER_MM_DEFAULT = 0.0024053 * 1.25      # 1,75 mm Filament, Dichte 1,25 g/cm³ (falls der Slicer keine mm angibt)


# Snapmaker U1: machine_state_manager.action_code → Arbeitsschritt (Icon, Text, kurz)
U1_ACTIONS = {
    1: ("🏠", "Referenzfahrt", "Homing"), 2: ("🔍", "Platte wird geprüft", "Platte"), 3: ("🔥", "Druckraum heizt vor", "Heizt"),
    128: ("⚡", "Fortsetzen nach Stromausfall", "Fortsetzen"), 130: ("▶", "Druck wird fortgesetzt", "Fortsetzen"),
    131: ("🧵", "Filament wird nachgefüllt", "Nachfüllen"), 132: ("🔄", "Köpfe werden geprüft", "Köpfe"),
    133: ("🧵", "Filament wird eingezogen", "Filament"), 134: ("💧", "Düse wird vorextrudiert", "Vorextrudieren"),
    135: ("⏏", "Filament wird entladen", "Entladen"), 136: ("🔍", "Bett wird abgetastet", "Bett"),
    192: ("🧽", "Düse 1 reinigen", "Reinigen"), 193: ("🧽", "Düse 2 reinigen", "Reinigen"),
    194: ("🧽", "Düse 3 reinigen", "Reinigen"), 195: ("🧽", "Düse 4 reinigen", "Reinigen"),
    196: ("📏", "Versatz Kopf 1 messen", "Kalibrieren"), 197: ("📏", "Versatz Kopf 2 messen", "Kalibrieren"),
    198: ("📏", "Versatz Kopf 3 messen", "Kalibrieren"), 199: ("📏", "Versatz Kopf 4 messen", "Kalibrieren"),
    200: ("🧽", "Düse wird gereinigt", "Reinigt"), 201: ("❄", "Düse kühlt ab", "Abkühlen"),
    256: ("📐", "Bett wird vermessen", "Bett-Mesh"), 257: ("🔥", "Bett heizt vor", "Heizt"), 258: ("📐", "Bett-Vorscan", "Bett-Mesh"),
    320: ("💧", "Flusskalibrierung Kopf 1", "Fluss"), 321: ("💧", "Flusskalibrierung Kopf 2", "Fluss"),
    322: ("💧", "Flusskalibrierung Kopf 3", "Fluss"), 323: ("💧", "Flusskalibrierung Kopf 4", "Fluss"),
    384: ("〰", "Vibrationsausgleich", "Vibration"),
    576: ("🧵", "Filament wird geladen", "Laden"), 640: ("⏏", "Filament wird entladen", "Entladen"),
    -1: ("🔥", "Bett heizt", "Heizt"), -4: ("🔥", "Düse heizt", "Heizt"), -5: ("🔄", "Kopfwechsel", "Kopfwechsel"),
    -6: ("⚙️", "Vorbereitung", "Vorbereitung"),
}


def u1_stage_info(code):
    if code in (None, 0):
        return None
    ic, txt, kurz = U1_ACTIONS.get(code, ("⚙️", f"Arbeitsschritt {code}", "Vorbereitung"))
    return {"code": code, "icon": ic, "text": txt, "short": kurz, "pause": False}


def _de1(v):
    return f"{v:.1f}".replace(".", ",")


def parse_gcode_grams(text: str, rx=RE_GRAMS):
    """Liest '; filament used [g] = 1.2, 0.0, 3.4' (OrcaSlicer/Snapmaker Orca/PrusaSlicer)."""
    m = None
    for m in rx.finditer(text):
        pass
    if not m:
        return None
    vals = []
    for v in m.group(1).split(","):
        v = v.strip()
        if v:
            try:
                vals.append(float(v))
            except ValueError:
                vals.append(0.0)
    return vals


class MoonrakerPrinter(BasePrinter):
    type = "moonraker"

    def __init__(self, cfg, store, spoolman):
        super().__init__(cfg, store, spoolman)
        port = cfg.get("port", 7125)
        self.base = f"http://{cfg['host']}:{port}"
        self.channels = int(cfg.get("channels", 4))
        self.headers = {"X-Api-Key": cfg["api_key"]} if cfg.get("api_key") else {}
        self.s = requests.Session()
        self.status_data = {}
        self.last_state = None
        self._head_t = None
        self._head_cur = None
        self._head_saved = 0
        self.light_pin = cfg.get("light_pin")   # z. B. "caselight" (output_pin) oder "led cavity_led"
        web = f"http://{cfg['host']}:{cfg.get('web_port', 80)}"
        if cfg.get("camera_url"):
            self.camera = UrlCamera(cfg["camera_url"])
        elif cfg.get("camera", True):
            self.camera = SnapshotCamera(web, self.base, self.headers)
        else:
            self.camera = None

    def busy_reason(self):
        """Grund, den Strom jetzt NICHT wegzunehmen – oder None.
        „update“: Moonraker meldet ein laufendes Update. „offline“: Drucker antwortet nicht, obwohl er Strom hat –
        das ist beim Hochfahren und bei Firmware-Updates so (bis 30 min warten). „startet“: Klipper fährt gerade hoch."""
        now = time.time()
        if not self.online:
            self._off_since = getattr(self, "_off_since", None) or now
            return "offline" if now - self._off_since < 1800 else None
        self._off_since = None
        try:
            r = self.s.get(self.base + "/machine/update/status", headers=self.headers, timeout=4)
            if r.ok and (r.json().get("result") or {}).get("busy"):
                return "update"
        except Exception:
            pass
        try:
            r = self.s.get(self.base + "/server/info", headers=self.headers, timeout=4)
            if r.ok and (r.json().get("result") or {}).get("klippy_state") == "startup":
                return "startet"
        except Exception:
            pass
        return None

    def _extruders(self):
        return ["extruder"] + [f"extruder{i}" for i in range(1, self.channels)]

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        objs = ["print_stats", "virtual_sdcard", "heater_bed", "toolhead", "fan", "gcode_move", "motion_report",
                "display_status"] + self._extruders()
        if self.light_pin:
            objs.append(self._light_obj())
        # Snapmaker U1 & Co.: Filament je Kopf (RFID), Lüfter je Kopf, Bauraum – nur abfragen, was es gibt.
        # War der Drucker beim Start von PrintHub aus (oder Klipper noch nicht bereit), ist die Liste leer →
        # nach jedem Wiederverbinden neu suchen, sonst fehlen Bauraum-Lüfter, RFID, Arbeitsschritte usw. bis zum Neustart.
        base_objs = list(objs)

        def build():
            self._extra = self._find_extras()
            return self.base + "/printer/objects/query?" + "&".join(quote(o, safe="_") for o in base_objs + self._extra)
        url = build()
        last_try = time.time()
        while True:
            try:
                if (not self._extra and time.time() - last_try > 30) or (not self.online and self._extra == []):
                    last_try = time.time()
                    url = build()
                    if self._extra:
                        log.info("[%s] Zusatz-Objekte gefunden: %s", self.id, ", ".join(self._extra))
                r = self.s.get(url, headers=self.headers, timeout=5)
                r.raise_for_status()
                self.handle_status(r.json()["result"]["status"])
                self.online = True
                self.last_error = ""
                time.sleep(1 if self.last_state in ("printing", "paused") else 2)
            except Exception as e:
                if self.online:
                    log.warning("[%s] nicht erreichbar: %s", self.id, e)
                self.online = False
                self.last_error = f"Nicht erreichbar: {e.__class__.__name__}"
                time.sleep(10)

    def _slicer_estimate(self, fn):
        """Geschätzte Druckzeit des Slicers (s) aus den Datei-Metadaten – einmal je Datei, im Hintergrund geholt."""
        if not fn:
            return None
        c = getattr(self, "_est", None)
        if c and c[0] == fn:
            return c[1]
        self._est = (fn, None)

        def fetch():
            try:
                r = self.s.get(self.base + "/server/files/metadata", params={"filename": fn}, headers=self.headers, timeout=10)
                est = (r.json().get("result") or {}).get("estimated_time")
                if est:
                    self._est = (fn, float(est))
            except Exception as e:
                log.debug("[%s] Slicer-Schätzung: %s", self.id, e)
        threading.Thread(target=fetch, daemon=True).start()
        return None

    def _find_extras(self):
        try:
            r = self.s.get(self.base + "/printer/objects/list", headers=self.headers, timeout=5)
            have = set(r.json()["result"]["objects"])
        except Exception:
            return []
        want = ["print_task_config", "filament_detect", "temperature_sensor cavity", "fan_generic exhaust_fan", "fan_generic circulation_fan",
                "fan_generic cavity_fan", "purifier", "machine_state_manager"]
        for i in range(self.channels):
            want += [f"heater_fan e{i}_nozzle_fan", f"fan_generic e{i}_fan"]
        return [o for o in want if o in have]

    def _part_fan(self, st, n):
        """Bauteillüfter von Kopf n: Kopf 0 = „fan“, sonst fan_generic eN_fan (Snapmaker U1)."""
        o = st.get("fan") if n == 0 else st.get(f"fan_generic e{n}_fan")
        if o is None and n != 0:
            o = st.get("fan")
        return round((o or {}).get("speed", 0) * 100) if o else None

    def _hot_fan(self, st, n):
        o = st.get(f"heater_fan e{n}_nozzle_fan")
        return round(o.get("speed", 0) * 100) if o else None

    def _track_heads(self, st, state):
        """Druckzeit und Werkzeugwechsel pro Kopf mitzählen (für Statistik/Wartung)."""
        now = time.time()
        th = (st.get("toolhead") or {}).get("extruder")
        cur = f"T{(th or 'extruder').replace('extruder', '') or '0'}" if th else None
        heads = self.store.data.setdefault("heads", {}).setdefault(self.id, {})
        try:
            self._track_stage(st, state, self._stage_temps(st))
        except Exception as e:
            log.debug("[%s] Ablauf: %s", self.id, e)
        try:
            self._flush_filament_cfg(state)
        except Exception as e:
            log.debug("[%s] Filament nachholen: %s", self.id, e)
        try:
            self._track_measure(st, state, cur)
        except Exception as e:
            log.debug("[%s] Verbrauch messen: %s", self.id, e)
        th_ = st.get("toolhead") or {}
        # nicht während PrintHub selbst fährt: das X/Y-Homing des U1 markiert Z kurz als referenziert (z_hop ab 0)
        if not getattr(self, "_posing", False) and "xyz" in "".join(sorted((th_.get("homed_axes") or "").lower())) \
                and (th_.get("position") or [None] * 3)[2] is not None:
            pz = self.store.data.setdefault("park_z", {})      # letzte sichere Betthöhe (für Prüfung nach dem Einschalten)
            z_ = round(float(th_["position"][2]), 1)
            if abs((pz.get(self.id) if pz.get(self.id) is not None else -99) - z_) >= 0.5:
                pz[self.id] = z_
                po = self.store.data.get("park_ok") or {}
                if po.get(self.id) is not None and abs(po[self.id] - z_) >= 0.2:
                    po.pop(self.id, None)                      # Bett bewegt → Parkhöhe nicht mehr gültig
                self._head_saved = 0                           # gleich speichern (Strom kann jederzeit weg sein)
        if state == "printing":
            # höchste Z-Höhe des Drucks merken: so weit darf das Bett bei der Plattenprüfung nie hochfahren
            z = ((st.get("gcode_move") or {}).get("gcode_position") or [0, 0, 0])[2]
            mz = self.store.data.setdefault("max_z", {})
            prog = (st.get("virtual_sdcard") or {}).get("progress") or 0
            # nur zählen, während wirklich extrudiert wird: der End-G-Code fährt das Bett noch vor 99,5 % ganz runter
            # (sonst „letzte Druckhöhe 200 mm“ bei einem 20-mm-Würfel)
            # Extrusion seit der LETZTEN Abfrage (nicht „in den letzten Sekunden“): PRINT_END zieht das Bett kurz nach
            # der letzten Extrusion auf Z200. Dazu: Höhe wächst schichtweise – Sprünge > 3 mm sind Fahrbewegungen.
            pos = (st.get("toolhead") or {}).get("position") or []
            e_now = float(pos[3]) if len(pos) > 3 and pos[3] is not None else None
            e_prev, self._mz_e = getattr(self, "_mz_e", None), e_now
            extruding = e_now is not None and e_prev is not None and e_now - e_prev > 0.05
            layer = ((st.get("print_stats") or {}).get("info") or {}).get("current_layer")
            cur_max = mz.get(self.id) or 0
            if z and z < 400 and 0.01 < prog < 0.995 and extruding and (layer is None or layer >= 1) \
                    and z > cur_max + 0.5 and (cur_max <= 0 or z <= cur_max + 3):
                mz[self.id] = round(z, 1)
        if state == "printing" and cur and ((st.get("print_stats") or {}).get("info") or {}).get("current_layer"):
            job = self.store.get_job(self.id)
            if job is not None and job.get("tc_head") != cur:
                if job.get("tc_head"):
                    job["toolchanges"] = (job.get("toolchanges") or 0) + 1
                else:
                    job.setdefault("toolchanges", 0)
                job["tc_head"] = cur
                self.store.set_job(self.id, job)
        if state == "printing" and cur:
            h = heads.setdefault(cur, {"sec": 0.0, "changes": 0})
            if self._head_t and self._head_cur:
                heads.setdefault(self._head_cur, {"sec": 0.0, "changes": 0})["sec"] += min(30, now - self._head_t)
            if self._head_cur and cur != self._head_cur:
                h["changes"] += 1
            self._head_cur, self._head_t = cur, now
        else:
            self._head_t = None
        if now - self._head_saved > 60:
            self._head_saved = now
            with self.store.lock:
                self.store._save()

    def handle_status(self, st):
        with self.lock:
            self.status_data = st
        ps = st.get("print_stats", {})
        state = ps.get("state")
        try:
            self._track_heads(st, state)
        except Exception as e:
            log.debug("Kopfzeiten: %s", e)
        prev = self.last_state
        self.last_state = state
        progress = self._progress(st, ps)
        if state == "paused" and prev is not None and prev != "paused":
            why = self._pause_reason(st, ps)
            self.notify("pause", "Druck pausiert ⏸", ps.get("filename", "") + (f"\nGrund: {why}" if why else ""),
                        "pause_button", "high", buttons=self.ctl_buttons())
        if state == "error" and prev != "error":
            self.notify("error", "Druckerfehler ⚠", ps.get("message") or "Klipper meldet einen Fehler", "rotating_light", "urgent")
            self.note_job_error((ps.get("message") or "Klipper-Fehler")[:120])
        job = self.store.get_job(self.id)
        if state in ACTIVE:
            if job is None and prev not in ACTIVE and prev is not None and self.start_gate \
                    and not self.start_gate(self, ps.get("filename") or ""):
                # Start ohne Freigabe (z. B. aus der Snapmaker-App, die an SDCARD_PRINT_FILE vorbeigeht) → sofort abbrechen
                fn = ps.get("filename") or ""
                threading.Thread(target=self._gate_cancel, args=(fn,), daemon=True).start()
            elif job is None and prev not in ACTIVE:
                hm = (st.get("print_task_config") or {}).get("extruder_map_table")
                extra = {"filename": ps.get("filename", "")}
                if isinstance(hm, list) and hm:
                    extra["head_map"] = hm[:32]
                self.store.data.setdefault("max_z", {})[self.id] = 0     # neue Höhe messen …
                threading.Thread(target=self._max_z_from_meta, args=(ps.get("filename") or "",), daemon=True).start()
                self.fan_override = {}                                     # neuer Druck: Automatik gilt wieder
                self.job_started(ps.get("filename") or "Druck", extra)
            elif job is not None:
                pd = ps.get("print_duration") or 0
                rem = self._remaining_s(ps, progress) if progress is not None else None
                self.update_progress(progress, rem)
                if self.prep_seconds() and job.get("prep_s") is None:
                    job["prep_s"] = self.prep_seconds()
                    self.store.set_job(self.id, job)
                self.track_layer((ps.get("info") or {}).get("current_layer"))
                self._track_extrusion(st)
                self._grab_end_shot(progress)
        elif job is not None and state in ("complete", "cancelled", "error", "standby"):
            self.job_ended(state == "complete", progress)

    def object_height(self, fn):
        """Höhe des Objekts laut Slicer (Moonraker-Metadaten) oder None."""
        try:
            h = float((self.file_meta(fn) or {}).get("object_height") or 0)
            if 0 < h < 400:
                return h
        except Exception:
            pass
        # Moonraker auf dem U1 liefert bei Orca-Dateien keine Höhe → selbst im Dateikopf nachsehen
        # (OrcaSlicer schreibt „; max_z_height: 50.05“ in den HEADER_BLOCK)
        try:
            r = self.s.get(self.base + "/server/files/gcodes/" + quote(fn), headers={**(self.headers or {}),
                           "Range": "bytes=0-32767"}, timeout=10, stream=True)
            head = r.raw.read(32768, decode_content=True).decode("utf-8", "ignore") if r.ok else ""
            r.close()
            m = re.search(r"max_z_height\s*[:=]\s*([0-9.]+)", head)
            if m and 0 < float(m.group(1)) < 400:
                return float(m.group(1))
        except Exception:
            pass
        return None

    def _max_z_from_meta(self, fn):
        """… und gleich die Objekthöhe laut Slicer als „letzte Druckhöhe“ setzen (sicher: bei Abbruch eher zu hoch)."""
        h = self.object_height(fn)
        if h:
            mz = self.store.data.setdefault("max_z", {})
            mz[self.id] = max(mz.get(self.id) or 0, round(h, 1))

    def _track_extrusion(self, st):
        """Merkt, wann zuletzt wirklich extrudiert wurde (E-Position wächst). Ein Bild gilt erst als „vom Druck“,
        wenn danach noch weiter extrudiert wurde – so landet kein Bild vom End-G-Code (Kopf parkt, Bett fährt runter)."""
        pos = (st.get("toolhead") or {}).get("position") or []
        if len(pos) < 4 or pos[3] is None:
            return
        now, e = time.time(), float(pos[3])
        last = getattr(self, "_last_e", None)
        self._last_e = e
        if last is not None and e - last > 0.05:
            self._extr_t = now
            pend = getattr(self, "_pend_shots", [])
            ok = [s for s in pend if s[0] < now - 0.8]
            if ok:
                self._last_shot = ok[-1]
                self._pend_shots = [s for s in pend if s[0] >= now - 0.8]

    def end_photo(self):
        """Endfoto: hat das Park-Makro beim Druckende geparkt (Kopf vorne, Bett auf Referenzhöhe), ein frisches Bild
        mit Licht von dort – das zeigt das ganze Teil. Sonst wie bisher das letzte Bild aus dem Druck.
        Läuft im Meldungs-Thread (wartet dort bis 45 s), nicht in der Abfrage-Schleife."""
        fallback = super().end_photo()
        if not hasattr(self, "_endshot_lock"):
            self._endshot_lock = threading.Lock()

        def shot():
            with self._endshot_lock:
                c = getattr(self, "_park_shot", None)
                if c and time.time() - c[0] < 600:
                    return c[1]
                jpg = self._park_snapshot()
                if jpg:
                    self._park_shot = (time.time(), jpg)
                    return jpg
            return fallback()
        return shot

    def _park_snapshot(self):
        end = time.time() + 45
        while time.time() < end:
            m = self.park_macro()
            if m is None or not m.get("on"):
                return None                       # kein Makro / Parken aus → altes Verhalten
            if float(m.get("geparkt", -1) or -1) >= 0:
                break
            time.sleep(2)
        else:
            log.info("[%s] Endfoto: Makro hat nicht geparkt – nehme letztes Bild aus dem Druck", self.id)
            return None
        was = None
        try:
            was = self.light_state()
            if was is False:
                self.set_light(True)
        except Exception:
            was = None
        try:
            time.sleep(3)                         # Licht/Belichtung einschwingen lassen
            jpg = self.camera.snapshot()
            if jpg:
                log.info("[%s] Endfoto aus der Parkposition aufgenommen", self.id)
            return jpg
        except Exception as e:
            log.info("[%s] Endfoto aus der Parkposition fehlgeschlagen: %s", self.id, e)
            return None
        finally:
            if was is False:
                try:
                    self.set_light(False)
                except Exception:
                    pass

    def _grab_end_shot(self, progress):
        """Kamera sitzt beim U1 am Druckkopf: ab 90 % regelmäßig ein Bild merken, solange der Kopf noch druckt."""
        if not self.camera or not progress or progress < 0.9 or getattr(self, "_shot_busy", False):
            return
        if time.time() - getattr(self, "_extr_t", 0) > 2.5:     # gerade keine Extrusion (Wechsel, Parken, Ende)
            return
        last = max(getattr(self, "_last_shot", None) or (0, None), *(getattr(self, "_pend_shots", None) or [(0, None)]),
                   key=lambda s: s[0])
        if time.time() - last[0] < (10 if progress >= 0.97 else 45):
            return
        self._shot_busy = True

        def run():
            try:
                jpg = self.camera.snapshot()
                if jpg:   # Zeitpunkt erst nach dem Bild: es zählt nur, wenn danach noch extrudiert wird
                    self._pend_shots = (getattr(self, "_pend_shots", []) + [(time.time(), jpg)])[-3:]
            except Exception as e:
                log.debug("[%s] Bild kurz vor Schluss: %s", self.id, e)
            finally:
                self._shot_busy = False
        threading.Thread(target=run, daemon=True).start()

    # --- Filamentbedarf aus der G-Code-Datei ------------------------------------
    def load_filament_usage(self, job):
        fn = job.get("filename") or job.get("name")
        grams = None
        # 1) Moonraker-Metadaten (falls die Version Einzelgewichte liefert)
        try:
            r = self.s.get(self.base + "/server/files/metadata", params={"filename": fn}, headers=self.headers, timeout=10)
            if r.ok:
                md = r.json().get("result", {})
                thumbs = sorted(md.get("thumbnails") or [], key=lambda t: t.get("width", 0) * t.get("height", 0))
                if thumbs and thumbs[-1].get("relative_path"):
                    folder = fn.rsplit("/", 1)[0] + "/" if "/" in fn else ""
                    tr = self.s.get(self.base + "/server/files/gcodes/" + quote(folder + thumbs[-1]["relative_path"]),
                                    headers=self.headers, timeout=10)
                    if tr.ok:
                        job["thumb"] = self.save_media("modell", tr.content, "png")
                fw = md.get("filament_weights")
                if isinstance(fw, list) and fw:
                    grams = [float(x or 0) for x in fw]
        except Exception:
            pass
        # 2) Ende der G-Code-Datei lesen (dort steht die Slicer-Zusammenfassung, auch die Millimeter)
        mm = None
        try:
            g2, mm = self._summary_from_gcode(fn)
            if grams is None:
                grams = g2
        except Exception as e:
            if grams is None:
                raise
            log.debug("[%s] Slicer-Millimeter nicht gelesen: %s", self.id, e)
        if grams is None:
            raise ValueError("Keine Angabe 'filament used [g]' im G-Code gefunden")
        # Snapmaker U1: der Drucker ordnet Slicer-Filament → Kopf frei zu (print_task_config.extruder_map_table,
        # z. B. [1, 3, 2, 0] = Filament 1 auf T1, Filament 2 auf T3 …). Ohne Tabelle: Filament 1 → T0 usw.
        m = self._map_table(job)
        out, mm_t = {}, {}
        for i, g in enumerate(grams):
            if g <= 0:
                continue
            h = m[i] if m and i < len(m) and isinstance(m[i], int) and 0 <= m[i] < self.channels else i
            if h < self.channels:
                out[f"T{h}"] = out.get(f"T{h}", 0) + g
                if mm and i < len(mm) and mm[i] > 0:
                    mm_t[f"T{h}"] = mm_t.get(f"T{h}", 0) + mm[i]
        # Gramm pro mm je Kopf – genau wie der Slicer rechnet (Dichte des jeweiligen Filaments)
        job["gpm"] = {k: out[k] / v for k, v in mm_t.items() if v > 0 and out.get(k)}
        return list(out.items())

    def _map_table(self, job):
        """Zuordnung Filament → Kopf; beim Druckstart gemerkt, damit sie zum Druck passt."""
        if job.get("head_map"):
            return job["head_map"]
        with self.lock:
            m = (self.status_data.get("print_task_config") or {}).get("extruder_map_table")
        if isinstance(m, list) and m:
            job["head_map"] = m[:self.channels * 8]
            return job["head_map"]
        return None

    def _grams_from_gcode(self, fn):
        return self._summary_from_gcode(fn)[0]

    def _summary_from_gcode(self, fn):
        """(Gramm je Filament, Millimeter je Filament) aus der Slicer-Zusammenfassung."""
        url = self.base + "/server/files/gcodes/" + quote(fn)
        tail_size = 400_000
        r = self.s.get(url, headers={**self.headers, "Range": f"bytes=-{tail_size}"}, stream=True, timeout=30)
        r.raise_for_status()
        tail = deque(maxlen=tail_size // 8192 + 2)
        for chunk in r.iter_content(8192):
            tail.append(chunk)
        text = b"".join(tail).decode("utf-8", "ignore")
        grams, mm = parse_gcode_grams(text), parse_gcode_grams(text, RE_MM)
        if (grams is None or mm is None) and r.status_code == 206:
            # Zusammenfassung steht evtl. im Kopf (PrusaSlicer-Stil)
            r2 = self.s.get(url, headers={**self.headers, "Range": "bytes=0-200000"}, timeout=30)
            head = r2.content.decode("utf-8", "ignore")
            grams = grams if grams is not None else parse_gcode_grams(head)
            mm = mm if mm is not None else parse_gcode_grams(head, RE_MM)
        return grams, mm

    # --- tatsächlich geförderte Menge je Kopf -----------------------------------
    def _track_measure(self, st, state, cur):
        """print_stats.filament_used (mm, seit Druckbeginn, alle Köpfe) mitzählen und dem aktiven Kopf zuordnen."""
        if state not in ACTIVE or not cur:
            return
        fu = (st.get("print_stats") or {}).get("filament_used")
        job = self.store.get_job(self.id)
        if fu is None or not job:
            return
        fu = float(fu)
        m = getattr(self, "_meas", None)
        if not m or m.get("started") != job.get("started"):
            m = self._meas = {"started": job.get("started"), "mm": dict(job.get("meas_mm") or {}),
                              "last": job.get("meas_last"), "saved": time.time()}
            if m["last"] is None and not m["mm"]:
                if time.time() - (job.get("started") or 0) < 180:
                    m["mm"][cur] = max(0.0, fu)        # gerade erst gestartet: bisher Gefördertes gehört dazu
                else:
                    job["meas_incomplete"] = True      # PrintHub kam mitten im Druck dazu → Slicer-Wert nehmen
                    self.store.set_job(self.id, job)
                m["last"] = fu
                return
        d = fu - (m["last"] if m["last"] is not None else fu)
        now = time.time()
        dt, m["t"] = now - (m.get("t") or now), now
        m["last"] = fu
        # mehr als ~25 mm/s Filament kann kein Kopf fördern → Sprung (z. B. E-Position beim Kopfwechsel) ignorieren
        if 0 < d <= max(60.0, dt * 25):
            m["mm"][cur] = m["mm"].get(cur, 0.0) + d
        elif d > 0:
            m["jumps"] = m.get("jumps", 0) + 1
            log.info("[%s] Verbrauch messen: Sprung %.0f mm in %.0f s ignoriert", self.id, d, dt)
        if time.time() - m["saved"] > 30:
            m["saved"] = time.time()
            job["meas_mm"] = {k: round(v, 1) for k, v in m["mm"].items()}
            job["meas_last"] = fu
            self.store.set_job(self.id, job)

    def actual_usage(self, job, success):
        """U1: wirklich geförderte Millimeter je Kopf × Gramm/mm des Slicers."""
        if job.get("meas_incomplete"):
            return None
        m = getattr(self, "_meas", None)
        mm = dict(m["mm"]) if m and m.get("started") == job.get("started") else dict(job.get("meas_mm") or {})
        if sum(mm.values()) < 5:
            return None
        gpm = job.get("gpm") or {}
        out = [(k, v * gpm.get(k, G_PER_MM_DEFAULT)) for k, v in mm.items() if v > 0.5]
        meas = sum(g for _, g in out)
        slicer = sum(g for _, g in (job.get("filaments") or []))
        if slicer > 0 and ((success and not (0.5 <= meas / slicer <= 2.0)) or (not success and meas > slicer * 1.3)):
            log.warning("[%s] Gemessen %.1f g passt nicht zum Slicer (%.1f g) – nehme Slicer-Wert", self.id, meas, slicer)
            return None
        job["usage_note"] = f"gemessen · Slicer {_de1(slicer)} g" if success else "gemessen bis zum Abbruch"
        log.info("[%s] Verbrauch gemessen: %s (Slicer %.1f g)", self.id,
                 {k: round(g, 1) for k, g in out}, slicer)
        return out

    # --- Slots / Status --------------------------------------------------------
    def slots(self):
        """Ein Slot je Kopf; Material/Farbe/Hersteller meldet der U1 selbst (RFID oder am Display eingestellt)."""
        with self.lock:
            tc = self.status_data.get("print_task_config") or {}
        def at(k, i, d=None):
            v = tc.get(k)
            return v[i] if isinstance(v, list) and i < len(v) else d
        out = []
        for i in range(self.channels):
            exist = at("filament_exist", i, True)
            rgba = at("filament_color_rgba", i) or ""
            mat = " ".join(x for x in (at("filament_type", i) or "", at("filament_sub_type", i) or "") if x and x != "NONE")
            out.append({"key": f"T{i}", "label": f"Kopf {i + 1} (T{i})",
                        "material": mat if exist else "", "color": ("#" + rgba[:6]) if exist and len(rgba) >= 6 else "",
                        "vendor": (at("filament_vendor", i) or "") if exist else "",
                        "rfid": bool(at("filament_official", i)) if exist else False,
                        "printer_spool": at("filament_spool_id", i) or 0,
                        "card_uid": self.card_uid(i)})
        return out

    def card_uid(self, i):
        """Nummer des NFC-Tags, den der U1 am Kopf i gelesen hat (filament_detect.info[i].CARD_UID, Liste von Bytes) –
        geht auch ohne die Spoolman-Integration des U1. Leer, wenn kein Tag erkannt (dann den Kopf NICHT leeren)."""
        with self.lock:
            info = (self.status_data.get("filament_detect") or {}).get("info")
        if not isinstance(info, list) or i >= len(info) or not isinstance(info[i], dict):
            return ""
        return norm_uid(info[i].get("CARD_UID"))

    U1_TYPES = ("PETG", "PLA", "ABS", "ASA", "TPU", "PVA", "PC", "PA", "PET", "HIPS", "PP")

    def set_slot_filament(self, key, spool):
        """Spule am Kopf hinterlegen – ohne die Spoolman-Integration des U1 (deren SET_SPOOL_ID gibt es nur mit ihr):
        SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER=n VENDOR=… FILAMENT_TYPE=… FILAMENT_COLOR_RGBA=… FILAMENT_SPOOL_ID=x FORCE=1.
        Hersteller/Typ wie in Spoolman, damit OrcaSlicer beim Filament-Sync das passende Profil findet.
        Leeren: FILAMENT_SPOOL_ID=0 – die Verknüpfung Tag ↔ Spule (card_uids in Spoolman) bleibt dabei erhalten.
        Original-Snapmaker-Chips werden nie überschrieben (der Befehl setzt sonst „official“ zurück).
        Ist der U1 aus oder druckt, wird es beim nächsten Einschalten bzw. nach dem Druck nachgeholt (Rückgabe: Hinweis)."""
        n = int(key[1:])
        sid = int((spool or {}).get("id") or 0)
        pend = self.__dict__.setdefault("_cfg_pending", {})
        try:
            sl = next((x for x in self.slots() if x["key"] == f"T{n}"), {})
        except Exception:
            sl = {}
        if sl.get("rfid") and (not spool or "snapmaker" in (spool.get("vendor") or "").lower()):
            pend.pop(n, None)
            log.info("[%s] Kopf %s: Original-Snapmaker-Chip – am U1 nichts geändert (Spule nur in PrintHub)", self.id, key)
            return None
        cmd = f"SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={n}"
        if spool:
            try:
                cmd = self._filament_cfg_cmd(n, spool)
            except ValueError as e:
                log.info("[%s] Kopf %s: %s", self.id, key, e)
        cmd += f" FILAMENT_SPOOL_ID={sid} FORCE=1"
        cmds = [cmd]
        orca = getattr(self, "orca", None)
        if not self.online:
            pend[n] = cmds
            log.info("[%s] Kopf %s: U1 aus – wird beim Einschalten eingestellt", self.id, key)
            if orca and spool and "FILAMENT_TYPE=" in cmd:   # damit Orcas Filament-Sync die Zuweisung jetzt schon sieht
                try:
                    kv = dict(x.split("=", 1) for x in cmd.split()[1:] if "=" in x)
                    orca.note_assignment(self, n, spool, kv.get("VENDOR", ""), kv.get("FILAMENT_TYPE", ""),
                                         kv.get("FILAMENT_COLOR_RGBA", ""))
                except Exception as e:
                    log.debug("[%s] Orca-Zwischenspeicher: %s", self.id, e)
            return f"{self.name} ist aus – der Kopf wird beim nächsten Einschalten eingestellt"
        with self.lock:
            busy = ((self.status_data.get("print_stats") or {}).get("state") or "") in ("printing", "paused")
        if busy:
            pend[n] = cmds
            log.info("[%s] Kopf %s: am U1 nach dem Druck setzen (Spule #%s)", self.id, key, sid or "–")
            return None
        try:
            self._script(cmd)
            pend.pop(n, None)
            log.info("[%s] Kopf %s am U1 gesetzt: %s", self.id, key, cmd.split(" ", 1)[1])
        except requests.exceptions.ConnectionError:
            pend[n] = cmds
            return f"{self.name} nicht erreichbar – der Kopf wird eingestellt, sobald er wieder da ist"
        except requests.exceptions.HTTPError as e:
            msg = ""
            try:
                msg = (e.response.json().get("error") or {}).get("message") or ""
            except Exception:
                pass
            log.warning("[%s] Kopf %s am Drucker nicht gesetzt: %s", self.id, key, msg or e)
            return "Zugewiesen ✓ – am U1 nicht übernommen" + (f" ({msg.split(']')[-1].strip()[:80]})" if msg else "")
        return None

    sm_integration = None      # bucht der U1 selbst in Spoolman? (Moonraker-Komponente [spoolman] aktiv)

    def check_spoolman_integration(self):
        """Moonraker /server/spoolman/status: gibt es nur, wenn die Spoolman-Integration am Drucker an ist – dann bucht der
        Drucker den Verbrauch selbst. Zusammen mit „Verbrauch an Spoolman buchen“ in PrintHub wäre das doppelt."""
        if not self.online:
            return self.sm_integration
        try:
            r = self.s.get(self.base + "/server/spoolman/status", headers=self.headers, timeout=5)
            self.sm_integration = r.status_code == 200
        except Exception:
            pass
        return self.sm_integration

    def _script(self, cmd):
        r = self.s.post(self.base + "/printer/gcode/script", params={"script": cmd}, headers=self.headers, timeout=10)
        r.raise_for_status()

    def _filament_cfg_cmd(self, n, spool):
        mat = (spool.get("material") or "").upper().replace("-", " ").replace("+", " ").split()
        base = next((t for t in self.U1_TYPES if mat and mat[0].startswith(t) and (mat[0] == t or t in ("PETG",))), None) \
            or next((t for t in self.U1_TYPES if mat and mat[0] == t), None)
        if not base:
            raise ValueError(f"Material '{spool.get('material')}' kennt der U1 nicht – Material/Farbe nicht gesetzt")
        vendor = re.sub(r"[^A-Za-z0-9_.+-]", "_", (spool.get("vendor") or "Generic").strip()) or "Generic"
        rgba = (spool.get("color") or "#FFFFFF").lstrip("#")[:6].upper().ljust(6, "F") + "FF"
        return (f"SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={n} VENDOR={vendor} FILAMENT_TYPE={base} "
                f"FILAMENT_SUBTYPE=NONE FILAMENT_COLOR_RGBA={rgba}")

    def _flush_filament_cfg(self, state):
        """Zuweisungen nachholen, die der U1 verpasst hat (war aus / druckte gerade)."""
        pend = self.__dict__.get("_cfg_pending")
        if not pend or state in ("printing", "paused"):
            return
        for n, cmds in list(pend.items()):
            try:
                try:
                    chip = next((x.get("rfid") for x in self.slots() if x["key"] == f"T{n}"), False)
                except Exception:
                    chip = False
                for c in (cmds if isinstance(cmds, list) else [cmds]):
                    if c.startswith("SET_SPOOL_ID"):
                        continue                    # gibt es nur mit der Spoolman-Integration des U1
                    if chip and c.startswith("SET_PRINT_FILAMENT_CONFIG"):
                        # inzwischen steckt eine Rolle mit Chip im Kopf → deren Werte gelten, nichts überschreiben
                        log.info("[%s] Kopf T%s: Chip-Rolle erkannt – vorgemerkte Material/Farbe verworfen", self.id, n)
                        continue
                    self._script(c)
                pend.pop(n, None)
                log.info("[%s] Kopf T%s nachgeholt: %s", self.id, n, " / ".join(cmds if isinstance(cmds, list) else [cmds]))
            except Exception as e:
                log.debug("[%s] Kopf T%s nachholen: %s", self.id, n, e)
                return

    def _progress(self, st, ps):
        """Fortschritt 0…1. Schreibt der Slicer M73 (Orca: „noch X %“ nach Druckzeit) in den G-Code, meldet Klipper
        das als display_status.progress – das ist Zeit-Prozent und viel genauer als der Datei-Fortschritt
        (virtual_sdcard: gelesene Bytes; z. B. 25 % der Datei, aber schon 42 % der Zeit). Ohne M73 sind beide gleich."""
        fp = (st.get("virtual_sdcard") or {}).get("progress")
        dp = (st.get("display_status") or {}).get("progress")
        fn = ps.get("filename") or ""
        if getattr(self, "_m73", (None,))[0] != fn:
            self._m73 = (fn, False)
        if dp is not None and fp is not None and abs(dp - fp) > 0.015 and dp > 0:
            self._m73 = (fn, True)                     # merkt sich: diese Datei hat M73
        return dp if self._m73[1] and dp is not None else fp

    def _remaining_time_based(self, ps, t, est):
        """Restzeit bei Zeit-Prozent (M73): Slicer-Rest, korrigiert um das tatsächliche Tempo dieses Drucks.
        M73 kommt nur in ganzen Prozent – zwischen zwei Schritten läuft die Restzeit mit der Uhr weiter."""
        pd = ps.get("print_duration") or 0
        pr = self._prep
        if pr["pd"] is None and pr.get("late"):
            # Beginn verpasst (PrintHub mitten im Druck neu gestartet): Vorbereitung grob schätzen, sonst bliebe die
            # Restzeit bis zum Ende auf der ganzen Slicer-Zeit stehen
            pr["pd"], pr["p"] = min(pd * 0.5, 480.0), 0.0
            self._tstep = (t, pd, ps.get("filename"))
        if pr["pd"] is None:
            return est                                  # noch in der Vorbereitung
        tc = getattr(self, "_tstep", None)
        if not tc or tc[0] != t or tc[2] != ps.get("filename"):
            tc = self._tstep = (t, pd, ps.get("filename"))
        rem = est * (1 - t)
        s_el = est * max(0.0, t - pr["p"])              # laut Slicer seit der ersten Schicht vergangen
        a_el = pd - pr["pd"]                            # tatsächlich vergangen
        if s_el > 600 and a_el > 0:
            f = min(1.8, max(0.6, a_el / s_el))
            w = min(1.0, s_el / (est * 0.3))            # Tempo-Korrektur erst nach und nach voll werten
            rem *= 1 + (f - 1) * w
        rem -= min(max(0.0, pd - tc[1]), est / 100)     # seit dem letzten %-Schritt vergangene Zeit
        return max(0.0, rem)

    def _remaining_s(self, ps, progress):
        """Restzeit in Sekunden (oder None) – Slicer-Schätzung, allmählich auf die Hochrechnung überblendet;
        die Vorbereitung bis zur ersten Schicht zählt nicht mit."""
        remaining = None
        est = self._slicer_estimate(ps.get("filename") or "")
        pd = ps.get("print_duration") or 0
        # Vorbereitung (Homing, Kopfwechsel, Düse reinigen, Mesh, Vorheizen – beim U1 ~8 min) bis zur ersten
        # Schicht nicht in die Hochrechnung nehmen: sie kostet Zeit, aber kaum Bytes.
        fn, layer = ps.get("filename") or "", (ps.get("info") or {}).get("current_layer")
        pr = getattr(self, "_prep", None)
        if not pr or pr.get("fn") != fn or pd < pr.get("seen", 0):
            pr = self._prep = {"fn": fn, "pd": None, "p": 0.0, "seen": pd}
        pr["seen"] = pd
        if pr["pd"] is None and layer and layer >= 1 and not pr.get("late"):
            if layer <= 2:
                pr["pd"], pr["p"] = pd, progress
            else:
                pr["late"] = True        # erst mitten im Druck gesehen (z. B. PrintHub neu gestartet)
        if est and getattr(self, "_m73", (None, False))[1] and self._m73[0] == fn:
            return self._remaining_time_based(ps, progress, est)
        file_rem = None
        if pr["pd"] is not None:
            pe, de = progress - pr["p"], pd - pr["pd"]
            if pe > 0.01 and de > 30:
                file_rem = de * (1 - progress) / pe
        elif layer is None or pr.get("late"):    # ohne Schichtangabe / Beginn verpasst: wie bisher
            file_rem = pd * (1 - progress) / progress if progress > 0.01 and pd else None
        pa = (progress - pr["p"]) / (1 - pr["p"]) if pr["pd"] is not None and pr["p"] < 1 else progress
        sl_rem = est * (1 - pa) if est else None
        if sl_rem is not None and file_rem is not None:
            w = min(1.0, max(0.0, (progress - 0.10) / 0.50))
            remaining = (sl_rem * (1 - w) + file_rem * w)
        elif sl_rem is not None:
            remaining = sl_rem
            if pr["pd"] is None and layer is not None:
                remaining = est          # noch in der Vorbereitung: ganze Druckzeit steht noch aus
        elif file_rem is not None:
            remaining = file_rem
        return remaining

    def prep_seconds(self):
        pr = getattr(self, "_prep", None) or {}
        return int(pr["pd"]) if pr.get("pd") else None

    def status(self):
        with self.lock:
            st = self.status_data
        ps = st.get("print_stats", {})
        state = ps.get("state", "")
        active = state in ACTIVE
        progress = self._progress(st, ps)
        remaining = None
        # Restzeit: Hochrechnen aus dem Datei-Fortschritt ist am Anfang viel zu hoch (Aufheizen, Kalibrieren, Spülen
        # kosten Zeit, aber kaum Bytes – z. B. 23 h statt 3 h). Daher anfangs die Schätzung des Slicers, dann
        # allmählich (10 → 60 %) auf die Hochrechnung überblenden, die gegen Ende genauer ist.
        if active and progress is not None:
            r = self._remaining_s(ps, progress)
            remaining = round(r / 60) if r is not None else None
        temps = []
        for i, ex in enumerate(self._extruders()):
            e = st.get(ex)
            if e:
                temps.append({"label": f"T{i}", "actual": round(e.get("temperature", 0)), "target": round(e.get("target", 0))})
        bed = st.get("heater_bed")
        if bed:
            temps.append({"label": "Bett", "actual": round(bed.get("temperature", 0)), "target": round(bed.get("target", 0))})
        cur = None
        th = st.get("toolhead", {}).get("extruder")
        # Aktiver Kopf = toolhead.extruder. Klipper setzt das genau bei „Activating extruder …“ (ACTIVATE_EXTRUDER) –
        # vorgeheizte Köpfe und der alte Kopf auf Standby spielen keine Rolle. Nur wenn Klipper gar nichts meldet:
        # heißester Kopf.
        if active and not th:
            tgt = [(round((st.get(ex) or {}).get("target", 0)), i) for i, ex in enumerate(self._extruders()) if st.get(ex)]
            if tgt and max(tgt)[0] > 0:
                i = max(tgt)[1]
                th = "extruder" + (str(i) if i else "")
        if active and th:
            n = th.replace("extruder", "") or "0"
            cur = f"T{n}"
        info = ps.get("info") or {}
        gm = st.get("gcode_move") or {}
        n_act = int((th or "extruder").replace("extruder", "") or 0)
        part, hot = self._part_fan(st, n_act), self._hot_fan(st, n_act)
        fans = []
        if part is not None:
            fans.append({"label": "Bauteil", "pct": part})
        if hot is not None:
            fans.append({"label": "Hotend", "pct": hot})
        cav = st.get("temperature_sensor cavity")
        if cav and cav.get("temperature") is not None:
            temps.append({"label": "Bauraum", "actual": round(cav["temperature"]), "target": 0})
        chamber = {k: round((st.get(o) or {}).get("speed", 0) * 100) for k, o in
                   (("Abluft", "fan_generic exhaust_fan"), ("Umluft", "fan_generic circulation_fan"), ("Bauraum-Lüfter", "fan_generic cavity_fan"))
                   if st.get(o) is not None}
        mr = st.get("motion_report") or {}
        live_v = round(mr["live_velocity"]) if mr.get("live_velocity") is not None else None
        ev = mr.get("live_extruder_velocity")
        flow = round(ev * 2.405, 1) if ev is not None else None  # mm/s Filament (1,75 mm) -> mm³/s
        return {
            "id": self.id, "name": self.name, "type": self.type,
            "online": self.online,
            "state": STATE_DE.get(state, state or "Unbekannt"),
            "printing": active,
            "paused": state == "paused",
            "job": ps.get("filename", "") if active else "",
            "progress": round(progress * 100) if active and progress is not None else None,
            "remaining_min": remaining,
            "temps": temps,
            "current_slot": cur,
            "error": self.last_error,
            "layer": info.get("current_layer") if active else None,
            # ohne Layer-Angabe vom Slicer: wenigstens die Höhe (Z) zeigen
            "z": round(gm["gcode_position"][2], 2) if active and gm.get("gcode_position") else None,
            "total_layers": info.get("total_layer") if active else None,
            "speed": f"{live_v} mm/s" if active and live_v is not None else None,
            "speed_pct": round(gm.get("speed_factor", 1) * 100) if gm else None,
            "flow": flow if active else None,
            "fans": fans,
            "chamber_fans": chamber,
            "light": self.light_state(),
            "stage": self._stage(active, state, progress, temps, st) if active else None,
            "stage_steps": self._steps_now(st, state, temps) if active else [],
        }

    def _stage_code(self, st, state, temps):
        """Aktueller Arbeitsschritt: action_code des U1, sonst aus Temperaturen/Schicht abgeleitet (0 = druckt)."""
        msm = st.get("machine_state_manager") or {}
        try:
            ac = int(msm.get("action_code") or 0)
        except (TypeError, ValueError):
            ac = 0
        if ac:
            return ac
        layer = ((st.get("print_stats") or {}).get("info") or {}).get("current_layer")
        if layer and int(layer) >= 1:
            return 0
        for t in temps:
            if t.get("target") and t["actual"] < t["target"] - 5:
                return -1 if t.get("label") == "Bett" else -4
        return -6

    def _stage_temps(self, st):
        out = []
        b = st.get("heater_bed") or {}
        if b:
            out.append({"label": "Bett", "actual": b.get("temperature", 0), "target": b.get("target", 0)})
        cur = (st.get("toolhead") or {}).get("extruder")
        e = st.get(cur) if cur else None
        if e:
            out.append({"label": "Düse", "actual": e.get("temperature", 0), "target": e.get("target", 0)})
        return out

    def _track_stage(self, st, state, temps):
        """Ablauf mitschreiben wie beim Bambu (übersteht Neustarts über den Auftrag)."""
        if state not in ACTIVE:
            return
        fn = (st.get("print_stats") or {}).get("filename") or ""
        if state == "paused":
            return
        code = self._stage_code(st, state, temps)
        if getattr(self, "stage_job", None) != fn:
            job = self.store.get_job(self.id) or {}
            saved = job.get("stages") if job.get("stage_key") == fn else None
            self.stage_job, self.stage_log = fn, [list(x) for x in saved] if saved else []
        log_ = self.stage_log
        if log_ and log_[-1][0] == 0 and code not in (0,) and code < 0:
            return                     # während des Drucks nicht wieder auf „heizt/Vorbereitung“ springen
        if not log_ or log_[-1][0] != code:
            log_.append([code, time.time()])
            del log_[:-40]
            job = self.store.get_job(self.id)
            if job:
                job["stages"], job["stage_key"] = [list(x) for x in log_], fn
                self.store.set_job(self.id, job)

    def _steps_now(self, st, state, temps):
        try:
            self._track_stage(st, state, temps)
        except Exception as e:
            log.debug("[%s] Ablauf: %s", self.id, e)
        return self.stage_steps()

    def stage_steps(self):
        out, log_ = [], list(getattr(self, "stage_log", []) or [])
        for i, (code, t0) in enumerate(log_):
            t1 = log_[i + 1][1] if i + 1 < len(log_) else time.time()
            info = u1_stage_info(code) or {"icon": "🖨", "text": "Druckt"}
            if code == 0 and i + 1 < len(log_) and t1 - t0 < 20:
                continue
            if t1 - t0 < 2 and i + 1 < len(log_):
                continue               # ganz kurze Zwischenschritte weglassen
            out.append({"icon": info["icon"], "text": info["text"], "sec": int(t1 - t0), "now": i == len(log_) - 1})
        return out

    def history_stages(self, job):
        log_ = job.get("stages") or []
        out = []
        for i, (code, t0) in enumerate(log_):
            if code == 0:
                continue
            t1 = log_[i + 1][1] if i + 1 < len(log_) else time.time()
            info = u1_stage_info(code)
            if info and t1 - t0 >= 3:
                out.append({"icon": info["icon"], "text": info["text"], "sec": int(t1 - t0)})
        return out

    @staticmethod
    def _pause_reason(st, ps):
        """Grund einer Pause, wie die Firmware ihn meldet (z. B. U1: „detect filament tangled!“)."""
        for m in ((ps or {}).get("message"), (st.get("display_status") or {}).get("message")):
            m = (m or "").strip()
            if m:
                return m[:120]
        return ""

    def _stage(self, active, state, progress, temps, st):
        if state == "paused":
            why = self._pause_reason(st, st.get("print_stats") or {})
            return {"code": -2, "icon": "⏸", "text": f"Pausiert: {why[:52]}" if why else "Pausiert", "short": "Pausiert", "pause": True}
        info = u1_stage_info(self._stage_code(st, state, temps))
        if info:
            return info
        msg = ((st.get("display_status") or {}).get("message") or "").strip()
        if msg:
            return {"code": -3, "icon": "ℹ️", "text": msg[:60], "short": "", "pause": False}
        return None

    def _light_obj(self):
        lp = self.light_pin.strip()
        return lp if " " in lp else f"output_pin {lp}"

    def light_state(self):
        if not self.light_pin:
            return None
        with self.lock:
            o = self.status_data.get(self._light_obj()) or {}
        v = o.get("value")
        if v is None and o.get("color_data"):
            v = max(max(c[:3]) for c in o["color_data"])
        return None if v is None else v > 0

    def set_light(self, on):
        if not self.light_pin:
            raise ValueError("Für diesen Drucker ist kein Licht (light_pin) eingestellt")
        lp = self._light_obj()
        if lp.startswith("output_pin "):
            g = f"SET_PIN PIN={lp.split(' ', 1)[1]} VALUE={1 if on else 0}"
        else:
            # alle Kanäle setzen (RGB + Weiß); Leuchten ohne Weiß-Kanal lehnen WHITE ab → dann nur RGB
            v = 1 if on else 0
            led = lp.split(" ", 1)[1]
            g = f"SET_LED LED={led} RED={v} GREEN={v} BLUE={v} WHITE={v} SYNC=0"   # SYNC=0: sofort, nicht erst nach den Druckbewegungen
        r = self.s.post(self.base + "/printer/gcode/script", params={"script": g}, headers=self.headers, timeout=300)
        if not r.ok and not lp.startswith("output_pin "):
            log.info("[%s] Licht mit WHITE abgelehnt (%s) – versuche nur RGB", self.id, r.text[:200])
            g = f"SET_LED LED={led} RED={v} GREEN={v} BLUE={v} SYNC=0"
            r = self.s.post(self.base + "/printer/gcode/script", params={"script": g}, headers=self.headers, timeout=300)
        if not r.ok:
            try:
                msg = r.json().get("error", {}).get("message") or r.text
            except Exception:
                msg = r.text
            raise ValueError(f"Klipper lehnt das Licht ab: {str(msg)[:160]}")

    CHAMBER_FANS = {"Abluft": "exhaust_fan", "Umluft": "circulation_fan", "Bauraum-Lüfter": "cavity_fan"}

    def set_chamber_fan(self, label, pct, auto=False):
        """Bauraum-Lüfter von Hand stellen (SET_FAN_SPEED). Die Firmware stellt beim nächsten Druckstart wieder selbst ein."""
        fan = self.CHAMBER_FANS.get(label)
        if not fan:
            raise ValueError("Unbekannter Lüfter")
        pct = max(0, min(100, int(pct)))
        self.gcode(f"SET_FAN_SPEED FAN={fan} SPEED={pct / 100:.2f}", timeout=10)
        self.fan_override = {**getattr(self, "fan_override", {}), label: pct}


    def heated_slots(self):
        """Köpfe, die gerade auf Drucktemperatur sind oder dahin heizen (Standby ~70 °C zählt nicht)."""
        with self.lock:
            st = dict(self.status_data)
        out = []
        for i, ex in enumerate(self._extruders()):
            if round((st.get(ex) or {}).get("target", 0)) >= 150:
                out.append(f"T{i}")
        return out

    # --- Zeitraffer (Snapmaker U1: Ordner „camera“ bzw. Moonraker-Timelapse „timelapse“) -------------------
    TL_ROOTS = ("timelapse", "camera")
    TL_MAX = 300 * 1024 * 1024

    def _tl_files(self, since):
        out = []
        for root in self.TL_ROOTS:
            try:
                files = self._api("GET", "/server/files/list", params={"root": root}, timeout=10) or []
            except Exception:
                continue
            for f in files:
                path = f.get("path") or f.get("filename") or ""
                if path.lower().endswith((".mp4", ".webm", ".mkv")) and (f.get("modified") or 0) >= since - 60:
                    out.append((f.get("modified") or 0, root, path, f.get("size") or 0))
        return sorted(out)

    def fetch_timelapse(self, pid, started):
        """Nach Druckende: neues Zeitraffer-Video suchen (das Rendern dauert etwas) und am Verlaufseintrag speichern."""
        if not self.history or not self.media_dir:
            return

        def run():
            import os
            last_size, found = None, None
            for _ in range(40):                       # bis zu 10 min warten
                time.sleep(15)
                fs = self._tl_files(started)
                if not fs:
                    continue
                f = fs[-1]
                if f[3] and f[3] == last_size:        # Größe stabil → fertig gerendert
                    found = f
                    break
                last_size = f[3]
            if not found:
                return
            _, root, path, size = found
            if size > self.TL_MAX:
                log.info("[%s] Zeitraffer %s zu groß (%d MB) – nicht übernommen", self.id, path, size // 2**20)
                return
            try:
                r = self.s.get(self.base + f"/server/files/{root}/" + quote(path), headers=self.headers, timeout=120, stream=True)
                r.raise_for_status()
                os.makedirs(self.media_dir, exist_ok=True)
                name = f"{self.id}-zeitraffer-{int(time.time() * 1000)}.{path.rsplit('.', 1)[-1].lower()}"
                with open(os.path.join(self.media_dir, name), "wb") as fh:
                    for chunk in r.iter_content(1 << 16):
                        fh.write(chunk)
                self.history.set_video(pid, name)
                log.info("[%s] Zeitraffer übernommen: %s (%d MB)", self.id, path, size // 2**20)
            except Exception as e:
                log.warning("[%s] Zeitraffer nicht geladen: %s", self.id, e)
        threading.Thread(target=run, daemon=True).start()

    start_gate = None        # vom Druckwächter gesetzt: (printer, filename) -> darf starten?
    on_gate_block = None     # (printer, filename) – abgefangener Start

    def _gate_cancel(self, fn):
        log.warning("[%s] Druckstart ohne Freigabe (%s) – breche ab", self.id, fn)
        try:
            self._api("POST", "/printer/gcode/script", params={"script": 'RESPOND TYPE=error MSG="PrintHub: Druckstart ohne '
                                                                     'Freigabe abgebrochen – kommt in die Warteschlange"'}, timeout=5)
        except Exception:
            pass
        try:
            self._api("POST", "/printer/print/cancel", timeout=15)
        except Exception as e:
            log.error("[%s] Abbrechen fehlgeschlagen: %s", self.id, e)
        if self.on_gate_block:
            try:
                self.on_gate_block(self, fn)
            except Exception as e:
                log.error("[%s] Abgefangenen Start nicht eingereiht: %s", self.id, e)

    # --- Warteschlange (Moonraker [job_queue]) und Startsperre ----------------------------------------
    def _api(self, method, path, timeout=10, **kw):
        r = self.s.request(method, self.base + path, headers=self.headers, timeout=timeout, **kw)
        if not r.ok:
            try:
                msg = r.json().get("error", {}).get("message") or r.text
            except Exception:
                msg = r.text
            raise RuntimeError(f"Moonraker {r.status_code}: {str(msg)[:200]}")
        return (r.json() or {}).get("result")

    def queue_status(self):
        """{"jobs": [{"job_id", "filename", "time_added"}], "state": "paused"|"ready"|…} – None = keine Warteschlange."""
        try:
            res = self._api("GET", "/server/job_queue/status", timeout=5)
        except RuntimeError as e:
            if "404" in str(e):
                return None
            raise
        return {"jobs": res.get("queued_jobs") or [], "state": res.get("queue_state")}

    def queue_add(self, filenames):
        return self._api("POST", "/server/job_queue/job", json={"filenames": list(filenames), "reset": False})

    def queue_remove(self, job_ids):
        return self._api("DELETE", "/server/job_queue/job", params={"job_ids": ",".join(job_ids)})

    def queue_pause(self):
        return self._api("POST", "/server/job_queue/pause")

    def lock_info(self):
        """Startsperre installiert? (Makro PRINTHUB_SPERRE) → {"lock", "version", "off"}."""
        objs = self._api("GET", "/printer/objects/list", timeout=5).get("objects") or []
        if "gcode_macro PRINTHUB_SPERRE" not in objs or "gcode_macro PRINTHUB_FREIGABE" not in objs:
            return {"lock": False}
        st = self._api("GET", "/printer/objects/query?gcode_macro%20PRINTHUB_SPERRE", timeout=5)
        m = (st.get("status") or {}).get("gcode_macro PRINTHUB_SPERRE") or {}
        return {"lock": True, "version": m.get("version"), "off": bool(m.get("aus"))}

    def gcode_messages(self, count=100):
        """Letzte Konsolenzeilen [{"message", "time", "type"}]."""
        return self._api("GET", "/server/gcode_store", params={"count": count}, timeout=5).get("gcode_store") or []

    def file_meta(self, fn):
        try:
            return self._api("GET", "/server/files/metadata", params={"filename": fn}, timeout=10) or {}
        except RuntimeError:
            return {}

    def file_thumb(self, fn):
        """Größtes Vorschaubild einer G-Code-Datei (bytes) oder None."""
        meta = self.file_meta(fn)
        th = sorted(meta.get("thumbnails") or [], key=lambda t: t.get("width") or 0)
        if not th:
            return None
        folder = fn.rsplit("/", 1)[0] + "/" if "/" in fn else ""
        r = self.s.get(self.base + "/server/files/gcodes/" + quote(folder + th[-1]["relative_path"]), headers=self.headers, timeout=10)
        return r.content if r.ok else None

    def gcode(self, script, timeout=30):
        return self._api("POST", "/printer/gcode/script", params={"script": script}, timeout=timeout)

    def park_macro(self):
        """Variablen des Park-Makros (ab Startsperre v2) oder None, wenn nicht installiert."""
        try:
            st = self._api("GET", "/printer/objects/query?gcode_macro%20_PRINTHUB_PARK", timeout=5)
            return (st.get("status") or {}).get("gcode_macro _PRINTHUB_PARK")
        except Exception:
            return None

    def push_park_cfg(self, on, x, y, z, hop, heights, tmax=None):
        hs = "[" + ",".join(f"{float(h):g}" for h in sorted(heights)) + "]"
        cmds = [f"SET_GCODE_VARIABLE MACRO=_PRINTHUB_PARK VARIABLE={k} VALUE={v}" for k, v in
                (("on", 1 if on else 0), ("x", f"{float(x):.1f}"), ("y", f"{float(y):.1f}"), ("z", f"{float(z):.1f}"),
                 ("hop", f"{float(hop):.1f}"), ("heights", hs), ("top", "-1.0"), ("geparkt", "-1.0"))]
        # Objekthöhe laut Slicer (0 = unbekannt) – immer setzen, sonst bliebe die Höhe vom letzten Druck stehen
        cmds.append(f"SET_GCODE_VARIABLE MACRO=_PRINTHUB_PARK VARIABLE=tmax VALUE={float(tmax or 0):.2f}")
        self.gcode("\n".join(cmds), timeout=15)

    def reset_park_macro(self):
        self.gcode("SET_GCODE_VARIABLE MACRO=_PRINTHUB_PARK VARIABLE=geparkt VALUE=-1.0", timeout=10)

    def release_start(self, fn):
        """Startsperre für 60 s freigeben und die Datei starten."""
        self.gcode("PRINTHUB_FREIGABE", timeout=10)
        self._api("POST", "/printer/print/start", params={"filename": fn}, timeout=15)

    def z_hop(self):
        """Wie weit das Bett beim X/Y-Homing ohne referenziertes Z nach unten fährt (homing_xyz_override z_hop, U1: 5 mm)."""
        if getattr(self, "_zhop", None) is None:
            try:
                st = self._api("GET", "/printer/objects/query", params={"configfile": "settings"}, timeout=8)
                cfg = ((st.get("status") or {}).get("configfile") or {}).get("settings") or {}
                sec = cfg.get("homing_xyz_override") or cfg.get("homing_override") or cfg.get("safe_z_home") or {}
                self._zhop = float(sec.get("z_hop") or 0)
            except Exception:
                return 5.0          # U1-Standard, nicht merken – nächstes Mal neu fragen
        return self._zhop

    FRONT_Y_MAX = 30     # Prüfposition: Kopf steht immer vorne (über dem Rand, nicht über der Plattenmitte)

    def plate_pose(self, x, y, z, min_z=None, log=None):
        self._posing = True
        try:
            return self._plate_pose(x, y, z, min_z, log)
        finally:
            time.sleep(3)           # letzte Statusmeldungen der Fahrt abwarten, dann wieder mitschreiben
            self._posing = False

    def _plate_pose(self, x, y, z, min_z=None, log=None):
        """Prüfposition fürs Plattenfoto anfahren – so, dass nichts mit einem liegengebliebenen Teil kollidieren kann:
          • NIE Z referenzieren: der U1 misst Z in der Plattenmitte (135/135) – genau dort steht ein vergessenes Teil.
          • Bett zuerst nur nach UNTEN (weg von der Düse), dann Kopf nach vorne, erst dann Bett hoch –
            und nie näher als min_z (= letzte Druckhöhe + 20 mm).
          • Z nicht referenziert (nach dem Einschalten): Bett bleibt stehen. Nur wenn die zuletzt bekannte Betthöhe
            (gemerkt, solange Z referenziert war) den Sicherheitsabstand hat, werden X/Y referenziert und der Kopf
            fährt nach vorne.
        Rückgabe: (Höhe, sicher bekannt?) – Höhe None = Position unbekannt."""
        log = log or (lambda t: None)
        y = min(float(y), self.FRONT_Y_MAX)
        safe = float(min_z or 0)
        with self.lock:
            th = self.status_data.get("toolhead") or {}
            homed = (th.get("homed_axes") or "").lower()
            pos = th.get("position") or [0, 0, 0, 0]
        if "z" not in homed:
            known = (self.store.data.get("park_z") or {}).get(self.id) if self.store else None
            if known is None or known < safe:
                log(f"Z nicht referenziert, letzte Betthöhe {'unbekannt' if known is None else f'{known:g} mm (zu nah)'} "
                    f"– nichts bewegt")
                return None, False
            if "x" not in homed or "y" not in homed:
                log(f"Z nicht referenziert, Bett steht laut letzter Messung bei {known:g} mm (≥ {safe:g}) – referenziere nur X/Y")
                log("G-Code: G28 X Y")
                self.gcode("G28 X Y", timeout=120)
                hop = self.z_hop()          # das X/Y-Homing senkt das Bett um z_hop (U1: 5 mm)
                if hop:
                    known = round(known + hop, 1)
                    self.store.data.setdefault("park_z", {})[self.id] = known
                    po = self.store.data.setdefault("park_ok", {})
                    if po.get(self.id) is not None:
                        po[self.id] = round(po[self.id] + hop, 1)
                    log(f"X/Y-Homing hat das Bett um {hop:g} mm gesenkt → jetzt {known:g} mm")
            log(f"G-Code: G1 X{float(x):.1f} Y{y:.1f} (Kopf nach vorne, Z bleibt)")
            self.gcode(f"G90\nG1 X{float(x):.1f} Y{y:.1f} F6000\nM400", timeout=120)
            parked = (self.store.data.get("park_ok") or {}).get(self.id)
            if parked is not None and abs(parked - known) < 0.2:      # von PrintHub selbst geparkt → Höhe verlässlich
                log(f"Bett von PrintHub auf {known:g} mm geparkt – Höhe gilt als bekannt")
                return float(known), True
            return float(known), False
        cur = float(pos[2] or 0)
        target = max(float(z), safe)
        log(f"Z referenziert, Bett steht bei {cur:g} mm → Ziel {target:g} mm")
        cmds = ["G90"]
        if cur < target - 0.05:                      # Bett zu hoch → zuerst runter (weg von der Düse)
            cmds.append(f"G1 Z{target:.1f} F600")
            log(f"Bett zuerst runter: {cur:g} → {target:g} mm")
        cmds.append(f"G1 X{float(x):.1f} Y{y:.1f} F6000")   # Kopf nach vorne (Bett ist jetzt weit genug weg)
        if cur > target + 0.05:                      # Bett tiefer als nötig → erst jetzt hoch, Kopf steht vorne
            cmds.append(f"G1 Z{target:.1f} F600")
            log(f"Kopf vorne, Bett hoch: {cur:g} → {target:g} mm (nie unter {safe:g} mm)")
        cmds.append("M400")
        log("G-Code: " + " | ".join(c for c in cmds if c not in ("G90", "M400")))
        self.gcode("\n".join(cmds), timeout=180)
        return target, True

    def control(self, action):
        path = {"pause": "/printer/print/pause", "resume": "/printer/print/resume", "stop": "/printer/print/cancel"}.get(action)
        if not path:
            raise ValueError("Unbekannte Aktion")
        r = self.s.post(self.base + path, headers=self.headers, timeout=10)
        r.raise_for_status()
