import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from plugin import browsers as browser_module
from plugin.browsers import (
    Browser,
    CHROMIUM_QUERY,
    FIREFOX_QUERY,
    HistoryUnavailable,
    friendly_lock_message,
)


class BrowserCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        browser_module._LOCKED_UNTIL.clear()

    def assert_database_is_valid(self, database: Path) -> None:
        connection = sqlite3.connect(database)
        try:
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )
        finally:
            connection.close()

    def create_browser(self, root: Path) -> Browser:
        profile = root / "Profile"
        profile.mkdir()
        database = profile / "History"
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "CREATE TABLE urls (url TEXT, title TEXT, last_visit_time INTEGER)"
            )
            connection.execute(
                "INSERT INTO urls VALUES (?, ?, ?)",
                ("https://example.com", "Example", 13253760000000000),
            )
            connection.commit()
        finally:
            connection.close()

        return Browser(
            "custom profile",
            CHROMIUM_QUERY,
            root / "Cache",
            custom_path=profile,
            db_file="History",
        )

    def create_wal_browser(self, root: Path, exclusive: bool = True) -> Browser:
        profile = root / "Profile"
        profile.mkdir()
        database = profile / "places.sqlite"
        connection = sqlite3.connect(database)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            if exclusive:
                connection.execute("PRAGMA locking_mode=EXCLUSIVE")
            connection.execute(
                "CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT)"
            )
            connection.execute(
                "CREATE TABLE moz_historyvisits (place_id INTEGER, visit_date INTEGER)"
            )
            connection.execute(
                "INSERT INTO moz_places VALUES (1, 'https://old.example', 'Old')"
            )
            connection.execute(
                "INSERT INTO moz_historyvisits VALUES (1, 1325376000000000)"
            )
            connection.commit()
        finally:
            connection.close()

        return Browser(
            "zen",
            FIREFOX_QUERY,
            root / "Cache",
            custom_path=profile,
            db_file="places.sqlite",
        )

    def lock_wal_with_new_row(
        self, database: Path, url: str, exclusive: bool = True
    ) -> sqlite3.Connection:
        connection = sqlite3.connect(database, isolation_level=None)
        if exclusive:
            connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        connection.execute(
            "INSERT INTO moz_places (url, title) VALUES (?, ?)", (url, url)
        )
        connection.execute(
            "INSERT INTO moz_historyvisits (place_id, visit_date) "
            "SELECT id, 1325377000000000 FROM moz_places WHERE url = ?",
            (url,),
        )
        return connection

    def read_urls(self, database: Path) -> list[str]:
        connection = sqlite3.connect(database)
        try:
            return [row[0] for row in connection.execute("SELECT url FROM moz_places")]
        finally:
            connection.close()

    def test_database_is_published_without_temporary_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            browser = self.create_browser(root)
            browser.cache_dir.mkdir()

            cache_path = Path(browser._copy_database())

            self.assertTrue(cache_path.exists())
            self.assertEqual(list(browser.cache_dir.glob("*.tmp*")), [])
            self.assert_database_is_valid(cache_path)

    def test_corrupt_cache_is_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            browser = self.create_browser(root)
            browser.cache_dir.mkdir()
            cache_path = Path(browser._copy_database())
            cache_path.write_bytes(b"not a sqlite database")

            results = browser.history()

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].url, "https://example.com")
            self.assert_database_is_valid(cache_path)

    @patch.object(browser_module, "BACKUP_DEADLINE", 0.2)
    def test_locked_rollback_database_uses_fallback_without_hanging(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            browser = self.create_browser(root)
            browser.cache_dir.mkdir()

            locker = sqlite3.connect(browser.database_path, isolation_level=None)
            locker.execute("BEGIN EXCLUSIVE")
            locker.execute(
                "INSERT INTO urls VALUES (?, ?, ?)",
                ("https://pending.example", "Pending", 1),
            )
            started = time.monotonic()
            try:
                cache_path = Path(browser._copy_database())
            finally:
                locker.execute("ROLLBACK")
                locker.close()

            self.assertLess(time.monotonic() - started, 3.0)
            self.assert_database_is_valid(cache_path)
            self.assertEqual(list(browser.cache_dir.glob("*.tmp*")), [])
            connection = sqlite3.connect(cache_path)
            try:
                urls = [
                    row[0] for row in connection.execute("SELECT url FROM urls")
                ]
            finally:
                connection.close()
            self.assertEqual(urls, ["https://example.com"])

    @patch.object(browser_module, "BACKUP_DEADLINE", 0.2)
    def test_locked_wal_reuses_existing_cache(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            browser = self.create_wal_browser(root)
            browser.cache_dir.mkdir()
            cache_path = Path(browser._copy_database())
            self.assertEqual(self.read_urls(cache_path), ["https://old.example"])

            locker = self.lock_wal_with_new_row(
                browser.database_path, "https://new.example"
            )
            try:
                returned = Path(browser._copy_database())
            finally:
                locker.close()

            self.assertEqual(returned, cache_path)
            self.assertEqual(self.read_urls(returned), ["https://old.example"])
            self.assertEqual(list(browser.cache_dir.glob("*.tmp*")), [])

    @patch.object(browser_module, "BACKUP_DEADLINE", 0.2)
    def test_locked_wal_cold_start_snapshot_includes_wal_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            browser = self.create_wal_browser(root)
            browser.cache_dir.mkdir()

            locker = self.lock_wal_with_new_row(
                browser.database_path, "https://new.example"
            )
            try:
                cache_path = Path(browser._copy_database())
            finally:
                locker.close()

            self.assert_database_is_valid(cache_path)
            self.assertEqual(
                set(self.read_urls(cache_path)),
                {"https://old.example", "https://new.example"},
            )
            rows = browser._read_history(str(cache_path), "", 10, None)
            self.assertEqual(len(rows), 2)
            self.assertEqual(list(browser.cache_dir.glob("*.tmp*")), [])

    def test_healthy_wal_backup_sees_recent_rows(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            browser = self.create_wal_browser(root, exclusive=False)
            browser.cache_dir.mkdir()

            writer = self.lock_wal_with_new_row(
                browser.database_path, "https://new.example", exclusive=False
            )
            try:
                cache_path = Path(browser._copy_database())
            finally:
                writer.close()

            self.assert_database_is_valid(cache_path)
            self.assertEqual(
                set(self.read_urls(cache_path)),
                {"https://old.example", "https://new.example"},
            )

    @patch.object(browser_module, "BACKUP_DEADLINE", 0.2)
    def test_locked_wal_without_usable_cache_raises_friendly_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            browser = self.create_wal_browser(root)
            browser.cache_dir.mkdir()
            locker = self.lock_wal_with_new_row(
                browser.database_path, "https://new.example"
            )
            try:
                with patch.object(
                    browser_module,
                    "_snapshot_via_wal_copy",
                    side_effect=sqlite3.OperationalError("database is locked"),
                ):
                    with self.assertRaises(HistoryUnavailable) as ctx:
                        browser._copy_database()
            finally:
                locker.close()

            message = str(ctx.exception)
            for forbidden in ("SQLITE", "locked", "places.sqlite", "Cache", ":"):
                self.assertNotIn(forbidden, message)
            self.assertEqual(list(browser.cache_dir.glob("*.tmp*")), [])

    def test_friendly_lock_messages_are_non_technical(self) -> None:
        single = friendly_lock_message(["Zen"])
        multiple = friendly_lock_message(["Chrome", "Zen"])
        self.assertIn("Zen", single)
        self.assertIn("again in a moment", single)
        self.assertIn("Chrome and Zen", multiple)
        for message in (single, multiple):
            self.assertNotIn("close", message.lower())
            self.assertNotIn("locked", message.lower())


if __name__ == "__main__":
    unittest.main()
