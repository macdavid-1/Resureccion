"""AMZ Suggestion Expander: the official Chrome extension, sideloaded.

The owner wants the exact Chrome Web Store extension "AMZ Suggestion
Expander" (ID cpeaihkccbeemkfefcapijechkbfjlhb, version 2.1.55). Camoufox is
Firefox, so the extension cannot be installed from the Chrome Web Store. The
bundled XPI (vendor/amz-suggestion-expander.xpi) is the official CRX unpacked
and made loadable as a Firefox add-on:

- Firefox has no MV3 background service workers: ``background.scripts`` lists
  md5.min.js then background.js as an event page, and the service worker's
  ``importScripts()`` call stays only as a guarded fallback;
- ``host_permissions`` use full match patterns and cover the completion API
  and the extension's own endpoints;
- the content script's marketplace map covers every marketplace
  Resurrección supports;
- the install-time onboarding/registration tabs are suppressed because the
  research browser is unattended and incognito.

The suggestion and column logic is the official extension code. It needs no
account and no login, so it is hardcoded and installed on boot. The
autocomplete action waits for its expanded columns (Keywords Before /
Keywords After / Keywords Between) to load before every screenshot.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.browser_store import EXT_FAILED, EXT_INSTALLED, EXT_VALIDATED, ExtensionStore
from app.config import Config
from app.firefox_addon import ExtensionInstallError, FirefoxAddonManager

SUGGESTION_EXPANDER_ADDON_NAME = "amz-suggestion-expander"
SUGGESTION_EXPANDER_DIRNAME = "amz-suggestion-expander"

# The extension injects these nodes into the Amazon page. The tooltip/wait
# nodes prove the content script is live; the column host proves the expanded
# suggestions have rendered.
EXPANDER_MARKER_SELECTORS = (
    "#aseFloatingTooltip",
    "#aseWaitMessage",
    "#ase-col1",
)
EXPANDER_PANEL_SELECTOR = "#ase-col1"
EXPANDER_ROW_SELECTOR = "#ase-col1 .ase-suggestion"


class SuggestionExpanderManager(FirefoxAddonManager):
    """Installs and validates the hardcoded AMZ Suggestion Expander."""

    def __init__(self, config: Config, store: ExtensionStore) -> None:
        super().__init__(
            config,
            store,
            name=SUGGESTION_EXPANDER_ADDON_NAME,
            label="AMZ Suggestion Expander",
            profile="kdspy",
            addon_path=config.suggestion_expander_firefox_path,
            min_version=lambda: config.suggestion_expander_expected_min_version,
        )

    @property
    def bundled_xpi(self) -> Path:
        return Path(self.config.suggestion_expander_bundled_xpi)

    def install_bundled(self) -> Any:
        path = self.bundled_xpi
        if not path.is_file():
            raise ExtensionInstallError(
                f"the bundled AMZ Suggestion Expander package is missing at "
                f"{path} — restore vendor/amz-suggestion-expander.xpi"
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
        except Exception as exc:
            # Keep a visible reason in the durable state (validate_installation
            # alone only says "not installed"). Boot and research can then
            # report the real problem.
            try:
                self.store.upsert(
                    self.name,
                    self.profile,
                    status=EXT_FAILED,
                    path=str(self.firefox_addon_path),
                    detail={"error": f"bundled install failed: {exc}"},
                )
            except Exception:
                pass
            return False
