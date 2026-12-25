from __future__ import annotations

from job_agent.config import LocationFilterSettings, load_settings
from job_agent.discover.base import RawJob
from job_agent.discover.filters import matches_location
from job_agent.models import ATSType

GEORGIA_CITIES = {
    "metro_atlanta": ["Atlanta", "Marietta", "Snellville"],
    "gainesville_area": ["Gainesville", "Buford"],
    "milledgeville_area": ["Milledgeville", "Macon"],
}


def _job(location: str, remote: bool = False) -> RawJob:
    return RawJob(
        external_id="1",
        ats_type=ATSType.GREENHOUSE,
        company="Acme",
        title="IT Support Technician",
        url="https://example.com/jobs/1",
        location=location,
        remote=remote,
        description_raw="",
    )


def _filter(**overrides) -> LocationFilterSettings:
    return LocationFilterSettings(georgia_cities=GEORGIA_CITIES, **overrides)


def test_listed_ga_city_matches_with_state_abbreviation():
    assert matches_location(_job("Atlanta, GA"), _filter())


def test_listed_ga_city_matches_with_full_state_name():
    assert matches_location(_job("Snellville, Georgia"), _filter())


def test_hybrid_prefix_format_matches():
    assert matches_location(_job("Hybrid - Atlanta, GA"), _filter())


def test_gainesville_ga_matches():
    assert matches_location(_job("Gainesville, GA"), _filter())


def test_gainesville_florida_does_not_match():
    # same city name, wrong state -- must not false-positive on substring city match
    assert not matches_location(_job("Gainesville, FL"), _filter())


def test_unlisted_georgia_city_does_not_match():
    # Savannah is a real GA city but outside the configured commute areas
    assert not matches_location(_job("Savannah, GA"), _filter())


def test_bare_georgia_matches_when_enabled():
    assert matches_location(_job("Georgia"), _filter())
    assert matches_location(_job("Remote, GA"), _filter(), )


def test_bare_georgia_does_not_match_when_disabled():
    assert not matches_location(_job("Georgia"), _filter(accept_bare_georgia=False))


def test_remote_us_matches_when_enabled():
    assert matches_location(_job("Remote, United States", remote=True), _filter())
    assert matches_location(_job("Remote", remote=True), _filter())


def test_remote_usa_abbreviation_matches():
    # Regression: a real posting ("IT Support Specialist" at CompTech
    # Computer Technologies) used "Remote USA" verbatim and was wrongly
    # excluded -- the old regex only recognized the bare "us" token.
    assert matches_location(_job("Remote USA", remote=True), _filter())


def test_remote_non_us_does_not_match_on_remote_alone():
    job = _job("Remote, Canada", remote=True)
    assert not matches_location(job, _filter())


def test_virtual_alone_matches_like_remote():
    # Workday's own remoteType facet uses "Virtual" as its fully-remote
    # label -- treat it the same as "remote".
    assert matches_location(_job("Virtual", remote=True), _filter())


def test_virtual_ga_matches_via_bare_georgia():
    # Real case: a Wellstar posting's locationsText was literally
    # "VIRTUAL-GA" and was wrongly rejected because "virtual" wasn't
    # recognized as a generic/remote-equivalent word.
    assert matches_location(_job("VIRTUAL-GA"), _filter())


def test_virtual_usa_matches():
    assert matches_location(_job("Virtual, USA", remote=True), _filter())


def test_virtual_non_us_does_not_match_on_virtual_alone():
    job = _job("Virtual, Canada", remote=True)
    assert not matches_location(job, _filter())


def test_remote_us_does_not_match_when_disabled():
    job = _job("Remote, United States", remote=True)
    assert not matches_location(job, _filter(accept_remote_us=False))


def test_non_georgia_city_does_not_match():
    assert not matches_location(_job("Austin, TX"), _filter())


def test_listed_city_matches_without_state_marker():
    # Regression: real Workday postings often name a city without
    # repeating "GA"/"Georgia" at all, e.g. Grady Health System's
    # "Main Grady Campus (Downtown Atlanta)" and "East Atlanta" -- these
    # were wrongly rejected because has_ga gated the city check entirely.
    assert matches_location(_job("Main Grady Campus (Downtown Atlanta)"), _filter())
    assert matches_location(_job("East Atlanta"), _filter())


def test_listed_city_with_explicit_other_state_still_does_not_match():
    # Smyrna is configured (metro_atlanta), but Smyrna, TN is a real,
    # different city -- the explicit "TN" must still reject it, the
    # same rule as the existing Gainesville/FL case above.
    assert not matches_location(_job("Smyrna, TN"), _filter())


def test_unlisted_city_without_state_marker_still_does_not_match():
    # A city name alone, with no state marker and not in the configured
    # list, must still be rejected -- the fix only affects configured
    # cities, not a blanket "any city name passes" relaxation.
    assert not matches_location(_job("Downtown Seattle"), _filter())


def test_case_insensitive_matching():
    assert matches_location(_job("ATLANTA, ga"), _filter())
    assert matches_location(_job("milledgeville, georgia"), _filter())


def test_several_places_are_checked_one_at_a_time():
    # Real Gusto location (Dec 2026): Denver used to rule out Atlanta.
    assert matches_location(_job("Atlanta, GA - Hybrid; Denver, CO - Hybrid"), _filter())
    assert not matches_location(_job("Gainesville, FL; Denver, CO"), _filter())
    # A remote job whose places are all abroad is still not remote US.
    assert not matches_location(_job("Remote; London", remote=True), _filter())


def test_state_list_that_includes_georgia_matches():
    # Real NinjaOne location format (Dec 2026).
    states = "Florida, USA; Georgia, USA; Maine, USA; New Jersey, USA"
    assert matches_location(_job(states), _filter())
    assert matches_location(_job("Georgia, USA"), _filter())
    assert matches_location(_job("Georgia, United States"), _filter())
    assert not matches_location(_job(states), _filter(accept_bare_georgia=False))


def test_state_list_without_georgia_or_with_unlisted_ga_city_does_not_match():
    assert not matches_location(_job("Florida, USA; Maine, USA"), _filter())
    assert not matches_location(_job("Savannah, GA; Denver, CO"), _filter())
    assert not matches_location(_job("Tbilisi, Georgia; Berlin, Germany"), _filter())


def test_configured_athens_area():
    location_filter = load_settings().filters.location
    for place in ["Athens, GA", "Watkinsville, GA"]:
        assert matches_location(_job(place), location_filter), place
    for place in ["Athens, OH", "Athens, TN"]:
        assert not matches_location(_job(place), location_filter), place


def test_georgia_city_name_in_another_state_or_country_does_not_match():
    location_filter = load_settings().filters.location
    for place in [
        "Dallas, Texas", "Dallas, Texas, United States", "Dallas, Texas (Hybrid)", "Dallas, Texas - Hybrid",
        "Gainesville, Florida", "Athens, Ohio", "Athens, Greece", "Dallas, Texas; Austin, Texas",
    ]:
        assert not matches_location(_job(place), location_filter), place
    for place in [
        "Dallas, GA", "Dallas, Georgia", "Dallas", "Dallas, Texas; Atlanta, Georgia",
        "Atlanta, Georgia, United States", "Washington Road, East Point", "Virginia Avenue, Atlanta",
        "Texas, USA; Georgia, USA; Florida, USA",
    ]:
        assert matches_location(_job(place), location_filter), place
