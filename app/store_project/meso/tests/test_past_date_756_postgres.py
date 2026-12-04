"""PostgreSQL regressions for past-date entry (#756).

SQLite drops ``FOR UPDATE`` entirely, so the SQLite suite cannot see a lock
clause PostgreSQL refuses. The coach's ``session_log_date`` shipped with
``select_for_update(no_key=True).select_related("relationship")`` on Plan:
``relationship`` is a nullable FK (a LEFT OUTER JOIN), and PostgreSQL answers
"FOR NO KEY UPDATE cannot be applied to the nullable side of an outer join",
a 500 on every call. These tests run each new #756 write and read on the real
backend.
"""

from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from store_project.meso import adherence
from store_project.meso import settle
from store_project.meso.models import SessionLog
from store_project.meso.tests.test_parse_at_commit import log_post
from store_project.meso.tests.test_parse_at_commit import seed
from store_project.meso.tests.test_past_date_756 import coach_set
from store_project.meso.tests.test_past_date_756 import date_url
from store_project.meso.tests.test_past_date_756 import dated_write
from store_project.meso.tests.test_past_date_756 import days_ago
from store_project.meso.tests.test_past_date_756 import iso
from store_project.meso.tests.test_past_date_756 import post_date

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        connection.vendor != "postgresql",
        reason="SQLite ignores FOR UPDATE, so it cannot see a refused lock clause.",
    ),
]


def test_the_coach_moves_a_log_date(client):
    s = seed()
    client.force_login(s.coach)
    log = coach_set(client, s)

    resp = post_date(client, date_url(s), iso(days_ago(14)))

    assert resp.status_code == 200, resp.content
    log.refresh_from_db()
    assert log.date == days_ago(14)


def test_the_athlete_backdates_a_new_log_then_moves_it(client):
    s = seed()
    client.force_login(s.athlete)

    resp = dated_write(client, s, "100 x 5", iso(days_ago(14)))
    assert resp.status_code == 200, resp.content
    log = SessionLog.objects.get(session=s.session, athlete=s.athlete)
    assert log.date == days_ago(14)

    resp = log_post(client, s.session, {"date": iso(days_ago(10)), "date_only": True})
    assert resp.status_code == 200, resp.content
    log.refresh_from_db()
    assert log.date == days_ago(10)


def test_cadence_and_settle_read_a_backdated_log(client):
    s = seed()
    client.force_login(s.athlete)
    assert dated_write(client, s, "100 x 5", iso(days_ago(14))).status_code == 200
    log = SessionLog.objects.get(session=s.session, athlete=s.athlete)
    assert SessionLog.objects.backdated().filter(pk=log.pk).exists()
    assert not SessionLog.objects.not_backdated().filter(pk=log.pk).exists()

    # Quiet for longer than the backdated period, far short of the 24h one.
    SessionLog.objects.filter(pk=log.pk).update(
        last_activity_at=timezone.now() - timedelta(minutes=90)
    )
    assert settle.settle_quiet_logs() == 1
    log.refresh_from_db()
    assert log.status == SessionLog.Status.DONE

    link = s.plan.relationship
    assert adherence.link_last_trained(link).pk == log.pk
    assert adherence.link_recency_days(link) == 14
    assert adherence.link_session_count(link) == 1
    assert [entry.pk for entry in adherence.recent_logs(s.coach)] == [log.pk]
