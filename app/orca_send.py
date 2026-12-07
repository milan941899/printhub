"""Sendefenster für das PrintHub-Orca-Plugin (Snapmaker U1 / Klipper).

Das Plugin in OrcaSlicer schickt nach dem Slicen einen Auszug des G-Codes (Anfang + Ende) hierher.
PrintHub liest daraus Filamente, Gramm, Zeit, Vorschaubild und vergleicht mit den Spulen in den Köpfen
(Spoolman): reicht die Rolle? passt das Material? gibt es dieselbe Rolle im Lager oder in einem anderen Kopf?
PrintHub bucht hier nichts in Spoolman – das macht weiterhin nur die normale Verbrauchsbuchung nach dem Druck.
"""
import logging
import os
import re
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
    n = max(len(grams), len(types), len(colors))
    fils = []
    for i in range(n):
        g = grams[i] if i < len(grams) else 0.0
        fils.append({"id": i, "grams": round(g, 1), "used": g > 0.0,
                     "type": types[i] if i < len(types) else "",
                     "color": _hex(colors[i] if i < len(colors) else ""),
                     "vendor": vendors[i] if i < len(vendors) else "",
                     "profile": names[i] if i < len(names) else ""})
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
    return {"filaments": fils, "grams": round(sum(f["grams"] for f in fils), 1), "seconds": secs,
            "layers": int(_nums(layers)[0]) if _nums(layers) else None,
            "changes": int(_nums(changes)[0]) if _nums(changes) else None,
            "thumbnail": thumb, "printer_model": printer.strip('"')}


class OrcaSend:
    def __init__(self, printers, store, spoolman, assign, default_pid, data_dir, static_dir):
        self.printers, self.store, self.spoolman = printers, store, spoolman
        self.assign, self.default_pid = assign, default_pid
        self.data_dir, self.static = data_dir, static_dir

    # ---------- Seite ----------
    def page(self):
        with open(os.path.join(self.static, "orca-send.html"), encoding="utf-8") as f:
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
        return html.replace("__HEAD_IMG__", img)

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
                "initial": round(sp["initial"]) if sp.get("initial") else None, "where": where, "slot": key or ""}

    def check(self, body):
        p = self.printer(body.get("printer"))
        if not p:
            raise ValueError("Kein Klipper-Drucker (U1) in PrintHub eingerichtet")
        job = parse_job(body.get("head") or "", body.get("tail") or "")
        try:
            spools = self.spoolman.spools(max_age=5)
        except Exception as e:
            raise ValueError(f"Spoolman nicht erreichbar: {e}")
        by_id = {s["id"]: s for s in spools}
        heads = []
        for i, sl in enumerate(p.slots()):
            sid = self.store.get_slot(p.id, sl["key"])
            heads.append({"n": i, "key": sl["key"], "label": f"Kopf {i + 1}",
                          "spool": self._spool_out(by_id.get(sid)) if sid else None,
                          "printer_material": sl.get("material") or "", "printer_color": sl.get("color") or ""})
        stock = [self._spool_out(s) for s in spools if (s.get("remaining") is None or s["remaining"] > 0)]
        for f in job["filaments"]:
            f.update(self._judge(f, heads, stock))
        st = p.status() if p.online else {}
        printer = {"id": p.id, "name": p.name, "online": bool(p.online),
                   "state": st.get("state") or ("aus" if not p.online else ""),
                   "printing": bool(st.get("printing")), "job": st.get("job") or "",
                   "queue": len([q for q in (self.store.data.get("queue") or []) if q.get("pid") == p.id]) if isinstance(self.store.data.get("queue"), list) else 0}
        return {"printer": printer, "heads": heads, "job": job, "spools": stock,
                "name": os.path.basename(body.get("filename") or "")}

    def _judge(self, f, heads, stock):
        """Bewertung eines Filaments gegen den Kopf mit derselben Nummer + Vorschläge."""
        out = {"head": f["id"], "status": "unused", "after": None, "missing": None, "suggest": [], "note": ""}
        if not f["used"]:
            return out
        if f["id"] >= len(heads):
            out.update(status="nohead", note=f"Der U1 hat nur {len(heads)} Köpfe")
            return out
        h = heads[f["id"]]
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
        if out["status"] in ("ok", "unknown"):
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
        warn = self.assign(p, key, sid)
        try:
            self.spoolman.invalidate()
        except Exception:
            pass
        return {"ok": True, "warning": warn}

    def remember_job(self, body):
        """Auswahl aus dem Sendefenster merken (Dateiname → Optionen). Wird in Stufe 2 vor dem Start angewendet."""
        fn = os.path.basename(body.get("filename") or "")
        if not fn:
            raise ValueError("Dateiname fehlt")
        jobs = self.store.data.setdefault("orca_jobs", {})
        now = time.time()
        for k in [k for k, v in jobs.items() if now - v.get("t", 0) > 7 * 86400]:
            jobs.pop(k, None)
        jobs[fn] = {"t": now, "printer": body.get("printer") or "", "prefs": body.get("prefs") or {},
                    "warnings": body.get("warnings") or []}
        with self.store.lock:
            self.store._save()
        log.info("Orca-Sendefenster: „%s“ – Optionen %s%s", fn, jobs[fn]["prefs"],
                 f", gesendet trotz {len(jobs[fn]['warnings'])} Warnung(en)" if jobs[fn]["warnings"] else "")
        return {"ok": True}
