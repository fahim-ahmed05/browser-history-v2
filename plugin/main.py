from flox import Flox, ICON_HISTORY, ICON_BROWSER, ICON_FILE, ICON_PROGRAM
import pyperclip
import browsers
from urllib.parse import urlparse
import platform
import shutil
import time
import os
import subprocess
from pathlib import Path

# Constants
HISTORY_GLYPH = ""
CUSTOM_PROFILE = "custom profile"


class BrowserHistory(Flox):

    def __init__(self):
        super().__init__()

        # Get the exact Flow Launcher Settings/Plugins/BrowserHistory folder
        self.cache_dir = Path(self.settings_path).parent / "Cache"

        current_pc = platform.node()
        saved_pc = self.settings.get("last_computer_name", "")
        keep_cache = self.settings.get("keep_history_cache", False)

        # If the computer name changed (e.g., Portable mode moved to a new PC), wipe the cache
        if current_pc != saved_pc:
            if not keep_cache:
                if self.cache_dir.exists():
                    shutil.rmtree(self.cache_dir, ignore_errors=True)
            self.settings["last_computer_name"] = current_pc

        # Ensure the cache directory exists for this session
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        # Garbage collection for old caches
        current_time = time.time()
        last_cleanup = self.settings.get("last_cache_cleanup", 0)
        if current_time - last_cleanup > 86400:  # Check once every 24 hours
            for cache_file in self.cache_dir.iterdir():
                if cache_file.is_file():
                    if current_time - cache_file.stat().st_mtime > (7 * 86400):
                        try:
                            cache_file.unlink()
                        except OSError:
                            pass
            self.settings["last_cache_cleanup"] = current_time

        # Read the unified dropdown
        self.default_browser = self.settings.get(
            "default_browser", "All Browsers"
        ).lower()
        self.all_browsers_history = self.default_browser == "all browsers"

        custom_profile_path = self.settings.get("custom_profile_path", "")
        self.custom_paths = [
            p.strip() for p in custom_profile_path.split(",") if p.strip()
        ]
        self.history_limit = int(self.settings.get("history_limit", 1000))
        self.max_ui_results = int(self.settings.get("max_ui_results", 500))

        # Determine profile handling from the new dropdown setting
        profile_mode = self.settings.get("profile_search_mode", "Active Profile")
        self.search_all_profiles = profile_mode == "All Profiles"
        self.profile_last_updated = profile_mode == "Active Profile"

        blocked_domains_str = self.settings.get("blocked_domains") or ""
        self.blocked_domains = [
            domain.strip().lower()
            for domain in blocked_domains_str.split(",")
            if domain.strip()
        ]
        self.init_error = None

        # Initialize browser(s) array uniformly
        self.browsers = []

        if self.all_browsers_history:
            browser_names = (
                list(browsers.CHROMIUM_PROFILE_BASES.keys())
                + list(browsers.FIREFOX_BASES.keys())
                + list(browsers.FIXED_PATHS.keys())
            )
        else:
            browser_names = [self.default_browser]

        for browser_name in browser_names:
            # Handle the manual custom profile choice robustly
            if browser_name == CUSTOM_PROFILE:
                if not self.custom_paths:
                    self.init_error = (
                        "We couldn't find your custom profile folder. "
                        "Check the path in Flow Launcher settings."
                    )
                    continue
                for c_path in self.custom_paths:
                    try:
                        if self.search_all_profiles:
                            profiles = browsers.get_all_profiles(
                                browser_name,
                                self.cache_dir,
                                custom_profile_path=c_path,
                            )
                            if profiles:
                                self.browsers.extend(profiles)
                        else:
                            b = browsers.get(
                                browser_name,
                                self.cache_dir,
                                custom_profile_path=c_path,
                                profile_last_updated=self.profile_last_updated,
                            )
                            if b:
                                self.browsers.append(b)
                    except Exception:
                        self.init_error = (
                            "We couldn't find your custom profile folder. "
                            "Check the path in Flow Launcher settings."
                        )
                continue

            # Auto-detect standard profiles or search all
            try:
                if self.search_all_profiles:
                    self.browsers.extend(
                        browsers.get_all_profiles(browser_name, self.cache_dir)
                    )
                else:
                    b = browsers.get(
                        browser_name,
                        self.cache_dir,
                        profile_last_updated=self.profile_last_updated,
                    )
                    if b:
                        self.browsers.append(b)
            except Exception:
                self.init_error = (
                    f"We couldn't find {browsers.display_name(browser_name)}'s history. "
                    "Make sure it's installed and has been used at least once."
                )

        # In "All Browsers" mode, if a custom path is ALSO provided, append it
        if self.all_browsers_history and self.custom_paths:
            for c_path in self.custom_paths:
                try:
                    if self.search_all_profiles:
                        b_custom_list = browsers.get_all_profiles(
                            CUSTOM_PROFILE,
                            self.cache_dir,
                            custom_profile_path=c_path,
                        )
                        self.browsers.extend(b_custom_list)
                    else:
                        b_custom = browsers.get(
                            CUSTOM_PROFILE,
                            self.cache_dir,
                            custom_profile_path=c_path,
                            profile_last_updated=self.profile_last_updated,
                        )
                        if b_custom:
                            self.browsers.append(b_custom)
                except Exception:
                    pass  # Fail silently for the background custom injection so that don't block normal browsers

        # Different browser variants can resolve to the same profile database path.
        # Keep only the first instance per resolved DB path to avoid duplicate reads/caches.
        unique_browsers = []
        seen_db_paths = set()
        for browser in self.browsers:
            try:
                db_key = str(browser.database_path.resolve()).lower()
            except Exception:
                db_key = str(browser.database_path).lower()

            if db_key in seen_db_paths:
                continue

            seen_db_paths.add(db_key)
            unique_browsers.append(browser)

        self.browsers = unique_browsers

        if not self.browsers and not self.init_error:
            self.init_error = (
                "No browsing history found yet. Open a browser, visit a page, then try again."
            )

    def query(self, query):
        if not self.browsers:
            self.add_item(
                title="Browser history not available",
                subtitle=self.init_error or "No browsing history found yet. Try again soon.",
            )
            return

        try:
            source_items = self._get_combined_history(query)

            if getattr(self, "_warnings", None):
                self.add_item(
                    title="History couldn't load for some browsers",
                    subtitle="; ".join(self._warnings)[:150],
                    icon=ICON_BROWSER,
                )

            for idx, item in enumerate(source_items):
                time_str = item.timestamp().strftime("%b %d, %Y %I:%M %p")

                self.add_item(
                    title=item.title,
                    subtitle=f"[{time_str}] {item.url}",
                    icon=ICON_HISTORY,
                    glyph=HISTORY_GLYPH,
                    method=self.browser_open,
                    parameters=[item.url],
                    context=[item.title, item.url],
                )
        except Exception:
            self.add_item(
                title="Something went wrong",
                subtitle=browsers.friendly_generic_error(),
            )

    def _get_combined_history(self, query):
        combined_history = []
        locked_browsers = []
        other_warnings = []

        for browser in self.browsers:
            try:
                combined_history.extend(
                    browser.history(
                        search_term=query,
                        limit=self.history_limit,
                        blocked_domains=self.blocked_domains,
                    )
                )
            except FileNotFoundError:
                continue
            except browsers.HistoryUnavailable:
                locked_browsers.append(browsers.display_name(browser.name))
                continue
            except OSError:
                other_warnings.append(
                    f"{browsers.display_name(browser.name)} couldn't be loaded right now."
                )
                continue

        self._warnings = []
        if locked_browsers:
            self._warnings.append(browsers.friendly_lock_message(locked_browsers))
        self._warnings.extend(other_warnings)

        seen_urls = set()
        unique_history = []
        for item in combined_history:
            if item.url not in seen_urls:
                unique_history.append(item)
                seen_urls.add(item.url)

        unique_history.sort(key=lambda x: x.normalized_time(), reverse=True)

        return unique_history[: self.max_ui_results]

    def context_menu(self, data):
        self.add_item(
            title="Open in Default Browser",
            subtitle=data[0],
            icon=ICON_BROWSER,
            method=self.browser_open,
            parameters=[data[1]],
        )
        self.add_item(
            title="Copy to Clipboard",
            subtitle=data[1],
            icon=ICON_FILE,
            method=self.copy_to_clipboard,
            parameters=[data[1]],
        )
        self.add_item(
            title="Open with Browser Tamer",
            subtitle=data[0],
            icon=ICON_PROGRAM,
            method=self.open_with_bt,
            parameters=[data[1]],
        )

    def copy_to_clipboard(self, data):
        pyperclip.copy(data)
        self.show_msg("Copied!", f"{data}")

    def open_with_bt(self, data):
        bt_exe = Path(os.environ["LOCALAPPDATA"]) / "BrowserTamer" / "bt.exe"
        if not bt_exe.exists():
            self.show_msg("Browser Tamer not found", str(bt_exe))
            return
        try:
            subprocess.Popen(
                [str(bt_exe), "pick", data],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            self.show_msg(
                "Browser Tamer", "Browser Tamer couldn't be opened. Make sure it's installed."
            )

    def run(self):
        pass


if __name__ == "__main__":
    BrowserHistory().run()
