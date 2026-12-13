"""jobs.json read retries a transient Windows sharing violation (Errno 13) instead of failing the tick."""
import builtins
import json

import pytest

from cron import jobs


def test_parse_retries_transient_permission_error(tmp_path, monkeypatch):
    f = tmp_path / "jobs.json"
    f.write_text(json.dumps({"jobs": []}), encoding="utf-8")
    real_open, calls = builtins.open, {"n": 0}

    def flaky(path, *a, **k):
        if str(path) == str(f) and calls["n"] < 2:
            calls["n"] += 1
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr(builtins, "open", flaky)
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    assert jobs._parse_jobs_file(f) == ({"jobs": []}, False)


def test_parse_gives_up_on_persistent_permission_error(tmp_path, monkeypatch):
    f = tmp_path / "jobs.json"
    f.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(builtins, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "x")))
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    with pytest.raises(PermissionError):
        jobs._parse_jobs_file(f)
