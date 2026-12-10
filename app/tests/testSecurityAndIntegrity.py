import json
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from app.models import (
    CAProfile,
    Event,
    Institute,
    Profile,
    TransactionTable,
    UserRegistrations,
)
from utils import (
    get_password_reset_token,
    get_verification_token,
    send_error_mail,
)


class SecurityAndIntegrityTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.api_client = APIClient()
        self.inst = Institute.objects.create(
            institutionType="college", instiName="IITPKD"
        )
        self.user = User.objects.create_user(
            username="alice@gmail.com",
            email="alice@gmail.com",
            password="pass@1234",
        )
        self.profile = Profile.objects.create(
            username="Alice",
            user=self.user,
            phone="9876543210",
            instituteID=self.inst,
            gradYear=2026,
            stream="CSE",
            verified=True,
        )
        self.event_paid = Event.objects.create(
            event_id="TP01_2026",
            name="Paid Event",
            fee=200,
            minMember=1,
            maxMember=3,
            isTeam=True,
        )
        self.event_free = Event.objects.create(
            event_id="TF01_2026",
            name="Free Event",
            fee=0,
            minMember=1,
            maxMember=3,
            isTeam=True,
        )
        login_res = self.client.post(
            "/api/login/",
            json.dumps({"username": "alice@gmail.com", "password": "pass@1234"}),
            content_type="application/json",
        )
        self.assertEqual(login_res.status_code, 200)
        self.token = login_res.json()["token"]

    def test_drf_default_permission_classes_is_authenticated(self):
        self.assertIn(
            "rest_framework.permissions.IsAuthenticated",
            settings.REST_FRAMEWORK.get("DEFAULT_PERMISSION_CLASSES", []),
        )

    def test_protected_endpoints_reject_missing_and_expired_jwt(self):
        expired_token = AccessToken.for_user(self.user)
        expired_token.set_exp(lifetime=timedelta(seconds=-10))

        for path in [
            "/api/auth/",
            "/api/auth/events/apply/paid/",
            "/api/auth/events/apply/free/",
            "/api/auth/CA/create/",
        ]:
            res_no_auth = self.client.post(
                path, json.dumps({}), content_type="application/json"
            )
            self.assertEqual(res_no_auth.status_code, 403, f"Expected 403 on {path}")

            res_expired = self.client.post(
                path,
                json.dumps({}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {str(expired_token)}",
            )
            self.assertEqual(
                res_expired.status_code, 403, f"Expected 403 for expired JWT on {path}"
            )

    def test_public_login_allows_stale_expired_bearer_header(self):
        expired_token = AccessToken.for_user(self.user)
        expired_token.set_exp(lifetime=timedelta(seconds=-10))
        res = self.client.post(
            "/api/login/",
            json.dumps({"username": "alice@gmail.com", "password": "pass@1234"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {str(expired_token)}",
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["success"])

    def test_authenticated_response_includes_refreshed_key(self):
        res = self.client.post(
            "/api/auth/",
            json.dumps({"getUser": True, "getEvents": True}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["loggedIn"])
        self.assertIn("refreshed", data)
        self.assertFalse(data["refreshed"])

    def test_signup_atomic_rollback_preserves_existing_user_registrations(self):
        # Pre-existing teammate registration before user signs up
        UserRegistrations.objects.create(
            user=None,
            email="futureuser@gmail.com",
            transactionIds="EXISTING_TX_1",
        )
        with patch("app.views.send_user_verification_mail", return_value=False):
            res = self.client.post(
                "/api/register/",
                json.dumps(
                    {
                        "username": "Future User",
                        "email": "futureuser@gmail.com",
                        "password": "password123",
                        "phone": "9876543211",
                        "college": "IITPKD",
                        "gradyear": 2026,
                        "institype": "college",
                        "stream": "CSE",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 500)
        self.assertFalse(User.objects.filter(username="futureuser@gmail.com").exists())
        self.assertFalse(Profile.objects.filter(username="Future User").exists())
        reg = UserRegistrations.objects.filter(email="futureuser@gmail.com").first()
        self.assertIsNotNone(reg)
        self.assertIsNone(reg.user)
        self.assertEqual(reg.transactionIds, "EXISTING_TX_1")

    def test_signup_non_string_fields_return_clean_500_not_crash(self):
        res = self.client.post(
            "/api/register/",
            json.dumps(
                {
                    "username": "ValidName",
                    "email": "validmail@gmail.com",
                    "password": "password123",
                    "phone": 9876543210,  # int instead of str
                    "college": "IITPKD",
                    "gradyear": 2026,
                    "institype": "college",
                    "stream": "CSE",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 500)
        self.assertIn("Wrong Phone Format", res.json()["message"])

    def test_signup_duplicate_email_case_insensitive(self):
        res = self.client.post(
            "/api/register/",
            json.dumps(
                {
                    "username": "Alice Two",
                    "email": "ALICE@gmail.com",
                    "password": "password123",
                    "phone": "9876543212",
                    "college": "IITPKD",
                    "gradyear": 2026,
                    "institype": "college",
                    "stream": "CSE",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)

    def test_verify_user_redirects_match_frontend_and_resend_on_expired(self):
        unverified_user = User.objects.create_user(
            username="bob@gmail.com", email="bob@gmail.com", password="password123"
        )
        Profile.objects.create(
            username="Bob",
            user=unverified_user,
            phone="9999999999",
            instituteID=self.inst,
            gradYear=2026,
            stream="EE",
            verified=False,
        )
        token = get_verification_token("bob@gmail.com")

        with override_settings(FORGET_TOKEN_MAX_AGE=timedelta(seconds=-1)):
            mail.outbox.clear()
            res_exp = self.client.get(f"/api/login/verify/{token}/")
            self.assertEqual(res_exp.status_code, 302)
            self.assertIn("verification=expired", res_exp.url)
            self.assertEqual(len(mail.outbox), 1)

        res_ok = self.client.get(f"/api/login/verify/{token}/")
        self.assertEqual(res_ok.status_code, 302)
        self.assertIn("verification=success", res_ok.url)
        unverified_user.profile.refresh_from_db()
        self.assertTrue(unverified_user.profile.verified)

        res_bad = self.client.get("/api/login/verify/not-a-valid-token/")
        self.assertEqual(res_bad.status_code, 302)
        self.assertIn("verification=invalid", res_bad.url)

        missing_token = get_verification_token("nobody@gmail.com")
        res_missing = self.client.get(f"/api/login/verify/{missing_token}/")
        self.assertEqual(res_missing.status_code, 302)
        self.assertIn("verification=missing", res_missing.url)

    def test_token_cross_endpoint_isolation_and_single_use_reset(self):
        verify_token = get_verification_token("alice@gmail.com")
        reset_token = get_password_reset_token(self.user)

        # Verification token must NOT reset password
        res1 = self.client.post(
            f"/api/change-password/{verify_token}/",
            json.dumps({"new_password": "newpass@123"}),
            content_type="application/json",
        )
        self.assertEqual(res1.status_code, 500)

        # Reset token must NOT verify user
        res2 = self.client.get(f"/api/login/verify/{reset_token}/")
        self.assertEqual(res2.status_code, 302)
        self.assertIn("verification=invalid", res2.url)

        # Reset token works once (including with '@' in password)
        res3 = self.client.post(
            f"/api/change-password/{reset_token}/",
            json.dumps({"new_password": "newpass@123"}),
            content_type="application/json",
        )
        self.assertEqual(res3.status_code, 200)

        # Replaying the same reset token must be rejected
        res4 = self.client.post(
            f"/api/change-password/{reset_token}/",
            json.dumps({"new_password": "another@123"}),
            content_type="application/json",
        )
        self.assertEqual(res4.status_code, 401)

    def test_forget_password_email_content_and_failure_reporting(self):
        mail.outbox.clear()
        res_ok = self.client.post(
            "/api/forget-password/",
            json.dumps({"email": "alice@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn("5 minutes", html)
        self.assertNotIn("24 hours", html)
        self.assertNotIn("//changepassword/", html)

        with patch("utils.send_mail", side_effect=OSError("SMTP down")):
            res_fail = self.client.post(
                "/api/forget-password/",
                json.dumps({"email": "alice@gmail.com"}),
                content_type="application/json",
            )
            self.assertEqual(res_fail.status_code, 500)
            self.assertFalse(res_fail.json()["success"])

    def test_change_password_error_payload_includes_status_and_message(self):
        reset_token = get_password_reset_token(self.user)
        res = self.client.post(
            f"/api/change-password/{reset_token}/",
            json.dumps({"new_password": "short"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        body = res.json()
        self.assertEqual(body["status"], 400)
        self.assertIn("message", body)
        self.assertIn("error", body)

    def test_iitpkd_domain_spoofing_blocked_on_paid_and_free_events(self):
        spoof_user = User.objects.create_user(
            username="attacker@evil-iitpkd.ac.in",
            email="attacker@evil-iitpkd.ac.in",
            password="pass@1234",
        )
        Profile.objects.create(
            username="Attacker",
            user=spoof_user,
            phone="9876543219",
            instituteID=self.inst,
            gradYear=2026,
            stream="CSE",
            verified=True,
        )
        login_res = self.client.post(
            "/api/login/",
            json.dumps(
                {"username": "attacker@evil-iitpkd.ac.in", "password": "pass@1234"}
            ),
            content_type="application/json",
        )
        spoof_token = login_res.json()["token"]

        # Cannot register for paid event via free endpoint
        res_free = self.client.post(
            "/api/auth/events/apply/free/",
            json.dumps({"participants": [], "eventId": self.event_paid.event_id}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {spoof_token}",
        )
        self.assertEqual(res_free.status_code, 500)
        self.assertIn("fee assigned", res_free.json()["message"])

        # Paid event must NOT auto-verify for fake-iitpkd.ac.in
        res_paid = self.client.post(
            "/api/auth/events/apply/paid/",
            json.dumps(
                {
                    "participants": [],
                    "eventId": self.event_paid.event_id,
                    "transactionID": "SPOOF_TX_1",
                    "CACode": "",
                    "coupon": "",
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {spoof_token}",
        )
        self.assertEqual(res_paid.status_code, 200)
        tx = TransactionTable.objects.get(transaction_id="SPOOF_TX_1")
        self.assertFalse(tx.verified)

    def test_paid_event_rejects_empty_transaction_id_for_non_iitpkd(self):
        res = self.client.post(
            "/api/auth/events/apply/paid/",
            json.dumps(
                {
                    "participants": [],
                    "eventId": self.event_paid.event_id,
                    "transactionID": "   ",
                    "CACode": "",
                    "coupon": "",
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        self.assertEqual(res.status_code, 500)
        self.assertIn("cannot be empty", res.json()["message"])

    def test_registration_rollback_leaves_no_orphan_transaction(self):
        # Register bob first
        UserRegistrations.objects.create(
            user=None, email="bob@gmail.com", transactionIds="TX_PREV"
        )
        TransactionTable.objects.create(
            event_id=self.event_paid,
            user_id=self.user,
            participants="",
            transaction_id="TX_PREV",
            verified=True,
            total_fee=200,
        )
        res = self.client.post(
            "/api/auth/events/apply/paid/",
            json.dumps(
                {
                    "participants": ["bob@gmail.com"],
                    "eventId": self.event_paid.event_id,
                    "transactionID": "TX_SHOULD_ROLLBACK",
                    "CACode": "",
                    "coupon": "",
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        self.assertEqual(res.status_code, 500)
        self.assertFalse(
            TransactionTable.objects.filter(
                transaction_id="TX_SHOULD_ROLLBACK"
            ).exists()
        )

    def test_case_insensitive_duplicate_participant_rejected(self):
        res = self.client.post(
            "/api/auth/events/apply/free/",
            json.dumps(
                {
                    "participants": ["ALICE@gmail.com"],
                    "eventId": self.event_free.event_id,
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        self.assertEqual(res.status_code, 500)
        self.assertIn("Duplicate emails", res.json()["message"])

    def test_send_error_mail_does_not_mutate_and_redacts_secrets(self):
        payload = {
            "username": "alice@gmail.com",
            "password": "secret1",
            "new_password": "secret2",
            "token": "jwt123",
        }
        mail.outbox.clear()
        send_error_mail("test_fn", payload, ValueError("boom"))
        # Original dict untouched
        self.assertEqual(payload["password"], "secret1")
        self.assertEqual(payload["new_password"], "secret2")
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertNotIn("secret1", body)
        self.assertNotIn("secret2", body)
        self.assertNotIn("jwt123", body)
        self.assertIn("[REDACTED]", body)

    def test_send_grievance_success_and_validation(self):
        mail.outbox.clear()
        res = self.client.post(
            "/api/send_grievance",
            json.dumps(
                {
                    "name": "Alice",
                    "email": "alice@gmail.com",
                    "content": "Need help with registration",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["success"])
        self.assertEqual(len(mail.outbox), 1)

        res_bad = self.client.post(
            "/api/send_grievance",
            json.dumps({"name": "Alice"}),
            content_type="application/json",
        )
        self.assertEqual(res_bad.status_code, 500)

    def test_resend_verification_success_and_email_failure(self):
        u2 = User.objects.create_user(
            username="unver@gmail.com", email="unver@gmail.com", password="pass@1234"
        )
        Profile.objects.create(
            username="Unver",
            user=u2,
            phone="9876543215",
            instituteID=self.inst,
            gradYear=2026,
            stream="CSE",
            verified=False,
        )
        mail.outbox.clear()
        res_ok = self.client.post(
            "/api/login/reverify/",
            json.dumps({"email": "unver@gmail.com"}),
            content_type="application/json",
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

        with patch("app.views.send_user_verification_mail", return_value=False):
            res_fail = self.client.post(
                "/api/login/reverify/",
                json.dumps({"email": "unver@gmail.com"}),
                content_type="application/json",
            )
            self.assertEqual(res_fail.status_code, 500)
