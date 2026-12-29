"""CLI tests: default paths, exit codes, and missing-database handling."""

from pathlib import Path
import duckdb
import pytest
import main as cli
from data import seed_data


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    path = tmp_path / "custom.duckdb"
    conn = duckdb.connect(str(path))
    try:
        seed_data.init_schema(conn)
        seed_data.seed_database(conn)
    finally:
        conn.close()
    return path


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr("sys.argv", ["aegis-sql", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return exc.value.code


def test_answers_from_any_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seeded_db: Path, capsys: pytest.CaptureFixture
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert run_cli(monkeypatch, "--db", str(seeded_db), "-q", "What is our active MRR?") == 0
    assert "6887.00" in capsys.readouterr().out
    assert list(elsewhere.iterdir()) == []


def test_refusal_prints_reason_and_fails(
    monkeypatch: pytest.MonkeyPatch, seeded_db: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(monkeypatch, "--db", str(seeded_db), "-q", "Show active MRR by invoice status") == 1
    out = capsys.readouterr().out
    assert "Cannot Answer Safely" in out
    assert "Database Results" not in out


def test_several_metrics_show_a_path_for_each(
    monkeypatch: pytest.MonkeyPatch, seeded_db: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(monkeypatch, "--db", str(seeded_db), "-q", "Show active MRR and total revenue") == 0
    out = capsys.readouterr().out
    assert "active_mrr: subscriptions -> plans" in out
    assert "total_revenue: invoices" in out
    assert "6887.00" in out and "123178.00" in out


def test_missing_custom_db_is_reported_without_seeding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(seed_data, "main", lambda: pytest.fail("seeded the default warehouse"))
    missing = tmp_path / "missing.duckdb"
    assert run_cli(monkeypatch, "--db", str(missing)) == 1
    assert "Database Not Found" in capsys.readouterr().out
    assert not missing.exists()


def test_missing_default_db_is_seeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    default = tmp_path / "warehouse.duckdb"
    monkeypatch.setattr(cli, "DB_PATH", default)
    monkeypatch.setattr(seed_data, "DB_PATH", default)
    assert run_cli(monkeypatch, "-q", "What is our active MRR?") == 0
    assert default.is_file()
    assert "6887.00" in capsys.readouterr().out


def test_demo_database_can_be_created_at_a_chosen_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(seed_data, "DB_PATH", tmp_path / "default.duckdb")
    demo = tmp_path / "demo.duckdb"
    seed_data.main(demo)
    assert not seed_data.DB_PATH.exists()
    assert run_cli(monkeypatch, "--db", str(demo), "-q", "What is our active MRR?") == 0
    assert "6887.00" in capsys.readouterr().out


def test_seeding_a_chosen_path_never_touches_an_existing_file(tmp_path: Path) -> None:
    existing = tmp_path / "mine.duckdb"
    existing.write_bytes(b"not a demo")
    with pytest.raises(FileExistsError, match="already exists"):
        seed_data.main(existing)
    assert existing.read_bytes() == b"not a demo"
