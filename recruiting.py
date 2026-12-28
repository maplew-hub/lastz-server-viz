"""The two recruiting tabs: "Recruiting" (find players, build packages) and
"Master List" (everyone's packages together). Rules and storage: recruit_store.py.

Sign-in: secrets need
    [recruiting]
    team_code = "..."   # recruiters: edit their own packages, see everyone's
    lead_code = "..."   # leads: edit everything, change tiers and slots
Without those the tabs stay closed, because the site itself is open to anyone.
"""
import hashlib
import hmac
import os
import re
import time
from datetime import date

import pandas as pd
import streamlit as st

import recruit_store as rs

LOADED_MTIME = os.path.getmtime(__file__)   # app.py reloads this module when the file is newer

TIER_COLOR = {"Elite": "#e76f51", "Advanced": "#e9c46a", "Medium": "#2a9d8f",
              "Regular": "#6c8ea4", rs.UNSCANNED: "#777777"}
STALE_DAYS = 7
SUPER_LONG_LIST = 500   # rows shown in the player finder
POOL = (193, 256)       # servers in our migration pool


# ── Data ─────────────────────────────────────────────────────────────────────

@st.cache_resource(show_spinner=False)
def _store():
    test_file = os.environ.get("RECRUIT_TEST_FILE")
    if test_file:
        return rs.FileStore(test_file)
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"],
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return rs.SheetStore(gspread.authorize(creds), st.secrets["sheet_id"])

@st.cache_data(ttl=30, show_spinner=False)
def _read():
    return _store().read_all()

def _write(message, *steps):
    """Runs the writes, then reloads the page with fresh data and a confirmation."""
    try:
        for fn in steps:
            fn()
    except Exception as e:
        _read.clear()
        st.error(f"Not saved: {e}. Check the list before trying again.")
        return
    _read.clear()
    st.session_state["rec_flash"] = message
    st.session_state["rec_master_due"] = True
    st.rerun()

def _log(action, detail):
    return lambda: _store().append(rs.T_LOG, [
        {"Time": rs.now_iso(), "Who": _me(), "Action": action, "Detail": detail}])

@st.cache_data(ttl=300, show_spinner=False)
def _scan_index(_load_history, day):
    hist = _load_history()
    return {u: list(zip(g["Date"], g["Migrate"])) for u, g in hist.groupby("UID", sort=False)}

@st.cache_data(ttl=300, show_spinner="Working out likely tiers…")
def _player_frame(_players_df, _load_history, stamp, day, target_iso):
    """One row per player with a projected score. Cached: ~65k rows."""
    df = _players_df
    out = pd.DataFrame({
        "UID": df["UID"].map(rs.clean_uid) if "UID" in df else "",
        "Name": df["Name"].astype(str), "Server": df["Server"],
        "Tag": df["Tag"].astype(str), "Alliance": df["Alliance"].astype(str),
        "HQ": df["HQ"], "Power": df["Power"], "Score": df["Migrate Power"],
        "Hero": df["Hero Power"], "Science": df["Science"], "Tank": df["Tank"],
        "Scan Age": df["Scan Age (Days)"] if "Scan Age (Days)" in df else None,
        "Last Scan": pd.to_datetime(df["Detail Seen"], errors="coerce", format="mixed").dt.date
                     if "Detail Seen" in df else None,
        "Old Package": df["Package"],
    }).reset_index(drop=True)
    for c in ("Tag", "Alliance"):
        out[c] = out[c].replace({"nan": "", "None": ""})
    scans, target = _scan_index(_load_history, day), rs.parse_day(target_iso)
    likely, g30 = [], []
    for uid, score, last in zip(out["UID"], out["Score"], out["Last Scan"]):
        s = scans.get(uid, [])
        if pd.isna(score):
            likely.append(None); g30.append(None)
            continue
        last = last if pd.notna(last) else (s[-1][0] if s else None)
        likely.append(rs.project_score(s, float(score), last, target))
        base = [v for d, v in s if last and 14 <= (last - d).days <= 45]
        g30.append((float(score) / base[-1] - 1) * 100 if base and base[-1] else None)
    out["Likely"] = pd.to_numeric(pd.Series(likely), errors="coerce")
    out["Growth %"] = pd.to_numeric(pd.Series(g30), errors="coerce")
    return out


class Ctx:
    """Everything the views need, worked out once per run."""
    def __init__(self, players_df, load_history):
        self.data = _read()
        self.cfg = rs.settings_from_rows(self.data[rs.T_SETTINGS])
        stamp = (len(players_df), str(players_df.get("Detail Seen", pd.Series(dtype=str)).astype(str).max()),
                 float(players_df["Power"].sum()))
        self.players = _player_frame(players_df, load_history, stamp,
                                     date.today().isoformat(), self.cfg["migration_date"]).copy()
        for col, src in (("Tier Now", "Score"), ("Likely Tier", "Likely")):
            v = self.players[src]
            t = pd.Series("Regular", index=v.index)
            for name, key in (("Medium", "medium_over_m"), ("Advanced", "advanced_over_m"),
                              ("Elite", "elite_over_m")):
                t[v > self.cfg[key] * 1e6] = name
            t[v.isna()] = rs.UNSCANNED
            self.players[col] = t
        self.pkgs = {p["Package ID"]: p for p in self.data[rs.T_PACKAGES] if rs.is_active(p)}
        self.members = [m for m in self.data[rs.T_MEMBERS]
                        if rs.is_active(m) and m["Package ID"] in self.pkgs]
        self.where = {}
        for m in self.members:
            if m["UID"]:
                self.where.setdefault(m["UID"], []).append(m["Package ID"])
        uids = set(self.where)
        known = self.players[self.players["UID"].isin(uids)].drop_duplicates("UID")
        self.info = {}
        for r in known.to_dict("records"):
            num = lambda k: None if pd.isna(r[k]) else float(r[k])
            self.info[r["UID"]] = {
                "name": r["Name"], "tag": r["Tag"], "alliance": r["Alliance"],
                "server": "" if pd.isna(r["Server"]) else int(r["Server"]),
                "score": num("Score"), "likely": num("Likely"), "age": num("Scan Age"),
                "last_scan": r["Last Scan"] if pd.notna(r["Last Scan"]) else None,
                "now": r["Tier Now"], "tier": r["Likely Tier"], "growth": num("Growth %")}
        self.waiting = {s["UID"] for s in self.data[rs.T_SCANS] if not s["Done"]}

    def label(self, pid):
        return f"{self.pkgs[pid]['Package']} · {self.pkgs[pid]['Owner']}"

    def of(self, pid):
        return [m for m in self.members if m["Package ID"] == pid]

    def tiers(self, members, key="tier"):
        n = dict.fromkeys(rs.TIERS + [rs.UNSCANNED], 0)
        for m in members:
            n[self.info.get(m["UID"], {}).get(key, rs.UNSCANNED)] += 1
        return n


# ── Sign-in ──────────────────────────────────────────────────────────────────

def _codes():
    try:
        s = st.secrets["recruiting"]
        return str(s["team_code"]).strip(), str(s["lead_code"]).strip()
    except Exception:
        return "", ""

def _me():
    return st.session_state["rec_user"]["name"]

def _signed_in():
    return "rec_user" in st.session_state

def _is_lead():
    return _signed_in() and st.session_state["rec_user"]["lead"]

def _same_person(a, b):
    return a.strip().casefold() == b.strip().casefold()

def _can_edit(pkg):
    return _is_lead() or _same_person(pkg["Owner"], _me())

def _token(name, lead, code):
    return hmac.new(code.encode(), f"{'lead' if lead else 'team'}:{name}".encode(),
                    hashlib.sha256).hexdigest()

def sign_in(ls_get, ls_set):
    """True once signed in. Remembers the browser with a token derived from the code,
    so changing a code in the secrets signs everyone who used it out."""
    team, lead = _codes()
    if not team or not lead:
        st.info("Recruiting isn't switched on yet. It needs a team code and a lead code in the "
                "app's secrets.")
        return False
    if "rec_user" in st.session_state:
        return True
    saved = ls_get("recruit_login") if not st.session_state.get("rec_signed_out") else None
    if isinstance(saved, dict) and saved.get("name"):
        code = lead if saved.get("lead") else team
        if hmac.compare_digest(_token(saved["name"], bool(saved.get("lead")), code),
                               str(saved.get("token", ""))):
            st.session_state["rec_user"] = {"name": saved["name"], "lead": bool(saved.get("lead"))}
            return True
    st.subheader("Recruiting")
    st.write("Sign in to build packages of players. Use the same name every time: "
             "your packages are filed under it.")
    with st.form("rec_login", width=420):
        name = st.text_input("Your name", max_chars=30)
        code = st.text_input("Code", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            name = " ".join(name.split())
            is_lead = hmac.compare_digest(code.strip().encode(), lead.encode())
            ok = is_lead or hmac.compare_digest(code.strip().encode(), team.encode())
            if not name:
                st.error("Enter your name.")
            elif not ok:
                time.sleep(1.5)   # slows down guessing
                st.error("That code isn't right. Ask the recruiting lead for the current one.")
            else:
                try:   # reuse the existing spelling so "shane" and "Shane" are one person
                    name = next((p["Owner"] for p in _read()[rs.T_PACKAGES]
                                 if _same_person(p["Owner"], name)), name)
                except Exception:
                    pass
                st.session_state["rec_user"] = {"name": name, "lead": is_lead}
                st.session_state["rec_remember"] = True
                st.session_state.pop("rec_signed_out", None)
                st.rerun()
    return False

def _remember(ls_set):
    if st.session_state.pop("rec_remember", False):
        u = st.session_state["rec_user"]
        team, lead = _codes()
        ls_set("recruit_login", {**u, "token": _token(u["name"], u["lead"], lead if u["lead"] else team)},
               "ls_set_recruit_login")
    if st.session_state.get("rec_signed_out"):
        ls_set("recruit_login", {}, "ls_clear_recruit_login")

def _sign_out():
    st.session_state.pop("rec_user", None)
    st.session_state["rec_signed_out"] = True


# ── Small helpers ────────────────────────────────────────────────────────────

def _m(v):
    return "—" if v is None or pd.isna(v) else f"{v / 1e6:.1f}M"

def _tier_line(counts, prefix=""):
    bits = [f"**{counts[t]}** {t}" for t in rs.TIERS if counts[t]]
    if counts[rs.UNSCANNED]:
        bits.append(f"**{counts[rs.UNSCANNED]}** not scanned")
    return prefix + (" · ".join(bits) if bits else "no players yet")

def _style_tiers(df, cols):
    return df.style.map(lambda t: f"color:{TIER_COLOR.get(t, '')};font-weight:600",
                        subset=[c for c in cols if c in df.columns])

SCORE_COLS = {
    "Server": st.column_config.NumberColumn(format="%d", width="small"),
    "HQ": st.column_config.NumberColumn(format="%d", width="small"),
    "Power": st.column_config.NumberColumn(format="%.1fM"),
    "Migrate power": st.column_config.NumberColumn(format="%.1fM"),
    "Likely score": st.column_config.NumberColumn(
        format="%.1fM", help="Estimated migrate power on the migration date"),
    "Growth": st.column_config.NumberColumn(
        format="%+.0f%%", help="Change in migrate power over roughly the last month"),
    "Scan age": st.column_config.NumberColumn(format="%d d", help="Days since the last detail scan"),
}

def _new_package(name, owner, **extra):
    return {"Package ID": rs.new_id(), "Package": name, "Owner": owner, "Status": "Scouting",
            "Priority": "Normal", "Created": rs.now_iso(), "Updated": rs.now_iso(),
            "Active": "yes", **extra}

def _member(pid, uid, name, server, tag="", alliance="", score=None, note=""):
    return {"Row ID": rs.new_id(), "Package ID": pid, "UID": uid, "Name": name,
            "Server": "" if server is None or pd.isna(server) else int(server), "Tag": tag,
            "Alliance": alliance,
            "Score When Added": "" if score is None or pd.isna(score) else int(score),
            "Stage": rs.STAGES[0], "Note": note, "Added By": _me(), "Added": rs.now_iso(),
            "Updated": rs.now_iso(), "Active": "yes"}

def _members_from(frame, pid):
    return [_member(pid, r["UID"], r["Name"], r["Server"], r["Tag"], r["Alliance"], r["Score"])
            for r in frame.to_dict("records")]

def _add_players(ctx, pid, new_pkg, rows):
    """Adds rows to a package (creating it first if new), skipping anyone already in it."""
    have = {m["UID"] for m in ctx.of(pid)} if pid in ctx.pkgs else set()
    fresh = [r for r in rows if not r["UID"] or r["UID"] not in have]
    name = new_pkg["Package"] if new_pkg else ctx.pkgs[pid]["Package"]
    if not fresh:
        st.warning(f"They're already in {name}.")
        return
    steps = [lambda: _store().append(rs.T_PACKAGES, [new_pkg])] if new_pkg else []
    steps += [lambda: _store().append(rs.T_MEMBERS, fresh),
              _log("Added players", f"{name}: " + ", ".join(r["Name"] for r in fresh))]
    skipped = len(rows) - len(fresh)
    st.session_state["rec_open_pkg"] = pid
    st.session_state["rec_pick_round"] = st.session_state.get("rec_pick_round", 0) + 1
    _write(f"Added {len(fresh)} to {name}."
           + (f" {skipped} were already in it." if skipped else ""), *steps)

NEW = "＋ New package"

def _package_picker(ctx, key):
    """Choose one of my packages or name a new one → (package id, new package or None)."""
    mine = [p for p in ctx.pkgs.values() if _can_edit(p)]
    mine.sort(key=lambda p: (not _same_person(p["Owner"], _me()), p["Package"].casefold()))
    opts = [p["Package ID"] for p in mine] + [NEW]
    want = st.session_state.get("rec_open_pkg")
    a, b = st.columns(2)
    pid = a.selectbox("Add to", opts, index=opts.index(want) if want in opts else 0,
                      format_func=lambda o: o if o == NEW else ctx.label(o), key=f"{key}_target")
    if pid != NEW:
        return pid, None
    name = " ".join(b.text_input("Name the new package", key=f"{key}_newname", max_chars=60,
                                 placeholder="e.g. 210 BCA group").split())
    if not name:
        return None, None
    if any(_same_person(p["Package"], name) and _same_person(p["Owner"], _me())
           for p in ctx.pkgs.values()):
        b.caption("You already have a package with that name. Pick it from the list.")
        return None, None
    pkg = _new_package(name, _me())
    return pkg["Package ID"], pkg


# ── View: find players ───────────────────────────────────────────────────────

def _find_players(ctx, parse_power):
    df = ctx.players
    home = ctx.cfg["home_server"]
    c = st.columns([2, 2, 2])
    search = c[0].text_input("Player or alliance name", key="rec_f_search")
    servers = c[1].multiselect("Servers", sorted(df["Server"].dropna().astype(int).unique()),
                               placeholder=f"All except {home}", key="rec_f_servers")
    pool = df[df["Server"].isin(servers)] if servers else \
        df[df["Server"].fillna(0).between(*POOL) & (df["Server"].fillna(0) != home)]
    al = (pool[pool["Alliance"] != ""].groupby(["Server", "Tag", "Alliance"])
          .agg(s=("Score", "sum")).reset_index().sort_values(["Server", "s"], ascending=[True, False]))
    al_opts = {f"{r.Server} [{r.Tag}] {r.Alliance}": (r.Server, r.Tag, r.Alliance)
               for r in al.itertuples()}
    alliances = c[2].multiselect("Alliances", list(al_opts), key="rec_f_al",
                                 placeholder="All, strongest first within each server")
    c = st.columns([3, 1, 1, 1.4])
    tiers = c[0].pills("Likely tier at migration", rs.TIERS + [rs.UNSCANNED],
                       selection_mode="multi", key="rec_f_tier")
    lo = parse_power(c[1].text_input("Migrate power from", placeholder="150M", key="rec_f_lo"))
    hi = parse_power(c[2].text_input("to", placeholder="300M", key="rec_f_hi"))
    hide = c[3].toggle("Hide players already in a package", value=False, key="rec_f_hide")

    v = pool
    if search.strip():
        q = search.strip().casefold()
        v = v[v["Name"].str.casefold().str.contains(q, regex=False)
              | v["Alliance"].str.casefold().str.contains(q, regex=False)
              | v["Tag"].str.casefold().str.contains(q, regex=False)]
    if alliances:
        keys = {al_opts[a] for a in alliances if a in al_opts}
        v = v[[k in keys for k in zip(v["Server"], v["Tag"], v["Alliance"])]]
    if tiers:
        v = v[v["Likely Tier"].isin(tiers)]
    if lo is not None:
        v = v[v["Score"] >= lo]
    if hi is not None:
        v = v[v["Score"] <= hi]
    if hide:
        v = v[~v["UID"].isin(ctx.where)]
    total = len(v)
    v = v.sort_values(["Score", "Power"], ascending=False, na_position="last") \
         .head(SUPER_LONG_LIST).reset_index(drop=True)
    if v.empty:
        st.info("No players match. Loosen a filter, or add the player by hand under "
                "\"Paste a list or add by hand\".")
        return
    show = pd.DataFrame({
        "Player": v["Name"], "Server": v["Server"], "Tag": v["Tag"], "Alliance": v["Alliance"],
        "Migrate power": v["Score"] / 1e6, "Tier now": v["Tier Now"],
        "Likely score": v["Likely"] / 1e6, "Likely tier": v["Likely Tier"],
        "Growth": v["Growth %"], "Power": v["Power"] / 1e6, "HQ": v["HQ"],
        "Scan age": v["Scan Age"],
        "Already in": [", ".join(ctx.label(p) for p in ctx.where.get(u, [])) for u in v["UID"]]})
    st.caption(f"{total:,} players match"
               + (f", showing the strongest {SUPER_LONG_LIST}" if total > SUPER_LONG_LIST else "")
               + ". Tick the boxes on the left, then add them below.")
    ev = st.dataframe(_style_tiers(show, ["Tier now", "Likely tier"]), hide_index=True,
                      width="stretch", height=430, on_select="rerun", selection_mode="multi-row",
                      key=f"rec_find_{st.session_state.get('rec_pick_round', 0)}",
                      column_config=SCORE_COLS)
    picked = v.iloc[[i for i in ev.selection.rows if i < len(v)]]
    pid, new_pkg = _package_picker(ctx, "rec_find")
    dup = [n for n, u in zip(picked["Name"], picked["UID"])
           if any(p != pid for p in ctx.where.get(u, []))]
    if dup:
        st.warning("Already in someone's package: " + ", ".join(dup)
                   + ". You can still add them; they'll show as shared on the Master List.")
    if st.button(f"Add {len(picked)} player{'s' if len(picked) != 1 else ''}", type="primary",
                 disabled=picked.empty or not pid, key="rec_find_add"):
        _add_players(ctx, pid, new_pkg, _members_from(picked, pid))


# ── View: paste a list / add by hand ─────────────────────────────────────────

def _paste(ctx):
    st.write("Paste names or player IDs, one per line. If a name is common, "
             "put the server after a comma: `Dracula, 211`.")
    text = st.text_area("Players", height=150, key="rec_paste", label_visibility="collapsed")
    lines = list(dict.fromkeys(l.strip() for l in text.splitlines() if l.strip()))[:200]
    chosen, missing, dfp = [], [], ctx.players
    if lines:
        folded = dfp["Name"].str.strip().str.casefold()
        for n, line in enumerate(lines):
            m = re.match(r"^(.*?)[,\t]\s*(\d{2,4})$", line)
            name, srv = (m.group(1).strip(), int(m.group(2))) if m else (line, None)
            hit = dfp[dfp["UID"] == name] if name.isdigit() and len(name) >= 12 \
                else dfp[folded == name.casefold()]
            if srv:
                hit = hit[hit["Server"].fillna(0) == srv]
            if len(hit) == 1:
                chosen.append(hit.index[0])
            elif len(hit) > 1:
                hit = hit.sort_values("Score", ascending=False, na_position="last").head(15)
                i = st.selectbox(f"Which {name}?", [None] + list(hit.index), key=f"rec_dup_{line}",
                                 format_func=lambda x: "Skip" if x is None else
                                 f"{dfp.at[x, 'Server']} [{dfp.at[x, 'Tag']}] · {_m(dfp.at[x, 'Score'])}")
                if i is not None:
                    chosen.append(i)
            else:
                missing.append((name, srv))
        found = dfp.loc[list(dict.fromkeys(chosen))]
        if len(found):
            st.dataframe(_style_tiers(pd.DataFrame({
                "Player": found["Name"], "Server": found["Server"], "Tag": found["Tag"],
                "Migrate power": found["Score"] / 1e6, "Likely tier": found["Likely Tier"]}),
                ["Likely tier"]), hide_index=True, column_config=SCORE_COLS)
        if missing:
            st.warning("Not in our data: " + ", ".join(n for n, _ in missing))
        keep = bool(missing) and st.checkbox(
            "Add those too, as names only. They can't be scanned until they're matched to a player.",
            key="rec_paste_keep")
        pid, new_pkg = _package_picker(ctx, "rec_paste")
        rows = _members_from(found, pid) if pid else []
        if keep and pid:
            rows += [_member(pid, "", n, s) for n, s in missing]
        if st.button(f"Add {len(found) + (len(missing) if keep else 0)} players", type="primary",
                     disabled=not rows, key="rec_paste_add"):
            _add_players(ctx, pid, new_pkg, rows)

    old = sorted(p for p in dfp["Old Package"].unique() if p)
    if old:
        with st.expander("Copy a package from the last migration"):
            st.caption("Copies the players into a new package under your name. "
                       "The old package and candidate columns stay as they were.")
            pick = st.selectbox("Old package", old, key="rec_old_pick",
                                format_func=lambda p: f"{p} ({(dfp['Old Package'] == p).sum()})")
            if st.button("Copy it", key="rec_old_copy"):
                if any(_same_person(p["Package"], pick) and _same_person(p["Owner"], _me())
                       for p in ctx.pkgs.values()):
                    st.warning("You already have a package with that name.")
                else:
                    pkg = _new_package(pick, _me(), Notes="Copied from the last migration's list")
                    _add_players(ctx, pkg["Package ID"], pkg,
                                 _members_from(dfp[dfp["Old Package"] == pick], pkg["Package ID"]))


# ── View: packages ───────────────────────────────────────────────────────────

def _request_scan(ctx, members, what):
    todo = {m["UID"]: m["Name"] for m in members if m["UID"] and m["UID"] not in ctx.waiting}
    if not todo:
        st.info("Those players are already waiting for a scan, or have no player ID.")
        return
    _write(f"Asked for a scan of {len(todo)} players.",
           lambda: _store().append(rs.T_SCANS, [
               {"Request ID": rs.new_id(), "UID": u, "Name": n, "Requested By": _me(),
                "Requested": rs.now_iso()} for u, n in todo.items()]),
           _log("Asked for scan", f"{what} ({len(todo)})"))

def _packages(ctx):
    mine_only = st.toggle("Only mine", value=True, key="rec_mine_only")
    pkgs = [p for p in ctx.pkgs.values() if not mine_only or _same_person(p["Owner"], _me())]
    if not pkgs:
        st.info("No packages yet. Go to \"Find players\", tick a few, and add them to a new package.")
        return
    pkgs.sort(key=lambda p: (rs.STATUSES.index(p["Status"]) if p["Status"] in rs.STATUSES else 9,
                             p["Package"].casefold()))
    ids = [p["Package ID"] for p in pkgs]
    want = st.session_state.get("rec_open_pkg")
    pid = st.selectbox("Package", ids, index=ids.index(want) if want in ids else 0,
                       format_func=lambda i: f"{ctx.label(i)} · {ctx.pkgs[i]['Status']} · "
                                             f"{len(ctx.of(i))} players")
    st.session_state["rec_open_pkg"] = pid
    p, members, edit = ctx.pkgs[pid], ctx.of(pid), _can_edit(ctx.pkgs[pid])
    if not edit:
        st.caption(f"This is {p['Owner']}'s package, so you can look but not change it.")

    st.markdown(_tier_line(ctx.tiers(members), "Likely at migration: "))
    cfg, need = ctx.cfg, ctx.tiers(members)
    over = [f"{need[t]} {t} for {cfg['slots_' + t.lower()]} slot"
            + ("s" if cfg["slots_" + t.lower()] != 1 else "")
            for t in rs.TIERS if need[t] > cfg["slots_" + t.lower()]]
    if over:
        st.warning("More than our server has room for: " + ", ".join(over) + ".")

    with st.expander("Package details", expanded=False):
        with st.form(f"rec_pkg_{pid}", border=False):
            a, b, c = st.columns(3)
            name = a.text_input("Name", p["Package"], disabled=not edit, max_chars=60)
            status = b.selectbox("Status", rs.STATUSES, disabled=not edit,
                                 index=rs.STATUSES.index(p["Status"]) if p["Status"] in rs.STATUSES else 0)
            prio = c.selectbox("Priority", rs.PRIORITIES, disabled=not edit,
                               index=rs.PRIORITIES.index(p["Priority"]) if p["Priority"] in rs.PRIORITIES else 1)
            contact = a.text_input("Contact", p["Contact"], disabled=not edit,
                                   placeholder="Who speaks for the group, and where")
            step = b.text_input("Next step", p["Next Step"], disabled=not edit)
            follow = c.date_input("Follow up on", rs.parse_day(p["Follow Up"]), disabled=not edit)
            owner = p["Owner"]
            if _is_lead():
                owner = " ".join(a.text_input("Owner", p["Owner"], max_chars=30).split()) or p["Owner"]
            notes = st.text_area("Notes", p["Notes"], disabled=not edit, height=90)
            if st.form_submit_button("Save details", type="primary", disabled=not edit):
                new = {"Package": " ".join(name.split()) or p["Package"], "Status": status,
                       "Priority": prio, "Contact": contact.strip(), "Next Step": step.strip(),
                       "Follow Up": follow.isoformat() if follow else "", "Notes": notes.strip(),
                       "Owner": owner}
                diff = {k: v for k, v in new.items() if v != p[k]}
                if diff:
                    _write("Saved.", lambda: _store().update(
                               rs.T_PACKAGES, {pid: {**diff, "Updated": rs.now_iso()}}),
                           _log("Edited package", f"{p['Package']}: " + ", ".join(
                               f"{k} → {v}" if k != "Notes" else "Notes" for k, v in diff.items())))
                else:
                    st.info("Nothing changed.")

    if not members:
        st.info("No players in this package yet.")
    else:
        rows = []
        for m in members:
            i = ctx.info.get(m["UID"], {})
            div = lambda x: None if x is None else x / 1e6
            rows.append({
                "Row": m["Row ID"], "Player": i.get("name") or m["Name"],
                "Server": str(i.get("server") or m["Server"]), "Tag": i.get("tag") or m["Tag"],
                "Migrate power": div(i.get("score")), "Tier now": i.get("now", rs.UNSCANNED),
                "Likely score": div(i.get("likely")), "Likely tier": i.get("tier", rs.UNSCANNED),
                "Growth": i.get("growth"), "Scan age": i.get("age"),
                "Said": m["Stage"] if m["Stage"] in rs.STAGES else rs.STAGES[0],
                "Note": m["Note"],
                "Also in": ", ".join(ctx.label(x) for x in ctx.where.get(m["UID"], []) if x != pid),
                "Remove": False})
        frame = pd.DataFrame(rows).sort_values("Migrate power", ascending=False,
                                               na_position="last").reset_index(drop=True)
        for c in ("Migrate power", "Likely score", "Growth", "Scan age"):
            frame[c] = pd.to_numeric(frame[c], errors="coerce")
        cols = [c for c in frame.columns if c != "Row" and (edit or c != "Remove")
                and (c != "Also in" or frame[c].any())]
        editable = {"Said", "Note", "Remove"} if edit else set()
        round_ = st.session_state.get("rec_pick_round", 0)
        got = st.data_editor(
            frame[cols], hide_index=True, width="stretch", num_rows="fixed",
            key=f"rec_members_{pid}_{round_}_{len(members)}",
            disabled=[c for c in cols if c not in editable],
            column_config={**SCORE_COLS, "Server": st.column_config.TextColumn(width="small"),
                           "Said": st.column_config.SelectboxColumn(
                               options=rs.STAGES, required=True, help="What the player told you"),
                           "Note": st.column_config.TextColumn(width="small"),
                           "Remove": st.column_config.CheckboxColumn(width="small")})
        changes, gone = {}, []
        if edit:
            for n in range(len(frame)):
                ch = {}
                if got.at[n, "Said"] != frame.at[n, "Said"]:
                    ch["Stage"] = got.at[n, "Said"]
                note = "" if pd.isna(got.at[n, "Note"]) else str(got.at[n, "Note"])
                if note != frame.at[n, "Note"]:
                    ch["Note"] = note
                if got.at[n, "Remove"]:
                    ch["Active"] = "no"
                    gone.append(frame.at[n, "Player"])
                if ch:
                    changes[frame.at[n, "Row"]] = {**ch, "Updated": rs.now_iso()}
        a, b, _ = st.columns([1.3, 1.3, 3])
        if a.button("Save changes" + (f" ({len(changes)})" if changes else ""), type="primary",
                    disabled=not changes, key=f"rec_save_{pid}"):
            st.session_state["rec_pick_round"] = round_ + 1
            _write(f"Saved {len(changes)} change{'s' if len(changes) != 1 else ''}.",
                   lambda: _store().update(rs.T_MEMBERS, changes),
                   _log("Edited players", f"{p['Package']}: {len(changes)} changed"
                        + (f", removed {', '.join(gone)}" if gone else "")))
        waiting = sum(m["UID"] in ctx.waiting for m in members)
        if b.button("Ask for a fresh scan", key=f"rec_scan_{pid}"):
            _request_scan(ctx, members, p["Package"])
        if waiting:
            st.caption(f"{waiting} waiting for a scan.")
        _match_names(ctx, p, members, edit)

    if edit:
        with st.popover("Delete package"):
            st.write(f"Take **{p['Package']}** off every list? Its rows stay in the spreadsheet, "
                     "marked inactive, so it can be brought back.")
            if st.button("Delete it", key=f"rec_del_{pid}"):
                st.session_state.pop("rec_open_pkg", None)
                _write(f"Deleted {p['Package']}.",
                       lambda: _store().update(rs.T_PACKAGES, {pid: {"Active": "no",
                                                                     "Updated": rs.now_iso()}}),
                       _log("Deleted package", p["Package"]))

def _match_names(ctx, p, members, edit):
    """Players added by name only get linked once a scan has found them."""
    if not edit:
        return
    names = ctx.players["Name"].str.strip().str.casefold()
    for m in (m for m in members if not m["UID"]):
        hit = ctx.players[names == m["Name"].strip().casefold()]
        if m["Server"]:
            hit = hit[hit["Server"].astype(str) == m["Server"]]
        if len(hit) == 1:
            r = hit.iloc[0]
            if st.button(f"Match {m['Name']} to {r['Server']} [{r['Tag']}], {_m(r['Score'])}",
                         key=f"rec_match_{m['Row ID']}"):
                _write(f"Matched {m['Name']}.", lambda: _store().update(rs.T_MEMBERS, {m["Row ID"]: {
                    "UID": r["UID"], "Server": r["Server"], "Tag": r["Tag"],
                    "Alliance": r["Alliance"], "Updated": rs.now_iso()}}),
                    _log("Matched player", f"{p['Package']}: {m['Name']}"))


# ── Tab: Recruiting ──────────────────────────────────────────────────────────

def _flash():
    msg = st.session_state.pop("rec_flash", None)
    if msg:
        st.toast(msg, icon="✅")

def _refresh_master(ctx):
    """Keeps the spreadsheet's consolidated tab in step after each change."""
    if st.session_state.pop("rec_master_due", False):
        try:
            _store().write_master(rs.master_rows(ctx.data, ctx.info, ctx.cfg))
        except Exception as e:
            st.warning(f"Your change is saved, but the spreadsheet's {rs.T_MASTER} tab didn't "
                       f"update: {e}")

def recruiting_tab(players_df, load_history, parse_power, ls_get, ls_set):
    """Returns the Ctx so master_tab doesn't have to work it all out again."""
    if not sign_in(ls_get, ls_set):
        _remember(ls_set)
        return
    _remember(ls_set)
    try:
        ctx = Ctx(players_df, load_history)
    except Exception as e:
        st.error(f"Couldn't load the recruiting lists: {e}")
        return
    _flash()
    _refresh_master(ctx)
    a, b = st.columns([6, 1])
    a.subheader("Recruiting")
    b.button("Sign out", on_click=_sign_out, key="rec_signout")
    c = ctx.cfg
    st.caption(f"Signed in as {_me()}{' (lead)' if _is_lead() else ''}. Expected tiers next migration: "
               f"Medium over {c['medium_over_m']}M, Advanced over {c['advanced_over_m']}M, "
               f"Elite over {c['elite_over_m']}M. These are our guess, not from the game.")
    view = st.segmented_control("View", ["Find players", "Paste a list", "Packages"],
                                default="Find players", key="rec_view", label_visibility="collapsed")
    if view == "Paste a list":
        _paste(ctx)
    elif view == "Packages":
        _packages(ctx)
    else:
        _find_players(ctx, parse_power)
    return ctx


# ── Tab: Master List ─────────────────────────────────────────────────────────

# Shown only to signed-in recruiters. Everyone else can view the rest of the list.
PRIVATE_COLS = ["Contact", "Next step", "Follow up", "Note"]

def _public(df):
    return df if _signed_in() else df.drop(columns=PRIVATE_COLS, errors="ignore")

def master_tab(ctx, players_df, load_history):
    """Open to everyone, view only. ctx is None when nobody is signed in."""
    st.subheader("Master List")
    if ctx is None:
        try:
            ctx = Ctx(players_df, load_history)
        except Exception as e:
            st.error(f"Couldn't load the recruiting lists: {e}")
            return
    if not _signed_in():
        st.caption("Everyone's recruiting packages together. View only: recruiters sign in on the "
                   "Recruiting tab to make changes.")
    if not ctx.pkgs:
        st.info("Nobody has made a package yet.")
    else:
        f = st.columns(3)
        owners = f[0].multiselect("Recruiter", sorted({p["Owner"] for p in ctx.pkgs.values()}),
                                  placeholder="Everyone", key="rec_m_owner")
        stats = f[1].multiselect("Status", rs.STATUSES, placeholder="All but Declined", key="rec_m_status")
        servers = f[2].multiselect(
            "From server", sorted({str(ctx.info.get(m["UID"], {}).get("server") or m["Server"])
                                   for m in ctx.members} - {""}), placeholder="Any", key="rec_m_server")
        pk = [p for p in ctx.pkgs.values()
              if (not owners or p["Owner"] in owners)
              and (p["Status"] in stats if stats else p["Status"] not in rs.DEAD_STATUSES)]
        ids = {p["Package ID"] for p in pk}
        mem = [m for m in ctx.members if m["Package ID"] in ids and (
            not servers or str(ctx.info.get(m["UID"], {}).get("server") or m["Server"]) in servers)]
        if servers:
            pk = [p for p in pk if any(m["Package ID"] == p["Package ID"] for m in mem)]
        _slots(ctx, pk, mem)
        _package_table(ctx, pk, mem)
        _people_table(ctx, mem)
    if _is_lead():
        _settings(ctx)
    if not _signed_in():
        return
    with st.expander("Recent activity"):
        log = ctx.data[rs.T_LOG][-50:][::-1]
        if log:
            st.dataframe(pd.DataFrame(log), hide_index=True, width="stretch")
        else:
            st.caption("Nothing yet.")

def _unique(members):
    """One row per real person, so a shared player only takes one slot."""
    seen, out = set(), []
    for m in members:
        k = m["UID"] or m["Row ID"]
        if k not in seen:
            seen.add(k)
            out.append(m)
    return out

def _slots(ctx, pk, mem):
    st.markdown("#### Do they fit?")
    st.caption("Pick the packages you'd take. Someone in two packages counts once, "
               "and players who said no don't count.")
    by_id = {p["Package ID"]: p for p in pk}
    default = [i for i, p in by_id.items() if p["Status"] == "Committed"]
    plan = st.multiselect("Packages in the plan", list(by_id), default=default,
                          format_func=ctx.label, key="rec_plan", placeholder="Choose packages",
                          label_visibility="collapsed")
    counts = ctx.tiers(_unique([m for m in mem if m["Package ID"] in plan and m["Stage"] != "No"]))
    cols = st.columns(4)
    for col, t in zip(cols, rs.TIERS):
        room = ctx.cfg["slots_" + t.lower()]
        left = room - counts[t]
        col.metric(f"{t} slots used", f"{counts[t]} of {room}",
                   f"{left} left" if left >= 0 else f"{-left} too many",
                   delta_color="normal" if left >= 0 else "inverse",
                   delta_arrow="off")
    if counts[rs.UNSCANNED]:
        st.caption(f"{counts[rs.UNSCANNED]} in the plan have never been scanned, so they aren't in these counts.")

def _package_table(ctx, pk, mem):
    st.markdown("#### Packages")
    rows = []
    for p in pk:
        ms = [m for m in mem if m["Package ID"] == p["Package ID"]]
        n = ctx.tiers(ms)
        srv = pd.Series([str(ctx.info.get(m["UID"], {}).get("server") or m["Server"]) for m in ms])
        rows.append({"Package": p["Package"], "Recruiter": p["Owner"], "Status": p["Status"],
                     "Priority": p["Priority"], "Players": len(ms), **{t: n[t] for t in rs.TIERS},
                     "Said yes": sum(m["Stage"] == "Yes" for m in ms),
                     "Migrate power": sum(ctx.info.get(m["UID"], {}).get("score") or 0 for m in ms) / 1e6,
                     "Servers": ", ".join(srv.value_counts().index[:3]) if len(srv) else "",
                     "Contact": p["Contact"], "Next step": p["Next Step"],
                     "Follow up": rs.parse_day(p["Follow Up"])})
    if not rows:
        st.info("No packages match those filters.")
        return
    t = pd.DataFrame(rows)
    t["_s"] = t["Status"].map({s: n for n, s in enumerate(["Committed", "Talking", "Contacted",
                                                           "Scouting", "On hold", "Declined"])})
    t = t.sort_values(["_s", "Migrate power"], ascending=[True, False]).drop(columns="_s")
    due = t[[d is not None and pd.notna(d) and d <= date.today() for d in t["Follow up"]]]
    if len(due) and _signed_in():
        st.warning("Follow up due: " + ", ".join(f"{r.Package} ({r.Recruiter})" for r in due.itertuples()))
    st.dataframe(_public(t), hide_index=True, width="stretch",
                 column_config={"Migrate power": st.column_config.NumberColumn(format="%.0fM"),
                                "Follow up": st.column_config.DateColumn(format="MMM D")})

def _people_table(ctx, mem):
    st.markdown("#### Everyone")
    keep = {(m["UID"] or m["Name"], ctx.pkgs[m["Package ID"]]["Package"]) for m in mem}
    rows = [r for r in rs.master_rows(ctx.data, ctx.info, ctx.cfg) if (r[1] or r[0], r[9]) in keep]
    if not rows:
        return
    df = pd.DataFrame(rows, columns=rs.MASTER_HEADER)
    merged = []
    df["_k"] = [u or f"{n}|{i}" for i, (u, n) in enumerate(zip(df["UID"], df["Player"]))]
    for _, g in df.groupby("_k", sort=False):
        r = g.iloc[0].to_dict()
        r["Package"] = ", ".join(f"{a} ({b})" for a, b in zip(g["Package"], g["Owner"]))
        r["Player Stage"] = ", ".join(dict.fromkeys(g["Player Stage"]))
        r["Note"] = "; ".join(x for x in g["Note"] if x)
        r["Shared"] = len(g) > 1
        merged.append(r)
    d = pd.DataFrame(merged)
    shared = int(d["Shared"].sum())
    if shared and st.toggle(f"Only the {shared} in more than one package", key="rec_m_shared"):
        d = d[d["Shared"]]
    out = pd.DataFrame({
        "Player": d["Player"], "Server": d["Server"].astype(str), "Tag": d["Tag"],
        "Migrate power": pd.to_numeric(d["Migrate Power"], errors="coerce") / 1e6,
        "Tier now": d["Tier Now"],
        "Likely score": pd.to_numeric(d["Likely At Migration"], errors="coerce") / 1e6,
        "Likely tier": d["Likely Tier"], "Said": d["Player Stage"], "Package": d["Package"],
        "Note": d["Note"], "Last scan": d["Last Scan"]})
    out = _public(out)
    st.dataframe(_style_tiers(out.reset_index(drop=True), ["Tier now", "Likely tier"]),
                 hide_index=True, width="stretch",
                 column_config={**SCORE_COLS, "Server": st.column_config.TextColumn(width="small")})
    a, b, c = st.columns([1.2, 1.6, 3])
    a.download_button("Download CSV", rs.csv_bytes(out),
                      "recruiting-master-list.csv", "text/csv", key="rec_m_csv")
    old = [m for m in _unique(mem) if m["UID"]
           and (ctx.info.get(m["UID"], {}).get("age") is None
                or ctx.info[m["UID"]]["age"] >= STALE_DAYS)]
    if old and _signed_in() and b.button(f"Ask for a scan of {len(old)} old ones", key="rec_m_scan",
                        help=f"Last scanned {STALE_DAYS} or more days ago, or never"):
        _request_scan(ctx, old, "Master List, old scans")
    c.caption(f"{len(out):,} players. The spreadsheet's {rs.T_MASTER} tab has the full list and "
              "updates after every change made here.")

def _settings(ctx):
    c = ctx.cfg
    with st.expander("Tiers and slots for the next migration"):
        st.caption("Last time the tiers started at 60M, 160M and 270M, up from about 40M, 80M and 160M. "
                   "The same jump again gives 80M, 240M and 380M. Players who sat on last time's "
                   "lines are at about 82M, 209M and 361M as of Dec 20. "
                   "Replace these with the real numbers when the game shows them.")
        preset = st.selectbox("Fill in from", ["Current settings"] + list(rs.PRESETS), key="rec_preset")
        m, a, e = rs.PRESETS.get(preset, (c["medium_over_m"], c["advanced_over_m"], c["elite_over_m"]))
        with st.form(f"rec_settings_{preset}", border=False):
            r = st.columns(3)
            new = {"medium_over_m": r[0].number_input("Medium starts over (M)", 1, 5000, m),
                   "advanced_over_m": r[1].number_input("Advanced starts over (M)", 1, 5000, a),
                   "elite_over_m": r[2].number_input("Elite starts over (M)", 1, 5000, e)}
            r = st.columns(4)
            for col, t in zip(r, rs.TIERS):
                new["slots_" + t.lower()] = col.number_input(f"{t} slots", 0, 500, c["slots_" + t.lower()])
            r = st.columns(2)
            new["migration_date"] = r[0].date_input(
                "Migration date (estimate)", rs.parse_day(c["migration_date"]),
                help="Likely scores are worked out for this day").isoformat()
            new["home_server"] = r[1].number_input("Our server", 1, 9999, c["home_server"])
            if st.form_submit_button("Save", type="primary"):
                if not new["medium_over_m"] < new["advanced_over_m"] < new["elite_over_m"]:
                    st.error("Each tier has to start higher than the one below it.")
                    return
                diff = {k: v for k, v in new.items() if str(v) != str(c[k])}
                if not diff:
                    st.info("Nothing changed.")
                    return
                have = {r_["Setting"] for r_ in ctx.data[rs.T_SETTINGS]}
                stamp = {"Updated By": _me(), "Updated": rs.now_iso()}
                _write("Saved.",
                       lambda: _store().update(rs.T_SETTINGS, {k: {"Value": v, **stamp}
                                                               for k, v in diff.items() if k in have}),
                       lambda: _store().append(rs.T_SETTINGS, [{"Setting": k, "Value": v, **stamp}
                                                               for k, v in diff.items() if k not in have]),
                       _log("Changed settings", ", ".join(f"{k} = {v}" for k, v in diff.items())))
