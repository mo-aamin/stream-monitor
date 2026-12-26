from __future__ import annotations

from app.utils import recent_log_entries


def _entry(number: int) -> str:
    return f"2026-12-25 14:{number // 60:02d}:{number % 60:02d} - INFO - streammonitor - entry {number}"


def test_recent_log_entries_newest_first():
    text = "\n".join(_entry(n) for n in range(3)) + "\n"
    assert recent_log_entries(text).splitlines() == [_entry(2), _entry(1), _entry(0)]


def test_recent_log_entries_keeps_only_the_last_200():
    text = "\n".join(_entry(n) for n in range(250)) + "\n"
    lines = recent_log_entries(text).splitlines()
    assert len(lines) == 200
    assert lines[0] == _entry(249)
    assert lines[-1] == _entry(50)


def test_recent_log_entries_keeps_tracebacks_in_reading_order():
    traceback = 'Traceback (most recent call last):\n  File "x.py", line 1\nValueError: bad'
    text = f"{_entry(0)}\n{_entry(1)}\n{traceback}\n{_entry(2)}\n"
    assert recent_log_entries(text) == f"{_entry(2)}\n{_entry(1)}\n{traceback}\n{_entry(0)}"
    # A traceback does not use up the limit.
    assert recent_log_entries(text, limit=2) == f"{_entry(2)}\n{_entry(1)}\n{traceback}"


def test_recent_log_entries_drops_a_cut_off_first_entry():
    text = f"INFO - streammonitor - cut off\n{_entry(1)}\n{_entry(2)}\n"
    assert recent_log_entries(text) == f"{_entry(2)}\n{_entry(1)}"


def test_recent_log_entries_empty():
    assert recent_log_entries("") == ""


def test_logs_page_shows_newest_entries_first(client, config):
    with open(config.app_log_path, "w", encoding="utf-8") as handle:
        handle.writelines(_entry(n) + "\n" for n in range(250))
    html = client.get("/logs").text
    assert (
        f"<code>{config.app_log_path}</code> - "
        "Only the last 200 entries from the log file are shown, newest first."
    ) in html
    assert _entry(49) not in html
    assert html.index(_entry(249)) < html.index(_entry(248)) < html.index(_entry(50))


def test_logs_page_with_empty_log(client, config):
    config.app_log_path.write_text("", encoding="utf-8")
    assert "Log file is empty." in client.get("/logs").text
