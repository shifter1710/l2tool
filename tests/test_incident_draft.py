import json

import pytest

from core import incident_draft


def test_local_draft_uses_only_fixed_endpoint_and_excludes_ids(monkeypatch):
    expected = "Событие найдено. Причина не подтверждена."

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, size):
            assert size == incident_draft.MAX_RESPONSE_BYTES + 1
            return json.dumps({"choices": [{"message": {"content": expected}}]}).encode()

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 8080, 60)

        def request(self, method, path, *, body, headers):
            assert (method, path) == ("POST", "/v1/chat/completions")
            assert headers == {"Content-Type": "application/json"}
            data = json.loads(body)
            assert data["model"] == "qwen"
            assert data["stream"] is False
            prompt = json.loads(data["messages"][-1]["content"])
            assert prompt == [
                {
                    "источник": "Collector", "диапазон": "10:00–11:00",
                    "результат": "Найдено", "заметка": "Событие найдено",
                }
            ]

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(incident_draft, "HTTPConnection", Connection)
    assert incident_draft.make_draft(
        (8080, "qwen"),
        [{
            "incident": "INC000123", "id": 1, "uuid": "private identifier",
            "source": "Collector", "search_window": "10:00–11:00",
            "status": "found", "note": "Событие найдено",
        }],
    ) == expected


@pytest.mark.parametrize("port", ["0", "99999", "https://example.test", "1" * 100])
def test_local_draft_ignores_invalid_ports(monkeypatch, port):
    monkeypatch.setenv("L2TOOL_LLM_PORT", port)
    monkeypatch.setenv("L2TOOL_LLM_MODEL", "qwen")
    assert incident_draft.settings() is None
