"""The single flow: scan X -> rank -> draft -> decide -> send -> log.

Everything the product does lives in this module. There is no workflow builder
and no second pipeline, on purpose.
"""

from __future__ import annotations

import logging
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings

from app.agents import (
    composer,
    discovery,
    email_writer,
    indeed,
    linkedin_jobs,
    linkedin_keywords,
    linkedin_post_filter,
    linkedin_post_keywords,
    naukri,
    query_lab,
    spam as spam_guard,
)
from app.agents.resume import format_experience
from app.models import (
    ActionLog,
    AgentSettings,
    DraftExample,
    Insight,
    JobPost,
    LLMApiKey,
    Profile,
    Resume,
    Run,
    XAccount,
)
from app.security import decrypt_credentials, encrypt_credentials
from app.services import (
    accounts,
    browser_chatgpt,
    email_accounts,
    executor,
    indeed_accounts,
    limits,
    linkedin_accounts,
    linkedin_guest,
    linkedin_posts,
    mailer,
    naukri_accounts,
    resume_pick,
    x_dm_api,
)

logger = logging.getLogger(__name__)


class PipelineError(RuntimeError):
    pass


# --------------------------------------------------------------------- setup

def get_profile(db: Session, user_id: int | None = None) -> Profile | None:
    if user_id is None:
        return db.get(Profile, 1)
    return db.scalar(select(Profile).where(Profile.user_id == user_id))


def get_settings_row(db: Session, user_id: int | None = None) -> AgentSettings:
    if user_id is None:
        row = db.get(AgentSettings, 1)
    else:
        row = db.scalar(select(AgentSettings).where(AgentSettings.user_id == user_id))
    if row is None:
        row = AgentSettings(id=None if user_id else 1, user_id=user_id)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Drafting is the slow part of a scan. Once this is spent, the rest of the
# matches get the deterministic template instead of stalling the whole run.
DRAFT_BUDGET_S = 90

# Search is the other slow part: a stuck browser must not hold the whole scan.
SEARCH_BUDGET_S = 420

# LinkedIn is read through its public jobs endpoints. One search per pass is
# the safe budget: the board answers 429 after a couple of quick requests. A
# detail budget can be raised later (a job page is ~10x heavier than a card).
LINKEDIN_DETAIL_BUDGET = 0
LINKEDIN_MIN_RELEVANCE = 40
# A job found on X stays fresh for this long. Older posts get plenty of replies
# already and are not worth an auto-application.
X_MAX_AGE_HOURS = 12

# LinkedIn fills up fast, but two hours was too tight. Six hours is the default;
# the human can widen it in Settings (1-24 hours).
LINKEDIN_MAX_AGE_MINUTES = 360


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def llm_providers(db: Session, user_id: int | None) -> list[dict]:
    """The user's own LLM keys (ChatGPT/OpenAI etc.), decrypted for one call."""
    stmt = select(LLMApiKey).where(LLMApiKey.enabled.is_(True))
    if user_id is None:
        stmt = stmt.where(LLMApiKey.user_id.is_(None))
    else:
        stmt = stmt.where(LLMApiKey.user_id == user_id)

    providers: list[dict] = []
    for row in db.scalars(stmt.order_by(LLMApiKey.id)).all():
        creds = decrypt_credentials(row.key_ciphertext) or {}
        key = str(creds.get("api_key") or "")
        if not key:
            continue
        providers.append(
            {
                "id": row.id,
                "label": row.label or row.provider,
                "provider": row.provider,
                "base_url": row.base_url,
                "api_key": key,
                "models": [row.model],
            }
        )
    return providers


def _log(job: JobPost, message: str) -> None:
    stamp = _now().strftime("%H:%M:%S")
    job.logs = [*(job.logs or []), f"{stamp} {message}"][-60:]


# X rate-limits search hard for new accounts. When that happens, pause the
# keyword searches instead of hammering and making the limit worse.
_SEARCH_PAUSE: dict[int | None, datetime] = {}
SEARCH_PAUSE_MINUTES = 45
# Jobs held because no model was available at scan time.
DRAFT_WAIT_MINUTES = 20


# ---------------------------------------------------------------------- scan

def _search(query: str, count: int, creds: dict | None, user_id: int | None = None) -> dict:
    return executor.run_script(
        "search", {"query": query, "count": count}, creds=creds, user_id=user_id
    )


def _feed(
    count: int,
    creds: dict | None,
    scrolls: int = 8,
    user_id: int | None = None,
) -> dict:
    return executor.run_script(
        "feed", {"count": count, "scrolls": scrolls}, creds=creds, user_id=user_id
    )


def _looks_like_job_feed(content: str) -> bool:
    """The 'HIRING via <company>: visa sponsorship' template used by feeds."""
    return bool(
        re.search(
            r"^\s*(?:hiring|now hiring)\s+via\b|"
            r"\b(?:sponsors? visas?|will sponsor your visa|can sponsor visas?|"
            r"visa sponsorship (?:to|in) (?:the )?(?:us|uk|eu|canada|germany|"
            r"australia|singapore|ireland|france|switzerland|japan|netherlands))\b",
            content or "",
            re.I,
        )
    )


def _repeat_poster(db: Session, user_id: int | None, handle: str, days: int = 14) -> int:
    """How many distinct posts this handle made recently (feed vs individual)."""
    clean = (handle or "").strip().lstrip("@").lower()
    if not clean:
        return 0
    stmt = select(func.count(func.distinct(JobPost.content_hash))).where(
        func.lower(JobPost.author_handle) == clean,
        JobPost.discovered_at >= _now() - timedelta(days=days),
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    return int(db.scalar(stmt) or 0)


def scan(
    db: Session,
    *,
    manual: bool = False,
    run: Run | None = None,
    user_id: int | None = None,
    feed_only: bool = False,
    feed_count: int = 40,
    feed_scrolls: int = 8,
) -> Run:
    """Discover fresh job posts and prepare drafts for one user.

    ``feed_only`` is the idle pass: the agent has nothing queued, so it scrolls
    the home feed deeper instead of repeating the keyword searches. More feed
    pages means more chances to catch a founder's fresh hiring post.
    """
    if run is None:
        run = Run(kind="scan", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats = {
        "queries": 0,
        "posts_seen": 0,
        "posts_new": 0,
        "duplicates": 0,
        "relevant": 0,
        "queued": 0,
        "pending_approval": 0,
        "rejected": 0,
        "errors": [],
        "feed_posts": 0,
    }

    try:
        profile = get_profile(db, user_id)
        if profile is None:
            raise PipelineError("Set up your profile first (upload a resume or fill the form).")

        settings_row = get_settings_row(db, user_id)
        if not manual and not settings_row.enabled:
            run.status = "skipped"
            run.stats = {**stats, "errors": ["agent is paused"]}
            run.finished_at = _now()
            db.commit()
            return run

        account = accounts.active_account(db, user_id)
        if account is None:
            raise PipelineError("Connect your X account first.")
        creds = accounts.account_credentials(account)
        if not creds:
            raise PipelineError("The stored X session could not be read. Reconnect the account.")

        keywords = [] if feed_only else query_lab.select_keywords(db, profile, user_id)
        stats["queries"] = len(keywords)
        stats["keywords"] = [row.keyword for row in keywords]
        stats["mode"] = "feed-only" if feed_only else "search+feed"

        raw_posts: list[dict] = []
        seen_by_keyword: dict[str, int] = {}
        search_deadline = _now() + timedelta(seconds=SEARCH_BUDGET_S)

        def budget_left() -> bool:
            return _now() < search_deadline

        # The home feed covers accounts the user follows - often founders who
        # post a role directly instead of using a job board.
        feed_result = _feed(
            max(1, min(feed_count, 100)),
            creds,
            scrolls=max(1, min(feed_scrolls, 20)),
            user_id=user_id,
        )
        if feed_result.get("success"):
            feed_posts = (feed_result.get("data") or {}).get("posts") or []
            for post in feed_posts:
                post["_keyword"] = "home feed"
            raw_posts.extend(feed_posts)
            stats["feed_posts"] = len(feed_posts)
        else:
            stats["errors"].append(
                f"feed skipped: {feed_result.get('error') or feed_result.get('code')}"
            )

        pause_until = _SEARCH_PAUSE.get(user_id)
        if pause_until is not None and _now() < pause_until:
            stats["errors"].append(
                "search paused until "
                f"{pause_until.strftime('%H:%M')} UTC (X rate limit) - feed only"
            )
        else:
            for row in keywords:
                if not budget_left():
                    stats["errors"].append("search budget exhausted - remaining keywords skipped")
                    break
                result = _search(
                    query_lab.wrap_query(row.keyword, settings_row, profile=profile),
                    settings_row.max_posts_per_scan,
                    creds,
                    user_id=user_id,
                )
                data = result.get("data") or {}
                posts = data.get("posts") or []

                if not result.get("success"):
                    error_text = str(result.get("error") or result.get("code") or "")
                    stats["errors"].append(f"search failed: {error_text}")
                    if result.get("code") == "SESSION_EXPIRED":
                        account.status = "expired"
                        db.commit()
                        break
                    if "rate" in error_text.lower():
                        _SEARCH_PAUSE[user_id] = _now() + timedelta(
                            minutes=SEARCH_PAUSE_MINUTES
                        )
                        stats["errors"].append(
                            f"search paused for {SEARCH_PAUSE_MINUTES} min: X rate limit"
                        )
                        break
                    continue

                for post in posts:
                    post["_keyword"] = row.keyword
                raw_posts.extend(posts)

        stats["posts_seen"] = len(raw_posts)

        existing_stmt = select(JobPost.post_id)
        hashes_stmt = select(JobPost.content_hash)
        if user_id is not None:
            existing_stmt = existing_stmt.where(JobPost.user_id == user_id)
            hashes_stmt = hashes_stmt.where(JobPost.user_id == user_id)

        existing = set(db.scalars(existing_stmt).all())
        existing_hashes = {value for value in db.scalars(hashes_stmt).all() if value}
        fresh_rows: list[JobPost] = []
        now = _now()

        for raw in raw_posts:
            post_id = str(raw.get("post_id") or "").strip()
            if not post_id or post_id in existing:
                continue
            text = str(raw.get("post_content") or "").strip()
            handle = str(raw.get("author_handle") or "").lstrip("@")
            if discovery.is_own_post(handle, account.username):
                continue
            if not discovery.looks_like_job_post(text):
                continue

            posted_at = _parse_time(raw.get("posted_at"))
            if not discovery.is_fresh(posted_at, settings_row.lookback_hours, now):
                continue
            if posted_at is not None and now - posted_at > timedelta(hours=X_MAX_AGE_HOURS):
                stats["rejected"] += 1
                continue

            fingerprint = discovery.content_fingerprint(text)
            if fingerprint and fingerprint in existing_hashes:
                # Same job reposted by a different account.
                stats["duplicates"] += 1
                continue

            row = JobPost(
                user_id=user_id,
                post_id=post_id,
                post_url=str(raw.get("post_url") or f"https://x.com/i/web/status/{post_id}"),
                author_handle=handle,
                author_name=str(raw.get("author_name") or ""),
                content=text,
                content_hash=fingerprint,
                posted_at=posted_at,
                query_text=str(raw.get("_keyword") or ""),
                status="new",
            )
            db.add(row)
            fresh_rows.append(row)
            existing.add(post_id)
            if fingerprint:
                existing_hashes.add(fingerprint)
            # Only fresh posts count as "seen" for keyword quality; duplicates
            # would otherwise make every good keyword look useless.
            keyword = str(raw.get("_keyword") or "")
            if keyword:
                seen_by_keyword[keyword] = seen_by_keyword.get(keyword, 0) + 1

        stats["posts_new"] = len(fresh_rows)
        if not fresh_rows:
            _record_keywords(db, keywords, seen_by_keyword, [])
            db.commit()
            run.status = "completed"
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            db.refresh(run)
            return run

        db.flush()
        # Release the write lock before the model work below. Drafting opens its
        # own short database session (ChatGPT thread bookkeeping), and SQLite
        # would deadlock if this scan kept an open write transaction.
        db.commit()

        scored = discovery.score_posts(profile, fresh_rows)
        examples_stmt = select(DraftExample).order_by(DraftExample.id.desc()).limit(3)
        if user_id is not None:
            examples_stmt = examples_stmt.where(DraftExample.user_id == user_id)
        examples = list(db.scalars(examples_stmt).all())
        draft_deadline = _now() + timedelta(seconds=DRAFT_BUDGET_S)
        providers = llm_providers(db, user_id)
        browser_draft = bool(settings_row.chatgpt_browser_enabled) and browser_chatgpt.connected(user_id)
        for job in fresh_rows:
            row = scored.get(job.post_id, {})
            job.relevance = int(row.get("relevance") or 0)
            job.company = str(row.get("company") or "")[:200]
            job.role = str(row.get("role") or "")[:200]
            job.job_location = str(row.get("job_location") or "")[:200]
            job.apply_method = str(row.get("apply_method") or "unknown")[:80]
            job.contact = str(row.get("contact") or "")[:200]
            job.required_experience_months = int(row.get("required_experience_months") or 0)
            job.reason = str(row.get("reason") or "")

            email = discovery.extract_contact_email(job.content)
            url = discovery.extract_apply_url(job.content)
            job.contact_email = email or str(row.get("contact_email") or "")[:200]
            job.apply_url = url or str(row.get("apply_url") or "")[:500]
            detected = discovery.detect_apply_method(
                job.content, email=job.contact_email, url=job.apply_url
            )
            method = detected if detected != "unknown" else str(row.get("apply_method") or "dm")
            job.outreach_method = "dm" if method in ("reply", "") else method

            job.author_type = str(
                row.get("author_type") or discovery.classify_author(job.author_handle, job.author_name)
            )
            if job.author_type == "person" and (
                _looks_like_job_feed(job.content)
                or _repeat_poster(db, user_id, job.author_handle) >= 5
            ):
                # A feed posting the same "HIRING via ..." template across many
                # companies is not the individual hirer the DM is written for.
                job.author_type = "job_board"
                _log(job, "multi-company job feed - treated as a job board, not a person")
            # Job boards and aggregator accounts rarely read replies. Keep their
            # apply link or email, but never send a public reply/DM to them.
            if job.author_type == "job_board":
                if job.outreach_method == "email" and job.contact_email:
                    pass
                elif (job.apply_url or "").strip():
                    job.outreach_method = "link"
                else:
                    job.status = "rejected"
                    job.decision_reason = "job-board account without an apply link - skipped"
                    stats["rejected"] += 1
                    _log(job, job.decision_reason)
                    continue

            spam = spam_guard.assess(job.content, job.author_handle)
            job.spam_score = spam["score"]
            job.spam_reasons = spam["reasons"]

            reported = {str(handle).lstrip("@").lower() for handle in (settings_row.reported_handles or [])}
            if job.author_handle.lstrip("@").lower() in reported:
                job.status = "rejected"
                job.decision_reason = "you reported this account as fake"
                stats["rejected"] += 1
                _log(job, "you reported this account as fake - skipped")
                continue

            if job.spam_score >= spam_guard.REJECT_THRESHOLD:
                job.status = "rejected"
                job.decision_reason = (
                    f"fake-post score {job.spam_score}/100: " + "; ".join(job.spam_reasons[:3])
                )
                stats["rejected"] += 1
                _log(job, job.decision_reason)
                continue

            avoid = discovery.matches_avoid(profile, job.content)
            if avoid:
                job.status = "rejected"
                job.decision_reason = f"you marked '{avoid}' as not a fit"
                stats["rejected"] += 1
                _log(job, f"you marked '{avoid}' as not a fit - skipped")
                continue

            mismatch = discovery.domain_mismatch(profile, job.content)
            if mismatch:
                job.status = "rejected"
                job.decision_reason = (
                    f"{mismatch} (your resume is {(profile.domain or 'tech')})"
                )
                stats["rejected"] += 1
                _log(job, f"{mismatch} (your resume is {(profile.domain or 'tech')}) - skipped")
                continue

            gap = _experience_gap(profile, job)
            if gap:
                job.status = "rejected"
                job.decision_reason = gap
                stats["rejected"] += 1
                _log(job, gap)
                continue

            eligibility = discovery.eligibility_gap(profile, job.content)
            if eligibility:
                job.status = "rejected"
                job.decision_reason = eligibility
                stats["rejected"] += 1
                _log(job, eligibility)
                continue

            if job.relevance < settings_row.relevance_threshold:
                job.status = "rejected"
                job.decision_reason = (
                    f"relevance {job.relevance} < {settings_row.relevance_threshold}"
                )
                stats["rejected"] += 1
                _log(job, f"relevance {job.relevance} < {settings_row.relevance_threshold} - skipped")
                continue

            stats["relevant"] += 1

            # External apply link (or a post that says "Apply Link:" but kept
            # the URL in X's link card) is applied to manually. Never send a
            # public reply or DM for it. A post that gives an email address is
            # an email application even when it links somewhere else.
            if not job.contact_email and (
                (job.apply_url or "").strip() or discovery.mentions_apply_link(job.content)
            ):
                job.outreach_method = "link"
                job.reply_text = ""
                job.dm_text = ""
                job.confidence = 0.0
                if (job.apply_url or "").strip():
                    job.status = "new"
                    job.decision_reason = (
                        "external apply link found - apply on the company site; no reply or DM sent"
                    )
                    _log(job, "external apply link - added to Apply links, nothing sent")
                else:
                    # The URL is hidden in X's link card. Keep the job in the
                    # Apply links tab by pointing at the post itself.
                    job.apply_url = job.post_url
                    job.status = "new"
                    job.decision_reason = (
                        "application link is inside the post - open the post to apply; "
                        "no reply or DM sent"
                    )
                    _log(job, "apply link is inside the post - added to Apply links, nothing sent")
                continue

            resume = resume_pick.pick_best(db, job)
            if resume is not None:
                job.resume_id = resume.id
                job.resume_label = (resume.label or resume.filename)[:120]
            if job.outreach_method == "email":
                draft = email_writer.write(
                    db,
                    job,
                    profile,
                    user_id,
                    providers=providers,
                    browser=browser_draft,
                )
                job.reply_text = ""
                job.dm_text = draft.get("body") or ""
                job.email_subject = draft.get("subject") or ""
                job.email_body = draft.get("body") or ""
                job.confidence = float(draft["confidence"])
                job.uncertainties = draft["uncertainties"]
                job.generic_draft = False
            else:
                earlier_dms, _last_dm = dm_stats(db, job)
                draft = composer.compose(
                    profile,
                    job,
                    examples,
                    budget_s=max(0.0, (draft_deadline - _now()).total_seconds()),
                    follow_up=earlier_dms,
                    providers=providers,
                    browser_fallback=browser_draft,
                    browser_user_id=user_id,
                )
                job.reply_text = draft["reply_text"]
                job.dm_text = draft["dm_text"]
                job.confidence = float(draft["confidence"])
                job.uncertainties = draft["uncertainties"]
                job.generic_draft = bool(draft.get("generic"))

            if draft.get("template"):
                # No model was available, so this draft is a generic template.
                # Never park that in Approvals: hold the job and try again once
                # the model is back.
                job.status = "draft_wait"
                job.reply_text = ""
                job.dm_text = ""
                job.email_body = ""
                job.email_subject = ""
                job.confidence = 0.0
                job.decision_reason = "waiting for the AI to write a real draft"
                job.next_retry_at = (_now() + timedelta(minutes=20)).replace(tzinfo=None)
                _log(job, "no AI available - draft postponed")
                continue

            if draft.get("eligible") is False:
                reason = (
                    str(draft.get("eligibility_reason") or draft.get("reason") or "").strip()
                    or "the candidate does not qualify"
                )
                job.status = "rejected"
                job.decision_reason = f"not eligible: {reason}"
                job.reply_text = ""
                job.dm_text = ""
                job.email_body = ""
                job.email_subject = ""
                job.confidence = 0.0
                stats["rejected"] += 1
                _log(job, job.decision_reason)
                continue

            veto = composer.auto_reject_reason(draft.get("uncertainties"))
            if veto:
                job.status = "rejected"
                job.decision_reason = f"not a fit per the model ({veto}) - rejected"
                job.reply_text = ""
                job.dm_text = ""
                job.confidence = 0.0
                stats["rejected"] += 1
                _log(job, job.decision_reason)
                continue

            if job.confidence <= 0.15 and not (job.dm_text or job.email_body):
                # The model was not sure and produced nothing usable. This is
                # not a job for the human to review; it is a no.
                job.status = "rejected"
                job.decision_reason = "the model was not confident and wrote no usable draft"
                job.reply_text = ""
                job.dm_text = ""
                stats["rejected"] += 1
                _log(job, job.decision_reason)
                continue

            blockers = composer.blockers_for(job, draft)
            allowed, dm_count, dm_reason = dm_followup_allowed(db, job)
            if not allowed:
                # Too many DMs already, or a follow-up would be too soon: this
                # post gets a public reply instead of another DM.
                job.dm_text = ""
                draft["dm_text"] = ""
                job.outreach_method = "reply"
                blockers = [b for b in blockers if b != "no DM draft"]
                _log(job, dm_reason)
            elif dm_count > 0:
                _log(job, f"follow-up DM #{dm_count + 1} to @{job.author_handle} (no reply yet)")
            job.status, why = _decide(
                job,
                settings_row,
                blockers,
                email_ready=email_accounts.configured(db, user_id),
            )
            job.decision_reason = why
            _log(job, why)
            if job.status == "queued":
                stats["queued"] += 1
            else:
                stats["pending_approval"] += 1

        _record_keywords(db, keywords, seen_by_keyword, fresh_rows)
        db.commit()
        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        db.rollback()
        logger.exception("scan failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


def expire_stale_linkedin(
    db: Session,
    user_id: int | None = None,
    max_age_minutes: int = LINKEDIN_MAX_AGE_MINUTES,
) -> int:
    """Close LinkedIn listings that are older than the freshness window.

    The jobs board is crowded; a listing that has been open for a few hours
    already has hundreds of applicants. These rows stay in history as rejected
    (with the reason), but they leave Apply links and Approvals.
    """
    cutoff = _now() - timedelta(minutes=max_age_minutes)
    stmt = select(JobPost).where(
        JobPost.source == "linkedin",
        JobPost.status.in_(("new", "pending_approval", "queued")),
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    expired = 0
    for job in db.scalars(stmt).all():
        posted = _as_utc(job.posted_at) or _as_utc(job.discovered_at)
        if posted is not None and posted >= cutoff:
            continue
        job.status = "rejected"
        job.decision_reason = (
            f"older than {max_age_minutes // 60} hours - LinkedIn jobs fill up fast"
        )
        job.reply_text = ""
        job.dm_text = ""
        job.email_body = ""
        job.email_subject = ""
        _log(job, job.decision_reason)
        expired += 1
    if expired:
        db.commit()
    return expired


def _linkedin_post_terms(db: Session, profile: Profile, settings_row: AgentSettings, limit: int = 3) -> list[str]:
    roles = list(discovery.selected_roles(profile)[:4]) + list(discovery.infer_adjacent_roles(profile, limit=2))
    skills = [str(skill).strip() for skill in (profile.skills or []) if str(skill).strip()][:3]
    terms: list[str] = []
    # Skill + role searches tend to surface individual hirers; broad titles are
    # dominated by job-board pages.
    for skill in skills:
        terms.append(f"hiring {skill} developer")
    for role in roles[:3]:
        terms.append(f"I am hiring {role}")
        terms.append(f"we are hiring {role}")
    for role in roles[:2]:
        terms.append(f"looking for {role}")
        terms.append(f"hiring for my team {role}")
    terms.extend(["I am hiring", "we are hiring", "multiple openings"])

    recent = [str(term) for term in (settings_row.linkedin_post_terms or [])]
    known = {term.lower() for term in recent}
    unseen = [term for term in terms if term.lower() not in known]
    chosen = (unseen or terms)[:limit]
    settings_row.linkedin_post_terms = (recent + chosen)[-12:]
    db.commit()
    return chosen


def scan_linkedin_posts(
    db: Session,
    *,
    manual: bool = False,
    run: Run | None = None,
    user_id: int | None = None,
) -> Run:
    """Find individual hiring posts on LinkedIn.

    Needs a connected LinkedIn session. Only posts by people (not company
    pages), with a real hiring signal and a matching role, become job cards.
    The text search is keyword based, like X, but it never runs without a
    session because LinkedIn has no public post search.
    """
    if run is None:
        run = Run(kind="scan", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats: dict = {
        "source": "linkedin_posts",
        "queries": 0,
        "keywords": [],
        "posts_seen": 0,
        "posts_new": 0,
        "duplicates": 0,
        "relevant": 0,
        "rejected": 0,
        "rejected_reasons": {},
        "errors": [],
    }

    try:
        profile = get_profile(db, user_id)
        if profile is None:
            raise PipelineError("Set up your profile first (upload a resume or fill the form).")
        settings_row = get_settings_row(db, user_id)
        if not settings_row.linkedin_posts_enabled:
            run.status = "skipped"
            run.stats = {**stats, "errors": ["LinkedIn post search is turned off"]}
            run.finished_at = _now()
            db.commit()
            return run
        if not manual and not settings_row.enabled:
            run.status = "skipped"
            run.stats = {**stats, "errors": ["agent is paused"]}
            run.finished_at = _now()
            db.commit()
            return run

        account = linkedin_accounts.active_account(db, user_id)
        max_age_hours = max(1, min(24, int(settings_row.linkedin_max_age_hours or 6)))
        max_age_minutes = max_age_hours * 60
        creds = linkedin_accounts.credentials(account) if account else None
        if not creds:
            run.status = "skipped"
            run.stats = {
                **stats,
                "errors": ["connect your LinkedIn account to search hiring posts"],
            }
            run.finished_at = _now()
            db.commit()
            return run

        pause_until = _as_utc(settings_row.linkedin_posts_pause_until)
        if pause_until is not None and _now() < pause_until:
            run.status = "skipped"
            run.stats = {
                **stats,
                "errors": [
                    "LinkedIn posts are paused after a rate limit until "
                    + pause_until.strftime("%H:%M UTC")
                ],
            }
            run.finished_at = _now()
            db.commit()
            return run

        alive, reason = linkedin_posts.check_session(creds)
        if not alive:
            account.status = "expired"
            db.commit()
            run.status = "skipped"
            run.stats = {**stats, "errors": [f"LinkedIn session expired: {reason}"]}
            run.finished_at = _now()
            db.commit()
            return run

        rows = linkedin_post_keywords.pick(db, profile, user_id)
        terms = [row.keyword for row in rows]
        stats["queries"] = len(terms)
        stats["keywords"] = terms
        per_keyword = {term: {"seen": 0, "relevant": 0} for term in terms}

        existing_stmt = select(JobPost.post_id)
        if user_id is not None:
            existing_stmt = existing_stmt.where(JobPost.user_id == user_id)
        existing = set(db.scalars(existing_stmt).all())

        created = 0
        for row in rows:
            term = row.keyword
            try:
                posts = linkedin_posts.search_posts(creds, term, limit=10, date_posted="past-24h")
            except linkedin_posts.PostsAuthRequired:
                account.status = "expired"
                db.commit()
                stats["errors"].append("LinkedIn rejected the session - reconnect it")
                break
            except linkedin_posts.PostsBlocked as exc:
                settings_row.linkedin_posts_pause_until = (
                    linkedin_posts.cooldown_until() or _now() + timedelta(minutes=90)
                ).replace(tzinfo=None)
                db.commit()
                stats["errors"].append(f"LinkedIn posts paused: {exc.reason}")
                break
            except linkedin_posts.PostsUnavailable as exc:
                stats["errors"].append(f"post search failed: {exc}")
                continue

            stats["posts_seen"] += len(posts)
            per_keyword[term]["seen"] += len(posts)
            for post in posts:
                content = str(post.get("content") or "").strip()
                if not content:
                    continue
                post_id = f"li-post:{post.get('post_id') or ''}"[:40]
                if not post_id or post_id in existing:
                    stats["duplicates"] += 1
                    continue

                posted_at = post.get("posted_at")
                if posted_at is not None:
                    posted_at = _as_utc(posted_at)
                    if posted_at is not None and _now() - posted_at > timedelta(
                        minutes=max_age_minutes
                    ):
                        stats["rejected"] += 1
                        key = f"older than {max_age_hours} hours"
                        stats["rejected_reasons"][key] = (
                            stats["rejected_reasons"].get(key, 0) + 1
                        )
                        continue

                verdict = linkedin_post_filter.assess(profile, post)
                if not verdict["ok"]:
                    stats["rejected"] += 1
                    key = str(verdict["reason"])[:80]
                    stats["rejected_reasons"][key] = stats["rejected_reasons"].get(key, 0) + 1
                    continue
                if int(verdict["relevance"]) < LINKEDIN_MIN_RELEVANCE:
                    stats["rejected"] += 1
                    key = f"weak match (score {verdict['relevance']})"
                    stats["rejected_reasons"][key] = stats["rejected_reasons"].get(key, 0) + 1
                    continue

                profile_url = str(post.get("author_profile_url") or "")
                handle = profile_url.rstrip("/").split("/")[-1][:80] if "/in/" in profile_url else ""
                job = JobPost(
                    user_id=user_id,
                    post_id=post_id,
                    source="linkedin",
                    source_kind="post",
                    post_url=str(post.get("post_url") or "")[:400],
                    author_handle=handle,
                    author_name=str(post.get("author_name") or "")[:200],
                    content=content[:12000],
                    content_hash=discovery.content_fingerprint(content[:800]),
                    posted_at=posted_at,
                    query_text=term,
                    status="new",
                    relevance=int(verdict["relevance"]),
                    company=str(verdict["company"] or "")[:200],
                    role=str(verdict["role"] or "")[:200],
                    job_location=str(verdict["location"] or "")[:200],
                    apply_method="link",
                    outreach_method="link",
                    apply_url=str(post.get("post_url") or "")[:500],
                    required_experience_months=discovery.required_experience_months(content),
                    author_type="person",
                    reason=(
                        "individual hiring post"
                        + (" - high-volume hiring" if verdict.get("high_volume") else "")
                    ),
                    spam_score=0,
                    spam_reasons=[],
                    decision_reason=(
                        "LinkedIn hiring post - open it on LinkedIn; no automatic DM"
                    ),
                    confidence=0.0,
                )
                db.add(job)
                existing.add(post_id)
                created += 1
                stats["relevant"] += 1
                per_keyword[term]["relevant"] += 1
                _log(job, "found a LinkedIn hiring post - added to Apply links")

        linkedin_post_keywords.record(db, rows, per_keyword)
        db.commit()
        stats["posts_new"] = created
        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        db.rollback()
        logger.exception("LinkedIn post scan failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


def _company_handle(company_url: str, company: str) -> str:
    match = re.search(r"/company/([^/?#]+)", company_url or "")
    if match:
        return match.group(1)[:80]
    return re.sub(r"[^a-z0-9]+", "-", (company or "").lower()).strip("-")[:80]


def scan_linkedin(
    db: Session,
    *,
    manual: bool = False,
    run: Run | None = None,
    user_id: int | None = None,
    detail_budget: int | None = None,
) -> Run:
    """Find jobs on LinkedIn's public jobs board.

    No login and no cookies: the guest endpoints serve the same cards a
    logged-out visitor sees. Only cards posted in the last two hours are added
    (LinkedIn jobs fill up fast), and a pass runs one role search because the
    board throttles per-IP after a couple of requests. Detail pages are off by
    default (``detail_budget=0``); the card carries title, company, location and
    posting time. Everything found here is an apply link; nothing is replied to
    or DMed.
    """
    if run is None:
        run = Run(kind="scan", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats: dict = {
        "source": "linkedin",
        "queries": 0,
        "keywords": [],
        "posts_seen": 0,
        "posts_new": 0,
        "duplicates": 0,
        "relevant": 0,
        "rejected": 0,
        "rejected_reasons": {},
        "details_opened": 0,
        "errors": [],
    }

    try:
        profile = get_profile(db, user_id)
        if profile is None:
            raise PipelineError("Set up your profile first (upload a resume or fill the form).")

        settings_row = get_settings_row(db, user_id)
        if not settings_row.linkedin_enabled:
            run.status = "skipped"
            run.stats = {**stats, "errors": ["LinkedIn search is turned off"]}
            run.finished_at = _now()
            db.commit()
            return run
        if not manual and not settings_row.enabled:
            run.status = "skipped"
            run.stats = {**stats, "errors": ["agent is paused"]}
            run.finished_at = _now()
            db.commit()
            return run

        li_account = linkedin_accounts.active_account(db, user_id)
        li_creds = linkedin_accounts.credentials(li_account) if li_account else None
        if detail_budget is None:
            # With a session we can read a few descriptions and check the stated
            # experience. Without one, stay card-only (the public board).
            detail_budget = 3 if li_creds else 0

        pause_until = _as_utc(settings_row.linkedin_pause_until)
        if pause_until is not None and _now() < pause_until:
            run.status = "skipped"
            run.stats = {
                **stats,
                "errors": [
                    "LinkedIn is paused after a rate limit until "
                    + pause_until.strftime("%H:%M UTC")
                ],
            }
            run.finished_at = _now()
            db.commit()
            return run

        blocked_until = linkedin_guest.cooldown_until()
        if blocked_until is not None and _now() < blocked_until:
            run.status = "skipped"
            run.stats = {
                **stats,
                "errors": [
                    "LinkedIn is cooling down after a block until "
                    + blocked_until.strftime("%H:%M UTC")
                ],
            }
            run.finished_at = _now()
            db.commit()
            return run

        keywords = linkedin_keywords.pick_terms(db, profile, user_id)
        stats["queries"] = len(keywords)
        stats["keywords"] = [row.keyword for row in keywords]
        if not keywords:
            run.status = "completed"
            run.stats = {**stats, "errors": ["no LinkedIn keywords yet"]}
            run.finished_at = _now()
            db.commit()
            return run

        junior = linkedin_jobs.is_junior(profile)
        max_age_hours = max(1, min(24, int(settings_row.linkedin_max_age_hours or 6)))
        max_age_minutes = max_age_hours * 60
        experience = (1, 2, 3) if junior else (3, 4, 5)
        job_types = "F,I,C" if junior else "F,C"
        since_hours = max_age_hours

        existing_stmt = select(JobPost.post_id)
        hashes_stmt = select(JobPost.content_hash)
        if user_id is not None:
            existing_stmt = existing_stmt.where(JobPost.user_id == user_id)
            hashes_stmt = hashes_stmt.where(JobPost.user_id == user_id)
        existing = set(db.scalars(existing_stmt).all())
        existing_hashes = {value for value in db.scalars(hashes_stmt).all() if value}

        per_keyword = {row.keyword: {"seen": 0, "relevant": 0} for row in keywords}
        created: list[JobPost] = []
        details_opened = 0
        stop = False

        def reject(reason: str) -> None:
            stats["rejected"] += 1
            key = " ".join((reason or "not a fit").split())[:90]
            reasons = stats["rejected_reasons"]
            reasons[key] = int(reasons.get(key, 0)) + 1

        def remember_rejected(
            card: dict,
            post_id: str,
            reason: str,
            *,
            title: str,
            company: str,
            location: str,
            keyword: str,
            relevance: int = 0,
            detail: dict | None = None,
        ) -> None:
            """Keep a row for a card that was examined and rejected.

            Without it the same top cards were opened and rejected on every
            pass, so the small detail budget never reached the rest of the
            search results.
            """
            post_url = str(card.get("url") or "") or (
                f"https://www.linkedin.com/jobs/view/{card['job_id']}/"
            )
            fingerprint = (
                discovery.content_fingerprint(f"{company} {title} {location}")
                if company and title
                else ""
            )
            entry = JobPost(
                user_id=user_id,
                post_id=post_id,
                source="linkedin",
                source_job_id=str(card["job_id"]),
                post_url=post_url[:400],
                author_handle=_company_handle(
                    (detail or {}).get("company_url") or "", company
                ),
                author_name=(company or "")[:200],
                content=f"{title} at {company}".strip(),
                content_hash=fingerprint,
                posted_at=linkedin_guest.posted_datetime(
                    card.get("posted_text")
                    or card.get("posted_at")
                    or (detail or {}).get("posted_text")
                    or (detail or {}).get("posted_at")
                ),
                query_text=keyword[:200],
                status="rejected",
                relevance=max(0, int(relevance or 0)),
                company=(company or "")[:200],
                role=(title or "")[:200],
                job_location=(location or "")[:200],
                apply_method="link",
                outreach_method="link",
                apply_url=post_url[:500],
                author_type="company",
                decision_reason=(reason or "not a fit")[:500],
                reason=(reason or "")[:500],
            )
            db.add(entry)
            existing.add(post_id)
            if fingerprint:
                existing_hashes.add(fingerprint)

        def remember_block() -> None:
            until = linkedin_guest.cooldown_until() or (_now() + timedelta(minutes=90))
            settings_row.linkedin_pause_until = until.replace(tzinfo=None)
            db.commit()

        for row in keywords:
            if stop:
                break
            try:
                cards = linkedin_guest.search_jobs(
                    row.keyword,
                    since_hours=since_hours,
                    experience=experience,
                    job_types=job_types,
                )
            except linkedin_guest.LinkedInBlocked as exc:
                stats["errors"].append(f"LinkedIn paused: {exc.reason}")
                remember_block()
                break
            except linkedin_guest.LinkedInError as exc:
                stats["errors"].append(f"search failed for '{row.keyword}': {exc}")
                continue

            stats["posts_seen"] += len(cards)
            per_keyword[row.keyword]["seen"] += len(cards)

            for card in cards:
                title = str(card.get("title") or "").strip()
                if not title:
                    continue

                # Cheap title gate before spending a detail request.
                if junior and (
                    linkedin_jobs.SENIOR_TITLE_RE.search(title)
                    or linkedin_jobs.LEVEL_NUMBER_RE.search(title)
                ):
                    reject("senior title")
                    continue
                if (
                    linkedin_jobs.is_tech_profile(profile)
                    and linkedin_jobs.NON_TECH_TITLE_RE.search(title)
                ):
                    reject("not a software role")
                    continue
                if not linkedin_jobs.role_points(profile, title):
                    reject("not one of your target roles")
                    continue

                posted_value = card.get("posted_text") or card.get("posted_at")
                age_minutes = linkedin_guest.posted_age_minutes(posted_value)
                if age_minutes is None or age_minutes > max_age_minutes:
                    reject(
                        f"older than {max_age_hours} hours"
                        + (f" ({posted_value})" if posted_value else "")
                    )
                    continue

                post_id = f"li:{card['job_id']}"
                if post_id in existing:
                    stats["duplicates"] += 1
                    continue

                detail: dict = {}
                detail_attempted = False
                if details_opened < detail_budget and li_creds:
                    detail_attempted = True
                    try:
                        detail = linkedin_posts.job_detail(li_creds, card["job_id"])
                    except linkedin_posts.PostsAuthRequired:
                        li_account.status = "expired"
                        db.commit()
                        stats["errors"].append("LinkedIn session expired while reading a job")
                        stop = True
                        break
                    except linkedin_posts.PostsBlocked as exc:
                        stats["errors"].append(f"LinkedIn paused: {exc.reason}")
                        remember_block()
                        stop = True
                        break
                    except linkedin_posts.PostsUnavailable as exc:
                        stats["errors"].append(f"description not read ({exc}) - skipped")
                        continue
                    details_opened += 1
                    stats["details_opened"] = details_opened

                # Only an attempted-but-empty detail should skip the card. Jobs
                # beyond the detail budget are still judged on title, company,
                # location and posting time.
                if detail_attempted and not detail:
                    stats["errors"].append(
                        "description not read - experience could not be checked, skipped"
                    )
                    continue

                verdict = linkedin_jobs.assess(profile, card, detail)
                if not verdict["ok"]:
                    reason = str(verdict["reason"])
                    reject(reason)
                    remember_rejected(
                        card,
                        post_id,
                        reason,
                        title=str(verdict["title"] or title),
                        company=str(verdict["company"] or ""),
                        location=str(verdict["location"] or ""),
                        keyword=row.keyword,
                        relevance=int(verdict["relevance"] or 0),
                        detail=detail,
                    )
                    continue
                if int(verdict["relevance"]) < LINKEDIN_MIN_RELEVANCE:
                    reason = f"weak match (score {verdict['relevance']})"
                    reject(reason)
                    remember_rejected(
                        card,
                        post_id,
                        reason,
                        title=str(verdict["title"] or title),
                        company=str(verdict["company"] or ""),
                        location=str(verdict["location"] or ""),
                        keyword=row.keyword,
                        relevance=int(verdict["relevance"] or 0),
                        detail=detail,
                    )
                    continue

                company = verdict["company"]
                location = verdict["location"]
                fingerprint = discovery.content_fingerprint(
                    f"{company} {verdict['title']} {location}"
                )
                if fingerprint and fingerprint in existing_hashes:
                    stats["duplicates"] += 1
                    continue

                apply_url = str(card.get("url") or "") or (
                    f"https://www.linkedin.com/jobs/view/{card['job_id']}/"
                )
                description = str(detail.get("description") or "").strip()
                header = f"{verdict['title']} at {company}"
                if location:
                    header += f"\n{location}"
                if description:
                    content = f"{header}\n\n{description}".strip()[:12000]
                else:
                    content = (
                        f"{header}\n\nOpen on LinkedIn to read the full job description "
                        "and apply."
                    ).strip()

                job = JobPost(
                    user_id=user_id,
                    post_id=post_id,
                    source="linkedin",
                    source_job_id=str(card["job_id"]),
                    post_url=apply_url,
                    author_handle=_company_handle(detail.get("company_url") or "", company),
                    author_name=company[:200],
                    content=content,
                    content_hash=fingerprint,
                    posted_at=linkedin_guest.posted_datetime(
                        card.get("posted_text")
                        or card.get("posted_at")
                        or detail.get("posted_text")
                        or detail.get("posted_at")
                    ),
                    query_text=row.keyword,
                    status="new",
                    relevance=int(verdict["relevance"]),
                    company=company[:200],
                    role=verdict["title"][:200],
                    job_location=location[:200],
                    apply_method="link",
                    outreach_method="link",
                    apply_url=apply_url[:500],
                    required_experience_months=int(verdict["required_experience_months"] or 0),
                    author_type="company",
                    reason=(
                        "LinkedIn job - matches your role"
                        if description
                        else "LinkedIn job - title match (open it to read the full description)"
                    ),
                    spam_score=int(verdict["scam_score"] or 0),
                    spam_reasons=list(verdict["scam_reasons"] or []),
                    decision_reason=(
                        "LinkedIn job - apply on LinkedIn; no reply, DM or email sent"
                        + ("" if description else " (open it for the full description)")
                    ),
                    confidence=0.0,
                )
                db.add(job)
                created.append(job)
                existing.add(post_id)
                if fingerprint:
                    existing_hashes.add(fingerprint)
                per_keyword[row.keyword]["relevant"] += 1
                stats["relevant"] += 1
                _log(job, "found on LinkedIn jobs - added to Apply links")

        db.commit()
        linkedin_keywords.record(db, keywords, per_keyword)
        stats["posts_new"] = len(created)
        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        db.rollback()
        logger.exception("LinkedIn scan failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


NAUKRI_MAX_AGE_HOURS = 48
INDEED_MAX_AGE_HOURS = 48
INDEED_MAX_AGE_DAYS = 7
# Search cards below this score are not worth a human review. The board
# assessors allow a wider range for diagnostics, but the queues stay focused.
MIN_BOARD_RELEVANCE = 55


def expire_stale_naukri(
    db: Session, user_id: int | None = None, max_age_hours: int = NAUKRI_MAX_AGE_HOURS
) -> int:
    """Close Naukri listings that are older than the freshness window."""
    cutoff = _now() - timedelta(hours=max_age_hours)
    stmt = select(JobPost).where(
        JobPost.source == "naukri",
        JobPost.status.in_(("new", "pending_approval", "queued")),
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    expired = 0
    for job in db.scalars(stmt).all():
        posted = _as_utc(job.posted_at) or _as_utc(job.discovered_at)
        if posted is not None and posted >= cutoff:
            continue
        job.status = "rejected"
        job.decision_reason = f"older than {max_age_hours}h - Naukri jobs fill up fast"
        job.reply_text = ""
        job.dm_text = ""
        _log(job, job.decision_reason)
        expired += 1
    if expired:
        db.commit()
    return expired


def expire_stale_indeed(
    db: Session, user_id: int | None = None, max_age_days: int = INDEED_MAX_AGE_DAYS
) -> int:
    """Close Indeed listings that have been sitting in the queue too long."""
    cutoff = _now() - timedelta(days=max_age_days)
    stmt = select(JobPost).where(
        JobPost.source == "indeed",
        JobPost.status.in_(("new", "pending_approval", "queued")),
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    expired = 0
    for job in db.scalars(stmt).all():
        posted = _as_utc(job.posted_at) or _as_utc(job.discovered_at)
        if posted is not None and posted >= cutoff:
            continue
        job.status = "skipped"
        job.decision_reason = f"expired - older than {max_age_days} days"
        job.last_error = ""
        _log(job, job.decision_reason)
        expired += 1
    if expired:
        db.commit()
    return expired


def scan_naukri(
    db: Session,
    *,
    manual: bool = False,
    run: Run | None = None,
    user_id: int | None = None,
) -> Run:
    """Find fresh Naukri jobs and add them to Apply links for review.

    Naukri is searched in a real Chrome window (its edge blocks headless
    Chromium), hidden off-screen. Nothing is applied automatically: every job
    lands as an apply link so the human can review and submit.
    """
    if run is None:
        run = Run(kind="scan", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats: dict = {
        "source": "naukri",
        "queries": 0,
        "keywords": [],
        "posts_seen": 0,
        "posts_new": 0,
        "duplicates": 0,
        "relevant": 0,
        "rejected": 0,
        "rejected_reasons": {},
        "direct": 0,
        "external": 0,
        "already_applied": 0,
        "errors": [],
    }

    def reject(reason: str) -> None:
        stats["rejected"] += 1
        key = " ".join((reason or "not a fit").split())[:90]
        reasons = stats["rejected_reasons"]
        reasons[key] = int(reasons.get(key, 0)) + 1

    try:
        profile = get_profile(db, user_id)
        if profile is None:
            run.status = "skipped"
            stats["errors"].append("no profile - finish onboarding first")
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            return run

        account = naukri_accounts.active_account(db, user_id)
        # A login is not required to read the public result cards; it is only
        # used when the human applies. Scan as a guest, and attach the session
        # when it exists.
        stats["connected"] = account is not None

        terms = naukri.search_terms(profile, limit=3)
        stats["queries"] = len(terms)
        stats["keywords"] = terms
        if not terms:
            run.status = "completed"
            stats["errors"].append("no search terms from the profile")
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            return run

        result = executor.run_script(
            "naukri_search",
            {"queries": ",".join(terms), "limit": 20},
            user_id=user_id,
            naukri_cookies=naukri_accounts.cookies(account),
            timeout=330,
        )
        if not result.get("success"):
            stats["errors"].append(
                f"Naukri search failed: {result.get('error') or result.get('code')}"
            )
            if result.get("code") == "NAUKRI_BLOCKED" and account is not None:
                naukri_accounts.mark_status(db, account, "blocked")
            run.status = "completed"
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            db.refresh(run)
            return run

        if account is not None and account.status != "connected":
            naukri_accounts.mark_status(db, account, "connected")

        jobs = (result.get("data") or {}).get("jobs") or []
        stats["posts_seen"] = len(jobs)

        existing_stmt = select(JobPost.post_id).where(JobPost.source == "naukri")
        hashes_stmt = select(JobPost.content_hash).where(JobPost.source == "naukri")
        if user_id is not None:
            existing_stmt = existing_stmt.where(JobPost.user_id == user_id)
            hashes_stmt = hashes_stmt.where(JobPost.user_id == user_id)
        existing = set(db.scalars(existing_stmt).all())
        existing_hashes = {value for value in db.scalars(hashes_stmt).all() if value}

        created: list[JobPost] = []
        now = _now()
        for card in jobs:
            job_id = str(card.get("id") or "").strip()
            title = str(card.get("title") or "").strip()
            company = str(card.get("company") or "").strip()
            if not job_id or not title:
                continue
            post_id = f"naukri:{job_id}"
            if post_id in existing:
                stats["duplicates"] += 1
                continue

            verdict = naukri.assess(profile, card)
            if not verdict["ok"]:
                reject(str(verdict["reason"]))
                continue
            if int(verdict["relevance"] or 0) < MIN_BOARD_RELEVANCE:
                reject(f"weak match (score {verdict['relevance']})")
                continue

            posted_at = naukri.posted_datetime(card.get("posted"), now=now)
            if posted_at is not None and now - posted_at > timedelta(hours=NAUKRI_MAX_AGE_HOURS):
                reject("older than 24 hours")
                continue

            fingerprint = discovery.content_fingerprint(
                f"{company} {verdict['title']} {verdict['location']}"
            )
            if fingerprint and fingerprint in existing_hashes:
                stats["duplicates"] += 1
                continue

            url = str(card.get("url") or "").strip()
            if not url:
                reject("listing has no apply link")
                continue

            skills = [str(item).strip() for item in (card.get("skills") or []) if str(item).strip()]
            content = (
                f"{verdict['title']} at {company}\n"
                f"{verdict['location']} | {card.get('experience') or ''}\n\n"
                f"{card.get('snippet') or ''}\n"
                + (f"\nSkills: {', '.join(skills[:12])}" if skills else "")
            ).strip()[:12000]

            job = JobPost(
                user_id=user_id,
                post_id=post_id,
                source="naukri",
                source_kind="job",
                source_job_id=job_id,
                post_url=url[:400],
                author_handle=_company_handle("", company),
                author_name=company[:200],
                content=content,
                content_hash=fingerprint,
                posted_at=posted_at,
                query_text=str(card.get("query") or terms[0])[:200],
                status="new",
                relevance=int(verdict["relevance"]),
                company=company[:200],
                role=verdict["title"][:200],
                job_location=verdict["location"][:200],
                apply_method="link",
                outreach_method="link",
                apply_url=url[:500],
                author_type="company",
                required_experience_months=int(verdict["required_experience_months"] or 0),
                reason=str(verdict["reason"])[:200],
                decision_reason="Naukri job - review and apply on Naukri",
                confidence=0.0,
            )
            db.add(job)
            created.append(job)
            existing.add(post_id)
            if fingerprint:
                existing_hashes.add(fingerprint)
            stats["relevant"] += 1
            _log(job, "found on Naukri - added to Apply links for review")

        # Naukri has two apply routes: its own form, or the company website.
        # Check the new cards in one browser pass and route them accordingly.
        if created:
            urls = [job.post_url for job in created if job.post_url][:6]
            if urls:
                detail = executor.run_script(
                    "naukri_detail",
                    {"urls": ",".join(urls)},
                    naukri_cookies=naukri_accounts.cookies(account) if account else {},
                    user_id=user_id,
                    timeout=300,
                )
                if not detail.get("success"):
                    stats["errors"].append(
                        "Naukri apply-type check failed: "
                        f"{detail.get('error') or detail.get('code')}"
                    )
                else:
                    results = (detail.get("data") or {}).get("results") or []
                    for job, item in zip(created, results):
                        kind = str((item or {}).get("type") or "unknown")
                        if kind == "direct":
                            job.apply_method = "naukri"
                            job.status = "pending_approval"
                            job.apply_url = ""
                            job.link_checked_at = _now()
                            job.decision_reason = (
                                "Naukri direct apply - review and approve to auto-apply"
                            )
                            stats["direct"] += 1
                            _log(job, "Naukri direct apply - moved to Approvals")
                        elif kind == "external":
                            job.apply_method = "link"
                            job.status = "new"
                            job.apply_url = job.post_url
                            job.link_checked_at = _now()
                            job.decision_reason = (
                                "external apply link - open and apply on the company site"
                            )
                            stats["external"] += 1
                            _log(job, "external apply link - kept in Apply links")
                        elif kind == "applied":
                            job.apply_method = "link"
                            job.status = "skipped"
                            job.apply_url = ""
                            job.decision_reason = "already applied on Naukri"
                            stats["already_applied"] += 1
                            _log(job, job.decision_reason)
                        else:
                            job.apply_method = "link"
                            job.status = "new"
                            job.apply_url = job.post_url
                            job.decision_reason = "Naukri job - review the apply method"
                            _log(job, "apply type unknown - kept in Apply links")
                db.commit()

        db.commit()
        stats["posts_new"] = len(created)
        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        db.rollback()
        logger.exception("Naukri scan failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


def scan_indeed(
    db: Session,
    *,
    manual: bool = False,
    run: Run | None = None,
    user_id: int | None = None,
) -> Run:
    """Find fresh Indeed India jobs and route direct/external applies."""
    if run is None:
        run = Run(kind="scan", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats: dict = {
        "source": "indeed",
        "queries": 0,
        "keywords": [],
        "posts_seen": 0,
        "posts_new": 0,
        "duplicates": 0,
        "relevant": 0,
        "rejected": 0,
        "rejected_reasons": {},
        "direct": 0,
        "external": 0,
        "already_applied": 0,
        "errors": [],
    }

    def reject(reason: str) -> None:
        stats["rejected"] += 1
        key = " ".join((reason or "not a fit").split())[:90]
        reasons = stats["rejected_reasons"]
        reasons[key] = int(reasons.get(key, 0)) + 1

    try:
        profile = get_profile(db, user_id)
        if profile is None:
            run.status = "skipped"
            stats["errors"].append("no profile - finish onboarding first")
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            return run

        account = indeed_accounts.active_account(db, user_id)
        stats["connected"] = account is not None

        terms = indeed.search_terms(profile, limit=3)
        stats["queries"] = len(terms)
        stats["keywords"] = terms
        if not terms:
            run.status = "completed"
            stats["errors"].append("no search terms from the profile")
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            return run

        result = executor.run_script(
            "indeed_search",
            {"queries": ",".join(terms), "limit": 20, "detail_limit": 10},
            user_id=user_id,
            indeed_cookies=indeed_accounts.cookies(account),
            timeout=300,
        )
        if not result.get("success"):
            stats["errors"].append(
                f"Indeed search failed: {result.get('error') or result.get('code')}"
            )
            if result.get("code") == "INDEED_BLOCKED" and account is not None:
                indeed_accounts.mark_status(db, account, "blocked")
            run.status = "completed"
            run.stats = stats
            run.finished_at = _now()
            db.commit()
            db.refresh(run)
            return run

        if account is not None and account.status != "connected":
            indeed_accounts.mark_status(db, account, "connected")

        jobs = (result.get("data") or {}).get("jobs") or []
        stats["posts_seen"] = len(jobs)

        existing_stmt = select(JobPost.post_id).where(JobPost.source == "indeed")
        hashes_stmt = select(JobPost.content_hash).where(JobPost.source == "indeed")
        if user_id is not None:
            existing_stmt = existing_stmt.where(JobPost.user_id == user_id)
            hashes_stmt = hashes_stmt.where(JobPost.user_id == user_id)
        existing = set(db.scalars(existing_stmt).all())
        existing_hashes = {value for value in db.scalars(hashes_stmt).all() if value}

        created: list[JobPost] = []
        now = _now()
        for card in jobs:
            job_id = str(card.get("id") or "").strip()
            title = str(card.get("title") or "").strip()
            company = str(card.get("company") or "").strip()
            if not job_id or not title:
                continue
            post_id = f"indeed:{job_id}"
            if post_id in existing:
                stats["duplicates"] += 1
                continue

            verdict = indeed.assess(profile, card)
            if not verdict["ok"]:
                reject(str(verdict["reason"]))
                continue
            if int(verdict["relevance"] or 0) < MIN_BOARD_RELEVANCE:
                reject(f"weak match (score {verdict['relevance']})")
                continue

            posted_at = indeed.posted_datetime(card.get("posted"), now=now)
            if posted_at is not None and now - posted_at > timedelta(hours=INDEED_MAX_AGE_HOURS):
                reject("older than 48 hours")
                continue

            fingerprint = discovery.content_fingerprint(
                f"{company} {verdict['title']} {verdict['location']}"
            )
            if fingerprint and fingerprint in existing_hashes:
                stats["duplicates"] += 1
                continue

            url = str(card.get("url") or "").strip()
            if not url:
                reject("listing has no apply link")
                continue

            content = (
                f"{verdict['title']} at {company}\n"
                f"{verdict['location']} | {card.get('salary') or ''}\n\n"
                f"{card.get('snippet') or ''}"
            ).strip()[:12000]

            job = JobPost(
                user_id=user_id,
                post_id=post_id,
                source="indeed",
                source_kind="job",
                source_job_id=job_id,
                post_url=url[:400],
                author_handle=_company_handle("", company),
                author_name=company[:200],
                content=content,
                content_hash=fingerprint,
                posted_at=posted_at,
                query_text=str(card.get("query") or terms[0])[:200],
                status="new",
                relevance=int(verdict["relevance"]),
                company=company[:200],
                role=verdict["title"][:200],
                job_location=verdict["location"][:200],
                apply_method="link",
                outreach_method="link",
                apply_url=url[:500],
                author_type="company",
                required_experience_months=int(verdict["required_experience_months"] or 0),
                reason=str(verdict["reason"])[:200],
                decision_reason="Indeed job - review the apply method",
                confidence=0.0,
            )
            db.add(job)
            created.append(job)
            existing.add(post_id)
            if fingerprint:
                existing_hashes.add(fingerprint)
            stats["relevant"] += 1

            apply_type = str(card.get("apply_type") or "").strip()
            if apply_type == "direct":
                job.apply_method = "indeed"
                job.status = "pending_approval"
                job.apply_url = ""
                job.link_checked_at = now
                job.decision_reason = (
                    "Indeed direct apply - review and approve to auto-apply"
                )
                stats["direct"] += 1
                _log(job, "Indeed direct apply - moved to Approvals")
            elif apply_type == "external":
                job.apply_method = "link"
                job.status = "new"
                job.apply_url = url[:500]
                job.link_checked_at = now
                job.decision_reason = (
                    "external apply link - open and apply on the company site"
                )
                stats["external"] += 1
                _log(job, "external apply link - kept in Apply links")
            elif apply_type == "applied":
                job.apply_method = "link"
                job.status = "skipped"
                job.apply_url = ""
                job.decision_reason = "already applied on Indeed"
                stats["already_applied"] += 1
                _log(job, job.decision_reason)
            else:
                job.apply_method = "link"
                job.status = "new"
                job.apply_url = url[:500]
                job.decision_reason = "Indeed job - review the apply method"
                _log(job, "apply type unknown - kept in Apply links")

        db.commit()
        stats["posts_new"] = len(created)
        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001 - surfaced to the UI
        db.rollback()
        logger.exception("Indeed scan failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


def _record_keywords(
    db: Session,
    keywords: list,
    seen_by_keyword: dict[str, int],
    jobs: list[JobPost],
) -> None:
    """Feed the keyword lab: how many posts each keyword produced vs. useful."""
    per_keyword = {keyword: {"seen": seen, "relevant": 0} for keyword, seen in seen_by_keyword.items()}
    for job in jobs:
        if job.status == "rejected":
            continue
        entry = per_keyword.get(job.query_text)
        if entry is not None:
            entry["relevant"] += 1
    query_lab.record_results(db, keywords, per_keyword)


def _experience_gap(profile: Profile, job: JobPost) -> str:
    """Empty string when the candidate can apply, otherwise the reason."""
    required = job.required_experience_months or 0
    if required <= 0:
        return ""
    if required <= discovery.experience_limit(profile):
        return ""
    return (
        f"needs {format_experience(required)} experience, "
        f"you have {format_experience(profile.experience_months)} - skipped"
    )


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


STRONG_MATCH_RELEVANCE = 90
STRONG_MATCH_CONFIDENCE = 0.55
# Auto-send only fresh posts from a real person. Older/company posts go to review.
AUTO_SEND_MAX_AGE_HOURS = 6


def _decide(
    job: JobPost,
    settings_row: AgentSettings,
    blockers: list[str],
    *,
    email_ready: bool = True,
) -> tuple[str, str]:
    """Auto-send only when the agent is genuinely sure.

    A very strong role match is allowed to go out slightly below the confidence
    bar as long as the draft is clean - that is the "skills matched, just apply"
    case.
    """
    if job.outreach_method == "email" and not email_ready:
        return (
            "pending_approval",
            f"apply by email to {job.contact_email or 'the address in the post'} (email is not connected)",
        )

    if not settings_row.auto_send_enabled:
        return "pending_approval", "auto-send is off - waiting for approval"

    if job.spam_score >= spam_guard.REVIEW_THRESHOLD:
        return (
            "pending_approval",
            f"possible fake post ({job.spam_score}/100): " + "; ".join(job.spam_reasons[:3]),
        )

    if blockers:
        return "pending_approval", "needs review: " + "; ".join(blockers)

    if job.author_type != "person":
        return (
            "pending_approval",
            "not an individual hirer - review before contacting",
        )

    posted = _as_utc(job.posted_at)
    if posted is not None and _now() - posted > timedelta(hours=AUTO_SEND_MAX_AGE_HOURS):
        return (
            "pending_approval",
            f"post is older than {AUTO_SEND_MAX_AGE_HOURS}h - review before contacting",
        )

    if job.apply_method in ("email", "link") and job.contact and job.contact != job.author_handle:
        return "pending_approval", f"application goes to {job.contact}, not a DM"

    if job.confidence >= settings_row.auto_send_confidence:
        return (
            "queued",
            f"confident match (relevance {job.relevance}, confidence {job.confidence:.2f}) - queued to send",
        )

    if job.relevance >= STRONG_MATCH_RELEVANCE and job.confidence >= STRONG_MATCH_CONFIDENCE:
        return (
            "queued",
            f"strong match (relevance {job.relevance}, confidence {job.confidence:.2f}) - queued to send",
        )

    return (
        "pending_approval",
        f"confidence {job.confidence:.2f} < {settings_row.auto_send_confidence:.2f} - waiting for approval",
    )


# ---------------------------------------------------------------------- send

# One send pass at a time. The scheduler and a manual "Approve & send" can fire
# together; without this they both pick the same queued job and DM it twice.
_send_lock = threading.Lock()


def send_batch(
    db: Session,
    *,
    job_ids: list[int] | None = None,
    limit: int | None = None,
    run: Run | None = None,
    user_id: int | None = None,
    force: bool = False,
    only_email: bool = False,
) -> Run:
    with _send_lock:
        return _send_batch(
            db,
            job_ids=job_ids,
            limit=limit,
            run=run,
            user_id=user_id,
            force=force,
            only_email=only_email,
        )


def redraft_waiting(db: Session, user_id: int | None, limit: int = 3) -> int:
    """Re-draft held jobs once an AI model is available again.

    Jobs land in ``draft_wait`` when the model was unavailable at scan time.
    They are never shown in Approvals with a generic template draft.
    """
    settings_row = get_settings_row(db, user_id)
    providers = llm_providers(db, user_id)
    browser = bool(settings_row.chatgpt_browser_enabled) and browser_chatgpt.connected(user_id)
    if not (providers or settings.llm_enabled or browser):
        return 0
    profile = get_profile(db, user_id)
    if profile is None:
        return 0

    now = _now()
    naive_now = now.replace(tzinfo=None)
    stmt = (
        select(JobPost)
        .where(
            JobPost.status == "draft_wait",
            or_(JobPost.next_retry_at.is_(None), JobPost.next_retry_at <= naive_now),
        )
        .order_by(JobPost.id)
        .limit(limit)
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    jobs = list(db.scalars(stmt).all())
    if not jobs:
        return 0

    examples_stmt = select(DraftExample).order_by(DraftExample.id.desc()).limit(3)
    if user_id is not None:
        examples_stmt = examples_stmt.where(DraftExample.user_id == user_id)
    examples = list(db.scalars(examples_stmt).all())

    done = 0
    for job in jobs:
        try:
            if job.outreach_method == "email":
                draft = email_writer.write(
                    db, job, profile, user_id, providers=providers, browser=browser
                )
            else:
                draft = composer.compose(
                    profile,
                    job,
                    examples,
                    budget_s=90,
                    providers=providers,
                    browser_fallback=browser,
                    browser_user_id=user_id,
                )
        except Exception:  # noqa: BLE001 - retry later
            logger.warning("redraft failed for job %s", job.id, exc_info=True)
            job.next_retry_at = (now + timedelta(minutes=DRAFT_WAIT_MINUTES)).replace(tzinfo=None)
            db.commit()
            continue

        if draft.get("template"):
            job.next_retry_at = (now + timedelta(minutes=DRAFT_WAIT_MINUTES)).replace(tzinfo=None)
            db.commit()
            continue

        if job.outreach_method == "email":
            job.reply_text = ""
            job.dm_text = draft.get("body") or ""
            job.email_subject = draft.get("subject") or ""
            job.email_body = draft.get("body") or ""
            job.generic_draft = False
        else:
            job.reply_text = draft["reply_text"]
            job.dm_text = draft["dm_text"]
            job.generic_draft = bool(draft.get("generic"))
        job.confidence = float(draft["confidence"])
        job.uncertainties = draft["uncertainties"]
        job.next_retry_at = None

        if draft.get("eligible") is False:
            job.status = "rejected"
            job.decision_reason = (
                "not eligible: "
                + (
                    str(draft.get("eligibility_reason") or draft.get("reason") or "").strip()
                    or "candidate does not qualify"
                )
            )
        elif composer.auto_reject_reason(draft.get("uncertainties")):
            job.status = "rejected"
            job.decision_reason = "not a fit per the model - rejected"
        elif float(draft["confidence"]) <= 0.15 and not (job.dm_text or job.email_body):
            job.status = "rejected"
            job.decision_reason = "the model was not confident and wrote no usable draft"
        elif float(draft["confidence"]) >= settings_row.auto_send_confidence:
            job.status = "queued"
            job.decision_reason = (
                f"confident match (relevance {job.relevance}, "
                f"confidence {job.confidence:.2f}) - queued to send"
            )
        else:
            job.status = "pending_approval"
            job.decision_reason = (
                f"confidence {job.confidence:.2f} < "
                f"{settings_row.auto_send_confidence:.2f} - waiting for approval"
            )
        _log(job, job.decision_reason)
        db.commit()
        done += 1
    return done


def _expire_queued(db: Session, user_id: int | None, hours: int = 24) -> int:
    """Skip queued posts that have waited too long to still be worth applying to.

    The clock starts when the post was found - or when you approved it, because
    approving a post you just edited must never expire it immediately.
    """
    cutoff = _now() - timedelta(hours=hours)
    stmt = select(JobPost).where(JobPost.status == "queued")
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)

    expired = 0
    for job in db.scalars(stmt).all():
        moment = job.decided_at or job.discovered_at
        if moment is None:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if moment >= cutoff:
            continue
        job.status = "skipped"
        job.decision_reason = f"expired - waited more than {hours}h in the queue"
        job.reply_text = ""
        job.dm_text = ""
        _log(job, job.decision_reason)
        expired += 1
    if expired:
        db.commit()
    return expired


def requeue_blocked_dms(
    db: Session, user_id: int | None = None, hours: int = 12
) -> int:
    """Put DMs held by X sender verification back in the queue.

    X requires a verified sender for cold message requests. While that is
    true, cold DMs are held (``dm_status="blocked"``) instead of thrown away.
    Once the account can DM again, recent posts get one more chance.
    """
    cutoff = _now() - timedelta(hours=max(1, hours))
    stmt = select(JobPost).where(JobPost.dm_status == "blocked")
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)

    count = 0
    for job in db.scalars(stmt).all():
        posted = _as_utc(job.posted_at) or _as_utc(job.discovered_at)
        if posted is not None and posted < cutoff:
            continue
        job.status = "queued"
        job.dm_status = "none"
        job.next_retry_at = None
        job.last_error = ""
        _log(job, "X allows DMs again - queued the held DM")
        count += 1
    if count:
        db.commit()
    return count


def expire_stale_new(db: Session, user_id: int | None = None, hours: int = 24) -> int:
    """Close undecided posts that never became a link or a draft.

    A handful of legacy rows sat in ``new`` for days because they matched no
    outreach path. They are not actionable, so keep them out of the queues.
    """
    cutoff = _now() - timedelta(hours=hours)
    stmt = select(JobPost).where(
        JobPost.status == "new",
        or_(JobPost.apply_url.is_(None), JobPost.apply_url == ""),
        JobPost.outreach_method != "link",
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)

    expired = 0
    for job in db.scalars(stmt).all():
        moment = _as_utc(job.posted_at) or _as_utc(job.discovered_at)
        if moment is not None and moment >= cutoff:
            continue
        job.status = "rejected"
        job.decision_reason = f"stale - left undecided for more than {hours}h"
        job.reply_text = ""
        job.dm_text = ""
        _log(job, job.decision_reason)
        expired += 1
    if expired:
        db.commit()
    return expired


def _send_batch(
    db: Session,
    *,
    job_ids: list[int] | None = None,
    limit: int | None = None,
    run: Run | None = None,
    user_id: int | None = None,
    force: bool = False,
    only_email: bool = False,
) -> Run:
    if run is None:
        run = Run(kind="send", status="running", user_id=user_id)
        db.add(run)
        db.commit()
        db.refresh(run)

    stats = {"attempted": 0, "replied": 0, "dm_sent": 0, "failed": 0, "deferred": "", "stopped": ""}

    try:
        settings_row = get_settings_row(db, user_id)
        account = accounts.active_account(db, user_id)
        creds = accounts.account_credentials(account) if account else None
        x_ready = bool(creds) and (account is None or account.status != "expired")
        if not x_ready:
            # X is paused (no session or an expired one). Email applications do
            # not use X at all, so they keep going instead of blocking everything.
            only_email = True

        # A post that has been waiting for a day is usually filled or stale.
        # Expire it instead of letting the queue grow forever.
        stats["expired"] = _expire_queued(db, user_id)

        query = (
            select(JobPost)
            .where(JobPost.status == "queued")
            .order_by(
                # Individuals and founders first, then the job that has waited
                # longest. Relevance-first ordering let old queued posts starve
                # behind a constant stream of new high-relevance ones.
                case((JobPost.author_type == "person", 0), else_=1),
                JobPost.id.asc(),
            )
        )
        if user_id is not None:
            query = query.where(JobPost.user_id == user_id)
        if only_email:
            query = query.where(JobPost.outreach_method == "email")
        if job_ids:
            query = (
                select(JobPost)
                .where(JobPost.id.in_(job_ids), JobPost.status == "queued")
                .order_by(JobPost.id.asc())
            )

        jobs = list(db.scalars(query).all())
        if limit:
            jobs = jobs[:limit]

        for job in jobs:
            job.status = "sending"
            db.commit()

            outcome = _send_one(
                db, job, account, settings_row, creds, force=force, x_ready=x_ready
            )
            stats["attempted"] += 1

            if outcome.get("stop"):
                stats["stopped"] = outcome["stop"]
                job.status = outcome.get("job_status", "queued")
                db.commit()
                break

            if outcome.get("deferred"):
                stats["deferred"] = outcome["deferred"]
                job.status = "queued"
                _log(job, f"deferred: {outcome['deferred']}")
                db.commit()
                break

            if job.reply_status == "sent":
                stats["replied"] += 1
            if job.dm_status == "sent":
                stats["dm_sent"] += 1
            if job.status == "failed":
                stats["failed"] += 1
            db.commit()

        run.status = "completed"
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run

    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.exception("send batch failed")
        run.status = "failed"
        run.error = str(exc)
        run.stats = stats
        run.finished_at = _now()
        db.commit()
        db.refresh(run)
        return run


_ROLE_HINT_RE = re.compile(
    r"\b(?:senior\s+|junior\s+|lead\s+)?(?:frontend|front-end|backend|back-end|full[- ]?stack|"
    r"software|java|python|react|node(?:\.js)?|mobile|android|ios|data|ml|ai|devops|qa|cloud)\s+"
    r"(?:engineer|developer|intern|architect)\b",
    re.I,
)


def _email_body(profile: Profile, job: JobPost) -> tuple[str, str]:
    """Return (subject, body) for an application email."""
    hint = _ROLE_HINT_RE.search(job.content or "")
    role = job.role or (hint.group(0).title() if hint else "this role")
    company = (job.company or "").strip()
    name = profile.full_name or "the candidate"

    links = profile.links or {}
    link_line = " · ".join(
        value for value in (links.get("portfolio"), links.get("github"), links.get("linkedin")) if value
    )

    core = (job.dm_text or "").strip()
    # A drafted message often opens with its own "Hi ...", so do not add a
    # second greeting on top of it.
    greeting = f"Hi {company} team," if company else "Hi there,"
    if re.match(r"^(hi|hello|hey|dear)\b", core, re.I):
        greeting = ""
    body_lines = [greeting, ""] if greeting else []
    body_lines.extend(
        [
            core or "I would like to apply for this role.",
            "",
            "My resume is attached.",
        ]
    )
    if link_line:
        body_lines.append(f"Portfolio / GitHub: {link_line}")
    body_lines.extend(["", "Best,", name])
    if profile.phone:
        body_lines.append(profile.phone)

    subject = f"Application: {role}"
    if company:
        subject += f" at {company}"
    subject += f" - {name}"

    # A preview the human edited (or approved) is exactly what gets sent.
    if (job.email_body or "").strip():
        return (job.email_subject or subject), job.email_body

    return subject, "\n".join(body_lines)


DM_MAX_PER_PERSON = 1
DM_FOLLOWUP_GAP = timedelta(hours=6)


def dm_stats(db: Session, job: JobPost) -> tuple[int, datetime | None]:
    """How many DMs this person already got, and when the last one went.

    One DM is not enough: a polite follow-up is fine when they have not
    answered. But after DM_MAX_PER_PERSON unanswered DMs we stop DMing and use
    public replies only, so the account is never seen as spam.
    """
    handle = (job.author_handle or "").strip().lstrip("@").lower()
    if not handle:
        return 0, None

    user_clause = (
        ActionLog.user_id == job.user_id
        if job.user_id is not None
        else ActionLog.user_id.is_(None)
    )
    times = [
        _as_utc(value)
        for value in db.scalars(
            select(ActionLog.created_at)
            .where(
                user_clause,
                ActionLog.action == "dm",
                ActionLog.status.in_(("sent", "unknown")),
                func.lower(ActionLog.target) == f"@{handle}",
            )
            .order_by(ActionLog.created_at.desc())
        ).all()
    ]

    job_user_clause = (
        JobPost.user_id == job.user_id
        if job.user_id is not None
        else JobPost.user_id.is_(None)
    )
    legacy = [
        _as_utc(value)
        for value in db.scalars(
            select(JobPost.sent_at)
            .where(
                job_user_clause,
                JobPost.id != (job.id or -1),
                JobPost.dm_status.in_(("sent", "unknown")),
                func.lower(JobPost.author_handle) == handle,
            )
            .order_by(JobPost.sent_at.desc())
        ).all()
        if value
    ]

    # ActionLog and JobPost describe the same sends; take the larger count
    # instead of adding them together.
    count = max(len(times), len(legacy))
    latest = [value for value in (*times, *legacy) if value is not None]
    return count, (max(latest) if latest else None)


def dm_followup_allowed(db: Session, job: JobPost) -> tuple[bool, int, str]:
    """Can this post get a DM? Returns (allowed, follow_up_number, reason)."""
    count, last = dm_stats(db, job)
    if count >= DM_MAX_PER_PERSON:
        return (
            False,
            count,
            f"already sent the first DM to @{job.author_handle} - the conversation is yours now",
        )
    if count > 0 and last is not None and (_now() - last) < DM_FOLLOWUP_GAP:
        wait = DM_FOLLOWUP_GAP - (_now() - last)
        return (
            False,
            count,
            f"DM'd @{job.author_handle} recently - follow-up in about {int(wait.total_seconds() // 3600) + 1}h, reply only for now",
        )
    return True, count, ""


def _follow(job: JobPost, creds: dict) -> dict:
    """Follow through X's endpoint first; the browser is only a fallback."""
    try:
        result = x_dm_api.follow_user(job.author_handle, creds)
        return {
            "success": True,
            "code": "ALREADY_FOLLOWING" if result.get("already") else "OK",
            "data": result,
        }
    except x_dm_api.DMError as exc:
        message = str(exc).lower()
        return {
            "success": False,
            "code": "ALREADY_FOLLOWING" if "already" in message else "ERROR",
            "error": str(exc),
        }
    except x_dm_api.DMUnavailable as exc:
        _log(job, f"follow endpoint unavailable ({exc}) - using the browser")
        return executor.run_script(
            "follow",
            {"username": job.author_handle},
            creds=creds,
            user_id=job.user_id,
        )


def _send_one(
    db: Session,
    job: JobPost,
    account: XAccount,
    settings_row: AgentSettings,
    creds: dict,
    *,
    force: bool = False,
    x_ready: bool = True,
) -> dict:
    """Apply to one post using the method the post actually asks for."""
    method = job.outreach_method or "dm"

    if method != "email" and not x_ready:
        return {"deferred": "X is paused - reconnect the account to send replies and DMs"}

    if method != "email" and (job.author_type or "") == "job_board":
        if (job.apply_url or "").strip():
            job.outreach_method = "link"
            job.status = "new"
            job.reply_text = ""
            job.dm_text = ""
            job.decision_reason = "job-board account - open its apply link instead of replying"
            _log(job, job.decision_reason)
            return {}
        job.status = "skipped"
        job.decision_reason = "job-board account without an apply link - skipped"
        _log(job, job.decision_reason)
        return {}

    # External apply link: never send a reply or DM. The human applies through
    # the link (Apply links tab); a queued row may still reach this guard. A post
    # with an email address is an email application, link or not.
    if method != "email" and ((job.apply_url or "").strip() or method == "link"):
        job.outreach_method = "link"
        if (job.apply_url or "").strip():
            job.status = "new"
            job.decision_reason = (
                "external apply link found - apply on the company site; no reply or DM sent"
            )
            _log(job, "external apply link - nothing sent")
        else:
            job.apply_url = job.post_url
            job.status = "new"
            job.decision_reason = (
                "application link is inside the post - open the post to apply; "
                "no reply or DM sent"
            )
            _log(job, "apply link is inside the post - nothing sent")
        job.reply_text = ""
        job.dm_text = ""
        return {}

    # Defensive: a legacy queued row whose text mentions an apply link.
    if method != "email" and discovery.mentions_apply_link(job.content):
        job.outreach_method = "link"
        if not (job.apply_url or "").strip():
            job.apply_url = job.post_url
        job.status = "new"
        job.reply_text = ""
        job.dm_text = ""
        job.decision_reason = (
            "application link is inside the post - open the post to apply; no reply or DM sent"
        )
        _log(job, "apply link is inside the post - nothing sent")
        return {}

    # Defensive: never message a job seeker (someone asking for a job/referral),
    # even if an old row is still queued.
    seeker = discovery.job_seeker_reason(job.content)
    if seeker:
        job.status = "rejected"
        job.reply_text = ""
        job.dm_text = ""
        job.decision_reason = f"job seeker post ({seeker}) - not a hiring post"
        _log(job, f"job seeker post ({seeker}) - nothing sent")
        return {}

    # Defensive: rows queued before the hiring-intent check got stricter.
    if not discovery.looks_like_job_post(job.content or ""):
        job.status = "skipped"
        job.reply_text = ""
        job.dm_text = ""
        job.decision_reason = "not a direct hiring post - nothing sent"
        _log(job, "not a direct hiring post - nothing sent")
        return {}

    profile = get_profile(db, job.user_id)

    # Defensive: an old queued row that the candidate cannot qualify for.
    if profile is not None:
        eligibility = discovery.eligibility_gap(profile, job.content or "")
        if eligibility:
            job.status = "rejected"
            job.reply_text = ""
            job.dm_text = ""
            job.decision_reason = eligibility
            _log(job, f"{eligibility} - nothing sent")
            return {}

    # ---- email application -------------------------------------------
    if method == "email":
        if not job.contact_email:
            return {"deferred": "post mentions email but no address was found"}
        email_cfg = email_accounts.config(db, job.user_id)
        if not mailer.email_configured(email_cfg):
            # Keep the job visible instead of spinning in the send queue.
            job.status = "pending_approval"
            job.decision_reason = (
                "Email is not verified - connect it in Settings, then send again"
            )
            _log(job, "email not verified - moved back to Approvals")
            db.commit()
            return {}
        if job.email_status not in ("none", "pending"):
            return {}

        state = limits.check(db, settings_row, "email", ignore_gap=force)
        if not state.allowed:
            return {"deferred": state.reason}

        subject, body = _email_body(profile, job) if profile else (
            f"Application: {job.role or 'role'}",
            job.dm_text,
        )

        attachment = ""
        if job.resume_id:
            chosen = db.get(Resume, job.resume_id)
            if chosen is not None and chosen.path and Path(chosen.path).exists():
                attachment = chosen.path
        if not attachment and profile is not None and profile.resume_path:
            if Path(profile.resume_path).exists():
                attachment = profile.resume_path
        if not attachment:
            # The selected resume file is gone (or never existed). Fall back to
            # any resume that is actually on disk.
            stmt = select(Resume)
            if job.user_id is not None:
                stmt = stmt.where(Resume.user_id == job.user_id)
            for row in db.scalars(stmt).all():
                if row.path and Path(row.path).exists():
                    attachment = row.path
                    job.resume_id = row.id
                    job.resume_label = row.label or row.filename
                    break
        if not attachment:
            # Never send an application email without a resume.
            job.status = "pending_approval"
            job.decision_reason = (
                "No resume file to attach - upload your resume, then send again"
            )
            job.email_status = "none"
            _log(job, "email not sent: no resume file available")
            db.commit()
            return {}

        result = mailer.send_application(
            job.contact_email,
            subject,
            body,
            resume_path=attachment,
            config=email_cfg,
        )
        stop = ""
        job.email_status, stop = _apply_write_result(
            db,
            job,
            "email",
            result,
            target=job.contact_email,
            content=body,
        )
        if stop:
            job.status = "queued"
            return {"stop": stop, "job_status": "queued"}
        if job.email_status in ("failed", "unknown"):
            code = result.get("code", "ERROR")
            if code in ("EMAIL_AUTH", "EMAIL_NOT_CONFIGURED", "INVALID_EMAIL"):
                # The address/password is wrong (or missing). Do not burn the
                # job: send it back to Approvals with the reason.
                job.status = "pending_approval"
                job.email_status = "none"
                job.decision_reason = (
                    "Email login failed - fix the App Password in Settings, then send again"
                )
                job.last_error = result.get("error") or code
                _log(job, f"email not sent: {job.last_error}")
                db.commit()
                return {}
            job.status = "failed"
            job.last_error = result.get("error") or result.get("code", "ERROR")
            return {}

        job.status = "sent" if job.email_status in ("sent", "skipped") else "failed"
        if job.status == "sent":
            job.sent_at = _now()
        return {}

    # ---- public reply (DM flow only) ----------------------------------
    if (
        settings_row.use_public_reply
        and job.reply_text
        and job.reply_status in ("none", "pending")
    ):
        state = limits.check(db, settings_row, "reply", ignore_gap=force)
        if not state.allowed:
            return {"deferred": state.reason}

        result = executor.run_script(
            "reply",
            {"post_url": job.post_url, "reply_text": job.reply_text},
            creds=creds,
            user_id=job.user_id,
        )
        code = result.get("code", "ERROR")
        job.reply_status, stop = _apply_write_result(
            db,
            job,
            "reply",
            result,
            target=f"@{job.author_handle}",
            content=job.reply_text,
        )
        if stop:
            job.status = "queued"
            return {"stop": stop, "job_status": "queued"}
        if job.reply_status in ("failed", "unknown"):
            error_text = str(result.get("error") or code).lower()
            # A composer that never opened sent nothing, so it is safe to try
            # again. A hard 90s timeout may have posted already - keep it failed
            # for the human to verify instead of risking a duplicate reply.
            nothing_sent = any(
                token in error_text
                for token in ("locator.waitfor", "not visible", "composer", "dialog")
            )
            prior_failures = int(
                db.scalar(
                    select(func.count(ActionLog.id)).where(
                        ActionLog.job_id == job.id,
                        ActionLog.action == "reply",
                        ActionLog.status == "failed",
                    )
                )
                or 0
            )
            if nothing_sent and prior_failures <= 1:
                job.status = "retry_wait"
                job.reply_status = "pending"
                job.next_retry_at = _now() + timedelta(minutes=30)
                job.last_error = "waiting to retry: the reply box did not open"
                _log(job, "reply box did not open - auto-retry once in 30 min")
                db.commit()
                return {}
            job.status = "failed"
            job.last_error = result.get("error") or code
            return {}

    # ---- DM -----------------------------------------------------------
    # People with a closed X inbox can never receive a DM. The executor reports
    # DM_CLOSED once; from then on they are skipped before any browser work.
    closed_handles = {
        str(handle).strip().lstrip("@").lower()
        for handle in (settings_row.closed_inbox_handles or [])
    }
    if (
        method != "reply"
        and settings_row.send_dms
        and job.dm_text
        and job.dm_status in ("none", "pending")
        and job.author_handle.strip().lstrip("@").lower() in closed_handles
    ):
        job.dm_status = "skipped"
        _log(job, f"@{job.author_handle} does not accept DMs - no DM sent")
        db.add(
            ActionLog(
                user_id=job.user_id,
                job_id=job.id,
                action="dm",
                status="skipped",
                target=f"@{job.author_handle}",
                content=job.dm_text,
                detail="not open to DMs (closed inbox or verified-only) - removed from the DM queue",
            )
        )
        db.commit()

    # Follow-ups are allowed, but there is a hard cap per person: after
    # DM_MAX_PER_PERSON unanswered DMs (or too soon after the last one) the post
    # gets a public reply only.
    if (
        method != "reply"
        and settings_row.send_dms
        and job.dm_text
        and job.dm_status in ("none", "pending")
    ):
        allowed, dm_count, dm_reason = dm_followup_allowed(db, job)
        if not allowed:
            job.dm_status = "skipped"
            _log(job, dm_reason)
            db.add(
                ActionLog(
                    user_id=job.user_id,
                    job_id=job.id,
                    action="dm",
                    status="skipped",
                    target=f"@{job.author_handle}",
                    content=job.dm_text,
                    detail=dm_reason,
                )
            )
            db.commit()

    if (
        method != "reply"
        and settings_row.send_dms
        and job.dm_text
        and job.dm_status in ("none", "pending")
    ):
        if job.reply_status == "unknown":
            return {"deferred": "reply outcome unknown - not sending a DM on top"}

        state = limits.check(db, settings_row, "dm", ignore_gap=force)
        if not state.allowed:
            return {"deferred": state.reason}

        job.dm_attempts = int(job.dm_attempts or 0) + 1

        # Try X's own DM endpoint first: it needs no chat passcode and does not
        # depend on the encrypted chat window rendering. The browser script is
        # the fallback when the endpoint cannot be used, and the primary route
        # once X has flagged the account: the legacy endpoint rejects those
        # first messages (476) while the chat window still delivers them.
        use_browser = (account.dm_status or "ok") in ("unverified", "blocked")
        result = None
        if use_browser:
            _log(job, "sender is flagged by the DM endpoint - using the X chat window")
        else:
            try:
                sent = x_dm_api.send_dm(job.author_handle, job.dm_text, creds)
                result = {"success": True, "code": "OK", "data": sent}
                _log(job, "dm: sent through X's DM endpoint")
            except x_dm_api.DMUnavailable as exc:
                _log(job, f"dm endpoint unavailable ({exc}) - using the chat window")
            except x_dm_api.DMUnknown as exc:
                found = x_dm_api.find_sent_message(creds, job.author_handle, job.dm_text)
                if found is not None:
                    result = {"success": True, "code": "OK", "data": found}
                    _log(job, "dm: confirmed in the inbox after an unverified send")
                else:
                    result = {"success": False, "code": "UNKNOWN", "error": str(exc)}
            except x_dm_api.DMError as exc:
                message = str(exc)
                lowered = message.lower()
                if "session is no longer valid" in lowered or "http 401" in lowered:
                    failed_code = "SESSION_EXPIRED"
                elif "476" in message or "not verified" in lowered or "sender is not verified" in lowered:
                    failed_code = "DM_UNVERIFIED"
                elif "349" in message or "does not accept messages" in lowered:
                    failed_code = "DM_CLOSED"
                else:
                    failed_code = "failed"
                if failed_code == "DM_UNVERIFIED":
                    _log(
                        job,
                        "dm endpoint needs sender verification - trying the X chat window",
                    )
                    result = None
                else:
                    result = {"success": False, "code": failed_code, "error": message}

        if result is None:
            result = executor.run_script(
                "dm",
                {"username": job.author_handle, "message": job.dm_text},
                creds=creds,
                dm_passcode=accounts.dm_passcode(account),
                user_id=job.user_id,
            )

        if result.get("code") == "SESSION_EXPIRED":
            account.status = "expired"
            db.commit()
        if result.get("code") == "DM_UNVERIFIED":
            account.dm_status = "unverified"
            db.commit()
            _log(job, "X refused the DM: sender is not verified for message requests")
        elif use_browser and result.get("success"):
            # The chat window can still deliver first messages while the
            # legacy endpoint is flagging the account.
            account.dm_status = "ok"
            db.commit()
            _log(job, "dm: sent through the X chat window")

        # X sometimes only allows a DM once you follow. Follow *only* then, and
        # retry the DM once - never follow when the DM already works.
        if result.get("code") == "DM_LOCKED" and settings_row.follow_when_needed:
            follow = _follow(job, creds)
            follow_code = follow.get("code", "ERROR")
            if follow.get("success") or follow_code == "ALREADY_FOLLOWING":
                job.followed = True
                _log(job, f"followed @{job.author_handle} - X blocked the DM until follow")
                db.add(
                    ActionLog(
                        user_id=job.user_id,
                        job_id=job.id,
                        action="follow",
                        status="sent",
                        target=f"@{job.author_handle}",
                        content="",
                        detail="followed because X blocked the DM",
                    )
                )
                db.commit()
                job.dm_attempts = int(job.dm_attempts or 0) + 1
                result = executor.run_script(
                    "dm",
                    {"username": job.author_handle, "message": job.dm_text},
                    creds=creds,
                    dm_passcode=accounts.dm_passcode(account),
                    user_id=job.user_id,
                )
                if result.get("code") == "DM_LOCKED":
                    result["error"] = (
                        f"followed @{job.author_handle}, but X still blocks DMs - "
                        "this account does not accept DMs from you"
                    )
            else:
                _log(job, f"follow failed ({follow_code}) - DM not retried")
                result["error"] = (
                    f"could not follow @{job.author_handle} ({follow_code}), and DMs are "
                    "blocked until you follow"
                )

        code = result.get("code", "ERROR")
        job.dm_status, stop = _apply_write_result(
            db,
            job,
            "dm",
            result,
            target=f"@{job.author_handle}",
            content=job.dm_text,
        )
        if stop:
            job.status = "queued"
            return {"stop": stop, "job_status": "queued"}

        if code == "DM_UNVERIFIED":
            # Account-level block, not this lead's fault: keep the DM so it can
            # go out after the X account is verified.
            job.dm_status = "blocked"
            job.next_retry_at = _now() + timedelta(hours=1)
            job.decision_reason = (
                "X is blocking cold DMs from this account (sender verification needed)"
            )

        # Closed inbox: remember the handle so future posts never DM them again.
        if code == "DM_CLOSED":
            handle = job.author_handle.strip().lstrip("@").lower()
            handles = [str(item).strip().lstrip("@").lower() for item in (settings_row.closed_inbox_handles or [])]
            if handle and handle not in handles:
                settings_row.closed_inbox_handles = [*handles, handle]
                _log(job, f"@{job.author_handle} has a closed inbox - no future DMs")
                db.commit()

        # Verified-only: X will not send a message request from this account.
        # Remember the handle so no future post from them is attempted either.
        if code == "DM_VERIFICATION_REQUIRED":
            handle = job.author_handle.strip().lstrip("@").lower()
            handles = [str(item).strip().lstrip("@").lower() for item in (settings_row.closed_inbox_handles or [])]
            if handle and handle not in handles:
                settings_row.closed_inbox_handles = [*handles, handle]
            job.decision_reason = (
                f"@{job.author_handle} only accepts DMs from verified accounts - no DM sent"
            )
            _log(job, job.decision_reason)
            db.commit()

        # "Chat did not finish loading" is a transient browser problem: nothing
        # was sent, so retry it later instead of losing the lead.
        if (
            code in ("CHAT_NOT_READY", "CHAT_UNAVAILABLE")
            and int(job.dm_attempts or 0) < 2
        ):
            job.status = "retry_wait"
            job.dm_status = "pending"
            job.next_retry_at = _now() + timedelta(minutes=30)
            job.last_error = "waiting to retry: X chat did not load"
            _log(
                job,
                f"DM chat did not load - auto-retry {int(job.dm_attempts or 0) + 1}/3 in 30 min",
            )
            db.commit()
            return {}

        if job.dm_status in ("failed", "unknown", "skipped"):
            job.status = "skipped" if job.dm_status == "skipped" else "failed"
            job.last_error = result.get("error") or code
            return {}

    # ---- final status --------------------------------------------------
    unknown = "unknown" in (job.reply_status, job.dm_status, job.email_status)
    failed = "failed" in (job.reply_status, job.dm_status, job.email_status)

    if unknown:
        job.status = "failed"
        job.last_error = "outcome unknown - open X and verify manually"
    elif failed:
        job.status = "failed"
    elif job.dm_status == "blocked":
        # The reply went out; the DM is waiting for the X account to be
        # verified. Keep it out of "failed" so it is retried, not lost.
        job.status = "sent" if job.reply_status == "sent" else "pending_approval"
        if job.status == "sent":
            job.sent_at = _now()
        job.last_error = (
            "X is blocking cold DMs from this account until the sender is verified"
        )
        _log(job, "DM held: sender verification is required by X")
        return {}
    elif method == "email":
        job.status = "sent" if job.email_status in ("sent", "skipped") else "failed"
    elif method == "reply":
        # Job-board accounts: reply only, no DM.
        job.status = "sent" if job.reply_status in ("sent", "skipped") else "failed"
    elif settings_row.send_dms:
        job.status = "sent" if job.dm_status in ("sent", "skipped") else "failed"
    else:
        job.status = "sent" if job.reply_status in ("sent", "skipped") else "failed"

    if job.status == "sent":
        job.sent_at = _now()
    _log(job, f"reply={job.reply_status} dm={job.dm_status} email={job.email_status}")
    return {}


def _apply_write_result(
    db: Session,
    job: JobPost,
    action: str,
    result: dict,
    *,
    target: str = "",
    content: str = "",
) -> tuple[str, str]:
    """Map RESULT_JSON onto a status. Returns (status, stop_reason)."""
    code = result.get("code", "ERROR")
    success = bool(result.get("success"))
    error = str(result.get("error") or "")

    if success:
        status = "sent"
    elif code in ("CHAT_NOT_READY", "CHAT_UNAVAILABLE"):
        # X's chat pane did not render. Nothing was sent, and retrying on its
        # own just burns time - mark it skipped with the reason.
        status = "skipped"
    elif code == "PASSCODE_INVALID":
        status = "skipped"
    elif code == "DELIVERY_UNVERIFIED":
        # X showed it optimistically but it never landed.
        status = "skipped"
    elif code == "DM_LOCKED":
        # This account does not accept DMs from us. Not our failure to retry.
        status = "skipped"
    elif code == "DM_CLOSED":
        # Their X inbox is closed; no DM can ever land. Never retry.
        status = "skipped"
    elif code == "DM_VERIFICATION_REQUIRED":
        # They only accept message requests from verified accounts. Never retry.
        status = "skipped"
    elif code == "DM_UNVERIFIED":
        # X requires sender verification for cold message requests.
        status = "skipped"
    elif code == "DUPLICATE":
        status = "skipped"
    elif code == "UNKNOWN":
        status = "unknown"
    elif code == "PASSCODE_REQUIRED":
        # Nothing was sent, so this is a safe, retryable failure.
        status = "failed"
    else:
        status = "failed"

    field = {
        "reply": "reply_status",
        "dm": "dm_status",
        "email": "email_status",
    }.get(action, "dm_status")
    setattr(job, field, status)

    db.add(
        ActionLog(
            user_id=job.user_id,
            job_id=job.id,
            action=action,
            status=status,
            target=(target or "")[:300],
            content=(content or "")[:4000],
            detail=error[:900],
        )
    )
    _log(job, f"{action}: {status}" + (f" - {error}" if error else ""))

    stop = ""
    if code == "SESSION_EXPIRED":
        stop = "X session expired - reconnect the account"
    elif code == "RATE_LIMITED":
        stop = "X rate-limited this session - paused"
    return status, stop


# ------------------------------------------------------------------ decision

def _naukri_profile_facts(profile: Profile | None) -> dict:
    """The facts Naukri's questionnaire can be answered from automatically."""
    if profile is None:
        return {}
    text = profile.resume_text or ""
    degree = ""
    match = re.search(
        r"\b(B\.?\s?Tech\b|B\.?\s?E\s*\.|Bachelor(?: of [A-Za-z ]+)?|"
        r"M\.?\s?Tech\b|Master(?: of [A-Za-z ]+)?)",
        text,
        re.I,
    )
    if match:
        degree = re.sub(r"\s+", " ", match.group(1)).strip()[:60]
    cgpa = ""
    score = re.search(r"(?:CGPA|GPA)\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?)", text, re.I)
    if score:
        cgpa = score.group(1)
    return {
        "degree": degree,
        "graduation_year": int(profile.graduation_year or 0),
        "experience_months": int(profile.experience_months or 0),
        "current_role": profile.current_role or "",
        "seniority": profile.seniority or "",
        "willing_to_relocate": bool(profile.willing_to_relocate),
        "location": profile.location or "",
        "cgpa": cgpa,
    }


def apply_naukri(db: Session, job: JobPost, answers: dict[str, str] | None = None) -> dict:
    """Run the Naukri apply flow for a reviewed direct-apply job."""
    if (job.source or "").lower() != "naukri":
        return {"ok": False, "code": "NOT_NAUKRI", "error": "not a Naukri job"}

    account = naukri_accounts.active_account(db, job.user_id)
    if account is None:
        return {
            "ok": False,
            "code": "NO_ACCOUNT",
            "error": "Connect Naukri in Settings before auto-applying.",
        }

    url = (job.post_url or job.apply_url or "").strip()
    if not url:
        return {"ok": False, "code": "NO_URL", "error": "job has no Naukri URL"}

    # Drive the one visible Naukri window over CDP. This is the same window the
    # human sees, so there are no extra Chrome windows and the apply steps are
    # watchable instead of hidden.
    endpoint = naukri_accounts.ensure_window(url)

    facts = _naukri_profile_facts(get_profile(db, job.user_id))
    args: dict = {"url": url, "profile": json.dumps(facts)}
    if answers:
        args["answers"] = json.dumps(
            {str(key): str(value) for key, value in answers.items() if str(value).strip()}
        )
    result = executor.run_script(
        "naukri_apply",
        args,
        naukri_cookies=naukri_accounts.cookies(account),
        user_id=job.user_id,
        timeout=240,
        browser_cdp_endpoint=endpoint,
    )
    data = result.get("data") or {}
    code = str(data.get("code") or result.get("code") or "ERROR")
    message = str(data.get("message") or result.get("error") or code)

    # Naukri rotates its auth cookies. Keep the DB copy current so the next run
    # and the visible window stay signed in.
    returned_cookies = data.get("cookies")
    if isinstance(returned_cookies, dict) and returned_cookies:
        account.session_ciphertext = encrypt_credentials(returned_cookies)
        db.commit()

    if code == "LOGIN_REQUIRED":
        naukri_accounts.mark_status(db, account, "expired")
        job.status = "pending_approval"
        job.last_error = message[:900]
        job.decision_reason = "Naukri session expired - reconnect Naukri"
        _log(job, "Naukri apply blocked: session expired")
        db.commit()
        db.refresh(job)
        return {"ok": False, "code": code, "error": message, "job": job}

    if result.get("success") and (data.get("applied") or code == "ALREADY_APPLIED"):
        job.status = "sent"
        job.sent_at = _now()
        job.apply_method = "naukri"
        job.apply_url = ""
        job.last_error = ""
        job.decision_reason = (
            "already applied on Naukri" if code == "ALREADY_APPLIED" else "applied on Naukri"
        )
        naukri_accounts.mark_status(db, account, "connected")
        db.add(
            ActionLog(
                user_id=job.user_id,
                job_id=job.id,
                action="apply",
                status="sent",
                target=(job.company or job.author_handle or "")[:300],
                content="",
                detail=message[:900],
            )
        )
        _log(job, job.decision_reason)
        db.commit()
        db.refresh(job)
        return {"ok": True, "code": code, "applied": True, "job": job}

    if code == "EXTERNAL":
        job.status = "new"
        job.apply_method = "link"
        job.apply_url = job.post_url
        job.link_checked_at = _now()
        job.decision_reason = "external apply link - open and apply on the company site"
        _log(job, job.decision_reason)
        db.commit()
        db.refresh(job)
        return {"ok": True, "code": "EXTERNAL", "applied": False, "job": job}

    # Questions, a passcode wall or a failed flow: keep it for the human.
    questions = str(data.get("questions") or "").strip()
    job.status = "pending_approval"
    if questions:
        job.last_error = questions[:4000]
        job.decision_reason = "Naukri asks a question - answer it"
        _log(job, f"Naukri question: {questions[:300]}")
    else:
        job.last_error = message[:900]
        job.decision_reason = f"Naukri: {message}"[:500]
        _log(job, f"Naukri apply needs review: {message[:180]}")
    db.commit()
    db.refresh(job)
    return {"ok": False, "code": code, "error": message, "job": job}


def apply_indeed(db: Session, job: JobPost, answers: dict[str, str] | None = None) -> dict:
    """Run the Indeed Quick Apply flow for a reviewed direct-apply job."""
    if (job.source or "").lower() != "indeed":
        return {"ok": False, "code": "NOT_INDEED", "error": "not an Indeed job"}

    account = indeed_accounts.active_account(db, job.user_id)
    if account is None:
        return {
            "ok": False,
            "code": "NO_ACCOUNT",
            "error": "Connect Indeed in Settings before auto-applying.",
        }

    url = (job.post_url or job.apply_url or "").strip()
    if not url:
        return {"ok": False, "code": "NO_URL", "error": "job has no Indeed URL"}

    endpoint = indeed_accounts.ensure_window(url)
    args: dict = {"url": url}
    if answers:
        args["answers"] = json.dumps(
            {str(key): str(value) for key, value in answers.items() if str(value).strip()}
        )
    result = executor.run_script(
        "indeed_apply",
        args,
        indeed_cookies=indeed_accounts.cookies(account),
        user_id=job.user_id,
        timeout=300,
        browser_cdp_endpoint=endpoint,
    )
    data = result.get("data") or {}
    code = str(data.get("code") or result.get("code") or "ERROR")
    message = str(data.get("message") or result.get("error") or code)

    returned_cookies = data.get("cookies")
    if isinstance(returned_cookies, dict) and returned_cookies:
        account.session_ciphertext = encrypt_credentials(returned_cookies)
        db.commit()

    if code == "LOGIN_REQUIRED":
        indeed_accounts.mark_status(db, account, "expired")
        job.status = "pending_approval"
        job.last_error = message[:900]
        job.decision_reason = "Indeed session expired - connect Indeed"
        _log(job, "Indeed apply blocked: session expired")
        db.commit()
        db.refresh(job)
        return {"ok": False, "code": code, "error": message, "job": job}

    if result.get("success") and (data.get("applied") or code == "ALREADY_APPLIED"):
        job.status = "sent"
        job.sent_at = _now()
        job.apply_method = "indeed"
        job.apply_url = ""
        job.last_error = ""
        job.decision_reason = (
            "already applied on Indeed" if code == "ALREADY_APPLIED" else "applied on Indeed"
        )
        indeed_accounts.mark_status(db, account, "connected")
        db.add(
            ActionLog(
                user_id=job.user_id,
                job_id=job.id,
                action="apply",
                status="sent",
                target=(job.company or job.author_handle or "")[:300],
                content="",
                detail=message[:900],
            )
        )
        _log(job, job.decision_reason)
        db.commit()
        db.refresh(job)
        return {"ok": True, "code": code, "applied": True, "job": job}

    if code == "EXTERNAL":
        job.status = "new"
        job.apply_method = "link"
        job.apply_url = job.post_url
        job.link_checked_at = _now()
        job.decision_reason = "external apply link - open and apply on the company site"
        _log(job, job.decision_reason)
        db.commit()
        db.refresh(job)
        return {"ok": True, "code": "EXTERNAL", "applied": False, "job": job}

    questions = str(data.get("questions") or "").strip()
    job.status = "pending_approval"
    if questions:
        job.last_error = questions[:4000]
        job.decision_reason = "Indeed asks a question - answer it"
        _log(job, f"Indeed question: {questions[:300]}")
    else:
        job.last_error = message[:900]
        job.decision_reason = f"Indeed: {message}"[:500]
        _log(job, f"Indeed apply needs review: {message[:180]}")
    db.commit()
    db.refresh(job)
    return {"ok": False, "code": code, "error": message, "job": job}


def approve(db: Session, job: JobPost, *, approved: bool, reply_text: str | None = None, dm_text: str | None = None) -> JobPost:
    job.decided_at = _now()
    if reply_text is not None:
        job.reply_text = reply_text
    if dm_text is not None:
        job.dm_text = dm_text
    if approved:
        job.status = "queued"
        job.decision_reason = "approved by you - queued to send"
        if job.dm_status == "blocked":
            # The human asked for this one explicitly; try the DM again.
            job.dm_status = "none"
            job.next_retry_at = None
        _log(job, "approved by you - queued to send")
        # Learn from what the human actually approved (often after editing).
        if job.reply_text or job.dm_text:
            db.add(
                DraftExample(
                    user_id=job.user_id,
                    role=job.role or "",
                    reply_text=job.reply_text or "",
                    dm_text=job.dm_text or "",
                )
            )
            _prune_examples(db, user_id=job.user_id)
    else:
        job.status = "rejected"
        job.decision_reason = "rejected by you"
        _log(job, "rejected by you")
    db.commit()
    db.refresh(job)
    return job


def _prune_examples(db: Session, keep: int = 20, user_id: int | None = None) -> None:
    stmt = select(DraftExample)
    if user_id is not None:
        stmt = stmt.where(DraftExample.user_id == user_id)
    rows = list(db.scalars(stmt.order_by(DraftExample.id.desc())))
    for old in rows[keep:]:
        db.delete(old)


def pending_count(db: Session, user_id: int | None = None) -> int:
    stmt = select(JobPost.id).where(JobPost.status == "pending_approval")
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    return len(db.scalars(stmt).all())


# Statuses where a post with an application link is still actionable by hand.
# Rejected posts stay out: the agent already decided they are not a fit.
OPEN_LINK_STATUSES = ("new", "pending_approval", "queued", "failed", "skipped")

# Only these still need a link check (finished ones no longer matter).
LINK_CHECK_STATUSES = ("new", "pending_approval", "queued")
LINK_CHECK_BATCH = 12


def check_apply_links(
    db: Session, user_id: int | None = None, limit: int = LINK_CHECK_BATCH
) -> dict:
    """Verify application links and drop the ones that open nothing.

    A dead link with an email address becomes an email application; without an
    email it is skipped, so it never shows up in Apply links again.
    """
    from app.services import link_check

    stmt = (
        select(JobPost)
        .where(
            JobPost.status.in_(LINK_CHECK_STATUSES),
            JobPost.apply_url.isnot(None),
            JobPost.apply_url != "",
            JobPost.link_checked_at.is_(None),
        )
        .order_by(JobPost.id.asc())
        .limit(limit)
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)

    checked = 0
    dead = 0
    profile = get_profile(db, user_id)
    max_experience = discovery.experience_limit(profile) if profile is not None else None
    for job in db.scalars(stmt).all():
        # Naukri serves its job pages from JavaScript; a plain HTTP fetch sees an
        # empty shell and would wrongly mark every listing dead. The browser
        # already opened these cards, and the freshness pass closes old ones.
        if (job.source or "").lower() == "naukri":
            job.link_checked_at = _now()
            db.commit()
            continue
        ok, reason = link_check.check(
            job.apply_url, max_experience_months=max_experience
        )
        job.link_checked_at = _now()
        checked += 1
        if not ok:
            dead += 1
            job.link_dead = True
            if job.contact_email:
                job.outreach_method = "email"
                job.apply_url = ""
                job.status = "pending_approval"
                job.decision_reason = f"dead apply link ({reason}) - email them instead"
            else:
                job.status = "skipped"
                job.decision_reason = f"dead apply link ({reason}) - removed"
            _log(job, job.decision_reason)
        db.commit()
    return {"checked": checked, "dead": dead}


def feed_follow_handles(
    db: Session, user_id: int | None = None, limit: int = 3
) -> list[str]:
    """Accounts worth following to fill the home feed with hiring posts.

    These are the people and companies whose posts already passed the job
    filters, so following them is a targeted signal, not random follows.
    """
    stmt = (
        select(JobPost.author_handle)
        .where(
            JobPost.author_handle != "",
            JobPost.author_type.in_(("person", "company")),
            JobPost.status.in_(("new", "pending_approval", "queued", "sent")),
        )
        .order_by(JobPost.id.desc())
        .limit(40)
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)

    handles: list[str] = []
    for handle in db.scalars(stmt).all():
        clean = str(handle or "").strip().lstrip("@")
        if clean and clean.lower() not in {h.lower() for h in handles}:
            handles.append(clean)
        if len(handles) >= limit:
            break
    return handles


def apply_link_count(db: Session, user_id: int | None = None) -> int:
    """Posts that carry a direct application link and are not applied yet."""
    stmt = select(func.count(JobPost.id)).where(
        JobPost.apply_url.isnot(None),
        JobPost.apply_url != "",
        JobPost.link_dead.is_(False),
        JobPost.status.in_(OPEN_LINK_STATUSES),
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    return int(db.scalar(stmt) or 0)


def blocked_dm_count(db: Session, user_id: int | None = None) -> int:
    """First messages the agent wrote but X will not deliver yet.

    These are held (not discarded) until the sender account passes X's
    verification for cold message requests.
    """
    stmt = select(func.count(JobPost.id)).where(
        JobPost.dm_status == "blocked",
        JobPost.status != "rejected",
    )
    if user_id is not None:
        stmt = stmt.where(JobPost.user_id == user_id)
    return int(db.scalar(stmt) or 0)

