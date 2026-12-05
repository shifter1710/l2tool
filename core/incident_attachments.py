"""Small screenshots and selected log excerpts stored alongside a local check."""

import io
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from core.incident_history import _connect, _field

MAX_LOG_BYTES = 1024 * 1024
IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_MAX_PIXELS = 12_000_000
IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")
ATTACHMENTS_PER_CHECK = 12
SCHEMA = """
CREATE TABLE IF NOT EXISTS incident_attachments (
    id INTEGER PRIMARY KEY,
    check_id INTEGER NOT NULL REFERENCES incident_checks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('image', 'log')),
    caption TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    image BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS incident_attachments_check ON incident_attachments (check_id);
"""


def normalized_image(data):
    if not data or len(data) > IMAGE_MAX_BYTES:
        raise ValueError("Скрин не должен быть больше 5 МиБ.")
    try:
        with Image.open(io.BytesIO(data), formats=IMAGE_FORMATS) as source:
            if source.width * source.height > IMAGE_MAX_PIXELS:
                raise ValueError("Разрешение скрина не должно превышать 12 мегапикселей.")
            clean = ImageOps.exif_transpose(source).convert("RGB")
            clean.thumbnail((1920, 1920))
            output = io.BytesIO()
            clean.save(output, format="WEBP", quality=88, method=3)
            return output.getvalue()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError("Откройте корректный скрин в PNG, JPEG или WebP.") from exc


def validate_excerpt(value, *, required=False):
    if required and not value.strip():
        raise ValueError("Добавьте текст лога.")
    if "\0" in value or len(value.encode("utf-8")) > MAX_LOG_BYTES:
        raise ValueError("Нужен текст UTF-8 до 1 МиБ. Больший файл разделите на части.")
    return value


def read_log(path, incident, attachment_id):
    if not Path(path).exists():
        return None
    with _connect(path) as conn:
        if not _has_table(conn):
            return None
        row = conn.execute(
            """SELECT a.excerpt FROM incident_attachments AS a
               JOIN incident_checks AS c ON c.id = a.check_id
               WHERE c.incident = ? AND a.id = ? AND a.kind = 'log'""",
            (incident, attachment_id),
        ).fetchone()
        return row["excerpt"] if row else None


def add(path, incident, check_id, *, caption="", excerpt="", data=None):
    caption = _field(caption, 240, "Подпись")
    excerpt = validate_excerpt(excerpt)
    if (data is None and not excerpt) or (data is not None and excerpt):
        raise ValueError("Добавьте либо один скрин, либо фрагмент лога.")
    image = normalized_image(data) if data is not None else b""
    kind = "image" if data is not None else "log"
    if not Path(path).exists():
        raise ValueError("Сначала сохраните проверку.")
    with _connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        parent = conn.execute(
            "SELECT id FROM incident_checks WHERE id = ? AND incident = ?", (check_id, incident)
        ).fetchone()
        if parent is None:
            raise ValueError("Проверка не найдена в этом инциденте.")
        count = conn.execute(
            "SELECT count(*) FROM incident_attachments WHERE check_id = ?", (check_id,)
        ).fetchone()[0]
        if count >= ATTACHMENTS_PER_CHECK:
            raise ValueError(f"В одной проверке может быть до {ATTACHMENTS_PER_CHECK} вложений.")
        conn.execute(
            """INSERT INTO incident_attachments (check_id, kind, caption, excerpt, image)
               VALUES (?, ?, ?, ?, ?)""",
            (check_id, kind, caption, excerpt, image),
        )


def _has_table(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'incident_attachments'"
    ).fetchone() is not None


def for_incident(path, incident):
    if not Path(path).exists():
        return {}
    with _connect(path) as conn:
        if not _has_table(conn):
            return {}
        rows = conn.execute(
            """SELECT a.id, a.check_id, a.kind, a.caption, a.excerpt
               FROM incident_attachments AS a
               JOIN incident_checks AS c ON c.id = a.check_id
               WHERE c.incident = ? ORDER BY a.id""",
            (incident,),
        ).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row["check_id"], []).append(row)
    return grouped


def read_image(path, incident, check_id, attachment_id):
    if not Path(path).exists():
        return None
    with _connect(path) as conn:
        if not _has_table(conn):
            return None
        row = conn.execute(
            """SELECT a.image FROM incident_attachments AS a
               JOIN incident_checks AS c ON c.id = a.check_id
               WHERE a.id = ? AND a.check_id = ? AND a.kind = 'image' AND c.incident = ?""",
            (attachment_id, check_id, incident),
        ).fetchone()
        return row["image"] if row else None


def remove(path, incident, check_id, attachment_id):
    if not Path(path).exists():
        return
    with _connect(path) as conn:
        if _has_table(conn):
            conn.execute(
                """DELETE FROM incident_attachments WHERE id = ? AND check_id = ?
                   AND check_id IN (SELECT id FROM incident_checks WHERE incident = ?)""",
                (attachment_id, check_id, incident),
            )
