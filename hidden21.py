"""Market-wide SEC insider purchases and activist filings, with Claude interpretation.

Public SEC records only. Nothing here is non-public information, and a flag is a reason
to read a filing, not a forecast.
"""
import json
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

import feedparser
import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup

import claude_ai
from ny import table

EDGAR = "https://www.sec.gov/cgi-bin/browse-edgar"
ACCESSION = re.compile(r"(\d{10}-\d{2}-\d{6})")
CIK = re.compile(r"/data/(\d+)/")
TITLE = re.compile(r"^(?P<form>.+?) - (?P<name>.+?) \((?P<cik>\d+)\) \((?P<role>[^)]+)\)\s*$")
SENIOR = re.compile(r"\b(CEO|Chief Executive|CFO|Chief Financial|President|Chair)", re.I)


def get(url, email, **kwargs):
    headers = {"User-Agent": "MarketResearchScanner " + email.strip(), "Accept-Encoding": "gzip, deflate"}
    response = requests.get(url, headers=headers, timeout=(5, 20), **kwargs)
    response.raise_for_status()
    return response


def feed_pages(form, email, pages=1):
    """Latest EDGAR filings of one form type, newest first. Each page holds up to 100 entries."""
    out = []
    for page in range(pages):
        params = {"action": "getcurrent", "type": form, "owner": "include", "count": 100, "start": page * 100, "output": "atom"}
        out.append(get(EDGAR, email, params=params).content)
    return out


def entries(content):
    """One record per accession number. A Form 4 appears once per party in the feed."""
    found = {}
    for e in feedparser.parse(content).entries:
        link = e.get("link", "")
        acc, cik = ACCESSION.search(link), CIK.search(link)
        if not acc or not cik: continue
        title = e.get("title", "")
        found.setdefault(acc.group(1), {"accession": acc.group(1), "cik": cik.group(1), "title": title, "updated": e.get("updated", ""), "link": link})
    return list(found.values())


def number(value):
    try: return float(str(value).replace(",", ""))
    except (TypeError, ValueError): return None


def text(node, path):
    found = node.find(path) if node is not None else None
    return (found.text or "").strip() if found is not None and found.text else ""


def parse_form4(raw, accession, url):
    """Open-market-style rows from a Form 4 (full submission text or bare XML)."""
    match = re.search(r"<ownershipDocument>.*?</ownershipDocument>", raw, re.S)
    if not match: return []
    try: root = ET.fromstring(match.group(0))
    except ET.ParseError: return []
    names, roles = [], []
    for owner in root.findall("reportingOwner"):
        names.append(text(owner, "reportingOwnerId/rptOwnerName"))
        rel = owner.find("reportingOwnerRelationship")
        parts = []
        if text(rel, "isDirector") in ("1", "true"): parts.append("Director")
        if text(rel, "isOfficer") in ("1", "true"): parts.append(text(rel, "officerTitle") or "Officer")
        if text(rel, "isTenPercentOwner") in ("1", "true"): parts.append("10% owner")
        roles.append(", ".join(parts) or "Other")
    rows = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        shares = number(text(t, "transactionAmounts/transactionShares/value"))
        price = number(text(t, "transactionAmounts/transactionPricePerShare/value"))
        rows.append({
            "ticker": text(root, "issuer/issuerTradingSymbol").upper(), "company": text(root, "issuer/issuerName"),
            "owner": "; ".join(n for n in names if n), "role": "; ".join(roles),
            "code": text(t, "transactionCoding/transactionCode"),
            "side": text(t, "transactionAmounts/transactionAcquiredDisposedCode/value"),
            "shares": shares, "price": price, "value": shares * price if shares is not None and price is not None else None,
            "holdings_after": number(text(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")),
            "trade_date": text(t, "transactionDate/value")[:10], "accession": accession, "url": url,
        })
    return rows


def collect(email, state, limit=50, pages=2):
    """Read new Form 4 filings from the live feed. Returns (new filings read, failures)."""
    items = []
    for content in feed_pages("4", email, pages): items.extend(entries(content))
    new = [i for i in {i["accession"]: i for i in items}.values() if i["accession"] not in state["seen"]][:limit]
    failures = 0
    for item in new:
        try:
            raw = get(f"https://www.sec.gov/Archives/edgar/data/{int(item['cik'])}/{item['accession']}.txt", email).text
            for row in parse_form4(raw, item["accession"], item["link"]):
                row["filed"] = item["updated"][:10]
                state["rows"].append(row)
            state["seen"].add(item["accession"])
        except Exception:
            failures += 1
        time.sleep(0.12)  # stay well under the SEC's published request-rate limit
    state["rows"] = state["rows"][-6000:]
    return len(new), failures


def buy_signals(rows):
    """Group open-market purchases (code P) by company and explain why each is worth reading."""
    frame = pd.DataFrame(rows)
    cols = ["Ticker", "Company", "Score", "Insiders", "Total bought USD", "Largest buy USD", "Senior role", "Max holding increase %", "Trade dates", "Filed", "Why flagged", "Source"]
    if frame.empty: return pd.DataFrame(columns=cols)
    buys = frame[(frame.code == "P") & (frame.side == "A") & frame.ticker.ne("") & (frame.value > 0)].copy()
    if buys.empty: return pd.DataFrame(columns=cols)
    before = buys.holdings_after - buys.shares
    buys["increase"] = 100 * buys.shares / before.where(before > 0)
    out = []
    for ticker, g in buys.groupby("ticker"):
        owners = g.owner.nunique(); total = g.value.sum(); top = g.sort_values("value", ascending=False).iloc[0]
        senior = bool(g.role.map(lambda r: bool(SENIOR.search(str(r)))).any())
        biggest = g.increase.max()
        reasons, score = [], 0
        if owners >= 2: reasons.append(f"{owners} different insiders bought"); score += 3 + (owners - 2)
        if senior: reasons.append("CEO/CFO/president/chair among buyers"); score += 2
        if total >= 250_000: reasons.append(f"${total:,.0f} bought in total"); score += 2 + (total >= 1_000_000)
        if pd.notna(biggest) and biggest >= 10: reasons.append(f"holdings up {biggest:.0f}% in one purchase"); score += 2
        dates = g.trade_date[g.trade_date.ne("")]
        out.append({"Ticker": ticker, "Company": top.company, "Score": int(score), "Insiders": owners, "Total bought USD": total,
                    "Largest buy USD": float(g.value.max()), "Senior role": senior, "Max holding increase %": biggest,
                    "Trade dates": f"{dates.min()} to {dates.max()}" if len(dates) else "", "Filed": g.filed.max() if "filed" in g else "",
                    "Why flagged": "; ".join(reasons), "Source": top.url})
    return pd.DataFrame(out, columns=cols).sort_values(["Score", "Total bought USD"], ascending=False)


def activist_rows(content):
    """Group a Schedule 13D/13G feed page into one row per filing."""
    grouped = {}
    for e in feedparser.parse(content).entries:
        link = e.get("link", ""); acc = ACCESSION.search(link)
        m = TITLE.match(e.get("title", ""))
        if not acc or not m: continue
        row = grouped.setdefault(acc.group(1), {"Form": m["form"], "Subject company": "", "Filed by": "", "Filed": e.get("updated", "")[:10], "Source": link, "accession": acc.group(1)})
        role = m["role"].lower()
        if role in ("subject", "issuer"): row["Subject company"] = m["name"]
        else: row["Filed by"] = m["name"]
    return pd.DataFrame(list(grouped.values()), columns=["Form", "Subject company", "Filed by", "Filed", "Source", "accession"])


def purpose_text(link, email):
    """Fetch a filing's primary document and return its 'Purpose of Transaction' section if found."""
    soup = BeautifulSoup(get(link, email).content, "html.parser")
    hrefs = [a["href"] for a in soup.select("table.tableFile a[href]") if "/Archives/" in a["href"] and "-index" not in a["href"]]
    if not hrefs: raise ValueError("No primary document found.")
    target = urljoin("https://www.sec.gov", hrefs[0])
    if urlparse(target).hostname != "www.sec.gov": raise ValueError("Unexpected host.")
    body = re.sub(r"\s+", " ", BeautifulSoup(get(target, email).content, "html.parser").get_text(" ", strip=True))
    sections = re.findall(r"Item\s*4\.?\s*Purpose of Transaction(.*?)Item\s*5", body, re.S | re.I)
    return (max(sections, key=len).strip() if sections else body)[:5000], target


def claude_evidence(signals, activists, docs):
    pack = {"insider_purchase_flags": signals.head(12).drop(columns=["Source"]).to_dict("records") if not signals.empty else [],
            "activist_filings": activists.head(10).drop(columns=["Source", "accession"]).to_dict("records") if activists is not None and not activists.empty else [],
            "high_scoring_documents": json.loads(claude_ai.public_docs(docs.nlargest(10, "score"), 10)) if docs is not None and not docs.empty and "score" in docs else []}
    return json.dumps(pack, default=str, ensure_ascii=False)


QUESTION = ("Identify the three least obvious items in this evidence for a medium-term investor. For each: what the record establishes "
            "(facts only), two plausible interpretations, what would weaken the idea, and the specific public record to check next. "
            "Say plainly where evidence is thin. Do not give buy or sell instructions.")


def render(email, docs):
    st.header("Hidden signals")
    st.caption("Market-wide public SEC records that most people never read: insider open-market purchases across every company, and activist (Schedule 13D) filings. "
               "These are public disclosures, not inside information. A flag is a reason to read the filing, not a forecast.")
    if "@" not in email:
        st.info("Enter your contact email under Watchlists and API settings in the sidebar. The SEC requires it for automated requests."); return
    state = st.session_state.setdefault("hidden21", {"seen": set(), "rows": [], "last": 0, "status": "", "activist": None})
    auto = st.checkbox("Re-scan every 10 minutes while this page is open", key="hidden21_auto")
    run = st.button("Scan latest SEC filings now")
    if run or (auto and time.time() - state["last"] >= 600):
        with st.spinner("Reading the latest Form 4 and Schedule 13D filings…"):
            notes = []
            try:
                n, failed = collect(email, state)
                notes.append(f"Read {n} new Form 4 filings ({failed} failed).")
            except Exception as exc: notes.append("Form 4 feed unavailable: " + str(exc)[:120])
            try:
                frames = [activist_rows(c) for c in feed_pages("SCHEDULE 13D", email)]
                state["activist"] = pd.concat(frames, ignore_index=True) if frames else None
            except Exception as exc: notes.append("Schedule 13D feed unavailable: " + str(exc)[:120])
            state["status"] = " ".join(notes); state["last"] = time.time()
    if state["status"]: st.caption(state["status"] + f" Filings read this session: {len(state['seen'])}. The feed shows only the most recent filings, so keep re-scanning or export below.")
    signals = buy_signals(state["rows"])
    activists = state["activist"]
    flagged = signals[signals.Score > 0] if not signals.empty else signals
    st.session_state["hidden_buy_signals"] = {r["Ticker"]: f"{r['Insiders']} insider(s) bought ${r['Total bought USD']:,.0f}; {r['Why flagged']}" for r in flagged.head(6).to_dict("records")} if not flagged.empty else {}
    tab1, tab2, tab3 = st.tabs(["Insider buying", "Activist filings", "Ask Claude"])
    with tab1:
        if signals.empty: st.info("No open-market purchases collected yet. Click Scan latest SEC filings now.")
        else:
            only = st.checkbox("Only flagged companies", value=True)
            view = flagged if only else signals
            table(view, hide_index=True, column_config={"Source": st.column_config.LinkColumn("Filing")})
            pick = st.selectbox("Purchases at", view.Ticker.tolist()) if not view.empty else None
            if pick:
                detail = pd.DataFrame(state["rows"]); detail = detail[(detail.ticker == pick) & (detail.code == "P")]
                table(detail[["owner", "role", "trade_date", "filed", "shares", "price", "value", "holdings_after", "url"]], hide_index=True, column_config={"url": st.column_config.LinkColumn("Filing")})
            st.caption("Open-market purchases are shown because insiders sell for many unrelated reasons, but buy mainly when they expect the stock to rise. That is still not a guarantee. "
                       "Check the filing for planned or routine buying, the size relative to the person's wealth, and whether the price already moved.")
        st.download_button("Export collected filings (JSON)", json.dumps(state["rows"], default=str), "form4-collected.json")
        upload = st.file_uploader("Restore collected filings", type="json", key="hidden21_restore")
        if upload and st.button("Restore filings"):
            try:
                rows = json.loads(upload.getvalue())
                if not isinstance(rows, list): raise ValueError
                state["rows"] = [r for r in rows if isinstance(r, dict)]; state["seen"].update(r.get("accession") for r in state["rows"])
                st.rerun()
            except ValueError: st.warning("That file is not a filings export.")
    with tab2:
        if activists is None or activists.empty: st.info("No Schedule 13D filings collected yet. Click Scan latest SEC filings now.")
        else:
            table(activists.drop(columns="accession"), hide_index=True, column_config={"Source": st.column_config.LinkColumn("Filing index")})
            st.caption("A Schedule 13D means someone holds over 5% and may seek to influence the company. Item 4, the stated purpose, is the part worth reading.")
            pick = st.selectbox("Read the stated purpose for", activists.index.tolist(), format_func=lambda i: f"{activists.loc[i, 'Subject company'] or '?'} — filed by {activists.loc[i, 'Filed by'] or '?'}")
            if st.button("Fetch purpose of transaction"):
                try: st.session_state["hidden21_item4"] = (pick,) + purpose_text(activists.loc[pick, "Source"], email)
                except Exception as exc: st.warning("Could not read the filing: " + str(exc)[:150])
            saved = st.session_state.get("hidden21_item4")
            if saved and saved[0] == pick:
                st.write(saved[1]); st.link_button("Open the document", saved[2])
    with tab3:
        if signals.empty and (activists is None or activists.empty): st.info("Scan filings first so Claude has evidence to read.")
        else: claude_ai.panel("Explain the least obvious signals", QUESTION, claude_evidence(signals, activists, docs), "hidden21_ai")
