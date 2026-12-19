"""Gibt es ein neueres PrintHub-Image? Fragt GitHub nach dem letzten erfolgreichen Image-Bau auf main
und vergleicht ihn mit der laufenden Version (PRINTHUB_VERSION = „JJJJ.MM.TT-<kurz-sha>“).
Aktualisiert wird weiter in Unraid (kein Docker-Zugriff nötig)."""
import logging
import os
import threading
import time

import requests

log = logging.getLogger("update")
REPO = "milan941899/printhub"
API = f"https://api.github.com/repos/{REPO}"


class SelfUpdate:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.state = {"checked": 0}

    @staticmethod
    def current_sha():
        v = os.environ.get("PRINTHUB_VERSION", "dev")
        return v.rsplit("-", 1)[-1] if "-" in v else None

    def _get(self, path, **params):
        h = {"Accept": "application/vnd.github+json", "User-Agent": "PrintHub"}
        tok = (self.settings.get("gh_token") or "").strip()
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        r = requests.get(API + path, headers=h, params=params, timeout=15)
        if r.status_code == 404:
            raise RuntimeError("GitHub: Repo nicht gefunden – bei privatem Repo in Einstellungen → System einen GitHub-Token eintragen")
        r.raise_for_status()
        return r.json()

    def check(self):
        cur = self.current_sha()
        out = {"checked": time.time(), "current": os.environ.get("PRINTHUB_VERSION", "dev")}
        try:
            runs = self._get("/actions/workflows/docker.yml/runs", branch="main", status="success", per_page=1)
            run = (runs.get("workflow_runs") or [None])[0]
            if run:
                sha = run["head_sha"]
                out.update(latest=sha[:7], built=run.get("updated_at"))
                if cur and not sha.startswith(cur):
                    try:
                        cmp_ = self._get(f"/compare/{cur}...{sha}")
                        out["behind"] = cmp_.get("ahead_by")
                        out["changes"] = [c["commit"]["message"].split("\n")[0][:140] for c in cmp_.get("commits", [])][::-1][:15]
                    except Exception:
                        out["behind"] = None
                    out["available"] = out.get("behind") != 0
        except Exception as e:
            out["error"] = str(e)[:200]
        with self.lock:
            self.state = out
        return out

    def get(self, force=False):
        with self.lock:
            st = dict(self.state)
        if force or time.time() - st.get("checked", 0) > 1800:
            st = self.check()
        return st
