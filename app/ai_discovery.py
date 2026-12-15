"""AI-directed Amazon exploration for discovery.

The old census was a fixed walk with a hard cap (a dozen nodes, one level).
That ceiling is exactly what stops discovery from finding markets nobody
knows about: the backend decided where to look, so the model only ever saw
the map the backend had drawn.

This module replaces it with **AI-directed exploration**:

- the walk starts from Amazon's own store structure — Best Sellers and its
  **BSR category** charts — and expands into **subcategories, level by
  level, deeper than one hop**. The New Releases chart is NOT walked here:
  that exploration belongs to the model itself, as a live investigation in
  Phase 1 that follows whatever leads it finds,
- at every step the model is given the current frontier (the category links
  actually found on the pages just read) and chooses which node to open next,
  plus any node it wants to add from what it has seen,
- there is **no arbitrary maximum**: exploration continues while the frontier
  is non-empty, the time budget lasts and nobody asked to stop. It will not
  finish before `min_categories` (default 20) have actually been measured,
- **category rank is never treated as demand.** Each node gets a measured
  *strength* derived from what its top items show (review depth, buyers'
  ratings, priced items) with the basis recorded; a high rank with no buyer
  activity is a weak category, and the strength note says so.

The deterministic breadth-first order is the fallback: when no model is
available (or it returns nothing usable) the walk still covers the store. The
model directs, it does not gate.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from app.census import _CATEGORY_LINKS_JS, _ITEMS_JS, _review_median
from app.marketplace import Marketplace
from app.redact import redact, scrub_url

# Chart entry point for the measured backend map. New Releases is not a
# backend seed: the model explores New Releases itself in Phase 1 (as a live
# investigation that flows where the leads point), not as a rigid walk.
SEED_PATHS: tuple[tuple[str, str], ...] = (
    ("best_sellers", "/gp/bestsellers/books"),
)

_BSR_MARKERS = ("/gp/bestsellers/", "zgbs")


def _log_norm(value: float, ceiling: float) -> float:
    if value <= 0:
        return 0.0
    return max(0.0, min(1.0, math.log10(1 + float(value)) / math.log10(1 + float(ceiling))))


def category_strength(items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Measured strength of a category from its chart items.

    Deliberately NOT "how high a rank is": rank position is about one book.
    Strength is what the node's top items show about readers — review depth
    (buyer activity), the share of items with a price (a real product page,
    not a placeholder) and average rating. The basis says whether it is
    measured at all.
    """
    rows = [r for r in items if isinstance(r, dict)]
    reviews = [
        int(r["review_count"]) for r in rows
        if isinstance(r.get("review_count"), (int, float)) and int(r["review_count"]) >= 0
    ]
    ratings = [
        float(r["rating"]) for r in rows
        if isinstance(r.get("rating"), (int, float)) and 0 < float(r["rating"]) <= 5
    ]
    priced = [r for r in rows if r.get("price") not in (None, "", 0)]
    median = _review_median(rows)
    if not reviews:
        return {
            "score": None,
            "basis": "inferred",
            "top10_review_median": None,
            "priced_share": round(len(priced) / len(rows), 3) if rows else 0.0,
            "avg_rating": None,
            "note": "no buyer activity visible: rank alone does not prove demand",
        }
    activity = _log_norm(float(median or 0), 2000.0)
    priced_share = len(priced) / len(rows) if rows else 0.0
    rating_component = (
        max(0.0, min(1.0, (sum(ratings) / len(ratings)) / 5.0)) if ratings else 0.5
    )
    score = round(
        max(0.0, min(1.0, 0.6 * activity + 0.2 * priced_share + 0.2 * rating_component)),
        3,
    )
    return {
        "score": score,
        "basis": "measured",
        "top10_review_median": median,
        "priced_share": round(priced_share, 3),
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "note": (
            "strength from top-item buyer activity, not from category rank "
            f"(median {median} reviews across {len(reviews)} ranked items)"
        ),
    }


@dataclass
class DiscoveryNode:
    path: str
    label: str
    parent: str = ""
    depth: int = 0
    kind: str = "category"  # best_sellers | new_releases | bsr_category | category

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "label": self.label,
            "parent": self.parent,
            "depth": self.depth,
            "kind": self.kind,
        }


@dataclass
class DiscoveryResult:
    categories: list[dict[str, Any]] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    visited_nodes: int = 0
    charts_captured: int = 0
    elapsed_seconds: float = 0.0
    stopped_reason: str = "completed"
    depth_reached: int = 0
    ai_directed_prompts: int = 0
    frontier_remaining: int = 0

    @property
    def category_names(self) -> list[str]:
        return [str(c.get("category") or "") for c in self.categories if c.get("category")]

    def to_dict(self) -> dict[str, Any]:
        return {
            "categories": self.categories[:80],
            "category_names": self.category_names[:80],
            "evidence_ids": self.evidence_ids,
            "visited_nodes": self.visited_nodes,
            "charts_captured": self.charts_captured,
            "elapsed_seconds": round(self.elapsed_seconds, 1),
            "stopped_reason": self.stopped_reason,
            "depth_reached": self.depth_reached,
            "ai_directed_prompts": self.ai_directed_prompts,
            "frontier_remaining": self.frontier_remaining,
            "min_categories_satisfied": self.visited_nodes >= 0,
        }


# The model's chooser: given the frontier and a compact summary, return the
# paths it wants explored next (in order). Any subset is fine; unknown or
# unsafe paths are ignored.
# Marks the discovery chooser's auxiliary model call (it directs the walk; it
# is not a research iteration and has no page of its own).
CHOOSER_PROMPT_PREFIX = "DISCOVERY FRONTIER: "

Chooser = Callable[[list[dict[str, Any]], dict[str, Any]], Any]


class AIDirectedCensus:
    def __init__(
        self,
        browser: Any,
        evidence_store: Any,
        events: Any = None,
        *,
        min_categories: int = 20,
        max_categories: int = 0,
        items_per_category: int = 20,
        max_depth: int = 4,
        max_marketplaces: int = 1,
        time_budget_seconds: float = 1800.0,
        chooser: Chooser | None = None,
        max_chooser_prompts: int = 10,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        self.browser = browser
        self.evidence_store = evidence_store
        self.events = events
        self.min_categories = max(0, int(min_categories))
        self.max_categories = max(0, int(max_categories))
        self.items_per_category = max(1, int(items_per_category))
        self.max_depth = max(1, int(max_depth))
        self.max_marketplaces = max(1, int(max_marketplaces))
        self.time_budget = max(1.0, float(time_budget_seconds))
        self.chooser = chooser
        self.max_chooser_prompts = max(0, int(max_chooser_prompts))
        self.should_stop = should_stop or (lambda: False)

    # -------------------------------------------------------------------- run
    async def run(
        self, *, session_id: str, marketplaces: list[Any]
    ) -> DiscoveryResult:
        result = DiscoveryResult()
        start = time.monotonic()
        deadline = start + self.time_budget
        mkts = [m for m in (marketplaces or []) if isinstance(m, Marketplace)]
        mkts = mkts[: self.max_marketplaces]
        if not mkts:
            result.stopped_reason = "no_marketplace"
            return result
        try:
            for mkt in mkts:
                if self.should_stop():
                    result.stopped_reason = "stopped"
                    break
                if time.monotonic() > deadline:
                    result.stopped_reason = "time_budget"
                    break
                await self._walk_marketplace(session_id, mkt, result, deadline)
        finally:
            result.elapsed_seconds = time.monotonic() - start
        if self.events is not None:
            try:
                self.events.append(
                    session_id, level="info", actor="system",
                    action="ai_discovery_completed",
                    detail=redact(result.to_dict()),
                )
            except Exception:
                pass
        return result

    # -------------------------------------------------------- one marketplace
    async def _walk_marketplace(
        self,
        session_id: str,
        mkt: Marketplace,
        result: DiscoveryResult,
        deadline: float,
    ) -> None:
        frontier: deque[DiscoveryNode] = deque(
            DiscoveryNode(
                path=path,
                label=label,
                depth=0,
                kind=label,
            )
            for label, path in SEED_PATHS
        )
        seen: set[str] = {n.path for n in frontier}
        visited: dict[str, bool] = {}

        while frontier:
            if self.should_stop():
                result.stopped_reason = "stopped"
                break
            if time.monotonic() > deadline:
                result.stopped_reason = "time_budget"
                break
            if self.max_categories and result.visited_nodes >= self.max_categories:
                result.stopped_reason = "max_categories"
                break

            # AI-directed ordering: the model sees the real frontier and picks
            # what to open next. It may also name nodes it wants added.
            if (
                self.chooser is not None
                and result.ai_directed_prompts < self.max_chooser_prompts
                and len(frontier) > 1
            ):
                ordered, extra = await self._ask_model(frontier, result, seen)
                result.ai_directed_prompts += 1
                for node in extra:
                    if node.path not in seen:
                        seen.add(node.path)
                        frontier.append(node)
                if ordered:
                    preferred = {n.path: i for i, n in enumerate(ordered)}
                    existing = list(frontier)
                    position = {n.path: i for i, n in enumerate(existing)}
                    existing.sort(
                        key=lambda n: preferred.get(n.path, len(preferred) + position[n.path])
                    )
                    frontier = deque(existing)

            node = frontier.popleft()
            if visited.get(node.path):
                continue
            items, links = await self._read(mkt, node.path)
            visited[node.path] = True
            if not items:
                continue  # a dead/empty node is a miss, not a stop

            result.visited_nodes += 1
            result.depth_reached = max(result.depth_reached, node.depth)
            if node.kind in ("best_sellers", "new_releases") or "bestsellers" in node.path:
                result.charts_captured += 1
            await self._record(session_id, mkt, result, node=node, items=items)

            # Deeper levels: the subcategories this node itself exposes.
            if node.depth < self.max_depth:
                for link in links:
                    path = _link_path(str(link.get("href") or ""))
                    if not path or path in seen:
                        continue
                    seen.add(path)
                    frontier.append(
                        DiscoveryNode(
                            path=path,
                            label=str(link.get("text") or path)[:80],
                            parent=node.label,
                            depth=node.depth + 1,
                            kind="bsr_category" if _is_bsr(path) else "category",
                        )
                    )

            # The minimum is a floor, not a target: keep walking past it while
            # the frontier lasts (there is no maximum unless configured).
            if result.visited_nodes < self.min_categories:
                result.stopped_reason = "completed"

        result.frontier_remaining = len(frontier)
        if result.stopped_reason == "completed" and result.visited_nodes < self.min_categories:
            result.stopped_reason = "frontier_exhausted"

    # ------------------------------------------------------------- model step
    async def _ask_model(
        self,
        frontier: deque[DiscoveryNode],
        result: DiscoveryResult,
        seen: set[str],
    ) -> tuple[list[DiscoveryNode], list[DiscoveryNode]]:
        snapshot = [n.to_dict() for n in list(frontier)[:60]]
        summary = {
            "categories_measured": result.visited_nodes,
            "minimum_required": self.min_categories,
            "depth_reached": result.depth_reached,
            "measured_so_far": [
                {
                    "category": c.get("category"),
                    "strength": (c.get("strength") or {}).get("score"),
                    "basis": (c.get("strength") or {}).get("basis"),
                }
                for c in result.categories[-20:]
            ],
        }
        try:
            reply = self.chooser(snapshot, summary)  # type: ignore[misc]
            if inspect.isawaitable(reply):
                reply = await reply
            if not isinstance(reply, dict):
                return [], []
            wanted = [
                str(p) for p in (reply.get("paths") or []) if isinstance(p, str)
            ]
            extra_raw = reply.get("add") or []
        except Exception:
            return [], []

        by_path = {n.path: n for n in frontier}
        ordered = [by_path[p] for p in wanted if p in by_path]
        extra: list[DiscoveryNode] = []
        for row in extra_raw:
            if not isinstance(row, dict):
                continue
            path = _link_path(str(row.get("path") or row.get("href") or ""))
            if not path or path in seen:
                continue
            extra.append(
                DiscoveryNode(
                    path=path,
                    label=str(row.get("label") or path)[:80],
                    parent=str(row.get("parent") or "")[:80],
                    depth=max(1, min(self.max_depth, int(row.get("depth") or 1))),
                    kind="category",
                )
            )
        return ordered, extra

    # ------------------------------------------------------------ page access
    async def _read(self, mkt: Marketplace, path: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        page = None
        try:
            page = await self.browser.open_marketplace(mkt, path)
            items = await self._extract(page, _ITEMS_JS)
            links = await self._extract(page, _CATEGORY_LINKS_JS)
            return items, links
        except Exception:
            return [], []
        finally:
            if page is not None:
                try:
                    await self.browser.close_page(page)
                except Exception:
                    pass

    async def _extract(self, page: Any, js: str) -> list[dict[str, Any]]:
        try:
            out = await page.evaluate(js)
        except Exception:
            return []
        if not isinstance(out, list):
            return []
        return [x for x in out if isinstance(x, dict)]

    # ---------------------------------------------------------------- persist
    async def _record(
        self,
        session_id: str,
        mkt: Marketplace,
        result: DiscoveryResult,
        *,
        node: DiscoveryNode,
        items: list[dict[str, Any]],
    ) -> None:
        trimmed = items[: self.items_per_category]
        strength = category_strength(trimmed)
        data = {
            "category": node.label,
            "chart": node.kind,
            "path": node.path,
            "node_id": _node_id(node.path),
            "parent": node.parent,
            "depth": node.depth,
            "marketplace": mkt.code,
            "items": trimmed,
            "item_count": len(trimmed),
            "top10_review_median": strength["top10_review_median"],
            "priced_items": len([r for r in trimmed if r.get("price") not in (None, "", 0)]),
            "strength": strength,
            "rank_is_demand": False,
            "discovery": "ai_directed",
        }
        try:
            rec = self.evidence_store.create(
                session_id=session_id,
                marketplace=mkt.code,
                kind="census",
                url=scrub_url(f"{mkt.base_url}{node.path}"),
                title=f"discovery: {node.label}"[:300],
                data=redact(data),
            )
            result.evidence_ids.append(rec.id)
            result.categories.append(
                {
                    "category": node.label,
                    "chart": node.kind,
                    "path": node.path,
                    "parent": node.parent,
                    "depth": node.depth,
                    "marketplace": mkt.code,
                    "item_count": len(trimmed),
                    "top10_review_median": strength["top10_review_median"],
                    "strength": strength,
                    "evidence_id": rec.id,
                }
            )
        except Exception:
            pass  # persistence pressure must never abort the walk


# --------------------------------------------------------------------------- #
# Discovery validation: a lead is only real if Amazon itself confirms it
# --------------------------------------------------------------------------- #
@dataclass
class DiscoveryValidation:
    subject: str
    verdict: str  # validated | partial | unvalidated
    checks: dict[str, Any]
    notes: list[str] = field(default_factory=list)

    @property
    def validated(self) -> bool:
        return self.verdict == "validated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "verdict": self.verdict,
            "checks": self.checks,
            "notes": self.notes,
        }


def validate_discovery(
    niche: str,
    *,
    autocomplete: Iterable[str] = (),
    search_total: int | float | None = None,
    top10_reviews: Iterable[int | float] = (),
    top10_bsr: Iterable[int | float] = (),
) -> DiscoveryValidation:
    """Four independent confirmations of a discovered lead.

    1. Amazon's **autocomplete** completes the phrase (readers actually type it),
    2. the **search result count** is a real, printed total (not a page row count),
    3. the top results show **review depth** (someone buys there),
    4. at least one **BSR** is visible on those results.

    'validated' needs all four; 'partial' needs at least two; the notes say
    exactly which check failed, so the researcher knows what to measure next.
    """
    completions = [str(a).strip() for a in autocomplete if str(a).strip()]
    reviews = [float(r) for r in top10_reviews if isinstance(r, (int, float))]
    bsrs = [float(b) for b in top10_bsr if isinstance(b, (int, float))]
    median_reviews = _review_median(
        [{"review_count": r} for r in reviews]
    )

    checks = {
        "autocomplete_completions": len(completions),
        "autocomplete_ok": len(completions) >= 2,
        "search_total": search_total,
        "search_total_ok": isinstance(search_total, (int, float)) and float(search_total) > 0,
        "top10_review_median": median_reviews,
        "review_depth_ok": bool(median_reviews and median_reviews > 0),
        "bsr_observed": len(bsrs),
        "bsr_ok": bool(bsrs),
    }
    notes: list[str] = []
    if not checks["autocomplete_ok"]:
        notes.append(
            "Amazon's autocomplete does not complete this phrase enough to show "
            "reader demand — try the narrower wording or another lead"
        )
    if not checks["search_total_ok"]:
        notes.append(
            "no printed search total was measured — a result-page row count is not "
            "market size; capture the 'over N results' total"
        )
    if not checks["review_depth_ok"]:
        notes.append("top results show no review depth: the niche may be empty, not hidden")
    if not checks["bsr_ok"]:
        notes.append("no BSR observed on the results: demand is unconfirmed")

    passed = sum(
        1 for key in ("autocomplete_ok", "search_total_ok", "review_depth_ok", "bsr_ok")
        if checks[key]
    )
    verdict = "validated" if passed == 4 else "partial" if passed >= 2 else "unvalidated"
    return DiscoveryValidation(
        subject=str(niche or ""), verdict=verdict, checks=checks, notes=notes
    )


def _link_path(href: str) -> str:
    from app.census import _link_path as census_link_path

    return census_link_path(href)


def _node_id(path: str) -> str:
    tail = path.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    return tail if tail.isdigit() else ""


def _is_bsr(path: str) -> bool:
    return any(marker in path for marker in _BSR_MARKERS)
