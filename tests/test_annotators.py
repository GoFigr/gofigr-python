"""\
Unit tests for annotators that need no server.
"""
import unittest
from unittest.mock import MagicMock, patch

from gofigr import annotators
from gofigr.annotators import GitAnnotator


class TestGitAnnotatorWithoutGitPython(unittest.TestCase):
    """GitPython is an optional dependency: without it the annotator must skip, not fail."""

    def test_skips_when_gitpython_is_missing(self):
        revision = MagicMock()
        revision.metadata = {}

        with patch.object(annotators, "git", None):
            result = GitAnnotator().annotate(revision)

        self.assertIs(result, revision)
        self.assertNotIn("git", revision.metadata)


if __name__ == "__main__":
    unittest.main()
