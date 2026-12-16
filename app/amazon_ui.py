"""Human navigation on Amazon: search box, clicks, typing, scrolling.

Once the research browser is inside a marketplace, the model must not jump
to Amazon URLs. This module drives Amazon the way a person does:

- type into the real search box (per-character, natural delay),
- wait for Amazon's suggestions AND the Shopperwords suggestion expander's
  shadow-root panel to finish loading,
- click real result / category / product links that are on the page,
- submit searches with Enter or the search button,
- only the initial entry (or a deliberate move to another marketplace domain)
  is a direct navigation.

It never invents a URL for Amazon. If a link is not on the page, the caller
gets a precise error and the model must click or type its own way there.
"""
from __future__ import annotations

import asyncio
import random
from typing import Any
from urllib.parse import urlparse

from app import model_browser
from app.marketplace import Marketplace

SEARCH_INPUT_SELECTORS: tuple[str, ...] = (
    "#twotabsearchtextbox",
    "input[name='field-keywords']:not([type='hidden'])",
    "#nav-search input[type='text']",
    "input[type='search']",
)
SEARCH_BUTTON_SELECTORS: tuple[str, ...] = (
    "#nav-search-submit-button",
    "#nav-search-bar-form button[type='submit']",
    "#nav-search-bar-form input[type='submit']",
)
LOGO_SELECTORS: tuple[str, ...] = (
    "#nav-logo-sprites",
    "#nav-logo",
    "a[aria-label*='Amazon']",
)
DEPARTMENT_OPTION_VALUES: dict[str, str] = {
    "all": "search-alias=aps",
    "books": "search-alias=stripbooks",
    "kindle": "search-alias=digital-text",
}


class AmazonUIError(Exception):
    """The requested human interaction could not be done on this page."""


# --------------------------------------------------------------------- DOM JS
# Reads both Amazon's native suggestion flyout and Shopperwords' shadow-root
# panel. The extension hides the native flyout and renders its own panel, so
# both surfaces are read and handed over (nothing is hidden from the model).
_SUGGESTION_SNAPSHOT_JS = r"""() => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    try {
      if (!el || !el.getClientRects || !el.getClientRects().length) return false;
      const st = window.getComputedStyle(el);
      return !!(st && st.display !== 'none' && st.visibility !== 'hidden' &&
                Number(st.opacity || 1) >= 0.1);
    } catch (e) { return false; }
  };
  const add = (out, seen, raw, max = 180) => {
    const t = norm(raw);
    if (t.length < 2 || t.length > max || seen.has(t)) return;
    seen.add(t);
    out.push(t);
  };

  // --- Amazon's own suggestion flyout ---
  const native = [];
  const nseen = new Set();
  const nativeRootSel = [
    '#nav-flyout-searchAjax', '#sac-autocomplete-list', '#nav-flyout-search',
    '.sac-autocomplete-results', '[role="listbox"]',
  ];
  for (const sel of nativeRootSel) {
    let roots = [];
    try { roots = Array.from(document.querySelectorAll(sel)); } catch (e) {}
    for (const root of roots) {
      if (!visible(root)) continue;
      let rows = [];
      try {
        rows = Array.from(root.querySelectorAll(
          'a, li, [role="option"], .s-suggestion, .s-suggestion-container, ' +
          '[data-keyword], div[role="option"]'
        ));
      } catch (e) {}
      for (const el of rows) {
        if (!visible(el)) continue;
        add(native, nseen, el.innerText || el.textContent || '', 200);
      }
      if (!rows.length) add(native, nseen, root.innerText || root.textContent || '', 200);
    }
  }
  let nativeText = '';
  for (const sel of nativeRootSel) {
    let el = null;
    try { el = document.querySelector(sel); } catch (e) {}
    if (el && visible(el)) {
      nativeText = norm(el.innerText || el.textContent || '').slice(0, 12000);
      break;
    }
  }

  // --- Shopperwords suggestion expander (open shadow root) ---
  const host = document.querySelector('#shopperwords-root');
  let expanderLoaded = false;
  let expanderText = '';
  const expanderLines = [];
  const eseen = new Set();
  if (host && host.shadowRoot) {
    const sr = host.shadowRoot;
    const full = norm((sr.textContent || '')).slice(0, 20000);
    if (full.length > 0) {
      expanderLoaded = true;
      expanderText = full;
    }
    const rowSel = [
      'button', 'a', 'li', '[role="option"]', '[role="tab"]',
      '[role="button"]', '[role="row"]', '[data-testid]',
      '[class*="cursor-pointer"]', '[class*="suggestion"]',
    ].join(',');
    try {
      for (const el of Array.from(sr.querySelectorAll(rowSel))) {
        if (!visible(el)) continue;
        add(expanderLines, eseen, el.innerText || el.textContent || '', 180);
      }
    } catch (e) {}
    // Leaf text nodes: terms are often plain spans inside the panel.
    try {
      for (const el of Array.from(sr.querySelectorAll('span, p, div'))) {
        if (el.children && el.children.length) continue;
        if (!visible(el)) continue;
        add(expanderLines, eseen, el.innerText || el.textContent || '', 140);
      }
    } catch (e) {}
  }
  return {
    url: location.href,
    native: native.slice(0, 80),
    native_text: nativeText,
    expander_loaded: expanderLoaded,
    expander_text: expanderText,
    expander_lines: expanderLines.slice(0, 160),
  };
}"""

# Marks the first visible link matching a path / ASIN / text so the caller
# can click it with the same human-pointer helper as any other click.
_FIND_LINK_JS = r"""([mode, needle, hints]) => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    try {
      if (!el || !el.getClientRects || !el.getClientRects().length) return false;
      const st = window.getComputedStyle(el);
      return !!(st && st.display !== 'none' && st.visibility !== 'hidden' &&
                Number(st.opacity || 1) >= 0.1);
    } catch (e) { return false; }
  };
  try {
    document.querySelectorAll('[data-resur-ui-click]')
      .forEach((e) => e.removeAttribute('data-resur-ui-click'));
  } catch (e) {}
  const links = Array.from(document.querySelectorAll('a[href]')).filter(visible);
  let pick = null;
  if (mode === 'href') {
    const n = String(needle || '');
    pick = links.find((a) => (a.getAttribute('href') || '').includes(n));
  } else if (mode === 'asin') {
    const n = String(needle || '');
    const needles = ['/dp/' + n, '/gp/product/' + n, 'asin=' + n];
    pick = links.find((a) => {
      const h = a.getAttribute('href') || '';
      return needles.some((x) => h.includes(x));
    });
  } else if (mode === 'text') {
    const hs = (hints || []).map((h) => String(h || '').toLowerCase());
    pick = links.find((a) => {
      const t = norm(a.innerText || a.textContent || '').toLowerCase();
      return t && hs.some((h) => t === h || t.includes(h));
    });
  }
  if (!pick) return {found: false};
  try {
    pick.scrollIntoView({block: 'center', behavior: 'instant'});
  } catch (e) {}
  pick.setAttribute('data-resur-ui-click', '1');
  return {
    found: true,
    href: pick.getAttribute('href') || '',
    text: norm(pick.innerText || pick.textContent || '').slice(0, 160),
  };
}"""


# ------------------------------------------------------------------- helpers
def page_url(page: Any) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:
        return ""


def page_supports_ui(page: Any) -> bool:
    """True when this object behaves like a real Playwright page.

    Simple test doubles only implement title()/url; those keep the legacy
    direct-open test path. Every real browser page has locator, keyboard and
    evaluate, and always takes the human path.
    """
    return all(
        callable(getattr(page, name, None))
        for name in ("locator", "keyboard", "evaluate")
    )


def is_marketplace_url(url: str, marketplace: Marketplace) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    d = (marketplace.domain or "").lower()
    return bool(host and d and (host == d or host.endswith("." + d)))


def amazon_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


async def _sleep_pause(lo_ms: float, hi_ms: float) -> None:
    if not model_browser.natural_pace():
        return
    await asyncio.sleep(random.uniform(lo_ms, hi_ms) / 1000.0)


async def _first_locator(page: Any, selectors: tuple[str, ...]) -> tuple[str, Any] | tuple[None, None]:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            count = await loc.count()
        except Exception:
            continue
        if count:
            try:
                if hasattr(loc, "is_visible") and not await loc.is_visible():
                    continue
            except Exception:
                pass
            return sel, loc
    return None, None


async def search_box_present(page: Any) -> bool:
    sel, _ = await _first_locator(page, SEARCH_INPUT_SELECTORS)
    return sel is not None


async def _wait_after_navigation(page: Any, timeout_ms: int = 45000) -> None:
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass
    await _sleep_pause(500, 1100)


async def _clear_and_type(page: Any, locator: Any, selector: str, text: str, *, config: Any = None) -> None:
    # Click with a real pointer path first, then clear and type per character.
    await model_browser.click(page, selector)
    await _sleep_pause(120, 300)
    try:
        await page.keyboard.press("Control+A")
        await _sleep_pause(40, 100)
        await page.keyboard.press("Backspace")
    except Exception:
        try:
            await locator.fill("")
        except Exception:
            pass
    await _sleep_pause(100, 260)
    lo = int(getattr(config, "browser_type_delay_min_ms", 55) or 55)
    hi = int(getattr(config, "browser_type_delay_max_ms", 140) or 140)
    delay = random.randint(min(lo, hi), max(lo, hi)) if model_browser.natural_pace() else 0
    try:
        await page.keyboard.type(str(text), delay=delay)
    except Exception:
        # A fake page without keyboard typing still gets the text through the
        # field; real Playwright pages always take keyboard.type above.
        await locator.fill(str(text))
    await _sleep_pause(180, 480)


async def type_search_query(
    page: Any,
    query: str,
    *,
    config: Any = None,
    submit: bool = False,
    department: str = "all",
) -> None:
    """Type a query into Amazon's real search box (no URL involved)."""
    if not page_supports_ui(page):
        raise AmazonUIError("this page cannot be driven by the search box")
    sel, loc = await _first_locator(page, SEARCH_INPUT_SELECTORS)
    if not sel or loc is None:
        raise AmazonUIError(
            "Amazon's search box is not on this page. Open the marketplace home "
            "and type there; do not open a search URL."
        )
    if submit and department in DEPARTMENT_OPTION_VALUES and department != "all":
        try:
            dd = page.locator("#searchDropdownBox").first
            if await dd.count():
                value = str(
                    await dd.get_attribute("value") or ""
                ) if hasattr(dd, "get_attribute") else ""
                # The dropdown's own current value is not the target; choose
                # by Amazon's canonical search-alias option when possible.
                try:
                    await dd.select_option(DEPARTMENT_OPTION_VALUES[department], timeout=4000)
                except Exception:
                    label = {"books": "Books", "kindle": "Kindle Store"}.get(department, "")
                    if label:
                        try:
                            await dd.select_option(label=label, timeout=4000)
                        except Exception:
                            pass
                await _sleep_pause(180, 420)
        except Exception:
            pass
    await _clear_and_type(page, loc, sel, query, config=config)
    if submit:
        await _sleep_pause(180, 450)
        await page.keyboard.press("Enter")
        await _wait_after_navigation(page)
        # Results may render after the document load event; give the page a
        # moment and wait for the result info bar when it appears.
        try:
            await page.wait_for_selector(
                "[data-component-type='s-result-item'], div.s-main-slot, #s-result-info-bar",
                timeout=15000,
            )
        except Exception:
            pass
        await _sleep_pause(350, 800)


async def wait_for_suggestions(
    page: Any,
    *,
    timeout_seconds: float = 25.0,
    quiet_seconds: float = 1.5,
    require_expander: bool = True,
) -> dict[str, Any]:
    """Wait until suggestions AND the expander panel are loaded and stable."""
    if not page_supports_ui(page):
        raise AmazonUIError("this page has no DOM to read suggestions from")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1.0, float(timeout_seconds))
    last_sig: tuple[Any, ...] | None = None
    stable_since: float | None = None
    snap: dict[str, Any] = {}
    while True:
        try:
            raw = await page.evaluate(_SUGGESTION_SNAPSHOT_JS)
        except Exception as exc:
            raise AmazonUIError(f"could not read Amazon suggestions: {exc}") from exc
        snap = raw if isinstance(raw, dict) else {}
        native = [str(x) for x in (snap.get("native") or []) if str(x).strip()]
        exp_lines = [str(x) for x in (snap.get("expander_lines") or []) if str(x).strip()]
        exp_text = str(snap.get("expander_text") or "").strip()
        loaded = bool(snap.get("expander_loaded"))
        sig = (tuple(native), tuple(exp_lines), exp_text[:400], loaded)
        now = loop.time()
        has_terms = bool(native or exp_lines or exp_text)
        expander_ready = loaded or not require_expander
        if expander_ready and has_terms:
            if sig == last_sig:
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= quiet_seconds:
                    return snap
            else:
                last_sig = sig
                stable_since = now
        else:
            last_sig = sig
            stable_since = None
        if now >= deadline:
            if require_expander and not loaded:
                raise AmazonUIError(
                    "the Amazon suggestion expander did not load on the search "
                    f"box within {timeout_seconds:g}s — no screenshot was taken"
                )
            if not has_terms:
                raise AmazonUIError(
                    "no autocomplete suggestions appeared within "
                    f"{timeout_seconds:g}s — the search box may not have focused"
                )
            return snap
        await asyncio.sleep(0.35 if model_browser.natural_pace() else 0.05)


async def ensure_market_page(page: Any, browser: Any, marketplace: Marketplace) -> None:
    """Enter the marketplace home only when the page is not already in it."""
    if is_marketplace_url(page_url(page), marketplace):
        return
    await browser.navigate(page, f"{marketplace.base_url}/")
    await _wait_after_navigation(page)


async def click_marked(page: Any) -> bool:
    """Click the link marked by _FIND_LINK_JS with the human pointer helper."""
    try:
        count = await page.locator("[data-resur-ui-click='1']").count()
    except Exception:
        return False
    if not count:
        return False
    await model_browser.click(page, "[data-resur-ui-click='1']")
    await _wait_after_navigation(page)
    try:
        await page.evaluate(
            "() => document.querySelectorAll('[data-resur-ui-click]')"
            ".forEach((e) => e.removeAttribute('data-resur-ui-click'))"
        )
    except Exception:
        pass
    return True


async def _find_and_click(page: Any, mode: str, needle: str, hints: list[str] | None = None) -> bool:
    if not page_supports_ui(page):
        return False
    try:
        res = await page.evaluate(_FIND_LINK_JS, [mode, str(needle or ""), hints or []])
    except Exception:
        return False
    if not isinstance(res, dict) or not res.get("found"):
        return False
    return await click_marked(page)


async def click_logo_home(page: Any) -> bool:
    if not page_supports_ui(page):
        return False
    sel, _ = await _first_locator(page, LOGO_SELECTORS)
    if not sel:
        return False
    try:
        await model_browser.click(page, sel)
        await _wait_after_navigation(page)
        return True
    except Exception:
        return False


async def open_link_via_ui(
    page: Any,
    *,
    path: str = "",
    asin: str = "",
    hints: list[str] | None = None,
) -> bool:
    """Click a link on the current page; retry from home once if needed."""
    if page_supports_ui(page):
        if asin and await _find_and_click(page, "asin", asin):
            return True
        if path and await _find_and_click(page, "href", path):
            return True
        if hints and await _find_and_click(page, "text", "", hints):
            return True
        # Not on this page: return to home by clicking Amazon's logo, then try.
        await click_logo_home(page)
        if asin and await _find_and_click(page, "asin", asin):
            return True
        if path and await _find_and_click(page, "href", path):
            return True
        if hints and await _find_and_click(page, "text", "", hints):
            return True
    return False


async def open_asin_via_ui(page: Any, asin: str, *, config: Any = None) -> bool:
    """Open a product by its ASIN using only search typing and clicks."""
    if not page_supports_ui(page):
        return False
    current = page_url(page)
    if asin and asin.lower() in current.lower() and (
        "/dp/" in current or "/gp/product/" in current
    ):
        return True
    if await _find_and_click(page, "asin", asin):
        return True
    await type_search_query(page, asin, config=config, submit=True)
    current = page_url(page)
    if asin and asin.lower() in current.lower() and (
        "/dp/" in current or "/gp/product/" in current
    ):
        return True
    if await _find_and_click(page, "asin", asin):
        return True
    return False


async def click_see_all_reviews(page: Any, asin: str) -> bool:
    """Open the all-reviews page by clicking a link, never by a URL."""
    hints = ["see all reviews", "all reviews", "customer reviews", "reviews"]
    # Prefer the ASIN's own all-reviews link when present.
    if await _find_and_click(page, "href", f"/product-reviews/{asin}"):
        return True
    if await _find_and_click(page, "href", f"/gp/customer-reviews/{asin}"):
        return True
    if await _find_and_click(page, "text", "", hints):
        return True
    # The product page's "See all reviews" / rating summary is also an anchor
    # to the reviews section; any visible link whose href carries the ASIN
    # and 'review' is acceptable.
    if await _find_and_click(page, "href", f"review={asin}"):
        return True
    return False


async def click_search_result(page: Any, asin: str) -> bool:
    return await _find_and_click(page, "asin", asin)


_RESULT_ASINS_JS = r"""(limit) => {
  const visible = (el) => {
    try {
      if (!el || !el.getClientRects || !el.getClientRects().length) return false;
      const st = window.getComputedStyle(el);
      return !!(st && st.display !== 'none' && st.visibility !== 'hidden' &&
                Number(st.opacity || 1) >= 0.1);
    } catch (e) { return false; }
  };
  const out = [];
  const seen = new Set();
  const rows = Array.from(document.querySelectorAll(
    '[data-component-type="s-search-result"][data-asin], ' +
    'div[data-asin] a[href*="/dp/"]'
  ));
  for (const el of rows) {
    let asin = String(el.getAttribute('data-asin') || '').trim();
    if (!asin) {
      const a = el.matches && el.matches('a[href]') ? el : el.querySelector('a[href*="/dp/"]');
      const h = (a && a.getAttribute('href')) || '';
      const m = h.match(/\/(?:dp|gp\/product)\/([A-Z0-9]{10})/i);
      if (m) asin = m[1].toUpperCase();
    }
    if (!/^[A-Z0-9]{10}$/i.test(asin)) continue;
    asin = asin.toUpperCase();
    if (seen.has(asin)) continue;
    const box = (el.matches && el.matches('a[href]')) ? el : (el.closest('[data-component-type="s-search-result"]') || el);
    if (!visible(box)) continue;
    seen.add(asin);
    out.push(asin);
    if (out.length >= Number(limit || 16)) break;
  }
  return out;
}"""


async def result_asins(page: Any, limit: int = 16) -> list[str]:
    """ASINs of the visible organic results currently on a search page."""
    if not page_supports_ui(page):
        return []
    try:
        raw = await page.evaluate(_RESULT_ASINS_JS, int(limit))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip().upper()
        if s and s not in out:
            out.append(s)
    return out[: max(1, int(limit))]


async def go_back(page: Any) -> bool:
    """Browser Back to the previous page, at natural pace."""
    if not page_supports_ui(page):
        return False
    try:
        await page.go_back(wait_until="domcontentloaded", timeout=45000)
    except Exception:
        try:
            await page.go_back()
        except Exception:
            return False
    await _wait_after_navigation(page)
    return True
