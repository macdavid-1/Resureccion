"""Camoufox persistent browser manager.

Operates ONE real, persistent browser for the whole app (the 2-core/16GB
environment cannot afford a browser per action). The engine is Camoufox — the
anti-detect Firefox fork — and nothing else: no Chromium launch path and no
engine fallback exists. Camoufox is chosen because fingerprint consistency
(canvas/audio/fonts/WebGL/UA) is enforced natively by the browser binary, so
the research identity never depends on JS patches that anti-bot stacks see
through. The browser:

- uses a persistent user-data dir (`browser_profiles/kdspy`) so cookies,
  localStorage, and extension state survive restarts — this is how the
  owner's Amazon/KDSpy authentication is reused across research runs,
- loads the KDSpy *Firefox add-on* natively via Camoufox's ``addons`` launch
  option (installed one-tap from Mozilla Add-ons or by XPI upload),
- is launched lazily on first use and shut down after an idle period,
- tracks crashes and restarts itself cleanly.

Launch options live in app/camoufox_engine.py; this module owns the lifecycle.

This module is the ONLY place that touches playwright APIs. Credentials,
cookies, and storage state never leave here except into the profile dir.

The playwright import is deferred so the app (and tests) run on machines
without playwright installed — every public API raises `BrowserManagerError`
with a clear message in that case, and the rest of Resurrección works.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from app import amazon_location, camoufox_engine, model_browser, privacy
from app.browser_store import BrowserEvidenceStore
from app.config import Config
from app.kdspy import KDSpyManager
from app.marketplace import Marketplace, marketplace_from_url
from app.proxy_spec import (
    is_proxy_nav_error,
    probe_proxy,
)
from app.redact import scrub_url

try:  # pragma: no cover - import guard
    from playwright.async_api import (
        BrowserContext,
        Page,
    )
    from playwright.async_api import (
        Error as PlaywrightError,
    )
    from playwright.async_api import (
        TimeoutError as PlaywrightTimeoutError,
    )
    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover
    PLAYWRIGHT_AVAILABLE = False
    BrowserContext = Any  # type: ignore[misc,assignment]
    Page = Any  # type: ignore[misc,assignment]
    PlaywrightError = Exception  # type: ignore[misc,assignment]
    PlaywrightTimeoutError = Exception  # type: ignore[misc,assignment]


class BrowserManagerError(Exception):
    pass


# Amazon renders interstitial overlays on top of the page — the shipping-
# country tooltip ("We're showing you items that ship to Nigeria…"),
# delivery popovers and saved-list toasts. They hide the
# "1-16 of over N results" line the research needs as competition evidence
# and they swallow clicks aimed at the page underneath, so every research
# navigation dismisses them automatically before anything is captured.
#
# WHY the old click selector missed them: Amazon renders EVERY button as
#   <span class="a-button"><span class="a-button-inner">
#     <input class="a-button-input" type="submit">        ← no value, no label
#     <span class="a-button-text" aria-hidden="true">Dismiss</span>
#   </span></span>
# The input carries no text at all, and the span that DOES say "Dismiss" was
# not in the query — so nothing was ever clicked, and the tooltip sat over the
# result total in every screenshot. The scan now runs over the label-bearing
# nodes and clicks the surrounding `.a-button`, and it is gated on the
# shipping tooltip text: scanning every button on an Amazon page (thousands,
# each `innerText` forcing layout) cost whole seconds per navigation.
#
# ONLY refusal labels are ever clicked ("Dismiss", "No thanks", …): clicking
# something like "Change Address" or "Accept" would alter the owner's
# session state, which research must never do.
_OVERLAY_CONTAINERS = (
    '.a-popover, [role="dialog"], .a-modal, .a-modal-scroller, '
    '.a-notification-container, #sp-cc-banner, .glow-ingress, '
    '#nav-global-location-slot, [data-a-popover], '
    # The shipping-country prompt is a "glow toaster", not a popover, and its
    # own ids are generated per render. These are only a cheap first guess;
    # matching the notice's WORDS (see `overlayRoots`) is what guarantees it
    # is found — the container list alone silently missed it in production.
    '#glow-toaster-slot, [id^="glow-toaster"], [class*="glow-toaster"]'
)
# The interstitial's own words. Text-matching the container (not a fixed id)
# means a markup change still gets caught; a normal delivery block never says
# this, so ordinary page text is never touched.
_SHIPPING_TEXT_JS = (
    # `\s+` because the notice wraps across lines in Amazon's own markup
    # ("…items that ship\n to a different country…").
    "const SHIP = /showing you items that ship\\s+to|change your delivery address/i;"
)

# Shared discovery for every pass below. The prompt is found by its WORDS as
# well as by container, because Amazon renders this notice as a "glow toaster"
# whose ids are generated per render: the container list alone missed it, so
# the tooltip sat over the printed "1-16 of over 958 results" line and the
# model read the total as 4.
_OVERLAY_HELPERS_JS = r"""
const OVERLAY_KNOWN = CONTAINERS_SEL;
const BTN = 'button, [role="button"], a.a-button-link, input[type="button"], ' +
            'input[type="submit"], span.a-button-text, [data-action="a-popover-close"]';
const REFUSALS = new Set(['dismiss', 'no thanks', 'no, thanks', 'not now', 'skip', 'close']);
SHIPPING_TEXT
const SHIP_STRONG = /showing you items that ship\s+to/i;
const onorm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const olabel = (el) => {
  let t = onorm(el.innerText || el.textContent || el.value);
  if (!t && el.getAttribute) {
    const ref = el.getAttribute('aria-labelledby');
    if (ref) { const n = document.getElementById(ref); if (n) t = onorm(n.textContent); }
  }
  if (!t && el.getAttribute) t = onorm(el.getAttribute('aria-label'));
  return t;
};
const ovisible = (el) => {
  try {
    if (!el.getClientRects || !el.getClientRects().length) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
    return Number(st.opacity || 1) >= 0.15;
  } catch (e) { return false; }
};
const oskipped = (el) => {
  try {
    return !!(el.getAttribute('data-resur-hidden') ||
              el.getAttribute('data-resur-dismissed'));
  } catch (e) { return false; }
};
const oshaped = (el) => {
  try {
    const st = window.getComputedStyle(el);
    const sig = String(el.id || '') + ' ' + String(el.className || '');
    return st.position === 'fixed' || st.position === 'absolute' ||
           /popover|modal|tooltip|toaster|notification/i.test(sig);
  } catch (e) { return false; }
};
// The refusal control inside a box, plus what to click: Amazon's
// `.a-button-input` carries no text at all, so the surrounding `.a-button` is
// the element that has to be clicked.
const orefusal = (el) => {
  let nodes = [];
  try { nodes = el.querySelectorAll(BTN); } catch (e) { return null; }
  for (const b of nodes) {
    const label = olabel(b);
    if (!REFUSALS.has(label)) continue;
    const target = (b.closest && b.closest('.a-button')) || b;
    if (!ovisible(target)) continue;
    return { target: target, label: label };
  }
  return null;
};
// What to hide when a click is ignored: the notice plus the positioned /
// popover-shaped box it is drawn inside.
const ohideTargets = (el) => {
  const out = [el];
  let up = el.parentElement;
  for (let i = 0; up && i < 4; i++, up = up.parentElement) {
    const tag = String(up.tagName || '').toUpperCase();
    if (tag === 'BODY' || tag === 'HTML') break;
    if (oshaped(up)) { out.push(up); break; }
  }
  return out;
};
// Every element carrying the notice: known containers first (cheap), then the
// DOM's text nodes, each match climbed back up to the box that holds it.
const overlayRoots = (deep) => {
  const out = [];
  const push = (el) => { if (el && out.indexOf(el) < 0) out.push(el); };
  // Keep only the innermost matches: hiding an outer container would black
  // out the whole page, and its first refusal may be a different control.
  const innermost = (list) =>
    list.filter((el) => !list.some((other) => other !== el && el.contains(other)));
  try {
    for (const el of document.querySelectorAll(OVERLAY_KNOWN)) {
      try {
        if (oskipped(el) || !el.getClientRects().length) continue;
        if (SHIP.test(el.textContent || '')) push(el);
      } catch (e) {}
    }
  } catch (e) {}
  if (out.length || deep === false) return innermost(out);
  let walker = null;
  try {
    walker = document.createTreeWalker(
      document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  } catch (e) { return out; }
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const text = n.nodeValue;
    if (!text || text.length < 8 || !SHIP.test(text)) continue;
    // Only PAINTED text counts. A page's own inline JS/template carries the
    // notice's words too (Amazon's does), and matching that would report an
    // overlay that is nowhere on screen.
    const parent = n.parentElement;
    if (!parent) continue;
    const tag = String(parent.tagName || '').toUpperCase();
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') continue;
    if (!parent.getClientRects().length || !ovisible(parent)) continue;
    let el = parent;
    let pick = null;
    let shaped = null;
    let refused = false;
    for (let i = 0; el && i < 10; i++, el = el.parentElement) {
      if (oskipped(el)) { pick = null; break; }
      if (orefusal(el)) { pick = el; refused = true; break; }
      if (!pick) pick = el;
      if (oshaped(el)) shaped = el;
    }
    if (!refused) {
      // Without a refusal control only the whole notice is trusted: a page's
      // own help text ("...change your delivery address") is never hidden.
      pick = shaped || pick;
      if (!pick || !SHIP_STRONG.test(pick.textContent || '')) continue;
      if (!ovisible(pick)) continue;
    }
    if (pick && !oskipped(pick)) push(pick);
    if (out.length >= 8) break;
  }
  return innermost(out);
};
"""

_OVERLAY_DISMISS_JS = r"""() => {
  OVERLAY_HELPERS
  const clicked = [];
  for (const root of overlayRoots(true)) {
    if (clicked.length >= 4) break;
    const hit = orefusal(root);
    if (!hit) continue;
    // Mark it so a REAL pointer click can follow if the synthetic one is
    // ignored (some handlers only react to trusted events).
    try { hit.target.setAttribute('data-resur-dismiss', hit.label); } catch (e) {}
    try { hit.target.click(); clicked.push(hit.label); } catch (e) {}
  }
  return clicked;
}"""

_OVERLAY_PRESENT_JS = r"""() => {
  OVERLAY_HELPERS
  return overlayRoots(true).length;
}"""

# Last resort so a capture can never be obstructed: hide the overlay itself.
# It is purely informational (it carries no session state), and the guard
# un-hides it the moment its text stops being the shipping notice, so a shared
# Amazon popover element is never left invisible.
_OVERLAY_HIDE_JS = r"""() => {
  OVERLAY_HELPERS
  let hidden = 0;
  try {
    // Restore any overlay that no longer shows the shipping notice: Amazon
    // reuses nodes, and a page must never be left hidden by mistake.
    for (const el of document.querySelectorAll('[data-resur-hidden]')) {
      try {
        if (SHIP.test(el.textContent || '')) continue;
        el.style.removeProperty('display');
        el.removeAttribute('data-resur-hidden');
      } catch (e) {}
    }
  } catch (e) {}
  for (const root of overlayRoots(true)) {
    for (const el of ohideTargets(root)) {
      try {
        if (!el.getClientRects().length) continue;
        el.style.setProperty('display', 'none', 'important');
        el.setAttribute('data-resur-hidden', '1');
        hidden++;
      } catch (e) {}
    }
  }
  return hidden;
}"""

# Amazon's soft bot wall (datacenter/incognito IPs): a small page whose whole
# purpose is "Click the button below to continue shopping". It is not a
# captcha to solve; clicking its own button sets the session cookies and lands
# on the real page. Incognito research meets it often, so every navigation
# passes it by clicking like a person.
_SOFT_WALL_JS = r"""() => {
  const text = ((document.body && document.body.innerText) || '').toLowerCase();
  return text.includes('click the button below to continue shopping') ||
         !!document.querySelector("form[action*='validateCaptcha']");
}"""

# Wait until a navigation has produced either the real marketplace header or the
# "Continue shopping" wall. Checking immediately after domcontentloaded saw an
# empty body and skipped the wall, so later steps ran on the wrong page.
_ENTRY_SETTLE_JS = r"""() => {
  if (document.querySelector('#nav-search, #twotabsearchtextbox, #nav-global-location-popover-link')) return true;
  const text = ((document.body && document.body.innerText) || '').toLowerCase();
  return text.includes('click the button below to continue shopping') ||
         !!document.querySelector("form[action*='validateCaptcha']");
}"""

# Installed on every page/context as an init script: a MutationObserver that
# dismisses the interstitial the INSTANT Amazon renders it — before any
# screenshot, before the agent knows it exists, and on every single
# appearance (a search page re-shows it once per page load). This is what
# makes dismissal independent of the model: no action has to be requested.
_OVERLAY_GUARD_JS = """(() => {
  if (window.__resurreccionOverlayGuard) return;
  window.__resurreccionOverlayGuard = true;
  OVERLAY_HELPERS
  let last = 0;
  let deepLast = 0;
  const sweep = () => {
    // Un-hide a container whose content changed away from the notice.
    try {
      for (const el of document.querySelectorAll('[data-resur-hidden]')) {
        try {
          if (SHIP.test(el.textContent || '')) continue;
          el.style.removeProperty('display');
          el.removeAttribute('data-resur-hidden');
        } catch (e) {}
      }
    } catch (e) {}
    // The text pass walks every text node of the page, which is too much to
    // repeat on a marketplace page's mutation stream: it runs at most once a
    // second, while the container pass runs on every sweep.
    const deep = Date.now() - deepLast >= 1200;
    if (deep) deepLast = Date.now();
    const found = overlayRoots(deep);
    if (!deep) {
      // A throttled sweep must not become a missed appearance: retry the text
      // pass as soon as the cooldown allows, instead of waiting for the page
      // to mutate again (it may never do).
      setTimeout(sweep, Math.max(0, 1200 - (Date.now() - deepLast)) + 20);
    }
    for (const root of found) {
      const hit = orefusal(root);
      if (!hit) continue;
      try { hit.target.click(); } catch (e) {}
    }
    if (!found.length) return;
    // If the click did not close it, hide it: a capture must never be blocked.
    setTimeout(() => {
      for (const root of overlayRoots(true)) {
        for (const el of ohideTargets(root)) {
          try {
            if (!el.getClientRects().length) continue;
            el.style.setProperty('display', 'none', 'important');
            el.setAttribute('data-resur-hidden', '1');
          } catch (e) {}
        }
      }
    }, 400);
  };
  let timer = null;
  const schedule = () => {
    // Coalesce bursts of mutations WITHOUT dropping the last one: an
    // appearance that lands inside the window must still be swept, a beat
    // later — dropping it would leave the tooltip up for the whole page.
    if (timer) return;
    const wait = Math.max(0, 200 - (Date.now() - last));
    timer = setTimeout(() => {
      timer = null;
      last = Date.now();
      try { sweep(); } catch (e) {}
    }, wait);
  };
  try {
    // Observe `document`, not `document.documentElement`: an init script can
    // run before the root element exists, and `observe(null)` would silently
    // install nothing (the exact reason a late overlay was never caught).
    new MutationObserver(schedule).observe(document, {
      childList: true, subtree: true,
    });
  } catch (e) {}
  try { document.addEventListener('DOMContentLoaded', schedule); } catch (e) {}
  try { window.addEventListener('load', schedule); } catch (e) {}
  schedule();
})();"""


def _overlay_script(template: str) -> str:
    """Expand the shared discovery helper, selectors and notice pattern."""
    return (
        template.replace("OVERLAY_HELPERS", _OVERLAY_HELPERS_JS)
        .replace("CONTAINERS_SEL", json.dumps(_OVERLAY_CONTAINERS))
        .replace("SHIPPING_TEXT", _SHIPPING_TEXT_JS)
    )


async def _overlay_present(page: Any) -> bool:
    """True while a shipping-distance interstitial still covers the page."""
    try:
        count = await page.evaluate(_overlay_script(_OVERLAY_PRESENT_JS))
    except Exception:
        return False
    return isinstance(count, int) and not isinstance(count, bool) and count > 0


async def _click_marked(page: Any) -> list[str]:
    """Issue trusted pointer clicks on the refusal buttons the JS marked."""
    try:
        handles = await page.query_selector_all("[data-resur-dismiss]")
    except Exception:
        return []
    clicked: list[str] = []
    for handle in handles[:3]:
        try:
            await handle.click(timeout=1500, force=True)
        except Exception:
            continue
        try:
            label = await handle.get_attribute("data-resur-dismiss")
        except Exception:
            label = None
        if label:
            clicked.append(str(label))
    try:
        await page.evaluate(
            "() => document.querySelectorAll('[data-resur-dismiss]')"
            ".forEach((e) => e.removeAttribute('data-resur-dismiss'))"
        )
    except Exception:
        pass
    return clicked


async def _hide_overlays(page: Any) -> int:
    try:
        hidden = await page.evaluate(_overlay_script(_OVERLAY_HIDE_JS))
    except Exception:
        return 0
    return hidden if isinstance(hidden, int) and not isinstance(hidden, bool) else 0


async def dismiss_amazon_overlays(page: Any, *, rounds: int = 2) -> list[str]:
    """Click away blocking Amazon overlays (shipping-country tooltip, …).

    Runs on EVERY navigation, every evidence capture and every screenshot, so
    the interstitial can never reach the model's eyes: the printed
    "1-16 of over 958 results" line is the competition figure the research
    reports, and a tooltip sitting on it turns 958 into a number the model
    reads as 4.

    Repeatable by design — one call per appearance, and the in-page guard
    (`_OVERLAY_GUARD_JS`) fires on its own for appearances between calls.

    Best-effort: a page without the overlay, a fake test page, or a script
    error all return an empty list; this never affects the navigation it
    follows. Returns the labels actually dismissed so callers can journal it.
    """
    clicked: list[str] = []
    try:
        first = await page.evaluate(_overlay_script(_OVERLAY_DISMISS_JS))
    except Exception:
        return []
    if isinstance(first, list) and first:
        clicked.extend(str(c) for c in first[:4])
        try:
            # Give the overlay's close animation a beat so the next capture
            # (screenshot / result-count read) sees the unobstructed page.
            await page.wait_for_timeout(250)
        except Exception:
            pass
    if not await _overlay_present(page):
        return clicked[:4]
    # Still there: retry with real pointer events, then hide it outright.
    for _ in range(max(0, rounds - 1)):
        clicked.extend(await _click_marked(page))
        try:
            await page.wait_for_timeout(200)
        except Exception:
            pass
        if not await _overlay_present(page):
            return clicked[:4]
    if await _hide_overlays(page):
        clicked.append("hidden")
    return clicked[:4]


# Consecutive browser-level proxy refusals (no successful navigation in
# between) that force egress to direct despite a passing probe. Two is the
# minimum that proves the refusal is not a one-off blip (one refusal is the
# transient retry's job) — and it is exactly the shape of the incident where
# a rate-limited CONNECT bridge answered every probe but refused every
# browser tunnel for days, surfacing NS_ERROR_PROXY_CONNECTION_REFUSED to
# the owner on both the KDSpy and Amazon sign-in URLs.
_PROXY_REFUSAL_ESCALATE_AFTER = 2
# Refusals further apart than this are not "consecutive" — the streak resets
# so a single refusal hours ago cannot ambush an unrelated navigation.
_PROXY_REFUSAL_STREAK_WINDOW = 120.0
# Hard cap on goto attempts within one navigation call. The escalation
# ladder can request at most three retries (dead-proxy recovery, the one
# transient retry, the forced demotion); this is the defensive guarantee.
_MAX_NAV_ATTEMPTS = 4


@dataclass
class BrowserStatus:
    running: bool
    headless: bool
    profile_dir: str
    kdspy_loaded: bool
    book_scout_loaded: bool
    open_pages: int
    last_launched_at: str | None
    last_activity_at: str | None
    launch_error: str | None
    crash_count: int
    engine: str
    engine_active: str | None
    engine_available: bool
    engine_note: str | None
    egress_mode: str | None
    egress_note: str | None
    # Which delivery location Amazon was pinned to ("New York 10001"), or why
    # it could not be pinned — visible instead of silently serving NGN prices.
    location_note: str | None = None
    location_text: str | None = None
    # True for the disposable, no-cookies research context ("incognito").
    incognito: bool = False
    suggestion_expander_loaded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "headless": self.headless,
            "profile_dir": self.profile_dir,
            "kdspy_loaded": self.kdspy_loaded,
            "book_scout_loaded": self.book_scout_loaded,
            "open_pages": self.open_pages,
            "last_launched_at": self.last_launched_at,
            "last_activity_at": self.last_activity_at,
            "launch_error": self.launch_error,
            "crash_count": self.crash_count,
            "engine": self.engine,
            "engine_active": self.engine_active,
            "engine_available": self.engine_available,
            "engine_note": self.engine_note,
            "egress_mode": self.egress_mode,
            "egress_note": self.egress_note,
            "incognito": self.incognito,
            "suggestion_expander_loaded": self.suggestion_expander_loaded,
        }


class BrowserManager:
    """Owns the single persistent Camoufox context."""

    def __init__(
        self,
        config: Config,
        kdspy: KDSpyManager | None,
        evidence: BrowserEvidenceStore,
        relay: Any = None,
        book_scout: Any = None,
        *,
        profile: str = "kdspy",
        suggestion_expander: Any = None,
        incognito: bool = False,
    ) -> None:
        self.config = config
        self.kdspy = kdspy
        # Scrivy Book Scout (BSR on search results) — optional so a bare
        # manager (tests, scripts) keeps working; both add-ons load together.
        self.book_scout = book_scout
        # AMZ Suggestion Expander: the hardcoded, no-login Amazon suggestion
        # expander (official Chrome extension sideloaded into Firefox).
        self.suggestion_expander = suggestion_expander
        self.evidence = evidence
        self.relay = relay
        # Each manager owns ONE profile directory. The research browser uses
        # "kdspy"; User 1's isolated browser uses "user1". When incognito=True
        # every launch gets a brand-new disposable directory that is deleted
        # on teardown: no cookies, history or signed-in state survive, and it
        # never shares the persistent kdspy profile.
        self.incognito = bool(incognito)
        self.profile_name = profile or "kdspy"
        if self.incognito:
            self.profile_dir = config.browser_profiles_dir / (
                f"incognito-{uuid.uuid4().hex[:12]}"
            )
        else:
            self.profile_dir = config.browser_profiles_dir / self.profile_name
        self._playwright: Any = None
        self._context: Any = None
        # Camoufox engine handle (the AsyncCamoufox context manager) — it owns
        # the Playwright driver and is torn down through __aexit__.
        self._camoufox: Any = None
        # Always "camoufox": the engine is fixed. Kept so status consumers can
        # still read engine_active uniformly.
        self._engine_kind: str | None = None
        self._engine_note: str | None = None
        self._lock = asyncio.Lock()
        self._last_activity: float | None = None
        self._last_launched: float | None = None
        self._launch_error: str | None = None
        # The context the overlay guard init script was installed on (the
        # guard re-installs whenever that context is replaced).
        self._overlay_guard_context: Any = None
        # Egress actually in effect for the current context: "relay" | "proxy"
        # | "direct" | None. A launch-time health check demotes a dead
        # BROWSER_PROXY to direct egress (policy permitting) instead of
        # letting every navigation die with NS_ERROR_PROXY_CONNECTION_REFUSED.
        self._egress_mode: str | None = None
        self._egress_note: str | None = None
        # Consecutive browser-level proxy refusals with no successful
        # navigation between them. When the browser itself keeps getting
        # refused while the probe still passes, the probe has lost its
        # predictive power and egress is force-demoted to direct (see
        # _escalate_persistent_refusal) — the browser is the source of truth.
        self._proxy_refusal_streak = 0
        self._proxy_refusal_last = 0.0
        # When mid-session recovery decides the proxy is out (even though a
        # flapping probe can still pass), the NEXT launch must not probe it
        # back in: this reason is honored once by launch()'s health gate.
        self._egress_force_direct_reason: str | None = None
        self._crash_count = 0
        self._kdspy_extension_id: str | None = None
        self._book_scout_extension_id: str | None = None
        self._suggestion_expander_extension_id: str | None = None
        self._idle_task: asyncio.Task | None = None
        # Amazon's delivery location is pinned once per launch: the profile is
        # persistent, so later launches normally inherit it, and retrying on
        # every navigation would spend a page load per search.
        self._location_pinned = False
        self._location_note: str | None = None
        self._location_text: str | None = None
        # Cookie domains whose currency/language prefs are already applied in
        # this context (re-writing them on every navigation is pure overhead).
        self._market_prefs_domains: set[str] = set()

    # ------------------------------------------------------------------ state
    @property
    def is_running(self) -> bool:
        ctx = self._context
        if ctx is None:
            return False
        # Persistent contexts expose .browser(); a closed context or a closed
        # parent browser means we must relaunch. Avoids relying on private attrs.
        try:
            browser = ctx.browser
            if callable(browser):
                browser = browser()
            if browser is not None and getattr(browser, "is_connected", True) is False:
                return False
        except Exception:
            return False
        return True

    def status(self) -> BrowserStatus:
        return BrowserStatus(
            running=self.is_running,
            headless=self.config.browser_headless,
            profile_dir=str(self.profile_dir),
            kdspy_loaded=self._kdspy_extension_id is not None,
            book_scout_loaded=self._book_scout_extension_id is not None,
            open_pages=len(self._context.pages) if self.is_running and self._context else 0,
            last_launched_at=_iso_from(self._last_launched),
            last_activity_at=_iso_from(self._last_activity),
            launch_error=self._launch_error,
            crash_count=self._crash_count,
            engine=self.config.browser_engine,
            engine_active=self._engine_kind,
            engine_available=camoufox_engine.CAMOUFOX_AVAILABLE,
            engine_note=self._engine_note,
            egress_mode=self._egress_mode,
            egress_note=self._egress_note,
            location_note=self._location_note,
            location_text=self._location_text,
            incognito=self.incognito,
            suggestion_expander_loaded=self._suggestion_expander_extension_id is not None,
        )

    # --------------------------------------------------------------- lifecycle
    async def launch(self, *, force: bool = False) -> BrowserStatus:
        """Launch the persistent Camoufox browser if not already running."""
        if not PLAYWRIGHT_AVAILABLE:
            raise BrowserManagerError(
                "playwright is not installed on the server. "
                "Install with: pip install playwright"
            )
        async with self._lock:
            if self.is_running and not force:
                return self.status()
            if self._context is not None:
                await self._teardown_context()
            # A fresh context re-evaluates the location pin (the cookies live
            # in the profile, so a warm profile still confirms immediately).
            self._location_pinned = False
            self._location_note = None
            self._location_text = None
            self._market_prefs_domains = set()
            if self.incognito:
                # Fresh disposable directory per launch: true incognito for
                # research — no cookie, storage or login from an earlier run.
                self.profile_dir = self.config.browser_profiles_dir / (
                    f"incognito-{uuid.uuid4().hex[:12]}"
                )
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            # A Firefox profile lock left by a crashed browser ("Camoufox is
            # already running, but is not responding") bricks every later
            # launch until the files are deleted by hand. Clear stale locks
            # before the engine touches the profile.
            _cleanup_stale_profile_lock(self.profile_dir)
            # Egress source, in order of preference: the owner-device relay
            # shim (phone IP mode) → owner-configured external proxy →
            # direct. Both engines share this selection.
            relay = getattr(self, "relay", None)
            relay_addr = (
                f"127.0.0.1:{relay.shim.port}"
                if (relay and relay.enabled and relay.shim and relay.shim.port)
                else None
            )
            # Egress health gate: the owner-configured BROWSER_PROXY must be
            # FUNCTIONALLY usable (protocol handshake, not just a TCP connect)
            # BEFORE it is wired into the browser. A dead or misconfigured
            # proxy otherwise poisons the whole context (every page.goto fails
            # with NS_ERROR_PROXY_CONNECTION_REFUSED). Fall back to direct
            # egress when allowed, or refuse to launch with a clear note.
            if not relay_addr and self.config.browser_proxy:
                # A mid-session recovery may already have decided the proxy
                # is out — even though a flapping probe can still pass right
                # now. Honor that verdict for THIS launch instead of
                # re-probing the refused proxy back in (that rewiring was
                # how NS_ERROR_PROXY_CONNECTION_REFUSED kept reaching the
                # owner after a demotion).
                forced_direct, self._egress_force_direct_reason = (
                    self._egress_force_direct_reason,
                    None,
                )
                if forced_direct:
                    self._egress_mode = "direct"
                    self._egress_note = forced_direct
                else:
                    ok, detail = await probe_proxy(self.config.browser_proxy)
                    if not ok:
                        if self.config.relay_allow_direct:
                            self._egress_note = (
                                f"Configured proxy unusable ({detail}); using direct egress"
                            )
                            self._egress_mode = "direct"
                        else:
                            self._launch_error = (
                                f"Configured proxy unusable and direct egress is "
                                f"disabled: {detail}"
                            )
                            raise BrowserManagerError(self._launch_error)
                    else:
                        self._egress_mode = "proxy"
                        self._egress_note = None
            elif relay_addr:
                self._egress_mode = "relay"
                self._egress_note = None
                self._egress_force_direct_reason = None
            else:
                self._egress_mode = "direct"
                self._egress_note = None
                self._egress_force_direct_reason = None
            # Camoufox is the ONLY engine. A missing install is a hard launch
            # failure with a precise fix — never a silent Chromium fallback.
            if not camoufox_engine.CAMOUFOX_AVAILABLE:
                self._engine_note = "camoufox engine requested but the camoufox package is not installed"
                raise BrowserManagerError(
                    "camoufox is not installed. Resurrección runs Camoufox only — "
                    "fix: run `python scripts/camoufox_ensure.py` (installs the package "
                    "and fetches the browser; run.sh also does this at every boot), "
                    "or pip install 'camoufox[geoip]' && camoufox fetch"
                )
            self._engine_note = None
            try:
                await self._launch_camoufox(relay_addr)
            except Exception as exc:
                self._launch_error = str(exc)
                await self._teardown_context()
                raise BrowserManagerError(f"browser launch failed: {exc}") from exc
            self._launch_error = None
            # A fresh launch gives the proxy a clean slate: its next refusals
            # start a new streak (the escalation ladder gets two chances).
            self._proxy_refusal_streak = 0
            self._proxy_refusal_last = 0.0
            self._last_launched = time.time()
            self._touch()
            self._validate_addons_on_camoufox()
            self._arm_idle_shutdown()
            return self.status()

    async def _launch_camoufox(self, relay_addr: str | None) -> None:
        """Launch the persistent Camoufox (anti-detect Firefox) context.

        Camoufox builds the full launch option set (stable profile
        fingerprint, Firefox privacy prefs, egress proxy) in
        app/camoufox_engine.py; this only wires its lifecycle into the
        manager's own. The AsyncCamoufox context manager owns the Playwright
        driver, so teardown goes through its __aexit__ (see below).
        """
        kwargs = camoufox_engine.launch_kwargs(
            self.config,
            relay_addr=relay_addr,
            addons=self._addon_args(),
            egress_mode=self._egress_mode,
            profile_dir=self.profile_dir,
        )
        self._camoufox = camoufox_engine.AsyncCamoufox(**kwargs)
        self._context = await self._camoufox.__aenter__()
        self._context.on("crash", self._on_context_crash)
        # DNT/GPC headers + page-side privacy signals are plain Playwright
        # context APIs. No JS stealth patches: Camoufox spoofs natively at
        # the C++ layer and JS patches would only ADD inconsistency.
        privacy.apply_context_privacy(self._context)
        self._engine_kind = "camoufox"

    def _addon_args(self) -> list[str]:
        """Every installed Firefox add-on to load at launch (KDSpy, Book Scout…)."""
        args = list(self.kdspy.firefox_addon_args()) if self.kdspy is not None else []
        if self.book_scout is not None:
            for path in self.book_scout.firefox_addon_args():
                if path not in args:
                    args.append(path)
        if self.suggestion_expander is not None:
            for path in self.suggestion_expander.firefox_addon_args():
                if path not in args:
                    args.append(path)
        return args

    def _validate_addons_on_camoufox(self) -> None:
        """Add-on state after a camoufox launch (KDSpy and Scrivy Book Scout).

        Both Firefox add-ons (XPI) load natively on this engine, so an
        installed add-on is validated and recorded — but only when the build
        can actually load add-ons. A stale build silently drops the ``addons``
        config key; recording "validated" there would claim *Loaded in
        browser* in Settings while every page shows plain Amazon. When the
        build is incapable, the durable state becomes a precise failure with
        the exact fix command instead of a comfortable lie.
        """
        for mgr, attr in (
            (self.kdspy, "_kdspy_extension_id"),
            (self.book_scout, "_book_scout_extension_id"),
            (self.suggestion_expander, "_suggestion_expander_extension_id"),
        ):
            if mgr is None or not mgr.firefox_addon_is_configured():
                setattr(self, attr, None)
                continue
            mgr.firefox_addon_state()
            if camoufox_engine.addons_supported() is False:
                mgr.record_firefox_runtime_failure(
                    "this Camoufox build cannot load add-ons — run: "
                    "python scripts/camoufox_ensure.py --fetch, then restart the app"
                )
                setattr(self, attr, None)
                continue
            mgr.record_firefox_runtime_validated(str(mgr.firefox_addon_path))
            setattr(self, attr, "camoufox-addon")

    async def _teardown_context(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        # A new context needs the overlay guard installed again.
        self._overlay_guard_context = None
        if self._camoufox is not None:
            # The Camoufox handle owns the Playwright driver when active.
            try:
                await self._camoufox.__aexit__(None, None, None)
            except Exception:
                pass
            self._camoufox = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        self._kdspy_extension_id = None
        self._book_scout_extension_id = None
        self._suggestion_expander_extension_id = None
        if self.incognito:
            # A disposable profile is deleted the moment its browser closes,
            # so research never leaves cookies or history behind.
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception:
                pass

    async def shutdown(self) -> None:
        """Explicit stop (app shutdown or owner request)."""
        async with self._lock:
            await self._teardown_context()

    def _on_context_crash(self, *_: Any) -> None:
        self._crash_count += 1
        self._context = None

    # ------------------------------------------------------------------ pages
    async def new_page(self, *, interactive: bool = False, mobile: bool = True) -> Any:
        """Open a tracked page in the shared context (bounded pool).

        `interactive=True` marks the page as owner-controlled (sign-in/setup);
        protected pages are never chosen as eviction victims when the research
        page pool needs space. `mobile=True` (interactive only) opens a
        phone-class viewport with touch/mobile identity for 1:1 tapping;
        `mobile=False` opens a full-PC viewport with the profile's desktop
        identity (Amazon sign-in — the viewer gives the owner zoom/scroll).
        Research pages always get the explicit full-PC viewport so screenshots
        never cut the desktop layout off.
        """
        ctx = await self._ensure_context()
        # Respect the 2-core budget: keep at most browser_max_open_pages live,
        # but never evict a page the owner is actively using.
        def _evictable() -> list[Any]:
            return [p for p in ctx.pages if not getattr(p, "_resurreccion_protected", False)]
        while len(_evictable()) >= self.config.browser_max_open_pages:
            victim = _evictable()[0]
            try:
                await victim.close()
            except Exception:
                pass
            else:
                break
            # If closing silently failed and pages didn't shrink, avoid a spin.
            if len(_evictable()) >= self.config.browser_max_open_pages:
                break
        page = await ctx.new_page()
        if interactive:
            page._resurreccion_protected = True
        await self._install_overlay_guard(page)
        # Viewport policy: research pages and desktop-class owner pages get
        # an explicit full-PC viewport (1920×1080 by default) — screenshots
        # show the whole desktop layout, with no fold cutoffs for the AI's
        # scraping or the owner watching the live view. Only phone-class
        # interactive pages (KDSpy setup etc.) emulate a phone.
        phone_class = interactive and mobile
        try:
            # Playwright-managed viewport survives cross-document
            # navigations; set it first so layout is always deterministic.
            await page.set_viewport_size(
                {
                    "width": self.config.browser_interactive_viewport_w,
                    "height": self.config.browser_interactive_viewport_h,
                }
                if phone_class
                else {
                    "width": self.config.browser_viewport_w,
                    "height": self.config.browser_viewport_h,
                }
            )
        except Exception:
            pass  # page may already be closing; context default is a safe fallback
        if phone_class:
            # Owner-driven phone pages emulate a REAL PHONE (viewport, touch,
            # mobile UA at every layer) — the shared context stays desktop for
            # research pages. This is what makes the whole screen accurately
            # responsive: the owner taps a 1:1 page where every control is
            # full-size and sites serve their touch layouts.
            try:
                await camoufox_engine.apply_interactive_emulation(self.config, page)
            except Exception:
                pass
        page.set_default_timeout(self.config.browser_default_timeout_seconds * 1000)
        self._touch()
        return page

    async def apply_mobile_emulation(self, page: Any) -> None:
        """Public wrapper: make one existing page emulate a phone.

        Used for popup tabs the site opens after the session started
        (kdspy.com's Login form opens in a new tab) so EVERY tab the owner
        sees stays 1:1 tappable.
        """
        try:
            await page.set_viewport_size({
                "width": self.config.browser_interactive_viewport_w,
                "height": self.config.browser_interactive_viewport_h,
            })
        except Exception:
            pass
        # Rewrites UA headers AND the JS identity for this popup tab.
        await camoufox_engine.apply_interactive_emulation(self.config, page)

    async def open_marketplace(self, marketplace: Marketplace, path: str = "/") -> Any:
        """Navigate a fresh page to a marketplace home/search path."""
        if not path.startswith("/"):
            raise BrowserManagerError("marketplace path must start with '/'")
        url = f"{marketplace.base_url}{path}"
        page = await self.new_page()
        # Currency/language cookies must exist BEFORE the first request, or the
        # first page renders in whatever currency the egress IP implies.
        await self._prime_market_location(page, url)
        try:
            await self._goto_resilient(page, url)
        except BrowserManagerError:
            # Never leave a half-navigated page behind.
            await self.close_page(page)
            raise
        # Pass Amazon's "Continue shopping" soft wall before anything reads
        # the page; incognito profiles meet it on first entry.
        await self._pass_soft_wall(page)
        # Dismiss blocking overlays BEFORE any auth classification,
        # extraction or screenshot: the shipping-country tooltip otherwise
        # covers the search-result count and steals the first click.
        try:
            await dismiss_amazon_overlays(page)
        except Exception:
            pass  # dismissal is hygiene, never a research dependency
        await self._pin_market_location(page, url)
        self._touch()
        return page

    async def _prime_market_location(self, page: Any, url: str) -> None:
        """Apply the marketplace's currency/language cookies before a request.

        Amazon picks the currency from the visitor's IP; the preference cookie
        (`i18n-prefs`) is what its own currency switcher writes, so a US
        marketplace stays in USD even from a Nigerian egress.
        """
        cfg = getattr(self, "config", None)
        if not getattr(cfg, "amazon_location_pin", True):
            return
        marketplace = marketplace_from_url(url)
        if marketplace is None:
            return
        domain = amazon_location.cookie_domain(url)
        applied = getattr(self, "_market_prefs_domains", None)
        if applied is None:
            applied = self._market_prefs_domains = set()
        if domain in applied:
            return
        applied.add(domain)
        try:
            await amazon_location.apply_market_prefs(
                page,
                url=url,
                currency=marketplace.currency,
                language=marketplace.language.replace("-", "_"),
            )
        except Exception:
            pass  # a cookie that will not set is hygiene, never a dependency

    async def _pin_market_location(self, page: Any, url: str) -> None:
        """Set Amazon's delivery location (New York by default) once per launch.

        Without it every page says "Deliver to Nigeria" and the report's
        prices belong to a market the owner is not publishing into. The
        profile is persistent, so this normally costs one dialog per launch.
        """
        cfg = getattr(self, "config", None)
        if not getattr(cfg, "amazon_location_pin", True):
            return
        if getattr(self, "_location_pinned", False):
            return
        marketplace = marketplace_from_url(url)
        if marketplace is None:
            return
        # The configured zip belongs to one store (a US zip is meaningless on
        # amazon.co.uk). Spending the once-per-launch pin on whichever store
        # happens to open first would leave the US pages reached later still
        # quoting the IP-implied currency, so wait for the zip's own store.
        target_market = str(getattr(cfg, "amazon_delivery_market", "us")).lower()
        if target_market and marketplace.code != target_market:
            return
        self._location_pinned = True
        try:
            status = await amazon_location.pin_delivery_location(
                page,
                zip_code=str(getattr(cfg, "amazon_delivery_zip", "10001")),
                currency=marketplace.currency,
                language=marketplace.language.replace("-", "_"),
            )
        except Exception as exc:  # pragma: no cover - defensive
            status = {
                "ok": False,
                "location": "",
                "detail": f"{type(exc).__name__}: {exc}"[:200],
            }
        self._location_text = (status.get("location") or "") or None
        self._location_note = (
            f"delivery location pinned: {self._location_text}"
            if status.get("ok")
            else f"delivery location not pinned: {status.get('detail') or 'unknown'}"
        )
        self._touch()

    async def navigate(self, page: Any, url: str) -> Any:
        """Navigate a page; returns the page the navigation actually used.

        Normally the same ``page`` given. After an egress recovery the old
        context is gone, so the retry runs on a FRESH page (retrying on the
        old one would hit a torn-down target). Callers that keep using a
        page across navigations should adopt the return value; callers that
        ignore it behave as before.
        """
        await self._prime_market_location(page, url)
        try:
            target = await self._goto_resilient(page, url)
        except PlaywrightError as exc:  # pragma: no cover - defensive
            raise BrowserManagerError(f"navigation failed: {exc}") from exc
        # The incognito first visit often lands on Amazon's "Continue
        # shopping" soft wall. Click its button before anything else.
        await self._pass_soft_wall(target)
        # Overlays belong to the page, not to an action: dismiss on EVERY
        # navigation so the interstitial is gone before the model's first
        # look at the results page — including a run resumed mid-phase, which
        # asks the model for nothing before it navigates.
        try:
            await dismiss_amazon_overlays(target)
        except Exception:
            pass
        await self._pin_market_location(target, url)
        return target

    async def _pass_soft_wall(self, page: Any) -> bool:
        """Click through Amazon's "Continue shopping" soft wall when shown.

        The wall is a normal page with one submit button; clicking it sets the
        session cookies and loads the real marketplace page. Uses the human
        pointer helper so the click has ordinary movement and pauses. Returns
        True when a wall was clicked; never raises (best-effort hygiene).
        """
        try:
            await page.wait_for_function(_ENTRY_SETTLE_JS, timeout=10000)
        except Exception:
            pass
        try:
            if not await page.evaluate(_SOFT_WALL_JS):
                return False
        except Exception:
            return False
        for _attempt in range(2):
            clicked = False
            try:
                await model_browser.click(page, "Continue shopping")
                clicked = True
            except Exception:
                try:
                    btn = page.locator(
                        "form[action*='validateCaptcha'] button[type='submit'], "
                        "form[action*='validateCaptcha'] input[type='submit']"
                    ).first
                    if await btn.count():
                        await btn.click(timeout=6000)
                        clicked = True
                except Exception:
                    clicked = False
            if not clicked:
                return False
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            try:
                await page.wait_for_selector(
                    "#nav-search, #twotabsearchtextbox, #nav-global-location-popover-link",
                    timeout=10000,
                )
            except Exception:
                pass
            try:
                await page.wait_for_timeout(600)
            except Exception:
                pass
            try:
                still = await page.evaluate(_SOFT_WALL_JS)
            except Exception:
                return True
            if not still:
                return True
        return False

    async def _goto_resilient(self, page: Any, url: str) -> Any:
        """page.goto wrapped in the full egress-recovery ladder.

        One navigation may attempt up to _MAX_NAV_ATTEMPTS gotos, each gated
        by a recovery decision, so the owner never sees
        NS_ERROR_PROXY_CONNECTION_REFUSED unless EVERY recovery path failed:

        1. dead/unusable proxy (probe fails) → relaunch on direct egress,
           retry on a fresh page (_recover_dead_proxy),
        2. refused-but-alive proxy (probe passes; a rate-limited CONNECT
           bridge answering 429/RST to a burst) → one spaced retry on the
           same page (_retry_transient_proxy_failure),
        3. the browser keeps getting refused while the probe keeps passing
           → the probe has lost its predictive power: force-demote to
           direct egress (policy permitting), relaunch, retry on a fresh
           page (_escalate_persistent_refusal). THE browser is the source
           of truth, not the probe.
        """
        target = page
        attempts = 0
        transient_used = False  # the spaced retry fires at most ONCE per navigation
        while True:
            attempts += 1
            try:
                await target.goto(
                    url,
                    timeout=self.config.browser_navigation_timeout_seconds * 1000,
                    wait_until="domcontentloaded",
                )
            except PlaywrightTimeoutError as exc:
                raise BrowserManagerError(f"navigation timeout to {scrub_url(url)}") from exc
            except PlaywrightError as exc:
                if attempts >= _MAX_NAV_ATTEMPTS:
                    # Defensive bound: the ladder below can demand at most
                    # three retries; this guarantees termination even if a
                    # future recovery path ever miscounts.
                    self._proxy_refusal_streak = 0
                    raise BrowserManagerError(f"navigation failed: {exc}") from exc
                if not is_proxy_nav_error(str(exc)):
                    self._proxy_refusal_streak = 0
                    raise BrowserManagerError(f"navigation failed: {exc}") from exc
                self._note_refusal()
                # Escalation ladder, most-accurate-diagnosis first. A True
                # return means the context/egress changed and a retry is
                # worthwhile (on a FRESH page when the context was rebuilt).
                if await self._recover_dead_proxy(exc):
                    target = await self._page_after_recovery(page)
                    continue
                if not transient_used and await self._retry_transient_proxy_failure(exc):
                    transient_used = True
                    continue  # same page: the context never died
                if await self._escalate_persistent_refusal(exc):
                    target = await self._page_after_recovery(page)
                    continue
                raise BrowserManagerError(f"navigation failed: {exc}") from exc
            # Success: the proxy is (currently) usable end-to-end.
            self._proxy_refusal_streak = 0
            self._touch()
            return target
            # (attempts bound guaranteed by the ladder: each recovery fires
            # at most once per navigation; see _MAX_NAV_ATTEMPTS.)

    async def _page_after_recovery(self, old_page: Any) -> Any:
        """Fresh page from the recovered context (the old one is torn down)."""
        try:
            await old_page.close()
        except Exception:
            pass
        return await self.new_page()

    def _note_refusal(self) -> None:
        """Record a browser-level proxy refusal for the escalation ladder."""
        now = time.time()
        if now - self._proxy_refusal_last > _PROXY_REFUSAL_STREAK_WINDOW:
            self._proxy_refusal_streak = 0
        self._proxy_refusal_streak += 1
        self._proxy_refusal_last = now

    async def _escalate_persistent_refusal(self, exc: Exception) -> bool:
        """True when repeated refusals (probe still passing) must demote.

        The incident this exists for: a rate-limited CONNECT bridge answers
        every functional probe with a clean handshake yet refuses every
        browser tunnel for days. The browser's own evidence — consecutive
        NS_ERROR_PROXY_CONNECTION_REFUSED with no successful navigation in
        between — outranks the probe. After _PROXY_REFUSAL_ESCALATE_AFTER
        consecutive refusals, egress is force-demoted to direct (policy
        permitting) and the context relaunched WITHOUT the proxy; the next
        launch's health gate honors the demotion instead of probing the
        refused proxy back in.
        """
        if self._proxy_refusal_streak < _PROXY_REFUSAL_ESCALATE_AFTER:
            return False
        if self._egress_mode != "proxy" or not self.config.browser_proxy:
            return False
        if self.config.relay_allow_direct is False:
            return False  # owner policy: never fall back to direct
        reason = (
            "Browser kept getting refused by the configured proxy "
            f"({self._proxy_refusal_streak} consecutive refusals) even though "
            "the proxy answers health probes; using direct egress"
        )
        # The next launch's gate must NOT probe this proxy back in: the
        # browser just proved the probe wrong.
        self._egress_force_direct_reason = reason
        self._egress_mode = "direct"
        try:
            await self.launch(force=True)
        except BrowserManagerError:
            self._egress_force_direct_reason = None
            return False
        self._egress_note = reason
        return True

    async def _recover_dead_proxy(self, exc: Exception) -> bool:
        """Mid-flight egress recovery when the configured proxy dies.

        A proxy that was healthy at launch (passing the functional health
        gate) can go away later — provider outage, laptop sleep, network
        change. The browser then fails EVERY navigation with
        NS_ERROR_PROXY_* / net::ERR_PROXY_*. When that signature is seen and
        the proxy is genuinely unusable, the context is relaunched without
        it (direct egress, policy permitting) and the caller retries the
        navigation.
        Returns True when recovery happened and a retry is worthwhile.
        """
        if not is_proxy_nav_error(str(exc)):
            return False
        if self._egress_mode != "proxy" or not self.config.browser_proxy:
            return False  # not on the external proxy; nothing to recover
        if self.config.relay_allow_direct is False:
            return False  # owner policy: never fall back to direct
        ok, detail = await probe_proxy(self.config.browser_proxy)
        if ok:
            return False  # transient blip; plain retry will handle it
        reason = (
            f"Configured proxy went away mid-session ({detail}); using direct egress"
        )
        # A flapping proxy can pass the launch-gate probe moments later;
        # force the relaunch to honor the death verdict instead of
        # re-probing the refused proxy back in.
        self._egress_force_direct_reason = reason
        self._egress_mode = "direct"
        try:
            await self.launch(force=True)
        except BrowserManagerError:
            self._egress_force_direct_reason = None
            return False
        self._egress_note = reason
        return True

    async def _retry_transient_proxy_failure(self, exc: Exception) -> bool:
        """True when a proxy-refused navigation deserves one spaced retry.

        A rate-limited CONNECT bridge answers a burst of parallel tunnels
        with HTTP 429 (or an RST); Firefox reports BOTH as
        NS_ERROR_PROXY_CONNECTION_REFUSED even though the proxy is alive —
        the main-document tunnel just lost the race. The launch prefs cap
        concurrency so bursts don't happen; this retry is the belt-and-braces
        for the residual case (background traffic racing a navigation).
        Only fires when the proxy still passes the functional probe (a truly
        dead proxy belongs to _recover_dead_proxy, which relaunches), and at
        most once per navigation.
        """
        if not is_proxy_nav_error(str(exc)):
            return False
        if self._egress_mode != "proxy" or not self.config.browser_proxy:
            return False
        ok, _detail = await probe_proxy(self.config.browser_proxy)
        if not ok:
            return False  # genuinely unusable: let _recover_dead_proxy handle it
        await asyncio.sleep(1.0)  # let the proxy's rate window drain
        return True

    async def close_page(self, page: Any) -> None:
        try:
            await page.close()
        except Exception:
            pass
        self._touch()

    async def pages(self) -> list[Any]:
        ctx = await self._ensure_context()
        return list(ctx.pages)

    # ------------------------------------------------------------- keepalive
    async def _keepalive_ping(self) -> bool:
        """One invisible same-origin HEAD request on the first open page.

        Returns False when there is nothing to ping (browser not running, or
        no page). Never launches a browser and never raises.
        """
        ctx = self._context
        if ctx is None:
            return False
        try:
            pages = list(ctx.pages)
        except Exception:
            return False
        if not pages:
            return False
        # A HEAD on the page's own origin: real bytes out and back through the
        # same proxy/relay path the research uses, no DOM change, no repaint.
        await pages[0].evaluate(
            "async () => { try {"
            " await fetch(location.href, { method: 'HEAD', cache: 'no-store',"
            " credentials: 'same-origin', keepalive: true });"
            " } catch (e) { /* best effort — never surface */ } }"
        )
        return True

    @asynccontextmanager
    async def keepalive_during(self, interval: float | None = None):
        """Hold the browser's proxy path open while the model is thinking.

        Why this exists
        ---------------
        A research iteration is dominated by the LLM call (commonly 30-180s,
        longer with thinking models). Nothing loads in the browser during that
        window, so the connection to the current host goes idle. Firefox reaps
        idle connections after ~115s; Cloudflare fronts after ~400s. When the
        reaper is a middlebox (a CONNECT/SOCKS5 bridge, a WARP hop) rather than
        an endpoint, the reap can leave the socket half-open, and the next
        action then hangs for the full navigation timeout instead of failing
        fast — which reads as "the browser died" but is really a stale pipe.

        What it does
        ------------
        Issues one same-origin HEAD request per interval — genuine traffic
        through the real egress path. It deliberately does NOT move the mouse
        or scroll: page-local JS timers and synthetic input generate no network
        traffic and therefore cannot hold a connection open, they only burn
        CPU and risk perturbing the page the model is about to read.

        Failure is always swallowed: a dead page, a crashed context or a
        cancelled ping stops the loop, and never disturbs the research run.
        """
        period = self.config.browser_keepalive_seconds if interval is None else interval
        if not period or period <= 0 or not self.is_running:
            yield self
            return
        stop = asyncio.Event()

        async def _loop() -> None:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=period)
                    return  # clean gap between pings
                except asyncio.TimeoutError:
                    pass
                try:
                    await asyncio.wait_for(self._keepalive_ping(), timeout=10)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return  # page/context went away — stop pinging

        task = asyncio.create_task(_loop())
        try:
            yield self
        finally:
            stop.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------- screenshots
    async def screenshot(self, page: Any) -> bytes:
        # The shipping-country tooltip renders a beat AFTER the page loads,
        # too late for the dismissal that follows navigation. Dismissing here
        # — the single chokepoint every screenshot goes through — guarantees
        # the model's ground truth and the owner's live view are captured on
        # an unobstructed page (so the printed result total is readable).
        try:
            await dismiss_amazon_overlays(page)
        except Exception:
            pass
        try:
            data = await page.screenshot(type="png", full_page=False)
        except Exception as exc:
            raise BrowserManagerError(f"screenshot failed: {exc}") from exc
        # An overlay can render DURING the capture (it appears a beat after
        # load). Re-check and retake, so the model is never shown a number
        # that the tooltip is covering.
        try:
            if await _overlay_present(page):
                await dismiss_amazon_overlays(page)
                data = await page.screenshot(type="png", full_page=False)
        except Exception:
            pass
        self._touch()
        return data

    async def live_screenshot(self, session_id: str) -> bytes | None:
        """Best-effort screenshot of the most recent page for the live view.

        Never launches a browser just for watching: returns None when no
        browser/page exists. Never raises — the live view is optional.
        """
        try:
            if not self.is_running or not self._context:
                return None
            pages = [p for p in self._context.pages if not getattr(p, "_resurreccion_protected", False)]
            if not pages:
                return None
            try:
                await dismiss_amazon_overlays(pages[-1])
            except Exception:
                pass
            data = await pages[-1].screenshot(type="png", full_page=False)
            self._touch()
            return data
        except Exception:
            return None

    # -------------------------------------------------------------- idle guard
    def _arm_idle_shutdown(self) -> None:
        if self._idle_task is not None:
            return
        self._idle_task = asyncio.create_task(self._idle_loop())

    async def _idle_loop(self) -> None:
        """Shut the browser down after N idle seconds to free the 2 cores."""
        while True:
            await asyncio.sleep(30)
            if not self.is_running:
                continue
            last = self._last_activity or 0
            idle_for = time.time() - last
            if idle_for >= self.config.browser_idle_shutdown_seconds:
                async with self._lock:
                    # Double-check under the lock.
                    last = self._last_activity or 0
                    if time.time() - last >= self.config.browser_idle_shutdown_seconds:
                        await self._teardown_context()

    def _touch(self) -> None:
        self._last_activity = time.time()

    async def _ensure_context(self) -> Any:
        if not self.is_running:
            await self.launch()
        assert self._context is not None
        # Context-level guard: every document in every tab (including popups
        # Amazon opens itself) dismisses the shipping interstitial the moment
        # it renders — no model action, no screenshot round trip. A resumed
        # paused run gets it on the context it relaunches with.
        if self._overlay_guard_context is not self._context:
            try:
                await self._context.add_init_script(_overlay_script(_OVERLAY_GUARD_JS))
                self._overlay_guard_context = self._context
            except Exception:
                pass
        return self._context

    async def _install_overlay_guard(self, page: Any) -> None:
        """Per-page guard, so pages that predate the context hook get it too."""
        try:
            await page.add_init_script(_overlay_script(_OVERLAY_GUARD_JS))
        except Exception:
            pass


def _iso_from(ts: float | None) -> str | None:
    if ts is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _cleanup_stale_profile_lock(profile_dir: Any) -> str | None:
    """Remove a Firefox profile lock held by a dead process, if any.

    Firefox guards a profile with a `lock` symlink (target ``host:+pid``)
    plus a `.parentlock` file. A browser crash/kill leaves them behind, and
    every later launch of the SAME profile fails with "Camoufox is already
    running, but is not responding" until someone deletes the files by
    hand. Before launching, parse the pid from the symlink target and only
    clear the lock when no live process holds it — a genuinely running
    browser keeps its lock. Best-effort: never raises (the launch gate must
    not die on a bookkeeping file), so a non-path profile_dir (tests) or
    odd filesystem states simply skip the cleanup.
    Returns the removed lock description for logging, or None.
    """
    try:
        lock_path = profile_dir / "lock"
        parentlock = profile_dir / ".parentlock"
        if not lock_path.is_symlink() and not parentlock.exists():
            return None
        pid = _pid_from_firefox_lock(lock_path)
        if pid is not None and os.path.exists(f"/proc/{pid}"):
            return None  # a live process owns this profile — leave it alone
        removed = f"lock -> {os.readlink(lock_path)}" if lock_path.is_symlink() else ".parentlock"
        for stale in (lock_path, parentlock):
            if stale.is_symlink() or stale.exists():
                stale.unlink()
        return removed
    except Exception:
        return None  # best effort; launch may still fail with its own error


def _pid_from_firefox_lock(lock_path: Any) -> int | None:
    """Extract the pid from a Firefox `lock` symlink target.

    Targets look like ``<inet>:+1181`` (host:port form where the port field
    carries ``+<pid>``). Unparseable targets return None, which the caller
    treats as "no live owner provable" → the lock is cleared (a lock we
    cannot attribute would otherwise brick the launch).
    """
    try:
        target = os.readlink(lock_path)
    except Exception:
        return None
    tail = target.rsplit(":", 1)[-1].strip()
    if tail.startswith("+") and tail[1:].isdigit():
        return int(tail[1:])
    return None
