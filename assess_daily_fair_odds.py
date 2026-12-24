#!/usr/bin/env python3
"""Trotify daily fair-odds scorecard; local CSVs only, source files read-only.

Default: today's Sydney calendar date. Compare the current fields against
live results, and separately compare preserved Stage 08 pre-race snapshots
from published_markets.csv if present. No training, wagering simulations,
or guesses about missing starters. All comparisons use complete race fields.
"""
from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
import re
import unicodedata
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parent
SYDNEY = ZoneInfo("Australia/Sydney")
FORM = "Form Only"
PAST = "Form + Past SP"
LEGACY = "Legacy Trotify"
SP = "Official SP"
UNIFORM = "Uniform (random)"
CORE = [FORM, PAST, UNIFORM]
ORDER = [FORM, PAST, LEGACY, SP, UNIFORM]
MODEL_VERSION = "stage08_form_past_sp_125_v1"
METRICS = [
    "top_pick_win", "top_pick_top3", "top_pick_finish", "winner_in_top3",
    "winner_rank", "podium_hits", "podium_fraction", "pairwise_accuracy",
    "log_loss", "brier",
]
REPORT_COLS = ["model","races","top_pick_wins","top_pick_win_pct","top_pick_top3_pct",
               "avg_top_pick_finish","winner_in_top3_pct","avg_winner_rank",
               "avg_podium_hits","podium_overlap_pct","pairwise_pct","log_loss","brier"]


class Skip(ValueError):
    """A race is not a valid complete-field comparison."""


def norm(s):
    return " ".join(unicodedata.normalize("NFKC", str(s or "")).casefold().split())


def horse_key(s):
    # Match the scraper's name convention across RunnerAnchor formatting.
    # Never fuzzy-match across races, and reject normalization collisions.
    s = norm(s).replace("’", "").replace("'", "").replace(".", "").replace("-", " ")
    s = " ".join(s.split())
    return re.sub(r"\s+nz$", "", s)


def race_key(s):
    return norm(s).upper()


def parse_date(s):
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def utc_timestamp(s):
    try:
        v = pd.Timestamp(str(s).strip())
        if pd.isna(v) or v.tzinfo is None:
            return None
        return v.tz_convert("UTC").to_pydatetime()
    except (ValueError, TypeError, OverflowError):
        return None


def signature(p):
    s = p.stat()
    return s.st_mtime_ns, s.st_size


def read_stable(p):
    before = signature(p)
    try:
        x = pd.read_csv(p, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except UnicodeDecodeError:
        x = pd.read_csv(p, dtype=str, keep_default_na=False, encoding="cp1252")
    if signature(p) != before:
        raise RuntimeError(f"{p.name} changed while reading. Try again when the scraper is idle.")
    return x, before


def require(df, cols, label):
    missing = set(cols)-set(df.columns)
    if missing:
        raise ValueError(f"{label} missing required columns: {', '.join(sorted(missing))}")


def day_rows(df, date):
    # Actual race date, not LiveCapturedAtUTC; live results keep a rolling
    # lookback and often include parts of yesterday's meetings.
    x = df.loc[df.Date.map(parse_date).eq(date)].copy()
    x["_race"] = x.RaceAnchorFull.map(race_key)
    x["_horse"] = x.Horse.map(horse_key)
    return x


def numeric(s):
    return pd.to_numeric(s, errors="coerce").to_numpy(dtype=float)


def price(s):
    t = re.sub(r"\s+", "", str(s).strip().casefold()).replace("$", "").replace(",", "").replace("fav", "")
    if t.endswith("f"):
        t = t[:-1]
    try:
        v = float(t)
    except (ValueError, TypeError):
        return np.nan
    return v if np.isfinite(v) and v >= 1 else np.nan


def parse_placing(s):
    m = re.fullmatch(r"([1-9]\d*)(?:\.0+|st|nd|rd|th)?", str(s).strip().casefold())
    return int(m[1]) if m else None


def result_starters(group):
    # Live scraper normally omits declared scratchings. Exclude only explicit
    # scratching codes if an older file happens to still contain them.
    scratch = group.Placing.map(norm).isin(("scr","scratched","late scratching","l/scr"))
    if "Barrier" in group:
        scratch |= group.Barrier.map(norm).eq("scr")
    if "IsScratching" in group:
        scratch |= group.IsScratching.map(norm).isin(("true","yes","1","y"))
    x = group.loc[~scratch].copy()
    if len(x)<2:
        raise Skip("fewer than two result starters")
    if x._horse.eq("").any() or x._horse.duplicated().any():
        raise Skip("duplicate or ambiguous result horse identity")
    if "RunnerAnchor" in x:
        keys=x.RunnerAnchor.map(norm)
        if keys.eq("").any() or keys.duplicated().any():
            raise Skip("blank or duplicate result RunnerAnchor")
    plac = x.Placing.map(parse_placing)
    # Strict comparable sample: one winner and an unambiguous complete
    # finishing order. Do not guess what a non-finisher/dead heat means.
    if plac.isna().any() or set(plac.tolist()) != set(range(1, len(x)+1)):
        raise Skip("incomplete, tied or non-numeric finishing order")
    x["_placing"] = plac.astype(int)
    if x.Venue.map(norm).nunique()!=1 or x.Venue.map(norm).eq("").any():
        raise Skip("ambiguous result venue")
    return x.set_index("_horse",drop=False)


def field_starters(group, archived):
    if archived:
        x=group.copy()  # archive writes active runners only
    else:
        status=group.IsScratching.map(norm)
        if not status.isin(("true","yes","1","y","false","no","0","n")).all():
            raise Skip("unknown field scratching flag")
        x=group.loc[~status.isin(("true","yes","1","y"))].copy()
    if len(x)<2 or x._horse.eq("").any() or x._horse.duplicated().any():
        raise Skip("duplicate/ambiguous or incomplete priced field")
    if "RunnerAnchor" in x:
        keys=x.RunnerAnchor.map(norm)
        if keys.eq("").any() or keys.duplicated().any():
            raise Skip("blank or duplicate priced RunnerAnchor")
    if not x.FormModelStatus.eq("Scored").all():
        raise Skip("at least one starter lacks validated Stage 08 odds")
    if archived and not x.TrotifyPricingModel.eq(MODEL_VERSION).all():
        raise Skip("archive field is not a complete Stage 08 market")
    return x.set_index("_horse",drop=False)


def one_timestamp(series):
    v=series.map(utc_timestamp)
    if v.isna().any() or v.nunique()!=1:
        return None
    return v.iloc[0]


def timing(field,result,date,archived):
    asof=one_timestamp(field.FormModelAsOfUTC)
    cutoff=field.FormModelHistoryCutoff.map(parse_date)
    if asof is None or cutoff.isna().any() or cutoff.nunique()!=1:
        raise Skip("missing/inconsistent model date cutoff or scoring timestamp")
    if cutoff.iloc[0] != asof.astimezone(SYDNEY).date() or cutoff.iloc[0]>date:
        raise Skip("history cutoff cannot be verified as strictly prior to race date")
    start=one_timestamp(field.RaceStartUTC) if "RaceStartUTC" in field else None
    if start is None:
        if archived:
            raise Skip("archive has no verifiable scheduled start")
        return "Current timing unverified",asof,None,None
    # A first captured result earlier than a purported pre-race snapshot makes
    # it unsafe to call that snapshot prospective, even if schedule was wrong.
    first_capture=None
    if "LiveCapturedAtUTC" in result:
        captured=[t for t in result.LiveCapturedAtUTC.map(utc_timestamp) if t is not None and not pd.isna(t)]
        if captured:
            first_capture=min(captured)
    labels=set(field.FormModelPriceTiming)
    if archived:
        pub=one_timestamp(field.PublishedAtUTC)
        if (pub is None or not asof<=pub<start or labels!={"Pre-race"} or
            (first_capture is not None and pub>=first_capture)):
            raise Skip("archive timestamp does not prove a pre-race local snapshot")
        return "Archived pre-race",asof,start,pub
    if labels=={"Pre-race"} and asof<start and (first_capture is None or asof<first_capture):
        return "Current pre-race scored",asof,start,None
    if labels=={"Same-day retrospective"} and asof>=start and asof.astimezone(SYDNEY).date()==date:
        return "Same-day retrospective",asof,start,None
    return "Current timing unverified",asof,start,None


def model_probs(field,prob_col,odds_col):
    p=numeric(field[prob_col])
    o=numeric(field[odds_col])
    if (not np.isfinite(p).all() or (p<=0).any() or (p>1).any() or
        not np.isfinite(o).all() or (o<1).any() or
        abs(p.sum()-1)>1e-7 or not np.allclose(p*o,1,atol=1e-7,rtol=0)):
        raise Skip(f"invalid complete 100% probability book: {prob_col}")
    return p/p.sum()


def market_probs(odds):
    if not np.isfinite(odds).all() or (odds<=0).any():
        return None
    inv=1/odds
    return inv/inv.sum()


def legacy_probs(field):
    # Never substitute current Fair Odds (which are now Stage 08).
    for c in ("Legacy Fair Odds (100)","Legacy Fair Odds","LegacyTrotifyPrice"):
        if c in field:
            p=market_probs(numeric(field[c]))
            if p is not None:
                return p
    return None


def select_weights(p,k):
    """Expected membership in top k, with fractional credit at tied cutoff."""
    k=min(k,len(p))
    threshold=np.sort(p)[-k]
    higher=p>threshold
    tied=p==threshold
    w=higher.astype(float)
    w[tied]=(k-higher.sum())/tied.sum()
    return w


def model_stats(p,placing,names):
    n=len(p)
    k=min(3,n)
    winner=np.where(placing==1)[0][0]
    y=(placing==1).astype(float)
    top1=select_weights(p,1)
    top3=select_weights(p,k)
    ranks=pd.Series(p).rank(method="average",ascending=False).to_numpy()
    i,j=np.triu_indices(n,k=1)
    pred=np.sign(p[i]-p[j])
    truth=np.sign(placing[j]-placing[i])
    concordance=np.mean(np.where(pred==0,0.5,(pred==truth).astype(float)))
    order=np.argsort(-p,kind="stable")
    stats={
        "top_pick": " / ".join(names[z] for z in order if top1[z]>0),
        "rated_top3": " / ".join(names[z] for z in order if top3[z]>0),
        "winner":names[winner],
        "winner_fair_odds":1/p[winner],
        "top_pick_win":float(np.dot(top1,y)),
        "top_pick_top3":float(np.dot(top1,placing<=k)),
        "top_pick_finish":float(np.dot(top1,placing)),
        "winner_in_top3":float(top3[winner]),
        "winner_rank":float(ranks[winner]),
        "podium_hits":float(np.dot(top3,placing<=k)),
        "podium_fraction":float(np.dot(top3,placing<=k)/k),
        "pairwise_accuracy":float(concordance),
        "log_loss":float(-np.log(p[winner])),
        "brier":float(np.square(p-y).sum()),
    }
    return stats,ranks


def evaluate(result_groups, price_groups, date, source):
    archived=source=="Archived"
    race_rows=[]
    runner_rows=[]
    skipped=[]
    for key,r0 in result_groups.items():
        venue=r0.Venue.iloc[0]
        def exclude(reason,detail=""):
            skipped.append(dict(source=source,venue=venue,race=key,reason=reason,detail=detail))
        f0=price_groups.get(key)
        if f0 is None:
            exclude("no priced field for result race")
            continue
        try:
            r=result_starters(r0)
            f=field_starters(f0,archived)
            if set(r.index)!=set(f.index):
                detail=f"Missing results: {', '.join(sorted(set(f.index)-set(r.index)))} | Missing prices: {', '.join(sorted(set(r.index)-set(f.index)))}"
                exclude("starter sets differ (late scratch or partial data)",detail)
                continue
            # A deterministic sort means the same horse order in every model.
            f=f.sort_index()
            r=r.loc[f.index]
            placing=r._placing.to_numpy(dtype=int)
            names=f.Horse.to_numpy()
            typ,asof,start,pub=timing(f,r,date,archived)
            p1=model_probs(f,"FormOnlyProb","FormOnlyOdds")
            p2=model_probs(f,"FormPastSPProb","FormPastSPOdds")
            probs={FORM:p1,PAST:p2,UNIFORM:np.ones(len(f))/len(f)}
            p=legacy_probs(f)
            if p is not None:
                probs[LEGACY]=p
            if "SP" in r:
                p=market_probs(r.SP.map(price).to_numpy(dtype=float))
                if p is not None:
                    probs[SP]=p
            base=dict(source=source,timing=typ,venue=venue,race=key,date=date.isoformat(),
                      starters=len(f),scored_at_utc=asof.isoformat(),
                      scheduled_start_utc=start.isoformat() if start is not None else "",
                      local_publication_snapshot_utc=pub.isoformat() if pub is not None else "")
            actual_top3=" / ".join(names[z] for z in np.argsort(placing)[:3])
            runners=[dict(**base,horse=names[z],placing=int(placing[z]),
                          official_sp=r.SP.iloc[z] if "SP" in r else "",
                          trotify_125_odds_at_snapshot=f["Fair Odds"].iloc[z] if "Fair Odds" in f else "")
                     for z in range(len(f))]
            for model,p in probs.items():
                stats,ranks=model_stats(p,placing,names)
                race_rows.append(dict(**base,model=model,actual_top3=actual_top3,**stats))
                prefix={FORM:"form_only",PAST:"form_past_sp",LEGACY:"legacy",SP:"official_sp_norm",UNIFORM:"uniform"}[model]
                for z in range(len(f)):
                    runners[z][prefix+"_prob"]=float(p[z])
                    runners[z][prefix+"_fair_odds"]=float(1/p[z])
                    runners[z][prefix+"_rank"]=float(ranks[z])
            runner_rows.extend(runners)
        except Skip as exc:
            exclude(str(exc))
    return pd.DataFrame(race_rows),pd.DataFrame(runner_rows),skipped


def summarize(data):
    rows=[]
    for m in ORDER:
        g=data.loc[data.model.eq(m)]
        if g.empty:
            continue
        a=g[METRICS].mean()
        rows.append(dict(model=m,races=len(g),top_pick_wins=g.top_pick_win.sum(),
                         top_pick_win_pct=100*a.top_pick_win,
                         top_pick_top3_pct=100*a.top_pick_top3,
                         avg_top_pick_finish=a.top_pick_finish,
                         winner_in_top3_pct=100*a.winner_in_top3,
                         avg_winner_rank=a.winner_rank,
                         avg_podium_hits=a.podium_hits,
                         podium_overlap_pct=100*a.podium_fraction,
                         pairwise_pct=100*a.pairwise_accuracy,
                         log_loss=a.log_loss,brier=a.brier))
    return pd.DataFrame(rows,columns=REPORT_COLS)


def matched_summaries(data,label,venue="All"):
    """The first table uses all new-model races; optional benchmarks enter
    it only if available for every race. Partial benchmarks get their own
    matched table, never compare raw summaries with different race counts.
    """
    if data.empty:
        return []
    ids=set(data.loc[data.model.eq(PAST),"race"])
    if not ids:
        return []
    complete=CORE.copy()
    partial=[]
    for model in (LEGACY,SP):
        have=set(data.loc[data.model.eq(model),"race"])
        if have==ids:
            complete.append(model)
        elif have:
            partial.append((model,have))
    blocks=[(label,data.loc[data.model.isin(complete)])]
    for model,have in partial:
        models=CORE+[model]+[m for m in complete if m not in CORE]
        blocks.append((label+" | matched "+model,data.loc[data.race.isin(have)&data.model.isin(models)]))
    result=[]
    for name,subset in blocks:
        summary=summarize(subset)
        summary.insert(0,"comparison",name)
        summary.insert(0,"venue",venue)
        result.append(summary)
    return result


def summarize_all(races):
    overall=[]
    venue=[]
    if races.empty:
        return pd.DataFrame(),pd.DataFrame()
    for source,group in races.groupby("source",sort=False):
        blocks=[("Current CSV - all eligible" if source=="Current" else "Archived pre-race only",group)]
        if source=="Current":
            blocks.extend((name,g) for name,g in group.groupby("timing",sort=False))
        for label,g in blocks:
            overall.extend(matched_summaries(g,label))
            for track,rg in g.groupby("venue",sort=True):
                venue.extend(matched_summaries(rg,label,track))
    return pd.concat(overall,ignore_index=True),pd.concat(venue,ignore_index=True)


def show_table(df):
    if df.empty:
        return
    view=df[["model","races","top_pick_wins","top_pick_win_pct","top_pick_top3_pct","winner_in_top3_pct",
             "avg_winner_rank","avg_top_pick_finish","avg_podium_hits","podium_overlap_pct","pairwise_pct","log_loss","brier"]].copy()
    view.columns=["Model","N","Wins","Win%","FavTop3%","WinnerIn3%","WinnerRank","AvgFavFinish","PodiumHits","Podium%","Pairwise%","LogLoss","Brier"]
    print(view.to_string(index=False,float_format=lambda x:f"{x:.2f}"))


def show_races(race_rows):
    m=race_rows.loc[(race_rows.source=="Current")&(race_rows.model==PAST)].copy()
    if m.empty:
        return
    print("\nRACE CHECK — CURRENT FORM + PAST SP")
    for venue,g in m.groupby("venue",sort=True):
        print(f"\n{venue} ({len(g)} races)")
        for _,r in g.sort_values("race",key=lambda s:pd.to_numeric(s.str.extract(r"_R(\d+)$",expand=False),errors="coerce")).iterrows():
            rc=r.race.split("_")[-1]
            print(f"  {rc:>3} | pick {r.top_pick} (finished {r.top_pick_finish:g}) | "
                  f"winner {r.winner} (rated #{r.winner_rank:g}) | podium {r.podium_hits:g}/{min(3,r.starters)} | "
                  f"pair {100*r.pairwise_accuracy:.0f}% | {r.timing}")


def write_report(df,path,columns=None):
    if df.empty and columns is not None:
        df=pd.DataFrame(columns=columns)
    # Report files only; never overwrite the input fields/results/archive.
    tmp=path.with_name(path.name+"."+uuid.uuid4().hex+".tmp")
    try:
        df.to_csv(tmp,index=False,float_format="%.8g",encoding="utf-8-sig")
        tmp.replace(path)
    finally:
        if tmp.exists():tmp.unlink()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--date",type=dt.date.fromisoformat,default=dt.datetime.now(SYDNEY).date())
    p.add_argument("--fields",type=Path,default=BASE/"upcoming_fields.csv")
    p.add_argument("--results",type=Path,default=BASE/"live_results_today.csv")
    p.add_argument("--archive",type=Path,default=BASE/"published_markets.csv")
    p.add_argument("--no-archive",action="store_true")
    p.add_argument("--venue",action="append",help="Exact venue name; repeat for multiple venues")
    p.add_argument("--output-dir",type=Path)
    a=p.parse_args()
    basecols=["RaceAnchorFull","RunnerAnchor","Horse","Date","Venue"]
    modelcols=["FormModelStatus","FormModelAsOfUTC","FormModelHistoryCutoff","FormModelPriceTiming",
               "FormOnlyProb","FormOnlyOdds","FormPastSPProb","FormPastSPOdds"]
    files={}
    for path in (a.fields,a.results):
        df,sig=read_stable(path);files[path.resolve()]=(df,sig)
    fields=files[a.fields.resolve()][0]
    results=files[a.results.resolve()][0]
    require(fields,basecols+modelcols+["IsScratching"],"upcoming_fields")
    require(results,basecols+["Placing"],"live_results")
    f=day_rows(fields,a.date)
    r=day_rows(results,a.date)
    if a.venue:
        r=r.loc[r.Venue.map(norm).isin([norm(v) for v in a.venue])]
    if r._race.eq("").any():
        raise ValueError("Blank race identity in today's results; fix input before analysing.")
    result_groups=dict(tuple(r.groupby("_race",sort=False)))
    fgroups=dict(tuple(f.groupby("_race",sort=False)))
    print(f"\nTROTIFY DAILY FAIR-ODDS SCORECARD — {a.date.isoformat()}")
    print(f"Live result races for date/filter: {len(result_groups):,}; {len(r):,} result rows.")
    print(f"Today's field races: {f._race.nunique():,}. Source: {a.fields.name}")
    rr,run,ex=evaluate(result_groups,fgroups,a.date,"Current")
    race_frames=[rr];runner_frames=[run];excluded=list(ex)
    if not a.no_archive and a.archive.is_file():
        ar,sig=read_stable(a.archive);files[a.archive.resolve()]=(ar,sig)
        required=basecols+modelcols+["TrotifyPricingModel","PublishedAtUTC","RaceStartUTC"]
        if set(required).issubset(ar.columns):
            af=day_rows(ar,a.date)
            ar_groups=dict(tuple(af.groupby("_race",sort=False)))
            ra,ru,xe=evaluate(result_groups,ar_groups,a.date,"Archived")
            race_frames.append(ra);runner_frames.append(ru);excluded.extend(xe)
        else:
            print("Archive has no Stage 08 pre-race snapshot schema yet; current CSV assessment only.")
    elif not a.no_archive:
        print("No published_markets.csv found; current CSV assessment only.")
    # Protect against input changes while this scorecard was being assembled.
    for path,(_,sig) in files.items():
        if signature(path)!=sig:
            raise RuntimeError(f"{path.name} changed during assessment; rerun when files are stable.")
    races=pd.concat(race_frames,ignore_index=True)
    runners=pd.concat(runner_frames,ignore_index=True)
    exclusions=pd.DataFrame(excluded,columns=["source","venue","race","reason","detail"])
    overall,venue=summarize_all(races)
    if not overall.empty:
        current=races.loc[(races.source=="Current")&(races.model==PAST)]
        archive=races.loc[(races.source=="Archived")&(races.model==PAST)]
        timing_counts=current.timing.value_counts().to_dict()
        print("\nMatched current races by pricing timing:",timing_counts)
        print(f"Matched archived pre-race races: {len(archive):,}")
        # If all current rows share one timing, the current-all table is
        # identical to that timing's table. Keep both in the CSV, not console.
        sole_timing=next(iter(timing_counts)) if len(timing_counts)==1 else None
        for label,g in overall.groupby("comparison",sort=False):
            if sole_timing and (label==sole_timing or label.startswith(sole_timing+" | matched ")):
                continue
            print("\n"+label.upper())
            show_table(g)
        print("\nVENUE COMPARISON — CURRENT CSV")
        for (track,label),g in venue.loc[venue.comparison.str.startswith("Current CSV - all eligible")].groupby(["venue","comparison"],sort=False):
            print(f"\n{track} | {label}")
            show_table(g)
        show_races(races)
    else:
        print("\nNo complete race fields matched yet.")
    if not exclusions.empty:
        print("\nSKIPPED RACES (counts by source and reason)")
        print(exclusions.groupby(["source","reason"]).size().to_string())
    default_out=BASE/"fair_odds_research"/"daily_evaluation"/a.date.isoformat()
    if a.venue:
        slug="_".join(re.sub(r"[^a-z0-9]+","_",norm(v)).strip("_") for v in a.venue)
        default_out=default_out/("venues_"+(slug or "filter"))
    out=(a.output_dir or default_out).resolve()
    names=["daily_model_summary.csv","daily_model_venues.csv","daily_model_races.csv","daily_model_runners.csv","daily_model_exclusions.csv"]
    if any((out/n).resolve() in files for n in names):
        raise ValueError("Report output may not overwrite an input file.")
    out.mkdir(parents=True,exist_ok=True)
    write_report(overall,out/names[0],["venue","comparison",*REPORT_COLS])
    write_report(venue,out/names[1],["venue","comparison",*REPORT_COLS])
    write_report(races,out/names[2],["source","timing","venue","race","model"])
    write_report(runners,out/names[3],["source","timing","venue","race","horse","placing"])
    write_report(exclusions,out/names[4])
    print(f"\nCSV reports: {out}")
    print("Higher win/top3/podium/pairwise figures are better. Lower ranks, favourite finish, log loss and Brier are better.")
    print("Pairwise 50% is random ordering; the Uniform row provides the field-size-adjusted random baseline.")
    print("All averages weight each race equally; tied model prices receive fractional selection credit.")
    print("Official SP is normalized to 100% for complete SP fields, not BSP and not an ROI estimate.")
    print("Current same-day retrospective prices are diagnostic only. Archived pre-race is the stronger prospective measure.")
    print("A local archive timestamp verifies a local snapshot, not actual website deployment. Source CSVs unchanged.")

if __name__=="__main__":
    main()
