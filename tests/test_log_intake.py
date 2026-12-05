from uuid import uuid4

from core import incident_draft, log_intake


def test_long_log_passes_bounded_priority_windows_to_model(monkeypatch):
    marker = uuid4().hex
    entry = f"ERROR {marker}"
    text = "trace\n" * 4800 + entry
    segments, total = log_intake.chunks(text)
    assert total == 4801
    assert len(segments) == 3
    assert all(len(value) <= 5200 for _, _, value in segments)
    assert entry in segments[-1][-1]

    calls = []

    def complete(config, prompt, data, **kwargs):
        calls.append(data)
        return "Отобранные строки"

    monkeypatch.setattr(incident_draft, "_complete", complete)
    result = incident_draft.recommend((1, "local"), "", text, [])
    assert len(calls) == 4
    assert "4801" in result
    assert entry in calls[-2]["фрагмент"]
    assert entry not in calls[-1]["фрагмент"]


def test_unrelated_uuid_and_html_are_not_treated_as_call_evidence():
    ident = str(uuid4())
    text = f"<a href=call_id={ident}>\nrequest_id={ident}\ncall_uuid={ident}"
    entries = log_intake.events(text)
    assert len(entries) == 1
    assert entries[0].line == 3
    assert entries[0].uuids == (ident,)
