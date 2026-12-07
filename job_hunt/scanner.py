import csv
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from tinyfish import RateLimitError, TinyFish

from job_hunt.dedupe import backup_once, collapse_duplicates, job_key, job_urls
from job_hunt.llm_utils import DEFAULT_AGENT_SDK_MODEL, chat_with_llm
from job_hunt.log import get_logger
from job_hunt.notifier import send_telegram
from job_hunt.pay import NOT_GIVEN, extract_pay, pay_for

logger = get_logger()


class ScoringError(RuntimeError):
    """Raised when the LLM can't be reached or its scoring output can't be parsed.

    run_scan catches this per batch and saves those jobs unscored, so a transient
    LLM problem never silently drops jobs (they'd otherwise be marked seen and
    never retried).
    """


def _telegram_configured(tg: dict) -> bool:
    """True only when Telegram has a real token AND chat_id.

    The shipped config template seeds telegram.token / chat_id with placeholder
    values (e.g. "YOUR_TELEGRAM_BOT_TOKEN"), which are truthy. Treat those — and
    the `your_..._here` env-style placeholders — as unconfigured so the scan
    doesn't try to send to Telegram when it was never actually set up.
    """
    def real(val) -> bool:
        if not isinstance(val, str):
            return bool(val)
        v = val.strip()
        if not v:
            return False
        return not (v.startswith("YOUR_") or v.endswith("_HERE") or v.endswith("_here"))

    return real(tg.get("token")) and real(tg.get("chat_id"))


STATE_FILE = Path("state/seen_jobs.json")
LAST_SCAN_FILE = Path("state/last_scan.json")
JOB_HISTORY_FILE = Path("state/job_history.json")
# Cumulative, status-carrying results shown in the web UI. Unlike last_scan.json
# (which is overwritten each run, for the CLI's `draft N`), this accumulates
# across runs and keeps each job until it's marked applied/not-a-fit or deleted.
RESULTS_FILE = Path("state/results.json")
RESULT_STATUSES = ("new", "applied", "not_applied")
# Jobs whose LLM scoring failed (parse error / model down) wait here to be retried
# on the next scan (or on demand) instead of being dropped or saved unscored.
RESCORE_FILE = Path("state/rescore_queue.json")
MAX_RESCORE_ATTEMPTS = 3

JOB_URL_RE = re.compile(
    r"/(job|jobs|opening|openings|position|positions|vacancy|vacancies|role|roles|apply)"
    r"/[a-zA-Z0-9_%@.-]{4,}",
    re.IGNORECASE,
)
ATS_JOB_RE = re.compile(
    r"(greenhouse\.io/.+/jobs/\d+"
    r"|lever\.co/[^/]+/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
    r"|myworkdayjobs\.com/[^?#]+"
    r"|smartrecruiters\.com/[^/]+/[A-Z0-9]+"
    r"|ashbyhq\.com/[^/]+/[a-f0-9-]{32,})",
    re.IGNORECASE,
)
ATS_LISTING_RE = re.compile(
    r"^https?://(jobs\.lever\.co|boards\.greenhouse\.io|apply\.workable\.com"
    r"|jobs\.smartrecruiters\.com)/[^/?#]+/?(\?.*)?$",
    re.IGNORECASE,
)

DEFAULT_SEARCH_SENIORITY = "senior OR staff OR principal OR lead"
DEFAULT_SEARCH_KEYWORDS = (
    '"data scientist" OR "ML engineer" OR "machine learning engineer" '
    'OR "AI engineer" OR MLOps OR "deep learning"'
)


DEFAULT_SCORE_BATCH_SIZE = 5


def _score_batch_size(config: dict) -> int:
    """How many jobs to score per LLM call. Smaller batches mean a shorter prompt
    and fewer output tokens per call, which weak/local models complete and format
    far more reliably (a large batch is the usual cause of unparseable output).

    Read from config `score_batch_size` (or candidate.score_batch_size), clamped
    to 1–20; defaults to 5.
    """
    raw = config.get("score_batch_size")
    if raw is None:
        raw = config.get("candidate", {}).get("score_batch_size")
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SCORE_BATCH_SIZE
    return max(1, min(20, n))


def build_search_query(domain: str, candidate: dict) -> str:
    seniority = candidate.get("search_seniority") or DEFAULT_SEARCH_SENIORITY
    keywords = candidate.get("search_keywords") or DEFAULT_SEARCH_KEYWORDS
    return f'site:{domain} ({seniority}) ({keywords})'

SCORE_PROMPT = """You are evaluating job postings for a candidate.

CANDIDATE:
{candidate_profile}

RESUME SUMMARY:
{resume_summary}

JOBS TO SCORE:
{jobs_text}

For EACH job, output one block in EXACTLY this format. Separate blocks with a
line containing only three dashes (---). Do not add anything else — no preamble,
no explanations, no markdown.

JOB: 1
SCORE: 0-100
TITLE: extracted job title
STACK: key tech from the posting, comma-separated, max 6 items
LOCATION: where this job is based, from the posting itself, + remote policy (write Unknown if the posting doesn't say; never copy the company's usual locations)
WORTH: yes or no
REASON: one sentence on why it fits or doesn't fit the candidate
---

Scoring: 80-100 near-perfect; 60-79 good fit; 40-59 partial; <40 poor.
Set WORTH to yes only if SCORE is at least {min_score}.
Score every job in the list."""

EXPORT_FIELDS = [
    "Company", "Role", "Pay", "Location", "Application URL",
    "Score (%)", "Stack", "Region", "Reason", "Worth Applying", "Scan Date",
]


def _build_candidate_profile(config: dict) -> str:
    cand = config.get("candidate", {})
    name = cand.get("name", "the candidate")
    profile = cand.get("profile", "")
    seeking = cand.get("seeking", "")
    not_suitable = cand.get("not_suitable", "")

    lines = [f"- {name}"]
    if profile:
        lines.append(f"- {profile}")
    if seeking:
        lines.append(f"- Seeking: {seeking}")
    if not_suitable:
        lines.append(f"- NOT suitable: {not_suitable}")
    return "\n".join(lines)


def is_job_url(url: str) -> bool:
    return bool(JOB_URL_RE.search(url)) or bool(ATS_JOB_RE.search(url))


def is_ats_listing(url: str) -> bool:
    return bool(ATS_LISTING_RE.match(url))


def _host(url: str) -> str:
    try:
        host = urlsplit(url if "//" in url else f"//{url}").hostname or ""
    except ValueError:
        return ""
    return host.lower().removeprefix("www.")


def on_search_domain(url: str, search_domain: str) -> bool:
    """True when ``url`` is on the company's own search domain.

    The web search runs as ``site:<search_domain>``, but search engines treat
    that loosely, especially on shared job sites: a search on one employer's
    Workday tenant (``abrdn.wd3.myworkdayjobs.com``) also returns other
    employers' Workday listings. Only links on the search domain itself, or a
    subdomain of it, belong to the company. A search domain with a path
    (``boards.greenhouse.io/acme``) must also match that path.
    """
    domain = (search_domain or "").strip().lower()
    domain = re.sub(r"^https?://", "", domain).strip("/")
    if not domain:
        return False
    want_host, _, want_path = domain.partition("/")
    want_host = want_host.removeprefix("www.")
    host = _host(url)
    if not host or not (host == want_host or host.endswith("." + want_host)):
        return False
    if want_path:
        path = urlsplit(url).path.lower().strip("/")
        return path == want_path or path.startswith(want_path + "/")
    return True


# Shared job sites where each employer has its own subdomain, so a link on the
# same site but another subdomain is another employer's listing.
_SHARED_JOB_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "icims.com")


def _shared_job_host(host: str) -> str | None:
    for shared in _SHARED_JOB_HOSTS:
        if host == shared or host.endswith("." + shared):
            return shared
    return None


def is_other_employers_listing(url: str, company: dict) -> bool:
    """True for a saved listing that is plainly another employer's: the company
    is searched on a shared job site (one employer per subdomain) and the link
    is on that same site under a different employer's subdomain."""
    domain = str(company.get("search_domain") or "")
    shared = _shared_job_host(_host(domain))
    if not shared or _shared_job_host(_host(url)) != shared:
        return False
    return not on_search_domain(url, domain)


def prune_other_employers(companies: list[dict]) -> int:
    """Take saved listings that belong to another employer off the results list.

    Earlier scans kept every web-search hit under the company searched, so a
    company on a shared job site picked up other employers' listings. Only rows
    still marked "new" are taken off; anything the user marked stays. A copy of
    the list before the first clean-up is kept as
    ``results.pre-other-employers.json``. Returns how many rows were taken off.
    """
    if not RESULTS_FILE.exists():
        return 0
    try:
        rows = json.loads(RESULTS_FILE.read_text())
    except Exception:
        return 0
    if not isinstance(rows, list):
        return 0
    by_name = {c.get("name"): c for c in companies if isinstance(c, dict)}
    kept = []
    for row in rows:
        company = by_name.get(row.get("company")) if isinstance(row, dict) else None
        if (
            company
            and row.get("status", "new") == "new"
            and is_other_employers_listing(str(row.get("url", "")), company)
        ):
            continue
        kept.append(row)
    dropped = len(rows) - len(kept)
    if dropped:
        backup = RESULTS_FILE.with_name(f"{RESULTS_FILE.stem}.pre-other-employers.json")
        if not backup.exists():
            backup.write_text(json.dumps(rows, indent=2))
        RESULTS_FILE.write_text(json.dumps(kept, indent=2))
        logger.info(f"Took {dropped} other employer(s)' listing(s) off the saved results")
    return dropped


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"seen_urls": []}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


_FETCH_URL_DELAY = 2.5


def _fetch_with_ratelimit(tf: TinyFish, urls: list[str], **kwargs):
    for attempt in range(2):
        try:
            resp = tf.fetch.get_contents(urls, **kwargs)
            time.sleep(len(urls) * _FETCH_URL_DELAY)
            return resp
        except RateLimitError:
            logger.warning("Fetch rate-limited — waiting 65s before retry...")
            time.sleep(65)
        except Exception as e:
            logger.error(f"Fetch error for {urls[:1]}: {e}")
            time.sleep(len(urls) * _FETCH_URL_DELAY)
            return None
    return None


def _fetch_links(tf: TinyFish, urls: list[str]) -> dict[str, list[str]]:
    result = {}
    for i in range(0, len(urls), 10):
        batch = urls[i: i + 10]
        resp = _fetch_with_ratelimit(tf, batch, format="markdown", links=True)
        if resp:
            for r in resp.results:
                result[r.url] = r.links
    return result


def discover_job_urls(
    tf: TinyFish, company: dict, seen_urls: set, candidate: dict | None = None
) -> list[dict]:
    found_urls: set[str] = set()
    # Compare by job key (ATS job ID or canonical URL), not the raw string, so a
    # posting we've already handled isn't picked up again under a tracking link,
    # a trailing slash or a different board's URL. See job_hunt/dedupe.py.
    seen_keys = {job_key(u) for u in seen_urls}

    def _is_new(link: str) -> bool:
        return link not in seen_urls and job_key(link) not in seen_keys

    logger.debug(f"  [{company['name']}] Fetching careers page: {company['careers_url']}")
    resp = _fetch_with_ratelimit(tf, [company["careers_url"]], format="markdown", links=True)
    if resp and resp.results:
        links = resp.results[0].links
        direct = [link for link in links if is_job_url(link) and _is_new(link)]
        ats_pages = list({link for link in links if is_ats_listing(link)})
        found_urls.update(direct)
        logger.debug(f"  [{company['name']}] Careers page: {len(direct)} direct job links, {len(ats_pages)} ATS listing pages")

        if ats_pages:
            logger.debug(f"  [{company['name']}] Expanding {len(ats_pages)} ATS listing page(s)...")
            ats_link_map = _fetch_links(tf, ats_pages[:5])
            ats_jobs = 0
            for page_links in ats_link_map.values():
                for link in page_links:
                    if is_job_url(link) and _is_new(link):
                        found_urls.add(link)
                        ats_jobs += 1
            logger.debug(f"  [{company['name']}] ATS expansion: {ats_jobs} additional job links")

    query = build_search_query(company["search_domain"], candidate or {})
    logger.debug(f"  [{company['name']}] Search query: {query}")
    for attempt in range(2):
        try:
            resp = tf.search.query(query, language="en")
            search_new = 0
            off_site = 0
            for r in resp.results:
                if not is_job_url(r.url):
                    continue
                # The search engine treats site: loosely; another site's hit is
                # another employer's listing, not this company's.
                if not on_search_domain(r.url, company["search_domain"]):
                    off_site += 1
                    continue
                if _is_new(r.url):
                    found_urls.add(r.url)
                    search_new += 1
            logger.debug(
                f"  [{company['name']}] Search: {len(resp.results)} results, {search_new} new job URLs"
                + (f", {off_site} on other sites skipped" if off_site else "")
            )
            time.sleep(13)
            break
        except RateLimitError:
            logger.warning(f"  [{company['name']}] Search rate-limited — waiting 60s...")
            time.sleep(62)
        except Exception as e:
            logger.error(f"  [{company['name']}] Search error: {e}")
            time.sleep(13)
            break

    # Several of the links found can be the same posting; keep one per job key.
    unique: dict[str, str] = {}
    for u in sorted(found_urls):
        unique.setdefault(job_key(u), u)
    if len(unique) < len(found_urls):
        logger.debug(
            f"  [{company['name']}] {len(found_urls) - len(unique)} duplicate link(s) "
            "to the same posting dropped"
        )

    new = [
        {
            "url": u,
            "title": u.split("/")[-1].replace("-", " ").title(),
            "snippet": "",
            "company": company["name"],
            "location": company["location"],
            "region": company["region"],
        }
        for u in unique.values()
    ]
    return new


def _fetch_details_batch(tf: TinyFish, batch: list[dict]) -> int:
    """Fetch + enrich one batch (<=10 jobs) in place.

    Returns the number of jobs whose content was fetched, or -1 if the fetch
    call itself failed (jobs are left unenriched but still usable). Kept separate
    from fetch_job_details so run_scan can drive batching itself and checkpoint
    after each batch.
    """
    urls = [j["url"] for j in batch]
    logger.debug(f"    Batch URLs: {[j['title'][:40] for j in batch]}")
    resp = _fetch_with_ratelimit(tf, urls, format="markdown")
    if not resp:
        return -1
    fetched = {r.url: r for r in resp.results}
    got = 0
    for job in batch:
        r = fetched.get(job["url"])
        if r and r.text:
            # Read pay from the whole page before trimming it: salary lines
            # often sit at the end of a long posting.
            job["pay"] = extract_pay(r.text) or ""
            job["content"] = r.text[:3000]
            job["title"] = r.title or job["title"]
            got += 1
            logger.debug(f"      Fetched '{job['title']}' — {len(r.text)} chars")
        else:
            logger.debug(f"      No content for: {job['url']}")
    return got


def fetch_job_details(tf: TinyFish, jobs: list[dict], label: str = "") -> list[dict]:
    total = len(jobs)
    total_batches = (total + 9) // 10
    prefix = f"  [{label}] " if label else "  "
    for i in range(0, total, 10):
        batch = jobs[i: i + 10]
        batch_num = i // 10 + 1
        # INFO (not DEBUG) so the long, rate-limit-paced fetch loop reports live
        # progress instead of going silent for minutes after "fetching details...".
        logger.info(
            f"{prefix}Fetching details: batch {batch_num}/{total_batches} "
            f"({min(i + len(batch), total)}/{total} jobs)..."
        )
        got = _fetch_details_batch(tf, batch)
        if got < 0:
            logger.warning(f"{prefix}Batch {batch_num}/{total_batches} returned no content — keeping URLs unenriched")
        else:
            logger.info(f"{prefix}Batch {batch_num}/{total_batches} done — {got}/{len(batch)} enriched")
    return jobs


# Map the many key spellings a model might emit onto our canonical field names.
_FIELD_ALIASES = {
    "job": "job_number", "job_number": "job_number", "number": "job_number", "num": "job_number",
    "score": "score", "rating": "score",
    "title": "title", "role": "title", "position": "title",
    "stack": "stack", "tech": "stack", "technologies": "stack", "skills": "stack",
    "location": "location_remote", "location_remote": "location_remote",
    "remote": "location_remote", "remote_policy": "location_remote",
    "worth": "worth_applying", "worth_applying": "worth_applying", "apply": "worth_applying",
    "reason": "reason", "why": "reason", "notes": "reason",
}
_TRUTHY = {"yes", "true", "y", "1", "worth applying", "apply", "worth"}
_KV_RE = re.compile(r"^\s*([A-Za-z_#][A-Za-z_ ]*?)\s*[:=]\s*(.*)$")


def _coerce_int(val: object, default: int = 0) -> int:
    m = re.search(r"-?\d+", str(val))
    return int(m.group()) if m else default


def _coerce_bool(val: object) -> bool:
    return str(val).strip().lower() in _TRUTHY


def _normalize_record(rec: dict, fallback_number: int) -> dict:
    """Coerce one raw record into our canonical schema.

    worth_applying is left as None when the model didn't say — the caller then
    derives it from score vs. min_score, so a model that scores well but forgets
    the WORTH line still surfaces the job.
    """
    worth = rec.get("worth_applying")
    return {
        "job_number": _coerce_int(rec.get("job_number", fallback_number), fallback_number),
        "score": max(0, min(100, _coerce_int(rec.get("score", 0)))),
        "title": (str(rec.get("title", "")).strip() or "?"),
        "stack": str(rec.get("stack", "")).strip(),
        "location_remote": str(rec.get("location_remote", "")).strip(),
        "worth_applying": (_coerce_bool(worth) if worth is not None else None),
        "reason": str(rec.get("reason", "")).strip(),
    }


def _parse_block_format(raw: str) -> list[dict]:
    """Parse the documented `KEY: value` block format, tolerantly.

    Unknown lines are ignored; a `---` (or blank-run) separator or a fresh `JOB:`
    line starts a new record. Case-insensitive keys, `:` or `=` accepted.
    """
    records: list[dict] = []
    cur: dict = {}

    def flush() -> None:
        if cur:
            records.append(_normalize_record(cur, len(records) + 1))
            cur.clear()

    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if set(s) <= {"-", "=", "*", "_"} and len(s) >= 3:  # separator rule
            flush()
            continue
        m = _KV_RE.match(s)
        if not m:
            continue
        raw_key = m.group(1).strip().lower().lstrip("#").strip()
        key = _FIELD_ALIASES.get(raw_key)
        if key is None:
            continue
        if key == "job_number" and ("job_number" in cur or "score" in cur):
            flush()  # a new JOB: line begins the next record
        cur[key] = m.group(2).strip()
    flush()
    return records


def _parse_scored_output(raw: str) -> list[dict]:
    """Turn the scorer's raw output into normalized records.

    Tolerant by design so weak local models (e.g. small Ollama models) don't
    silently score nothing: tries a JSON array first (strong models emit one
    even when asked for blocks), then falls back to the `KEY: value` block format.
    """
    start, end = raw.find("["), raw.rfind("]")
    if start != -1 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
            if isinstance(data, list) and data:
                recs = []
                for i, d in enumerate(data, 1):
                    if isinstance(d, dict):
                        aliased = {
                            _FIELD_ALIASES.get(str(k).strip().lower(), str(k).strip().lower()): v
                            for k, v in d.items()
                        }
                        recs.append(_normalize_record(aliased, i))
                if recs:
                    return recs
        except Exception:
            pass
    return _parse_block_format(raw)


def score_jobs(jobs: list[dict], resume: str, config: dict) -> list[dict]:
    if not jobs:
        return []

    jobs_text = "\n\n".join(
        f"JOB {i + 1}:\nCompany: {j['company']} (usually hires in: {j['location']})\n"
        f"Title: {j['title']}\nURL: {j['url']}\n"
        f"Content:\n{j.get('content', j.get('snippet', ''))[:1500]}"
        for i, j in enumerate(jobs)
    )

    min_score = config.get("candidate", {}).get("min_score", 55)
    candidate_profile = _build_candidate_profile(config)

    prompt = SCORE_PROMPT.format(
        candidate_profile=candidate_profile,
        resume_summary=resume[:2500],
        jobs_text=jobs_text,
        min_score=min_score,
    )

    provider = config.get("llm_provider") or "openrouter"
    logger.debug(f"  Scoring {len(jobs)} job(s) via LLM (min_score={min_score})...")
    t0 = time.time()
    try:
        raw = chat_with_llm(
            config,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            feature="scoring",
        )
    except Exception as e:
        # Let the caller's batch handler preserve these jobs unscored rather than
        # losing them: score_jobs returning [] would mark them seen and drop them.
        raise ScoringError(f"{provider} LLM call failed: {e}") from e
    elapsed = time.time() - t0

    scored = _parse_scored_output(raw)
    if not scored:
        # Surface WHAT came back at ERROR level (not DEBUG) so the failure is
        # debuggable from the normal scan log — the output is short here by
        # definition, so printing it is cheap and diagnostic.
        preview = raw.strip()
        logger.error(
            f"  Could not parse any scored jobs from the {provider} LLM output "
            f"({len(raw)} chars). Raw output: {preview[:500]!r}"
        )
        if len(preview) < 20:
            logger.error(
                "  The model returned almost nothing — likely an empty response. "
                "Common causes: a 'reasoning' model that spent its whole token budget "
                "thinking and returned empty content (raise max_tokens or switch to a "
                "non-reasoning model), a small local model that can't follow the scoring "
                "format, or a hit quota / rate limit."
            )
        # Raise so the batch is saved unscored (see caller) instead of silently
        # dropped — a parse failure shouldn't cost us the jobs permanently.
        raise ScoringError(f"{provider} returned unparseable scoring output ({len(raw)} chars)")
    logger.debug(f"  LLM scoring complete in {elapsed:.1f}s — {len(scored)} results parsed")

    results = []
    for item in scored:
        score = item["score"]
        title = item["title"]
        reason = item["reason"]
        # If the model didn't explicitly mark worth, fall back to the threshold —
        # a good score with a missing/garbled WORTH line still surfaces the job.
        worth = item["worth_applying"]
        if worth is None:
            worth = score >= min_score
        logger.debug(f"    [{score:3d}] {title} — {reason[:80]}")
        if not worth:
            continue
        idx = item["job_number"] - 1
        if 0 <= idx < len(jobs):
            job = jobs[idx].copy()
            job.update(
                {
                    "score": score,
                    "extracted_title": title,
                    "stack": item["stack"],
                    "location_remote": item["location_remote"] or job["location"],
                    "reason": reason,
                }
            )
            if not job.get("pay"):
                found = pay_for(job)
                job["pay"] = "" if found == NOT_GIVEN else found
            results.append(job)

    passing = len(results)
    logger.debug(f"  {passing}/{len(scored)} jobs passed min_score threshold")
    return sorted(results, key=lambda x: x["score"], reverse=True)


def format_telegram_message(top_jobs: list[dict], date_str: str) -> str:
    lines = [f"<b>Job Hunt — {date_str}</b>", f"<i>{len(top_jobs)} matches found</i>\n"]
    for i, job in enumerate(top_jobs, 1):
        lines.append(
            f"<b>#{i}</b> | {job['company']} | {job.get('extracted_title', job['title'])}\n"
            f"📍 {job.get('location_remote', job['location'])}\n"
            f"🔧 {job.get('stack', 'N/A')}\n"
            f"💷 {pay_for(job)}\n"
            f"✅ {job.get('reason', '')}\n"
            f"<a href=\"{job['url']}\">Apply</a>\n"
        )
    lines.append('Reply "apply to #N" to draft application.')
    return "\n".join(lines)


def _export_to_csv(jobs: list[dict], label: str) -> Path:
    date_str = datetime.now().strftime("%Y-%m-%d")
    out_path = Path("output") / f"jobs_{date_str}.csv"
    out_path.parent.mkdir(exist_ok=True)

    def _row(j: dict) -> dict:
        worth = j.get("worth_applying")
        return {
            "Company": j.get("company", ""),
            "Role": j.get("extracted_title") or j.get("title", ""),
            "Pay": pay_for(j),
            "Location": j.get("location_remote") or j.get("location", ""),
            "Application URL": j.get("url", ""),
            "Score (%)": j.get("score", ""),
            "Stack": j.get("stack", ""),
            "Region": j.get("region", ""),
            "Reason": j.get("reason", ""),
            "Worth Applying": "Yes" if worth else ("No" if worth is False else ""),
            "Scan Date": j.get("scan_date", ""),
        }

    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=EXPORT_FIELDS)
        writer.writeheader()
        for j in jobs:
            writer.writerow(_row(j))

    logger.info(f"Results exported to CSV ({label}): {out_path}")
    return out_path


def _merge_results(all_scored_jobs: list[dict]) -> None:
    """Merge this run's jobs into the cumulative results store (results.json).

    New jobs are appended with status "new"; jobs already present (the same
    posting, by job key or company + title + location) keep their status
    (applied / not_applied / new) but have their scored fields refreshed.
    Nothing is ever removed here — the user removes results in the UI. Seeds from
    last_scan.json on first use so existing installs don't lose their last run.
    """
    existing: list[dict] = []
    if RESULTS_FILE.exists():
        try:
            existing = json.loads(RESULTS_FILE.read_text())
        except Exception:
            existing = []
    elif LAST_SCAN_FILE.exists():
        # Migration: fold the previous run (about to be overwritten) into the store.
        try:
            for j in json.loads(LAST_SCAN_FILE.read_text()):
                if isinstance(j, dict):
                    existing.append({**j, "status": j.get("status", "new")})
        except Exception:
            existing = []

    # Fold repeat listings (same job ID, same canonical URL, or same company +
    # title + location) into one row that lists every link in "sources". The
    # first time this folds anything already on disk, keep a backup so the
    # clean-up can be undone (state/results.pre-dedupe.json).
    existing = [j for j in existing if isinstance(j, dict) and j.get("url")]
    cleaned = collapse_duplicates(existing)
    if len(cleaned) < len(existing) and RESULTS_FILE.exists():
        backup = backup_once(RESULTS_FILE, existing)
        if backup:
            logger.info(
                f"Folded {len(existing) - len(cleaned)} duplicate saved result(s); "
                f"backup of the previous list: {backup}"
            )
    incoming = [{**j, "status": j.get("status", "new")} for j in all_scored_jobs if j.get("url")]
    ordered = collapse_duplicates(cleaned, incoming)
    RESULTS_FILE.parent.mkdir(exist_ok=True)
    RESULTS_FILE.write_text(json.dumps(ordered, indent=2))


def _append_history(jobs: list[dict]) -> int:
    """Append genuinely-new rows (by job key) to job_history.json. Returns new rows."""
    history: list[dict] = []
    if JOB_HISTORY_FILE.exists():
        try:
            history = json.loads(JOB_HISTORY_FILE.read_text())
        except Exception:
            history = []
    existing_keys = {job_key(j["url"]) for j in history if isinstance(j, dict) and j.get("url")}
    new_entries = []
    for j in jobs:
        if not j.get("url"):
            continue
        keys = {job_key(u) for u in job_urls(j)}
        if keys & existing_keys:
            continue
        existing_keys |= keys
        new_entries.append(j)
    if new_entries:
        history.extend(new_entries)
        JOB_HISTORY_FILE.parent.mkdir(exist_ok=True)
        JOB_HISTORY_FILE.write_text(json.dumps(history, indent=2))
    return len(new_entries)


def _persist_scan(all_scored_jobs: list[dict]) -> int:
    """Write last_scan.json, merge into results.json, and append to job_history.json.

    Idempotent and safe to call repeatedly mid-scan: history and results are
    deduped by URL, so incremental checkpoints leave a complete, up-to-date record
    on disk even if a later company crashes the run. Returns new history rows.
    """
    LAST_SCAN_FILE.parent.mkdir(exist_ok=True)
    # Merge into the cumulative store BEFORE overwriting last_scan, so the first
    # run after an upgrade can still recover the previous run from last_scan.json.
    _merge_results(all_scored_jobs)
    unique = collapse_duplicates(all_scored_jobs)
    LAST_SCAN_FILE.write_text(json.dumps(unique, indent=2))
    return _append_history(unique)


# --- rescore queue -------------------------------------------------------------

def _load_rescore_queue() -> list[dict]:
    if RESCORE_FILE.exists():
        try:
            data = json.loads(RESCORE_FILE.read_text())
            return data if isinstance(data, list) else []
        except Exception:
            return []
    return []


def _save_rescore_queue(jobs: list[dict]) -> None:
    RESCORE_FILE.parent.mkdir(exist_ok=True)
    RESCORE_FILE.write_text(json.dumps(jobs, indent=2))


def _enqueue_rescore(jobs: list[dict]) -> None:
    """Queue jobs whose scoring failed, deduped by job key. Keeps the enriched job
    dict (with fetched content) so the retry has everything it needs. Existing
    queued entries — and their attempt counts — are preserved."""
    queue = _load_rescore_queue()
    by_key = {job_key(j["url"]): j for j in queue if isinstance(j, dict) and j.get("url")}
    for job in jobs:
        url = job.get("url")
        if not url or job_key(url) in by_key:
            continue
        by_key[job_key(url)] = {**job, "_rescore_attempts": int(job.get("_rescore_attempts", 0))}
    _save_rescore_queue(list(by_key.values()))


def rescore_queued(config: dict, resume: str, on_token=None) -> dict:
    """Retry scoring the queued jobs. Successfully-scored jobs are merged into the
    results/history store and dropped from the queue; jobs that fail
    MAX_RESCORE_ATTEMPTS times are saved unscored (so they're never lost) and also
    dropped. Returns {"attempted", "recovered", "gave_up", "remaining"}.
    """
    queue = _load_rescore_queue()
    if not queue:
        return {"attempted": 0, "recovered": 0, "gave_up": 0, "remaining": 0}

    batch_size = _score_batch_size(config)
    scan_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    recovered: list[dict] = []
    still_queued: list[dict] = []
    gave_up: list[dict] = []
    logger.info(f"Rescoring {len(queue)} queued job(s) in batches of {batch_size}...")

    for i in range(0, len(queue), batch_size):
        batch = queue[i:i + batch_size]
        try:
            scored = score_jobs(batch, resume, config)
            for j in scored:
                j["scan_date"] = scan_date
            recovered.extend(scored)  # a successful call clears the whole batch
            logger.info(f"  Rescored {len(batch)} job(s) — {len(scored)} matched")
        except Exception as e:
            logger.warning(f"  Rescore batch still failing ({e})")
            for job in batch:
                attempts = int(job.get("_rescore_attempts", 0)) + 1
                job["_rescore_attempts"] = attempts
                (gave_up if attempts >= MAX_RESCORE_ATTEMPTS else still_queued).append(job)

    def _clean(j: dict) -> dict:
        return {k: v for k, v in j.items() if k != "_rescore_attempts"}

    to_persist = [_clean(j) for j in recovered] + [_clean(j) for j in gave_up]
    if to_persist:
        _merge_results(to_persist)
        _append_history(to_persist)
    _save_rescore_queue(still_queued)

    if gave_up:
        logger.warning(
            f"  Gave up on {len(gave_up)} job(s) after {MAX_RESCORE_ATTEMPTS} attempts — saved unscored"
        )
    logger.info(f"Rescore complete — recovered {len(recovered)}, still queued {len(still_queued)}")
    return {"attempted": len(queue), "recovered": len(recovered),
            "gave_up": len(gave_up), "remaining": len(still_queued)}


def run_scan(config: dict, companies: list[dict]) -> None:
    scan_start = time.time()
    # A company is scanned unless explicitly disabled ("enabled": false). The key
    # is optional, so existing companies.json files scan exactly as before.
    active = [c for c in companies if c.get("enabled", True)]
    skipped = len(companies) - len(active)
    companies = active
    total = len(companies)
    suffix = f" ({skipped} disabled, skipped)" if skipped else ""
    logger.info(f"=== Scan started — {total} companies to check{suffix} ===")
    logger.info(f"Candidate: {config.get('candidate', {}).get('name', 'unknown')}")
    logger.info(f"Min score: {config.get('candidate', {}).get('min_score', 55)} | Top N: {config.get('candidate', {}).get('top_n', 5)}")
    provider = config.get("llm_provider") or "openrouter"
    model_by_provider = {
        "openrouter": config.get("openrouter_model", "default"),
        "anthropic": config.get("anthropic_model", "default"),
        "claude_cli": config.get("claude_cli_model") or "claude default",
        "ollama": config.get("ollama_model", "llama3.1"),
        "claude_agent_sdk": config.get("claude_agent_sdk_model") or DEFAULT_AGENT_SDK_MODEL,
    }
    logger.info(f"LLM provider: {provider} | Model: {model_by_provider.get(provider, 'default')}")

    try:
        tf = TinyFish(api_key=config["tinyfish_api_key"])
        logger.debug("TinyFish client initialised")
    except Exception as e:
        logger.error(f"TinyFish init error: {e}")
        return

    resume_path = Path(config.get("candidate", {}).get("resume_path", "resume/YOUR_RESUME.md"))
    resume = resume_path.read_text()
    logger.debug(f"Resume loaded: {resume_path} ({len(resume)} chars)")

    min_score = config.get("candidate", {}).get("min_score", 55)
    top_n = config.get("candidate", {}).get("top_n", 5)
    batch_size = _score_batch_size(config)

    try:
        prune_other_employers(companies)
    except Exception as e:
        logger.warning(f"Could not check saved results for other employers' listings: {e}")

    state = load_state()
    seen_urls: set = set(state.get("seen_urls", []))
    logger.info(f"State loaded — {len(seen_urls)} previously seen URLs")

    # Retry any jobs whose scoring failed on a previous run before scanning anew.
    if _load_rescore_queue():
        try:
            summary = rescore_queued(config, resume)
            if summary["recovered"] or summary["remaining"]:
                logger.info(
                    f"Rescore queue: recovered {summary['recovered']}, "
                    f"still queued {summary['remaining']}"
                )
        except Exception as e:
            logger.warning(f"Rescore pass failed, leaving queue for next time: {e}")

    scan_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    all_scored_jobs: list[dict] = []
    errors: list[str] = []
    companies_scanned = 0
    companies_with_jobs = 0

    def _checkpoint() -> None:
        """Flush seen URLs + results to disk so an interrupted scan keeps its work."""
        state["seen_urls"] = list(seen_urls)
        state["last_scan"] = datetime.now(timezone.utc).isoformat()
        save_state(state)
        _persist_scan(all_scored_jobs)

    for idx, company in enumerate(companies, 1):
        logger.info(f"[{idx}/{total}] Scanning {company['name']}...")
        try:
            new_jobs = discover_job_urls(tf, company, seen_urls, config.get("candidate", {}))
            if not new_jobs:
                logger.info("  No new job URLs found")
                companies_scanned += 1
                continue

            num_batches = (len(new_jobs) + batch_size - 1) // batch_size
            logger.info(
                f"  {len(new_jobs)} new job URL(s) — fetching + scoring in "
                f"{num_batches} batch(es) of {batch_size}..."
            )
            # Process each batch end-to-end — fetch, score, then checkpoint — and
            # only mark its URLs "seen" once its results are on disk. An interrupted
            # scan therefore re-does at most the current batch, not the whole
            # company, and never marks a job seen without saving it. Smaller batches
            # also give the LLM a shorter prompt to score, which weak/local models
            # parse far more reliably (see _score_batch_size).
            company_scored: list[dict] = []
            for i in range(0, len(new_jobs), batch_size):
                batch = new_jobs[i: i + batch_size]
                batch_num = i // batch_size + 1
                lbl = f"  [{company['name']}] Batch {batch_num}/{num_batches}"

                logger.info(f"{lbl}: fetching {len(batch)} job(s)...")
                got = _fetch_details_batch(tf, batch)
                if got < 0:
                    logger.warning(f"{lbl}: fetch returned no content — scoring URLs unenriched")

                logger.info(f"{lbl}: scoring {len(batch)} job(s)...")
                try:
                    batch_scored = score_jobs(batch, resume, config)
                except Exception as score_err:
                    logger.error(f"{lbl}: scoring failed ({score_err}) — queued for rescoring")
                    errors.append(
                        f"⚠️ Scoring failed for {company['name']} batch {batch_num} "
                        f"({score_err}) — queued to rescore"
                    )
                    _enqueue_rescore(batch)
                    batch_scored = []

                if batch_scored:
                    for job in batch_scored:
                        job["scan_date"] = scan_date
                    all_scored_jobs.extend(batch_scored)
                    company_scored.extend(batch_scored)
                    logger.info(f"{lbl}: {len(batch_scored)} saved")

                # Mark seen + flush to disk only after this batch is fully handled.
                seen_urls.update(j["url"] for j in batch)
                _checkpoint()

            if company_scored:
                companies_with_jobs += 1
                titles = [j.get("extracted_title") or j.get("title", "?") for j in company_scored[:3]]
                logger.info(f"  {len(company_scored)} job(s) saved for {company['name']}: {', '.join(titles)}{' ...' if len(company_scored) > 3 else ''}")

            companies_scanned += 1

        except Exception as company_err:
            msg = f"❌ {company['name']}: {company_err}"
            errors.append(msg)
            logger.error(f"  Company scan failed: {company_err}")
            # Persist what we have before moving on, so one company's failure
            # doesn't cost us every result gathered so far.
            _checkpoint()
            continue

        # Per-batch _checkpoint() above already flushed this company's work; the
        # loop just needs to move on. A final _checkpoint() runs after the loop.
        logger.debug(
            f"  {company['name']} done — {len(all_scored_jobs)} jobs, {len(seen_urls)} seen URLs on disk"
        )

    logger.info("All companies scanned — finalising results")
    _checkpoint()
    logger.debug(f"Final save: {len(all_scored_jobs)} total jobs → {LAST_SCAN_FILE}")

    # One row per posting for the notification and CSV, however many links it had.
    unique_jobs = collapse_duplicates(all_scored_jobs)
    top_jobs = sorted(
        [j for j in unique_jobs if j.get("score", 0) >= min_score],
        key=lambda x: x.get("score", 0), reverse=True
    )[:top_n]

    elapsed = time.time() - scan_start
    logger.info(
        f"=== Scan complete — {companies_scanned}/{total} companies, "
        f"{len(all_scored_jobs)} jobs found, {len(top_jobs)} top matches "
        f"({elapsed / 60:.1f} min) ==="
    )

    if top_jobs:
        logger.info("Top matches:")
        for j in top_jobs:
            logger.info(f"  [{j.get('score', '?'):3}] {j.get('extracted_title') or j.get('title')} @ {j['company']} — {j.get('reason', '')[:80]}")

    date_str = datetime.now().strftime("%d %b %Y")
    tg = config.get("telegram", {})
    telegram_configured = _telegram_configured(tg)

    # Always persist results to CSV when there are scored jobs — this is the
    # durable record regardless of whether Telegram is configured.
    csv_path = _export_to_csv(unique_jobs, "scan results") if unique_jobs else None

    if errors and telegram_configured:
        error_msg = f"<b>Job Hunt Errors — {date_str}</b>\n" + "\n".join(errors)
        send_telegram(tg["token"], tg["chat_id"], error_msg)

    if not top_jobs:
        logger.info("No matching jobs found today.")
        if telegram_configured:
            msg = f"<b>Job Hunt — {date_str}</b>\nNo new matches today."
            send_telegram(tg["token"], tg["chat_id"], msg)
        return

    msg = format_telegram_message(top_jobs, date_str)
    logger.info("\n" + msg)

    # Telegram is an optional notification on top of the CSV. When it's not
    # configured we simply skip it — no error, the CSV already holds the results.
    if telegram_configured:
        sent = send_telegram(tg["token"], tg["chat_id"], msg)
        if sent:
            logger.info(f"Telegram notification sent. Results also saved to CSV: {csv_path}")
        else:
            logger.warning(f"Telegram send failed — results saved to CSV: {csv_path}")
    else:
        logger.info(f"Telegram not configured — results saved to CSV: {csv_path}")
        logger.info("Add telegram.token and telegram.chat_id to config.json to enable notifications.")
