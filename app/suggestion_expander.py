"""Shopperwords: the Firefox Amazon suggestion expander.

Camoufox runs Firefox add-ons. Mozilla Add-ons has no free build of the
Chrome extension called "AMZ Suggestion Expander" (the Firefox listing with
that name is a paid Bing popup). The working Firefox add-on that expands
Amazon's search suggestions is **Shopperwords: Amazon/eBay Suggestion
Expander** by SlashTools. It needs no account and no login.

This module wires it into the same add-on lifecycle as KDSpy and Scrivy Book
Scout: bundled XPI (vendor/sw-amazon-suggestion-expander.xpi), AMO URL pinned
in config, validated before install, loaded by Camoufox at launch. The
autocomplete action waits for its shadow-root panel to render before taking
a screenshot.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.browser_store import EXT_INSTALLED, EXT_VALIDATED, ExtensionStore
from app.config import Config
from app.firefox_addon import ExtensionInstallError, FirefoxAddonManager

SUGGESTION_EXPANDER_ADDON_NAME = "sw-amazon-suggestion-expander"
SUGGESTION_EXPANDER_DIRNAME = "sw-amazon-suggestion-expander"

# The add-on mounts an open shadow root on this host element.
EXPANDER_ROOT_SELECTOR = "#shopperwords-root"


class SuggestionExpanderManager(FirefoxAddonManager):
    """Installs and validates the hardcoded Amazon suggestion expander."""

    def __init__(self, config: Config, store: ExtensionStore) -> None:
        super().__init__(
            config,
            store,
            name=SUGGESTION_EXPANDER_ADDON_NAME,
            label="Shopperwords (Amazon Suggestion Expander)",
            profile="kdspy",
            addon_path=config.suggestion_expander_firefox_path,
            min_version=lambda: config.suggestion_expander_expected_min_version,
            amo_url=lambda: config.suggestion_expander_amo_url,
        )

    @property
    def bundled_xpi(self) -> Path:
        return Path(self.config.suggestion_expander_bundled_xpi)

    def install_bundled(self) -> Any:
        path = self.bundled_xpi
        if not path.is_file():
            raise ExtensionInstallError(
                f"the bundled suggestion expander package is missing at {path} — "
                "reinstall from Mozilla Add-ons instead"
            )
        return self.install_firefox_xpi(path.read_bytes())

    def ensure_installed(self) -> bool:
        """Install the hardcoded, no-login add-on unless already present.

        Never raises: a failure is recorded in the add-on state and the
        autocomplete action reports a precise error instead of silently
        capturing without expanded suggestions.
        """
        try:
            state = self.validate_installation()
        except Exception:
            state = None
        if state is not None and state.status in (EXT_VALIDATED, EXT_INSTALLED):
            return True
        try:
            self.install_bundled()
            return True
        except Exception:
            return False
