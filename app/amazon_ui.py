"""Human navigation on Amazon: search box, clicks, typing, scrolling.

Once the research browser is inside a marketplace, the model must not jump
to Amazon URLs. This module drives Amazon the way a person does:

- type into the real search box (per-character, natural delay),
- wait for Amazon's suggestions AND the AMZ Suggestion Expander's expanded
  columns (Keywords Before / Keywords After / Keywords Between) to finish
  loading,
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
# Reads both Amazon's native suggestion flyout and the AMZ Suggestion
# Expander's own columns: #suggestions holds Amazon's rows and #ase-col1 holds
# the extension's Keywords Before / Keywords After / Keywords Between / Other
# sections. Nothing is hidden from the model: both surfaces are handed over,
# and the extension's section headings are kept as structure.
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
  const add = (out, seen, raw, max = 200) => {
    const t = norm(raw);
    if (t.length < 2 || t.length > max || seen.has(t)) return;
    seen.add(t);
    out.push(t);
  };
  // Clone and strip the extension's injected stat/star widgets so a keyword
  // row reads as its keyword, never as a stray "?" or volume badge.
  const cleanRow = (el) => {
    try {
      const clone = el.cloneNode(true);
      clone.querySelectorAll(
        '.ase-stats, .ase-search-vol, .ase-save, .ase-trend'
      ).forEach((x) => x.remove());
      return norm(clone.innerText || clone.textContent || '');
    } catch (e) {
      return norm(el.innerText || el.textContent || '');
    }
  };
  const isAseRow = (el) => {
    try {
      return !!(el.closest && el.closest('#ase-col1'));
    } catch (e) { return false; }
  };

  // --- Amazon's own suggestions (inside #suggestions once the extension wraps
  // the flyout, otherwise the native flyout itself) ---
  const native = [];
  const nseen = new Set();
  let nativeRows = [];
  const nativeRowSel = '.s-suggestion, .s-suggestion-container, [role="option"]';
  for (const sel of ['#suggestions', '#nav-flyout-searchAjax']) {
    let root = null;
    try { root = document.querySelector(sel); } catch (e) {}
    if (!root || !visible(root)) continue;
    let rows = [];
    try { rows = Array.from(root.querySelectorAll(nativeRowSel)); } catch (e) {}
    for (const el of rows) {
      if (isAseRow(el) || !visible(el)) continue;
      if (nativeRows.indexOf(el) < 0) nativeRows.push(el);
    }
    if (nativeRows.length) break;
  }
  if (!nativeRows.length) {
    for (const sel of [
      '#sac-autocomplete-list', '#nav-flyout-search',
      '.sac-autocomplete-results', '[role="listbox"]',
    ]) {
      let roots = [];
      try { roots = Array.from(document.querySelectorAll(sel)); } catch (e) {}
      for (const root of roots) {
        if (!visible(root)) continue;
        let rows = [];
        try {
          rows = Array.from(root.querySelectorAll(
            'a, li, [role="option"], .s-suggestion, .s-suggestion-container, ' +
            'div[role="option"]'
          ));
        } catch (e) {}
        for (const el of rows) {
          if (isAseRow(el) || !visible(el)) continue;
          if (nativeRows.indexOf(el) < 0) nativeRows.push(el);
        }
        if (!rows.length && visible(root)) {
          add(native, nseen, cleanRow(root), 220);
        }
      }
    }
  }
  for (const el of nativeRows) {
    let text = '';
    try { text = el.getAttribute('aria-label') || ''; } catch (e) {}
    if (!text) text = cleanRow(el);
    add(native, nseen, text, 220);
  }
  let nativeText = '';
  for (const sel of ['#suggestions', '#nav-flyout-searchAjax']) {
    let el = null;
    try { el = document.querySelector(sel); } catch (e) {}
    if (el && visible(el)) {
      nativeText = norm(el.innerText || el.textContent || '').slice(0, 12000);
      break;
    }
  }

  // --- AMZ Suggestion Expander ---
  // #aseFloatingTooltip / #aseWaitMessage are injected as soon as the content
  // script runs; #ase-col1 appears only after the expanded results render.
  let extensionLoaded = false;
  for (const sel of [
    '#aseFloatingTooltip', '#aseWaitMessage', '#ase-col1', '#aseBanner',
  ]) {
    try { if (document.querySelector(sel)) { extensionLoaded = true; break; } } catch (e) {}
  }
  let panel = null;
  try { panel = document.querySelector('#ase-col1'); } catch (e) {}
  const panelPresent = !!(panel && visible(panel));
  const sections = [];
  const expanderKeywords = [];
  const ekseen = new Set();
  let expanderText = '';
  if (panel) {
    expanderText = norm(panel.innerText || panel.textContent || '').slice(0, 24000);
    let children = [];
    try { children = Array.from(panel.children || []); } catch (e) {}
    let current = null;
    for (const child of children) {
      const classes = String(child.className || '');
      const isKeyword = child.classList && child.classList.contains('ase-suggestion');
      const isHeading = child.classList && child.classList.contains('s-suggestion');
      if (isKeyword) {
        let kw = '';
        try { kw = norm(child.getAttribute('data-keyword') || ''); } catch (e) {}
        if (!kw) kw = cleanRow(child);
        if (!kw) continue;
        if (!current) {
          current = { heading: '', keywords: [] };
          sections.push(current);
        }
        if (current.keywords.indexOf(kw) < 0) current.keywords.push(kw);
        if (!ekseen.has(kw)) {
          ekseen.add(kw);
          expanderKeywords.push(kw);
        }
      } else if (isHeading) {
        const heading = cleanRow(child);
        if (!heading) continue;
        if (current && !current.keywords.length && !current.heading) {
          current.heading = heading;
        } else {
          current = { heading: heading, keywords: [] };
          sections.push(current);
        }
      } else if (classes) {
        // "Col1" is the extension's placeholder before it fills the column.
        continue;
      }
    }
  }
  const expanderLines = [];
  const lseen = new Set();
  for (const sec of sections) {
    if (sec.heading) add(expanderLines, lseen, sec.heading, 120);
    for (const kw of sec.keywords) add(expanderLines, lseen, kw, 240);
  }
  return {
    url: location.href,
    native: native.slice(0, 120),
    native_text: nativeText,
    extension_loaded: extensionLoaded,
    expander_loaded: extensionLoaded && panelPresent,
    expander_panel: panelPresent,
    expander_text: expanderText,
    expander_lines: expanderLines.slice(0, 500),
    expander_keywords: expanderKeywords.slice(0, 500),
    expander_sections: sections.slice(0, 12),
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
    direct-open test path. Every real browser page has locator, evaluate and a
    keyboard object with type/press (``keyboard`` is a property, not a method).
    """
    if not callable(getattr(page, "locator", None)):
        return False
    if not callable(getattr(page, "evaluate", None)):
        return False
    keyboard = getattr(page, "keyboard", None)
    return (
        keyboard is not None
        and callable(getattr(keyboard, "type", None))
        and callable(getattr(keyboard, "press", None))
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
        exp_keywords = [
            str(x) for x in (snap.get("expander_keywords") or []) if str(x).strip()
        ]
        exp_sections = snap.get("expander_sections") or []
        section_sig = tuple(
            (
                str(sec.get("heading") or ""),
                tuple(str(k) for k in (sec.get("keywords") or [])),
            )
            for sec in exp_sections
            if isinstance(sec, dict)
        )
        exp_text = str(snap.get("expander_text") or "").strip()
        ext_loaded = bool(snap.get("extension_loaded"))
        panel_ready = bool(snap.get("expander_panel"))
        loaded = bool(snap.get("expander_loaded"))
        sig = (
            tuple(native), tuple(exp_keywords), section_sig,
            exp_text[:400], ext_loaded, loaded, panel_ready,
        )
        now = loop.time()
        has_terms = bool(native or exp_keywords or exp_text)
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
            if require_expander and not ext_loaded:
                raise AmazonUIError(
                    "the AMZ Suggestion Expander did not load on the search "
                    f"box within {timeout_seconds:g}s — no screenshot was taken"
                )
            if require_expander and ext_loaded and not loaded:
                raise AmazonUIError(
                    "the AMZ Suggestion Expander loaded but did not expand "
                    f"Amazon's suggestions within {timeout_seconds:g}s — "
                    "no screenshot was taken"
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
