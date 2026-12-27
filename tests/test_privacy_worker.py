"""Integration with the local, read-only Safe Log Pipeline checkout."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "core/privacy_worker.py"


@pytest.fixture
def pipeline():
    path = os.environ.get("L2TOOL_SLP_ROOT")
    if not path:
        pytest.skip("Set L2TOOL_SLP_ROOT to run with the local Safe Log Pipeline")
    return Path(path)


def run(root, fields):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(WORKER), str(root)],
        input=json.dumps(fields),
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_whole_case(pipeline):
    call = "00000000-0000-4000-8000-0000000000aa"
    fields = [
        f"call {call} +70000000001 R1",
        json.dumps({"item": [{"callId": call.upper(), "recordingId": "R1", "phone": 70000000001}]}),
        "recordId=R1 requestId=Q1",
        "Q1 80000000001",
    ]
    result = run(pipeline, fields)
    assert result.returncode == 0
    assert not result.stderr
    description, log, link, note = json.loads(result.stdout)
    assert description == "call [UUID_1] [PHONE_1] [RECORD_ID_1]"
    assert sorted(json.loads(log)["item"][0].values()) == ["[PHONE_1]", "[RECORD_ID_1]", "[UUID_1]"]
    assert link == "recordId=[RECORD_ID_1] requestId=[REQUEST_ID_1]"
    assert note == "[REQUEST_ID_1] [PHONE_1]"
    assert json.loads(run(pipeline, ["+70000000002", "Q1"]).stdout) == ["[PHONE_1]", "Q1"]


def test_secrets_and_urls(pipeline):
    fields = [
        "https://example.test/hidden?param=hidden",
        '{"token":"hidden"}\n{"message":"192.0.2.1"}',
    ]
    result = run(pipeline, fields)
    assert result.returncode == 0
    assert "hidden" not in result.stdout
    assert "[IP_1]" in result.stdout


@pytest.mark.parametrize(
    "bad",
    [
        "token=syntheticCredential",
        "ФИО: Тестов Пример Примерович",
        '{"address":"sample"}',
        '{"token":',
        "bad\x00record",
    ],
)
def test_no_partial_output(pipeline, bad):
    result = run(pipeline, ["syntheticCredential", bad])
    assert result.returncode
    assert result.stdout == result.stderr == ""


def test_missing_engine(tmp_path):
    result = run(tmp_path, ["original"])
    assert result.returncode
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    "bad",
    [
        'log token="first\ncontinued"\nINFO',
        '{"key":"abc","key":"def"}',
        '{"recordingId":"R1","record_id":"R2"}',
        "-----BEGIN PRIVATE KEY-----\ncontents",
    ],
)
def test_ambiguous_records_block(pipeline, bad):
    result = run(pipeline, ["safe", bad])
    assert result.returncode
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    "bad",
    [
        "Authorization: Bearer\n MARKER",
        "phone=9000000000",
        '{"caller":"+12025550123"}',
        '{"name":"Demo Person"}',
    ],
)
def test_unsupported_values_block(pipeline, bad):
    result = run(pipeline, [bad])
    assert result.returncode
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    "bad",
    [
        "token:\nMARKER",
        "authToken=MARKER",
        "pwd=MARKER",
        "пароль: MARKER",
        '{"токен":"MARKER"}',
        '[{"пароль":"MARKER","username":"demo"}]',
        '[{"pwd":"MARKER","username":"demo"}]',
        r'INFO {"\u0074oken":"MARKER"}',
        r"https:\/\/example.test\/MARKER",
    ],
)
def test_unresolved_syntax_blocks(pipeline, bad):
    result = run(pipeline, [bad])
    assert result.returncode
    assert result.stdout == result.stderr == ""


def test_disabled_scanner_blocks(pipeline, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for module in (pipeline / "src").glob("*.py"):
        (src / module.name).symlink_to(module)
    scanner = src / "leak_scanner.py"
    source = scanner.read_text()
    scanner.unlink()
    scanner.write_text(source + "\ndef scan_input_lines(*args, **kwargs): return []\n")
    result = run(tmp_path, ["safe"])
    assert result.returncode
    assert result.stdout == result.stderr == ""


def test_named_national_phone_and_earlier_references(pipeline):
    fields = [
        "ticket (202) 555-0147 / 2025550147",
        '{"other":2025550147,"nested":[{"phoneNumber":2025550147},{"phone_number":"82025550147"}]}',
        "later +72025550147",
    ]
    result = run(pipeline, fields)
    assert result.returncode == 0
    before, structured, after = json.loads(result.stdout)
    alias = "[PHONE_1]"
    assert before == f"ticket {alias} / {alias}"
    assert json.loads(structured) == {
        "other": alias, "nested": [{"phoneNumber": alias}, {"phone_number": alias}],
    }
    assert after == f"later {alias}"
    assert "2025550147" not in result.stdout


@pytest.mark.parametrize(
    "value", ['"+12025550147"', "true", "12.5", '{"value":2025550147}', "[2025550147]"],
)
def test_unresolved_named_phone_blocks_whole_case(pipeline, value):
    result = run(pipeline, ["safe", '{"phone_number":' + value + "}"])
    assert result.returncode and not result.stdout and not result.stderr


def test_hash_aliases_across_fields(pipeline):
    fields = [
        "note AA79990000001AAA 0123456789abcdef",
        'Номер клиента: 70000000001 · aa79990000001aaa',
        '{"auth":{"msisdn":"0123456789ABCDEF"}}',
        '{"auth.msisdn":"aa79990000001aaa","operation_id":"fetch"}',
        '{"msisdn":1234567890123456}',
    ]
    result = run(pipeline, fields)
    assert result.returncode == 0
    note, summary, nested, flat, numeric = json.loads(result.stdout)
    assert note == "note [USER_ID_1] [USER_ID_2]"
    assert summary == "Номер клиента: [PHONE_1] · [USER_ID_1]"
    # SLP protects the entire auth object as a secret, including nested fields.
    assert json.loads(nested)["auth"] == "[REDACTED]"
    assert json.loads(flat) == {"auth.msisdn": "[USER_ID_1]", "operation_id": "fetch"}
    assert json.loads(numeric)["msisdn"] == "[USER_ID_3]"
