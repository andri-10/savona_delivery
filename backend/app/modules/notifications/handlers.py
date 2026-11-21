"""Event handlers that create inbox notifications, admin alerts and optional emails.

Each runs in the worker in its own transaction, at least once. They read the *current* state
before acting and dedupe through `Notification.dedupe_key`, so a redelivered or reordered event
never creates a second notification.
"""

import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.notify.base import EmailMessage
from app.adapters.notify.factory import send_quietly
from app.core.clock import clock
from app.core.config import get_settings
from app.core.events import HandlerContext, handles
from app.modules.customers import service as customers_service
from app.modules.fleet import assignments
from app.modules.fleet import service as fleet_service
from app.modules.fleet.events import (
    BatteryLow,
    MissionAborted,
    MissionDispatchFailed,
    MissionRejected,
    MissionStuck,
    RobotArrivedAtStop,
    RobotError,
    RobotOffline,
    RobotRecovered,
)
from app.modules.fleet.schemas import Shelf
from app.modules.identity import service as identity_service
from app.modules.notifications import repository as repo
from app.modules.notifications import service
from app.modules.notifications.events import AdminAlertRaised, NotificationCreated
from app.modules.notifications.schemas import (
    AlertCode,
    AlertState,
    NotificationPayload,
    NotificationType,
)
from app.modules.parcels import service as parcels_service
from app.modules.parcels.events import (
    ParcelHoldChanged,
    ParcelLinkedToCustomer,
    ParcelRemoved,
    ParcelStateChanged,
)
from app.modules.parcels.schemas import ParcelCloseReason, ParcelState

# Where the owner fetches a TR4 door code (the only place it is shown).
ACCESS_CODE_URL = "/api/v1/customer/parcels/{parcel_id}/access-code"
SHELF_NAMES = {Shelf.top: "top", Shelf.middle: "middle", Shelf.bottom: "bottom"}

EMAIL_FOOTER = (
    "\n\nYou get these emails because email notifications are on in your profile. "
    "Turn them off there at any time."
)
# Inbox notifications also sent by email to users with `notify_email` on. All of them today
# (a "delivered" email also warns an owner whose parcel someone else took from an open shelf);
# a new type must be added here or to IN_APP_ONLY on purpose (test_email.py checks).
# None of them carries the TR4 door code (NotificationOut), so no email can.
EMAILED_TYPES = frozenset(
    {
        NotificationType.parcel_at_depot,
        NotificationType.parcel_removed,
        NotificationType.parcel_on_its_way,
        NotificationType.robot_at_stop,
        NotificationType.parcel_delivered,
        NotificationType.parcel_failed,
        NotificationType.parcel_held,
        NotificationType.parcel_closed,
    }
)
IN_APP_ONLY: frozenset[NotificationType] = frozenset()
ALERT_EMAIL_TIMEOUT_S = 5.0

logger = logging.getLogger("app.notifications")


async def _notify_at_depot(session: AsyncSession, parcel: parcels_service.ParcelBrief) -> None:
    if parcel.customer_id is None:
        return
    user_id = await customers_service.user_id_for_customer(session, parcel.customer_id)
    if user_id is None:
        return
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.parcel_at_depot,
        title="Your parcel is at the campus depot",
        body=f"Parcel {parcel.tracking_code} from {parcel.courier_company} has arrived at the "
        "campus depot. A robot will bring it to your building; we will tell you when it is on "
        "its way.",
        # Once per parcel: a parcel reaches the depot from the van only once.
        dedupe_key=f"parcel_at_depot:{parcel.id}",
        payload=NotificationPayload(parcel_id=parcel.id),
    )


@handles(ParcelStateChanged)
async def notify_parcel_state(
    session: AsyncSession, event: ParcelStateChanged, ctx: HandlerContext
) -> None:
    if event.customer_id is None:
        return
    parcel = await parcels_service.brief(session, event.parcel_id)
    if parcel is None or parcel.customer_id != event.customer_id:
        return
    if event.from_state == ParcelState.ANNOUNCED and event.to_state == ParcelState.AT_DEPOT:
        await _notify_at_depot(session, parcel)
    elif event.to_state == ParcelState.FAILED:
        user_id = await customers_service.user_id_for_customer(session, event.customer_id)
        if user_id is None:
            return
        attempts = event.attempts if event.attempts is not None else parcel.attempts
        last = attempts >= get_settings().parcel_retry_limit
        next_step = (
            "The campus staff will decide what happens next; we will tell you."
            if last
            else "It will be delivered again."
        )
        await service.create(
            session,
            user_id=user_id,
            type_=NotificationType.parcel_failed,
            title="Delivery attempt failed",
            body=f"The robot could not hand over parcel {parcel.tracking_code}. It goes back to "
            f"the campus depot. {next_step}",
            dedupe_key=f"parcel_failed:{ctx.event_id}",  # one per failed attempt
            payload=NotificationPayload(parcel_id=parcel.id),
        )
    elif event.to_state == ParcelState.CLOSED:
        await _notify_closed(session, parcel)
    elif event.to_state == ParcelState.OUT_FOR_DELIVERY:
        await _notify_on_its_way(session, parcel, ctx.event_id)
    elif event.to_state == ParcelState.DELIVERED:
        user_id = await customers_service.user_id_for_customer(session, event.customer_id)
        if user_id is None:
            return
        await service.create(
            session,
            user_id=user_id,
            type_=NotificationType.parcel_delivered,
            title="Parcel delivered",
            body=f"You collected parcel {parcel.tracking_code} from the robot. Thank you!",
            dedupe_key=f"parcel_delivered:{parcel.id}",
            payload=NotificationPayload(parcel_id=parcel.id),
        )
    # The TR4 access code itself never goes into a notification, email, outbox payload or
    # stream message: they are stored, replayed and mailed. The text only says the code can be
    # viewed in the app; the payload carries the endpoint (GET .../access-code).


CLOSED_TEXT = {
    ParcelCloseReason.returned_to_sender: (
        "Parcel returned to the sender",
        "Parcel {code} could not be delivered on campus and goes back to {company}.",
    ),
    ParcelCloseReason.collected_at_depot: (
        "Parcel collected at the depot",
        "Parcel {code} was handed over at the campus depot.",
    ),
    ParcelCloseReason.lost: (
        "Parcel delivery closed",
        "Parcel {code} could not be delivered. The campus staff will contact you.",
    ),
}


async def _notify_closed(session: AsyncSession, parcel: parcels_service.ParcelBrief) -> None:
    if parcel.customer_id is None or parcel.closed_reason is None:
        return
    user_id = await customers_service.user_id_for_customer(session, parcel.customer_id)
    if user_id is None:
        return
    title, body = CLOSED_TEXT[parcel.closed_reason]
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.parcel_closed,
        title=title,
        body=body.format(code=parcel.tracking_code, company=parcel.courier_company),
        dedupe_key=f"parcel_closed:{parcel.id}",  # CLOSED is final
        payload=NotificationPayload(parcel_id=parcel.id),
    )


@handles(ParcelStateChanged)
async def resolve_alerts_of_closed_parcels(
    session: AsyncSession, event: ParcelStateChanged, ctx: HandlerContext
) -> None:
    """A closed parcel needs nothing more: its open alerts (retry limit, unmatched) are done."""
    if event.to_state == ParcelState.CLOSED:
        await service.resolve_for_parcel(session, event.parcel_id)


@handles(ParcelHoldChanged)
async def parcel_held_at_the_retry_limit(
    session: AsyncSession, event: ParcelHoldChanged, ctx: HandlerContext
) -> None:
    """D18: held → admin alert and customer notification; released → the alert is done."""
    parcel = await parcels_service.brief(session, event.parcel_id)
    if parcel is None:
        return
    if not event.on_hold:
        await service.resolve_for_parcel(session, parcel.id, [AlertCode.retry_limit_reached])
        return
    if not parcel.on_hold:
        return  # released or closed meanwhile
    await service.raise_alert(session, AlertCode.retry_limit_reached, parcel_id=parcel.id)
    if parcel.customer_id is None:
        return
    user_id = await customers_service.user_id_for_customer(session, parcel.customer_id)
    if user_id is None:
        return
    tries = "time" if event.attempts == 1 else "times"
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.parcel_held,
        title="Delivery paused",
        body=f"We tried to deliver parcel {parcel.tracking_code} {event.attempts} {tries} "
        "without success. It stays at the campus depot; the campus staff will arrange another "
        "attempt or contact you.",
        dedupe_key=f"parcel_held:{ctx.event_id}",  # once per hold
        payload=NotificationPayload(parcel_id=parcel.id),
    )


async def _notify_on_its_way(
    session: AsyncSession, parcel: parcels_service.ParcelBrief, event_id: int
) -> None:
    """EV-2 / CU-3: the robot left the depot with the parcel (one per delivery attempt)."""
    if parcel.customer_id is None:
        return
    user_id = await customers_service.user_id_for_customer(session, parcel.customer_id)
    if user_id is None:
        return
    a = (await assignments.for_parcels(session, [parcel.id], now=clock.now())).get(parcel.id)
    robot = f"Robot {a.robot_name}" if a else "A robot"
    if parcel.requires_locked:
        body = (
            f"{robot} is bringing parcel {parcel.tracking_code} to your building in its locked "
            "compartment. Open the parcel in the app to see the door code."
        )
    else:
        shelf = SHELF_NAMES.get(a.shelf) if a and a.shelf else None
        where = f" on its {shelf} shelf" if shelf else ""
        body = f"{robot} is bringing parcel {parcel.tracking_code} to your building{where}."
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.parcel_on_its_way,
        title="Your parcel is on its way",
        body=body + " We will tell you when it arrives.",
        dedupe_key=f"parcel_on_its_way:{event_id}",  # one per attempt
        payload=NotificationPayload(
            parcel_id=parcel.id,
            robot_id=a.robot_id if a else None,
            mission_id=a.mission_id if a else None,
            access_code_url=ACCESS_CODE_URL.format(parcel_id=parcel.id)
            if parcel.requires_locked
            else None,
        ),
    )


@handles(RobotArrivedAtStop)
async def notify_robot_at_stop(
    session: AsyncSession, event: RobotArrivedAtStop, ctx: HandlerContext
) -> None:
    """The robot waits at the customer's building (a limited time, B8): go and collect."""
    for parcel_id in event.parcel_ids:
        await _notify_at_stop(session, event, parcel_id)


async def _notify_at_stop(
    session: AsyncSession, event: RobotArrivedAtStop, parcel_id: uuid.UUID
) -> None:
    parcel = await parcels_service.brief(session, parcel_id)
    if parcel is None or parcel.customer_id is None:
        return
    if parcel.state is not ParcelState.OUT_FOR_DELIVERY:
        return  # already collected or failed: a late redelivery says nothing
    user_id = await customers_service.user_id_for_customer(session, parcel.customer_id)
    if user_id is None:
        return
    a = (await assignments.for_parcels(session, [parcel.id], now=clock.now())).get(parcel.id)
    if parcel.requires_locked:
        how = "Enter the door code shown in the app on the robot's keypad."
    else:
        shelf = SHELF_NAMES.get(a.shelf) if a and a.shelf else None
        how = f"Take it from the {shelf} shelf." if shelf else "Take it from the robot."
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.robot_at_stop,
        title="The robot is at your building",
        body=f"Parcel {parcel.tracking_code} is waiting for you at the entrance. {how} The robot "
        "waits only a few minutes.",
        dedupe_key=f"robot_at_stop:{event.mission_id}:{event.stop_seq}:{parcel.id}",
        payload=NotificationPayload(
            parcel_id=parcel.id,
            robot_id=event.robot_id,
            mission_id=event.mission_id,
            access_code_url=ACCESS_CODE_URL.format(parcel_id=parcel.id)
            if parcel.requires_locked
            else None,
        ),
    )


@handles(ParcelLinkedToCustomer)
async def notify_linked_parcel(
    session: AsyncSession, event: ParcelLinkedToCustomer, ctx: HandlerContext
) -> None:
    """A customer verified after their parcel had already reached the depot."""
    parcel = await parcels_service.brief(session, event.parcel_id)
    if parcel is None or parcel.customer_id != event.customer_id:
        return
    if parcel.state is ParcelState.AT_DEPOT:
        await _notify_at_depot(session, parcel)


@handles(ParcelRemoved)
async def notify_parcel_removed(
    session: AsyncSession, event: ParcelRemoved, ctx: HandlerContext
) -> None:
    if event.customer_id is None:
        return
    user_id = await customers_service.user_id_for_customer(session, event.customer_id)
    if user_id is None:
        return
    code = event.tracking_code or "(unknown)"
    company = event.courier_company or "the courier"
    await service.create(
        session,
        user_id=user_id,
        type_=NotificationType.parcel_removed,
        title="Parcel no longer expected",
        body=f"{company} removed parcel {code} from its delivery to the campus. Contact the "
        "courier if you think this is a mistake.",
        dedupe_key=f"parcel_removed:{event.parcel_id}",
        payload=NotificationPayload(),  # the parcel no longer exists: nothing to link to
    )


@handles(ParcelStateChanged)
async def alert_unmatched_recipient(
    session: AsyncSession, event: ParcelStateChanged, ctx: HandlerContext
) -> None:
    """Parcel entered for an email without a verified customer: it cannot be planned."""
    if event.from_state is not None or event.customer_id is not None:
        return
    parcel = await parcels_service.brief(session, event.parcel_id)
    if parcel is not None and parcel.customer_id is None:
        await service.raise_alert(session, AlertCode.unmatched_recipient, parcel_id=parcel.id)


@handles(NotificationCreated)
async def email_notification(
    session: AsyncSession, event: NotificationCreated, ctx: HandlerContext
) -> None:
    """Optional email copy (user setting `notify_email`; NOTIFY_EMAIL picks SMTP or log).

    Sent inside the handler's transaction: if the commit then fails, the email can go out twice.
    Acceptable for email only; do not copy this pattern for robot commands (`core/events.py`)."""
    notification = await repo.get_notification(session, event.notification_id, event.user_id)
    if notification is None or notification.type not in EMAILED_TYPES:
        return
    contact = await identity_service.email_contact(session, event.user_id)
    if contact is None or not contact.wants_email:
        return
    await ctx.notifier.send_email(
        EmailMessage(
            to=contact.email,
            subject=notification.title,
            body=notification.body + EMAIL_FOOTER,
        )
    )


@handles(AdminAlertRaised)
async def email_admins_about_an_alert(
    session: AsyncSession, event: AdminAlertRaised, ctx: HandlerContext
) -> None:
    """New or reopened alert (a repeat of an open one is not announced, so not emailed either)
    to admins with `notify_email` on. Best effort and bounded (ALERT_EMAIL_TIMEOUT_S): a mail
    outage is logged, never retried, and never raises a further alert; the alert is in the app."""
    if event.alert_id is None:
        return  # stored before P6
    alert = await service.get_alert(session, event.alert_id)
    if alert is None or alert.state is AlertState.resolved:
        return
    recipients = await identity_service.admin_alert_recipients(session)
    if not recipients:
        return
    lines = [alert.message]
    if alert.robot_id is not None:
        name = await fleet_service.robot_name(session, alert.robot_id)
        if name:
            lines.append(f"Robot: {name}")
    if alert.parcel_id is not None:
        parcel = await parcels_service.brief(session, alert.parcel_id)
        if parcel is not None:
            lines.append(f"Parcel: {parcel.tracking_code} ({parcel.courier_company})")
    if alert.count > 1:
        lines.append(f"Raised {alert.count} times since {alert.at:%Y-%m-%d %H:%M} UTC.")
    lines.append("Acknowledge or resolve it on the admin alerts page.")
    subject = f"[{alert.severity}] {alert.message}"
    body = "\n".join(lines) + EMAIL_FOOTER
    sends = [send_quietly(ctx.notifier, EmailMessage(to, subject, body)) for to in recipients]
    try:
        # Bounded: this runs in the single outbox dispatcher, ahead of e.g. a MissionLoaded
        # dispatch; a slow mail server must not delay a robot the staff just cleared to leave.
        await asyncio.wait_for(asyncio.gather(*sends), timeout=ALERT_EMAIL_TIMEOUT_S)
    except TimeoutError:
        logger.warning("Alert email not sent within %.0f s; skipped", ALERT_EMAIL_TIMEOUT_S)


@handles(MissionRejected)
async def alert_mission_rejected(
    session: AsyncSession, event: MissionRejected, ctx: HandlerContext
) -> None:
    await service.raise_alert(
        session, AlertCode.plan_rejected, robot_id=event.robot_id, mission_id=event.mission_id
    )


@handles(MissionDispatchFailed)
async def alert_dispatch_failed(
    session: AsyncSession, event: MissionDispatchFailed, ctx: HandlerContext
) -> None:
    await service.raise_alert(
        session, AlertCode.dispatch_failed, robot_id=event.robot_id, mission_id=event.mission_id
    )


@handles(RobotRecovered)
async def resolve_alerts_of_a_recovered_robot(
    session: AsyncSession, event: RobotRecovered, ctx: HandlerContext
) -> None:
    """Online and healthy for TELEMETRY_ALERT_CLEAR_SECONDS: its offline/error alerts are over
    (resolved by the system; the admin stream gets `alert.updated`). Mission alerts stay."""
    await service.resolve_for_robot(
        session, event.robot_id, [AlertCode.robot_offline, AlertCode.robot_error]
    )


@handles(RobotOffline)
async def alert_robot_offline(
    session: AsyncSession, event: RobotOffline, ctx: HandlerContext
) -> None:
    await service.raise_alert(session, AlertCode.robot_offline, robot_id=event.robot_id)


@handles(RobotError)
async def alert_robot_error(session: AsyncSession, event: RobotError, ctx: HandlerContext) -> None:
    await service.raise_alert(session, AlertCode.robot_error, robot_id=event.robot_id)


@handles(BatteryLow)
async def alert_battery_low(session: AsyncSession, event: BatteryLow, ctx: HandlerContext) -> None:
    await service.raise_alert(session, AlertCode.battery_low, robot_id=event.robot_id)


@handles(MissionAborted)
async def alert_mission_aborted(
    session: AsyncSession, event: MissionAborted, ctx: HandlerContext
) -> None:
    if event.reason == "resolved_by_admin":
        # An admin closed it: nothing new to tell them, and its "stuck" alert is done.
        await service.resolve_for_robot(session, event.robot_id, [AlertCode.mission_stuck])
        return
    code = (
        AlertCode.dispatch_failed
        if event.reason == "dispatch_failed"
        else AlertCode.mission_aborted
    )
    await service.raise_alert(session, code, robot_id=event.robot_id, mission_id=event.mission_id)


@handles(MissionStuck)
async def alert_mission_stuck(
    session: AsyncSession, event: MissionStuck, ctx: HandlerContext
) -> None:
    await service.raise_alert(
        session, AlertCode.mission_stuck, robot_id=event.robot_id, mission_id=event.mission_id
    )
