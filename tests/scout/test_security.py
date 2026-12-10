"""Security alerts: advisory selection, re-send rule, topic links and alert text (spec §6.7)."""
from datetime import UTC, date, datetime, time, timedelta

import pytest
from psycopg.types.json import Jsonb

from radar.scout.items import RawItem, save_items
from radar.scout.runs import start_run
from radar.scout.security import (
    alert_text,
    item_mentions,
    security_news,
    select_alerts,
    send_payload,
)

AS_OF = date(2026, 12, 9)
CFG = {"enabled": True, "ecosystems": ["pip", "npm"], "severities": ["high", "critical"]}


def _at(day: date, hour: int = 12) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def _pkg(name, fixed="1.0.1", ecosystem="pip", rng="< 1.0.1"):
    return {"ecosystem": ecosystem, "name": name, "vulnerable_range": rng, "fixed_version": fixed}


def _advisory(db, run_id, ghsa, *, severity="high", packages=None, cve=None,
              published=None, updated=None, summary=None):
    """Store a `ghsa` raw item shaped like `advisories._to_item` output."""
    published = published or _at(AS_OF - timedelta(days=30))
    updated = updated or published
    save_items(db, run_id, [RawItem(
        source="ghsa", external_id=ghsa, url=f"https://github.com/advisories/{ghsa}",
        title=summary or f"Summary of {ghsa}", text="", created_at=published,
        metrics={"cve_id": cve, "severity": severity,
                 "packages": packages if packages is not None else [_pkg(f"pkg-{ghsa}")],
                 "published_at": published.isoformat(), "updated_at": updated.isoformat()},
        author_hash=None)])
    db.commit()


def _sent(db, run_id, ghsa, payload):
    db.execute("insert into sends (run_id, advisory_id, channel, status, payload, slack_ts)"
               " values (%s, %s, 'security', 'sent', %s, '1.0')", (run_id, ghsa, Jsonb(payload)))
    db.commit()


def _topic(db, name, kind="security", description=None):
    return db.execute(
        "insert into topics (name, canonical_name, kind, topic_type, description, first_seen)"
        " values (%s, lower(%s), %s, 'news', %s, %s) returning topic_id",
        (name, name, kind, description, AS_OF)).fetchone()["topic_id"]


def _item(db, run_id, topic_id, ext, created, *, title="", text="", url=None):
    save_items(db, run_id, [RawItem(source="hn", external_id=ext, url=url, title=title,
                                    text=text, created_at=created, metrics={},
                                    author_hash=None)])
    item_id = db.execute("select item_id from raw_items where source = 'hn'"
                         " and external_id = %s", (ext,)).fetchone()["item_id"]
    db.execute("insert into item_topics values (%s, %s)", (item_id, topic_id))
    db.commit()


def _ids(alerts):
    return [a["ghsa_id"] for a in alerts]


def test_resend_only_on_severity_rise_or_new_fix(db):
    earlier = start_run(db, AS_OF - timedelta(days=3), "live")
    run_id = start_run(db, AS_OF, "live")
    today = _at(AS_OF)
    no_fix = [_pkg("a", fixed=None)]
    _advisory(db, earlier, "GHSA-new", updated=today)
    _advisory(db, earlier, "GHSA-rose", severity="critical", updated=today)
    _sent(db, earlier, "GHSA-rose", {"severity": "high", "packages": [_pkg("pkg-GHSA-rose")]})
    _advisory(db, earlier, "GHSA-fixed", packages=[_pkg("a", fixed="2.0.0", rng="< 2.0.0")],
              updated=today)
    _sent(db, earlier, "GHSA-fixed", {"severity": "high", "packages": no_fix})
    # Updated today (e.g. a reference added), but severity and fixes are as last sent.
    _advisory(db, earlier, "GHSA-same", updated=today, packages=no_fix)
    _sent(db, earlier, "GHSA-same", {"severity": "high", "packages": no_fix})
    # Severity fell from critical: never re-sent.
    _advisory(db, earlier, "GHSA-fell", updated=today)
    _sent(db, earlier, "GHSA-fell", {"severity": "critical", "packages": [_pkg("pkg-GHSA-fell")]})

    alerts = {a["ghsa_id"]: a for a in select_alerts(db, run_id, AS_OF, cfg=CFG)}

    assert set(alerts) == {"GHSA-new", "GHSA-rose", "GHSA-fixed"}
    assert alerts["GHSA-new"]["reason"] == "new"
    assert alerts["GHSA-rose"]["reason"] == "severity_rose"
    assert alerts["GHSA-fixed"]["reason"] == "fix_added"


def test_resend_compares_with_the_latest_send(db):
    first = start_run(db, AS_OF - timedelta(days=5), "live")
    second = start_run(db, AS_OF - timedelta(days=2), "live")
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, first, "GHSA-x", severity="critical", updated=_at(AS_OF))
    _sent(db, first, "GHSA-x", {"severity": "high", "packages": [_pkg("pkg-GHSA-x")]})
    _sent(db, second, "GHSA-x", {"severity": "critical", "packages": [_pkg("pkg-GHSA-x")]})

    assert select_alerts(db, run_id, AS_OF, cfg=CFG) == []


@pytest.mark.parametrize("status", ["failed", "pending"])
def test_resend_ignores_sends_that_were_never_posted(db, status):
    """Sent means posted (a `slack_ts`): a failed send, or one left pending by a crash, never
    reached Slack, so the advisory counts as never sent, and such a re-send doesn't replace
    the last real send."""
    earlier = start_run(db, AS_OF - timedelta(days=3), "live")
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, earlier, "GHSA-unposted", updated=_at(AS_OF))
    _advisory(db, earlier, "GHSA-rose", severity="critical", updated=_at(AS_OF))
    for ghsa, severity in [("GHSA-unposted", "high"), ("GHSA-rose", "critical")]:
        db.execute("insert into sends (run_id, advisory_id, channel, status, payload)"
                   " values (%s, %s, 'security', %s, %s)",
                   (run_id, ghsa, status, Jsonb({"severity": severity,
                                                 "packages": [_pkg(f"pkg-{ghsa}")]})))
    _sent(db, earlier, "GHSA-rose", {"severity": "high", "packages": [_pkg("pkg-GHSA-rose")]})

    alerts = {a["ghsa_id"]: a["reason"] for a in select_alerts(db, run_id, AS_OF, cfg=CFG)}

    assert alerts == {"GHSA-unposted": "new", "GHSA-rose": "severity_rose"}


def test_fix_added_for_one_of_two_ranges_of_a_package(db):
    earlier = start_run(db, AS_OF - timedelta(days=3), "live")
    run_id = start_run(db, AS_OF, "live")
    before = [_pkg("lib", fixed="1.2.3", rng="< 1.2.3"), _pkg("lib", fixed=None, rng=">= 2.0")]
    after = [_pkg("lib", fixed="1.2.3", rng="< 1.2.3"),
             _pkg("lib", fixed="2.0.1", rng=">= 2.0, < 2.0.1")]
    _advisory(db, earlier, "GHSA-two", packages=after, updated=_at(AS_OF))
    _sent(db, earlier, "GHSA-two", {"severity": "high", "packages": before})

    assert [a["reason"] for a in select_alerts(db, run_id, AS_OF, cfg=CFG)] == ["fix_added"]


def test_only_advisories_updated_or_published_on_as_of_pass_the_config_filter(db):
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, run_id, "GHSA-updated", updated=_at(AS_OF, 0))
    _advisory(db, run_id, "GHSA-published", published=_at(AS_OF, 23),
              updated=_at(AS_OF + timedelta(days=2)))
    _advisory(db, run_id, "GHSA-yesterday", updated=_at(AS_OF - timedelta(days=1), 23))
    _advisory(db, run_id, "GHSA-tomorrow", updated=_at(AS_OF + timedelta(days=1), 0))
    _advisory(db, run_id, "GHSA-moderate", severity="moderate", updated=_at(AS_OF))
    _advisory(db, run_id, "GHSA-maven", packages=[_pkg("log4j", ecosystem="maven")],
              updated=_at(AS_OF))
    _advisory(db, run_id, "GHSA-mixed", updated=_at(AS_OF),
              packages=[_pkg("log4j", ecosystem="maven"), _pkg("left-pad", ecosystem="npm")])

    alerts = {a["ghsa_id"]: a for a in select_alerts(db, run_id, AS_OF, cfg=CFG)}

    assert set(alerts) == {"GHSA-updated", "GHSA-published", "GHSA-mixed"}
    # Only packages in the configured ecosystems are kept.
    assert [p["name"] for p in alerts["GHSA-mixed"]["packages"]] == ["left-pad"]


def test_topic_mentioned_advisory_ranks_first(db):
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, run_id, "GHSA-crit-old", severity="critical", updated=_at(AS_OF, 1))
    _advisory(db, run_id, "GHSA-crit-new", severity="critical", updated=_at(AS_OF, 9))
    _advisory(db, run_id, "GHSA-by-pkg", packages=[_pkg("requests")], updated=_at(AS_OF, 2))
    _advisory(db, run_id, "GHSA-by-cve", cve="CVE-2026-1234", updated=_at(AS_OF, 3))
    _advisory(db, run_id, "GHSA-abcd-efgh-ijkl", updated=_at(AS_OF, 4))
    _advisory(db, run_id, "GHSA-hyphen", packages=[_pkg("oauthlib")], updated=_at(AS_OF, 5))
    _advisory(db, run_id, "GHSA-stale", packages=[_pkg("stalepkg")], updated=_at(AS_OF, 6))
    incident = _topic(db, "requests credential leak")
    # Package name inside HN HTML, case-insensitive.
    _item(db, run_id, incident, "1", _at(AS_OF - timedelta(days=2)),
          text="<p>Upgrade <b>Requests</b> now</p>")
    _item(db, run_id, incident, "2", _at(AS_OF), title="cve-2026-1234 explained",
          text="see ghsa-abcd-efgh-ijkl; requests-oauthlib is fine")
    old = _topic(db, "old incident")  # no item in days 0-2
    _item(db, run_id, old, "3", _at(AS_OF - timedelta(days=3)), title="stalepkg hacked")
    course = _topic(db, "Course topic", kind="course")
    _item(db, run_id, course, "4", _at(AS_OF), title="stalepkg tutorial")

    alerts = select_alerts(db, run_id, AS_OF, cfg=CFG)

    assert _ids(alerts) == ["GHSA-abcd-efgh-ijkl", "GHSA-by-cve", "GHSA-by-pkg",
                            "GHSA-crit-new", "GHSA-crit-old", "GHSA-stale", "GHSA-hyphen"]
    by_id = {a["ghsa_id"]: a for a in alerts}
    assert by_id["GHSA-by-pkg"]["topic_ids"] == [incident]
    assert by_id["GHSA-hyphen"]["topic_ids"] == []  # "requests-oauthlib" is not "oauthlib"


def test_security_news_excludes_matched_advisories(db):
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, run_id, "GHSA-one", packages=[_pkg("requests")], updated=_at(AS_OF))
    matched = _topic(db, "requests leak")
    _item(db, run_id, matched, "1", _at(AS_OF), title="requests leaks tokens")
    news = _topic(db, "Big breach", description="A company lost user data.")
    for i in range(4):
        _item(db, run_id, news, f"n{i}", _at(AS_OF - timedelta(days=1), i),
              title=f"Breach &amp; story {i}", url=f"https://example.com/{i}")
    _item(db, run_id, news, "future", _at(AS_OF + timedelta(days=1)), title="later",
          url="https://example.com/later")
    old = _topic(db, "Old breach")
    _item(db, run_id, old, "o", _at(AS_OF - timedelta(days=3)), title="old")
    course = _topic(db, "Post-quantum crypto", kind="course")
    _item(db, run_id, course, "c", _at(AS_OF), title="pq")

    rows = security_news(db, run_id, AS_OF, cfg=CFG)

    assert rows == [{
        "topic_id": news, "name": "Big breach", "description": "A company lost user data.",
        "links": [{"title": f"Breach & story {i}", "url": f"https://example.com/{i}"}
                  for i in (3, 2, 1)],
    }]


def test_alert_text_exact():
    adv = {"ghsa_id": "GHSA-9wx4-h78v-vm56", "cve_id": "CVE-2026-1234", "severity": "critical",
           "url": "https://github.com/advisories/GHSA-9wx4-h78v-vm56",
           "summary": "Requests leaks credentials on redirect",
           "packages": [_pkg("requests", fixed="2.32.4", rng="<2.32.4")]}

    assert alert_text(adv) == (
        "*critical* · pip `requests` &lt;2.32.4 → fix 2.32.4 · CVE-2026-1234 · "
        "<https://github.com/advisories/GHSA-9wx4-h78v-vm56|GHSA-9wx4-h78v-vm56>\n"
        "Requests leaks credentials on redirect")


def test_alert_text_no_fix_and_multiple_packages():
    adv = {"ghsa_id": "GHSA-m6xr-c2x3-g93f", "cve_id": None, "severity": "high",
           "url": "https://github.com/advisories/GHSA-m6xr-c2x3-g93f",
           "summary": "Malicious code in mrbios (PyPI) & <friends>",
           "packages": [_pkg("mrbios", fixed=None, rng="= 0.1.1"),
                        _pkg("mrbios-cli", fixed="0.3.0", rng=">= 0.2, < 0.3.0",
                             ecosystem="npm")]}

    assert alert_text(adv) == (
        "*high* · <https://github.com/advisories/GHSA-m6xr-c2x3-g93f|GHSA-m6xr-c2x3-g93f>\n"
        "pip `mrbios` = 0.1.1 no fix yet\n"
        "npm `mrbios-cli` &gt;= 0.2, &lt; 0.3.0 → fix 0.3.0\n"
        "Malicious code in mrbios (PyPI) &amp; &lt;friends&gt;")

    single = {**adv, "packages": adv["packages"][:1]}
    assert alert_text(single) == (
        "*high* · pip `mrbios` = 0.1.1 no fix yet · "
        "<https://github.com/advisories/GHSA-m6xr-c2x3-g93f|GHSA-m6xr-c2x3-g93f>\n"
        "Malicious code in mrbios (PyPI) &amp; &lt;friends&gt;")


def test_send_payload_round_trips_through_the_resend_rule(db):
    earlier = start_run(db, AS_OF, "live")
    run_id = start_run(db, AS_OF, "live")  # a re-run of the same day
    _advisory(db, earlier, "GHSA-p", updated=_at(AS_OF))
    first = select_alerts(db, earlier, AS_OF, cfg=CFG)
    _sent(db, earlier, "GHSA-p", send_payload(first[0]))

    assert select_alerts(db, run_id, AS_OF, cfg=CFG) == []


def test_medium_to_high_is_a_severity_rise(db):
    earlier = start_run(db, AS_OF - timedelta(days=3), "live")
    run_id = start_run(db, AS_OF, "live")
    _advisory(db, earlier, "GHSA-med", severity="high", updated=_at(AS_OF))
    _sent(db, earlier, "GHSA-med", {"severity": "medium", "packages": [_pkg("pkg-GHSA-med")]})
    _advisory(db, earlier, "GHSA-medium-now", severity="medium", updated=_at(AS_OF))
    # GitHub REST says "medium", GraphQL says "moderate": same rank, so not a rise.
    _advisory(db, earlier, "GHSA-same-rank", severity="moderate", updated=_at(AS_OF))
    _sent(db, earlier, "GHSA-same-rank",
          {"severity": "medium", "packages": [_pkg("pkg-GHSA-same-rank")]})

    alerts = select_alerts(db, run_id, AS_OF, cfg=CFG)
    assert [(a["ghsa_id"], a["reason"]) for a in alerts] == [("GHSA-med", "severity_rose")]
    wide = {**CFG, "severities": ["medium", "moderate", "high", "critical"]}
    assert {a["ghsa_id"] for a in select_alerts(db, run_id, AS_OF, cfg=wide)} == {
        "GHSA-med", "GHSA-medium-now"}


def _adv(*names, ghsa="GHSA-aaaa-bbbb-cccc", cve="CVE-2026-9999"):
    return {"ghsa_id": ghsa, "cve_id": cve, "packages": [_pkg(n) for n in names]}


@pytest.mark.parametrize(("name", "title", "text", "expected"), [
    ("ip", "", "Attackers logged the IP address", False),
    ("next", "Patch due next week", "", False),
    ("send", "", "they send tokens to a remote host", False),
    ("next", "", "Upgrade next@15.2.3 today", True),
    ("next", "", "Pinned next==15.2 in CI", True),
    ("next", "", "We run next 15.2.3 in prod", True),
    ("next", "", "the next 2.0 release", False),
    ("ip", "", "traffic from attacker IP 10.0.0.1", False),
    ("next", "", "Run npm install next to update", True),
    ("next", "", "the package called next", True),
    ("ip", "", "<p>Check <code>ip</code> in your lockfile</p>", True),
    ("ip", "The `ip` module is backdoored", "", True),
    ("ip", "", "IP addresses leaked, see GHSA-aaaa-bbbb-cccc", True),
    ("requests", "", "a flaw in the requests library", True),
    ("pkg", "", "compromised @org/pkg release", False),
    ("lodash", "", "compromised @evil/lodash release", False),  # distinctive, still not it
    ("@org/pkg", "", "compromised @org/pkg release", True),
    ("debug", "", "hard to debug this backdoor", False),
    # Fix round 2: only install phrases count as keyword context.
    ("next", "", "Attackers compromised 18 npm packages. Next, they pivoted", False),
    ("next", "", "The npm registry, next to GitHub, was hit", False),
    ("send", "", "pip users should send reports", False),
    ("ip", "", "run `foo` then check the ip of the host and `bar`", False),
    ("next", "", "contact next@1password.com", False),
    ("next", "", "npm install -D next", True),
    ("next", "", "npm i next", True),
    ("next", "", "npm next", True),
    ("send", "", "pip install send", True),
    ("next", "", "next@15.0.0-canary.1", True),
    ("next", "", "Upgrade to next@15.2.3.", True),
    ("next", "", "Upgrade to next 15.2.3.", True),
])
def test_package_mentions_need_distinctive_names_or_package_context(name, title, text, expected):
    assert item_mentions(_adv(name), title, text) is expected


def test_ids_match_whole_word_case_insensitive():
    assert item_mentions(_adv("x"), "", "see ghsa-aaaa-bbbb-cccc")
    assert item_mentions(_adv("x"), "cve-2026-9999 explained", "")
    assert not item_mentions(_adv("x"), "", "CVE-2026-99990")
