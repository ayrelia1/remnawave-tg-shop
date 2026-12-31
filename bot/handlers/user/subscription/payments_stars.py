import logging
from typing import Optional

from aiogram import F, Router, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from bot.middlewares.i18n import JsonI18n
from bot.utils.message_helpers import safe_edit_text
from bot.services.panel_api_service import PanelApiService
from bot.services.stars_service import StarsService
from bot.handlers.user.subscription.payments_subscription import (
    answer_stale_offer,
    ensure_panel_available_or_alert,
    parse_simple_offer,
    offer_back_callback,
)
from config.settings import Settings
from db.dal import payment_dal
from bot.constants.premium_emoji import PREMIUM_EMOJI_BACK, PREMIUM_EMOJI_CANCEL

router = Router(name="user_subscription_payments_stars_router")


@router.callback_query(F.data.startswith("pay_stars:"))
async def pay_stars_callback_handler(
    callback: types.CallbackQuery,
    settings: Settings,
    i18n_data: dict,
    session: AsyncSession,
    stars_service: StarsService,
    panel_service: PanelApiService,
    promo_code_service=None,
):
    current_lang = i18n_data.get("current_language", settings.DEFAULT_LANGUAGE)
    i18n: Optional[JsonI18n] = i18n_data.get("i18n_instance")
    get_text = (lambda key, **kwargs: i18n.gettext(current_lang, key, **kwargs) if i18n else key)

    if not i18n or not callback.message:
        try:
            await callback.answer(get_text("error_occurred_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_stars.py: %s", exc)
        return

    if not await ensure_panel_available_or_alert(callback, get_text, panel_service):
        return

    if not settings.STARS_ENABLED:
        try:
            await callback.answer(get_text("payment_service_unavailable_alert"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_stars.py: %s", exc)
        return

    try:
        _, data_payload = callback.data.split(":", 1)
        parsed = parse_simple_offer(data_payload)
        if not parsed:
            raise ValueError("bad offer payload")
        devices, months, stars_price_f, sale_mode = parsed
        stars_price = int(float(stars_price_f))
    except (ValueError, IndexError):
        try:
            await callback.answer(get_text("error_try_again"), show_alert=True)
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_stars.py: %s", exc)
        return

    user_id = callback.from_user.id
    human_value = str(int(months)) if float(months).is_integer() else f"{months:g}"
    payment_description = (
        get_text("payment_description_traffic", traffic_gb=human_value)
        if sale_mode == "lte_topup"
        else get_text("payment_description_subscription", months=int(months))
    )

    try:
        payment_db_id = await stars_service.create_invoice(
            session=session,
            user_id=user_id,
            months=months,
            stars_price=stars_price,
            description=payment_description,
            sale_mode=sale_mode,
            promo_code_service=promo_code_service,
            device_limit=devices,
            discount_note=get_text("discount_stars_description"),
        )
    except payment_dal.CheckoutOfferChanged:
        await answer_stale_offer(callback, get_text)
        return

    if payment_db_id:
        payment = await payment_dal.get_payment_by_db_id(session, payment_db_id)
        discounted = bool(payment and payment.discount_applied)
        discount_note = "\n\n" + get_text("discount_invoice_used") if discounted else ""
        try:
            await safe_edit_text(callback.message, 
                get_text(
                    "payment_invoice_sent_message_traffic" if sale_mode == "lte_topup" else "payment_invoice_sent_message",
                    months=int(months),
                    traffic_gb=human_value,
                ) + discount_note,
                reply_markup=None if discounted else InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=get_text("back_to_payment_methods_button"),
                                callback_data=offer_back_callback(devices, months, sale_mode),
                                icon_custom_emoji_id=PREMIUM_EMOJI_BACK,
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=get_text("cancel_button"),
                                callback_data="main_action:subscribe",
                                icon_custom_emoji_id=PREMIUM_EMOJI_CANCEL,
                            )
                        ],
                    ]
                ),
            )
        except Exception as e_edit:
            logging.warning(f"Stars payment: failed to show invoice info message ({e_edit})")
        try:
            await callback.answer()
        except Exception as exc:
            logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_stars.py: %s", exc)
        return

    try:
        await callback.answer(get_text("error_payment_gateway"), show_alert=True)
    except Exception as exc:
        logging.debug("Suppressed exception in bot/handlers/user/subscription/payments_stars.py: %s", exc)


@router.pre_checkout_query()
async def handle_pre_checkout_query(query: types.PreCheckoutQuery):
    try:
        await query.answer(ok=True)
    except Exception as exc:
        # Nothing else to do here; Telegram will show an error if not answered
        logging.debug("Failed to answer pre_checkout_query in payments_stars: %s", exc)


@router.message(F.successful_payment)
async def handle_successful_stars_payment(
    message: types.Message,
    settings: Settings,
    i18n_data: dict,
    session: AsyncSession,
    stars_service: StarsService,
):
    payload = (message.successful_payment.invoice_payload
               if message and message.successful_payment else "")
    try:
        parts = (payload or "").split(":")
        payment_db_id = int(parts[0])
        months = float(parts[1]) if len(parts) > 1 else 0
        sale_mode = parts[2] if len(parts) > 2 else "subscription"
    except Exception:
        return

    stars_amount = int(message.successful_payment.total_amount) if message.successful_payment else 0
    await stars_service.process_successful_payment(
        session=session,
        message=message,
        payment_db_id=payment_db_id,
        months=months,
        stars_amount=stars_amount,
        i18n_data=i18n_data,
        sale_mode=sale_mode,
    )
