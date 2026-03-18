#!/usr/bin/env python3
"""
Google Maps Scraper
Extracts business data: name, address, phone, website, email, rating, reviews.
Supports review star-range filtering and regex pattern matching on review content.

Usage:
  python gmaps_scraper.py "pizza restaurants NYC" -n 10
  python gmaps_scraper.py "dentist London" --min-stars 4 --max-stars 5
  python gmaps_scraper.py "coffee shop Seattle" --review-regex "great service|friendly"
  python gmaps_scraper.py "gym SF" -n 20 --min-stars 3 --max-stars 5 \\
      --review-regex "personal trainer" --fetch-email -o results.json
"""

import asyncio
import csv
import json
import re
import sys
import argparse
import logging
from dataclasses import dataclass, field, asdict
from typing import Optional

from playwright.async_api import async_playwright, Page, BrowserContext

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class Review:
    author: str = ""
    rating: float = 0.0
    text: str = ""
    date: str = ""


@dataclass
class Business:
    name: str = ""
    address: str = ""
    phone: str = ""
    website: str = ""
    email: str = ""
    rating: float = 0.0
    review_count: int = 0
    url: str = ""
    matched_reviews: list = field(default_factory=list)
    # Populated by score_and_clean()
    lead_score: int = 0
    lead_type: str = ""
    monetization_signals: str = ""


# ---------------------------------------------------------------------------
# Email extraction
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
EMAIL_SKIP = {"example.com", "sentry.io", "wix.com", "schema.org", "domain.com",
              "email.com", "test.com", "yoursite.com", "jquery.com", "google.com"}


async def extract_email_from_website(context: BrowserContext, url: str) -> str:
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=15000)
        content = await page.content()
        emails = EMAIL_RE.findall(content)
        for email in emails:
            domain = email.split("@")[-1].lower()
            if domain not in EMAIL_SKIP:
                return email
    except Exception as e:
        log.debug(f"Email fetch failed for {url}: {e}")
    finally:
        await page.close()
    return ""


# ---------------------------------------------------------------------------
# Data cleaning & lead scoring
# ---------------------------------------------------------------------------

PHONE_DIGITS_RE = re.compile(r"\D")


def _clean_phone(raw: str) -> str:
    """Normalise to (XXX) XXX-XXXX for US numbers, or return stripped original."""
    digits = PHONE_DIGITS_RE.sub("", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return raw.strip()


def _clean_website(url: str) -> str:
    if url and not url.startswith(("http://", "https://")):
        return "https://" + url
    return url.strip()


REPUTATION_KEYWORDS = re.compile(
    r"never called back|no response|didn't call|did not call|"
    r"no show|no-show|canceled|cancelled|ghosted|never showed|"
    r"unprofessional|rude|overcharged|scam|rip.?off|waste of time|"
    r"never returned|never got back|stopped responding|hung up",
    re.I,
)

FREE_BUILDERS = re.compile(
    r"(wix\.com|weebly\.com|wordpress\.com|squarespace\.com|"
    r"godaddy\.com/sites|jimdo\.com|site123\.com|yolasite\.com)",
    re.I,
)


def score_and_clean(biz: Business) -> Business:
    """Normalise fields, classify lead type, and surface monetization signals."""
    # --- Clean ---
    biz.name = biz.name.strip()
    biz.address = biz.address.strip()
    biz.email = biz.email.lower().strip()
    biz.website = _clean_website(biz.website)
    if biz.phone:
        biz.phone = _clean_phone(biz.phone)
    # If the listing review count didn't parse, fall back to scraped count
    if biz.review_count == 0 and biz.matched_reviews:
        biz.review_count = len(biz.matched_reviews)

    has_rating = 3.2 >= biz.rating <= 4.2

    # --- Lead type classification ---
    lead_types: list[str] = []
    score = 0

    # 1. Reputation Problem: rating 3.0–4.0 OR negative keywords in reviews
    negative_hits = [r for r in biz.matched_reviews if REPUTATION_KEYWORDS.search(r.text)]
    if (has_rating and 3.0 <= biz.rating <= 4.0) or negative_hits:
        lead_types.append("Reputation Problem")
        score += 35
        if negative_hits:
            score += min(len(negative_hits) * 3, 10)  # up to +10 for volume

    # 2. Invisible Business: no website + (no email OR very low reviews)
    if not biz.website and (not biz.email or biz.review_count < 15):
        lead_types.append("Invisible Business")
        score += 30

    # 3. Under-Optimized Winner: high rating but barely any reviews
    if has_rating and biz.rating >= 4.5 and 0 < biz.review_count < 20:
        lead_types.append("Under-Optimized Winner")
        score += 25

    # --- Monetization signals ---
    signals: list[str] = []

    if not biz.website:
        signals.append("no website")
        score += 10
    elif FREE_BUILDERS.search(biz.website):
        signals.append("basic website builder")
        score += 8
    elif not biz.website.startswith("https://"):
        signals.append("no HTTPS")
        score += 5

    if not biz.email:
        signals.append("no email")
        score += 8
    if not biz.phone:
        signals.append("no phone")
        score += 8

    biz.lead_score = min(score, 100)
    biz.lead_type = ", ".join(lead_types) if lead_types else "No Signal"
    biz.monetization_signals = ", ".join(signals) if signals else ""

    return biz


# ---------------------------------------------------------------------------
# Review scraping
# ---------------------------------------------------------------------------

async def _expand_review_text(el) -> None:
    """Click 'More' button inside a review to expand truncated text."""
    try:
        more = el.locator("button[aria-label='See more'], button.w8nwRe")
        if await more.count() > 0:
            await more.first.click()
            await el.page().wait_for_timeout(300)
    except Exception:
        pass


async def _parse_review_rating(el) -> float:
    """Extract numeric star rating from a review element."""
    # aria-label like "5 stars" or "Rated 4 out of 5"
    try:
        span = el.locator("span[aria-label*='star']").first
        if await span.count() > 0:
            label = await span.get_attribute("aria-label") or ""
            m = re.search(r"(\d+(?:\.\d+)?)", label)
            if m:
                return float(m.group(1))
    except Exception:
        pass
    return 0.0


async def _scroll_reviews_pane(page: Page, target: int) -> None:
    """Scroll the reviews container to load more entries."""
    # The reviews pane is the second scrollable div inside the main panel
    for selector in [
        "div.m6QErb.DxyBCb",           # common scrollable container
        "div[role='main'] div.m6QErb",  # fallback
        "div[tabindex='-1']",           # generic scrollable
    ]:
        try:
            container = page.locator(selector).first
            if await container.count() > 0:
                passes = max(2, target // 8)
                for _ in range(passes):
                    await container.evaluate("el => el.scrollBy(0, 2000)")
                    await page.wait_for_timeout(700)
                return
        except Exception:
            continue


async def scrape_reviews(
    page: Page,
    min_stars: float,
    max_stars: float,
    review_regex: Optional[str],
    max_reviews: int,
) -> list[Review]:
    """Navigate to the Reviews tab and collect matching reviews."""
    matched: list[Review] = []

    # Click the Reviews tab
    try:
        tab = page.locator("button[aria-label*='review' i]").first
        if await tab.count() == 0:
            tab = page.get_by_role("tab", name=re.compile(r"review", re.I)).first
        if await tab.count() > 0:
            await tab.click()
            await page.wait_for_timeout(1500)
    except Exception as e:
        log.debug(f"Could not click Reviews tab: {e}")
        return matched

    await _scroll_reviews_pane(page, max_reviews)

    # Collect review elements — data-review-id is a stable attribute
    review_els = page.locator("div[data-review-id]")
    total = await review_els.count()
    log.info(f"  Found {total} review elements on page")

    regex = re.compile(review_regex, re.I | re.S) if review_regex else None

    for i in range(min(total, max_reviews)):
        el = review_els.nth(i)
        try:
            rating = await _parse_review_rating(el)

            # Star-range filter
            if not (min_stars <= rating <= max_stars):
                continue

            await _expand_review_text(el)

            # Review text — try several known class patterns
            text = ""
            for sel in ["span.wiI7pd", "span[data-expandable-section]", "div.Jtu6Td span"]:
                try:
                    loc = el.locator(sel).first
                    if await loc.count() > 0:
                        text = (await loc.inner_text()).strip()
                        break
                except Exception:
                    continue

            # Regex filter on text
            if regex and not regex.search(text):
                continue

            # Author
            author = ""
            for sel in ["div.d4r55", "span.eFeMke", "div[class*='fontTitleSmall']"]:
                try:
                    loc = el.locator(sel).first
                    if await loc.count() > 0:
                        author = (await loc.inner_text()).strip()
                        break
                except Exception:
                    continue

            # Date
            date = ""
            for sel in ["span.rsqaWe", "span[class*='fontBodySmall']:last-child"]:
                try:
                    loc = el.locator(sel).first
                    if await loc.count() > 0:
                        date = (await loc.inner_text()).strip()
                        break
                except Exception:
                    continue

            matched.append(Review(author=author, rating=rating, text=text, date=date))

        except Exception as e:
            log.debug(f"Error parsing review {i}: {e}")

    return matched


# ---------------------------------------------------------------------------
# Business detail scraping
# ---------------------------------------------------------------------------

async def scrape_business_detail(
    page: Page,
    url: str,
    context: BrowserContext,
    fetch_email: bool,
    min_stars: float,
    max_stars: float,
    review_regex: Optional[str],
    max_reviews: int,
) -> Business:
    biz = Business(url=url)

    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(1500)

    # Name
    for sel in ["h1.DUwDvf", "h1[class*='DUwDvf']", "h1"]:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                biz.name = (await loc.inner_text()).strip()
                if biz.name:
                    break
        except Exception:
            continue
    # Fallback: parse name from the Maps URL  e.g. /maps/place/Joe+Plumbing/...
    if not biz.name:
        m = re.search(r"/maps/place/([^/]+)", url)
        if m:
            biz.name = m.group(1).replace("+", " ").replace("%20", " ")

    # Address — copy-address button has a stable aria-label pattern
    try:
        btn = page.locator("button[aria-label^='Address:'], button[data-tooltip='Copy address']").first
        if await btn.count() > 0:
            label = await btn.get_attribute("aria-label") or ""
            biz.address = re.sub(r"^Address:\s*", "", label).strip()
    except Exception:
        pass

    # Phone
    try:
        btn = page.locator("button[aria-label^='Phone:'], button[data-tooltip='Copy phone number']").first
        if await btn.count() > 0:
            label = await btn.get_attribute("aria-label") or ""
            biz.phone = re.sub(r"^Phone:\s*", "", label).strip()
    except Exception:
        pass

    # Website
    try:
        link = page.locator("a[data-tooltip='Open website'], a[aria-label*='website' i]").first
        if await link.count() > 0:
            biz.website = (await link.get_attribute("href") or "").strip()
    except Exception:
        pass

    # Overall rating
    try:
        # "4.5" shown next to the star count
        spans = page.locator("div.F7nice span[aria-hidden='true']").first
        if await spans.count() > 0:
            raw = (await spans.inner_text()).strip().replace(",", ".")
            biz.rating = float(raw)
    except Exception:
        pass

    # Review count — try aria-label on the reviews button first (most reliable)
    try:
        for sel in [
            "button[aria-label*='review' i]",
            "div.F7nice",
            "span[aria-label*='review' i]",
        ]:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                label = await loc.get_attribute("aria-label") or await loc.inner_text()
                m = re.search(r"([\d,]+)", label)
                if m:
                    biz.review_count = int(m.group(1).replace(",", ""))
                    break
    except Exception:
        pass

    log.info(f"  {biz.name} | rating={biz.rating} | phone={biz.phone} | site={biz.website}")

    # Email — visit website
    if fetch_email and biz.website:
        log.info(f"  Fetching email from {biz.website}")
        biz.email = await extract_email_from_website(context, biz.website)
        if biz.email:
            log.info(f"  Email: {biz.email}")

    # Reviews
    if max_reviews > 0:
        log.info(f"  Scraping reviews (stars {min_stars}–{max_stars}, regex={review_regex!r})")
        biz.matched_reviews = await scrape_reviews(
            page, min_stars, max_stars, review_regex, max_reviews
        )
        log.info(f"  Matched {len(biz.matched_reviews)} reviews")

    return biz


# ---------------------------------------------------------------------------
# Search & orchestration
# ---------------------------------------------------------------------------

async def collect_listing_urls(page: Page, query: str, max_results: int) -> list[str]:
    """Navigate to Maps search and scroll to collect listing URLs."""
    search_url = f"https://www.google.com/maps/search/{query.replace(' ', '+')}"
    log.info(f"Searching: {search_url}")
    await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_timeout(2000)

    urls: list[str] = []
    seen: set[str] = set()

    feed = page.locator("div[role='feed']").first
    scroll_passes = max(3, (max_results // 5) + 2)

    for _ in range(scroll_passes):
        if await feed.count() > 0:
            await feed.evaluate("el => el.scrollBy(0, 2000)")
            await page.wait_for_timeout(900)

        links = await page.locator("a[href*='/maps/place/']").all()
        for link in links:
            href = await link.get_attribute("href")
            if href and href not in seen:
                # Normalise: strip trailing query params after '?'
                clean = href.split("?")[0]
                if clean not in seen:
                    seen.add(clean)
                    urls.append(clean)

        if len(urls) >= max_results:
            break

    log.info(f"Collected {len(urls)} unique listing URLs")
    return urls[:max_results]


async def run_scraper(
    query: str,
    max_results: int,
    fetch_email: bool,
    min_stars: float,
    max_stars: float,
    review_regex: Optional[str],
    max_reviews: int,
    headless: bool,
) -> list[Business]:
    results: list[Business] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        page = await context.new_page()

        listing_urls = await collect_listing_urls(page, query, max_results)

        for idx, url in enumerate(listing_urls, 1):
            log.info(f"[{idx}/{len(listing_urls)}] {url}")
            try:
                biz = await scrape_business_detail(
                    page, url, context,
                    fetch_email, min_stars, max_stars, review_regex, max_reviews,
                )
                score_and_clean(biz)
                log.info(f"  Score: {biz.lead_score} | {biz.lead_type} | signals: {biz.monetization_signals or 'none'}")
                results.append(biz)
            except Exception as e:
                log.error(f"Failed to scrape {url}: {e}")

        await browser.close()

    return results


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def save_json(results: list[Business], path: str) -> None:
    # Field order: scoring cols first, then contact, then detail
    ordered_keys = [
        "lead_type", "lead_score", "monetization_signals",
        "name", "phone", "email", "website", "address",
        "rating", "review_count", "matched_reviews", "url",
    ]
    data = []
    for b in results:
        raw = asdict(b)
        d = {k: raw[k] for k in ordered_keys if k in raw}
        data.append(d)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    log.info(f"Saved JSON → {path}")


def save_csv(results: list[Business], path: str) -> None:
    headers = [
        "lead_type", "lead_score", "monetization_signals",
        "name", "phone", "email", "website", "address",
        "rating", "review_count",
        "matched_review_count", "matched_reviews_summary",
        "maps_url",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        filtered = []
        filtered = results[:30]
        for b in filtered:
            summary = " | ".join(
                f"{r.author} ({r.rating}★): {r.text[:120]}"
                for r in b.matched_reviews
            )
            w.writerow([
                b.lead_type, b.lead_score, b.monetization_signals,
                b.name, b.phone, b.email, b.website, b.address,
                b.rating, b.review_count,
                len(b.matched_reviews), summary,
                b.url,
            ])
    log.info(f"Saved CSV → {path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gmaps_scraper",
        description="Google Maps scraper — business data + filtered reviews",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic search, 10 results
  python gmaps_scraper.py "pizza restaurants NYC" -n 10

  # Only collect 4–5 star reviews
  python gmaps_scraper.py "dentist London" --min-stars 4 --max-stars 5

  # Filter review text with regex
  python gmaps_scraper.py "coffee shop Seattle" --review-regex "great service|friendly"

  # Full options
  python gmaps_scraper.py "gym San Francisco" -n 20 \\
      --min-stars 3 --max-stars 5 \\
      --review-regex "personal trainer|coach" \\
      --max-reviews 100 \\
      --fetch-email \\
      --format csv -o gyms.csv
        """,
    )
    p.add_argument("query", help="Google Maps search query")
    p.add_argument("-n", "--max-results", type=int, default=10,
                   help="Max businesses to scrape (default: 10)")
    p.add_argument("--min-stars", type=float, default=1.0,
                   help="Minimum star rating for reviews to include (default: 1.0)")
    p.add_argument("--max-stars", type=float, default=5.0,
                   help="Maximum star rating for reviews to include (default: 5.0)")
    p.add_argument("--review-regex", type=str, default=None,
                   help="Regex pattern to match against review text (case-insensitive)")
    p.add_argument("--max-reviews", type=int, default=50,
                   help="Max reviews to scrape per business (default: 50, 0 = skip reviews)")
    p.add_argument("--fetch-email", action="store_true",
                   help="Visit each business website to extract an email address")
    p.add_argument("-o", "--output", type=str, default="gmaps_results.json",
                   help="Output file path (default: gmaps_results.json)")
    p.add_argument("--format", choices=["json", "csv"], default="json",
                   help="Output format (default: json)")
    p.add_argument("--no-headless", action="store_true",
                   help="Show the browser window (useful for debugging)")
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Validate star range
    if args.min_stars < 1.0 or args.max_stars > 5.0 or args.min_stars > args.max_stars:
        parser.error("--min-stars / --max-stars must satisfy 1.0 ≤ min ≤ max ≤ 5.0")

    # Validate regex
    if args.review_regex:
        try:
            re.compile(args.review_regex)
        except re.error as e:
            parser.error(f"Invalid --review-regex: {e}")

    results = asyncio.run(run_scraper(
        query=args.query,
        max_results=args.max_results,
        fetch_email=args.fetch_email,
        min_stars=args.min_stars,
        max_stars=args.max_stars,
        review_regex=args.review_regex,
        max_reviews=args.max_reviews,
        headless=not args.no_headless,
    ))

    results.sort(key=lambda b: b.lead_score, reverse=True)

    if args.format == "csv":
        save_csv(results, args.output)
    else:
        save_json(results, args.output)

    print(f"\nDone. Scraped {len(results)} businesses → {args.output}")


if __name__ == "__main__":
    main()
