"""Every-two-day purchase/renewal reminders on the existing server/payment outbox.

No car-source calls, Telegram polling, new service, or catch-up broadcast.
BillingControl is the shared lock for owner confirmations, audience changes,
schedule changes, queue construction, and the final bounded send.
"""
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import billing, billing_campaign, manual_checkout, manual_payments
from . import subscription_promotion as promotion
from . import tariff_reminder_audience as audience
from .billing_models import (BillingCampaign, BillingNotice, CampaignRecipient,
                             TariffReminderPreference, TariffReminderSchedule)
from .manual_payment_models import PaymentNotice

ID = "daily-first-purchase-v1"
PREFIX = ID + ":"
CADENCE_VERSION = 2
ZONE = ZoneInfo("Europe/Kyiv")
WINDOW_MINUTES = 30
SEND_INTERVAL = 1
LEASE = 60
LOG = logging.getLogger("uvicorn.error")
PRICE_UAH = manual_checkout.OFFER["amount_minor"] // 100
TEXT = (
    "🚘 Шукаєш вигідні автомобілі без постійного перегляду оголошень?\n\n"
    "AutoDeal відстежує AUTO.RIA за твоїми фільтрами та надсилає нові "
    "пропозиції в Telegram.\n\n"
    f"💳 Підписка — {PRICE_UAH} грн / 30 днів.\n\n"
    "Твої радари й налаштування збережені. Підключи підписку, щоб "
    "продовжити користуватися AutoDeal.\n\n"
    "👇 Переглянь тариф та умови оплати."
)
RENEWAL_TEXT = (
    "🔔 Продовж підписку AutoDeal, щоб знову отримувати вигідні пропозиції!\n\n"
    "AutoDeal відстежує оголошення AUTO.RIA за твоїми фільтрами "
    "та надсилає їх у Telegram.\n\n"
    f"💳 Підписка — {PRICE_UAH} грн / 30 днів.\n"
    "Твої радари й налаштування збережені. Підключи підписку, щоб "
    "відновити пошук і сповіщення.\n\n"
    "👇 Переглянь умови підписки."
)
BUTTONS = [[{"text": "💳 Переглянути тариф", "callback_data": manual_checkout.PREFIX + "view"}],
           [{"text": "🔕 Не нагадувати", "callback_data": "ad-reminder:off"}]]


def next_morning(now):
    """Strictly future local 09:00; recompute each calendar day, including DST."""
    local = datetime.fromtimestamp(now, ZONE)
    day = local.date()
    candidate = datetime.combine(day, datetime.min.time(), ZONE).replace(hour=9)
    if candidate.timestamp() <= now:
        candidate = datetime.combine(day + timedelta(days=1), datetime.min.time(), ZONE).replace(hour=9)
    return candidate.timestamp()


def next_reminder_morning(previous_run, now):
    """Advance the persisted cadence by two local calendar days, skipping missed runs."""
    day = datetime.fromtimestamp(previous_run, ZONE).date() + timedelta(days=2)
    candidate = datetime.combine(day, datetime.min.time(), ZONE).replace(hour=9)
    while candidate.timestamp() <= now:
        day += timedelta(days=2)
        candidate = datetime.combine(day, datetime.min.time(), ZONE).replace(hour=9)
    return candidate.timestamp()


def set_preference_in_session(db, uid, enabled, update_id, now):
    """Persist a user's reminder choice inside an existing transaction."""
    if type(uid) is not int or not 0 < uid < 2**52 or type(enabled) is not bool:
        raise ValueError("Invalid reminder preference")
    if type(update_id) is not int or not 0 <= update_id < 2**63:
        raise ValueError("Invalid preference update")
    row = db.get(TariffReminderPreference, uid, populate_existing=True)
    if row is None:
        row = TariffReminderPreference(user_id=uid, enabled=enabled, update_id=update_id, at=now)
        db.add(row)
    elif update_id > row.update_id:
        row.enabled, row.update_id, row.at = enabled, update_id, now
    return row.enabled


def bounds(now):
    local = datetime.fromtimestamp(now, ZONE)
    start = datetime.combine(local.date(), datetime.min.time(), ZONE).replace(hour=9)
    return start.timestamp(), (start + timedelta(minutes=WINDOW_MINUTES)).timestamp()


def configured(settings):
    return (settings.manual_payment_review_enabled and settings.manual_payment_notices_enabled
            and billing.verified_admin(settings) and bool(settings.bot_token))


def readiness_reasons(db, settings):
    """Return actionable blockers for the subscription-reminder campaign.

    Keep checkout readiness explicit so a previously unavailable schedule can
    recover automatically without overriding an administrator's opt-out.
    """
    reasons = []
    if not settings.manual_payment_review_enabled:
        reasons.append("manual_payment_review_disabled")
    if not settings.manual_payment_notices_enabled:
        reasons.append("manual_payment_notices_disabled")
    if not billing.verified_admin(settings):
        reasons.append("owner_configuration_unavailable")
    if not settings.bot_token:
        reasons.append("bot_token_missing")

    ctrl = billing.control(db)
    if not ctrl:
        reasons.append("billing_control_missing")
        return reasons
    if not ctrl.enforce:
        reasons.append("billing_enforcement_disabled")
    if not manual_payments.public_creation_allowed():
        reasons.append("public_payment_creation_disabled")
    if not ctrl.sales:
        reasons.append("billing_sales_disabled")
    if not manual_checkout.offer_valid(ctrl.offer):
        reasons.append("billing_offer_invalid")
    if manual_checkout.subscription_preview.receiving_profile() is None:
        reasons.append("recipient_profile_unavailable")
    return reasons


def readiness(db, settings):
    return not readiness_reasons(db, settings)


def initialize(engine, settings, now=None):
    """Install once and safely migrate the old daily schedule to a two-day cadence."""
    if not configured(settings):
        return "not_installed"
    now = time.time() if now is None else now
    with Session(engine) as db, db.begin():
        billing.control(db, lock=True)
        row = db.get(TariffReminderSchedule, ID, populate_existing=True)
        if row is None:
            future = next_morning(now)
            enabled = readiness(db, settings)
            row = TariffReminderSchedule(id=ID, enabled=enabled, installed_at=now,
                first_run_at=future, next_run_at=future,
                # A new schedule already uses the current cadence. Without this
                # marker, the next startup mistakes a fresh install for a legacy
                # daily schedule and skips its first 09:00 window.
                last_result={"cadence_version": CADENCE_VERSION} if enabled else {
                    "status": "checkout_unavailable", "cadence_version": CADENCE_VERSION})
            db.add(row)
        else:
            metadata = dict(row.last_result) if isinstance(row.last_result, dict) else {}
            # Older releases installed an unavailable checkout as enabled=False.
            # Recover that automatic state once checkout becomes ready, but never
            # override an administrator's explicit toggle.
            if not row.enabled and row.admin_update_id == -1 and readiness(db, settings):
                future = next_morning(now)
                row.enabled = True
                row.first_run_at = row.next_run_at = future
                metadata.update(status="auto_enabled_after_checkout_ready",
                                cadence_version=CADENCE_VERSION,
                                auto_enabled_at=now)
                row.last_result = metadata
            if metadata.get("cadence_version", 0) < CADENCE_VERSION:
                # The old daily worker persisted the most recent campaign date.
                # Anchor the new cadence to that date, not the old next_run_at
                # (which may be only one day after the previous daily campaign).
                if row.enabled and isinstance(row.last_campaign_id, str) and row.last_campaign_id.startswith(PREFIX):
                    try:
                        last_day = datetime.fromisoformat(row.last_campaign_id[len(PREFIX):]).date()
                    except ValueError:
                        last_day = None
                    if last_day is not None:
                        last_morning = datetime.combine(last_day, datetime.min.time(), ZONE).replace(hour=9)
                        row.next_run_at = next_reminder_morning(last_morning.timestamp(), now)
                elif row.enabled and row.next_run_at <= now:
                    # No recorded campaign to anchor to: skip missed windows,
                    # but don't invent a catch-up send.
                    row.next_run_at = next_morning(now)
                metadata.update(cadence_version=CADENCE_VERSION, cadence_migrated_at=now)
                row.last_result = metadata
        return "enabled" if row.enabled else "disabled"


def counts(db, campaign_id):
    return dict(db.execute(select(CampaignRecipient.state, func.count()).where(
        CampaignRecipient.campaign_id == campaign_id).group_by(CampaignRecipient.state)).all())


def result(db, campaign, now):
    states = counts(db, campaign.id)
    accepted = db.scalar(select(func.count()).select_from(CampaignRecipient).where(
        CampaignRecipient.campaign_id == campaign.id, CampaignRecipient.state == "sent",
        CampaignRecipient.message_id.is_not(None)))
    return {"campaign_id": campaign.id, "date_kyiv": campaign.id.removeprefix(PREFIX),
            "status": campaign.status, "selected": campaign.audience.get("selected"),
            "queued": sum(states.values()), "started_at": campaign.audience.get("at"),
            "audience_at_selection": campaign.audience.get("summary"),
            "sent": states.get("sent", 0), "excluded": states.get("excluded", 0),
            "telegram_accepted": accepted,
            "sent_without_receipt": states.get("sent", 0)-accepted,
            "temporary_errors": states.get("retry", 0), "permanent_errors": states.get("failed", 0),
            "errors": states.get("retry", 0) + states.get("failed", 0),
            "uncertain": states.get("uncertain", 0), "expired": states.get("expired", 0),
            "pending": states.get("pending", 0) + states.get("sending", 0),
            "checked_at": now, "telegram_confirmation_is_read_receipt": False}


def snapshot(db, settings, now):
    from .tariff_reminder_audit import history, pending_payments
    from . import tariff_reminder_once
    row = db.get(TariffReminderSchedule, ID, populate_existing=True)
    current = db.get(BillingCampaign, row.last_campaign_id) if row and row.last_campaign_id else None
    upcoming = row.next_run_at if row and row.enabled else None
    cohort = audience.summary(db, settings, now)
    return {"id": ID, "installed": row is not None, "enabled": bool(row and row.enabled),
            "timezone": "Europe/Kyiv", "morning_window": "09:00–09:30",
            "next_run_at": upcoming,
            "next_run_kyiv": datetime.fromtimestamp(upcoming, ZONE).isoformat() if upcoming else None,
            "first_run_at": row.first_run_at if row else None,
            "installed_at": row.installed_at if row else None,
            "eligible_recipients": cohort["eligible"], "audience": cohort,
            "history": history(db, row, now), "pending_payments": pending_payments(db, now),
            "immediate": tariff_reminder_once.summary(db),
            "schedule_rows": db.scalar(select(func.count()).select_from(TariffReminderSchedule)),
            "text": TEXT, "buttons": [b[0]["text"] for b in BUTTONS],
            "last_result": result(db, current, now) if current else (row.last_result if row else {}),
            "heartbeat": row.heartbeat if row else None,
            "checkout_ready": readiness(db, settings),
            "readiness_reasons": readiness_reasons(db, settings),
            "execution": "existing backend manual-payment notice executor"}


def finish(db, schedule, campaign, now, status, reason):
    # A durable sending claim with no persisted result is uncertain, even when
    # the process crashed before transport. Safety takes precedence over replay.
    db.execute(update(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign.id,
        CampaignRecipient.state == "sending").values(state="uncertain", error="unfinished_send_claim"))
    db.execute(update(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign.id,
        CampaignRecipient.state.in_(("pending", "retry"))).values(
            state="excluded" if status == "cancelled" else "expired", error=reason))
    campaign.status = status
    db.flush()
    latest = result(db, campaign, now)
    latest["cadence_version"] = CADENCE_VERSION
    schedule.last_result = latest


def set_enabled(engine, settings, actor, enabled, now, *, update_id=None):
    manual_payments.owner(settings, actor)  # Before querying any audience.
    if type(enabled) is not bool:
        raise manual_payments.ReviewError("invalid_enabled", 422)
    if update_id is not None and (type(update_id) is not int or not 0 <= update_id < 2**63):
        raise manual_payments.ReviewError("invalid_update_id", 422)
    with Session(engine) as db, db.begin():
        billing.control(db, lock=True)
        row = db.get(TariffReminderSchedule, ID, populate_existing=True)
        if row is None:
            raise manual_payments.ReviewError("reminder_schedule_not_installed", 503)
        if update_id is not None and update_id <= row.admin_update_id:
            return snapshot(db, settings, now)
        if enabled and not readiness(db, settings):
            raise manual_payments.ReviewError("reminder_checkout_unavailable", 503)
        if enabled and not row.enabled:
            future = next_morning(now)
            row.first_run_at = row.next_run_at = future
        row.enabled = enabled
        if update_id is not None:
            row.admin_update_id = update_id
        elif not enabled:
            # Negative sentinel distinguishes an explicit internal/admin stop
            # from an automatic startup disable when no Telegram update ID is
            # available (tests and trusted internal callers).
            row.admin_update_id = -2
        elif row.admin_update_id == -2:
            row.admin_update_id = -1
        if not enabled:
            for campaign in db.scalars(select(BillingCampaign).where(
                    BillingCampaign.id.startswith(PREFIX), BillingCampaign.status == "running")):
                finish(db, row, campaign, now, "cancelled", "campaign_disabled")
    # An unavailable audience count must not roll back an administrator's stop.
    with Session(engine) as db:
        return snapshot(db, settings, now)


def set_preference(engine, settings, uid, enabled, update_id, now):
    if type(uid) is not int or not 0 < uid < 2**52 or type(enabled) is not bool:
        raise ValueError("Invalid reminder preference")
    if type(update_id) is not int or not 0 <= update_id < 2**63:
        raise ValueError("Invalid preference update")
    with Session(engine) as db, db.begin():
        billing.control(db, lock=True)
        return set_preference_in_session(db, uid, enabled, update_id, now)


def high_priority(db, now):
    return (billing_campaign.high_priority(db, now)
            or bool(db.scalar(select(PaymentNotice.id).where(
                PaymentNotice.state.in_(("pending", "retry", "sending"))).limit(1)))
            or bool(db.scalar(select(BillingNotice.id).where(or_(
                BillingNotice.kind.in_(("support", "support_reply")), BillingNotice.id.startswith("refund-review:")),
                BillingNotice.state.in_(("pending", "retry", "sending"))).limit(1))))


def dispatch_guard(db, settings, campaign, now):
    schedule = db.get(TariffReminderSchedule, ID, populate_existing=True)
    return bool(schedule and schedule.enabled and readiness(db, settings)
                and campaign.not_before <= now < campaign.deadline
                and campaign.id == PREFIX + datetime.fromtimestamp(now, ZONE).date().isoformat()
                and not high_priority(db, now))


def record_pace(db, campaign, item, now):
    # Persist the global post-response pause while still holding the same lock
    # as transport; another worker cannot claim during a gap before backoff.
    campaign.next_send = max(campaign.next_send, item.retry_at, now + SEND_INTERVAL)


def tick(engine, settings, request, now=None, *, clock=None):
    """One bounded turn on the existing executor; never performs source API calls."""
    if not callable(request):
        raise ValueError("Explicit reminder transport required")
    clock = clock or (time.time if now is None else lambda: now)
    now = clock()
    from . import tariff_reminder_once
    # Same bounded executor and priority rules; no second recurring task.
    try:
        tariff_reminder_once.tick(engine, settings, request, now, clock=clock)
    except (SQLAlchemyError, promotion.EligibilityUnavailable):
        LOG.error("Owner one-time reminder deferred; durable state retained")
    with Session(engine) as db, db.begin():
        billing.control(db, lock=True)
        schedule = db.get(TariffReminderSchedule, ID, populate_existing=True)
        if schedule is None:
            return "not_installed"
        schedule.heartbeat = now
        for previous in db.scalars(select(BillingCampaign).where(BillingCampaign.id.startswith(PREFIX),
                BillingCampaign.status == "running", BillingCampaign.deadline <= now)):
            finish(db, schedule, previous, now, "expired", "morning_window_closed")
        if not schedule.enabled:
            # Checkout can become ready while the process is running (for
            # example, after the owner updates billing settings). Recover the
            # automatic startup-disabled state on the next worker tick, but
            # preserve any explicit administrator off action.
            if schedule.admin_update_id == -1 and readiness(db, settings):
                future = next_morning(now)
                schedule.enabled = True
                schedule.first_run_at = schedule.next_run_at = future
                schedule.last_result = {
                    "status": "auto_enabled_after_checkout_ready",
                    "cadence_version": CADENCE_VERSION,
                    "auto_enabled_at": now,
                }
            else:
                return "disabled"
        start, end = bounds(now)
        if now >= schedule.next_run_at:
            scheduled_day = datetime.fromtimestamp(schedule.next_run_at, ZONE).date()
            today = datetime.fromtimestamp(now, ZONE).date()
            # If the service recovers before 09:00, let today's window run rather
            # than skipping it. A late send becomes the new two-day anchor.
            if scheduled_day < today and now < start:
                schedule.first_run_at = schedule.next_run_at = start
                return "scheduled"
            if scheduled_day <= today and start <= now < end:
                if not readiness(db, settings):
                    return "checkout_unavailable"
                if scheduled_day < today:
                    schedule.first_run_at = start
                key = PREFIX + today.isoformat()
                campaign = db.get(BillingCampaign, key)
                if campaign is None:
                    users = audience.ids(db, settings, now)  # One authoritative bulk query.
                    cohort = audience.summary(db, settings, now)
                    campaign = BillingCampaign(id=key, not_before=start, deadline=end, timezone="Europe/Kyiv",
                        content={"text": TEXT, "renewal_text": RENEWAL_TEXT, "buttons": BUTTONS},
                        audience={"selected": len(users), "at": now, "summary": cohort},
                        status="running", blockers=[])
                    db.add(campaign)
                    db.add_all([CampaignRecipient(campaign_id=key, user_id=uid, state="pending") for uid in users])
                schedule.last_campaign_id = key
            # Preserve the two-day cadence when a window was missed. If a
            # delayed run is actually sent today, count two days from today.
            anchor = now if scheduled_day < today and start <= now < end else schedule.next_run_at
            schedule.next_run_at = next_reminder_morning(anchor, now)
        campaign = db.get(BillingCampaign, schedule.last_campaign_id) if schedule.last_campaign_id else None
        if not campaign or campaign.status != "running":
            return "scheduled"
        campaign.heartbeat = now
        billing_campaign.recover_uncertain(db, now, campaign_id=campaign.id)
        if not dispatch_guard(db, settings, campaign, now):
            return "yielding_to_service" if high_priority(db, now) else "deferred"
        if campaign.next_send > now:
            return "paced"
        item = db.scalar(select(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign.id,
            CampaignRecipient.state.in_(("pending", "retry")), CampaignRecipient.retry_at <= now)
            .order_by(CampaignRecipient.user_id).limit(1))
        if item is None:
            if not db.scalar(select(CampaignRecipient.user_id).where(CampaignRecipient.campaign_id == campaign.id,
                    CampaignRecipient.state.in_(("pending", "retry", "sending"))).limit(1)):
                finish(db, schedule, campaign, now, "complete", "complete")
                return "complete"
            return "waiting_retry"
        if not audience.eligible(db, settings, item.user_id, now):
            item.state, item.error = "excluded", "recipient_no_longer_eligible"
            return "excluded"
        key, uid = campaign.id, item.user_id
        prior_state, prior_attempted_at = item.state, item.attempted_at
        item.state, item.attempted_at = "sending", now
        campaign.next_send = now + SEND_INTERVAL
        reservation = secrets.token_hex(16)
        campaign.lease_token = reservation
        copy = (campaign.content.get("renewal_text", RENEWAL_TEXT) if audience.former_buyer(db, uid)
                else campaign.content["text"])
        payload = {"chat_id": uid, "text": copy, "allow_paid_broadcast": False,
                   "reply_markup": {"inline_keyboard": campaign.content["buttons"]}}
        # Commit the claim before any network I/O; another process sees 'sending'.
    # A delayed earlier worker must not bypass another worker's later send or
    # 429 pause. Only the latest durable reservation may start transport.
    def reserved_guard(db, active_settings, active_campaign, current):
        return (active_campaign.lease_token == reservation
                and dispatch_guard(db, active_settings, active_campaign, current))
    return promotion.dispatch_claim(engine, settings, key, uid, request, payload, now,
        prior_state=prior_state, prior_attempted_at=prior_attempted_at,
        eligibility_check=audience.eligible, dispatch_guard=reserved_guard, clock=clock,
        result_callback=record_pace)


def log_progress(engine, settings, outcome):
    """Private aggregate evidence that the actual server executor is ticking."""
    try:
        with Session(engine) as db, db.begin():
            if db.get_bind().dialect.name == "postgresql":
                # Avoid JIT compilation dominating this small aggregate snapshot.
                db.execute(text("SET LOCAL jit = off"))
                db.execute(text("SET LOCAL statement_timeout = '3000ms'"))
            data = snapshot(db, settings, time.time())
        data.pop("text")
        data.pop("buttons")
        data.update(outcome=outcome, checked_at=datetime.now(timezone.utc).isoformat())
        LOG.info("Daily tariff reminder scheduler %s", json.dumps(data, ensure_ascii=False, sort_keys=True))
    except (SQLAlchemyError, promotion.EligibilityUnavailable):
        LOG.error("Daily tariff reminder scheduler storage unavailable; no audience assumed")
