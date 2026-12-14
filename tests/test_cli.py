import json

import pytest

from gsc_connector import cli

from test_client import FakeResponse, FakeSession, rows


@pytest.fixture
def fake_session(monkeypatch):
    holder = {}

    def install(responses):
        session = FakeSession(responses)
        holder["session"] = session
        monkeypatch.setattr(cli, "_session", lambda args: session)
        return session

    return install


def test_sites_command(fake_session, capsys):
    fake_session([FakeResponse(data={"siteEntry": [{"siteUrl": "sc-domain:example.com", "permissionLevel": "siteFullUser"}]})])
    assert cli.main(["sites"]) == 0
    assert capsys.readouterr().out.strip() == "sc-domain:example.com\tsiteFullUser"


def test_query_command_writes_csv(fake_session, tmp_path, capsys):
    session = fake_session([FakeResponse(data={"rows": rows(2)})])
    out = tmp_path / "out.csv"
    code = cli.main(
        [
            "query", "sc-domain:example.com",
            "--start", "2026-11-01", "--end", "2026-11-28",
            "--dimensions", "query",
            "--filter", "query contains q",
            "-o", str(out),
        ]
    )
    assert code == 0
    assert out.read_text().splitlines()[0] == "query,clicks,impressions,ctr,position"
    assert len(out.read_text().splitlines()) == 3
    body = session.calls[0][2]["json"]
    assert body["dimensionFilterGroups"][0]["filters"][0]["expression"] == "q"
    assert "2 rows, 2026-11-01 to 2026-11-28" in capsys.readouterr().err


def test_query_command_jsonl_to_stdout(fake_session, capsys):
    fake_session([FakeResponse(data={"rows": rows(1)})])
    code = cli.main(
        ["query", "sc-domain:example.com", "--start", "2026-11-01", "--end", "2026-11-28", "--format", "jsonl"]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out.strip())["query"] == "q0"


def test_query_totals_only(fake_session, capsys):
    session = fake_session([FakeResponse(data={"rows": [{"clicks": 5, "impressions": 50, "ctr": 0.1, "position": 3}]})])
    code = cli.main(["query", "sc-domain:example.com", "--start", "2026-11-01", "--end", "2026-11-28", "--dimensions", ""])
    assert code == 0
    assert "dimensions" not in session.calls[0][2]["json"]
    assert capsys.readouterr().out.splitlines()[0] == "clicks,impressions,ctr,position"


def test_bad_filter_returns_error(fake_session, capsys):
    fake_session([])
    code = cli.main(["query", "sc-domain:example.com", "--filter", "query like x"])
    assert code == 1
    assert "Unknown operator" in capsys.readouterr().err


def test_api_error_returns_error(fake_session, capsys):
    fake_session([FakeResponse(403, data={"error": {"message": "User does not have sufficient permission"}})])
    assert cli.main(["sites"]) == 1
    assert "HTTP 403" in capsys.readouterr().err
