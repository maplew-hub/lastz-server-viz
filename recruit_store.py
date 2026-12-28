"""Recruiting data: storage + rules, with no Streamlit in it.

Used by recruiting.py (the website tabs) and by ~/lastz-tools/recruit_scan.py (the
scan tool), so both agree on tiers, projections and the shape of the Sheet tabs.

Everything lives in "Recruit ..." tabs of the Migrate Scout spreadsheet. Migrate
Scout's Sync to Sheets only rewrites its own tabs, so these survive every sync.
Rows are never deleted: removing something sets its Active cell to "no".
"""
import json
import os
import threading
import uuid
from datetime import date, datetime, timezone

import pandas as pd

LOADED_MTIME = os.path.getmtime(__file__)   # app.py reloads this module when the file is newer

T_PACKAGES = "Recruit Packages"
T_MEMBERS  = "Recruit Players"
T_SETTINGS = "Recruit Settings"
T_SCANS    = "Recruit Scan Requests"
T_LOG      = "Recruit Log"
T_MASTER   = "Recruit Master List"

HEADERS = {
    T_PACKAGES: ["Package ID", "Package", "Owner", "Status", "Priority", "Contact",
                 "Next Step", "Follow Up", "Notes", "Created", "Updated", "Active"],
    T_MEMBERS:  ["Row ID", "Package ID", "UID", "Name", "Server", "Tag", "Alliance",
                 "Score When Added", "Stage", "Note", "Added By", "Added", "Updated", "Active"],
    T_SETTINGS: ["Setting", "Value", "Updated By", "Updated"],
    T_SCANS:    ["Request ID", "UID", "Name", "Requested By", "Requested", "Done"],
    T_LOG:      ["Time", "Who", "Action", "Detail"],
}
MASTER_HEADER = ["Player", "UID", "Server", "Tag", "Alliance", "Migrate Power", "Tier Now",
                 "Likely At Migration", "Likely Tier", "Package", "Owner", "Package Status",
                 "Player Stage", "Contact", "Note", "Last Scan", "Also In"]

STATUSES  = ["Scouting", "Contacted", "Talking", "Committed", "On hold", "Declined"]
STAGES    = ["Not asked", "Interested", "Yes", "Maybe", "No"]
PRIORITIES = ["High", "Normal", "Low"]
DEAD_STATUSES = {"Declined"}

TIERS = ["Elite", "Advanced", "Medium", "Regular"]
UNSCANNED = "Unscanned"

# A tier starts strictly above its number, as in the game ("Regular" is <= the first).
PRESETS = {
    "Best guess: repeat the last jump (80 / 240 / 380M)": (80, 240, 380),
    "Low guess: +40M on last time (100 / 200 / 310M)":    (100, 200, 310),
    "Last migration, Oct 2026 (60 / 160 / 270M)":         (60, 160, 270),
}
DEFAULTS = {
    "medium_over_m": 80, "advanced_over_m": 240, "elite_over_m": 380,
    # Slots per server in the October migration (get.migrate.servers.detail).
    "slots_elite": 1, "slots_advanced": 5, "slots_medium": 40, "slots_regular": 60,
    "migration_date": "2027-01-27",   # season end; the real event isn't announced yet
    "home_server": 241,
}
# Median growth of players on 193-256 from late Oct to Dec 20, 2026: ~31% in 54 days,
# about the same at every score level. Used only for players without enough scans.
FALLBACK_DAILY_GROWTH = 0.0057
OWN_PACE_WEIGHT = 0.5


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

def csv_bytes(df):
    """CSV that Excel opens correctly: UTF-8 with a BOM, so Korean etc. names survive, and
    text that Excel would run as a formula (a player named "=1+1") kept as text."""
    out = df.copy()
    for c in out.columns:
        if pd.api.types.is_float_dtype(out[c]) and (out[c].dropna() % 1 == 0).all():
            out[c] = out[c].astype("Int64")   # 35, not 35.0
        elif not (pd.api.types.is_numeric_dtype(out[c]) or pd.api.types.is_datetime64_any_dtype(out[c])):
            out[c] = [f"'{v}" if isinstance(v, str) and v[:1] in "=+-@\t\r" and v else v for v in out[c]]
    return out.to_csv(index=False).encode("utf-8-sig")

def new_id():
    return uuid.uuid4().hex[:10]

def clean_uid(v):
    s = str(v if v is not None else "").strip()
    return s[:-2] if s.endswith(".0") else ("" if s.lower() in ("nan", "none") else s)

def is_active(row):
    return str(row.get("Active", "")).strip().lower() != "no"

def parse_day(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None

def settings_from_rows(rows):
    out = dict(DEFAULTS)
    for r in rows:
        k, v = r.get("Setting"), str(r.get("Value", "")).strip()
        if k not in DEFAULTS or not v:
            continue
        if k == "migration_date":
            if parse_day(v):
                out[k] = v[:10]
        else:
            try:
                out[k] = int(float(v))
            except ValueError:
                pass
    return out

def tier_for(score, settings):
    if score is None or score != score:
        return UNSCANNED
    for tier, key in (("Elite", "elite_over_m"), ("Advanced", "advanced_over_m"),
                      ("Medium", "medium_over_m")):
        if score > settings[key] * 1_000_000:
            return tier
    return "Regular"

def project_score(scans, score, last_scan, target):
    """Expected score on `target`. scans = [(date, score)] oldest first. Uses the
    player's own pace over their last ~75 days (when the scans span 14+ days) averaged
    with the typical pace, else just the typical pace. The game only records a best score, so this never goes down."""
    if score is None or score != score:
        return None
    if last_scan is None or target is None or target <= last_scan:
        return score
    ahead = (target - last_scan).days
    recent = [(d, v) for d, v in scans if v and 0 <= (last_scan - d).days <= 75]
    pace = score * FALLBACK_DAILY_GROWTH
    if len(recent) >= 2 and (recent[-1][0] - recent[0][0]).days >= 14:
        own = (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0]).days
        pace = OWN_PACE_WEIGHT * own + (1 - OWN_PACE_WEIGHT) * pace
    return score + max(pace, 0) * ahead

def master_rows(data, info, settings):
    """info: uid -> dict(name, server, tag, alliance, score, last_scan, likely)."""
    pkgs = {p["Package ID"]: p for p in data[T_PACKAGES] if is_active(p)}
    members = [m for m in data[T_MEMBERS] if is_active(m) and m["Package ID"] in pkgs]
    where = {}
    for m in members:
        if m["UID"]:
            where.setdefault(m["UID"], []).append(m["Package ID"])
    rows = []
    for m in members:
        p, i = pkgs[m["Package ID"]], info.get(m["UID"], {})
        score, likely = i.get("score"), i.get("likely")
        others = [pkgs[x]["Package"] for x in where.get(m["UID"], []) if x != m["Package ID"]]
        rows.append([i.get("name") or m["Name"], m["UID"], i.get("server") or m["Server"],
                     i.get("tag") or m["Tag"], i.get("alliance") or m["Alliance"],
                     int(score) if score is not None else "", tier_for(score, settings),
                     int(likely) if likely is not None else "", tier_for(likely, settings),
                     p["Package"], p["Owner"], p["Status"], m["Stage"], p["Contact"], m["Note"],
                     str(i.get("last_scan") or ""), ", ".join(others)])
    rows.sort(key=lambda r: (r[5] == "", -(r[5] or 0)))
    return rows


# ── Storage ──────────────────────────────────────────────────────────────────

def _col_letter(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s

def _dicts(values, header):
    if not values:
        return []
    have = values[0]
    return [{h: (row[have.index(h)] if h in have and have.index(h) < len(row) else "")
             for h in header} for row in values[1:] if any(row)]

class SheetStore:
    def __init__(self, client, sheet_id):
        self._sh = client.open_by_key(sheet_id)
        self._lock = threading.RLock()
        self._ensure()

    def _ensure(self):
        have = {w.title: w for w in self._sh.worksheets()}
        for tab, header in HEADERS.items():
            if tab not in have:
                ws = self._sh.add_worksheet(tab, rows=1000, cols=len(header))
                ws.update([header], "A1", value_input_option="RAW")
                ws.freeze(rows=1)
        if T_MASTER not in have:
            ws = self._sh.add_worksheet(T_MASTER, rows=1000, cols=len(MASTER_HEADER))
            ws.update([MASTER_HEADER], "A1", value_input_option="RAW")
            ws.freeze(rows=1)

    def read_all(self):
        tabs = list(HEADERS)
        res = self._sh.values_batch_get([f"'{t}'" for t in tabs],
                                        params={"valueRenderOption": "UNFORMATTED_VALUE"})
        out = {}
        for t, vr in zip(tabs, res["valueRanges"]):
            vals = [[str(c) for c in row] for row in vr.get("values", [])]
            out[t] = _dicts(vals, HEADERS[t])
        return out

    def append(self, tab, rows):
        """RAW, so a name like "=1+1" stays text instead of becoming a formula."""
        if rows:
            self._sh.worksheet(tab).append_rows(
                [[str(r.get(h, "")) for h in HEADERS[tab]] for r in rows],
                value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A1")

    def update(self, tab, changes):
        """changes: {row id: {column: value}}. The row is looked up fresh by ID each time,
        so two people saving at once can't write onto each other's rows."""
        if not changes:
            return
        ws = self._sh.worksheet(tab)
        with self._lock:
            vals = ws.get_all_values()
            head = vals[0]
            found, cells = set(), []
            for n, row in enumerate(vals[1:], start=2):
                if row[0] in changes:
                    found.add(row[0])
                    for col, v in changes[row[0]].items():
                        cells.append({"range": f"{_col_letter(head.index(col) + 1)}{n}",
                                      "values": [[str(v)]]})
            missing = set(changes) - found
            if missing:
                raise KeyError(f"{len(missing)} row(s) no longer in {tab}")
            ws.batch_update(cells, value_input_option="RAW")

    def write_master(self, rows):
        ws = self._sh.worksheet(T_MASTER)
        blank = [""] * len(MASTER_HEADER)
        # Overwrite in place and blank any leftover rows, so readers never see it empty.
        old = len(ws.col_values(1))
        body = [MASTER_HEADER] + rows + [blank] * max(0, old - len(rows) - 1)
        if len(body) > ws.row_count:
            ws.add_rows(len(body) - ws.row_count)
        ws.update(body, "A1", value_input_option="RAW")

class FileStore:
    """Same interface on a JSON file. For tests (RECRUIT_TEST_FILE), never the live site."""
    def __init__(self, path):
        self._path = path
        if not os.path.exists(path):
            self._save({t: [] for t in HEADERS})
    def _save(self, d):
        with open(self._path, "w") as f:
            json.dump(d, f)
    def read_all(self):
        with open(self._path) as f:
            d = json.load(f)
        return {t: d.get(t, []) for t in HEADERS}
    def append(self, tab, rows):
        d = self.read_all()
        d[tab] += [{h: str(r.get(h, "")) for h in HEADERS[tab]} for r in rows]
        self._save(d)
    def update(self, tab, changes):
        d, key = self.read_all(), HEADERS[tab][0]
        ids = {r[key] for r in d[tab]}
        if set(changes) - ids:
            raise KeyError("row missing")
        for r in d[tab]:
            r.update({k: str(v) for k, v in changes.get(r[key], {}).items()})
        self._save(d)
    def write_master(self, rows):
        with open(self._path + ".master.json", "w") as f:
            json.dump([MASTER_HEADER] + rows, f)
