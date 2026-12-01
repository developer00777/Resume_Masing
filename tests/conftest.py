"""Shared test setup.

The API key fails CLOSED now (503 when MASK_API_KEY is unset), so every test
runs with a known key configured, and every TestClient sends it unless the
test passes its own X-API-Key. Tests about auth set a different key and/or
send none, and still see 401s exactly as a real caller would.
"""
import pytest
from starlette.testclient import TestClient

TEST_API_KEY = "test-mask-key"


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv("MASK_API_KEY", TEST_API_KEY)
    original = TestClient.__init__

    def init(self, *args, headers=None, **kwargs):
        merged = {"X-API-Key": TEST_API_KEY}
        merged.update(headers or {})
        original(self, *args, headers=merged, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)
