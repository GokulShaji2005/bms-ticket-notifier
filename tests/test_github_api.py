import json

import pytest
import requests
import responses

from ui.github_api import API, GitHubClient, GitHubError

TOKEN = "github_pat_SECRET123"
REPO = "owner/bms"
BASE = f"{API}/repos/{REPO}"
WF = f"{BASE}/actions/workflows/bms-checker.yml"


@pytest.fixture
def client():
    return GitHubClient(TOKEN, REPO)


@pytest.mark.parametrize("kwargs", [
    {"token": "", "repo": REPO},
    {"token": TOKEN, "repo": "not a repo"},
    {"token": TOKEN, "repo": REPO, "workflow_file": "../x"},
    {"token": TOKEN, "repo": REPO, "branch": "a..b"},
])
def test_constructor_validates(kwargs):
    with pytest.raises(GitHubError):
        GitHubClient(**kwargs)


@responses.activate
def test_headers_sent(client):
    responses.add(responses.GET, WF, json={"state": "active"})
    assert client.get_workflow_state() == "active"
    h = responses.calls[0].request.headers
    assert h["Authorization"] == f"Bearer {TOKEN}"
    assert h["X-GitHub-Api-Version"] == "2022-11-28"


@responses.activate
def test_get_variables(client):
    responses.add(responses.GET, f"{BASE}/actions/variables",
                  json={"variables": [{"name": "BMS_URL", "value": "u"}, {"name": "BMS_DATES", "value": "d"}]})
    assert client.get_variables() == {"BMS_URL": "u", "BMS_DATES": "d"}


@responses.activate
def test_set_variable_updates(client):
    responses.add(responses.PATCH, f"{BASE}/actions/variables/BMS_DATES", status=204)
    client.set_variable("BMS_DATES", "20261219")
    assert json.loads(responses.calls[0].request.body) == {"name": "BMS_DATES", "value": "20261219"}


@responses.activate
def test_set_variable_creates_on_404(client):
    responses.add(responses.PATCH, f"{BASE}/actions/variables/BMS_TIME", status=404, json={"message": "Not Found"})
    responses.add(responses.POST, f"{BASE}/actions/variables", status=201)
    client.set_variable("BMS_TIME", "evening")
    assert [c.request.method for c in responses.calls] == ["PATCH", "POST"]


@responses.activate
def test_set_variable_other_error_is_raised(client):
    responses.add(responses.PATCH, f"{BASE}/actions/variables/BMS_TIME", status=403, json={"message": "nope"})
    with pytest.raises(GitHubError, match="GitHub 403"):
        client.set_variable("BMS_TIME", "evening")
    assert len(responses.calls) == 1


def test_invalid_variable_name_rejected(client):
    with pytest.raises(GitHubError):
        client.set_variable("../../secrets", "x")


@responses.activate
def test_delete_variable_tolerates_missing(client):
    responses.add(responses.DELETE, f"{BASE}/actions/variables/BMS_TIME", status=404)
    client.delete_variable("BMS_TIME")


@responses.activate
def test_enable_disable_and_run_now(client):
    responses.add(responses.PUT, f"{WF}/enable", status=204)
    responses.add(responses.PUT, f"{WF}/disable", status=204)
    responses.add(responses.POST, f"{WF}/dispatches", status=204)
    client.enable_workflow()
    client.disable_workflow()
    client.run_now()
    assert json.loads(responses.calls[2].request.body) == {"ref": "main"}


@responses.activate
def test_run_now_when_disabled_is_explained(client):
    responses.add(responses.POST, f"{WF}/dispatches", status=422, json={"message": "Workflow is disabled"})
    with pytest.raises(GitHubError, match="is the checker turned on"):
        client.run_now()


@responses.activate
def test_recent_runs(client):
    responses.add(responses.GET, f"{WF}/runs", json={"workflow_runs": [
        {"created_at": "2026-12-17T04:00:00Z", "event": "schedule", "status": "completed",
         "conclusion": "success", "html_url": "https://github.com/x/1"}]})
    runs = client.recent_runs(5)
    assert runs[0]["conclusion"] == "success" and runs[0]["url"].endswith("/1")
    assert "per_page=5" in responses.calls[0].request.url


@responses.activate
def test_read_state_file(client):
    responses.add(responses.GET, f"{BASE}/contents/bms_state.json", body=b'{"version": 3}')
    assert client.read_state_file() == {"version": 3}
    req = responses.calls[0].request
    assert req.headers["Accept"] == "application/vnd.github.raw+json" and "ref=main" in req.url


@pytest.mark.parametrize("status, body, expected", [
    (404, None, {}),
    (200, b"not json", {}),
    (200, b"[1, 2]", {}),
])
@responses.activate
def test_read_state_file_missing_or_invalid(client, status, body, expected):
    responses.add(responses.GET, f"{BASE}/contents/bms_state.json", status=status, body=body or b"")
    assert client.read_state_file() == expected


@responses.activate
def test_401_message_is_clear(client):
    responses.add(responses.GET, WF, status=401, json={"message": "Bad credentials"})
    with pytest.raises(GitHubError, match="token expired or invalid"):
        client.get_workflow_state()


@responses.activate
def test_errors_never_contain_the_token(client):
    responses.add(responses.GET, WF, status=500, json={"message": f"boom {TOKEN}"})
    with pytest.raises(GitHubError) as exc:
        client.get_workflow_state()
    assert TOKEN not in str(exc.value) and "***" in str(exc.value)


@responses.activate
def test_network_error_message(client):
    responses.add(responses.GET, WF, body=requests.ConnectionError("down"))
    with pytest.raises(GitHubError, match="request failed"):
        client.get_workflow_state()
