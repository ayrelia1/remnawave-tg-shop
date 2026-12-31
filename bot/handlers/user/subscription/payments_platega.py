import json
import logging
from typing import Optional

from aiogram import F, Router, types
from sqlalchemy.ext.asyncio import AsyncSession

from bot.middlewares.i18n import JsonI18n
from bot.utils.message_helpers import safe_edit_text
from bot.services.panel_api_service import PanelApiService
from bot.services.platega_service import PlategaService
from config.settings import Settings
from db.dal import payment_dal

router = Router(name="user_subscription_payments_platega_router")


from bot.handlers.user.subscription.payments_subscription import (
    answer_stale_offer,
    deliver_payment_link,
    ensure_panel_available_or_alert,
    resolve_fiat_offer_price_for_user,
    parse_simple_offer,
    offer_back_callback,
)

@router.callback_query(F.data.startswith("pay_platega:"))
async def pay_platega_callback_handler(
    callback: types.CallbackQuery,
    settings: Settings,
    i18n_data: dict,
    platega_service: PlategaService,
    panel_service: PanelApiService,
    session: AsyncSession,
    promo_code_service=None,
):
    current_lang = i18n_data.get("current_language", settings.DEFAULT_LANGUAGE)
    i18n: Optional[JsonI18n] = i18n_data.get("i18n_instance")
    get_text = lambda key, **kwargs: i18n.gettext(current_lang, key, **kwargs) if i18n else key

    if not i18n or not callback.message:
        try:
            await callback.answer(get_text("error_occurred_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        return

    if not await ensure_panel_available_or_alert(callback, get_text, panel_service):
        return

    if not platega_service or not platega_service.configured:
        logging.error("Platega service is not configured or unavailable.")
        try:
            await callback.answer(get_text("payment_service_unavailable_alert"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        try:
            await safe_edit_text(callback.message, get_text("payment_service_unavailable"))
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        return

    try:
        _, data_payload = callback.data.split(":", 1)
        parsed = parse_simple_offer(data_payload)
        if not parsed:
            raise ValueError("bad offer payload")
        devices, months, callback_price_rub, sale_mode = parsed
    except (ValueError, IndexError):
        logging.error(f"Invalid pay_platega data in callback: {callback.data}")
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        return

    user_id = callback.from_user.id
    resolved_price_rub = await resolve_fiat_offer_price_for_user(
        session=session,
        settings=settings,
        user_id=user_id,
        months=months,
        sale_mode=sale_mode,
        promo_code_service=promo_code_service,
        devices=devices,
    )
    if resolved_price_rub is None:
        logging.warning(
            "Platega: no server-side price for user %s, value=%s, mode=%s",
            user_id,
            months,
            sale_mode,
        )
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        return

    if abs(resolved_price_rub - callback_price_rub) > 0.01:
        await answer_stale_offer(callback, get_text)
        return

    price_rub = resolved_price_rub
    human_value = str(int(months)) if float(months).is_integer() else f"{months:g}"
    payment_description = (
        get_text("payment_description_traffic", traffic_gb=human_value)
        if sale_mode == "lte_topup"
        else get_text("payment_description_subscription", months=int(months))
    )
    currency_code = "RUB"

    payment_record_payload = {
        "user_id": user_id,
        "amount": price_rub,
        "original_amount": None,
        "discount_applied": None,
        "currency": currency_code,
        "status": "pending_platega",
        "description": payment_description,
        "subscription_duration_months": int(months),
        "product_type": sale_mode,
        "purchase_value": months,
        "provider": "platega",
        "promo_code_id": None,
        "hwid_device_limit": devices if sale_mode != "lte_topup" else None,
    }

    try:
        payment_record = await payment_dal.create_payment_record(session, payment_record_payload, settings=settings)
        claim = await payment_dal.claim_invoice_discount(session, payment_record)
        await session.commit()
    except payment_dal.CheckoutOfferChanged:
        await session.rollback()
        await answer_stale_offer(callback, get_text)
        return
    except Exception as e_db_create:
        await session.rollback()
        logging.error(
            f"Platega: failed to create payment record for user {user_id}: {e_db_create}",
            exc_info=True,
        )
        try:
            await safe_edit_text(callback.message, get_text("error_creating_payment_record"))
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_platega.py: %s", exc)
        return

    payload_meta = json.dumps(
        {
            "payment_db_id": payment_record.payment_id,
            "user_id": user_id,
            "months": months,
            "sale_mode": sale_mode,
        }
    )

    payment_id = payment_record.payment_id
    delivered = False
    try:
        success, response_data = await platega_service.create_transaction(
            payment_db_id=payment_id,
            user_id=user_id,
            months=months,
            amount=price_rub,
            currency=currency_code,
            description=payment_description,
            payload=payload_meta,
            promo_code_service=promo_code_service,
            session=session,
        )
        if success:
            reference = response_data.get("transactionId") or response_data.get("id")
            url = (response_data.get("redirect") or response_data.get("url")
                   or response_data.get("paymentUrl")) if reference else None
            if reference:
                await payment_dal.save_invoice_reference(session, payment_id, str(reference), response_data.get("status"))
                await session.commit()
            if url:
                delivered = await deliver_payment_link(
                    callback.message, url, current_lang, i18n, get_text,
                    back_callback=offer_back_callback(devices, months, sale_mode),
                    discounted=bool(payment_record.discount_applied), sale_mode=sale_mode, months=months,
                )
    except Exception as exc:
        await session.rollback()
        logging.warning("Invoice %s could not be issued (%s)", payment_id, type(exc).__name__)

    if not delivered:
        await payment_dal.fail_invoice_creation(session, payment_id, claim)
    try:
        if delivered:
            await callback.answer()
        else:
            await callback.answer(get_text("error_payment_gateway"), show_alert=True)
    except Exception as exc:
        logging.debug("Could not acknowledge invoice callback: %s", type(exc).__name__)
