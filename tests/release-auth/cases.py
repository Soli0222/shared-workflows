"""Guard the v2 keyless release and explicit-tag publishing contracts."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


class ReleaseAuthTest(unittest.TestCase):
    def test_no_app_keys_in_reusable_workflows(self):
        for path in WORKFLOWS.glob("*.yaml"):
            if path.name == "test.yaml":
                continue
            text = path.read_text()
            for forbidden in ("RENOVATE_", "create-github-app-token", "APP_TOKEN", "secrets.PRIVATE_KEY"):
                with self.subTest(path=path.name, forbidden=forbidden):
                    self.assertNotIn(forbidden, text)

    def test_release_creation_never_creates_pull_requests(self):
        for name in ("release-please.yaml", "release-pipeline.yaml"):
            text = (WORKFLOWS / name).read_text()
            self.assertIn("skip-github-pull-request: true", text)
            self.assertIn("token: ${{ github.token }}", text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", (WORKFLOWS / "release-pipeline.yaml").read_text())

    def test_goreleaser_uses_explicit_tag_and_scoped_deploy_key(self):
        text = (WORKFLOWS / "goreleaser.yaml").read_text()
        self.assertIn("ref: refs/tags/${{ inputs.tag }}", text)
        self.assertIn("HOMEBREW_TAP_PRIVATE_KEY: ${{ secrets.HOMEBREW_TAP_PRIVATE_KEY }}", text)
        self.assertIn('gh release view "$GORELEASER_CURRENT_TAG"', text)
        self.assertNotIn("if: github.event_name", text)
        self.assertFalse((WORKFLOWS / "weekly-merge.yaml").exists())


if __name__ == "__main__":
    unittest.main()
