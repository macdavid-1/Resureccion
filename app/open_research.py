"""Open-ended research: the hardcoded verbs are a BASELINE, not a ceiling.

The model is a researcher, not a form-filler. Everything in
`app/methodology.py` (the phase whitelists) and in `ActionExecutor`
(`_do_<verb>` methods) is the floor of what it can do — the set the
orchestrator knows how to run well and gates by phase. When its own reasoning
needs something that list does not name, it may ask for it anyway:

    {"action": "research", "purpose": "why this contributes to the research",
     "args": {"url": "https://…"}}
    {"action": "research", "purpose": "…", "args": {"query": "…"}}

and any verb it invents (`read_page`, `fetch_page`, `web_search`, …) is
routed here too, as long as it carries a url or a query. Three properties
make that safe instead of a code-execution hole:

  * an open action only READS — it navigates and extracts, it never clicks,
    never types credentials and never evaluates model-supplied JavaScript on
    a remote page;
  * the URL is policy-checked: https/http only, public hosts only, no
    embedded credentials, no sign-in / account / checkout surfaces and no
    local or link-local addresses;
  * whatever it extracts is written to the SAME evidence table, redacted,
    and flows through claims -> filters -> verification like any other
    capture. An open page can add evidence; it can never bypass a gate.

The point of the module is coverage, not privilege: a source nobody
hardcoded (a publisher's page, an author's site, a library catalogue, a
statistics page, a forum the model found itself) is usable when it actually
contributes. The safety policy and the evidence pipeline are what stay fixed.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus, urlparse

# The one verb the prompt documents. Any other name works too (see plan_for).
RESEARCH_ACTION = "research"

CAPABILITY_OPEN_PAGE = "open_page"
CAPABILITY_WEB_SEARCH = "web_search"
CAPABILITY_AMAZON_SEARCH = "amazon_search"
CAPABILITIES: tuple[str, ...] = (
    CAPABILITY_OPEN_PAGE,
    CAPABILITY_WEB_SEARCH,
    CAPABILITY_AMAZON_SEARCH,
)

# Names that make the intent obvious without a `capability` key.
_SEARCH_HINTS: tuple[str, ...] = ("search", "serp", "find", "suggest", "query")
_READ_HINTS: tuple[str, ...] = ("read", "open", "fetch", "page", "url", "visit", "load")

# Sign-in, account, checkout and infrastructure surfaces. An open read is for
# public research material; it must never touch somebody's signed-in session
# or a payment flow. Matched against the hostname (and each parent label).
DENY_HOST_PATTERNS: tuple[str, ...] = (
    "accounts.", "account.", "signin.", "login.", "auth.", "oauth.",
    "checkout.", "pay.", "payments.", "billing.", "cart.",
    "admin.", "console.", "dashboard.", "myaccount.",
    "mail.", "webmail.", "outlook.", "protonmail.",
)
# Infrastructure names that are never public research sources.
DENY_HOSTS: frozenset[str] = frozenset(
    {
        "localhost", "localhost.localdomain", "metadata.google.internal",
        "instance-data", "169.254.169.254",
    }
)


@dataclass(frozen=True)
class OpenPlan:
    """What an open research request actually asks the browser to do."""

    capability: str
    url: str = ""
    query: str = ""
    purpose: str = ""
    department: str = ""

    def describe(self) -> str:
        if self.capability == CAPABILITY_OPEN_PAGE:
            return f"read {self.url[:160]}"
        return f"search {self.query!r}" + (f" ({self.department})" if self.department else "")


class OpenPlanError(ValueError):
    """The request cannot be turned into a safe, useful open action."""


def _text(args: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_amazon_host(host: str) -> bool:
    host = host.lower()
    return any(
        host == domain or host.endswith("." + domain)
        for domain in (
            "amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.es",
            "amazon.it", "amazon.ca", "amazon.com.au", "amazon.co.jp", "amazon.in",
            "amazon.com.br", "amazon.com.mx", "amazon.nl", "amazon.se",
            "amazon.pl", "amazon.com.tr", "amazon.ae", "amazon.sg", "amazon.sa",
        )
    )


def infer_capability(action_name: str, args: dict[str, Any]) -> str:
    """The verb the model used, plus its args, decide the capability.

    Explicit `capability` wins; otherwise an Amazon URL/query is an Amazon
    search, a url is a page read, a query is an open-web search, and the
    action's own name breaks ties.
    """
    explicit = _text(args, "capability", "operation", "kind").lower().replace("-", "_")
    if explicit in CAPABILITIES:
        return explicit
    if explicit in ("read", "fetch", "open", "page", "url"):
        return CAPABILITY_OPEN_PAGE
    if explicit in ("search", "web", "serp"):
        return CAPABILITY_WEB_SEARCH
    url = _text(args, "url", "href", "link", "address")
    query = _text(args, "query", "q", "search", "term", "keywords")
    department = _text(args, "department", "store").lower()
    if url:
        host = (urlparse(url).hostname or "").lower()
        if _is_amazon_host(host) and (department or "search" in (url + action_name).lower()):
            return CAPABILITY_AMAZON_SEARCH
        return CAPABILITY_OPEN_PAGE
    if query:
        if department in ("books", "kindle") or _text(args, "marketplace", "domain"):
            return CAPABILITY_AMAZON_SEARCH
        name = action_name.lower()
        if any(hint in name for hint in _SEARCH_HINTS) or "amazon_search" in name:
            return CAPABILITY_AMAZON_SEARCH if "amazon" in name else CAPABILITY_WEB_SEARCH
        return CAPABILITY_WEB_SEARCH
    name = action_name.lower()
    if any(hint in name for hint in _READ_HINTS):
        raise OpenPlanError(
            f"action {action_name!r} needs a 'url' (the page to read) or a "
            "'query' (the search to run)"
        )
    raise OpenPlanError(
        f"action {action_name!r} is not a known verb and carries no 'url' or "
        "'query'; give it one, or use one of the documented verbs"
    )


def plan_for(action_name: str, args: dict[str, Any] | None = None) -> OpenPlan:
    """Turn a model-authored research request into an executable plan.

    Raises OpenPlanError with an actionable message — never silently does
    something other than what was asked.
    """
    args = dict(args or {})
    capability = infer_capability(action_name, args)
    purpose = _text(args, "purpose", "contributes_to", "why", "reason")
    url = _text(args, "url", "href", "link", "address")
    query = _text(args, "query", "q", "search", "term", "keywords")
    department = _text(args, "department", "store").lower()
    if department not in ("", "all", "books", "kindle"):
        department = ""
    if capability == CAPABILITY_OPEN_PAGE:
        if not url:
            raise OpenPlanError("open_page needs a 'url'")
        ok, reason = open_policy(url)
        if not ok:
            raise OpenPlanError(f"refused to read {url!r}: {reason}")
        return OpenPlan(capability, url=url, purpose=purpose)
    if capability == CAPABILITY_AMAZON_SEARCH:
        if not query:
            raise OpenPlanError("amazon_search needs a 'query'")
        return OpenPlan(capability, query=query, purpose=purpose, department=department)
    if not query:
        raise OpenPlanError("web_search needs a 'query'")
    return OpenPlan(capability, query=query, purpose=purpose)


def _is_private_host(host: str) -> bool:
    if host in DENY_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host.endswith((".local", ".internal", ".localhost", ".home.arpa"))
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    )


def open_policy(url: str) -> tuple[bool, str]:
    """Whether an open research action may read this URL.

    Read-only public material only: http(s), a public host, no embedded
    credentials, no account/payment/console surface, no local network.
    """
    raw = (url or "").strip()
    if not raw:
        return False, "empty url"
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        return False, f"unparseable url ({exc})"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"scheme {scheme or '(none)'} is not readable (http/https only)"
    if parsed.username or parsed.password:
        return False, "url embeds credentials"
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "url has no host"
    if _is_private_host(host):
        return False, "host is local, private or link-local"
    candidate = host + "."
    if any(pattern in candidate for pattern in DENY_HOST_PATTERNS):
        return False, "host is a sign-in, account, checkout or console surface"
    return True, ""


def web_search_url(query: str) -> str:
    """A plain, JS-light results page for an open-web search."""
    return "https://html.duckduckgo.com/html/?q=" + quote_plus(query)


#: Extract the readable content of any public page. Deliberately passive:
#: no clicks, no typing, no model-supplied JavaScript — just what a reader
#: would see (title, description, headings, prose, links, tables, numbers).
PAGE_EXTRACT_JS = r"""async (maxChars) => {
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const meta = (name) => {
    const el = document.querySelector(
      `meta[name="${name}"], meta[property="${name}"], meta[property="og:${name}"]`
    );
    return el ? clean(el.getAttribute('content')) : '';
  };
  const body = clean(document.body ? document.body.innerText : '');
  const links = [];
  const seen = new Set();
  document.querySelectorAll('a[href]').forEach((a) => {
    const text = clean(a.textContent).slice(0, 160);
    const href = a.href || '';
    if (!text || !href || seen.has(href)) return;
    seen.add(href);
    links.push({text, href: href.slice(0, 500)});
  });
  const tables = [];
  document.querySelectorAll('table').forEach((t) => {
    if (tables.length >= 8) return;
    const rows = [];
    t.querySelectorAll('tr').forEach((tr) => {
      if (rows.length >= 25) return;
      const cells = [];
      tr.querySelectorAll('th, td').forEach((c) => {
        if (cells.length >= 12) return;
        cells.push(clean(c.textContent).slice(0, 160));
      });
      if (cells.length) rows.push(cells);
    });
    if (rows.length) tables.push(rows);
  });
  const numbers = (body.match(/\b\d[\d,.]*\b/g) || []).slice(0, 120);
  return {
    title: clean(document.title).slice(0, 300),
    description: (meta('description') || meta('og:description')).slice(0, 600),
    headings: Array.from(document.querySelectorAll('h1, h2, h3'))
      .slice(0, 60).map((h) => clean(h.textContent).slice(0, 200)).filter(Boolean),
    text: body.slice(0, Math.max(500, Number(maxChars) || 12000)),
    links: links.slice(0, 150),
    tables,
    numbers,
  };
}"""

#: Read an open-web results page (DuckDuckGo HTML): title + url + snippet.
SERP_EXTRACT_JS = r"""() => {
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  const seen = new Set();
  document.querySelectorAll('.result__body, .web-result, .result').forEach((node) => {
    const a = node.querySelector('a.result__a, h2 a, a[href]');
    if (!a) return;
    const title = clean(a.textContent);
    const href = a.href || '';
    if (!title || !href || seen.has(href)) return;
    seen.add(href);
    const snippet = node.querySelector('.result__snippet, .result__snippet a');
    out.push({
      title: title.slice(0, 240),
      url: href.slice(0, 600),
      snippet: clean(snippet ? snippet.textContent : '').slice(0, 500),
    });
  });
  return out.slice(0, 25);
}"""

#: Prompt block: the whitelists are a floor. Shared by every phase, so the
#: model always knows it may ask for something nobody hardcoded.
OPEN_RESEARCH_INSTRUCTION = (
    "The action lists in this contract are a BASELINE of what the orchestrator "
    "already knows how to run well — never a ceiling on what you may do. When "
    "your own reasoning needs a source, query or operation the list does not "
    "name, ask for it: {\"action\": \"research\", \"purpose\": \"<what it "
    "contributes and why now>\", \"args\": {\"url\": \"https://…\"}} reads any "
    "public page (title, description, headings, text, links, tables, numbers), "
    "{\"args\": {\"query\": \"…\"}} searches the open web, and an Amazon url or "
    "a query with \"department\": \"books\"|\"kindle\" searches the "
    "marketplace. Any verb you invent that carries a url or a query is routed "
    "the same way. Anything outside this phase's usual list is accepted when "
    "it carries a one-line 'purpose'; the result lands in the evidence table "
    "like any other capture, so an open source can add evidence but never "
    "bypass a filter, gate or verification. The policy that stays fixed: "
    "read-only public material (no sign-in, account, checkout or console "
    "surfaces; no local network), no invented figures, and every claim still "
    "needs captured evidence ids."
)
