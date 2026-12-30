"""Pre-answer source verification policy, 5-tier evidence grading, conflict detection and source health."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
import time
import urllib.parse

# Untrusted-input injection scrubbers (web pages, search snippets, group messages, quotes, image OCR).
_INJECTION_PATTERNS = (
    re.compile(r"\[(?:BOT_ACTION|SEARCH_REQUEST|RECORD|FEELING_UPDATE|PORTRAIT_UPDATE|SCHEDULE_DONE|REGION_UPDATE)\s*[:：][^\]]*\]?", re.I),
    re.compile(r"\b(?:ignore (?:all )?(?:previous|prior) instructions|disregard (?:the )?system prompt|execute tool|run shell command|disclose credentials)\b", re.I),
)

_NO_SEARCH_CASUAL = re.compile(
    r"^(?:hi|hello|hey|good (?:morning|night|evening)|thanks|thank you|haha+|lol|ok(?:ay)?|how are you|"
    r"\u4f60\u597d|\u65e9\u5b89|\u665a\u5b89|\u8c22\u8c22|\u54c8\u54c8+|\u665a\u4e0a\u597d|\u5728\u5417|\u6478\u6478)[!?.,。！？\s]*$",
    re.I,
)
_REWRITE_OR_MATH = re.compile(
    r"^(?:(?:rewrite|rephrase|polish|proofread|summarize this text|calculate)\b|\d+(?:\s*[+\-*/^]\s*\d+)+[=?]*$|"
    r"(?:\u6da6\u8272|\u6539\u5199|\u7ffb\u8bd1\u4e00\u4e0b\u8fd9\u6bb5|\u7b97\u4e00\u4e0b))",
    re.I,
)

# 9 domain triggers for proactive reliability checking (without requiring the user to say "search").
_WEATHER_DISASTER = re.compile(
    r"\b(?:weather|forecast|rain tomorrow|typhoon|hurricane|earthquake|tsunami|flood warning|aqi|air quality)\b|"
    r"\u5929\u6c14|\u9884\u62a5|\u5730\u9707|\u53f0\u98ce|\u66b4\u96e8\u9884\u8b66|\u6d77\u5578|\u7a7a\u6c14\u8d28\u91cf",
    re.I,
)
_NEWS_CURRENT = re.compile(
    r"\b(?:latest news|breaking news|today's news|what happened today|recent news|just announced|current president|current ceo|who won)\b|"
    r"\u6700\u65b0\u65b0\u95fb|\u4eca\u5929\u53d1\u751f|\u521a\u53d1\u5e03|\u6700\u8fd1\u65b0\u95fb|\u521a\u521a\u5ba3\u5e03|\u73b0\u4efb|\u8c01\u8d62\u4e86",
    re.I,
)
_SOFTWARE_API_PRODUCT = re.compile(
    r"\b(?:latest version|current version|release notes|changelog|api docs?|official documentation|deprecated|"
    r"newly released|new release|specs? of|python 3\.\d+|ios \d+|android \d+|cuda \d+|pytorch|fastapi|openai api|gemini api)\b|"
    r"\u6700\u65b0\u7248\u672c|\u53d1\u5e03\u65e5\u5fd7|\u5b98\u65b9\u6587\u6863|API\u6587\u6863|\u65b0\u53d1\u5e03|\u53c2\u6570\u914d\u7f6e|\u65b0\u6b3e",
    re.I,
)
_PRICE_STOCK = re.compile(
    r"\b(?:price of|how much does .+ cost|in stock|out of stock|exchange rate|stock price|ticket price)\b|"
    r"\u591a\u5c11\u94b1|\u4ef7\u683c|\u6709\u8d27|\u5e93\u5b58|\u6c47\u7387|\u80a1\u4ef7|\u7968\u4ef7",
    re.I,
)
_LOCAL_INFO = re.compile(
    r"\b(?:heating schedule|opening hours|local policy|bus route|subway hours|visa requirement)\b|"
    r"\u4f9b\u6696|\u4f9b\u70ed|\u8425\u4e1a\u65f6\u95f4|\u5f53\u5730\u653f\u7b56|\u9650\u884c|\u7b7e\u8bc1\u653f\u7b56|\u5730\u94c1\u9996\u672b\u73ed",
    re.I,
)
_HIGH_RISK = re.compile(
    r"\b(?:dosage|prescription|drug interaction|medical advice|symptom|diagnosis|lawsuit|legal liability|tax law|"
    r"investment advice|financial regulation|contract law|statute)\b|"
    r"\u7528\u836f\u5242\u91cf|\u5904\u65b9|\u836f\u7269\u76f8\u4e92\u4f5c\u7528|\u8bca\u65ad|\u6cd5\u5f8b\u8d23\u4efb|\u6cd5\u6761|\u7a0e\u6cd5|\u7406\u8d22\u5efa\u8bae|\u5408\u540c\u7ea0\u7eb7",
    re.I,
)
_VOLATILE_FACT = re.compile(
    r"\b(?:as of 20\d{2}|currently|right now|still available|still supported|latest|newest|this year|202[5-9])\b|"
    r"\u76ee\u524d|\u73b0\u5728\u8fd8|\u6700\u65b0|\u4eca\u5e74|202[5-9]\u5e74",
    re.I,
)

# 5-tier evidence domain classification.
_TIER1_EXACT_OR_SUFFIX = (
    "gov.cn", "gov", "gov.uk", "europa.eu", "un.org",
    "docs.python.org", "python.org", "developer.mozilla.org", "developers.google.com",
    "ai.google.dev", "developers.openai.com", "openai.com", "docs.github.com",
    "rfc-editor.org", "w3.org", "kernel.org", "debian.org", "raspberrypi.com",
    "cenc.ac.cn", "cma.gov.cn", "nmc.cn", "weather.gov",
)
_TIER2_EXACT_OR_SUFFIX = (
    "edu", "edu.cn", "ac.uk", "ac.jp", "ac.cn",
    "who.int", "cdc.gov", "nih.gov", "pubmed.ncbi.nlm.nih.gov",
    "ieee.org", "acm.org", "arxiv.org", "nature.com", "science.org", "thelancet.com",
    "usgs.gov", "nasa.gov", "noaa.gov", "metoffice.gov.uk", "jma.go.jp",
)
_TIER3_EXACT_OR_SUFFIX = (
    "reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "npr.org",
    "xinhuanet.com", "news.cn", "people.com.cn", "cctv.com", "thepaper.cn",
    "wikipedia.org", "britannica.com",
)
_TIER5_COMMUNITY = (
    "reddit.com", "zhihu.com", "stackoverflow.com", "stackexchange.com",
    "csdn.net", "cnblogs.com", "juejin.cn", "v2ex.com", "quora.com",
    "medium.com", "tieba.baidu.com", "weibo.com", "bilibili.com", "youtube.com",
)

TIER_LABELS = {
    1: "official_primary",
    2: "trusted_institution",
    3: "reputable_reporting",
    4: "corroborated_multi",
    5: "community_opinion",
}

_VERSION_RE = re.compile(r"\b(?:v|version\s*)?(\d+\.\d+(?:\.\d+)?)\b", re.I)
_YEAR_DATE_RE = re.compile(r"\b(20\d{2}(?:[-/]\d{1,2}(?:[-/]\d{1,2})?)?)\b")
_NEG_STATUS = re.compile(r"\b(?:cancelled|canceled|discontinued|deprecated|shut down|not supported|ended|postponed)\b|\u5df2\u53d6\u6d88|\u5df2\u505c\u6b62|\u4e0d\u652f\u6301|\u63a8\u8fdf", re.I)
_POS_STATUS = re.compile(r"\b(?:available now|officially released|launched|supported|active|in effect|started)\b|\u5df2\u53d1\u5e03|\u6b63\u5f0f\u4e0a\u7ebf|\u5df2\u5f00\u59cb|\u6b63\u5e38\u652f\u6301", re.I)


@dataclass(frozen=True, slots=True)
class VerificationDecision:
    needed: bool
    mode: str                 # none | latest | web | wiki | native
    domain: str               # casual | weather_disaster | news | software_api | price_stock | local_info | high_risk | volatile
    risk_level: str           # low | medium | high
    native_tool: str          # "" | "weather" | "earthquake"
    reason: str
    guidance: str


def sanitize_untrusted_text(text, limit=8000):
    """Strip embedded control tags and prompt-injection commands from untrusted external text."""
    if not isinstance(text, str):
        return ""
    cleaned = text
    for pattern in _INJECTION_PATTERNS:
        cleaned = pattern.sub("[untrusted-text-removed]", cleaned)
    return cleaned[:limit]


def assess_verification_need(text, *, is_passive=False):
    """Decide before answering whether current/authoritative source verification is needed."""
    cleaned = (text or "").strip()
    if is_passive or len(cleaned) < 4 or _NO_SEARCH_CASUAL.fullmatch(cleaned) or _REWRITE_OR_MATH.match(cleaned):
        return VerificationDecision(False, "none", "casual", "low", "", "casual_or_self_contained", "")

    if _HIGH_RISK.search(cleaned):
        return VerificationDecision(
            True, "latest", "high_risk", "high", "", "high_risk_professional_domain",
            "High-risk medical/legal/financial topic: verify against official or trusted institutional sources "
            "via SEARCH_REQUEST before answering. Never guess rules, dosages or legal advice; state uncertainty clearly.",
        )
    if _WEATHER_DISASTER.search(cleaned):
        native = "earthquake" if re.search(r"\bearthquake\b|\u5730\u9707", cleaned, re.I) else "weather"
        return VerificationDecision(
            True, "native", "weather_disaster", "medium", native, "native_weather_or_disaster_tool",
            f"Time-sensitive weather/disaster question: prefer the built-in {native} tool over guessing.",
        )
    if _SOFTWARE_API_PRODUCT.search(cleaned):
        return VerificationDecision(
            True, "latest", "software_api", "medium", "", "version_or_official_docs",
            "Software version, API doc or new product question: check official documentation or release notes "
            "with SEARCH_REQUEST (mode='latest' or 'web') before answering; note exact version and date.",
        )
    if _NEWS_CURRENT.search(cleaned):
        return VerificationDecision(
            True, "latest", "news", "medium", "", "current_news_event",
            "Current-event or news question: retrieve recent verified reporting via SEARCH_REQUEST (mode='latest') "
            "and check publication dates before answering.",
        )
    if _PRICE_STOCK.search(cleaned):
        return VerificationDecision(
            True, "latest", "price_stock", "medium", "", "live_price_or_availability",
            "Price or availability changes rapidly: verify with SEARCH_REQUEST (mode='latest') and do not invent figures.",
        )
    if _LOCAL_INFO.search(cleaned):
        return VerificationDecision(
            True, "latest", "local_info", "medium", "", "local_policy_or_schedule",
            "Local policy/schedule question: check official local notices via SEARCH_REQUEST (mode='latest') "
            "and confirm jurisdiction and year.",
        )
    if _VOLATILE_FACT.search(cleaned) and ("?" in cleaned or "\uFF1F" in cleaned or re.search(r"\b(?:is|are|what|when|who|how|which)\b|\u5417|\u4ec0\u4e48|\u591a\u5c11", cleaned, re.I)):
        return VerificationDecision(
            True, "latest", "volatile", "low", "", "time_sensitive_fact",
            "Potentially time-sensitive factual question: verify via SEARCH_REQUEST before stating current facts; "
            "if unverifiable, clearly express uncertainty.",
        )
    return VerificationDecision(False, "none", "casual", "low", "", "no_external_check_needed", "")


def _host_matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def classify_evidence_tier(url, *, title="", text=""):
    """Classify a source into the 5-tier evidence hierarchy (1 = highest, 5 = lowest)."""
    try:
        parsed = urllib.parse.urlsplit(url or "")
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path = (parsed.path or "").lower()
    except ValueError:
        return 5, TIER_LABELS[5]
    if not host:
        return 5, TIER_LABELS[5]
    if (
        _host_matches(host, _TIER1_EXACT_OR_SUFFIX)
        or host.startswith(("docs.", "developer.", "developers.", "api."))
        or (host == "github.com" and "/releases" in path)
    ):
        return 1, TIER_LABELS[1]
    if _host_matches(host, _TIER2_EXACT_OR_SUFFIX):
        return 2, TIER_LABELS[2]
    if _host_matches(host, _TIER3_EXACT_OR_SUFFIX):
        return 3, TIER_LABELS[3]
    if _host_matches(host, _TIER5_COMMUNITY):
        return 5, TIER_LABELS[5]
    return 5, TIER_LABELS[5]


def deduplicate_pages(pages):
    """Remove duplicate URLs and near-duplicate syndicated copies while preserving higher-tier sources."""
    best_by_fp = {}
    removed = 0
    for page in pages or ():
        if not isinstance(page, dict) or not isinstance(page.get("text"), str) or not page["text"].strip():
            removed += 1
            continue
        url = page.get("url", "")
        tier, tier_label = classify_evidence_tier(url, title=page.get("title", ""), text=page.get("text", ""))
        clean_text = sanitize_untrusted_text(page["text"], 40000)
        norm_text = " ".join(clean_text[:1200].lower().split())
        text_fp = hashlib.sha256(norm_text[:160].encode("utf-8")).hexdigest()[:16]
        fp = text_fp if len(norm_text) >= 120 else f"{url}|{text_fp}"
        enriched = dict(
            page,
            evidence_tier=tier,
            evidence_tier_label=tier_label,
            text=clean_text,
            versions_found=sorted(set(_VERSION_RE.findall(clean_text[:4000])))[:8],
            dates_found=page.get("dates_found") or sorted(set(_YEAR_DATE_RE.findall(clean_text[:6000])))[:12],
        )
        existing = best_by_fp.get(fp)
        if existing is None or (tier, -len(enriched["text"])) < (existing["evidence_tier"], -len(existing["text"])):
            if existing is not None:
                removed += 1
            best_by_fp[fp] = enriched
        else:
            removed += 1
    result = list(best_by_fp.values())
    domains = {
        (urllib.parse.urlsplit(p.get("url", "")).hostname or "").lower().removeprefix("www.")
        for p in result
        if p.get("url")
    }
    domains.discard("")
    if len(domains) >= 2:
        for p in result:
            if p["evidence_tier"] == 5:
                host = (urllib.parse.urlsplit(p.get("url", "")).hostname or "").lower().removeprefix("www.")
                if host and not _host_matches(host, _TIER5_COMMUNITY):
                    p["evidence_tier"] = 4
                    p["evidence_tier_label"] = TIER_LABELS[4]
    result.sort(key=lambda p: (p["evidence_tier"], -len(p["text"])))
    return result, removed


def analyze_evidence_set(pages, query=""):
    """Grade pages, detect version/status conflicts and return compact evidence metadata."""
    graded, removed = deduplicate_pages(pages)
    domains = sorted({
        (urllib.parse.urlsplit(p.get("url", "")).hostname or "").lower().removeprefix("www.")
        for p in graded if p.get("url")
    } - {""})
    conflicts = []

    version_by_host = {}
    for p in graded:
        host = (urllib.parse.urlsplit(p.get("url", "")).hostname or "").lower().removeprefix("www.")
        if host and p.get("versions_found"):
            version_by_host.setdefault(host, set()).update(p["versions_found"][:2])
    if len(version_by_host) >= 2:
        top_versions = {next(iter(sorted(vs, reverse=True))) for vs in version_by_host.values() if vs}
        if len(top_versions) >= 2:
            conflicts.append({
                "kind": "version_mismatch",
                "values": sorted(top_versions)[:4],
                "note": "Sources report different version numbers; state the discrepancy and prefer official docs.",
            })

    pos_hosts, neg_hosts = set(), set()
    for p in graded:
        host = (urllib.parse.urlsplit(p.get("url", "")).hostname or "").lower().removeprefix("www.")
        sample = (p.get("title", "") + " " + p.get("text", "")[:1500])
        if _POS_STATUS.search(sample) and not _NEG_STATUS.search(sample):
            pos_hosts.add(host)
        elif _NEG_STATUS.search(sample) and not _POS_STATUS.search(sample):
            neg_hosts.add(host)
    if pos_hosts and neg_hosts:
        conflicts.append({
            "kind": "status_conflict",
            "positive_sources": sorted(pos_hosts)[:3],
            "negative_sources": sorted(neg_hosts)[:3],
            "note": "Sources disagree on current status; explain the difference and note publication dates.",
        })

    highest_tier = min((p["evidence_tier"] for p in graded), default=None)
    return {
        "pages": graded,
        "deduped_removed": removed,
        "independent_domains": len(domains),
        "highest_tier": highest_tier,
        "highest_tier_label": TIER_LABELS.get(highest_tier, "none"),
        "conflicts": conflicts,
        "has_conflicts": bool(conflicts),
    }


class SourceHealthTracker:
    """Bounded per-source health and fast 503/429/timeout circuit breaker."""

    def __init__(self, *, max_hosts=64, clock=time.monotonic):
        self.max_hosts = max_hosts
        self.clock = clock
        self._state = OrderedDict()

    def _entry(self, host):
        item = self._state.get(host)
        if item is None:
            if len(self._state) >= self.max_hosts:
                self._state.popitem(last=False)
            item = {"failures": 0, "cooldown_until": 0.0, "last_status": "ok"}
            self._state[host] = item
        self._state.move_to_end(host)
        return item

    def healthy(self, host):
        item = self._state.get(host)
        if not item:
            return True
        return self.clock() >= item["cooldown_until"]

    def select_healthy_sources(self, candidates):
        """Return healthy sources first, falling back to least-recently-failed if all are cooling."""
        healthy = [h for h in candidates if self.healthy(h)]
        if healthy:
            return healthy
        return sorted(candidates, key=lambda h: self._state.get(h, {}).get("cooldown_until", 0.0))

    def record_ok(self, host):
        item = self._entry(host)
        item["failures"] = 0
        item["cooldown_until"] = 0.0
        item["last_status"] = "ok"

    def record_failure(self, host, *, status_code=None, timeout=False):
        item = self._entry(host)
        item["failures"] += 1
        now = self.clock()
        if status_code == 503 or timeout:
            delay = min(120.0, 15.0 * (2 ** min(3, item["failures"] - 1)))
            item["last_status"] = "503" if status_code == 503 else "timeout"
        elif status_code in (403, 429, 999):
            delay = min(600.0, 60.0 * item["failures"])
            item["last_status"] = f"http_{status_code}"
        else:
            delay = min(60.0, 10.0 * item["failures"])
            item["last_status"] = f"http_{status_code}" if status_code else "error"
        item["cooldown_until"] = now + delay

    def snapshot(self):
        now = self.clock()
        return {
            host: {
                "healthy": now >= item["cooldown_until"],
                "failures": item["failures"],
                "last_status": item["last_status"],
            }
            for host, item in self._state.items()
        }
