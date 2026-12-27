"""One case, one isolated process. Only checked text may reach stdout."""

import json
import re
import sys
from pathlib import Path

# SLP knows recordId but not its common recordingId spelling.
_RECORDING = re.compile(r"""(?i)\brecording[_.-]?id(?=["']?\s*[:=])""")
_URL = re.compile(r"""(?i)\b[a-z][a-z0-9+.-]*://[^\s"'<>\\]*""")
_UNSUPPORTED = re.compile(
    r"""(?i)\b(?:фио|адрес|фамилия|имя|отчество|fio|(?:first|last|full|middle)[_-]?name"""
    r"""|(?:home|street|postal)?[_-]?address|surname)\b["']?\s*[:=]"""
    r"|\b(?:улица|ул\.|проспект|переулок)\s+"
    r"""|\b(?:phone|msisdn|caller|callee|номер|телефон|remote_phone|service_phone)"""
    r"""["']?\s*[:=]\s*["']?\+?(?:[ ()-]*\d){7}"""
    r"""|\+(?:[ ()-]*\d){7}"""
    r"""|\b(?:name|remote_name)["']?\s*[:=]\s*(?!null\b)\S"""
    r"""|\b(?:(?:auth|session|id)[_-]?token|pwd|пароль|токен|секрет|ключ)["']?\s*[:=]"""
    r"|\\u[0-9a-f]{4}|:\\/"
    r"|(?-i:\b[А-ЯЁ][а-яё]+(?:[ -][А-ЯЁ][а-яё]+){2}\b)"
)
_CASE_NUMBER = re.compile(r"(?i)\bINC[- ]?\d+\b")
_PHONE_HASH = re.compile(r"(?i)(\[PHONE_\d+\]\s*·\s*)[0-9a-f]{16}\b")
# OpenSearch uses both flat "auth.msisdn" columns and nested JSON fields.
_MSISDN = r"""\bmsisdn(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?"""
_HASH_FIELD = re.compile(r"(?i)(?:" + _MSISDN + r"|·\s*)([a-f0-9]{16})(?![a-f0-9])")
_HASH_TOKEN = re.compile(r"(?i)(?<![a-f0-9])[a-f0-9]{16}(?![a-f0-9])")
_HASH_WINDOW = re.compile(r"(?i)(?=([a-f0-9]{16}))")
_CLIENT_NUMBER = re.compile(
    r"(?i)(?:" + _MSISDN + r"|(?=[+78]\d{10,11}\s*·))\+?[78](\d{10})\b"
)
_PHONE_FIELD = re.compile(r"phone[ _.-]?number", re.I)
_PHONE_ASSIGNMENT = re.compile(r"""(?i)\bphone[ _.-]?number\b(?:\\?["'])?\s*[:=]""")
_KNOWN_PHONE = re.compile(
    r"(?<![0-9])(?:\+?[78][ -]?)?\(?[0-9]{3}\)?[ -]?[0-9]{3}[ -]?[0-9]{2}[ -]?[0-9]{2}(?![0-9])"
)
_TOKEN = re.compile(r"\b[\w-]+\b")


def _client_ids(fields):
    hashes, numbers = {}, set()
    for field in fields:
        for match in _HASH_FIELD.finditer(field):
            key = match[1].lower()
            if key not in hashes:
                hashes[key] = None
        numbers.update(_CLIENT_NUMBER.findall(field))
    return hashes, numbers


def require_no_client_ids(fields, outputs):
    # Also run in the calling process, independently of the worker verdict.
    hashes, numbers = _client_ids(fields)
    for text in outputs:
        if hashes and any(m[1].lower() in hashes for m in _HASH_WINDOW.finditer(text)):
            raise ValueError
        if numbers and any(
            re.sub(r"[^0-9]", "", m[0])[-10:] in numbers for m in _KNOWN_PHONE.finditer(text)
        ):
            raise ValueError


def _mask_hashes(record, hashes):
    # Replace before SLP can mistake a digit sequence inside the hash for a phone.
    def replace(match):
        return hashes.get(match[0].lower(), match[0])

    if record.startswith(("{", "[")) and _has_numeric_hash(record, hashes):
        # A numeric JSON value needs quotes when replaced with a pseudonym.
        record = json.dumps(json.loads(record, parse_int=lambda v: hashes.get(v, int(v))),
                            ensure_ascii=False, allow_nan=False)
    return _HASH_TOKEN.sub(replace, record)


def _has_numeric_hash(record, hashes):
    return any(m[0].isdigit() and m[0] in hashes for m in _HASH_TOKEN.finditer(record))


def _number(value):
    # SLP traverses JSON strings, but leaves numeric phone values untouched.
    return value if re.fullmatch(r"[78]\d{10}", value) else int(value)


def _unique(pairs):
    # Reject collisions before SLP can silently drop a field.
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _prepare_phone_fields(value, phones):
    if isinstance(value, list):
        return [_prepare_phone_fields(item, phones) for item in value]
    if isinstance(value, dict):
        for key, item in value.items():
            if not _PHONE_FIELD.fullmatch(key.strip()):
                value[key] = _prepare_phone_fields(item, phones)
                continue
            if item is None or item == "":
                continue
            if type(item) not in (int, str):
                raise ValueError
            number = str(item).strip()
            if not _KNOWN_PHONE.fullmatch(number):
                raise ValueError
            digits = re.sub(r"[^0-9]", "", number)
            if len(digits) == 10 and not number.startswith("+"):
                canonical = "7" + digits
            elif len(digits) == 11 and digits[0] in "78" and not number.startswith("+8"):
                canonical = "7" + digits[1:]
            else:
                raise ValueError
            phones.add(canonical[1:])
            value[key] = canonical
    elif isinstance(value, str) and _PHONE_ASSIGNMENT.search(value):
        # A serialized inner record needs its own parser to preserve field boundaries.
        raise ValueError
    return value


def _prepare(text, phones):
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError
    text = _RECORDING.sub("record_id", text.lstrip("\ufeff"))
    if text.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(text, parse_int=_number, object_pairs_hook=_unique)
        except json.JSONDecodeError:
            if text.lstrip().startswith("{"):
                raise
        else:
            value = _prepare_phone_fields(value, phones)
            text = json.dumps(value, ensure_ascii=False, allow_nan=False)
            normalized = _RECORDING.sub("record_id", text)
            if normalized != text:
                json.loads(normalized, object_pairs_hook=_unique)
            return normalized
    if _PHONE_ASSIGNMENT.search(text):
        raise ValueError
    return text


def _records(text, phones):
    from src.input_loader import _sensitive_value_continuation
    from src.regex_rules import PRIVATE_KEY_BEGIN, STATIC_SECRET_FIELD_PATTERN

    # Whole JSON documents are processed structurally. For line-oriented
    # input never expose the continuation of an incomplete credential.
    if PRIVATE_KEY_BEGIN.search(text):
        raise ValueError
    try:
        prepared = _prepare(text, phones)
    except json.JSONDecodeError:
        if "\n" not in text and "\r" not in text:
            raise
        prepared = text
    records = (
        [_prepare(line, phones) for line in prepared.splitlines()]
        if ("\n" in prepared or "\r" in prepared)
        else [prepared]
    )
    for line in records:
        if _sensitive_value_continuation(line) is not None:
            raise ValueError
        for match in STATIC_SECRET_FIELD_PATTERN.finditer(line):
            if line[match.end() :].strip().casefold() in {"", "bearer", "basic"}:
                raise ValueError

    return records


def _redact(records, context, redact_text, phones):
    def canonicalize(match):
        digits = re.sub(r"[^0-9]", "", match[0])[-10:]
        return "7" + digits if digits in phones else match[0]

    safe = []
    for record in records:
        if phones:
            expanded = _KNOWN_PHONE.sub(canonicalize, record)
            if expanded != record:
                # Reparse numeric JSON values so SLP receives phone strings.
                record = _prepare(expanded, phones)
        safe.append(redact_text(record, context))
    result = "\n".join(safe)
    if phones and any(
        re.sub(r"[^0-9]", "", m[0])[-10:] in phones for m in _KNOWN_PHONE.finditer(result)
    ):
        raise ValueError
    if _UNSUPPORTED.search(result):
        raise ValueError
    result = _CASE_NUMBER.sub(lambda match: context.pseudonym(
        "REQUEST_ID", match[0].upper().replace(" ", "").replace("-", ""),
    ), result)
    result = _PHONE_HASH.sub(r"\1[REDACTED]", result)
    return _URL.sub("[REDACTED]", result)


def _render(records, results, logs, images, *, included=None, excluded=0):
    # All fields have already participated in phone discovery and pseudonym assignment.
    if included is not None:
        chosen = [(record, text) for record, text, keep in zip(
            records, results, included, strict=True
        ) if keep]
        if not chosen or any(record[0] != "Логи" for record, _ in chosen):
            raise ValueError
        records, results = zip(*chosen, strict=True)

    sections = ("Описание", "Контекст", "Звонки", "Проверки", "Логи", "Итог")
    report = [
        "# Обезличенная история инцидента",
        f"Логов включено — {logs}. Скриншотов исключено — {images}.",
        "Исключены диагностические ссылки, имена файлов и исходные выгрузки звонков.",
    ]
    if included is not None:
        sections = ("Логи",)
        report[0] = "# Частичная обезличенная история инцидента"
        report.append(f"Только выбранные логи. Исключено логов — {excluded}.")
    if any(record[0] == "RTP" for record in records):
        sections = (*sections, "RTP")
    for section in sections:
        report.append(f"## {section}")
        entries = [(label, timestamp, text) for (group, label, timestamp, _), text
                   in zip(records, results, strict=True) if group == section]
        if not entries:
            report.append("Нет сохранённых данных.")
        for label, timestamp, text in sorted(entries, key=lambda row: (not row[1], row[1])):
            time = timestamp or "Время или часовой пояс не установлены"
            report.append(f"### {label} · {time}")
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            report.append(f"{fence}\n{text}\n{fence}")
    return "\n\n".join(report) + "\n"


def checked(fields, export=None):
    from src.input_loader import InputLine
    from src.leak_scanner import (
        LeakScanBlockedError,
        ScannedInput,
        require_leak_free,
        require_report_leak_free,
    )
    from src.redactor import RedactionContext, redact_text
    from src.regex_rules import UUID_PATTERN

    class CaseContext(RedactionContext):
        def pseudonym(self, category, canonical_value):
            # A bare UUID in a note and the same UUID in callId must agree.
            if category in {"CALL_ID", "RECORD_ID", "REQUEST_ID"}:
                if UUID_PATTERN.fullmatch(canonical_value):
                    return super().pseudonym("UUID", canonical_value.lower())
                if _TOKEN.fullmatch(canonical_value) and not canonical_value.isdecimal():
                    category = known_types.setdefault(canonical_value, category)
                    alias = super().pseudonym(category, canonical_value)
                    aliases[canonical_value] = alias
                    return alias
            return super().pseudonym(category, canonical_value)

    if not isinstance(fields, list) or (not fields and export is None):
        raise ValueError
    known_types = {}
    aliases = {}
    context = CaseContext()
    # A disabled scanner returning no findings must not count as a pass.
    probe = "192.0.2.1"
    for verify, args in (
        (require_leak_free, ([InputLine(probe, "[SOURCE_FILE_SET]", 1, 1)], context)),
        (require_report_leak_free, (probe,)),
    ):
        try:
            verify(*args)
        except LeakScanBlockedError as error:
            if not any(item.category == "ipv4" for item in error.findings):
                raise ValueError from error
        else:
            raise ValueError
    phones = set()
    prepared = [_records(field, phones) for field in fields]
    hashes, _ = _client_ids(line for records in prepared for line in records)
    for key in hashes:
        hashes[key] = context.pseudonym("USER_ID", key)
    results = []
    for records in prepared:
        if hashes:
            records = [_mask_hashes(line, hashes) for line in records]
        results.append(_redact(records, context, redact_text, phones))
    # Resolve bare references even if the typed value occurred later.
    if aliases:
        results = [_TOKEN.sub(lambda m: aliases.get(m[0], m[0]), text) for text in results]

    report = (
        _render(export["records"], results, export["logs"], export["images"],
                included=export.get("included"), excluded=export.get("excluded", 0))
        if export else "\n".join(results)
    )
    require_no_client_ids((line for records in prepared for line in records), [*results, report])
    lines = [
        InputLine(line, "[SOURCE_FILE_SET]", index, index)
        for index, line in enumerate(report.splitlines(), 1)
    ]
    verdict = require_leak_free(lines, context)
    if not isinstance(verdict, ScannedInput) or require_report_leak_free(report) is not None:
        raise ValueError
    return report if export else results


if __name__ == "__main__":
    try:
        root = Path(sys.argv[1]).resolve(strict=True)
        if not (root / "src" / "__init__.py").is_file():
            raise ValueError
        sys.path.insert(0, str(root))
        payload = json.load(sys.stdin.buffer)
        if isinstance(payload, dict):
            output = checked([record[3] for record in payload["records"]], export=payload)
        else:
            output = checked(payload)
        sys.stdout.write(json.dumps(output))
    except Exception:
        sys.exit(1)
