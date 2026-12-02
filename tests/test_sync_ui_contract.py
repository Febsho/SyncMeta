"""Small regression checks for the sync flow's visible safety contract."""

from pathlib import Path
import unittest


TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "index.html"


class SyncUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = TEMPLATE.read_text(encoding="utf-8")

    def test_preview_and_write_actions_are_distinguishable(self) -> None:
        self.assertIn("Preview all (no provider writes)", self.html)
        self.assertIn("Sync all (writes)", self.html)
        self.assertIn("Preview changes (no provider writes)", self.html)
        self.assertIn("Apply sync (writes)", self.html)
        self.assertIn("Show planned additions and removals without writing to connected services", self.html)

    def test_watchlist_direction_and_removal_mode_are_explained(self) -> None:
        self.assertIn("Read from · source", self.html)
        self.assertIn("Write to · destinations", self.html)
        self.assertIn("Selected destinations can be changed by a sync.", self.html)
        self.assertIn("Safe default: existing extra titles on destinations are preserved.", self.html)
        self.assertIn("Removal enabled.", self.html)
        self.assertIn("Run a read-only preview first.", self.html)

    def test_tmdb_key_removal_is_explicit_and_scoped(self) -> None:
        self.assertIn("id=\"btn-tmdb-save\"", self.html)
        self.assertIn("apiPost('/api/profile/tmdb/save', { api_key: apiKey })", self.html)
        self.assertIn("Enter a key or token to save.", self.html)
        self.assertIn("Remove saved TMDB key?", self.html)
        self.assertIn("This does not change your sync routes.", self.html)
        self.assertIn("provider !== 'pmdb'", self.html)
        self.assertIn("provider === 'tmdb' ? 'Remove key' : 'Disconnect'", self.html)

    def test_responsive_and_reduced_motion_support_remains_present(self) -> None:
        self.assertIn("@media(max-width:600px)", self.html)
        self.assertIn(":focus-visible", self.html)
        self.assertIn("prefers-reduced-motion:reduce", self.html)


if __name__ == "__main__":
    unittest.main()
