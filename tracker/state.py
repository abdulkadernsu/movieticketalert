"""Remembers which alerts were already sent, so nothing is sent twice.

On your own PC the memory is a local JSON file. On GitHub Actions every run starts on a
blank machine, so the memory lives in a state.json file on a separate branch of the repo.
"""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request

from .config import Config


class MemoryStore:
    def __init__(self, data: dict | None = None):
        self.data = data or {}
        self.saves = 0

    def load(self) -> dict:
        return json.loads(json.dumps(self.data))

    def save(self, data: dict) -> None:
        self.data = json.loads(json.dumps(data))
        self.saves += 1


class FileStore:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.replace(tmp, self.path)


class GitHub:
    """The few GitHub API calls the tracker needs, using the workflow's own token."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{self.cfg.github_api}/repos/{self.cfg.github_repo}{path}",
            data=data, method=method, headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.cfg.github_token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "movie-ticket-tracker",
            })
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None

    def start_next_run(self) -> None:
        """Queue the next tracker run so watching continues when this run ends."""
        self.request("POST", f"/actions/workflows/{self.cfg.workflow_file}/dispatches",
                     {"ref": self.cfg.workflow_ref, "inputs": {"chained": "true"}})

    def disable_workflow(self) -> None:
        self.request("PUT", f"/actions/workflows/{self.cfg.workflow_file}/disable")


class GitHubStore:
    FILE = "state.json"

    def __init__(self, github: GitHub):
        self.github = github
        self.branch = github.cfg.state_branch
        self.sha: str | None = None

    def load(self) -> dict:
        try:
            found = self.github.request("GET", f"/contents/{self.FILE}?ref={self.branch}")
        except urllib.error.HTTPError as error:
            if error.code == 404:  # no branch or no file yet: nothing has been sent
                return {}
            raise
        self.sha = found.get("sha")
        data = json.loads(base64.b64decode(found.get("content", "")).decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}

    def _ensure_branch(self) -> None:
        try:
            self.github.request("GET", f"/git/ref/heads/{self.branch}")
            return
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        default = self.github.request("GET", "")["default_branch"]
        head = self.github.request("GET", f"/git/ref/heads/{default}")["object"]["sha"]
        self.github.request("POST", "/git/refs",
                            {"ref": f"refs/heads/{self.branch}", "sha": head})

    def save(self, data: dict) -> None:
        self._ensure_branch()
        body = {
            "message": "Update tracker state",
            "branch": self.branch,
            "content": base64.b64encode(
                json.dumps(data, indent=2, sort_keys=True).encode("utf-8")).decode("ascii"),
        }
        if self.sha:
            body["sha"] = self.sha
        try:
            result = self.github.request("PUT", f"/contents/{self.FILE}", body)
        except urllib.error.HTTPError as error:
            if error.code not in (409, 422):
                raise
            # Our copy of the file's version is stale: refresh it and try once more.
            found = self.github.request("GET", f"/contents/{self.FILE}?ref={self.branch}")
            body["sha"] = found.get("sha")
            result = self.github.request("PUT", f"/contents/{self.FILE}", body)
        self.sha = (result or {}).get("content", {}).get("sha", self.sha)
