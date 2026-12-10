import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import TYPE_CHECKING, Optional

from aiogram import Bot
from aiogram.utils.text_decorations import html_decoration as hd
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from bot.middlewares.i18n import JsonI18n
from config.settings import Settings
from db.dal import payment_dal, subscription_dal, user_dal
from db.models import User

if TYPE_CHECKING:
    from .subscription_service import SubscriptionService


@dataclass(frozen=True)
class PaymentReferral:
    inviter_id: int
    referee_name: str
    inviter_days: int
    referee_days: int


async def get_payment_referral(
    session: AsyncSession, settings: Settings, buyer: User, months: int, payment_id: int,
) -> Optional[PaymentReferral]:
    """Resolve both awards once under the paying user's lock."""
    if not getattr(settings, "REFERRAL_ENABLED", True) or buyer.referred_by_id is None:
        return None
    inviter_days = max(0, settings.referral_bonus_inviter.get(months) or 0)
    referee_days = max(0, settings.referral_bonus_referee.get(months) or 0)
    if not (inviter_days or referee_days):
        return None

    if getattr(settings, "REFERRAL_ONE_BONUS_PER_REFEREE", True):
        previous_payments = await payment_dal.count_user_succeeded_payments(
            session, buyer.user_id, exclude_payment_id=payment_id, product_type="subscription",
        )
        if previous_payments:
            return None

    return PaymentReferral(
        inviter_id=buyer.referred_by_id, referee_name=buyer.first_name or f"User {buyer.user_id}",
        inviter_days=inviter_days, referee_days=referee_days,
    )


class ReferralService:

    def __init__(self, settings: Settings,
                 subscription_service: "SubscriptionService", bot: Bot,
                 i18n: JsonI18n):
        self.settings = settings
        self.subscription_service = subscription_service
        self.bot = bot
        self.i18n = i18n

    async def apply_inviter_bonus(self, session: AsyncSession, referral: PaymentReferral) -> None:
        inviter_user_id = referral.inviter_id
        inviter_bonus_days = referral.inviter_days
        if not inviter_bonus_days:
            return
        inviter_user_model = await user_dal.get_user_by_id(session, inviter_user_id)
        if not inviter_user_model:
            logging.warning("Inviter %s not found for payment referral bonus.", inviter_user_id)
            return
        referee_name_for_msg = referral.referee_name
        default_lang_for_placeholder = self.settings.DEFAULT_LANGUAGE

        inviter_panel_uuid, inviter_panel_sub_link_id, _, _ = await self.subscription_service._get_or_create_panel_user_link_details(
            session, inviter_user_id, inviter_user_model)

        if not inviter_panel_uuid:
            logging.warning(
                f"Failed to get/create panel link for inviter {inviter_user_id}. Cannot apply inviter bonus directly to panel."
            )

        else:
            new_end_date_inviter = await self.subscription_service.extend_active_subscription_days(
                session=session,
                user_id=inviter_user_id,
                bonus_days=inviter_bonus_days,
                reason=f"referral bonus from {referee_name_for_msg}"
            )

            if new_end_date_inviter:
                logging.info(
                    f"Bonus of {inviter_bonus_days} days successfully applied/extended for inviter {inviter_user_id}."
                )

                try:
                    inviter_lang = inviter_user_model.language_code or default_lang_for_placeholder
                    _i = lambda k, **kw: self.i18n.gettext(
                        inviter_lang, k, **kw)
                    await self.bot.send_message(
                        inviter_user_id,
                        _i("referral_bonus_inviter_notification_extended",
                           days=inviter_bonus_days,
                           referee_name=hd.quote(referee_name_for_msg),
                           new_end_date=new_end_date_inviter.
                           strftime('%d.%m.%Y')))
                except Exception as e_notify_inviter:
                    logging.error(
                        f"Failed to send bonus notification to inviter {inviter_user_id}: {e_notify_inviter}"
                    )
            else:

                logging.info(
                    f"Inviter {inviter_user_id} has no active sub to extend. Creating new bonus subscription for {inviter_bonus_days} days."
                )

                bonus_start_date = datetime.now(timezone.utc)
                bonus_end_date = bonus_start_date + timedelta(
                    days=inviter_bonus_days)

                if not inviter_panel_sub_link_id:
                    logging.error(
                        f"Cannot create bonus subscription for inviter {inviter_user_id}: panel_sub_link_id is missing even after link detail fetch."
                    )
                else:
                    bonus_sub_payload = {
                        "user_id":
                        inviter_user_id,
                        "panel_user_uuid":
                        inviter_panel_uuid,
                        "panel_subscription_uuid":
                        inviter_panel_sub_link_id,
                        "start_date":
                        bonus_start_date,
                        "end_date":
                        bonus_end_date,
                        "duration_months":
                        0,
                        "is_active":
                        True,
                        "status_from_panel":
                        "ACTIVE_BONUS",
                        "traffic_limit_bytes":
                        self.settings.user_traffic_limit_bytes,
                        "auto_renew_enabled":
                        False,
                    }
                    try:
                        await subscription_dal.deactivate_other_active_subscriptions(
                            session, inviter_panel_uuid,
                            inviter_panel_sub_link_id)
                        bonus_sub = await subscription_dal.upsert_subscription(
                            session, bonus_sub_payload)

                        panel_update_success = await self.subscription_service.panel_service.update_user_details_on_panel(
                            inviter_panel_uuid, {
                                "expireAt":
                                bonus_end_date.isoformat(
                                    timespec='milliseconds').
                                replace('+00:00', 'Z'),
                                "status":
                                "ACTIVE",
                            })
                        if panel_update_success:
                            logging.info(
                                f"New bonus subscription for {inviter_bonus_days} days created for inviter {inviter_user_id}."
                            )

                            inviter_lang = inviter_user_model.language_code or default_lang_for_placeholder
                            _i = lambda k, **kw: self.i18n.gettext(
                                inviter_lang, k, **kw)
                            await self.bot.send_message(
                                inviter_user_id,
                                _i("referral_bonus_inviter_notification_new_sub",
                                   days=inviter_bonus_days,
                                   referee_name=hd.quote(
                                       referee_name_for_msg),
                                   new_end_date=bonus_end_date.
                                   strftime('%d.%m.%Y')))
                        else:
                            logging.warning(
                                f"Failed to update panel for new bonus subscription for inviter {inviter_user_id}. Local bonus sub created (ID: {bonus_sub.subscription_id}) but may not be active on panel."
                            )

                    except Exception as e_create_bonus_sub:
                        logging.error(
                            f"Failed to create new bonus subscription for inviter {inviter_user_id}: {e_create_bonus_sub}",
                            exc_info=True)

    async def generate_referral_link(self, session: AsyncSession,
                                     bot_username: str,
                                     inviter_user_id: int) -> Optional[str]:
        if not getattr(self.settings, "REFERRAL_ENABLED", True):
            return None

        try:
            user = await user_dal.get_user_by_id(session, inviter_user_id)
            if not user:
                logging.warning(
                    "Unable to generate referral link: user %s not found.",
                    inviter_user_id,
                )
                return None

            referral_code = await user_dal.ensure_referral_code(session, user)
            if not referral_code:
                logging.warning(
                    "User %s has no referral code even after regeneration attempt.",
                    inviter_user_id,
                )
                return None

            return f"https://t.me/{bot_username}?start=ref_u{referral_code}"
        except Exception as exc:
            logging.error(
                "Failed to generate referral link for user %s: %s",
                inviter_user_id,
                exc,
                exc_info=True,
            )
            return None

    async def get_referral_stats(self, session: AsyncSession, user_id: int) -> dict:
        """Get referral statistics for a user"""
        from db.dal import user_dal, payment_dal
        
        try:
            # Count total invited users (referrals)
            invited_count_result = await session.execute(
                text("SELECT COUNT(*) FROM users WHERE referred_by_id = :user_id"),
                {"user_id": user_id}
            )
            invited_count = invited_count_result.scalar() or 0
            
            # Count users who made successful payments (purchased subscription)
            purchased_count_result = await session.execute(
                text("""
                    SELECT COUNT(DISTINCT u.user_id) 
                    FROM users u 
                    JOIN payments p ON u.user_id = p.user_id 
                    WHERE u.referred_by_id = :user_id 
                    AND p.status = 'succeeded'
                """),
                {"user_id": user_id}
            )
            purchased_count = purchased_count_result.scalar() or 0
            
            return {
                "invited_count": invited_count,
                "purchased_count": purchased_count
            }
        except Exception as e:
            logging.error(f"Error getting referral stats for user {user_id}: {e}")
            return {
                "invited_count": 0,
                "purchased_count": 0
            }
