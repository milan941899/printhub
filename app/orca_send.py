"""Sendefenster für das PrintHub-Orca-Plugin (Snapmaker U1 / Klipper).

Das Plugin in OrcaSlicer schickt nach dem Slicen einen Auszug des G-Codes (Anfang + Ende) hierher.
PrintHub liest daraus Filamente, Gramm, Zeit, Vorschaubild und vergleicht mit den Spulen in den Köpfen
(Spoolman): reicht die Rolle? passt das Material? gibt es dieselbe Rolle im Lager oder in einem anderen Kopf?
PrintHub bucht hier nichts in Spoolman – das macht weiterhin nur die normale Verbrauchsbuchung nach dem Druck.
"""
import copy
import hashlib
import logging
import os
import re
import threading
import time

log = logging.getLogger("printhub.orcasend")

RE_THUMB = re.compile(r";\s*thumbnail(?:_PNG)? begin (\d+)x(\d+) \d+\s*\n(.*?);\s*thumbnail(?:_PNG)? end", re.S)
RE_NUM = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _cfg(text, key):
    """Letzter Wert von '; key = …' (Orca-Konfigurationsblock am Dateiende)."""
    m = None
    for m in re.finditer(r"^;\s*" + re.escape(key) + r"\s*[=:]\s*(.*)$", text, re.M):
        pass
    return m.group(1).strip() if m else None


def _list(val):
    """'PLA;PETG' oder '"Jayo";"Generic"' → Liste."""
    if val is None:
        return []
    out = []
    for q, plain in re.findall(r'"((?:[^"\\]|\\.)*)"|([^;]+)', val):
        out.append((q if q or not plain else plain).strip())
    return out


def _nums(val):
    return [float(x) for x in RE_NUM.findall(val or "")]


def _secs(txt):
    if not txt:
        return None
    s = 0
    for n, u in re.findall(r"(\d+)\s*([dhms])", txt):
        s += int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u]
    return s or None


def base_mat(m):
    m = (m or "").upper().replace("-", " ").replace("+", " ").split()
    return m[0] if m else ""


def _hex(c):
    c = (c or "").strip().lstrip("#")
    return "#" + c[:6].upper() if re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", c) else ""


def _dist(a, b):
    try:
        x = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
        y = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
        return sum((i - j) ** 2 for i, j in zip(x, y)) ** 0.5
    except Exception:
        return 999


def parse_job(head, tail):
    """Filamente, Gramm, Zeit, Schichten und Vorschaubild aus Anfang/Ende des G-Codes."""
    text = (head or "") + "\n" + (tail or "")
    grams = _nums(_cfg(tail, "filament used [g]") or _cfg(head, "filament used [g]"))
    types = _list(_cfg(text, "filament_type"))
    colors = _list(_cfg(text, "filament_colour"))
    vendors = _list(_cfg(text, "filament_vendor"))
    names = _list(_cfg(text, "filament_settings_id"))
    costs = _nums(_cfg(text, "filament_cost"))            # €/kg aus dem Orca-Profil
    n = max(len(grams), len(types), len(colors))
    fils = []
    for i in range(n):
        g = grams[i] if i < len(grams) else 0.0
        fils.append({"id": i, "grams": round(g, 1), "used": g > 0.0,
                     "type": types[i] if i < len(types) else "",
                     "color": _hex(colors[i] if i < len(colors) else ""),
                     "vendor": vendors[i] if i < len(vendors) else "",
                     "profile": names[i] if i < len(names) else "",
                     "cost_kg": costs[i] if i < len(costs) else None})
    if fils and not any(f["used"] for f in fils):       # keine Grammangabe → alles als benutzt anzeigen
        for f in fils:
            f["used"] = True
    thumb, best = "", 0
    for m in RE_THUMB.finditer(head or ""):
        w, h = int(m.group(1)), int(m.group(2))
        if w * h > best:
            best, thumb = w * h, "data:image/png;base64," + re.sub(r"[;\s]", "", m.group(3))
    secs = _secs(_cfg(text, "estimated printing time (normal mode)") or _cfg(text, "model printing time"))
    layers = _cfg(head, "total layer number") or _cfg(text, "total layers count")
    changes = _cfg(text, "total filament change") or _cfg(text, "total toolchanges")
    printer = _cfg(text, "printer_model") or _cfg(text, "printer_settings_id") or ""
    mesh = None
    mm = re.search(r"^BED_MESH_CALIBRATE\b[^\n]*mesh_min=([-\d.]+),([-\d.]+)[^\n]*mesh_max=([-\d.]+),([-\d.]+)", head or "", re.M | re.I)
    if mm:
        x0, y0, x1, y1 = (float(v) for v in mm.groups())
        mesh = {"w": round(abs(x1 - x0)), "h": round(abs(y1 - y0))}
    bed = None
    bt = (_cfg(text, "curr_bed_type") or "").strip('"').lower()
    key = ("textured_cool_plate" if "textured" in bt and "cool" in bt else "cool_plate" if "cool" in bt else
           "eng_plate" if "engineering" in bt else "supertack_plate" if "supertack" in bt else
           "textured_plate" if "textured" in bt else "hot_plate" if bt else "")
    if key:
        temps = _nums(_cfg(text, key + "_temp_initial_layer"))
        used_t = [t for i, t in enumerate(temps) if i < len(fils) and fils[i]["used"]] or temps
        bed = int(max(used_t)) if used_t else None
    return {"filaments": fils, "grams": round(sum(f["grams"] for f in fils), 1), "seconds": secs, "bed_temp": bed,
            "layers": int(_nums(layers)[0]) if _nums(layers) else None,
            "changes": int(_nums(changes)[0]) if _nums(changes) else None,
            "thumbnail": thumb, "printer_model": printer.strip('"'), "mesh": mesh}


DEFAULT_PREFS = {"leveling": True, "mesh": "model", "flow": False, "flow_heads": [0, 1, 2, 3], "timelapse": False,
                 "noodle": True, "noodle_sen": "low", "clean_bed": True, "clean_bed_sen": "low",
                 "entangle": False, "entangle_sen": "medium", "refill": True, "refill_any_color": False,
                 "light_off": False, "chamber": "auto", "preheat": 0, "preheat_bed": 0}
HOT_MATS = ("ABS", "ASA", "PC", "PA", "PET", "PPS")      # Bauraum vorwärmen lohnt sich
SEN2 = ("low", "high")
SEN3 = ("low", "medium", "high")


def clean_prefs(raw, base=None):
    """Nur bekannte Schlüssel mit gültigen Werten übernehmen."""
    out = dict(base or DEFAULT_PREFS)
    raw = raw if isinstance(raw, dict) else {}
    for k in ("leveling", "flow", "timelapse", "noodle", "clean_bed", "entangle", "refill", "refill_any_color", "light_off"):
        if k in raw:
            out[k] = bool(raw[k])
    if raw.get("mesh") in ("model", "full"):
        out["mesh"] = raw["mesh"]
    if raw.get("chamber") in ("auto", "printer"):
        out["chamber"] = raw["chamber"]
    for k, allowed in (("noodle_sen", SEN2), ("clean_bed_sen", SEN2), ("entangle_sen", SEN3)):
        if raw.get(k) in allowed:
            out[k] = raw[k]
    try:
        if "preheat" in raw:
            out["preheat"] = max(0, min(60, int(raw["preheat"])))
        if "preheat_bed" in raw:
            out["preheat_bed"] = max(0, min(120, int(raw["preheat_bed"])))
    except (TypeError, ValueError):
        pass
    if isinstance(raw.get("flow_heads"), list):
        out["flow_heads"] = sorted({int(h) for h in raw["flow_heads"] if str(h).isdigit() and 0 <= int(h) < 8})
    return out


class OrcaSend:
    def __init__(self, printers, store, spoolman, assign, default_pid, data_dir, static_dir):
        self.printers, self.store, self.spoolman = printers, store, spoolman
        self.assign, self.default_pid = assign, default_pid
        self.data_dir, self.static = data_dir, static_dir
        self.plan_preview = None           # aus main: Planung prüfen (Druckfenster, Zeiten)
        self.plan_abs = None               # aus main: „in X min“ → feste Startzeit
        self.inbox = None                  # Bambu-Briefkasten (orca_bambu.BambuInbox)
        self.rest_limit = lambda: 0.0      # aus main: „Reste aufbrauchen“ bis zu dieser Restmenge (0 = aus)
        self.reserve = lambda: 10.0
        self._jobs = {}                    # Kennung → ausgewerteter G-Code (für schnelles Neuladen ohne neue Daten)
        self._dev = {}                     # Drucker → (Zeit, Einstellungen am U1)
        self._lock = threading.Lock()
        self._page = {}                    # Datei → (Stand, HTML, Kennung)
        self.estimate = None               # aus main: Kosten vorab
        self.dry_info = None               # aus main: Rolle zu lange offen?
        self.last_photo = None             # aus main: Zeit des letzten Endfotos

    # ---------- Seite ----------
    def page(self, kind="page"):
        """Seite (Sendefenster oder Seitenleiste) + Kennung (ETag) – das Plugin hält sie zwischen."""
        name = "orca-dock.html" if kind == "dock" else "orca-send.html"
        src = os.path.join(self.static, name)
        stamp = os.path.getmtime(src)
        c = (self._page or {}).get(name)
        if c and c[0] == stamp:
            return c[1], c[2]
        html, etag = self._build_page(name)
        self._page = dict(self._page or {}, **{name: (stamp, html, etag)})
        return html, etag

    def _build_page(self, name="orca-send.html"):
        with open(os.path.join(self.static, name), encoding="utf-8") as f:
            html = f.read()
        img = ""
        # Kopf-Bild: eigenes im Datenordner hat Vorrang, sonst das mitgelieferte Foto
        for path in [os.path.join(self.data_dir, n) for n in ("orca-kopf.webp", "orca-kopf.png")] + \
                [os.path.join(self.static, "orca-kopf.webp")]:
            name = os.path.basename(path)
            if os.path.isfile(path):
                import base64
                with open(path, "rb") as f:
                    img = f"data:image/{name.rsplit('.', 1)[1]};base64," + base64.b64encode(f.read()).decode()
                break
        html = html.replace("__HEAD_IMG__", img)
        return html, hashlib.sha1(html.encode()).hexdigest()[:16]

    # ---------- Prüfen ----------
    def printer(self, pid=None):
        p = self.printers.get(pid or "") or self.printers.get(self.default_pid() or "")
        return p if p and p.type == "moonraker" else None

    def _spool_out(self, sp, p=None):
        if not sp:
            return None
        key = self.store.slot_of_spool(sp["id"])
        where = ""
        if key:
            pid, slot = key.split(":", 1)
            pr = self.printers.get(pid)
            where = pr.location_name(slot) if pr else key
        return {"id": sp["id"], "name": sp["name"], "vendor": sp.get("vendor") or "", "material": sp.get("material") or "",
                "color": _hex(sp.get("color")), "remaining": None if sp.get("remaining") is None else round(sp["remaining"]),
                "initial": round(sp["initial"]) if sp.get("initial") else None, "where": where, "slot": key or "",
                "filament_id": sp.get("filament_id")}

    def check(self, body):
        t0 = time.time()
        pend = body.get("pending") or ""
        if pend and self.inbox:                       # Bambu: Datei liegt schon in PrintHub
            e = self.inbox.entry(pend)
            p = self.printers.get(e["pid"])
            if not p:
                raise ValueError("Drucker unbekannt")
            self.inbox.touch(pend)
            body = dict(body, filename=e["fn"])
        else:
            p = self.printer(body.get("printer"))
            if not p:
                raise ValueError("Kein Klipper-Drucker (U1) in PrintHub eingerichtet")
        token = body.get("token") or ""
        with self._lock:
            cached = self._jobs.get(token)
        if pend and self.inbox:
            job = copy.deepcopy(self.inbox.job_for(pend))
            token = pend
        elif cached and not body.get("head"):
            job = copy.deepcopy(cached[1])
        elif body.get("head") or body.get("tail"):
            job = parse_job(body.get("head") or "", body.get("tail") or "")
            token = hashlib.sha1(((body.get("head") or "")[-4000:] + (body.get("tail") or "")[-4000:]).encode()).hexdigest()[:16]
            with self._lock:
                self._jobs[token] = (time.time(), copy.deepcopy(job))
                for k in sorted(self._jobs, key=lambda k: self._jobs[k][0])[:-12]:
                    self._jobs.pop(k, None)
        else:
            raise LookupError("neu")          # Plugin schickt dann den G-Code-Auszug erneut
        try:
            spools = self.spoolman.spools(max_age=30)
        except Exception as e:
            raise ValueError(f"Spoolman nicht erreichbar: {e}")
        by_id = {s["id"]: s for s in spools}
        heads = []
        for i, sl in enumerate(p.slots()):
            sid = self.store.get_slot(p.id, sl["key"])
            raw = by_id.get(sid) if sid else None
            dry = None
            if raw and self.dry_info:
                try:
                    dry = self.dry_info(raw, raw.get("material"))
                except Exception:
                    dry = None
            heads.append({"n": i, "key": sl["key"], "label": f"Kopf {i + 1}" if p.type == "moonraker" else (sl.get("label") or sl["key"]),
                          "spool": self._spool_out(raw) if raw else None,
                          "dry": dry if dry and dry.get("due") else None,
                          "printer_material": sl.get("material") or "", "printer_color": sl.get("color") or ""})
        stock = [self._spool_out(s) for s in spools if (s.get("remaining") is None or s["remaining"] > 0)]
        used = [f for f in job["filaments"] if f["used"]]
        auto = self.auto_mapping(used, heads)
        raw_map = body.get("mapping")
        if not raw_map and p.type != "moonraker":      # AMS: ohne Auswahl nach Material und Farbe zuordnen
            raw_map = {str(k): v for k, v in auto.items()}
        mapping = self._mapping(raw_map, used, len(heads))
        for f in job["filaments"]:
            f["head"] = mapping.get(f["id"], f["id"])
            f.update(self._judge(f, heads, stock))
        st = p.status() if p.online else {}
        printer = {"id": p.id, "name": p.name, "online": bool(p.online),
                   "progress": st.get("progress"), "remaining_min": st.get("remaining_min"),
                   "state": ("aus" if not p.online else "druckt" if st.get("printing") else
                             "pausiert" if st.get("paused") else "Bereit"),
                   "printing": bool(st.get("printing")), "job": st.get("job") or ""}
        log.debug("[%s] Orca-Prüfung in %.0f ms", p.id, (time.time() - t0) * 1000)
        est = None
        if self.estimate:
            try:
                gb = [((heads[f["head"]]["spool"] or {}).get("id") if f["head"] < len(heads) else None, f["grams"],
                       f.get("cost_kg")) for f in job["filaments"] if f["used"]]
                est = self.estimate(p, job.get("seconds"), gb)
            except Exception as e:
                log.debug("Kostenschätzung: %s", e)
        try:
            printer["end_photo"] = self.last_photo(p) if self.last_photo else None
        except Exception:
            printer["end_photo"] = None
        printer["camera"] = bool(getattr(p, "camera", None))
        return {"token": token, "printer": printer, "heads": heads, "job": job, "spools": stock, "estimate": est,
                "mapping": {str(k): v for k, v in mapping.items()},
                "auto_mapping": {str(k): v for k, v in auto.items()},
                "prefs": self.prefs_for(p, body.get("prefs")),
                "preheat_suggest": 20 if any(base_mat(f["type"]) in HOT_MATS for f in used) else 0,
                "chamber": self.chamber_info(p, [f["type"] for f in used]) if p.type == "moonraker" else None,
                "kind": p.type, "pending": pend,
                "name": os.path.basename(body.get("filename") or "")}

    @staticmethod
    def _mapping(raw, used, n_heads):
        """Gewählte Zuordnung Filament → Kopf (ohne Angabe: Filament n auf Kopf n). Doppelte Köpfe werden nicht übernommen."""
        out, taken = {}, set()
        raw = raw if isinstance(raw, dict) else {}
        for f in used:
            h = raw.get(str(f["id"]), raw.get(f["id"]))
            try:
                h = int(h)
            except (TypeError, ValueError):
                h = None
            if h is not None and 0 <= h < n_heads and h not in taken:
                out[f["id"]] = h
                taken.add(h)
        for f in used:
            if f["id"] not in out:
                h = f["id"] if f["id"] < n_heads and f["id"] not in taken else next((i for i in range(n_heads) if i not in taken), f["id"])
                out[f["id"]] = h
                taken.add(h)
        return out

    @staticmethod
    def auto_mapping(used, heads):
        """Je Filament der Kopf mit gleichem Material und ähnlichster Farbe (Rolle in PrintHub, sonst Meldung des U1)."""
        pairs = []
        for f in used:
            for h in heads:
                sp = h["spool"] or {}
                mat = sp.get("material") or h.get("printer_material") or ""
                col = sp.get("color") or h.get("printer_color") or ""
                if not mat or base_mat(mat) != base_mat(f["type"]):
                    continue
                d = _dist(_hex(col), f["color"]) if col and f["color"] else 300
                pairs.append((d, 0 if h["n"] == f["id"] else 1, f["id"], h["n"]))
        out, used_f, used_h = {}, set(), set()
        for d, _, fid, hn in sorted(pairs):
            if fid in used_f or hn in used_h:
                continue
            out[fid] = hn
            used_f.add(fid)
            used_h.add(hn)
        return out

    # ---------- Optionen ----------
    def device_prefs(self, p):
        """Aktuelle Einstellungen am U1 (Überwachung, Nachfüllen, Licht) – nur wenn er an ist."""
        if not p.online or p.type != "moonraker":
            return {}
        c = self._dev.get(p.id)
        if c and time.time() - c[0] < 120:
            return c[1]
        try:
            st = p._api("GET", "/printer/objects/query", params={"print_task_config": "", "defect_detection": ""}, timeout=3)
            st = (st or {}).get("status") or {}
        except Exception as e:
            log.debug("[%s] Einstellungen am U1 nicht gelesen: %s", p.id, e)
            return {}
        tc, dd = st.get("print_task_config") or {}, st.get("defect_detection") or {}
        out = {}
        if "auto_replenish_filament" in tc:
            out["refill"] = bool(tc["auto_replenish_filament"])
        if "replenish_ignore_color" in tc:
            out["refill_any_color"] = bool(tc["replenish_ignore_color"])
        if "filament_entangle_detect" in tc:
            out["entangle"] = bool(tc["filament_entangle_detect"])
        if tc.get("filament_entangle_sen") in SEN3:
            out["entangle_sen"] = tc["filament_entangle_sen"]
        if "end_led_turn_off" in tc:
            out["light_off"] = bool(tc["end_led_turn_off"])
        for k in ("noodle", "clean_bed"):
            sec = dd.get(k) or {}
            if "enable" in sec:
                out[k] = bool(sec["enable"]) and bool(dd.get("main_enable", True))
            if sec.get("sensitivity") in SEN2:
                out[k + "_sen"] = sec["sensitivity"]
        self._dev[p.id] = (time.time(), out)
        return out

    def prefs_for(self, p, raw=None):
        """Vorauswahl: zuletzt im Fenster gewählt, sonst wie am Drucker eingestellt, sonst Standard."""
        base = dict(DEFAULT_PREFS)
        base.update(self.device_prefs(p))
        last = (self.store.data.get("orca_prefs") or {}).get(p.id)
        if last:
            base = clean_prefs(last, base)
        return clean_prefs(raw, base) if raw else base

    def chamber_info(self, p, materials):
        fn = getattr(self, "chamber_target_for", None)
        try:
            return fn(p, materials) if fn else None
        except Exception:
            return None

    def chamber_mode(self, p, filename):
        """Für den laufenden Druck im Fenster gewählte Abluft: "printer" = U1-Voreinstellung, sonst None."""
        job = (self.store.data.get("orca_jobs") or {}).get(os.path.basename(filename or ""))
        if job and (not job.get("printer") or job.get("printer") == p.id):
            return (job.get("prefs") or {}).get("chamber")
        return None

    def apply_prefs(self, p, filename):
        """Vor dem Druckstart: im Fenster gewählte Optionen an den U1 senden und zurücklesen.
        Ohne Auswahl aus dem Fenster passiert nichts. Wirft RuntimeError, wenn der U1 sie nicht übernimmt."""
        fn = os.path.basename(filename or "")
        job = (self.store.data.get("orca_jobs") or {}).get(fn)
        if not job or (job.get("printer") and job["printer"] != p.id) or p.type != "moonraker":
            return None
        pr = clean_prefs(job.get("prefs"))
        mapping = {int(k): int(v) for k, v in (job.get("mapping") or {}).items()}
        n = getattr(p, "channels", 4)
        heads_used = sorted(set(mapping.values())) if mapping else []
        cmds = [f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={l} MAP_EXTRUDER={h}" for l, h in sorted(mapping.items()) if 0 <= h < n]
        if heads_used:
            cmds.append("SET_PRINT_USED_EXTRUDERS EXTRUDERS=" + ",".join(map(str, heads_used)))
        fh = [h for h in pr["flow_heads"] if h < n and (not heads_used or h in heads_used)]
        flow = pr["flow"] and bool(fh)
        cmds.append("SET_PRINT_PREFERENCES BED_LEVEL=%d FLOW_CALIBRATE=%d FLOW_CALIBRATE_EXTRUDERS=%s TIME_LAPSE_CAMERA=%d "
                    "AUTO_REPLENISH_FILAMENT=%d REPLENISH_IGNORE_COLOR=%d FILAMENT_ENTANGLE_DETECT=%d "
                    "FILAMENT_ENTANGLE_SEN=%s END_LED_TURN_OFF=%d"
                    % (pr["leveling"], flow, ",".join(map(str, fh)) or "-1", pr["timelapse"], pr["refill"],
                       pr["refill_any_color"], pr["entangle"], pr["entangle_sen"], pr["light_off"]))
        p.gcode("\n".join(cmds), timeout=20)
        notes = []
        try:
            p.gcode("DEFECT_DETECTION_CONFIG MAIN_ENABLE=1 NOODLE_ENABLE=%d NOODLE_SENSITIVITY=%s CLEAN_BED_ENABLE=%d "
                    "CLEAN_BED_SENSITIVITY=%s" % (pr["noodle"], pr["noodle_sen"], pr["clean_bed"], pr["clean_bed_sen"]), timeout=15)
        except Exception as e:
            notes.append(f"Überwachung nicht gesetzt: {e}")
        # Zurücklesen – Druck startet nur, wenn der U1 die Auswahl wirklich übernommen hat
        st = p._api("GET", "/printer/objects/query", params={"print_task_config": "", "defect_detection": ""}, timeout=8)
        st = (st or {}).get("status") or {}
        tc, dd = st.get("print_task_config") or {}, st.get("defect_detection") or {}
        bad = []
        if tc.get("auto_bed_leveling") is not None and bool(tc["auto_bed_leveling"]) != pr["leveling"]:
            bad.append("Bett-Leveling")
        if tc.get("time_lapse_camera") is not None and bool(tc["time_lapse_camera"]) != pr["timelapse"]:
            bad.append("Zeitraffer")
        if tc.get("flow_calibrate") is not None and bool(tc["flow_calibrate"]) != flow:
            bad.append("Flow-Kalibrierung")
        table = tc.get("extruder_map_table")
        if mapping and isinstance(table, list) and any(l >= len(table) or table[l] != h for l, h in mapping.items()):
            bad.append("Kopf-Zuordnung")
        if not tc:
            bad.append("keine Rückmeldung vom U1")
        if bad:
            raise RuntimeError("Der U1 hat die Auswahl nicht übernommen: " + ", ".join(bad))
        noodle = (dd.get("noodle") or {}).get("enable")
        if noodle is not None and bool(noodle) != pr["noodle"]:
            notes.append("Spaghetti-Erkennung nicht übernommen")
        job["applied"] = time.time()
        with self.store.lock:
            self.store._save()
        txt = (f"Optionen gesetzt: Leveling {'an (' + ('ganzes Bett' if pr['mesh'] == 'full' else 'Modellbereich') + ')' if pr['leveling'] else 'aus'}"
               f", Flow {'an' if flow else 'aus'}, Zeitraffer {'an' if pr['timelapse'] else 'aus'}"
               + (", Köpfe " + ", ".join(f"F{l + 1}→K{h + 1}" for l, h in sorted(mapping.items())) if mapping else ""))
        log.info("[%s] %s – %s%s", p.id, fn, txt, ("; " + "; ".join(notes)) if notes else "")
        return txt

    def _judge(self, f, heads, stock):
        """Bewertung eines Filaments gegen den Kopf mit derselben Nummer + Vorschläge."""
        out = {"head": f.get("head", f["id"]), "status": "unused", "after": None, "missing": None, "suggest": [], "note": ""}
        if not f["used"]:
            return out
        if out["head"] >= len(heads):
            out.update(status="nohead", note=f"Der U1 hat nur {len(heads)} Köpfe")
            return out
        h = heads[out["head"]]
        sp = h["spool"]
        need = f["grams"] or 0
        if not sp:
            out["status"] = "none"
        else:
            if f["type"] and sp["material"] and base_mat(f["type"]) != base_mat(sp["material"]):
                out.update(status="mismatch", note=f"In Orca {f['type']}, im Kopf {sp['material']}")
            elif sp["remaining"] is None:
                out["status"] = "unknown"
            elif sp["remaining"] + 0.5 < need:
                out.update(status="short", missing=round(need - sp["remaining"]), after=0)
            else:
                out.update(status="ok", after=round(sp["remaining"] - need))
        if out["status"] == "ok":
            lim = self.rest_limit() if self.rest_limit else 0
            if lim > 0 and need:
                res = self.reserve() if self.reserve else 10
                rest = sorted((o for o in stock if o["id"] != sp["id"] and not o["slot"] and o["remaining"] is not None
                               and sp.get("filament_id") and o.get("filament_id") == sp["filament_id"]
                               and need + res <= o["remaining"] <= lim and o["remaining"] < (sp["remaining"] or 0)),
                              key=lambda o: o["remaining"])
                if rest:
                    out["rest"] = rest[0]
            return out
        if out["status"] == "unknown":
            return out
        # Vorschläge: dieselbe Rolle (gleiches Filament) bzw. passendes Material+Farbe mit genug Rest
        ref = sp if sp and out["status"] == "short" else {"material": f["type"], "color": f["color"], "vendor": f["vendor"]}
        cands = []
        for s in stock:
            if sp and s["id"] == sp["id"]:
                continue
            if base_mat(s["material"]) != base_mat(ref.get("material")) or not base_mat(s["material"]):
                continue
            d = _dist(s["color"], ref.get("color") or "") if ref.get("color") and s["color"] else 999
            same_name = bool(sp) and s["name"] == sp["name"]
            if not same_name and d > 60:
                continue
            if s["remaining"] is not None and s["remaining"] + 0.5 < need:
                continue
            vend = (s["vendor"] or "").lower() == (ref.get("vendor") or "").lower() and bool(s["vendor"])
            in_head = s["slot"].split(":", 1)[1] if s["slot"] else ""
            cands.append(((0 if same_name else 1, 0 if vend else 1, d, -(s["remaining"] or 0)),
                          {"kind": "head" if in_head else "stock", "head_key": in_head, "same": same_name, "spool": s}))
        cands.sort(key=lambda x: x[0])
        out["suggest"] = [c for _, c in cands[:3]]
        return out

    # ---------- Zuweisen / Auftrag merken ----------
    def do_assign(self, body):
        p = self.printer(body.get("printer"))
        key = body.get("head_key")
        if not p or key not in {s["key"] for s in p.slots()}:
            raise ValueError("Kopf unbekannt")
        sid = body.get("spool_id")
        sid = int(sid) if sid not in (None, "", 0) else None
        res = {}

        def run():
            try:
                res["warn"] = self.assign(p, key, sid)
            except Exception as e:
                res["warn"] = f"Zuweisen: {e}"
            try:
                self.spoolman.invalidate()
            except Exception:
                pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(2.5)          # Spoolman/U1 können dauern – das Fenster wartet nicht länger
        if t.is_alive():
            return {"ok": True, "warning": ""}
        return {"ok": True, "warning": res.get("warn") or ""}

    def remember_job(self, body):
        """Auswahl aus dem Sendefenster merken (Dateiname → Optionen). Wird in Stufe 2 vor dem Start angewendet.
        Bambu (Datei liegt schon in PrintHub): gleich an Bambuddy weitergeben."""
        if body.get("pending") and self.inbox:
            return self.inbox.send(body["pending"], body)
        fn = os.path.basename(body.get("filename") or "")
        if not fn:
            raise ValueError("Dateiname fehlt")
        jobs = self.store.data.setdefault("orca_jobs", {})
        now = time.time()
        for k in [k for k, v in jobs.items() if now - v.get("t", 0) > 90 * 86400]:   # für „Nochmal drucken“ lange merken
            jobs.pop(k, None)
        pid = body.get("printer") or ""
        need = {}                     # Kopf → Gramm (für die Prüfung kurz vor einem geplanten Start)
        for x in ((body.get("prefs") or {}).get("_need") or [])[:16]:
            try:
                need[str(int(x["head"]))] = round(need.get(str(int(x["head"])), 0) + float(x["grams"] or 0), 1)
            except (TypeError, ValueError, KeyError):
                pass
        prefs = clean_prefs(body.get("prefs"))
        mapping = {}
        for k, v in (body.get("mapping") or {}).items():
            try:
                mapping[str(int(k))] = int(v)
            except (TypeError, ValueError):
                pass
        plan = body.get("plan") if isinstance(body.get("plan"), dict) else {}
        plan = {"mode": plan.get("mode") if plan.get("mode") in ("now", "at", "end", "window", "after", "in") else "now",
                "time": str(plan.get("time") or "")[:20]}
        try:
            secs = int(float(body.get("seconds") or 0))
        except (TypeError, ValueError):
            secs = 0
        if prefs.get("preheat") and plan["mode"] == "now":
            plan = {"mode": "in", "time": str(prefs["preheat"])}       # erst vorwärmen, dann starten
        if plan["mode"] == "in" and self.plan_abs:
            plan = self.plan_abs(plan)                                  # „in 20 min“ → feste Uhrzeit
        if plan["mode"] not in ("now", "after") and self.plan_preview:
            self.plan_preview({"plan": plan, "seconds": secs})          # wirft bei ungültiger Zeit
        jobs[fn] = {"t": now, "printer": pid, "prefs": prefs, "mapping": mapping, "plan": plan, "seconds": secs,
                    "warnings": body.get("warnings") or [], "need": need}
        if pid:
            self.store.data.setdefault("orca_prefs", {})[pid] = prefs
        with self.store.lock:
            self.store._save()
        log.info("Orca-Sendefenster: „%s“ – Optionen %s%s", fn, jobs[fn]["prefs"],
                 f", gesendet trotz {len(jobs[fn]['warnings'])} Warnung(en)" if jobs[fn]["warnings"] else "")
        return {"ok": True}
