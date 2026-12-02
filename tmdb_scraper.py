import os, sys, json, time, datetime as dt
from pathlib import Path

import requests
import pandas as pd

# ------------------------- config -------------------------
BASE = "https://api.themoviedb.org/3"
DATA = Path("data"); RAW = DATA / "raw"
YEARS = range(1990, 2026)        # one discover query per year (500-page cap per query)
PAGES_PER_YEAR = 20              # 20 movies/page -> up to 400 ids per year (~14k total)
MIN_VOTES = 20                   # keeps movies whose vote_average is meaningful
SLEEP = 1.0                      # seconds between requests (homework requirement)

KEY = os.environ.get("TMDB_API_KEY", "")
sess = requests.Session()
if len(KEY) > 40:                # v4 read-access token (JWT)
    sess.headers["Authorization"] = f"Bearer {KEY}"
    AUTH = {}
else:                            # v3 api key
    AUTH = {"api_key": KEY}


def get(path, **params):
    """GET with 1 s politeness delay, retry on 429/5xx. Returns dict or None (404)."""
    for attempt in range(5):
        time.sleep(SLEEP)
        try:
            r = sess.get(f"{BASE}{path}", params={**AUTH, **params}, timeout=30)
        except requests.RequestException as e:
            print("network error:", e); time.sleep(5 * (attempt + 1)); continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", 10))); continue
        if r.status_code >= 500:
            time.sleep(5 * (attempt + 1)); continue
        r.raise_for_status()
    raise RuntimeError(f"Failed: {path}")


# ------------------------- stage 1: ids -------------------------
def collect_ids():
    DATA.mkdir(exist_ok=True)
    f = DATA / "ids.csv"
    done = pd.read_csv(f) if f.exists() else pd.DataFrame(columns=["id", "year"])
    seen_years = {y: (done.year == y).sum() for y in YEARS}
    rows = done.to_dict("records")
    for y in YEARS:
        if seen_years[y] >= PAGES_PER_YEAR * 20 * 0.9:   # year already collected
            continue
        ids = []
        for p in range(1, PAGES_PER_YEAR + 1):
            d = get("/discover/movie", primary_release_year=y, page=p,
                    sort_by="popularity.desc", **{"vote_count.gte": MIN_VOTES},
                    include_adult="false", language="en-US")
            if not d or not d["results"]:
                break
            ids += [m["id"] for m in d["results"]]
            if p >= d["total_pages"]:
                break
        rows = [r for r in rows if r["year"] != y] + [{"id": i, "year": y} for i in ids]
        pd.DataFrame(rows).drop_duplicates("id").to_csv(f, index=False)
        print(f"{y}: {len(ids)} ids (total {len(rows)})")


# ------------------------- stage 2: details -------------------------
def compact(d):
    """Keep what we need; drop people's names and other personal data."""
    cr = d.pop("credits", {}) or {}
    d["cast"] = [{"order": c.get("order"), "popularity": c.get("popularity")}
                 for c in cr.get("cast", [])]
    d["directors"] = [{"popularity": c.get("popularity")}
                      for c in cr.get("crew", []) if c.get("job") == "Director"]
    d["crew_size"] = len(cr.get("crew", []))
    kw = d.pop("keywords", {}) or {}
    d["keyword_ids"] = [k["id"] for k in kw.get("keywords", [])]
    d["collected_at"] = dt.date.today().isoformat()
    return d


def fetch_details():
    RAW.mkdir(parents=True, exist_ok=True)
    ids = pd.read_csv(DATA / "ids.csv")["id"].tolist()
    todo = [i for i in ids if not (RAW / f"{i}.json").exists()]
    print(f"{len(todo)} movies to download (~{len(todo)/3600:.1f} h at {SLEEP}s/request)")
    for n, i in enumerate(todo, 1):
        d = get(f"/movie/{i}", language="en-US",
                append_to_response="credits,keywords,release_dates")
        d = {"id": i, "_missing": True} if d is None else compact(d)
        (RAW / f"{i}.json").write_text(json.dumps(d))
        if n % 200 == 0:
            print(f"{n}/{len(todo)}")


# ------------------------- stage 3: parse -------------------------
def us_certification(d):
    for c in (d.get("release_dates") or {}).get("results", []):
        if c["iso_3166_1"] == "US":
            for r in c["release_dates"]:
                if r.get("certification"):
                    return r["certification"]
    return None


def parse_one(d):
    rd = pd.to_datetime(d.get("release_date"), errors="coerce")
    cast_pop = sorted([c["popularity"] or 0 for c in d["cast"]], reverse=True)[:5]
    dir_pop = [c["popularity"] or 0 for c in d["directors"]]
    return {
        "id": d["id"],
        "title": d.get("title"),
        # ---- target ----
        "vote_average": d.get("vote_average"),
        # ---- numeric features ----
        "budget": d.get("budget"),
        "revenue": d.get("revenue"),
        "runtime": d.get("runtime"),
        "popularity": d.get("popularity"),
        "vote_count": d.get("vote_count"),
        "release_year": rd.year, "release_month": rd.month, "release_dow": rd.dayofweek,
        "n_genres": len(d.get("genres", [])),
        "n_prod_companies": len(d.get("production_companies", [])),
        "n_prod_countries": len(d.get("production_countries", [])),
        "n_spoken_languages": len(d.get("spoken_languages", [])),
        "n_keywords": len(d.get("keyword_ids", [])),
        "cast_size": len(d["cast"]),
        "crew_size": d.get("crew_size"),
        "top5_cast_popularity_mean": sum(cast_pop) / len(cast_pop) if cast_pop else None,
        "director_popularity_max": max(dir_pop) if dir_pop else None,
        "n_directors": len(dir_pop),
        "tagline_len": len(d.get("tagline") or ""),
        "overview_len": len(d.get("overview") or ""),
        # ---- binary / categorical ----
        "in_collection": int(d.get("belongs_to_collection") is not None),
        "has_homepage": int(bool(d.get("homepage"))),
        "is_english": int(d.get("original_language") == "en"),
        "original_language": d.get("original_language"),
        "us_certification": us_certification(d),
        "genres": "|".join(g["name"] for g in d.get("genres", [])),
        "collected_at": d.get("collected_at"),
    }


def parse():
    recs = []
    for f in RAW.glob("*.json"):
        d = json.loads(f.read_text())
        if not d.get("_missing"):
            recs.append(parse_one(d))
    df = pd.DataFrame(recs)

    # genre one-hot columns
    g = df["genres"].str.get_dummies("|").add_prefix("genre_")
    df = pd.concat([df, g], axis=1)

    # TMDB uses 0 for "unknown" budget/revenue/runtime -> make them NaN
    for c in ["budget", "revenue", "runtime"]:
        df[c] = df[c].replace(0, pd.NA)

    df = df.dropna(subset=["vote_average"]).sort_values("id")
    df.to_csv(DATA / "tmdb_movies.csv", index=False)
    print(df.shape, "->", DATA / "tmdb_movies.csv")
    print(df.isna().mean().sort_values(ascending=False).head(10))


if __name__ == "__main__":
    stage = sys.argv[1] if len(sys.argv) > 1 else ""
    {"ids": collect_ids, "fetch": fetch_details, "parse": parse}.get(
        stage, lambda: print(__doc__))()
