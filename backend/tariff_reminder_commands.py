"""Private Telegram controls for the every-two-day subscription reminder campaign.

Users are included by default; explicit reminder actions update their opt-out.
Administrative controls verify the protected owner configuration before
opening a DB session. The webhook returns a reply payload; it never sends ads.
"""
from html import escape
import time

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import billing, telegram_setup
from .manual_payments import ReviewError
from .subscription_promotion import EligibilityUnavailable

PREFIX = "ad-reminder:"
OFF_CONFIRMATION = "🔕 Нагадування про підписку вимкнено. Щоб знову їх отримувати, надішли /reminders."
UNAVAILABLE = "Налаштування нагадувань тимчасово недоступні. Спробуй пізніше."


def _api():
    from . import tariff_reminders
    return tariff_reminders


def _number(value):
    return str(value) if type(value) is int and value >= 0 else "невідомо"


def _admin_card(uid, data):
    enabled = data.get("enabled") is True
    lines = ["🛠 <b>Нагадування про придбання тарифу</b>",
             "Стан: " + ("✅ Увімкнено" if enabled else "🔕 Вимкнено"),
             "Розклад: раз на два дні о 09:00 · Europe/Kyiv",
             "Вікно надсилання: 09:00–09:30 за Києвом",
             "Наступний запуск: " + escape(str(data.get("next_run_kyiv") or "не запланований")),
             "Придатних отримувачів зараз: " + _number(data.get("eligible_recipients")),
             "Кількість перевіряється знову перед запуском і надсиланням."]
    blockers = data.get("readiness_reasons") or []
    blocker_labels = {
        "manual_payment_review_disabled": "Вимкнено перевірку платежів",
        "manual_payment_notices_disabled": "Вимкнено фоновий виконавець нагадувань",
        "owner_configuration_unavailable": "Не підтверджено конфігурацію адміністратора",
        "bot_token_missing": "Не налаштовано токен Telegram-бота",
        "billing_control_missing": "Не знайдено налаштування білінгу",
        "billing_enforcement_disabled": "Не ввімкнено обов'язкову підписку",
        "public_payment_creation_disabled": "Заборонено створення публічних оплат",
        "billing_sales_disabled": "Продажі вимкнено в налаштуваннях білінгу",
        "billing_offer_invalid": "Тариф у базі не збігається з активною пропозицією",
        "recipient_profile_unavailable": "Не налаштовано коректні реквізити отримувача",
    }
    if blockers:
        lines.append("Причини блокування запуску:\\n" + "\\n".join(
            blocker_labels.get(reason, reason) for reason in blockers))
    cohort = data.get("audience") or {}
    created = cohort.get("created_only")
    if isinstance(created, dict):
        lines.append("Лише створена неоплачена заявка: " + _number(created.get("total_users"))
                     + "; придатних: " + _number(created.get("eligible_users")))
    labels = {"current_access": "Чинний доступ", "payment_in_progress": "Оплата на перевірці",
              "blocked": "Блокування", "test_or_service": "Тестові й службові",
              "stopped": "Зупинено / неактивний стан", "opted_out": "Відмова від нагадувань"}
    reasons = cohort.get("excluded_by_primary_reason") or {}
    if reasons:
        lines.append("Виключення за головною причиною:\n" + "\n".join(
            label + ": " + _number(reasons[key]) for key, label in labels.items() if key in reasons))
    lines.append("За замовчуванням нагадування отримують користувачі без чинного доступу та незавершеної оплати; /stop вимикає їх для конкретного користувача.")
    payments = data.get("pending_payments") or {}
    if payments:
        stale = sum(item.get("stale", 0) for item in payments.get("requests", {}).values())
        lines.append("Застарілі заявки: " + _number(stale) + "; очікування скриншота: "
                     + _number(payments.get("stale_receipt_expectations"))
                     + " (понад " + _number(payments.get("stale_after_days"))
                     + " днів). Лише звіт; рішення щодо оплат не змінюються.")
    last = data.get("last_result")
    immediate = data.get("immediate") or {}
    if immediate.get("installed"):
        lines.append("Разове нагадування власника: " + escape(str(immediate.get("status", "невідомо")))
                     + "; обрано " + _number(immediate.get("selected"))
                     + "; Telegram: " + _number(immediate.get("telegram_accepted"))
                     + "; помилки " + _number(immediate.get("errors"))
                     + "; невизначено " + _number(immediate.get("uncertain")))
    if isinstance(last, dict) and type(last.get("selected")) is int:
        errors = last.get("errors")
        if type(errors) is not int:
            temporary, permanent = last.get("temporary_errors"), last.get("permanent_errors")
            errors = temporary + permanent if type(temporary) is int and type(permanent) is int else None
        lines.append("Останній запуск " + escape(str(last.get("date_kyiv") or "")) + ": обрано " + _number(last.get("selected"))
                     + ", надіслано " + _number(last.get("telegram_accepted"))
                     + ", виключено " + _number(last.get("excluded"))
                     + ", помилки " + _number(errors)
                     + ", невизначено " + _number(last.get("uncertain")))
        lines.append("«Надіслано» означає підтвердження Telegram API, а не прочитання.")
        if last.get("sent_without_receipt"):
            lines.append("Без збереженого підтвердження Telegram: " + _number(last.get("sent_without_receipt")))
    else:
        lines.append("Запусків цієї кампанії ще не було.")
    records = (data.get("history") or {}).get("records", [])
    previous = next((item for item in reversed(records[:-1])
                     if item.get("status") != "not_scheduled"), None)
    if previous:
        label = "Попередній запуск " + escape(str(previous.get("date_kyiv", "")))
        if previous.get("run_observed"):
            lines.append(label + ": обрано " + _number(previous.get("selected"))
                         + ", поставлено в чергу " + _number(previous.get("queued"))
                         + ", Telegram: " + _number(previous.get("telegram_accepted"))
                         + ", помилки " + _number(previous.get("errors"))
                         + ", невизначено " + _number(previous.get("uncertain")))
        else:
            status = previous.get("status")
            detail = ("запуск ще не був запланований." if status == "before_first_planned_run"
                      else "запуск ще не настав." if status == "not_yet_due"
                      else "збереженого запуску немає; кількість відправлень невідома.")
            lines.append(label + ": " + detail)
    text = data.get("text")
    if isinstance(text, str):
        lines.append("<b>Текст нагадування</b>\n" + text)
    lines.append("Кнопки: 💳 Переглянути тариф · 🔕 Не нагадувати")
    toggle = {"text": "🔕 Вимкнути кампанію" if enabled else "✅ Увімкнути кампанію",
              "callback_data": PREFIX + ("admin:off" if enabled else "admin:on")}
    result = billing.message(uid, "\n\n".join(lines), [[toggle], [{
        "text": "🔄 Оновити стан", "callback_data": PREFIX + "admin:view"}]])
    result["protect_content"] = True
    return result


def _user_card(uid):
    return billing.message(uid,
        "🔔 <b>Нагадування про придбання тарифу</b>\n\n"
        "За замовчуванням надсилаємо нагадування раз на два дні о 09:00 за Києвом, "
        "якщо немає чинного доступу чи оплати на перевірці.\n"
        "/stop вимикає всі сповіщення, включно з нагадуваннями про підписку. "
        "Тут їх можна знову ввімкнути або вимкнути. Налаштування радарів збережуться.",
        [[{"text": "🔔 Увімкнути нагадування", "callback_data": PREFIX + "on"}],
         [{"text": "🔕 Не нагадувати", "callback_data": PREFIX + "off"}]])


def handle(engine, settings, event, request=None, now=None):
    if not isinstance(event, dict):
        return None
    cb = event.get("callback_query")
    is_callback = cb is not None
    if is_callback and not isinstance(cb, dict):
        return None
    msg = cb.get("message", {}) if is_callback else event.get("message", {})
    if not isinstance(msg, dict):
        return None
    sender = cb.get("from", {}) if is_callback else msg.get("from", {})
    chat = msg.get("chat", {})
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return None
    uid = sender.get("id")
    if (type(uid) is not int or not 0 < uid < 2**52 or sender.get("is_bot")
            or chat.get("type") != "private" or type(chat.get("id")) is not int
            or chat.get("id") != uid):
        return None
    text = msg.get("text", "")
    action = cb.get("data", "") if is_callback else ""
    if not isinstance(text, str) or not isinstance(action, str):
        return None
    pieces = text.split()
    command, _, mention = (pieces[0] if pieces else "").partition("@")
    if mention and mention.lower() != telegram_setup.BOT_USERNAME.lower():
        return None
    actions = {PREFIX + part for part in ("on", "off", "admin:on", "admin:off", "admin:view")}
    if is_callback and action not in actions:
        return None
    if not is_callback and command not in ("/reminders", "/tariff_reminders"):
        return None
    now = time.time() if now is None else now
    update_id = event.get("update_id")
    if type(update_id) is not int or not 0 <= update_id < 2**63:
        return {"ok": True}
    if not is_callback and (type(msg.get("date")) is not int or not 0 <= now-msg["date"] <= 300):
        return {"ok": True}
    if is_callback and (not isinstance(cb.get("id"), str) or not cb["id"]):
        return {"ok": True}
    admin_action = action.startswith(PREFIX + "admin:") if is_callback else command == "/tariff_reminders"
    if admin_action and (not billing.verified_admin(settings) or uid != settings.admin_telegram_id):
        return {"ok": True}
    if is_callback:
        try:
            (request or telegram_setup.call)(settings.bot_token, "answerCallbackQuery",
                {"callback_query_id": cb["id"]}, timeout=3)
        except Exception:
            # A failed UI acknowledgment must not discard an explicit opt-out.
            pass
    try:
        api = _api()
        if admin_action:
            verb = action.removeprefix(PREFIX + "admin:") if is_callback else (
                pieces[1] if len(pieces) == 2 else "view")
            if verb in ("on", "off"):
                data = api.set_enabled(engine, settings, uid, verb == "on", now, update_id=update_id)
            else:
                with Session(engine) as db:
                    data = api.snapshot(db, settings, now)
            return _admin_card(uid, data)
        if not is_callback:
            return _user_card(uid)
        enabled = action == PREFIX + "on"
        enabled = api.set_preference(engine, settings, uid, enabled, update_id, now)
        return billing.message(uid, "🔔 Нагадування про підписку увімкнено."
            "\nЧас: раз на два дні о 09:00 за Києвом. Вимкнути їх можна командою /stop або /reminders."
            if enabled else OFF_CONFIRMATION)
    except PermissionError:
        return {"ok": True}
    except (SQLAlchemyError, EligibilityUnavailable, ReviewError):
        return billing.message(uid, UNAVAILABLE)
