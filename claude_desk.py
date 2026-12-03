"""Long-only simulation. Only public evidence and the simulated account reach Claude."""
import copy
import json
import math
import pandas as pd
import streamlit as st
import claude_ai
from catalysts import events
from ny import clock,table
from research20 import context,timeline

START=10000.
FEE=.001
SLIP=.002


def fresh():
    return {"cash":START,"positions":{},"journal":[],"last_scan":None}


def candidates(boards,account,insider=None):
    """Owned positions, the top two Review-now assets per market, and a few lower-confirmation ideas.

    Extra ideas: stocks with flagged insider purchases, and per market the asset with the heaviest
    volume that the momentum screen did not select. Each row says why it is eligible."""
    insider=insider or {}
    selected={}
    def usable(row): return row["Stage"]!="Check data" and row["Price"]>0 and math.isfinite(row["Price"])
    for market,board in boards.items():
        if board.empty: continue
        rows=board.to_dict("records")
        for row in rows:
            key=market+"/"+row["Asset"]
            if usable(row):
                if key in account["positions"]:
                    selected[key]={**row,"Eligibility":"Already owned"}
                elif row["Stage"]=="Review now" and sum(k.startswith(market+"/") and k not in account["positions"] and selected[k]["Eligibility"]=="Momentum screen" for k in selected)<2:
                    selected[key]={**row,"Eligibility":"Momentum screen"}
        if market=="Stock":
            for row in rows:
                key=market+"/"+row["Asset"]
                if row["Asset"] in insider and usable(row) and key not in selected and sum(v["Eligibility"]=="Insider purchases" for v in selected.values())<2:
                    selected[key]={**row,"Eligibility":"Insider purchases","Insider note":insider[row["Asset"]]}
        volume="Relative volume" if market=="Stock" else "24h volume"
        extra=[r for r in rows if usable(r) and market+"/"+r["Asset"] not in selected and pd.notna(r.get(volume)) and r.get(volume,0)>0]
        if extra:
            best=max(extra,key=lambda r:r[volume])
            selected[market+"/"+best["Asset"]]={**best,"Eligibility":"Wildcard: heaviest volume outside the screen"}
    return selected


def execute(account,decision,rows,pack,stamp):
    book=copy.deepcopy(account)
    if not isinstance(decision,dict): raise ValueError("Expected a paper decision object.")
    action=decision["action"]
    key=decision.get("asset","")
    reason=decision["reason"]
    if not isinstance(key,str) or action not in ("BUY","SELL","HOLD") or not isinstance(reason,str) or not reason.strip(): raise ValueError("Invalid decision or missing rationale.")
    note={"Time":stamp,"Action":action,"Asset":key,"Why":reason,"Counterpoint":str(decision.get("risk",""))[:1500],"Fee USD":0.,"Realized P/L USD":None}
    if action!="HOLD":
        if key not in rows: raise ValueError("Asset outside the eligible evidence set.")
        r=rows[key];price=float(r["Price"])
        if not math.isfinite(price) or price<=0: raise ValueError("Invalid quote.")
        if action=="BUY":
            if key in book["positions"] or len(book["positions"])>=6: raise ValueError("Position already open or portfolio full.")
            amount=min(1000.,book["cash"])
            if amount<1: raise ValueError("Insufficient paper cash.")
            fill=price*(1+SLIP)
            qty=amount/(fill*(1+FEE))
            fee=qty*fill*FEE
            book["cash"]-=amount
            book["positions"][key]={"Shares":qty,"Cost USD":amount,"Last price":price,"Quote date":str(r["Data date"])}
        else:
            if key not in book["positions"]: raise ValueError("No simulated position to sell.")
            holding=book["positions"].pop(key);qty=holding["Shares"]
            fill=price*(1-SLIP);fee=qty*fill*FEE;net=qty*fill-fee
            book["cash"]+=net;note["Realized P/L USD"]=net-holding["Cost USD"]
        note.update({"Quote":price,"Fill":fill,"Quantity":qty,"Fee USD":fee,"Quote date":str(r["Data date"])})
    note["Cash after USD"]=book["cash"]
    note["Evidence"]=pack.get(key,pack if action=="HOLD" else {})
    book["journal"].append(note)
    return book


def bundle(rows,boards,docs,trades,news,email):
    cal=events();output={}
    for key,r in rows.items():
        history=timeline(r,docs,trades,news)
        t=pd.concat([history[history.Event.eq("Disclosure / coverage")].head(2),history[history.Event.eq("Insider transaction")].head(1),history[history.Event.eq("SEC filing")].head(1)])

        ctx=context(r,boards[r["Market"]],email)
        facts=ctx.get("Fundamentals")
        if isinstance(facts,dict):
            facts["Records"]=[{k:v for k,v in rec.items() if not k.endswith(" filed")} for rec in facts["Records"][:2]]
        output[key]={"eligibility":r.get("Eligibility"),"insider_purchase_note":r.get("Insider note"),"market":{k:r.get(k) for k in ["Price","Data date","Market cap rank","7d %","30d %","vs benchmark (pp)","Relative volume","24h volume"]},"sources":t.to_dict("records"),"research":ctx,"upcoming":cal.loc[cal.Asset.isin([r["Asset"],"Market-wide"]),["Date","Event","Source"]].head(2).to_dict("records")}
    return output


def tick(boards,frame,docs,trades,news,email,scan,run,model):
    book=st.session_state.setdefault("claude_book",fresh())
    for r in frame.to_dict("records"):
        key=r["Market"]+"/"+r["Asset"]
        if key in book["positions"] and pd.notna(r["Price"]) and math.isfinite(r["Price"]) and r["Price"]>0:
            book["positions"][key].update({"Last price":r["Price"],"Quote date":str(r["Data date"])})
    if "bench" not in book:
        marks={(r["Market"],r["Asset"]):r["Price"] for r in frame.to_dict("records") if (r["Market"],r["Asset"]) in (("Stock","SPY"),("Crypto","bitcoin")) and pd.notna(r["Price"]) and r["Price"]>0}
        if len(marks)==2: book["bench"]={"SPY":marks[("Stock","SPY")],"BTC":marks[("Crypto","bitcoin")]}
    manual=st.session_state.pop("desk_manual_retry",False)
    if not run or not scan or book["last_scan"]==scan: return
    if not manual and book.get("attempted_scan")==scan: return
    rows=candidates(boards,book,st.session_state.get("hidden_buy_signals"))
    if not rows: return
    book["attempted_scan"]=scan
    try:
        pack=bundle(rows,boards,docs,trades,news,email)
        # Give each candidate a bounded share of the evidence budget.
        encoded={k:json.dumps(v,default=str,ensure_ascii=False)[:max(900,12500//len(pack))] for k,v in pack.items()}
        prompt='Manage this hypothetical paper portfolio. Use the paper_decision tool. Keep the reason and risk to one sentence each. Required fields: {"action":"BUY|SELL|HOLD","asset":"exact Market/Asset key","reason":"specific dated observations, explain opening or closing now","risk":"strongest counterargument"}. One decision per scan. BUY opens up to $1000. SELL closes one owned position. Max six positions. Use HOLD when evidence is weak. Candidates labelled Wildcard or Insider purchases passed fewer checks than Momentum screen candidates: say so and weigh the evidence accordingly. Never invent prices or sources.'
        payload=json.dumps({"cash":book["cash"],"owned":book["positions"],"evidence":encoded},ensure_ascii=False)
        decision,_=claude_ai.analyze(prompt,payload,model,paper=True)
        updated=execute(book,decision,rows,pack,pd.Timestamp.now(tz="UTC").isoformat())
        updated["last_scan"]=scan
        st.session_state["claude_book"]=updated
        st.session_state.pop("desk_error",None)
    except Exception as exc:
        st.session_state["desk_error"]=str(exc) if isinstance(exc,(ValueError,KeyError)) else "Research or model request failed. No paper fill recorded."


def controls():
    st.header("Claude paper desk")
    st.caption("Starts with $10,000 in session-only paper cash. One decision per scan, up to six long positions. Simulated fills use the observed quote, 0.2% slippage and a 0.1% fee per side. Each model request uses the existing Claude budget.")
    enabled=str(claude_ai.setting("CLAUDE_ENABLED","false")).lower()=="true" and bool(claude_ai.setting("ANTHROPIC_API_KEY"))
    if not enabled: st.info("Enable Claude in Streamlit Secrets to run decisions.")
    model=st.selectbox("Desk model",list(claude_ai.MODELS),index=list(claude_ai.MODELS).index(st.session_state.get("desk_model","Haiku")))
    auto=st.checkbox("Allow a paid Claude decision on each new scan while this session runs",value=st.session_state.get("desk_auto",False),disabled=not enabled)
    st.session_state.update(desk_auto=enabled and auto,desk_model=model)
    upload=st.file_uploader("Restore a saved paper journal",type="json",key="desk_restore")
    if upload and st.button("Restore journal"):
        try:
            saved=json.loads(upload.getvalue())
            if not isinstance(saved,dict) or not isinstance(saved.get("positions"),dict) or not isinstance(saved.get("journal"),list) or not isinstance(saved.get("cash"),(int,float)): raise ValueError
            saved.update(last_scan=None,attempted_scan=None)
            st.session_state["claude_book"]=saved
            st.success("Journal restored.")
        except ValueError: st.warning("That file is not a paper journal export.")
    manual=st.button("Run one paper decision",disabled=not enabled)
    st.session_state["desk_manual_retry"]=manual
    return manual


def render():
    b=st.session_state["claude_book"]
    positions=[{"Asset":k,**v,"Unrealized P/L USD":v["Shares"]*v["Last price"]-v["Cost USD"]} for k,v in b["positions"].items()]
    equity=b["cash"]+sum(p["Shares"]*p["Last price"] for p in positions)
    a,c,d=st.columns(3);a.metric("Paper cash",f'${b["cash"]:,.2f}');c.metric("Marked equity",f"${equity:,.2f}");d.metric("Total P/L",f"${equity-START:+,.2f}")
    bench=b.get("bench"); rows=st.session_state.get("decline_state",{}).get("rows",{})
    spy=(rows.get(("Stock","SPY")) or {}).get("Price"); btc=(rows.get(("Crypto","bitcoin")) or {}).get("Price")
    if bench and spy and btc:
        x,y,z=st.columns(3);x.metric("Desk return",f"{100*(equity/START-1):+.2f}%");y.metric("SPY since desk start",f"{100*(spy/bench['SPY']-1):+.2f}%");z.metric("Bitcoin since desk start",f"{100*(btc/bench['BTC']-1):+.2f}%")
        st.caption("Compare the desk with both benchmarks over a long period before trusting its decisions. A few days of results say very little. Costs are included in the desk's fills.")
    if st.session_state.get("desk_error"): st.warning(st.session_state["desk_error"])
    if positions: table(pd.DataFrame(positions),hide_index=True)
    for j in reversed(b["journal"][-40:]):
        with st.expander(f'{clock(j["Time"])} · {j["Action"]} {j["Asset"]}'):
            st.write(j["Why"]);st.caption("Counterpoint: "+j["Counterpoint"])
            st.json({k:v for k,v in j.items() if k not in ["Why","Counterpoint","Time"]},expanded=False)
    st.download_button("Export paper decisions and evidence",json.dumps(b,default=str,indent=2),"claude-paper-journal.json")
