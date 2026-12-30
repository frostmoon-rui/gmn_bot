"""Scoped chat cleanup and one independent recovery pass for live searches."""
import asyncio
import re
from urllib.parse import urlsplit

INTRO = r"(?:certainly|of course|happy to help|glad you asked|great question)[!,.]+\s*"
OUTRO = r"(?:let me know if you (?:have any other questions|need anything else)|hope this helps)[.! ]*"
KEEP = r"translate|quote|verbatim|code|rewrite|exact wording"


def conversational(text, request):
    if (not text or len(text) > 480 or re.search(KEEP, request or "", re.I)
            or any(token in text for token in ("[CQ:", "`", "://", "\n", "[SPLIT]"))):
        return text
    clean = re.sub("^" + INTRO, "", text.strip(), count=1, flags=re.I)
    clean = re.sub(OUTRO + "$", "", clean, flags=re.I).strip()
    return clean if len(clean) >= 3 else text


def sufficient(pages, query):
    from search_worker import has_domain, official_seeds
    known = {urlsplit(url).hostname for url in official_seeds(query)}
    domains = set()
    for page in pages:
        url = page["url"]
        if not urlsplit(url).hostname.strip(".") or has_domain(url, "wikipedia.org"):
            continue
        if any(has_domain(url, host) for host in known | {"gov.cn", "gov", "gov.uk"}):
            return True
        host = urlsplit(url).hostname.rstrip(".").split(".")
        # Treat mirrors/subdomains as one signal, never as fact verification.
        size = 3 if len(host[-1]) == 2 and len(host[-2]) <= 3 else 2
        domains.add(".".join(host[-size:]))
    return len(domains) >= 2


async def checked_search(search, query, mode, topic, original=""):
    from search_worker import is_recent_query, prepare_pages
    current = mode == "latest" or is_recent_query(query) or is_recent_query(original or "")
    try:
        result = await search(query, mode, topic)
    except Exception as error:
        print("[Search primary unavailable]", type(error).__name__)
        result = {}
    pages = prepare_pages(result.get("pages", []))
    blocked = any(row.get("state") in ("verification-required", "consent-required")
                  for row in result.get("search_diagnostics", []))
    if not blocked and (not pages or current and not sufficient(pages, query)):
        # Use only the existing search query, never send the raw conversation to a new provider.
        alt = (query + " official announcement", "latest", "") if current else (
            (query, "web", "") if mode == "wiki" else (query, "wiki", topic or query))
        try:
            other = await asyncio.wait_for(search(*alt), 14)
            pages = prepare_pages(pages + other.get("pages", []))
        except Exception as error:
            print("[Search secondary unavailable]", type(error).__name__)
    return dict(result, pages=pages, current_check=current,
                weak_evidence=bool(current and pages and not sufficient(pages, query)))
