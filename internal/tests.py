import io
import json
from unittest.mock import patch

from PIL import Image as PilImage
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings

from app.models import CAProfile, Event, Institute, Profile, TransactionTable
from internal.models import Image


def _make_png_bytes():
    buf = io.BytesIO()
    img = PilImage.new("RGB", (10, 10), color=(255, 0, 0))
    img.save(buf, format="PNG")
    return list(buf.getvalue())


@override_settings(PASSWORD="super_secret_internal_pw", YEAR="2026")
class InternalAPITests(TestCase):
    def setUp(self):
        self.client = Client()
        self.password = "super_secret_internal_pw"
        self.inst = Institute.objects.create(
            institutionType="college", instiName="IITPKD"
        )
        self.user = User.objects.create_user(
            username="u1@gmail.com", email="u1@gmail.com", password="pass@1234"
        )
        self.profile = Profile.objects.create(
            username="UserOne",
            user=self.user,
            phone="9876543210",
            instituteID=self.inst,
            gradYear=2026,
            stream="CSE",
            verified=True,
        )
        self.ca_user = User.objects.create_user(
            username="ca@gmail.com", email="ca@gmail.com", password="pass@1234"
        )
        Profile.objects.create(
            username="CAUser",
            user=self.ca_user,
            phone="9876543211",
            instituteID=self.inst,
            gradYear=2026,
            stream="ME",
            verified=True,
        )
        self.ca = CAProfile.objects.create(
            user=self.ca_user, CACode="CA1234", registration=0
        )
        self.event = Event.objects.create(
            event_id="TP01_2026",
            name="RoboWars",
            fee=300,
            minMember=1,
            maxMember=4,
            isTeam=True,
            tags="offline\nrobotics",
        )
        self.tx = TransactionTable.objects.create(
            event_id=self.event,
            user_id=self.user,
            participants="p2@gmail.com",
            transaction_id="UTR_123456",
            verified=False,
            CACode=self.ca,
            total_fee=300,
            archived=False,
        )

    def test_sensitive_internal_endpoints_require_password(self):
        for endpoint, extra in [
            ("/internal/sheets/users/", {}),
            ("/internal/sheets/view/", {}),
            ("/internal/image/", {"name": "Alice"}),
            ("/internal/events/all/", {}),
            ("/internal/event/", {"id": self.event.event_id}),
            ("/internal/verifyTR/", {"transaction_ids": ["UTR_123456"]}),
            ("/internal/unverifyTR/", {"transaction_ids": ["UTR_123456"]}),
        ]:
            res_missing = self.client.post(
                endpoint, json.dumps(extra), content_type="application/json"
            )
            self.assertEqual(res_missing.status_code, 401, endpoint)

            res_wrong = self.client.post(
                endpoint,
                json.dumps({**extra, "password": "wrong"}),
                content_type="application/json",
            )
            self.assertEqual(res_wrong.status_code, 403, endpoint)

    @override_settings(PASSWORD="")
    def test_internal_endpoints_fail_closed_when_password_unconfigured(self):
        res = self.client.post(
            "/internal/sheets/users/",
            json.dumps({"password": ""}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 500)

    def test_sheets_users_and_view_return_data_with_valid_password(self):
        res_users = self.client.post(
            "/internal/sheets/users/",
            json.dumps({"password": self.password}),
            content_type="application/json",
        )
        self.assertEqual(res_users.status_code, 200)
        self.assertEqual(len(res_users.json()["data"]), 2)

        # Also add a transaction with user_id=None to verify graceful handling
        TransactionTable.objects.create(
            event_id=self.event,
            user_id=None,
            participants="orphan@gmail.com",
            transaction_id="UTR_ORPHAN",
            verified=False,
            total_fee=300,
        )
        res_sheet = self.client.post(
            "/internal/sheets/view/",
            json.dumps({"password": self.password}),
            content_type="application/json",
        )
        self.assertEqual(res_sheet.status_code, 200)
        sheet_data = res_sheet.json()["data"]
        self.assertIn("TP01_2026:RoboWars", sheet_data)
        self.assertEqual(len(sheet_data["TP01_2026:RoboWars"]), 2)

    def test_verify_and_unverify_transactions_atomic_and_ca_count(self):
        mail.outbox.clear()
        res = self.client.post(
            "/internal/verifyTR/",
            json.dumps(
                {"password": self.password, "transaction_ids": ["UTR_123456"]}
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["failed_transactions"], [])
        self.tx.refresh_from_db()
        self.ca.refresh_from_db()
        self.assertTrue(self.tx.verified)
        self.assertEqual(self.ca.registration, 1)
        self.assertEqual(len(mail.outbox), 1)

        # Email failure rolls back verification & CA count
        tx2 = TransactionTable.objects.create(
            event_id=self.event,
            user_id=self.user,
            participants="",
            transaction_id="UTR_FAILMAIL",
            verified=False,
            CACode=self.ca,
            total_fee=300,
        )
        with patch("internal.views.send_event_verification_mail", return_value=False):
            res_fail = self.client.post(
                "/internal/verifyTR/",
                json.dumps(
                    {"password": self.password, "transaction_ids": ["UTR_FAILMAIL"]}
                ),
                content_type="application/json",
            )
        self.assertEqual(res_fail.status_code, 200)
        self.assertEqual(len(res_fail.json()["failed_transactions"]), 1)
        tx2.refresh_from_db()
        self.ca.refresh_from_db()
        self.assertFalse(tx2.verified)
        self.assertEqual(self.ca.registration, 1)

        # Unverify previously verified tx decrements CA count and archives tx
        res_unv = self.client.post(
            "/internal/unverifyTR/",
            json.dumps(
                {"password": self.password, "transaction_ids": ["UTR_123456"]}
            ),
            content_type="application/json",
        )
        self.assertEqual(res_unv.status_code, 200)
        self.tx.refresh_from_db()
        self.ca.refresh_from_db()
        self.assertFalse(self.tx.verified)
        self.assertTrue(self.tx.archived)
        self.assertEqual(self.ca.registration, 0)

        # Archived tx cannot be verified afterwards
        res_arch = self.client.post(
            "/internal/verifyTR/",
            json.dumps(
                {"password": self.password, "transaction_ids": ["UTR_123456"]}
            ),
            content_type="application/json",
        )
        self.assertIn("archived", res_arch.json()["failed_transactions"][0])

    def test_add_event_validates_string_ints_and_image_upload(self):
        # String "10" > "2" bug regression check
        res_bad = self.client.post(
            "/internal/events/add/",
            json.dumps(
                {
                    "password": self.password,
                    "eventId": "TF02_2026",
                    "name": "Bad Bounds",
                    "fee": "0",
                    "minMember": "10",
                    "maxMember": "2",
                    "isTeam": "true",
                    "markdown": "# Hi",
                    "image_url": "https://example.com/a.png",
                    "organizers": [],
                    "tags": ["offline", ""],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_bad.status_code, 500)
        self.assertIn("minMember cannot exceed maxMember", res_bad.json()["message"])

        # Corrupt image bytes roll back event creation atomically
        res_bad_img = self.client.post(
            "/internal/events/add/",
            json.dumps(
                {
                    "password": self.password,
                    "eventId": "TP02_2026",
                    "name": "Corrupt Img Event",
                    "fee": 100,
                    "minMember": 1,
                    "maxMember": 2,
                    "isTeam": True,
                    "markdown": "# Hi",
                    "image_url": "https://example.com/a.png",
                    "organizers": [
                        ["OrgOne", {"old_name": "", "buffer": {"data": [1, 2, 3, 4]}}]
                    ],
                    "tags": ["offline", ""],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_bad_img.status_code, 500)
        self.assertFalse(Event.objects.filter(event_id="TP02_2026").exists())

        # Valid event + valid PNG upload converts to WEBP and is retrievable
        res_ok = self.client.post(
            "/internal/events/add/",
            json.dumps(
                {
                    "password": self.password,
                    "eventId": "TP02_2026",
                    "name": "Valid Event",
                    "fee": 100,
                    "minMember": 1,
                    "maxMember": 2,
                    "isTeam": True,
                    "markdown": "# Hello",
                    "image_url": "https://example.com/a.png",
                    "organizers": [
                        ["OrgOne", {"old_name": "", "buffer": {"data": _make_png_bytes()}}]
                    ],
                    "tags": ["offline", ""],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(Image.objects.filter(name="OrgOne").exists())

        res_img = self.client.post(
            "/internal/image/",
            json.dumps({"password": self.password, "name": "OrgOne"}),
            content_type="application/json",
        )
        self.assertEqual(res_img.status_code, 200)
        self.assertEqual(res_img.json()["name"], "OrgOne")

    def test_update_event_handles_fee_flip_with_existing_transactions_and_no_stale_cache(self):
        # First fetch
        res_get1 = self.client.post(
            "/internal/event/",
            json.dumps({"password": self.password, "id": "TP01_2026"}),
            content_type="application/json",
        )
        self.assertEqual(res_get1.json()["name"], "RoboWars")

        # Update name + flip fee to 0 (TP01_2026 -> TF01_2026) while tx exists!
        res_upd = self.client.post(
            "/internal/events/update/",
            json.dumps(
                {
                    "password": self.password,
                    "eventId": "TP01_2026",
                    "name": "RoboWars Free Edition",
                    "fee": 0,
                    "isTeam": "false",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_upd.status_code, 200)
        self.assertFalse(Event.objects.filter(event_id="TP01_2026").exists())
        new_event = Event.objects.get(event_id="TF01_2026")
        self.assertFalse(new_event.isTeam)
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.event_id_id, "TF01_2026")

        # Verify get_event_data returns updated data (not stale @lru_cache)
        res_get2 = self.client.post(
            "/internal/event/",
            json.dumps({"password": self.password, "id": "TF01_2026"}),
            content_type="application/json",
        )
        self.assertEqual(res_get2.json()["name"], "RoboWars Free Edition")

    def test_get_next_id_handles_legacy_ids_and_empty_images_returns_200(self):
        Event.objects.create(event_id="LEGACY_ODD", name="Legacy")
        res_next = self.client.post(
            "/internal/event/getNextId/",
            json.dumps({"password": self.password, "type": "Technical"}),
            content_type="application/json",
        )
        self.assertEqual(res_next.status_code, 200)
        self.assertEqual(res_next.json()["data"], 2)

        res_imgs = self.client.post(
            "/internal/images/info/",
            json.dumps({"password": self.password}),
            content_type="application/json",
        )
        self.assertEqual(res_imgs.status_code, 200)
        self.assertEqual(res_imgs.json()["data"], [])
