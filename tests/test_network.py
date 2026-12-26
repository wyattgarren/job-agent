from __future__ import annotations

import argparse

import pytest
from sqlmodel import select

import job_agent.cli as cli_module
from job_agent.config import Settings
from job_agent.db import get_session
from job_agent.models import ATSType, Connection, Job, JobState, OutcomeKind
from job_agent.network import (
    ConnectionsFileError,
    applied_companies,
    company_key,
    connections_for_job,
    contact_kind,
    import_connections,
    linkedin_people_search_url,
    load_aliases,
    network_companies,
    network_hits,
    normalize_company,
    owner_counts,
    parse_connections_csv,
    people_to_talk_to,
    remove_owner,
)
from job_agent.outcomes import record_event

# The shape of LinkedIn's export: a few "Notes:" lines, a blank line, then
# the real header.
CSV = """Notes:
"When exporting your connection data, you may notice that some of the email addresses are missing."

First Name,Last Name,URL,Email Address,Company,Position,Connected On
Jane,Doe,https://www.linkedin.com/in/janedoe,jane@example.com,"Global Payments Inc.",IT Manager,01 Dec 2026
Bob,Ray,https://www.linkedin.com/in/bobray,,TSYS,Recruiter,02 Dec 2026
Ana,Lee,https://www.linkedin.com/in/analee,,"Acme Widgets, LLC",Account Executive,03 Dec 2026
Sam,Fox,https://www.linkedin.com/in/samfox,,,,04 Dec 2026
"""

ALIASES = {"tsys": "global payments", "total system services": "global payments"}


@pytest.fixture
def csv_path(tmp_path):
    path = tmp_path / "Connections.csv"
    path.write_text(CSV, encoding="utf-8")
    return path


def _job(session, company, n, state=JobState.TAILORED):
    job = Job(
        ats_type=ATSType.GREENHOUSE,
        company=company,
        title=f"IT Support {n}",
        url=f"https://example.com/{n}",
        state=state,
        score=70,
    )
    session.add(job)
    session.commit()
    return job


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("The Home Depot, Inc.", "home depot"),
        ("Global Payments Inc.", "global payments"),
        ("Acme Widgets, LLC", "acme widgets"),
        ("AT&T", "at and t"),
        ("State of Georgia (Team Georgia Careers)", "state of georgia"),
        ("Company", "company"),  # never strips a name down to nothing
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_company(raw, expected):
    assert normalize_company(raw) == expected


def test_aliases_map_to_first_name_in_group(tmp_path):
    path = tmp_path / "aliases.yaml"
    path.write_text('groups:\n  - ["Global Payments", "TSYS", "Total System Services Inc."]\n')
    aliases = load_aliases(path)
    assert company_key("TSYS", aliases) == "global payments"
    assert company_key("Total System Services", aliases) == "global payments"
    assert company_key("Unrelated Co", aliases) == "unrelated"


def test_shipped_aliases_file_loads():
    aliases = load_aliases()
    assert company_key("TSYS", aliases) == company_key("Global Payments", aliases)
    assert company_key("Team Georgia Careers", aliases) == company_key(
        "State of Georgia (Team Georgia Careers)", aliases
    )


def test_parse_skips_notes_preamble():
    rows = parse_connections_csv(CSV)
    assert [r["first name"] for r in rows] == ["Jane", "Bob", "Ana", "Sam"]
    assert rows[0]["company"] == "Global Payments Inc."


def test_parse_rejects_other_files():
    with pytest.raises(ConnectionsFileError):
        parse_connections_csv("Name,Title\nx,y\n")


def test_import_never_stores_emails(session, csv_path):
    assert import_connections(session, csv_path, "Me", aliases=ALIASES) == 4
    conns = session.exec(select(Connection)).all()
    assert len(conns) == 4
    assert not hasattr(Connection, "email")
    assert all("example.com" not in str(c.model_dump()) for c in conns)


def test_reimport_replaces_only_that_owner(session, csv_path, tmp_path):
    import_connections(session, csv_path, "Me", aliases=ALIASES)
    import_connections(session, csv_path, "Dad", aliases=ALIASES)
    smaller = tmp_path / "dad.csv"
    smaller.write_text(
        "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
        "Pat,Kim,,,Delta Air Lines,IT Director,05 Dec 2026\n"
    )
    import_connections(session, smaller, "Dad", aliases=ALIASES)
    assert owner_counts(session) == [("Dad", 1), ("Me", 4)]
    assert remove_owner(session, "Dad") == 1
    assert owner_counts(session) == [("Me", 4)]


def test_import_rejects_blank_owner(session, csv_path):
    with pytest.raises(ConnectionsFileError):
        import_connections(session, csv_path, "  ", aliases=ALIASES)


def test_network_hits_match_aliases_and_skip_strangers(session, csv_path):
    import_connections(session, csv_path, "Dad", aliases=ALIASES)
    gp = _job(session, "Global Payments", 1)
    other = _job(session, "Unrelated Corp", 2)
    hits = network_hits(session, [gp, other], aliases=ALIASES)
    assert set(hits) == {gp.id}
    # Jane (Global Payments Inc.) and Bob (TSYS, an alias) both count.
    assert sorted(c.full_name for c in hits[gp.id]) == ["Bob Ray", "Jane Doe"]


def test_network_hits_empty_without_imports(session):
    job = _job(session, "Global Payments", 1)
    assert network_hits(session, [job], aliases=ALIASES) == {}


def test_connections_for_job_lists_own_network_first(session, csv_path):
    import_connections(session, csv_path, "Dad", aliases=ALIASES)
    import_connections(session, csv_path, "Me", aliases=ALIASES)
    job = _job(session, "Global Payments", 1)
    conns = connections_for_job(session, job, aliases=ALIASES)
    assert [c.owner for c in conns] == ["Me", "Me", "Dad", "Dad"]


def test_network_companies_splits_open_jobs_and_source_ideas(session, csv_path):
    import_connections(session, csv_path, "Me", aliases=ALIASES)
    _job(session, "Global Payments", 1)
    _job(session, "Global Payments", 2, state=JobState.APPLIED)  # not open
    rows = {r.key: r for r in network_companies(session, ["Global Payments"], aliases=ALIASES)}
    # Sam has no company, so only two companies.
    assert set(rows) == {"global payments", "acme widgets"}
    assert rows["global payments"].open_jobs == 1
    assert rows["global payments"].is_source
    # Named the way the source is, not "Global Payments Inc." or "TSYS".
    assert rows["global payments"].name == "Global Payments"
    assert rows["acme widgets"].name == "Acme Widgets, LLC"
    assert not rows["acme widgets"].is_source
    assert rows["acme widgets"].owners == ["Me"]


def test_cli_network_import_list_remove(tmp_path, csv_path, monkeypatch, capsys):
    settings = Settings()
    settings.paths.database = str(tmp_path / "cli.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)

    cli_module.cmd_network_import(argparse.Namespace(csv_path=csv_path, owner="Dad"))
    cli_module.cmd_network_list(argparse.Namespace())
    out = capsys.readouterr().out
    assert "Imported 4 connection(s) for Dad." in out
    assert "Dad: 4 connection(s)" in out

    cli_module.cmd_network_remove(argparse.Namespace(owner="Dad"))
    with get_session(settings.database_path) as s:
        assert s.exec(select(Connection)).all() == []


def test_cli_network_import_bad_file_exits(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "cli.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    bad = tmp_path / "notes.csv"
    bad.write_text("hello\n")
    with pytest.raises(SystemExit):
        cli_module.cmd_network_import(argparse.Namespace(csv_path=bad, owner="Me"))


# --- People to talk to -------------------------------------------------------


@pytest.mark.parametrize(
    "position, kind",
    [
        ("Technical Recruiter", "recruiter"),
        ("Talent Acquisition Partner", "recruiter"),
        ("Information Technology Service Desk", "it"),
        ("IT Manager", "it"),
        ("Junior Business Systems Analyst", "it"),
        ("Network Engineer", "it"),
        ("Sales Development Representative", "sales"),
        ("Software Sales Manager", "sales"),
        ("Account Executive | Healthcare", "sales"),
        # Words that look right but aren't.
        ("Owl Network On-Air Talent intern", None),
        ("Recruitment Officer", None),
        ("Sales Associate", None),
        ("Make it happen coach", None),
        ("Server", None),
        ("", None),
        (None, None),
    ],
)
def test_contact_kind(position, kind):
    assert contact_kind(position) == kind


def test_new_alias_applies_without_reimporting(session, csv_path):
    import_connections(session, csv_path, "Me", aliases={})
    job = _job(session, "Global Payments", 1)
    assert len(connections_for_job(session, job, aliases={})) == 1
    assert len(connections_for_job(session, job, aliases=ALIASES)) == 2
    assert len(network_hits(session, [job], aliases=ALIASES)[job.id]) == 2


def test_shipped_aliases_cover_the_ksu_college():
    aliases = load_aliases()
    college = "Kennesaw State University—Wellstar College of Health and Human Services"
    assert company_key(college, aliases) == company_key("Kennesaw State University", aliases)


def test_applied_companies_groups_and_drops_employer_rejections(session, csv_path):
    import_connections(session, csv_path, "Me", aliases=ALIASES)
    _job(session, "Aardvark Co", 1, state=JobState.APPLIED)
    _job(session, "TSYS", 2, state=JobState.APPLIED)
    _job(session, "Global Payments", 3, state=JobState.APPLIED)
    turned_down = _job(session, "Nope Co", 4, state=JobState.APPLIED)
    record_event(session, turned_down, OutcomeKind.EMPLOYER_REJECTED)
    record_event(session, turned_down, OutcomeKind.FOLLOWED_UP)
    _job(session, "Still Open Co", 5)

    rows = applied_companies(session, aliases=ALIASES)
    # Where you know someone comes first, then by name.
    assert [(r.key, len(r.jobs), len(r.connections)) for r in rows] == [
        ("global payments", 2, 2),
        ("aardvark", 1, 0),
    ]


def test_people_to_talk_to_puts_applied_then_open_first(session, tmp_path):
    path = tmp_path / "c.csv"
    path.write_text(
        "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
        "Rec,Ruiter,,,Staffing Co,Recruiter,\n"
        "Des,Ktop,,,Elsewhere,IT Technician,\n"
        "Bar,Ista,,,Coffee Co,Barista,\n"
        "Op,En,,,Open Co,Accountant,\n"
        "App,Lied,,,Applied Co,Accountant,\n"
    )
    import_connections(session, path, "Me", aliases={})
    _job(session, "Open Co", 1)
    _job(session, "Applied Co", 2, state=JobState.APPLIED)
    people = people_to_talk_to(
        network_companies(session, [], aliases={}), applied_companies(session, aliases={})
    )
    # The barista has no reason to be listed.
    assert [p.connection.first_name for p in people] == ["App", "Op", "Des", "Rec"]


def test_find_someone_link_is_encoded_and_drops_parentheses():
    url = linkedin_people_search_url("AT&T (Georgia)", "Georgia College")
    assert url == "https://www.linkedin.com/search/results/people/?keywords=AT%26T+Georgia+College"
    assert linkedin_people_search_url("Acme", "").endswith("keywords=Acme")
