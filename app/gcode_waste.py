"""Abfall eines Drucks aus dem G-Code: Reinigungsturm (Prime/Wipe tower), Spülen (Flush/Purge) – in Gramm.

Läuft einmal beim Hochladen aus Orca (im Hintergrund) und merkt sich das Ergebnis je Dateiname; beim Druckende wandert
es in den Verlauf. Zählt die Extrusion in Abschnitten, die der Slicer als Turm/Spülen markiert (;TYPE: bzw. ; FEATURE:)
und zwischen ; FLUSH_START und ; FLUSH_END (Bambu-„Poop“)."""
import io
import math
import re

RE_TYPE = re.compile(r"^;\s*(?:TYPE|FEATURE)\s*:\s*(.+?)\s*$", re.I)
RE_E = re.compile(r"\bE(-?\d*\.?\d+)")
RE_CFG = re.compile(r"^;\s*(filament_density|filament_diameter)\s*=\s*(.+)$")
WASTE_WORDS = ("tower", "flush", "purge", "prime", "turm")


def _is_waste(t):
    t = t.lower()
    return any(w in t for w in WASTE_WORDS)


def analyze(data):
    """data: G-Code als bytes. Rückgabe: {"g": Gramm gesamt, "per_tool": {T: g}} oder None."""
    if not data:
        return None
    dens, diam = [], []
    tail = data[-300_000:].decode("utf-8", "ignore").splitlines()
    for ln in tail:
        m = RE_CFG.match(ln)
        if m:
            vals = []
            for x in m.group(2).replace(";", ",").split(","):
                try:
                    vals.append(float(x.strip().strip('"')))
                except ValueError:
                    vals.append(None)
            (dens if m.group(1) == "filament_density" else diam)[:] = vals
    rel, e_last, waste, flush, tool = True, 0.0, False, False, 0
    mm = {}
    for raw in io.BytesIO(data):
        if not raw:
            continue
        c = raw[0]
        if c == 59:  # ';'
            s = raw.decode("utf-8", "ignore").strip()
            m = RE_TYPE.match(s)
            if m:
                waste = _is_waste(m.group(1))
            elif s.startswith("; FLUSH_START"):
                flush = True
            elif s.startswith("; FLUSH_END"):
                flush = False
            continue
        if c == 84:  # 'T'
            s = raw.split(b";")[0].strip()
            if len(s) <= 3 and s[1:].isdigit():
                tool = int(s[1:])
            continue
        if c == 77:  # 'M'
            s = raw.split(b";")[0].strip()
            if s == b"M83":
                rel = True
            elif s == b"M82":
                rel = False
            continue
        if c != 71:  # 'G'
            continue
        s = raw.split(b";")[0]
        if s.startswith(b"G92"):
            m = RE_E.search(s.decode("ascii", "ignore"))
            if m:
                e_last = float(m.group(1))
            continue
        if not (s.startswith(b"G1") or s.startswith(b"G0") or s.startswith(b"G2") or s.startswith(b"G3")):
            continue
        if b"E" not in s:
            continue
        m = RE_E.search(s.decode("ascii", "ignore"))
        if not m:
            continue
        e = float(m.group(1))
        de = e if rel else e - e_last
        if not rel:
            e_last = e
        if de > 0 and (waste or flush):
            mm[tool] = mm.get(tool, 0.0) + de
    if not mm:
        return {"g": 0.0, "per_tool": {}}
    per = {}
    for t, l in mm.items():
        d = dens[t] if t < len(dens) and dens[t] else 1.24
        dia = diam[t] if t < len(diam) and diam[t] else 1.75
        per[f"T{t}"] = round(l * math.pi * (dia / 2) ** 2 / 1000 * d, 2)
    return {"g": round(sum(per.values()), 1), "per_tool": per}
