"""Substack CLI — read operations (archive, posts, feed, comments, search,
subscriber stats, analytics). All GET-only except subscriber-stats (POST)."""
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Optional

import typer

from substack_cli.app import app, comments_app, subscribers_app
from substack_cli.auth import (
    AuthError,
    resolve_cookies,
    resolve_cookies_optional,
    resolve_publication_url,
)
from substack_cli.client import (
    SUBSTACK_COM,
    SubstackApiError,
    SubstackClient,
    emit_error,
    output,
    output_list,
)
from substack_cli.models import extract_list

# Analytics sub-app — created here and registered on app
analytics_app = typer.Typer(help="Post and publication analytics.")
app.add_typer(analytics_app, name="analytics")


def _make_client(anonymous: bool = False) -> SubstackClient:
    """Resolve auth and create a SubstackClient.

    When anonymous=True (public endpoints: archive, post, feed), a cookie is
    used if configured but its absence is NOT an error. Every other command
    leaves anonymous=False and still requires cookies.
    """
    cookies = resolve_cookies_optional() if anonymous else resolve_cookies()
    pub_url = resolve_publication_url()
    return SubstackClient(cookies=cookies, publication_url=pub_url)


def _make_leaderboard_client() -> SubstackClient:
    """Create a client for `leaderboard` — a public, cross-publication,
    host-'A'-only endpoint. No auth and no configured publication are
    required (mirrors notes.py's SUBSTACK_COM fallback), since a user
    should be able to discover OTHER publications without owning one."""
    cookies = resolve_cookies_optional()
    try:
        pub_url = resolve_publication_url()
    except AuthError:
        pub_url = SUBSTACK_COM
    return SubstackClient(cookies=cookies, publication_url=pub_url)


# ---------------------------------------------------------------------------
# Read functions
# ---------------------------------------------------------------------------


def get_archive(
    client: SubstackClient,
    *,
    sort: str = "new",
    offset: int = 0,
    limit: int = 25,
    search: Optional[str] = None,
    cursor: Optional[str] = None,
    all_pages: bool = False,
) -> list:
    """List published posts from the archive. Uses /api/v1/archive (singular).
    Tolerates both bare-array and {posts, nextCursor} envelope shapes via extract_list.

    Since Nov 2026 Substack rejects any `offset` param (400) and caps `limit` at 25;
    paging is by the opaque `nextCursor` token, sent back as `cursor`. `offset` is only
    sent when non-zero, for older deployments. `all_pages` follows nextCursor to the end."""
    params: dict = {"sort": sort, "limit": limit}
    if offset:
        params["offset"] = offset
    if search is not None:
        params["search"] = search
    if cursor:
        params["cursor"] = cursor
    posts: list = []
    seen_cursors: set = set()
    while True:
        data = client.get("/api/v1/archive", **params)
        page = extract_list(data, "posts")
        posts.extend(page)
        nxt = data.get("nextCursor") if isinstance(data, dict) else None
        if not all_pages or not page or not nxt or nxt in seen_cursors:
            return posts
        seen_cursors.add(nxt)
        params["cursor"] = nxt


def list_categories(client: SubstackClient) -> list:
    """List all Substack categories (global, not publication-specific).
    Uses host 'A' (substack.com)."""
    return client.get("/api/v1/categories", host="A")


def list_sections(client: SubstackClient) -> list:
    """List the publication's sections (multi-author/podcast sections).
    Uses the publication's own subdomain (host 'P')."""
    return client.get("/api/v1/publication/sections")


# ---------------------------------------------------------------------------
# Category leaderboard (cross-publication discovery)
# ---------------------------------------------------------------------------

# Only these two slugs are live-verified against the real category ids —
# do NOT add more without verifying, since a wrong id silently returns a
# leaderboard for the wrong category rather than erroring.
LEADERBOARD_CATEGORY_ALIASES = {
    "finance": 153,
    "us-politics": 76739,
}
LEADERBOARD_RANKS = ("paid", "all", "rising")


def _resolve_leaderboard_category(category: str) -> int:
    """Resolve a `leaderboard` CATEGORY argument to a numeric category id.

    Accepts a numeric id directly (always correct — discover ids via
    `substack categories`), or a live-verified slug alias (finance -> 153,
    us-politics -> 76739). Anything else raises ValueError with a message
    naming both remediation paths.
    """
    value = category.strip()
    if value.isdigit():
        # str.isdigit() is True for some Unicode numeral characters (e.g.
        # superscript "²", U+00B2) that int() then rejects — fall through
        # to the alias/error path instead of leaking a raw ValueError.
        try:
            return int(value)
        except ValueError:
            pass

    alias = LEADERBOARD_CATEGORY_ALIASES.get(value.lower())
    if alias is not None:
        return alias

    raise ValueError(
        "pass a numeric category id (discover ids via `substack categories`) "
        "or one of: finance, us-politics"
    )


def _extract_plan_prices(plans: Optional[list]) -> tuple:
    """Given a publication's `plans` array (raw leaderboard shape), return
    (monthly_usd, yearly_usd) as dollar floats, or None where absent.

    Each plan's `amount` is in CENTS; `interval` is "month" or "year".
    Founding-member tiers show up as a SECOND, pricier plan on the same
    interval with no reliable "is founding" flag, so the MINIMUM amount
    per interval is taken as the standard price. Only usd-denominated
    plans are considered (all live-observed leaderboard data is usd).
    """
    if not plans:
        return None, None

    def _min_amount(interval: str) -> Optional[float]:
        amounts = [
            plan["amount"]
            for plan in plans
            if plan.get("interval") == interval
            and plan.get("currency", "usd") == "usd"
            and isinstance(plan.get("amount"), (int, float))
        ]
        return round(min(amounts) / 100, 2) if amounts else None

    return _min_amount("month"), _min_amount("year")


def _parse_subscriber_count(value: Optional[str]) -> Optional[int]:
    """Parse a comma-formatted subscriber count string (e.g. "774,000") to
    an int. Returns None if missing or unparseable."""
    if value is None:
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except ValueError:
        return None


def get_category_leaderboard(
    client: SubstackClient, category_id: int, rank: str = "paid"
) -> list:
    """Fetch a category's public leaderboard (top 25 publications).

    Uses host 'A' (substack.com) — a PUBLIC endpoint, no auth required.
    `rank` selects the ranking variant:
      - "paid" (DEFAULT): ranked by paid-subscriber count (bestsellers).
        This is what "top N in <category>" almost always means.
      - "all": ranked by total reach; INCLUDES publications with payments
        disabled/paused (no `plans`). Produces a DIFFERENT ordering than
        "paid" — do not substitute this for a paid-bestsellers list.
      - "rising": newer / fast-growing publications.

    Tolerates the {publications, more, title} envelope via extract_list.
    """
    if rank not in LEADERBOARD_RANKS:
        raise ValueError(
            f"Invalid rank {rank!r}. Choices: {', '.join(LEADERBOARD_RANKS)}"
        )
    data = client.get(f"/api/v1/category/public/{category_id}/{rank}", host="A")
    return extract_list(data, "publications")


def _project_leaderboard_entry(pub: dict, position: int) -> dict:
    """Project ONE raw (100+ field) leaderboard publication object down to
    the fields useful for cross-publication comparison. `position` is the
    1-indexed rank within the requested ordering — the API returns no
    explicit numeric rank field; order in the response IS the rank.

    NOTE on `freeSubscriberCount`: despite the name, at this endpoint it
    holds the TOTAL subscriber count (free + paid) — it lines up with the
    `rankingDetailFreeIncluded` total-subscribers band, not a free-only
    count. Live-verified against real leaderboard data.
    """
    monthly_usd, yearly_usd = _extract_plan_prices(pub.get("plans"))
    url = pub.get("base_url") or (
        f"https://{pub['custom_domain']}" if pub.get("custom_domain") else None
    )
    return {
        "rank": position,
        "name": pub.get("name"),
        "author": pub.get("author_name"),
        "url": url,
        "monthly_usd": monthly_usd,
        "yearly_usd": yearly_usd,
        "paid_subscriber_band": pub.get("rankingDetail"),
        "total_subscribers": _parse_subscriber_count(pub.get("freeSubscriberCount")),
        "payments_state": pub.get("payments_state"),
        "bestseller_tier": pub.get("author_bestseller_tier"),
    }


def get_post(client: SubstackClient, slug: str) -> dict:
    """Get a single post by its slug."""
    return client.get(f"/api/v1/posts/{slug}")


def get_self_profile(client: SubstackClient) -> dict:
    """Get the profile of the currently authenticated user.
    Uses host 'A' (substack.com)."""
    return client.get("/api/v1/user/profile/self", host="A")


def get_feed(client: SubstackClient, *, raw: bool = False) -> Any:
    """Fetch the publication's RSS feed (/feed endpoint).

    If raw=True, returns the raw XML string.
    If raw=False, parses the XML and returns a list of dicts with keys:
    title, link, pubDate, description (one dict per <item>).
    """
    response = client.get("/feed")
    if raw:
        return response if isinstance(response, str) else str(response)

    # Parse XML — client.get returns text for non-JSON content
    xml_text = response if isinstance(response, str) else str(response)
    items: list = []
    try:
        root = ET.fromstring(xml_text)
        for item_elem in root.findall(".//item"):
            item_dict: dict = {}
            for child in item_elem:
                tag = child.tag
                text = child.text or ""
                item_dict[tag] = text
            items.append(item_dict)
    except Exception:
        pass
    return items


def list_post_comments(client: SubstackClient, post_id: int) -> list:
    """List comments on a post. Uses extract_list to tolerate envelope shapes."""
    data = client.get(f"/api/v1/post/{post_id}/comments")
    return extract_list(data, "comments")


def search_archive(client: SubstackClient, query: str, *, limit: int = 25) -> list:
    """Search the publication's archive.

    CAVEAT: The search= parameter is accepted by /api/v1/archive, but
    Substack's filtering behavior is unconfirmed — the API may return
    the same results regardless of the search query. Do not rely on
    server-side filtering without verifying the results match.
    """
    data = client.get("/api/v1/archive", search=query, limit=limit)
    return extract_list(data, "posts")


_SUBSCRIBER_STATS_PAGE_SIZE = 100  # API hard cap is 100; 4x the original 25


def get_subscriber_stats(
    client: SubstackClient,
    *,
    offset: int = 0,
    limit: int = 0,
) -> dict:
    """Get subscriber statistics. Uses POST (per community documentation).

    offset: starting index (default 0).
    limit:  maximum subscribers to return. 0 (default) means fetch ALL —
            auto-paginates until the full list is collected; progress is
            printed to stderr.

    Returns the raw API envelope from the *last* page enriched with a
    ``subscribers`` key that holds the full accumulated list, plus the
    top-level ``count`` and ``chartCounts`` from the first page.

    If a 404 occurs, the verb may have changed — surfaces a clear message.
    """
    page_size = _SUBSCRIBER_STATS_PAGE_SIZE
    fetch_all = limit == 0

    def _one_page(off: int, sz: int) -> dict:
        body: dict = {"filters": {}, "limit": sz, "offset": off}
        try:
            return client.post("/api/v1/subscriber-stats", json_body=body)
        except SubstackApiError as exc:
            if exc.status_code == 404:
                raise SubstackApiError(
                    "Unexpected 404 on subscriber-stats — the verb may have "
                    "changed from POST. Verify the endpoint at "
                    "substack-api-reference.md.",
                    status_code=404,
                ) from exc
            raise

    if not fetch_all:
        # Caller specified an explicit limit — honour it with a single call
        # (or minimal pages), exactly like archive's --offset/--limit.
        first = _one_page(offset, min(limit, page_size))
        if limit <= page_size:
            return first
        # Need more than one page.
        subscribers: list = list(first.get("subscribers") or [])
        total_wanted = limit
        current_offset = offset + page_size
        while len(subscribers) < total_wanted:
            remaining = total_wanted - len(subscribers)
            page = _one_page(current_offset, min(remaining, page_size))
            page_subs = page.get("subscribers") or []
            if not page_subs:
                break
            subscribers.extend(page_subs)
            current_offset += len(page_subs)
        result = dict(first)
        result["subscribers"] = subscribers[:total_wanted]
        return result

    # fetch_all=True: keep going until we have everything.
    first = _one_page(offset, page_size)
    total_count = first.get("count", 0)
    subscribers = list(first.get("subscribers") or [])
    current_offset = offset + len(subscribers)

    if total_count > page_size:
        print(
            f"Fetching all {total_count:,} subscribers "
            f"(page size {page_size}) …",
            file=sys.stderr,
        )

    while len(subscribers) < total_count:
        page = _one_page(current_offset, page_size)
        page_subs = page.get("subscribers") or []
        if not page_subs:
            break
        subscribers.extend(page_subs)
        current_offset += len(page_subs)
        fetched = len(subscribers)
        if fetched % (page_size * 20) == 0 or fetched >= total_count:
            print(
                f"  … {fetched:,} / {total_count:,} fetched",
                file=sys.stderr,
            )

    result = dict(first)
    result["subscribers"] = subscribers
    return result


def get_publish_dashboard_summary(client: SubstackClient) -> dict:
    """Get the publish dashboard summary (subscriber count, open rates, etc.)."""
    return client.get("/api/v1/publish-dashboard/summary")


# ---------------------------------------------------------------------------
# Subscriber CSV export
# ---------------------------------------------------------------------------
#
# Substack exposes an async job surface for bulk CSV export:
#
#   POST /api/v1/publication_export  →  triggers a new job; response shape
#                                        unverified (tried with empty body {}).
#   GET  /api/v1/publication_export  →  returns a JSON list of job dicts.
#
# Real job shape observed 2026-12-04:
#   {"id": "<opaque-string>", "publication_id": "...", "created_at": "<ISO>",
#    "finished_at": "<ISO>", "url": "/api/v1/publication_export/<id>/file",
#    "stage": "Finished", "included_data": "['email_stats']"}
#
# Key differences from the original assumptions:
#   - Done marker is `stage == "Finished"` (case-insensitive), NOT `status == "complete"`.
#   - Download address is a RELATIVE path under key `url`, NOT `download_url`.
#   - `id` is an opaque string, NOT a numeric integer.
#
# Legacy shape (status/download_url) is still recognised for backward
# compatibility with existing tests and older API responses.
#
# The POST body shape and in-progress/failed stage names are NOT observed —
# see defensive comments in poll_csv_export().
#
# Confidence: medium — real job shape confirmed 2026-12-04; POST response
# shape and non-Finished stage names are unverified.

# How long to wait between poll attempts and the hard timeout.
_EXPORT_POLL_INTERVAL_S = 5.0
_EXPORT_POLL_TIMEOUT_S = 300.0  # 5 minutes max


def _normalise_job_list(raw: object) -> list:
    """Extract a list of job dicts from a /publication_export response.

    Tolerates: bare list, {"exports":[…]} / {"jobs":[…]} / {"items":[…]} /
    {"data":[…]} envelope, or a single job dict (returned directly).
    Raises SubstackApiError when the shape is unrecognised.
    """
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in ("exports", "jobs", "items", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                return val
        # Might be a single job dict returned directly.
        return [raw]
    raise SubstackApiError(
        f"Unexpected /publication_export response shape: {type(raw).__name__}",
        status_code=None,
    )


def _job_is_finished(job: dict) -> bool:
    """Return True if *job* is in a terminal-success state.

    Accepts both observed shapes:
    - Real (2026-12-04): stage == "Finished" (compared case-insensitively)
      with a `url` key present.
    - Legacy / test: status == "complete" with a `download_url` key present.
    """
    stage = job.get("stage", "")
    if isinstance(stage, str) and stage.lower() == "finished" and job.get("url"):
        return True
    # Legacy shape kept for backward compatibility.
    if job.get("status") == "complete" and job.get("download_url"):
        return True
    return False


def _job_download_url(job: dict) -> str:
    """Return the download URL/path from a completed job dict.

    Prefers the real `url` field (may be a relative path); falls back to
    legacy `download_url`.
    """
    return job.get("url") or job.get("download_url") or ""


def trigger_csv_export(client: SubstackClient) -> dict:
    """Trigger a new subscriber CSV export job and return the raw API response.

    Issues POST /api/v1/publication_export with an empty body (the simplest
    tried-first shape — re-verify with DevTools if this 400s).

    TODO(body-shape): if `{}` triggers a 400, try adding
    `{"type": "subscribers"}` or `{"export_type": "subscribers"}` —
    re-probe with DevTools capture on the Substack dashboard export page.
    """
    return client.post("/api/v1/publication_export", json_body={})


def poll_csv_export(
    client: SubstackClient,
    *,
    timeout_s: float = _EXPORT_POLL_TIMEOUT_S,
    exclude_ids: Optional[set] = None,
    job_id: Optional[object] = None,
) -> dict:
    """Poll GET /api/v1/publication_export until a NEW job is done.

    Returns the completed job dict.  Raises SubstackApiError if:
    - the endpoint returns an error response
    - no finished job appears before timeout_s expires
    - all jobs are in a terminal-failed state

    Real job shape (observed 2026-12-04):
      stage == "Finished" (case-insensitive) + relative path in `url`.
    Legacy shape also accepted:
      status == "complete" + absolute URL in `download_url`.

    Stale-job guard: a job that finished days ago must not be mistaken for
    the one just triggered. Pass `job_id` (the id from the trigger response)
    to consider only that job, and/or `exclude_ids` (the ids that existed
    BEFORE the trigger) to ignore those. With neither, every job is a
    candidate: only safe when the caller knows there is no older job.

    Id-less jobs: when a guard is active (exclude_ids is not None OR job_id
    is not None), any job that has no `id` field is silently dropped from
    candidates — it cannot be distinguished from a pre-existing stale job.
    When no guard is active, id-less jobs are kept (legacy / bare-list
    responses with no ids still work).

    NOTE: in-progress and failed stage names other than "Finished" have NOT
    been observed (2026-12-04) — the failed-state check below uses heuristic
    names ("failed", "error", "cancelled"); add confirmed names when known.
    """
    deadline = time.time() + timeout_s
    while True:
        raw = client.get("/api/v1/publication_export")
        jobs = _normalise_job_list(raw)

        if not isinstance(jobs, list):
            raise SubstackApiError(
                "Could not extract job list from /publication_export response.",
                status_code=None,
            )

        # Filter out jobs that pre-dated the trigger (stale-job guard).
        # A guard is active when either exclude_ids or job_id is supplied
        # (even an empty exclude_ids set means the caller opted in to
        # stale-job filtering).  When a guard is active, drop id-less jobs:
        # None is not in any exclude_ids set (so they would pass the
        # exclude_ids check) but they cannot be identified as new, making
        # them indistinguishable from old finished jobs without an id.
        _guard_active = exclude_ids is not None or job_id is not None
        candidate_jobs = [
            j for j in jobs
            if isinstance(j, dict)
            and (not _guard_active or j.get("id") is not None)
            and (exclude_ids is None or j.get("id") not in exclude_ids)
            and (job_id is None or j.get("id") == job_id)
        ]
        _idless_ignored = (
            sum(1 for j in jobs if isinstance(j, dict) and j.get("id") is None)
            if _guard_active else 0
        )

        # Check for a finished job among candidates.
        finished = [j for j in candidate_jobs if _job_is_finished(j)]
        if finished:
            # Pick the most recent by created_at (ISO string sorts correctly).
            # Do NOT sort by id — ids are opaque strings, not ordered integers.
            finished.sort(key=lambda j: j.get("created_at", ""), reverse=True)
            return finished[0]

        # Check for terminal failure (heuristic stage names — unverified).
        failed = [
            j for j in candidate_jobs
            if isinstance(j, dict)
            and (
                j.get("status") in ("failed", "error", "cancelled")
                or (isinstance(j.get("stage"), str)
                    and j.get("stage", "").lower() in ("failed", "error", "cancelled"))
            )
        ]
        if failed and len(failed) == len(candidate_jobs) and candidate_jobs:
            status_val = failed[0].get("status") or failed[0].get("stage")
            raise SubstackApiError(
                f"CSV export job failed with status={status_val!r}. "
                "Check the Substack dashboard for details.",
                status_code=None,
                body=failed[0],
            )

        if time.time() >= deadline:
            stages = {
                j.get("stage") or j.get("status")
                for j in candidate_jobs
                if isinstance(j, dict)
            }
            idless_note = (
                f"; {_idless_ignored} job(s) ignored for having no id"
                if _idless_ignored
                else ""
            )
            raise SubstackApiError(
                f"CSV export did not complete within {timeout_s:.0f}s "
                f"(last seen stages: {stages}{idless_note}). "
                "Try again — large exports can take several minutes.",
                status_code=None,
            )

        print(
            "Waiting for CSV export … "
            f"(stages: {[j.get('stage') or j.get('status') for j in candidate_jobs if isinstance(j, dict)]})",
            file=sys.stderr,
        )
        time.sleep(_EXPORT_POLL_INTERVAL_S)


def download_csv(client: SubstackClient, download_url: str) -> bytes:
    """Download the CSV from the URL/path returned by the export job.

    `download_url` may be an absolute HTTPS URL or a relative path
    (e.g. "/api/v1/publication_export/<id>/file") — client.download()
    resolves relative paths against the publication host automatically.

    Returns the raw bytes — caller decides whether to write to disk or stdout.
    """
    return client.download(download_url)


def get_post_analytics(client: SubstackClient, post_id: int) -> dict:
    """Get analytics (views, opens, clicks) for a specific post."""
    return client.get(f"/api/v1/post_management/detail/{post_id}")


# --- Bulk analytics + digest (Milestone 1: the flywheel's Analyze step) -----
#
# The post list comes from the *verified* public archive endpoint, and per-post
# engagement stats from the *verified* post_management/detail endpoint (N+1
# calls; the client throttles). Phase-0 spike (2026-07-21) CONFIRMED that
# detail/{id}?offset=0&limit=1 returns a rich nested `stats` block (~30 fields:
# views/opens/open_rate/clicks/signups_within_1_day/engagement_rate/
# estimated_value + a firstWeekDailyStats timeseries + comps benchmarks). A
# future optimization: GET /api/v1/post_management/published may carry per-post
# stats, collapsing the loop to ONE call — swap the list source in
# get_posts_analytics() if confirmed. See docs/plans/amplify-content-flywheel.md.

# Field-name aliases per sort metric; first present wins, else 0. VERIFIED
# against a live detail response 2026-07-21. Note: the meaningful near-term
# signup signal is `signups_within_1_day` — the top-level `signups` reads 0 on
# recent posts, so it is only a fallback.
_STAT_SORT_FIELDS: dict = {
    "signups": ("signups_within_1_day", "signups", "free_signups", "total_signups"),
    "subscriptions": ("subscriptions_within_1_day", "subscribes", "subscriptions"),
    "open_rate": ("open_rate", "email_open_rate"),
    "opens": ("opens", "opened", "email_opens"),
    "views": ("views", "total_views", "web_views"),
    "clicks": ("clicks", "click_through_rate", "total_clicks"),
    "engagement_rate": ("engagement_rate",),
    "value": ("estimated_value", "new_subscription_invoice_value"),
}


def _extract_post_stats(detail: Any) -> dict:
    """Pull the engagement-stats dict out of a post_management/detail response,
    tolerating a nested {"stats": {...}} envelope, a single-item
    {"posts": [ {...} ]} list, or a top-level metrics object."""
    if not isinstance(detail, dict):
        return {}
    stats = detail.get("stats")
    if isinstance(stats, dict):
        return stats
    posts = detail.get("posts")
    if isinstance(posts, list) and posts and isinstance(posts[0], dict):
        inner = posts[0].get("stats")
        return inner if isinstance(inner, dict) else posts[0]
    return detail


def _stat_value(stats: dict, sort: str) -> float:
    """Numeric value for a sort metric, tolerant of field-name variance; 0 when absent."""
    if not isinstance(stats, dict):
        return 0.0
    for key in _STAT_SORT_FIELDS.get(sort, (sort,)):
        val = stats.get(key)
        if isinstance(val, bool):  # bools are ints in Python — skip them
            continue
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0


def get_posts_analytics(
    client: SubstackClient, *, limit: int = 25, sort: str = "signups"
) -> list:
    """Rank published posts by an engagement metric.

    `sort` ∈ {signups, subscriptions, open_rate, opens, views, clicks,
    engagement_rate, value}. Lists posts from the archive, fetches per-post
    stats, and returns objects {id, title, slug, post_date, stats} sorted
    descending by `sort` (missing metric → 0, post still listed). Degrades
    gracefully: a post whose detail call fails is kept with stats={}."""
    if sort not in _STAT_SORT_FIELDS:
        raise ValueError(f"sort must be one of: {', '.join(_STAT_SORT_FIELDS)}")
    posts = get_archive(client, sort="new", limit=limit)
    ranked: list = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        post_id = post.get("id")
        stats: dict = {}
        if post_id is not None:
            try:
                detail = client.get(
                    f"/api/v1/post_management/detail/{post_id}", offset=0, limit=1
                )
                stats = _extract_post_stats(detail)
            except SubstackApiError:
                stats = {}  # degrade: keep the post, drop its stats
        ranked.append(
            {
                "id": post_id,
                "title": post.get("title"),
                "slug": post.get("slug"),
                "post_date": post.get("post_date"),
                "stats": stats,
            }
        )
    ranked.sort(key=lambda r: _stat_value(r["stats"], sort), reverse=True)
    return ranked


def get_digest(client: SubstackClient, *, top: int = 5) -> dict:
    """Compose a 'what's working' digest: the publication summary plus the top
    posts ranked by signups. Emits ranked DATA only — narrative interpretation
    is left to the caller (the amplify skill)."""
    summary = get_publish_dashboard_summary(client)
    posts = get_posts_analytics(client, limit=max(top * 4, 25), sort="signups")
    return {
        "ranked_by": "signups",
        "post_count": len(posts),
        "top_posts": posts[:top],
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


@app.command("archive")
def archive_cmd(
    sort: str = "new",
    offset: int = 0,
    limit: int = 25,
    search: str = None,
    cursor: str = None,
    all: bool = False,
    pretty: bool = False,
):
    """List published posts from the archive. Public — works without auth.
    Use --all to follow Substack's nextCursor through every page."""
    try:
        client = _make_client(anonymous=True)
        result = get_archive(
            client, sort=sort, offset=offset, limit=limit, search=search,
            cursor=cursor, all_pages=all,
        )
        output_list(result, pretty=pretty, title="Archive")
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("post")
def post_cmd(slug: str, pretty: bool = False):
    """Get a single post by slug. Public — works without auth."""
    try:
        client = _make_client(anonymous=True)
        result = get_post(client, slug)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("feed")
def feed_cmd(raw: bool = False, pretty: bool = False):
    """Fetch the publication's RSS feed. Public — works without auth."""
    try:
        client = _make_client(anonymous=True)
        result = get_feed(client, raw=raw)
        if raw:
            print(result)
        else:
            output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("search")
def search_cmd(query: str, limit: int = 25, pretty: bool = False):
    """Search the archive. CAVEAT: filtering behavior is unconfirmed."""
    try:
        client = _make_client()
        result = search_archive(client, query, limit=limit)
        output_list(result, pretty=pretty, title="Search Results")
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("whoami")
def whoami_cmd(pretty: bool = False):
    """Show the profile of the currently authenticated user."""
    try:
        client = _make_client()
        result = get_self_profile(client)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("categories")
def categories_cmd(pretty: bool = False):
    """List all Substack categories."""
    try:
        client = _make_client()
        result = list_categories(client)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("sections")
def sections_cmd(pretty: bool = False):
    """List publication sections."""
    try:
        client = _make_client()
        result = list_sections(client)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@app.command("leaderboard")
def leaderboard_cmd(
    category: str = typer.Argument(
        ...,
        help="Numeric category id (see `substack categories`), or a slug "
        "alias: finance, us-politics.",
    ),
    rank: str = typer.Option(
        "paid",
        "--rank",
        help="Ranking variant: paid (bestsellers by paid subs, DEFAULT), "
        "all (total reach, includes payments-off pubs), rising (fast-growing).",
    ),
    top: int = typer.Option(
        None, "--top", help="Trim to the first N results (default: all 25)."
    ),
    pretty: bool = False,
):
    """Cross-publication category leaderboard — top 25 publications ranked
    by category. Public — works without auth or a configured publication.

    Defaults to --rank paid (bestsellers by paid-subscriber count), which is
    almost always what "top N in <category>" means. --rank all reorders by
    total reach and additionally includes publications with payments
    disabled/paused — a DIFFERENT list, not a superset ordering of `paid`.
    """
    try:
        if rank not in LEADERBOARD_RANKS:
            raise ValueError(
                f"Invalid --rank {rank!r}. Choices: {', '.join(LEADERBOARD_RANKS)}"
            )
        category_id = _resolve_leaderboard_category(category)
        client = _make_leaderboard_client()
        raw = get_category_leaderboard(client, category_id, rank=rank)
        projected = [
            _project_leaderboard_entry(pub, position=i + 1)
            for i, pub in enumerate(raw)
        ]
        if top is not None:
            projected = projected[:top]
        output_list(projected, pretty=pretty, title=f"Leaderboard: {category} ({rank})")
    except (SubstackApiError, AuthError, ValueError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@comments_app.command("list")
def comments_list_cmd(post_id: int, pretty: bool = False):
    """List comments on a post."""
    try:
        client = _make_client()
        result = list_post_comments(client, post_id)
        output_list(result, pretty=pretty, title="Comments")
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@subscribers_app.command("count")
def subscribers_count_cmd(pretty: bool = False):
    """Get subscriber count and summary."""
    try:
        client = _make_client()
        result = get_publish_dashboard_summary(client)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@subscribers_app.command("stats")
def subscribers_stats_cmd(
    offset: int = typer.Option(0, "--offset", help="Starting subscriber index (default 0)."),
    limit: int = typer.Option(
        0,
        "--limit",
        help=(
            "Max subscribers to return. "
            "0 (default) fetches ALL subscribers via auto-pagination."
        ),
    ),
    pretty: bool = False,
):
    """Get detailed subscriber statistics.

    By default fetches ALL subscribers via auto-pagination (progress printed
    to stderr). Pass --limit N to cap the result, or --offset/--limit to page
    manually (same pattern as the `archive` command).
    """
    try:
        client = _make_client()
        result = get_subscriber_stats(client, offset=offset, limit=limit)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@subscribers_app.command("export")
def subscribers_export_cmd(
    output_file: Optional[str] = typer.Option(
        None,
        "--output",
        "-o",
        help=(
            "Write the CSV to this file path instead of stdout. "
            "Creates parent directories if needed."
        ),
    ),
    timeout: int = typer.Option(
        300,
        "--timeout",
        help="Max seconds to wait for the export job to complete (default 300).",
    ),
    pretty: bool = False,
):
    """Export all subscribers to CSV via Substack's async export job API.

    This is significantly faster than paginating `subscribers stats` for
    large lists. The command:

    \b
    1. Lists existing export jobs (GET /api/v1/publication_export), so an
       older finished job is never mistaken for the new one.
    2. Triggers a new export job (POST /api/v1/publication_export).
    3. Polls GET /api/v1/publication_export until the NEW job is finished.
    4. Downloads the CSV from the job's URL.
    5. Writes the CSV to stdout (default) or --output FILE.

    \b
    CONFIDENCE NOTE: The export endpoint is community-confirmed but the
    POST body shape is unverified. An empty body {} is tried first — if
    that triggers a 400, see the TODO in read.py:trigger_csv_export().
    """
    try:
        client = _make_client()

        # Snapshot existing job ids BEFORE triggering, so a job that finished
        # days ago is not mistaken for the new one. If the snapshot fails we
        # stop here, before starting anything on the account: without it an
        # old export could be handed back as if it were fresh.
        existing_jobs = _normalise_job_list(client.get("/api/v1/publication_export"))
        pre_existing_ids = {
            j.get("id") for j in existing_jobs
            if isinstance(j, dict) and j.get("id") is not None
        }

        print("Triggering CSV export job …", file=sys.stderr)
        trigger_resp = trigger_csv_export(client)

        # When the trigger response names the new job, follow exactly that
        # job. Its shape is unverified, so this is best effort; the snapshot
        # above is the guard that always applies.
        new_job_id = None
        if isinstance(trigger_resp, dict):
            candidate_id = trigger_resp.get("id")
            if candidate_id is not None and candidate_id not in pre_existing_ids:
                new_job_id = candidate_id

        print("Polling for export completion …", file=sys.stderr)
        job = poll_csv_export(
            client,
            timeout_s=float(timeout),
            exclude_ids=pre_existing_ids,
            job_id=new_job_id,
        )

        download_url = _job_download_url(job)
        if not download_url:
            raise SubstackApiError(
                f"Export job completed but no download URL in response: {job}",
                status_code=None,
            )

        print(f"Downloading CSV from export job {job.get('id', '?')} …", file=sys.stderr)
        csv_bytes = download_csv(client, download_url)

        if output_file:
            import os
            os.makedirs(os.path.dirname(os.path.abspath(output_file)), exist_ok=True)
            with open(output_file, "wb") as fh:
                fh.write(csv_bytes)
            # Emit a JSON confirmation to stdout (consistent with other commands)
            output(
                {
                    "status": "ok",
                    "path": output_file,
                    "bytes": len(csv_bytes),
                    "job_id": job.get("id"),
                },
                pretty=pretty,
            )
        else:
            # Write raw CSV bytes to stdout — binary-safe via buffer
            sys.stdout.buffer.write(csv_bytes)

    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@analytics_app.command("summary")
def analytics_summary_cmd(pretty: bool = False):
    """Get the publish dashboard summary (subscriber count, open rates)."""
    try:
        client = _make_client()
        result = get_publish_dashboard_summary(client)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@analytics_app.command("post")
def analytics_post_cmd(post_id: int, pretty: bool = False):
    """Get analytics (views, opens, clicks) for a specific post."""
    try:
        client = _make_client()
        result = get_post_analytics(client, post_id)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@analytics_app.command("posts")
def analytics_posts_cmd(
    limit: int = 25, sort: str = "signups", pretty: bool = False
):
    """Rank published posts by an engagement metric (signups|subscriptions|open_rate|opens|views|clicks|engagement_rate|value)."""
    try:
        client = _make_client()
        result = get_posts_analytics(client, limit=limit, sort=sort)
        output_list(result, pretty=pretty, title=f"Posts by {sort}")
    except (SubstackApiError, AuthError, ValueError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)


@analytics_app.command("digest")
def analytics_digest_cmd(top: int = 5, pretty: bool = False):
    """'What's working' digest: top posts by signups + publication summary (ranked JSON)."""
    try:
        client = _make_client()
        result = get_digest(client, top=top)
        output(result, pretty=pretty)
    except (SubstackApiError, AuthError, ValueError) as exc:
        emit_error(str(exc), status_code=getattr(exc, "status_code", None), pretty=pretty)
    except Exception as exc:
        emit_error(f"Unexpected error: {exc}", pretty=pretty)