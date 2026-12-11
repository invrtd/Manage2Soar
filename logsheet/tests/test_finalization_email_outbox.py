from datetime import date, timedelta
from smtplib import (
    SMTPAuthenticationError,
    SMTPDataError,
    SMTPRecipientsRefused,
    SMTPServerDisconnected,
)
from time import monotonic
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from logsheet.models import (
    Airfield,
    FinalizationEmailOutbox,
    Flight,
    FlightSplitEmailOutbox,
    FlightSplitRequest,
    Logsheet,
    LogsheetCloseout,
)
from logsheet.services import finalize_logsheet_financials
from logsheet.utils.finalization_email import (
    _process_finalization_email_outbox_job,
    cancel_finalization_summary_email_job,
    enqueue_finalization_summary_email_job,
)
from logsheet.utils.split_email import process_split_email_outbox, queue_split_email
from members.models import Member
from siteconfig.models import MembershipStatus


@pytest.mark.django_db
class TestFinalizationEmailOutboxCommand:
    @pytest.fixture(autouse=True)
    def setup(self):
        MembershipStatus.objects.update_or_create(
            name="Full Member",
            defaults={"is_active": True},
        )
        self.airfield = Airfield.objects.create(identifier="KOUT", name="Outbox Field")
        self.member = Member.objects.create_user(
            username="duty",
            password="testpass",
            first_name="Duty",
            last_name="Officer",
            membership_status="Full Member",
            is_active=True,
            email="duty@example.com",
        )
        self.logsheet = Logsheet.objects.create(
            log_date=date(2025, 9, 1),
            airfield=self.airfield,
            created_by=self.member,
            duty_officer=self.member,
            finalized=True,
        )
        LogsheetCloseout.objects.create(
            logsheet=self.logsheet,
            operations_summary="<p>Done.</p>",
        )

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_command_processes_pending_outbox_to_sent(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        self.assert_pending(outbox)

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_SENT
        assert outbox.processed_at is not None
        assert outbox.attempt_count == 1
        assert mock_send_mail.called

    @patch(
        "logsheet.utils.finalization_email.send_mail",
        side_effect=Exception("SMTP down"),
    )
    def test_command_marks_failed_when_delivery_fails(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED
        assert outbox.attempt_count == 1
        assert "Failed to deliver" in outbox.last_error
        assert mock_send_mail.called

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_summary_resumes_after_its_deadline_without_resending(self, mock_send):
        Member.objects.create_user(
            username="member2",
            email="member2@example.com",
            membership_status="Full Member",
        )
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        with patch(
            "logsheet.utils.finalization_email.monotonic",
            side_effect=[0, 0, 0, 2],
        ):
            _process_finalization_email_outbox_job(outbox.pk, deadline=1)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED
        assert len(outbox.delivered_keys) == 1
        assert mock_send.call_count == 1

        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_SENT
        assert {
            call.kwargs["recipient_list"][0] for call in mock_send.call_args_list
        } == {"duty@example.com", "member2@example.com"}
        assert mock_send.call_count == 2

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_summary_stops_when_reconnect_uses_remaining_deadline(self, mock_send):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        with patch(
            "logsheet.utils.finalization_email.monotonic", side_effect=[0, 0, 2]
        ):
            _process_finalization_email_outbox_job(outbox.pk, deadline=1)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED
        assert outbox.delivered_keys == []
        mock_send.assert_not_called()

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_refinalization_discards_pending_delivery_progress(self, mock_send):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        outbox.delivered_keys = ["prior-delivery"]
        outbox.save(update_fields=["delivered_keys"])

        def refinalize(**kwargs):
            enqueue_finalization_summary_email_job(self.logsheet.pk)
            return 1

        mock_send.side_effect = refinalize
        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        current = FinalizationEmailOutbox.objects.get(pk=outbox.pk)
        assert current.generation == outbox.generation + 1
        assert current.status == FinalizationEmailOutbox.STATUS_PENDING
        assert current.delivered_keys == []

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_reopened_logsheet_cancels_pending_summary(self, mock_send):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        previous_generation = outbox.generation

        self.logsheet.finalized = False
        self.logsheet.save(update_fields=["finalized"])
        assert cancel_finalization_summary_email_job(self.logsheet.pk) == 1

        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_CANCELLED
        assert outbox.generation == previous_generation + 1
        assert "reopened" in outbox.last_error
        mock_send.assert_not_called()

        assert finalize_logsheet_financials(
            logsheet_id=self.logsheet.pk, actor=self.member
        )
        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_PENDING
        assert outbox.generation == previous_generation + 2

    @patch("logsheet.utils.finalization_email.get_connection")
    @patch("logsheet.utils.finalization_email.send_mail")
    @pytest.mark.parametrize(
        "error",
        [
            SMTPServerDisconnected("closed connection"),
            SMTPDataError(421, b"closing connection"),
            SMTPRecipientsRefused(
                {"member2@example.com": (421, b"closing connection")}
            ),
        ],
    )
    def test_summary_reopens_smtp_after_disconnect(
        self, mock_send, mock_connection, error
    ):
        Member.objects.create_user(
            username="member2",
            email="member2@example.com",
            membership_status="Full Member",
        )
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        connection = mock_connection.return_value.__enter__.return_value
        mock_send.side_effect = [error, 1]

        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        connection.close.assert_called_once()
        assert connection.open.call_count == mock_send.call_count == 2
        outbox.refresh_from_db()
        assert len(outbox.delivered_keys) == 1
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED

    @patch("logsheet.utils.finalization_email.get_connection")
    @patch("logsheet.utils.finalization_email.send_mail", return_value=1)
    def test_summary_resets_connection_after_failed_open(
        self, mock_send, mock_connection
    ):
        Member.objects.create_user(
            username="member2",
            email="member2@example.com",
            membership_status="Full Member",
        )
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        connection = mock_connection.return_value.__enter__.return_value
        connection.open.side_effect = [
            SMTPAuthenticationError(535, b"authentication failed"),
            None,
        ]

        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        connection.close.assert_called_once()
        assert connection.open.call_count == 2
        assert mock_send.call_count == 1
        assert mock_send.call_args.kwargs["recipient_list"] == ["member2@example.com"]
        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED
        assert len(outbox.delivered_keys) == 1

    @patch("logsheet.utils.finalization_email.send_mail", side_effect=[0, 1])
    def test_zero_backend_result_does_not_skip_later_recipients(self, mock_send):
        Member.objects.create_user(
            username="member2",
            email="member2@example.com",
            membership_status="Full Member",
        )
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        outbox.refresh_from_db()
        assert mock_send.call_count == 2
        assert mock_send.call_args_list[1].kwargs["recipient_list"] == [
            "member2@example.com"
        ]
        assert len(outbox.delivered_keys) == 1
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_overlapping_attempt_cannot_send_or_replace_claim(self, mock_send):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        def overlap(**kwargs):
            if mock_send.call_count == 1:
                _process_finalization_email_outbox_job(
                    outbox.pk, deadline=monotonic() + 60
                )
            return 1

        mock_send.side_effect = overlap
        _process_finalization_email_outbox_job(outbox.pk, deadline=monotonic() + 60)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_SENT
        assert outbox.claimed_until is None
        assert outbox.attempt_count == mock_send.call_count == 1

    def test_finalization_persists_email_with_logsheet(self):
        self.logsheet.finalized = False
        self.logsheet.save(update_fields=["finalized"])

        assert finalize_logsheet_financials(
            logsheet_id=self.logsheet.pk, actor=self.member
        )
        outbox = FinalizationEmailOutbox.objects.get(logsheet=self.logsheet)
        self.assert_pending(outbox)

    @patch(
        "logsheet.management.commands.process_finalization_email_outbox.process_split_email_outbox"
    )
    @patch("logsheet.utils.finalization_email.send_mail")
    def test_dry_run_leaves_outboxes_unprocessed(self, mock_send, mock_split_worker):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        call_command("process_finalization_email_outbox", dry_run=True, verbosity=0)

        self.assert_pending(outbox)
        assert outbox.attempt_count == 0
        mock_send.assert_not_called()
        mock_split_worker.assert_not_called()

    @patch("logsheet.utils.split_email._send_split_request_email")
    def test_split_job_retries_after_previously_exhausted_attempts(self, mock_send):
        partner = Member.objects.create_user(
            username="partner", email="partner@example.com"
        )
        flight = Flight.objects.create(logsheet=self.logsheet, pilot=self.member)
        request = FlightSplitRequest.objects.create(
            flight=flight,
            requester=self.member,
            requested_member=partner,
            split_type=FlightSplitRequest.SplitType.EVEN,
            allocation_version=1,
            expires_at=timezone.now() + timedelta(days=1),
        )
        queue_split_email(request)
        job = FlightSplitEmailOutbox.objects.get(split_request=request)
        job.attempt_count = 5
        job.save(update_fields=["attempt_count"])

        mock_send.side_effect = [OSError("SMTP down"), 1]
        process_split_email_outbox(10, deadline=monotonic() + 60)
        job.refresh_from_db()
        assert job.attempt_count == 6
        assert job.next_attempt_at > timezone.now()
        assert job.processed_at is None
        process_split_email_outbox(10, deadline=monotonic() + 60)
        assert mock_send.call_count == 1

        job.next_attempt_at = timezone.now() - timedelta(seconds=1)
        job.save(update_fields=["next_attempt_at"])
        process_split_email_outbox(10, deadline=monotonic() + 60)
        job.refresh_from_db()
        assert job.attempt_count == 7
        assert job.processed_at is not None

    @staticmethod
    def assert_pending(outbox):
        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_PENDING
        assert outbox.processed_at is None
