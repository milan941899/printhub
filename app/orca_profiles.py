"""Orca-Filamentprofile beim Filament-Sync des U1 gezielt treffen.

Orca (SnapmakerPrinterAgent) fragt beim „Synchronisieren“ /printer/objects/query?print_task_config&filament_detect ab –
über PrintHub. Pro Kopf nimmt Orca dann unter den sichtbaren, kompatiblen, eigenständigen (nicht abgeleiteten)
Filamentprofilen mit gleichem filament_vendor und filament_type das mit der nächsten Standardfarbe; bei Gleichstand
gewinnt das zuerst gefundene. Der Untertyp wird nur bei CF/GF/HS/SnapSpeed/Silk/Wood/Matte/Marble angehängt.

PrintHub kennt die Profile (das Plugin schickt die Liste, nur lesend) und die Rolle in jedem Kopf. Es wählt das
gewünschte Profil (je Sorte einstellbar, sonst: eigenes Profil bevorzugt) und schreibt in die Antwort an Orca genau
dessen Hersteller und Typ. Die Farbe bleibt echt. Wo Orca trotzdem ein anderes Profil nähme, liefert check() den Grund.
"""
import time

SUB_SUFFIX = {"CF": "-CF", "GF": "-GF", "SNAPSPEED": " HIGH SPEED", "HS": " HIGH SPEED"}
SUB_WORD = ("SILK", "WOOD", "MATTE", "MARBLE")


def _s(v):
    return (v or "").strip()


def combine_type(ftype, sub):
    """Wie Orca den Typ aus filament_type + filament_sub_type bildet."""
    base = _s(ftype).upper() or "PLA"
    s = _s(sub).upper()
    if s in SUB_SUFFIX:
        return base + SUB_SUFFIX[s]
    if s in SUB_WORD:
        return base + " " + s
    return base


def _rgb(c):
    c = _s(c).lstrip("#")[:6]
    try:
        return int(c, 16) if len(c) == 6 else 0
    except ValueError:
        return 0


def _dist(a, b):
    return sum((((a >> k) & 255) - ((b >> k) & 255)) ** 2 for k in (16, 8, 0))


def usable(pr):
    return pr.get("vis") and pr.get("comp") and pr.get("base")


def predict(presets, vendor, ftype, color):
    """Welches Profil Orca nehmen würde (oder None)."""
    want, best, bd = _rgb(color), None, None
    for pr in presets:
        if not usable(pr) or _s(pr.get("vendor")) != _s(vendor) or _s(pr.get("type")).upper() != _s(ftype).upper():
            continue
        d = _dist(want, _rgb(pr.get("color")))
        if bd is None or d < bd:
            best, bd = pr, d
    return best


def _base_mat(material):
    m = _s(material).upper().replace("+", " ").split()
    return m[0] if m else ""


def candidates(presets, material):
    """Profile, die zum Material einer Sorte passen (für die Auswahl im Lager)."""
    base = _base_mat(material)
    out = [pr for pr in presets if pr.get("comp") and base and _s(pr.get("type")).upper().split("-")[0].split()[0:1] == [base]]
    return sorted(out, key=lambda pr: (bool(pr.get("sys")), not usable(pr), pr["name"].lower()))


def target(presets, fil, chosen=""):
    """Gewünschtes Profil für eine Sorte: fest eingestellt, sonst eigenes Profil (Hersteller + Material passend,
    nächste Farbe) vor System-Profil."""
    if chosen:
        return next((pr for pr in presets if pr["name"] == chosen), None)
    vendor, color = _s(fil.get("vendor")).lower(), fil.get("color") or ""
    base = _base_mat(fil.get("material"))
    pool = [pr for pr in presets if usable(pr) and _s(pr.get("vendor")).lower() == vendor
            and _s(pr.get("type")).upper().split("-")[0].split()[0:1] == [base]]
    if not pool:
        return None
    words = set(f"{fil.get('material') or ''} {fil.get('name') or ''}".upper().replace("-", " ").replace("+", " ").split())
    special = {"SILK", "WOOD", "MATTE", "MARBLE", "CF", "GF", "HS", "SNAPSPEED"}

    def score(pr):
        t = set(_s(pr.get("type")).upper().replace("-", " ").split())
        n = set(_s(pr.get("name")).upper().replace("-", " ").replace("@", " ").split())
        sub_miss = len((t & special) ^ (words & special))         # Matte/Silk/CF … muss zur Sorte passen
        return (bool(pr.get("sys")), sub_miss, -len(n & words), _dist(_rgb(color), _rgb(pr.get("color"))))
    pool.sort(key=score)
    return pool[0]


def check(presets, fil, chosen=""):
    """{target, predicted, ok, hint, vendor, type} für eine Sorte im Kopf."""
    tg = target(presets, fil, chosen)
    if not tg:
        why = (f"gewähltes Profil „{chosen}“ gibt es in Orca nicht (mehr)" if chosen else
               f"kein passendes Orca-Profil für {fil.get('vendor') or '?'} {fil.get('material') or '?'} – "
               "Hersteller und Material im Orca-Profil wie in Spoolman eintragen")
        return {"target": None, "predicted": None, "ok": False, "hint": why}
    out = {"target": tg["name"], "vendor": _s(tg.get("vendor")), "type": _s(tg.get("type")).upper()}
    if not usable(tg):
        miss = [t for k, t in (("vis", "in der Filamentliste anhaken"), ("comp", "für den U1 kompatibel machen"),
                               ("base", "von der Vorlage lösen (eigenständig speichern)")) if not tg.get(k)]
        out.update(predicted=None, ok=False, hint=f"„{tg['name']}“: " + ", ".join(miss))
        return out
    pr = predict(presets, out["vendor"], out["type"], fil.get("color"))
    out["predicted"] = pr["name"] if pr else None
    out["ok"] = bool(pr and pr["name"] == tg["name"])
    if not out["ok"] and pr:
        out["hint"] = (f"Orca nähme „{pr['name']}“ (gleicher Hersteller/Typ, Farbe näher) – in Orca ausblenden "
                       f"oder in „{tg['name']}“ die Standardfarbe auf {fil.get('color') or 'die Rollenfarbe'} setzen")
    return out


class OrcaProfiles:
    def __init__(self, store):
        self.store = store

    def save_list(self, body):
        lst = []
        for pr in (body.get("presets") or [])[:3000]:
            if not isinstance(pr, dict) or not pr.get("name"):
                continue
            lst.append({"name": str(pr["name"])[:120], "sys": bool(pr.get("sys")), "vis": bool(pr.get("vis")),
                        "comp": bool(pr.get("comp")), "base": bool(pr.get("base")), "vendor": _s(str(pr.get("vendor") or ""))[:60],
                        "type": _s(str(pr.get("type") or ""))[:40], "color": _s(str(pr.get("color") or ""))[:9]})
        printer = {k: str(body.get(k) or "")[:200] for k in ("printer", "host", "host_type")}
        with self.store.lock:
            d = self.store.data.setdefault("orca_presets", {})
            d[printer["printer"] or "?"] = {**printer, "t": time.time(), "list": lst}
            for k in sorted(d, key=lambda k: d[k].get("t", 0))[:-6]:   # höchstens 6 Orca-Druckerprofile merken
                d.pop(k, None)
            self.store._save()
        return {"ok": True, "n": len(lst)}

    def presets_for(self, p):
        """Profilliste, die zu diesem Klipper-Drucker gehört (das Orca-Druckerprofil, das auf ihn zeigt)."""
        d = self.store.data.get("orca_presets") or {}
        if not d:
            return []
        es = sorted(d.values(), key=lambda e: -e.get("t", 0))
        for test in (lambda e: f"/mr/{p.id}" in e.get("host", ""),
                     lambda e: e.get("host_type", "").lower() in ("moonraker", "klipper"),
                     lambda e: p.name.lower() in e.get("printer", "").lower() or "u1" in e.get("printer", "").lower()):
            hit = next((e for e in es if test(e)), None)
            if hit:
                return hit["list"]
        rest = [e for e in es if "/bambu/" not in e.get("host", "")]
        return rest[0]["list"] if rest else []

    def chosen(self, fid):
        return (self.store.data.get("orca_profile") or {}).get(str(fid), "")

    def set_chosen(self, fid, name):
        with self.store.lock:
            d = self.store.data.setdefault("orca_profile", {})
            if name:
                d[str(int(fid))] = str(name)[:120]
            else:
                d.pop(str(int(fid)), None)
            self.store._save()
