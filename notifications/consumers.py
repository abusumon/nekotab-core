import json
import logging
from dataclasses import asdict
from email.utils import formataddr, parseaddr
from time import time
from typing import Any, Dict, List, Optional, Tuple, Type, Union

from channels.consumer import SyncConsumer
from django.conf import settings
from django.core import mail
from django.template import Context, Template
from html2text import html2text

from draw.models import Debate
from participants.models import Person
from tournaments.models import Round, Tournament

from .models import BulkNotification, EmailStatus, SentMessage
from .utils import (AdjudicatorAssignmentEmailGenerator, BallotsEmailGenerator, MotionReleaseEmailGenerator,
                    NotificationContextGenerator, RandomizedUrlEmailGenerator, StandingsEmailGenerator,
                    TeamDrawEmailGenerator, TeamSpeakerEmailGenerator)

logger = logging.getLogger(__name__)


class NotificationQueueConsumer(SyncConsumer):

    NOTIFICATION_GENERATORS: Dict[BulkNotification.EventType, Type[NotificationContextGenerator]] = {
        BulkNotification.EventType.ADJ_DRAW: AdjudicatorAssignmentEmailGenerator,
        BulkNotification.EventType.URL: RandomizedUrlEmailGenerator,
        BulkNotification.EventType.BALLOTS_CONFIRMED: BallotsEmailGenerator,
        BulkNotification.EventType.POINTS: StandingsEmailGenerator,
        BulkNotification.EventType.MOTIONS: MotionReleaseEmailGenerator,
        BulkNotification.EventType.TEAM_REG: TeamSpeakerEmailGenerator,
        BulkNotification.EventType.TEAM_DRAW: TeamDrawEmailGenerator,
        BulkNotification.EventType.CUSTOM: NotificationContextGenerator,
    }

    @staticmethod
    def _send(messages: List[mail.EmailMultiAlternatives], records: List[SentMessage]) -> None:
        SentMessage.objects.bulk_create(records)

        connection = mail.get_connection(fail_silently=False)
        failed_events = []

        connection.open()
        for message, record in zip(messages, records):
            try:
                message.extra_headers['X-RECORDID'] = record.id
                connection.send_messages([message])
            except Exception as e:
                failed_events.append(EmailStatus(email=record, event=EmailStatus.EventType.FAILED, data={'error': str(e)}))
        connection.close()

        EmailStatus.objects.bulk_create(failed_events)

    @staticmethod
    def _help_footer_html(t: Tournament) -> str:
        """A fixed 'need help?' block appended to every notification email,
        outside the director-editable body template. Participants who hit
        reply on these emails used to land in the site owner's personal
        inbox (From defaults to support@nekotab.com when a tournament has no
        reply_to_address set) — this gives them a real, routed alternative
        instead."""
        base = settings.SITE_BASE_URL
        director_url = f'{base}/support/contact/?category=director&tournament={t.pk}'
        support_url = f'{base}/support/contact/?category=support'
        return (
            '<div style="margin-top:28px;padding-top:16px;border-top:1px solid #e5e7eb;'
            'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;'
            'font-size:12px;color:#9ca3af;">'
            'Need help? '
            f'<a href="{director_url}" style="color:#6366f1;">Contact the tab director</a> · '
            f'<a href="{support_url}" style="color:#6366f1;">Contact NekoTab support</a>'
            '</div>'
        )

    @staticmethod
    def _get_from_fields(t: Tournament) -> Tuple[str, Optional[List[str]]]:
        # Participant mail sends as TOURNAMENT_FROM_EMAIL, not DEFAULT_FROM_EMAIL.
        # The latter is shared by ~20 unrelated senders (password resets,
        # receipts, payment reminders, campaigns), and pointing debate traffic
        # at it puts every bounce and out-of-office from every tournament into
        # the platform support inbox. Falls back to DEFAULT_FROM_EMAIL so an
        # environment that has not set the new variable still sends.
        configured = getattr(settings, 'TOURNAMENT_FROM_EMAIL', '') or settings.DEFAULT_FROM_EMAIL
        # The configured value may already carry a display name. Parse it so we
        # replace only the display name with the tournament's.
        default_name, default_addr = parseaddr(configured)
        sender_addr = default_addr or configured
        sender_name = (t.short_name or '').strip() or default_name or 'NekoTab'
        from_email = formataddr((sender_name, sender_addr))
        # Reply-To stays the tournament's own director: the From address is
        # about where bounces land, not about who should answer a participant.
        if t.pref('reply_to_address'):
            return from_email, [formataddr((t.pref('reply_to_name').strip(), t.pref('reply_to_address')))]
        return from_email, None  # Shouldn't have array of None

    BULK_EVENTS = {
        BulkNotification.EventType.POINTS, BulkNotification.EventType.FEEDBACK_URL,
        BulkNotification.EventType.BALLOT_URL, BulkNotification.EventType.URL,
        BulkNotification.EventType.ADJ_DRAW, BulkNotification.EventType.TEAM_DRAW,
        BulkNotification.EventType.MOTIONS, BulkNotification.EventType.CUSTOM,
        BulkNotification.EventType.TEAM_REG, BulkNotification.EventType.ADJ_REG,
    }

    def email(self, event: Dict[str, Union[str, BulkNotification.EventType, List[int], Dict[str, Any]]]) -> None:
        # Get database objects
        if 'debate_id' in event['extra']:
            debate = Debate.objects.select_related('round__tournament').get(pk=event['extra'].pop('debate_id'))
            event['extra']['debate'] = debate
            round = event['extra']['debate'].round
            t = round.tournament
        elif 'round_id' in event['extra']:
            round = Round.objects.select_related('tournament').get(pk=event['extra'].pop('round_id'))
            event['extra']['round'] = round
            t = round.tournament
        else:
            round = None
            t = Tournament.objects.get(pk=event['extra'].pop('tournament_id'))
            event['extra']['tournament'] = t

        # NekoTab Basic tournaments can't send the director's bulk emails (draws,
        # motions, private links, points, registration details, custom messages).
        # The one automatic email, ballot receipts (off unless the director turns
        # them on), still goes out.
        # Always allowed in self-hosted copies and before the plans launch.
        # 'plan_checked': the sender already checked that this may go out.
        if event['message'] in self.BULK_EVENTS and not event.get('plan_checked'):
            from utils.plans import tournament_allows
            if not tournament_allows(t, 'bulk_email'):
                logger.info("Skipped %s email for tournament %s: its plan has no bulk email", event.get('message'), t.slug)
                return

        from_email, reply_to = self._get_from_fields(t)
        help_footer = self._help_footer_html(t)
        notification_type = event['message']

        subject = Template(event['subject'])
        html_body = Template(event['body'])

        recipients = Person.objects.filter(pk__in=event['send_to'] or [], email__isnull=False).exclude(email='')
        contexts = self.NOTIFICATION_GENERATORS[notification_type].generate(to=recipients, **event['extra'])

        # Prepare messages

        # Ballot receipts are grouped by round in the same BulkNotification
        creation_kwargs = {
            'round': round,
            'tournament': t,
            'subject_template': event['subject'],
            'body_template': event['body'],
        }
        if notification_type is BulkNotification.EventType.BALLOTS_CONFIRMED:
            bulk_notification, c = BulkNotification.objects.get_or_create(
                event=BulkNotification.EventType.BALLOTS_CONFIRMED, **creation_kwargs)
        else:
            bulk_notification = BulkNotification.objects.create(event=notification_type, **creation_kwargs)

        messages = []
        records = []
        for instance, recipient in contexts:
            data = asdict(instance)
            data['USER'] = recipient.name

            hook_id = str(bulk_notification.id) + "-" + str(recipient.id) + "-" + str(int(time()))[4:]
            context = Context(data)
            body = html_body.render(context) + help_footer
            headers = {
                # Provider-neutral trace id
                'X-NekoTab-Hook-ID': hook_id,
            }
            # Keep SendGrid compatibility for legacy webhook parsing.
            if str(getattr(settings, 'EMAIL_HOST', '')).lower() == 'smtp.sendgrid.net':
                headers['X-SMTPAPI'] = json.dumps({'unique_args': {'hook-id': hook_id}})
            email = mail.EmailMultiAlternatives(
                subject=subject.render(context), body=html2text(body),
                from_email=from_email, to=[formataddr((recipient.name.strip(), recipient.email))],
                reply_to=reply_to, headers=headers,
            )
            email.attach_alternative(body, "text/html")
            messages.append(email)

            raw_message = email.message()
            records.append(
                SentMessage(recipient=recipient, email=recipient.email,
                            method=SentMessage.METHOD_TYPE_EMAIL,
                            context=data, message_id=raw_message['Message-ID'],
                            hook_id=hook_id, notification=bulk_notification))

        self._send(messages, records)

    def campaign_send(self, event: Dict[str, Any]) -> None:
        from campaigns.views import _send_campaign_emails_worker

        _send_campaign_emails_worker(
            campaign_pk=event['campaign_pk'],
            site_url=event.get('site_url', ''),
            lock_key=event.get('lock_key', ''),
        )
