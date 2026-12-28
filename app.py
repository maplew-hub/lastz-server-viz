import importlib
import os
import math
import json
import sqlite3
import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from streamlit_local_storage import LocalStorage

import recruit_store
import recruiting

# After a push, Streamlit Cloud can run the new app.py against the old copies of these
# still in memory, which crashed the site on 2026-12-28. Reload them if the files changed.
if any(getattr(m, "LOADED_MTIME", None) != os.path.getmtime(m.__file__)
       for m in (recruit_store, recruiting)):
    importlib.reload(recruit_store)
    importlib.reload(recruiting)

st.set_page_config(page_title="Last Z — Server Intel", layout="wide", page_icon="⚔️")

LOCAL_DB = os.path.expanduser("~/lastz-tools/data/players.db")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Player Table's unfiltered view can exceed pandas Styler's default 262,144-cell cap
# (tens of thousands of players x a dozen-plus columns) — raise it so the Scan Age
# color-coding doesn't error out when no server filter narrows the row count.
pd.set_option("styler.render.max_elements", 5_000_000)

def fmt_power(val):
    """Text-formatted power/score display. Uses math.floor (not round/f-string rounding)
    at each unit's decimal place so a score is never shown higher than it truly is —
    e.g. 149,960,000 always renders "149.9M", never "150.0M". Fixed 2026-09-22 (was
    plain f-string formatting, which rounds to nearest and could round scores up)."""
    if pd.isna(val):
        return "—"
    val = int(val)
    if val >= 1_000_000_000_000:
        return f"{math.floor(val / 1_000_000_000_000 * 100) / 100:.2f}T"
    if val >= 1_000_000_000:
        return f"{math.floor(val / 1_000_000_000 * 100) / 100:.2f}B"
    if val >= 1_000_000:
        return f"{math.floor(val / 1_000_000 * 10) / 10:.1f}M"
    return f"{val:,}"

def fmt_power_delta(val):
    """Like fmt_power but signed — for net gain/loss values that can be negative."""
    if pd.isna(val):
        return "0"
    val = int(val)
    return ("-" if val < 0 else "+") + fmt_power(abs(val))

def fmt_compact_2dp(val):
    """Text formatter for the sortable "compact" power columns — always 2 decimal
    places at whatever K/M/B/T unit auto-selects, e.g. "45.67B", "5.20M", "123.00K".
    Floors (never rounds up) at that 2nd decimal, same "never overstate a score"
    reasoning as fmt_power. Replaces floor_compact() (added 2026-09-22, removed
    2026-10-01): that helper pre-floored a raw value to whatever precision Streamlit's
    built-in NumberColumn(format="compact") uses (0-1 decimals, via
    Intl.NumberFormat — confirmed via node, not configurable to more decimals), so
    this format's 2-decimal display replaces that mechanism rather than layering on
    top of it: columns using this must NOT also carry a column_config "compact"
    NumberColumn (it would win over a Styler's .format() and override this back to
    0-1 decimals) — apply this via `df.style.format({col: fmt_compact_2dp})` instead,
    which keeps the underlying column numeric (st.dataframe sorts by that, not the
    rendered text — same reasoning as column_config's own display/sort split) while
    controlling the rendered string directly.
    Handles negative values (for the Migration Turnover table's signed Net Power
    deltas) by formatting the magnitude and re-attaching the sign."""
    if pd.isna(val):
        return "—"
    val = float(val)
    sign = "-" if val < 0 else ""
    aval = abs(val)
    if aval < 1000:
        return f"{sign}{aval:,.0f}"
    for scale, suffix in ((1_000_000_000_000, "T"), (1_000_000_000, "B"),
                          (1_000_000, "M"), (1_000, "K")):
        if aval >= scale:
            return f"{sign}{math.floor(aval / scale * 100) / 100:.2f}{suffix}"
    return f"{sign}{aval:,.0f}"

def parse_last_seen(series):
    """Last Seen has a mix of "YYYY-MM-DD" and "YYYY-MM-DDTHH:MM:SS" strings in the DB.
    Plain pd.to_datetime infers ONE format from a sample of rows and silently NaTs every
    row that doesn't match it — format="mixed" parses each value independently instead."""
    return pd.to_datetime(series, errors="coerce", format="mixed")

# Server ranges shown as a "Range" label throughout the app. Mirrors
# ~/lastz-tools/instances.json's "My Servers" entry (Friend Servers is intentionally
# excluded — that range never flows into the "All Players" data source). Was two
# entries ("My Servers" 225-256 + "S5 Migration" 193-224) until migrate_scout.py's
# instances.json merged S5 Migration into My Servers on 2026-09-22 (contiguous
# ranges, one migration wave folded into the main one) — updated here to match,
# since this had gone stale (2026-10-01).
SERVER_RANGES = [("My Servers", 193, 256)]

def server_range_label(server_num):
    if pd.isna(server_num):
        return "Other"
    n = int(server_num)
    for label, lo, hi in SERVER_RANGES:
        if lo <= n <= hi:
            return label
    return "Other"

def render_tape_table(rows, label_a, label_b, header_a=None, header_b=None, mid_header="STAT", key=None):
    """Interactive tale-of-tape table: an st.dataframe with single-cell selection so a
    value can be clicked to drill into the players behind it. st.markdown can't make an
    HTML table's cells clickable, so this replaces the old raw-HTML render_tape() —
    trading its separate green delta badge for the delta folded into the winner's
    colored text (e.g. "805.9M (+72.7M)").

    rows: list of dicts with keys label, raw_a, raw_b, fmt_a, fmt_b, and optionally
    drill_a/drill_b (a DataFrame of the players behind that value — omit or leave None
    if there's no player-level detail for that figure, e.g. alliance-level stats).

    Returns (row_dict, 'a'|'b') for the clicked cell, or None if nothing's selected.
    """
    header_a = header_a or f"Server {label_a}"
    header_b = header_b or f"Server {label_b}"

    win_flags = []
    table_rows = []
    for r in rows:
        a_wins = None
        try:
            a_num, b_num = float(r["raw_a"]), float(r["raw_b"])
            if a_num != b_num:
                a_wins = a_num > b_num
        except (TypeError, ValueError):
            a_num = b_num = None
        delta = f" (+{fmt_power(abs(a_num - b_num))})" if a_wins is not None else ""
        val_a = r["fmt_a"] + (delta if a_wins is True else "")
        val_b = r["fmt_b"] + (delta if a_wins is False else "")
        table_rows.append({header_a: val_a, mid_header: r["label"], header_b: val_b})
        win_flags.append(a_wins)

    df = pd.DataFrame(table_rows)

    def _style(row):
        a_wins = win_flags[row.name]
        sa = "color:#e63946;font-weight:bold;" if a_wins is True else ("color:#666;" if a_wins is False else "color:#aaa;")
        sb = "color:#4ecdc4;font-weight:bold;" if a_wins is False else ("color:#666;" if a_wins is True else "color:#aaa;")
        return [sa, "color:#888;", sb]

    styler = df.style.apply(_style, axis=1)
    column_config = {c: st.column_config.Column(alignment="center") for c in df.columns}
    event = st.dataframe(
        styler, hide_index=True, width="stretch", column_config=column_config,
        on_select="rerun", selection_mode="single-cell", key=key,
    )

    cells = event.selection.cells if event and event.selection else []
    if not cells:
        return None
    row_idx, col_name = cells[0]
    side = "a" if col_name == header_a else ("b" if col_name == header_b else None)
    if side is None:
        return None
    return (rows[row_idx], side)


def render_drill(clicked, label_a, label_b):
    """Show the player list behind a clicked tale-of-tape cell (see render_tape_table)."""
    if not clicked:
        return
    row, side = clicked
    drill_df = row.get(f"drill_{side}")
    server_label = label_a if side == "a" else label_b
    st.markdown(f"**{row['label']} — Server {server_label}**")
    if drill_df is None or len(drill_df) == 0:
        st.caption("No player-level detail available for this figure.")
        return
    disp = drill_df.sort_values("Power", ascending=False).copy()
    display_cols = ["Name", "Tag", "Alliance", "HQ", "Power", "Max Power",
                     "Migrate Power", "Science", "Tank", "Hero Power", "Last Seen"]
    display_cols = [c for c in display_cols if c in disp.columns]
    for col in ["Power", "Max Power", "Migrate Power", "Science", "Tank", "Hero Power"]:
        if col in disp.columns:
            disp[col] = pd.to_numeric(disp[col], errors="coerce").apply(fmt_power)
    disp = disp[display_cols].rename(columns={"Science": "Tech"})
    column_config = {c: st.column_config.Column(alignment="center") for c in disp.columns}
    st.dataframe(disp, hide_index=True, width="stretch", column_config=column_config)
    st.caption(f"{len(drill_df):,} players")

@st.cache_data(ttl=60)
def load_data_local():
    con = sqlite3.connect(LOCAL_DB)
    # Snapshot columns are added by Migrate Scout's _db_migrate on its next launch;
    # select NULLs until then so the app doesn't crash against an older DB.
    have = {r[1] for r in con.execute("PRAGMA table_info(players)")}
    def _col(name):
        return f"p.{name}" if name in have else "NULL"
    players_df = pd.read_sql_query(f"""
        SELECT p.uid AS UID, p.name AS Name, p.alliance_id AS [Alliance ID],
               p.alliance_abbr AS Tag, p.alliance_name AS Alliance,
               p.hq_level AS HQ, p.server AS Server,
               p.original_server AS [Orig Server], p.s3_server AS [S3 Server],
               p.s4_server AS [S4 Server],
               {_col("mig3_migrate_power")} AS [S4 Migrate Power],
               {_col("mig3_snapshot_date")} AS [S4 Snapshot Date],
               p.power AS Power,
               p.migrate_power AS [Migrate Power], p.hero_power AS [Hero Power],
               p.building_power AS Building, p.science_power AS Science,
               p.army_power AS Troop, p.tank_power AS Tank,
               p.player_max_power AS [Max Power], p.last_seen AS [Last Seen],
               p.detail_seen AS [Detail Seen],
               COALESCE(p.candidate, 0) AS Candidate, pk.name AS Package
        FROM players p LEFT JOIN packages pk ON pk.package_id = p.package_id
        ORDER BY p.power DESC
    """, con)
    alliances_df = pd.read_sql_query("""
        SELECT a.alliance_id AS [Alliance ID], a.name AS Alliance, a.abbr AS Tag, a.server AS Server,
               a.rank AS Rank, a.fightpower AS [Fight Power],
               a.cur_member AS Members, a.max_member AS [Max Members],
               COUNT(p.uid) AS [Players in DB],
               SUM(CASE WHEN p.migrate_power IS NOT NULL THEN 1 ELSE 0 END) AS [With Migrate],
               a.last_seen AS [Last Seen]
        FROM alliances a
        LEFT JOIN players p ON p.alliance_id = a.alliance_id
        GROUP BY a.alliance_id
        ORDER BY a.server ASC, a.rank ASC
    """, con)
    con.close()
    return players_df, alliances_df

@st.cache_data(ttl=300)
def load_data_sheets():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(st.secrets["sheet_id"])
    players_df = pd.DataFrame(sh.worksheet("All Players").get_all_records())
    alliances_df = pd.DataFrame(sh.worksheet("Alliances").get_all_records())
    # Tolerate a stale header name from an older sync of the "All Players" sheet.
    if "Server" not in players_df.columns and "Current Server" in players_df.columns:
        players_df = players_df.rename(columns={"Current Server": "Server"})
    return players_df, alliances_df

# ── Scan history (Growth tab) ────────────────────────────────────────────────
# Loaded separately from players/alliances so a missing or half-written history
# only affects the Growth tab. Both sources give one row per scan:
# UID, Date, Migrate, Name, Tag, Alliance.

HIST_COLS = ["UID", "Date", "Migrate", "Name", "Tag", "Alliance"]

def load_history_local():
    con = sqlite3.connect(LOCAL_DB)
    have = {r[1] for r in con.execute("PRAGMA table_info(power_history)")}
    al = ("alliance_abbr, alliance_name" if "alliance_abbr" in have
          else "NULL AS alliance_abbr, NULL AS alliance_name")
    df = pd.read_sql_query(f"""
        SELECT uid, scan_date, migrate_power, name, {al}
        FROM power_history WHERE migrate_power IS NOT NULL
        ORDER BY uid, scan_date
    """, con)
    con.close()
    df.columns = HIST_COLS
    return df

def load_history_sheets():
    """Migrate Scout's "Scan History" tab: one row per player, Scans = JSON list of
    [date, migrate_power, name, tag, alliance] oldest first."""
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    sh = gspread.authorize(creds).open_by_key(st.secrets["sheet_id"])
    try:
        recs = sh.worksheet("Scan History").get_all_records()
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=HIST_COLS)
    rows = []
    for r in recs:
        try:
            scans = json.loads(r.get("Scans") or "[]")
        except (TypeError, ValueError):
            continue
        uid = str(r.get("UID", ""))
        rows.extend([uid] + list(sc[:5]) for sc in scans)
    return pd.DataFrame(rows, columns=HIST_COLS)

@st.cache_data(ttl=60 if os.path.exists(LOCAL_DB) else 300)
def load_history():
    df = load_history_local() if os.path.exists(LOCAL_DB) else load_history_sheets()
    df["UID"] = df["UID"].astype(str)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.date
    df["Migrate"] = pd.to_numeric(df["Migrate"], errors="coerce")
    return df.dropna(subset=["Date", "Migrate"])

def load_data():
    if os.path.exists(LOCAL_DB):
        return load_data_local()
    return load_data_sheets()

@st.cache_data(ttl=60 if os.path.exists(LOCAL_DB) else 300)
def load_and_prepare_data():
    """Streamlit reruns the whole script on every widget interaction (a pill click, a
    keystroke in a search box), so anything done outside a cached function pays its full
    cost again on EVERY interaction. prepare()'s row-wise Range labeling and mixed-format
    Last Seen parsing over tens of thousands of players was the biggest offender — caching
    load+prepare together means that work runs once per cache window (matching load_data's
    own ttl), not once per click."""
    return prepare(*load_data())

def _coerce_numeric(df, cols):
    for col in cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

SERVER_COLS = ["Server", "Orig Server", "S3 Server", "S4 Server"]

def _coerce_server(df):
    """Server numbers as nullable whole numbers (Int64). Plain to_numeric turns a
    column with any blank into float64, which every table then shows as "208.0"."""
    for col in SERVER_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round().astype("Int64")

CAT_ORDER = ["Super Elite", "Elite", "High Advanced", "Low Advanced", "Medium", "Regular", "Unscanned"]

CAT_LABELS = {
    "Super Elite":   "Super Elite (300M+)",
    "Elite":         "Elite (160M–300M)",
    "High Advanced": "High Advanced (120M–160M)",
    "Low Advanced":  "Low Advanced (80M–120M)",
    "Medium":        "Medium (40M–80M)",
    "Regular":       "Regular (≤40M)",
    "Unscanned":     "Unscanned",
}

# (lower bound, category) pairs, ascending — a player is the last category whose
# bound their migrate power is strictly above; scanned players below all bounds are
# Regular, no migrate power is Unscanned.
CAT_THRESHOLDS = [
    (40_000_000,  "Medium"),
    (80_000_000,  "Low Advanced"),
    (120_000_000, "High Advanced"),
    (160_000_000, "Elite"),
    (300_000_000, "Super Elite"),
]

def categorize(migrate_power_series, thresholds=CAT_THRESHOLDS):
    """Super Elite >300M, Elite >160M, High Advanced >120M, Low Advanced >80M,
    Medium >40M, Regular (scanned, <=40M), Unscanned (no migrate power) — by
    default; pass another thresholds list for a different scheme."""
    mp = pd.to_numeric(migrate_power_series, errors="coerce")
    cat = pd.Series("Unscanned", index=migrate_power_series.index)
    cat[mp.notna()] = "Regular"
    for bound, name in thresholds:
        cat[mp > bound] = name
    return cat

NET_CATS = ["Super Elite", "Elite", "High Advanced", "Low Advanced", "Medium"]

# Migration 3 (S4 → Current) scheme, set 2026-10-26. Only the Migration Turnover tab's
# Migration 3 stage uses it; every other view keeps the 7-tier scheme above.
MIG3_CAT_THRESHOLDS = [
    (60_000_000,  "Medium"),
    (160_000_000, "Advanced"),
    (270_000_000, "Elite"),
    (400_000_000, "Super Elite"),
]
MIG3_CAT_ORDER = ["Super Elite", "Elite", "Advanced", "Medium", "Regular", "Unscanned"]

# Tale of the Tape scheme, set 2026-10-30: the Migration 3 bands with Advanced
# split at 220M, for comparing servers ahead of the S4→S5 move.
TAPE_CAT_THRESHOLDS = [
    (60_000_000,  "Medium"),
    (160_000_000, "Low Advanced"),
    (220_000_000, "High Advanced"),
    (270_000_000, "Elite"),
    (400_000_000, "Super Elite"),
]
TAPE_CAT_LABELS = {
    "Super Elite":   "Super Elite (400M+)",
    "Elite":         "Elite (270M–400M)",
    "High Advanced": "High Advanced (220M–270M)",
    "Low Advanced":  "Low Advanced (160M–220M)",
    "Medium":        "Medium (60M–160M)",
    "Regular":       "Regular (≤60M)",
    "Unscanned":     "Unscanned",
}

# Servers the game merged during the S4→S5 migration (old → new). Those players
# didn't transfer, so Migration 3 maps both ends through this before comparing —
# only real transfers (incl. off/onto a merged server) count. Keep in sync with
# MIG3_SERVER_MERGES in migrate_scout.py.
MIG3_SERVER_MERGES = {208: 200, 213: 251, 222: 215, 228: 256}
MIG3_NET_CATS  = ["Super Elite", "Elite", "Advanced", "Medium"]

def net_category_table(df, from_col, to_col, power_col="Migrate Power",
                       thresholds=CAT_THRESHOLDS, net_cats=NET_CATS,
                       sum_col="Power", sum_label="Power"):
    """Per-server net players gained/lost (joined - left) for each of NET_CATS, with the
    net power moved as its own numeric column next to each count, plus a leading
    Net Total Power column (net power across ALL players, not just NET_CATS). Rows cover
    every server appearing on either side of the migration; sorted by the magnitude of
    total net player change (across NET_CATS), biggest turnover first. All numeric —
    formatting for display is applied via column_config at the call site so that
    st.dataframe's column-header sort stays numeric instead of alphabetic.
    `sum_col` is what gets totalled (Power or a migrate-power column); `sum_label`
    names it in the headers ("Net Elite Power" vs "Net Elite Migrate Power")."""
    d = df.dropna(subset=[from_col, to_col]).copy()
    d[from_col] = d[from_col].astype(int)
    d[to_col]   = d[to_col].astype(int)
    d["_Category"] = categorize(d[power_col], thresholds)
    d["_Power"] = pd.to_numeric(d[sum_col], errors="coerce").fillna(0)

    servers = sorted(set(d[from_col].unique()) | set(d[to_col].unique()))

    records = []
    for s in servers:
        joined_all = d[(d[to_col] == s) & (d[from_col] != s)]
        left_all   = d[(d[from_col] == s) & (d[to_col] != s)]
        total_net_power = joined_all["_Power"].sum() - left_all["_Power"].sum()

        row = {"Server": s, f"Net Total {sum_label}": total_net_power}
        total_net_count = 0
        for c in net_cats:
            j = joined_all[joined_all["_Category"] == c]
            l = left_all[left_all["_Category"] == c]
            net_count = len(j) - len(l)
            net_power = j["_Power"].sum() - l["_Power"].sum()
            row[f"Net {c} Players"] = net_count
            row[f"Net {c} {sum_label}"] = net_power
            total_net_count += net_count
        row["_sort"] = abs(total_net_count)
        records.append(row)

    out = (pd.DataFrame(records)
           .sort_values("_sort", ascending=False)
           .drop(columns="_sort")
           .reset_index(drop=True))
    cols = ["Server", f"Net Total {sum_label}"]
    for c in net_cats:
        cols += [f"Net {c} Players", f"Net {c} {sum_label}"]
    return out[cols]

# "Net Total Power"/"Net {c} Power" are 2-decimal-compact via Styler.format() at the
# call site (see fmt_compact_2dp) rather than column_config — kept out of this dict
# entirely, since a column_config NumberColumn would take precedence over the
# Styler's format and win back to the built-in 0-1-decimal "compact" rendering.
def net_table_compact_cols(net_cats=NET_CATS, sum_label="Power"):
    return [f"Net Total {sum_label}"] + [f"Net {c} {sum_label}" for c in net_cats]

def net_table_column_config(net_cats=NET_CATS):
    return {
        "Server": st.column_config.NumberColumn(format="%d"),
        **{
            f"Net {c} Players": st.column_config.NumberColumn(format="%+d")
            for c in net_cats
        },
    }

def category_summary(df, power_col="Migrate Power",
                     thresholds=CAT_THRESHOLDS, cat_order=CAT_ORDER,
                     sum_col="Power", sum_label="Power"):
    """Category, Count, Total Power table for a slice of players_df. Total Power stays
    numeric (raw sum) — formatted for display via Styler.format(fmt_compact_2dp) at
    the call site, not a pre-formatted string, so st.dataframe's column sort stays
    numeric."""
    d = df.copy()
    d["Category"] = categorize(d[power_col], thresholds)
    summary = (
        d.groupby("Category")
        .agg(Count=("Name", "size"), **{f"Total {sum_label}": (sum_col, "sum")})
        .reindex(cat_order)
        .fillna(0)
    )
    summary["Count"] = summary["Count"].astype(int)
    return summary[["Count", f"Total {sum_label}"]].reset_index()

STALE_CUTOFF_DAYS = 7
STALE_CUTOFF_DAYS_RED = 14

def _coerce_bool_flag(series):
    """Candidate comes back as an int (0/1) from local SQLite and as '✓'/'' text from
    the Sheets sync (see migrate_scout.py's _PLAYER_COLS) — normalize both to bool."""
    return series.apply(lambda v: str(v).strip().lower() in ("✓", "1", "1.0", "true", "yes"))

def _coerce_str(df, cols):
    """Force text columns to str. Sheets mode infers cell types per-value, so a
    purely-numeric name/tag (e.g. a player named "12345") comes back as a Python
    int while every other row is str — that mixed-type object column crashes
    PyArrow's Table.from_pandas (ArrowTypeError), which previously segfaulted the
    whole app rather than raising a catchable Streamlit error."""
    for col in cols:
        if col in df.columns:
            df[col] = df[col].astype(str)

def prepare(players_df, alliances_df):
    _coerce_str(players_df, ["Name", "Tag", "Alliance"])
    _coerce_str(alliances_df, ["Alliance", "Tag"])
    _coerce_numeric(players_df, ["Power", "Max Power", "Migrate Power", "Hero Power",
                                  "Building", "Science", "Troop", "Tank", "HQ", "Server",
                                  "Orig Server", "S3 Server", "S4 Server",
                                  "S4 Migrate Power"])
    _coerce_numeric(alliances_df, ["Fight Power", "Server", "Rank", "Members",
                                    "Max Members", "Players in DB", "With Migrate"])
    _coerce_server(players_df)
    _coerce_server(alliances_df)
    if "Candidate" in players_df.columns:
        players_df["Candidate"] = _coerce_bool_flag(players_df["Candidate"])
    else:
        players_df["Candidate"] = False
    if "Package" in players_df.columns:
        players_df["Package"] = players_df["Package"].fillna("").astype(str).replace("nan", "")
    else:
        players_df["Package"] = ""
    if "Server" in players_df.columns:
        players_df["Range"] = players_df["Server"].apply(server_range_label)
    # "Scan Age (Days)" means age of the actual per-player detail/migrate-power scan
    # (matches migrate_scout.py's "stale = detail_seen >= 14 days" definition), not
    # general alliance-membership freshness — "Last Seen" updates far more often (any
    # alliance member-list sync touches it) and was used here by mistake until
    # 2026-10-01, making every "stale" reading throughout this app look fresher than
    # the underlying scan data really was. Prefer "Detail Seen"; fall back to "Last
    # Seen" only if an older data source doesn't carry it yet.
    if "Detail Seen" in players_df.columns:
        players_df["Scan Age (Days)"] = (pd.Timestamp.now() - parse_last_seen(players_df["Detail Seen"])).dt.days
    elif "Last Seen" in players_df.columns:
        players_df["Scan Age (Days)"] = (pd.Timestamp.now() - parse_last_seen(players_df["Last Seen"])).dt.days
    return players_df, alliances_df


# ── Header ────────────────────────────────────────────────────────────────────

GANDALF_UID = "1293646991000246"  # by ID, since they rename (GandalfDaBae → Ġandalfęratų)

title_col, gandalf_col = st.columns([5, 1])
with title_col:
    st.title("⚔️ Last Z — Server Intel")
# Hidden on the first two tabs (Recruiting, Master List), where it doesn't belong. The
# :not() skips tab sets nested inside a tab. Invisible rather than removed on wide
# screens so the page doesn't jump; on phones it would leave a gap, so it's removed.
_ON_RECRUITING = ("body:has([role=tab]:nth-child(-n+2)[aria-selected=true]:not([role=tabpanel] *)) "
                  ".st-key-gandalf_box")
st.html(f"<style>{_ON_RECRUITING} * {{visibility:hidden !important}} "
        f"@media (max-width:640px) {{{_ON_RECRUITING} {{display:none}}}}</style>")
with gandalf_col, st.container(key="gandalf_box"):
    st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
    st.caption("Can Gandalf play?")

    # Defaults to No (excluded) — he often can't make SvS because of work, so that's
    # the working assumption; flip to Yes to put him back in the numbers.
    if "gandalf_yes" not in st.session_state:
        st.session_state.gandalf_yes = False
        st.session_state.gandalf_no = True

    # Two independent checkboxes that behave like a single Yes/No toggle: checking
    # one always unchecks the other, and unchecking one without checking the other
    # auto-checks it back — so exactly one is selected at all times.
    def _gandalf_yes_changed():
        st.session_state.gandalf_no = not st.session_state.gandalf_yes

    def _gandalf_no_changed():
        st.session_state.gandalf_yes = not st.session_state.gandalf_no

    gy_col, gn_col = st.columns(2)
    gy_col.checkbox("Yes", key="gandalf_yes", on_change=_gandalf_yes_changed)
    gn_col.checkbox("No", key="gandalf_no", on_change=_gandalf_no_changed)

exclude_gandalf = st.session_state.gandalf_no

try:
    players_df, alliances_df = load_and_prepare_data()
    if exclude_gandalf:
        players_df = players_df[players_df["UID"].map(recruiting.rs.clean_uid) != GANDALF_UID].copy()
except Exception as e:
    st.error(f"Failed to load data: {e}")
    st.stop()

# ── Browser-local persistence (remembers last selection across visits) ────────
# Stored in the browser's localStorage (via streamlit-local-storage), not on the
# server — so it works the same for local dev and the deployed Cloud site, and is
# private to whoever's browser made the selection.

local_storage = LocalStorage()

def _ls_get_json(key, default=None):
    raw = local_storage.getItem(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default

def _ls_set_json(key, value, widget_key):
    local_storage.setItem(key, json.dumps(value), key=widget_key)

# ── Sidebar filters ───────────────────────────────────────────────────────────

st.sidebar.header("Filters")

all_servers = sorted(players_df["Server"].dropna().astype(float).astype(int).unique().tolist())
DEFAULT_SERVERS = [241, 225]  # temporary default pair, requested 2026-07-14

stored_selected_servers = _ls_get_json("selected_servers")
default_selected_servers = [s for s in (stored_selected_servers or []) if s in all_servers]
if not default_selected_servers:
    default_selected_servers = [s for s in DEFAULT_SERVERS if s in all_servers]

selected_servers = st.sidebar.multiselect(
    "Servers to compare", all_servers,
    default=default_selected_servers,
)
_ls_set_json("selected_servers", selected_servers, "ls_set_selected_servers")

top_n = st.sidebar.select_slider(
    "Top N players per server",
    options=[3, 5, 10, 25, 50, 100, 150, 200, 300, 500],
    value=100
)

power_metric = st.sidebar.selectbox(
    "Player power metric",
    ["Power", "Max Power", "Migrate Power"],
    index=0
)

if not selected_servers:
    st.warning("Select at least one server in the sidebar.")
    st.stop()

# ── Filtered data ─────────────────────────────────────────────────────────────

filtered_players = players_df[players_df["Server"].isin(selected_servers)].copy()
filtered_alliances = alliances_df[alliances_df["Server"].isin(selected_servers)].copy()

top_players = (
    filtered_players
    .dropna(subset=[power_metric])
    .sort_values(power_metric, ascending=False)
    .groupby("Server", group_keys=False)
    .head(top_n)
)

# ── Tabs ──────────────────────────────────────────────────────────────────────

tab_rec, tab_master, tab7, tab5, tab1, tab2, tab3, tab4, tab6, tab8 = st.tabs([
    "🤝 Recruiting", "📋 Master List", "🎯 Drilldown", "⚖️ Tale of the Tape", "📊 Server Totals",
    "📦 Power Distribution", "🏰 Alliances", "🔍 Player Table", "🔄 Migration Turnover", "📈 Growth"
])

def _parse_power_text(s):
    """'100M', '1.5B', '500k' or a plain number → float, blank/invalid → None."""
    s = (s or "").strip().upper().replace(",", "")
    if not s:
        return None
    mult = {"B": 1e9, "M": 1e6, "K": 1e3}.get(s[-1], 1)
    try:
        return float(s[:-1] if mult != 1 else s) * mult
    except ValueError:
        return None

# ── Recruiting tabs (recruiting.py) ──────────────────────────────────────────
# Rendered before the other tabs: an st.stop() in any of them would skip these.

with tab_rec:
    rec_ctx = recruiting.recruiting_tab(players_df, load_history, _parse_power_text,
                                        _ls_get_json, _ls_set_json)
with tab_master:
    recruiting.master_tab(rec_ctx, players_df, load_history)


# ── Shared: server order by total power (used by tab1 + tab2) ────────────────

server_totals = (
    top_players.groupby("Server")[power_metric]
    .sum()
    .reset_index()
    .sort_values(power_metric, ascending=False)
)
player_counts = top_players.groupby("Server").size().reset_index(name="Players")
server_totals = server_totals.merge(player_counts, on="Server")
server_totals["Server"] = server_totals["Server"].astype(float).astype(int).astype(str)
server_totals["Formatted"] = server_totals[power_metric].apply(fmt_power) + "<br>" + server_totals["Players"].astype(str) + " players"
server_order = server_totals["Server"].tolist()
player_map = dict(zip(server_totals["Server"], server_totals["Players"]))

# ── Tab 1: Server Totals ──────────────────────────────────────────────────────

with tab1:
    st.subheader(f"Combined {power_metric} — Top {top_n} Players per Server")
    fig = px.bar(
        server_totals, x="Server", y=power_metric,
        text="Formatted",
        color="Server",
        color_discrete_sequence=px.colors.qualitative.Bold,
        category_orders={"Server": server_order},
    )
    fig.update_traces(textposition="outside")
    fig.for_each_trace(lambda t: t.update(
        textfont=dict(color="red" if player_map.get(t.name, top_n) < top_n else "white")
    ))
    fig.update_layout(
        showlegend=False,
        yaxis_title=power_metric,
        xaxis_title="Server",
        xaxis_type="category",
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
    )
    event = st.plotly_chart(fig, width='stretch', on_select="rerun", key="totals_chart")

    # Summary metrics
    cols = st.columns(min(len(server_totals), 6))
    for i in range(min(len(server_totals), len(cols))):
        row = server_totals.iloc[i]
        cols[i].metric(f"Server {int(float(row['Server']))}", fmt_power(row[power_metric]))

    with st.expander("Show data table"):
        tbl = server_totals[["Server", "Players"]].copy()
        st.dataframe(tbl, width='stretch', hide_index=True)

    # ── Click-to-drill player table ───────────────────────────────────────────
    selected_points = (event.selection.points if event and event.selection else [])
    clicked_server = selected_points[0]["x"] if selected_points else None

    if clicked_server:
        st.subheader(f"Top {top_n} Players — Server {clicked_server}")
        drill = (
            top_players[top_players["Server"].astype(float).astype(int).astype(str) == clicked_server]
            .sort_values("Max Power", ascending=False)
            .copy()
        )
        fmt_cols = ["Power", "Max Power", "Science", "Tank", "Hero Power"]
        for col in fmt_cols:
            if col in drill.columns:
                drill[col] = pd.to_numeric(drill[col], errors="coerce").apply(fmt_power)
        display_cols = ["Name", "Tag", "Alliance", "HQ", "Power", "Max Power",
                        "Science", "Tank", "Hero Power", "Last Seen"]
        display_cols = [c for c in display_cols if c in drill.columns]
        drill = drill[display_cols].rename(columns={"Science": "Tech"})
        st.dataframe(drill, width='stretch', hide_index=True)
    else:
        st.caption("Click a bar to see that server's players.")


# ── Tab 2: Power Distribution ─────────────────────────────────────────────────

with tab2:
    st.subheader(f"{power_metric} Distribution — Top {top_n} per Server")

    box_df = top_players.copy()
    box_df["Server"] = box_df["Server"].astype(float).astype(int).astype(str)

    fig2 = px.box(
        box_df, x="Server", y=power_metric,
        color="Server",
        color_discrete_sequence=px.colors.qualitative.Bold,
        points="outliers",
        category_orders={"Server": server_order},
    )
    fig2.update_layout(
        showlegend=False,
        xaxis_type="category",
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig2, width='stretch')

    # Per-server stats table ordered strongest to weakest
    stats = (
        top_players.groupby("Server")[power_metric]
        .agg(["max", "median", "mean", "min", "count"])
        .reset_index()
    )
    stats.columns = ["Server", "Top Player", "Median", "Average", "Lowest (in top N)", "Players"]
    stats["Server"] = stats["Server"].astype(float).astype(int).astype(str)
    stats = stats.set_index("Server").loc[server_order].reset_index()
    for col in ["Top Player", "Median", "Average", "Lowest (in top N)"]:
        stats[col] = stats[col].apply(fmt_power)

    def highlight_low(row):
        color = "color: red" if row["Players"] < top_n else ""
        return [""] * (len(row) - 1) + [color]

    st.dataframe(stats.style.apply(highlight_low, axis=1), width='stretch', hide_index=True)


# ── Tab 3: Alliances ──────────────────────────────────────────────────────────

with tab3:
    st.subheader("Alliance Fight Power by Server")

    al_df = filtered_alliances.dropna(subset=["Fight Power"]).copy()
    al_df["Server"] = al_df["Server"].astype(float).astype(int).astype(str)

    top_n_al = st.slider("Show top N alliances per server", 3, 20, 10)
    al_top = (
        al_df.sort_values("Fight Power", ascending=False)
        .groupby("Server", group_keys=False)
        .head(top_n_al)
    )
    al_top["FP Formatted"] = al_top["Fight Power"].apply(fmt_power)

    fig3 = px.bar(
        al_top.sort_values(["Server", "Fight Power"], ascending=[True, False]),
        x="Tag", y="Fight Power",
        color="Server",
        text="FP Formatted",
        hover_data=["Alliance", "Rank", "Members", "Players in DB", "With Migrate"],
        color_discrete_sequence=px.colors.qualitative.Bold,
        barmode="group",
    )
    fig3.update_traces(textposition="outside")
    fig3.update_layout(
        xaxis_title="Alliance Tag",
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig3, width='stretch')

    # Server-level alliance totals (sum of top N alliances)
    server_al_totals = (
        al_top.groupby("Server")["Fight Power"]
        .sum()
        .reset_index()
        .sort_values("Fight Power", ascending=False)
    )
    server_al_totals["Fight Power"] = server_al_totals["Fight Power"].apply(fmt_power)
    st.caption(f"Combined fight power — top {top_n_al} alliances per server")
    st.dataframe(server_al_totals, width='stretch', hide_index=True)

    with st.expander("Full alliance table"):
        display_al = filtered_alliances.copy()
        display_al["Fight Power"] = display_al["Fight Power"].apply(fmt_power)
        st.dataframe(
            display_al[["Server", "Rank", "Alliance", "Tag", "Fight Power",
                         "Members", "Max Members", "Players in DB", "With Migrate"]]
            .sort_values(["Server", "Rank"]),
            width='stretch', hide_index=True
        )


# ── Tab 7: Drilldown (Server → Alliance → Player) ───────────────────────────────
# Mirrors the desktop Migrate Scout tool's Server/Alliances/Players panel layout
# (added there 2026-09-30): click a server row to filter the alliance table, click
# an alliance row to filter the player table — for finding a specific target to dig
# into rather than browsing the full unfiltered range. Independent of the sidebar
# filters, like the Player Table tab.
#
# Joins players to alliances via the stable "Alliance ID" column (added to both
# players_df and alliances_df 2026-10-01, migrate_scout.py side) when present, falling
# back to (Server, Alliance name) string-matching otherwise — e.g. against a Sheets
# export that hasn't been re-synced since the ID was added yet. Name-matching
# undercounts any alliance renamed since some members' last scan (~2.3% of
# alliance-having players DB-wide, measured 2026-10-01); ID-matching doesn't have
# that gap. See `dd_has_alliance_id` below.

with tab7:
    st.subheader("🎯 Drilldown")
    st.caption("Click a server below to filter its alliances, then click an alliance to filter "
               "its players — server → alliance → player, same flow as the desktop tool's "
               "Server panel. Independent of the sidebar filters.")

    dd_topn_label = st.radio(
        "Alliances counted in the totals below", ["All", "Top 5", "Top 10"],
        horizontal=True, key="dd_topn",
    )
    dd_top_n = {"All": None, "Top 5": 5, "Top 10": 10}[dd_topn_label]
    st.caption("Only scopes the Total Power / Total Migrate Power columns in the server table — "
               "selecting a server still shows every alliance on it, any rank, below.")

    # ── Build the per-server rollup ─────────────────────────────────────────────
    dd_players = players_df.dropna(subset=["Server"]).copy()
    dd_players["Server"] = dd_players["Server"].astype(int)

    dd_alliances_all = alliances_df.dropna(subset=["Server"]).copy()
    dd_alliances_all["Server"] = dd_alliances_all["Server"].astype(int)

    # "Alliance ID" (added to both players_df and alliances_df 2026-10-01) is a stable
    # join key — name-matching alone undercounts any alliance renamed since some
    # members' last scan. Fall back to (Server, Alliance name) if an older Sheets sync
    # hasn't been re-run yet and doesn't carry "Alliance ID" on both sides.
    dd_has_alliance_id = ("Alliance ID" in dd_players.columns and
                           "Alliance ID" in dd_alliances_all.columns and
                           dd_players["Alliance ID"].notna().any() and
                           dd_alliances_all["Alliance ID"].notna().any())

    dd_alliances_scoped = dd_alliances_all.dropna(subset=["Fight Power"]).copy()
    if dd_top_n:
        dd_alliances_scoped = dd_alliances_scoped[dd_alliances_scoped["Rank"] <= dd_top_n]

    power_by_server = (
        dd_alliances_scoped.groupby("Server")
        .agg(**{"Total Power": ("Fight Power", "sum")})
        .reset_index()
    )

    # Players counted toward Scanned/Stale/Total Migrate Power are the members of the
    # SAME scoped alliance set as Total Power above (matching migrate_scout.py's
    # db_get_server_power).
    if dd_has_alliance_id:
        scope_keys = dd_alliances_scoped[["Alliance ID"]].drop_duplicates()
        dd_players_scoped = dd_players.merge(scope_keys, on="Alliance ID", how="inner")
    else:
        scope_keys = dd_alliances_scoped[["Server", "Alliance"]].drop_duplicates()
        dd_players_scoped = dd_players.merge(scope_keys, on=["Server", "Alliance"], how="inner")

    players_by_server = (
        dd_players_scoped.groupby("Server")
        .agg(Players=("Name", "size"),
             Scanned=("Migrate Power", lambda s: int(s.notna().sum())),
             **{"Total Migrate Power": ("Migrate Power", "sum")})
        .reset_index()
    )
    stale_by_server = (
        dd_players_scoped[dd_players_scoped["Scan Age (Days)"] >= STALE_CUTOFF_DAYS_RED]
        .groupby("Server").size().reset_index(name="Stale")
    )

    server_table = (
        power_by_server
        .merge(players_by_server, on="Server", how="left")
        .merge(stale_by_server, on="Server", how="left")
    )
    for c in ("Players", "Scanned", "Stale", "Total Migrate Power"):
        server_table[c] = server_table[c].fillna(0)
    server_table["Players"] = server_table["Players"].astype(int)
    server_table["Scanned"] = server_table["Scanned"].astype(int)
    server_table["Stale"]   = server_table["Stale"].astype(int)
    server_table = (
        server_table[["Server", "Players", "Scanned", "Stale", "Total Power", "Total Migrate Power"]]
        .sort_values("Server")
        .reset_index(drop=True)
    )

    st.markdown("**Servers**")
    srv_event = st.dataframe(
        server_table.style.format({"Total Power": fmt_compact_2dp,
                                    "Total Migrate Power": fmt_compact_2dp}),
        width='stretch', hide_index=True,
        column_config={
            "Server":   st.column_config.NumberColumn(format="%d"),
            "Players":  st.column_config.NumberColumn(format="%d"),
            "Scanned":  st.column_config.NumberColumn(format="%d"),
            "Stale":    st.column_config.NumberColumn(format="%d"),
        },
        on_select="rerun", selection_mode="single-row", key="dd_server_table",
    )
    dd_selected_server = None
    if srv_event.selection.rows:
        dd_selected_server = int(server_table.iloc[srv_event.selection.rows[0]]["Server"])

    # ── Alliance table, filtered by the selected server (or all servers) ───────
    if dd_selected_server is not None:
        al_scope = dd_alliances_all[dd_alliances_all["Server"] == dd_selected_server].copy()
        st.markdown(f"**Alliances on server {dd_selected_server}**")
    else:
        al_scope = dd_alliances_all.copy()
        st.markdown("**Alliances** (all servers — select a server above to narrow)")

    # Per-alliance Total Migrate Power — same join key as the server-table rollup
    # above (Alliance ID when available, else (Server, Alliance) name-matching).
    if dd_has_alliance_id:
        al_mig = (dd_players.groupby("Alliance ID")["Migrate Power"].sum()
                  .reset_index(name="Total Migrate Power"))
        al_scope = al_scope.merge(al_mig, on="Alliance ID", how="left")
    else:
        al_mig = (dd_players.groupby(["Server", "Alliance"])["Migrate Power"].sum()
                  .reset_index(name="Total Migrate Power"))
        al_scope = al_scope.merge(al_mig, on=["Server", "Alliance"], how="left")
    al_scope["Total Migrate Power"] = al_scope["Total Migrate Power"].fillna(0)

    al_display_cols = ["Server", "Rank", "Tag", "Alliance", "Fight Power",
                        "Total Migrate Power", "Members", "Players in DB", "With Migrate"]
    al_display_cols = [c for c in al_display_cols if c in al_scope.columns]
    # Keep "Alliance ID" in the underlying data (needed to filter players below) but
    # out of column_order so it never renders — a raw UUID isn't useful on screen.
    al_cols = al_display_cols + (["Alliance ID"] if dd_has_alliance_id else [])
    al_scope = al_scope.dropna(subset=["Fight Power"])[al_cols] \
                       .sort_values(["Server", "Rank"]).reset_index(drop=True)

    al_event = st.dataframe(
        al_scope.style.format({"Fight Power": fmt_compact_2dp,
                                "Total Migrate Power": fmt_compact_2dp}),
        width='stretch', hide_index=True,
        column_order=al_display_cols,
        column_config={
            "Server":        st.column_config.NumberColumn(format="%d"),
            "Rank":          st.column_config.NumberColumn(format="%d"),
            "Members":       st.column_config.NumberColumn(format="%d"),
            "Players in DB": st.column_config.NumberColumn(format="%d"),
            "With Migrate":  st.column_config.NumberColumn(format="%d"),
        },
        on_select="rerun", selection_mode="single-row",
        # Keying on the selected server forces a fresh (empty) selection whenever the
        # server filter changes, instead of keeping a stale row index pointed at
        # whatever now happens to sit in that same grid position.
        key=f"dd_alliance_table_{dd_selected_server}",
    )
    dd_selected_alliance = None  # (server, alliance name, alliance id or None, known member count)
    if al_event.selection.rows:
        sel_al = al_scope.iloc[al_event.selection.rows[0]]
        known_members = int(sel_al["Players in DB"]) if "Players in DB" in sel_al else None
        sel_alliance_id = sel_al["Alliance ID"] if dd_has_alliance_id else None
        dd_selected_alliance = (int(sel_al["Server"]), sel_al["Alliance"], sel_alliance_id, known_members)

    # ── Player table, filtered by the selected alliance (or server, or nothing) ─
    dd_known_members = None
    dd_used_id_match = False
    if dd_selected_alliance is not None:
        sel_server, sel_alliance_name, sel_alliance_id, dd_known_members = dd_selected_alliance
        dd_used_id_match = dd_has_alliance_id and pd.notna(sel_alliance_id)
        if dd_used_id_match:
            pl_scope = dd_players[(dd_players["Server"] == sel_server) &
                                   (dd_players["Alliance ID"] == sel_alliance_id)]
        else:
            pl_scope = dd_players[(dd_players["Server"] == sel_server) &
                                   (dd_players["Alliance"] == sel_alliance_name)]
        st.markdown(f"**Players in {sel_alliance_name} (server {sel_server})**")
    elif dd_selected_server is not None:
        pl_scope = dd_players[dd_players["Server"] == dd_selected_server]
        st.markdown(f"**Players on server {dd_selected_server}**")
    else:
        pl_scope = dd_players
        st.markdown("**Players** (all servers — select a server or alliance above to narrow)")

    dd_c1, dd_c2 = st.columns([3, 1])
    dd_search = dd_c1.text_input("Search name", key="dd_search")
    dd_candidates_only = dd_c2.checkbox("Candidates only", key="dd_candidates")
    if dd_search:
        pl_scope = pl_scope[pl_scope["Name"].str.contains(dd_search, case=False, na=False)]
    if dd_candidates_only:
        pl_scope = pl_scope[pl_scope["Candidate"]]

    pl_cols = ["Server", "Name", "Tag", "Alliance", "HQ", "Candidate", "Package",
               "Power", "Migrate Power", "Last Seen", "Scan Age (Days)"]
    pl_cols = [c for c in pl_cols if c in pl_scope.columns]

    dd_matched = len(pl_scope)
    dd_cap = 1000
    dd_was_capped = dd_matched > dd_cap
    # Cap by highest Power BEFORE the display sort, same reasoning as the Player
    # Table tab — keeps the most relevant accounts when a cap is needed at all,
    # which in practice is only when no server/alliance has been picked yet.
    pl_show = (pl_scope.sort_values("Power", ascending=False).head(dd_cap)
               if dd_was_capped else pl_scope)
    pl_show = (pl_show[pl_cols]
               .sort_values(["Server", "Power"], ascending=[True, False])
               .reset_index(drop=True).copy())

    pl_compact_cols = [c for c in ("Power", "Migrate Power") if c in pl_show.columns]
    st.dataframe(
        pl_show.style.format({c: fmt_compact_2dp for c in pl_compact_cols}),
        width='stretch', hide_index=True,
        column_config={
            "Server":          st.column_config.NumberColumn(format="%d"),
            "HQ":              st.column_config.NumberColumn(format="%d"),
            "Scan Age (Days)": st.column_config.NumberColumn(format="%d"),
            "Candidate":       st.column_config.CheckboxColumn("Old candidate", disabled=True),
        },
    )
    cap_note = (f" (capped at {dd_cap:,} by highest Power — narrow the filters above to see more)"
                if dd_was_capped else "")
    st.caption(f"{len(pl_show):,} of {dd_matched:,} matching players shown{cap_note}.")
    if (dd_known_members is not None and not dd_search and not dd_candidates_only
            and dd_matched < dd_known_members):
        if dd_used_id_match:
            st.caption(
                f"⚠️ This alliance shows {dd_known_members} members in the Players in DB "
                f"column above, but only {dd_matched} matched here by alliance ID — this "
                "would point to a real data inconsistency (e.g. a player mid-transfer "
                "between alliances when last scanned) rather than the old name-matching gap."
            )
        else:
            st.caption(
                f"⚠️ This alliance shows {dd_known_members} members in the Players in DB "
                f"column above, but only {dd_matched} matched here by name — some members' "
                "cached alliance name is out of date (the alliance was renamed since their "
                "last scan), and this data source doesn't have Alliance IDs yet to match on "
                "instead. Re-sync from Migrate Scout to pick up accurate IDs."
            )


# ── Tab 4: Player Table ───────────────────────────────────────────────────────

with tab4:
    st.subheader("Player Search")
    st.caption("Independent of the sidebar filters — searches every player across all "
               "server ranges (My Servers + S5 Migration).")

    pt_df = players_df.copy()

    # ── Server chicklets ───────────────────────────────────────────────────────
    pt_all_servers = sorted(pt_df["Server"].dropna().astype(int).unique().tolist())
    st.markdown("**Server**")
    pt_selected_servers = st.pills(
        "Server", [str(s) for s in pt_all_servers], selection_mode="multi",
        default=[], key="pt_server_pills", label_visibility="collapsed",
    )
    st.caption("No servers selected = all servers.")

    # ── Filter row ───────────────────────────────────────────────────────────
    fc1, fc2, fc3, fc4, fc5, fc6 = st.columns([2, 2, 2, 1.1, 1.3, 1.2])
    pt_name = fc1.text_input("Search name", key="pt_name")

    pt_alliance_opts = sorted(a for a in pt_df["Alliance"].dropna().unique().tolist() if a and a != "nan")
    pt_alliance = fc2.multiselect("Alliance", pt_alliance_opts, key="pt_alliance")

    pt_package_opts = sorted(p for p in pt_df["Package"].dropna().unique().tolist() if p)
    pt_package = fc3.multiselect("Package", pt_package_opts, key="pt_package")

    pt_candidate_only = fc4.checkbox("Old candidates only", key="pt_candidate",
                                     help="Flags from the last migration, kept for the record. "
                                          "Current recruiting is on the Recruiting tab.")

    pt_range_opts = ["All"] + [label for label, _, _ in SERVER_RANGES] + ["Other"]
    pt_range_choice = fc5.selectbox("Range", pt_range_opts, key="pt_range")

    pt_limit_opts = [100, 500, 1000, 2500, 5000, "All"]
    pt_limit = fc6.selectbox("Max rows shown", pt_limit_opts, index=2, key="pt_limit")

    # ── Apply filters ────────────────────────────────────────────────────────
    tbl = pt_df
    if pt_selected_servers:
        sel_ints = [int(s) for s in pt_selected_servers]
        tbl = tbl[tbl["Server"].isin(sel_ints)]
    if pt_range_choice != "All":
        tbl = tbl[tbl["Range"] == pt_range_choice]
    if pt_name:
        tbl = tbl[tbl["Name"].str.contains(pt_name, case=False, na=False)]
    if pt_alliance:
        tbl = tbl[tbl["Alliance"].isin(pt_alliance)]
    if pt_package:
        tbl = tbl[tbl["Package"].isin(pt_package)]
    if pt_candidate_only:
        tbl = tbl[tbl["Candidate"]]
    tbl = tbl.copy()

    display_cols = ["Range", "Server", "Name", "Tag", "Alliance", "HQ", "Candidate",
                     "Package", "Max Power", "Power", "Migrate Power",
                     "Science", "Hero Power", "Tank",
                     "Last Seen", "Scan Age (Days)"]
    display_cols = [c for c in display_cols if c in tbl.columns]

    # Keep numeric columns numeric (don't pre-format to strings like "530M") so
    # st.dataframe's column-header sort is numeric, not alphabetic — same fix as the
    # Migration Turnover table. Styler.format(fmt_compact_2dp) handles the compact
    # display formatting (kept out of column_config — a column_config NumberColumn
    # would take precedence over the Styler's .format() and win back to the built-in
    # "compact" preset's 0-1-decimal precision instead of fmt_compact_2dp's fixed 2).
    numeric_cols = ["Power", "Max Power", "Migrate Power", "Hero Power", "Building", "Science", "Troop", "Tank"]
    column_config = {}
    if "Scan Age (Days)" in display_cols:
        column_config["Scan Age (Days)"] = st.column_config.NumberColumn(format="%d")
    # Wrapping the table in a Styler (below) makes pandas fall back to its default
    # 6-decimal float format for any numeric column with no explicit NumberColumn —
    # Server/HQ are float dtype (see Key Design Notes) so they need one too, or they'd
    # render as "166.000000" instead of "166".
    for int_col in ("Server", "HQ"):
        if int_col in display_cols:
            column_config[int_col] = st.column_config.NumberColumn(format="%d")
    if "Candidate" in display_cols:
        column_config["Candidate"] = st.column_config.CheckboxColumn("Old candidate", disabled=True)
    if "Range" in display_cols:
        column_config["Range"] = st.column_config.Column("Range", width="medium")

    def _scan_age_style(val):
        if pd.isna(val):
            return ""
        if val > STALE_CUTOFF_DAYS_RED:
            return "background-color:#e63946;color:white;"
        if val > STALE_CUTOFF_DAYS:
            return "background-color:#f1c40f;color:black;"
        return ""

    matched_count = len(tbl)
    # Cap BEFORE sorting for display/styling — both the Styler pass and the browser-side
    # grid slow down noticeably once this gets into the tens of thousands of rows (this is
    # the full unfiltered range now that S5 Migration is included). Capping by highest Power
    # keeps the most relevant accounts rather than an arbitrary slice biased toward whichever
    # server number happens to sort first.
    was_capped = pt_limit != "All" and matched_count > pt_limit
    capped = tbl.sort_values("Power", ascending=False).head(pt_limit) if was_capped else tbl

    disp = capped[display_cols].sort_values(["Server", "Max Power"], ascending=[True, False]).copy()
    pt_renames = {"Science": "Science Power", "Tank": "Tank Power"}
    disp = disp.rename(columns=pt_renames)
    pt_fmt_cols = [pt_renames.get(c, c) for c in numeric_cols]
    styler = disp.style.format({c: fmt_compact_2dp for c in pt_fmt_cols if c in disp.columns})
    if "Scan Age (Days)" in disp.columns:
        styler = styler.map(_scan_age_style, subset=["Scan Age (Days)"])

    st.dataframe(styler, width='stretch', hide_index=True, column_config=column_config)
    caption = f"{len(disp):,} of {matched_count:,} matching players shown"
    if was_capped:
        caption += " (capped by highest Power — raise \"Max rows shown\" or narrow filters to see more)"
    caption += f". Scan Age highlighted yellow past {STALE_CUTOFF_DAYS} days, red past {STALE_CUTOFF_DAYS_RED}."
    st.caption(caption)

    # Every matching player, not just the rows shown, with full unrounded numbers.
    @st.cache_data(ttl=300, max_entries=10, show_spinner=False)
    def _player_csv(_tbl, key):
        return recruit_store.csv_bytes(
            _tbl[display_cols].sort_values(["Server", "Max Power"], ascending=[True, False])
            .rename(columns={**pt_renames, "Candidate": "Old Candidate"}))

    # Rebuilt only when the matching players or their numbers change, not on every click.
    csv_key = int(pd.util.hash_pandas_object(tbl[["UID", "Power", "Migrate Power"]]).sum()) \
        if "UID" in tbl else (matched_count, float(tbl["Power"].sum()))
    st.download_button(f"Download {matched_count:,} players (CSV for Excel)",
                       _player_csv(tbl, csv_key), "last-z-players.csv", "text/csv",
                       key="pt_csv", disabled=tbl.empty, on_click="ignore")


# ── Tab 5: Tale of the Tape ───────────────────────────────────────────────────

with tab5:
    st.subheader("⚖️ Tale of the Tape")

    tape_defaults = [s for s in DEFAULT_SERVERS if s in all_servers]
    default_a = 241 if 241 in all_servers else (tape_defaults[0] if tape_defaults else all_servers[0])
    default_b = 225 if 225 in all_servers else (tape_defaults[1] if len(tape_defaults) > 1 else (all_servers[1] if len(all_servers) > 1 else all_servers[0]))

    stored_a = _ls_get_json("tape_server_a")
    stored_b = _ls_get_json("tape_server_b")
    if stored_a in all_servers:
        default_a = stored_a
    if stored_b in all_servers:
        default_b = stored_b

    col_l, col_mid, col_r = st.columns([5, 1, 5])
    server_a = col_l.selectbox("Left Server", all_servers,
                                index=all_servers.index(default_a),
                                key="tape_a")
    col_mid.markdown("<div style='text-align:center;padding-top:32px;color:#555;font-size:1.4em;'>VS</div>",
                     unsafe_allow_html=True)
    server_b = col_r.selectbox("Right Server", all_servers,
                                index=all_servers.index(default_b),
                                key="tape_b")
    _ls_set_json("tape_server_a", server_a, "ls_set_tape_a")
    _ls_set_json("tape_server_b", server_b, "ls_set_tape_b")

    if server_a == server_b:
        st.warning("Select two different servers to compare.")
        st.stop()

    pa = players_df[players_df["Server"] == server_a].copy()
    pb = players_df[players_df["Server"] == server_b].copy()
    aa = alliances_df[alliances_df["Server"] == server_a].copy()
    ab = alliances_df[alliances_df["Server"] == server_b].copy()

    # ── Section 1: Scan Freshness ─────────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### Scan Freshness")

    def _freshness_masks(df):
        scanned = pd.to_numeric(df["Science"], errors="coerce").notna() | \
                  pd.to_numeric(df["Tank"], errors="coerce").notna()
        # "Scan Age (Days)" is computed once in prepare() via parse_last_seen() — see
        # that helper for why format="mixed" matters (mixed date/datetime strings in
        # the DB otherwise get silently, nondeterministically NaT'd).
        age_days = df["Scan Age (Days)"]
        fresh = scanned & (age_days <= STALE_CUTOFF_DAYS)
        # Treat a scanned player with an unparseable/missing Last Seen as stale rather
        # than silently dropping them from both buckets — we can't confirm freshness,
        # so the cautious read is "not known fresh."
        stale = scanned & ((age_days > STALE_CUTOFF_DAYS) | age_days.isna())
        unscanned = ~scanned
        return fresh, stale, unscanned

    fresh_a, stale_a, unscanned_a = _freshness_masks(pa)
    fresh_b, stale_b, unscanned_b = _freshness_masks(pb)

    def _pct_row(label, mask_a, mask_b, drill_a, drill_b):
        cnt_a, cnt_b = int(mask_a.sum()), int(mask_b.sum())
        pct_a = cnt_a / len(pa) * 100 if len(pa) else 0
        pct_b = cnt_b / len(pb) * 100 if len(pb) else 0
        return {"label": label, "raw_a": cnt_a, "raw_b": cnt_b,
                "fmt_a": f"{cnt_a} ({pct_a:.0f}%)", "fmt_b": f"{cnt_b} ({pct_b:.0f}%)",
                "drill_a": drill_a, "drill_b": drill_b}

    freshness_rows = [
        _pct_row(f"Scanned (Last {STALE_CUTOFF_DAYS} Days)", fresh_a, fresh_b, pa[fresh_a], pb[fresh_b]),
        _pct_row(f"Stale ({STALE_CUTOFF_DAYS}+ Days)", stale_a, stale_b, pa[stale_a], pb[stale_b]),
        _pct_row("Unscanned", unscanned_a, unscanned_b, pa[unscanned_a], pb[unscanned_b]),
    ]
    clicked = render_tape_table(freshness_rows, server_a, server_b, key="tape_freshness")
    render_drill(clicked, server_a, server_b)

    # ── Section 2: Category Breakdown ─────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### Category Breakdown")

    cat_a = pa.copy()
    cat_b = pb.copy()
    cat_a["Category"] = categorize(cat_a["Migrate Power"], TAPE_CAT_THRESHOLDS)
    cat_b["Category"] = categorize(cat_b["Migrate Power"], TAPE_CAT_THRESHOLDS)

    def _cat_stats(df):
        g = (df.groupby("Category")
               .agg(Count=("Name", "size"), **{"Total Power": ("Power", "sum")})
               .reindex(CAT_ORDER, fill_value=0))
        g["Count"] = g["Count"].astype(int)
        g["Average Power"] = (g["Total Power"] / g["Count"]).fillna(0)
        return g

    cat_stats_a = _cat_stats(cat_a)
    cat_stats_b = _cat_stats(cat_b)
    cat_drill_a = {cat: cat_a[cat_a["Category"] == cat] for cat in CAT_ORDER}
    cat_drill_b = {cat: cat_b[cat_b["Category"] == cat] for cat in CAT_ORDER}

    CAT_METRICS = [
        ("Player Count",  "Count",         str),
        ("Total Power",   "Total Power",   fmt_power),
        ("Average Power", "Average Power", fmt_power),
    ]
    cat_subtabs = st.tabs([label for label, _, _ in CAT_METRICS])
    for subtab, (metric_label, col, fmt_fn) in zip(cat_subtabs, CAT_METRICS):
        with subtab:
            cat_rows = []
            for cat in CAT_ORDER:
                va = cat_stats_a.loc[cat, col]
                vb = cat_stats_b.loc[cat, col]
                cat_rows.append({
                    "label": TAPE_CAT_LABELS[cat], "raw_a": va, "raw_b": vb,
                    "fmt_a": fmt_fn(va), "fmt_b": fmt_fn(vb),
                    "drill_a": cat_drill_a[cat], "drill_b": cat_drill_b[cat],
                })
            clicked = render_tape_table(cat_rows, server_a, server_b, mid_header="Migrate Power",
                                         key=f"tape_cat_{col}")
            render_drill(clicked, server_a, server_b)

    # ── Section 3: Server Summary ─────────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### Server Summary")

    top10_al_a = aa.dropna(subset=["Rank"]).sort_values("Rank").head(10)
    top10_al_b = ab.dropna(subset=["Rank"]).sort_values("Rank").head(10)
    top10_tags_a = set(top10_al_a["Tag"].dropna())
    top10_tags_b = set(top10_al_b["Tag"].dropna())

    top10_players_a = pa[pa["Tag"].isin(top10_tags_a)]
    top10_players_b = pb[pb["Tag"].isin(top10_tags_b)]
    fp_top10_a  = top10_al_a["Fight Power"].sum()
    fp_top10_b  = top10_al_b["Fight Power"].sum()
    hero_mask_a = pd.to_numeric(pa["Hero Power"], errors="coerce") >= 100_000_000
    hero_mask_b = pd.to_numeric(pb["Hero Power"], errors="coerce") >= 100_000_000
    tech_mask_a = pd.to_numeric(pa["Science"],    errors="coerce") >= 25_000_000
    tech_mask_b = pd.to_numeric(pb["Science"],    errors="coerce") >= 25_000_000
    tank_mask_a = pd.to_numeric(pa["Tank"],       errors="coerce") >= 15_000_000
    tank_mask_b = pd.to_numeric(pb["Tank"],       errors="coerce") >= 15_000_000
    scanned_mask_a = (pd.to_numeric(pa["Science"], errors="coerce").notna() |
                       pd.to_numeric(pa["Tank"],    errors="coerce").notna())
    scanned_mask_b = (pd.to_numeric(pb["Science"], errors="coerce").notna() |
                       pd.to_numeric(pb["Tank"],    errors="coerce").notna())

    summary_rows = [
        {"label": "Players Scanned", "raw_a": scanned_mask_a.sum(), "raw_b": scanned_mask_b.sum(),
         "fmt_a": str(scanned_mask_a.sum()), "fmt_b": str(scanned_mask_b.sum()),
         "drill_a": pa[scanned_mask_a], "drill_b": pb[scanned_mask_b]},
        {"label": "Accounts in Top 10 Alliances", "raw_a": len(top10_players_a), "raw_b": len(top10_players_b),
         "fmt_a": str(len(top10_players_a)), "fmt_b": str(len(top10_players_b)),
         "drill_a": top10_players_a, "drill_b": top10_players_b},
        {"label": "Total Fight Power (Top 10 Alliances)", "raw_a": fp_top10_a, "raw_b": fp_top10_b,
         "fmt_a": fmt_power(fp_top10_a), "fmt_b": fmt_power(fp_top10_b),
         "drill_a": top10_players_a, "drill_b": top10_players_b},
        {"label": "Accounts with 100M+ Hero Power", "raw_a": hero_mask_a.sum(), "raw_b": hero_mask_b.sum(),
         "fmt_a": str(hero_mask_a.sum()), "fmt_b": str(hero_mask_b.sum()),
         "drill_a": pa[hero_mask_a], "drill_b": pb[hero_mask_b]},
        {"label": "Accounts with 25M+ Tech Power", "raw_a": tech_mask_a.sum(), "raw_b": tech_mask_b.sum(),
         "fmt_a": str(tech_mask_a.sum()), "fmt_b": str(tech_mask_b.sum()),
         "drill_a": pa[tech_mask_a], "drill_b": pb[tech_mask_b]},
        {"label": "Accounts with 15M+ Tank Power", "raw_a": tank_mask_a.sum(), "raw_b": tank_mask_b.sum(),
         "fmt_a": str(tank_mask_a.sum()), "fmt_b": str(tank_mask_b.sum()),
         "drill_a": pa[tank_mask_a], "drill_b": pb[tank_mask_b]},
    ]
    clicked = render_tape_table(summary_rows, server_a, server_b, key="tape_summary")
    render_drill(clicked, server_a, server_b)

    # ── Section 4: Migration Score Comparison ─────────────────────────────────
    st.markdown("---")
    st.markdown("#### Migration Score Comparison")

    MIGRATE_TIERS = [3, 5, 10, 20, 30]

    sorted_mig_a = pa.dropna(subset=["Migrate Power"]).sort_values("Migrate Power", ascending=False)
    sorted_mig_b = pb.dropna(subset=["Migrate Power"]).sort_values("Migrate Power", ascending=False)

    mig_rows = []
    for n in MIGRATE_TIERS:
        top_a = sorted_mig_a.head(n)
        top_b = sorted_mig_b.head(n)
        sum_a = top_a["Migrate Power"].sum()
        sum_b = top_b["Migrate Power"].sum()
        mig_rows.append({"label": f"Top {n}", "raw_a": sum_a, "raw_b": sum_b,
                          "fmt_a": fmt_power(sum_a), "fmt_b": fmt_power(sum_b),
                          "drill_a": top_a, "drill_b": top_b})

    clicked = render_tape_table(mig_rows, server_a, server_b, mid_header="Migrate Power",
                                 key="tape_migscore")
    render_drill(clicked, server_a, server_b)

    # ── Section 5: Max Power Breakdown ───────────────────────────────────────
    st.markdown("---")
    st.markdown("#### Max Power Breakdown")

    mp_a = pd.to_numeric(pa["Max Power"], errors="coerce")
    mp_b = pd.to_numeric(pb["Max Power"], errors="coerce")

    mp_rows = []
    for threshold in [700_000_000, 600_000_000, 500_000_000, 400_000_000, 300_000_000, 200_000_000]:
        mask_a = mp_a >= threshold
        mask_b = mp_b >= threshold
        label = f"Over {fmt_power(threshold)}"
        mp_rows.append({"label": label, "raw_a": mask_a.sum(), "raw_b": mask_b.sum(),
                         "fmt_a": str(mask_a.sum()), "fmt_b": str(mask_b.sum()),
                         "drill_a": pa[mask_a], "drill_b": pb[mask_b]})

    clicked = render_tape_table(mp_rows, server_a, server_b, key="tape_maxpower")
    render_drill(clicked, server_a, server_b)

    # ── Section 6: Power Breakdown by Tier ───────────────────────────────────
    st.markdown("---")
    st.markdown("#### Power Breakdown by Tier")

    TIERS = [3, 5, 10, 20, 50, 100]
    POWER_COLS = [
        ("Power",         "Power"),
        ("Migrate Power", "Migrate Power"),
        ("Max Power",     "Max Power"),
        ("Tech Power",    "Science"),
        ("Tank Power",    "Tank"),
        ("Hero Power",    "Hero Power"),
    ]

    power_subtabs = st.tabs([label for label, _ in POWER_COLS])

    for subtab, (_, col) in zip(power_subtabs, POWER_COLS):
        with subtab:
            sorted_a = pa.dropna(subset=[col]).sort_values(col, ascending=False)
            sorted_b = pb.dropna(subset=[col]).sort_values(col, ascending=False)

            tier_rows = []
            for n in TIERS:
                top_a = sorted_a.head(n)
                top_b = sorted_b.head(n)
                sum_a = top_a[col].sum()
                sum_b = top_b[col].sum()
                tier_rows.append({"label": f"Top {n}", "raw_a": sum_a, "raw_b": sum_b,
                                   "fmt_a": fmt_power(sum_a), "fmt_b": fmt_power(sum_b),
                                   "drill_a": top_a, "drill_b": top_b})

            clicked = render_tape_table(tier_rows, server_a, server_b, key=f"tape_tier_{col}")
            render_drill(clicked, server_a, server_b)

    # ── Section 7: Alliance Strength (top 10 players' migrate power) ─────────
    # What each alliance can muster on its own: for each server's top 10 alliances
    # (in-game rank), the summed migrate power of its 10 strongest players, ranked
    # by that sum rather than by alliance rank.
    st.markdown("---")
    st.markdown("#### Alliance Strength — Top 10 Players' Migrate Power")
    st.caption("Server's top 10 alliances by in-game rank, re-ranked by the combined migrate "
               "power of each alliance's 10 strongest players. Players without a migrate "
               "power scan count as 0 — the (n/10) shows how many were scanned when it's "
               "fewer than 10. Click a value to see the players.")

    use_alliance_id = ("Alliance ID" in players_df.columns and "Alliance ID" in alliances_df.columns
                       and alliances_df["Alliance ID"].notna().any())

    def _alliance_strength(players, alliances):
        out = []
        for _, al in alliances.dropna(subset=["Rank"]).sort_values("Rank").head(10).iterrows():
            if use_alliance_id and pd.notna(al["Alliance ID"]) and al["Alliance ID"] != "":
                members = players[players["Alliance ID"] == al["Alliance ID"]]
            else:
                members = players[players["Tag"] == al["Tag"]]
            top = (members.assign(_mp=pd.to_numeric(members["Migrate Power"], errors="coerce"))
                          .dropna(subset=["_mp"])
                          .sort_values("_mp", ascending=False)
                          .head(10))
            out.append({"tag": al["Tag"], "name": al["Alliance"], "rank": int(al["Rank"]),
                        "sum": top["_mp"].sum(), "n": len(top),
                        "players": top.drop(columns="_mp")})
        return sorted(out, key=lambda r: r["sum"], reverse=True)

    def _strength_fmt(r):
        if r is None:
            return "—"
        scanned = f" ({r['n']}/10)" if r["n"] < 10 else ""
        return f"{r['tag']} · {fmt_power(r['sum'])}{scanned}"

    strength_a = _alliance_strength(pa, aa)
    strength_b = _alliance_strength(pb, ab)
    strength_rows = []
    for i in range(max(len(strength_a), len(strength_b))):
        ra = strength_a[i] if i < len(strength_a) else None
        rb = strength_b[i] if i < len(strength_b) else None
        strength_rows.append({
            "label": f"#{i + 1}",
            "raw_a": ra["sum"] if ra else 0, "raw_b": rb["sum"] if rb else 0,
            "fmt_a": _strength_fmt(ra), "fmt_b": _strength_fmt(rb),
            "drill_a": ra["players"] if ra else None,
            "drill_b": rb["players"] if rb else None,
        })
    if strength_rows:
        clicked = render_tape_table(strength_rows, server_a, server_b, mid_header="Rank",
                                    key="tape_alliance_strength")
        render_drill(clicked, server_a, server_b)
        tot_a = sum(r["sum"] for r in strength_a)
        tot_b = sum(r["sum"] for r in strength_b)
        st.caption(f"Combined across all 10: Server {server_a} {fmt_power(tot_a)} · "
                   f"Server {server_b} {fmt_power(tot_b)}")
    else:
        st.caption("No ranked alliances recorded for these servers.")


# ── Tab 6: Migration Turnover ─────────────────────────────────────────────────

with tab6:
    st.subheader("🔄 Migration Turnover")

    have_mig_cols = "Orig Server" in players_df.columns and "S3 Server" in players_df.columns
    if not have_mig_cols:
        st.warning("Orig Server / S3 Server columns not found in the data source yet.")
        st.stop()

    # ── Shared migration-stage selector — drives both sections below ──────────
    # Migration 3 (S4 → S5) needs the S4 Server snapshot column; if the data source
    # predates it (e.g. Sheets not re-synced yet), fall back to the old 2-stage list.
    stages = {"Migration 1 (Original → S3)": ("Orig Server", "S3 Server")}
    if "S4 Server" in players_df.columns:
        stages["Migration 2 (S3 → S4)"] = ("S3 Server", "S4 Server")
        # Merge-mapped copies of both ends (see MIG3_SERVER_MERGES), so merged
        # players read as stayed. Detail tables still show the raw S4 Server/Server.
        players_df["_mig3_from"] = players_df["S4 Server"].replace(MIG3_SERVER_MERGES)
        players_df["_mig3_to"]   = players_df["Server"].replace(MIG3_SERVER_MERGES)
        stages["Migration 3 (S4 → Current)"] = ("_mig3_from", "_mig3_to")
    else:
        stages["Migration 2 (S3 → Current)"] = ("S3 Server", "Server")
    migration_choice = st.selectbox(
        "Migration stage", list(stages),
        index=len(stages) - 1,  # default to the latest migration
        key="turnover_mig_choice",
    )
    from_col, to_col = stages[migration_choice]

    # Migration 3 has a frozen migrate-power snapshot (Migrate Scout's "Freeze S4
    # Snapshot"), so categories can be judged at migration time instead of today.
    # Only the local DB carries it — the Sheets export doesn't (yet).
    is_mig3 = migration_choice.startswith("Migration 3")
    has_snapshot = (is_mig3 and "S4 Migrate Power" in players_df.columns
                    and players_df["S4 Migrate Power"].notna().any())
    power_col = "Migrate Power"
    if has_snapshot:
        basis = st.radio("Categorize by", ["Migrate Power at migration (S4 snapshot)",
                                           "Current Migrate Power"],
                         horizontal=True, key="turnover_power_basis")
        if basis.startswith("Migrate Power at migration"):
            power_col = "S4 Migrate Power"
        st.caption("Categories use the selected migrate power. Total Power is always today's value — "
                   "only migrate power was snapshotted.")
    else:
        st.caption("Uses current Power/Migrate Power — there's no power-at-migration-time snapshot "
                   "for this stage, so this compares who moved vs. stayed using today's numbers.")

    if is_mig3:
        cat_scheme = dict(thresholds=MIG3_CAT_THRESHOLDS, cat_order=MIG3_CAT_ORDER,
                          net_cats=MIG3_NET_CATS)
        st.caption("Migration 3 categories: Regular ≤60M · Medium 60M–160M · Advanced 160M–270M · "
                   "Elite 270M–400M · Super Elite 400M+")
        st.caption("Server merges are not counted as migrations: "
                   + " · ".join(f"{a}→{b}" for a, b in MIG3_SERVER_MERGES.items())
                   + ". Merged servers' players count under the server they merged into.")
    else:
        cat_scheme = dict(thresholds=CAT_THRESHOLDS, cat_order=CAT_ORDER, net_cats=NET_CATS)

    # What the power totals add up: today's total Power, or the same migrate power
    # the categories use (the S4 snapshot when that basis is selected).
    sum_basis = st.radio("Power totals", ["Total Power", "Migrate Power"],
                         horizontal=True, key="turnover_sum_basis")
    if sum_basis == "Migrate Power":
        sum_col, sum_label = power_col, "Migrate Power"
    else:
        sum_col, sum_label = "Power", "Power"

    # ── High-level overview: net players gained/lost by category, per server ──
    st.markdown("### Overview by Migration")
    st.caption("Net = players joined minus players left, by category, for that migration stage. "
               "Sorted by biggest total turnover first.")

    table = net_category_table(players_df, from_col, to_col, power_col,
                               cat_scheme["thresholds"], cat_scheme["net_cats"],
                               sum_col, sum_label)
    full_height = 38 + 35 * len(table) + 3  # header + one row per server, no inner scroll
    table_styler = table.style.format(
        {c: fmt_compact_2dp for c in net_table_compact_cols(cat_scheme["net_cats"], sum_label)
         if c in table.columns})
    st.dataframe(table_styler, hide_index=True, width='stretch', height=full_height,
                 column_config=net_table_column_config(cat_scheme["net_cats"]))

    # ── Per-server turnover detail ──────────────────────────────────────────────
    st.markdown("### Per-Server Detail")

    mig_df = players_df.dropna(subset=[from_col, to_col]).copy()
    mig_df[from_col] = mig_df[from_col].astype(int)
    mig_df[to_col]   = mig_df[to_col].astype(int)

    server_options = sorted(set(mig_df[from_col].unique()) | set(mig_df[to_col].unique()))
    if not server_options:
        st.info("No players with both ends of this migration recorded yet.")
        st.stop()
    turnover_server = st.selectbox("Server", server_options, key="turnover_server")

    prior_box   = mig_df[mig_df[from_col] == turnover_server]  # everyone there before (stayed + left)
    joined_box  = mig_df[(mig_df[to_col] == turnover_server)   & (mig_df[from_col] != turnover_server)]
    left_box    = mig_df[(mig_df[from_col] == turnover_server) & (mig_df[to_col] != turnover_server)]
    current_box = mig_df[mig_df[to_col] == turnover_server]

    boxes = [
        ("📋 Prior to Migration", prior_box),
        ("➡️ Joined",  joined_box),
        ("⬅️ Left",    left_box),
        ("🏠 Current (post-migration)", current_box),
    ]

    box_cols = st.columns(4)
    for box_col, (title, box_df) in zip(box_cols, boxes):
        with box_col:
            st.markdown(f"**{title}**")
            st.caption(f"{len(box_df):,} players · "
                       f"{fmt_power(pd.to_numeric(box_df[sum_col], errors='coerce').sum())} "
                       f"total {sum_label.lower()}")
            cat_summary = category_summary(box_df, power_col,
                                           cat_scheme["thresholds"], cat_scheme["cat_order"],
                                           sum_col, sum_label)
            st.dataframe(cat_summary.style.format({f"Total {sum_label}": fmt_compact_2dp}),
                         hide_index=True, width='stretch')

    detail_tabs = st.tabs([title for title, _ in boxes])
    for dtab, (title, box_df) in zip(detail_tabs, boxes):
        with dtab:
            disp = box_df.sort_values(sum_col, ascending=False).copy()
            display_cols = ["Name", "Tag", "Alliance", "HQ", "Power", "Migrate Power"]
            if has_snapshot:
                disp["Gained Since S4"] = disp["Migrate Power"] - disp["S4 Migrate Power"]
                display_cols += ["S4 Migrate Power", "Gained Since S4", "S4 Snapshot Date"]
            display_cols += ["Orig Server", "S3 Server", "S4 Server", "Server"]
            display_cols = [c for c in display_cols if c in disp.columns]
            disp_compact_cols = [c for c in ("Power", "Migrate Power", "S4 Migrate Power",
                                             "Gained Since S4") if c in disp.columns]
            st.dataframe(
                disp[display_cols].style.format({c: fmt_compact_2dp for c in disp_compact_cols}),
                hide_index=True, width='stretch')
            st.caption(f"{len(disp):,} players shown")


# ── Tab 8: Growth ─────────────────────────────────────────────────────────────
# Same logic as Migrate Scout's Growth tab (compute_growth / detect_sweeps in
# migrate_scout.py) — keep the two in step.

GROWTH_WINDOWS = (7, 15, 30, 60)
SWEEP_DAY_MIN = 2000        # a sweep day has at least this many snapshots…
SWEEP_MIN_SNAPSHOTS = 4000  # …and a sweep (days ≤2 apart) at least this many in total
SWEEP_MAX_GAP_DAYS = 2

def detect_sweeps(hist):
    """[(start_date, end_date, n)] oldest first — the big top-alliance scans."""
    days = hist.groupby("Date").size()
    sweeps = []
    for d, n in days[days >= SWEEP_DAY_MIN].sort_index().items():
        if sweeps and (d - sweeps[-1][1]).days <= SWEEP_MAX_GAP_DAYS:
            sweeps[-1][1] = d
            sweeps[-1][2] += int(n)
        else:
            sweeps.append([d, d, int(n)])
    return [tuple(x) for x in sweeps if x[2] >= SWEEP_MIN_SNAPSHOTS]

def compute_growth(snaps, today, sweeps):
    """snaps: [(date, migrate)] oldest first. For each N-day window the value on
    the cutoff is interpolated between the scans either side (or the first scan
    if it's within N/4 days after), the change to the latest scan is scaled to N
    days, and it's blank when the scans cover less than half the window. Since
    Sweep = raw change since the player's scan in the last sweep that ended
    before their latest scan."""
    d_last, v_last = snaps[-1]
    out = {}
    for n in GROWTH_WINDOWS:
        out[n] = None
        cutoff = today.toordinal() - n
        if d_last.toordinal() <= cutoff:
            continue
        prev = nxt = None
        for d, v in snaps:
            if d.toordinal() <= cutoff:
                prev = (d, v)
            else:
                nxt = (d, v)
                break
        if prev is not None:
            (dp, vp), (dn, vn) = prev, nxt
            start = cutoff
            v_start = vp + (vn - vp) * (cutoff - dp.toordinal()) / (dn.toordinal() - dp.toordinal())
        else:
            d0, v0 = snaps[0]
            if d0.toordinal() - cutoff > n / 4:
                continue
            start, v_start = d0.toordinal(), v0
        covered = d_last.toordinal() - start
        if covered <= 0 or covered < n / 2:
            continue
        g = (v_last - v_start) * n / covered
        out[n] = (g, g / v_start * 100 if v_start else None)
    since = None
    for s_start, s_end, _ in reversed(sweeps):
        if s_end >= d_last:
            continue
        base = [v for d, v in snaps if s_start <= d <= s_end]
        if base:
            g = v_last - base[-1]
            since = (g, g / base[-1] * 100 if base[-1] else None, s_start)
        break
    return d_last, out, since

@st.cache_data(ttl=60 if os.path.exists(LOCAL_DB) else 300)
def growth_table(today_iso):
    """One row per player with history: growth columns as raw numbers and %."""
    from datetime import date as _date
    today = _date.fromisoformat(today_iso)
    hist = load_history()
    sweeps = detect_sweeps(hist)
    players, _ = load_and_prepare_data()
    if "UID" not in players.columns or hist.empty:
        return pd.DataFrame(), sweeps
    players = players.assign(UID=players["UID"].astype(str))
    snaps_by_uid = {uid: list(zip(g["Date"], g["Migrate"]))
                    for uid, g in hist.groupby("UID", sort=False)}
    recs = []
    for p in players[["UID", "Name", "Tag", "Alliance", "Alliance ID", "Server",
                      "Power", "Migrate Power"]].itertuples(index=False):
        snaps = snaps_by_uid.get(p.UID)
        if not snaps:
            continue
        last, grow, since = compute_growth(snaps, today, sweeps)
        rec = {"UID": p.UID, "Name": p.Name, "Tag": p.Tag, "Alliance": p.Alliance,
               "Alliance ID": p[4], "Server": p.Server, "Power": p.Power,
               "Migrate Power": p[7], "Last Scan": last, "Scans": len(snaps)}
        for n in GROWTH_WINDOWS:
            rec[f"{n}d"] = grow[n][0] if grow[n] else None
            rec[f"{n}d %"] = grow[n][1] if grow[n] else None
        rec["Since Sweep"] = since[0] if since else None
        rec["Since Sweep %"] = since[1] if since else None
        rec["Sweep"] = since[2] if since else None
        recs.append(rec)
    return pd.DataFrame(recs), sweeps

@st.dialog("Scan history")
def growth_history_dialog(uid, name):
    h = load_history()
    h = h[h["UID"] == uid].sort_values("Date", ascending=False)
    st.markdown(f"**{name}** · {len(h)} scan{'s' if len(h) != 1 else ''}")
    disp = pd.DataFrame({
        "Date": h["Date"].astype(str).values,
        "Name": h["Name"].fillna("—").values,
        "Alliance": [f"[{t}] {a}" if pd.notna(t) and t != "" else (a if pd.notna(a) and a else "—")
                     for t, a in zip(h["Tag"], h["Alliance"])],
        "Migrate Power": h["Migrate"].values,
    })
    # Highlight scans where the name or (known) alliance differs from the scan before.
    names, tags = h["Name"].tolist(), h["Tag"].tolist()
    changed = [i + 1 < len(names) and (names[i] != names[i + 1] or
               (pd.notna(tags[i]) and pd.notna(tags[i + 1]) and tags[i] != tags[i + 1]))
               for i in range(len(names))]
    styler = (disp.style
              .apply(lambda r: ["background-color:#5a4a1a" if changed[r.name] else ""] * len(r), axis=1)
              .format({"Migrate Power": fmt_compact_2dp}))
    st.dataframe(styler, hide_index=True, width="stretch")
    st.caption("Alliance wasn't recorded with scans before 2026-11-09, so most older rows show —.")

with tab8:
    st.subheader("📈 Growth")
    from datetime import date as _date
    gdf, g_sweeps = growth_table(_date.today().isoformat())
    if gdf.empty:
        st.info("No scan history in the data source yet — run Sync to Sheets in Migrate Scout "
                "(it now writes a Scan History tab and a UID column).")
        st.stop()

    sweep_txt = ", ".join(f"{a:%b %-d}" + (f"–{b:%-d}" if b != a else "")
                          for a, b, _ in g_sweeps) or "none yet"
    st.caption("Migrate power growth per player. 7d/15d/30d/60d: the value on the cutoff date is "
               "interpolated between the scans either side of it, and the change to the latest "
               "scan is scaled to the full window so players scanned on different days compare "
               "fairly. Blank = scans cover less than half the window. Since Sweep = raw change "
               f"since the player's scan in the last big sweep before their latest one (sweeps: {sweep_txt}). "
               "Click a row for that player's scan history.")

    f1 = st.columns([2, 1, 3])
    g_search = f1[0].text_input("Search name or alliance", key="growth_search")
    srv_opts = ["All"] + sorted(gdf["Server"].dropna().astype(int).unique().tolist())
    g_server = f1[1].selectbox("Server", srv_opts, key="growth_server")
    al_src = gdf if g_server == "All" else gdf[gdf["Server"] == g_server]
    al_key = "Alliance ID" if al_src["Alliance ID"].notna().any() else "Tag"
    al_groups = (al_src.dropna(subset=[al_key])
                 .groupby(al_key)
                 .agg(Tag=("Tag", "first"), Alliance=("Alliance", "first"),
                      Server=("Server", "first"), n=("UID", "size"))
                 .sort_values(["Server", "n"], ascending=[True, False]))
    al_labels = {f"[{r.Tag}] {r.Alliance} ({r.Server})": k for k, r in al_groups.iterrows()}
    g_alliance = f1[2].selectbox("Alliance", ["All"] + list(al_labels), key="growth_alliance")

    f2 = st.columns([1, 1, 1, 1, 1, 1])
    g_pmin = f2[0].text_input("Power min", placeholder="e.g. 300M", key="growth_pmin")
    g_pmax = f2[1].text_input("Power max", key="growth_pmax")
    g_mmin = f2[2].text_input("Migrate min", placeholder="e.g. 160M", key="growth_mmin")
    g_mmax = f2[3].text_input("Migrate max", key="growth_mmax")
    g_pct = f2[4].toggle("Show %", key="growth_pct")
    g_hasdata = f2[5].toggle("Has growth data", value=True, key="growth_hasdata")

    view = gdf
    if g_search.strip():
        q = g_search.strip().lower()
        view = view[view["Name"].astype(str).str.lower().str.contains(q, regex=False)
                    | view["Alliance"].astype(str).str.lower().str.contains(q, regex=False)
                    | view["Tag"].astype(str).str.lower().str.contains(q, regex=False)]
    if g_server != "All":
        view = view[view["Server"] == g_server]
    if g_alliance != "All":
        view = view[view[al_key] == al_labels[g_alliance]]
    for txt, col, op in ((g_pmin, "Power", "ge"), (g_pmax, "Power", "le"),
                         (g_mmin, "Migrate Power", "ge"), (g_mmax, "Migrate Power", "le")):
        v = _parse_power_text(txt)
        if v is not None:
            view = view[getattr(pd.to_numeric(view[col], errors="coerce"), op)(v)]
    growth_cols = [f"{n}d" for n in GROWTH_WINDOWS] + ["Since Sweep"]
    if g_hasdata:
        view = view[view[growth_cols].notna().any(axis=1)]

    view = view.reset_index(drop=True)
    sfx = " %" if g_pct else ""
    out = pd.DataFrame({
        "Name": view["Name"], "Alliance": [f"[{t}] {a}" if t else a for t, a in
                                           zip(view["Tag"], view["Alliance"])],
        "Server": view["Server"],
        "Power": pd.to_numeric(view["Power"], errors="coerce") / 1e6,
        "Migrate Power": pd.to_numeric(view["Migrate Power"], errors="coerce") / 1e6,
        "Last Scan": pd.to_datetime(view["Last Scan"]),
        **{c: view[c + sfx] if g_pct else view[c] / 1e6 for c in growth_cols},
        "Sweep": pd.to_datetime(view["Sweep"]),
    }).reset_index(drop=True)
    uids = view["UID"].tolist()
    names = view["Name"].tolist()
    out = out.sort_values("30d", ascending=False, na_position="last")
    order = out.index.tolist()
    out = out.reset_index(drop=True)

    g_fmt = "%+.1f%%" if g_pct else "%+.2fM"
    event = st.dataframe(
        out, hide_index=True, width="stretch", height=620,
        on_select="rerun", selection_mode="single-row", key="growth_table",
        column_config={
            "Server": st.column_config.NumberColumn(format="%d"),
            "Power": st.column_config.NumberColumn(format="%.2fM"),
            "Migrate Power": st.column_config.NumberColumn(format="%.2fM"),
            "Last Scan": st.column_config.DateColumn(format="YYYY-MM-DD"),
            "Sweep": st.column_config.DateColumn(format="MMM D"),
            **{c: st.column_config.NumberColumn(c, format=g_fmt) for c in growth_cols},
        })
    st.caption(f"{len(out):,} players · click a column header to sort")

    sel = event.selection.rows if event and event.selection else []
    if sel:
        i = order[sel[0]]
        uid = uids[i]
        # Open once per new selection; closing the dialog doesn't reopen it on the
        # next rerun (filter change etc.) — pick another row, or re-select this one.
        if st.session_state.get("growth_pop_uid") != uid:
            st.session_state["growth_pop_uid"] = uid
            growth_history_dialog(uid, names[i])
    else:
        st.session_state["growth_pop_uid"] = None
