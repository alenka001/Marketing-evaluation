"""
Swedemount Funnel Autopilot
===========================

Streamlit dashboard that sorts every article automatically into the
evergreen funnel campaigns (TOP / MEDIUM / LOW per country cluster).

Upload:
  1. One or more ZMS SKU Reports (country split, weekly)   -> performance
  2. One or more Zalando stock / offer files (per country)  -> stock, sizes, brand, status, visibility
  3. (optional) The assignment file from your previous run  -> shows what to add / remove in zDirect

Everything else is rules you set once in the sidebar and the cluster table.
The script then decides, per cluster and article, which campaign the article
belongs in, or why it is excluded, and exports ready-to-upload SKU lists.

Run:  streamlit run swedemount_funnel_autopilot.py
Needs: pip install streamlit pandas numpy plotly openpyxl
"""

import io
import os
import re
import zipfile

import numpy as np
import pandas as pd

try:
    import streamlit as st
except ImportError:  # allows importing the engine without streamlit (tests)
    st = None

try:
    import plotly.express as px
except ImportError:
    px = None


# =============================================================================
# 1. DEFAULT SETTINGS  (everything here can be changed in the app)
# =============================================================================

TIERS = ["TOP", "MEDIUM", "LOW"]

# One row per cluster. Countries, brands and genders are comma-separated.
# Brands / genders = "ALL" means no restriction.
DEFAULT_CLUSTERS = pd.DataFrame(
    [
        # cluster name,                  countries,                 brands,        genders, tiers,               active
        ["C1 ES, PT",                     "ES, PT",                  "ALL",         "ALL",   "TOP, MEDIUM, LOW",  True],
        ["C1b IT, FR Swedemount Women",   "IT, FR",                  "Swedemount",  "Women", "TOP, MEDIUM",       True],
        ["C2 DE, NL, BE",                 "DE, NL, BE",              "ALL",         "ALL",   "TOP, MEDIUM, LOW",  True],
        ["C3 AT, FI, PL, CZ, DK, LU",     "AT, FI, PL, CZ, DK, LU",  "ALL",         "ALL",   "TOP, MEDIUM, LOW",  True],
        ["C4 East & Baltics",             "EE, LT, LV, SI, SK, HU",  "ALL",         "ALL",   "TOP, MEDIUM",       True],
        ["CH",                            "CH",                      "ALL",         "ALL",   "TOP, MEDIUM, LOW",  True],
        ["SE",                            "SE",                      "ALL",         "ALL",   "TOP, MEDIUM, LOW",  True],
        ["NO",                            "NO",                      "ALL",         "ALL",   "TOP, MEDIUM",       True],
        ["Low performers HR, RO",         "HR, RO",                  "ALL",         "ALL",   "TOP",               False],
    ],
    columns=["Cluster", "Countries", "Brands", "Genders", "Tiers", "Active"],
)

DEFAULT_RULES = {
    "top_roas": 12.0,        # ROAS needed for TOP
    "top_stock": 100,        # units in stock needed for TOP
    "top_sar": 0.80,         # share of sizes in stock needed for TOP
    "med_roas": 6.0,         # ROAS needed for MEDIUM
    "med_stock": 40,
    "min_stock": 10,         # below this: excluded (would sell out)
    "min_sar": 0.70,         # below this: excluded (patchy sizes)
    "min_clicks": 40,        # fewer clicks than this = too little data to judge
    "kill_spend": 50.0,      # spent at least this much ...
    "kill_roas": 3.0,        # ... with ROAS below this = excluded as poor performer
    "untested_tier": "LOW",  # where articles with too little data go
    "use_global_fallback": True,  # judge an article on all countries if the cluster has too little data
}

DEFAULT_EXCLUDED_CATEGORIES = ["Beachwear", "Equipment & Accessories", "Tops", "Trousers"]
DEFAULT_EXCLUDED_GENDERS = ["Unisex"]
DEFAULT_EXCLUDED_CAMPAIGN_PATTERN = "Branding"  # performance from these campaigns is ignored

COUNTRY_ALIASES = {"LUX": "LU", "UK": "GB"}


# =============================================================================
# 2. HELPERS: reading and cleaning files
# =============================================================================

def clean_numeric(series: pd.Series) -> pd.Series:
    """Turn '1.234,56' / '11,05' / '2049,00' / '' into floats."""
    s = series.astype(str).str.strip()
    s = s.str.replace(r"[^\d,.\-]", "", regex=True)
    both = s.str.contains(",") & s.str.contains(r"\.")
    s = s.where(~both, s.str.replace(".", "", regex=False))
    s = s.str.replace(",", ".", regex=False)
    return pd.to_numeric(s, errors="coerce").fillna(0.0)


def read_any_csv(file) -> pd.DataFrame:
    """Read a CSV upload (or path) with ; or , separator and utf-8 / latin-1 encoding."""
    raw = file.read() if hasattr(file, "read") else open(file, "rb").read()
    if hasattr(file, "seek"):
        file.seek(0)
    for enc in ("utf-8-sig", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first_line = text.split("\n", 1)[0]
    sep = ";" if first_line.count(";") >= first_line.count(",") else ","
    return pd.read_csv(io.StringIO(text), sep=sep, dtype=str, low_memory=False)


def find_col(df: pd.DataFrame, *candidates, required=True):
    """Find a column by exact name first, then by 'contains' (case-insensitive)."""
    lower = {c.lower().strip(): c for c in df.columns}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    for cand in candidates:
        for lc, orig in lower.items():
            if cand.lower() in lc:
                return orig
    if required:
        raise KeyError(f"Could not find any of {candidates} in columns: {list(df.columns)}")
    return None


def norm_sku(val) -> str:
    """Config SKU like '00F11N001-Q11' (13 chars). Size SKUs are cut back to the config."""
    s = str(val).strip().upper()
    if s in ("", "NAN", "NONE", "-"):
        return ""
    m = re.match(r"^([A-Z0-9]{9}-[A-Z0-9]{3})", s)
    return m.group(1) if m else s


def norm_country(val) -> str:
    c = str(val).strip().upper()
    return COUNTRY_ALIASES.get(c, c)


def map_gender(val) -> str:
    g = str(val).strip().lower()
    if any(k in g for k in ("kinder", "kids", "mädchen", "maedchen", "jungen", "girls", "boys")):
        return "Kids"
    if "unisex" in g:
        return "Unisex"
    if "damen" in g or g in ("women", "female", "dam"):
        return "Women"
    if "herren" in g or g in ("men", "male", "herr"):
        return "Men"
    return "Undefined"


def split_list(text) -> list:
    if text is None or (isinstance(text, float) and np.isnan(text)):
        return []
    return [p.strip() for p in str(text).split(",") if p.strip()]


# =============================================================================
# 3. LOADERS
# =============================================================================

def load_sku_reports(files) -> pd.DataFrame:
    """Combine one or more ZMS SKU reports into one clean table."""
    frames = []
    for f in files:
        df = read_any_csv(f)
        out = pd.DataFrame({
            "Year": clean_numeric(df[find_col(df, "Year")]).astype(int) if find_col(df, "Year", required=False) else 0,
            "Week": clean_numeric(df[find_col(df, "Week")]).astype(int),
            "Category": df[find_col(df, "Category")].fillna("Unknown").str.strip(),
            "GenderRaw": df[find_col(df, "Gender")].fillna(""),
            "Campaign": df[find_col(df, "ZMS Campaign", "Campaign")].fillna("").str.strip(),
            "SKU": df[find_col(df, "Config SKU", "configsku", "sku")].map(norm_sku),
            "Country": df[find_col(df, "ZMS Target Country", "Target Country", "Country")].map(norm_country),
            "Spend": clean_numeric(df[find_col(df, "Budget spent", "spent")]),
            "Impressions": clean_numeric(df[find_col(df, "Viewable ad impressions", "impressions")]),
            "Clicks": clean_numeric(df[find_col(df, "Clicks")]),
            "PDP": clean_numeric(df[find_col(df, "PDP views", required=False)]) if find_col(df, "PDP views", required=False) else 0.0,
            "Items": clean_numeric(df[find_col(df, "Items sold", "sold")]),
            "GMV": clean_numeric(df[find_col(df, "GMV")]),
        })
        frames.append(out)
    perf = pd.concat(frames, ignore_index=True)
    perf = perf[perf["SKU"] != ""]
    # The same week can be in two uploaded reports: keep one copy of each row.
    perf = perf.drop_duplicates()
    perf["YearWeek"] = perf["Year"] * 100 + perf["Week"]
    return perf


def load_stock_files(files) -> pd.DataFrame:
    """Size-level stock/offer files -> one row per (article, country)."""
    frames = []
    for f in files:
        df = read_any_csv(f)
        cfg_col = find_col(df, "zalando_article_variant")
        size_col = find_col(df, "zalando_variant_size", "partner_variant_size", required=False)
        zfs = find_col(df, "sellable_zfs_stock", "zfs", required=False)
        pf = find_col(df, "sellable_pf_stock", required=False)
        out = pd.DataFrame({
            "SKU": df[cfg_col].map(norm_sku),
            "Size": df[size_col].astype(str) if size_col else df.index.astype(str),
            "Country": df[find_col(df, "country")].map(norm_country),
            "Name": df[find_col(df, "article_name", required=False)] if find_col(df, "article_name", required=False) else "",
            "Brand": df[find_col(df, "brand")].fillna("Unknown").str.strip(),
            "Season": df[find_col(df, "season", required=False)].fillna("") if find_col(df, "season", required=False) else "",
            "Status": df[find_col(df, "status_cluster", required=False)].fillna("") if find_col(df, "status_cluster", required=False) else "",
            "Units": (clean_numeric(df[zfs]) if zfs else 0) + (clean_numeric(df[pf]) if pf else 0),
            "RegPrice": clean_numeric(df[find_col(df, "regular_price")]) if find_col(df, "regular_price", required=False) else 0.0,
            "DiscPrice": clean_numeric(df[find_col(df, "discounted_price")]) if find_col(df, "discounted_price", required=False) else 0.0,
        })
        frames.append(out)
    raw = pd.concat(frames, ignore_index=True)
    raw = raw[(raw["SKU"] != "") & (raw["Country"].str.len() == 2)]
    raw = raw.drop_duplicates(subset=["SKU", "Size", "Country"], keep="last")
    raw["InStock"] = raw["Units"] > 0

    g = raw.groupby(["SKU", "Country"])
    stock = pd.DataFrame({
        "Name": g["Name"].first(),
        "Brand": g["Brand"].first(),
        "Season": g["Season"].first(),
        "Units": g["Units"].sum(),
        "Sizes": g["Size"].nunique(),
        "SizesInStock": g["InStock"].sum(),
        "Live": g["Status"].apply(lambda s: (s.str.lower() == "live").any()),
        "Discounted": g["DiscPrice"].max() > 0,
    }).reset_index()
    stock["SAR"] = np.where(stock["Sizes"] > 0, stock["SizesInStock"] / stock["Sizes"], 0.0)
    return stock


# =============================================================================
# 4. THE SORTING ENGINE
# =============================================================================

def article_master(perf: pd.DataFrame, stock: pd.DataFrame) -> pd.DataFrame:
    """One row per article: brand, name, season (stock file), gender and category (SKU report)."""
    attrs = stock.groupby("SKU").agg(Name=("Name", "first"), Brand=("Brand", "first"), Season=("Season", "first"))
    if not perf.empty:
        gender = perf.groupby("SKU")["GenderRaw"].agg(lambda s: s.mode().iat[0] if not s.mode().empty else "").map(map_gender)
        category = perf.groupby("SKU")["Category"].agg(lambda s: s.mode().iat[0] if not s.mode().empty else "Unknown")
        attrs = attrs.join(gender.rename("Gender"), how="left").join(category.rename("Category"), how="left")
    attrs["Gender"] = attrs["Gender"].fillna("Undefined") if "Gender" in attrs else "Undefined"
    attrs["Category"] = attrs["Category"].fillna("Unknown (never advertised)") if "Category" in attrs else "Unknown (never advertised)"
    return attrs.reset_index()


def cluster_stock(stock: pd.DataFrame, countries: list) -> pd.DataFrame:
    """Stock view for a cluster. Uses the cluster's own countries if the stock file has them,
    otherwise the best available country file as a proxy (ZFS stock is shared across markets)."""
    sub = stock[stock["Country"].isin(countries)]
    proxy = False
    if sub.empty:
        proxy = True
        # Use the country file that covers most articles (usually DE)
        best = stock["Country"].value_counts().idxmax() if not stock.empty else None
        sub = stock[stock["Country"] == best]
    agg = sub.groupby("SKU").agg(
        Units=("Units", "max"),
        SAR=("SAR", "mean"),
        Live=("Live", "max"),
        Discounted=("Discounted", "max"),
    ).reset_index()
    agg["StockProxy"] = proxy
    return agg


def performance(perf: pd.DataFrame, countries=None) -> pd.DataFrame:
    sub = perf if countries is None else perf[perf["Country"].isin(countries)]
    agg = sub.groupby("SKU")[["Spend", "GMV", "Clicks", "Items", "Impressions"]].sum()
    agg["ROAS"] = np.where(agg["Spend"] > 0, agg["GMV"] / agg["Spend"], 0.0)
    return agg.reset_index()


def assign_articles(perf, stock, clusters, rules, excl_categories, excl_genders, seasons=None):
    """Returns (assignments, exclusions). Each article appears at most once per cluster.

    Spend / GMV / Clicks / ROAS are always the cluster's own numbers.
    'ROAS used' / 'Clicks used' are what the tier decision was based on
    (Basis = cluster, all countries, or untested)."""
    master = article_master(perf, stock)
    perf_global = performance(perf).set_index("SKU")
    assignments, exclusions = [], []

    for _, cl in clusters[clusters["Active"]].iterrows():
        name = cl["Cluster"]
        countries = [norm_country(c) for c in split_list(cl["Countries"])]
        brands = [b.lower() for b in split_list(cl["Brands"])]
        genders = split_list(cl["Genders"])
        tiers_on = [t.upper() for t in split_list(cl["Tiers"])]

        stk = cluster_stock(stock, countries)
        base = stk.merge(master, on="SKU", how="left")
        pc = performance(perf, countries).set_index("SKU")
        base = base.join(pc, on="SKU")
        base[["Spend", "GMV", "Clicks", "Items", "Impressions", "ROAS"]] = base[
            ["Spend", "GMV", "Clicks", "Items", "Impressions", "ROAS"]].fillna(0.0)

        # Scope: brands and genders this cluster is meant to carry.
        in_scope = pd.Series(True, index=base.index)
        if brands and "all" not in brands:
            in_scope &= base["Brand"].str.lower().isin(brands)
        if genders and "ALL" not in [g.upper() for g in genders]:
            in_scope &= base["Gender"].isin(genders)
        base = base[in_scope].copy()

        for _, a in base.iterrows():
            rec = {
                "Cluster": name, "SKU": a["SKU"], "Name": a["Name"], "Brand": a["Brand"],
                "Gender": a["Gender"], "Category": a["Category"], "Season": a["Season"],
                "Units": int(a["Units"]), "SAR": round(float(a["SAR"]), 2),
                "Spend": round(float(a["Spend"]), 2), "GMV": round(float(a["GMV"]), 2),
                "Clicks": int(a["Clicks"]), "ROAS": round(float(a["ROAS"]), 2),
                "Basis": "cluster", "StockProxy": bool(a["StockProxy"]),
            }

            # --- Hard exclusions --------------------------------------------------
            reason = None
            if not a["Live"] or a["Units"] <= 0:
                reason = "Not live / out of stock"
            elif seasons is not None and a["Season"] and a["Season"] not in seasons:
                reason = f"Season not selected ({a['Season']})"
            elif a["Category"] in excl_categories:
                reason = f"Excluded category ({a['Category']})"
            elif a["Gender"] in excl_genders:
                reason = f"Excluded gender ({a['Gender']})"
            elif a["Units"] < rules["min_stock"]:
                reason = f"Low stock ({int(a['Units'])} units)"
            elif a["SAR"] < rules["min_sar"]:
                reason = f"Patchy sizes ({a['SAR']:.0%} of sizes in stock)"
            if reason:
                exclusions.append({**rec, "Reason": reason})
                continue

            # --- Which numbers do we judge on? -------------------------------------
            spend, roas, clicks = a["Spend"], a["ROAS"], a["Clicks"]
            if clicks < rules["min_clicks"] and rules["use_global_fallback"] and a["SKU"] in perf_global.index:
                g = perf_global.loc[a["SKU"]]
                if g["Clicks"] >= rules["min_clicks"]:
                    spend, roas, clicks = g["Spend"], g["ROAS"], g["Clicks"]
                    rec["Basis"] = "all countries"
            rec["ROAS used"] = round(float(roas), 2)
            rec["Clicks used"] = int(clicks)

            # --- Tiering -----------------------------------------------------------
            if clicks < rules["min_clicks"]:
                tier, why = rules["untested_tier"], "Too little data yet"
                rec["Basis"] = "untested"
            elif spend >= rules["kill_spend"] and roas < rules["kill_roas"]:
                exclusions.append({**rec, "Reason": f"Poor performer (ROAS {roas:.1f} on €{spend:,.0f})"})
                continue
            elif roas >= rules["top_roas"] and a["Units"] >= rules["top_stock"] and a["SAR"] >= rules["top_sar"]:
                tier, why = "TOP", f"ROAS {roas:.1f}, {int(a['Units'])} units, {a['SAR']:.0%} sizes"
            elif roas >= rules["med_roas"] and a["Units"] >= rules["med_stock"]:
                tier, why = "MEDIUM", f"ROAS {roas:.1f}"
            else:
                tier, why = "LOW", f"ROAS {roas:.1f}"

            if tier not in tiers_on:
                exclusions.append({**rec, "Reason": f"{tier} tier not active in this cluster"})
                continue

            assignments.append({**rec, "Tier": tier, "Campaign": f"{tier} {name}", "Why": why})

    cols_a = ["Campaign", "Cluster", "Tier", "SKU", "Name", "Brand", "Gender", "Category", "Season",
              "Units", "SAR", "Spend", "GMV", "Clicks", "ROAS", "Basis", "ROAS used", "Clicks used",
              "StockProxy", "Why"]
    cols_e = ["Cluster", "SKU", "Name", "Brand", "Gender", "Category", "Season", "Units", "SAR",
              "Spend", "GMV", "Clicks", "ROAS", "Basis", "ROAS used", "Clicks used", "StockProxy", "Reason"]
    a_df = pd.DataFrame(assignments, columns=cols_a)
    e_df = pd.DataFrame(exclusions, columns=cols_e)
    if not a_df.empty:
        a_df["TierOrder"] = a_df["Tier"].map({t: i for i, t in enumerate(TIERS)})
        a_df = a_df.sort_values(["Cluster", "TierOrder", "ROAS used"], ascending=[True, True, False]).drop(columns="TierOrder")
    return a_df.reset_index(drop=True), e_df.reset_index(drop=True)


def diff_with_previous(current: pd.DataFrame, previous: pd.DataFrame) -> pd.DataFrame:
    """What changed per campaign since the last run: Add / Remove / Moved."""
    cur = current[["Campaign", "Cluster", "SKU", "Name"]].copy()
    prev = previous.copy()
    prev.columns = [c.strip() for c in prev.columns]
    prev = prev[["Campaign", "Cluster", "SKU"]].copy()
    prev["SKU"] = prev["SKU"].map(norm_sku)
    m = cur.merge(prev, on=["Cluster", "SKU"], how="outer", suffixes=("", "_prev"), indicator=True)
    rows = []
    for _, r in m.iterrows():
        if r["_merge"] == "left_only":
            rows.append({"Action": "ADD", "Campaign": r["Campaign"], "SKU": r["SKU"], "Name": r["Name"], "From": ""})
        elif r["_merge"] == "right_only":
            rows.append({"Action": "REMOVE", "Campaign": r["Campaign_prev"], "SKU": r["SKU"], "Name": "", "From": ""})
        elif r["Campaign"] != r["Campaign_prev"]:
            rows.append({"Action": "REMOVE", "Campaign": r["Campaign_prev"], "SKU": r["SKU"], "Name": r["Name"], "From": ""})
            rows.append({"Action": "ADD", "Campaign": r["Campaign"], "SKU": r["SKU"], "Name": r["Name"], "From": r["Campaign_prev"]})
    return pd.DataFrame(rows, columns=["Action", "Campaign", "SKU", "Name", "From"]).sort_values(["Campaign", "Action"])


def build_exports(assign: pd.DataFrame, excl: pd.DataFrame, diff: pd.DataFrame = None):
    """ZIP with one SKU list per campaign + an Excel workbook with everything."""
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for camp, g in assign.groupby("Campaign"):
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", camp).strip("_")
            z.writestr(f"{safe}.csv", "\n".join(g["SKU"].tolist()) + "\n")
        z.writestr("_assignments.csv", assign.to_csv(index=False))
        z.writestr("_exclusions.csv", excl.to_csv(index=False))
        if diff is not None and not diff.empty:
            z.writestr("_changes_vs_previous.csv", diff.to_csv(index=False))

    xbuf = io.BytesIO()
    with pd.ExcelWriter(xbuf, engine="openpyxl") as xw:
        summary = assign.groupby(["Cluster", "Tier", "Campaign"]).agg(
            Articles=("SKU", "count"), Units=("Units", "sum"), Spend=("Spend", "sum"), GMV=("GMV", "sum")).reset_index()
        summary["ROAS"] = np.where(summary["Spend"] > 0, summary["GMV"] / summary["Spend"], 0).round(1)
        summary.to_excel(xw, sheet_name="Summary", index=False)
        wide = {c: g["SKU"].tolist() for c, g in assign.groupby("Campaign")}
        pd.DataFrame({k: pd.Series(v) for k, v in wide.items()}).to_excel(xw, sheet_name="SKU lists", index=False)
        assign.to_excel(xw, sheet_name="Assignments", index=False)
        excl.to_excel(xw, sheet_name="Exclusions", index=False)
        if diff is not None and not diff.empty:
            diff.to_excel(xw, sheet_name="Changes", index=False)
    return zbuf.getvalue(), xbuf.getvalue()


def visibility_issues(files) -> pd.DataFrame:
    """Low-visibility variants per market from stock/offer or visibility files."""
    frames = []
    for f in files:
        df = read_any_csv(f)
        vis = find_col(df, "visibility", required=False)
        if vis is None:
            continue
        reason = find_col(df, "low_visibility_reason", required=False)
        low = df[df[vis].fillna("").str.lower().str.contains("low_visibility")]
        frames.append(pd.DataFrame({
            "Variant": low[find_col(df, "zalando_article_variant", "partner_article_variant")].astype(str).str.upper(),
            "SKU": low[find_col(df, "zalando_article_variant", "partner_article_variant")].map(norm_sku),
            "Name": low[find_col(df, "article_name")] if find_col(df, "article_name", required=False) else "",
            "Country": low[find_col(df, "country")].map(norm_country),
            "Reason": low[reason].fillna("") if reason else "",
        }))
    if not frames:
        return pd.DataFrame(columns=["Variant", "SKU", "Name", "Markets", "Reason"])
    v = pd.concat(frames)
    return v.groupby(["Variant", "SKU"]).agg(
        Name=("Name", "first"),
        Markets=("Country", lambda s: ", ".join(sorted(set(s)))),
        Reason=("Reason", lambda s: " | ".join(sorted(set(x for x in s if x)))),
    ).reset_index()


# =============================================================================
# 5. THE APP
# =============================================================================

def main():
    st.set_page_config(page_title="Swedemount Funnel Autopilot", layout="wide")
    st.title("Swedemount Funnel Autopilot")
    st.caption("Upload the SKU report and stock file. Every article is sorted into TOP / MEDIUM / LOW per cluster, "
               "or excluded with a reason. Download the lists and upload them in zDirect.")

    # ---------------- Uploads ----------------
    with st.sidebar:
        st.header("1. Files")
        sku_files = st.file_uploader("ZMS SKU Report(s), country split", type="csv", accept_multiple_files=True)
        stock_files = st.file_uploader("Stock / offer file(s), one per country", type="csv", accept_multiple_files=True)
        prev_file = st.file_uploader("Optional: _assignments.csv from your last run", type="csv")

    if not sku_files or not stock_files:
        st.info("Upload at least one SKU report and one stock file in the sidebar to start.")
        st.stop()

    @st.cache_data(show_spinner="Reading SKU reports …")
    def _perf(blobs):
        return load_sku_reports([io.BytesIO(b) for b in blobs])

    @st.cache_data(show_spinner="Reading stock files …")
    def _stock(blobs):
        return load_stock_files([io.BytesIO(b) for b in blobs])

    perf_all = _perf(tuple(f.getvalue() for f in sku_files))
    stock = _stock(tuple(f.getvalue() for f in stock_files))

    # ---------------- Rules ----------------
    with st.sidebar:
        st.header("2. Period")
        weeks = sorted(perf_all["YearWeek"].unique())
        label = lambda yw: f"{yw // 100} W{yw % 100:02d}"
        default_weeks = weeks[-4:]
        sel_weeks = st.multiselect("Judge articles on these weeks", weeks, default=default_weeks, format_func=label)
        excl_pattern = st.text_input("Ignore campaigns containing (regex)", DEFAULT_EXCLUDED_CAMPAIGN_PATTERN,
                                     help="E.g. 'Branding|Cyber' to judge only on evergreen performance.")

        st.header("3. Tier rules")
        r = dict(DEFAULT_RULES)
        c1, c2 = st.columns(2)
        r["top_roas"] = c1.number_input("TOP min ROAS", value=r["top_roas"], step=0.5)
        r["top_stock"] = c2.number_input("TOP min units", value=r["top_stock"], step=10)
        r["top_sar"] = st.slider("TOP min share of sizes in stock", 0.0, 1.0, r["top_sar"], 0.05)
        c1, c2 = st.columns(2)
        r["med_roas"] = c1.number_input("MEDIUM min ROAS", value=r["med_roas"], step=0.5)
        r["med_stock"] = c2.number_input("MEDIUM min units", value=r["med_stock"], step=10)

        st.header("4. Exclusions")
        c1, c2 = st.columns(2)
        r["min_stock"] = c1.number_input("Min units (all tiers)", value=r["min_stock"], step=5)
        r["min_sar"] = c2.slider("Min share of sizes", 0.0, 1.0, r["min_sar"], 0.05)
        c1, c2 = st.columns(2)
        r["kill_spend"] = c1.number_input("Poor performer: spend ≥ €", value=r["kill_spend"], step=10.0)
        r["kill_roas"] = c2.number_input("… and ROAS <", value=r["kill_roas"], step=0.5)
        r["min_clicks"] = st.number_input("Min clicks before judging", value=r["min_clicks"], step=10)
        r["untested_tier"] = st.selectbox("Articles with too little data go to", TIERS, index=TIERS.index("LOW"))
        r["use_global_fallback"] = st.checkbox("If a cluster has too little data, judge on all countries", value=True)

        all_cats = sorted(perf_all["Category"].dropna().unique())
        excl_cats = st.multiselect("Exclude categories", all_cats,
                                   default=[c for c in DEFAULT_EXCLUDED_CATEGORIES if c in all_cats])
        excl_genders = st.multiselect("Exclude genders", ["Women", "Men", "Kids", "Unisex", "Undefined"],
                                      default=DEFAULT_EXCLUDED_GENDERS)
        all_seasons = sorted(s for s in stock["Season"].dropna().unique() if s)
        sel_seasons = st.multiselect("Seasons to include", all_seasons, default=all_seasons)

    # ---------------- Cluster table ----------------
    st.subheader("Clusters")
    st.caption("Edit countries, brands, genders and which tiers run per cluster. Comma-separated. "
               "'ALL' = no restriction. Untick Active to switch a cluster off.")
    clusters = st.data_editor(DEFAULT_CLUSTERS, num_rows="dynamic", key="clusters")

    # ---------------- Run engine ----------------
    perf = perf_all[perf_all["YearWeek"].isin(sel_weeks)]
    if excl_pattern.strip():
        perf = perf[~perf["Campaign"].str.contains(excl_pattern, case=False, regex=True, na=False)]

    assign, excl = assign_articles(perf, stock, clusters, r, excl_cats, excl_genders, seasons=set(sel_seasons))

    diff = None
    if prev_file is not None:
        diff = diff_with_previous(assign, read_any_csv(prev_file))

    zip_bytes, xlsx_bytes = build_exports(assign, excl, diff)

    # ---------------- KPIs + downloads ----------------
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Campaigns", assign["Campaign"].nunique())
    k2.metric("Article placements", len(assign))
    k3.metric("Excluded placements", len(excl))
    roas = assign["GMV"].sum() / assign["Spend"].sum() if assign["Spend"].sum() else 0
    k4.metric("ROAS of placed articles", f"{roas:.1f}")
    d1, d2 = st.columns(2)
    d1.download_button("Download all SKU lists (ZIP)", zip_bytes, "funnel_campaigns.zip")
    d2.download_button("Download overview (Excel)", xlsx_bytes, "funnel_campaigns.xlsx")

    tab_c, tab_x, tab_d, tab_s, tab_l, tab_v = st.tabs(
        ["Campaigns", "Excluded", "Changes vs last run", "Sync status", "Countries & clusters", "Visibility"])

    # Campaigns
    with tab_c:
        if assign.empty:
            st.warning("No articles qualify with the current rules.")
        for cluster in assign["Cluster"].unique():
            sub = assign[assign["Cluster"] == cluster]
            with st.expander(f"{cluster} · {len(sub)} articles", expanded=False):
                cols = st.columns(3)
                for i, tier in enumerate(TIERS):
                    t = sub[sub["Tier"] == tier]
                    with cols[i]:
                        st.markdown(f"**{tier}** · {len(t)} articles")
                        if t.empty:
                            st.caption("None / tier not active")
                            continue
                        st.text_area("SKUs", ",".join(t["SKU"]), height=120,
                                     key=f"ta_{cluster}_{tier}", label_visibility="collapsed")
                        st.download_button("CSV", "\n".join(t["SKU"]) + "\n",
                                           f"{tier}_{cluster}.csv".replace(" ", "_").replace(",", ""),
                                           key=f"dl_{cluster}_{tier}")
                st.dataframe(sub.drop(columns=["Cluster"]), hide_index=True)

    # Exclusions
    with tab_x:
        if excl.empty:
            st.success("Nothing excluded.")
        else:
            excl["ReasonType"] = excl["Reason"].str.replace(r"\s*\(.*\)$", "", regex=True)
            st.dataframe(excl.groupby(["ReasonType"]).size().rename("Placements").reset_index()
                         .sort_values("Placements", ascending=False), hide_index=True)
            pick = st.multiselect("Filter on reason", sorted(excl["ReasonType"].unique()))
            show = excl if not pick else excl[excl["ReasonType"].isin(pick)]
            st.dataframe(show.drop(columns=["ReasonType"]), hide_index=True)

    # Changes
    with tab_d:
        if diff is None:
            st.info("Upload the _assignments.csv from your previous run (inside the ZIP) to see what to add and remove.")
        elif diff.empty:
            st.success("No changes since the last run.")
        else:
            a, b = st.columns(2)
            a.metric("To add", int((diff["Action"] == "ADD").sum()))
            b.metric("To remove", int((diff["Action"] == "REMOVE").sum()))
            st.dataframe(diff, hide_index=True)

    # Sync status
    with tab_s:
        latest = perf_all["YearWeek"].max()
        live_last = perf_all[(perf_all["YearWeek"] == latest) & (perf_all["Spend"] > 0)]
        spent_now = set(live_last["SKU"])
        placed = set(assign["SKU"])
        stop = excl[excl["SKU"].isin(spent_now - placed)].drop_duplicates("SKU")
        st.markdown(f"**Spending in {label(latest)} but excluded everywhere now** · {len(stop)} articles")
        st.dataframe(stop[["SKU", "Name", "Brand", "Units", "SAR", "Reason"]], hide_index=True)
        dupl = live_last.groupby("SKU")["Campaign"].nunique()
        dupl = dupl[dupl > 1]
        st.markdown(f"**Articles in more than one campaign in {label(latest)}** · {len(dupl)}")
        st.dataframe(live_last[live_last["SKU"].isin(dupl.index)]
                     .groupby(["SKU", "Campaign"])[["Spend", "GMV"]].sum().reset_index(),
                     hide_index=True)

    # Countries & clusters
    with tab_l:
        cmap = {}
        for _, cl in clusters[clusters["Active"]].iterrows():
            for c in split_list(cl["Countries"]):
                cmap.setdefault(norm_country(c), cl["Cluster"])
        p = perf_all.copy()
        p["Cluster"] = p["Country"].map(cmap).fillna("Not in an active cluster")
        wk = p.groupby(["Cluster", "Country", "YearWeek"])[["Spend", "Clicks", "Impressions", "GMV"]].sum().reset_index()
        wk["ROAS"] = np.where(wk["Spend"] > 0, wk["GMV"] / wk["Spend"], 0).round(1)
        wk["CPC"] = np.where(wk["Clicks"] > 0, wk["Spend"] / wk["Clicks"], 0).round(2)
        wk["Week"] = wk["YearWeek"].map(label)
        metric = st.selectbox("Metric", ["ROAS", "Spend", "GMV", "CPC", "Clicks"])
        if px is not None:
            fig = px.bar(wk[wk["YearWeek"].isin(weeks[-4:])], x="Country", y=metric, color="Week", barmode="group",
                         hover_data=["Cluster"])
            st.plotly_chart(fig)
        st.dataframe(wk.drop(columns="YearWeek"), hide_index=True)

    # Visibility
    with tab_v:
        st.caption("Uses the visibility columns in the stock/offer files.")
        prev_vis = st.file_uploader("Optional: last week's stock/offer file, to compare", type="csv", key="vis_prev")
        cur = visibility_issues([io.BytesIO(f.getvalue()) for f in stock_files])
        if prev_vis is not None:
            prev = visibility_issues([prev_vis])
            fixed = prev[~prev["Variant"].isin(cur["Variant"])]
            new = cur[~cur["Variant"].isin(prev["Variant"])]
            a, b, c = st.columns(3)
            a.metric("Low visibility now", len(cur))
            b.metric("Fixed since last file", len(fixed))
            c.metric("New problems", len(new))
            st.markdown("**New problems**")
            st.dataframe(new, hide_index=True)
            st.markdown("**Fixed**")
            st.dataframe(fixed, hide_index=True)
        else:
            st.metric("Variants with low visibility", len(cur))
        placed_low = cur[cur["SKU"].isin(set(assign["SKU"]))]
        st.markdown(f"**Placed in a campaign but low visibility** · {len(placed_low)} variants (ads can't fix these)")
        st.dataframe(placed_low, hide_index=True)


if st is not None and os.environ.get("AUTOPILOT_NO_UI") != "1":
    main()
