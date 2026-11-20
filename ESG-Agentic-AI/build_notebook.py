"""Builds ESG_Analyst_Agent.ipynb. Run: python build_notebook.py"""
import nbformat as nbf

cells = []
md = lambda s: cells.append(nbf.v4.new_markdown_cell(s.strip()))
code = lambda s: cells.append(nbf.v4.new_code_cell(s.strip()))

# ---------------------------------------------------------------- 0. intro
md(r"""
# ESG Analyst Agent: Agentic AI for ESG Screening & Greenwashing Detection
**Domain:** ESG investing  |  **Core model:** `Qwen/Qwen3-4B-Instruct-2507` (Hugging Face)  |  **Runtime:** Google Colab, T4 GPU

### Audience
The **investment committee and ESG portfolio managers** of a sustainable equity fund.

### Business problem
ESG ratings from different providers often disagree, cost a lot and are updated slowly. Companies can also overstate their sustainability performance (**greenwashing**). Analysts spend days reading 10-K filings, sustainability reports and news to check claims by hand.
**This agent automates that first pass.** It reads disclosures and news, scores every company on E/S/G, flags the gap between what a company *says* and what it *does*, builds an ESG-tilted portfolio and writes an investment committee memo with evidence.

### Assumptions
- 15 large US stocks chosen to contrast sectors (oil and gas vs clean energy, tech, banks, consumer, autos).
- Public data only: SEC EDGAR, Yahoo Finance, GDELT news, optional uploaded ESG reports and ratings.
- The agent **supports** analysts and does not replace them. A human approves every portfolio decision.
- For education only. Not investment advice.

### Architecture
```
Data (EDGAR 10-K, ESG PDFs, news, prices)
   -> specialist HF models (FinBERT-ESG, ClimateBERT, FinBERT, BGE retrieval)
   -> ESG score + greenwashing gap + portfolio backtest
   -> Qwen3-4B agent (smolagents) plans, calls tools, reasons, writes the IC memo
```
**Before running:** Runtime -> Change runtime type -> **T4 GPU**. Then run all cells from top to bottom.
""")

code(r"""
!pip install -q yfinance smolagents sentence-transformers pymupdf beautifulsoup4 accelerate
""")

# ---------------------------------------------------------------- config
md("## 0. Configuration")
code(r"""
import os, re, json, time, math, random, warnings
import numpy as np, pandas as pd
import matplotlib.pyplot as plt, seaborn as sns
import requests
warnings.filterwarnings("ignore")
sns.set_theme(style="whitegrid")
random.seed(42); np.random.seed(42)

# ---- Investment universe: deliberate contrast between "brown" and "green" names
UNIVERSE = pd.DataFrame([
    # ticker, short name (for news search), sector
    ("XOM",  "ExxonMobil",        "Energy - Oil & Gas"),
    ("CVX",  "Chevron",           "Energy - Oil & Gas"),
    ("NEE",  "NextEra Energy",    "Energy - Renewables"),
    ("ENPH", "Enphase Energy",    "Energy - Renewables"),
    ("TSLA", "Tesla",             "Autos"),
    ("GM",   "General Motors",    "Autos"),
    ("MSFT", "Microsoft",         "Technology"),
    ("AAPL", "Apple",             "Technology"),
    ("NVDA", "Nvidia",            "Technology"),
    ("JPM",  "JPMorgan Chase",    "Banks"),
    ("WFC",  "Wells Fargo",       "Banks"),
    ("PG",   "Procter & Gamble",  "Consumer Staples"),
    ("KO",   "Coca-Cola",         "Consumer Staples"),
    ("NKE",  "Nike",              "Consumer Discretionary"),
    ("WMT",  "Walmart",           "Consumer Staples"),
], columns=["ticker", "name", "sector"])
TICKERS = UNIVERSE.ticker.tolist()
BENCHMARKS = ["SPY", "ESGU"]          # S&P 500 and iShares ESG Aware US ETF

START, END = "2021-11-01", None       # roughly 5 years of prices
RISK_FREE = 0.04                      # annual risk-free rate assumption
MAX_SENTENCES_PER_COMPANY = 250       # caps model runtime on a T4

# SEC requires a descriptive User-Agent with a contact address. EDIT THIS to your own school email.
SEC_USER_AGENT = "ESG-Analyst-Agent student-project your_email@school.edu"

QWEN_ID = "Qwen/Qwen3-4B-Instruct-2507"

os.makedirs("data", exist_ok=True); os.makedirs("figures", exist_ok=True)
def savefig(name):
    plt.tight_layout(); plt.savefig(f"figures/{name}.png", dpi=200, bbox_inches="tight"); plt.show()
UNIVERSE
""")

# ---------------------------------------------------------------- 1. data
md("""
## 1. Data collection
Every source is cached to `data/` so re-running is fast. Every step is wrapped so that one failed source doesn't stop the notebook.
### 1a. Market data (Yahoo Finance)
""")
code(r"""
import yfinance as yf
px_path = "data/prices.csv"
if os.path.exists(px_path):
    prices = pd.read_csv(px_path, index_col=0, parse_dates=True)
else:
    raw = yf.download(TICKERS + BENCHMARKS, start=START, end=END, auto_adjust=True, progress=False)
    prices = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw
    prices = prices.dropna(how="all").ffill()
    prices.to_csv(px_path)
returns = prices.pct_change().dropna(how="all")
print(prices.shape, prices.index.min().date(), "->", prices.index.max().date())
prices.tail(3)
""")

md("### 1b. Corporate disclosures: latest 10-K from SEC EDGAR (free API)")
code(r"""
from bs4 import BeautifulSoup
SEC_HEADERS = {"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"}

def sec_get(url):
    r = requests.get(url, headers=SEC_HEADERS, timeout=60); time.sleep(0.25)  # stay below SEC's 10 req/s limit
    r.raise_for_status(); return r

def latest_10k_text(ticker, cik_map):
    cik = cik_map[ticker]
    sub = sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()
    rec = sub["filings"]["recent"]
    for form, acc, doc, date in zip(rec["form"], rec["accessionNumber"], rec["primaryDocument"], rec["filingDate"]):
        if form == "10-K":
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}"
            soup = BeautifulSoup(sec_get(url).text, "html.parser")
            for t in soup.find_all(["ix:header", "script", "style"]): t.decompose()
            return date, url, re.sub(r"\s+", " ", soup.get_text(" "))
    raise ValueError("no 10-K found")

disc_path = "data/disclosures_raw.json"
if os.path.exists(disc_path):
    disclosures = json.load(open(disc_path))
else:
    disclosures = {}
    try:
        cik_map = {v["ticker"]: int(v["cik_str"]) for v in sec_get("https://www.sec.gov/files/company_tickers.json").json().values()}
        for t in TICKERS:
            try:
                date, url, text = latest_10k_text(t, cik_map)
                disclosures[t] = {"source": f"10-K {date}", "url": url, "text": text}
                print(f"{t}: 10-K {date}, {len(text):,} chars")
            except Exception as e:
                print(f"{t}: EDGAR failed -> {e}")
    except Exception as e:
        print("EDGAR unavailable (check SEC_USER_AGENT):", e)
    json.dump(disclosures, open(disc_path, "w"))
print(len(disclosures), "companies with 10-K text")
""")

md("""
### 1c. (Optional) Company sustainability / ESG report PDFs
Upload PDFs named `TICKER.pdf` (for example `XOM.pdf`) to an `esg_reports/` folder. They're added to the disclosure corpus. This uses the same `pymupdf` approach as in class.
""")
code(r"""
import fitz  # pymupdf
os.makedirs("esg_reports", exist_ok=True)
for f in os.listdir("esg_reports"):
    t = f.split(".")[0].upper()
    if f.lower().endswith(".pdf") and t in TICKERS:
        text = " ".join(page.get_text() for page in fitz.open(os.path.join("esg_reports", f)))
        disclosures.setdefault(t, {"source": "", "url": "", "text": ""})
        disclosures[t]["text"] += " " + re.sub(r"\s+", " ", text)
        disclosures[t]["source"] += " + ESG report"
        print(f"added ESG report for {t}: {len(text):,} chars")
""")

md("### 1d. ESG news and controversies (GDELT global news API + Yahoo Finance news)")
code(r"""
CONTROVERSY_TERMS = ("(lawsuit OR fine OR spill OR emissions OR pollution OR strike OR discrimination "
                     "OR fraud OR investigation OR greenwashing OR layoffs OR safety OR climate)")

def gdelt_news(name):
    params = {"query": f'"{name}" {CONTROVERSY_TERMS} sourcelang:english', "mode": "ArtList",
              "format": "json", "maxrecords": 75, "timespan": "3months", "sort": "DateDesc"}
    r = requests.get("https://api.gdeltproject.org/api/v2/doc/doc", params=params, timeout=60)
    arts = r.json().get("articles", []) if r.ok and r.text.strip().startswith("{") else []
    return [{"title": a["title"], "url": a["url"], "date": a.get("seendate", "")[:8], "source": a.get("domain", "")} for a in arts]

def yahoo_news(ticker):
    out = []
    for it in (yf.Ticker(ticker).news or []):
        c = it.get("content", it)            # yfinance changed formats; handle both
        title = c.get("title")
        if title:
            url = (c.get("canonicalUrl") or {}).get("url") or c.get("link", "")
            out.append({"title": title, "url": url, "date": str(c.get("pubDate", c.get("providerPublishTime", "")))[:10],
                        "source": (c.get("provider") or {}).get("displayName") or c.get("publisher", "Yahoo")})
    return out

news_path = "data/news.csv"
if os.path.exists(news_path):
    news = pd.read_csv(news_path)
else:
    rows = []
    for t, name in zip(UNIVERSE.ticker, UNIVERSE.name):
        items = []
        try: items += gdelt_news(name)
        except Exception as e: print(t, "GDELT failed:", e)
        try: items += yahoo_news(t)
        except Exception as e: print(t, "Yahoo news failed:", e)
        for it in items: rows.append({"ticker": t, **it})
        print(f"{t}: {len(items)} headlines"); time.sleep(6)   # GDELT asks for at most 1 request per 5 s
    news = pd.DataFrame(rows).drop_duplicates(subset=["ticker", "title"])
    news.to_csv(news_path, index=False)
news.groupby("ticker").size().rename("headlines").to_frame().T
""")

md("""
### 1e. Third-party ESG ratings (for validating our scores)
First we try Yahoo Finance's Sustainalytics fields. If those are empty, upload a Kaggle ESG ratings CSV (for example *"Public Company ESG Ratings Dataset"*) as `data/esg_ratings.csv` with columns `ticker` and `total_score` (or `total_esg`).
""")
code(r"""
def yahoo_esg(t):
    s = yf.Ticker(t).sustainability
    if s is None or s.empty: return None
    s = s.iloc[:, 0]
    return {"ticker": t, "third_party_esg_risk": s.get("totalEsg"), "highest_controversy": s.get("highestControversy")}

third = []
for t in TICKERS:
    try:
        r = yahoo_esg(t)
        if r: third.append(r)
    except Exception: pass
third = pd.DataFrame(third)

if os.path.exists("data/esg_ratings.csv"):
    k = pd.read_csv("data/esg_ratings.csv"); k.columns = [c.lower() for c in k.columns]
    k["ticker"] = k["ticker"].str.upper()
    col = next(c for c in ["total_score", "total_esg", "totalesg", "esg_score"] if c in k.columns)
    third = k[k.ticker.isin(TICKERS)][["ticker", col]].rename(columns={col: "third_party_esg_score"})
print("third-party ratings found for", len(third), "companies")
third
""")

# ---------------------------------------------------------------- 2. preprocessing
md("""
## 2. Preprocessing
Here we fix the weaknesses of the class RAG lab:
- We split text on **sentence boundaries** instead of fixed 500-character cuts that break words.
- We **remove duplicate** text.
- We keep only ESG-relevant sentences.
- We **tag every sentence with ticker and source** so the agent can cite its evidence.
""")
code(r"""
ESG_KEYWORDS = re.compile(r"emission|climate|carbon|greenhouse|renewable|net.zero|water|waste|pollut|environment|"
    r"sustainab|biodivers|recycl|diversity|inclusion|employee|workforce|safety|human rights|community|privacy|"
    r"labor|labour|supply chain|board of directors|governance|ethic|compliance|brib|corrupt|executive compensation|"
    r"cybersecurity|whistleblow|litigation|regulat", re.I)

def to_sentences(text):
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    return [s.strip() for s in sents if 60 <= len(s.strip()) <= 450]

rows = []
for t, d in disclosures.items():
    sents = list(dict.fromkeys(s for s in to_sentences(d["text"]) if ESG_KEYWORDS.search(s)))  # ordered de-dup
    if len(sents) > MAX_SENTENCES_PER_COMPANY:
        sents = random.Random(42).sample(sents, MAX_SENTENCES_PER_COMPANY)
    rows += [{"ticker": t, "source": d["source"], "url": d["url"], "text": s} for s in sents]
sentences = pd.DataFrame(rows, columns=["ticker", "source", "url", "text"])
news["title"] = news["title"].astype(str).str.strip()
print(f"{len(sentences):,} ESG-relevant disclosure sentences | {len(news):,} headlines")
sentences.groupby("ticker").size().rename("sentences").to_frame().T
""")

# ---------------------------------------------------------------- 3. EDA
md("## 3. Exploratory market analysis")
code(r"""
def perf_stats(r, rf=RISK_FREE):
    r = r.dropna(); n = len(r) / 252
    wealth = (1 + r).cumprod()
    cagr = wealth.iloc[-1] ** (1 / n) - 1
    vol = r.std() * np.sqrt(252)
    sharpe = (r.mean() * 252 - rf) / vol if vol else np.nan
    mdd = (wealth / wealth.cummax() - 1).min()
    return pd.Series({"CAGR": cagr, "Volatility": vol, "Sharpe": sharpe, "Max Drawdown": mdd})

fin = returns[TICKERS].apply(perf_stats).T
spy = returns["SPY"]
fin["Beta"] = [returns[t].cov(spy) / spy.var() for t in TICKERS]
fin = fin.join(UNIVERSE.set_index("ticker")["sector"])
display(fin.style.format({"CAGR": "{:.1%}", "Volatility": "{:.1%}", "Sharpe": "{:.2f}", "Max Drawdown": "{:.1%}", "Beta": "{:.2f}"}))

fig, ax = plt.subplots(1, 2, figsize=(15, 5))
(prices[TICKERS + BENCHMARKS] / prices[TICKERS + BENCHMARKS].bfill().iloc[0]).plot(ax=ax[0], legend=False, alpha=.8)
ax[0].set_title("Growth of $1 (universe and benchmarks)"); ax[0].set_ylabel("x initial")
sns.scatterplot(data=fin, x="Volatility", y="CAGR", hue="sector", s=120, ax=ax[1])
for t, r in fin.iterrows(): ax[1].annotate(t, (r.Volatility, r.CAGR), xytext=(4, 4), textcoords="offset points")
ax[1].set_title("Risk vs return by sector"); ax[1].legend(fontsize=8)
savefig("01_market_overview")

plt.figure(figsize=(9, 7))
sns.heatmap(returns[TICKERS].corr(), cmap="RdBu_r", center=0, annot=True, fmt=".1f", annot_kws={"size": 7})
plt.title("Return correlation"); savefig("02_correlation")
""")

# ---------------------------------------------------------------- 4. specialist models
md("""
## 4. Specialist Hugging Face models (the agent's "measuring instruments")
| Model | Task |
|---|---|
| `yiyanghkust/finbert-esg` | Labels each sentence as Environmental / Social / Governance / None |
| `climatebert/distilroberta-base-climate-detector` | Is this sentence a climate claim? |
| `climatebert/distilroberta-base-climate-sentiment` | Does the climate claim describe a risk, a neutral fact or an opportunity? |
| `ProsusAI/finbert` | Financial tone of news headlines (positive / negative / neutral) |
""")
code(r"""
import torch
from transformers import pipeline
DEVICE = 0 if torch.cuda.is_available() else -1
print("GPU:", torch.cuda.get_device_name(0) if DEVICE == 0 else "none (CPU, slower)")

def classify(model_id, texts, batch_size=32):
    clf = pipeline("text-classification", model=model_id, device=DEVICE, truncation=True, max_length=512)
    out = clf(list(texts), batch_size=batch_size)
    del clf; torch.cuda.empty_cache()
    return [o["label"] for o in out], [o["score"] for o in out]

S = sentences["text"].tolist()
sentences["esg_label"], sentences["esg_conf"] = classify("yiyanghkust/finbert-esg", S)
sentences["climate"], _ = classify("climatebert/distilroberta-base-climate-detector", S)
sentences["climate_tone"], _ = classify("climatebert/distilroberta-base-climate-sentiment", S)
sentences["climate"] = sentences["climate"].str.lower().eq("yes")
sentences["climate_tone"] = sentences["climate_tone"].str.lower()

N = news["title"].tolist()
news["esg_label"], _ = classify("yiyanghkust/finbert-esg", N)
news["tone"], news["tone_conf"] = classify("ProsusAI/finbert", N)
news["tone"] = news["tone"].str.lower()
sentences.to_csv("data/sentences_scored.csv", index=False); news.to_csv("data/news_scored.csv", index=False)
sentences.sample(5, random_state=1)[["ticker", "text", "esg_label", "climate", "climate_tone"]]
""")

# ---------------------------------------------------------------- 5. scoring
md("""
## 5. ESG scoring and the greenwashing gap
A transparent, explainable formula, which is important for regulators:
- **Disclosure depth:** share of a company's sentences that are substantive E/S/G content.
- **Climate posture:** among climate claims, the share framed as *opportunity* (green talk).
- **Controversy index:** share of ESG-related news that is negative, weighted by how much of it there is.
- **Agent ESG score (0-100)** = 40% disclosure depth + 20% climate posture + 40% (1 - controversy). Each part is percentile-ranked across the universe.
- **Greenwashing flag:** strong green claims (top half) **and** high controversy (top 40%). In other words, the company *says* a lot but the news shows problems.
""")
code(r"""
def build_scores(sentences, news):
    g = sentences.groupby("ticker")
    df = pd.DataFrame({
        "n_sentences": g.size(),
        "disclosure_depth": g["esg_label"].apply(lambda s: (s != "None").mean()),
        "E_share": g["esg_label"].apply(lambda s: (s == "Environmental").mean()),
        "S_share": g["esg_label"].apply(lambda s: (s == "Social").mean()),
        "G_share": g["esg_label"].apply(lambda s: (s == "Governance").mean()),
        "climate_share": g["climate"].mean(),
    })
    clim = sentences[sentences.climate]
    tone = clim.groupby("ticker")["climate_tone"].value_counts().unstack(fill_value=0)
    for c in ["opportunity", "risk", "neutral"]:
        if c not in tone: tone[c] = 0
    df["opportunity_ratio"] = (tone["opportunity"] / (tone["opportunity"] + tone["risk"]).replace(0, np.nan)).reindex(df.index).fillna(0.5)
    df["green_claims"] = df["climate_share"] * df["opportunity_ratio"]

    esg_news = news[news.esg_label != "None"] if (news.esg_label != "None").sum() >= 20 else news
    ng = esg_news.groupby("ticker")
    nn = pd.DataFrame({"n_esg_news": ng.size(), "n_negative": ng["tone"].apply(lambda s: (s == "negative").sum())})
    nn["negative_share"] = nn.n_negative / nn.n_esg_news
    df = df.join(nn, how="outer").fillna({"n_esg_news": 0, "n_negative": 0, "negative_share": 0})
    df["controversy_index"] = df.negative_share * np.log1p(df.n_negative)

    pct = lambda s: s.rank(pct=True)
    df["claims_pct"] = pct(df.green_claims.fillna(0))
    df["controversy_pct"] = pct(df.controversy_index)
    df["esg_score"] = 100 * (0.4 * pct(df.disclosure_depth.fillna(0)) + 0.2 * pct(df.opportunity_ratio.fillna(.5))
                             + 0.4 * (1 - df.controversy_pct))
    df["greenwashing_gap"] = df.claims_pct + df.controversy_pct - 1      # > 0 means "says more than it does"
    df["greenwashing_flag"] = (df.claims_pct >= 0.5) & (df.controversy_pct >= 0.6)
    df["rating"] = np.select([df.greenwashing_flag, df.esg_score >= 65, df.esg_score >= 40],
                             ["REVIEW - greenwashing risk", "ESG Leader", "Average"], "ESG Laggard")
    return df.join(UNIVERSE.set_index("ticker")[["name", "sector"]])

scores = build_scores(sentences, news).sort_values("esg_score", ascending=False)
scores.to_csv("data/esg_scores.csv")
scores[["name", "sector", "esg_score", "disclosure_depth", "green_claims", "controversy_index", "greenwashing_gap", "rating"]].round(3)
""")

code(r"""
fig, ax = plt.subplots(1, 2, figsize=(16, 6), gridspec_kw={"width_ratios": [1, 1.2]})
sns.heatmap(scores[["E_share", "S_share", "G_share", "climate_share", "negative_share"]].rename(
    columns={"E_share": "Environmental", "S_share": "Social", "G_share": "Governance", "climate_share": "Climate claims",
             "negative_share": "Negative ESG news"}), annot=True, fmt=".0%", cmap="YlGnBu", ax=ax[0])
ax[0].set_title("ESG profile of disclosures and news")
colors = scores.rating.map({"ESG Leader": "#2a9d8f", "Average": "#8d99ae", "ESG Laggard": "#e76f51", "REVIEW - greenwashing risk": "#d62828"})
ax[1].scatter(scores.claims_pct, scores.controversy_pct, s=scores.esg_score * 6, c=colors, alpha=.8, edgecolor="k")
for t, r in scores.iterrows(): ax[1].annotate(t, (r.claims_pct, r.controversy_pct), xytext=(6, 4), textcoords="offset points")
ax[1].axvline(.5, ls="--", c="grey"); ax[1].axhline(.6, ls="--", c="grey")
ax[1].set_xlim(-0.02, 1.12); ax[1].set_ylim(-0.12, 1.18)   # headroom so quadrant labels don't cover points
for x, y, txt in [(.75, .97, "GREENWASHING RISK\n(says a lot, problems in news)"), (.25, .97, "Quiet & controversial"),
                  (.75, .05, "Credible ESG leaders"), (.25, .05, "Low profile")]:
    ax[1].text(x, y, txt, ha="center", va="top" if y > .5 else "bottom", fontsize=9, color="grey", transform=ax[1].transAxes)
ax[1].set_xlabel("Green claims (percentile)"); ax[1].set_ylabel("Controversy (percentile)")
ax[1].set_title("Greenwashing quadrant: says vs does (bubble size = ESG score)")
savefig("03_esg_profile_and_greenwashing")

plt.figure(figsize=(10, 5))
sns.barplot(x=scores.index, y=scores.esg_score, palette=colors.tolist())
plt.title("Agent ESG score (0-100) and rating"); plt.ylabel("score"); savefig("04_esg_score_ranking")

if len(third):
    v = scores.join(third.set_index("ticker"), how="inner")
    col = [c for c in v.columns if c.startswith("third_party")][0]
    rho = v[["esg_score", col]].corr(method="spearman").iloc[0, 1]
    plt.figure(figsize=(7, 5)); sns.regplot(data=v, x=col, y="esg_score")
    for t, r in v.iterrows(): plt.annotate(t, (r[col], r.esg_score))
    plt.title(f"Validation: agent score vs third-party ({col}), Spearman rho = {rho:.2f}")
    savefig("05_validation_vs_third_party")
    print("Note: Sustainalytics totalEsg is a RISK score (lower = better), so a negative rho means agreement.")
""")

# ---------------------------------------------------------------- 6. portfolio
md("""
## 6. ESG-tilted portfolio and backtest
- **Equal-weight universe:** the baseline.
- **ESG-tilted:** weights proportional to (ESG score)^2, with greenwashing-flagged names and ESG laggards excluded and a 15% cap per stock.
- Compared with the **S&P 500 (SPY)** and **iShares ESG Aware ETF (ESGU)**.
""")
code(r"""
def esg_weights(scores, exclude=(), cap=0.15):
    eligible = scores[~scores.greenwashing_flag & (scores.rating != "ESG Laggard") & ~scores.index.isin(exclude)]
    w = eligible.esg_score ** 2; w = w / w.sum()
    for _ in range(20):                                   # iterative cap and redistribute
        over = w > cap
        if not over.any(): break
        excess = (w[over] - cap).sum(); w[over] = cap
        w[~over] += excess * w[~over] / w[~over].sum()
    return w.sort_values(ascending=False)

def backtest(weights):
    r = returns[weights.index].fillna(0) @ weights
    return r

weights = esg_weights(scores)
port = pd.DataFrame({
    "ESG-tilted (agent)": backtest(weights),
    "Equal-weight universe": returns[TICKERS].mean(axis=1),
    "S&P 500 (SPY)": returns["SPY"],
    "ESG ETF (ESGU)": returns["ESGU"],
}).dropna()
stats = port.apply(perf_stats).T
stats["Portfolio ESG score"] = [ (weights * scores.esg_score.reindex(weights.index)).sum(), scores.esg_score.mean(), np.nan, np.nan]
display(stats.style.format({"CAGR": "{:.1%}", "Volatility": "{:.1%}", "Sharpe": "{:.2f}", "Max Drawdown": "{:.1%}", "Portfolio ESG score": "{:.0f}"}))

fig, ax = plt.subplots(1, 2, figsize=(16, 5), gridspec_kw={"width_ratios": [2, 1]})
(1 + port).cumprod().plot(ax=ax[0]); ax[0].set_title("Backtest: growth of $1"); ax[0].set_ylabel("x initial")
weights.plot.barh(ax=ax[1], color="#2a9d8f"); ax[1].invert_yaxis(); ax[1].set_title("Recommended ESG-tilted weights")
ax[1].xaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:.0%}"))
savefig("06_backtest_and_weights")
excluded = scores.index.difference(weights.index).tolist()
print("Excluded by the agent's rules:", excluded)
""")

# ---------------------------------------------------------------- 7. retrieval
md("""
## 7. Evidence retrieval (RAG) with `BAAI/bge-small-en-v1.5`
This is the vector search from the class lab, using a newer and stronger embedding model. It lets the agent **cite the exact sentence** behind every claim.
""")
code(r"""
from sentence_transformers import SentenceTransformer
embedder = SentenceTransformer("BAAI/bge-small-en-v1.5", device="cuda" if DEVICE == 0 else "cpu")
evidence = pd.concat([
    sentences.assign(kind="disclosure")[["ticker", "kind", "source", "url", "text", "esg_label"]],
    news.assign(kind="news", text=news.title)[["ticker", "kind", "source", "url", "text", "esg_label", "tone", "date"]],
], ignore_index=True)
evidence_emb = embedder.encode(evidence.text.tolist(), batch_size=64, normalize_embeddings=True, show_progress_bar=True)
BGE_QUERY = "Represent this sentence for searching relevant passages: "

def retrieve(query, ticker=None, k=5, kind=None):
    q = embedder.encode(BGE_QUERY + query, normalize_embeddings=True)
    mask = np.ones(len(evidence), bool)
    if ticker: mask &= (evidence.ticker == ticker.upper()).values
    if kind: mask &= (evidence.kind == kind).values
    idx = np.where(mask)[0]
    top = idx[np.argsort(-(evidence_emb[idx] @ q))[:k]]
    return evidence.iloc[top].assign(similarity=(evidence_emb[top] @ q).round(3))

retrieve("greenhouse gas emissions reduction targets", "XOM")[["kind", "source", "text", "similarity"]]
""")

# ---------------------------------------------------------------- 8. agent
md("""
## 8. The agent: `Qwen3-4B-Instruct-2507` + `smolagents`
Qwen3-4B-Instruct-2507 is a 4-billion-parameter instruction-tuned model with a 256K-token context window and native tool calling. It fits on a free T4 GPU.
We give it **tools**. The agent decides on its own which tools to call, in which order, and how to combine the results. This is the step from "a pipeline" to **agentic AI**.
""")
code(r"""
from smolagents import CodeAgent, TransformersModel, tool

def _js(x): return json.dumps(x, default=lambda o: round(float(o), 4) if isinstance(o, (np.floating, float)) else str(o), indent=1)

@tool
def list_universe() -> str:
    "Returns the investment universe: ticker, company name, sector, ESG score and rating, sorted best to worst."
    return _js(scores.reset_index()[["ticker", "name", "sector", "esg_score", "rating"]].round(1).to_dict("records"))

@tool
def get_esg_profile(ticker: str) -> str:
    '''Returns the ESG scorecard of one company: disclosure depth, E/S/G mix, climate claims, controversy, greenwashing gap and rating.
    Args:
        ticker: stock ticker, e.g. "XOM"
    '''
    return _js(scores.loc[ticker.upper()].round(3).to_dict())

@tool
def search_evidence(ticker: str, query: str) -> str:
    '''Semantic search over the company's 10-K / ESG report sentences and news headlines. Use it to cite evidence.
    Args:
        ticker: stock ticker, e.g. "TSLA"
        query: what to look for, e.g. "worker safety incidents" or "net zero target"
    '''
    return _js(retrieve(query, ticker, k=5)[["kind", "source", "text", "similarity"]].to_dict("records"))

@tool
def get_controversies(ticker: str) -> str:
    '''Returns up to 8 recent negative ESG-related news headlines for a company.
    Args:
        ticker: stock ticker
    '''
    n = news[(news.ticker == ticker.upper()) & (news.tone == "negative")].head(8)
    return _js(n[["date", "source", "title", "esg_label"]].to_dict("records"))

@tool
def get_financials(ticker: str) -> str:
    '''Returns 5-year financial performance of a stock: CAGR, volatility, Sharpe ratio, max drawdown, beta.
    Args:
        ticker: stock ticker
    '''
    return _js(fin.loc[ticker.upper()].to_dict())

@tool
def backtest_esg_portfolio(exclude_tickers: str) -> str:
    '''Builds the ESG-tilted portfolio (optionally excluding more tickers) and backtests it against the S&P 500.
    Args:
        exclude_tickers: comma-separated tickers to exclude in addition to the default rules, or "" for none
    '''
    ex = [t.strip().upper() for t in exclude_tickers.split(",") if t.strip()]
    w = esg_weights(scores, exclude=ex)
    s = perf_stats(backtest(w)); b = perf_stats(returns["SPY"])
    return _js({"weights": w.round(3).to_dict(), "portfolio": s.round(3).to_dict(), "sp500": b.round(3).to_dict()})

TOOLS = [list_universe, get_esg_profile, search_evidence, get_controversies, get_financials, backtest_esg_portfolio]
""")

code(r"""
llm = TransformersModel(model_id=QWEN_ID, device_map="auto", torch_dtype="auto", max_new_tokens=2048)
agent = CodeAgent(tools=TOOLS, model=llm, max_steps=12, additional_authorized_imports=["json"])
""")

code(r"""
TASK = '''You are the ESG analyst agent of a sustainable equity fund, preparing for the investment committee.
1. Review the universe and identify the top 3 ESG leaders and every company flagged for greenwashing risk.
2. For each flagged company, inspect its ESG profile and controversies, and cite at least one piece of evidence.
3. Check the financial cost or benefit of the ESG-tilted portfolio versus the S&P 500.
4. Final answer: an investment committee memo with sections Summary, Leaders, Greenwashing watch-list (with evidence),
   Portfolio recommendation (weights, return/risk vs S&P 500), Risks & limitations. Cite tickers and numbers.'''
try:
    memo = agent.run(TASK)
except Exception as e:
    print("Agent run failed:", e); memo = None
print(memo)
""")

md("""
### 8b. Single-company deep dive (good for the live demo)
""")
code(r"""
try:
    print(agent.run("Should the fund keep or exclude XOM? Compare its green claims to its controversies, cite evidence, "
                    "and state the financial impact of excluding it from the ESG portfolio. Answer in 150 words."))
except Exception as e:
    print("Agent run failed:", e)
""")

md("""
### 8c. Fallback: direct Qwen memo (if the agent loop fails on a small GPU)
The same Qwen3 model writes the memo from the computed scorecard in one step. This works like the class RAG lab, but with an instruction-tuned model instead of distilgpt2.
""")
code(r"""
from transformers import AutoTokenizer, AutoModelForCausalLM
if not memo:
    tok = getattr(llm, "tokenizer", None) or AutoTokenizer.from_pretrained(QWEN_ID)
    qwen = getattr(llm, "model", None) or AutoModelForCausalLM.from_pretrained(QWEN_ID, torch_dtype="auto", device_map="auto")
    flagged = scores[scores.greenwashing_flag].index.tolist()
    ev = "\n".join(f"[{t}] {row.text} ({row.source})" for t in flagged for _, row in retrieve("controversy lawsuit emissions", t, 2).iterrows())
    prompt = (f"ESG scorecard:\n{scores[['name','esg_score','green_claims','controversy_index','rating']].round(2).to_string()}\n\n"
              f"Evidence:\n{ev}\n\nPortfolio vs benchmarks:\n{stats.round(3).to_string()}\n\nWeights:\n{weights.round(3).to_string()}\n\n"
              + TASK)
    msgs = [{"role": "user", "content": prompt}]
    ids = tok.apply_chat_template(msgs, add_generation_prompt=True, return_tensors="pt").to(qwen.device)
    out = qwen.generate(ids, max_new_tokens=1200, temperature=0.7, top_p=0.8, do_sample=True)
    memo = tok.decode(out[0][ids.shape[1]:], skip_special_tokens=True)
    print(memo)
open("IC_memo.md", "w").write(str(memo))
""")

# ---------------------------------------------------------------- 9. business value
md("""
## 9. Business value
The figures below are **assumptions**. Edit them to match your audience.
""")
code(r"""
ANALYST_HOURS_PER_COMPANY = 6       # manual read of 10-K, ESG report and news
ANALYST_COST_PER_HOUR = 95          # USD, fully loaded
COMPANIES_COVERED_PER_YEAR = 300 * 4  # 300 holdings reviewed quarterly
AGENT_MINUTES_PER_COMPANY = 2
manual = ANALYST_HOURS_PER_COMPANY * ANALYST_COST_PER_HOUR * COMPANIES_COVERED_PER_YEAR
hours_saved = COMPANIES_COVERED_PER_YEAR * (ANALYST_HOURS_PER_COMPANY - AGENT_MINUTES_PER_COMPANY / 60)
value = pd.Series({
    "Manual review cost / year ($)": manual,
    "Analyst hours saved / year": hours_saved,
    "Cost saved / year ($)": hours_saved * ANALYST_COST_PER_HOUR,
    "Speed-up (x)": ANALYST_HOURS_PER_COMPANY * 60 / AGENT_MINUTES_PER_COMPANY,
    "ESG-tilt excess CAGR vs S&P 500": stats.loc["ESG-tilted (agent)", "CAGR"] - stats.loc["S&P 500 (SPY)", "CAGR"],
    "ESG-tilt Sharpe minus S&P 500 Sharpe": stats.loc["ESG-tilted (agent)", "Sharpe"] - stats.loc["S&P 500 (SPY)", "Sharpe"],
})
value.apply(lambda v: f"{v:,.2f}")
""")

md("""
## 10. Limitations and risks (discuss these in the video)
- **Hallucination:** the LLM can invent facts. We reduce this by grounding it in tools and requiring it to cite evidence. A human still reviews the memo.
- **Self-reported data:** 10-Ks and ESG reports are written by the companies themselves, which is exactly where greenwashing happens.
- **News coverage bias:** large, well-known companies get more news coverage. GDELT only covers about the last 3 months.
- **No standard ESG definition:** frameworks such as SASB, GRI and ISSB, and providers such as MSCI and Sustainalytics, disagree.
- **Backtest caveats:** current scores are applied to past returns (look-ahead bias); the universe is small; the period is short; there are no transaction costs.
- **Model limits:** a 4B model is small. FinBERT-ESG and ClimateBERT were trained on specific corpora and can misread sarcasm or legal language.
- **Regulation:** EU SFDR and the SEC fund-names rule require explainable ESG claims and human oversight. That's why the scoring formula is transparent and every flag carries evidence.
""")

code(r"""
# Export figures and data for the slides
import shutil
shutil.make_archive("esg_figures", "zip", "figures")
try:
    from google.colab import files; files.download("esg_figures.zip"); files.download("IC_memo.md")
except Exception:
    print("Saved esg_figures.zip and IC_memo.md")
""")

nb = nbf.v4.new_notebook(cells=cells, metadata={
    "kernelspec": {"name": "python3", "display_name": "Python 3"},
    "accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"}})
nbf.write(nb, "ESG_Analyst_Agent.ipynb")
print("wrote ESG_Analyst_Agent.ipynb with", len(cells), "cells")
