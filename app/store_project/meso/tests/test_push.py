"""Athlete slice Phase 4b — web push (decisions S3/S7).

The push peer of Phase 4a's delivery email. Three seams:

- **subscribe / unsubscribe** (``/meso/api/me/push/...``): the athlete's browser
  registers its ``PushSubscription`` (endpoint + keys); the row is owned by the
  logged-in athlete, unique per endpoint (re-subscribing upserts), and only the
  owner can drop it.
- **the sender** (``meso.push``): signs + sends an encrypted push per device,
  prunes dead endpoints (404/410 Gone), and is a silent no-op when VAPID keys
  aren't configured — the same graceful degradation as the no-address email.
- **the deliver hook**: a successful deliver pushes to the athlete's devices,
  best-effort (a push failure never rolls back or 500s the deliver) and
  athlete-only (never the coach).

The network send (``pywebpush.webpush``) is always mocked — these tests exercise
our wiring, signing arguments, pruning, and scoping, never a real push service.
The deliver hook is deferred to ``transaction.on_commit``, so the integration
tests wrap the request in ``django_capture_on_commit_callbacks`` (the Phase 4a
idiom).
"""

import json
from unittest import mock

import pytest
from django.test import override_settings
from django.urls import reverse
from pywebpush import WebPushException

from store_project.meso import push as meso_push
from store_project.meso.factories import CoachAthleteFactory
from store_project.meso.factories import MesocycleFactory
from store_project.meso.factories import PlanFactory
from store_project.meso.factories import WeekFactory
from store_project.meso.models import Plan
from store_project.meso.models import PushSubscription
from store_project.meso.tests._helpers import day
from store_project.meso.tests._helpers import presc
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

PUSH_PATH = "store_project.meso.push.webpush"
DISABLED = dict(MESO_VAPID_PUBLIC_KEY="", MESO_VAPID_PRIVATE_KEY="")


def make_sub(
    athlete, endpoint="https://fcm.googleapis.com/fcm/send/abc", p256dh="pk", auth="ak"
):
    return PushSubscription.objects.create(
        athlete=athlete, endpoint=endpoint, p256dh=p256dh, auth=auth
    )


def gone_exception(status):
    return WebPushException("gone", response=mock.Mock(status_code=status))


def seed_plan(coach=None, athlete=None):
    """A minimal owned plan with one current week → session → prescription."""
    rel = CoachAthleteFactory(
        coach=coach or UserFactory(), athlete=athlete or UserFactory()
    )
    plan = PlanFactory(
        relationship=rel, title="Hypertrophy Block", status=Plan.Status.ACTIVE
    )
    meso = MesocycleFactory(plan=plan, name="Hypertrophy", order=0)
    week = WeekFactory(mesocycle=meso, index=1)
    session = day(week, day_number=1, name="Lower")
    presc(session, name="Box Squat", sets="4", reps="6", load="70", rpe="7")
    return plan, week


SUBSCRIBE = reverse("meso:push_subscribe")
UNSUBSCRIBE = reverse("meso:push_unsubscribe")


def sub_body(
    endpoint="https://fcm.googleapis.com/fcm/send/abc", p256dh="pk", auth="ak"
):
    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}})


# -- model -----------------------------------------------------------------


class TestPushSubscriptionModel:
    def test_subscription_info_shape(self):
        sub = make_sub(UserFactory(), endpoint="https://p/x", p256dh="KEY", auth="AUTH")
        assert sub.as_subscription_info() == {
            "endpoint": "https://p/x",
            "keys": {"p256dh": "KEY", "auth": "AUTH"},
        }


# -- subscribe endpoint ----------------------------------------------------


class TestSubscribe:
    def test_requires_login(self, client):
        resp = client.post(SUBSCRIBE, data=sub_body(), content_type="application/json")
        assert resp.status_code == 302
        assert "/accounts/login/" in resp.url

    def test_requires_post(self, client):
        client.force_login(UserFactory())
        assert client.get(SUBSCRIBE).status_code == 405

    def test_stores_subscription_for_caller(self, client):
        athlete = UserFactory()
        client.force_login(athlete)
        resp = client.post(
            SUBSCRIBE,
            data=sub_body(p256dh="PK", auth="AK"),
            content_type="application/json",
        )
        assert resp.status_code == 201
        sub = PushSubscription.objects.get()
        assert sub.athlete == athlete
        assert sub.endpoint == "https://fcm.googleapis.com/fcm/send/abc"
        assert sub.p256dh == "PK"
        assert sub.auth == "AK"

    def test_endpoint_is_unique_upsert(self, client):
        athlete = UserFactory()
        client.force_login(athlete)
        client.post(
            SUBSCRIBE, data=sub_body(p256dh="OLD"), content_type="application/json"
        )
        client.post(
            SUBSCRIBE, data=sub_body(p256dh="NEW"), content_type="application/json"
        )
        # Same endpoint → one row, refreshed keys (no duplicate device).
        assert PushSubscription.objects.count() == 1
        assert PushSubscription.objects.get().p256dh == "NEW"

    def test_endpoint_reassigns_to_current_athlete(self, client):
        # Same browser/endpoint, different user logs in → the row follows them.
        first = UserFactory()
        make_sub(first, endpoint="https://fcm.googleapis.com/fcm/send/abc")
        second = UserFactory()
        client.force_login(second)
        client.post(SUBSCRIBE, data=sub_body(), content_type="application/json")
        assert PushSubscription.objects.count() == 1
        assert PushSubscription.objects.get().athlete == second

    @pytest.mark.parametrize(
        "body",
        [
            "{not json",
            json.dumps([]),
            json.dumps({"keys": {"p256dh": "a", "auth": "b"}}),  # no endpoint
            json.dumps({"endpoint": "https://p/x"}),  # no keys
            json.dumps({"endpoint": "https://p/x", "keys": {"auth": "b"}}),  # no p256dh
            json.dumps({"endpoint": "https://p/x", "keys": {"p256dh": "a"}}),  # no auth
            json.dumps({"endpoint": "x" * 600, "keys": {"p256dh": "a", "auth": "b"}}),
        ],
    )
    def test_bad_body_is_400_and_writes_nothing(self, client, body):
        client.force_login(UserFactory())
        resp = client.post(SUBSCRIBE, data=body, content_type="application/json")
        assert resp.status_code == 400
        assert PushSubscription.objects.count() == 0

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://push.example.com/abc",  # not HTTPS
            "ftp://push.example.com/abc",  # not HTTPS
            "https://localhost/abc",
            "https://127.0.0.1/abc",
            "https://10.0.0.5/abc",  # private
            "https://169.254.169.254/latest/meta-data/",  # cloud metadata (SSRF)
            "https://100.64.0.1/abc",  # CGNAT — non-private but not globally routable
            "https://push.example.com/abc",  # public host, but not a push service
            "https://172.23.0.3.nip.io/abc",  # resolves to an internal IP
            "https://172.23.0.3.nip.io:6379/abc",
            "https://fcm.googleapis.com.evil.com/abc",
            "https://evilfcm.googleapis.com/abc",
            "https://notify.windows.com.evil.com/abc",
            "https://notify.windows.com/abc",  # bare apex is not a WNS host
            "https://fcm.googleapis.com@evil.com/abc",  # userinfo trick
            "https://fcm.googleapis.com:6379/abc",
            "https://fcm.googleapis.com:99999/abc",  # invalid port
        ],
    )
    def test_unsafe_endpoint_rejected(self, client, endpoint):
        # The stored endpoint is fetched server-side by pywebpush at deliver time,
        # so an internal/non-HTTPS target must be refused before it's persisted.
        client.force_login(UserFactory())
        resp = client.post(
            SUBSCRIBE, data=sub_body(endpoint=endpoint), content_type="application/json"
        )
        assert resp.status_code == 400
        assert PushSubscription.objects.count() == 0


class TestAllowedPushEndpoint:
    @pytest.mark.parametrize(
        "endpoint",
        [
            "https://fcm.googleapis.com/fcm/send/abc",
            "https://updates.push.services.mozilla.com/wpush/v2/abc",
            "https://web.push.apple.com/abc",
            "https://wns2-par02p.notify.windows.com/w/?token=abc",
            "https://FCM.GoogleAPIs.com/fcm/send/abc",
            "https://fcm.googleapis.com:443/fcm/send/abc",
        ],
    )
    def test_real_push_services_accepted(self, client, endpoint):
        assert meso_push.is_allowed_push_endpoint(endpoint)
        client.force_login(UserFactory())
        resp = client.post(
            SUBSCRIBE, data=sub_body(endpoint=endpoint), content_type="application/json"
        )
        assert resp.status_code == 201


# -- unsubscribe endpoint --------------------------------------------------


class TestUnsubscribe:
    def test_removes_own_subscription(self, client):
        athlete = UserFactory()
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/abc")
        client.force_login(athlete)
        resp = client.post(
            UNSUBSCRIBE,
            data=json.dumps({"endpoint": "https://fcm.googleapis.com/fcm/send/abc"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert PushSubscription.objects.count() == 0

    def test_cannot_remove_another_athletes_subscription(self, client):
        owner = UserFactory()
        make_sub(owner, endpoint="https://fcm.googleapis.com/fcm/send/abc")
        client.force_login(UserFactory())  # someone else
        client.post(
            UNSUBSCRIBE,
            data=json.dumps({"endpoint": "https://fcm.googleapis.com/fcm/send/abc"}),
            content_type="application/json",
        )
        # The owner's subscription is untouched.
        assert PushSubscription.objects.filter(athlete=owner).count() == 1

    def test_unknown_endpoint_is_quiet_success(self, client):
        client.force_login(UserFactory())
        resp = client.post(
            UNSUBSCRIBE,
            data=json.dumps({"endpoint": "https://fcm.googleapis.com/fcm/send/nope"}),
            content_type="application/json",
        )
        assert resp.status_code == 200

    def test_requires_login(self, client):
        resp = client.post(
            UNSUBSCRIBE,
            data=json.dumps({"endpoint": "x"}),
            content_type="application/json",
        )
        assert resp.status_code == 302


# -- the sender ------------------------------------------------------------


class TestSendWebPush:
    def test_signs_and_sends(self):
        sub = make_sub(UserFactory())
        with mock.patch(PUSH_PATH) as webpush:
            sent = meso_push.send_web_push(
                sub.as_subscription_info(), {"title": "Hi", "url": "/meso/me/"}
            )
        assert sent is True
        kwargs = webpush.call_args.kwargs
        assert kwargs["subscription_info"] == sub.as_subscription_info()
        assert json.loads(kwargs["data"]) == {"title": "Hi", "url": "/meso/me/"}
        assert kwargs["vapid_private_key"]  # the configured signing key
        assert kwargs["vapid_claims"]["sub"].startswith("mailto:")
        # A bounded network wait so a slow endpoint can't hang the deliver hook.
        assert kwargs["timeout"]

    @override_settings(**DISABLED)
    def test_noop_when_disabled(self):
        sub = make_sub(UserFactory())
        with mock.patch(PUSH_PATH) as webpush:
            sent = meso_push.send_web_push(sub.as_subscription_info(), {"title": "Hi"})
        assert sent is False
        webpush.assert_not_called()


class TestNotifyBlockDelivered:
    """P3 block push: one nudge for the whole delivered mesocycle.

    The only delivery push since 2d (the per-week notifier was retired with the
    live+notify model), so this class also pins the shared ``_fan_out``
    mechanics — prune-dead, swallow-transient, athlete-only scoping.
    """

    def _call(self, athlete, plan, mesocycle, week_count):
        return meso_push.notify_block_delivered(
            athlete=athlete,
            coach=plan.coach,
            plan=plan,
            mesocycle=mesocycle,
            week_count=week_count,
            home_url="http://testserver/meso/me/",
        )

    def test_pushes_block_payload_shape(self):
        plan, week = seed_plan()
        athlete = plan.athlete
        mesocycle = week.mesocycle
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/1")
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(athlete, plan, mesocycle, 3)
        assert sent == 1
        payload = json.loads(webpush.call_args.kwargs["data"])
        assert payload["title"] == "Your new training block is ready"
        assert plan.coach.display_name() in payload["body"]
        assert plan.title in payload["body"]
        assert "3 weeks" in payload["body"]
        # The ledger (#509 slice 3) appends `?n=<row id>` to the home_url the
        # caller passed in — the click's return path. See
        # notifications.tests.test_push_ledger for the full id-per-device
        # coverage; this pins the base path only.
        assert payload["url"].startswith("http://testserver/meso/me/?n=")
        assert payload["tag"] == f"meso-block-{mesocycle.pk}"

    def test_singular_week_phrasing(self):
        plan, week = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/1")
        with mock.patch(PUSH_PATH) as webpush:
            self._call(plan.athlete, plan, week.mesocycle, 1)
        payload = json.loads(webpush.call_args.kwargs["data"])
        # Pluralize-correct: "1 week" (not "1 weeks").
        assert "(1 week)" in payload["body"]

    def test_pushes_to_each_device_once(self):
        plan, week = seed_plan()
        athlete = plan.athlete
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/1")
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/2")
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(athlete, plan, week.mesocycle, 2)
        assert sent == 2
        assert webpush.call_count == 2

    def test_no_subscriptions_is_noop(self):
        plan, week = seed_plan()
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(plan.athlete, plan, week.mesocycle, 2)
        assert sent == 0
        webpush.assert_not_called()

    @override_settings(**DISABLED)
    def test_disabled_is_noop(self):
        plan, week = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/1")
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(plan.athlete, plan, week.mesocycle, 2)
        assert sent == 0
        webpush.assert_not_called()

    def test_prunes_dead_subscription(self):
        plan, week = seed_plan()
        athlete = plan.athlete
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/dead")
        with mock.patch(PUSH_PATH, side_effect=gone_exception(410)):
            sent = self._call(athlete, plan, week.mesocycle, 2)
        assert sent == 0
        assert PushSubscription.objects.filter(athlete=athlete).count() == 0

    def test_disallowed_endpoint_is_deleted_and_never_fetched(self):
        plan, week = seed_plan()
        athlete = plan.athlete
        make_sub(athlete, endpoint="https://172.23.0.3.nip.io:6379/x")
        good = make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/ok")
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(athlete, plan, week.mesocycle, 2)
        assert sent == 1
        assert webpush.call_count == 1
        assert list(PushSubscription.objects.filter(athlete=athlete)) == [good]

    def test_other_failure_is_swallowed_and_keeps_subscription(self):
        plan, week = seed_plan()
        athlete = plan.athlete
        make_sub(athlete, endpoint="https://fcm.googleapis.com/fcm/send/flaky")
        with mock.patch(PUSH_PATH, side_effect=gone_exception(500)):
            sent = self._call(athlete, plan, week.mesocycle, 2)
        # A transient 500 isn't "gone" — swallow it, keep the subscription.
        assert sent == 0
        assert PushSubscription.objects.filter(athlete=athlete).count() == 1

    def test_only_the_athletes_subscriptions(self):
        plan, week = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        make_sub(
            plan.coach, endpoint="https://fcm.googleapis.com/fcm/send/coach"
        )  # must be ignored
        with mock.patch(PUSH_PATH) as webpush:
            sent = self._call(plan.athlete, plan, week.mesocycle, 2)
        assert sent == 1
        endpoints = {
            c.kwargs["subscription_info"]["endpoint"] for c in webpush.call_args_list
        }
        assert endpoints == {"https://fcm.googleapis.com/fcm/send/athlete"}


# -- the deliver hook ------------------------------------------------------


def deliver_url(plan):
    return reverse("meso:api_plan_deliver", kwargs={"plan_id": plan.pk})


class TestDeliverTriggersPush:
    def test_deliver_pushes_to_the_athlete(
        self, client, django_capture_on_commit_callbacks
    ):
        plan, _ = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        client.force_login(plan.coach)
        with mock.patch(PUSH_PATH) as webpush:
            with django_capture_on_commit_callbacks(execute=True):
                resp = client.post(deliver_url(plan))
        assert resp.status_code == 201
        assert webpush.call_count == 1
        assert (
            webpush.call_args.kwargs["subscription_info"]["endpoint"]
            == "https://fcm.googleapis.com/fcm/send/athlete"
        )

    def test_multi_week_block_pushes_once_per_device(
        self, client, django_capture_on_commit_callbacks
    ):
        plan, week = seed_plan()
        WeekFactory(mesocycle=week.mesocycle, index=2)
        WeekFactory(mesocycle=week.mesocycle, index=3)
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        client.force_login(plan.coach)
        with mock.patch(PUSH_PATH) as webpush:
            with django_capture_on_commit_callbacks(execute=True):
                resp = client.post(deliver_url(plan))
        assert resp.status_code == 201
        # One block delivery → one push per device, not one push per week.
        assert webpush.call_count == 1
        payload = json.loads(webpush.call_args.kwargs["data"])
        assert payload["tag"] == f"meso-block-{week.mesocycle.pk}"

    def test_coach_is_not_pushed(self, client, django_capture_on_commit_callbacks):
        plan, _ = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        make_sub(plan.coach, endpoint="https://fcm.googleapis.com/fcm/send/coach")
        client.force_login(plan.coach)
        with mock.patch(PUSH_PATH) as webpush:
            with django_capture_on_commit_callbacks(execute=True):
                client.post(deliver_url(plan))
        endpoints = {
            c.kwargs["subscription_info"]["endpoint"] for c in webpush.call_args_list
        }
        assert endpoints == {"https://fcm.googleapis.com/fcm/send/athlete"}

    def test_push_failure_does_not_break_delivery(
        self, client, django_capture_on_commit_callbacks
    ):
        plan, week = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        client.force_login(plan.coach)
        with mock.patch(PUSH_PATH, side_effect=RuntimeError("push service down")):
            with django_capture_on_commit_callbacks(execute=True):
                resp = client.post(deliver_url(plan))
        # The push blew up inside the on_commit callback; the deliver still committed.
        assert resp.status_code == 201
        week.refresh_from_db()
        assert week.delivered_at is not None

    def test_forbidden_deliver_pushes_nothing(self, client):
        plan, _ = seed_plan()
        make_sub(plan.athlete, endpoint="https://fcm.googleapis.com/fcm/send/athlete")
        client.force_login(UserFactory())  # a stranger
        with mock.patch(PUSH_PATH) as webpush:
            resp = client.post(deliver_url(plan))
        assert resp.status_code == 403
        webpush.assert_not_called()


# -- push config exposed to the page ---------------------------------------


class TestPushConfigInPage:
    def _seed_athlete(self):
        from django.utils import timezone

        rel = CoachAthleteFactory()
        plan = PlanFactory(relationship=rel, status=Plan.Status.ACTIVE)
        meso = MesocycleFactory(plan=plan, order=0)
        week = WeekFactory(mesocycle=meso, index=1, delivered_at=timezone.now())
        day(week, day_number=1, name="Lower")
        return rel.athlete

    def test_home_exposes_vapid_key_and_subscribe_url(self, client):
        client.force_login(self._seed_athlete())
        body = client.get(reverse("meso:athlete_home")).content.decode()
        assert 'name="meso-vapid-key"' in body
        assert meso_push.vapid_public_key() in body
        assert reverse("meso:push_subscribe") in body
        assert 'data-push-enabled="1"' in body

    @override_settings(**DISABLED)
    def test_disabled_hides_key_but_page_still_works(self, client):
        client.force_login(self._seed_athlete())
        resp = client.get(reverse("meso:athlete_home"))
        assert resp.status_code == 200
        body = resp.content.decode()
        assert 'name="meso-vapid-key"' not in body
        assert 'data-push-enabled="0"' in body
        # The PWA itself is unaffected — manifest + worker still wired.
        assert reverse("meso:manifest") in body
