"""The in-memory GitHub now ships as dance_github.fake, so programs built on
dance-github can test against it too."""

from dance_github.fake import FakeGitHub, _sha  # noqa: F401
