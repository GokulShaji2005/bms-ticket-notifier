"""
Minimal GitHub REST client for the control panel.

Needs a fine-grained personal access token limited to this one repository
with: Variables (read and write), Actions (read and write), Contents (read).

Manual check from a terminal:
    GITHUB_TOKEN=... GITHUB_REPO=owner/name uv run python -m ui.github_api status
"""

import json
import os
import re
import sys

import requests

API = "https://api.github.com"
TIMEOUT = (10, 20)

REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
VAR_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
WORKFLOW_RE = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")

STATUS_HINTS = {
    401: "token expired or invalid",
    403: "token lacks a permission (needs Variables read/write, Actions "
         "read/write, Contents read) or the rate limit was hit",
    404: "not found (check GITHUB_REPO and that the token can access it)",
}


class GitHubError(Exception):
    pass


class GitHubClient:
    def __init__(self, token, repo, workflow_file="bms-checker.yml",
                 branch="main", session=None):
        if not token:
            raise GitHubError("GITHUB_TOKEN is empty")
        if not REPO_RE.fullmatch(repo or ""):
            raise GitHubError("GITHUB_REPO must look like owner/name")
        if not WORKFLOW_RE.fullmatch(workflow_file or ""):
            raise GitHubError("WORKFLOW_FILE must be a file name like bms-checker.yml")
        if not BRANCH_RE.fullmatch(branch or "") or ".." in branch:
            raise GitHubError("GITHUB_BRANCH is not a valid branch name")
        self._token = token
        self.repo = repo
        self.workflow_file = workflow_file
        self.branch = branch
        self._session = session or requests.Session()
        self._session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bms-ticket-notifier-control-panel",
        })

    # ── plumbing ──────────────────────────────────────────────────────
    def _request(self, method, path, ok=(200,), **kwargs):
        url = f"{API}/repos/{self.repo}{path}"
        try:
            resp = self._session.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as e:
            raise GitHubError(f"GitHub request failed ({type(e).__name__})") from None
        if resp.status_code not in ok:
            raise GitHubError(self._describe(resp))
        return resp

    def _describe(self, resp):
        message = ""
        try:
            message = str(resp.json().get("message", ""))
        except (ValueError, AttributeError):
            pass
        hint = STATUS_HINTS.get(resp.status_code, "")
        text = f"GitHub {resp.status_code}: " + "; ".join(
            p for p in (hint, message[:200]) if p)
        return text.replace(self._token, "***")

    def _var_path(self, name):
        if not VAR_RE.fullmatch(name or ""):
            raise GitHubError(f"invalid variable name {name!r}")
        return f"/actions/variables/{name}"

    def _workflow_path(self, suffix=""):
        return f"/actions/workflows/{self.workflow_file}{suffix}"

    # ── repository variables ──────────────────────────────────────────
    def get_variables(self):
        resp = self._request("GET", "/actions/variables", params={"per_page": 30})
        return {v["name"]: v.get("value", "")
                for v in resp.json().get("variables", [])}

    def set_variable(self, name, value):
        """Updates a variable, creating it if it does not exist yet.
        GitHub rejects empty values, so use delete_variable() for those."""
        path = self._var_path(name)
        body = {"name": name, "value": value}
        try:
            self._request("PATCH", path, ok=(204,), json=body)
        except GitHubError as e:
            if not str(e).startswith("GitHub 404"):
                raise
            self._request("POST", "/actions/variables", ok=(201,), json=body)

    def delete_variable(self, name):
        self._request("DELETE", self._var_path(name), ok=(204, 404))

    # ── workflow ──────────────────────────────────────────────────────
    def get_workflow_state(self):
        """active, disabled_manually, disabled_inactivity, ..."""
        return self._request("GET", self._workflow_path()).json().get("state", "unknown")

    def enable_workflow(self):
        self._request("PUT", self._workflow_path("/enable"), ok=(204,))

    def disable_workflow(self):
        self._request("PUT", self._workflow_path("/disable"), ok=(204,))

    def run_now(self):
        try:
            self._request("POST", self._workflow_path("/dispatches"), ok=(204,),
                          json={"ref": self.branch})
        except GitHubError as e:
            if str(e).startswith("GitHub 422"):
                raise GitHubError(f"{e} (is the checker turned on?)") from None
            raise

    def recent_runs(self, n=5):
        resp = self._request("GET", self._workflow_path("/runs"),
                             params={"per_page": n, "exclude_pull_requests": "true"})
        return [{
            "created_at": r.get("created_at", ""),
            "event": r.get("event", ""),
            "status": r.get("status", ""),
            "conclusion": r.get("conclusion") or "",
            "url": r.get("html_url", ""),
        } for r in resp.json().get("workflow_runs", [])]

    # ── checker state ─────────────────────────────────────────────────
    def read_state_file(self, path="bms_state.json"):
        """Parsed bms_state.json from the branch, or {} if missing/invalid."""
        resp = self._request("GET", f"/contents/{path}", ok=(200, 404),
                             params={"ref": self.branch},
                             headers={"Accept": "application/vnd.github.raw+json"})
        if resp.status_code == 404:
            return {}
        try:
            data = json.loads(resp.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


def _cli(argv):
    if argv[1:] != ["status"]:
        print("usage: python -m ui.github_api status")
        return 2
    try:
        client = GitHubClient(os.getenv("GITHUB_TOKEN", ""), os.getenv("GITHUB_REPO", ""),
                              os.getenv("WORKFLOW_FILE", "bms-checker.yml"),
                              os.getenv("GITHUB_BRANCH", "main"))
        print(f"Workflow state: {client.get_workflow_state()}")
        print("Variables:")
        for k, v in sorted(client.get_variables().items()):
            print(f"  {k} = {v}")
        print("Recent runs:")
        for r in client.recent_runs(5):
            print(f"  {r['created_at']}  {r['event']:<17} {r['conclusion'] or r['status']}")
        state = client.read_state_file()
        print(f"bms_state.json: version {state.get('version')}, "
              f"dates {list(state.get('dates', {}))}")
    except GitHubError as e:
        print(f"Error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
