
import json
from fastapi.testclient import TestClient
from unittest.mock import patch

from app import app

client = TestClient(app)


# Test 1: Missing platform token
response = client.post(
    "/api/resolve",
    json={"ticket": {"Issue In Detail": "Test issue"}}
)

assert response.status_code == 400
print("MISSING TOKEN TEST PASSED")


# Test 2: Successful mocked resolution
mock_result = {
    "outcome": "needs_human_review",
    "response_to_instructor": "Mock acknowledgement",
}

with patch("webcore.run_ticket", return_value=mock_result):
    response = client.post(
        "/api/resolve",
        headers={"x-eval-token": "MOCK_TOKEN"},
        json={"ticket": {"Issue In Detail": "Test issue"}}
    )

assert response.status_code == 200

events = [
    json.loads(line)
    for line in response.text.strip().splitlines()
]

assert any(event["event"] == "result" for event in events)
assert events[-1]["outcome"] == "needs_human_review"

print("MOCK RESOLUTION TEST PASSED")


# Test 3: Oversized ticket
large_ticket = {
    "Issue In Detail": "A" * 300_001
}

response = client.post(
    "/api/resolve",
    headers={"x-eval-token": "MOCK_TOKEN"},
    json={"ticket": large_ticket}
)

assert response.status_code == 413
print("OVERSIZED TICKET TEST PASSED")


print("ALL API RESOLVE TESTS PASSED")

# Test 4: Unexpected resolver error must not expose internal details

with patch(
    "webcore.run_ticket",
    side_effect=RuntimeError("Internal failure MOCK_SECRET")
):
    response = client.post(
        "/api/resolve",
        headers={"x-eval-token": "MOCK_TOKEN"},
        json={"ticket": {"Issue In Detail": "Test issue"}}
    )

assert response.status_code == 200

events = [
    json.loads(line)
    for line in response.text.strip().splitlines()
]

fatal = next(
    event for event in events
    if event["event"] == "fatal"
)

assert "RuntimeError" in fatal["message"]
assert "MOCK_SECRET" not in fatal["message"]

print("SAFE ERROR HANDLING TEST PASSED")

# Test 5: Configuration errors must return a safe fatal event

from webcore import ConfigError

with patch(
    "webcore.run_ticket",
    side_effect=ConfigError("Configuration is missing")
):
    response = client.post(
        "/api/resolve",
        headers={"x-eval-token": "MOCK_TOKEN"},
        json={"ticket": {"Issue In Detail": "Test issue"}}
    )

assert response.status_code == 200

events = [
    json.loads(line)
    for line in response.text.strip().splitlines()
]

fatal = next(
    event for event in events
    if event["event"] == "fatal"
)

assert fatal["message"] == "Configuration is missing"

print("CONFIGURATION ERROR TEST PASSED")

# Test 6: Access control must reject unauthorized requests

with patch("webcore.access_ok", return_value=False):

    # Token check endpoint
    response = client.post(
        "/api/token/check",
        json={"token": "MOCK_TOKEN"}
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "access_code_required"

    # Resolve endpoint
    response = client.post(
        "/api/resolve",
        headers={"x-eval-token": "MOCK_TOKEN"},
        json={"ticket": {"Issue In Detail": "Test issue"}}
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "access_code_required"

print("ACCESS CONTROL TEST PASSED")


# Test 7: Platform token validation

# Case 1: Valid token
with patch("webcore.access_ok", return_value=True), \
     patch("webcore.eval_api.check_token",
           return_value={"valid": True, "message": "Token valid"}):

    response = client.post(
        "/api/token/check",
        json={"token": "VALID_MOCK_TOKEN"}
    )

    assert response.status_code == 200
    assert response.json()["valid"] is True

print("VALID TOKEN TEST PASSED")


# Case 2: Invalid token
with patch("webcore.access_ok", return_value=True), \
     patch("webcore.eval_api.check_token",
           return_value={"valid": False, "message": "Invalid token"}):

    response = client.post(
        "/api/token/check",
        json={"token": "INVALID_MOCK_TOKEN"}
    )

    assert response.status_code == 200
    assert response.json()["valid"] is False

print("INVALID TOKEN TEST PASSED")


# Case 3: Empty token
with patch("webcore.access_ok", return_value=True), \
     patch("webcore.eval_api.check_token") as mock_check:

    response = client.post(
        "/api/token/check",
        json={"token": "   "}
    )

    assert response.status_code == 200
    assert response.json()["valid"] is False
    mock_check.assert_not_called()

print("EMPTY TOKEN TEST PASSED")


# Case 4: Token validation exception
with patch("webcore.access_ok", return_value=True), \
     patch("webcore.eval_api.check_token",
           side_effect=RuntimeError("Mock validation failure")):

    response = client.post(
        "/api/token/check",
        json={"token": "MOCK_TOKEN"}
    )

    assert response.status_code == 200
    assert response.json()["valid"] is None
    assert "Mock validation failure" in response.json()["message"]

print("TOKEN VALIDATION ERROR TEST PASSED")
