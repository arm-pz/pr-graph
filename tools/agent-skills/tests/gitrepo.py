"""A throwaway git repository for tests that read code through git."""
import subprocess
from pathlib import Path


class GitRepoMixin:
    """Gives a TestCase `self.dir` helpers. Call `init_repo(path)` from setUp."""

    def init_repo(self, path):
        self.dir = path
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.dir, *args], check=True, capture_output=True, text=True).stdout

    def write(self, name, text):
        path = Path(self.dir, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
