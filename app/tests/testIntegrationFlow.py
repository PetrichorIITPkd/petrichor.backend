import json
import re
from unittest.mock import patch

from django.core import mail
from django.test import LiveServerTestCase, override_settings

from app.models import Event


@override_settings(
    PASSWORD="integration_internal_pw",
    COUPON_CODES=["SAVE10"],
)
class EndToEndIntegrationFlowTests(LiveServerTestCase):
    """
    Exercises the full HTTP + CORS + DB + Email + Auth + Event + Internal lifecycle
    matching the exact requests made by petrichor.events and finance.petrichor.
    """

    def setUp(self):
        self.event_paid = Event.objects.create(
            event_id="TP99_2026",
            name="Integration Hackathon",
            fee=500,
            minMember=1,
            maxMember=4,
            isTeam=True,
            markdown="# Welcome",
            organizers="OrgA",
            image_url="https://example.com/img.png",
            tags="offline\n",
        )
        self.event_free = Event.objects.create(
            event_id="TF99_2026",
            name="Integration Free Talk",
            fee=0,
            minMember=1,
            maxMember=2,
            isTeam=False,
        )

    def test_full_frontend_backend_and_internal_lifecycle_over_http(self):
        import urllib.request
        import urllib.error

        base = self.live_server_url

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

        def post_json(path, payload, token=None, origin="http://localhost:5173"):
            headers = {
                "Content-Type": "application/json",
                "Origin": origin,
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with opener.open(req) as resp:
                    return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8")
                try:
                    parsed = json.loads(raw) if raw else {"raw": raw}
                except json.JSONDecodeError:
                    parsed = {"raw": raw[:300]}
                return e.code, {k.lower(): v for k, v in e.headers.items()}, parsed

        # 1. Signup (petrichor.events /register)
        mail.outbox.clear()
        status, headers, body = post_json(
            "/api/register/",
            {
                "username": "CA Leader",
                "email": "caleader@gmail.com",
                "password": "Pass@1234",
                "phone": "9876543210",
                "college": "IIT Palakkad",
                "gradyear": 2026,
                "institype": "college",
                "stream": "BTech CSE",
            },
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertTrue(body["success"])
        self.assertEqual(headers.get("access-control-allow-origin"), "http://localhost:5173")
        self.assertEqual(len(mail.outbox), 1)

        # Extract verification URL from sent email
        html = mail.outbox[0].alternatives[0][0]
        m = re.search(r"/api/login/verify/([^/]+)/", html)
        self.assertIsNotNone(m)
        verify_token = m.group(1)

        # 2. Verify email via GET /api/login/verify/<token>/ (no auto-follow redirect)
        try:
            opener.open(f"{base}/api/login/verify/{verify_token}/")
            self.fail("Expected 302 redirect")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 302)
            self.assertIn("verification=success", e.headers["Location"])

        # 3. Login & CA code creation
        status, _, body = post_json(
            "/api/login/",
            {"username": "caleader@gmail.com", "password": "Pass@1234"},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        ca_jwt = body["token"]

        status, _, body = post_json("/api/auth/CA/create/", {}, token=ca_jwt)
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        ca_code = body["CACode"]

        # 4. Register second user & verify
        mail.outbox.clear()
        status, _, _ = post_json(
            "/api/register/",
            {
                "username": "Participant One",
                "email": "part1@gmail.com",
                "password": "Pass@1234",
                "phone": "9876543211",
                "college": "NIT Calicut",
                "gradyear": 2026,
                "institype": "college",
                "stream": "ECE",
            },
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        m2 = re.search(r"/api/login/verify/([^/]+)/", mail.outbox[0].alternatives[0][0])
        try:
            opener.open(f"{base}/api/login/verify/{m2.group(1)}/")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 302)
            self.assertIn("verification=success", e.headers["Location"])

        status, _, body = post_json(
            "/api/login/",
            {"username": "part1@gmail.com", "password": "Pass@1234"},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        part_jwt = body["token"]

        # 5. Payment page loads event via /internal/event/
        status, _, ev_body = post_json(
            "/internal/event/",
            {"id": "TP99_2026", "password": "integration_internal_pw"},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertEqual(ev_body["eventId"], "TP99_2026")

        # 6. Verify CA code via /api/CA/verify/
        status, _, ca_res = post_json("/api/CA/verify/", {"CACode": ca_code})
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertTrue(ca_res["verified"])

        # 7. Apply for paid event with coupon SAVE10 & CA code
        mail.outbox.clear()
        status, _, apply_res = post_json(
            "/api/auth/events/apply/paid/",
            {
                "participants": ["teammate@gmail.com"],
                "eventId": "TP99_2026",
                "transactionID": "UTR_E2E_999",
                "CACode": ca_code,
                "coupon": "SAVE10",
            },
            token=part_jwt,
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertTrue(apply_res["success"])

        # 8. whoami (/api/auth/) reflects registered unverified event
        status, _, who_res = post_json(
            "/api/auth/",
            {"getUser": True, "getEvents": True},
            token=part_jwt,
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertTrue(who_res["loggedIn"])
        self.assertFalse(who_res["refreshed"])
        self.assertEqual(len(who_res["user_events"]), 1)
        self.assertEqual(who_res["user_events"][0]["eventId"], "TP99_2026")
        self.assertFalse(who_res["user_events"][0]["verified"])

        # 9. Internal verifyTR marks tx verified and increments CA count
        status, _, ver_res = post_json(
            "/internal/verifyTR/",
            {"password": "integration_internal_pw", "transaction_ids": ["UTR_E2E_999"]},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertEqual(ver_res["failed_transactions"], [])

        status, _, who_after = post_json(
            "/api/auth/",
            {"getUser": False, "getEvents": True},
            token=part_jwt,
        )
        self.assertTrue(who_after["user_events"][0]["verified"])

        # 10. Password reset flow end-to-end
        mail.outbox.clear()
        status, _, fp_res = post_json(
            "/api/forget-password/",
            {"email": "part1@gmail.com"},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        reset_html = mail.outbox[0].alternatives[0][0]
        m_reset = re.search(r"/changepassword/([^/]+)/", reset_html)
        self.assertIsNotNone(m_reset)

        status, _, cp_res = post_json(
            f"/api/change-password/{m_reset.group(1)}/",
            {"new_password": "NewPass@5678"},
        )
        self.assertEqual(status, 200, f"body={body}, headers={headers}")
        self.assertTrue(cp_res["success"])

        # Login with new password works; old password fails
        status_old, _, _ = post_json(
            "/api/login/",
            {"username": "part1@gmail.com", "password": "Pass@1234"},
        )
        self.assertEqual(status_old, 400)
        status_new, _, _ = post_json(
            "/api/login/",
            {"username": "part1@gmail.com", "password": "NewPass@5678"},
        )
        self.assertEqual(status_new, 200)
