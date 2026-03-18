#  **Under-Optimized Winner** | Rating ≥ 4.5 but fewer than 20 reviews |

A business can have multiple lead types.

### Monetization signals

Flags surfaced alongside the score:

- `no website` — no web presence at all
- `basic website builder` — site is on Wix, Squarespace, Weebly, etc.
- `no HTTPS` — website still on plain HTTP
- `no email` — no contact email found
- `no phone` — no phone number listed

## Architecture

The scraper runs in five stages:

1. **Search** (`collect_listing_urls`) — loads `google.com/maps/search/{query}`, scrolls `div[role='feed']`>
2. **Detail scraping** (`scrape_business_detail`) — visits each listing and extracts fields using `aria-lab>
3. **Email extraction** (`extract_email_from_website`) — opens the business website in a separate page with>
4. **Review scraping** (`scrape_reviews`) — clicks the Reviews tab, scrolls the container, expands truncate>
5. **Scoring** (`score_and_clean`) — normalises fields and computes `lead_score`, `lead_type`, and `monetiz>

> **Selector stability note:** Google's CSS class names (e.g. `DUwDvf`, `F7nice`) are obfuscated and change>